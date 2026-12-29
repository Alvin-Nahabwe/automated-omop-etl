"""Quality stage: built-in DQD checks and the gate, the R DQD bridge, and the repair agent."""

from __future__ import annotations

import copy
import inspect
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

import pydantic
import pytest
import yaml

from conftest import complete_profile, counted, person_links
from omop_agent.config import PrivacyConfig, ProjectConfig
from omop_agent.db import execute, qi, scalar
from omop_agent.llm.base import NullLLM, ToolStopped
from omop_agent.llm.replay import ReplayLLM, save_recording
from omop_agent.models import (
    CheckResult,
    ColumnProfile,
    DQReport,
    ETLRunResult,
    ETLSpec,
    SourceProfile,
    TableLoadResult,
    TableProfile,
)
from omop_agent.quality import dqd_r
from omop_agent.quality import repair
from omop_agent.quality.counting import about
from omop_agent.quality.checks import (
    etl_checks,
    gate,
    is_listed_check,
    repairable,
    run_builtin_checks,
    translate_sqlrender,
)
from omop_agent.quality.repair import (
    RepairState,
    build_repair_prompt,
    build_repair_tools,
    redact_error,
    repair_spec,
    repair_triggers,
    validate_mapping,
)
from omop_agent.workspace import Workspace

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2024, 1, 1, tzinfo=timezone.utc)
VISIT_END_FIX = "COALESCE(v.discharge_date::date, v.visit_date::date)"
NOT_NULL_ERROR = 'null value in column "visit_end_date" of relation "visit_occurrence" violates not-null constraint'


def load_ref() -> ETLSpec:
    return ETLSpec.model_validate(yaml.safe_load((FIXTURES / "demo_etl_spec.yaml").read_text()))


def plain_config(tmp_path: Path, **quality) -> ProjectConfig:
    return ProjectConfig.model_validate(
        {
            "name": "t",
            "workdir": str(tmp_path / "work"),
            "source": {"type": "csv", "path": str(tmp_path)},
            "target": {"url": "postgresql://omop:s3cret@db.example:6543/omop_prod", "cdm_schema": "cdm_x"},
            "quality": quality,
        }
    )


def check(results: list[CheckResult], key: str) -> CheckResult:
    matches = [r for r in results if r.key == key]
    assert len(matches) == 1, f"{key}: {len(matches)} results"
    return matches[0]


# --------------------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------------------


def test_translate_sqlrender():
    assert translate_sqlrender("'19500101'") == "(DATE '1950-01-01')"
    assert translate_sqlrender("DATEADD(dd,1,GETDATE())") == "((CURRENT_DATE + 1))"
    assert translate_sqlrender("YEAR(GETDATE())+1") == "(EXTRACT(YEAR FROM CURRENT_DATE)+1)"
    assert translate_sqlrender("1850") == "(1850)"
    with pytest.raises(ValueError):
        translate_sqlrender("(SELECT 1); DROP TABLE person")


def test_gate(tmp_path):
    cfg = plain_config(tmp_path)

    def res(name, severity, **kw):
        return CheckResult(check_name=name, check_level="FIELD", table="person", field="x", description="d",
                           severity=severity, **kw)

    ok = [res("a", "fatal"), res("b", "convention", failed=True), res("c", "characterization", failed=True),
          res("d", "fatal", failed=True, not_applicable=True)]
    assert gate(ok, cfg) == (True, [])
    passed, blocking = gate(ok + [res("e", "fatal", failed=True, num_violated_rows=2, num_denominator_rows=8,
                                      pct_violated_rows=0.25)], cfg)
    assert not passed and blocking == ["e.person.x (fatal): 2 of 8 (25.00%) violated, threshold 0%"]
    passed, blocking = gate(ok + [res("f", "fatal", error="boom")], cfg)
    assert not passed and "ERROR boom" in blocking[0]
    strict = plain_config(tmp_path, blocking_severities=["fatal", "convention"])
    assert gate(ok, strict)[1] == ["b.person.x (convention): 0 of 0 (0.00%) violated, threshold 0%"]


def test_etl_checks_and_gate(tmp_path):
    cfg = plain_config(tmp_path)
    etl = ETLRunResult(
        started_at=NOW,
        steps=[
            TableLoadResult(target_table="person_map", step="01_person_map", rows_inserted=100),
            TableLoadResult(target_table="person", step="03_person", rows_inserted=100, source_rows=100),
            TableLoadResult(target_table="visit_occurrence", step="04_visit_occurrence", rows_inserted=90, source_rows=100),
            TableLoadResult(target_table="condition_occurrence", step="05_condition_occurrence", rows_inserted=95,
                            source_rows=100),
            TableLoadResult(target_table="measurement", step="06_measurement", rows_inserted=120, source_rows=100),
            TableLoadResult(target_table="drug_exposure", step="07_drug_exposure", error="boom", sql="INSERT ...",
                            source_rows=50),
        ],
    )
    results = etl_checks(etl)
    assert [(r.check_name, r.table) for r in results] == [
        ("etlRecordRetention", "person"),
        ("etlRecordRetention", "visit_occurrence"),
        ("etlRecordRetention", "condition_occurrence"),
        ("etlRecordRetention", "measurement"),
        ("etlStepError", "drug_exposure"),
    ]
    visit = results[1]
    assert (visit.num_violated_rows, visit.num_denominator_rows, visit.pct_violated_rows) == (10, 100, 0.1)
    assert visit.failed and visit.severity == "convention" and visit.check_level == "ETL"
    assert "04_visit_occurrence" in visit.description and "dropped" in visit.description
    assert not results[2].failed  # exactly 5% is not more than the 5% threshold
    assert results[3].num_violated_rows == 0 and not results[3].failed
    err = results[4]
    assert err.failed and err.error == "boom" and err.severity == "fatal" and err.sql == "INSERT ..."

    passed, blocking = gate(results, cfg, etl)
    assert not passed and len(blocking) == 1 and blocking[0].startswith("etlStepError.drug_exposure")
    # the ETL error blocks even when the checks were computed without it
    passed, blocking = gate(results[:4], cfg, etl)
    assert not passed and blocking == ["etlStepError.drug_exposure (step 07_drug_exposure): boom"]
    assert gate(results[:4], cfg) == (True, [])


def test_etl_check_keys_carry_the_step_label(tmp_path):
    etl = ETLRunResult(started_at=NOW, steps=[
        TableLoadResult(target_table="measurement", step="09_measurement", kind="insert", rows_inserted=90,
                        source_rows=100, retained_rows=90),
        TableLoadResult(target_table="measurement", step="10_measurement_2", kind="insert", rows_inserted=50,
                        source_rows=50, retained_rows=50),
        TableLoadResult(target_table="drug_exposure", step="11_custom_fix_dates", kind="custom", error="boom"),
    ])
    results = etl_checks(etl)
    assert [r.key for r in results] == [
        "etlRecordRetention.measurement",  # one mapping into a table: the key is unchanged
        "etlRecordRetention.measurement.measurement_2",
        "etlStepError.drug_exposure.custom_fix_dates",
    ]
    assert [r.step for r in results] == ["measurement", "measurement_2", "custom_fix_dates"]
    assert len({r.key for r in results}) == len(results)
    # a check name or a key prefix still selects every step of the table
    assert all(is_listed_check(r, ["etlRecordRetention.measurement"]) for r in results[:2])
    # the step label only extends ETL-level keys
    field = CheckResult(check_name="isRequired", check_level="FIELD", table="person", field="year_of_birth",
                        description="d", step="person_2")
    assert field.key == "isRequired.person.year_of_birth"


def test_non_blocking_and_generated_step_errors(tmp_path):
    cfg = plain_config(tmp_path)
    era = TableLoadResult(target_table="drug_era", step="19_drug_era", kind="derived", blocking=False,
                          error="relation concept_ancestor does not exist")
    person = TableLoadResult(target_table="person", step="03_person", kind="insert", rows_inserted=10, source_rows=10)
    etl = ETLRunResult(started_at=NOW, steps=[person, era])
    assert etl.ok and etl.errors() == [era] and etl.blocking_errors() == []
    results = etl_checks(etl)
    err = next(r for r in results if r.check_name == "etlStepError")
    assert err.severity == "convention" and err.repairable is False and err.step == "drug_era"
    assert gate(results, cfg, etl) == (True, [])  # reported, not blocking
    dq = DQReport(run_at=NOW, passed=True, results=results)
    assert repair_triggers(dq, etl, cfg) == ([], [])  # never sent to the repair agent

    # a generated step that fails blocks the build, but the agent cannot fix it
    prune = TableLoadResult(target_table="person_map_prune", step="04_person_map_prune", kind="prune", error="x")
    etl = ETLRunResult(started_at=NOW, steps=[person, prune])
    assert not etl.ok and etl.blocking_errors() == [prune]
    passed, blocking = gate(etl_checks(etl), cfg, etl)
    assert not passed and blocking[0].startswith("etlStepError.person_map_prune (fatal)")
    assert next(r for r in etl_checks(etl) if r.check_name == "etlStepError").repairable is False
    assert repair_triggers(None, etl, cfg) == ([], [])
    # spec steps are sent; results of older runs (no kind) count as spec steps
    bad = TableLoadResult(target_table="visit_occurrence", step="05_visit_occurrence", kind="insert", error="y")
    old = TableLoadResult(target_table="death", step="10_death", error="z")
    etl = ETLRunResult(started_at=NOW, steps=[person, prune, bad, old])
    assert repair_triggers(None, etl, cfg) == ([bad, old], [])
    assert all(r.repairable for r in etl_checks(etl) if r.check_name == "etlStepError" and r.table != "person_map_prune")


def test_a_failed_person_load_hides_the_retention_it_causes():
    etl = ETLRunResult(started_at=NOW, steps=[
        TableLoadResult(target_table="person", step="03_person", kind="insert", error="division by zero",
                        source_rows=400),
        TableLoadResult(target_table="condition_occurrence", step="07_condition_occurrence", kind="insert",
                        source_rows=1000, retained_rows=0),
    ])
    assert [r.key for r in etl_checks(etl)] == ["etlStepError.person"]
    etl.steps[0] = etl.steps[0].model_copy(update={"error": None, "rows_inserted": 400})
    assert [r.key for r in etl_checks(etl)] == ["etlRecordRetention.person", "etlRecordRetention.condition_occurrence",
                                               "etlRecordLoss.condition_occurrence"]
    # person custom SQL that fails: the pruning retires everyone it did not load, so likewise
    custom = TableLoadResult(target_table="person", step="04_custom_persons", kind="custom", error="division by zero")
    etl.steps[1:1] = [custom]
    assert [r.key for r in etl_checks(etl)] == ["etlStepError.person.custom_persons"]
    # a failed step of another table does not hide them
    etl.steps[1] = custom.model_copy(update={"target_table": "death", "step": "10_custom_deaths"})
    assert "etlRecordLoss.condition_occurrence" in [r.key for r in etl_checks(etl)]


def test_required_value_checks():
    steps = [
        TableLoadResult(target_table="person", step="03_person", kind="insert", rows_inserted=399, source_rows=400,
                        id_retained_rows=400, retained_rows=399, value_counts={
                            "required_null": {"year_of_birth": 1}, "defaulted": {"gender_concept_id": 4},
                            "row": {"dropped": 1}}),
        TableLoadResult(target_table="visit_occurrence", step="05_visit_occurrence", kind="insert", rows_inserted=100,
                        source_rows=100, id_retained_rows=100, retained_rows=100,
                        value_counts={"defaulted": {"visit_end_date": 70}}),
        TableLoadResult(target_table="measurement", step="09_measurement_2", kind="insert", rows_inserted=97,
                        source_rows=110, id_retained_rows=100, retained_rows=95,
                        value_counts={"required_null": {"measurement_date": 5}, "row": {"dropped": 5}}),
        # older results: no id_retained_rows, the source rows are the denominator
        TableLoadResult(target_table="death", step="10_death", rows_inserted=9, source_rows=10, retained_rows=9,
                        value_counts={"required_null": {"death_date": 1}}),
    ]
    results = [r for r in etl_checks(ETLRunResult(started_at=NOW, steps=steps))
               if r.check_name in ("etlRequiredFieldNull", "etlDefaultedValue")]
    assert [(r.key, r.num_violated_rows, r.num_denominator_rows, r.threshold_pct, r.failed) for r in results] == [
        # a person dropped for a missing birth year fails at once: their records go with them
        ("etlRequiredFieldNull.person.year_of_birth", 1, 400, 0.0, True),
        ("etlDefaultedValue.person.gender_concept_id", 4, 400, 5.0, False),
        ("etlDefaultedValue.visit_occurrence.visit_end_date", 70, 100, 5.0, True),
        ("etlRequiredFieldNull.measurement.measurement_date.measurement_2", 5, 100, 5.0, False),  # exactly 5%
        ("etlRequiredFieldNull.death.death_date", 1, 10, 5.0, True),
    ]
    assert all(r.severity == "convention" and r.check_level == "ETL" and r.repairable is None for r in results)
    assert "became 0 (no matching concept)" in results[1].description
    assert "took the start date (visit_start_date)" in results[2].description
    assert "required field person.year_of_birth was NULL" in results[0].description
    # a failed step reports its error, not its counts
    failed = steps[1].model_copy(update={"error": "boom"})
    assert [r.check_name for r in etl_checks(ETLRunResult(started_at=NOW, steps=[failed]))] == ["etlStepError"]
    sev = {"fatal", "convention"}
    assert [repairable(r, sev) for r in results] == [True, False, True, False, True]


def test_conversion_checks():
    steps = [
        TableLoadResult(target_table="visit_occurrence", step="05_visit_occurrence", kind="insert", rows_inserted=95,
                        source_rows=100, id_retained_rows=100, retained_rows=95, value_counts={
                            "invalid": {"visit_start_date": 5, "visit_source_value": 50, "where": 3},
                            "required_null": {"visit_start_date": 5}, "row": {"dropped": 5},
                            "imputed": {"visit_start_date": 2}, "partial_null": {"visit_start_date": 1},
                            "offset_ignored": {"visit_start_datetime": 7}}),
        TableLoadResult(target_table="measurement", step="09_measurement", kind="insert", rows_inserted=100,
                        source_rows=100, id_retained_rows=100, retained_rows=100,
                        value_counts={"invalid": {"value_as_number": 40, "measurement_date": 4},
                                      "required_null": {"measurement_date": 4}, "row": {"dropped": 4},
                                      "partial_null": {"measurement_date": 30}}),
        TableLoadResult(target_table="person", step="03_person", kind="insert", rows_inserted=10, source_rows=10,
                        id_retained_rows=10, retained_rows=10, value_counts={
                            "invalid": {"year_of_birth": 1}, "required_null": {"year_of_birth": 1},
                            "imputed": {"birth_datetime": 3}, "partial_null": {"birth_datetime": 2}}),
        # a required end date none of whose rows was NULL: the expression fell back (start + COALESCE(days, 1) - 1)
        TableLoadResult(target_table="drug_exposure", step="08_drug_exposure", kind="insert", rows_inserted=10,
                        source_rows=10, id_retained_rows=10, retained_rows=10,
                        value_counts={"invalid": {"drug_exposure_end_date": 2}}),
    ]
    results = [r for r in etl_checks(ETLRunResult(started_at=NOW, steps=steps))
               if r.check_name in ("etlInvalidValue", "etlPartialDate")]
    assert [(r.key, r.severity, r.num_violated_rows, r.num_denominator_rows, r.threshold_pct, r.failed)
            for r in results] == [
        # dates and required fields: convention at 5%; other fields and the WHERE: characterization
        ("etlInvalidValue.visit_occurrence.visit_source_value", "characterization", 50, 100, 5.0, True),
        ("etlInvalidValue.visit_occurrence.visit_start_date", "convention", 5, 100, 5.0, False),
        ("etlInvalidValue.visit_occurrence.where", "characterization", 3, 103, 5.0, False),
        ("etlPartialDate.visit_occurrence.visit_start_date", "characterization", 3, 100, 100.0, False),
        ("etlInvalidValue.measurement.measurement_date", "convention", 4, 100, 5.0, False),
        ("etlInvalidValue.measurement.value_as_number", "characterization", 40, 100, 5.0, True),
        # partial dates are reported, never failed
        ("etlPartialDate.measurement.measurement_date", "characterization", 30, 100, 100.0, False),
        ("etlInvalidValue.person.year_of_birth", "convention", 1, 10, 5.0, True),
        ("etlPartialDate.person.birth_datetime", "characterization", 5, 10, 100.0, False),
        ("etlInvalidValue.drug_exposure.drug_exposure_end_date", "characterization", 2, 10, 5.0, True),
    ]
    by = {r.key: r for r in results}
    assert "took the first day" in by["etlPartialDate.visit_occurrence.visit_start_date"].description
    assert "could not complete were left NULL" in by["etlPartialDate.visit_occurrence.visit_start_date"].description
    assert "15th" in by["etlPartialDate.measurement.measurement_date"].description
    assert "THEMIS" in by["etlPartialDate.person.birth_datetime"].description
    assert "etlRequiredFieldNull" in by["etlInvalidValue.person.year_of_birth"].description
    assert "out of visit_occurrence" in by["etlInvalidValue.visit_occurrence.where"].description
    end = by["etlInvalidValue.drug_exposure.drug_exposure_end_date"].description
    assert "no row was left with this required field NULL" in end and "etlRequiredFieldNull" not in end
    # only convention failures go to the repair agent; offsets are not checks
    sev = {"fatal", "convention"}
    assert [r.key for r in results if repairable(r, sev)] == ["etlInvalidValue.person.year_of_birth"]
    assert not any("offset" in r.key or r.field == "visit_start_datetime" for r in results)
    # a share above 1 (several conversions in one value) is capped
    many = steps[2].model_copy(update={"value_counts": {"invalid": {"year_of_birth": 25}}})
    (r,) = [x for x in etl_checks(ETLRunResult(started_at=NOW, steps=[many])) if x.check_name == "etlInvalidValue"]
    assert (r.num_violated_rows, r.pct_violated_rows) == (25, 1.0)


def test_conversion_checks_escalate_and_follow_the_config():
    from omop_agent.config import EtlConfig
    from omop_agent.quality.repair import _check_summary

    drugs = TableLoadResult(target_table="drug_exposure", step="08_drug_exposure", kind="insert", rows_inserted=100,
                            source_rows=100, id_retained_rows=100, retained_rows=100,
                            value_counts={"invalid": {"quantity": 60, "sig": 3}})
    by = {r.key: r for r in etl_checks(ETLRunResult(started_at=NOW, steps=[drugs]))}
    # most values of an optional number unreadable: the expression is wrong, so the repair agent gets it
    q = by["etlInvalidValue.drug_exposure.quantity"]
    assert (q.severity, q.threshold_pct, q.failed) == ("convention", 50.0, True) and "probably wrong" in q.description
    assert repairable(q, {"fatal", "convention"})
    assert by["etlInvalidValue.drug_exposure.sig"].severity == "characterization"
    # the rule the build applied: etl.partial_dates, THEMIS, or a field that is not a date
    step = TableLoadResult(target_table="person", step="03_person", kind="insert", rows_inserted=10, source_rows=10,
                           id_retained_rows=10, retained_rows=10, value_counts={
                               "partial_null": {"day_of_birth": 2, "year_of_birth": 1}})
    visit = TableLoadResult(target_table="visit_occurrence", step="05_visit_occurrence", kind="insert",
                            rows_inserted=10, source_rows=10, id_retained_rows=10, retained_rows=10,
                            value_counts={"partial_null": {"visit_start_date": 4}})
    texts = {r.key: r.description for r in etl_checks(ETLRunResult(started_at=NOW, steps=[step, visit]),
                                                      etl=EtlConfig(partial_dates="reject"))}
    assert "THEMIS" in texts["etlPartialDate.person.day_of_birth"]
    assert "etl.partial_dates: reject" in texts["etlPartialDate.visit_occurrence.visit_start_date"]
    assert "first day" not in texts["etlPartialDate.visit_occurrence.visit_start_date"]
    texts = {r.key: r.description for r in etl_checks(ETLRunResult(started_at=NOW, steps=[step, visit]))}
    assert "etl.partial_dates" not in texts["etlPartialDate.person.day_of_birth"]
    assert "first day" in texts["etlPartialDate.visit_occurrence.visit_start_date"]
    # the descriptions give counts only as "<n> of <rows> rows", which the repair prompt can suppress
    small = TableLoadResult(target_table="measurement", step="09_measurement", kind="insert", rows_inserted=4,
                            source_rows=4, id_retained_rows=4, retained_rows=4,
                            value_counts={"invalid": {"measurement_date": 2, "where": 1}, "imputed": {"measurement_date": 1},
                                          "partial_null": {"measurement_date": 1}})
    for r in etl_checks(ETLRunResult(started_at=NOW, steps=[small])):
        if r.check_name in ("etlInvalidValue", "etlPartialDate"):
            _, text = _check_summary(r, 5)
            assert f"{r.num_violated_rows} of {r.num_denominator_rows}" not in text and "<5 of" in text, text
            assert not re.search(r"\b\d+ (values|were|rows)\b", re.sub(r"<5 of (<5|\d+) rows", "", text)), text


def test_rows_the_where_could_not_decide_are_lost_records():
    """A WHERE that reads an unreadable value as NULL leaves the row out; the count queries use the
    same filter, so those rows are added back as dropped: etlRecordRetention and the fatal
    etlRecordLoss see them."""
    cfg = ProjectConfig.model_validate({"name": "t", "source": {"type": "csv", "path": "."},
                                        "target": {"url": "postgresql://unused"}})
    empty = TableLoadResult(target_table="condition_occurrence", step="07_condition_occurrence", kind="insert",
                            rows_inserted=0, source_rows=0, id_retained_rows=0, retained_rows=0,
                            value_counts={"invalid": {"where": 641}})
    results = {r.key: r for r in etl_checks(ETLRunResult(started_at=NOW, steps=[empty]))}
    kept = results["etlRecordRetention.condition_occurrence"]
    assert (kept.num_violated_rows, kept.num_denominator_rows, kept.failed) == (641, 641, True)
    assert "could not decide" in kept.description
    assert results["etlRecordLoss.condition_occurrence"].severity == "fatal"
    passed, blocking = gate(list(results.values()), cfg)
    assert not passed and any("etlRecordLoss" in b for b in blocking)
    part = empty.model_copy(update={"source_rows": 449, "id_retained_rows": 449, "retained_rows": 449,
                                    "rows_inserted": 449, "value_counts": {"invalid": {"where": 192}}})
    kept = next(r for r in etl_checks(ETLRunResult(started_at=NOW, steps=[part])) if r.check_name == "etlRecordRetention")
    assert (kept.num_violated_rows, kept.num_denominator_rows, kept.failed) == (192, 641, True)
    assert repairable(kept, {"fatal", "convention"})


def test_rows_loaded_leaves_out_the_id_maps():
    etl = ETLRunResult(started_at=NOW, steps=[
        TableLoadResult(target_table="person_map", step="01_person_map", kind="id_map", rows_inserted=400),
        TableLoadResult(target_table="person", step="03_person", kind="insert", rows_inserted=390),
        TableLoadResult(target_table="person_map_prune", step="04_person_map_prune", kind="prune", rows_inserted=10),
        TableLoadResult(target_table="death", step="10_death", kind="insert", error="boom"),
        TableLoadResult(target_table="cdm_source", step="20_cdm_source", kind="metadata", rows_inserted=1),
    ])
    assert etl.rows_loaded() == 391  # the keys the maps added or retired are not CDM rows


def test_repairable():
    sev = {"fatal", "convention"}

    def res(**kw):
        base = dict(check_name="isRequired", check_level="FIELD", table="person", description="d",
                    severity="fatal", failed=True)
        return CheckResult(**{**base, **kw})

    assert repairable(res(), sev)
    assert repairable(res(failed=False, error="column does not exist"), sev)
    assert not repairable(res(failed=False), sev)
    assert not repairable(res(not_applicable=True), sev)
    assert not repairable(res(severity="characterization"), sev)
    assert not repairable(res(repairable=False), sev)
    assert repairable(res(repairable=True), sev)
    # an era table the spec loads is repaired like any other; one the build derived is not
    assert repairable(res(table="drug_era"), sev) and repairable(res(table="condition_era"), sev)
    assert not repairable(res(table="drug_era"), sev, derived={"drug_era"})
    assert repairable(res(table="condition_era"), sev, derived={"drug_era"})
    completeness = res(check_name="measurePersonCompleteness", check_level="TABLE", table="observation")
    assert repairable(completeness, sev)
    assert not repairable(completeness, sev, route_only={"observation"})
    assert repairable(res(table="observation"), sev, route_only={"observation"})


def test_score_and_repairable_ignore_non_blocking_and_generated_failures(tmp_path):
    from omop_agent.pipeline import Pipeline

    cfg = plain_config(tmp_path)
    cfg = cfg.model_copy(update={"llm": cfg.llm.model_copy(update={"provider": "none"})})
    p = Pipeline(cfg, log=lambda m: None)

    def report(etl: ETLRunResult) -> DQReport:
        results = etl_checks(etl)
        passed, blocking = gate(results, cfg, etl)
        return DQReport(run_at=NOW, passed=passed, results=results, blocking_failures=blocking)

    person = TableLoadResult(target_table="person", step="03_person", kind="insert", rows_inserted=10, source_rows=10)
    clean = ETLRunResult(started_at=NOW, steps=[person])
    # a non-blocking step's error is reported (convention, not repairable): it neither lowers the
    # score of a build nor keeps the repair loop going
    era = TableLoadResult(target_table="drug_era", step="19_drug_era", kind="derived", blocking=False,
                          error="relation concept_ancestor does not exist")
    with_era = ETLRunResult(started_at=NOW, steps=[person, era])
    assert any(r.check_name == "etlStepError" and r.severity == "convention" for r in report(with_era).results)
    assert p._score(with_era, report(with_era)) == p._score(clean, report(clean))
    assert p._score(with_era, None) == p._score(clean, None)
    assert not p._repairable(report(with_era)) and not p._repairable(report(clean))
    # a blocking spec step that failed lowers the score and is given to the agent
    death = TableLoadResult(target_table="death", step="10_death", kind="insert", error="boom")
    broken = ETLRunResult(started_at=NOW, steps=[person, death])
    assert p._score(broken, report(broken)) < p._score(clean, report(clean))
    assert p._score(broken, None) < p._score(clean, None)
    assert p._repairable(report(broken))


def test_old_etl_results_still_load():
    old = ETLRunResult.model_validate({"started_at": "2026-01-01T00:00:00Z", "steps": [
        {"target_table": "person", "step": "03_person", "rows_inserted": 3, "source_rows": 3, "retained_rows": 3},
        {"target_table": "death", "step": "10_death", "error": "boom"},
    ]})
    assert [(s.kind, s.blocking, s.id_retained_rows, s.value_counts, s.stats, s.moved, s.skipped) for s in old.steps] == [
        (None, True, None, {}, {}, [], None)] * 2
    assert not old.ok and old.blocking_errors() == old.errors()


def test_redact_error():
    msg = redact_error(NOT_NULL_ERROR + " DETAIL: Failing row contains (1, 2, 9202, 2019-04-22, null).")
    assert msg == NOT_NULL_ERROR + " DETAIL: (withheld: may contain record values)"
    assert redact_error('invalid input syntax for type date: "31/02/1990"', known={"dob"}) == (
        'invalid input syntax for type date: "<value withheld>"'
    )
    assert redact_error('column "dx_code" does not exist', known={"dx_code"}) == 'column "dx_code" does not exist'
    # a value may hold the text "HINT:", so a HINT after a DETAIL is withheld with it
    assert redact_error('duplicate key value violates unique constraint "xpk_person" DETAIL: Key (person_id)=(42) '
                        "already exists. HINT: h") == (
        'duplicate key value violates unique constraint "xpk_person" DETAIL: (withheld: may contain record values)'
    )
    assert redact_error("date field value out of range: 1800-13-01") == "date field value out of range: <value withheld>"
    assert redact_error('date/time field value out of range: "1800-13-01"') == (
        'date/time field value out of range: "<value withheld>"'
    )

    # a value cast to regclass comes back as a relation name: only real identifiers are kept
    assert redact_error('relation "KH000001" does not exist', known={"individual_id"}) == (
        'relation "<value withheld>" does not exist'
    )
    assert redact_error('relation "cdm_x.person" does not exist', known={"cdm_x"}) == 'relation "cdm_x.person" does not exist'
    assert redact_error('relation "KH01.person" does not exist') == 'relation "<value withheld>" does not exist'
    assert redact_error('relation "visit_occurrence" does not exist') == 'relation "visit_occurrence" does not exist'
    # ETL tables are known by name; the generic column names of the build's bookkeeping tables are not
    assert redact_error('relation "person_map_retired" does not exist') == 'relation "person_map_retired" does not exist'
    assert redact_error('relation "value" does not exist') == 'relation "<value withheld>" does not exist'
    assert redact_error('column "sex" does not exist', known={"sex"}) == 'column "sex" does not exist'
    assert redact_error('column "Sex" does not exist', known={"sex"}) == 'column "<value withheld>" does not exist'
    # HINT text is redacted the same way
    assert redact_error('column "x" does not exist HINT: Perhaps you meant "KH000001".', known={"x"}) == (
        'column "x" does not exist HINT: Perhaps you meant "<value withheld>".'
    )
    assert redact_error('column vx does not exist HINT: Perhaps you meant to reference the column "visit_date".',
                        known={"visit_date"}) == (
        'column vx does not exist HINT: Perhaps you meant to reference the column "visit_date".'
    )
    # an alias is a word the model wrote: "v.visit_date" is not a known name
    assert redact_error('column v.vx does not exist HINT: Perhaps you meant to reference the column "v.visit_date".',
                        known={"visit_date"}) == (
        'column v.vx does not exist HINT: Perhaps you meant to reference the column "<value withheld>".'
    )
    # value slots are always withheld, even when the value happens to be an identifier
    assert redact_error('invalid input syntax for type integer: "person"') == (
        'invalid input syntax for type integer: "<value withheld>"'
    )
    assert redact_error('value "99999999999" is out of range for type integer') == (
        'value "<value withheld>" is out of range for type integer'
    )
    # values that contain double quotes cannot smuggle text between "known" tokens
    for crafted in ('invalid input syntax for type integer: "person" KH000001 "person"',
                    'relation "person" of relation "person" KH000001" does not exist',
                    'relation "person" KH000001 "visit_occurrence" does not exist'):
        out = redact_error(crafted)
        assert "KH0" not in out and "<value withheld>" in out, out
    # only real names are known: no word of the SQL the model wrote counts
    assert redact_error('relation "OPD" does not exist') == (
        'relation "<value withheld>" does not exist'
    )


def test_repair_triggers(tmp_path):
    cfg = plain_config(tmp_path)

    def res(name, severity, pct, **kw):
        return CheckResult(check_name=name, check_level="FIELD", table="t", description="d", severity=severity,
                           pct_violated_rows=pct, **kw)

    dq = DQReport(run_at=NOW, passed=False, results=[
        res("conv", "convention", 0.5, failed=True),
        res("fatal_small", "fatal", 0.01, failed=True),
        res("fatal_big", "fatal", 0.9, failed=True),
        res("char", "characterization", 1.0, failed=True),
        res("na", "fatal", 1.0, failed=True, not_applicable=True),
        res("err", "convention", 0.0, error="x"),
        res("ok", "fatal", 0.0),
    ])
    etl_errors, checks = repair_triggers(dq, None, cfg)
    assert etl_errors == [] and [r.check_name for r in checks] == ["fatal_big", "fatal_small", "conv", "err"]
    broken = ETLRunResult(started_at=NOW, steps=[TableLoadResult(target_table="x", step="01_x", error="e")])
    etl_errors, checks = repair_triggers(dq, broken, cfg)
    assert [s.step for s in etl_errors] == ["01_x"] and checks == []


# --------------------------------------------------------------------------------------
# R DataQualityDashboard bridge (R is not needed: rendering and parsing only)
# --------------------------------------------------------------------------------------


def test_write_r_script_has_no_password(tmp_path):
    cfg = plain_config(tmp_path)
    ws = Workspace(tmp_path / "work")
    path = dqd_r.write_r_script(cfg, ws)
    assert path == ws.root / "r" / "run_achilles_dqd.R"
    text = path.read_text()
    assert "s3cret" not in text and "{{" not in text
    assert 'Sys.getenv("OMOP_AGENT_DB_PASSWORD")' in text
    assert 'server          <- "db.example/omop_prod"' in text
    assert "port            <- 6543" in text and 'user            <- "omop"' in text
    assert 'cdmSchema       <- "cdm_x"' in text and 'vocabSchema     <- "cdm"' in text
    assert f'outputFolder    <- "{(ws.root / "dqd").resolve()}"' in text
    assert 'resultsFile     <- "dqd_results.json"' in text
    assert "DataQualityDashboard::executeDqChecks(" in text and "Achilles::achilles(" in text
    assert dqd_r.dqd_results_path(ws) == ws.root / "dqd" / "dqd_results.json"


def test_r_unavailable(tmp_path):
    cfg = plain_config(tmp_path, rscript="no-such-rscript-binary")
    assert not dqd_r.r_available(cfg)
    assert dqd_r.run_r_dqd(cfg, Workspace(tmp_path / "work")) is None


def test_parse_dqd_json(tmp_path):
    sample = {
        "startTimestamp": "2024-01-01 10:00:00",
        "Metadata": [{"cdmSourceName": "demo"}],
        "CheckResults": [
            {
                "numViolatedRows": 12, "pctViolatedRows": 0.012, "numDenominatorRows": 1000,
                "queryText": "SELECT num_violated_rows FROM ...", "checkName": "isRequired", "checkLevel": "FIELD",
                "checkDescription": "The number and percent of records with a NULL value in the VISIT_END_DATE ...",
                "cdmTableName": "VISIT_OCCURRENCE", "cdmFieldName": "VISIT_END_DATE", "category": "Conformance",
                "subcategory": "Relational", "context": "Validation", "failed": 1, "passed": 0, "isError": 0,
                "notApplicable": 0, "notApplicableReason": "NA", "thresholdValue": 0,
            },
            {
                "numViolatedRows": 3, "pctViolatedRows": 0.3, "numDenominatorRows": 10,
                "checkName": "plausibleGender", "checkLevel": "CONCEPT", "cdmTableName": "CONDITION_OCCURRENCE",
                "cdmFieldName": "CONDITION_CONCEPT_ID", "conceptId": 194997, "failed": 1, "thresholdValue": 5,
                "category": "Plausibility", "subcategory": "Atemporal",
            },
            {
                "checkName": "measurePersonCompleteness", "checkLevel": "TABLE", "cdmTableName": "DEATH",
                "numViolatedRows": "NA", "pctViolatedRows": "NA", "isError": 1,
                "error": "relation \"death\" does not exist", "failed": 0, "thresholdValue": "NA",
            },
            {"checkName": "isPrimaryKey", "cdmTableName": "NOTE", "cdmFieldName": "NOTE_ID", "notApplicable": 1},
        ],
    }
    path = tmp_path / "dqd_results.json"
    path.write_text(json.dumps(sample))
    cfg = plain_config(tmp_path)
    results = dqd_r.parse_dqd_json(path, cfg)
    assert len(results) == 4
    req, gender, death, note = results
    assert (req.table, req.field, req.check_level, req.severity) == ("visit_occurrence", "visit_end_date", "FIELD", "fatal")
    assert (req.num_violated_rows, req.num_denominator_rows, req.pct_violated_rows) == (12, 1000, 0.012)
    assert req.failed and req.sql and req.category == "Conformance" and req.key == "isRequired.visit_occurrence.visit_end_date"
    assert (gender.check_level, gender.concept_id, gender.severity, gender.threshold_pct) == ("CONCEPT", 194997, "characterization", 5)
    assert death.error and "does not exist" in death.error and death.num_violated_rows == 0 and not death.failed
    assert death.severity == "convention" and death.field is None
    assert note.not_applicable and note.check_level == "FIELD" and note.severity == "fatal"
    passed, blocking = gate(results, cfg)
    assert not passed and blocking == [
        "isRequired.visit_occurrence.visit_end_date (fatal): 12 of 1000 (1.20%) violated, threshold 0%"
    ]


# --------------------------------------------------------------------------------------
# Built-in checks on PostgreSQL
# --------------------------------------------------------------------------------------


def _load_cdm_rows(conn, schemas) -> None:
    """A tiny hand-made CDM with one deliberate problem per check under test."""
    c = qi(schemas.cdm)
    execute(conn, f"ALTER TABLE {c}.visit_occurrence ALTER COLUMN visit_end_date DROP NOT NULL")
    execute(conn, f"""INSERT INTO {c}.person (person_id, gender_concept_id, year_of_birth, month_of_birth, day_of_birth,
        birth_datetime, race_concept_id, ethnicity_concept_id, person_source_value, gender_source_value) VALUES
        (1, 8507, 1980, 5, 1, '1980-05-01', 0, 0, 'P1', '1'),
        (2, 8532, 1800, NULL, NULL, NULL, 0, 0, 'P2', '2'),       -- born before 1850
        (3, 8507, 1990, NULL, NULL, NULL, 0, 0, 'P3', '1'),
        (4, 0, 2000, NULL, NULL, NULL, 0, 0, 'P4', '9')           -- unmapped gender""")
    execute(conn, f"""INSERT INTO {c}.observation_period VALUES
        (1, 1, '2000-01-01', '2010-12-31', 32817),
        (2, 1, '2010-06-01', '2015-12-31', 32817),                -- overlaps period 1
        (3, 2, '2000-01-01', '2020-12-31', 32817),
        (4, 3, '2000-01-01', '2020-12-31', 32817),
        (5, 4, '2000-01-01', '2020-12-31', 32817)""")
    execute(conn, f"""INSERT INTO {c}.visit_occurrence (visit_occurrence_id, person_id, visit_concept_id,
        visit_start_date, visit_end_date, visit_type_concept_id, visit_source_value) VALUES
        (1, 1, 9202, '2012-01-01', '2012-01-01', 32817, 'OPD'),
        (1, 1, 9202, '2012-02-01', '2012-02-01', 32817, 'OPD'),   -- duplicate primary key
        (2, 99, 9201, '2012-03-01', '2012-03-05', 32817, 'IPD'),  -- person 99 does not exist
        (3, 3, 9202, '1985-01-01', '1985-01-01', 32817, 'OPD'),   -- before birth (1990)
        (4, 2, 9203, '2013-01-01', NULL, 32817, 'EMERG')          -- missing end date""")
    execute(conn, f"""INSERT INTO {c}.condition_occurrence (condition_occurrence_id, person_id, condition_concept_id,
        condition_start_date, condition_type_concept_id, condition_source_value, condition_source_concept_id) VALUES
        (1, 1, 2000001001, '2012-01-01', 32817, 'B54', 2000002001),
        (2, 1, 2000002002, '2012-01-01', 32817, 'J18.9', 2000002002),  -- non-standard ICD10 concept
        (3, 2, 0, '2012-01-01', 32817, 'J189', 0),                     -- unmapped
        (4, 3, 2000001010, '2012-01-01', 32817, 'V89', 0),             -- Observation domain, after death
        (5, 3, 2000001003, '2012-01-01', 32817, 'A09', 2000002003)     -- after death""")
    execute(conn, f"INSERT INTO {c}.death (person_id, death_date, death_type_concept_id) VALUES (3, '2011-01-01', 32817)")
    conn.commit()


@pytest.mark.postgres
def test_builtin_checks(staged):
    conn, schemas, cfg = staged
    _load_cdm_rows(conn, schemas)
    report = run_builtin_checks(conn, schemas, cfg, load_ref())
    assert report.engine == "builtin" and conn.info.transaction_status == 0  # left idle
    results = report.results
    applicable = [r for r in results if not r.not_applicable]
    assert not [r for r in applicable if r.error], [r.error for r in applicable if r.error]

    # fatal problems block the gate, and nothing else does
    fatal = {r.key for r in applicable if r.failed and r.severity == "fatal"}
    assert fatal == {
        "isPrimaryKey.visit_occurrence.visit_occurrence_id",
        "isForeignKey.visit_occurrence.person_id",
        "isRequired.visit_occurrence.visit_end_date",
        "measureObservationPeriodOverlap.observation_period",
    }
    assert not report.passed and len(report.blocking_failures) == 4

    pk = check(results, "isPrimaryKey.visit_occurrence.visit_occurrence_id")
    assert (pk.num_violated_rows, pk.num_denominator_rows, pk.pct_violated_rows) == (2, 5, 0.4)
    assert pk.sql and "GROUP BY" in pk.sql and "does not exist" not in pk.description
    fk = check(results, "isForeignKey.visit_occurrence.person_id")
    assert fk.num_violated_rows == 1 and "person table" in fk.description
    overlap = check(results, "measureObservationPeriodOverlap.observation_period")
    assert (overlap.num_violated_rows, overlap.num_denominator_rows, overlap.check_level) == (1, 4, "TABLE")

    # concept checks read the vocabulary schema
    std = check(results, "isStandardValidConcept.condition_occurrence.condition_concept_id")
    assert std.failed and std.num_violated_rows == 1 and std.severity == "convention"
    domain = check(results, "fkDomain.condition_occurrence.condition_concept_id")
    assert domain.failed and domain.num_violated_rows == 1 and "Condition" in domain.description
    assert not check(results, "isForeignKey.condition_occurrence.condition_concept_id").failed
    zero = check(results, "standardConceptRecordCompleteness.condition_occurrence.condition_concept_id")
    assert zero.failed and (zero.num_violated_rows, zero.threshold_pct) == (1, 5)
    gender = check(results, "standardConceptRecordCompleteness.person.gender_concept_id")
    assert gender.failed and gender.pct_violated_rows == 0.25
    assert not check(results, "standardConceptRecordCompleteness.person.race_concept_id").failed  # threshold 100
    source_values = check(results, "sourceValueCompleteness.condition_occurrence.condition_source_value")
    assert source_values.failed and (source_values.num_violated_rows, source_values.num_denominator_rows) == (1, 5)
    assert check(results, "sourceConceptRecordCompleteness.condition_occurrence.condition_source_concept_id").num_violated_rows == 2

    # plausibility (characterization)
    low = check(results, "plausibleValueLow.person.year_of_birth")
    assert low.failed and low.num_violated_rows == 1 and low.severity == "characterization"
    assert "1850" in low.description and "< (1850)" in (low.sql or "")
    assert not check(results, "plausibleValueHigh.visit_occurrence.visit_start_date").failed
    birth = check(results, "plausibleAfterBirth.visit_occurrence.visit_start_date")
    assert birth.failed and (birth.num_violated_rows, birth.num_denominator_rows) == (1, 5)
    death = check(results, "plausibleBeforeDeath.condition_occurrence.condition_start_date")
    assert death.failed and (death.num_violated_rows, death.num_denominator_rows) == (2, 2)
    start_end = check(results, "plausibleStartBeforeEnd.visit_occurrence.visit_start_date")
    assert not start_end.failed and start_end.num_denominator_rows == 4
    assert check(results, "isRequired.visit_occurrence.visit_end_date").num_violated_rows == 1
    assert check(results, "measureValueCompleteness.visit_occurrence.visit_end_date").severity == "characterization"

    # table coverage
    assert not check(results, "measurePersonCompleteness.visit_occurrence").failed  # 1 of 4 persons, threshold 95%
    drug = check(results, "measurePersonCompleteness.drug_exposure")  # mapped by the spec but empty
    assert drug.failed and drug.pct_violated_rows == 1.0 and not drug.not_applicable
    assert all(r.not_applicable for r in results if r.table == "drug_exposure" and r.check_level == "FIELD")
    procedure = [r for r in results if r.table == "procedure_occurrence"]  # not in the spec
    assert procedure and all(r.not_applicable and not r.sql for r in procedure)
    # all-NULL fields are not applicable except for completeness checks
    assert check(results, "plausibleValueLow.visit_occurrence.visit_end_datetime").not_applicable
    assert not check(results, "measureValueCompleteness.visit_occurrence.visit_end_datetime").not_applicable


@pytest.mark.postgres
def test_builtin_checks_without_spec_and_sql_errors(staged):
    conn, schemas, cfg = staged
    _load_cdm_rows(conn, schemas)
    etl = ETLRunResult(started_at=NOW, steps=[
        TableLoadResult(target_table="visit_occurrence", step="04_visit_occurrence", rows_inserted=5, source_rows=10),
    ])
    report = run_builtin_checks(conn, schemas, cfg, None, etl)
    # without a spec, "populated" means "has rows"
    assert check(report.results, "measurePersonCompleteness.drug_exposure").not_applicable
    assert not check(report.results, "measurePersonCompleteness.death").not_applicable
    retention = check(report.results, "etlRecordRetention.visit_occurrence")
    assert retention.failed and retention.pct_violated_rows == 0.5

    # a broken check is reported as an error and does not stop the others
    execute(conn, f"ALTER TABLE {qi(schemas.vocab)}.concept RENAME TO concept_gone")
    conn.commit()
    report = run_builtin_checks(conn, schemas, cfg, load_ref())
    broken = check(report.results, "isForeignKey.person.gender_concept_id")
    assert broken.error and "concept" in broken.error and broken.sql
    assert not check(report.results, "isPrimaryKey.person.person_id").error
    assert any(b.startswith("isForeignKey.person.gender_concept_id (fatal): ERROR") for b in report.blocking_failures)


# --------------------------------------------------------------------------------------
# Repair agent
# --------------------------------------------------------------------------------------


def _profile() -> SourceProfile:
    def col(name, pii=False, n_distinct=10, unique=False):
        return ColumnProfile(name=name, inferred_type="string", n_rows=400, n_null=0, n_distinct=n_distinct,
                             unique=unique, is_pii=pii, pii_reason="column name" if pii else None)

    return counted(SourceProfile(
        source_type="csv", generated_at=NOW, min_cell_count=5,
        tables=[
            TableProfile(name="individuals", n_rows=400,
                         columns=[col("individual_id", n_distinct=400, unique=True), col("sex", n_distinct=3),
                                  col("village", n_distinct=6), col("hh_id", n_distinct=124), col("dob", n_distinct=390),
                                  col("first_name", pii=True), col("phone", pii=True)]),
            TableProfile(name="clinic_visits", n_rows=890,
                         columns=[col("visit_id", n_distinct=890, unique=True), col("individual_id", n_distinct=380),
                                  col("visit_type", n_distinct=3), col("discharge_date", n_distinct=90)]),
        ],
    ))


@pytest.fixture
def repair_env(staged):
    conn, schemas, cfg = staged
    from omop_agent.privacy import link_columns

    profile = complete_profile(_profile(), conn, schemas, cfg)
    state = RepairState(spec=load_ref(), conn=conn, schemas=schemas, cfg=cfg, profile=profile,
                        link_columns=link_columns(profile, cfg.privacy), iteration=1,
                        actions=[], trigger="isRequired.visit_occurrence.visit_end_date",
                        links=person_links(conn, schemas))
    tools = {t.name: t for t in build_repair_tools(state)}
    assert set(tools) == {"get_table_mapping", "get_cdm_table", "get_source_profile", "count_records",
                          "update_field_mapping", "replace_table_mapping"}
    return state, tools


def _set_field(state: RepairState, table: str, field: str, expression: str) -> None:
    """Change one field of the spec directly (as a human or the designer could)."""
    tm = state.spec.mapping_for(table)
    for fm in tm.fields:
        if fm.target_field == field:
            fm.expression, fm.kind = expression, "expression"


@pytest.mark.postgres
def test_count_records_suppression(repair_env):
    state, tools = repair_env
    count = tools["count_records"].invoke

    # 202 x '2', 196 x '1' and 2 x '9': the rare group is withheld
    out = count({"table": "src.individuals", "group_by": ["sex"]})
    lines = out.splitlines()
    assert lines[0] == "src.individuals GROUP BY sex" and lines[1].split() == ["sex", "|", "n"]
    assert [x.split() for x in lines[3:-1]] == [["1", "|", "about", "200"], ["2", "|", "about", "200"]]
    assert lines[-1].startswith("(2 group(s) shown; one or more groups are withheld")

    # totals are rounded; what few people have, or few lack, is refused in the same words
    assert count({"table": "src.individuals"}) == "src.individuals: n = about 400"
    small = count({"table": "src.individuals", "filters": [{"column": "sex", "op": "=", "value": "9"}]})
    assert small.startswith("src.individuals WHERE sex = '9': not shown: fewer than 5 people match")
    none = count({"table": "src.individuals", "filters": [{"column": "sex", "op": "=", "value": "no such"}]})
    assert none == small.replace("'9'", "'no such'")

    # filters combine with AND
    out = count({"table": "src.clinic_visits", "group_by": ["visit_type"],
                 "filters": [{"column": "discharge_date", "op": "is_null"}]})
    assert "OPD" in out and "EMERG" in out and "IPD" not in out
    out = count({"table": "src.individuals", "filters": [{"column": "sex", "op": "in", "values": ["1", 2]},
                                                         {"column": "village", "op": "=", "value": "Tumaini"}]})
    assert "not shown" in out  # everyone in the village but 0 to 4 people has one of the two
    out = count({"table": "src.individuals", "filters": [{"column": "sex", "op": "=", "value": 2},
                                                         {"column": "village", "op": "=", "value": "Tumaini"}]})
    n = scalar(state.conn, f"SELECT COUNT(*) FROM {qi(state.schemas.src)}.individuals WHERE sex = '2' AND village = 'Tumaini'")
    assert out == f"src.individuals WHERE sex = 2 AND village = 'Tumaini': n = {about(n)}"
    # a pattern or a range could spell a value out
    assert count({"table": "src.individuals", "filters": [{"column": "village", "op": "like", "value": "T%"}]}).startswith(
        "REFUSED: 'like' filters are only for vocabulary tables")

    # limit: the largest groups are shown and the rest is announced
    out = count({"table": "src.individuals", "group_by": ["village"], "limit": 2})
    assert "Tumaini" in out and "Neema" in out and "Amani" not in out
    assert "(2 group(s) shown; there are more: raise limit" in out

    # two group columns; a column may be written as table.column
    out = count({"table": "{src}.clinic_visits", "group_by": ["clinic_visits.visit_type", "discharge_date"],
                 "filters": [{"column": "visit_type", "op": "<>", "value": "IPD"}]})
    assert "OPD" in out and "NULL" in out


@pytest.mark.postgres
def test_count_records_refusals(repair_env):
    state, tools = repair_env
    count = tools["count_records"].invoke

    def refused(inp, *words):
        out = count(inp)
        assert out.startswith("REFUSED:"), out
        for w in words:
            assert w in out, (w, out)

    # patient / visit keys: grouping by them would list patients with >= k records
    refused({"table": "src.clinic_visits", "group_by": ["individual_id"]}, "individual_id", "patient, visit or record key")
    refused({"table": "src.clinic_visits", "filters": [{"column": "individual_id", "op": "=", "value": "KH000001"}]})
    refused({"table": "src.clinic_visits", "group_by": ["visit_id"]}, "visit_id")
    refused({"table": "src.individuals", "group_by": ["hh_id"]}, "hh_id")
    # direct identifiers (from the profile, the name patterns, any case)
    refused({"table": "src.individuals", "group_by": ["first_name"]}, "direct identifier (PII)")
    refused({"table": "src.individuals", "group_by": ["Phone"]}, "phone")
    refused({"table": "src.individuals", "filters": [{"column": "last_name", "op": "like", "value": "A%"}]}, "PII")
    # CDM: person ids and every *_id except *_concept_id
    refused({"table": "cdm.person", "group_by": ["person_id"]}, "person identifier")
    refused({"table": "cdm.person", "filters": [{"column": "person_source_value", "op": "=", "value": "KH000001"}]})
    refused({"table": "cdm.visit_occurrence", "group_by": ["visit_occurrence_id"]}, "CDM *_id column")
    refused({"table": "cdm.condition_occurrence", "group_by": ["visit_occurrence_id"]})
    refused({"table": "cdm.drug_exposure", "filters": [{"column": "provider_id", "op": "is_null"}]})
    assert count({"table": "cdm.condition_occurrence", "group_by": ["condition_concept_id"]}).startswith("cdm.")
    assert count({"table": "cdm.visit_occurrence", "group_by": ["visit_source_value"]}).startswith("cdm.")
    # CDM fields that the spec fills from an identifier, from whole rows or across records
    _set_field(state, "visit_occurrence", "visit_source_value", "v.individual_id")
    refused({"table": "cdm.visit_occurrence", "group_by": ["visit_source_value"]}, "individual_id")
    _set_field(state, "visit_occurrence", "visit_source_value", "substr(v::text, 10, 8)")
    refused({"table": "cdm.visit_occurrence", "group_by": ["visit_source_value"]}, "whole source rows")
    _set_field(state, "visit_occurrence", "visit_source_value", "max(v.visit_type) OVER ()")
    refused({"table": "cdm.visit_occurrence", "filters": [{"column": "visit_source_value", "op": "like", "value": "O%"}]},
            "across records")
    # the id maps are never counted; the source_to_concept_map is
    refused({"table": "etl.person_map"}, "etl.person_map")
    refused({"table": "etl.visit_map", "group_by": ["person_source_value"]})
    refused({"table": "etl.person_map_retired"}, "etl.person_map_retired")
    refused({"table": "etl.visit_map_retired"})
    assert count({"table": "etl.source_to_concept_map"}).startswith("etl.source_to_concept_map: n")
    # only known tables, as <schema>.<table>
    assert count({"table": "individuals"}).startswith("ERROR: table must be '<schema>.<table>'")
    assert count({"table": "public.individuals"}).startswith("ERROR: table must be")
    assert count({"table": "vocab.person"}).startswith("ERROR: no table vocab.person")
    assert count({"table": "cdm.concept"}).startswith("ERROR: no table cdm.concept")
    assert count({"table": "src.nope"}).startswith("ERROR: no table src.nope")
    out = count({"table": "src.individuals", "group_by": ["nope"]})
    assert out.startswith("ERROR: src.individuals has no column 'nope'") and "village" in out
    with pytest.raises(Exception):  # at most 3 group columns, no unknown input fields
        count({"table": "src.individuals", "group_by": ["sex", "village", "dob", "sex"]})
    with pytest.raises(Exception):
        count({"table": "src.individuals", "sql": "SELECT 1"})

    # without a profile, identifiers are recognised by name
    state.profile = None
    refused({"table": "src.clinic_visits", "group_by": ["individual_id"]}, "patient, visit or record key")
    refused({"table": "src.clinic_visits", "group_by": ["visit_id"]})
    refused({"table": "src.individuals", "group_by": ["first_name"]}, "PII")
    assert "OPD" in count({"table": "src.clinic_visits", "group_by": ["visit_type"]})


@pytest.mark.postgres
def test_count_records_vocabulary_is_not_suppressed(repair_env):
    state, tools = repair_env
    count = tools["count_records"].invoke
    out = count({"table": "vocab.concept", "group_by": ["vocabulary_id"]})
    assert "Visit" in out and "Gender" in out and "Type Concept" in out  # 3, 2 and 1 concepts
    assert "not suppressed" in out and "withheld" not in out
    out = count({"table": "vocab.concept", "group_by": ["concept_code"],
                 "filters": [{"column": "vocabulary_id", "op": "=", "value": "ICD10"},
                             {"column": "concept_code", "op": "in", "values": ["J18.9", "J189", "E11.9", "E119"]}]})
    rows = out.splitlines()[3:-1]
    assert [r.split() for r in rows] == [["E11.9", "|", "1"], ["J18.9", "|", "1"]] and "(2 group(s) shown" in out
    assert count({"table": "vocab.concept", "filters": [{"column": "concept_id", "op": "=", "value": 8507}]}) == (
        "vocab.concept WHERE concept_id = 8507: n = 1")
    assert count({"table": "vocab.source_to_concept_map"}).startswith("ERROR: no table")


@pytest.mark.postgres
def test_count_records_without_values(repair_env):
    state, tools = repair_env
    state.cfg = state.cfg.model_copy(update={"privacy": state.cfg.privacy.model_copy(update={"send_values_to_llm": False})})
    count = tools["count_records"].invoke
    out = count({"table": "src.clinic_visits", "group_by": ["visit_type"]})
    assert out.startswith("REFUSED: privacy.send_values_to_llm is false") and "OPD" not in out
    assert count({"table": "cdm.condition_occurrence", "group_by": ["condition_concept_id"]}).startswith("cdm.")
    assert "Visit" in count({"table": "vocab.concept", "group_by": ["vocabulary_id"]})
    assert count({"table": "src.clinic_visits", "filters": [{"column": "visit_type", "op": "=", "value": "OPD"}]}) == (
        "src.clinic_visits WHERE visit_type = 'OPD': n = about 720")


@pytest.mark.postgres
def test_count_records_binds_values(repair_env):
    state, tools = repair_env
    count = tools["count_records"].invoke
    evil = "x'; DROP TABLE y; --"
    execute(state.conn, f"CREATE TABLE {qi(state.schemas.src)}.y (a int)")
    state.conn.commit()
    out = count({"table": "src.individuals", "filters": [{"column": "sex", "op": "=", "value": evil}]})
    assert out.startswith("src.individuals WHERE sex = ") and "not shown" in out
    out = count({"table": "src.individuals", "group_by": ["sex"],
                 "filters": [{"column": "village", "op": "not_in", "values": [evil, "') OR TRUE --"]}]})
    assert "not shown" in out
    assert count({"table": "src.individuals", "group_by": ['sex"; DROP TABLE y; --']}).startswith("ERROR: src.individuals has no column")
    assert count({"table": 'src.y"; DROP TABLE y; --'}).startswith("ERROR")
    assert scalar(state.conn, f"SELECT COUNT(*) FROM {qi(state.schemas.src)}.y") == 0  # still there
    # a wrong value type comes back as the one fixed error text
    out = count({"table": "cdm.condition_occurrence", "filters": [{"column": "condition_concept_id", "op": "=",
                                                                   "value": "abc"}]})
    assert out == repair.COUNT_RECORDS_FAILED
    assert count({"table": "src.individuals", "filters": [{"column": "sex", "op": "="}]}).startswith(
        "ERROR: filter on sex: op '=' needs a `value`")
    assert count({"table": "src.individuals", "filters": [{"column": "sex", "op": "in"}]}).startswith("ERROR")
    assert scalar(state.conn, f"SELECT COUNT(*) FROM {qi(state.schemas.src)}.individuals") == 400


@pytest.mark.postgres
def test_repair_counts_and_explains_read_dates_as_the_build_does(repair_env):
    """The agent's counts and its edits' EXPLAIN run under the build's session settings: a
    month-first date the server's own DateStyle would accept is an error, as in the build."""
    state, tools = repair_env
    count = tools["count_records"].invoke
    assert scalar(state.conn, "SELECT '03/04/2020'::date IS NOT NULL") is True  # the server's DateStyle reads it
    on = {"table": "cdm.visit_occurrence", "filters": [{"column": "visit_start_date", "op": "=", "value": "03/04/2020"}]}
    assert count(on) == repair.COUNT_RECORDS_FAILED  # the database's error, given as the one fixed text
    iso = {"table": "cdm.visit_occurrence", "filters": [{"column": "visit_start_date", "op": "=", "value": "2020-03-04"}]}
    assert count(iso).startswith("cdm.visit_occurrence WHERE visit_start_date = '2020-03-04': n")

    tm = state.spec.mapping_for("death").model_copy(deep=True)
    fm = next(f for f in tm.fields if f.target_field == "death_date")
    fm.kind, fm.expression = "expression", "'03/04/2020'::date"
    error = validate_mapping(tm, state.spec, state.conn, state.schemas, state.cfg, events=_told())
    assert error is not None and error.startswith("EXPLAIN failed: date/time field value out of range")
    fm.expression = "'2020/03/04'::date"  # year first reads the same under every DateStyle
    assert validate_mapping(tm, state.spec, state.conn, state.schemas, state.cfg, events=_told()) is None


@pytest.mark.postgres
def test_read_tools(repair_env):
    state, tools = repair_env
    text = tools["get_table_mapping"].invoke({"target_table": "visit_occurrence"})
    assert "target_field: visit_end_date" in text and "INSERT INTO" in text and state.schemas.cdm in text
    assert tools["get_table_mapping"].invoke({"target_table": "specimen"}).startswith("ERROR: no mapping")
    assert "visit_end_date" in tools["get_cdm_table"].invoke({"table": "visit_occurrence"})
    assert tools["get_cdm_table"].invoke({"table": "nope"}).startswith("ERROR")
    profile = tools["get_source_profile"].invoke({"table": "individuals"})
    assert "first_name" in profile and "PII - values withheld" in profile
    assert tools["get_source_profile"].invoke({"table": "nope"}).startswith("ERROR")
    state.profile = None
    assert tools["get_source_profile"].invoke({"table": "individuals"}) == "profile not available"
    with pytest.raises(Exception):  # unknown input fields are rejected by the input model
        tools["get_cdm_table"].invoke({"table": "person", "extra": 1})


@pytest.mark.postgres
def test_update_field_mapping(repair_env):
    state, tools = repair_env
    original = state.spec
    update = tools["update_field_mapping"].invoke

    out = update({"target_table": "visit_occurrence", "target_field": "visit_end_date", "kind": "expression",
                  "expression": "v.no_such_column::date", "rationale": "typo"})
    assert out.startswith("REJECTED: the database cannot read its SQL") and "no_such_column" in out
    assert update({"target_table": "visit_occurrence", "target_field": "bogus", "kind": "null",
                   "rationale": "x"}).startswith("REJECTED")
    assert update({"target_table": "specimen", "target_field": "specimen_id", "kind": "auto_id",
                   "rationale": "x"}).startswith("REJECTED: no mapping")
    assert update({"target_table": "visit_occurrence", "target_field": "visit_end_date", "kind": "vocab_code",
                   "expression": "v.visit_date", "rationale": "x"}).startswith("REJECTED: does not compile")
    assert state.spec is original and state.actions == []

    # the current logic again (whatever the rationale) is a no-op, not a repair
    out = update({"target_table": "visit_occurrence", "target_field": "visit_end_date", "kind": "expression",
                  "expression": "v.discharge_date::date", "rationale": "same"})
    assert out.startswith("UNCHANGED:") and state.spec is original and state.actions == []

    out = update({"target_table": "visit_occurrence", "target_field": "visit_end_date", "kind": "expression",
                  "expression": VISIT_END_FIX, "rationale": "Outpatient visits end on their start date."})
    assert out.startswith("OK:")
    fm = next(f for f in state.spec.mapping_for("visit_occurrence").fields if f.target_field == "visit_end_date")
    assert fm.expression == VISIT_END_FIX and fm.rationale.startswith("Outpatient")
    old = next(f for f in original.mapping_for("visit_occurrence").fields if f.target_field == "visit_end_date")
    assert old.expression == "v.discharge_date::date"  # the input spec is not mutated
    (action,) = state.actions
    assert (action.iteration, action.target_table, action.target_field) == (1, "visit_occurrence", "visit_end_date")
    assert action.change == f"expression: v.discharge_date::date → expression: {VISIT_END_FIX}"
    assert action.trigger == "isRequired.visit_occurrence.visit_end_date"
    again = update({"target_table": "visit_occurrence", "target_field": "visit_end_date", "kind": "expression",
                    "expression": VISIT_END_FIX, "rationale": "a different rationale"})
    assert again.startswith("UNCHANGED:") and len(state.actions) == 1

    # a field that was not mapped yet is added
    out = update({"target_table": "visit_occurrence", "target_field": "visit_end_datetime", "kind": "expression",
                  "expression": "v.visit_date::timestamp", "rationale": "x"})
    assert out.startswith("OK:") and state.actions[-1].change.startswith("(unmapped) → expression")


@pytest.mark.postgres
def test_update_field_mapping_rejects_unsafe_sql(repair_env):
    state, tools = repair_env
    before = state.spec

    def rejected(inp, *words):
        base = {"target_table": "visit_occurrence", "target_field": "visit_end_date", "kind": "expression",
                "rationale": "x"}
        out = tools["update_field_mapping"].invoke({**base, **inp})
        assert out.startswith("REJECTED:"), out
        for w in words:
            assert w in out, (w, out)

    rejected({"expression": "v.visit_date::date; DROP TABLE x"}, "';'")
    rejected({"expression": "pg_read_file('/etc/passwd')::date"}, "pg_read_file")
    rejected({"expression": "(SELECT max(x) FROM pg_catalog.pg_authid)::date"}, "pg_catalog")
    # direct identifiers are never loaded into the CDM (qualified or not)
    rejected({"target_table": "person", "target_field": "gender_source_value", "expression": "i.first_name"},
             "individuals.first_name", "never be loaded")
    rejected({"target_table": "person", "target_field": "gender_source_value", "expression": "upper(phone)"}, "phone")
    # the person and visit keys must come from the id maps
    rejected({"target_table": "person", "target_field": "person_id", "kind": "auto_id"}, "cannot be auto_id",
             "person_id must use kind person_id")
    rejected({"target_field": "visit_occurrence_id", "kind": "auto_id"}, "cannot be auto_id", "visit id map")
    rejected({"target_table": "condition_occurrence", "target_field": "person_id", "expression": "d.individual_id::int"},
             "condition_occurrence.person_id must use kind person_id")
    assert state.spec is before and state.actions == []


@pytest.mark.postgres
def test_repair_refuses_a_dedup_order_that_draws(repair_env):
    """random() in a dedup_order would silence etlKeyConflict while the row loaded is a draw."""
    state, tools = repair_env
    tm = state.spec.mapping_for("person").model_dump(mode="json")
    for order in ("random()", "i.sex DESC, random()"):
        out = tools["replace_table_mapping"].invoke({"target_table": "person", "rationale": "x",
                                                     "mapping_yaml": yaml.safe_dump({**tm, "dedup_order": order})})
        assert out.startswith("REJECTED:") and "changes from call to call" in out, out
    assert state.actions == []


@pytest.mark.postgres
def test_repair_refuses_a_second_mapping_of_the_same_codes(repair_env):
    """A copy of a mapping for a subset of its rows loads those rows twice, and no check counts
    records loaded twice (the larger denominators even make rate checks pass): refused. A mapping
    of another code column of the same table (a secondary diagnosis) adds records: applied."""
    state, tools = repair_env
    replace = tools["replace_table_mapping"].invoke
    tm = state.spec.mapping_for("condition_occurrence").model_dump(mode="json")
    copy_ = {**copy.deepcopy(tm), "where": "d.dx_date >= '2021-01-01'"}
    out = replace({"target_table": "condition_occurrence", "mapping_index": 1, "rationale": "x",
                   "mapping_yaml": yaml.safe_dump(copy_)})
    assert out.startswith("REJECTED: condition_occurrence mapping #0 already reads the same codes"), out
    assert "loaded twice" in out and state.actions == []
    other = copy.deepcopy(tm)
    for fm in other["fields"]:
        if fm["expression"] == "d.icd10":
            fm["expression"] = "upper(d.icd10)"  # stands for another column of codes
    assert replace({"target_table": "condition_occurrence", "mapping_index": 1, "rationale": "x",
                    "mapping_yaml": yaml.safe_dump(other)}).startswith("OK:")


@pytest.mark.postgres
def test_identifier_keyed_mappings_stay_editable(repair_env):
    """A mapping whose person key reads an identifier column (a clinic's patient number, here the
    phone) loads only the integer person_id: its other fields may still be repaired, as the
    validator allows. A value field that loads the identifier is still refused, and a column that
    privacy.not_pii_columns clears is not an identifier, whatever its name."""
    state, tools = repair_env
    tm = state.spec.mapping_for("person")
    key = next(f for f in tm.fields if f.target_field == "person_id")
    key.expression = "COALESCE(i.individual_id, 'TEL:' || i.phone)"  # as a person designed it
    update = tools["update_field_mapping"].invoke
    out = update({"target_table": "person", "target_field": "gender_source_value", "kind": "expression",
                  "expression": "upper(i.sex)", "rationale": "x"})
    assert out.startswith("OK:"), out
    out = update({"target_table": "person", "target_field": "person_source_value", "kind": "expression",
                  "expression": "i.phone", "rationale": "x"})
    assert out.startswith("REJECTED:") and "individuals.phone" in out and "never be loaded" in out, out
    # a name that looks like an identifier, cleared by a person: a value field may load it
    from omop_agent.quality.repair import _pii_tokens

    loading = tm.model_copy(update={"fields": [f.model_copy(update={"expression": "i.phone"})
                                               if f.target_field == "person_source_value" else f for f in tm.fields]})
    assert "individuals.phone" in _pii_tokens(state, loading)
    quoted = loading.model_copy(update={"fields": [f.model_copy(update={"expression": f.expression.replace("i.phone", 'i."phone"')})
                                                   if f.expression else f for f in loading.fields]})
    assert not any("i.phone" in (f.expression or "") for f in quoted.fields)
    assert "individuals.phone" in _pii_tokens(state, quoted)  # a quoted name is the column it names
    state.cfg = state.cfg.model_copy(update={"privacy": state.cfg.privacy.model_copy(
        update={"not_pii_columns": ["individuals.phone"]})})
    assert "individuals.phone" not in _pii_tokens(state, loading)



@pytest.mark.postgres
@pytest.mark.parametrize("expression", [
    "left(to_jsonb(i)::text, 200)",
    "(SELECT MIN(z.f) FROM src.individuals AS z(a, b, c, d, e, f) WHERE z.a = i.individual_id)",
])
def test_repair_refuses_identifier_reads_found_by_the_database(repair_env, expression):
    state, tools = repair_env
    expression = expression.replace("src.", state.schemas.src + ".")
    out = tools["update_field_mapping"].invoke({"target_table": "person", "target_field": "person_source_value",
                                                "kind": "expression", "expression": expression, "rationale": "x"})
    assert out.startswith("REJECTED:") and "individuals.first_name" in out and "never be loaded" in out, out

@pytest.mark.postgres
def test_repair_refuses_reads_the_identifier_check_cannot_judge(repair_env):
    """The repair agent's edit check passes the profile's tables to the identifier check: a read of
    a staging table the profile does not describe, or a call of a function the site made, is
    refused."""
    state, tools = repair_env
    src = state.schemas.src
    execute(state.conn, f"CREATE TABLE {src}.extra AS SELECT individual_id, phone FROM {src}.individuals;"
                        f"CREATE FUNCTION {src}.lookup(k text) RETURNS text LANGUAGE sql STABLE AS "
                        f"'SELECT min(phone) FROM {src}.individuals WHERE individual_id = k'")
    state.conn.commit()
    try:
        for expression in [f"(SELECT MIN(x.individual_id) FROM {src}.extra x)", f"{src}.lookup(i.individual_id)"]:
            out = tools["update_field_mapping"].invoke({"target_table": "person", "target_field": "person_source_value",
                                                        "kind": "expression", "expression": expression,
                                                        "rationale": "x"})
            assert out.startswith("REJECTED:") and ("whose reads the check cannot follow" in out
                                                    or "could not check which source columns" in out), (expression, out)
    finally:
        execute(state.conn, f"DROP TABLE {src}.extra; DROP FUNCTION {src}.lookup(text)")
        state.conn.commit()


@pytest.mark.postgres
def test_replace_table_mapping(repair_env):
    state, tools = repair_env
    replace = tools["replace_table_mapping"].invoke
    tm = state.spec.mapping_for("condition_occurrence").model_dump(mode="json")
    normalised = "CASE WHEN d.icd10 ~ '^[A-Z][0-9]{3}$' THEN substr(d.icd10,1,3)||'.'||substr(d.icd10,4) ELSE d.icd10 END"

    # the same mapping (rationales aside) is a no-op
    same = {**tm, "rationale": "reworded", "fields": list(reversed(tm["fields"]))}
    assert replace({"target_table": "condition_occurrence", "mapping_yaml": yaml.safe_dump(same),
                    "rationale": "x"}).startswith("UNCHANGED:")
    assert state.actions == []

    for fm in tm["fields"]:
        if fm["target_field"] == "condition_concept_id":
            fm["expression"] = normalised

    assert replace({"target_table": "condition_occurrence", "mapping_yaml": "fields: [", "rationale": "x"}).startswith(
        "REJECTED: invalid YAML")
    assert "not 'condition_occurrence'" in replace({"target_table": "condition_occurrence",
                                                    "mapping_yaml": "target_table: person", "rationale": "x"})
    assert replace({"target_table": "condition_occurrence", "mapping_yaml": "source: 3",
                    "rationale": "x"}).startswith("REJECTED: not a valid TableMapping")
    assert replace({"target_table": "condition_occurrence", "mapping_yaml": yaml.safe_dump(tm), "rationale": "x",
                    "mapping_index": 5}).startswith("REJECTED: condition_occurrence has 1 mapping")

    # source and join tables: staged tables or {src}/{vocab}/{etl}-qualified only
    for table in ["{cdm}.person", "pg_catalog.pg_authid", f"{state.schemas.src}.diagnoses",
                  "(SELECT * FROM {src}.individuals)", "no_such_table"]:
        bad = {**tm, "source": {"table": table, "alias": "d"}}
        out = replace({"target_table": "condition_occurrence", "mapping_yaml": yaml.safe_dump(bad), "rationale": "x"})
        assert out.startswith("REJECTED:") and "table" in out, (table, out)
    join = {**copy.deepcopy(tm), "joins": [{"table": "{src}.individuals", "alias": "i", "join_type": "left",
                                            "on": "i.individual_id = d.individual_id"}]}
    for fm in join["fields"]:
        if fm["target_field"] == "condition_source_value":
            fm["expression"] = "i.first_name"
    out = replace({"target_table": "condition_occurrence", "mapping_yaml": yaml.safe_dump(join), "rationale": "x"})
    assert out.startswith("REJECTED:") and "individuals.first_name" in out
    # the repair agent may not remove records or data to make a check pass
    filtered = {**tm, "where": "d.icd10 IS NOT NULL"}
    out = replace({"target_table": "condition_occurrence", "mapping_yaml": yaml.safe_dump(filtered), "rationale": "x"})
    assert out.startswith("REJECTED:") and "adds the filter" in out and "may not remove records" in out
    inner = {**copy.deepcopy(tm), "joins": [{"table": "{src}.individuals", "alias": "i", "join_type": "inner",
                                             "on": "i.individual_id = d.individual_id"}]}
    out = replace({"target_table": "condition_occurrence", "mapping_yaml": yaml.safe_dump(inner), "rationale": "x"})
    assert out.startswith("REJECTED:") and "inner join" in out
    blank = copy.deepcopy(tm)
    for fm in blank["fields"]:
        if fm["target_field"] == "condition_source_value":
            fm.update(kind="null", expression=None)
    out = replace({"target_table": "condition_occurrence", "mapping_yaml": yaml.safe_dump(blank), "rationale": "x"})
    assert out.startswith("REJECTED:") and "blanks condition_occurrence.condition_source_value" in out
    out = tools["update_field_mapping"].invoke({"target_table": "condition_occurrence",
                                                "target_field": "condition_source_value", "kind": "null",
                                                "rationale": "x"})
    assert out.startswith("REJECTED:") and "blanks" in out
    bad_where = {**tm, "where": "d.icd10 IS NOT NULL; DELETE FROM x"}
    assert replace({"target_table": "condition_occurrence", "mapping_yaml": yaml.safe_dump(bad_where),
                    "rationale": "x"}).startswith("REJECTED:")
    assert state.actions == []

    out = replace({"target_table": "condition_occurrence", "mapping_yaml": yaml.safe_dump(tm),
                   "rationale": "ICD-10 codes are sometimes written without the dot."})
    assert out.startswith("OK:"), out
    (action,) = state.actions
    assert action.target_field is None and "condition_concept_id: vocab_code: d.icd10" in action.change
    assert state.spec.mapping_for("condition_occurrence").where is None


@pytest.mark.postgres
def test_dry_run_guard_rejects_nulling_edit(repair_env):
    """An edit that makes a required start date NULL is accepted during the agent run, with a note that
    it is counted after the run; the dry run after the run (``validate_mapping`` with the mapping at
    the start of the round) refuses it with the count."""
    from omop_agent.etl.runner import run_etl

    state, tools = repair_env
    conn, schemas = state.conn, state.schemas
    run_etl(conn, schemas, state.spec, state.cfg)  # the id maps, as after the build the repair follows
    update = tools["update_field_mapping"].invoke
    before = state.spec
    current = before.mapping_for("visit_occurrence")

    def after_the_run() -> str | None:
        return validate_mapping(state.spec.mapping_for("visit_occurrence"), state.spec, conn, schemas, state.cfg,
                                old=current, events=_told())

    opd = int(scalar(conn, f"SELECT COUNT(*) FROM {schemas.src}.clinic_visits WHERE visit_type <> 'IPD'"))
    # making a required start date NULL would drop records: accepted as counted, refused after the run
    out = update({"target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
                  "expression": "CASE WHEN v.visit_type = 'IPD' THEN v.visit_date::date END",
                  "rationale": "only inpatient stays have a reliable date"})
    assert out.startswith("OK:") and repair.COUNTED_EDIT in out, out
    refused = after_the_run()
    assert refused.startswith(f"it would drop {opd} rows of visit_occurrence"), refused
    assert "visit_occurrence.visit_start_date becomes NULL" in refused
    # also inside a replaced mapping
    state.spec, state.actions = before, []
    tm = before.mapping_for("visit_occurrence").model_dump()
    for fm in tm["fields"]:
        if fm["target_field"] == "visit_start_date":
            fm["expression"] = "to_date(v.facility, 'DD/MM/YYYY')"  # the wrong column: no value is a date
    out = tools["replace_table_mapping"].invoke({"target_table": "visit_occurrence", "mapping_yaml": yaml.safe_dump(tm),
                                                 "rationale": "x"})
    assert out.startswith("OK:") and repair.COUNTED_EDIT in out, out
    assert after_the_run().startswith("it would drop")
    # an edit that keeps every value passes; so does one to a field that does not drop rows
    state.spec, state.actions = before, []
    out = update({"target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
                  "expression": "to_date(v.visit_date, 'YYYY-MM-DD')", "rationale": "explicit template"})
    assert out.startswith("OK:"), out
    assert after_the_run() is None
    state.spec, state.actions = before, []
    out = update({"target_table": "visit_occurrence", "target_field": "visit_start_datetime", "kind": "expression",
                  "expression": "CASE WHEN v.visit_type = 'IPD' THEN v.visit_date::timestamp END", "rationale": "x"})
    assert out.startswith("OK:") and repair.UNCOUNTED_EDIT in out, out
    assert after_the_run() is None
    # a constant NULL drops every row too
    state.spec, state.actions = before, []
    out = update({"target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "constant",
                  "expression": "NULL", "rationale": "x"})
    assert out.startswith("OK:"), out
    assert after_the_run().startswith("it would drop")
    state.spec, state.actions = before, []
    # with the source alias renamed, the old value does not fit the new mapping: the records of the
    # two cannot be paired, and the edit is refused
    current = state.spec.mapping_for("visit_occurrence")
    renamed = yaml.safe_load(yaml.safe_dump(current.model_dump()).replace("v.", "q."))
    renamed["source"]["alias"] = "q"
    for fm in renamed["fields"]:
        if fm["target_field"] == "visit_start_date":
            fm["expression"] = "CASE WHEN q.visit_type <> 'IPD' THEN q.visit_date::date END"
    new_tm = type(current).model_validate(renamed)
    assert repair.drop_guard(current, new_tm, state.spec, conn, schemas, state.cfg) == repair._unpaired_issue(
        "visit_occurrence", "visit_start_date")
    # a current mapping that cannot be planned never loaded a record: there is nothing to drop, and
    # the repair agent may fix it
    broken = _with_field(current, "visit_start_date", "v.no_such_column::date")
    assert repair.drop_guard(broken, new_tm, state.spec, conn, schemas, state.cfg) is None
    _set_field(state, "visit_occurrence", "visit_start_date", "v.no_such_column::date")
    state.actions.clear()
    out = update({"target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
                  "expression": "v.visit_date::date", "rationale": "the column is visit_date"})
    assert out.startswith("OK:"), out


@pytest.mark.postgres
def test_dry_run_guard_rejects_invented_values(repair_env):
    """A required field whose NULL drops the row must not get a value the source does not hold: a
    fallback onto a literal birth year, a constant or the build date brings back people (deaths)
    the CDM convention leaves out. A fallback onto another source column is a fix."""
    from omop_agent.etl.runner import run_etl

    state, tools = repair_env
    run_etl(state.conn, state.schemas, state.spec, state.cfg)
    update = tools["update_field_mapping"].invoke
    before = state.spec
    for table, field, kind, expression in [
        ("person", "year_of_birth", "expression", "COALESCE(EXTRACT(YEAR FROM to_date(i.dob, 'DD/MM/YYYY'))::int, 1900)"),
        ("person", "year_of_birth", "constant", "1900"),
        ("death", "death_date", "expression", "COALESCE(x.dod::date, CURRENT_DATE)"),
        ("death", "death_date", "expression", "CASE WHEN x.dod IS NULL THEN DATE '2000-01-01' ELSE x.dod::date END"),
        ("visit_occurrence", "visit_start_date", "expression", "COALESCE(v.visit_date::date, now()::date)"),
    ]:
        out = update({"target_table": table, "target_field": field, "kind": kind, "expression": expression,
                      "rationale": "fill the missing values"})
        assert out.startswith(f"REJECTED: it would give {table}.{field} a value of its own"), (expression, out)
        assert state.spec is before and state.actions == []
    # another source column, or another layout of the same column, is read from the source: applied
    out = update({"target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
                  "expression": "COALESCE(v.visit_date::date, v.discharge_date::date)", "rationale": "x"})
    assert out.startswith("OK:"), out
    out = update({"target_table": "person", "target_field": "year_of_birth", "kind": "expression",
                  "expression": "EXTRACT(YEAR FROM COALESCE(to_date(i.dob, 'DD/MM/YYYY'), to_date(i.dob, 'YYYY-MM-DD')))::int",
                  "rationale": "x"})
    assert out.startswith("OK:"), out


class _Told:
    """Where ``validate_mapping`` reports what its guards could not judge, kept for a test."""

    def __init__(self) -> None:
        self.failed: list[tuple] = []
        self.skipped: list[tuple] = []

    def guard_failed(self, guard, table, field, error, cause, plan_error=None) -> None:
        self.failed.append((guard, table, field, error, cause, plan_error))

    def guard_skipped(self, guard, table) -> None:
        self.skipped.append((guard, table))


def _told() -> _Told:
    return _Told()


def _with_field(tm, field: str, expression: str, kind: str | None = None):
    """``tm`` with one field's expression (and kind) changed."""
    return tm.model_copy(update={"fields": [
        f.model_copy(update={"expression": expression, "kind": kind or f.kind}) if f.target_field == field else f
        for f in tm.fields]})


def _listed(values) -> str:
    return ", ".join(f"'{v}'" for v in values) or "'no such value'"


@pytest.mark.postgres
@pytest.mark.parametrize("k", [None, 3, 8])  # the project's default (5), and two other minimum cell counts
def test_dry_run_guards_give_the_same_answer_below_k(repair_env, k):
    """Every dry-run guard answer the repair agent gets is the same for 0 and for any 1..k-1 affected
    records (as count_records shows both as <k), and a refusal from k records on: a required field
    made NULL (an edit whose records cannot be paired with the current ones, after an alias rename,
    is refused whatever it changes), a visit key taken away, closed episodes opened, open episodes closed; and whether an edit gives
    such a field a value of its own is judged without reading records."""
    from omop_agent.etl.runner import run_etl

    state, _ = repair_env
    conn, schemas, cfg, src = state.conn, state.schemas, state.cfg, state.schemas.src
    if k is not None:
        cfg.privacy.min_cell_count = k
    k = cfg.privacy.min_cell_count
    spec = state.spec
    # ten people with one episode are made open-ended (for the closing edit), ten get one shared
    # placeholder exit date; the others keep their own exits
    singles = [next(iter(r.values())) for r in conn.execute(
        f"SELECT individual_id FROM {src}.residency_episodes WHERE end_date::date < DATE '2099-01-01' "
        "AND end_date::date <> start_date::date GROUP BY individual_id HAVING COUNT(*) = 1 "
        "ORDER BY individual_id").fetchall()]
    open_ids, placeholder_ids, rest = singles[:10], singles[10:20], singles[20:]
    execute(conn, f"UPDATE {src}.residency_episodes SET end_date = NULL WHERE individual_id = ANY(%s)", [open_ids])
    execute(conn, f"UPDATE {src}.residency_episodes SET end_date = '2001-01-01' WHERE individual_id = ANY(%s)",
            [placeholder_ids])
    conn.commit()
    assert run_etl(conn, schemas, spec, cfg).ok  # the id maps the counts join, as after the build
    real_exit = [next(iter(r.values())) for r in conn.execute(  # distinct real exits
        f"SELECT DISTINCT ON (end_date::date) individual_id FROM {src}.residency_episodes "
        "WHERE individual_id = ANY(%s) ORDER BY end_date::date, individual_id", [rest]).fetchall()]
    visits = [next(iter(r.values())) for r in conn.execute(
        f"SELECT v.visit_id FROM {src}.clinic_visits v JOIN {src}.individuals i USING (individual_id) "
        "WHERE v.visit_date IS NOT NULL ORDER BY v.visit_id").fetchall()]
    one_dx = [next(iter(r.values())) for r in conn.execute(
        f"SELECT d.visit_id FROM {src}.diagnoses d JOIN {src}.individuals i USING (individual_id) "
        "WHERE d.visit_id IS NOT NULL GROUP BY d.visit_id HAVING COUNT(*) = 1 ORDER BY d.visit_id").fetchall()]
    assert min(len(open_ids), len(placeholder_ids), len(real_exit), len(visits), len(one_dx)) >= 9

    visit_tm = spec.mapping_for("visit_occurrence")
    renamed = type(visit_tm).model_validate(
        yaml.safe_load(yaml.safe_dump(visit_tm.model_dump()).replace("v.", "q.")) | {"source": {
            "table": visit_tm.source.table, "alias": "q"}})
    period = spec.mapping_for("observation_period")
    end = "observation_period_end_date"
    cases = {
        # what is edited -> (old mapping, the new mapping that affects these ids, the refusal's start)
        "drop": (visit_tm, lambda ids: _with_field(visit_tm, "visit_start_date",
                 f"CASE WHEN v.visit_id IN ({_listed(ids)}) THEN NULL ELSE v.visit_date::date END"),
                 visits, "it would drop {k} rows of visit_occurrence"),
        "visit key": (spec.mapping_for("condition_occurrence"), lambda ids: _with_field(
                 spec.mapping_for("condition_occurrence"), "visit_occurrence_id",
                 f"CASE WHEN d.visit_id IN ({_listed(ids)}) THEN NULL ELSE d.visit_id END"),
                 one_dx, "it would take the visit key away from {k} rows of condition_occurrence"),
        "opened": (period, lambda ids: _with_field(period, end,
                   f"CASE WHEN r.individual_id IN ({_listed(ids)}) THEN NULL ELSE r.end_date::date END"),
                   real_exit, "it would turn {k} closed episodes of observation_period into open ones"),
        "closed": (period, lambda ids: _with_field(period, end,
                   f"CASE WHEN r.individual_id IN ({_listed(ids)}) THEN r.start_date::date ELSE r.end_date::date END"),
                   open_ids, "it would close {k} open episodes of observation_period on their start date"),
    }
    for what, (old, edit, ids, refusal) in cases.items():
        answers = {n: validate_mapping(edit(ids[:n]), spec, conn, schemas, cfg, old=old, events=_told())
                   for n in (0, 1, k - 1, k)}
        assert answers[0] is None, (what, answers)
        assert answers[1] == answers[0] and answers[k - 1] == answers[0], (what, answers)
        assert answers[k] is not None and answers[k].startswith(refusal.format(k=k)), (what, answers)

    # after an alias rename the records of the two mappings cannot be paired: one fixed refusal,
    # whatever the edit changes
    import omop_agent.quality.repair as repair

    def renamed_edit(ids):
        return _with_field(renamed, "visit_start_date",
                           f"CASE WHEN q.visit_id IN ({_listed(ids)}) THEN NULL ELSE q.visit_date::date END")

    unpaired = repair._unpaired_issue("visit_occurrence", "visit_start_date")
    for n in (0, 1, k - 1, k):
        assert validate_mapping(renamed_edit(visits[:n]), spec, conn, schemas, cfg, old=visit_tm,
                                events=_told()) == unpaired, n

    # a placeholder exit date shared by at least k episodes may become NULL, and one real exit more
    # (fewer than k) does not change the answer
    def opened(ids) -> str | None:
        return validate_mapping(cases["opened"][1](ids), spec, conn, schemas, cfg, old=period, events=_told())

    assert opened(placeholder_ids) is None
    assert opened(placeholder_ids + real_exit[:1]) is None
    assert opened(placeholder_ids + real_exit[:k - 1]) is None
    assert opened(placeholder_ids + real_exit[:k]).startswith(f"it would turn {len(placeholder_ids) + k} closed")
    # a date shared by fewer than k is no placeholder: those episodes have real exits too
    assert opened(placeholder_ids[:k - 1] + real_exit[:1]).startswith(f"it would turn {k} closed")

    # a fallback onto a subquery: refused whatever the subquery finds, with a text that holds no count
    def filled(ids) -> str | None:
        subquery = (f"(SELECT max(w.visit_date::date) FROM {{src}}.clinic_visits w "
                    f"WHERE w.visit_id IN ({_listed(ids)}))")
        new = _with_field(visit_tm, "visit_start_date", f"COALESCE(v.visit_date::date, {subquery})")
        return validate_mapping(new, spec, conn, schemas, cfg, old=visit_tm, events=_told())

    answers = {n: filled(visits[:n]) for n in (0, 1, k - 1, k)}
    assert len(set(answers.values())) == 1 and answers[0] is not None, answers
    assert "cannot judge" in answers[0] and not re.search(r"\d", answers[0]), answers[0]


@pytest.mark.postgres
def test_filled_guard_fails_closed(repair_env, monkeypatch):
    """The check that a required field gets no value of its own refuses the edit, with a fixed text
    (no error text, no count), when it cannot decide: its probe fails to build, or errors on what it
    computes. A probe that the database cancels at its statement timeout ends the repair loop
    (RepairStopped), and the model is told nothing."""
    import omop_agent.etl.compiler as compiler
    import omop_agent.quality.repair as repair

    state, _ = repair_env
    conn, schemas, cfg = state.conn, state.schemas, state.cfg
    old = state.spec.mapping_for("visit_occurrence")

    def guard(expression: str) -> str | None:
        return repair._filled_issue(old, _with_field(old, "visit_start_date", expression), conn, schemas, cfg)

    # judged without reading records: a literal fallback is refused, another source column is not
    assert guard("COALESCE(v.visit_date::date, DATE '2000-01-01')").startswith(
        "it would give visit_occurrence.visit_start_date a value of its own")
    assert guard("COALESCE(v.visit_date::date, v.discharge_date::date)") is None
    assert guard("COALESCE(visit_date::date, discharge_date::date)") is None  # unqualified, as the build reads it
    # a fallback that reads a table, any table, is not judged
    vocab = guard("COALESCE(v.visit_date::date, (SELECT min(c.valid_start_date) FROM {vocab}.concept c))")
    assert vocab is not None and "cannot judge" in vocab, vocab
    # the current expression cannot be judged while the new one gives a value: refused the same way
    reads = _with_field(old, "visit_start_date",
                        "COALESCE(v.visit_date::date, (SELECT min(c.valid_start_date) FROM {vocab}.concept c))")
    literal = _with_field(old, "visit_start_date", "COALESCE(v.visit_date::date, DATE '2000-01-01')")
    assert repair._filled_issue(reads, literal, conn, schemas, cfg) == vocab
    # it errors
    errors = guard("COALESCE(v.visit_date::date, (1 / 0)::text::date)")
    assert errors is not None and "cannot judge" in errors and "division" not in errors, errors
    # it times out: the repair loop ends
    monkeypatch.setattr(repair, "COUNT_TIMEOUT_MS", 300)
    with pytest.raises(repair.RepairStopped) as stop:
        guard("COALESCE(v.visit_date::date, DATE '2000-01-01' + "
              "(SELECT count(*) FROM generate_series(1, 200000000))::int)")
    assert not isinstance(stop.value, ToolStopped) and stop.value.error == "QueryCanceled"
    # its probe cannot be built
    monkeypatch.setattr(repair, "COUNT_TIMEOUT_MS", 60_000)

    def broken(*args, **kwargs):
        raise compiler.CompileError("no probe")

    monkeypatch.setattr(compiler, "filled_without_source_sql", broken)
    unbuilt = guard("COALESCE(v.visit_date::date, v.discharge_date::date)")
    assert unbuilt is not None and "cannot judge" in unbuilt and "no probe" not in unbuilt, unbuilt


@pytest.mark.postgres
def test_dry_run_guards_after_a_join_changes(repair_env):
    """Through the repair agent's tools, when the current value of a required field reads a LEFT
    join and some records already have no start date: an edit after which the old value no longer
    fits the new mapping (the join's alias renamed, or the join removed) is refused with one fixed
    text, whatever it changes: 0, 1 or k more records without a start date, k other records in place
    of the current ones, or one more record that has some value of its own. The records of the two
    mappings cannot be paired, so what the edit drops cannot be counted."""
    import omop_agent.quality.repair as repair
    from omop_agent.etl.runner import run_etl

    state, tools = repair_env
    conn, schemas, cfg, src = state.conn, state.schemas, state.cfg, state.schemas.src
    k = cfg.privacy.min_cell_count
    assert run_etl(conn, schemas, state.spec, cfg).ok
    visits = [next(iter(r.values())) for r in conn.execute(
        f"SELECT v.visit_id FROM {src}.clinic_visits v JOIN {src}.individuals i USING (individual_id) "
        "WHERE v.visit_date IS NOT NULL ORDER BY v.visit_id").fetchall()]
    before, more, others = visits[:k], visits[k:2 * k], visits[2 * k:3 * k]
    current = state.spec.mapping_for("visit_occurrence")

    def mapping(alias: str | None, ids, extra: str = "") -> dict:
        doc = current.model_dump()
        doc["joins"] = [{"table": "individuals", "alias": alias, "join_type": "left",
                         "on": f"{alias}.individual_id = v.individual_id"}] if alias else []
        fallback = f"COALESCE(v.visit_date::date, {alias}.dob::date)" if alias else "v.visit_date::date"
        for fm in doc["fields"]:
            if fm["target_field"] == "visit_start_date":
                fm["kind"] = "expression"
                fm["expression"] = f"CASE WHEN v.visit_id IN ({_listed(ids)}){extra} THEN NULL ELSE {fallback} END"
        return doc

    def replace(doc: dict) -> str:
        start = state.spec, state.shown
        out = tools["replace_table_mapping"].invoke(
            {"target_table": "visit_occurrence", "mapping_yaml": yaml.safe_dump(doc), "rationale": "x"})
        state.spec, state.shown = start
        state.actions.clear()
        return out

    # the current mapping, as a person could have written it: k records without a start date
    joined = type(current).model_validate(mapping("i", before))
    state.spec = state.spec.model_copy(update={"table_mappings": [
        joined if tm is current else tm for tm in state.spec.table_mappings]})
    state.shown = repair.mask_spec(state.spec, state.masks)
    refused = "REJECTED: " + repair._unpaired_issue("visit_occurrence", "visit_start_date")
    answers = {f"{d} more": replace(mapping("i2", before + more[:d])) for d in (0, 1, k)}
    answers["k others in place of the current k"] = replace(mapping("i2", others))
    types = [r["t"] for r in conn.execute(
        f"SELECT DISTINCT visit_type AS t FROM {src}.clinic_visits WHERE visit_type IS NOT NULL ORDER BY 1").fetchall()]
    assert len(types) >= 2
    for t in types:
        answers[f"join removed, one more with {t}"] = replace(
            mapping(None, before, f" OR (v.visit_id = '{more[0]}' AND v.visit_type = '{t}')"))
    assert set(answers.values()) == {refused}, answers
    assert state.actions == [] and state.spec.mapping_for("visit_occurrence") is joined


@pytest.fixture
def vocabulary_in_the_cdm(monkeypatch):
    """Schemas laid out as the default configuration and `omop-agent init` lay them out: the
    vocabulary tables in the CDM schema (vocab_schema == cdm_schema)."""
    import uuid

    import conftest
    from omop_agent.db import Schemas

    def new() -> Schemas:
        tag = "t" + uuid.uuid4().hex[:8]
        return Schemas(cdm=f"{tag}_cdm", vocab=f"{tag}_cdm", src=f"{tag}_src", etl=f"{tag}_etl", results=f"{tag}_res")

    monkeypatch.setattr(conftest, "_new_schemas", new)


@pytest.mark.postgres
def test_value_of_its_own_is_judged_without_reading_the_cdm(vocabulary_in_the_cdm, staged):
    """With the vocabulary in the CDM schema, a fallback that reads a CDM table is judged without
    reading it: the answer does not depend on what the table holds."""
    from omop_agent.etl.runner import run_etl

    conn, schemas, cfg = staged
    assert schemas.vocab == schemas.cdm
    from omop_agent.privacy import link_columns
    profile = complete_profile(_profile(), conn, schemas, cfg)
    state = RepairState(spec=load_ref(), conn=conn, schemas=schemas, cfg=cfg, profile=profile,
                        link_columns=link_columns(profile, cfg.privacy), iteration=1, actions=[])
    tools = {t.name: t for t in build_repair_tools(state)}
    assert run_etl(conn, schemas, state.spec, cfg).ok
    pid, born = next(iter(conn.execute(
        f"SELECT person_id, year_of_birth FROM {schemas.cdm}.person ORDER BY person_id LIMIT 1").fetchall())).values()
    out = {}
    for year in (born, born + 1):
        before = state.spec
        out[year] = tools["update_field_mapping"].invoke({
            "target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
            "expression": f"COALESCE(v.visit_date::date, (SELECT DATE '2000-01-01' FROM {{cdm}}.person p "
                          f"WHERE p.person_id = {pid} AND p.year_of_birth = {year}))", "rationale": "x"})
        state.spec = before
        state.actions.clear()
    assert out[born] == out[born + 1] and "cannot judge" in out[born], out


SLOW = "(SELECT count(*) * 0 FROM generate_series(1, 500000 + length({a}.{c})))::int"  # slow on every source row


@pytest.mark.postgres
def test_dry_run_counts_that_cannot_run_refuse_the_edit(repair_env, monkeypatch, tmp_path):
    """A dry-run count that fails on what it computes refuses the edit with one fixed text (no error
    text, no count) and stops the repair; the failure is written to the run's log and the audit log by
    error type only, never sent to the model. A count that the database cancels at its statement
    timeout ends the repair loop (RepairStopped). A failure that is not the database's (a bug) refuses the edit too, and the
    model gets no error text."""
    import omop_agent.etl.compiler as compiler
    import omop_agent.quality.repair as repair
    from omop_agent.etl.runner import run_etl

    state, tools = repair_env
    conn, schemas, cfg, src = state.conn, state.schemas, state.cfg, state.schemas.src
    assert run_etl(conn, schemas, state.spec, cfg).ok
    state.ws, lines = Workspace(tmp_path / "ws"), []
    state.log = lines.append
    visits = [next(iter(r.values())) for r in conn.execute(
        f"SELECT visit_id FROM {src}.clinic_visits WHERE visit_date IS NOT NULL ORDER BY visit_id").fetchall()]
    visit_tm, period = state.spec.mapping_for("visit_occurrence"), state.spec.mapping_for("observation_period")
    end = "observation_period_end_date"
    slow_v, slow_r = SLOW.format(a="v", c="visit_id"), SLOW.format(a="r", c="individual_id")

    def drop(ids, slow: str = slow_v, tm=visit_tm, alias: str = "v"):
        return _with_field(tm, "visit_start_date", f"CASE WHEN {alias}.visit_id IN ({_listed(ids)}) THEN NULL "
                           f"ELSE {alias}.visit_date::date + {slow} END")

    fixed = repair._uncounted_issue("visit_occurrence", "visit_start_date")
    assert "could not count" in fixed and not re.search(r"\d", fixed), fixed
    # the counts run, and decide
    assert validate_mapping(drop(visits[:50], "0"), state.spec, conn, schemas, cfg, old=visit_tm, events=_told()).startswith(
        "it would drop 50 rows")
    monkeypatch.setattr(repair, "COUNT_TIMEOUT_MS", 400)
    # they time out: the repair loop ends, whatever the edit drops
    for n in (0, 1, 50):
        with pytest.raises(repair.RepairStopped) as stop:
            validate_mapping(drop(visits[:n]), state.spec, conn, schemas, cfg, old=visit_tm, events=state)
        assert not isinstance(stop.value, ToolStopped) and stop.value.error == "QueryCanceled", n
    # after an alias rename the records cannot be paired: refused for that reason
    renamed = type(visit_tm).model_validate(
        yaml.safe_load(yaml.safe_dump(visit_tm.model_dump()).replace("v.", "q.")) | {"source": {
            "table": visit_tm.source.table, "alias": "q"}})
    assert validate_mapping(drop(visits[:1], "0", renamed, "q"), state.spec, conn, schemas, cfg, old=visit_tm,
                            events=state) == repair._unpaired_issue("visit_occurrence", "visit_start_date")
    # an open end
    opened = _with_field(period, end, f"CASE WHEN r.end_date IS NOT NULL AND {slow_r} = 0 THEN NULL "
                                      "ELSE r.end_date::date END")
    with pytest.raises(repair.RepairStopped) as stop:
        validate_mapping(opened, state.spec, conn, schemas, cfg, old=period, events=state)
    assert not isinstance(stop.value, ToolStopped)
    monkeypatch.setattr(repair, "COUNT_TIMEOUT_MS", 60_000)
    # a count that fails on what it computes refuses the edit with the fixed text and stops the repair;
    # the failure is logged and audited by its type
    failing = (f"CASE WHEN v.visit_id IN ({_listed(visits[:50])}) THEN NULL "
               "ELSE v.visit_date::date + 1 / (length(v.visit_id) - length(v.visit_id)) END")
    assert validate_mapping(_with_field(visit_tm, "visit_start_date", failing), state.spec, conn, schemas, cfg,
                            old=visit_tm, events=state) == fixed
    assert state.stopped
    state.stopped = False
    # through the tool: accepted as counted during the run; the count after the run fails, which stops
    # the repair
    before = state.spec
    out = tools["update_field_mapping"].invoke({
        "target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
        "expression": failing, "rationale": "x"})
    assert out.startswith("OK:") and repair.COUNTED_EDIT in out and not state.stopped, out
    assert repair.end_of_round(state, before) == [("visit_occurrence", "dry run")] and state.stopped
    state.spec, state.actions = before, []
    failed = [e for e in state.ws.read_audit() if e["event"] == "repair_guard_failed"]
    assert failed and {(e["error"], e["cause"]) for e in failed} == {("DivisionByZero", "count_failed")}, failed
    assert all(set(e) <= {"ts", "event", "iteration", "guard", "table", "field", "error", "cause"} for e in failed), failed
    assert any("DivisionByZero" in line for line in lines), lines
    with pytest.raises(repair.RepairStopped):  # a stopped repair answers no call (kept as a defence)
        tools["get_cdm_table"].invoke({"table": "visit_occurrence"})
    state.stopped = False  # a new repair

    # a current mapping is taken as never loaded only when it cannot be planned: an EXPLAIN that fails
    # otherwise (a lock, a timeout) leaves the edit counted
    plans = repair._plans
    monkeypatch.setattr(repair, "_plans", lambda *args: None)
    assert validate_mapping(drop(visits[:50], "0"), state.spec, conn, schemas, cfg, old=visit_tm, events=_told()).startswith(
        "it would drop 50 rows")
    monkeypatch.setattr(repair, "_plans", plans)
    # the counts cannot be built: refused the same way
    def unbuilt(*args, **kwargs):
        raise compiler.CompileError("no counts for 'Nakato Sarah'")

    monkeypatch.setattr(compiler, "nulling_count_sql", unbuilt)
    unbuilt_text = validate_mapping(drop(visits[:1], "0"), state.spec, conn, schemas, cfg, old=visit_tm, events=_told())
    assert unbuilt_text == repair._uncounted_issue("visit_occurrence") and "Nakato" not in unbuilt_text
    # a bug: it is not hidden (the guard raises), and the model gets its type only
    def bug(*args, **kwargs):
        raise AttributeError("'Nakato Sarah'")

    monkeypatch.setattr(compiler, "nulling_count_sql", bug)
    with pytest.raises(AttributeError):
        validate_mapping(drop(visits[:1], "0"), state.spec, conn, schemas, cfg, old=visit_tm, events=_told())
    out = tools["update_field_mapping"].invoke({
        "target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
        "expression": "to_date(v.visit_date, 'YYYY-MM-DD')", "rationale": "x"})
    assert out.startswith("ERROR:") and "AttributeError" in out and "Nakato" not in out, out
    assert state.spec is before and state.actions == []
    tool_failed = [e for e in state.ws.read_audit() if e["event"] == "repair_tool_failed"]
    assert tool_failed and tool_failed[-1]["error"] == "AttributeError" and "Nakato" not in json.dumps(tool_failed)
    assert any("AttributeError" in line for line in lines) and not any("Nakato" in line for line in lines)
    monkeypatch.undo()
    # any other error inside a dry-run probe reaches the model as its type only
    monkeypatch.setattr(repair, "fetch_one", bug)
    out = tools["update_field_mapping"].invoke({
        "target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
        "expression": "to_date(v.visit_date, 'YYYY-MM-DD')", "rationale": "x"})
    assert out.startswith("ERROR:") and "Nakato" not in out, out


def _probe(vid: str, vtype: str) -> str:
    """A visit_start_date that raises for one visit, and only when its visit_type is ``vtype``."""
    zero = "(length(v.visit_id) - length(v.visit_id))"
    return (f"v.visit_date::date + CASE WHEN v.visit_id = '{vid}' AND v.visit_type = '{vtype}' "
            f"THEN 1 / {zero} ELSE 0 END")


@pytest.mark.postgres
def test_a_count_that_fails_at_run_time_stops_the_repair(repair_env, tmp_path):
    """A dry-run count that fails while it runs, after the agent run, refuses the round and stops the
    repair. The same edit is run where the count fails and where it runs: the model is told the same
    in both, call by call, and the run goes on to its end in both."""
    import omop_agent.quality.repair as repair
    from omop_agent.etl.runner import run_etl
    from test_openai_compatible import Server, call, llm_for, reply

    state, _ = repair_env
    conn, src = state.conn, state.schemas.src
    assert run_etl(conn, state.schemas, state.spec, state.cfg).ok
    row = conn.execute(f"SELECT visit_id, visit_type FROM {src}.clinic_visits WHERE visit_date IS NOT NULL "
                       "AND visit_type IS NOT NULL ORDER BY visit_id LIMIT 1").fetchone()
    vid, vtype = row["visit_id"], row["visit_type"]
    other = conn.execute(f"SELECT min(visit_type) AS t FROM {src}.clinic_visits WHERE visit_type <> %s",
                         [vtype]).fetchone()["t"]
    spec, shown, told, asked, refused = state.spec, state.shown, {}, {}, {}
    for value in (vtype, other):
        state.spec, state.shown, state.actions, state.stopped = spec, shown, [], False
        state.ws = Workspace(tmp_path / f"ws_{value}")
        edit = {"target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
                "expression": _probe(vid, value), "rationale": "x"}
        server = Server(
            reply("", [call("get_table_mapping", {"target_table": "visit_occurrence"}, "c1")], finish="tool_calls"),
            reply("", [call("update_field_mapping", edit, "c2"), call("get_cdm_table", {"table": "visit_occurrence"},
                                                                       "c3")], finish="tool_calls"),
            reply("", [call("get_table_mapping", {"target_table": "visit_occurrence"}, "c4")], finish="tool_calls"),
            reply("done"),
        )
        llm_for(server, state.ws).run_agent(stage="repair", key="iteration:1", system="s", prompt="p",
                                            tools=build_repair_tools(state))
        # the edit's own text is echoed back; it is what the model wrote, so it is set aside here
        told[value] = [(m["tool_call_id"], m["content"].replace(f"v.visit_type = '{value}'", "v.visit_type = <t>"))
                       for m in server.requests[-1]["messages"] if m["role"] == "tool"]
        asked[value] = len(server.requests)
        refused[value] = (repair.end_of_round(state, spec), state.stopped)
        if state.stopped:
            (failed,) = [e for e in state.ws.read_audit() if e["event"] == "repair_guard_failed"]
            assert (failed["cause"], failed["error"], failed["table"]) == ("count_failed", "DivisionByZero",
                                                                         "visit_occurrence"), failed
            assert vid not in json.dumps(failed) and value not in json.dumps(failed)
    # the run is the same call by call whether or not the count fails after it
    assert asked == {vtype: 4, other: 4} and told[vtype] == told[other]
    assert [i for i, _ in told[vtype]] == ["c1", "c2", "c3", "c4"] and told[vtype][1][1].startswith("OK:")
    # only after the run does the count fail, and the round is refused and the repair stopped
    assert refused == {vtype: ([("visit_occurrence", "dry run")], True), other: ([], False)}


@pytest.mark.postgres
def test_a_count_that_fails_stops_the_repair_when_nothing_can_be_recorded(repair_env, monkeypatch, tmp_path):
    """The stop does not depend on recording it: with every audit write failing (a full disk) from the
    end of the agent run on, a dry-run count that fails after the run still stops the repair loop, nothing of the
    round is kept, and the repair raises ``RepairStopped`` (the failure to record it does not replace it), so the pipeline
    goes on as after undo-and-stop."""
    import errno

    import omop_agent.quality.repair as repair
    from omop_agent.etl.runner import run_etl
    from test_openai_compatible import Server, call, llm_for, reply

    state, _ = repair_env
    conn, src = state.conn, state.schemas.src
    assert run_etl(conn, state.schemas, state.spec, state.cfg).ok
    row = conn.execute(f"SELECT visit_id, visit_type FROM {src}.clinic_visits WHERE visit_date IS NOT NULL "
                       "AND visit_type IS NOT NULL ORDER BY visit_id LIMIT 1").fetchone()
    ws = Workspace(tmp_path / "ws")
    edit = {"target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
            "expression": _probe(row["visit_id"], row["visit_type"]), "rationale": "x"}
    server = Server(
        reply("", [call("get_table_mapping", {"target_table": "visit_occurrence"}, "c1")], finish="tool_calls"),
        reply("", [call("update_field_mapping", edit, "c2")], finish="tool_calls"),
        reply("", [call("get_table_mapping", {"target_table": "visit_occurrence"}, "c3")], finish="tool_calls"),
        reply("done"),
    )
    etl = ETLRunResult(started_at=NOW, steps=[
        TableLoadResult(target_table="visit_occurrence", step="05_visit_occurrence", error=NOT_NULL_ERROR,
                        sql="INSERT INTO cdm.visit_occurrence ...", source_rows=900)])

    # the disk fills once the agent run is over, as the dry run of the round starts
    real_audit, real_end, filled = Workspace.audit, repair.end_of_round, []

    def full(self, *args, **kwargs):
        if filled:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_audit(self, *args, **kwargs)

    def end_of_round(*args, **kwargs):
        filled.append(True)
        return real_end(*args, **kwargs)

    monkeypatch.setattr(Workspace, "audit", full)
    monkeypatch.setattr(repair, "end_of_round", end_of_round)
    with pytest.raises(repair.RepairStopped):
        repair_spec(state.spec, iteration=1, dq=None, etl_result=etl, llm=llm_for(server, ws), conn=conn,
                    schemas=state.schemas, cfg=state.cfg, ws=ws, profile=None, link_columns={})
    assert len(server.requests) == 4
    # the spec is not written; the round's edit is recorded only as not applied
    assert not ws.spec_yaml.exists()
    assert [a.reverted for a in ws.load_json_list(ws.repairs_json, repair.RepairAction)] == [True]


@pytest.mark.postgres
@pytest.mark.parametrize("error", ["UndefinedTable", "RuntimeError"])
def test_a_failed_count_whose_plan_cannot_be_told_stops_the_repair(repair_env, monkeypatch, tmp_path, caplog, error):
    """After a count fails while it runs (after the agent run), an error of the dry run while telling
    whether the count plans (one about its SQL, or a bug) leaves the outcome a count that could not
    run: the round is refused and the repair stops. (A database that cannot tell it stops the run:
    tests/test_repair_rounds.py.)"""
    import psycopg

    import omop_agent.quality.repair as repair
    from omop_agent.etl.runner import run_etl

    state, tools = repair_env
    assert run_etl(state.conn, state.schemas, state.spec, state.cfg).ok
    state.ws = Workspace(tmp_path / "ws")

    def setup_fails(*args, **kwargs):
        raise (psycopg.errors.UndefinedTable if error == "UndefinedTable" else RuntimeError)("cannot tell AL 20/120 tabs")

    monkeypatch.setattr(repair, "_never_loaded", lambda *args, **kwargs: False)
    monkeypatch.setattr(repair, "_guard_count", lambda *args, **kwargs: (None, "DivisionByZero"))
    monkeypatch.setattr(repair, "_plans", setup_fails)
    spec = state.spec
    out = tools["update_field_mapping"].invoke({
        "target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
        "expression": "v.visit_date::date + 0", "rationale": "x"})
    assert out.startswith("OK:") and not state.stopped, out
    assert repair.end_of_round(state, spec) == [("visit_occurrence", "dry run")]
    assert state.stopped
    audit = state.ws.read_audit()
    (failed,) = [e for e in audit if e["event"] == "repair_guard_failed"]
    assert (failed["cause"], failed["error"], failed.get("plan_error")) == ("count_failed", "DivisionByZero", error)
    assert not [e for e in audit if e["event"] == "repair_tool_failed"]
    # why the plan could not be told is logged and audited, by the error's type only
    assert any(error in r.getMessage() for r in caplog.records), [r.getMessage() for r in caplog.records]
    assert not any("cannot tell" in r.getMessage() or "20/120" in r.getMessage() for r in caplog.records)
    assert "20/120" not in json.dumps(audit)


@pytest.mark.postgres
@pytest.mark.parametrize("error", ["InsufficientPrivilege", "OperationalError", "UndefinedTable"])
def test_a_dry_run_setup_error_refuses_the_edit(repair_env, monkeypatch, tmp_path, error):
    """An error of the dry run's own setup (not of the check of the current mapping's SQL) is not
    taken to mean that the current mapping never loaded a record. One about the setup's SQL refuses
    the edit, and the model gets the error's type only; one the database raises for any other reason
    (a refused permission of the role the checks run as, a lost connection) stops the run
    (ToolStopped)."""
    import psycopg

    import omop_agent.quality.repair as repair
    from omop_agent.etl.runner import run_etl

    state, tools = repair_env
    conn, src = state.conn, state.schemas.src
    assert run_etl(conn, state.schemas, state.spec, state.cfg).ok
    state.ws = Workspace(tmp_path / "ws")
    visits = [r["visit_id"] for r in conn.execute(
        f"SELECT visit_id FROM {src}.clinic_visits WHERE visit_date IS NOT NULL ORDER BY visit_id").fetchall()]
    err = getattr(psycopg.errors, error)
    real_apply, real_never, on = repair.apply_session, repair._never_loaded, {"on": False}

    def apply_session(c, cf):
        if on["on"]:
            raise err("setup failed for 'Nakato Sarah'")
        return real_apply(c, cf)

    def never_loaded(*args, **kwargs):
        on["on"] = True
        try:
            return real_never(*args, **kwargs)
        finally:
            on["on"] = False

    monkeypatch.setattr(repair, "apply_session", apply_session)
    monkeypatch.setattr(repair, "_never_loaded", never_loaded)
    before = state.spec
    edit = {"target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
            "expression": f"CASE WHEN v.visit_id IN ({_listed(visits[:50])}) THEN NULL ELSE v.visit_date::date END",
            "rationale": "x"}
    if error != "UndefinedTable":
        with pytest.raises(ToolStopped) as stop:
            tools["update_field_mapping"].invoke(edit)
        assert error in str(stop.value) and "Nakato" not in str(stop.value)
        assert state.spec is before and state.actions == []
        assert not [e for e in state.ws.read_audit() if e["event"] in ("repair_tool_failed", "repair_guard_skipped")]
        return
    out = tools["update_field_mapping"].invoke(edit)
    assert out.startswith(f"ERROR: update_field_mapping failed ({error})") and "Nakato" not in out, out
    assert state.spec is before and state.actions == []
    events = state.ws.read_audit()
    assert [e["error"] for e in events if e["event"] == "repair_tool_failed"] == [error]
    assert not [e for e in events if e["event"] == "repair_guard_skipped"]


@pytest.mark.postgres
def test_never_loaded_only_when_the_current_mapping_names_what_is_not_there(repair_env, monkeypatch, tmp_path):
    """A current mapping is taken as never having loaded a record only when it does not compile, or
    its SQL names something that is not there; then the edit is not counted, and that is logged and
    audited (``repair_guard_skipped``). A check of the current mapping's SQL that waits on a lock until
    it times out is not the mapping's failure: it ends the repair loop (RepairStopped), before or after
    the count, and is never taken for a mapping that never loaded."""
    import psycopg

    import omop_agent.quality.repair as repair
    from conftest import DB_URL
    from omop_agent.etl.runner import run_etl
    from omop_agent.llm.base import ToolStopped

    state, _ = repair_env
    conn, schemas, cfg, src = state.conn, state.schemas, state.cfg, state.schemas.src
    assert run_etl(conn, schemas, state.spec, cfg).ok
    state.ws, lines = Workspace(tmp_path / "ws"), []
    state.log = lines.append
    visits = [r["visit_id"] for r in conn.execute(
        f"SELECT visit_id FROM {src}.clinic_visits WHERE visit_date IS NOT NULL ORDER BY visit_id").fetchall()]
    visit_tm = state.spec.mapping_for("visit_occurrence")
    drop = _with_field(visit_tm, "visit_start_date",
                       f"CASE WHEN v.visit_id IN ({_listed(visits[:50])}) THEN NULL ELSE v.visit_date::date END")
    conn.commit()  # the reads above hold no lock while another session takes one
    holder = psycopg.connect(DB_URL)
    holder.execute("SET lock_timeout = '10s'")
    real = repair._never_loaded
    monkeypatch.setattr(repair, "COUNT_TIMEOUT_MS", 1500)
    try:
        # the check of the current mapping's SQL waits on a lock and times out: the repair loop ends
        def locked(*args, **kwargs):
            holder.execute(f"LOCK TABLE {qi(src)}.clinic_visits IN ACCESS EXCLUSIVE MODE")
            try:
                return real(*args, **kwargs)
            finally:
                holder.rollback()

        monkeypatch.setattr(repair, "_never_loaded", locked)
        with pytest.raises(repair.RepairStopped) as stop:
            validate_mapping(drop, state.spec, conn, schemas, cfg, old=visit_tm, events=_told())
        assert not isinstance(stop.value, ToolStopped)
        # the count, and then the check of its SQL, time out: the repair loop ends
        def locked_after(*args, **kwargs):
            result = real(*args, **kwargs)
            holder.execute(f"LOCK TABLE {qi(src)}.clinic_visits IN ACCESS EXCLUSIVE MODE")
            return result

        monkeypatch.setattr(repair, "_never_loaded", locked_after)
        with pytest.raises(repair.RepairStopped) as stop:
            validate_mapping(drop, state.spec, conn, schemas, cfg, old=visit_tm, events=_told())
        assert not isinstance(stop.value, ToolStopped)
        holder.rollback()
    finally:
        holder.rollback()
        holder.close()
    monkeypatch.setattr(repair, "_never_loaded", real)
    monkeypatch.setattr(repair, "COUNT_TIMEOUT_MS", 60_000)
    # a current mapping that does not compile never loaded a record: the edit is not counted, and
    # that is recorded (the guard and the table only)
    broken = _with_field(visit_tm, "visit_end_date", "")
    fixed = _with_field(_with_field(broken, "visit_end_date", "v.discharge_date::date"), "visit_start_date",
                        f"CASE WHEN v.visit_id IN ({_listed(visits[:50])}) THEN NULL ELSE v.visit_date::date END")
    assert validate_mapping(fixed, state.spec, conn, schemas, cfg, old=broken, events=state) is None
    (skipped,) = [e for e in state.ws.read_audit() if e["event"] == "repair_guard_skipped"]
    assert set(skipped) == {"ts", "event", "iteration", "guard", "table"} and skipped["table"] == "visit_occurrence"
    assert any("visit_occurrence" in line and "not counted" in line for line in lines), lines


@pytest.mark.postgres
def test_a_privilege_error_from_the_current_mapping_plan_is_not_never_loaded(repair_env, monkeypatch):
    """A check of the current mapping's SQL (``_plans``) that fails for want of a privilege does not
    mean the mapping never loaded a record: the edit is not let through, and the run stops
    (ToolStopped), as for any database that cannot run a check."""
    import psycopg

    import omop_agent.quality.repair as repair
    from omop_agent.etl.compiler import compile_table
    from omop_agent.etl.runner import run_etl

    state, _ = repair_env
    conn, schemas, cfg, src = state.conn, state.schemas, state.cfg, state.schemas.src
    assert run_etl(conn, schemas, state.spec, cfg).ok
    visits = [r["visit_id"] for r in conn.execute(
        f"SELECT visit_id FROM {src}.clinic_visits WHERE visit_date IS NOT NULL ORDER BY visit_id").fetchall()]
    visit_tm = state.spec.mapping_for("visit_occurrence")
    drop = _with_field(visit_tm, "visit_start_date",
                       f"CASE WHEN v.visit_id IN ({_listed(visits[:50])}) THEN NULL ELSE v.visit_date::date END")
    old_sql = compile_table(visit_tm, state.spec, schemas, etl=cfg.etl).rstrip().rstrip(";")
    real, seen = repair.execute, []

    def execute(c, stmt, *args, **kwargs):
        if stmt.startswith("PREPARE ") and stmt.endswith(" AS\n" + old_sql):
            seen.append(stmt)
            raise psycopg.errors.InsufficientPrivilege("permission denied")
        return real(c, stmt, *args, **kwargs)

    monkeypatch.setattr(repair, "execute", execute)
    from omop_agent.llm.base import ToolStopped

    with pytest.raises(ToolStopped):
        validate_mapping(drop, state.spec, conn, schemas, cfg, old=visit_tm, events=_told())
    assert seen


@pytest.mark.postgres
def test_identity_edits_are_relaxed_only_for_a_mapping_that_never_loaded(repair_env, monkeypatch):
    """A changed person key is refused unless the current mapping never loaded a record. A check of
    the current mapping's SQL that the database cancels at a statement timeout does not relax the
    refusal: it ends the repair loop (RepairStopped), and the edit is not applied."""
    import psycopg

    import omop_agent.quality.repair as repair
    from omop_agent.etl.compiler import compile_table
    from omop_agent.etl.runner import run_etl

    state, tools = repair_env
    conn, schemas, cfg = state.conn, state.schemas, state.cfg
    assert run_etl(conn, schemas, state.spec, cfg).ok
    visit_tm = state.spec.mapping_for("visit_occurrence")
    person = next(f for f in visit_tm.fields if f.kind == "person_id")
    old_sql = compile_table(visit_tm, state.spec, schemas, etl=cfg.etl).rstrip().rstrip(";")
    real, seen = repair.execute, []

    def execute(c, stmt, *args, **kwargs):
        if stmt.startswith("PREPARE ") and stmt.endswith(" AS\n" + old_sql):
            seen.append(stmt)
            raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
        return real(c, stmt, *args, **kwargs)

    monkeypatch.setattr(repair, "execute", execute)
    from omop_agent.llm.base import ToolStopped

    before = state.spec
    with pytest.raises(repair.RepairStopped) as stop:
        tools["update_field_mapping"].invoke({
            "target_table": "visit_occurrence", "target_field": person.target_field, "kind": "person_id",
            "expression": f"{person.expression} || ''", "rationale": "x"})
    assert not isinstance(stop.value, ToolStopped)
    assert state.spec is before and state.actions == []
    assert seen


def test_repair_prompt_states_the_dry_run_rule():
    """The repair agent is told the rule the dry run and the build history apply."""
    from omop_agent.quality.repair import REPAIR_SYSTEM

    text = " ".join(REPAIR_SYSTEM.split())
    assert "at least the minimum cell count" in text and "the dry run cannot judge is refused" in text
    assert "loads fewer records than the build before it is undone and ends the repair" in text
    assert "NULL for more rows is refused" not in text
    assert "renames or removes an alias that its current expression reads is refused" in text


def test_repair_prompt_suppresses_small_counts(tmp_path):
    cfg = plain_config(tmp_path)
    spec = load_ref()
    small = CheckResult(check_name="isRequired", check_level="FIELD", table="visit_occurrence", field="visit_end_date",
                        description="The number and percent of records with a NULL value", severity="fatal",
                        num_violated_rows=3, num_denominator_rows=1000, pct_violated_rows=0.003, failed=True)
    tiny = CheckResult(check_name="etlRecordRetention", check_level="ETL", table="death", severity="convention",
                       description="... 'death': 2 of 4 records dropped (for example ...).", num_violated_rows=2,
                       num_denominator_rows=4, pct_violated_rows=0.5, threshold_pct=5, failed=True)
    big = CheckResult(check_name="isRequired", check_level="FIELD", table="person", field="year_of_birth",
                      description="d", severity="fatal", num_violated_rows=12, num_denominator_rows=400,
                      pct_violated_rows=0.03, failed=True)
    prompt = build_repair_prompt(spec, 1, [], [small, tiny, big], cfg)
    assert "isRequired.visit_occurrence.visit_end_date (fatal): <5 of 1000 (<0.50%) violated" in prompt
    assert "3 of 1000" not in prompt and "0.30%" not in prompt
    assert "etlRecordRetention.death (convention): <5 of <5 (percentage withheld) violated" in prompt
    assert "'death': <5 of <5 records dropped" in prompt and " 2 of 4 " not in prompt
    assert "isRequired.person.year_of_birth (fatal): 12 of 400 (3.00%) violated, threshold 0%" in prompt

    step = TableLoadResult(target_table="death", step="09_death", source_rows=3, sql="INSERT INTO cdm.death ...",
                           error='invalid input syntax for type date: "31/02/1990"')
    prompt = build_repair_prompt(spec, 1, [step], [], cfg)
    assert "source rows: <5" in prompt and "31/02/1990" not in prompt and '"<value withheld>"' in prompt


def test_repair_prompt_shows_a_long_insert_from_its_source_rows(tmp_path):
    from omop_agent.db import Schemas
    from omop_agent.etl.compiler import compile_table

    cfg = plain_config(tmp_path)
    spec = load_ref()
    sql = compile_table(spec.mapping_for("visit_occurrence"), spec,
                        Schemas(cdm="cdm", vocab="vocab", src="src", etl="etl", results="results"))
    assert len(sql) > 1500 and sql.index("discharge_date") > 1500  # the expressions are in the last layer
    defaulted = CheckResult(check_name="etlDefaultedValue", check_level="ETL", table="visit_occurrence",
                            field="visit_end_date", description="d", severity="convention", num_violated_rows=70,
                            num_denominator_rows=100, pct_violated_rows=0.7, threshold_pct=5, failed=True, sql=sql)
    prompt = build_repair_prompt(spec, 1, [], [defaulted], cfg)
    shown = prompt.split("check SQL:\n```sql\n", 1)[1].split("```", 1)[0]
    assert shown.startswith("-- (the INSERT column list and the outer SELECTs are left out)\n-- 1) the source rows")
    assert "v.discharge_date" in shown and "FROM src.clinic_visits v" in shown
    # a short statement is shown as it is
    short = defaulted.model_copy(update={"sql": "SELECT 1"})
    assert "check SQL:\n```sql\nSELECT 1\n```" in build_repair_prompt(spec, 1, [], [short], cfg)


@pytest.mark.postgres
def test_repair_spec_replay(staged, tmp_path):
    conn, schemas, cfg = staged
    ws = Workspace(tmp_path / "ws")
    replay_dir = tmp_path / "replay"
    save_recording(replay_dir, "repair", "iteration:1", {
        "kind": "agent",
        "tool_calls": [
            {"name": "get_table_mapping", "input": {"target_table": "visit_occurrence"}},
            {"name": "count_records", "input": {"table": "src.clinic_visits", "group_by": ["visit_type"],
                                                "filters": [{"column": "discharge_date", "op": "is_null"}]}},
            {"name": "update_field_mapping", "input": {
                "target_table": "visit_occurrence", "target_field": "visit_end_date", "kind": "expression",
                "expression": VISIT_END_FIX,
                "rationale": "Only inpatient visits have a discharge date; OMOP ends other visits on the start date."}},
        ],
        "final_text": "visit_end_date now falls back to the visit date. Nothing left for a human.",
    })
    spec = load_ref()
    ws.save_yaml(ws.spec_yaml, spec)
    etl = ETLRunResult(started_at=NOW, steps=[
        TableLoadResult(target_table="person", step="03_person", rows_inserted=400, source_rows=400),
        TableLoadResult(target_table="visit_occurrence", step="05_visit_occurrence",
                        error=NOT_NULL_ERROR + " DETAIL: Failing row contains (1, 2, 9202, 2019-04-22, null).",
                        sql="INSERT INTO cdm.visit_occurrence ...", source_rows=900),
    ])
    llm = ReplayLLM(replay_dir, ws)
    new_spec, actions, dropped = repair_spec(spec, iteration=1, dq=None, etl_result=etl, llm=llm, conn=conn,
                                             schemas=schemas, cfg=cfg, ws=ws, profile=None, link_columns={},
                                             links=person_links(conn, schemas))

    (action,) = actions
    assert not dropped
    assert action.target_field == "visit_end_date" and action.trigger == "etl:05_visit_occurrence"
    fm = next(f for f in new_spec.mapping_for("visit_occurrence").fields if f.target_field == "visit_end_date")
    assert fm.expression == VISIT_END_FIX
    saved = ws.load_yaml(ws.spec_yaml, ETLSpec)
    assert saved == new_spec and ws.spec_yaml.read_text().startswith("# ETL specification")
    assert json.loads(ws.repairs_json.read_text())[0]["target_field"] == "visit_end_date"

    (call,) = [json.loads(p.read_text()) for p in (ws.root / "llm_calls").glob("*repair*.json")]
    assert NOT_NULL_ERROR in call["prompt"] and "INSERT INTO cdm.visit_occurrence" in call["prompt"]
    assert "Failing row" not in call["prompt"] and "2019-04-22" not in call["prompt"]  # no record values
    assert "visit_occurrence (mapping_index 0) <- {src}.clinic_visits v" in call["prompt"]
    assert "count_records" in call["system"] and "run_aggregate_query" not in call["system"]
    results = [c["result"] for c in call["tool_calls"]]
    assert "INSERT INTO" in results[0] and "OPD" in results[1] and results[2].startswith("OK:")
    assert "KH0" not in json.dumps(call)
    audit = [e for e in ws.read_audit() if e["event"] == "repair"]
    assert audit and audit[-1]["actions"] == 1 and "falls back" in audit[-1]["summary"]

    # replaying the same repair on the repaired spec changes nothing and leaves a reviewer's edits alone
    reviewed = "# reviewed by a human\n" + ws.spec_yaml.read_text()
    ws.spec_yaml.write_text(reviewed)
    same_spec, no_actions, _ = repair_spec(new_spec, iteration=1, dq=None, etl_result=etl, llm=llm, conn=conn,
                                        schemas=schemas, cfg=cfg, ws=ws, profile=None, link_columns={},
                                             links=person_links(conn, schemas))
    assert no_actions == [] and same_spec == new_spec and ws.spec_yaml.read_text() == reviewed
    unchanged = [json.loads(p.read_text()) for p in sorted((ws.root / "llm_calls").glob("*repair*.json"))][-1]
    assert unchanged["tool_calls"][2]["result"].startswith("UNCHANGED:")
    assert len(json.loads(ws.repairs_json.read_text())) == 1

    # a second iteration appends to repairs.json
    dq = DQReport(run_at=NOW, passed=True, results=[CheckResult(
        check_name="standardConceptRecordCompleteness", check_level="FIELD", table="condition_occurrence",
        field="condition_concept_id", description="d", severity="convention", failed=True, pct_violated_rows=0.13)])
    save_recording(replay_dir, "repair", "iteration:2", {"kind": "agent", "final_text": "done", "tool_calls": [
        {"name": "update_field_mapping", "input": {
            "target_table": "condition_occurrence", "target_field": "condition_concept_id", "kind": "vocab_code",
            "expression": "CASE WHEN d.icd10 ~ '^[A-Z][0-9]{3}$' THEN substr(d.icd10,1,3)||'.'||substr(d.icd10,4) "
                          "ELSE d.icd10 END",
            "vocabulary": "ICD10", "rationale": "normalise codes written without the dot"}}]})
    new_spec2, actions2, _ = repair_spec(new_spec, iteration=2, dq=dq, etl_result=None, llm=llm, conn=conn,
                                      schemas=schemas, cfg=cfg, ws=ws, profile=None, link_columns={},
                                             links=person_links(conn, schemas))
    assert actions2[0].trigger == "standardConceptRecordCompleteness.condition_occurrence.condition_concept_id"
    assert [r["iteration"] for r in json.loads(ws.repairs_json.read_text())] == [1, 2]
    assert new_spec2.mapping_for("visit_occurrence") == new_spec.mapping_for("visit_occurrence")


@pytest.mark.postgres
def test_a_stopped_repair_stays_stopped_when_its_edits_cannot_be_recorded(staged, monkeypatch, tmp_path):
    """A stop raises ``RepairStopped`` even when recording the iteration's edits as reverted fails:
    the failure is logged by its type, and nothing is applied."""
    import errno

    import omop_agent.quality.repair as repair

    conn, schemas, cfg = staged
    ws, lines = Workspace(tmp_path / "ws"), []
    spec = load_ref()
    etl = ETLRunResult(started_at=NOW, steps=[
        TableLoadResult(target_table="visit_occurrence", step="05_visit_occurrence", error=NOT_NULL_ERROR,
                        sql="INSERT INTO cdm.visit_occurrence ...", source_rows=900)])

    class Stops:
        def run_agent(self, *, tools, **kwargs):
            by_name = {t.name: t for t in tools}
            out = by_name["update_field_mapping"].invoke({
                "target_table": "visit_occurrence", "target_field": "visit_end_date", "kind": "expression",
                "expression": VISIT_END_FIX, "rationale": "x"})
            assert out.startswith("OK:"), out
            raise repair.RepairStopped()

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(repair, "_save_repairs", full)
    with pytest.raises(repair.RepairStopped):
        repair_spec(spec, iteration=1, dq=None, etl_result=etl, llm=Stops(), conn=conn, schemas=schemas, cfg=cfg,
                    ws=ws, profile=None, log=lines.append, link_columns={})
    assert not ws.spec_yaml.exists() and not ws.repairs_json.exists()
    assert any("OSError" in line and "reverted" in line for line in lines), lines


class _RaisesAfterAnEdit:
    """A model run that makes one accepted edit, then (for ``stop_...``) records a dry-run count that
    could not run, as ``drop_guard`` does, and raises the scenario's error."""

    def __init__(self, scenario: str, captured: dict):
        self.scenario, self.captured = scenario, captured

    def run_agent(self, *, tools, **kwargs):
        import omop_agent.quality.repair as repair
        from omop_agent.llm.base import LLMError, LLMUnavailable

        out = {t.name: t for t in tools}["update_field_mapping"].invoke({
            "target_table": "visit_occurrence", "target_field": "visit_end_date", "kind": "expression",
            "expression": VISIT_END_FIX, "rationale": "x"})
        assert out.startswith("OK:"), out
        scenario = self.scenario
        if scenario.startswith("stop_"):
            self.captured["state"].guard_failed("dropped records", "visit_occurrence", "visit_start_date",
                                                "QueryCanceled", repair.COUNT_FAILED)
            scenario = scenario[len("stop_"):]
        raise {"runtime": RuntimeError("a bug at 'Nakato Sarah'"), "llmerror": LLMError("response truncated"),
               "unavail": LLMUnavailable("no recording"),
               "oserror": OSError(28, "No space left on device AL 20/120 tabs")}[scenario]


def _repair_raising(state, monkeypatch, ws, scenario, log=None):
    """``repair_spec`` on a failed visit_occurrence step, with ``_RaisesAfterAnEdit`` as the model."""
    import omop_agent.quality.repair as repair

    captured, real = {}, repair.build_repair_tools

    def build(s):
        captured["state"] = s
        return real(s)

    monkeypatch.setattr(repair, "build_repair_tools", build)
    etl = ETLRunResult(started_at=NOW, steps=[
        TableLoadResult(target_table="visit_occurrence", step="05_visit_occurrence", error=NOT_NULL_ERROR,
                        sql="INSERT INTO cdm.visit_occurrence ...", source_rows=900)])
    return repair_spec(state.spec, iteration=1, dq=None, etl_result=etl, llm=_RaisesAfterAnEdit(scenario, captured),
                       conn=state.conn, schemas=state.schemas, cfg=state.cfg, ws=ws, profile=None, log=log, link_columns={})


@pytest.mark.postgres
@pytest.mark.parametrize("scenario", ["runtime", "stop_llmerror", "stop_unavail"])
def test_repair_spec_sorts_what_the_agent_run_raises(repair_env, monkeypatch, tmp_path, scenario):
    """What the model run raises: an error that is neither the model's nor a stop is raised as it is,
    after the iteration's edits are recorded as reverted, and nothing else is written; after a stop,
    even the model's own errors end the repair as a stop, with the iteration's edits recorded as
    reverted and the spec not written."""
    import omop_agent.quality.repair as repair

    state, _ = repair_env
    ws = Workspace(tmp_path / "ws")
    from omop_agent.llm.base import LLMError, LLMUnavailable

    with pytest.raises(RuntimeError if scenario == "runtime" else repair.RepairStopped) as raised:
        _repair_raising(state, monkeypatch, ws, scenario)
    if scenario != "runtime":  # the model's error is kept as the stop's cause
        assert type(raised.value.__cause__) is {"stop_llmerror": LLMError, "stop_unavail": LLMUnavailable}[scenario]
    assert not ws.spec_yaml.exists()
    saved = json.loads(ws.repairs_json.read_text())
    assert saved and all(a["reverted"] for a in saved)
    assert not [e for e in ws.read_audit() if e["event"] == "repair_error"]


@pytest.mark.postgres
def test_an_error_after_a_stop_is_logged_by_type(repair_env, monkeypatch, tmp_path, caplog):
    """An error of the model run after a stop (here the run cannot write its records) ends the repair
    as a stop, and is logged by its type only, never its text."""
    import omop_agent.quality.repair as repair

    state, _ = repair_env
    ws = Workspace(tmp_path / "ws")
    with pytest.raises(repair.RepairStopped) as raised:
        _repair_raising(state, monkeypatch, ws, "stop_oserror")
    assert type(raised.value.__cause__) is OSError
    messages = [r.getMessage() for r in caplog.records]
    assert any("OSError" in m and "after the stop" in m for m in messages), messages
    assert not any("No space left" in m or "20/120" in m for m in messages), messages
    # and audited, by the type only
    (stopped,) = [e for e in ws.read_audit() if e["event"] == "repair_stopped_after_error"]
    assert set(stopped) == {"ts", "event", "iteration", "error"} and stopped["error"] == "OSError", stopped


def _failing(*events: str):
    """A ``Workspace.audit`` that raises for ``events`` and writes every other event."""
    import errno

    real = Workspace.audit

    def audit(self, event, **fields):
        if event in events:
            raise PermissionError(errno.EACCES, "Permission denied AL 20/120 tabs")
        return real(self, event, **fields)

    return audit


@pytest.fixture
def raising_logger(monkeypatch):
    """The repair module's logger, made to raise on every record, as a logging filter or handler that
    fails would."""

    class Raises(logging.Filter):
        def filter(self, record):
            raise RuntimeError("the logger failed")

    monkeypatch.setattr(logging.getLogger("omop_agent.quality.repair"), "filters", [Raises()])


@pytest.mark.postgres
def test_a_failed_count_whose_plan_cannot_be_told_stops_the_repair_when_the_logger_fails(
        repair_env, monkeypatch, tmp_path, raising_logger):
    """A logger that raises while the dry run logs why a failed count's plan could not be told does
    not keep the repair from stopping: the stop and its audit are still recorded."""
    import omop_agent.quality.repair as repair
    from omop_agent.etl.runner import run_etl

    state, tools = repair_env
    assert run_etl(state.conn, state.schemas, state.spec, state.cfg).ok
    state.ws, lines = Workspace(tmp_path / "ws"), []
    state.log = lines.append

    def setup_fails(*args, **kwargs):
        raise RuntimeError("cannot tell AL 20/120 tabs")

    monkeypatch.setattr(repair, "_never_loaded", lambda *args, **kwargs: False)
    monkeypatch.setattr(repair, "_guard_count", lambda *args, **kwargs: (None, "DivisionByZero"))
    monkeypatch.setattr(repair, "_plans", setup_fails)
    spec = state.spec
    out = tools["update_field_mapping"].invoke({
        "target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
        "expression": "v.visit_date::date + 0", "rationale": "x"})
    assert out.startswith("OK:"), out
    assert repair.end_of_round(state, spec) == [("visit_occurrence", "dry run")]
    assert state.stopped
    audit = state.ws.read_audit()
    (failed,) = [e for e in audit if e["event"] == "repair_guard_failed"]
    assert (failed["cause"], failed.get("plan_error")) == ("count_failed", "RuntimeError")
    assert not [e for e in audit if e["event"] == "repair_tool_failed"]


def test_the_run_log_fallback_never_raises(raising_logger):
    """Without a run log, what the repair records goes to the module logger; a logger that raises
    is not raised from there."""
    state = RepairState(spec=load_ref(), conn=None, schemas=None, cfg=None, profile=None, iteration=1, actions=[], link_columns={})
    state.guard_failed("dropped records", "visit_occurrence", "visit_start_date", "CompileError", "not_judged")
    state.tool_failed("update_field_mapping", "KeyError")
    state.guard_failed("dropped records", "visit_occurrence", "visit_start_date", "DivisionByZero", "count_failed")
    assert state.stopped


def test_the_run_log_fallback_logs_a_stop_or_a_bug_as_an_error_and_the_rest_as_a_warning(caplog):
    """Without a run log, a refused edit is logged as a warning, and a tool's bug or a stop as an error."""
    state = RepairState(spec=load_ref(), conn=None, schemas=None, cfg=None, profile=None, iteration=1, actions=[], link_columns={})
    state.guard_failed("dropped records", "visit_occurrence", "visit_start_date", "CompileError", "not_judged")
    state.tool_failed("update_field_mapping", "KeyError")
    state.guard_failed("dropped records", "visit_occurrence", "visit_start_date", "DivisionByZero", "count_failed")
    levels = [(r.levelno, r.getMessage().split(" (")[0]) for r in caplog.records if r.name == "omop_agent.quality.repair"]
    assert [level for level, _ in levels] == [logging.WARNING, logging.ERROR, logging.ERROR], levels
    assert "could not judge" in levels[0][1] and "update_field_mapping failed" in levels[1][1]
    assert "a count of the dropped records check could not run" in levels[2][1]


@pytest.mark.parametrize("abort", [KeyboardInterrupt, SystemExit])
def test_an_abort_is_not_kept_by_the_last_resort_log(monkeypatch, abort):
    """The last-resort log discards an error of the logger, never an abort raised while it logs."""
    import omop_agent.quality.repair as repair

    class Aborts(logging.Filter):
        def filter(self, record):
            raise abort()

    monkeypatch.setattr(logging.getLogger("omop_agent.quality.repair"), "filters", [Aborts()])
    with pytest.raises(abort):
        repair._log_last_resort(logging.ERROR, "a line (%s)", "OSError")


class _Strict(pydantic.BaseModel):
    n: int


def _wrapped(state, fn):
    """``fn`` as a repair tool, behind ``_refused_on_error``."""
    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import AgentTool

    class NoInput(pydantic.BaseModel):
        pass

    return repair._refused_on_error(state, AgentTool("probe_tool", "a tool", NoInput, fn))


def test_a_validation_error_inside_a_tool_after_a_stop_stops_the_repair(tmp_path):
    """A pydantic ``ValidationError`` raised inside a tool is left to the tool loop, unless the repair
    stopped in that call: then the call raises ``RepairStopped``, so the model gets no further turn."""
    import omop_agent.quality.repair as repair

    state = RepairState(spec=load_ref(), conn=None, schemas=None, cfg=None, profile=None, iteration=1, actions=[], link_columns={},
                        ws=Workspace(tmp_path / "ws"), log=lambda line: None)

    def invalid(inp):
        _Strict.model_validate({"n": "AL 20/120 tabs"})

    with pytest.raises(pydantic.ValidationError):
        _wrapped(state, invalid).invoke({})

    def stop_then_invalid(inp):
        state.guard_failed("dropped records", "visit_occurrence", "visit_start_date", "QueryCanceled",
                           repair.COUNT_FAILED)
        _Strict.model_validate({"n": "AL 20/120 tabs"})

    with pytest.raises(repair.RepairStopped) as raised:
        _wrapped(state, stop_then_invalid).invoke({})
    assert type(raised.value.__cause__) is pydantic.ValidationError


@pytest.mark.parametrize("error", ["OSError", "ValueError"])
@pytest.mark.parametrize("where", ["audit", "log"])
def test_a_tool_bug_whose_record_fails_gives_the_model_the_type_only(tmp_path, monkeypatch, caplog, where, error):
    """When recording a tool's bug fails (the audit or the run's log), the model still gets the fixed
    text that names the bug's type, never the text of either error; the failed record is logged by
    its type. A run log is any callable, so its error need not be an ``OSError``."""
    import errno

    def full(*args, **kwargs):
        if error == "OSError":
            raise OSError(errno.ENOSPC, "No space left on device AL 20/120 tabs: '/data/projects/x/work/audit.jsonl'")
        raise ValueError("I/O operation on closed file AL 20/120 tabs: '/data/projects/x/work/audit.jsonl'")

    state = RepairState(spec=load_ref(), conn=None, schemas=None, cfg=None, profile=None, iteration=1, actions=[], link_columns={},
                        ws=Workspace(tmp_path / "ws"), log=full if where == "log" else (lambda line: None))
    if where == "audit":
        monkeypatch.setattr(Workspace, "audit", full)

    def bug(inp):
        raise KeyError("AL 20/120 tabs")

    out = _wrapped(state, bug).invoke({})
    assert out.startswith("ERROR: probe_tool failed (KeyError);"), out
    assert "20/120" not in out and "audit.jsonl" not in out and error not in out, out
    messages = [r.getMessage() for r in caplog.records]
    assert any("probe_tool" in m and "could not be fully recorded" in m and f"({error})" in m for m in messages), messages
    assert not any("20/120" in m or "audit.jsonl" in m for m in messages), messages


def test_a_tool_that_stops_the_repair_and_returns_gives_the_model_no_result(tmp_path):
    """A tool that stops the repair and then returns normally hands the model nothing: the call
    raises ``RepairStopped`` instead of returning its text."""
    import omop_agent.quality.repair as repair

    state = RepairState(spec=load_ref(), conn=None, schemas=None, cfg=None, profile=None, iteration=1, actions=[],
                        link_columns={}, ws=Workspace(tmp_path / "ws"), log=lambda line: None)

    def stops_then_returns(inp):
        state.guard_failed("dropped records", "visit_occurrence", "visit_start_date", "QueryCanceled",
                           repair.COUNT_FAILED)
        return "OK: AL 20/120 tabs"

    with pytest.raises(repair.RepairStopped):
        _wrapped(state, stops_then_returns).invoke({})


class _SwallowsToolErrors:
    """A model run whose tool loop treats a tool's error as the real clients do (``replay.py``,
    ``openai_compatible.py``): a stop is raised, any other error goes back to the model as text and
    the run goes on. It makes one accepted edit, then one whose dry-run count fails while it runs
    after the agent run. With ``swallow_stops``, the second edit stops the repair during the run (no
    check made during the run does; this stands in for one, to reach the defence that keeps such a
    stop) and the loop turns the stop into text (a client that breaks the contract of
    ``AgentStopped``) and returns normally."""

    def __init__(self, monkeypatch, swallow_stops=False):
        self.monkeypatch, self.swallow_stops, self.results = monkeypatch, swallow_stops, []

    def run_agent(self, *, tools, **kwargs):
        import omop_agent.quality.repair as repair
        from omop_agent.llm.base import AgentResult, AgentStopped

        by_name = {t.name: t for t in tools}

        def call(name, args):
            try:
                return by_name[name].invoke(args)
            except AgentStopped as e:
                if not self.swallow_stops:
                    raise
                return f"ERROR: {type(e).__name__}"
            except Exception as e:  # noqa: BLE001 - as the real tool loops do
                return f"ERROR: {type(e).__name__}: {e}"

        self.results.append(call("update_field_mapping", {
            "target_table": "visit_occurrence", "target_field": "visit_end_date", "kind": "expression",
            "expression": VISIT_END_FIX, "rationale": "x"}))
        self.monkeypatch.setattr(repair, "_never_loaded", lambda *args, **kwargs: False)
        self.monkeypatch.setattr(repair, "_guard_count", lambda *args, **kwargs: (None, "DivisionByZero"))
        if self.swallow_stops:
            def stops(old, new, spec, conn, schemas, cfg, state):
                state.guard_failed("dropped records", new.target_table, None, "DivisionByZero", repair.COUNT_FAILED)
            self.monkeypatch.setattr(repair, "_count_plan_issue", stops)
        self.results.append(call("update_field_mapping", {
            "target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
            "expression": "v.visit_date::date + 0", "rationale": "x"}))
        return AgentResult("done")


def _failed_visit_step() -> ETLRunResult:
    return ETLRunResult(started_at=NOW, steps=[
        TableLoadResult(target_table="visit_occurrence", step="05_visit_occurrence", error=NOT_NULL_ERROR,
                        sql="INSERT INTO cdm.visit_occurrence ...", source_rows=900)])


@pytest.mark.postgres
@pytest.mark.parametrize("logger", ["logger_raises", "logger_works"])
def test_a_stop_survives_a_failing_audit_and_a_failing_logger(staged, monkeypatch, tmp_path, caplog, request, logger):
    """When a count fails while it runs after the agent run, its audit cannot be written and the
    logger raises too, the repair still stops: no error text goes back to the model, and the
    iteration's edits are not kept. With a working logger, the stop is logged by the count's error type
    and the record's."""
    import omop_agent.quality.repair as repair

    if logger == "logger_raises":
        request.getfixturevalue("raising_logger")
    conn, schemas, cfg = staged
    ws = Workspace(tmp_path / "ws")
    monkeypatch.setattr(Workspace, "audit", _failing("repair_guard_failed"))
    llm = _SwallowsToolErrors(monkeypatch)
    with pytest.raises(repair.RepairStopped):
        repair_spec(load_ref(), iteration=1, dq=None, etl_result=_failed_visit_step(), llm=llm, conn=conn,
                    schemas=schemas, cfg=cfg, ws=ws, profile=None, link_columns={})
    assert len(llm.results) == 2 and all(r.startswith("OK:") for r in llm.results), llm.results
    assert not ws.spec_yaml.exists()
    saved = json.loads(ws.repairs_json.read_text())
    assert len(saved) == 2 and all(a["reverted"] for a in saved)
    if logger == "logger_works":
        messages = [r.getMessage() for r in caplog.records]
        # the failed count's own type survives the record that could not be written
        assert any("DivisionByZero" in m and "PermissionError" in m for m in messages), messages


@pytest.mark.postgres
def test_a_stop_holds_when_the_model_run_returns_after_it(staged, monkeypatch, tmp_path):
    """A model run that returns normally after a stop during the run (its tool loop turned the stop
    into text) still ends the repair as a stop: the iteration's edit is recorded as reverted and the
    spec not written. No check made during the run stops the repair; this keeps the defence tested."""
    import omop_agent.quality.repair as repair

    conn, schemas, cfg = staged
    ws = Workspace(tmp_path / "ws")
    llm = _SwallowsToolErrors(monkeypatch, swallow_stops=True)
    with pytest.raises(repair.RepairStopped):
        repair_spec(load_ref(), iteration=1, dq=None, etl_result=_failed_visit_step(), llm=llm, conn=conn,
                    schemas=schemas, cfg=cfg, ws=ws, profile=None, link_columns={})
    assert llm.results[0].startswith("OK:") and llm.results[1] == "ERROR: RepairStopped", llm.results
    assert not ws.spec_yaml.exists()
    saved = json.loads(ws.repairs_json.read_text())
    assert saved and all(a["reverted"] for a in saved)
    assert not [e for e in ws.read_audit() if e["event"] == "repair"]


# what the module logger says in each scenario of ``test_a_stop_survives_a_failing_logger``, when it works
_STOP_LOG_LINES = {
    "after_stop": "repair: the repair loop stops; the agent run failed after the stop (OSError)",
    "audit_fails": "repair: the audit of that stop could not be written (PermissionError)",
    "record_fails": "! repair iteration 1 stopped, and its 1 edit(s) could not be recorded as reverted in "
                    "repairs.json (OSError)",
    "record_and_log_fail": "! repair iteration 1 stopped, and its 1 edit(s) could not be recorded as reverted in "
                           "repairs.json (OSError); the run's log failed too (ValueError)",
    "record_and_audit_fail": "repair: the audit of the unrecorded edits could not be written (PermissionError)",
}


@pytest.mark.postgres
@pytest.mark.parametrize("logger", ["logger_raises", "logger_works"])
@pytest.mark.parametrize("scenario", list(_STOP_LOG_LINES))
def test_a_stop_survives_a_failing_logger(repair_env, monkeypatch, tmp_path, caplog, request, scenario, logger):
    """After a stop, a logger that raises (as a failing filter or handler would) never replaces
    ``RepairStopped``, whatever else fails while the stop is recorded; the error the model run raised
    stays its cause. With a working logger, each failure is logged by its type."""
    import errno

    import omop_agent.quality.repair as repair

    if logger == "logger_raises":
        request.getfixturevalue("raising_logger")
    state, _ = repair_env
    ws, lines = Workspace(tmp_path / "ws"), []
    if scenario == "audit_fails":
        monkeypatch.setattr(Workspace, "audit", _failing("repair_stopped_after_error"))
    if scenario == "record_and_audit_fail":
        monkeypatch.setattr(Workspace, "audit", _failing("repairs_not_recorded"))
    if scenario.startswith("record"):
        def save(*args, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device AL 20/120 tabs")

        monkeypatch.setattr(repair, "_save_repairs", save)

    def log(line: str) -> None:
        if "could not be recorded" in line:
            raise ValueError("cannot log AL 20/120 tabs")
        lines.append(line)

    with pytest.raises(repair.RepairStopped) as raised:
        _repair_raising(state, monkeypatch, ws, "stop_oserror", log=log if scenario == "record_and_log_fail" else None)
    assert type(raised.value.__cause__) is OSError
    assert not ws.spec_yaml.exists()
    if scenario == "record_and_log_fail":  # the run's log has the stop itself
        assert any("the repair loop stops" in line for line in lines) and not any("20/120" in line for line in lines)
    if logger == "logger_works":
        messages = [r.getMessage().strip() for r in caplog.records]
        assert _STOP_LOG_LINES[scenario] in messages, messages
        assert not any("20/120" in m for m in messages), messages


@pytest.mark.postgres
def test_a_stop_whose_edits_cannot_be_recorded_is_audited_and_logged_by_type(repair_env, monkeypatch, tmp_path,
                                                                             caplog):
    """When the reverted edits of a stopped iteration cannot be recorded, that is audited and logged
    by the error's type only; when the run's log fails on that line too, the module logger names the
    run log's error type as well."""
    import errno

    import omop_agent.quality.repair as repair

    state, _ = repair_env
    ws = Workspace(tmp_path / "ws")

    def save(*args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied AL 20/120 tabs")

    def log(line: str) -> None:
        if "could not be recorded" in line:
            raise ValueError("cannot log AL 20/120 tabs")

    monkeypatch.setattr(repair, "_save_repairs", save)
    with pytest.raises(repair.RepairStopped):
        _repair_raising(state, monkeypatch, ws, "stop_oserror", log=log)
    audit = ws.read_audit()
    (unrecorded,) = [e for e in audit if e["event"] == "repairs_not_recorded"]
    assert set(unrecorded) == {"ts", "event", "iteration", "error"} and unrecorded["error"] == "PermissionError"
    assert "20/120" not in json.dumps(audit)
    messages = [r.getMessage() for r in caplog.records]
    assert any("could not be recorded" in m and "PermissionError" in m and "ValueError" in m for m in messages), \
        messages
    assert not any("20/120" in m for m in messages), messages


@pytest.mark.postgres
def test_repair_spec_without_llm_or_failures(staged, tmp_path):
    conn, schemas, cfg = staged
    ws = Workspace(tmp_path / "ws")
    spec = load_ref()
    etl = ETLRunResult(started_at=NOW, steps=[TableLoadResult(target_table="visit_occurrence", step="05_v", error="x")])
    kwargs = dict(llm=NullLLM(ws), conn=conn, schemas=schemas, cfg=cfg, ws=ws, profile=None, link_columns={})
    assert repair_spec(spec, iteration=1, dq=None, etl_result=etl, **kwargs) == repair.RepairResult(spec, [])
    assert [e["event"] for e in ws.read_audit()] == ["repair_skipped"]
    # nothing to repair: the model is not called
    clean = DQReport(run_at=NOW, passed=True, results=[])
    assert repair_spec(spec, iteration=1, dq=clean, etl_result=None, **kwargs) == repair.RepairResult(spec, [])
    assert len(ws.read_audit()) == 1 and not ws.repairs_json.exists()


def test_merge_results_counts_each_check_once():
    from omop_agent.quality.checks import FIELD_SUMMARY, NOT_IMPLEMENTED

    def r(name, table, field=None, desc="", failed=False, concept=None):
        return CheckResult(check_name=name, check_level="FIELD", table=table, field=field, concept_id=concept,
                           description=desc or name, failed=failed)

    builtin = [
        r("isRequired", "person", "person_id"),
        r("etlRecordRetention", "measurement", desc="kept rows"),
        r("cdmTable", "person", desc=f"cdmTable: {NOT_IMPLEMENTED}"),
        r(FIELD_SUMMARY, "note", desc="no rows"),
    ]
    dqd = [r("isRequired", "person", "person_id", failed=True), r("cdmTable", "person")]
    merged = dqd_r.merge_results(builtin, dqd)
    keys = sorted((x.check_name, x.table, x.field or "") for x in merged)
    assert keys == [("cdmTable", "person", ""), ("etlRecordRetention", "measurement", ""), ("isRequired", "person", "person_id")]
    assert next(x for x in merged if x.check_name == "isRequired").failed  # DQD's result wins


def test_r_missing_result_blocks_the_gate(tmp_path):
    cfg = plain_config(tmp_path)
    passed, blocking = gate([dqd_r.r_missing_result("R is not installed")], cfg)
    assert not passed and blocking and blocking[0].startswith("officialDqdRun.cdm (fatal)")


def test_r_failure_summary_picks_the_last_error(tmp_path):
    ws = Workspace(tmp_path / "work")
    assert dqd_r.r_failure_summary(ws).startswith("R's error output was not kept")
    (ws.root / "dqd").mkdir()
    (ws.root / "dqd" / dqd_r.STDERR_LOG).write_text(
        "Picked up JAVA_TOOL_OPTIONS: x\nWarning: y\n"
        'Error in rJava::.jcall(connection@jConnection, "V", "close") : \n  ignoring SIGPIPE signal\nExecution halted\n'
    )
    summary = dqd_r.r_failure_summary(ws)
    # R's output is always read as cut, so text after a quoted literal of R's call is withheld
    assert summary.startswith("Error in rJava") and "JAVA_TOOL" not in summary and "Warning" not in summary, summary


def test_r_script_ignores_sigpipe_and_finds_cohort_tables(tmp_path):
    text = dqd_r.render_r_script(plain_config(tmp_path), Workspace(tmp_path / "work"))
    assert 'rJava::.jnew("sun.misc.Signal", "PIPE")' in text and "SIG_IGN" in text
    assert "cohortDatabaseSchema = cdmSchema" in text
    assert 'pattern = "^postgresql-.*\\\\.jar$"' in text


def test_catastrophic_record_loss_blocks(tmp_path):
    cfg = plain_config(tmp_path)
    run = ETLRunResult(started_at=NOW, steps=[
        TableLoadResult(target_table="measurement", step="05_measurement", source_rows=6435, retained_rows=0),
        TableLoadResult(target_table="drug_exposure", step="06_drug", source_rows=1000, retained_rows=940),
    ])
    results = etl_checks(run, cfg.quality.min_record_retention_pct)
    names = sorted((r.check_name, r.table, r.failed) for r in results)
    assert names == [("etlRecordLoss", "measurement", True), ("etlRecordRetention", "drug_exposure", True),
                     ("etlRecordRetention", "measurement", True)]
    passed, blocking = gate(results, cfg, run)
    assert not passed and blocking == [next(b for b in blocking if b.startswith("etlRecordLoss.measurement (fatal)"))]


def test_blocking_checks_block_whatever_their_severity(tmp_path):
    cfg = plain_config(tmp_path)
    no_period = CheckResult(check_name="measurePersonCompleteness", check_level="TABLE", table="observation_period",
                            description="d", severity="convention", num_violated_rows=410, num_denominator_rows=1500,
                            pct_violated_rows=410 / 1500, failed=True)
    no_visit = no_period.model_copy(update={"table": "visit_occurrence"})
    passed, blocking = gate([no_period, no_visit], cfg)
    assert not passed and len(blocking) == 1 and blocking[0].startswith("measurePersonCompleteness.observation_period")
    cfg.quality.blocking_checks = []
    assert gate([no_period, no_visit], cfg)[0]


def test_build_history_spots_lost_records_and_blanked_fields():
    from omop_agent.models import DQReport
    from omop_agent.pipeline import _BuildHistory

    def run(rows, mapped=1500):
        return ETLRunResult(started_at=NOW, steps=[
            TableLoadResult(target_table="person_map", step="00_map", rows_inserted=mapped),
            TableLoadResult(target_table="measurement", step="05", rows_inserted=rows),
        ])

    def report(na):
        r = CheckResult(check_name="isRequired", check_level="FIELD", table="measurement", field="unit_concept_id",
                        description="d", not_applicable=na)
        return DQReport(run_at=NOW, results=[r], passed=True)

    h = _BuildHistory()
    h.add(run(6400), report(False))
    assert h.losses(run(6400), report(False)) == []
    assert h.losses(run(6400, mapped=0), report(False)) == []  # id maps are append-only: 0 new rows is fine
    assert h.losses(run(2986), report(False)) == ["measurement loaded 2986 rows, 6400 before"]
    lost = h.losses(run(6400), report(True))
    assert len(lost) == 1 and "no longer apply" in lost[0]


@pytest.mark.postgres
def test_repair_refuses_spec_sql_outside_the_project(repair_env):
    """The repair agent's edits are checked by the database for what all of the mapping's SQL reads,
    not only the values it loads: a dedup order reading another schema is refused."""
    state, tools = repair_env
    other = state.schemas.src[:-3] + "otherproj"
    execute(state.conn, f'CREATE SCHEMA "{other}"; CREATE TABLE "{other}".individuals AS '
                        f"SELECT * FROM {state.schemas.src}.individuals")
    state.conn.commit()
    try:
        tm = state.spec.mapping_for("person").model_dump(mode="json")
        tm["dedup_order"] = (f'(SELECT MIN(o.dob) FROM "{other}".individuals o '
                             "WHERE o.individual_id = i.individual_id)")
        out = tools["replace_table_mapping"].invoke({"target_table": "person", "mapping_yaml": yaml.safe_dump(tm),
                                                     "rationale": "x"})
        assert out.startswith("REJECTED:") and "may use only the project's" in out, out
    finally:
        execute(state.conn, f'DROP SCHEMA "{other}" CASCADE')
        state.conn.commit()


@pytest.mark.postgres
def test_repair_checks_before_it_plans_or_counts(repair_env, monkeypatch):
    """During the agent run, the repair agent's edit is checked before its SQL is prepared (whose
    error goes back to the model); it is planned and counted only after the run."""
    import omop_agent.quality.repair as repair

    state, tools = repair_env
    order: list[str] = []
    scope, validate, prepare = repair.scope_issue, repair.validate_mapping, repair.compile_issue
    monkeypatch.setattr(repair, "scope_issue", lambda *a, **k: (order.append("check"), scope(*a, **k))[1])
    monkeypatch.setattr(repair, "validate_mapping", lambda *a, **k: (order.append("plan"), validate(*a, **k))[1])
    monkeypatch.setattr(repair, "compile_issue",
                        lambda *a, **k: (order.append("prepare" if not k["plan"] else "plan"), prepare(*a, **k))[1])
    identifiers = repair.identifier_issue
    monkeypatch.setattr(repair, "identifier_issue",
                        lambda *a, **k: (order.append("identifiers"), identifiers(*a, **k))[1])
    tools["update_field_mapping"].invoke({"target_table": "visit_occurrence", "target_field": "visit_end_date",
                                          "kind": "expression", "expression": "v.visit_date::date",
                                          "rationale": "x"})
    assert order and order[0] == "check", order
    assert "prepare" in order and order.index("identifiers") < order.index("prepare"), order
    assert "plan" not in order, order


@pytest.mark.postgres
def test_the_repair_agent_may_not_select_rows_by_an_identifier(repair_env):
    """The repair agent's mapping may read an identifier in a key or to link two tables on it,
    not in a filter, the dedup order or another join condition."""
    state, tools = repair_env
    tm = state.spec.mapping_for("person").model_dump(mode="json")
    # (a changed filter or inner join is refused earlier: it can only remove records)
    q = {"table": "individuals", "alias": "q", "join_type": "left",
         "on": "q.individual_id = i.individual_id AND q.phone = '0722000000'"}
    for update in [{"dedup_order": "i.last_name"}, {"dedup_order": 'i."phone"'}, {"joins": [q]},
                   {"dedup_order": "left(i::text, 200)"},  # a whole row: only the database sees it
                   # a vocabulary column is no record number, whatever its name: this tests the name
                   {"joins": [{"table": "{vocab}.concept", "alias": "c", "join_type": "left",
                               "on": "i.first_name = c.concept_name AND c.concept_id = 8507"}]},
                   {"joins": [{**q, "on": 'q.individual_id = i.individual_id AND q."phone" > \'07\''}]}]:
        out = tools["replace_table_mapping"].invoke({"target_table": "person", "mapping_yaml": yaml.safe_dump({**tm, **update}),
                                                     "rationale": "x"})
        assert out.startswith("REJECTED:") and "selects its rows by direct identifier column(s)" in out, (update, out)
        assert "may read them" not in out, out


@pytest.mark.parametrize("message, value", [
    # a record value holding " HINT:" must not end the withheld DETAIL early
    ("null value in column \"dod\" of relation \"death\" violates not-null constraint "
     "DETAIL: Failing row contains (1, Jane HINT: Doe 0712, null).", "Doe 0712"),
    # ... nor split a quoted value in the message
    ('invalid input syntax for type integer: "abc HINT: Jane Doe"', "Jane Doe"),
    ('invalid input syntax for type integer: "abc DETAIL: Jane Doe"', "Jane Doe"),
    # PostgreSQL messages that print a value without quotes
    ("requested character too large for encoding: 2000000", "2000000"),
    ("index 98765 out of valid range, 0..1", "98765"),
    ('invalid byte sequence for encoding "UTF8": 0xe9 0x20', ("0xe9", "0x20")),
    ('invalid byte sequence for encoding "UTF8": 0xfc 0xbb', ("0xfc", "0xbb")),  # hex with no decimal digit
    ("invalid Unicode code point: 12AB34", "12AB34"),
    ("invalid Unicode code point: ABCDEF", "ABCDEF"),  # printed as %04X: hex letters only
    # a server whose lc_messages is not English quotes values with its own marks
    ("ung\u00fcltige Eingabesyntax f\u00fcr Typ integer: \u00bbJane Doe\u00ab", "Jane Doe"),
    ("syntaxe en entr\u00e9e invalide pour le type integer : \u00ab Jane Doe \u00bb", "Jane Doe"),
    # a value long enough that the message is cut (short_error keeps 2000 characters) loses its
    # closing quote, and what follows its own " HINT:" looks like PostgreSQL's hint
    (('invalid input syntax for type integer: "" HINT: A Jane Doe ' + "." * 3000)[:2000], "Jane Doe"),
    (('invalid input syntax for type integer: "Jane Doe ' + "x" * 3000)[:2000], "Jane Doe"),
], ids=["hint-in-detail", "hint-in-quoted-value", "detail-in-quoted-value", "chr", "get-byte", "byte-sequence",
        "byte-sequence-letters", "unistr-hex", "unistr-hex-letters", "german-quotes", "french-quotes", "cut-hint", "cut-quote"])
def test_an_error_never_carries_a_record_value(message, value):
    out = redact_error(message, known={"death", "dod"})
    for v in (value,) if isinstance(value, str) else value:
        assert v not in out, out


@pytest.mark.postgres
def test_the_repair_agent_may_not_test_a_value_in_a_key(repair_env):
    """A key the repair agent writes is built only from columns, text, ||, COALESCE and casts to
    text, as the validator requires: a key that is NULL for some values drops those records."""
    state, tools = repair_env
    for expression in ["CASE WHEN p.visit_id LIKE 'V%' THEN p.visit_id END",
                       "NULLIF(p.visit_id, '')", "p", "p.ctid", "'x'", "visit_id"]:
        out = tools["update_field_mapping"].invoke({"target_table": "drug_exposure",
                                                    "target_field": "visit_occurrence_id", "kind": "visit_id",
                                                    "expression": expression, "rationale": "x"})
        assert out.startswith("REJECTED:") and "a key is written only from columns" in out, (expression, out)
    # a name that is no column of the table: a function in attribute notation, over the whole row
    for expression in ["p.row_to_json", "p.to_json"]:
        out = tools["update_field_mapping"].invoke({"target_table": "drug_exposure",
                                                    "target_field": "visit_occurrence_id", "kind": "visit_id",
                                                    "expression": expression, "rationale": "x"})
        assert out.startswith("REJECTED:") and "is not a column of its table" in out, (expression, out)
    assert state.actions == []


@pytest.mark.postgres
def test_the_name_rules_widen_what_is_an_identifier_never_what_is_a_link(repair_env):
    """The repair agent counts a column the name rules match as an identifier when it is read,
    but a join links only on the columns the validator links on: the reviewed flags."""
    import omop_agent.quality.repair as repair
    from omop_agent.design.validate import link_test

    state, _ = repair_env
    for name in ("full_name", "concept_name"):  # matched by a name rule, flagged by no review
        assert repair._identifier_test(state)("persons", name) and not link_test(state.link_columns)("persons", name)
    assert link_test(state.link_columns)("individuals", "phone")
    # both of the repair agent's checks judge links by it
    source = inspect.getsource(repair)
    assert source.count("selecting_view(tm, link_test(state.link_columns))") == 1
    assert source.count("selecting_expressions(tm, link_test(state.link_columns))") == 1
    assert "selecting_view(tm, _identifier_test" not in source and "selecting_expressions(tm, is_identifier" not in source


@pytest.mark.postgres
@pytest.mark.parametrize("reviewed, labelled, refused", [
    (["individuals.individual_id"], ["clinic_visits.individual_id"], True),  # one side only the model labelled
    ([], ["individuals.individual_id", "clinic_visits.individual_id"], True),
    (["individuals.individual_id", "clinic_visits.individual_id"], [], False),
    (["individuals.individual_id", "clinic_visits.individual_id"], ["clinic_visits.individual_id"], False),
], ids=["reviewed-to-labelled", "both-labelled", "both-reviewed", "reviewed-and-labelled"])
def test_the_repair_agent_links_only_on_the_reviewed_flags(repair_env, reviewed, labelled, refused):
    """As the validator: a column only the model labelled is an identifier when read, never a
    column a join may link on (docs/architecture.md, "Keeping direct identifiers out of the CDM")."""
    from omop_agent.models import ColumnAnnotation, SourceAnnotations
    from omop_agent.privacy import apply_overrides, link_columns

    state, tools = repair_env
    privacy = state.cfg.privacy.model_copy(update={"pii_columns": reviewed})
    state.cfg = state.cfg.model_copy(update={"privacy": privacy})
    staged = state.profile
    labels = SourceAnnotations(tables=[], columns=[
        ColumnAnnotation(table=k.split(".")[0], column=k.split(".")[1], semantic_type="pii",
                         description="An identifier.", origin="llm") for k in labelled])
    state.profile = apply_overrides(staged, privacy, labels)  # as Pipeline.load_profile gives it
    state.link_columns = link_columns(staged, privacy)  # as Pipeline.link_columns gives them
    tm = state.spec.mapping_for("person").model_dump(mode="json")
    join = {"table": "clinic_visits", "alias": "v", "join_type": "left", "on": "v.individual_id = i.individual_id"}
    out = tools["replace_table_mapping"].invoke({"target_table": "person", "rationale": "x",
                                                 "mapping_yaml": yaml.safe_dump({**tm, "joins": [join]})})
    assert ("selects its rows by direct identifier column(s)" in out) is refused, out
    if refused:
        assert out.startswith("REJECTED:"), out


def test_an_empty_set_of_link_columns_links_nothing():
    """The repair state cannot be made without link columns, and an empty set links nothing,
    whatever the profile flags."""
    from omop_agent.design.validate import link_test, selecting_expressions
    from omop_agent.models import JoinSpec
    from omop_agent.quality.repair import RepairState

    cfg = ProjectConfig.model_validate(
        {"name": "t", "source": {"type": "csv", "path": "."}, "target": {"url": "postgresql://x/y"}})
    with pytest.raises(TypeError, match="link_columns"):
        RepairState(spec=load_ref(), conn=None, schemas=None, cfg=cfg, profile=_profile())
    state = RepairState(spec=load_ref(), conn=None, schemas=None, cfg=cfg, profile=_profile(), link_columns={})
    assert not link_test(state.link_columns)("individuals", "phone")
    tm = load_ref().mapping_for("person").model_copy(update={
        "joins": [JoinSpec(table="clinic_visits", alias="v", on="v.individual_id = i.individual_id")]})
    assert selecting_expressions(tm, link_test(state.link_columns))[-1] == "v.individual_id = i.individual_id"


@pytest.mark.postgres
def test_count_records_errors_do_not_echo_filter_values(repair_env, monkeypatch):
    """A filter value is a word the model wrote: an error that echoes it would confirm a guess."""
    import psycopg

    import omop_agent.quality.repair as repair

    _, tools = repair_env

    def fail(*a, **k):
        raise psycopg.errors.UndefinedTable('relation "Wafula" does not exist')

    monkeypatch.setattr(repair, "_rows", fail)
    out = tools["count_records"].invoke({"table": "src.individuals",
                                         "filters": [{"column": "village", "op": "=", "value": "Wafula"}]})
    assert "Wafula" not in out and "withheld" in out, out


def test_the_repair_agent_reads_quoted_names_as_columns():
    """Which columns a mapping reads is read from its SQL with quoted names as the names they are,
    strings and comments left out."""
    from omop_agent.quality.repair import _tokens

    assert _tokens('i."First Name" || \'"x"\' /* "y" */') == {"i", "first name"}


def test_an_error_keeps_only_real_names():
    """A word the model wrote (bare or quoted, in its SQL or a filter value) is not a name the
    error may keep: echoed back, it would confirm a guess at a record value."""
    import inspect

    from omop_agent.quality.repair import WITHHELD, redact_error

    for message in ['time zone "Wafula Mwangi" not recognized', 'relation "Wafula" does not exist',
                    'column "KH000001" does not exist']:
        out = redact_error(message, known={"individual_id"})
        assert "Wafula" not in out and "KH0" not in out and WITHHELD in out, out
    # the SQL is no longer an argument: a caller that still passes it fails loudly
    after = list(inspect.signature(redact_error).parameters.values())[1:]
    assert {p.name for p in after} == {"known", "cut"} and all(p.kind == inspect.Parameter.KEYWORD_ONLY for p in after)
    with pytest.raises(TypeError):
        redact_error('relation "Wafula" does not exist', 'SELECT 1 AS "Wafula"')


def test_an_error_in_the_java_drivers_format_is_redacted():
    """The R data-quality checks record errors as the PostgreSQL Java driver writes them
    (``Detail:``, ``Hint:``, ``Where:``), not as psycopg's ``DETAIL:``."""
    message = ('org.postgresql.util.PSQLException: ERROR: null value in column "person_id" of relation '
               '"condition_occurrence" violates not-null constraint\n  Detail: Failing row contains '
               '(Jane Doe, HIV positive, null).\n  Where: SQL statement abc')
    out = redact_error(message, known={"person_id", "condition_occurrence"})
    assert "Jane Doe" not in out and "HIV positive" not in out, out


# The field labels of the Java driver (pgjdbc 42.7.4) in every language it ships, as it rendered
# them in a JVM of that locale: Detail, Hint, Position, Where.
JDBC_LABELS = {
    "en": ["Detail:", "Hint:", "Position:", "Where:"],
    "bg": ["Подробност:", "Забележка:", "Позиция:", "Където:"],
    "cs": ["Detail:", "Rada:", "Pozice:", "Kde:"],
    "de": ["Detail:", "Hinweis:", "Position:", "Wobei:"],
    "fr": ["Détail\u00a0:", "Indice\u00a0:", "Position\u00a0:", "Où\u00a0:"],
    "it": ["Dettaglio:", "Suggerimento:", "Posizione:", "Dove:"],
    "ja": ["詳細:", "ヒント:", "位置:", "場所:"],
    "pl": ["Szczegóły:", "Wskazówka:", "Pozycja:", "Gdzie:"],
    "pt_BR": ["Detalhe:", "Dica:", "Posição:", "Onde:"],
    "ru": ["Подробности:", "Подсказка:", "Позиция:", "Где:"],
    "sr": ["Detalji:", "Nagovest:", "Pozicija:", "Gde:"],
    "tr": ["Ayrıntı:", "İpucu:", "Position:", "Where:"],
    "zh_CN": ["详细：", "建议：", "位置：", "在位置："],
    "zh_TW": ["詳細：", "建議：", "位置：", "在位置："],
    "multi-word": ["Internal Query:", "Server SQLState:", "Internal Position:", "Routine:"],
    # separators and label shapes the driver does not print today
    "other-spaces": ["Detail\t:", "Hint\u200b:", "Where\u3000:", "Position\u2009:"],
    "other-words": ["Más-detalle:", "Server's hint:", "Internal Query Text:", "Detail\ufeff:"],
}


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("labels", JDBC_LABELS.values(), ids=JDBC_LABELS.keys())
def test_the_java_drivers_field_lines_are_withheld_in_any_language(labels, newline):
    """The Java driver translates its field labels to the JVM's language, so the indented field
    lines it writes are withheld whatever their label (each on its own, and all four)."""
    primary = ('Error executing SQL:' + newline + 'ERROR: null value in column "person_id" of relation '
               '"condition_occurrence" violates not-null constraint')
    for fields in [[label] for label in labels] + [labels]:
        message = primary + "".join(f"{newline}{chr(9) if label.startswith('Server') else '  '}{label}{'' if label.endswith('：') else ' '}Jane Doe, HIV positive"
                                    for label in fields)
        out = redact_error(message, known={"person_id", "condition_occurrence"})
        assert "Jane Doe" not in out and "HIV positive" not in out, (fields, out)
        assert "violates not-null constraint" in out, (fields, out)


def test_a_hint_in_an_error_of_several_lines_is_withheld():
    """Where lines were cut, the quote that closes a value can be gone, so a well-shaped hint after
    a value is no longer told from text in the value."""
    out = redact_error('invalid input syntax for type integer: "a" HINT: B Jane Doe.\nSecond line of the value.')
    assert "Jane Doe" not in out, out


@pytest.mark.parametrize("message", ["key clinic_visits.visit_detail: contains a comment",
                                     "key clinic_visits.rehint: contains a comment"])
def test_a_name_ending_in_detail_or_hint_is_not_taken_for_a_marker(message):
    """The validator's own messages name tables and columns: ``visit_detail:`` is a name."""
    assert redact_error(message, known={"clinic_visits", "visit_detail", "rehint"}) == message


def test_an_r_failure_summary_never_carries_a_record_value(tmp_path):
    """The R log is cut to its last error's first lines: the cut is marked, and a hint in text of
    several lines is withheld, so a value's own " HINT:" never passes for the server's."""
    ws = Workspace(tmp_path / "work")
    (ws.root / "dqd").mkdir(parents=True)
    (ws.root / "dqd" / dqd_r.STDERR_LOG).write_text(
        "Error in .local(conn, statement, ...) :\n"
        '  execute JDBC update query failed (ERROR: invalid input syntax for type integer: "a" HINT: B Jane Doe.\n'
        "Second line of the value.\n\")\n")
    summary = dqd_r.r_failure_summary(ws)
    assert "Jane Doe" not in summary and summary.endswith("HINT: (withheld: may contain record values)"), summary
    r = dqd_r.r_missing_result(f"the R run failed: {summary}")
    assert "Jane Doe" not in redact_error(r.error) and "Jane Doe" not in redact_error(r.description)


@pytest.mark.parametrize("stderr", [
    # the driver's field line among the lines picked: it keeps its indentation and its line
    'Error in .local(conn, statement, ...) : \n  execute JDBC update query failed (ERROR: null value in column '
    '"person_id" violates not-null constraint\n  D\u00e9tail\u00a0: Failing row contains (Jane Doe, null).)\n',
    # an R in another language writes no "Error" line, and the last lines can open on a field line
    'Erreur dans f() : \n  execute JDBC update query failed (ERROR: null value\n'
    '  D\u00e9tail\u00a0: Failing row contains (Jane Doe, null).)\nUn rapport \u00e9crit\nEx\u00e9cution arr\u00eat\u00e9e\n',
    # nothing but field lines
    '  D\u00e9tail\u00a0: Failing row contains (Jane Doe, null).\n',
], ids=["field-line", "no-error-line", "only-field-lines"])
def test_the_java_drivers_field_lines_in_an_r_summary_are_withheld(tmp_path, stderr):
    ws = Workspace(tmp_path / "work")
    (ws.root / "dqd").mkdir(parents=True)
    (ws.root / "dqd" / dqd_r.STDERR_LOG).write_text(stderr)
    summary = dqd_r.r_failure_summary(ws)
    r = dqd_r.r_missing_result(f"the R run failed: {summary}")
    assert "Jane Doe" not in redact_error(r.error) and "Jane Doe" not in redact_error(r.description), r.error
    if stderr.startswith(("Error", "Erreur")):  # the summary opens on R's own line, before the field line
        assert summary.startswith(stderr[:5]), summary


P_NOT_NULL = 'ERROR: null value in column "person_id" of relation "condition_occurrence" violates not-null constraint'


def test_redaction_takes_linear_time_on_a_long_run_of_spaces():
    """The R summary redacts all of R's error output, and PostgreSQL prints a value of any length."""
    import time

    for text in ("a" + " " * 30000 + "b", "x" + "\n " * 15000 + "y"):
        start = time.perf_counter()
        redact_error(text)
        assert time.perf_counter() - start < 1.0


@pytest.mark.parametrize("stderr", [
    # a field line at the very start of the output
    "  D\u00e9tail\u00a0: Failing row contains (Jane Doe, null).\nExecution halted\n",
    # line breaks other than \n
    "Error in f() : boom\u2028  D\u00e9tail\u00a0: Failing row contains (Jane Doe).\n",
    "Error in f() : boom\x85  D\u00e9tail\u00a0: Failing row contains (Jane Doe).\n",
    "Error in f() : boom\x0c  D\u00e9tail\u00a0: Failing row contains (Jane Doe).\n",
    "Error in f() : boom\r\n  D\u00e9tail\u00a0: Failing row contains (Jane Doe).\r\n",
], ids=["field-line-first", "u2028", "nel", "form-feed", "crlf"])
def test_the_r_summary_withholds_field_lines_wherever_they_start(tmp_path, stderr):
    ws = Workspace(tmp_path / "work")
    (ws.root / "dqd").mkdir(parents=True)
    (ws.root / "dqd" / dqd_r.STDERR_LOG).write_text(stderr)
    assert "Jane Doe" not in dqd_r.r_failure_summary(ws)


def test_a_quote_in_the_java_options_does_not_hide_the_r_error(tmp_path):
    ws = Workspace(tmp_path / "work")
    (ws.root / "dqd").mkdir(parents=True)
    (ws.root / "dqd" / dqd_r.STDERR_LOG).write_text(
        'Picked up JAVA_TOOL_OPTIONS: -Dsite.name="a b" ' + dqd_r.JVM_ENGLISH
        + '\nError in rJava::.jcall(connection@jConnection, "V", "close") : \n  ignoring SIGPIPE signal\n')
    assert dqd_r.r_failure_summary(ws).startswith("Error in rJava::.jcall(")


def test_the_r_summary_keeps_the_projects_own_names(tmp_path):
    ws = Workspace(tmp_path / "work")
    (ws.root / "dqd").mkdir(parents=True)
    (ws.root / "dqd" / dqd_r.STDERR_LOG).write_text(
        'Error in f() : ERROR: relation "omop_src.clinic_visits" does not exist\n')
    assert '"omop_src.clinic_visits"' in dqd_r.r_failure_summary(ws, known={"omop_src", "clinic_visits"})
    assert '"omop_src.clinic_visits"' not in dqd_r.r_failure_summary(ws)


def test_the_r_summary_keeps_the_primary_message_after_database_connectors_line(tmp_path):
    """DatabaseConnector writes "  Error executing SQL:" on an indented line of its own: it is not a
    field of the driver's, so the message after it is kept and the driver's fields still withheld."""
    ws = Workspace(tmp_path / "work")
    (ws.root / "dqd").mkdir(parents=True)
    (ws.root / "dqd" / dqd_r.STDERR_LOG).write_text(
        "Error in .createErrorReport(dbms(connection), err$message, sql, errorReportFile) : \n"
        "  Error executing SQL:\njava.sql.SQLException: ERROR: null value in column \"person_id\" violates not-null "
        "constraint\n  D\u00e9tail\u00a0: Failing row contains (Jane Doe, null).\nExecution halted\n")
    summary = dqd_r.r_failure_summary(ws, max_lines=4)
    assert '"person_id" violates not-null constraint' in summary and "Jane Doe" not in summary, summary
    assert "Jane Doe" not in redact_error("ERROR: x\n  Error executing SQL: y\n  D\u00e9tail\u00a0: Jane Doe")


CUT_INSIDE_A_VALUE = [  # a value that holds a straight quote, then a cut inside the value
    '5" Zyxq Jane DETAIL: none', '5" Zyxq Jane HINT: none', '5" Zyxq Jane detail: none', '5" Zyxq Jane. Hint: none',
    '5" Zyxq Jane\n  Note: none', '5" Zyxq Jane says \u201cfine\u201d', '5" Zyxq Jane \u00abok\u00bb',
    'x"\n  Error executing SQL:\nZyxq Jane\n  Note: none', '5" Zyxq Jane ' + "y" * 3000,
    'person_id" Zyxq Jane DETAIL: none', '5" Zyxq Jane',
]
CUT_IDS = ["detail", "hint", "detail-lower", "hint-mixed", "field-line", "curly-quotes", "guillemets",
           "database-connector-line", "length-clip", "known-name-first", "no-cut"]


@pytest.mark.parametrize("value", CUT_INSIDE_A_VALUE, ids=CUT_IDS)
def test_a_cut_inside_a_quoted_value_never_keeps_the_rest_of_it(value):
    """PostgreSQL prints a value between quotes without escaping the quotes it holds, so where a cut
    falls inside the value, its last quote before the cut is not where the value ends."""
    from omop_agent.db import SHORT_ERROR_LIMIT
    from omop_agent.textclip import clip

    message = clip(f'invalid input syntax for type integer: "{value}"', SHORT_ERROR_LIMIT)
    assert "Zyxq Jane" not in redact_error(message, known={"person_id"})


@pytest.mark.postgres
def test_a_cut_inside_a_quoted_value_never_keeps_the_rest_of_it_from_the_database(pg):
    import psycopg

    from omop_agent.db import short_error

    conn, _ = pg
    for value in CUT_INSIDE_A_VALUE:
        with pytest.raises(psycopg.Error) as e:
            conn.execute("SELECT %s::text::int", (value,))
        conn.rollback()
        assert "Zyxq Jane" not in redact_error(short_error(e.value), known={"person_id"}), value


def test_redaction_takes_linear_time_on_a_long_run_of_digits():
    import time

    for text in ("a " + "1" * 30000 + "g", "x " + "1a" * 15000 + "g"):
        start = time.perf_counter()
        redact_error(text)
        assert time.perf_counter() - start < 1.0


@pytest.mark.parametrize("stdout, stderr", [
    # a line inside a value that starts like the JVM's own line: dropping it drops the closing quote
    ("", 'Error in f() : ERROR: invalid input syntax for type integer: "5" Zyxq Jane\n'
         'Picked up JAVA_TOOL_OPTIONS: x"\nExecution halted\n'),
    # the log's own separator inside a value
    ("", 'Error in f() : ERROR: invalid input syntax for type integer: "5\n--- stderr ---\nZyxq Jane"\n'
         "Execution halted\n"),
], ids=["picked-up-inside-a-value", "separator-inside-a-value"])
def test_the_r_logs_own_lines_inside_a_value_never_expose_it(tmp_path, stdout, stderr):
    ws = Workspace(tmp_path / "work")
    (ws.root / "dqd").mkdir(parents=True)
    (ws.root / "dqd" / "rscript.log").write_text(stdout + "\n--- stderr ---\n" + stderr)  # never read
    (ws.root / "dqd" / dqd_r.STDERR_LOG).write_text(stderr)
    assert "Zyxq Jane" not in dqd_r.r_failure_summary(ws)


def test_the_r_summary_is_the_last_error_in_the_log(tmp_path):
    ws = Workspace(tmp_path / "work")
    (ws.root / "dqd").mkdir(parents=True)
    (ws.root / "dqd" / dqd_r.STDERR_LOG).write_text(
        "Error in first() : an earlier failure, retried\nRetrying\nLoading\nSetting up\n"
        "Error in second() : the failure that stopped the run\nExecution halted\n")
    summary = dqd_r.r_failure_summary(ws)
    assert summary.startswith("Error in second()") and "first()" not in summary, summary


@pytest.mark.parametrize("stderr", [
    # a value that spans lines: PostgreSQL and the Java driver print its line breaks as they are
    "Erreur : Error executing SQL:\njava.sql.SQLException: " + P_NOT_NULL + "\n  Detail: Failing row contains (12, "
    "note line one\nJane Doe HIV positive, null).\nAn error report has been created at  /x/errorReport.txt\n"
    "Ex\u00e9cution arr\u00eat\u00e9e\n",
    # ... and a line of the value that starts with "Error"
    "Error in .createErrorReport(dbms(connection), err$message, sql, errorReportFile) : \n  Error executing SQL:\n"
    "java.sql.SQLException: " + P_NOT_NULL + "\n  Detail: Failing row contains (12, note\nError in chart: Jane Doe "
    "HIV positive, null).\nAn error report has been created at  /x/errorReport.txt\nExecution halted\n",
    # ... and with no lines after it
    "Erreur : Error executing SQL:\njava.sql.SQLException: " + P_NOT_NULL + "\n  Detail: Failing row contains (12, "
    "note\nJane Doe HIV positive, null).\n",
], ids=["no-error-line", "value-line-starts-with-error", "no-tail"])
def test_a_value_that_spans_lines_never_reaches_the_r_summary(tmp_path, stderr):
    """The R summary is cut from the log after it is redacted: a cut can start inside a value whose
    line breaks the server printed as they are."""
    ws = Workspace(tmp_path / "work")
    (ws.root / "dqd").mkdir(parents=True)
    (ws.root / "dqd" / dqd_r.STDERR_LOG).write_text(stderr)
    summary = dqd_r.r_failure_summary(ws)
    assert "Jane Doe" not in summary, summary
    r = dqd_r.r_missing_result(f"the R run failed: {summary}")
    assert "Jane Doe" not in redact_error(r.error) and "Jane Doe" not in redact_error(r.description)


JVM_IN_ENGLISH = (
    "-Duser.language=en -Duser.country=US -Duser.language.display=en -Duser.country.display=US "
    "-Duser.language.format=en -Duser.country.format=US -Duser.extensions= -Duser.extensions.format= "
    "-Duser.script.format= -Duser.variant.format="
)


@pytest.mark.parametrize("given, expected", [("-Xmx2g", "-Xmx2g " + JVM_IN_ENGLISH), (None, JVM_IN_ENGLISH)])
def test_the_r_checks_run_with_the_java_driver_in_english(tmp_path, monkeypatch, given, expected):
    """The Java driver's field labels follow the JVM's language: the R run pins it to English (a
    setting the site already gives is kept, and the later one wins)."""
    seen = tmp_path / "seen.txt"
    rscript = tmp_path / "fake-rscript"
    # answers the package probe (``-e``), then records the environment of the run and fails it
    rscript.write_text(f'#!/bin/sh\n[ "$1" = "-e" ] && exit 0\nprintf "%s" "$JAVA_TOOL_OPTIONS" > {seen}\nexit 1\n')
    rscript.chmod(0o755)
    cfg = plain_config(tmp_path, rscript=str(rscript))
    if given is None:
        monkeypatch.delenv("JAVA_TOOL_OPTIONS", raising=False)
    else:
        monkeypatch.setenv("JAVA_TOOL_OPTIONS", given)
    assert dqd_r.run_r_dqd(cfg, Workspace(tmp_path / "work")) is None
    assert seen.read_text() == expected, seen.read_text()


def test_the_r_summary_reads_rs_stderr_alone(tmp_path):
    """R's output to stdout can hold the log's own separator: the summary reads R's stderr from a
    file of its own, so where it starts never depends on the separator."""
    rscript = tmp_path / "fake-rscript"
    rscript.write_text('#!/bin/sh\n[ "$1" = "-e" ] && exit 0\nprintf \'x"\\n--- stderr ---\\nZyxq Jane\\n\'\n'
                       'printf \'Erreur : the run stopped\\n\' >&2\nexit 1\n')  # an R that writes no "Error" line
    rscript.chmod(0o755)
    ws = Workspace(tmp_path / "work")
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=str(rscript)), ws) is None
    summary = dqd_r.r_failure_summary(ws)
    assert summary.startswith("Erreur : the run stopped") and "Zyxq Jane" not in summary, summary


def test_a_cut_error_never_carries_a_record_value_into_a_summary():
    """Errors are cut in several places (summaries, step results): a cut can drop the quote that
    closes a value, so what follows the value's own " HINT:" would look like PostgreSQL's hint."""
    from omop_agent.quality.checks import summarize

    message = 'invalid input syntax for type integer: "" HINT: A Jane Doe ' + "." * 400
    r = CheckResult(check_name="isRequired", check_level="FIELD", table="person", field="x", description="d",
                    error=message)
    assert "Jane Doe" not in redact_error(summarize(r)), redact_error(summarize(r))


def test_every_error_cut_is_marked():
    """Error text is cut only with ``clip`` (omop_agent/textclip.py), which marks the cut, so a
    cut text never ends the way PostgreSQL's hints do. Generated from the source: every long
    slice (``[:N]`` with three or more digits, or a named limit) is either listed here, line by
    line, or fails. It does not see line, list or start cuts: ``r_failure_summary``'s line cut is
    tested on its own (test_an_r_failure_summary_never_carries_a_record_value)."""
    not_errors = {  # (file, the whole line): lists, keys, names, the model's own text
        ('design/designer.py', 'lines.append(f"- {name}: {first[:220]}.")'),
        ('llm/base.py', 'return re.sub(r"[^A-Za-z0-9_.-]+", "_", key).strip("_")[:120] or "call"'),
        ('llm/check.py', 'return ok, f"tool calls {asked}, answer {res.final_text[:120]!r}", res'),
        ('profiling/profiler.py', 'shapes, odd_shapes = (shapes[:MAX_SHAPES] if want_values else []), odd_shapes[:MAX_SHAPES]'),
        ('profiling/render.py', 'shown: list[ValueFreq] = kept[:TOP_VALUES_SHOWN]'),
        ('quality/counting.py', 'jobs = jobs[:_MAX_PAIRS]'),
        ('quality/repair.py', 'return ", ".join(keys)[:500] if keys else self.trigger'),
        ('quality/repair.py', 'for i, r in enumerate(checks[:MAX_FAILURES_IN_PROMPT], 1):'),
        ('quality/repair.py', 'trigger=", ".join(keys)[:500],'),
        ('quality/repair.py', 'summary=final_text[:2000],'),
        ('report/inspection.py', 'for u in unmatched[:MAX_UNMATCHED_SHOWN]'),
        ('report/inspection.py', 'for d in pending[:MAX_REVIEW_ROWS]'),
        ('vocab/evaluate.py', 'unmatched=suppress_small_cells(unmatched, cfg.privacy.min_cell_count)[0][:MAX_UNMATCHED],'),
        ('vocab/mapper.py', 'phrases[t.source_code] = suggested[:MAX_RETRY_PHRASES]'),
        ('vocab/mapper.py', 'd.source_code[:255],'),
        ('vocab/mapper.py', 'd.source_name[:255],'),
        ('report/inspection.py', "texts = [f\"{v.get('value')} ({small_cell(_int(v.get('count')), k)['display']})\" for v in shown[:MAX_UNMATCHED_SHOWN]]"),
        ('report/inspection.py', 'for d in shown[:MAX_REVIEW_ROWS]'),
        ('vocab/memory.py', 'near = sorted(shared, key=lambda i: (-shared[i], i))[:SIMILAR_POOL]'),
        ('web/app.py', 'user = users.authenticate(name or "-", password[:PASSWORD_MAX])'),
        ('web/app.py', 'expected, note = form.get("expected_digest", ""), form.get("note", "")[:NOTE_MAX]'),
        ('web/app.py', 'found = search_candidates(conn, schemas, q.strip()[:200], open_term.target_domain, limit=15,'),
        ('web/app.py', '"review_note": form.get("note", "").strip()[:NOTE_MAX],'),
    }
    marked = {  # error text whose cut is marked by hand
        ('web/app.py', 'text if len(text) <= FLASH_MAX else text[:FLASH_MAX] + " … (more on the design page after a run)"))'),
    }
    root = Path(__file__).resolve().parents[1] / "omop_agent"
    cut = re.compile(r"\[:\s*(\d{3,}|[A-Z_]{4,})\]")
    found = [f"{p.relative_to(root)}:{n}: {line.strip()}" for p in sorted(root.rglob("*.py"))
             for n, line in enumerate(p.read_text().splitlines(), 1) if cut.search(line)
             and (str(p.relative_to(root)), line.strip()) not in not_errors | marked]
    assert found == [], found


@pytest.mark.postgres
@pytest.mark.parametrize("table, expression", [("{vocab}.concept", "c.concept_code"), ("{vocab}.concept", "c.to_json"),
                                               ("{etl}.person_map", "c.source_value")])
def test_the_repair_agent_keys_read_source_tables_only(repair_env, table, expression):
    """As the validator judges it: a key names a source record, so it reads only staged source
    columns, never a vocabulary or ETL table's (where a name may also be a function over the row)."""
    from omop_agent.models import JoinSpec
    from omop_agent.quality.repair import mapping_issues

    state, _ = repair_env
    tm = state.spec.mapping_for("death").model_copy(deep=True)
    tm.joins = [JoinSpec(table=table, alias="c", on="c.concept_code = x.individual_id")]
    for fm in tm.fields:
        if fm.target_field == "person_id":
            fm.expression = expression
    assert any("is not read from a source table" in i for i in mapping_issues(state, tm)), expression


def _fake_r(tmp_path, body, name="fake-rscript", probe_ok=True):
    """An Rscript: ``-e`` (the package probe) exits 0 or 1, a script run runs ``body``."""
    rscript = tmp_path / name
    rscript.write_text(f'#!/bin/sh\n[ "$1" = "-e" ] && exit {0 if probe_ok else 1}\n{body}\n')
    rscript.chmod(0o755)
    return str(rscript)


def _refuse_writing(monkeypatch, name):
    """Make the run's writes of one file fail, as on a full disk."""
    real = dqd_r.atomic_write_text

    def write(path, text, *a, **k):
        if path.name == name:
            raise OSError(28, "No space left on device")
        return real(path, text, *a, **k)

    monkeypatch.setattr(dqd_r, "atomic_write_text", write)


def _stale_run(tmp_path, ws):
    rscript = _fake_r(tmp_path, "echo 'Error in run1() : RUN-ONE-STALE' >&2\nexit 1", name="r1")
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=rscript), ws) is None
    assert "RUN-ONE-STALE" in dqd_r.r_failure_summary(ws)


@pytest.mark.parametrize("second", ["probe-fails", "cannot-start", "exit-0-without-results", "old-log-only"])
def test_a_failed_r_run_is_never_summarized_with_an_earlier_runs_error(tmp_path, monkeypatch, second):
    """Each run's summary is about that run: its files are removed before it starts, and every way
    it can fail writes its own cause."""
    ws = Workspace(tmp_path / "work")
    if second == "old-log-only":  # written before rscript.stderr was
        (ws.root / "dqd").mkdir(parents=True)
        (ws.root / "dqd" / "rscript.log").write_text("x\n--- stderr ---\nError in run1() : RUN-ONE-STALE\n")
    else:
        _stale_run(tmp_path, ws)
    if second == "probe-fails":
        rscript = _fake_r(tmp_path, "exit 0", name="r2", probe_ok=False)
    elif second == "cannot-start":
        monkeypatch.setattr(dqd_r, "r_available", lambda cfg: True)
        rscript = str(tmp_path / "no-such-rscript")
    elif second == "exit-0-without-results":
        rscript = _fake_r(tmp_path, "exit 0", name="r2")
    else:
        rscript = _fake_r(tmp_path, "exit 0", name="r2", probe_ok=False)
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=rscript), ws) is None
    summary = dqd_r.r_failure_summary(ws)
    assert "RUN-ONE-STALE" not in summary and summary.strip(), summary
    if second == "exit-0-without-results":
        assert "exited without writing dqd_results.json" in summary, summary
    failed = [e for e in (json.loads(x) for x in ws.audit_log.read_text().splitlines()) if e.get("event") == "dqd_r_failed"]
    assert failed, "every failed run leaves its own dqd_r_failed event"


def test_a_log_that_cannot_be_written_is_not_reported_as_r_failing_to_start(tmp_path, monkeypatch):
    """Only Rscript's own start is a start failure; a log write that fails afterwards is recorded as
    such, and R's error output is still summarized."""
    ws = Workspace(tmp_path / "work")
    _refuse_writing(monkeypatch, "rscript.log")
    rscript = _fake_r(tmp_path, "echo 'Error in run() : the real cause' >&2\nexit 1")
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=rscript), ws) is None
    audit = ws.audit_log.read_text()
    assert "failed to start" not in audit and "could not be written" in audit, audit
    assert "the real cause" in dqd_r.r_failure_summary(ws)


def test_the_r_summary_never_reads_stdout(tmp_path, monkeypatch):
    """Without R's stderr of this run, the summary says so: it never falls back to the combined
    log, whose stdout part is R's output, not an error."""
    ws = Workspace(tmp_path / "work")
    _refuse_writing(monkeypatch, dqd_r.STDERR_LOG)
    rscript = _fake_r(tmp_path, "printf 'x\"\\n--- stderr ---\\nZyxq Jane\\n'\nprintf 'Erreur : stopped\\n' >&2\nexit 1")
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=rscript), ws) is None
    summary = dqd_r.r_failure_summary(ws)
    assert "Zyxq Jane" not in summary and "not kept" in summary, summary


def test_r_output_that_is_not_utf8_never_breaks_the_run(tmp_path):
    ws = Workspace(tmp_path / "work")
    rscript = _fake_r(tmp_path, "printf 'Error : refus\\351e\\n' >&2\nexit 1")
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=rscript), ws) is None
    assert dqd_r.r_failure_summary(ws).startswith("Error : refus")


def test_a_timed_out_run_whose_log_cannot_be_written_still_fails_cleanly(tmp_path, monkeypatch):
    ws = Workspace(tmp_path / "work")
    _refuse_writing(monkeypatch, "rscript.log")
    rscript = _fake_r(tmp_path, "sleep 5")
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=rscript), ws, timeout=1) is None
    assert "timed out" in dqd_r.r_failure_summary(ws)


def test_unreadable_r_results_are_a_failed_run(tmp_path):
    ws = Workspace(tmp_path / "work")
    rscript = _fake_r(tmp_path, "printf 'not json' > dqd_results.json\nexit 0")
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=rscript), ws) is None
    assert "dqd_results.json" in dqd_r.r_failure_summary(ws)


KNOWN_NAME_THEN_A_CUT = [  # a value that starts with a known name and its own quote, then a cut
    'person" Zyxq Jane DETAIL: x', 'person" Zyxq Jane Hint: x', 'person" Zyxq Jane\n  Note: x',
    'person" Zyxq Jane “x”', 'person" Zyxq Jane ' + "y" * 3000,
]


@pytest.mark.parametrize("value", KNOWN_NAME_THEN_A_CUT, ids=["detail", "hint", "field-line", "curly-quotes", "length-clip"])
def test_a_cut_after_a_known_name_never_keeps_what_follows_it(value):
    """A quoted known name can be the start of a value whose own quote follows it: after a cut, the
    text after the last quoted name is kept only when it is PostgreSQL's own wording."""
    from omop_agent.db import SHORT_ERROR_LIMIT
    from omop_agent.textclip import clip

    for slot in ('time zone "{}" not recognized', 'unit "{}" not recognized'):
        message = clip(slot.format(value), SHORT_ERROR_LIMIT)
        assert "Zyxq" not in redact_error(message), redact_error(message)


@pytest.mark.postgres
def test_a_cut_after_a_known_name_never_keeps_what_follows_it_from_the_database(pg):
    import psycopg

    from omop_agent.db import short_error

    conn, _ = pg
    for value in KNOWN_NAME_THEN_A_CUT:
        for sql in ("SELECT now() AT TIME ZONE %s", "SELECT date_part(%s, now())"):
            with pytest.raises(psycopg.Error) as e:
                conn.execute(sql, (value,))
            conn.rollback()
            assert not isinstance(e.value, psycopg.errors.InFailedSqlTransaction)  # each statement runs
            assert "zyxq" not in redact_error(short_error(e.value)).lower(), redact_error(short_error(e.value))


def test_postgresqls_own_words_after_the_last_name_are_kept_after_a_cut():
    message = ('null value in column "person_id" of relation "person" violates not-null constraint\n'
               "DETAIL: Failing row contains (Zyxq Jane).")
    out = redact_error(message)
    assert out.startswith('null value in column "person_id" of relation "person" violates not-null constraint'), out
    assert "Zyxq" not in out


def test_a_hint_after_a_cut_is_never_kept():
    """Text added after a cut ("…") can end like a hint: the hint is then withheld."""
    from omop_agent.textclip import clip

    message = clip("permission denied for table person HINT: Zyxq Jane " + "y" * 400, 300)
    for extra in ("", ". Grant the role access."):
        assert "Zyxq" not in redact_error(message + extra), redact_error(message + extra)


def test_a_cut_in_the_middle_of_a_message_is_a_cut():
    """runner.py adds its own sentence after a clipped server error: the "…" is then not at the end."""
    from omop_agent.textclip import clip

    message = clip('invalid input syntax for type integer: "5" Zyxq Jane ' + "y" * 3000, 2000) + ". Ask the administrator."
    assert "Zyxq" not in redact_error(message), redact_error(message)


@pytest.mark.parametrize("message", [
    "improper relation name (too many dotted names): a.b.zyxq.jane",
    "improper qualified name (too many dotted names): a.b.zyxq.jane",
    "cross-database references are not implemented: zyxq.jane.t",
])
def test_names_printed_without_quotes_are_withheld(message):
    assert "zyxq" not in redact_error(message), redact_error(message)


@pytest.mark.postgres
def test_names_printed_without_quotes_are_withheld_from_the_database(pg):
    import psycopg

    from omop_agent.db import short_error

    conn, _ = pg
    for sql in ("SELECT %s::regclass", "SELECT to_regclass(%s)"):
        for value in ("a.b.zyxq.jane", "zyxq.jane.t"):
            with pytest.raises(psycopg.Error) as e:
                conn.execute(sql, (value,))
            conn.rollback()
            assert not isinstance(e.value, psycopg.errors.InFailedSqlTransaction)  # each statement runs
            assert "zyxq" not in redact_error(short_error(e.value)), redact_error(short_error(e.value))


@pytest.mark.postgres
def test_operator_names_printed_without_quotes_are_withheld_from_the_database(pg):
    """A value read as an operator's name is printed without quotes ("operator does not exist: Doe")."""
    import psycopg

    from omop_agent.db import short_error

    conn, _ = pg
    # PostgreSQL prints the input as it was given: a name part may be an operator's symbol, and space
    # and line breaks may stand around the dots and at either end
    shapes = (("regoper", "Zyxq"), ("regoper", "public.Zyxq"), ("regoperator", "Zyxq(int, int)"),
              ("regoper", "MRN12345Zyxq"), ("regoper", "Zyxq.+"), ("regoper", "+ .Zyxq"), ("regoper", "-\n.Zyxq"),
              ("regoperator", "Zyxq.+ (integer, integer)"), ("regoperator", "Zyxq . + (int, int)"),
              ("regoper", "Zyxq@example.com"))
    cases = [(t, w + v) for t, v in shapes for w in ("", "\n", "\t", "\r", "\f", " \n ")] + [(t, v + "\n") for t, v in shapes]
    for type_, value in cases:
        with pytest.raises(psycopg.Error) as e:
            conn.execute(f"SELECT %s::{type_}", (value,))
        conn.rollback()
        assert not isinstance(e.value, psycopg.errors.InFailedSqlTransaction)  # each statement runs
        assert "Zyxq" in str(e.value), (value, str(e.value))  # the value is in PostgreSQL's message
        assert "Zyxq" not in redact_error(short_error(e.value)), (value, redact_error(short_error(e.value)))


@pytest.mark.parametrize("message", [
    "operator does not exist: integer = text",
    "operator does not exist: - text",
    "operator does not exist: integer public.+ integer",
    "operator does not exist: timestamp with time zone + timestamp with time zone",
    "operator is not unique: unknown + unknown",
    "operator does not exist: character varying[] ~~ integer",
])
def test_operator_errors_about_types_are_kept(message):
    assert redact_error(message).startswith(message), redact_error(message)


@pytest.mark.parametrize("message", [
    "java.sql.BatchUpdateException: Batch entry 0 INSERT INTO t (a) VALUES ('Zyxq Jane') was aborted: "
    "ERROR: value too long for type character varying(3)  Call getNextException to see other errors in the batch.",
    "Batch entry 12 INSERT INTO t VALUES ('Zyxq Jane'), ('x') was aborted",
    "Batch entry 3 INSERT INTO t VALUES ('Zyxq Jane')",
    "Batch entry 0 UPDATE t SET a = 'Zyxq' was aborted: ERROR: x  Batch entry 1 UPDATE t SET a = 'Jane' was aborted",
    # a value holding the end marker, or the start of another entry
    "Batch entry 0 INSERT INTO t VALUES ('a was aborted'), ('Zyxq Jane') was aborted: ERROR: x",
    "Batch entry 0 INSERT INTO t VALUES ('Batch entry 1 '), ('Zyxq Jane') was aborted: ERROR: x",
    "Batch entry 0 INSERT INTO t VALUES ('a was aborted Zyxq Batch entry 1 '), ('Jane') was aborted: ERROR: x",
    "Batch entry 0 INSERT INTO t VALUES ('a was aborted: zyxq jane  Batch entry 1 x'), ('b') was aborted: ERROR: x",
    "Batch entry 0 INSERT INTO t VALUES ('Batch entry 9 zyxq was aborted jane Batch entry 2 k') was aborted",
    "Batch entry 0 INSERT INTO t VALUES ('it''s was aborted: ERROR: Zyxq Jane') was aborted: ERROR: x",
    "Batch entry 0 INSERT INTO t VALUES ('Zyxq Jane') was aborted.  Call getNextException to see the cause.",
    "Batch entry 0 INSERT INTO t VALUES ('Zyxq Jane') was aborted: FEHLER: Wert zu lang",
    # a cut message has no end
    "Batch entry 3 INSERT INTO t VALUES ('a was aborted Zyxq Jane",
    # a value in the server's message, after the statement's end
    'Batch entry 0 <unknown> was aborted: ERROR: invalid input syntax for type integer: "a was aborted Zyxq Jane"  '
    "Call getNextException to see other errors in the batch.",
    'Batch entry 0 INSERT INTO t VALUES (?) was aborted: ERROR: value too long: "x was aborted: Zyxq Jane"',
    # a server whose severity words have no case, with a value in its message holding the words
    'Batch entry 0 <unknown> was aborted: 错误: invalid input syntax for type integer: "surgery was aborted: NOTE: Zyxq Jane"',
    "Batch entry 0 INSERT INTO t VALUES ('surgery was aborted: 오류: Zyxq Jane') was aborted: 오류: x",
    'Batch entry 0 INSERT INTO t VALUES (?) was aborted: შეცდომა: "a was aborted: Zyxq Jane"',
    # the driver's own translations
    "Пакетный запрос 0 INSERT INTO t VALUES ('Zyxq Jane') прерван: ОШИБКА: x  Вызовите getNextException",
    "バッチ 0 INSERT INTO t VALUES ('Zyxq Jane') はアボートしました: ERROR: x",
    "배치 항목 0 INSERT INTO t VALUES ('Zyxq Jane') 이(가) 중단되었습니다: 오류: x",
    # the driver formats the entry's number for the JVM's locale from 1000 on
    "Batch entry 1,000 INSERT INTO t (a) VALUES ('Zyxq Jane') was aborted: ERROR: x",
    "Batch entry 12.345 INSERT INTO t (a) VALUES ('Zyxq Jane') was aborted: ERROR: x",
    "Batch entry 1\u00a0000 INSERT INTO t (a) VALUES ('Zyxq Jane') was aborted: ERROR: x",
    "Batch entry 1\u202f000 INSERT INTO t (a) VALUES ('Zyxq Jane') was aborted: ERROR: x",
    "Batch entry 1'000 INSERT INTO t (a) VALUES ('Zyxq Jane') was aborted: ERROR: x",
    "batch entry 0 INSERT INTO t VALUES ('Zyxq Jane') was aborted: ERROR: x",
    "Batch\nentry 0 INSERT INTO t VALUES ('Zyxq Jane') was\naborted: ERROR: x",
    "Batch entry 1\u2019000 INSERT INTO t (a) VALUES ('Zyxq Jane') was aborted: ERROR: x",
    "Batch entry \u0661\u066c\u0662\u0663\u0664 INSERT INTO t (a) VALUES ('Zyxq Jane') was aborted: ERROR: x",
    # forms of the message not recognised, in a message that is the driver's batch error
    "Batch-Eintrag 0 INSERT INTO t VALUES ('Zyxq Jane') wurde abgebrochen: FEHLER: x  Rufen Sie getNextException auf.",
    "Batch-Eintrag 0 INSERT INTO t VALUES ('a getNextException Zyxq Jane') wurde abgebrochen: FEHLER: x",
    "Batch entry 0 INSERT INTO t VALUES ('a') was aborted: ERROR: x  Call getNextException to see other errors in "
    "the batch.  Batch-Eintrag 1 INSERT INTO t VALUES ('Zyxq Jane') wurde abgebrochen: FEHLER: x",
    "java.sql.BatchUpdateException: Batch-Eintrag 0 INSERT INTO t VALUES ('Zyxq Jane",
    "java.sql.BatchUpdateException: Batch entry 1~234 INSERT INTO t VALUES ('a Batch entry 2 x', 'Zyxq was aborted: "
    "Jane') was aborted: ERROR: y  Call getNextException to see other errors in the batch.",
    "Batch-Eintrag 0 INSERT INTO t VALUES (E'Zyxq Jane') wurde abgebrochen  getNextException",
    # SQL whose own text holds an odd number of quotes
    "Batch entry 0 INSERT /* it's */ INTO t VALUES ('Zyxq Jane') was aborted: ERROR: x",
    "Batch entry 0 SELECT $$it's$$, ('Zyxq Jane') was aborted: ERROR: x",
])
def test_the_statement_of_a_batch_error_is_withheld(message):
    """The Java driver writes a failed batch's statement with its values in it."""
    from omop_agent.quality.repair import WITHHELD

    out = redact_error(message)
    assert "Zyxq" not in out and "Jane" not in out, out
    assert WITHHELD in out, out


@pytest.mark.parametrize("message, kept", [
    ("Batch entry 0 INSERT INTO t VALUES ('a was aborted x') was aborted: ERROR: value too long for type "
     "character varying(3)  Call getNextException to see other errors in the batch.",
     " was aborted: ERROR: value too long for type character varying("),
    ("Batch entry 0 INSERT INTO t VALUES ('x') was aborted.  Call getNextException to see the cause.",
     " was aborted.  Call getNextException to see the cause."),
    ("Batch entry 0 INSERT INTO t VALUES ('x') was aborted: 错误: 值太长了", " was aborted: 错误: 值太长了"),
    ("Пакетный запрос 0 INSERT INTO t VALUES ('x') прерван: ОШИБКА: значение не умещается",
     " прерван: ОШИБКА: значение не умещается"),
    # apostrophes in French and Italian messages do not open a literal
    ("Batch entry 0 INSERT INTO t VALUES ('x') was aborted: ERREUR: la valeur d'une clé dupliquée rompt la contrainte "
     "unique  Call getNextException to see other errors in the batch.", "ERREUR: la valeur d'une clé dupliquée rompt"),
    ("Batch entry 0 INSERT INTO t VALUES ('x') was aborted: ERRORE: annullamento dell'istruzione  "
     "Call getNextException to see other errors in the batch.", "ERRORE: annullamento dell'istruzione"),
])
def test_the_servers_message_after_a_batch_statement_is_kept(message, kept):
    """The cause after the statement is what the repair agent works from."""
    assert kept in redact_error(message), redact_error(message)


def test_batch_statements_are_withheld_in_linear_time():
    import time as _time

    for text in ("Batch entry 1 " * 25_000, "Batch entry 1 x was aborted " * 12_000,
                 "Batch entry 1 x' was aborted: ERROR: " * 12_000, "Batch entry 1 " + "' was aborted: x: " * 20_000):
        start = _time.perf_counter()
        redact_error(text)
        assert _time.perf_counter() - start < 1, len(text)


@pytest.mark.postgres
def test_values_made_of_operator_symbols_are_withheld_from_the_database(pg):
    """A semi-quantitative result ("+++", "+/-") read as an operator's name is printed as it is."""
    import psycopg

    from omop_agent.db import short_error
    from omop_agent.quality.repair import WITHHELD

    conn, _ = pg
    for value in ("+++", "+/-", "-", "~~~", "\n++", "<>"):
        with pytest.raises(psycopg.Error) as e:
            conn.execute("SELECT %s::regoper", (value,))
        conn.rollback()
        assert value.strip() in str(e.value), (value, str(e.value))
        out = redact_error(short_error(e.value))
        assert out.endswith(WITHHELD) and value.strip() not in out.replace(WITHHELD, ""), (value, out)


def test_an_operator_error_about_types_keeps_its_hint_and_its_place_in_rs_output():
    hint = "No operator matches the given name and argument types. You might need to add explicit type casts."
    out = redact_error(f"operator does not exist: integer = text HINT: {hint}")
    assert out == f"operator does not exist: integer = text HINT: {hint}", out
    r_err = ("\nError in executeSql(conn, sql): org.postgresql.util.PSQLException: ERROR: "
             f"operator does not exist: integer = text\n  Hint: {hint}\n  Position: 34")
    assert "operator does not exist: integer = text DETAIL: (withheld" in redact_error(r_err, cut=True)


def test_a_hint_with_a_translated_quote_is_withheld_and_says_so():
    out = redact_error('column "person_id" does not exist HINT: Perhaps you meant \u00abZyxq\u00bb.')
    assert "Zyxq" not in out and out.endswith("HINT: (withheld: may contain record values)"), out


def test_a_hint_withheld_at_a_translated_quote_says_so():
    out = redact_error("la colonne «Zyxq» n'existe pas HINT: Perhaps you meant to reference the column \"person.person_id\".")
    assert "Zyxq" not in out and "HINT: (withheld" in out, out


@pytest.mark.parametrize("body,expected", [
    ("exit 1", "Rscript exited with an error status"),
    ("kill -9 $$", "Rscript was stopped by SIGKILL"),
])
def test_an_r_run_that_fails_without_a_word_still_names_its_cause(tmp_path, body, expected):
    ws = Workspace(tmp_path / "work")
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=_fake_r(tmp_path, body)), ws) is None
    assert expected in dqd_r.r_failure_summary(ws)


def test_unreadable_results_whose_log_cannot_be_written_are_never_summarized_as_rs_warning(tmp_path, monkeypatch):
    ws = Workspace(tmp_path / "work")
    results = dqd_r.dqd_results_path(ws)
    body = f"echo 'Warning message: something harmless' >&2\nprintf 'not json' > {results}\nexit 0"
    real, writes = dqd_r.atomic_write_text, []

    def second_write_fails(path, text, *a, **k):  # the run's stderr is written, the note of the bad results is not
        if path.name == dqd_r.STDERR_LOG:
            writes.append(text)
            if len(writes) > 1:
                raise OSError(28, "No space left on device")
        return real(path, text, *a, **k)

    monkeypatch.setattr(dqd_r, "atomic_write_text", second_write_fails)
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=_fake_r(tmp_path, body)), ws) is None
    summary = dqd_r.r_failure_summary(ws)
    assert "harmless" not in summary and "could not be read" in summary, summary


def test_a_missing_r_whose_log_cannot_be_written_is_recorded(tmp_path, monkeypatch):
    ws = Workspace(tmp_path / "work")
    _refuse_writing(monkeypatch, dqd_r.STDERR_LOG)
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=_fake_r(tmp_path, "exit 0", probe_ok=False)), ws) is None
    dqd_r.mark_r_unavailable(ws)
    assert ws.audit_log.read_text().count("dqd_r_log_unwritten") == 2


@pytest.mark.parametrize("results", ["{}", "null", '{"CheckResults": {"checkName": ["a"]}}',
                                     '{"checkResults": [{"checkName": "a"}]}', '{"CheckResults": []}',
                                     '{"CheckResults": [1, 2]}', '{"CheckResults": [{"checkName": "a"}, 5]}'])
def test_r_results_without_checks_are_a_failed_run(tmp_path, results):
    """DQD writes thousands of checks: results with none are not a passed run, even under require_r_dqd."""
    ws = Workspace(tmp_path / "work")
    out = dqd_r.dqd_results_path(ws)
    body = f"cat > {out} <<'JSON'\n{results}\nJSON\nexit 0"
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=_fake_r(tmp_path, body)), ws) is None
    assert "dqd_r_failed" in ws.audit_log.read_text()
    summary = dqd_r.r_failure_summary(ws)
    assert "holds no checks" in summary or "could not be read" in summary, summary


@pytest.mark.parametrize("banner", ["Picked up JAVA_TOOL_OPTIONS: -Dx=1", "Picked up _JAVA_OPTIONS: -Xmx1g",
                                    "NOTE: Picked up JDK_JAVA_OPTIONS: -Xss2m"])
def test_an_r_run_killed_after_the_jvm_started_still_names_its_cause(tmp_path, banner):
    """The JVM prints its options on stderr when it starts: a run killed then wrote nothing of its own."""
    ws = Workspace(tmp_path / "work")
    rscript = _fake_r(tmp_path, f"echo '{banner}' >&2\nkill -9 $$")
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=rscript), ws) is None
    assert "SIGKILL" in dqd_r.r_failure_summary(ws)


def test_an_r_run_killed_after_printing_progress_names_the_signal(tmp_path):
    """R prints its progress on stderr: a run killed then has lines that are not its error."""
    ws = Workspace(tmp_path / "work")
    body = ("echo 'Picked up JAVA_TOOL_OPTIONS: -Duser.language=en' >&2\n"
            "echo 'Connecting using PostgreSQL driver' >&2\necho 'Processing analysis 12' >&2\nkill -9 $$")
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=_fake_r(tmp_path, body)), ws) is None
    summary = dqd_r.r_failure_summary(ws)
    assert "SIGKILL" in summary and "Connecting" not in summary and "Processing" not in summary, summary


# R's earlier output that the summary withholds from: a Java field line, a stray quote
_R_DETAIL = ("echo 'Error executing SQL:' >&2\n"
             "echo 'org.postgresql.util.PSQLException: ERROR: null value in column \"x\" violates not-null constraint' >&2\n"
             "echo '  Detail: Failing row contains (1, 2).' >&2\necho 'Retrying' >&2\n")
_R_QUOTE = "echo 'Warning in f(\"abc) : something' >&2\n"


@pytest.mark.parametrize("earlier", [_R_DETAIL, _R_QUOTE], ids=["field-line", "stray-quote"])
@pytest.mark.parametrize("ending,cause", [("kill -9 $$", "Rscript was stopped by SIGKILL"),
                                          ("sleep 5", "timed out after 1 s"),
                                          ("echo '{\"CheckResults\": []}' > RESULTS\nexit 0", "holds no checks"),
                                          ("exit 0", "exited without writing")],
                         ids=["kill", "timeout", "no-checks", "no-results"])
def test_the_cause_of_a_failed_r_run_survives_earlier_output_that_is_withheld(tmp_path, earlier, ending, cause):
    ws = Workspace(tmp_path / "work")
    body = earlier + ending.replace("RESULTS", str(dqd_r.dqd_results_path(ws)))
    outcome: dict[str, str] = {}
    cfg = plain_config(tmp_path, rscript=_fake_r(tmp_path, body))
    assert dqd_r.run_r_dqd(cfg, ws, timeout=1, outcome=outcome) is None
    from_memory = dqd_r.r_failure_summary(ws, stderr=outcome["stderr"], cause=outcome["cause"])
    from_file = dqd_r.r_failure_summary(ws)
    assert from_memory == from_file and from_file.startswith("Error: ") and cause in from_file, from_file
    assert "Failing row" not in from_file and "abc" not in from_file, from_file


@pytest.mark.parametrize("banner", ["Picked up JAVA_TOOL_OPTIONS: -Dx=1", "NOTE: Picked up JDK_JAVA_OPTIONS: -Xss2m"])
def test_an_r_run_that_exits_with_only_the_jvms_lines_says_it_wrote_no_error(tmp_path, banner):
    ws = Workspace(tmp_path / "work")
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=_fake_r(tmp_path, f"echo '{banner}' >&2\nexit 2")), ws) is None
    assert "exited with an error status and wrote no error" in dqd_r.r_failure_summary(ws)


@pytest.mark.parametrize("last", ["printf 'Error: timed out after 5551234 s\\n' >&2",
                                  "printf 'Error: timed out after 5551234 s\\r\\n' >&2",
                                  "printf 'Error: Rscript could not be started (Zyxq)\\n' >&2",
                                  "printf 'Error: Rscript was stopped by SIGZYXQ\\n' >&2"],
                         ids=["timeout", "crlf", "not-started", "signal"])
def test_rs_own_last_line_is_never_read_as_the_cause(tmp_path, last):
    """A failed run's error output ends with a line of this program's, so R's last line, however it
    reads, goes through the redaction like the rest of R's output."""
    ws = Workspace(tmp_path / "work")
    body = "echo 'Error in f: invalid input syntax for type integer: \"x' >&2\n" + last + "\nexit 1"
    outcome: dict[str, str] = {}
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=_fake_r(tmp_path, body)), ws, outcome=outcome) is None
    from_memory = dqd_r.r_failure_summary(ws, stderr=outcome["stderr"], cause=outcome["cause"])
    from_file = dqd_r.r_failure_summary(ws)
    assert outcome["cause"] == "" and from_memory == from_file, (from_memory, from_file)
    assert "5551234" not in from_file and "Zyxq" not in from_file and "ZYXQ" not in from_file, from_file


@pytest.mark.parametrize("ending,cause", [("kill -9 $$", "Rscript was stopped by SIGKILL"),
                                          ("exit 0", "exited without writing")], ids=["kill", "no-results"])
def test_a_failed_r_runs_summary_shows_the_cause_once_and_rs_own_error(tmp_path, ending, cause):
    ws = Workspace(tmp_path / "work")
    body = "echo 'Error in executeSql(conn, sql) : the connection was lost' >&2\n" + ending
    outcome: dict[str, str] = {}
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=_fake_r(tmp_path, body)), ws, outcome=outcome) is None
    for summary in (dqd_r.r_failure_summary(ws, stderr=outcome["stderr"], cause=outcome["cause"]),
                    dqd_r.r_failure_summary(ws)):
        assert summary.count(cause) == 1 and "the connection was lost" in summary, summary
        assert summary.index(cause) < summary.index("the connection was lost"), summary


def test_r_output_that_ends_like_a_cause_is_still_redacted(tmp_path):
    """Only the line this program wrote is shown as written: R's own last line is redacted."""
    ws = Workspace(tmp_path / "work")
    d = dqd_r.dqd_output_dir(ws)
    d.mkdir(parents=True)
    (d / dqd_r.STDERR_LOG).write_text('Error in f: relation "Zyxq" does not exist\nError: timed out after Zyxq s\n')
    assert "Zyxq" not in dqd_r.r_failure_summary(ws)


def test_an_r_summary_with_nothing_to_show_says_so(tmp_path):
    ws = Workspace(tmp_path / "work")
    d = dqd_r.dqd_output_dir(ws)
    d.mkdir(parents=True)
    (d / dqd_r.STDERR_LOG).write_text("Picked up _JAVA_OPTIONS: -Xmx1g\n\n")
    assert "no error" in dqd_r.r_failure_summary(ws)


def test_results_too_deep_to_read_are_a_failed_run_with_its_logs(tmp_path):
    ws = Workspace(tmp_path / "work")
    out = dqd_r.dqd_results_path(ws)
    body = f"python3 -c \"print('[' * 300000 + ']' * 300000)\" > {out}\necho 'Error-free R output' >&2\nexit 0"
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=_fake_r(tmp_path, body)), ws) is None
    assert "could not be read" in dqd_r.r_failure_summary(ws)
    assert (dqd_r.dqd_output_dir(ws) / "rscript.log").exists() and "dqd_r_failed" in ws.audit_log.read_text()


def test_a_fault_in_reading_r_results_is_raised_after_the_logs_are_kept(tmp_path, monkeypatch):
    """A fault in this program is not reported as unreadable results: it is raised, R's output kept."""
    ws = Workspace(tmp_path / "work")
    out = dqd_r.dqd_results_path(ws)
    body = f"echo '{{\"CheckResults\": [{{\"checkName\": \"a\"}}]}}' > {out}\necho 'R said this' >&2\nexit 0"

    def broken():
        raise KeyError("a bug")

    monkeypatch.setattr(dqd_r, "check_catalog", broken)
    with pytest.raises(KeyError):
        dqd_r.run_r_dqd(plain_config(tmp_path, rscript=_fake_r(tmp_path, body)), ws)
    assert "R said this" in (dqd_r.dqd_output_dir(ws) / dqd_r.STDERR_LOG).read_text()
    assert "dqd_r_failed" in ws.audit_log.read_text()


def test_r_output_that_cannot_be_written_is_still_summarized_and_its_cause_recorded(tmp_path, monkeypatch):
    ws = Workspace(tmp_path / "work")
    _refuse_writing(monkeypatch, dqd_r.STDERR_LOG)
    _refuse_writing(monkeypatch, "rscript.log")
    outcome: dict = {}
    rscript = _fake_r(tmp_path, "echo 'Error in step() : the real cause' >&2\nexit 1")
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=rscript), ws, outcome=outcome) is None
    assert "the real cause" in dqd_r.r_failure_summary(ws, stderr=outcome["stderr"])
    audit = ws.audit_log.read_text()
    assert "OSError" in audit and '"log"' not in audit.split("dqd_r_failed")[1].split("\n")[0]


def test_an_r_script_that_cannot_be_written_is_a_failed_run(tmp_path, monkeypatch):
    ws = Workspace(tmp_path / "work")

    def refuse(*a, **k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(dqd_r, "write_r_script", refuse)
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=_fake_r(tmp_path, "exit 0")), ws) is None
    assert "R script could not be written (PermissionError)" in dqd_r.r_failure_summary(ws)
    assert "dqd_r_failed" in ws.audit_log.read_text()


def test_a_dqd_folder_that_cannot_be_made_is_named_as_such(tmp_path):
    ws = Workspace(tmp_path / "work")
    dqd_r.dqd_output_dir(ws).parent.mkdir(parents=True, exist_ok=True)
    dqd_r.dqd_output_dir(ws).write_text("a file where the folder goes")
    with pytest.raises(dqd_r.RunNotStarted, match="could not be created"):
        dqd_r.mark_r_unavailable(ws)


def test_a_timed_out_run_records_its_limit(tmp_path):
    ws = Workspace(tmp_path / "work")
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=_fake_r(tmp_path, "sleep 5")), ws, timeout=1) is None
    assert "timed out" in dqd_r.r_failure_summary(ws)
    assert "timeout after 1 s" in ws.audit_log.read_text()


def test_an_earlier_runs_error_never_survives_a_run_whose_log_cannot_be_written(tmp_path, monkeypatch):
    """The files are removed before each run: a write that fails then leaves no file, not the last one."""
    ws = Workspace(tmp_path / "work")
    _stale_run(tmp_path, ws)
    _refuse_writing(monkeypatch, dqd_r.STDERR_LOG)
    rscript = _fake_r(tmp_path, "echo 'Error in run2() : the second' >&2\nexit 1", name="r2")
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=rscript), ws) is None
    assert "RUN-ONE-STALE" not in dqd_r.r_failure_summary(ws)


@pytest.mark.parametrize("results", ['{"CheckResults": 5}', '{"CheckResults": [{"numViolatedRows": 1e999}]}'])
def test_r_results_of_the_wrong_shape_are_a_failed_run(tmp_path, results):
    ws = Workspace(tmp_path / "work")
    rscript = _fake_r(tmp_path, f"printf '%s' '{results}' > dqd_results.json\nexit 0")
    assert dqd_r.run_r_dqd(plain_config(tmp_path, rscript=rscript), ws) is None
    assert "could not be read" in dqd_r.r_failure_summary(ws)
    assert '"dqd_r_failed"' in ws.audit_log.read_text()


@pytest.mark.parametrize("stderr", [
    # R cuts a long error message (R_WarnLength) and marks the cut in R's language
    'Error in rJava::.jcall(connection@jConnection, "V", "execute", sql) : \n'
    '  execute JDBC update query failed (ERROR: invalid input syntax for type integer: "Zyxq Jane ' + "x" * 900
    + " [... truncated]\nExecution halted\n",
    'Error in f() : column "x"\nError: invalid input syntax for type integer: "5" Zyxq Jane ' + "x" * 900
    + " [... gekürzt]\n",
], ids=["odd-quotes", "even-quotes"])
def test_a_value_cut_by_r_never_reaches_the_r_summary(tmp_path, stderr):
    """R's own cut can fall inside a value, and its mark is translated: R's error output is always
    treated as cut."""
    ws = Workspace(tmp_path / "work")
    (ws.root / "dqd").mkdir(parents=True)
    (ws.root / "dqd" / dqd_r.STDERR_LOG).write_text(stderr)
    assert "Zyxq" not in dqd_r.r_failure_summary(ws), dqd_r.r_failure_summary(ws)


@pytest.mark.postgres
def test_privacy_pii_columns_wins_over_not_pii_columns_in_the_repair_agent(repair_env):
    """A column listed in both privacy.pii_columns and privacy.not_pii_columns is an identifier,
    as ``privacy.apply_overrides`` and the validator decide: the repair agent never accepts what
    the validator refuses."""
    from omop_agent.models import JoinSpec
    from omop_agent.privacy import link_columns
    from omop_agent.quality.repair import identifier_issue, mapping_issues

    state, _ = repair_env
    privacy = state.cfg.privacy.model_copy(update={"pii_columns": ["individuals.individual_id"],
                                                   "not_pii_columns": ["individuals.individual_id"]})
    state.cfg = state.cfg.model_copy(update={"privacy": privacy})
    state.link_columns = link_columns(state.profile, privacy)
    tm = state.spec.mapping_for("person").model_copy(deep=True)
    tm.joins = [JoinSpec(table="clinic_visits", alias="v", join_type="left", on='v.individual_id = i."individual_id"')]
    assert any("selects its rows" in i for i in mapping_issues(state, tm)), mapping_issues(state, tm)
    assert identifier_issue(state, tm)  # refused too (it reads the column, now an identifier)


@pytest.mark.postgres
def test_the_repair_agents_database_check_links_only_on_the_reviewed_flags(repair_env):
    """The repair agent's database check (``identifier_issue``) refuses a join that links a reviewed
    identifier to a column only the model labelled, and names the side that may not link; once the
    review flags that column too, the same join is a link and passes."""
    from omop_agent.models import JoinSpec
    from omop_agent.quality.repair import identifier_issue

    state, _ = repair_env
    reviewed = {t: set(c) for t, c in state.link_columns.items()}
    assert "phone" in reviewed["individuals"] and "individual_id" not in reviewed.get("clinic_visits", set())
    state.profile = state.profile.model_copy(deep=True)
    for t in state.profile.tables:  # the model labels clinic_visits.individual_id: an identifier when read only
        if t.name == "clinic_visits":
            for c in t.columns:
                if c.name == "individual_id":
                    c.is_pii, c.pii_reason = True, "labelled by the model"
    tm = state.spec.mapping_for("person").model_copy(deep=True)
    tm.joins = [JoinSpec(table="clinic_visits", alias="v", join_type="left", on="v.individual_id = i.phone")]
    issue = identifier_issue(state, tm) or ""
    assert issue.startswith("selects its rows by direct identifier column(s)"), issue
    assert "clinic_visits.individual_id is treated as a direct identifier when read" in issue, issue
    state.link_columns = {**reviewed, "clinic_visits": {"individual_id"}}
    assert identifier_issue(state, tm) is None


@pytest.mark.postgres
def test_the_repair_agents_profile_tool_marks_the_columns_a_join_may_not_link_on(repair_env):
    """The profile the repair agent reads through its tool carries the same mark as the designer's:
    a column only the model labelled is marked, a reviewed one is not."""
    from omop_agent.quality.repair import build_repair_tools

    state, _ = repair_env
    state.profile = state.profile.model_copy(deep=True)
    for t in state.profile.tables:
        if t.name == "clinic_visits":
            for c in t.columns:
                if c.name == "individual_id":
                    c.is_pii, c.pii_reason = True, "labelled by the model"
    tools = {t.name: t for t in build_repair_tools(state)}

    def line(table: str, column: str) -> str:
        out = tools["get_source_profile"].invoke({"table": table})
        return next(x for x in out.splitlines() if x.startswith(f"  - {column}:"))

    assert "a join may not link on it" in line("clinic_visits", "individual_id")
    assert "PII" in line("individuals", "phone") and "a join may not link on it" not in line("individuals", "phone")


def test_the_repair_agent_clears_entries_as_privacy_normalises_them():
    """``_cleared`` reads both lists as ``privacy`` does: stripped, lower case, and an entry
    privacy.pii_columns also lists stays an identifier."""
    from types import SimpleNamespace

    from omop_agent.quality.repair import _cleared

    privacy = PrivacyConfig(pii_columns=[" Individuals.Phone "],
                            not_pii_columns=["individuals.phone", " Deaths.Cause ", "visits.ID"])
    state = SimpleNamespace(cfg=SimpleNamespace(privacy=privacy))
    assert _cleared(state) == {"deaths.cause", "visits.id"}



@pytest.mark.parametrize("stop", ["tool_stopped", "credentials_refused"])
def test_a_database_or_credential_stop_records_the_iterations_edits_as_reverted(monkeypatch, tmp_path, stop):
    """A repair that stops because the database failed under a tool (ToolStopped) or the model server
    refused the credentials (LLMCredentialsRefused) keeps none of that iteration's edits, and says so in
    repairs.json as a dry-run stop does: each edit made before the stop is recorded as reverted, the
    spec is not written, and the stop is raised."""
    from types import SimpleNamespace

    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import AgentResult, LLMCredentialsRefused, ToolStopped
    from omop_agent.models import RepairAction

    class Inp(pydantic.BaseModel):
        n: int = 0

    error = (ToolStopped("the database could not run the check of this edit (OperationalError)")
             if stop == "tool_stopped" else LLMCredentialsRefused("the model server refused the credentials"))

    def tools(state):
        def edit(i):
            if i.n == 0:
                state.actions.append(RepairAction(iteration=1, target_table="person", target_field="gender_concept_id",
                                                  change="c", rationale="r", trigger="t"))
                return "APPLIED"
            raise error
        return [repair._refused_on_error(state, repair.AgentTool("edit", "d", Inp, edit))]

    class TwoCalls:
        provider = "fake"

        def run_agent(self, *, tools, **_kw):
            tools[0].invoke({"n": 0})
            if stop == "tool_stopped":
                tools[0].invoke({"n": 1})
            raise error
            return AgentResult(final_text="")  # pragma: no cover

    monkeypatch.setattr(repair, "repair_triggers", lambda *a: ([], [SimpleNamespace(key="k1", table="person")]))
    monkeypatch.setattr(repair, "build_repair_prompt", lambda *a, **k: "p")
    monkeypatch.setattr(repair, "build_repair_tools", tools)
    monkeypatch.setattr(repair, "repair_system", lambda cfg: "s")
    ws = Workspace(tmp_path / "w")
    cfg = SimpleNamespace(llm=SimpleNamespace(max_agent_iterations=5), privacy=PrivacyConfig())
    with pytest.raises(type(error)):
        repair.repair_spec(load_ref(), iteration=1, dq=None, etl_result=None, llm=TwoCalls(), conn=None, schemas=None,
                           cfg=cfg, ws=ws, profile=None, link_columns={})
    saved = json.loads(ws.repairs_json.read_text())
    assert len(saved) == 1 and saved[0]["reverted"] is True
    assert not ws.spec_yaml.exists()
    assert [e["event"] for e in ws.read_audit() if e["event"].startswith("repair")] == ["repair_stopped"]


def test_a_database_or_credential_stop_survives_a_failing_audit(monkeypatch, tmp_path, caplog):
    """The stop is what is raised even when its audit cannot be written; the audit's failure is logged
    by type on the module logger."""
    from types import SimpleNamespace

    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    error = ToolStopped("the database could not run the check of this edit (OperationalError)")

    class Stops:
        provider = "fake"

        def run_agent(self, **_kw):
            raise error

    monkeypatch.setattr(repair, "repair_triggers", lambda *a: ([], [SimpleNamespace(key="k1", table="person")]))
    monkeypatch.setattr(repair, "build_repair_prompt", lambda *a, **k: "p")
    monkeypatch.setattr(repair, "build_repair_tools", lambda state: [])
    monkeypatch.setattr(repair, "repair_system", lambda cfg: "s")
    ws = Workspace(tmp_path / "w")

    def audit(*_a, **_k):
        raise PermissionError("audit.jsonl")

    monkeypatch.setattr(ws, "audit", audit)
    with caplog.at_level(logging.ERROR, logger="omop_agent.quality.repair"), pytest.raises(ToolStopped):
        repair.repair_spec(load_ref(), iteration=1, dq=None, etl_result=None, llm=Stops(), conn=None, schemas=None,
                           cfg=SimpleNamespace(llm=SimpleNamespace(max_agent_iterations=5), privacy=PrivacyConfig()), ws=ws, profile=None,
                           link_columns={})
    assert any("PermissionError" in r.getMessage() for r in caplog.records)


def test_an_error_is_about_the_sql_by_its_class_and_where_the_check_runs():
    """An error is about the SQL a check reads when its SQLSTATE class is one of the SQL-statement
    classes. A refused permission is about the SQL only where the check runs as the build's role,
    whose grants define the scope; where it runs as the connection's role it is the grants', and
    stops the run. An error with no SQLSTATE, a timeout or a lost connection never is."""
    import psycopg

    from omop_agent import pii_reads

    lookup = psycopg.errors.lookup
    for code in ("42601", "42P01", "22012", "0A000", "3F000", "21000", "54001"):
        assert pii_reads.about_the_sql(lookup(code)("x"), permission_is_sql=True), code
        assert pii_reads.about_the_sql(lookup(code)("x"), permission_is_sql=False), code
    assert pii_reads.about_the_sql(lookup("42501")("x"), permission_is_sql=True)
    assert not pii_reads.about_the_sql(lookup("42501")("x"), permission_is_sql=False)
    for error in (lookup("57014")("x"), lookup("57P01")("x"), lookup("55P03")("x"), lookup("XX000")("x"),
                  psycopg.OperationalError("x")):
        assert not pii_reads.about_the_sql(error, permission_is_sql=True), error
        assert not pii_reads.about_the_sql(error, permission_is_sql=False), error
    # one definition: the repair module keeps no copy of its own
    assert not hasattr(repair, "_about_the_sql") and not hasattr(repair, "_SQL_CLASSES")
