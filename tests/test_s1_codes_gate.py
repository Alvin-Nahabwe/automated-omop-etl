"""A source code the approved profile did not show is approved before a mapping prompt sends it."""

from __future__ import annotations

import csv
import json

import pytest

from conftest import make_config
from omop_agent import codes_review
from omop_agent.approvals import GATES, gate_state, record_approval, recorded_approver
from omop_agent.models import ETLSpec, MappingDecision
from omop_agent.pipeline import Pipeline, PipelineStopped, auto_approve
from omop_agent.report.inspection import _reviews
from people_cases import FEW, THE_PERSON, write_source
from test_vocab import CapturingLLM

SPEC = {"person_key": {"table": "people", "expression": "study"}, "table_mappings": [
    {"target_table": "person", "source": {"table": "people", "alias": "p"}, "fields": [
        {"target_field": "person_id", "kind": "person_id", "expression": "p.study"},
        {"target_field": "gender_concept_id", "kind": "constant", "expression": "0"},
        {"target_field": "year_of_birth", "kind": "expression", "expression": "extract(year from p.dob::date)"},
        {"target_field": "race_concept_id", "kind": "constant", "expression": "0"},
        {"target_field": "ethnicity_concept_id", "kind": "constant", "expression": "0"}]},
    {"target_table": "condition_occurrence", "source": {"table": "diagnoses", "alias": "d"},
     "joins": [{"table": "visits", "alias": "v", "on": "v.visit_id = d.visit_id"}], "fields": [
        {"target_field": "condition_occurrence_id", "kind": "auto_id"},
        {"target_field": "person_id", "kind": "person_id", "expression": "v.study"},
        {"target_field": "condition_concept_id", "kind": "concept_map", "expression": "d.problem",
         "vocabulary": "SRC_DX", "target_domain": "Condition"},
        {"target_field": "condition_start_date", "kind": "expression", "expression": "v.seen::date"},
        {"target_field": "condition_type_concept_id", "kind": "constant", "expression": "32817"}]}]}


class Remote(CapturingLLM):
    provider = "openai_compatible"


@pytest.fixture
def project(pg, tmp_path):
    """Staged and profiled, with the profile approved for a remote model; three values per column are listed."""
    conn, schemas = pg
    cfg = make_config(tmp_path, write_source(tmp_path / "data"), schemas, provider="openai_compatible",
                      base_url="https://models.example/v1", model="m")
    cfg.privacy.max_values_per_column = 3  # one of the four common diagnoses is not in the profile text
    p = Pipeline(cfg, log=lambda m: None)
    p.llm = Remote()
    p.approver = recorded_approver(p.ws)
    with pytest.raises(PipelineStopped):
        p.stage_and_profile(), p._privacy_gate()
    record_approval(p.ws, "privacy", "Asha")
    p.load_vocabulary()
    p.ws.save_yaml(p.ws.spec_yaml, ETLSpec.model_validate(SPEC))
    yield p
    p.close()


def codes(p) -> list[str]:
    return [c["source_code"] for c in codes_review.json.loads(codes_review.review_path(p.ws).read_text())["codes"]]


@pytest.mark.postgres
def test_a_code_the_profile_did_not_show_waits_for_approval(project):
    with pytest.raises(PipelineStopped, match="approve codes") as stopped:
        project.map_vocabulary()
    assert stopped.value.stage == "codes" and project.llm.calls == []
    assert project.ws.stage_status("codes") == "awaiting_review"
    new = codes(project)
    assert len(new) == 1  # only what the profile text had not shown
    assert not {FEW, THE_PERSON["problem"]} & set(new)
    text = (project.ws.root / codes_review.REVIEW_MD).read_text()
    assert new[0] in text and "https://models.example" in text and THE_PERSON["problem"] not in text

    record_approval(project.ws, "codes", "Asha")
    with pytest.raises(PipelineStopped) as stopped:
        project.map_vocabulary()
    assert stopped.value.stage == "vocab_map"  # mapped: the next thing to review is the mappings
    assert project.llm.calls and new[0] in project.llm.calls[0][1]


@pytest.mark.postgres
def test_every_value_in_a_mapping_prompt_was_in_an_approved_text(project):
    approved = (project.ws.root / "privacy_review.md").read_text()
    with pytest.raises(PipelineStopped):
        project.map_vocabulary()
    approved += (project.ws.root / codes_review.REVIEW_MD).read_text()
    record_approval(project.ws, "codes", "Asha")
    with pytest.raises(PipelineStopped):
        project.map_vocabulary()
    sent = [codes_review.json.loads(line.split("source_code: ", 1)[1])
            for _, prompt in project.llm.calls for line in prompt.splitlines() if "source_code: " in line]
    assert len(sent) == 4 and all(c in approved for c in sent)


@pytest.mark.postgres
def test_a_later_extract_asks_only_about_its_new_codes_and_a_new_address_asks_again(project, tmp_path):
    with pytest.raises(PipelineStopped):
        project.map_vocabulary()
    record_approval(project.ws, "codes", "Asha")
    project.cfg.llm.base_url = "https://elsewhere.example/v1"
    project._privacy_checked = True  # the privacy gate asks again too: this is about the codes
    with pytest.raises(PipelineStopped) as stopped:
        project.map_vocabulary()
    assert stopped.value.stage == "codes"
    assert any("address" in r for r in gate_state(project.ws, "codes").reasons)
    project.cfg.llm.base_url = "https://models.example/v1"
    with pytest.raises(PipelineStopped, match="vocab_map"):
        project.map_vocabulary()

    with (tmp_path / "data" / "diagnoses.csv").open("a", newline="") as fh:
        csv.writer(fh).writerows([5001 + 3 * i, "Cholera"] for i in range(60))
    with pytest.raises(PipelineStopped):
        project.stage_and_profile(restage=True), project._privacy_gate()
    record_approval(project.ws, "privacy", "Asha")
    with pytest.raises(PipelineStopped) as stopped:
        project.map_vocabulary()
    assert stopped.value.stage == "codes" and codes(project) == ["Cholera"]


@pytest.mark.postgres
def test_a_remap_is_not_lost_while_the_codes_wait(project):
    with pytest.raises(PipelineStopped):
        project.map_vocabulary()
    record_approval(project.ws, "codes", "Asha")
    with pytest.raises(PipelineStopped):
        project.map_vocabulary()
    before = len(project.llm.calls)
    project.cfg.llm.model = "other"
    project._privacy_checked = True
    with pytest.raises(PipelineStopped) as stopped:
        project.map_vocabulary(remap=True)
    assert stopped.value.stage == "codes" and len(project.llm.calls) == before
    assert project.ws.decisions_json.exists()  # the earlier decisions stay until the new ones are made


@pytest.mark.postgres
def test_run_yes_and_on_premises_need_no_codes_review_and_leave_no_file(project):
    project.approver = auto_approve
    project.map_vocabulary()
    events = [e for e in (codes_review.json.loads(x) for x in project.ws.audit_log.read_text().splitlines())
              if e.get("event") == "review_gate" and e.get("stage") == "codes"]
    assert events and events[-1]["outcome"] == "skipped"
    project.cfg.llm.on_premises = True
    project.map_vocabulary(remap=True)
    assert not codes_review.review_path(project.ws).exists()


def reported(p) -> tuple[dict, list[str]]:
    """The report's row for the codes and its caveats, as after a run."""
    decisions = [MappingDecision.model_validate(d) for d in json.loads(p.ws.decisions_json.read_text())]
    rows, caveats = _reviews(p.cfg, p.ws, p.ws.read_audit(), [], decisions)
    return next(r for r in rows if r["gate"] == GATES["codes"]), [c for c in caveats if "source codes" in c]


@pytest.mark.postgres
def test_continuing_after_the_mapping_review_keeps_the_approval_of_the_codes(project):
    for stage in ("codes", "vocab_map"):
        with pytest.raises(PipelineStopped):
            project.map_vocabulary()
        record_approval(project.ws, stage, "Asha")
    calls = len(project.llm.calls)
    project.map_vocabulary()
    row, caveats = reported(project)
    assert len(project.llm.calls) == calls and caveats == []
    assert (row["state"], row["by"]) == ("approved", "Asha")


@pytest.mark.postgres
def test_codes_sent_without_approval_are_still_reported_after_a_run_that_sends_none(project):
    project.approver = auto_approve
    for _ in range(2):
        project.map_vocabulary()
        row, caveats = reported(project)
        assert row["state"] == "awaiting review" and len(caveats) == 1


@pytest.mark.postgres
def test_codes_that_wait_and_are_no_longer_mapped_need_no_approval(project):
    with pytest.raises(PipelineStopped, match="approve codes"):
        project.map_vocabulary()
    project._codes_gate([], project.load_profile())
    assert not codes_review.review_path(project.ws).exists() and project.ws.stage_status("codes") == "done"
