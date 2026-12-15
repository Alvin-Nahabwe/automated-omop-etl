"""The design review gate refuses a spec the validator finds errors in, whoever the approver is.

A run that passes the gate with such a spec fails later, in the mapping stage, with a traceback
(``collect_terms`` reading source codes through the broken SQL). The gate re-validates the spec
as it is on disk when it is reached, so a hand edit that fixes the error lets the run continue
and one that introduces an error stops it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import pytest
import yaml
from typer.testing import CliRunner

from omop_agent.approvals import gate_state, record_approval, recorded_approver
from omop_agent.cli import app
from omop_agent.config import ProjectConfig, load_config
from omop_agent.db import connect, execute, qi
from omop_agent.demo import create_demo_project
from omop_agent.design.validate import SpecIssue
from omop_agent.models import SourceProfile
from omop_agent.pipeline import Pipeline, SpecInvalid, auto_approve
from omop_agent.workspace import Workspace

DB_URL = os.environ.get("OMOP_AGENT_TEST_DB_URL")
SPEC = Path(__file__).parent / "fixtures" / "demo_etl_spec.yaml"
# An error only the EXPLAIN finds (the column exists; text = integer has no operator), like the
# one seen in a live run ("EXPLAIN failed: column ... does not exist"): the mapping stage reads
# the measurement codes through the same WHERE and fails on it.
BROKEN_WHERE = "r.test = 1"


def _break(ws: Workspace) -> str:
    """Give the measurement mapping a WHERE the database refuses; return the original text."""
    text = ws.spec_yaml.read_text()
    spec = yaml.safe_load(text)
    next(m for m in spec["table_mappings"] if m["target_table"] == "measurement")["where"] = BROKEN_WHERE
    ws.spec_yaml.write_text(yaml.safe_dump(spec, sort_keys=False))
    return text


class Spy:
    """An approver that says yes and remembers that it was asked."""

    def __init__(self, mode: str):
        self.mode = mode
        self.calls: list[str] = []

    def __call__(self, stage: str, message: str, paths: list[str]) -> bool:
        self.calls.append(stage)
        return True


@pytest.fixture
def designed(tmp_path):
    """A demo project (offline replay) taken through the design stage: (config path, prefix)."""
    prefix = f"t{uuid.uuid4().hex[:8]}gate"
    cfg_path = create_demo_project(tmp_path / "projects" / "demo", DB_URL, provider="replay", schema_prefix=prefix)  # type: ignore[arg-type]
    p = Pipeline(load_config(cfg_path), log=lambda m: None)
    p.stage_and_profile()
    p.annotate()
    p.load_vocabulary()
    p.design()
    p.close()
    yield cfg_path
    conn = connect(DB_URL, autocommit=True)  # type: ignore[arg-type]
    for s in ("cdm", "vocab", "src", "etl", "results"):
        execute(conn, f"DROP SCHEMA IF EXISTS {qi(f'{prefix}_{s}')} CASCADE")
    conn.close()


@pytest.mark.postgres
def test_run_yes_stops_at_the_design_gate_and_continues_once_the_spec_is_fixed(designed):
    cfg = load_config(designed)
    ws = Workspace(cfg.workdir)
    original = _break(ws)
    runner = CliRunner()

    r = runner.invoke(app, ["run", "--yes", "-c", str(designed)])
    assert r.exit_code == 1, r.output
    assert "Traceback" not in r.output and not isinstance(r.exception, ValueError)
    assert "--redesign" in r.output and "etl_spec.yaml" in r.output
    assert "measurement" in r.output and "operator does not exist" in r.output
    assert ws.stage_status("design") == "failed"
    assert ws.stage_status("vocab_map") is None  # the mapping stage was never reached
    issues = json.loads((ws.root / "design_issues.json").read_text())  # the page shows the current issues
    assert any(i["severity"] == "error" and i["target_table"] == "measurement" for i in issues)
    assert [e for e in ws.read_audit() if e["event"] == "design_blocked"]

    ws.spec_yaml.write_text(original)  # the operator fixes the YAML by hand
    r = runner.invoke(app, ["run", "--yes", "-c", str(designed)])
    assert r.exit_code == 0, r.output
    assert "PASSED" in r.output
    assert ws.stage_status("design") == "done"


@pytest.mark.postgres
def test_a_fresh_draft_with_errors_stops_at_the_gate(designed, monkeypatch):
    """The live case: the model drafts a spec with an error (its design_issues.json says nothing of
    it here), and `design`, `run --yes --redesign` and a following `run --yes` all stop at the gate;
    the plain run does not redraft."""
    from omop_agent.design import designer

    cfg = load_config(designed)
    ws = Workspace(cfg.workdir)
    real, calls = designer.design_etl, []

    def draft(*args, **kwargs):
        calls.append(1)
        spec = real(*args, **kwargs)  # the recorded draft, saved with its own (clean) issues
        _break(ws)
        return spec

    monkeypatch.setattr(designer, "design_etl", draft)
    runner = CliRunner()
    for argv, n in ((["design"], 1), (["run", "--yes", "--redesign"], 2), (["run", "--yes"], 2)):
        r = runner.invoke(app, [*argv, "-c", str(designed)])
        assert r.exit_code == 1, (argv, r.output)
        assert "Traceback" not in r.output and "operator does not exist" in r.output and "--redesign" in r.output
        assert len(calls) == n, argv  # the plain run keeps the draft: it does not redraft
        assert ws.stage_status("design") == "failed" and ws.stage_status("vocab_map") is None
        # the stage state (project page, report) carries no validator text
        assert "operator" not in ws.state()["stages"]["design"]["error"]


@pytest.mark.postgres
def test_no_approver_passes_a_design_with_errors(designed):
    cfg = load_config(designed)
    ws = Workspace(cfg.workdir)
    original = _break(ws)
    record_approval(ws, "design", "rita")  # an approval recorded for the broken spec itself
    assert gate_state(ws, "design").current

    spies = [Spy("interactive"), Spy("stage"), Spy("custom")]
    for approver in [auto_approve, recorded_approver(ws), *spies]:
        p = Pipeline(cfg, approver=approver, log=lambda m: None)
        with pytest.raises(SpecInvalid, match="operator does not exist"):
            p.design(redraft=False)
        p.close()
        assert ws.stage_status("design") == "failed"
    assert all(not s.calls for s in spies)  # nobody was even asked

    r = CliRunner().invoke(app, ["approve", "design", "--by", "rita", "-c", str(designed)])
    assert r.exit_code == 1 and "Traceback" not in r.output and "operator does not exist" in r.output

    ws.spec_yaml.write_text(original)
    assert not gate_state(ws, "design").current  # the fixed spec is a new one: it needs its own review
    p = Pipeline(cfg, approver=recorded_approver(ws), log=lambda m: None)
    with pytest.raises(Exception, match="Waiting for a reviewer"):
        p.design(redraft=False)
    r = CliRunner().invoke(app, ["approve", "design", "--by", "rita", "-c", str(designed)])
    assert r.exit_code == 0, r.output
    spy = Spy("recorded")
    p = Pipeline(cfg, approver=spy, log=lambda m: None)
    p.design(redraft=False)
    p.close()
    assert spy.calls == ["design"] and ws.stage_status("design") == "done"
    # the demo spec has a warning (a concept field without a target domain): warnings do not block
    issues = json.loads((ws.root / "design_issues.json").read_text())
    assert issues and {i["severity"] for i in issues} == {"warning"}


def _offline(tmp_path) -> ProjectConfig:
    cfg = ProjectConfig.model_validate({
        "name": "t", "workdir": str(tmp_path / "work"), "source": {"type": "csv", "path": str(tmp_path)},
        "target": {"url": "postgresql://nobody@127.0.0.1:1/none?connect_timeout=2"}, "llm": {"provider": "none"}})
    ws = Workspace(cfg.workdir)
    shutil.copy(SPEC, ws.spec_yaml)
    # a profiled source, without identifier columns: the gate refuses a source never profiled
    ws.save_json(ws.profile_json, SourceProfile(source_type="csv", generated_at=datetime.now(timezone.utc),
                                                min_cell_count=5, tables=[]))
    return cfg


def test_a_design_that_cannot_be_checked_does_not_pass(tmp_path):
    """Fail closed: with the database out of reach, or a spec file that does not load, the gate
    stops without asking the approver."""
    cfg = _offline(tmp_path)
    spy = Spy("skip")
    with pytest.raises(SpecInvalid, match="could not be checked"):
        Pipeline(cfg, approver=spy, log=lambda m: None).design(redraft=False)
    assert not spy.calls and Workspace(cfg.workdir).stage_status("design") == "failed"

    Workspace(cfg.workdir).spec_yaml.write_text("table_mappings: [\n")
    with pytest.raises(SpecInvalid, match="etl_spec.yaml"):
        Pipeline(cfg, approver=spy, log=lambda m: None).design(redraft=False)
    assert not spy.calls


def test_a_source_never_profiled_does_not_pass(tmp_path, monkeypatch):
    """Without work/profile.json the validator cannot tell which columns identify people, so the
    check that keeps them out of the CDM would pass a spec loading names: the gate refuses instead,
    whatever the validator says, and asks nobody."""
    from omop_agent.design import gate

    cfg = _offline(tmp_path)
    Workspace(cfg.workdir).profile_json.unlink()
    monkeypatch.setattr(gate, "validate_spec", lambda *a, **k: [])
    spy = Spy("skip")
    with pytest.raises(SpecInvalid, match="has not been profiled .* run `omop-agent profile` first"):
        Pipeline(cfg, approver=spy, log=lambda m: None).design(redraft=False)
    assert not spy.calls


@pytest.mark.parametrize(
    "issues, passes",
    [
        ([SpecIssue(severity="warning", target_table="death", message="concept_map without target_domain")], True),
        ([], True),
        ([SpecIssue(severity="warning", message="could not EXPLAIN the spec: permission denied for schema x")], False),
        ([SpecIssue(severity="error", target_table="person", message="unknown field")], False),
        (psycopg.OperationalError("server closed the connection unexpectedly"), False),
    ],
)
def test_warnings_pass_and_errors_or_an_incomplete_check_do_not(tmp_path, monkeypatch, issues, passes):
    _with_issues(tmp_path, monkeypatch, issues, passes)


# ---- the web app ---------------------------------------------------------------------


def _web(projects: Path, data: Path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from omop_agent.web.app import create_app
    from omop_agent.web.users import UserStore

    users = UserStore(data)
    users.add("rita", "reviewer-password", "reviewer")
    users.add("vera", "viewer-password", "viewer")
    return TestClient(create_app(projects, data, secret_key="Zq7" + "abcdefghij" * 4))


def _csrf(client, path: str = "/login") -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).text).group(1)


def _login(client, name: str) -> None:
    client.post("/login", data={"username": name, "password": f"{'reviewer' if name == 'rita' else 'viewer'}-password",
                                "csrf_token": _csrf(client), "next": "/"})


def _approve(client) -> tuple[int, str]:
    page = client.get("/p/demo/spec").text
    digest = re.search(r'name="expected_digest" value="([^"]+)"', page).group(1)
    r = client.post("/p/demo/spec/approve", data={"csrf_token": _csrf(client, "/p/demo/spec"), "expected_digest": digest})
    return r.status_code, r.text


@pytest.mark.postgres
def test_web_approval_is_refused_while_the_spec_has_errors(designed, tmp_path):
    cfg = load_config(designed)
    ws = Workspace(cfg.workdir)
    client = _web(designed.parent.parent, tmp_path / "data")
    original = _break(ws)

    _login(client, "rita")
    status, text = _approve(client)
    assert status == 200 and "cannot be approved" in text and "operator does not exist" in text
    assert gate_state(ws, "design").approval is None

    # the role and CSRF checks are unchanged
    digest = re.search(r'name="expected_digest" value="([^"]+)"', client.get("/p/demo/spec").text).group(1)
    r = client.post("/p/demo/spec/approve", data={"expected_digest": digest})
    assert r.status_code == 403
    viewer = _web(designed.parent.parent, tmp_path / "data2")
    _login(viewer, "vera")
    r = viewer.post("/p/demo/spec/approve", data={"csrf_token": _csrf(viewer, "/p/demo/spec"), "expected_digest": digest})
    assert r.status_code == 403
    assert gate_state(ws, "design").approval is None

    ws.spec_yaml.write_text(original)  # fixed by hand on the server
    status, text = _approve(client)
    assert status == 200 and "ETL design approved." in text
    assert gate_state(ws, "design").current


@pytest.mark.postgres
def test_a_run_started_from_the_web_app_stops_at_the_gate(designed):
    """The web app's worker (a separate process, recorded approvals): an approval recorded for the
    broken spec does not let it through, and the run ends 'failed' with what to do."""
    import time

    from omop_agent.web.jobs import FINISHED, JobStore

    ws = Workspace(load_config(designed).workdir)
    _break(ws)
    record_approval(ws, "design", "rita")
    store = JobStore(ws)
    job = store.start("continue", "olive", designed)
    deadline = time.time() + 300
    while store.get(job.id).status not in FINISHED and time.time() < deadline:
        time.sleep(0.5)
    job = store.get(job.id)
    assert job.status == "failed", job
    assert job.message.startswith("The ETL spec has errors: The ETL design cannot pass its review: edit etl_spec.yaml")
    assert ws.stage_status("design") == "failed" and ws.stage_status("vocab_map") is None


def test_web_approval_is_refused_when_the_design_cannot_be_checked(tmp_path):
    """The database is out of reach: the design is not approved (fail closed)."""
    projects = tmp_path / "projects"
    d = projects / "demo"
    d.mkdir(parents=True)
    (d / "omop_agent.yaml").write_text(
        'name: T\nworkdir: ./work\nsource: {type: csv, path: ./data}\n'
        'target: {url: "postgresql://nobody@127.0.0.1:1/none"}\nllm: {provider: none}\n'
    )
    ws = Workspace(d / "work")
    shutil.copy(SPEC, ws.spec_yaml)
    client = _web(projects, tmp_path / "data")
    _login(client, "rita")
    status, text = _approve(client)
    assert status == 200 and "could not be checked" in text
    assert gate_state(ws, "design").approval is None


# ---- review fixes ----------------------------------------------------------------------


def _good_edit(ws: Workspace) -> None:
    """A valid change that changes the approval digest (a mapping's rationale)."""
    spec = yaml.safe_load(ws.spec_yaml.read_text())
    m = next(m for m in spec["table_mappings"] if m["target_table"] == "measurement")
    m["rationale"] = (m.get("rationale") or "") + " (edited)"
    ws.spec_yaml.write_text(yaml.safe_dump(spec, sort_keys=False))


def _open(opened: list):
    """A connection factory for check_design whose connections the test closes."""

    def open_conn():
        opened.append(connect(DB_URL))  # type: ignore[arg-type]
        return opened[-1]

    return open_conn


@pytest.mark.postgres
def test_a_spec_edited_during_the_terminal_prompt_is_not_approved(designed, monkeypatch):
    """F1: the reviewer edits etl_spec.yaml while `omop-agent run` waits at the prompt and answers
    yes. The broken spec is not approved and the mapping stage never reads it."""
    import typer

    ws = Workspace(load_config(designed).workdir)

    def confirm(*args, **kwargs):
        _break(ws)
        return True

    monkeypatch.setattr(typer, "confirm", confirm)
    r = CliRunner().invoke(app, ["run", "-c", str(designed)])
    assert r.exit_code == 2, r.output  # stopped for review
    assert "Traceback" not in r.output and not isinstance(r.exception, ValueError)
    assert "changed while" in r.output
    assert gate_state(ws, "design").approval is None and ws.stage_status("vocab_map") is None
    monkeypatch.undo()
    r = CliRunner().invoke(app, ["run", "--yes", "-c", str(designed)])  # the next run finds the error
    assert r.exit_code == 1 and "operator does not exist" in r.output


@pytest.mark.postgres
def test_the_gate_checks_a_spec_changed_during_review_again(designed):
    """F1, other approvers: a change made while the approver was asked is checked again before the
    run goes on; a spec that keeps changing stops the run."""
    cfg = load_config(designed)
    ws = Workspace(cfg.workdir)
    good = ws.spec_yaml.read_text()
    calls: list[int] = []

    def breaks(stage, message, paths):
        calls.append(1)
        if len(calls) == 1:
            _break(ws)
        return True

    with pytest.raises(SpecInvalid, match="operator does not exist"):
        Pipeline(cfg, approver=breaks, log=lambda m: None).design(redraft=False)
    assert len(calls) == 1 and ws.stage_status("design") == "failed"
    assert ws.state()["stages"]["design"]["model_error"] is False  # a fixed text: the shareable report shows it

    ws.spec_yaml.write_text(good)
    calls.clear()

    def edits_once(stage, message, paths):
        calls.append(1)
        if len(calls) == 1:
            _good_edit(ws)
        return True

    Pipeline(cfg, approver=edits_once, log=lambda m: None).design(redraft=False)
    assert len(calls) == 2 and ws.stage_status("design") == "done"  # asked again about the new spec

    def keeps_editing(stage, message, paths):
        _good_edit(ws)
        return True

    with pytest.raises(SpecInvalid, match="changed during review"):
        Pipeline(cfg, approver=keeps_editing, log=lambda m: None).design(redraft=False)
    # a fixed text of this program's, not a model error's: the shareable report keeps it
    assert ws.state()["stages"]["design"]["model_error"] is False


@pytest.mark.postgres
def test_approvals_are_refused_while_a_run_is_in_progress(designed, tmp_path):
    """F2: the check does not run beside a pipeline run (it could make the run fail on a deadlock)."""
    from omop_agent.runlock import run_lock
    from omop_agent.web.jobs import JobStore

    ws = Workspace(load_config(designed).workdir)
    client = _web(designed.parent.parent, tmp_path / "data")
    _login(client, "rita")
    with run_lock(ws, "test run"):
        _, text = _approve(client)
        assert "in progress" in text and gate_state(ws, "design").approval is None
        r = CliRunner().invoke(app, ["approve", "design", "--by", "rita", "-c", str(designed)])
        assert r.exit_code == 3 and "in progress" in r.output and gate_state(ws, "design").approval is None
    store = JobStore(ws)
    job = store.start("continue", "olive", designed, command=["python3", "-c", "import time; time.sleep(30)"])
    try:
        _, text = _approve(client)
        assert "in progress" in text and gate_state(ws, "design").approval is None
        r = CliRunner().invoke(app, ["approve", "design", "--by", "rita", "-c", str(designed)])
        assert r.exit_code == 3 and "in progress" in r.output and gate_state(ws, "design").approval is None
    finally:
        job = store.get(job.id)
        if job.pid:
            os.kill(job.pid, 9)
        store.save(job.model_copy(update={"status": "cancelled"}))
    _, text = _approve(client)  # no run: approved
    assert "ETL design approved." in text and gate_state(ws, "design").current


@pytest.mark.postgres
@pytest.mark.parametrize("locked", ["src.lab_results", "vocab.concept"])
def test_the_check_stops_at_the_first_lock_wait(designed, monkeypatch, locked):
    """F2/N3: a table another session holds makes the check stop at the first lock wait that times
    out, with one blocking "busy" problem: it does not go on waiting, statement after statement."""
    import time

    from omop_agent.db import Schemas
    from omop_agent.design import gate, validate

    cfg = load_config(designed)
    schemas = Schemas.from_config(cfg.target)
    explained: list[str] = []
    real = validate._explain

    def spy(conn, sql):
        try:
            error = real(conn, sql)
        except psycopg.errors.LockNotAvailable:
            explained.append("lock")
            raise
        explained.append("lock" if error and "lock timeout" in error else "ok")
        return error

    monkeypatch.setattr(validate, "_explain", spy)
    schema, table = locked.split(".")
    holder = connect(DB_URL)  # type: ignore[arg-type]
    execute(holder, f"LOCK TABLE {getattr(schemas, schema)}.{table} IN ACCESS EXCLUSIVE MODE")
    opened: list = []
    try:
        t = time.time()
        check = gate.check_design(cfg, Workspace(cfg.workdir), schemas, _open(opened))
        took = time.time() - t
    finally:
        holder.rollback()
        holder.close()
        for c in opened:
            c.close()
    assert len(check.blocking) == 1 and "busy" in check.blocking[0].message, check.blocking
    assert explained.count("lock") <= 1 and explained[-1:] in ([], ["lock"]), explained  # nothing after it
    assert took < gate.LOCK_TIMEOUT_MS / 1000 * 2 + 2, took  # one wait, not one per statement


def _rewrite_during_check(monkeypatch, ws: Workspace, text: str) -> None:
    """While the validator runs, etl_spec.yaml is rewritten to ``text``."""
    from omop_agent.design import gate

    real = gate.validate_spec

    def validate(*args, **kwargs):
        out = real(*args, **kwargs)
        ws.spec_yaml.write_text(text)
        return out

    monkeypatch.setattr(gate, "validate_spec", validate)


@pytest.mark.postgres
def test_web_approval_records_only_the_spec_it_checked(designed, tmp_path, monkeypatch):
    """F4 (web): the page showed a broken spec; it was fixed before the check and broken again
    during it. The broken spec is not approved."""
    ws = Workspace(load_config(designed).workdir)
    client = _web(designed.parent.parent, tmp_path / "data")
    _login(client, "rita")
    good = ws.spec_yaml.read_text()
    _break(ws)
    broken = ws.spec_yaml.read_text()
    page = client.get("/p/demo/spec").text
    digest = re.search(r'name="expected_digest" value="([^"]+)"', page).group(1)  # of the broken spec
    ws.spec_yaml.write_text(good)
    _rewrite_during_check(monkeypatch, ws, broken)
    client.post("/p/demo/spec/approve", data={"csrf_token": _csrf(client, "/p/demo/spec"), "expected_digest": digest})
    assert gate_state(ws, "design").approval is None


@pytest.mark.postgres
def test_web_approval_is_of_the_spec_the_reviewer_saw(designed, tmp_path):
    """F4 (web): the spec was edited (without errors) after the reviewer opened the page; the
    edit the reviewer did not see is not approved."""
    ws = Workspace(load_config(designed).workdir)
    client = _web(designed.parent.parent, tmp_path / "data")
    _login(client, "rita")
    page = client.get("/p/demo/spec").text
    digest = re.search(r'name="expected_digest" value="([^"]+)"', page).group(1)
    _good_edit(ws)
    r = client.post("/p/demo/spec/approve", data={"csrf_token": _csrf(client, "/p/demo/spec"), "expected_digest": digest})
    assert "changed after you opened the page" in r.text
    assert gate_state(ws, "design").approval is None


@pytest.mark.postgres
def test_cli_approval_records_only_the_spec_it_checked(designed, monkeypatch):
    """F4 (command line): the spec is broken while it is being checked; it is not approved."""
    ws = Workspace(load_config(designed).workdir)
    good = ws.spec_yaml.read_text()
    _break(ws)
    broken = ws.spec_yaml.read_text()
    ws.spec_yaml.write_text(good)
    _rewrite_during_check(monkeypatch, ws, broken)
    r = CliRunner().invoke(app, ["approve", "design", "--by", "rita", "-c", str(designed)])
    assert r.exit_code == 1 and "Traceback" not in r.output, r.output
    assert gate_state(ws, "design").approval is None


@pytest.mark.postgres
def test_an_unsafe_key_is_never_sent_to_explain(designed, monkeypatch):
    """F5: a key expression sqlguard refuses is reported, and no statement built from it reaches
    the database, not even under EXPLAIN."""
    from omop_agent.db import Schemas
    from omop_agent.design import gate, validate

    cfg = load_config(designed)
    ws = Workspace(cfg.workdir)
    spec = yaml.safe_load(ws.spec_yaml.read_text())
    spec["person_key"]["expression"] = f"({spec['person_key']['expression']}) || pg_read_file('/etc/hostname')"
    ws.spec_yaml.write_text(yaml.safe_dump(spec, sort_keys=False))
    seen: list[str] = []
    real = validate._explain
    monkeypatch.setattr(validate, "_explain", lambda conn, sql: (seen.append(sql), real(conn, sql))[1])
    opened: list = []
    try:
        check = gate.check_design(cfg, ws, Schemas.from_config(cfg.target), _open(opened))
    finally:
        for c in opened:
            c.close()
    assert not check.ok and any("pg_read_file" in i.message for i in check.blocking)
    assert seen and not [s for s in seen if "pg_read_file" in s]


def _with_issues(tmp_path, monkeypatch, issues, passes: bool):
    """design(redraft=False) on an offline project whose validator returns ``issues`` (or raises
    them): passes and asks the approver, or raises SpecInvalid without asking (returned)."""
    from omop_agent.design import gate

    cfg = _offline(tmp_path)

    def validate(*args, **kwargs):
        if isinstance(issues, Exception):
            raise issues
        return issues

    class Conn:  # stands in for the database connection the validator would use
        closed = False

        def rollback(self) -> None:
            pass

        def execute(self, *args, **kwargs) -> None:
            pass

    monkeypatch.setattr(gate, "validate_spec", validate)
    monkeypatch.setattr(Pipeline, "conn", property(lambda self: Conn()))
    spy = Spy("skip")
    p = Pipeline(cfg, approver=spy, log=lambda m: None)
    if passes:
        p.design(redraft=False)
        assert spy.calls == ["design"]
        return None
    with pytest.raises(SpecInvalid) as e:
        p.design(redraft=False)
    assert not spy.calls and Workspace(cfg.workdir).stage_status("design") == "failed"
    return e.value


@pytest.mark.parametrize("name", ["CONCEPTS_UNCHECKED", "VOCABULARIES_UNCHECKED"])
def test_a_concept_check_that_could_not_run_blocks(tmp_path, monkeypatch, name):
    """F6: the validator's 'could not check concept ids / vocabularies' warnings block."""
    from omop_agent.design import validate

    prefix = getattr(validate, name)
    _with_issues(tmp_path, monkeypatch,
                 [SpecIssue(severity="warning", target_table="person", message=f"{prefix}: connection lost")], passes=False)


def test_any_failure_of_the_check_blocks_without_a_traceback(tmp_path, monkeypatch):
    """F7: a spec that is not UTF-8, and any exception from the validator, block (the stage is
    marked failed; only the exception's type is reported)."""
    cfg = _offline(tmp_path)
    ws = Workspace(cfg.workdir)
    ws.spec_yaml.write_bytes(b"\xff\xfe not utf-8")
    spy = Spy("skip")
    with pytest.raises(SpecInvalid, match="cannot be read"):
        Pipeline(cfg, approver=spy, log=lambda m: None).design(redraft=False)
    assert not spy.calls and ws.stage_status("design") == "failed"

    err = _with_issues(tmp_path / "b", monkeypatch, RuntimeError("secret detail 42"), passes=False)
    assert "RuntimeError" in str(err) and "secret detail" not in str(err)


@pytest.mark.postgres
def test_map_stops_on_a_spec_with_errors(designed):
    """Deferred row 2: `omop-agent map` on its own checks the spec too, and stops without a traceback."""
    ws = Workspace(load_config(designed).workdir)
    _break(ws)
    r = CliRunner().invoke(app, ["map", "-c", str(designed)])
    assert r.exit_code == 1, r.output
    assert "Traceback" not in r.output and not isinstance(r.exception, ValueError)
    assert "operator does not exist" in r.output and ws.stage_status("vocab_map") is None


def test_build_prints_a_spec_error_without_markup_trouble(tmp_path, monkeypatch):
    """Deferred row 3: a message holding text rich reads as markup is printed as it is."""
    cfg = _offline(tmp_path)
    cfg_path = tmp_path / "omop_agent.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")))

    def refused(self):
        raise SpecInvalid("etl_spec.yaml has 1 error(s):\n- ERROR person: bad [/x] close")

    monkeypatch.setattr(Pipeline, "build_check_repair", refused)
    r = CliRunner().invoke(app, ["build", "-c", str(cfg_path)])
    assert r.exit_code == 1 and "bad [/x] close" in r.output, r.output


# ---- second review ---------------------------------------------------------------------


def test_a_failure_of_the_check_keeps_its_traceback(tmp_path, monkeypatch, capsys):
    """N1: the operator sees only the exception's type, but the traceback is kept for whoever has
    to find the cause: on stderr and in the audit log (not on the web app's audit page)."""
    from omop_agent.web.app import AUDIT_HIDDEN

    err = _with_issues(tmp_path, monkeypatch, RuntimeError("secret detail 42"), passes=False)
    assert "RuntimeError" in str(err) and "secret detail" not in str(err)
    events = [e for e in Workspace(tmp_path / "work").read_audit() if e["event"] == "design_check_failed"]
    assert len(events) == 1 and events[0]["error_type"] == "RuntimeError"
    assert "test_design_gate.py" in events[0]["traceback"] and "RuntimeError: secret detail 42" in events[0]["traceback"]
    assert "RuntimeError: secret detail 42" in capsys.readouterr().err
    assert "traceback" in AUDIT_HIDDEN


@pytest.mark.postgres
def test_a_failure_of_the_check_keeps_the_sql_out_of_stderr(tmp_path, monkeypatch, capsys):
    """In a web run stderr is the job log, which the project's viewers read: a database error behind
    the failure is printed with short_error, without the statement excerpt; the audit log, which the
    web app does not show, keeps the full traceback for whoever has to find the cause."""
    from conftest import SQL_LITERAL, real_sql_error

    def chained():
        try:
            raise real_sql_error()
        except Exception as e:
            raise RuntimeError("the check failed") from e

    try:
        chained()
    except RuntimeError as e:
        failure = e
    _with_issues(tmp_path, monkeypatch, failure, passes=False)
    err = capsys.readouterr().err
    assert SQL_LITERAL not in err and "LINE 1" not in err and "no_such_column" in err, err
    assert "RuntimeError: the check failed" in err, err
    events = [e for e in Workspace(tmp_path / "work").read_audit() if e["event"] == "design_check_failed"]
    assert SQL_LITERAL in events[0]["traceback"]


@pytest.mark.postgres
def test_a_run_checks_the_design_once(designed, monkeypatch):
    """N2: run_all checks the spec at the design gate and maps the spec it checked: one check, one
    design_issues.json, its warnings logged once by the design and mapping stages (`omop-agent map` on
    its own still checks, see test_map_stops_on_a_spec_with_errors). The build's own validation
    (Pipeline.validated_spec) runs after the mapping and logs the warnings again: docs/deferred.md."""
    from omop_agent import pipeline as pipeline_module
    from omop_agent.design import gate

    checks: list[int] = []
    real_check = gate.check_design
    monkeypatch.setattr(gate, "check_design", lambda *a, **k: (checks.append(1), real_check(*a, **k))[1])
    writes: list[str] = []
    real_write = pipeline_module.atomic_write_text
    monkeypatch.setattr(pipeline_module, "atomic_write_text",
                        lambda path, text: (writes.append(Path(path).name), real_write(path, text))[1])
    logs: list[str] = []
    report = Pipeline(load_config(designed), log=logs.append).run_all()
    assert report.passed
    assert len(checks) == 1 and writes.count("design_issues.json") == 1
    # the design and mapping stages: up to the mapping's last line, before the build validates again
    upto_map = logs[:next(i for i, m in enumerate(logs) if "source_to_concept_map" in m and m.startswith("  wrote")) + 1]
    assert any(m.startswith("▶ vocab_map") for m in upto_map)
    assert sum("concept_map without target_domain" in m for m in upto_map) == 1, upto_map


@pytest.mark.postgres
def test_a_lock_wait_outside_the_gate_is_reported_without_a_traceback(designed, monkeypatch):
    """N1 R1: a lock_timeout set for the role or the server (not by the gate) makes the build's own
    validation stop at a lock wait; the command says it is not a spec problem and exits 1."""
    from omop_agent.db import Schemas

    schemas = Schemas.from_config(load_config(designed).target)
    holder = connect(DB_URL)  # type: ignore[arg-type]
    execute(holder, f"LOCK TABLE {schemas.src}.lab_results IN ACCESS EXCLUSIVE MODE")
    monkeypatch.setenv("PGOPTIONS", "-c lock_timeout=500")  # as ALTER ROLE ... SET lock_timeout would
    try:
        r = CliRunner().invoke(app, ["build", "-c", str(designed)])
    finally:
        holder.rollback()
        holder.close()
    assert r.exit_code == 1, (r.output, r.exception)
    assert isinstance(r.exception, SystemExit) and "Traceback" not in r.output
    out = " ".join(r.output.split())  # the console wraps long lines
    assert "lock_timeout" in out and "not a problem of the ETL spec" in out
    assert "canceling statement due to lock timeout" in out  # the server's own error, beside the hint


@pytest.mark.postgres
def test_a_failed_stage_keeps_the_sql_out_of_what_viewers_see(designed, monkeypatch):
    """A database error stopping a stage is recorded (state.json, the stage_failed audit event) and
    printed without the statement excerpt it carries: viewers see both on the project's pages."""
    from conftest import SQL_LITERAL, real_lock_wait

    error = real_lock_wait()

    def wait(self):
        raise error

    monkeypatch.setattr(Pipeline, "validated_spec", wait)
    r = CliRunner().invoke(app, ["build", "--no-repair", "-c", str(designed)])  # through _run_stage
    assert r.exit_code == 1 and isinstance(r.exception, SystemExit), (r.output, r.exception)
    out = " ".join(r.output.split())
    assert "canceling statement due to lock timeout" in out and SQL_LITERAL not in out
    ws = Workspace(load_config(designed).workdir)
    state = (ws.root / "state.json").read_text()
    assert "lock timeout" in state and SQL_LITERAL not in state and "LINE 1" not in state
    failed = [e for e in ws.read_audit() if e["event"] == "stage_failed"]
    assert failed and all(SQL_LITERAL not in json.dumps(e) for e in failed)


@pytest.mark.postgres
def test_the_vocabulary_re_measure_runs_only_what_the_build_would(designed, monkeypatch):
    """After repair the coverage measure executes the spec's mappings; one the build refused for
    reading outside the project stays in the spec, and is left out of the measure."""
    import omop_agent.vocab.evaluate as evaluate

    p = Pipeline(load_config(designed), log=lambda m: None)
    try:
        if not p.ws.vocab_eval_json.exists():
            p.ws.vocab_eval_json.write_text("{}")
        measured: list = []
        monkeypatch.setattr(evaluate, "evaluate_vocabulary", lambda conn, schemas, spec, cfg: measured.append(spec)
                            or evaluate.VocabEvaluation())
        spec = p.load_spec()
        tm = spec.mapping_for("measurement")
        tm.where = f"table_to_xml('{p.schemas.src}.individuals'::regclass, true, false, '') IS NOT NULL"
        p._refresh_vocab_evaluation(spec)
        assert measured and not [t for t in measured[0].table_mappings if t.target_table == "measurement"]
        assert [t for t in measured[0].table_mappings if t.target_table == "person"]
        # what was left out is recorded in the result and the audit log, by table and kind only: no
        # reason text (it can quote the spec's SQL), and nothing of the data
        issues = json.loads(p.ws.vocab_eval_json.read_text())["issues"]
        [left] = [i for i in issues if "left out of this re-measure" in i]
        assert "1 mapping" in left and "measurement (refused by the scope check)" in left
        assert "table_to_xml" not in left and p.schemas.src not in left
        [event] = [e for e in p.ws.read_audit() if e["event"] == "vocab_remeasure_left_out"]
        assert event["mappings"] == 1 and event["left_out"] == [{"target_table": "measurement", "why": "refused"}]
    finally:
        p.close()


@pytest.mark.postgres
def test_a_vocabulary_re_measure_the_database_could_not_run_is_recorded(designed):
    """A lost connection during the re-measure does not discard a finished build's report: the
    earlier measure is kept, marked as not re-measured, and the failure is in the audit log."""
    p = Pipeline(load_config(designed), log=lambda m: None)
    try:
        p.ws.vocab_eval_json.write_text(json.dumps({"issues": []}))
        admin = connect(DB_URL, autocommit=True)  # type: ignore[arg-type]
        execute(admin, "SELECT pg_terminate_backend(%s)", [p.conn.info.backend_pid])
        admin.close()
        p._refresh_vocab_evaluation(p.load_spec())  # does not raise
        [event] = [e for e in p.ws.read_audit() if e["event"] == "vocab_remeasure_failed"]
        assert issubclass(getattr(psycopg.errors, event["error"], psycopg.OperationalError), psycopg.OperationalError)
        issues = json.loads(p.ws.vocab_eval_json.read_text())["issues"]
        assert any("could not be re-measured after the build" in i and event["error"] in i for i in issues)
        # the measure kept may be an earlier build's re-measure: the note does not call it the mapping
        # stage's, and a failure that repeats does not repeat the note
        assert not any("measure of the mapping stage" in i for i in issues)
        admin = connect(DB_URL, autocommit=True)  # type: ignore[arg-type]
        execute(admin, "SELECT pg_terminate_backend(%s)", [p.conn.info.backend_pid])  # and again
        admin.close()
        p._refresh_vocab_evaluation(p.load_spec())
        issues = json.loads(p.ws.vocab_eval_json.read_text())["issues"]
        assert sum("could not be re-measured" in i for i in issues) == 1
        assert any("last measure saved" in i for i in issues)
    finally:
        p.close()


def _linked_on(designed, reviewed: list[str], labelled: list[str]):
    """The demo project with the death mapping joined to individuals on individual_id
    (``q.individual_id = x.individual_id``), ``reviewed`` listed in ``privacy.pii_columns`` and
    ``labelled`` labelled as identifiers by the model only: (config, workspace)."""
    from omop_agent.models import ColumnAnnotation, SourceAnnotations

    cfg = load_config(designed)
    cfg = cfg.model_copy(update={"privacy": cfg.privacy.model_copy(update={"pii_columns": reviewed})})
    ws = Workspace(cfg.workdir)
    ann = ws.load_json(ws.annotations_json, SourceAnnotations)
    keys = {k.lower() for k in labelled}
    columns = [c for c in ann.columns if f"{c.table}.{c.column}".lower() not in keys]
    columns += [ColumnAnnotation(table=k.split(".")[0], column=k.split(".")[1], semantic_type="pii",
                                 description="An identifier.", origin="llm") for k in labelled]
    ws.save_json(ws.annotations_json, ann.model_copy(update={"columns": columns}))
    spec = yaml.safe_load(ws.spec_yaml.read_text())
    death = next(m for m in spec["table_mappings"] if m["target_table"] == "death")
    death["joins"] = [{"table": "individuals", "alias": "q", "on": "q.individual_id = x.individual_id"}]
    ws.spec_yaml.write_text(yaml.safe_dump(spec, sort_keys=False))
    return cfg, ws


_SELECTS = "selects its rows by direct identifier column(s)"


@pytest.mark.postgres
@pytest.mark.parametrize("reviewed, labelled, refused", [
    # a reviewed identifier compared with a column only the model labelled: not a link, a read
    (["individuals.individual_id"], ["deaths.individual_id"], True),
    (["deaths.individual_id"], ["individuals.individual_id"], True),
    # both labelled by the model only: still identifiers when read, never a link
    ([], ["individuals.individual_id", "deaths.individual_id"], True),
    # both flagged by the review, whatever the model said of them: a link
    (["individuals.individual_id", "deaths.individual_id"], [], False),
    (["individuals.individual_id", "deaths.individual_id"], ["deaths.individual_id"], False),
], ids=["reviewed-to-labelled", "labelled-to-reviewed", "both-labelled", "both-reviewed", "reviewed-and-labelled"])
def test_a_join_links_only_on_the_reviewed_flags(designed, reviewed, labelled, refused):
    """docs/architecture.md, "Keeping direct identifiers out of the CDM": which columns may link
    is judged by the reviewed flags only (the profile and privacy.pii_columns). The model's labels
    widen what counts as a read of an identifier, never what counts as a link: in the design
    gate's check and in the build's re-validation alike."""
    from omop_agent.db import Schemas
    from omop_agent.design import gate

    cfg, ws = _linked_on(designed, reviewed, labelled)
    opened: list = []
    try:
        check = gate.check_design(cfg, ws, Schemas.from_config(cfg.target), _open(opened))
    finally:
        for c in opened:
            c.close()
    death = [i for i in check.issues if i.target_table == "death" and i.severity == "error"]
    assert any(_SELECTS in i.message for i in death) is refused, death
    p = Pipeline(cfg, log=lambda m: None)
    try:
        if refused:
            with pytest.raises(SpecInvalid) as e:
                p.validated_spec()
            assert _SELECTS in str(e.value) and "death" in str(e.value), str(e.value)
        else:
            try:
                p.validated_spec()
            except SpecInvalid as e:  # the person mapping loads individual_id: only death is judged here
                assert not [line for line in str(e).splitlines() if "death" in line and _SELECTS in line], str(e)
    finally:
        p.close()


class _Stop(Exception):
    pass


@pytest.mark.postgres
@pytest.mark.parametrize("stage", ["design", "repair"])
def test_the_pipeline_gives_the_reviewed_link_columns(designed, monkeypatch, stage):
    """What ``Pipeline.design`` hands ``design_etl`` and what ``build_check_repair`` hands
    ``repair_spec``: ``privacy.link_columns`` of profile.json, never the profile with the model's
    labels applied (a column only the model labelled is not in it)."""
    from types import SimpleNamespace

    from omop_agent.design import designer
    from omop_agent.models import ETLSpec
    from omop_agent.privacy import link_columns
    from omop_agent.quality import repair

    cfg, ws = _linked_on(designed, ["individuals.individual_id"], ["deaths.individual_id"])
    expected = link_columns(ws.load_json(ws.profile_json, SourceProfile), cfg.privacy)
    assert "individual_id" in expected["individuals"] and "individual_id" not in expected.get("deaths", set())
    seen: dict = {}

    def capture(*args, **kwargs):
        seen.update(kwargs)
        raise _Stop

    p = Pipeline(cfg, log=lambda m: None)
    try:
        if stage == "design":
            monkeypatch.setattr(designer, "design_etl", capture)
            with pytest.raises(_Stop):
                p.design(redraft=True)
        else:
            monkeypatch.setattr(repair, "repair_spec", capture)
            spec = ws.load_yaml(ws.spec_yaml, ETLSpec)
            monkeypatch.setattr(p, "validated_spec", lambda: spec)
            monkeypatch.setattr(p, "build", lambda s: SimpleNamespace(ok=False, steps=[]))
            monkeypatch.setattr(p, "_score", lambda *a: (0,))
            monkeypatch.setattr(p, "_privacy_gate", lambda: None)
            with pytest.raises(_Stop):
                p.build_check_repair()
    finally:
        p.close()
    assert seen["link_columns"] == expected, seen.get("link_columns")


@pytest.mark.postgres
def test_the_build_refuses_a_source_never_profiled(designed):
    """As the design gate: without profile.json the validator cannot tell which columns identify
    people, so the build's own validation refuses instead of passing a filter on one."""
    cfg = load_config(designed)
    ws = Workspace(cfg.workdir)
    spec = yaml.safe_load(ws.spec_yaml.read_text())
    next(m for m in spec["table_mappings"] if m["target_table"] == "person")["where"] = "i.phone IS NOT NULL"
    ws.spec_yaml.write_text(yaml.safe_dump(spec, sort_keys=False))
    ws.profile_json.unlink()
    p = Pipeline(cfg, log=lambda m: None)
    try:
        with pytest.raises(SpecInvalid, match="has not been profiled .* run `omop-agent profile` first"):
            p.validated_spec()
        # the stage command with repair on goes through build_check_repair; the refusal is audited
        events = len(ws.read_audit())
        with pytest.raises(SpecInvalid, match="has not been profiled"):
            p.build_check_repair()
    finally:
        p.close()
    refused = [e for e in ws.read_audit()[events:] if e["event"] == "spec_invalid"]
    assert len(refused) == 1 and "has not been profiled" in refused[0]["errors"][0], ws.read_audit()[events:]
