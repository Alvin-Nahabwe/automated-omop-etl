"""What the privacy rule does when a file is missing, damaged or older than it: it withholds or stops, and says why."""

from __future__ import annotations

import json
from datetime import date

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError
from typer.testing import CliRunner

from conftest import make_config
from omop_agent import approvals, old_prompts, people_review, privacy_review
from omop_agent.approvals import gate_state, record_approval, recorded_approver
from omop_agent.cli import app
from omop_agent.config import PrivacyConfig
from omop_agent.db import execute, qi
from omop_agent.fsutil import UnreadableFile
from omop_agent.literals import mask_spec
from omop_agent.models import ETLSpec, MappingDecision, SourceAnnotations
from omop_agent.outside import masks_for
from omop_agent.people import (
    PeopleFacts,
    PeopleLinks,
    PersonLink,
    TableFacts,
    link_errors,
    link_warnings,
    load_facts,
    load_links,
    save_links,
)
from omop_agent.pipeline import Pipeline, PipelineStopped
from omop_agent.quality.counting import HISTORY_JSON, History
from omop_agent.vocab.review import import_review
from omop_agent.web.app import create_app
from omop_agent.web.users import UserStore
from omop_agent.workspace import Workspace
from people_cases import THE_PERSON, write_source
from test_s1_codes_gate import SPEC
from test_web import PASSWORDS, login

pytestmark = [pytest.mark.people_gate, pytest.mark.postgres]
RARE = THE_PERSON["problem"]
CONCEPT = "Pulmonary tuberculosis"


class Recorder:
    """A model server that keeps what it is sent and then fails."""

    provider, model = "openai_compatible", "m"

    def __init__(self, ws: Workspace) -> None:
        self.sent: list[str] = []
        self.workspace = ws

    def answer_identity(self) -> None:
        return None

    def structured(self, **kw):
        self.sent.append(kw["system"] + kw["prompt"])
        raise RuntimeError("stop after the first request")


@pytest.fixture
def cfg(pg, tmp_path):
    return make_config(tmp_path, write_source(tmp_path / "data"), pg[1])


@pytest.fixture
def remote(pg, tmp_path):
    return make_config(tmp_path, write_source(tmp_path / "data"), pg[1], provider="openai_compatible",
                       base_url="https://models.example/v1", model="m")


@pytest.fixture
def pipeline():
    """Opens pipelines that stopped for the confirmation of the links, and closes them."""
    opened = []

    def start(cfg, confirmed: bool = True, log=lambda m: None) -> Pipeline:
        p = Pipeline(cfg, log=log)
        opened.append(p)
        with pytest.raises(PipelineStopped):
            p.stage_and_profile()
        if confirmed:
            confirm(p)
            p.stage_and_profile()
        return p

    yield start
    for p in opened:
        p.close()


def confirm(p: Pipeline, **kw) -> None:
    people_review.refresh(p.cfg, p.ws)
    record_approval(p.ws, "people", "Asha", **kw)


def link(p: Pipeline, table: str, **kw) -> None:
    links = load_links(p.ws)
    links.tables[table] = PersonLink(**kw)
    save_links(p.ws, links)


def small_cdm(p: Pipeline, people: int = 7) -> None:
    cdm = qi(p.schemas.cdm)
    for i in range(1, people + 1):
        execute(p.conn, f"INSERT INTO {cdm}.person (person_id, gender_concept_id, year_of_birth, race_concept_id, "
                        f"ethnicity_concept_id) VALUES ({i}, 0, 1980, 0, 0)")
        execute(p.conn, f"INSERT INTO {cdm}.condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, "
                        f"condition_start_date, condition_type_concept_id) VALUES ({i}, {i}, 2000001007, %s, 32817)",
                (date(2023, 1, 1),))
    p.conn.commit()


def shareable(p: Pipeline) -> str:
    p.report()
    return (p.ws.root / "report.shareable.md").read_text()


# ---- what reaches the model --------------------------------------------------------------


def test_notes_from_an_older_profile_are_not_sent_with_the_design(remote, pipeline):
    said: list[str] = []
    p = pipeline(remote, log=said.append)
    p.load_vocabulary()
    p.ws.save_json(p.ws.annotations_json, SourceAnnotations(tables=[], columns=[], notes=[f"One patient has {RARE}."]))
    p.approver = recorded_approver(p.ws)
    with pytest.raises(PipelineStopped):
        p._privacy_gate()
    record_approval(p.ws, "privacy", "Asha")
    p.llm = Recorder(p.ws)
    with pytest.raises(RuntimeError, match="stop after"):
        p.design()
    assert p.llm.sent and not [x for x in p.llm.sent if RARE in x]
    assert "omop-agent annotate" in "\n".join(said)


def test_links_changed_during_a_run_stop_it(cfg, pipeline):
    p = pipeline(cfg)
    p._privacy_gate()
    link(p, "visits", link="person", column="visit_id")
    with pytest.raises(PipelineStopped) as stopped:
        p._privacy_gate()
    assert stopped.value.stage == "people"


@pytest.mark.parametrize("k", [0, -1])
def test_the_limit_cannot_be_turned_off_with_a_number_below_one(k):
    with pytest.raises(ValidationError):
        PrivacyConfig(min_cell_count=k)


def test_a_limit_of_one_person_must_be_accepted(cfg, pipeline):
    cfg.privacy.min_cell_count = 1
    p = pipeline(cfg, confirmed=False)
    with pytest.raises(approvals.WarningsNotAccepted, match="min_cell_count"):
        confirm(p)
    confirm(p, accept_warnings=True)


# ---- the links ---------------------------------------------------------------------------


@pytest.mark.parametrize("table", ["people", "cards", "visits", "diagnoses", "stays"])
def test_a_table_that_leads_to_people_is_not_set_aside_without_a_warning(cfg, pipeline, table):
    p = pipeline(cfg, confirmed=False)
    facts, links = load_facts(p.ws), load_links(p.ws)
    assert links.tables["clinics"].link in ("undecided", "not_people")
    links.tables["clinics"] = PersonLink(link="not_people")
    assert not link_warnings(links, facts)
    links.tables[table] = PersonLink(link="not_people")
    assert (table, "leads_to_people", True) in [(w.table, w.kind, w.serious) for w in link_warnings(links, facts)]


def test_a_second_column_that_leads_to_people_asks_again(cfg, pipeline):
    """The first one still speaks louder for being the person: the confirmation covered it alone."""
    path = cfg.source.path / "clinics.csv"
    path.write_text("client_no,place\n" + "".join(f"C{i % 20:03d},Kisumu\n" for i in range(60)))
    p = pipeline(cfg, confirmed=False)
    link(p, "clinics", link="not_people")
    confirm(p, accept_warnings=True)
    p.stage_and_profile()
    path.write_text("client_no,place,patient_id,problem\n" + "".join(
        f"C{i % 20:03d},Kisumu,{'P900' if i < 12 else f'P{i}'},{RARE if i < 12 else 'Malaria'}\n" for i in range(60)))
    with pytest.raises(PipelineStopped):
        p.stage_and_profile(restage=True)
    [w] = [w for w in link_warnings(load_links(p.ws), load_facts(p.ws)) if w.kind == "leads_to_people"]
    assert w.about == "client_no, patient_id" and "client_no, patient_id" in w.text


def test_a_new_column_in_a_table_that_is_not_about_people_asks_again(cfg, pipeline):
    """Nothing in its name or values has to say that it is about them."""
    p = pipeline(cfg, confirmed=False)
    link(p, "clinics", link="not_people")
    confirm(p)
    p.stage_and_profile()
    path = cfg.source.path / "clinics.csv"
    head, *rows = path.read_text().splitlines()
    path.write_text("\n".join([f"{head},nombre", *[f"{r},{RARE}" for r in rows]]) + "\n")
    with pytest.raises(PipelineStopped, match="columns changed of clinics"):
        p.stage_and_profile(restage=True)


def folio_tables(cfg, notes, visits: int = 1) -> None:
    """A register whose person column only its owner knows, and notes that name the same people."""
    (cfg.source.path / "register.csv").write_text("folio,sex\n" + "".join(f"F{i:03d},M\n" for i in range(60)) * visits)
    (cfg.source.path / "notes.csv").write_text("folio,problem\n" + "".join(
        f"{notes(0 if i < 12 else i)},{RARE if i < 12 else 'Malaria'}\n" for i in range(60)))


@pytest.mark.parametrize("visits", [1, 2])
def test_a_table_that_refers_to_a_table_only_the_owner_linked_leads_to_people(cfg, pipeline, visits):
    folio_tables(cfg, lambda i: f"F{i:03d}", visits)
    p = pipeline(cfg, confirmed=False)
    assert load_links(p.ws).tables["register"].link == "undecided"
    link(p, "register", link="person", column="folio")
    link(p, "notes", link="not_people")
    assert ("notes", "leads_to_people", "folio") in [
        (w.table, w.kind, w.about) for w in link_warnings(load_links(p.ws), load_facts(p.ws))]
    with pytest.raises(approvals.WarningsNotAccepted):
        confirm(p)


@pytest.mark.parametrize("visits", [1, 2])
def test_a_column_that_comes_to_hold_the_numbers_of_linked_people_asks_again(cfg, pipeline, visits):
    folio_tables(cfg, lambda i: f"Z{i + 500}", visits)
    p = pipeline(cfg, confirmed=False)
    link(p, "register", link="person", column="folio")
    link(p, "notes", link="not_people")
    confirm(p)
    p.stage_and_profile()
    folio_tables(cfg, lambda i: f"F{i:03d}", visits)
    with pytest.raises(PipelineStopped, match="new warning about: notes"):
        p.stage_and_profile(restage=True)


@pytest.mark.parametrize("profiled", [False, True])
def test_a_copy_that_was_interrupted_does_not_pass_under_the_old_confirmation(cfg, pipeline, monkeypatch, profiled):
    p = pipeline(cfg, confirmed=False)
    link(p, "clinics", link="not_people")
    confirm(p)
    if profiled:
        p.stage_and_profile()
    path = cfg.source.path / "clinics.csv"
    head, *rows = path.read_text().splitlines()
    path.write_text("\n".join([f"{head},patient_id", *[f"{r},P{i}" for i, r in enumerate(rows)]]) + "\n")

    def stop(*_):
        raise KeyboardInterrupt

    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        m.setattr("omop_agent.people.gather_facts", stop)
        p.stage_and_profile(restage=True)
    p.conn.rollback()
    assert not gate_state(p.ws, "people").current
    with pytest.raises(UnreadableFile, match="profile --restage"):
        p.stage_and_profile(restage=False)
    with pytest.raises(PipelineStopped, match="columns changed of clinics"):
        p.stage_and_profile()


def test_a_column_named_as_the_person_leads_to_people_where_its_values_were_not_compared():
    facts = PeopleFacts(tables={"register": TableFacts(rows=9, columns=["alias"]), "notes": TableFacts(rows=9, columns=["Alias"])})
    links = PeopleLinks(tables={"register": PersonLink(link="person", column="alias"), "notes": PersonLink(link="not_people")})
    assert ("notes", "leads_to_people", "Alias") in [(w.table, w.kind, w.about) for w in link_warnings(links, facts)]


def test_a_new_column_beside_a_doubtful_person_column_asks_again(cfg, pipeline):
    """The warning about the number of a form was accepted for the columns the table had."""
    path = cfg.source.path / "forms.csv"
    path.write_text("form_no,problem\n" + "".join(f"R{i:03d},Malaria\n" for i in range(60)))
    p = pipeline(cfg, confirmed=False)
    link(p, "forms", link="person", column="form_no")
    confirm(p, accept_warnings=True)
    p.stage_and_profile()
    path.write_text("form_no,problem,nombre\n" + "".join(f"R{i:03d},Malaria,N{i}x\n" for i in range(60)))
    with pytest.raises(PipelineStopped, match="columns changed of forms"):
        p.stage_and_profile(restage=True)


def test_a_confirmation_by_an_earlier_version_says_why_it_lapsed(cfg, pipeline):
    p = pipeline(cfg)
    copy, record = p.ws.root / "approvals" / "people.json", p.ws.root / "approvals.json"
    copy.write_text(json.dumps({k: v for k, v in json.loads(copy.read_text()).items() if k != "columns"}))
    record.write_text(record.read_text().replace(json.loads(record.read_text())["people"]["digest"], "0"))
    assert gate_state(p.ws, "people").reasons == ["this version also covers the columns of tables whose people cannot be told"]


def test_what_is_said_about_damaged_annotations_repairs_them(remote, pipeline, tmp_path):
    p = pipeline(remote)
    p.close()
    p.ws.annotations_json.write_text("{")
    path = tmp_path / "omop_agent.yaml"
    path.write_text(yaml.safe_dump(json.loads(remote.model_dump_json(exclude_none=True))))
    approve = ["approve", "privacy", "--by", "Asha", "--config", str(path)]
    said = " ".join(CliRunner().invoke(app, approve).output.split())
    assert "annotations.json cannot be read" in said and "Delete it and run `omop-agent annotate`" in said
    p.ws.annotations_json.unlink()
    assert CliRunner().invoke(app, approve).exit_code == 0


def test_a_reference_table_that_gains_patient_columns_asks_again(cfg, pipeline):
    p = pipeline(cfg, confirmed=False)
    link(p, "clinics", link="not_people")
    confirm(p)
    p.stage_and_profile()
    rows = [f"C{i},Place {i},ST{i:04d},{RARE if i == 7 else 'Malaria'}" for i in range(1, 60)]
    (cfg.source.path / "clinics.csv").write_text("\n".join(["code,place,study,problem", *rows]) + "\n")
    with pytest.raises(PipelineStopped) as stopped:
        p.stage_and_profile(restage=True)
    assert stopped.value.stage == "people" and "clinics" in str(stopped.value)


@pytest.mark.parametrize("text", ["", "tables: {}", "tables: {visits: {link: person, column: study}}"])
def test_a_table_the_links_do_not_mention_is_an_error(cfg, pipeline, text):
    p = pipeline(cfg, confirmed=False)
    (p.ws.root / "people.yaml").write_text(text)
    assert any(e.startswith("people: ") for e in link_errors(load_links(p.ws), load_facts(p.ws)))
    with pytest.raises(ValueError, match="do not mention"):
        confirm(p, accept_warnings=True)


def test_a_confirmed_column_that_is_gone_stops_at_the_gate(cfg, pipeline):
    p = pipeline(cfg)
    path = cfg.source.path / "people.csv"
    path.write_text(path.read_text().replace("study,", "study_number,", 1))
    with pytest.raises(PipelineStopped, match="there is no such column"):
        p.stage_and_profile(restage=True)


def test_the_stop_says_how_to_read_a_corrected_source(cfg, pipeline):
    p = Pipeline(cfg, log=lambda m: None)
    try:
        with pytest.raises(PipelineStopped, match="profile --restage"):
            p.stage_and_profile()
        assert "profile --restage" in (p.ws.root / "people_review.md").read_text()
    finally:
        p.close()


@pytest.mark.parametrize("name,command", [("people_facts.json", "profile --restage"), ("people.yaml", None),
                                          ("staging_manifest.json", "profile --restage"),
                                          ("approvals.json", None), ("profile.json", "omop-agent profile")])
def test_a_damaged_file_is_named(cfg, pipeline, name, command):
    p = pipeline(cfg)
    (p.ws.root / name).write_text("{")
    with pytest.raises((ValueError, RuntimeError, PipelineStopped)) as e:
        p.stage_and_profile(restage=False) if name == "staging_manifest.json" else p._privacy_gate()
    said = str(e.value)
    assert name in said and (command is None or command in said)
    assert [n for n in ("people.yaml", "people_facts.json", "approvals.json") if f"{n} cannot be read" in said] in ([], [name])


# ---- readers outside the circle ------------------------------------------------------------


@pytest.mark.parametrize("design", ["person_key: [\n", None])
def test_without_a_readable_design_the_shareable_report_counts_nobody(cfg, pipeline, design):
    p = pipeline(cfg)
    p.load_vocabulary()
    small_cdm(p)
    if design is None:
        p.ws.spec_yaml.unlink(missing_ok=True)
    else:
        p.ws.spec_yaml.write_text(design)
    assert CONCEPT not in shareable(p)


def test_the_shareable_report_needs_confirmed_links(cfg, pipeline):
    p = pipeline(cfg)
    p.load_vocabulary()
    p.ws.save_yaml(p.ws.spec_yaml, ETLSpec.model_validate(SPEC))
    small_cdm(p)
    assert CONCEPT in shareable(p)
    link(p, "visits", link="person", column="card")
    text = shareable(p)
    assert CONCEPT not in text and "not confirmed" in text


def test_a_column_withheld_after_profiling_is_masked_outside(cfg, pipeline):
    p = pipeline(cfg)
    spec = ETLSpec.model_validate(SPEC)
    spec.mapping_for("condition_occurrence").where = "d.problem = 'Malaria'"

    def shown() -> str:
        return mask_spec(spec, masks_for(p.ws, cfg.privacy)).mapping_for("condition_occurrence").where

    assert "Malaria" in shown()
    cfg.privacy.pii_columns = ["diagnoses.problem"]
    assert "Malaria" not in shown()
    cfg.privacy.pii_columns = []
    p.ws.save_json(p.ws.annotations_json, SourceAnnotations.model_validate({"tables": [], "notes": [], "columns": [
        {"table": "diagnoses", "column": "problem", "semantic_type": "pii", "description": "x", "origin": "llm"}]}))
    assert "Malaria" not in shown()
    p.ws.annotations_json.write_text("{")
    assert "Malaria" not in shown()


def test_the_report_does_not_claim_a_codes_review_that_nothing_recorded(remote, pipeline):
    p = pipeline(remote)
    p.load_vocabulary()
    p.report()
    text = (p.ws.root / "report.md").read_text()
    assert "every code sent for mapping was in the privacy review" not in text and "no codes have been sent" in text


@pytest.mark.parametrize("name,text", [("codes_review.json", "{"), ("codes_review.json", "{}"), ("approvals.json", "{"),
                                       ("approvals.json", "[]"), ("people_facts.json", "{"), ("people.yaml", "tables: [")])
def test_a_damaged_review_file_approves_nothing_and_breaks_no_page(pg, tmp_path, pipeline, name, text):
    folder = tmp_path / "projects" / "demo"
    folder.mkdir(parents=True)
    cfg = make_config(folder, write_source(folder / "data"), pg[1])
    (folder / "omop_agent.yaml").write_text(yaml.safe_dump(json.loads(cfg.model_dump_json(exclude_none=True))))
    p = pipeline(cfg)
    UserStore(tmp_path / "data").add("rita", PASSWORDS["rita"], "reviewer")
    client = TestClient(create_app(tmp_path / "projects", tmp_path / "data", secret_key="Zq7" + "abcdefghij" * 4),
                        raise_server_exceptions=False)
    login(client, "rita")
    (p.ws.root / name).write_text(text)
    for path in ("/", "/p/demo", "/p/demo/people", "/p/demo/privacy", "/p/demo/codes", "/p/demo/mappings"):
        assert client.get(path).status_code == 200, path
    gate = "codes" if name.startswith("codes") else "people"
    if name != "people.yaml" and name != "people_facts.json":
        state = gate_state(p.ws, gate)
        assert not state.current and name in "; ".join(state.reasons)
    if name.startswith("codes"):
        assert "The list of codes could not be read" in client.get("/p/demo/codes").text
    if name.startswith("people"):
        page = client.get("/p/demo/people").text
        assert name in page and ("people.yaml cannot" in page) is (name == "people.yaml")


@pytest.mark.parametrize("old", [{"rule": None}, {"rule": "rows"}, {"links": "0"}])
def test_an_older_profile_is_used_by_nothing(cfg, pipeline, old):
    p = pipeline(cfg)
    kept = json.loads(p.ws.profile_json.read_text())
    p.ws.profile_json.write_text(json.dumps({**kept, **old}))
    with pytest.raises(RuntimeError, match="omop-agent profile"):
        p._privacy_gate()


@pytest.mark.parametrize("change,said", [
    (lambda p: p.unlink(), "Profile the source first"),
    (lambda p: p.write_text(json.dumps({**json.loads(p.read_text()), "rule": None})), "Profile the source again"),
    (lambda p: p.write_text("{"), "profile.json cannot be read"),
], ids=["none", "older", "damaged"])
def test_a_command_that_needs_the_profile_says_so_in_a_sentence(cfg, pipeline, tmp_path, change, said):
    p = pipeline(cfg)
    change(p.ws.profile_json)
    path = tmp_path / "omop_agent.yaml"
    path.write_text(yaml.safe_dump(json.loads(cfg.model_dump_json(exclude_none=True))))
    r = CliRunner().invoke(app, ["annotate", "--config", str(path)])
    assert r.exit_code == 1 and isinstance(r.exception, SystemExit)
    assert said in " ".join(r.output.split()) and "Traceback" not in r.output


@pytest.mark.parametrize("command,name", [(["annotate"], "people.yaml"), (["annotate"], "people_facts.json"),
                                          (["approve", "privacy", "--by", "Asha"], "profile.json"),
                                          (["status"], "annotations.json"), (["status"], "state.json"),
                                          (["annotate"], "state.json"), (["show-spec"], "etl_spec.yaml")])
def test_a_damaged_file_is_named_in_a_sentence(remote, pipeline, tmp_path, command, name):
    p = pipeline(remote)
    p.close()
    (p.ws.root / name).write_text("{")
    path = tmp_path / "omop_agent.yaml"
    path.write_text(yaml.safe_dump(json.loads(remote.model_dump_json(exclude_none=True))))
    r = CliRunner().invoke(app, [*command, "--config", str(path)])
    assert r.exit_code == 1 and isinstance(r.exception, SystemExit), r.exception
    assert name in " ".join(r.output.split()) and "Traceback" not in r.output


def test_a_log_with_bytes_that_are_not_text_still_gives_a_report(cfg, pipeline):
    p = pipeline(cfg)
    with p.ws.audit_log.open("ab") as fh:
        fh.write(b"\xff\xfe\n")
    p.report()
    assert "audit.jsonl: 1 unreadable line(s) skipped" in (p.ws.root / "report.md").read_text()


def test_a_build_names_a_design_that_is_not_text(cfg, pipeline):
    p = pipeline(cfg)
    p.ws.spec_yaml.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(UnreadableFile, match="etl_spec.yaml cannot be read"):
        p.build_check_repair()


def test_a_mapping_file_saved_in_another_encoding_is_named(tmp_path):
    """As a spreadsheet saves it with its own CSV format."""
    ws = Workspace(tmp_path / "work")
    ws.save_json(ws.decisions_json, [MappingDecision(source_vocabulary_id="SRC_DX", source_code="a", source_name="a",
                                                         frequency=1)])
    ws.mappings_dir.mkdir(exist_ok=True)
    (ws.mappings_dir / "SRC_DX.csv").write_bytes("source_code\nfièvre\n".encode("cp1252"))
    with pytest.raises(UnreadableFile, match="SRC_DX.csv cannot be read: it is not saved as UTF-8"):
        import_review(ws)


def test_a_refused_approval_keeps_the_copy_of_the_one_before(cfg, pipeline):
    p = pipeline(cfg)
    copy, record = p.ws.root / "approvals" / "people.json", p.ws.root / "approvals.json"
    before, kept = copy.read_text(), record.read_text()
    link(p, "clinics", link="not_people")
    people_review.refresh(p.cfg, p.ws)
    record.write_text("{")
    with pytest.raises(ValueError, match="approvals.json"):
        record_approval(p.ws, "people", "Asha", accept_warnings=True)
    assert copy.read_text() == before
    record.write_text(kept)
    assert "clinics" in " ".join(gate_state(p.ws, "people").reasons)


def test_the_report_does_not_say_that_no_code_needed_a_review_when_a_later_run_asked_for_one(remote, pipeline):
    p = pipeline(remote)
    p.ws.audit("codes_review_not_needed")
    p.report()
    note = "every code sent for mapping was in the privacy review"
    assert note in (p.ws.root / "report.md").read_text()
    p.ws.audit("review_gate", stage="codes", outcome="recorded")
    p.report()
    assert note not in (p.ws.root / "report.md").read_text()


def test_a_new_extract_starts_the_record_of_counts_again(cfg, pipeline):
    p = pipeline(cfg)
    path = p.ws.root / HISTORY_JSON
    path.write_text("{}")
    p.stage_and_profile(restage=False)
    assert path.exists()
    p.stage_and_profile(restage=True)
    assert not path.exists()


def test_a_source_column_with_the_tools_own_name_is_an_error(cfg, pipeline):
    path = cfg.source.path / "visits.csv"
    lines = path.read_text().splitlines()
    path.write_text("\n".join([lines[0] + ",omop_person", *(x + ",1" for x in lines[1:])]) + "\n")
    p = pipeline(cfg, confirmed=False)
    [error] = link_errors(load_links(p.ws), load_facts(p.ws))
    assert "visits.omop_person" in error and "rename" in error


@pytest.mark.parametrize("name,page", [("state.json", "/p/demo"), ("mappings/decisions.json", "/p/demo"),
                                       ("mappings/decisions.json", "/p/demo/mappings")])
def test_one_damaged_project_does_not_hide_the_others(pg, tmp_path, name, page):
    for folder in ("demo", "other"):
        (tmp_path / "projects" / folder).mkdir(parents=True)
        cfg = make_config(tmp_path / "projects" / folder, write_source(tmp_path / folder), pg[1])
        (tmp_path / "projects" / folder / "omop_agent.yaml").write_text(
            yaml.safe_dump(json.loads(cfg.model_dump_json(exclude_none=True))))
        if folder == "demo":
            path = Workspace(cfg.workdir).root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{ Zorkel")
    UserStore(tmp_path / "data").add("vera", PASSWORDS["vera"], "viewer")
    client = TestClient(create_app(tmp_path / "projects", tmp_path / "data", secret_key="Zq7" + "abcdefghij" * 4),
                        raise_server_exceptions=False)
    login(client, "vera")
    home, other, damaged = (client.get(x) for x in ("/", "/p/other", page))
    assert home.status_code == other.status_code == 200 and "/p/other" in home.text and "/p/demo" in home.text
    assert "cannot be read" in home.text
    assert damaged.status_code == 409 and f"{name.split('/')[-1]} cannot be read" in damaged.text and "Zorkel" not in damaged.text


def test_a_design_or_a_run_record_that_cannot_be_read_breaks_no_page(pg, tmp_path, caplog):
    folder = tmp_path / "projects" / "demo"
    folder.mkdir(parents=True)
    cfg = make_config(folder, write_source(tmp_path / "source"), pg[1])
    (folder / "omop_agent.yaml").write_text(yaml.safe_dump(json.loads(cfg.model_dump_json(exclude_none=True))))
    ws = Workspace(cfg.workdir)
    ws.spec_yaml.write_bytes(b"\xff\xfe\x00")
    ws.jobs_dir.mkdir()
    (ws.jobs_dir / "20261229T155033-aa068b.json").write_text("{ Zorkel")
    UserStore(tmp_path / "data").add("rita", PASSWORDS["rita"], "reviewer")
    client = TestClient(create_app(tmp_path / "projects", tmp_path / "data", secret_key="Zq7" + "abcdefghij" * 4),
                        raise_server_exceptions=False)
    login(client, "rita")
    for page in ("/", "/p/demo", "/p/demo/spec"):
        r = client.get(page)
        assert r.status_code == 200 and "cannot be read" in r.text, page
        assert "There is no design yet" not in r.text
    ws.spec_yaml.write_text("tables: []")
    (ws.root / "approvals.json").write_text("{")
    page = client.get("/p/demo/spec").text
    assert "approvals.json cannot be read" in page and "etl_spec.yaml cannot be read" not in page
    assert "approvals.json cannot be read" in client.get("/p/demo/mappings").text
    (ws.root / "approvals.json").unlink()
    assert client.get("/p/demo/people").status_code == client.get("/p/demo/mappings").status_code == 200
    assert "20261229T155033-aa068b.json cannot be read" in caplog.text


def test_a_privacy_review_that_cannot_be_rebuilt_cannot_be_approved(remote, pipeline):
    p = pipeline(remote)
    privacy_review.refresh(remote, p.ws)
    p.ws.profile_json.write_text("{")
    with pytest.raises(ValueError, match="profile.json"):
        privacy_review.refresh(remote, p.ws)
    with pytest.raises(FileNotFoundError):
        record_approval(p.ws, "privacy", "Asha")


# ---- records -------------------------------------------------------------------------------


def test_old_prompts_names_the_folders_it_did_not_look_into(cfg, tmp_path):
    from omop_agent.cli import app

    ws, disk = Workspace(cfg.workdir), tmp_path / "disk2"
    disk.mkdir()
    (disk / "0001_design_plan.json").write_text(json.dumps({"prompt": RARE}))
    (ws.root / "llm_calls").symlink_to(disk)
    (ws.root / "profile.json").symlink_to(disk / "0001_design_plan.json")
    config = tmp_path / "omop_agent.yaml"
    config.write_text(yaml.safe_dump(json.loads(cfg.model_dump_json(exclude_none=True))))
    said = " ".join(CliRunner().invoke(app, ["old-prompts", "-c", str(config)]).output.split())
    assert "llm_calls" in said and "profile.json" in said and "symbolic link" in said
    assert "No files in" not in said and (disk / "0001_design_plan.json").exists()
    assert not old_prompts.find(ws)


def test_starting_the_record_of_counts_again_is_logged(cfg):
    ws = Workspace(cfg.workdir)
    first = History(ws, "links A")
    first.answers("src.visits")
    first.add("src.visits", (), [], [])
    assert not History(ws, "links B").answers("src.visits")
    assert "count_record_restarted" in ws.audit_log.read_text()
