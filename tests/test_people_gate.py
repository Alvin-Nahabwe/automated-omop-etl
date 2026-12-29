"""The person key is confirmed by a person before the source is profiled, in every mode."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from conftest import make_config
from omop_agent import approvals, people_review
from omop_agent.approvals import gate_state, record_approval, recorded_approver
from omop_agent.fsutil import UnreadableFile
from omop_agent.people import (
    ColumnFacts, PeopleFacts, PeopleLinks, PersonLink, TableFacts, link_warnings, load_links, save_facts, save_links,
)
from omop_agent.pipeline import Pipeline, PipelineStopped, auto_approve
from omop_agent.workspace import Workspace
from people_cases import write_source

pytestmark = pytest.mark.people_gate  # nothing confirms the links for these tests


@pytest.fixture
def project(pg, tmp_path):
    _, schemas = pg
    return make_config(tmp_path, write_source(tmp_path / "data"), schemas)


def confirm(p: Pipeline, by: str = "Asha", **kw) -> None:
    people_review.refresh(p.cfg, p.ws)
    record_approval(p.ws, "people", by, **kw)


def custom(stage, message, paths):
    return True


@pytest.mark.postgres
@pytest.mark.parametrize("approver", ["skip", "recorded", "custom", "stage"])
def test_nothing_is_profiled_before_the_links_are_confirmed(project, approver):
    p = Pipeline(project, log=lambda m: None)
    stage = lambda *a: True  # noqa: E731
    stage.mode = "stage"
    p.approver = {"skip": auto_approve, "recorded": recorded_approver(p.ws), "custom": custom, "stage": stage}[approver]
    try:
        with pytest.raises(PipelineStopped, match="approve people") as stopped:
            p.stage_and_profile()
        assert stopped.value.stage == "people"
        assert not p.ws.profile_json.exists()
        assert p.ws.stage_status("people") == "awaiting_review"
        assert load_links(p.ws).tables["visits"].column == "study"
        confirm(p)
        profile = p.stage_and_profile()
        assert profile.table("visits").counted_in == "people"
        assert p.ws.stage_status("people") == "done"
    finally:
        p.close()


@pytest.mark.postgres
def test_a_run_goes_on_from_the_tables_staged_before_the_stop(project):
    p = Pipeline(project, log=lambda m: None)
    try:
        with pytest.raises(PipelineStopped):
            p.stage_and_profile()
        confirm(p)
        for f in (project.source.path).glob("*.csv"):
            f.unlink()  # the extract is gone: the staged tables are what was confirmed
        p.stage_and_profile()
        assert p.ws.profile_json.exists()
    finally:
        p.close()


@pytest.mark.postgres
def test_a_key_that_looks_like_a_card_needs_the_warning_accepted(project):
    p = Pipeline(project, log=lambda m: None)
    try:
        with pytest.raises(PipelineStopped):
            p.stage_and_profile()
        links = load_links(p.ws)
        links.tables["visits"] = links.tables["visits"].model_copy(update={"column": "card"})
        save_links(p.ws, links)
        review = people_review.refresh(p.cfg, p.ws)
        assert [w["table"] for w in review["warnings"] if w["serious"]] == ["visits"]
        with pytest.raises(approvals.WarningsNotAccepted):
            confirm(p)
        assert not gate_state(p.ws, "people").current
        confirm(p, accept_warnings=True)
        assert gate_state(p.ws, "people").current
    finally:
        p.close()


@pytest.mark.parametrize("kind, before, after", [
    ("several_per_person", {"weight": 0.4}, {"weight": 0.5, "patient_no": 0.4}),
    ("names_like_values", ["Zawadi_Nyambura"], ["Zawadi_Nyambura", "Grace_Achieng"]),
])
def test_an_accepted_warning_covers_no_other_columns(kind, before, after):
    """One false alarm that was accepted would hide the next warning about the same table."""
    def warned(found) -> list:
        names = found if isinstance(found, list) else []
        facts = PeopleFacts(tables={"visits": TableFacts(rows=100, columns=["no", "weight", "patient_no", *names], keys={
            "no": ColumnFacts(filled=100, distinct=60, several_per=found if isinstance(found, dict) else {}),
            "weight": ColumnFacts(filled=100, distinct=40), "patient_no": ColumnFacts(filled=100, distinct=40)})})
        review = {k: None for k in ("rule", "min_cell_count", "links", "provider", "destination", "destination_id", "on_premises")}
        links = PeopleLinks(tables={"visits": PersonLink(link="person", column="no")})
        review |= {"links": links.model_dump()["tables"], "columns": {"visits": facts.tables["visits"].columns}}
        review["warnings"] = [w.model_dump() | {"serious": w.serious} for w in link_warnings(links, facts)]
        assert [w["kind"] for w in review["warnings"]] == [kind]
        return people_review.digest_payload(review)["warnings"]

    assert warned(before) != warned(after)
    if isinstance(before, dict):  # the shares move with every extract
        assert warned(before) == warned({"weight": 0.9})
    assert "Zawadi" not in str(warned(before))


@pytest.mark.postgres
def test_a_new_extract_whose_key_repeats_asks_again(project):
    p = Pipeline(project, log=lambda m: None)
    try:
        with pytest.raises(PipelineStopped):
            p.stage_and_profile()
        confirm(p)
        p.stage_and_profile()
        path = project.source.path / "visits.csv"
        lines = path.read_text().splitlines()
        head = lines[0].split(",")
        study, card = head.index("study"), head.index("card")
        rows = [x.split(",") for x in lines[1:]]
        for r in rows:  # the study number is now a number of the visit
            r[study], r[card] = f"{r[study]}{rows.index(r) % 7}", r[study]
        path.write_text("\n".join([lines[0], *(",".join(r) for r in rows)]) + "\n")
        with pytest.raises(PipelineStopped) as stopped:
            p.stage_and_profile(restage=True)
        assert stopped.value.stage == "people"
        assert "warning" in str(stopped.value).lower()
    finally:
        p.close()


@pytest.mark.postgres
@pytest.mark.parametrize("text", ["tables: [", "tables: {visits: {link: person}}", "tables: {visits: {link: person, column: nope}}",
                                  "tables: {gone: {link: not_people}}"])
def test_a_damaged_links_file_stops(project, text):
    p = Pipeline(project, log=lambda m: None)
    try:
        with pytest.raises(PipelineStopped):
            p.stage_and_profile()
        confirm(p)
        (p.ws.root / "people.yaml").write_text(text)
        with pytest.raises((PipelineStopped, ValueError)):
            p.stage_and_profile()
        assert not p.ws.profile_json.exists()
        with pytest.raises(ValueError):
            confirm(p, accept_warnings=True)
    finally:
        p.close()


def _payload(cfg, tmp_path):
    ws = Workspace(tmp_path / "w")
    save_links(ws, people_review.PeopleLinks())
    save_facts(ws, PeopleFacts())
    return people_review.refresh(cfg, ws), ws


@pytest.mark.parametrize("change, reason", [
    ({"base_url": "http://other:8080/v1"}, "address"),
    ({"base_url": "http://a:8080/tenant2/v1"}, "address"),
    ({"on_premises": True}, "on_premises"),
    ({"provider": "none"}, "model"),
])
def test_a_changed_destination_lapses_the_confirmation_and_says_why(tmp_path, change, reason):
    from omop_agent.db import Schemas

    schemas = Schemas("a", "a", "b", "c", "d")
    llm = {"provider": "openai_compatible", "base_url": "http://a:8080/v1", "model": "m"}
    cfg = make_config(tmp_path, tmp_path, schemas, **llm)
    _, ws = _payload(cfg, tmp_path)
    record_approval(ws, "people", "Asha")
    assert gate_state(ws, "people").current
    people_review.refresh(make_config(tmp_path, tmp_path, schemas, **{**llm, **change}), ws)
    state = gate_state(ws, "people")
    assert not state.current and state.label == "changed since approval"
    assert reason in " ".join(state.reasons)


def test_an_unknown_gate_is_refused(tmp_path):
    ws = Workspace(tmp_path)
    for call in (lambda: approvals.artifact_digest(ws, "nope"), lambda: record_approval(ws, "nope", "x")):
        with pytest.raises(ValueError, match="unknown review gate"):
            call()


def test_every_gate_says_what_is_missing(tmp_path):
    ws = Workspace(tmp_path)
    for stage in approvals.GATES:
        with pytest.raises(FileNotFoundError, match="nothing to approve yet"):
            record_approval(ws, stage, "x")


def _write_config(cfg, path):
    import yaml

    path.write_text(yaml.safe_dump(json.loads(cfg.model_dump_json(exclude={"config_path"}))))
    return path


@pytest.mark.postgres
@pytest.mark.parametrize("args", [["run", "--yes"], ["run", "--recorded-approvals"], ["profile"], ["annotate"], ["map"]])
@pytest.mark.parametrize("on_premises", [True, False])
def test_every_command_stops_without_the_confirmation(project, tmp_path, args, on_premises):
    from omop_agent.cli import app

    llm = {"provider": "openai_compatible", "base_url": "http://127.0.0.1:9/v1", "model": "m", "on_premises": on_premises}
    cfg = make_config(tmp_path, project.source.path, __import__("omop_agent.db", fromlist=["Schemas"]).Schemas.from_config(
        project.target), **llm)
    path = _write_config(cfg, tmp_path / "omop_agent.yaml")
    result = CliRunner().invoke(app, [*args, "--config", str(path)])
    assert result.exit_code != 0
    assert not (cfg.workdir / "profile.json").exists() and not (cfg.workdir / "llm_calls").exists()
    if args[0] in ("run", "profile"):
        assert result.exit_code == 2 and "approve people" in " ".join(result.output.split())


@pytest.mark.postgres
def test_the_command_line_shows_the_warnings_and_takes_the_confirmation(project, tmp_path):
    from omop_agent.cli import app

    path = _write_config(project, tmp_path / "omop_agent.yaml")
    run = lambda *a: CliRunner().invoke(app, [*a, "--config", str(path)])  # noqa: E731
    assert run("profile").exit_code == 2
    ws = Workspace(project.workdir)
    links = load_links(ws)
    links.tables["stays"] = links.tables["stays"].model_copy(
        update={"link": "person", "column": "card", "table": None, "parent_column": None})
    save_links(ws, links)
    refused = run("approve", "people", "--by", "Asha")
    assert refused.exit_code == 1 and "--accept-warnings" in refused.output and "several times" in " ".join(refused.output.split())
    assert run("approve", "people", "--by", "Asha", "--accept-warnings").exit_code == 0
    assert "approved" in run("status").output
    assert run("profile").exit_code == 0


def test_a_people_file_that_is_not_valid_is_named_with_the_place_but_not_the_value(tmp_path):
    ws = Workspace(tmp_path / "w")
    (ws.root / "people.yaml").write_text("tables:\n  notes:\n    link: Takayasu\n")
    with pytest.raises(UnreadableFile, match="people.yaml cannot be read: tables.notes.link: ") as e:
        load_links(ws)
    assert "Takayasu" not in str(e.value)
