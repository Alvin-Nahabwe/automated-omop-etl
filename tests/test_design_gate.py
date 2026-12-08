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
    from omop_agent.design import gate as design_gate

    cfg = _offline(tmp_path)

    def validate(*args, **kwargs):
        if isinstance(issues, Exception):
            raise issues
        return issues

    class Conn:  # stands in for the database connection the validator would use
        closed = False

        def rollback(self) -> None:
            pass

    monkeypatch.setattr(design_gate, "validate_spec", validate)
    monkeypatch.setattr(Pipeline, "conn", property(lambda self: Conn()))
    spy = Spy("skip")
    p = Pipeline(cfg, approver=spy, log=lambda m: None)
    if passes:
        p.design(redraft=False)
        assert spy.calls == ["design"]
    else:
        with pytest.raises(SpecInvalid):
            p.design(redraft=False)
        assert not spy.calls


# ---- the web app ---------------------------------------------------------------------


def _web(projects: Path, data: Path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from omop_agent.web.app import create_app
    from omop_agent.web.users import UserStore

    users = UserStore(data)
    users.add("rita", "reviewer-password", "reviewer")
    users.add("vera", "viewer-password", "viewer")
    return TestClient(create_app(projects, data, secret_key="x" * 40))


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
