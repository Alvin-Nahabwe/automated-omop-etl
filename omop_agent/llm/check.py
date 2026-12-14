"""``omop-agent llm-check``: is the configured model server ready for the pipeline?

Uses synthetic prompts only (no project data), so it can run before the privacy review. It checks:

1. every answer schema the pipeline sends is accepted by the server's constrained decoding
   (llama.cpp compiles JSON Schemas to grammars, and some constructs are refused);
2. a structured answer: a small code-mapping task with known right answers;
3. a tool call round trip, as the repair agent makes them;

and reports how long each took, which is what decides whether a model is usable on a CPU.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from pydantic import BaseModel, Field

from ..models import MappingBatchDecision, SourceAnnotations, TableMapping, TablePlan
from ..textclip import clip
from .base import AgentTool, LLMClient, LLMCredentialsRefused, LLMError, LLMUnavailable

PIPELINE_SCHEMAS: list[type[BaseModel]] = [SourceAnnotations, TablePlan, TableMapping, MappingBatchDecision]

MAPPING_SYSTEM = (
    "You map local clinical terms to OMOP standard concepts. For each term choose the concept_id "
    "from its candidate list that means the same thing, or 0 if none does. Answer in JSON."
)
MAPPING_PROMPT = """\
Term 1: source_code "MAL-RDT+" (label "Malaria RDT positive", 412 records, domain Condition)
  candidates:
    concept_id 4182128  "Malaria"                         Condition SNOMED  score 0.41
    concept_id 4071214  "Falciparum malaria"              Condition SNOMED  score 0.35
    concept_id 4299535  "Fever"                           Condition SNOMED  score 0.12
Term 2: source_code "PCM500" (label "PCM 500mg tab", 1250 records, domain Drug)
  candidates:
    concept_id 1125315  "acetaminophen"                   Drug RxNorm Ingredient  score 0.10
    concept_id 19020053 "acetaminophen 500 MG Oral Tablet" Drug RxNorm Clinical Drug  score 0.09
    concept_id 1112807  "aspirin"                         Drug RxNorm Ingredient  score 0.08
Term 3: source_code "XQZ" (label "XQZ", 30 records, domain Measurement)
  candidates:
    concept_id 3000963  "Hemoglobin [Mass/volume] in Blood" Measurement LOINC  score 0.05
"""
EXPECTED = {"MAL-RDT+": {4182128, 4071214}, "PCM500": {19020053}, "XQZ": {0}}


class _Count(BaseModel):
    table: str = Field(..., description="A CDM table name, e.g. condition_occurrence.")


@dataclass
class Check:
    name: str
    ok: bool
    seconds: float
    detail: str = ""


@dataclass
class CheckReport:
    provider: str
    model: str
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)


def _timed(report: CheckReport, name: str, fn) -> Any:
    started = time.time()
    try:
        ok, detail, value = fn()
    except (LLMError, LLMUnavailable, LLMCredentialsRefused) as e:
        ok, detail, value = False, clip(str(e), 400), None
    report.checks.append(Check(name, ok, round(time.time() - started, 1), detail))
    return value


def _check_key_is_required(llm: LLMClient, report: CheckReport) -> None:
    """With a key configured, send one request without it: a server that does not refuse it is open to
    everyone on its network (an image that does not read the key it was given, or a key lost on the way)."""
    cfg = getattr(llm, "cfg", None)
    if llm.provider != "openai_compatible" or not any(os.environ.get(v) for v in getattr(cfg, "api_key_env", [])):
        return  # no key is configured: nothing to check
    started = time.time()
    probe = getattr(llm, "probe_without_key", None)
    try:
        status = probe() if probe else None
    except httpx.HTTPError as e:  # reported as a failed check, with the kind of error and no URL
        ok, detail = False, clip(f"could not ask the server ({type(e).__name__})", 400)
    except LLMError as e:  # the client would not send the key (llm.allow_http_key): said by the other checks too
        ok, detail = False, clip(f"could not send a request without the key: {e}", 400)
    else:
        if status is None:  # a key is configured, so a check that cannot run must not pass
            ok, detail = False, "could not send a request without the key"
        elif status in (401, 403):
            ok, detail = True, f"a request without the key was refused (HTTP {status})"
        elif 200 <= status < 300:
            ok, detail = False, f"the model server accepts requests without a key (HTTP {status} without one)"
        else:
            ok, detail = False, (f"could not tell whether a request without the key is refused: HTTP {status} "
                                 "(expected 401; 503 means the model is still loading)")
    report.checks.append(Check("requests without the key are refused", ok, round(time.time() - started, 1), detail))


def run_checks(llm: LLMClient, schemas: bool = True) -> CheckReport:
    report = CheckReport(provider=llm.provider, model=llm.model)
    if not llm.available:
        report.checks.append(Check("model configured", False, 0.0, f"llm.provider is {llm.provider!r}"))
        return report

    _check_key_is_required(llm, report)

    if schemas and hasattr(llm, "schema_accepted"):
        for model in PIPELINE_SCHEMAS:
            _timed(report, f"schema {model.__name__} accepted", lambda m=model: (*llm.schema_accepted(m), None))
        if not all(c.ok for c in report.checks):
            return report  # the server cannot hold answers to these schemas; nothing else will work

    def mapping():
        out = llm.structured(stage="llm_check", key="mapping", system=MAPPING_SYSTEM, prompt=MAPPING_PROMPT,
                             output=MappingBatchDecision)
        got = {c.source_code: c.chosen_concept_id for c in out.choices}
        wrong = [f"{code}: chose {got.get(code)}" for code, ok_ids in EXPECTED.items() if got.get(code) not in ok_ids]
        return not wrong, ("; ".join(wrong) if wrong else "3 of 3 terms mapped as expected"), out

    _timed(report, "structured answer (code mapping)", mapping)

    def tools():
        asked: list[str] = []

        def count(a: _Count) -> str:
            asked.append(a.table)
            return "412 records" if a.table == "condition_occurrence" else "0 records"

        res = llm.run_agent(
            stage="llm_check", key="tools", system="You answer questions by calling the tools you are given.",
            prompt="How many records does the condition_occurrence table have? Use the count_records tool, "
            "then answer with the number.",
            tools=[AgentTool("count_records", "Count the records in one CDM table.", _Count, count)],
            max_iterations=4,
        )
        ok = asked[:1] == ["condition_occurrence"] and "412" in res.final_text
        return ok, f"tool calls {asked}, answer {res.final_text[:120]!r}", res

    _timed(report, "tool call round trip", tools)
    return report
