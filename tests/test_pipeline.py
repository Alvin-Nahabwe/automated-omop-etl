"""End-to-end: the offline demo (recorded LLM answers) on PostgreSQL."""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path

import pytest

from omop_agent.quality import dqd_r
from typer.testing import CliRunner

from omop_agent.cli import app
from omop_agent.config import load_config
from omop_agent.db import Schemas, connect, execute, qi, scalar
from omop_agent.demo import create_demo_project
from omop_agent.models import ETLSpec, MappingDecision, RepairAction
from omop_agent.pipeline import Pipeline, PipelineStopped, SpecInvalid

DB_URL = os.environ.get("OMOP_AGENT_TEST_DB_URL")


def _drop(prefix: str) -> None:
    conn = connect(DB_URL, autocommit=True)  # type: ignore[arg-type]
    for s in ("cdm", "vocab", "src", "etl", "results"):
        execute(conn, f"DROP SCHEMA IF EXISTS {qi(f'{prefix}_{s}')} CASCADE")
    conn.close()


def _flags(ws) -> dict:
    """The steps pending_run.json asks for (without the digest recorded beside a pending redesign)."""
    return {k: v for k, v in json.loads(ws.pending_json.read_text()).items() if k != "redesign_over_spec"}


@pytest.fixture
def demo_project(tmp_path):
    import uuid

    prefix = f"t{uuid.uuid4().hex[:8]}demo"
    cfg_path = create_demo_project(tmp_path / "demo", DB_URL, provider="replay", schema_prefix=prefix)  # type: ignore[arg-type]
    yield cfg_path
    _drop(prefix)


@pytest.mark.postgres
def test_demo_end_to_end(demo_project):
    cfg = load_config(demo_project)
    logs: list[str] = []
    report = Pipeline(cfg, log=logs.append).run_all()
    ws_root = cfg.workdir

    assert report.passed, report.blocking_failures
    # the repair loop fixed both deliberate design bugs
    repairs = [RepairAction.model_validate(r) for r in json.loads((ws_root / "repairs.json").read_text())]
    fields = {(r.target_table, r.target_field) for r in repairs}
    assert ("visit_occurrence", "visit_end_date") in fields
    # the missing visit end dates no longer fail the load: the build gives them the start date and
    # reports it, and that report is what the agent repairs
    visit_end = next(r for r in repairs if r.target_field == "visit_end_date")
    assert visit_end.iteration == 1 and visit_end.trigger == "etlDefaultedValue.visit_occurrence.visit_end_date"
    assert ("condition_occurrence", "condition_concept_id") in fields
    spec = ETLSpec.model_validate(__import__("yaml").safe_load((ws_root / "etl_spec.yaml").read_text()))
    assert "COALESCE" in next(f.expression for f in spec.mapping_for("visit_occurrence").fields if f.target_field == "visit_end_date")

    schemas = Schemas.from_config(cfg.target)
    conn = connect(DB_URL)  # type: ignore[arg-type]
    try:
        assert scalar(conn, f"SELECT COUNT(*) FROM {schemas.cdm}.person") == 1500
        unmapped = scalar(conn, f"SELECT COUNT(*) FROM {schemas.cdm}.condition_occurrence WHERE condition_concept_id = 0")
        assert unmapped == 0
        # rare drug names were never sent to the LLM and stay unmapped for human review
        mapped_quinine = scalar(
            conn,
            f"SELECT COUNT(*) FROM {schemas.cdm}.drug_exposure WHERE drug_source_value LIKE 'Quinine%' AND drug_concept_id <> 0",
        )
        assert mapped_quinine == 0
    finally:
        conn.close()
    prompts = " ".join(p.read_text() for p in (ws_root / "llm_calls").glob("*.json"))
    # rare source values and identifiers never reach a prompt (vocabulary concept names such as
    # "quinine dihydrochloride ..." may appear as mapping candidates; that is not source data)
    for secret in ("Quinine inj 600mg", "Ceftriaxone 1g inj", "Achieng", "Odhiambo", "KH000001"):
        assert secret not in prompts
    assert (ws_root / "report.html").exists() and "PASSED" in (ws_root / "report.md").read_text()


@pytest.mark.postgres
def test_remap_keeps_review_edits(demo_project):
    cfg = load_config(demo_project)
    p = Pipeline(cfg, log=lambda m: None)
    p.stage_and_profile()
    p.load_vocabulary()
    p.design()
    p.map_vocabulary()
    csv_path = p.ws.mappings_dir / "SRC_DRUG.csv"
    with csv_path.open(newline="") as fh:
        reader = csv.DictReader(fh)
        rows, header = list(reader), reader.fieldnames
    for row in rows:  # the reviewer maps the rare quinine product by hand
        if row["source_code"] == "Quinine inj 600mg":
            row["target_concept_id"] = "2000003010"
    with csv_path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=header)
        w.writeheader()
        w.writerows(rows)
    # decisions of an older version (or of an earlier spec): no accepted domains of their own
    stale = json.loads(p.ws.decisions_json.read_text())
    for d in stale:
        d["accepted_domains"] = []
    p.ws.decisions_json.write_text(json.dumps(stale))
    decisions = p.map_vocabulary()  # re-run: keeps the manual decision, calls no LLM
    quinine = next(d for d in decisions if d.source_code == "Quinine inj 600mg")
    assert quinine.target_concept_id == 2000003010 and quinine.method == "manual"
    # the kept decisions take the domains the spec accepts now (drug_exposure is routed by domain)
    assert {tuple(d.accepted_domains) for d in decisions if d.source_vocabulary_id == "SRC_DRUG"} == {("Drug", "Device")}
    p.close()


@pytest.mark.postgres
def test_rerun_keeps_edited_spec_and_redesign_backs_it_up(demo_project):
    cfg = load_config(demo_project)
    Pipeline(cfg, log=lambda m: None).run_all()
    spec_path = cfg.workdir / "etl_spec.yaml"
    spec_path.write_text(spec_path.read_text() + "\n# reviewer note\n")
    llm_calls = len(list((cfg.workdir / "llm_calls").glob("*.json")))
    report = Pipeline(cfg, log=lambda m: None).run_all()
    assert report.passed
    assert "# reviewer note" in spec_path.read_text()  # not redrafted
    new_calls = sorted((cfg.workdir / "llm_calls").glob("*.json"))[llm_calls:]
    assert not [p for p in new_calls if "design" in p.name or "annotate" in p.name or "vocab_map" in p.name]
    Pipeline(cfg, log=lambda m: None).run_all(redesign=True)
    assert "# reviewer note" in (cfg.workdir / "etl_spec.1.yaml").read_text()


@pytest.mark.postgres
def test_a_failed_design_resumes_and_a_redesign_starts_over(demo_project, monkeypatch):
    """The model server dies during the design: a plain rerun resumes from the answers already
    obtained; --redesign (even one that stops before the design stage) discards them."""
    from omop_agent.llm import LLMError, ReplayLLM

    class Flaky(ReplayLLM):
        def __init__(self, replay_dir, ws, fail_on=()):
            super().__init__(replay_dir, ws)
            self.fail_on, self.asked = set(fail_on), []

        def answer_identity(self):
            return {"provider": "flaky", "model": "test"}

        def structured(self, *, stage, key, system, prompt, output):
            if stage == "design":
                self.asked.append(key)
            if key in self.fail_on:
                self.fail_on.discard(key)
                raise LLMError(f"{stage}/{key}: RemoteProtocolError: Server disconnected without sending a response")
            return super().structured(stage=stage, key=key, system=system, prompt=prompt, output=output)

    cfg = load_config(demo_project)
    Pipeline(cfg, log=lambda m: None).run_all()
    answers = cfg.workdir / "llm_answers" / "design"

    lines: list[str] = []
    p = Pipeline(cfg, log=lines.append)
    p.llm = Flaky(cfg.llm.replay_dir, p.ws, fail_on={"table:measurement"})
    with pytest.raises(LLMError):
        p.run_all(redesign=True)
    assert p.llm.asked[-1] == "table:measurement" and len(list(answers.glob("*.json"))) == len(p.llm.asked) - 1
    assert any("`omop-agent run` or `omop-agent design` resumes from them; `omop-agent run --redesign` starts"
               in line for line in lines)

    p = Pipeline(cfg, log=lambda m: None)
    p.llm = Flaky(cfg.llm.replay_dir, p.ws)
    assert p.run_all().passed  # continues the redesign that failed
    assert p.llm.asked[0] == "table:measurement" and "plan" not in p.llm.asked
    assert not list(answers.glob("*.json")) and not p.ws.pending_json.exists()

    # answers left by an unfinished draft, then a redesign that stops at the privacy review
    p = Pipeline(cfg, log=lambda m: None)
    p.llm = Flaky(cfg.llm.replay_dir, p.ws, fail_on={"table:death"})
    with pytest.raises(LLMError):
        p.run_all(redesign=True)
    assert list(answers.glob("*.json"))
    import omop_agent.privacy_review as privacy_review

    monkeypatch.setattr(privacy_review, "sends_to_llm", lambda c: True)  # as if the model were not declared on premises
    with pytest.raises(PipelineStopped) as stopped:
        Pipeline(cfg, approver=lambda stage, msg, paths: stage != "privacy", log=lambda m: None).run_all(redesign=True)
    assert stopped.value.stage == "privacy" and not list(answers.glob("*.json"))
    monkeypatch.setattr(privacy_review, "sends_to_llm", lambda c: False)
    Pipeline(cfg, log=lambda m: None).run_all()  # finish that redesign

    # `omop-agent design` over the existing spec fails part-way: a plain `omop-agent run` resumes the
    # draft instead of building the old spec
    designs = sum(e["event"] == "design_complete" for e in p.ws.read_audit())
    p = Pipeline(cfg, log=lambda m: None)
    p.llm = Flaky(cfg.llm.replay_dir, p.ws, fail_on={"table:drug_exposure"})
    with pytest.raises(LLMError):
        p.design()
    import hashlib

    assert json.loads(p.ws.pending_json.read_text()) == {
        "redesign": True, "redesign_over_spec": hashlib.sha256(p.ws.spec_yaml.read_bytes()).hexdigest()}
    p = Pipeline(cfg, log=lambda m: None)
    p.llm = Flaky(cfg.llm.replay_dir, p.ws)
    assert p.run_all().passed
    assert p.llm.asked[0] == "table:drug_exposure" and "plan" not in p.llm.asked
    assert sum(e["event"] == "design_complete" for e in p.ws.read_audit()) == designs + 1


@pytest.mark.postgres
def test_a_spec_written_by_hand_after_a_failed_draft_is_used(demo_project, tmp_path):
    """The design fails (no model) and says to write etl_spec.yaml by hand; the user does. The next
    run uses that spec instead of trying (and failing, or overwriting it) to finish the draft."""
    import shutil

    from omop_agent.llm import NullLLM

    cfg = load_config(demo_project)
    Pipeline(cfg, log=lambda m: None).run_all()
    spec = cfg.workdir / "etl_spec.yaml"
    hand = tmp_path / "hand.yaml"
    shutil.copy(spec, hand)
    spec.unlink()
    p = Pipeline(cfg, log=lambda m: None)
    p.llm = NullLLM()
    with pytest.raises(RuntimeError, match="write etl_spec.yaml by hand"):
        p.run_all()
    assert json.loads(p.ws.pending_json.read_text()) == {"redesign": True, "redesign_over_spec": "absent"}
    shutil.copy(hand, spec)  # the user follows the advice
    lines: list[str] = []
    p = Pipeline(cfg, log=lines.append)
    p.llm = NullLLM()
    assert p.run_all().passed
    assert any("etl_spec.yaml was written or changed since" in line for line in lines)
    assert [e["event"] for e in p.ws.read_audit() if e["event"] == "redesign_dropped"] == ["redesign_dropped"]
    assert not p.ws.pending_json.exists()


@pytest.mark.postgres
def test_a_design_asked_for_again_over_an_edited_spec_is_continued(demo_project):
    """`omop-agent design` fails; the person edits etl_spec.yaml and asks `omop-agent design` again,
    which fails too. That second, explicit request is over the edited spec, so the next plain run
    continues the redesign instead of taking the edit as a spec written since it was asked for."""
    import hashlib

    from omop_agent.llm import NullLLM

    cfg = load_config(demo_project)
    Pipeline(cfg, log=lambda m: None).run_all()
    spec = cfg.workdir / "etl_spec.yaml"
    p = Pipeline(cfg, log=lambda m: None)
    p.llm = NullLLM()
    with pytest.raises(RuntimeError, match="needs an LLM"):
        p.design()
    spec.write_text(spec.read_text() + "\n# edited by the person\n")
    p = Pipeline(cfg, log=lambda m: None)
    p.llm = NullLLM()
    with pytest.raises(RuntimeError, match="needs an LLM"):
        p.design()  # asked for again, over the edited spec
    edited = hashlib.sha256(spec.read_bytes()).hexdigest()
    assert json.loads(p.ws.pending_json.read_text())["redesign_over_spec"] == edited
    lines: list[str] = []
    p = Pipeline(cfg, log=lines.append)
    p.llm = NullLLM()
    with pytest.raises(RuntimeError, match="needs an LLM"):
        p.run_all()  # continues the redesign (and fails again without a model)
    assert not any("written or changed since" in line for line in lines), lines
    assert not [e for e in p.ws.read_audit() if e["event"] == "redesign_dropped"]
    assert _flags(p.ws)["redesign"] is True


@pytest.mark.postgres
def test_a_failed_redesign_over_an_unchanged_spec_is_still_continued(demo_project):
    from omop_agent.llm import NullLLM

    cfg = load_config(demo_project)
    Pipeline(cfg, log=lambda m: None).run_all()
    designs = lambda ws: sum(e["event"] == "design_complete" for e in ws.read_audit())  # noqa: E731
    p = Pipeline(cfg, log=lambda m: None)
    p.llm = NullLLM()
    with pytest.raises(RuntimeError, match="needs an LLM"):
        p.run_all(redesign=True)
    n = designs(p.ws)
    p = Pipeline(cfg, log=lambda m: None)
    p.llm = NullLLM()
    with pytest.raises(RuntimeError, match="needs an LLM"):  # still asked for: not the old spec
        p.run_all()
    p = Pipeline(cfg, log=lambda m: None)
    assert p.run_all().passed
    assert designs(p.ws) == n + 1 and not p.ws.pending_json.exists()


@pytest.mark.postgres
def test_a_hand_spec_after_a_redesign_that_could_not_discard_still_discards(demo_project, monkeypatch):
    """The user's spec is used, and the old answers are still removed before anything could reuse them."""
    from omop_agent.llm.resume import AnswerJournal

    cfg = load_config(demo_project)
    Pipeline(cfg, log=lambda m: None).run_all()
    answers = cfg.workdir / "llm_answers" / "design"
    answers.mkdir(parents=True)
    (answers / "old.json").write_text("{}")
    monkeypatch.setattr(AnswerJournal, "clear", lambda self: False)
    with pytest.raises(RuntimeError, match="cannot be removed"):
        Pipeline(cfg, log=lambda m: None).run_all(redesign=True)
    spec = cfg.workdir / "etl_spec.yaml"
    spec.write_text(spec.read_text() + "\n# edited by hand\n")
    monkeypatch.undo()
    p = Pipeline(cfg, log=lambda m: None)
    designs = sum(e["event"] == "design_complete" for e in p.ws.read_audit())
    assert p.run_all().passed
    assert sum(e["event"] == "design_complete" for e in p.ws.read_audit()) == designs  # not redrafted
    assert p.ws.read_audit()[-1]["event"] == "pipeline_end"
    assert [e for e in p.ws.read_audit() if e["event"] == "design_reused"][-1]
    assert not list(answers.glob("*.json")) and not p.ws.pending_json.exists()


@pytest.mark.postgres
def test_a_redesign_whose_old_answers_cannot_be_removed_stops_and_is_remembered(demo_project, monkeypatch):
    from omop_agent.llm.resume import AnswerJournal

    cfg = load_config(demo_project)
    Pipeline(cfg, log=lambda m: None).run_all()
    monkeypatch.setattr(AnswerJournal, "clear", lambda self: False)
    with pytest.raises(RuntimeError, match="run again with --redesign"):
        Pipeline(cfg, log=lambda m: None).run_all(redesign=True)
    ws = Pipeline(cfg, log=lambda m: None).ws
    assert _flags(ws) == {"redesign": True, "discard_answers": True}
    with pytest.raises(RuntimeError, match="cannot be removed"):  # a plain run does not reuse them either
        Pipeline(cfg, log=lambda m: None).run_all()
    monkeypatch.undo()
    assert Pipeline(cfg, log=lambda m: None).run_all().passed
    assert not ws.pending_json.exists()
    assert sum(e["event"] == "design_complete" for e in ws.read_audit()) == 2


@pytest.mark.postgres
def test_review_gate_stops(demo_project):
    cfg = load_config(demo_project)
    p = Pipeline(cfg, approver=lambda stage, msg, paths: stage != "design", log=lambda m: None)
    with pytest.raises(PipelineStopped):
        p.run_all()
    assert p.ws.stage_status("design") == "awaiting_review"
    assert any(e["event"] == "review_gate" and e["stage"] == "design" and e["outcome"] == "stopped"
               for e in p.ws.read_audit())


@pytest.mark.postgres
def test_memory_text_reaches_the_model_only_when_on_premises_is_declared(demo_project, monkeypatch):
    """Other projects' remembered source text goes into prompts only for a model the operator
    declared on premises (``llm.on_premises: true``); a local-looking address is not enough."""
    import omop_agent.vocab.mapper as mapper
    from omop_agent.config import LLMConfig

    cfg = load_config(demo_project)
    Pipeline(cfg, log=lambda m: None).run_all()  # replay: builds the vocabulary and the spec
    seen: list[bool] = []

    def fake_map_terms(*args, memory_text, **kw):
        seen.append(memory_text)
        return []

    monkeypatch.setattr(mapper, "map_terms", fake_map_terms)
    for on_premises, expected in ((None, False), (False, False), (True, True)):
        llm = LLMConfig(provider="openai_compatible", base_url="http://127.0.0.1:8080/v1", on_premises=on_premises)
        p = Pipeline(cfg.model_copy(update={"llm": llm}), log=lambda m: None)  # auto_approve, as `run --yes`
        p.map_vocabulary(remap=True)
        p.close()
        assert seen[-1] is expected, on_premises


@pytest.mark.postgres
def test_the_memory_marks_a_projects_text_as_allowed_only_while_its_privacy_review_holds(demo_project, tmp_path):
    """Every path that records a project's mappings (the mapping stage, applying reviewed mappings,
    `omop-agent mapping-memory`) goes through ``remember_mappings``: it lets the project's
    descriptions reach other projects' prompts only when its own values may reach a model and its
    privacy review is approved and unchanged since (or not needed)."""
    import sqlite3

    from omop_agent.approvals import record_approval
    from omop_agent.config import LLMConfig
    from omop_agent.privacy_review import refresh
    from omop_agent.vocab.memory import MappingMemory

    cfg = load_config(demo_project)
    Pipeline(cfg, log=lambda m: None).run_all()  # replay: profiles the source
    memory_path = tmp_path / "memory.sqlite"
    llm = LLMConfig(provider="openai_compatible", base_url="http://127.0.0.1:8080/v1")  # not declared on premises
    remote = cfg.model_copy(update={"llm": llm, "mapping": cfg.mapping.model_copy(update={"memory_path": memory_path})})
    approved = MappingDecision(
        source_vocabulary_id="SRC_DRUG", source_code="AL", source_name="Artemether lumefantrine tabs", frequency=50, people=50,
        target_domain="Drug", target_concept_id=2000003001, target_concept_name="c", target_domain_id="Drug",
        equivalence="EQUAL", status="APPROVED", method="manual", reviewed_by="amina", reviewed_at="2026-11-01",
    )

    def recorded(c) -> list[int | None]:
        p = Pipeline(c, log=lambda m: None)
        assert p.remember_mappings([approved]) == 1
        with sqlite3.connect(MappingMemory(memory_path).path) as conn:
            return [r[0] for r in conn.execute("SELECT values_to_llm FROM mapping")]

    assert recorded(remote) == [0]  # the privacy review was never approved
    ws = Pipeline(remote, log=lambda m: None).ws
    refresh(remote, ws)
    record_approval(ws, "privacy", "rita")
    assert recorded(remote) == [1]
    fewer = remote.model_copy(update={"privacy": remote.privacy.model_copy(update={"max_values_per_column": 3})})
    assert recorded(fewer) == [0]  # what the reviewer approved is no longer what is sent
    off = remote.model_copy(update={"privacy": remote.privacy.model_copy(update={"send_values_to_llm": False})})
    assert recorded(off) == [0]  # the project keeps its values from the model
    assert recorded(cfg.model_copy(update={"mapping": remote.mapping})) == [1]  # replay: no review needed

    # a review that cannot be checked withdraws the text, and the record still happens
    import omop_agent.privacy_review as privacy_review

    def unreadable(*a, **kw):
        raise OSError(30, "Read-only file system")

    refresh(remote, ws)
    record_approval(ws, "privacy", "rita")
    assert recorded(remote) == [1]
    privacy_review.refresh, saved = unreadable, privacy_review.refresh
    try:
        assert recorded(remote) == [0]
    finally:
        privacy_review.refresh = saved


@pytest.mark.postgres
def test_a_memory_file_open_to_other_accounts_is_reported_in_the_run(demo_project, tmp_path, monkeypatch):
    """A shared memory file that other accounts can read and this account cannot change is named in
    the run's log and audit trail, whether the run only reads it (mapping) or fails to write it."""
    import os

    import omop_agent.vocab.mapper as mapper
    from omop_agent.vocab.memory import MappingMemory

    cfg = load_config(demo_project)
    Pipeline(cfg, log=lambda m: None).run_all()
    path = tmp_path / "memory.sqlite"
    MappingMemory(path).record("/p/other", "other", [])
    path.chmod(0o644)
    real_open, real_chmod = os.open, os.chmod

    def no_chmod(file, *a, **kw):
        if str(file) == str(path):
            raise PermissionError(1, "Operation not permitted")  # another account's file
        return real_chmod(file, *a, **kw)

    def no_write(file, flags, *a, **kw):
        if str(file) == str(path) and flags & (os.O_RDWR | os.O_WRONLY):
            raise PermissionError(13, "Permission denied")
        return real_open(file, flags, *a, **kw)

    def reading_map_terms(*args, memory, **kw):
        memory.stats()  # mapping reads the memory
        return []

    monkeypatch.setattr(os, "chmod", no_chmod)
    monkeypatch.setattr(os, "open", no_write)
    monkeypatch.setattr(mapper, "map_terms", reading_map_terms)
    shared = cfg.model_copy(update={"mapping": cfg.mapping.model_copy(update={"memory_path": path})})
    for step in ("map", "record"):
        logs: list[str] = []
        p = Pipeline(shared, log=logs.append)
        p.map_vocabulary(remap=True) if step == "map" else p.remember_mappings([])
        p.close()
        assert any("open to other accounts (mode 644)" in m for m in logs), (step, logs)
        events = [e for e in p.ws.read_audit() if e["event"] == "mapping_memory_open"]
        assert events, step


@pytest.mark.postgres
def test_start_over_survives_a_privacy_stop(demo_project, monkeypatch):
    """A run that stops at the privacy review is continued by a plain run: what the operator asked
    for (start over) still happens, and the approved review leaves no unfinished stage behind."""
    import omop_agent.privacy_review as privacy_review
    from omop_agent.approvals import record_approval, recorded_approver

    cfg = load_config(demo_project)
    Pipeline(cfg, log=lambda m: None).run_all()
    spec_path = cfg.workdir / "etl_spec.yaml"
    spec_path.write_text(spec_path.read_text() + "\n# reviewer note\n")
    annotated_at = (cfg.workdir / "annotations.json").stat().st_mtime_ns

    monkeypatch.setattr(privacy_review, "sends_to_llm", lambda c: True)  # as if the model were not declared on premises
    p = Pipeline(cfg, log=lambda m: None)
    ws, approver = p.ws, recorded_approver(p.ws)

    def run(**kw):
        with pytest.raises(PipelineStopped) as e:
            Pipeline(cfg, approver=approver, log=lambda m: None).run_all(**kw)
        return e.value.stage

    assert run(fresh=True) == "privacy"
    assert _flags(ws) == {"annotate": True, "redesign": True, "remap": True}
    record_approval(ws, "privacy", "rita")
    assert run() == "design"
    assert (cfg.workdir / "annotations.json").stat().st_mtime_ns != annotated_at  # interpreted again
    assert "# reviewer note" not in spec_path.read_text()  # redrafted...
    assert "# reviewer note" in (cfg.workdir / "etl_spec.1.yaml").read_text()  # ...after a backup
    assert json.loads(ws.pending_json.read_text()) == {"remap": True}
    record_approval(ws, "design", "rita")
    assert run() == "vocab_map"
    assert not ws.pending_json.exists()
    record_approval(ws, "vocab_map", "rita")
    report = Pipeline(cfg, approver=approver, log=lambda m: None).run_all()
    assert report.passed and ws.stage_status("privacy") == "done"
    assert "Verdict: PASSED" in ws.report_md.read_text()


def test_cli_init(tmp_path, monkeypatch):
    for name in ("PGUSER", "PGPASSWORD", "OMOP_AGENT_DB_URL"):
        monkeypatch.delenv(name, raising=False)
    result = CliRunner().invoke(app, ["init", str(tmp_path), "--name", "APHRC: Nairobi HDSS", "--source-type", "CSV"])
    assert result.exit_code == 0, result.output
    cfg = load_config(tmp_path / "omop_agent.yaml")
    assert cfg.name == "APHRC: Nairobi HDSS" and cfg.source.type == "csv"
    assert cfg.target.url == "postgresql://postgres:@localhost:5432/omop"
    assert cfg.llm.model == "gpt-oss-120b" and cfg.llm.base_url == "http://127.0.0.1:8080/v1" and cfg.privacy.min_cell_count == 5
    assert cfg.llm.reasoning_effort == "medium"   # explicit: on a CPU, high costs much more time
    assert (cfg.etl.timezone, cfg.etl.partial_dates, cfg.source.na_values) == (None, "widest", None)
    # no mapping memory until the owner turns it on, whatever the environment says
    monkeypatch.setenv("OMOP_AGENT_MAPPING_MEMORY", str(tmp_path / "shared.sqlite"))
    assert cfg.mapping.memory_path is None
    assert load_config(tmp_path / "omop_agent.yaml").mapping.memory_path is None
    # the commented settings work once uncommented
    text = (tmp_path / "omop_agent.yaml").read_text()
    (tmp_path / "shares.yaml").write_text(text.replace("# memory_path:", "memory_path:"))
    assert load_config(tmp_path / "shares.yaml").mapping.memory_path == tmp_path / "shared.sqlite"
    monkeypatch.setenv("OMOP_AGENT_MAPPING_MEMORY", "")
    assert load_config(tmp_path / "shares.yaml").mapping.memory_path is None
    monkeypatch.delenv("OMOP_AGENT_MAPPING_MEMORY")
    assert load_config(tmp_path / "shares.yaml").mapping.memory_path == Path.home() / ".omop-agent" / "mapping_memory.sqlite"
    assert "# timezone: Africa/Nairobi" in text and "# source_release_date: 2024-06-30" in text
    on = (text.replace("# timezone:", "timezone:").replace("# na_values:", "na_values:")
          .replace("# source_release_date:", "source_release_date:"))
    (tmp_path / "on.yaml").write_text(on)
    cfg = load_config(tmp_path / "on.yaml")
    assert cfg.etl.timezone == "Africa/Nairobi" and cfg.source.na_values == ["NA", "NULL", "\\N", "."]
    assert str(cfg.cdm_source.source_release_date) == "2024-06-30"
    # A new project's prompts count as leaving the server until the operator declares otherwise,
    # wherever the model server's URL points; uncommenting the line is that declaration.
    from omop_agent.privacy_review import sends_to_llm

    for url in ("http://127.0.0.1:8080/v1", "http://llm:8080/v1", "http://10.0.0.5:8080/v1", "https://llm.example.org/v1"):
        monkeypatch.setenv("OMOP_AGENT_LLM_URL", url)
        assert sends_to_llm(load_config(tmp_path / "omop_agent.yaml")), url
        assert load_config(tmp_path / "omop_agent.yaml").llm.on_premises is None
    assert "# on_premises: true" in text
    assert "# allow_http_key: true" in text  # offered, never set for the project
    assert load_config(tmp_path / "omop_agent.yaml").llm.allow_http_key is False
    (tmp_path / "declared.yaml").write_text(text.replace("# on_premises: true", "on_premises: true"))
    assert not sends_to_llm(load_config(tmp_path / "declared.yaml"))
    # `status` says how to declare it, and doubts a declaration for a public host (warning only)
    out = CliRunner().invoke(app, ["status", "--config", str(tmp_path / "omop_agent.yaml")])
    assert out.exit_code == 0 and "on_premises: true" in out.output, out.output
    out = CliRunner().invoke(app, ["status", "--config", str(tmp_path / "declared.yaml")])
    assert out.exit_code == 0 and "llm.example.org" in out.output and "public address" in out.output, out.output
    assert "declared on premises" in out.output, out.output  # the gate row names the reason
    out = CliRunner().invoke(app, ["approve", "privacy", "--by", "rita", "--config", str(tmp_path / "declared.yaml")])
    assert out.exit_code == 0 and "llm.on_premises: true" in out.output, out.output
    bad = CliRunner().invoke(app, ["init", str(tmp_path / "x"), "--source-type", "excel"])
    assert bad.exit_code != 0


@pytest.mark.postgres
def test_harmful_repair_is_reverted(demo_project, tmp_path):
    import shutil

    from omop_agent.demo import FIXTURE_REPLAY

    replay = tmp_path / "replay"
    shutil.copytree(FIXTURE_REPLAY, replay)
    it3 = replay / "repair" / "iteration_3.json"
    data = json.loads(it3.read_text())
    # back to the design bug: outpatient visits have no end date again, so the build gives them their
    # start date and fails etlDefaultedValue, one more repairable failure than the build before
    data["tool_calls"].append({"name": "update_field_mapping", "input": {
        "target_table": "visit_occurrence", "target_field": "visit_end_date", "kind": "expression",
        "expression": "v.discharge_date::date", "rationale": "a change that leaves most visits without an end date",
    }})
    it3.write_text(json.dumps(data))
    cfg = load_config(demo_project)
    cfg.llm.replay_dir = replay
    report = Pipeline(cfg, log=lambda m: None).run_all()
    assert report.passed
    events = json.loads("[" + ",".join((cfg.workdir / "audit.jsonl").read_text().split("\n")[:-1]) + "]")
    assert "repair_reverted" in [e["event"] for e in events]
    assert not any(e["event"] == "etl_run" and not e["ok"] for e in events)  # every build loaded the visits
    spec = ETLSpec.model_validate(__import__("yaml").safe_load((cfg.workdir / "etl_spec.yaml").read_text()))
    end = next(f for f in spec.mapping_for("visit_occurrence").fields if f.target_field == "visit_end_date")
    assert "COALESCE" in end.expression


@pytest.mark.postgres
def test_repair_that_loses_records_is_undone_and_ends_the_loop(demo_project, tmp_path):
    """An accepted repair after which a CDM table loads fewer rows than the build before it is undone
    and the repair loop ends: the model gets no further prompt, and the run's records say why. Here
    the repair makes one visit's start date NULL, fewer records than the dry run refuses."""
    import shutil

    from omop_agent.demo import FIXTURE_REPLAY

    replay = tmp_path / "replay"
    shutil.copytree(FIXTURE_REPLAY, replay)
    it1 = replay / "repair" / "iteration_1.json"
    data = json.loads(it1.read_text())
    data["tool_calls"].append({"name": "update_field_mapping", "input": {
        "target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
        "expression": "CASE WHEN v.visit_id = 'V0000001' THEN NULL ELSE v.visit_date::date END",
        "rationale": "a change that drops one visit",
    }})
    it1.write_text(json.dumps(data))
    cfg = load_config(demo_project)
    cfg.llm.replay_dir = replay
    logs: list[str] = []
    p = Pipeline(cfg, log=logs.append)
    prompts: list[str] = []
    run_agent = p.llm.run_agent

    def counting(**kwargs):
        prompts.append(kwargs["prompt"])
        return run_agent(**kwargs)

    p.llm.run_agent = counting  # type: ignore[method-assign]
    p.run_all()
    p.close()
    assert len(prompts) == 1, "no prompt after the build that lost a record"
    events = [json.loads(line) for line in (cfg.workdir / "audit.jsonl").read_text().splitlines()]
    (undone,) = [e for e in events if e["event"] == "repair_reverted"]
    assert undone["iteration"] == 1 and undone["cause"] == "records_lost"
    actions = [RepairAction.model_validate(a) for a in json.loads((cfg.workdir / "repairs.json").read_text())]
    assert any(a.target_field == "visit_start_date" for a in actions) and all(a.reverted for a in actions)
    spec = ETLSpec.model_validate(__import__("yaml").safe_load((cfg.workdir / "etl_spec.yaml").read_text()))
    start = next(f for f in spec.mapping_for("visit_occurrence").fields if f.target_field == "visit_start_date")
    assert "V0000001" not in start.expression  # the spec before the repair, rebuilt
    conn = connect(DB_URL, autocommit=True)  # type: ignore[arg-type]
    try:
        n = scalar(conn, f"SELECT COUNT(*) FROM {qi(cfg.target.cdm_schema)}.visit_occurrence vo "
                         f"JOIN {qi(cfg.target.etl_schema)}.visit_map m USING (visit_occurrence_id) "
                         "WHERE m.source_value = 'V0000001'")
    finally:
        conn.close()
    assert n == 1, "the CDM is the build of the restored spec"
    report = (cfg.workdir / "report.md").read_text()
    assert "undone" in report and "fewer records" in report


def _stopping_replay(tmp_path: Path) -> Path:
    """The demo's recorded answers, with an edit whose dry-run count fails on one visit (and a call
    after it) added to the first repair iteration, after an edit that is accepted."""
    import shutil

    from omop_agent.demo import FIXTURE_REPLAY

    replay = tmp_path / "replay"
    shutil.copytree(FIXTURE_REPLAY, replay)
    it1 = replay / "repair" / "iteration_1.json"
    data = json.loads(it1.read_text())
    assert any(c["name"] == "update_field_mapping" for c in data["tool_calls"])  # an edit before the failing one
    data["tool_calls"] += [
        {"name": "update_field_mapping", "input": {
            "target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
            "expression": "v.visit_date::date + CASE WHEN v.visit_id = 'V0000001' "
                          "THEN 1 / (length(v.visit_id) - length(v.visit_id)) ELSE 0 END",
            "rationale": "a change whose count fails on one visit"}},
        {"name": "get_table_mapping", "input": {"target_table": "person"}},
    ]
    it1.write_text(json.dumps(data))
    return replay


@pytest.mark.postgres
def test_a_dry_run_count_that_fails_stops_the_repair_loop(demo_project, tmp_path):
    """When a dry-run count fails while it runs (after the agent run), the round is refused and the
    repair loop ends: every call of the run was answered, the model gets no further prompt, the edits
    of that iteration are not kept (the build before it stands), and the run's records say that the
    loop stopped because a dry run could not count, without values."""
    cfg = load_config(demo_project)
    cfg.llm.replay_dir = _stopping_replay(tmp_path)
    logs: list[str] = []
    p = Pipeline(cfg, log=logs.append)
    prompts: list[str] = []
    run_agent = p.llm.run_agent

    def counting(**kwargs):
        prompts.append(kwargs["prompt"])
        return run_agent(**kwargs)

    p.llm.run_agent = counting  # type: ignore[method-assign]
    p.run_all()
    p.close()
    assert len(prompts) == 1, "no prompt after the failed count"
    events = [json.loads(line) for line in (cfg.workdir / "audit.jsonl").read_text().splitlines()]
    (failed,) = [e for e in events if e["event"] == "repair_guard_failed"]
    assert (failed["iteration"], failed["cause"], failed["error"]) == (1, "count_failed", "DivisionByZero")
    assert "V0000001" not in json.dumps(failed)
    assert not [e for e in events if e["event"] == "repair" and e.get("iteration") == 1]
    (record,) = [json.loads(f.read_text()) for f in (cfg.workdir / "llm_calls").glob("*.json")
                 if json.loads(f.read_text())["stage"] == "repair"]
    # the run went on after the edit whose count fails: the count runs only after the run
    assert record["tool_calls"][-1]["input"] == {"target_table": "person"}
    actions = [RepairAction.model_validate(a) for a in json.loads((cfg.workdir / "repairs.json").read_text())]
    assert actions and all(a.reverted and a.iteration == 1 for a in actions)
    assert (cfg.workdir / "etl_spec.yaml").read_text() == (cfg.workdir / "etl_spec.before_repair.yaml").read_text()
    assert any("could not count" in line and "repair loop" in line for line in logs), logs
    report = (cfg.workdir / "report.md").read_text()
    assert "stopped" in report and "could not count" in report
    # the edit is listed as not applied, with the expression the model wrote; nothing else names the visit
    (row,) = [line for line in report.splitlines() if "V0000001" in line]
    assert "not applied: " in row and "a change whose count fails on one visit" in row


def _slow_replay(tmp_path: Path) -> Path:
    """The demo's recorded answers, with an edit whose dry-run count is slow on every visit (and a call
    after it) added to the first repair iteration, after an edit that is accepted."""
    replay = _stopping_replay(tmp_path)
    it1 = replay / "repair" / "iteration_1.json"
    data = json.loads(it1.read_text())
    slow = data["tool_calls"][-2]["input"]
    slow["expression"] = ("CASE WHEN v.visit_id = 'V0000001' THEN NULL ELSE v.visit_date::date + "
                          "(SELECT count(*) * 0 FROM generate_series(1, 500000 + length(v.visit_id)))::int END")
    slow["rationale"] = "a change whose count is slow"
    it1.write_text(json.dumps(data))
    return replay


@pytest.mark.postgres
def test_a_dry_run_count_that_takes_too_long_ends_the_repair_loop_and_the_run_goes_on(demo_project, tmp_path,
                                                                                    monkeypatch):
    """When the database cancels a dry-run count at its statement timeout (after the agent run), the
    repair loop ends as for a failed count: every call of the run was answered, the model gets no
    further prompt, the edits of that iteration are not kept, the audit names the check and the
    error's type, and the run goes on on the same connection: the final check runs, the quality stage
    is not failed, and the report says that a check took too long."""
    from omop_agent.quality import repair

    monkeypatch.setattr(repair, "COUNT_TIMEOUT_MS", 300)
    cfg = load_config(demo_project)
    cfg.llm.replay_dir = _slow_replay(tmp_path)
    logs: list[str] = []
    p = Pipeline(cfg, log=logs.append)
    prompts: list[str] = []
    run_agent = p.llm.run_agent

    def counting(**kwargs):
        prompts.append(kwargs["prompt"])
        return run_agent(**kwargs)

    p.llm.run_agent = counting  # type: ignore[method-assign]
    p.run_all()
    p.close()
    assert len(prompts) == 1, "no prompt after the count that took too long"
    events = [json.loads(line) for line in (cfg.workdir / "audit.jsonl").read_text().splitlines()]
    assert [(e["iteration"], e["check"], e["error"]) for e in events if e["event"] == "repair_check_timed_out"] == [
        (1, "dry run", "QueryCanceled")]
    assert not [e for e in events if e["event"] in ("stage_failed", "repair_dry_run_failed")]
    actions = [RepairAction.model_validate(a) for a in json.loads((cfg.workdir / "repairs.json").read_text())]
    assert actions and all(a.reverted and a.iteration == 1 for a in actions)
    assert (cfg.workdir / "etl_spec.yaml").read_text() == (cfg.workdir / "etl_spec.before_repair.yaml").read_text()
    assert any("took too long" in line and "repair loop" in line for line in logs), logs
    assert p.ws.stage_status("quality") == "done"
    report = (cfg.workdir / "report.md").read_text()
    assert "took too long" in report


def _unplannable_replay(tmp_path: Path) -> Path:
    """The demo's recorded answers, with an edit whose table cannot be planned (a constant division by
    zero, which only the planner folds) and a call after it added to the first repair iteration."""
    import shutil

    from omop_agent.demo import FIXTURE_REPLAY

    replay = tmp_path / "replay"
    shutil.copytree(FIXTURE_REPLAY, replay)
    it1 = replay / "repair" / "iteration_1.json"
    data = json.loads(it1.read_text())
    data["tool_calls"] += [
        {"name": "update_field_mapping", "input": {
            "target_table": "visit_occurrence", "target_field": "visit_end_date", "kind": "expression",
            "expression": "COALESCE(v.discharge_date::date, v.visit_date::date) + (1 / 0)",
            "rationale": "a change whose table cannot be planned"}},
        {"name": "get_table_mapping", "input": {"target_table": "person"}},
    ]
    it1.write_text(json.dumps(data))
    return replay


@pytest.mark.postgres
def test_a_table_that_cannot_be_planned_after_the_run_stops_the_repair_loop(demo_project, tmp_path):
    """A table the dry run cannot plan after the agent run ends the repair loop: the model gets no
    further prompt, the edits of that iteration are recorded as reverted (the build before it stands),
    and the run's records say that the loop stopped, with the error's type only."""
    cfg = load_config(demo_project)
    cfg.llm.replay_dir = _unplannable_replay(tmp_path)
    logs: list[str] = []
    p = Pipeline(cfg, log=logs.append)
    prompts: list[str] = []
    run_agent = p.llm.run_agent

    def counting(**kwargs):
        prompts.append(kwargs["prompt"])
        return run_agent(**kwargs)

    p.llm.run_agent = counting  # type: ignore[method-assign]
    p.run_all()
    p.close()
    assert len(prompts) == 1, "no prompt after the plan was refused"
    events = [json.loads(line) for line in (cfg.workdir / "audit.jsonl").read_text().splitlines()]
    (failed,) = [e for e in events if e["event"] == "repair_guard_failed"]
    assert (failed["iteration"], failed["guard"], failed["cause"], failed["error"]) == (
        1, "plan", "plan_failed", "DivisionByZero")
    assert not [e for e in events if e["event"] in ("repair", "repair_edits_dropped") and e.get("iteration") == 1]
    actions = [RepairAction.model_validate(a) for a in json.loads((cfg.workdir / "repairs.json").read_text())]
    assert actions and all(a.reverted and a.iteration == 1 for a in actions)
    assert (cfg.workdir / "etl_spec.yaml").read_text() == (cfg.workdir / "etl_spec.before_repair.yaml").read_text()
    assert any("could not compile or plan" in line and "repair loop" in line for line in logs), logs
    report = (cfg.workdir / "report.md").read_text()
    assert "stopped" in report and "could not compile or plan" in report


def _dropping_replay(tmp_path: Path) -> Path:
    """The demo's recorded answers, with an edit the dry run refuses after the run (every visit's
    start date made NULL) added to the first repair iteration, after the edit that is accepted."""
    import shutil

    from omop_agent.demo import FIXTURE_REPLAY

    replay = tmp_path / "replay"
    shutil.copytree(FIXTURE_REPLAY, replay)
    it1 = replay / "repair" / "iteration_1.json"
    data = json.loads(it1.read_text())
    data["tool_calls"].append({"name": "update_field_mapping", "input": {
        "target_table": "visit_occurrence", "target_field": "visit_start_date", "kind": "expression",
        "expression": "CASE WHEN v.visit_id IS NULL THEN v.visit_date::date END",
        "rationale": "a change that drops every visit"}})
    it1.write_text(json.dumps(data))
    return replay


@pytest.mark.postgres
def test_a_dropped_round_is_followed_by_another_on_the_same_build(demo_project, tmp_path):
    """A round whose counted edit the dry run refuses after the run is dropped as a whole: the spec
    and the CDM stay as they were, the next round runs on the same build (no rebuild in between), and
    its prompt says only that the previous round was dropped."""
    from omop_agent.quality.repair import DROPPED_ROUND_NOTE

    cfg = load_config(demo_project)
    cfg.llm.replay_dir = _dropping_replay(tmp_path)
    p = Pipeline(cfg, log=lambda line: None)
    prompts: list[str] = []
    builds: list[int] = []
    run_agent, build = p.llm.run_agent, p.build

    def counting(**kwargs):
        prompts.append(kwargs["prompt"])
        return run_agent(**kwargs)

    def building(spec):
        builds.append(len(prompts))
        return build(spec)

    p.llm.run_agent = counting  # type: ignore[method-assign]
    p.build = building  # type: ignore[method-assign]
    p.run_all()
    p.close()
    assert [DROPPED_ROUND_NOTE in x for x in prompts] == [False, True, False], len(prompts)
    assert builds[:2] == [0, 2], builds  # no build between the dropped round and the next one
    actions = [RepairAction.model_validate(a) for a in json.loads((cfg.workdir / "repairs.json").read_text())]
    assert [(a.iteration, a.reverted) for a in actions if a.iteration == 1] == [(1, True), (1, True)]
    assert any(a.iteration == 2 and not a.reverted for a in actions)
    events = [json.loads(line) for line in (cfg.workdir / "audit.jsonl").read_text().splitlines()]
    (dropped,) = [e for e in events if e["event"] == "repair_edits_dropped"]
    assert dropped["iteration"] == 1 and dropped["tables"] == ["visit_occurrence"]
    report = (cfg.workdir / "report.md").read_text()
    assert "not applied" in report


@pytest.mark.postgres
def test_the_repair_loop_stops_cleanly_when_the_stopped_call_cannot_be_logged(demo_project, tmp_path, monkeypatch):
    """A failure to log the model call that a dry-run stop ended (the llm_calls record cannot be
    written) does not abort the run: the repair loop ends as after undo-and-stop, the edits of that
    iteration are recorded as reverted, and the build before them stands."""
    import errno

    from omop_agent.llm.base import LLMClient

    cfg = load_config(demo_project)
    cfg.llm.replay_dir = _stopping_replay(tmp_path)
    real = LLMClient._log_call

    def log_call(self, **kwargs):
        if kwargs.get("error") == "stopped by a tool":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, **kwargs)

    monkeypatch.setattr(LLMClient, "_log_call", log_call)
    logs: list[str] = []
    p = Pipeline(cfg, log=logs.append)
    p.run_all()
    p.close()
    actions = [RepairAction.model_validate(a) for a in json.loads((cfg.workdir / "repairs.json").read_text())]
    assert actions and all(a.reverted and a.iteration == 1 for a in actions)
    assert (cfg.workdir / "etl_spec.yaml").read_text() == (cfg.workdir / "etl_spec.before_repair.yaml").read_text()
    assert any("could not count" in line and "repair loop" in line for line in logs), logs
    assert (cfg.workdir / "report.md").exists()


@pytest.mark.postgres
def test_the_repair_loop_stops_cleanly_when_neither_the_record_nor_the_log_can_be_written(
        demo_project, tmp_path, monkeypatch, caplog):
    """When a dry-run stop's record of reverted edits cannot be written and the run's log fails on
    that line too, the repair still stops: the model gets no further prompt, the run goes on as after
    undo-and-stop with the spec from before the repair, and the failure is logged by its type."""
    import errno

    import omop_agent.quality.repair as repair

    def save(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device AL 20/120 tabs")

    monkeypatch.setattr(repair, "_save_repairs", save)
    cfg = load_config(demo_project)
    cfg.llm.replay_dir = _stopping_replay(tmp_path)
    logs: list[str] = []

    def log(line: str) -> None:
        if "could not be recorded" in line:
            raise OSError(errno.ENOSPC, "No space left on device (log)")
        logs.append(line)

    p = Pipeline(cfg, log=log)
    prompts: list[str] = []
    run_agent = p.llm.run_agent

    def counting(**kwargs):
        prompts.append(kwargs["prompt"])
        return run_agent(**kwargs)

    p.llm.run_agent = counting  # type: ignore[method-assign]
    p.run_all()
    p.close()
    assert len(prompts) == 1, "no prompt after the stop"
    assert (cfg.workdir / "etl_spec.yaml").read_text() == (cfg.workdir / "etl_spec.before_repair.yaml").read_text()
    assert any("could not count" in line and "repair loop" in line for line in logs), logs
    messages = [r.getMessage() for r in caplog.records]
    assert any("could not be recorded" in m and "OSError" in m for m in messages), messages
    assert not any("20/120" in m for m in messages + logs)


@pytest.mark.postgres
def test_unsafe_hand_edit_is_refused_at_build(demo_project):
    import yaml

    cfg = load_config(demo_project)
    p = Pipeline(cfg, log=lambda m: None)
    p.run_all()
    spec = yaml.safe_load((cfg.workdir / "etl_spec.yaml").read_text())
    person = next(m for m in spec["table_mappings"] if m["target_table"] == "person")
    person["fields"].append({"target_field": "person_source_value", "kind": "expression", "expression": "i.first_name"})
    person["fields"] = [f for f in person["fields"] if f["target_field"] != "person_source_value" or f["expression"] == "i.first_name"]
    (cfg.workdir / "etl_spec.yaml").write_text(yaml.safe_dump(spec, sort_keys=False))
    p2 = Pipeline(cfg, log=lambda m: None)
    with pytest.raises(SpecInvalid, match="first_name"):
        p2.build_check_repair()
    p2.close()


FAKE_R = Path(__file__).parent / "fixtures" / "fake_r" / "Rscript"


@pytest.mark.postgres
def test_official_dqd_runs_once_after_repairs_and_failures_are_visible(demo_project, tmp_path, monkeypatch):
    """The R bridge, end to end with a stand-in Rscript: results are merged without duplicates,
    R runs once (after the repair loop), and a failed R run is reported, or fails the gate when
    quality.require_r_dqd is set."""
    calls = tmp_path / "r_calls.txt"
    monkeypatch.setenv("FAKE_R_CALLS", str(calls))
    cfg = load_config(demo_project)
    cfg.quality.use_r_dqd = True
    cfg.quality.rscript = str(FAKE_R)
    logs: list[str] = []
    p = Pipeline(cfg, log=logs.append)
    report = p.run_all(fresh=True)
    assert report.passed and report.engine == "builtin+dqd"
    assert calls.read_text().count("run") == 1  # the demo's repair loop builds 3 times; R ran once
    keys = [r.key for r in report.results]
    assert len(keys) == len(set(keys))
    gender = next(r for r in report.results if r.check_name == "plausibleGenderUseDescendants")
    assert gender.concept_id == 4090861
    assert any("R DataQualityDashboard: 3 checks" in m for m in logs)
    assert "builtin+dqd" in p.ws.report_md.read_text()

    monkeypatch.setenv("FAKE_R_MODE", "fail")
    logs.clear()
    p = Pipeline(cfg, log=logs.append)
    report = p.check()
    assert report.passed and report.engine == "builtin"
    assert any("✗ R Achilles/DataQualityDashboard failed" in m and "Error in rJava" in m for m in logs)

    real_write = dqd_r.atomic_write_text  # R's logs cannot be written: its error is still shown, from memory

    def refuse(path, *a, **k):
        if path.name in ("rscript.log", dqd_r.STDERR_LOG):
            raise OSError(28, "No space left on device")
        return real_write(path, *a, **k)

    monkeypatch.setattr(dqd_r, "atomic_write_text", refuse)
    logs.clear()
    assert Pipeline(cfg, log=logs.append).check().engine == "builtin"
    assert any("Error in rJava" in m and "could not be written" in m for m in logs), logs
    monkeypatch.setattr(dqd_r, "atomic_write_text", real_write)

    def no_script(*a, **k):  # nothing ran: the log line points at no output and no audit entry
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(dqd_r, "write_r_script", no_script)
    logs.clear()
    assert Pipeline(cfg, log=logs.append).check().engine == "builtin"
    line = next(m for m in logs if "R Achilles/DataQualityDashboard failed" in m)
    assert "the R script could not be written (PermissionError)" in line and "could not be written;" not in line, line
    assert "full error in" not in line, line
    monkeypatch.undo()
    monkeypatch.setenv("FAKE_R_CALLS", str(calls))
    monkeypatch.setenv("FAKE_R_MODE", "fail")

    cfg.quality.require_r_dqd = True
    p = Pipeline(cfg, log=logs.append)
    report = p.check()
    assert not report.passed and any(b.startswith("officialDqdRun") for b in report.blocking_failures)

    monkeypatch.setenv("FAKE_R_MODE", "value")  # what reaches the model and the report is redacted
    logs.clear()
    report = Pipeline(cfg, log=logs.append).check()
    r_run = next(r for r in report.results if r.check_name == "officialDqdRun")
    assert "Jane Doe" not in (r_run.error or "") + r_run.description and '"clinic_visits"' in (r_run.error or "")  # a source name
    assert "Jane Doe" not in p.ws.audit_log.read_text()
    assert not any("Jane Doe" in m for m in logs)  # the run's log is the web app's job log
    assert "Jane Doe" in (p.ws.root / "dqd" / "rscript.log").read_text()  # the full error stays here

    profile = p.ws.profile_json.read_text()  # a profile that cannot be read: fewer names kept, no other change
    p.ws.profile_json.write_text("{not json")
    logs.clear()
    report = Pipeline(cfg, log=logs.append).check()
    r_run = next(r for r in report.results if r.check_name == "officialDqdRun")
    assert "Jane Doe" not in (r_run.error or "") and "not json" not in (r_run.error or "")
    assert '"clinic_visits"' not in (r_run.error or "")  # a source name is kept only through the profile
    assert any("profile.json could not be read" in m for m in logs)
    p.ws.profile_json.write_text(profile)

    cfg.quality.rscript = str(tmp_path / "no-such-rscript")  # R missing: no earlier run's file stays behind
    Pipeline(cfg, log=logs.append).check()
    assert not (p.ws.root / "dqd" / "rscript.log").exists()
    assert "not available" in (p.ws.root / "dqd" / "rscript.stderr").read_text()
    stuck = p.ws.root / "dqd" / "rscript.stderr"  # an earlier run's file that cannot be removed
    stuck.unlink()
    stuck.mkdir()
    logs.clear()
    assert Pipeline(cfg, log=logs.append).check().engine == "builtin"  # R missing: built-in checks, as before
    assert any("could not be cleared" in m for m in logs)
    cfg.quality.rscript = str(FAKE_R)
    logs.clear()
    assert Pipeline(cfg, log=logs.append).check().engine == "builtin"  # R present: no run, and no earlier error
    assert any("✗ R Achilles/DataQualityDashboard" in m and "could not be cleared" in m for m in logs), logs
    stuck.rmdir()

    monkeypatch.setenv("FAKE_R_MODE", "fatal")
    cfg.quality.require_r_dqd = False
    report = Pipeline(cfg, log=logs.append).check()
    assert not report.passed and any(b.startswith("cdmField.person.gender_concept_id") for b in report.blocking_failures)
    p.close()


def test_upgrade_notice_is_given_once(tmp_path, monkeypatch):
    """The first build of a project last built by an older version (its steps carry no kind) says
    once, in the log and the audit trail, what builds now do differently."""
    import yaml

    from omop_agent.config import ProjectConfig
    from omop_agent.etl import runner
    from omop_agent.models import ETLRunResult, TableLoadResult
    from omop_agent.workspace import Workspace

    cfg = ProjectConfig.model_validate({
        "name": "t", "workdir": str(tmp_path / "work"), "source": {"type": "csv", "path": str(tmp_path)},
        "target": {"url": "postgresql://unused"}, "llm": {"provider": "none"}})
    ws = Workspace(cfg.workdir)
    assert runner.upgrade_notice(ws) == []  # never built: nothing to announce
    old = ETLRunResult(started_at="2025-01-01T00:00:00Z",
                       steps=[TableLoadResult(target_table="person", step="person", rows_inserted=3)])
    ws.save_json(ws.etl_run_json, old)
    assert runner.upgrade_notice(ws) == list(runner.UPGRADE_BEHAVIOURS)

    def fake_run_etl(conn, schemas, spec, cfg, ws):
        new = ETLRunResult(started_at="2026-01-01T00:00:00Z", steps=[
            TableLoadResult(target_table="person", step="03_person", kind="insert", rows_inserted=3),
            TableLoadResult(target_table="drug_era", step="19_drug_era", kind="derived", blocking=False,
                            error="permission denied for table concept_ancestor")])
        ws.save_json(ws.etl_run_json, new)
        return new

    monkeypatch.setattr(runner, "run_etl", fake_run_etl)
    monkeypatch.setattr(Pipeline, "conn", property(lambda self: None))
    spec = ETLSpec.model_validate(yaml.safe_load((Path(__file__).parent / "fixtures" / "demo_etl_spec.yaml").read_text()))
    logs: list[str] = []
    p = Pipeline(cfg, log=logs.append)
    # `build --no-repair` with a spec the validator refuses builds nothing: the notice is kept for the
    # build that runs
    from omop_agent.pipeline import SpecInvalid

    def refused(self):
        raise SpecInvalid("etl_spec.yaml has 1 error(s)")

    monkeypatch.setattr(Pipeline, "validated_spec", refused)
    with pytest.raises(SpecInvalid):
        p.build()
    assert not [e for e in ws.read_audit() if e["event"] == "upgrade_notice"]
    assert not any("the first build of this project with the new version" in m for m in logs)
    assert runner.upgrade_notice(ws) == list(runner.UPGRADE_BEHAVIOURS)
    p.build(spec)
    notices = [e for e in ws.read_audit() if e["event"] == "upgrade_notice"]
    assert len(notices) == 1 and notices[0]["behaviours"] == list(runner.UPGRADE_BEHAVIOURS)
    assert notices[0]["notice"] == runner.UPGRADE_NOTICE
    assert sum("the first build of this project with the new version" in m for m in logs) == 1
    assert any(m.endswith("1 errors (1 in steps that do not block the build)") for m in logs)
    assert "  ✗ 19_drug_era (not blocking): permission denied for table concept_ancestor" in logs
    # a build by the new version is not an upgrade, and the notice is given once even when the old
    # result comes back (a build that failed before writing its own)
    assert runner.upgrade_notice(ws) == []
    ws.save_json(ws.etl_run_json, old)
    assert runner.upgrade_notice(ws) == []
    p.build(spec)
    assert len([e for e in ws.read_audit() if e["event"] == "upgrade_notice"]) == 1


@pytest.mark.parametrize("failing", [None, "mark", "audit"])
@pytest.mark.parametrize("error", ["refused", "stopped", "error"])
def test_a_refused_credential_or_a_stopped_tool_in_the_repair_marks_the_stage_failed(tmp_path, monkeypatch, error,
                                                                                    failing, caplog):
    """The repair runs outside the stage wrapper of build and check: a refused credential, a stopped
    tool or any other error there still marks the quality stage failed and audits it. For the first
    two the command line prints the message on one line and exits 1, without a traceback; any other
    error is raised as it is."""
    from types import SimpleNamespace

    import typer

    from omop_agent import cli
    from omop_agent.config import ProjectConfig
    from omop_agent.llm import LLMCredentialsRefused, ToolStopped
    from omop_agent.quality import repair

    exc = (LLMCredentialsRefused("the model server refused the credentials") if error == "refused"
           else ToolStopped("the database could not run the check of this edit (OperationalError)")
           if error == "stopped" else RuntimeError("the prepared statement could not be read back"))
    cfg = ProjectConfig.model_validate({"name": "x", "workdir": str(tmp_path / "w"),
                                        "source": {"type": "csv", "path": str(tmp_path)},
                                        "target": {"url": "postgresql://unused"},
                                        "llm": {"provider": "replay", "replay_dir": str(tmp_path)}})
    p = Pipeline(cfg, log=lambda _m: None)
    p._conn = SimpleNamespace(closed=False, close=lambda: None)  # no database: build and check are stubbed
    monkeypatch.setattr(p, "validated_spec", lambda: SimpleNamespace(table_mappings=[]))
    monkeypatch.setattr(p, "build", lambda spec: SimpleNamespace(ok=False))
    monkeypatch.setattr(p, "_score", lambda *a, **k: (0,))
    monkeypatch.setattr(p, "_privacy_gate", lambda: None)
    monkeypatch.setattr(p, "load_profile", lambda: None)  # the repair is stubbed: no source profile needed
    monkeypatch.setattr(p, "link_columns", lambda: {})
    monkeypatch.setattr("omop_agent.pipeline._BuildHistory", lambda: SimpleNamespace(add=lambda *a: None))

    def raises(*a, **k):
        raise exc

    monkeypatch.setattr(repair, "repair_spec", raises)
    printed: list[str] = []
    monkeypatch.setattr(cli.console, "print", lambda m, **k: printed.append(str(m)))
    monkeypatch.setattr(p, "close", lambda: None)
    if failing:  # recording the failure fails: the stop is still what the command reports
        real = getattr(p.ws, failing)

        def fails(*a, **k):
            if failing == "mark" or a[0] == "stage_failed":
                raise PermissionError(failing)
            return real(*a, **k)

        monkeypatch.setattr(p.ws, failing, fails)
    if error == "error":
        with pytest.raises(RuntimeError):
            with cli._exclusive(p):
                p.build_check_repair()
    else:
        with pytest.raises(typer.Exit) as e:
            with cli._exclusive(p):
                p.build_check_repair()
        assert e.value.exit_code == 1
        assert len(printed) == 1 and str(exc) in printed[0]
    if failing:
        assert any("could not be recorded (PermissionError)" in r.getMessage() for r in caplog.records)
        if failing == "mark":  # the audit is written apart from the stage mark
            assert [x for x in p.ws.read_audit() if x["event"] == "stage_failed"]
        return
    assert p.ws.stage_status("quality") == "failed"
    [event] = [x for x in p.ws.read_audit() if x["event"] == "stage_failed"]
    assert event["stage"] == "quality" and str(exc) in event["error"]
    info = p.ws.state()["stages"]["quality"]  # whether a model error failed it, and its type
    assert info["model_error"] is (error == "refused") and info["error_type"] == type(exc).__name__


def test_a_repair_check_that_takes_too_long_ends_the_repair_loop_and_the_run_goes_on(tmp_path, monkeypatch):
    """A repair check that the database cancels at its statement timeout ends the repair loop as a
    failed count does: the quality stage is not marked failed, nothing is raised, and the run's log
    says that the loop ended."""
    from types import SimpleNamespace

    from omop_agent.config import ProjectConfig
    from omop_agent.quality import repair

    cfg = ProjectConfig.model_validate({"name": "x", "workdir": str(tmp_path / "w"),
                                        "source": {"type": "csv", "path": str(tmp_path)},
                                        "target": {"url": "postgresql://unused"},
                                        "llm": {"provider": "replay", "replay_dir": str(tmp_path)}})
    logs: list[str] = []
    p = Pipeline(cfg, log=logs.append)
    p._conn = SimpleNamespace(closed=False, close=lambda: None)  # no database: build and check are stubbed
    monkeypatch.setattr(p, "validated_spec", lambda: SimpleNamespace(table_mappings=[]))
    monkeypatch.setattr(p, "build", lambda spec: SimpleNamespace(ok=False))
    monkeypatch.setattr(p, "_score", lambda *a, **k: (0,))
    monkeypatch.setattr(p, "_privacy_gate", lambda: None)
    monkeypatch.setattr(p, "load_profile", lambda: None)
    monkeypatch.setattr(p, "link_columns", lambda: {})
    monkeypatch.setattr("omop_agent.pipeline._BuildHistory", lambda: SimpleNamespace(add=lambda *a: None))
    calls: list[int] = []

    def times_out(*a, **k):
        calls.append(k["iteration"])
        raise repair.CheckTimedOut("QueryCanceled")

    monkeypatch.setattr(repair, "repair_spec", times_out)
    checked = SimpleNamespace(passed=False)
    monkeypatch.setattr(p, "check", lambda spec, etl: checked)  # the final check of the build that stands
    monkeypatch.setattr(p, "_refresh_vocab_evaluation", lambda spec: None)
    assert p.build_check_repair() is checked
    assert calls == [1]
    assert p.ws.stage_status("quality") != "failed"
    assert not [x for x in p.ws.read_audit() if x["event"] == "stage_failed"]
    assert any("took too long" in line and "repair loop" in line for line in logs), logs


def test_a_repair_stop_whose_log_line_cannot_be_written_still_lets_the_run_go_on(tmp_path, monkeypatch, caplog):
    """When the repair loop ends (RepairStopped) and the run's log cannot take the line that says so,
    the run still goes on: nothing is raised, the quality stage is not marked failed, and the module
    logger names the log's error."""
    from types import SimpleNamespace

    from omop_agent.config import ProjectConfig
    from omop_agent.quality import repair

    cfg = ProjectConfig.model_validate({"name": "x", "workdir": str(tmp_path / "w"),
                                        "source": {"type": "csv", "path": str(tmp_path)},
                                        "target": {"url": "postgresql://unused"},
                                        "llm": {"provider": "replay", "replay_dir": str(tmp_path)}})

    def log(line: str) -> None:
        if "repair loop ends" in line:
            raise OSError("the run log could not be written")

    p = Pipeline(cfg, log=log)
    p._conn = SimpleNamespace(closed=False, close=lambda: None)  # no database: build and check are stubbed
    monkeypatch.setattr(p, "validated_spec", lambda: SimpleNamespace(table_mappings=[]))
    monkeypatch.setattr(p, "build", lambda spec: SimpleNamespace(ok=False))
    monkeypatch.setattr(p, "_score", lambda *a, **k: (0,))
    monkeypatch.setattr(p, "_privacy_gate", lambda: None)
    monkeypatch.setattr(p, "load_profile", lambda: None)
    monkeypatch.setattr(p, "link_columns", lambda: {})
    monkeypatch.setattr("omop_agent.pipeline._BuildHistory", lambda: SimpleNamespace(add=lambda *a: None))

    def stops(*a, **k):
        raise repair.RepairStopped()

    monkeypatch.setattr(repair, "repair_spec", stops)
    checked = SimpleNamespace(passed=False)
    monkeypatch.setattr(p, "check", lambda spec, etl: checked)
    monkeypatch.setattr(p, "_refresh_vocab_evaluation", lambda spec: None)
    with caplog.at_level("ERROR"):
        assert p.build_check_repair() is checked
    assert p.ws.stage_status("quality") != "failed"
    assert not [x for x in p.ws.read_audit() if x["event"] == "stage_failed"]
    assert any("repair loop ends" in r.getMessage() and "OSError" in r.getMessage() for r in caplog.records), (
        [r.getMessage() for r in caplog.records])


def test_a_failed_stage_records_whether_a_model_error_failed_it(tmp_path):
    """A stage's failure says whether a model error failed it, found through the errors that caused
    the one raised (the design stage raises its own error from the model's), and that error's type;
    the shareable report shows a model error by that type only."""
    from omop_agent.config import ProjectConfig
    from omop_agent.design.designer import _need_llm
    from omop_agent.llm import LLMUnavailable
    from omop_agent.llm.replay import ReplayMissing

    cfg = ProjectConfig.model_validate({"name": "x", "workdir": str(tmp_path / "w"),
                                        "source": {"type": "csv", "path": str(tmp_path)},
                                        "target": {"url": "postgresql://unused"},
                                        "llm": {"provider": "replay", "replay_dir": str(tmp_path)}})
    p = Pipeline(cfg, log=lambda _m: None)

    def raises(error: BaseException):
        def fn():
            try:
                raise error
            except LLMUnavailable as e:
                raise _need_llm(e) from e
        return fn

    for stage, error, model, kind in (("design", LLMUnavailable("server down"), True, "LLMUnavailable"),
                                      ("annotate", ReplayMissing("no recording"), True, "ReplayMissing"),
                                      ("build", RuntimeError("a database error"), False, "RuntimeError")):
        with pytest.raises(RuntimeError):
            p._run_stage(stage, raises(error))
        info = p.ws.state()["stages"][stage]
        assert info["status"] == "failed" and info["error"]
        assert info["model_error"] is model and info["error_type"] == kind, info


def test_a_model_error_anywhere_among_the_causes_counts_and_an_unreadable_chain_fails_closed():
    """Whether a model error failed a stage is decided from every error behind the one raised: its
    cause and its context, each followed to the end, and the errors a group holds. When part of the
    chain cannot be read and no model error is found in the rest, the error counts as a model error,
    so the shareable report shows it by type only."""
    from omop_agent.llm import LLMError
    from omop_agent.pipeline import _error_kind

    def raised_from_another_while_handling_a_model_error() -> BaseException:
        try:
            raise LLMError("the model server answered HTTP 400")
        except LLMError:
            try:
                raise RuntimeError("wrapped") from ValueError("another")
            except RuntimeError as e:
                return e

    class Group(Exception):  # the shape of an ExceptionGroup, on every supported Python
        def __init__(self, errors):
            super().__init__("several")
            self.exceptions = tuple(errors)

    a, b = RuntimeError("a"), RuntimeError("b")
    a.__context__, b.__context__ = b, a

    class Unreadable(Exception):
        @property
        def __cause__(self):
            raise AttributeError("no cause")

    cases = [
        (raised_from_another_while_handling_a_model_error(), {"error_type": "LLMError", "model_error": True}),
        (Group([ValueError("v"), LLMError("m")]), {"error_type": "LLMError", "model_error": True}),
        (a, {"error_type": "RuntimeError", "model_error": False}),
        (RuntimeError("a database error"), {"error_type": "RuntimeError", "model_error": False}),
    ]
    for error, expected in cases:
        assert _error_kind(error) == expected, (error, _error_kind(error))
    assert _error_kind(Unreadable("x"))["model_error"] is True

    class BadGroup(Exception):  # its list of errors cannot be read
        @property
        def exceptions(self):
            raise RuntimeError("unreadable")

    class TypoGroup(Exception):
        @property
        def exceptions(self):
            return self.excepions  # an AttributeError from inside the property

    behind = BadGroup("x")
    behind.__cause__ = LLMError("m")
    assert _error_kind(behind) == {"error_type": "LLMError", "model_error": True}  # found past the bad node
    assert _error_kind(BadGroup("x")) == {"error_type": "BadGroup", "model_error": True}
    assert _error_kind(TypoGroup("x")) == {"error_type": "TypoGroup", "model_error": True}
    held = Group([])
    held.exceptions = {LLMError("m")}  # a set, not a tuple
    assert _error_kind(held) == {"error_type": "LLMError", "model_error": True}

    class Raising(list):
        def __iter__(self):
            raise RuntimeError("unreadable members")

    class NoClass(Exception):
        @property
        def __class__(self):
            raise RuntimeError("unreadable type")

    odd = Group([])
    odd.exceptions = Raising()  # the walk itself fails
    other = Group([])
    other.exceptions = {"k": LLMError("m")}  # held in a container the walk does not read
    for error in (odd, NoClass("x"), other):
        assert _error_kind(error)["model_error"] is True, error
