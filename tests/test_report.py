"""Inspection report: artifact collection, verdict, rendering, escaping, CDM characterisation."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from omop_agent.config import ProjectConfig
from omop_agent.db import execute, qi
from omop_agent.models import (
    CheckResult,
    ColumnProfile,
    DQReport,
    ETLRunResult,
    ETLSpec,
    MappingDecision,
    RepairAction,
    SourceAnnotations,
    SourceProfile,
    TableAnnotation,
    TableLoadResult,
    TableProfile,
    ValueFreq,
)
from omop_agent.report.inspection import (
    build_report,
    characterize_cdm,
    collect_report_data,
    fmt_pct,
    md_escape,
    render_html,
    render_markdown,
    small_cell,
)
from omop_agent.workspace import Workspace
from conftest import counted

FIXTURES = Path(__file__).parent / "fixtures"
T0 = datetime(2026, 9, 1, 8, 0, tzinfo=timezone.utc)
SECTIONS = [
    "Summary",
    "Pipeline timeline",
    "Source summary",
    "ETL design",
    "Vocabulary",
    "Vocabulary mapping",
    "ETL run",
    "Data quality",
    "Repair log",
    "CDM characterization",
    "LLM usage",
    "Next steps",
]
XSS = "<script>alert('x')</script>"


def _cfg(tmp_path: Path) -> ProjectConfig:
    return ProjectConfig.model_validate(
        {
            "name": "demo",
            "workdir": str(tmp_path / "work"),
            "source": {"type": "csv", "path": str(tmp_path)},
            "target": {"url": "postgresql://unused"},
            "llm": {"provider": "openai_compatible", "model": "gpt-oss-120b"},
        }
    )


def _col(name: str, **kw) -> ColumnProfile:
    base = {"inferred_type": "string", "n_rows": 400, "n_null": 0, "n_distinct": 10, "unique": False}
    return ColumnProfile(name=name, **{**base, **kw})


def _check(name: str, table: str, field: str | None = None, **kw) -> CheckResult:
    base = {"check_level": "FIELD", "description": f"{name} on {table}", "category": "Conformance"}
    return CheckResult(check_name=name, table=table, field=field, **{**base, **kw})


def _passing_run(ws: Workspace) -> None:
    ws.save_json(
        ws.etl_run_json,
        ETLRunResult(
            started_at=T0 + timedelta(minutes=10),
            finished_at=T0 + timedelta(minutes=11),
            steps=[TableLoadResult(target_table="person", step="person", rows_inserted=400, source_rows=400)],
        ),
    )
    ws.save_json(
        ws.dq_json,
        DQReport(
            run_at=T0 + timedelta(minutes=12),
            results=[_check("isRequired", "person", "person_id", severity="fatal", num_denominator_rows=400)],
            passed=True,
        ),
    )


@pytest.fixture
def full_ws(tmp_path: Path) -> tuple[ProjectConfig, Workspace]:
    cfg = _cfg(tmp_path)
    ws = Workspace(cfg.workdir)
    ws.save_json(
        ws.profile_json,
        counted(SourceProfile(
            source_type="csv",
            generated_at=T0,
            min_cell_count=5,
            tables=[
                TableProfile(
                    name="individuals",
                    n_rows=400,
                    columns=[
                        _col("individual_id", n_distinct=400, unique=True),
                        _col("first_name", is_pii=True, pii_reason="column name matches /name/"),
                        _col("dob", inferred_type="date", date_format="%d/%m/%Y"),
                        _col("sex", top_values=[ValueFreq(value="1", count=200)]),
                    ],
                ),
                TableProfile(name="diagnoses", n_rows=1000, columns=[_col("icd10", n_rows=1000)]),
            ],
        )),
    )
    ws.save_json(
        ws.annotations_json,
        SourceAnnotations(
            tables=[TableAnnotation(table="individuals", description="HDSS registry", grain="one row per person")],
            columns=[],
            notes=["Sex code 9 probably means unknown: confirm with the data owner."],
        ),
    )
    shutil.copy(FIXTURES / "demo_etl_spec.yaml", ws.spec_yaml)
    ws.vocab_eval_json.write_text(
        json.dumps(
            {
                "vocabulary_version": "v5.0 FIXTURE",
                "loaded": [{"vocabulary_id": "ICD10", "version": "2026", "concepts": 9, "standard_concepts": 0}],
                "required": [
                    {"vocabulary_id": "ICD10", "reason": "diagnoses.icd10", "present": True},
                    {"vocabulary_id": "LOINC", "reason": "lab codes", "present": False},
                ],
                "coverage": [
                    {
                        "target_table": "condition_occurrence",
                        "target_field": "condition_concept_id",
                        "vocabulary_id": "ICD10",
                        "source_table": "diagnoses",
                        "distinct_codes": 9,
                        "codes_found": 8,
                        "codes_mapped_to_standard": 8,
                        "records": 1000,
                        "records_mapped": 900,
                        "unmatched": [{"value": "J189", "count": 97, "people": 90}, {"value": "Z999", "count": 3, "people": 3}],
                    }
                ],
                "issues": ["LOINC is required but not loaded"],
            }
        )
    )
    ws.save_json(
        ws.mappings_dir / "decisions.json",
        [
            MappingDecision(
                source_vocabulary_id="SRC_DRUG", source_code="AL 20/120", source_name="AL 20/120 tabs", frequency=260, people=260,
                target_concept_id=2000003001, target_concept_name="artemether / lumefantrine", status="APPROVED",
                equivalence="EQUAL", confidence=0.97, method="llm",
            ),
            MappingDecision(
                source_vocabulary_id="SRC_DRUG", source_code="PCM", source_name="Paracetamol 500mg", frequency=300, people=300,
                target_concept_id=2000003002, target_concept_name="acetaminophen 500 MG Oral Tablet",
                status="UNCHECKED", equivalence="EQUIVALENT", confidence=0.8, method="llm",
            ),
            MappingDecision(
                source_vocabulary_id="SRC_DRUG", source_code="herb", source_name="Mystery herb", frequency=3, people=3,
                status="UNCHECKED", method="suppressed",
            ),
            MappingDecision(
                source_vocabulary_id="SRC_LAB", source_code="HB", source_name="Haemoglobin", frequency=50, people=50,
                target_concept_id=2000004001, target_concept_name="Hemoglobin [Mass/volume] in Blood",
                status="FLAGGED", equivalence="INEXACT", confidence=0.4, method="llm",
            ),
        ],
    )
    ws.save_json(
        ws.etl_run_json,
        ETLRunResult(
            started_at=T0 + timedelta(minutes=10),
            finished_at=T0 + timedelta(minutes=11),
            steps=[
                TableLoadResult(target_table="person", step="person", rows_inserted=398, source_rows=400, seconds=0.5),
                TableLoadResult(
                    target_table="measurement", step="measurement", source_rows=1200, seconds=0.2,
                    error='column "x.unit" does not exist',
                ),
            ],
        ),
    )
    ws.save_json(
        ws.dq_json,
        DQReport(
            run_at=T0 + timedelta(minutes=12),
            results=[
                _check(
                    "isRequired", "person", "gender_concept_id", severity="fatal", num_violated_rows=4,
                    num_denominator_rows=398, pct_violated_rows=4 / 398, threshold_pct=0, failed=True,
                ),
                _check(
                    "plausibleValueLow", "person", "year_of_birth", severity="convention", category="Plausibility",
                    num_violated_rows=12, num_denominator_rows=398, pct_violated_rows=12 / 398, threshold_pct=1,
                    failed=True,
                ),
                _check("measurePersonCompleteness", "person", check_level="TABLE", category="Completeness"),
                _check("isForeignKey", "measurement", "unit_concept_id", not_applicable=True),
                _check("cdmField", "measurement", "value_as_number", error="relation does not exist"),
            ],
            passed=False,
            blocking_failures=["isRequired.person.gender_concept_id (fatal): 4 of 398 (1.01%) violated, threshold 0%"],
        ),
    )
    ws.save_json(
        ws.repairs_json,
        [
            RepairAction(
                iteration=1, target_table="person", target_field="gender_concept_id",
                change="ELSE branch maps sex 9 to 0", rationale=f"Unknown sex {XSS} must still get a concept.",
                trigger="isRequired.person.gender_concept_id",
            )
        ],
    )
    for stage in ("profile", "annotate", "design", "vocab_map", "build", "quality"):
        ws.mark(stage, "done")
    ws.audit("review_gate", stage="design", outcome="approved", mode="interactive",
             artifacts=[str(ws.spec_md), str(ws.spec_yaml)])
    if ws.spec_yaml.exists():
        from omop_agent.approvals import record_approval

        record_approval(ws, "design", "alice", note="keys checked")
    ws.audit("repair", iteration=1, actions=1, trigger="isRequired.person.gender_concept_id", summary="Mapped sex 9.")
    ws.audit("repair_skipped", iteration=2, reason="no recording for repair/iteration:2", trigger="etl:measurement")
    usage = {"prompt_tokens": 1000, "completion_tokens": 200}  # as the model server reports it
    old = {"input_tokens": 1000, "output_tokens": 200}  # as audits of the removed hosted provider did
    call = {"provider": "openai_compatible", "model": "gpt-oss-120b"}
    ws.audit("llm_call", stage="annotate", key="profile", seconds=2.5, usage=usage, error=None, **call)
    ws.audit("llm_call", stage="design", key="person", seconds=4.0, usage=old, error=None, **call)
    ws.audit("llm_call", stage="design", key="drug", seconds=1.0, usage={}, error="overloaded", **call)
    return cfg, ws


def test_build_report_writes_both_formats(full_ws):
    cfg, ws = full_ws
    md_path, html_path = build_report(cfg, ws)
    assert (md_path, html_path) == (ws.report_md, ws.report_html)
    md, html = md_path.read_text(), html_path.read_text()
    for i, title in enumerate(SECTIONS, start=1):
        assert f"## {i}. {title}" in md
        assert f'<span class="sn">{i}</span>{title}</h2>' in html
    for text in ("FAILED", "gpt-oss-120b", "v5.0 FIXTURE", "individuals", "first_name", "%d/%m/%Y",
                 "Sex code 9 probably means unknown", "Should care sites be created", "LOINC",
                 'column "x.unit" does not exist', "Haemoglobin", "isRequired.person.gender_concept_id",
                 "use_r_dqd", "source_daimon", "llm_calls/"):
        assert text in md, text
    html_text = html.replace("&#34;", '"').replace("&#39;", "'")
    for text in ("FAILED", "gpt-oss-120b", "Haemoglobin", 'column "x.unit" does not exist', "blocking"):
        assert text in html_text, text
    assert html.lstrip().lower().startswith("<!doctype html>")
    # self-contained: no scripts, stylesheets or remote assets
    assert "<script" not in html and "<link" not in html and "src=" not in html
    assert "prefers-color-scheme: dark" in html
    assert "No database connection was given" in md


def test_report_warns_that_it_lists_source_terms(full_ws):
    cfg, ws = full_ws
    md, html = (p.read_text() for p in build_report(cfg, ws))
    notice = "Share it only within your data-governance boundary."
    head = md.split("## 1. Summary")[0]
    assert "**Confidential.**" in head and "including rare ones, needed for mapping review" in head and notice in head
    assert notice in html.split('<section id="s1"')[0]
    # the full report keeps rare terms: reviewers need them
    assert "Mystery herb" in md and "Z999 (&lt;5)" in md and "Mystery herb" in html


def test_shareable_report_withholds_rare_source_terms(full_ws):
    cfg, ws = full_ws
    data = collect_report_data(cfg, ws, shareable=True)
    assert all(r["frequency"] != "<5" for r in data["mapping"]["review"]) and data["mapping"]["review_withheld"] == 1
    frequent = next(r for r in data["mapping"]["review"] if r["code"] == "PCM")
    assert frequent["name"] == "Paracetamol 500mg"
    assert data["vocab"]["coverage"][0]["unmatched"] == "J189 (97) +1 more"

    full_md, full_html = build_report(cfg, ws)
    md_path, html_path = build_report(cfg, ws, shareable=True)
    assert (md_path.name, html_path.name) == ("report.shareable.md", "report.shareable.html")
    assert full_md.read_text() != md_path.read_text() and "Mystery herb" in full_md.read_text()  # full copy kept
    md, html = md_path.read_text(), html_path.read_text()
    for text in ("Mystery herb", "herb", "Z999"):
        assert text not in md and text not in html, text
    assert "1 withheld: fewer than 5 people have them" in md and "1 withheld: fewer than 5 people have them" in html
    assert "**Shareable version.**" in md and "fewer than 5 different people" in md and "Shareable version" in html
    assert "data-governance boundary" not in md
    assert "Paracetamol 500mg" in md and "J189" in md  # frequent terms are still shown


def test_html_and_markdown_escape_untrusted_text(full_ws):
    cfg, ws = full_ws
    md_path, html_path = build_report(cfg, ws)
    html, md = html_path.read_text(), md_path.read_text()
    assert "<script" not in html
    assert "&lt;script&gt;alert(" in html
    assert "<script" not in md and "&lt;script&gt;" in md
    assert md_escape("a|b\nc") == "a\\|b c"


def test_verdict(full_ws):
    cfg, ws = full_ws
    data = collect_report_data(cfg, ws)
    assert data["verdict"] == "FAILED"
    assert any("ETL step" in r for r in data["verdict_reasons"])
    assert any("data-quality gate failed" in r for r in data["verdict_reasons"])

    _passing_run(ws)
    data = collect_report_data(cfg, ws)
    assert data["verdict"] == "PASSED", data["verdict_reasons"]
    assert "PASSED" in build_report(cfg, ws)[1].read_text()

    # a failed stage fails the run even if the last checks passed
    ws.mark("build", "failed", error="boom")
    assert collect_report_data(cfg, ws)["verdict"] == "FAILED"
    ws.mark("build", "done")

    # a stage waiting at a review gate means the results may be stale
    ws.mark("design", "awaiting_review")
    data = collect_report_data(cfg, ws)
    assert data["verdict"] == "INCOMPLETE" and data["verdict_reasons"] == ["stage 'design' is awaiting_review"]
    ws.mark("design", "done")

    # checks older than the latest ETL run do not count
    run = ws.load_json(ws.etl_run_json, ETLRunResult)
    ws.save_json(ws.etl_run_json, run.model_copy(update={"started_at": T0 + timedelta(hours=1)}))
    assert collect_report_data(cfg, ws)["verdict"] == "INCOMPLETE"


def test_sections_content(full_ws):
    cfg, ws = full_ws
    data = collect_report_data(cfg, ws)

    src = data["source"]
    assert (src["n_tables"], src["n_rows"], src["n_columns"]) == (2, 1400, 5)
    assert src["pii"] == [{"table": "individuals", "column": "first_name", "reason": "column name matches /name/"}]
    assert src["tables"][0]["grain"] == "one row per person"

    design = data["design"]
    assert design["n_mappings"] >= 5 and design["open_questions"]
    person = next(t for t in design["tables"] if t["target"] == "person")
    assert person["source"] == "individuals i" and "person_id 1" in person["kinds"]

    vocab = data["vocab"]
    assert vocab["n_missing"] == 1 and vocab["coverage"][0]["pct"] == pytest.approx(90.0)
    assert "Z999 (<5)" in vocab["coverage"][0]["unmatched"]

    mapping = data["mapping"]
    drug = next(v for v in mapping["vocabularies"] if v["source_vocabulary_id"] == "SRC_DRUG")
    assert (drug["terms"], drug["approved"], drug["unchecked"], drug["unmapped"], drug["suppressed"]) == (3, 1, 2, 1, 1)
    assert drug["records_mapped"] == 560 and drug["pct"] == pytest.approx(100 * 560 / 563)
    assert mapping["review_total"] == 3
    assert [r["status"] for r in mapping["review"]] == ["FLAGGED", "UNCHECKED", "UNCHECKED"]
    assert mapping["review"][-1]["frequency"] == "<5"  # small cell, never exact

    etl = data["etl"]
    assert etl["n_errors"] == 1 and etl["steps"][0]["retention"] == pytest.approx(99.5)

    dq = data["dq"]
    fatal = next(r for r in dq["by_severity"] if r["name"] == "fatal")
    conv = next(r for r in dq["by_severity"] if r["name"] == "convention")
    assert (fatal["failed"], conv["failed"], conv["error"], conv["not_applicable"], conv["passed"]) == (1, 1, 1, 1, 1)
    assert dq["by_severity"][-1]["total"] == 5
    assert {r["name"] for r in dq["by_category"]} >= {"Conformance", "Completeness", "Plausibility"}
    assert [f["blocking"] for f in dq["failed"]] == [True, False]
    assert dq["failed"][0]["pct"] == pytest.approx(100 * 4 / 398)

    repairs = data["repairs"]
    assert repairs["n_actions"] == 1 and repairs["iterations"][0]["actions"][0]["target"] == "person.gender_concept_id"
    assert [(e["iteration"], e["outcome"]) for e in repairs["events"]] == [(1, "done"), (2, "skipped")]

    llm = data["llm"]
    assert llm["totals"]["calls"] == 3 and llm["totals"]["input_tokens"] == 2000
    assert llm["totals"]["output_tokens"] == 400 and llm["totals"]["errors"] == 1
    assert [s["stage"] for s in llm["stages"]] == ["annotate", "design"]
    assert data["project"]["llm_used"] == ["openai_compatible / gpt-oss-120b"]

    timeline = data["timeline"]
    assert next(s for s in timeline["stages"] if s["stage"] == "build")["status"] == "done"
    assert next(s for s in timeline["stages"] if s["stage"] == "report")["status"] == "not run"
    reviews = {r["gate"]: r for r in data["reviews"]}
    assert (reviews["ETL design"]["state"], reviews["ETL design"]["by"], reviews["ETL design"]["note"]) == (
        "approved", "alice", "keys checked")
    assert reviews["ETL design"]["last_pass"] == "approved"

    steps = {s["text"].split(" ")[0]: s["done"] for s in data["next_steps"]}
    assert steps["Review"] is False and steps["Register"] is False


def test_empty_workspace_is_incomplete(tmp_path):
    cfg = _cfg(tmp_path)
    ws = Workspace(cfg.workdir)
    data = collect_report_data(cfg, ws)
    assert data["verdict"] == "INCOMPLETE"
    assert all(data[k] is None for k in ("source", "design", "vocab", "mapping", "etl", "dq", "repairs", "cdm"))
    md_path, html_path = build_report(cfg, ws)
    md, html = md_path.read_text(), html_path.read_text()
    assert "INCOMPLETE" in md and "INCOMPLETE" in html
    assert md.count("Not run") >= 8 and html.count("Not run") >= 8


def test_unreadable_artifacts_are_reported_not_fatal(tmp_path):
    cfg = _cfg(tmp_path)
    ws = Workspace(cfg.workdir)
    ws.dq_json.write_text("{not json")
    ws.spec_yaml.write_text("version: 1\ntable_mappings: nope\n")
    ws.audit_log.write_text('{"event": "llm_call", "stage": "design", "usage": {"input_tokens": 5}}\ngarbage\n')
    data = collect_report_data(cfg, ws)
    assert data["verdict"] == "INCOMPLETE"
    assert {p.split(":")[0] for p in data["problems"]} == {"dq_results.json", "etl_spec.yaml", "audit.jsonl"}
    assert data["llm"]["totals"]["input_tokens"] == 5
    md, html = (p.read_text() for p in build_report(cfg, ws))
    assert "Unreadable artifacts" in md and "Unreadable artifacts" in html


def test_fmt_pct_never_rounds_to_the_bounds():
    assert (fmt_pct(None), fmt_pct(0), fmt_pct(100.0), fmt_pct(42.04)) == ("—", "0.0%", "100.0%", "42.0%")
    assert fmt_pct(99.97) == ">99.9%" and fmt_pct(0.01) == "<0.1%"
    assert fmt_pct(99.999, 2) == ">99.99%"


def test_small_cell():
    assert small_cell(3, 5) == {"count": None, "display": "<5", "suppressed": True}
    assert small_cell(5, 5)["display"] == "5"
    assert small_cell(12345, 5)["display"] == "12,345"
    assert small_cell(0, 5)["display"] == "0"


@pytest.mark.postgres
def test_characterize_cdm_suppresses_small_cells(staged, tmp_path):
    conn, schemas, _ = staged
    cdm = qi(schemas.cdm)
    # 9 men born in the 1980s, 3 women born in the 1990s
    people = [(i, 8507, 1980 + i % 10) for i in range(1, 10)] + [(i, 8532, 1990 + i % 10) for i in range(10, 13)]
    for pid, gender, yob in people:
        execute(
            conn,
            f"INSERT INTO {cdm}.person (person_id, gender_concept_id, year_of_birth, race_concept_id, "
            "ethnicity_concept_id) VALUES (%s, %s, %s, 0, 0)",
            (pid, gender, yob),
        )
        execute(
            conn,
            f"INSERT INTO {cdm}.observation_period VALUES (%s, %s, DATE '2020-01-01', DATE '2020-01-01' + %s, 32817)",
            (pid, pid, pid * 10),
        )
    # 6 malaria, 2 pneumonia
    for i, concept in enumerate([2000001001] * 6 + [2000001002] * 2, start=1):
        execute(
            conn,
            f"INSERT INTO {cdm}.condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, "
            "condition_start_date, condition_type_concept_id) VALUES (%s, %s, %s, DATE '2021-03-01', 32817)",
            (i, i, concept),
        )

    out = characterize_cdm(conn, schemas, min_cell_count=5)
    assert out["errors"] == []
    counts = {r["table"]: r["display"] for r in out["record_counts"]}
    assert counts == {"person": "12", "condition_occurrence": "8", "observation_period": "12"}

    gender = {r["concept_name"]: r for r in out["gender"]}
    assert gender["MALE"]["display"] == "9" and gender["MALE"]["bar"] == 100.0
    assert gender["FEMALE"] == {
        "concept_id": 8532, "concept_name": "FEMALE", "count": None, "display": "<5", "suppressed": True, "bar": 0.0
    }
    decades = {r["decade"]: r["display"] for r in out["birth_decades"]}
    assert decades == {"1980s": "9", "1990s": "<5"}

    op = out["observation_period"]
    assert op["periods"] == "12" and op["median_days"] == 65 and not op["suppressed"]
    assert op["p10_days"] < op["median_days"] < op["p90_days"]

    top = {t["table"]: t["rows"] for t in out["top_concepts"]}
    assert set(top) == {"condition_occurrence"}
    assert [(r["concept_name"], r["display"]) for r in top["condition_occurrence"]] == [
        ("Malaria", "6"),
        ("Pneumonia", "<5"),
    ]
    assert out["vocabulary_version"] == "v5.0 FIXTURE"
    # the exact small counts (3 women, 2 pneumonia records) never appear
    assert '"count": 3' not in json.dumps(out) and '"count": 2' not in json.dumps(out)

    cfg = _cfg(tmp_path)
    ws = Workspace(cfg.workdir)
    md_path, html_path = build_report(cfg, ws, conn, schemas)
    md, html = md_path.read_text(), html_path.read_text()
    assert "Persons by gender" in html and "&lt;5" in html and 'class="bar"' in html
    assert "| FEMALE | 8532 | &lt;5 |" in md
    assert "v5.0 FIXTURE" in md  # vocabulary version falls back to the vocab schema


@pytest.mark.postgres
def test_characterize_cdm_withholds_small_distributions(pg):
    conn, schemas = pg
    from omop_agent.cdm.ddl import create_cdm_tables

    create_cdm_tables(conn, schemas, include_vocab=False)
    cdm = qi(schemas.cdm)
    for pid in (1, 2):
        execute(
            conn,
            f"INSERT INTO {cdm}.observation_period VALUES (%s, %s, DATE '2020-01-01', DATE '2021-01-01', 32817)",
            (pid, pid),
        )
    out = characterize_cdm(conn, schemas, min_cell_count=5)
    assert out["record_counts"] == [
        {"table": "observation_period", "count": None, "display": "<5", "suppressed": True, "bar": 0.0}
    ]
    assert out["observation_period"]["suppressed"] and out["observation_period"]["median_days"] is None
    assert out["gender"] == [] and out["vocabulary_version"] is None


def test_shareable_report_withholds_values_in_database_errors():
    from omop_agent.report.inspection import _redact_errors

    data = {
        "etl": {"steps": [{"error": 'null value in column "visit_end_date" violates not-null constraint '
                                    "DETAIL: Failing row contains (1, 2, 9202, 2019-04-22, KH000123)"}]},
        "verdict_reasons": ["stage 'build' failed: invalid input syntax for type date: \"31/02/1990\""],
        "mapping": {"rationale": 'kept "Hemoglobin"'},
    }
    out = _redact_errors(data)
    assert "KH000123" not in str(out) and "31/02/1990" not in str(out)
    assert out["mapping"]["rationale"] == 'kept "Hemoglobin"'  # only error fields are touched


def test_shareable_report_withholds_values_in_the_vocabulary_checks_errors():
    """Two of the vocabulary checks' issues end with the database's error (vocab/evaluate.py): the
    shareable copy, which viewers of the web app get, withholds its values and keeps the rest."""
    from omop_agent.report.inspection import _vocab_section

    ev = {"issues": [
        'drug_exposure.drug_concept_id: coverage query failed: invalid input syntax for type integer: "KH000123"',
        'Vocabulary tables could not be read in schema t_vocab: invalid input syntax for type date: "31/02/1990"',
        "condition_occurrence.condition_concept_id: 42.0% of 1,234 records (ICD10 codes from dx) map to a standard concept",
    ]}
    full, shared = _vocab_section(ev, 5), _vocab_section(ev, 5, shareable=True)
    assert "KH000123" in str(full["issues"]) and "31/02/1990" in str(full["issues"])
    assert "KH000123" not in str(shared["issues"]) and "31/02/1990" not in str(shared["issues"])
    assert shared["issues"][0].startswith("drug_exposure.drug_concept_id: coverage query failed: invalid input syntax")
    assert shared["issues"][1].startswith("Vocabulary tables could not be read in schema t_vocab: ")
    assert shared["issues"][2] == ev["issues"][2]  # an issue without an error keeps its numbers


def test_shareable_report_withholds_values_in_the_stage_timeline(full_ws):
    cfg, ws = full_ws
    ws.mark("vocab_map", "failed", error='invalid input syntax for type integer: "Wanjiku Otieno 0712345678"')
    for shareable in (False, True):
        timeline = str(collect_report_data(cfg, ws, shareable=shareable)["timeline"])
        assert ("Wanjiku" in timeline) is not shareable


def test_shareable_report_leaves_out_approvers_notes(full_ws):
    """An approver's note is free text, which can quote a source value: the full report keeps it,
    the shareable copy (both files) does not."""
    from omop_agent.approvals import record_approval

    cfg, ws = full_ws
    record_approval(ws, "design", "alice", note="checked row of Wanjiku Otieno")
    full = [p.read_text() for p in build_report(cfg, ws)]
    share = [p.read_text() for p in build_report(cfg, ws, shareable=True)]
    assert all("Wanjiku" in t for t in full)
    assert all("Wanjiku" not in t and "alice" in t for t in share)  # who approved stays


def test_report_counts_only_mappings_that_reach_the_cdm():
    from omop_agent.models import MappingDecision
    from omop_agent.report.inspection import _mapping_row

    def d(code, status, target, n):
        return MappingDecision(source_vocabulary_id="SRC", source_code=code, source_name=code, frequency=n, people=n,
                               target_concept_id=target, status=status)

    ds = [d("a", "APPROVED", 1, 100), d("b", "UNCHECKED", 2, 50), d("c", "FLAGGED", 3, 30), d("e", "REJECTED", 4, 20)]
    assert _mapping_row("SRC", ds)["records_mapped"] == 150
    assert _mapping_row("SRC", ds, include_unchecked=False)["records_mapped"] == 100


def _with_steps(ws: Workspace, *steps: TableLoadResult) -> None:
    run = ws.load_json(ws.etl_run_json, ETLRunResult)
    run.steps += list(steps)
    ws.save_json(ws.etl_run_json, run)


def test_steps_that_do_not_block_are_listed_apart(full_ws):
    cfg, ws = full_ws
    _passing_run(ws)
    era = TableLoadResult(target_table="drug_era", step="19_drug_era", kind="derived", blocking=False,
                          error="permission denied for table concept_ancestor")
    route = TableLoadResult(target_table="measurement", step="14_route_measurement", kind="route", blocking=False,
                            error="statement timeout")
    _with_steps(ws, route, era)
    data = collect_report_data(cfg, ws)
    # the gate passes when only steps that do not block the build failed: so does the verdict
    assert data["verdict"] == "PASSED", data["verdict_reasons"]
    assert "1 of 3 ETL steps completed without error; the 2 that failed do not block the build" in data[
        "verdict_reasons"]
    assert data["verdict_notes"] == [
        "14_route_measurement failed without failing the build: the measurement records whose concept belongs to "
        "another domain stay where they were loaded (see the ETL run)",
        "19_drug_era failed without failing the build: drug_era was not built (see the ETL run)"]
    assert (data["etl"]["n_errors"], data["etl"]["n_blocking_errors"]) == (2, 0)
    # a person is asked to fix them, though the build passed
    fix = [s for s in data["next_steps"] if s["text"].startswith("Fix the")]
    assert [s["text"][:72] for s in fix] == ["Fix the cause of the 2 ETL step(s) that failed without failing the build"]
    assert not fix[0]["done"]
    md, html = render_markdown(data), render_html(data)
    assert "> **Steps that failed without failing the build:** 14_route_measurement failed" in md
    assert "2 error(s) (2 in steps that do not block the build)" in md
    assert "**ERROR (not blocking)** permission denied for table concept_ancestor" in md
    assert "<strong>Steps that failed without failing the build.</strong>" in html
    assert 'class="warned"' in html and "error, not blocking" in html

    # the checks of an era table whose step failed fail for that reason, not because of its records
    dq = ws.load_json(ws.dq_json, DQReport)
    dq.results.append(_check("measurePersonCompleteness", "drug_era", check_level="TABLE", severity="convention",
                             failed=True, num_violated_rows=400, num_denominator_rows=400))
    ws.save_json(ws.dq_json, dq)
    data = collect_report_data(cfg, ws)
    assert [(g["table"], g["not_built"]) for g in data["dq"]["derived_failed"]] == [
        ("drug_era", "step 19_drug_era failed")]
    md, html = render_markdown(data), render_html(data)
    assert "**Failed checks of drug_era (not built: step 19_drug_era failed)**" in md
    assert "drug_era was not built (step 19_drug_era failed; see the ETL run), so its checks fail for that reason." in md
    assert "The eras follow" not in md and "These checks are never sent to the repair agent." in md
    assert "not built: step 19_drug_era failed" in html and "The eras follow" not in html

    # a blocking error fails the verdict; the others are still listed apart
    _with_steps(ws, TableLoadResult(target_table="death", step="10_death", kind="insert", error="boom"))
    data = collect_report_data(cfg, ws)
    assert data["verdict"] == "FAILED" and data["verdict_reasons"][0] == "1 ETL step(s) errored: 10_death"
    assert len(data["verdict_notes"]) == 2
    assert any(s["text"].startswith("Fix the 1 ETL step error(s)") for s in data["next_steps"])

    # steps skipped because a step they require failed are not counted as completed
    _passing_run(ws)
    _with_steps(
        ws,
        TableLoadResult(target_table="route_prepare", step="11_route_prepare", kind="route", blocking=False,
                        error="boom"),
        *[TableLoadResult(target_table=t, step=f"{n}_route_{t}", kind="route", blocking=False,
                          skipped="step route_prepare failed")
          for n, t in ((12, "condition_occurrence"), (13, "drug_exposure"), (14, "measurement"))],
    )
    data = collect_report_data(cfg, ws)
    assert data["verdict"] == "PASSED"
    assert data["verdict_reasons"][1] == (
        "1 of 5 ETL steps completed without error; 1 failed and 3 were skipped because of it, and none of these "
        "steps blocks the build")
    _passing_run(ws)
    _with_steps(ws, era)
    data = collect_report_data(cfg, ws)
    assert data["verdict_reasons"][1] == (
        "1 of 2 ETL steps completed without error; the one that failed does not block the build")


def test_values_not_loaded_as_written(full_ws):
    from omop_agent.report.inspection import _etl_section

    cfg, ws = full_ws
    _passing_run(ws)
    _with_steps(
        ws,
        TableLoadResult(target_table="person", step="03_person_2", kind="insert", rows_inserted=10, source_rows=12,
                        value_counts={"invalid": {"birth_datetime": 3}, "imputed": {"birth_datetime": 40},
                                      "required_null": {"year_of_birth": 2}, "row": {"dropped": 2}}),
        TableLoadResult(target_table="visit_occurrence", step="05_visit_occurrence", kind="insert", rows_inserted=5,
                        value_counts={"defaulted": {"visit_end_date": 7}, "invalid": {"where": 1},
                                      "offset_ignored": {"visit_start_datetime": 9}, "offset_converted": {}}),
        TableLoadResult(target_table="measurement", step="09_measurement", kind="insert", error="x",
                        value_counts={"invalid": {"value_as_number": 4}}),
    )
    run = ws.load_json(ws.etl_run_json, ETLRunResult)
    rows = _etl_section(run)["value_rows"]
    # per table and field in the CDM's field order (the filter first), the steps that failed left out
    assert [(r["table"], r["field"], r["step"]) for r in rows] == [
        ("person", "year_of_birth", "person_2"), ("person", "birth_datetime", "person_2"),
        ("visit_occurrence", "(filter)", ""), ("visit_occurrence", "visit_start_datetime", ""),
        ("visit_occurrence", "visit_end_date", "")]
    assert (rows[0]["required_null"], rows[1]["invalid"], rows[1]["imputed"], rows[1]["defaulted"]) == (
        "2", "3", "40", "")
    assert (rows[3]["offset_ignored"], rows[4]["defaulted"]) == ("9", "7")
    shared = _etl_section(run, 5, shareable=True)["value_rows"]
    assert (shared[0]["required_null"], shared[1]["invalid"], shared[1]["imputed"], shared[3]["offset_ignored"]) == (
        "<5", "<5", "40", "9")

    md, html = (p.read_text() for p in build_report(cfg, ws))
    assert "**Values not loaded as written**" in md
    assert "| person.birth_datetime | person_2 | 3 | 40 |  |  |  |  |  |" in md
    assert "| visit_occurrence.(filter) |  | 1 |" in md
    assert "<h3>Values not loaded as written</h3>" in html and "<code>person.birth_datetime</code>" in html
    md, _ = (p.read_text() for p in build_report(cfg, ws, shareable=True))
    assert "| person.birth_datetime | person_2 | &lt;5 | 40 |" in md and 'Counts below 5 are shown as "&lt;5"' in md


def test_reading_the_values(full_ws):
    cfg, ws = full_ws
    k = 5
    ws.save_json(ws.profile_json, counted(SourceProfile(source_type="csv", generated_at=T0, min_cell_count=k, tables=[
        TableProfile(name="individuals", n_rows=400, columns=[
            _col("dob", inferred_type="date", date_format="%d/%m/%Y",
                 value_shapes=[ValueFreq(value="99/99/9999", count=380)], n_nonconforming=12,
                 nonconforming_shapes=[ValueFreq(value="99-99-99", count=12)], n_partial_dates=3, n_na_markers=7),
            _col("submitted", inferred_type="datetime", date_format="%Y-%m-%dT%H:%M:%S%z",
                 tz_offsets=[ValueFreq(value="+03:00", count=50)], n_rare_offsets=2,
                 format_notes=["most values carry +03:00"]),
            _col("hh_id", value_shapes=[ValueFreq(value="AA99999", count=400)]),  # its shape alone: profile.md
            _col("first_name", is_pii=True, n_na_markers=9),  # identifiers: counts in the profile only
        ])])))
    data = collect_report_data(cfg, ws)
    assert data["source"]["reading"] == [
        {"table": "individuals", "column": "dob", "type": "date", "format": "%d/%m/%Y", "shapes": "99/99/9999 ×380",
         "nonconforming": "12", "nonconforming_shapes": "99-99-99 ×12", "partial": "<5", "offsets": "",
         "na_markers": "7", "notes": ""},
        {"table": "individuals", "column": "submitted", "type": "datetime", "format": "%Y-%m-%dT%H:%M:%S%z",
         "shapes": "", "nonconforming": "", "nonconforming_shapes": "", "partial": "", "na_markers": "",
         "offsets": "+03:00 ×50, <5 with rarer offsets", "notes": "most values carry +03:00"}]
    md, html = render_markdown(data), render_html(data)
    assert ("| individuals.dob | date | %d/%m/%Y | 99/99/9999 ×380 | 12 | 99-99-99 ×12 | &lt;5 |  | 7 |  |") in md
    assert "+03:00 ×50, &lt;5 with rarer offsets" in md and "<h3>Reading the values</h3>" in html
    assert "hh_id" not in md.split("**Reading the values**")[1].split("**Notes and questions")[0]
    # a threshold raised after profiling applies at once, as in what the model sees (privacy.llm_view)
    strict = cfg.model_copy(update={"privacy": cfg.privacy.model_copy(update={"min_cell_count": 30})})
    source = collect_report_data(strict, ws, shareable=True)["source"]
    assert source["min_cell_count"] == 30
    dob, submitted = source["reading"]
    assert (dob["shapes"], dob["nonconforming"], dob["nonconforming_shapes"], dob["na_markers"]) == (
        "99/99/9999 ×380", "<30", "", "<30")
    assert submitted["offsets"] == "+03:00 ×50, <30 with rarer offsets"
    shared = render_markdown(collect_report_data(strict, ws, shareable=True))
    assert 'Counts below 30 are shown as "&lt;30"' in shared
    assert "| individuals.dob | date | %d/%m/%Y | 99/99/9999 ×380 | &lt;30 |  | &lt;30 |  | &lt;30 |  |" in shared


def test_design_section_says_what_the_build_does(full_ws):
    from omop_agent.design.render import ONE_ROW_PER_KEY_TEXT, routing_text

    cfg, ws = full_ws
    data = collect_report_data(cfg, ws)
    rules = data["design"]["rules"]
    assert [r["label"] for r in rules] == ["One row per key", "Observation periods", "Routing by domain", "Eras"]
    assert rules[0]["text"] == ONE_ROW_PER_KEY_TEXT
    md, html = render_markdown(data), render_html(data)
    assert "What the build does beyond the mappings:" in md
    assert "- Observation periods: loaded by a table mapping, one row per episode; the build merges" in md
    assert "<dt>Routing by domain</dt><dd>after loading, every condition_occurrence" in html
    spec = ws.load_yaml(ws.spec_yaml, ETLSpec)
    persons_only = spec.model_copy(update={"table_mappings": [spec.mapping_for("person")]})
    assert routing_text(persons_only).startswith("on, but the spec loads none of the tables records are moved from")
    assert routing_text(spec.model_copy(update={"route_by_domain": False})).startswith("off (route_by_domain: false)")


def test_etl_rows_say_what_each_kind_of_step_did():
    from omop_agent.report.inspection import _etl_section

    run = ETLRunResult(started_at=T0, steps=[
        TableLoadResult(target_table="person_map", step="01_person_map", kind="id_map", rows_inserted=40),
        TableLoadResult(target_table="visit_map_prune", step="06_visit_map_prune", kind="prune", rows_inserted=3),
        TableLoadResult(target_table="route_prepare", step="11_route_prepare", kind="route", blocking=False,
                        rows_inserted=6),
        TableLoadResult(target_table="measurement", step="14_route_measurement", kind="route", blocking=False,
                        skipped="requires route_prepare, which failed"),
        TableLoadResult(target_table="observation_period", step="15_observation_period", kind="derived",
                        rows_inserted=9),
        TableLoadResult(target_table="drug_era", step="19_drug_era", kind="derived", blocking=False, rows_inserted=7),
    ])
    steps = _etl_section(run)["steps"]
    assert [s["table"] for s in steps] == ["person_map", "visit_map", "id_high_water", "measurement",
                                           "observation_period", "drug_era"]
    assert [s["rows"] for s in steps] == [None, None, None, None, 9, 7]
    assert [s["id_keys"] for s in steps] == ["40 new keys", "3 keys retired", "", "", "", ""]
    assert [s["derived"] for s in steps] == ["", "", "", "", "derived from each person's first and last record",
                                             "derived from drug_exposure"]
    assert steps[3]["skipped"] == "requires route_prepare, which failed" and steps[3]["retention"] is None
    assert _etl_section(run, 5, shareable=True)["steps"][1]["id_keys"] == "<5 keys retired"
    md = render_markdown({**_minimal_data(), "etl": _etl_section(run)})
    assert "| 14_route_measurement | measurement | — | — | — |  |  | 0.0 s | skipped: requires route_prepare, which failed |" in md
    assert "| 19_drug_era | drug_era | 7 | — | — | derived from drug_exposure |" in md


def _minimal_data() -> dict:
    """The report data of an empty workspace, to render one section."""
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        cfg = _cfg(Path(d))
        return collect_report_data(cfg, Workspace(cfg.workdir))


def test_report_says_when_an_older_version_built_the_cdm(full_ws):
    """After an update and before a rebuild, the CDM lacks this version's build behaviours that the
    design section lists: the report says so (an older etl_run.json: steps without a kind)."""
    cfg, ws = full_ws
    run = ws.load_json(ws.etl_run_json, ETLRunResult)
    assert run.steps and all(s.kind is None for s in run.steps)
    data = collect_report_data(cfg, ws)
    assert data["older_build"].startswith("The CDM was built by an earlier version of omop-agent")
    assert "**Built by an earlier version:** The CDM was built" in render_markdown(data)
    assert "<strong>Built by an earlier version.</strong>" in render_html(data)
    ws.save_json(ws.etl_run_json, run.model_copy(update={
        "steps": [s.model_copy(update={"kind": "insert"}) for s in run.steps]}))
    data = collect_report_data(cfg, ws)
    assert data["older_build"] == "" and "Built by an earlier version" not in render_markdown(data)


def test_the_shareable_report_reads_an_error_an_earlier_version_cut_without_a_mark_as_cut(full_ws):
    """Earlier versions stored errors cut with a bare slice: what follows a value is then a cut."""
    cfg, ws = full_ws
    dq = json.loads(ws.dq_json.read_text())  # an earlier version's blocking failure: the step error cut at 300
    error = 'invalid input syntax for type integer: "5" Zyxq Jane ' + "y" * 3000
    dq["blocking_failures"] = [f"etlStepError.person (step 3): {error[:300]}"]
    ws.dq_json.write_text(json.dumps(dq))
    assert "Zyxq" not in json.dumps(collect_report_data(cfg, ws, shareable=True))
    assert "Zyxq" in json.dumps(collect_report_data(cfg, ws))  # the full report keeps it


@pytest.mark.parametrize("label", ["Détail :", "Détail\xa0:", "Подробности:", "詳細:"])
def test_the_shareable_report_reads_an_earlier_versions_r_summary_as_cut(full_ws, label):
    """Earlier versions joined R's lines with spaces: a translated field label then no longer starts a line."""
    cfg, ws = full_ws
    dq = json.loads(ws.dq_json.read_text())
    summary = f"Error in .jcall: ERROR: null value violates not-null constraint {label} (Zyxq Jane)"
    dq["blocking_failures"] = [f"officialDqdRun.cdm: the R run failed: {summary}"]
    ws.dq_json.write_text(json.dumps(dq))
    assert len(dq["blocking_failures"][0]) < 200
    assert "Zyxq" not in json.dumps(collect_report_data(cfg, ws, shareable=True))
    assert "Zyxq" in json.dumps(collect_report_data(cfg, ws))


def test_the_shareable_report_finds_field_labels_after_a_translated_severity(full_ws):
    """A server in another language names the severity in it; the driver's exception comes first."""
    cfg, ws = full_ws
    dq = json.loads(ws.dq_json.read_text())
    dq["blocking_failures"] = ["officialDqdRun.cdm: the R run failed: Error executing SQL: org.postgresql.util."
                               "PSQLException: ОШИБКА: домен d не допускает значения null Подробности: Zyxq Jane"]
    ws.dq_json.write_text(json.dumps(dq))
    assert "Zyxq" not in json.dumps(collect_report_data(cfg, ws, shareable=True))


def test_the_shareable_report_reads_a_stored_r_summary_as_cut(full_ws):
    """A server in another language writes no "ERROR:", so no field line is found: what follows the
    last quoted name is withheld as after a cut."""
    cfg, ws = full_ws
    dq = json.loads(ws.dq_json.read_text())
    dq["blocking_failures"] = ['officialDqdRun.cdm: the R run failed: Error in executeSql: ОШИБКА: column "person_id" Zyxq Jane']
    ws.dq_json.write_text(json.dumps(dq))
    assert "Zyxq" not in json.dumps(collect_report_data(cfg, ws, shareable=True))
    assert "Zyxq" in json.dumps(collect_report_data(cfg, ws))


def test_joined_field_labels_are_found_in_linear_time():
    import time

    from omop_agent.quality.repair import split_joined_fields

    for run in ("\u200b" * 20000, "\u200b " * 10000, " " * 20000):
        started = time.perf_counter()
        split_joined_fields(f"ERROR: x{run}y")  # a run with no label after it is tried from each start
        assert time.perf_counter() - started < 1, repr(run[:2])


@pytest.mark.parametrize("error", [
    "java.sql.BatchUpdateException: Batch entry 0 INSERT INTO t VALUES (1) was aborted: ОШИБКА: повторяющееся "
    "значение ключа нарушает ограничение уникальности \"t_pkey\" Подробности: Ключ \"(id)=(Zyxq)\" уже существует.",
    "java.sql.SQLException: ОШИБКА: значение не умещается Подробности: строка (1, Zyxq).",
    "java.sql.SQLException: ERREUR: la valeur est trop longue Détail : la ligne (1, Zyxq).",
])
def test_the_shareable_report_finds_field_labels_after_any_java_exception(full_ws, error):
    cfg, ws = full_ws
    dq = json.loads(ws.dq_json.read_text())
    dq["blocking_failures"] = [f"officialDqdRun.cdm: the R run failed: Error in executeSql: {error}"]
    ws.dq_json.write_text(json.dumps(dq))
    shown = collect_report_data(cfg, ws, shareable=True)["dq"]["blocking_failures"][0]
    assert "Zyxq" not in shown, shown


def test_the_shareable_report_keeps_an_earlier_versions_r_summary_without_fields(full_ws):
    cfg, ws = full_ws
    dq = json.loads(ws.dq_json.read_text())
    summary = 'the R run failed: Error in executeSql: ERROR: relation "person" does not exist'
    dq["blocking_failures"] = [f"officialDqdRun.cdm: {summary}"]
    ws.dq_json.write_text(json.dumps(dq))
    assert summary in collect_report_data(cfg, ws, shareable=True)["dq"]["blocking_failures"][0]


def test_the_shareable_report_names_an_unreadable_artifact_without_its_contents(full_ws):
    """A stored file that fails to load is named with its error type; the parser's message, which
    can quote the file's contents, stays in the full report."""
    cfg, ws = full_ws
    ws.dq_json.write_text(json.dumps({"run_at": "2026-01-01T00:00:00Z", "engine": "builtin", "passed": False,
                                      "results": [{"check_name": "x", "error": 'syntax: "Zyxq Jane" and Zyxq Jane'}]}))
    shared = collect_report_data(cfg, ws, shareable=True)["problems"]
    assert any(p.startswith("dq_results.json: ValidationError") for p in shared), shared
    assert "Zyxq" not in json.dumps(shared), shared
    assert "Zyxq" in json.dumps(collect_report_data(cfg, ws)["problems"])  # the full report keeps it


def test_every_scrolling_table_of_the_report_is_a_named_region_with_its_own_name(full_ws):
    """Rendered (loops included): a table that scrolls is a focusable region, and no two share a name."""
    from html.parser import HTMLParser

    cfg, ws = full_ws
    for shareable in (False, True):
        _, html_path = build_report(cfg, ws, shareable=shareable)
        boxes: list[dict] = []

        class P(HTMLParser):
            def handle_starttag(self, tag, attrs):
                a = dict(attrs)
                if "tw" in (a.get("class") or "").split():
                    boxes.append(a)

        P().feed(html_path.read_text())
        assert len(boxes) >= 10, len(boxes)
        assert all(b.get("role") == "region" and b.get("tabindex") == "0" for b in boxes)
        names = [(b.get("aria-label") or "").strip() for b in boxes]
        assert all(names), names
        assert len(names) == len(set(names)), sorted(n for n in names if names.count(n) > 1)


def test_the_repair_log_shows_edits_that_were_not_applied(full_ws):
    """An edit recorded as reverted (dropped after its agent run, undone, or not kept after a stop)
    is shown as not applied and is not counted as a change; a dropped round is listed as a run that
    applied nothing, in both report formats."""
    from omop_agent.models import RepairAction
    from omop_agent.report.inspection import build_report

    cfg, ws = full_ws
    kept = RepairAction(iteration=1, target_table="person", target_field="gender_concept_id", change="kept change",
                        rationale="r", trigger="t")
    gone = RepairAction(iteration=2, target_table="visit_occurrence", target_field="visit_start_date",
                        change="dropped change", rationale="because of dropped change", trigger="t",
                        reverted=True)
    ws.save_json(ws.repairs_json, [kept, gone])
    ws.audit("repair", iteration=1, actions=1, changes=["person.gender_concept_id: kept change"], trigger="t",
             summary="the model's own words on its run")
    ws.audit("repair_edits_dropped", iteration=2, edits=1, tables=["visit_occurrence"],
             refused=[{"table": "visit_occurrence", "check": "dry run"}])
    ws.audit("repair", iteration=2, actions=0, dropped=1, changes=[], trigger="t", summary="s: dropped change")
    repairs = collect_report_data(cfg, ws)["repairs"]
    assert repairs["n_actions"] == 1
    changes = [a["change"] for it in repairs["iterations"] for a in it["actions"]]
    assert changes == ["kept change", "not applied: dropped change"]
    dropped = repairs["events"][-2:]  # the two events written above
    assert [e["outcome"] for e in dropped] == ["undone", "done"]
    assert "not applied" in dropped[0]["detail"] and "visit_occurrence" in dropped[0]["detail"]
    assert "1 not applied" in dropped[1]["detail"]
    assert any("own words" in e["detail"] for e in repairs["events"])  # the full copy keeps the summary
    for path in build_report(cfg, ws):
        assert "not applied: dropped change" in path.read_text(), path
    # the shareable report says where each edit was and whether it was applied, without the expression
    # the model wrote or the rationale, which can repeat it
    shared = collect_report_data(cfg, ws, shareable=True)["repairs"]
    assert [a["change"] for it in shared["iterations"] for a in it["actions"]] == ["applied", "not applied"]
    assert [a["rationale"] for it in shared["iterations"] for a in it["actions"]] == ["", ""]
    # nor the model's summary of any run, which is its own free text
    runs = [e["detail"] for e in shared["events"] if e["outcome"] == "done"]
    assert len(runs) >= 2 and all("change(s)" in d and ": " not in d for d in runs), runs
    assert not any("own words" in e["detail"] for e in shared["events"]), shared["events"]
    for path in build_report(cfg, ws, shareable=True):
        text = path.read_text()
        assert "dropped change" not in text and "kept change" not in text, path
        assert "own words" not in text, path


def test_the_repair_log_shows_a_check_that_took_too_long(full_ws):
    """A repair loop that ended because a check took too long is listed as a stop, with the error's
    type only, in both report formats."""
    cfg, ws = full_ws
    ws.audit("repair_check_timed_out", iteration=1, check="count_records", error="QueryCanceled")
    for shareable in (False, True):
        (event,) = [e for e in collect_report_data(cfg, ws, shareable=shareable)["repairs"]["events"]
                    if "took too long" in e["detail"]]
        assert event["outcome"] == "stopped" and event["detail"].startswith("stopped:"), event
        assert "not kept" in event["detail"] and "repair loop ended" in event["detail"], event


def test_the_repair_log_tells_a_run_stop_from_a_failed_dry_run(full_ws):
    """A run stopped during the agent run, a run stopped by the dry run after it, and a dry run that
    failed otherwise are each listed by what followed, with the error's type only, in both report
    formats."""
    cfg, ws = full_ws
    ws.audit("repair_stopped", iteration=91, error="the database could not run the check of this edit "
             "(OperationalError); this is not a problem of the spec", error_type="OperationalError", trigger="t")
    ws.audit("repair_dry_run_failed", iteration=92, error="InsufficientPrivilege", raised="ToolStopped")
    ws.audit("repair_dry_run_failed", iteration=93, error="RuntimeError", raised="RuntimeError")
    # records written before ``error_type`` and ``raised`` existed, and a failure after the repair stopped
    ws.audit("repair_stopped", iteration=94, error="the database could not run the check of this edit "
             "(OperationalError); this is not a problem of the spec", trigger="t")
    ws.audit("repair_dry_run_failed", iteration=95, error="InsufficientPrivilege")
    ws.audit("repair_stopped_after_error", iteration=96, error="OSError")
    for shareable in (False, True):
        events = {e["iteration"]: e for e in collect_report_data(cfg, ws, shareable=shareable)["repairs"]["events"]
                  if e["iteration"] in (91, 92, 93, 94, 95, 96)}
        assert events[94]["outcome"] == "stopped" and events[94]["detail"].startswith("stopped: the run was stopped;")
        assert events[95]["outcome"] == "stopped", events
        assert events[95]["detail"].startswith("stopped: the dry run after the agent run failed (InsufficientPrivilege);")
        assert events[96]["outcome"] == "stopped", events
        assert events[96]["detail"].startswith("stopped: the agent run failed after the repair stopped (OSError);")
        assert "repair loop ended" in events[96]["detail"], events
        assert events[91]["outcome"] == "stopped", events
        assert events[91]["detail"].startswith("stopped: the run was stopped (OperationalError);"), events
        assert events[92]["outcome"] == "stopped", events
        assert events[92]["detail"].startswith("stopped: the run was stopped (InsufficientPrivilege);"), events
        assert events[93]["outcome"] == "failed", events
        assert events[93]["detail"].startswith("failed: the dry run after the agent run failed (RuntimeError);"), events
        for i, e in events.items():
            assert "not kept" in e["detail"], e
            assert ("repair loop ended" in e["detail"]) == (i == 96), e


def test_shareable_report_shows_model_errors_by_type_only(full_ws):
    """A model server's error message can quote the request it rejected: in the shareable report
    (both files, by the real builder) every field built from a model error shows the error's type
    and a fixed sentence, for records written now and records of earlier versions (no type). The
    full report keeps every message, so each seed is shown to reach its sink. A stage that a database
    error failed is shown the same way. Fails if any one of the guards in ``_withhold_model_errors`` is removed."""
    from omop_agent.report.inspection import MODEL_ERROR_WITHHELD

    cfg, ws = full_ws
    seeds = {
        # state.json: a stage failed by a model error (here wrapped, as the design stage wraps one)
        "stage": "SENTstagemodel1",
        # state.json: a failed stage recorded by an earlier version (no error type)
        "older stage": "SENTstageolder2",
        # audit.jsonl: repair_error (an LLMError's text) and repair_skipped (an LLMUnavailable's)
        "repair_error": "SENTrepairerror3",
        "repair_skipped": "SENTrepairskip4",
        # audit.jsonl: a model call that failed, with its type and as an earlier version wrote it
        "llm_call": "SENTllmcall5",
        "older llm_call": "SENTllmolder6",
        # state.json: the quality stage, failed by a model error during the repair loop
        "quality stage": "SENTquality8",
        # audit.jsonl: the summary of a repair run the model failed part-way
        "repair summary": "SENTsummary9",
    }
    ws.mark("design", "failed", error=f"Designing the ETL needs an LLM ({seeds['stage']} design/plan: the model "
            "server answered HTTP 400)", error_type="LLMUnavailable", model_error=True)
    ws.mark("vocab_map", "failed", error=f"vocab_map/batch:1: {seeds['older stage']} the model server answered "
            "HTTP 400")
    ws.audit("repair_error", iteration=3, error=f"repair/iteration:3: {seeds['repair_error']} the model server "
             "answered HTTP 400")
    ws.audit("repair_skipped", iteration=4, reason=f"repair/iteration:4: {seeds['repair_skipped']} could not "
             "connect", trigger="etl:person")
    ws.audit("llm_call", stage="design", key="death", seconds=1.0, usage={}, error_type="LLMError",
             error=f"design/death: {seeds['llm_call']} the model server answered HTTP 400", provider="x", model="y")
    ws.audit("llm_call", stage="design", key="visit", seconds=1.0, usage={},
             error=f"design/visit: {seeds['older llm_call']} the model server answered HTTP 400", provider="x",
             model="y")
    ws.mark("quality", "failed", error=f"{seeds['quality stage']} the model server refused the credentials",
            error_type="LLMCredentialsRefused", model_error=True)
    ws.audit("repair", iteration=5, actions=0, trigger="etl:person",
             summary=f"(the repair agent stopped with an error: {seeds['repair summary']} HTTP 400)")
    # a database error recorded now
    ws.mark("build", "failed", error='invalid input syntax for type integer: "SENTdbvalue7"', error_type="DataError",
            model_error=False)

    full = [p.read_text() for p in build_report(cfg, ws)]
    share = [p.read_text() for p in build_report(cfg, ws, shareable=True)]
    not_reached = sorted({name for name, s in seeds.items() for t in full if s not in t})
    leaked = sorted({name for name, s in seeds.items() for t in share if s in t})
    assert not not_reached, not_reached
    assert not leaked, leaked
    for text in share:
        assert f"LLMUnavailable: {MODEL_ERROR_WITHHELD}" in text  # the stage, in the timeline and the verdict
        assert f"error: {MODEL_ERROR_WITHHELD}" in text  # the stage an earlier version recorded
        assert f"LLMCredentialsRefused: {MODEL_ERROR_WITHHELD}" in text  # the quality stage
        assert f"error: LLMError: {MODEL_ERROR_WITHHELD}" in text  # repair_error
        assert f"skipped: LLMUnavailable: {MODEL_ERROR_WITHHELD}" in text  # repair_skipped
        assert f"LLMError: {MODEL_ERROR_WITHHELD}" in text  # the model call with its type
        assert f"model error: {MODEL_ERROR_WITHHELD}" in text  # the model call an earlier version recorded
        assert f"DataError: {MODEL_ERROR_WITHHELD}" in text and "SENTdbvalue7" not in text
    for text in full:  # the full report is as it was: the new fields are not shown
        assert "SENTdbvalue7" in text and "model_error" not in text and "error_type" not in text


def test_shareable_report_keeps_to_the_known_fields_of_a_stage_and_a_type_name(full_ws):
    """What a stage record holds besides its known fields, and an error type that is not a type's
    name, stay out of the shareable report; an audit line whose event is not a name is skipped as
    unreadable, in both reports, instead of stopping the report."""
    cfg, ws = full_ws
    ws.mark("design", "failed", error="Designing the ETL needs an LLM", error_type="LLMError SENTlabel1",
            model_error=True)
    ws.mark("build", "failed", error="a database error", error_type="DataError", model_error=False,
            detail="SENTextra2")
    with ws.audit_log.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"event": ["repair_error"], "error": "SENTlist3"}) + "\n")
    full = [p.read_text() for p in build_report(cfg, ws)]
    share = [p.read_text() for p in build_report(cfg, ws, shareable=True)]
    for text in share:
        assert "SENTlabel1" not in text and "SENTextra2" not in text and "SENTlist3" not in text
        assert "model error: its message is left out of this copy" in text
    assert all("SENTextra2" in text for text in full)  # the full report shows the record as before
    assert all("unreadable line(s) skipped" in text for text in full + share)


def test_shareable_data_keeps_an_events_error_type_only_when_it_is_a_types_name():
    from omop_agent.report.inspection import _withhold_model_errors

    _, events = _withhold_model_errors({}, [
        {"event": "llm_call", "error": "SENT-1", "error_type": "LLMError SENT-2"},
        {"event": "llm_call", "error": "SENT-3", "error_type": "LLMUnavailable"},
        {"event": "repair_stopped", "iteration": 1, "error_type": "ToolStopped SENT-4"},
        # events whose `error` holds a type only (`_repair_events`)
        {"event": "repair_check_timed_out", "check": "c", "error": "QueryCanceled SENT-5"},
        {"event": "repair_stopped_after_error", "iteration": 1, "error": "LLMError SENT-6"},
        {"event": "repair_dry_run_failed", "iteration": 1, "error": "DataError SENT-7"},
        {"event": "repair_dry_run_failed", "iteration": 2, "error": "DataError"},
    ])
    assert "SENT" not in json.dumps(events), events
    assert events[1]["error_type"] == "LLMUnavailable" and events[2]["error_type"] == "error"
    assert events[-1]["error"] == "DataError"
