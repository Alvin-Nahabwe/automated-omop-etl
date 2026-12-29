"""The files of a new project are its account's own, and what earlier versions wrote for the model by a
count of rows is listed and, once confirmed, deleted."""

from __future__ import annotations

import json
import os
import stat
import time

import pytest
import yaml
from pydantic import BaseModel
from typer.testing import CliRunner

from omop_agent.cli import app
from omop_agent.llm.base import LLMClient
from omop_agent.llm.replay import save_recording
from omop_agent.llm.resume import AnswerJournal
from omop_agent.old_prompts import find, notice
from omop_agent.people import RULE
from omop_agent.workspace import Workspace


class Answer(BaseModel):
    text: str = "x"


class Client(LLMClient):
    provider, model = "test", "m"
    structured = run_agent = None  # only the record of a call is used


@pytest.fixture
def umask():
    old = os.umask(0o022)
    yield
    os.umask(old)


def mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def call(ws: Workspace, prompt: str = "p") -> None:
    Client(ws)._log_call(stage="design", key="person", kind="structured", system="s", prompt=prompt, response={"a": 1},
                         started=time.monotonic())


def test_a_new_projects_files_are_closed_to_other_accounts(tmp_path, umask):
    ws = Workspace(tmp_path / "a" / "work")
    assert mode(ws.root) == 0o700 and mode(tmp_path / "a") == 0o755


def test_an_existing_folder_keeps_its_mode_and_new_prompts_in_it_are_private(tmp_path, umask):
    (tmp_path / "work").mkdir(mode=0o755)
    ws = Workspace(tmp_path / "work")
    call(ws)
    (record,) = ws.llm_calls_dir.glob("*.json")
    AnswerJournal(ws, "design").store("0" * 64, "design", "k", Answer())
    saved = save_recording(tmp_path / "recorded", "design", "k", {"kind": "structured", "output": {}})
    assert mode(ws.root) == 0o755
    assert (mode(ws.llm_calls_dir), mode(record), mode(saved)) == (0o700, 0o600, 0o600)


def test_a_prompt_that_is_not_utf8_is_still_recorded(tmp_path):
    ws = Workspace(tmp_path / "work")
    call(ws, "half \udced")
    (record,) = ws.llm_calls_dir.glob("*.json")
    assert json.loads(record.read_text())["prompt"] == "half \udced"


def old_project(tmp_path) -> tuple[Workspace, set[str]]:
    """A project as an earlier version left it, with one prompt of this version, and the files of the
    earlier version that were written for the model."""
    ws = Workspace(tmp_path / "work")
    (tmp_path / "omop_agent.yaml").write_text(yaml.safe_dump({
        "name": "Old", "workdir": "./work", "source": {"type": "csv", "path": "./data"},
        "target": {"url": "postgresql://nobody@127.0.0.1:1/none"}, "llm": {"provider": "none"}}))
    old = {
        "llm_calls/0001_design_person.json": {"provider": "x", "prompt": "Rare one"},
        "llm_calls/0002_design_visit.json": {"provider": "x", "prompt": f'"rule": "{RULE}" quoted by the prompt'},
        "llm_answers/design/abc.json": {"format": 1, "output": {}},
        "profile.json": {"source_type": "csv", "tables": []},
        "privacy_review.json": {"profile_text": "Rare one"},
        "approvals/privacy.json": {"profile_text": "Rare one"},
        "annotations.json": {"tables": [], "notes": ["Rare one"]},
    }
    for name, content in old.items():
        (ws.root / name).parent.mkdir(parents=True, exist_ok=True)
        (ws.root / name).write_text(json.dumps(content, indent=2))
    texts = {"profile.md": "Rare one", "privacy_review.md": "Rare one",
             "report.shareable.html": "<html><head></head>Rare one</html>", "report.shareable.md": "Rare one"}
    for name, text in {**texts, "etl_spec.yaml": "x: 1\n", "etl_spec.1.yaml": "x: 1\n", "audit.jsonl": ""}.items():
        (ws.root / name).write_text(text)
    call(ws)
    AnswerJournal(ws, "design").store("0" * 64, "design", "k", Answer())
    return ws, {*old, *texts}


def names(ws, paths) -> set[str]:
    return {str(p.relative_to(ws.root)) for p in paths}


def test_only_what_an_earlier_version_wrote_is_listed(tmp_path):
    ws, old = old_project(tmp_path)
    assert names(ws, find(ws)) == old


def test_a_new_prompt_does_not_take_the_number_of_another(tmp_path):
    ws, _ = old_project(tmp_path)
    for p in find(ws):
        p.unlink()
    before = {p.name for p in ws.llm_calls_dir.glob("*.json")}
    call(ws)
    call(ws)
    assert len(list(ws.llm_calls_dir.glob("*.json"))) == len(before) + 2


def run(tmp_path, *args, input=None):
    return CliRunner().invoke(app, ["old-prompts", "-c", str(tmp_path / "omop_agent.yaml"), *args], input=input)


def test_the_command_lists_and_deletes_only_when_confirmed(tmp_path):
    ws, old = old_project(tmp_path)
    for args, answer in ((), None), (("--delete",), "n\n"), (("--delete",), ""):
        r = run(tmp_path, *args, input=answer)
        assert all(name in r.output for name in ("profile.json", "approvals/privacy.json", "llm_calls")), r.output
        assert "Rare one" not in r.output and names(ws, find(ws)) == old
    others = {p for p in ws.root.rglob("*") if p.is_file()} - set(find(ws))
    r = run(tmp_path, "--delete", input="y\n")
    assert r.exit_code == 0 and find(ws) == [], r.output
    assert all(p.exists() for p in others)
    (event,) = [json.loads(x) for x in ws.audit_log.read_text().splitlines() if "old_prompts_deleted" in x]
    assert event["files"] == len(old)
    assert "No files" in run(tmp_path).output


def test_the_command_names_what_it_keeps_and_a_folder_others_can_read(tmp_path):
    ws, _ = old_project(tmp_path)
    ws.root.chmod(0o755)
    out = run(tmp_path).output
    assert "etl_spec.1.yaml" in out and "audit.jsonl" in out and f"chmod 700 {ws.root}" in out.replace("\n", "")


def test_a_damaged_file_is_not_said_to_be_of_an_earlier_version(tmp_path):
    ws = Workspace(tmp_path / "work")
    ws.profile_json.write_text("{")
    assert find(ws) == [ws.profile_json]  # it could be one
    assert "or cannot be read" in notice(1)


def test_a_link_is_not_followed(tmp_path):
    ws, _ = old_project(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "0009_x_y.json").write_text("{}")
    os.symlink(outside, ws.llm_answers_dir / "linked")
    (ws.llm_calls_dir / "0009_x_y.json").symlink_to(outside / "0009_x_y.json")
    run(tmp_path, "--delete", input="y\n")
    assert (outside / "0009_x_y.json").exists()


def test_nothing_is_deleted_during_a_run(tmp_path):
    from omop_agent.runlock import run_lock

    ws, old = old_project(tmp_path)
    with run_lock(ws, "a run"):
        r = run(tmp_path, "--delete", input="y\n")
    assert r.exit_code == 3 and names(ws, find(ws)) == old


def test_status_and_the_project_page_say_so(tmp_path):
    from fastapi.testclient import TestClient

    from omop_agent.web.app import create_app
    from omop_agent.web.users import UserStore
    from test_web import PASSWORDS, login

    (tmp_path / "projects" / "demo").mkdir(parents=True)
    ws, old = old_project(tmp_path / "projects" / "demo")
    r = CliRunner().invoke(app, ["status", "-c", str(tmp_path / "projects" / "demo" / "omop_agent.yaml")])
    assert "omop-agent old-prompts" in r.output
    users = UserStore(tmp_path / "data")
    for name, role in (("olive", "operator"), ("vera", "viewer")):
        users.add(name, PASSWORDS[name], role)
    app_ = create_app(tmp_path / "projects", tmp_path / "data", secret_key="Zq7" + "abcdefghij" * 4)
    pages = {}
    for name in ("olive", "vera"):
        client = TestClient(app_)
        login(client, name)
        pages[name] = client.get("/p/demo").text
    assert "omop-agent old-prompts" in pages["olive"] and "omop-agent old-prompts" not in pages["vera"]


def test_a_new_project_shares_no_mapping_memory(tmp_path, monkeypatch):
    from omop_agent.config import load_config

    monkeypatch.setenv("OMOP_AGENT_MAPPING_MEMORY", str(tmp_path / "shared.sqlite"))  # as the Docker bundle does
    assert CliRunner().invoke(app, ["init", str(tmp_path / "new")]).exit_code == 0
    path = tmp_path / "new" / "omop_agent.yaml"
    assert load_config(path).mapping.memory_path is None
    assert "memory_path" in path.read_text()  # and how to turn it on
