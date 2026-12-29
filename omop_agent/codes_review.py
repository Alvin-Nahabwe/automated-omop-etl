"""The ``codes`` review gate: the source codes a mapping prompt would send that nobody has seen yet.

The privacy review shows the profile, which lists each column's most frequent values. The mapping
sends every common code of the columns the design maps, and those can be more: codes further down a
column, codes an expression of the design makes, and codes of a later extract. They are written to
``<workdir>/codes_review.json`` and ``codes_review.md`` and approved before they are sent. What the
profile text already lists, and codes the small-cell rule withholds (``privacy.common``), are not in it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

from .config import ProjectConfig
from .fsutil import atomic_write_text
from .models import SourceProfile, SourceTerm
from .people import RULE
from .privacy import common, llm_view
from .privacy_review import destination, destination_id, sends_to_llm
from .workspace import Workspace

REVIEW_JSON = "codes_review.json"
REVIEW_MD = "codes_review.md"


def review_path(ws: Workspace) -> Path:
    return ws.root / REVIEW_JSON


def _reviewed_values(profile: SourceProfile | None, cfg: ProjectConfig) -> set[str]:
    """The values the privacy review shows (a column's listed values)."""
    if profile is None:
        return set()
    return {v.value for t in llm_view(profile, cfg.privacy).tables for c in t.columns for v in c.top_values}


def build_review(cfg: ProjectConfig, terms: Iterable[SourceTerm], profile: SourceProfile | None) -> dict[str, Any] | None:
    """The review content, or None when nothing new would be sent."""
    if not sends_to_llm(cfg) or not cfg.privacy.send_values_to_llm:
        return None
    seen = _reviewed_values(profile, cfg)
    codes = []
    for t in terms:
        if not common(t, cfg.privacy.min_cell_count):
            continue
        units = [u.value for u in t.units if u.value not in seen]
        if {t.source_code, t.source_name} - seen or units:
            codes.append({"source_vocabulary_id": t.source_vocabulary_id, "source_code": t.source_code,
                          "source_name": t.source_name, "units": units, "records": t.frequency, "people": t.people})
    if not codes:
        return None
    return {
        "rule": RULE,
        "min_cell_count": cfg.privacy.min_cell_count,
        "provider": cfg.llm.provider,
        "model": cfg.llm.model,
        "destination": destination(cfg),
        "destination_id": destination_id(cfg),
        "codes": sorted(codes, key=lambda c: (c["source_vocabulary_id"], c["source_code"])),
    }


def digest_payload(review: dict[str, Any]) -> dict[str, Any]:
    """What an approval covers: the codes and where they go. How often each occurs moves with every
    extract and is left out."""
    return {**review, "codes": [{k: v for k, v in c.items() if k not in ("records", "people")} for c in review["codes"]]}


def changes(before: dict[str, Any], now: dict[str, Any]) -> list[str]:
    """Why an approval of ``before`` no longer holds, for the person asked again."""
    from .people_review import destination_changes

    out = destination_changes(before, now)
    old = {json.dumps(c, sort_keys=True) for c in before.get("codes", [])}
    n = sum(json.dumps(c, sort_keys=True) not in old for c in now["codes"])
    if n:
        out.append(f"{n} code(s) that were not in the approved list would be sent")
    elif len(old) != len(now["codes"]):
        out.append("fewer codes would be sent than were approved")
    if before.get("model") != now["model"]:
        out.append("the model changed")
    if (before.get("rule"), before.get("min_cell_count")) != (now["rule"], now["min_cell_count"]):
        out.append("the small-cell rule changed")
    return out


def _cell(text: object) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def render_md(review: dict[str, Any]) -> str:
    codes = review["codes"]
    return "\n".join([
        "# Source codes that will be sent for mapping",
        "",
        f"{len(codes)} codes would go to {review['provider']} at `{review['destination'] or 'its own address'}` (model "
        f"{review['model']}). The privacy review did not show them. Each belongs to at least "
        f"{review['min_cell_count']} different people. If one could identify somebody, do not approve: add its column to "
        "`privacy.pii_columns`, or change the design so that it is not mapped.",
        "",
        "| Source vocabulary | Code | Units sent with it | Records | People |",
        "|---|---|---|---:|---:|",
        *[f"| {_cell(c['source_vocabulary_id'])} | {_cell(c['source_code'])}"
          + (f" ({_cell(c['source_name'])})" if c["source_name"] != c["source_code"] else "")
          + f" | {_cell(', '.join(c['units']))} | {c['records']:,} | {c['people']:,} |" for c in codes],
        "",
    ])


def refresh(cfg: ProjectConfig, ws: Workspace, terms: Iterable[SourceTerm], profile: SourceProfile | None) -> dict[str, Any] | None:
    """Write the review of the codes about to be sent, and return it. None, and no files, when there is
    nothing new to show."""
    review = build_review(cfg, terms, profile)
    if review is None:
        discard(ws)
        return None
    atomic_write_text(review_path(ws), json.dumps(review, indent=1, sort_keys=True) + "\n")
    atomic_write_text(ws.root / REVIEW_MD, render_md(review))
    return review


def discard(ws: Workspace) -> None:
    for name in (REVIEW_JSON, REVIEW_MD):
        (ws.root / name).unlink(missing_ok=True)
