"""The answer journal that lets a design stage that failed part-way resume (omop_agent/llm/resume.py)."""

from __future__ import annotations

import json
import stat

import httpx
import pytest
from pydantic import BaseModel

from omop_agent.config import LLMConfig
from omop_agent.llm import LLMError, ReplayLLM
from omop_agent.llm.anthropic_client import AnthropicLLM
from omop_agent.llm.openai_compatible import OpenAICompatibleLLM
from omop_agent.llm.replay import save_recording
from omop_agent.llm.resume import AnswerJournal
from omop_agent.workspace import Workspace


class Answer(BaseModel):
    value: int


class Other(BaseModel):
    value: int
    note: str = ""


class Server:
    def __init__(self):
        self.requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        n = len(self.requests)
        msg = {"role": "assistant", "content": json.dumps({"value": n})}
        return httpx.Response(200, json={"choices": [{"message": msg, "finish_reason": "stop"}]})


def local(server, ws=None, **cfg) -> OpenAICompatibleLLM:
    cfg.setdefault("base_url", "http://127.0.0.1:8080/v1")
    return OpenAICompatibleLLM(LLMConfig(**cfg), ws, client=httpx.Client(transport=httpx.MockTransport(server)))


def ask(llm, *, stage="design", key="plan", system="sys", prompt="p", output=Answer):
    return llm.structured(stage=stage, key=key, system=system, prompt=prompt, output=output)


def test_an_answer_is_reused_only_for_the_same_request(tmp_path):
    ws = Workspace(tmp_path / "w")
    server = Server()
    journal = AnswerJournal(ws, "design")
    llm = journal.wrap(local(server, ws))
    assert ask(llm).value == 1
    assert ask(llm).value == 1 and len(server.requests) == 1  # the same request: no new call
    reused = [e for e in ws.read_audit() if e["event"] == "llm_answer_reused"]
    assert [(e["stage"], e["key"]) for e in reused] == [("design", "plan")]
    assert len(list((ws.root / "llm_calls").glob("*.json"))) == 1  # the log shows only calls that were made
    # anything that changes the request is a new call
    assert ask(llm, prompt="p ").value == 2
    assert ask(llm, system="sys2").value == 3
    assert ask(llm, key="table:person").value == 4
    assert ask(llm, stage="annotate").value == 5
    assert ask(llm, output=Other).value == 6
    assert len(journal) == 6
    for changed in ({"model": "other"}, {"base_url": "http://127.0.0.1:9090/v1"}, {"temperature": 0.2},
                    {"reasoning_effort": "high"}, {"structured_output": "json_object"},
                    {"extra_body": {"top_k": 5}}, {"max_tokens": 100}):
        before = len(server.requests)
        ask(journal.wrap(local(server, ws, **changed)))
        assert len(server.requests) == before + 1, changed
    # the same settings in another project's work directory: a new call
    other = Workspace(tmp_path / "other")
    before = len(server.requests)
    ask(AnswerJournal(other, "design").wrap(local(server, other)))
    assert len(server.requests) == before + 1


def test_a_failed_call_leaves_nothing_to_reuse(tmp_path):
    ws = Workspace(tmp_path / "w")
    journal = AnswerJournal(ws, "design")
    llm = journal.wrap(local(lambda r: httpx.Response(400, text="too long"), ws))
    with pytest.raises(LLMError):
        ask(llm)
    assert len(journal) == 0


def test_entries_are_private_to_the_owner(tmp_path):
    ws = Workspace(tmp_path / "w")
    journal = AnswerJournal(ws, "design")
    ask(journal.wrap(local(Server(), ws)))
    root = ws.llm_answers_dir / "design"
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((ws.root / "llm_answers").stat().st_mode) == 0o700
    files = list(root.glob("*.json"))
    assert len(files) == 1 and stat.S_IMODE(files[0].stat().st_mode) == 0o600
    entry = json.loads(files[0].read_text())
    assert entry["output"] == {"value": 1} and "prompt" not in entry and "system" not in entry


@pytest.mark.parametrize("damage", ["truncate", "not_json", "wrong_request", "invalid_answer", "directory"])
def test_an_unreadable_entry_is_a_miss(tmp_path, damage):
    ws = Workspace(tmp_path / "w")
    server = Server()
    journal = AnswerJournal(ws, "design")
    llm = journal.wrap(local(server, ws))
    ask(llm)
    path = next((ws.llm_answers_dir / "design").glob("*.json"))
    entry = json.loads(path.read_text())
    if damage == "truncate":
        path.write_text(path.read_text()[:20])
    elif damage == "not_json":
        path.write_bytes(b"\xff\xfe")
    elif damage == "wrong_request":
        path.write_text(json.dumps({**entry, "request": "0" * 64}))
    elif damage == "invalid_answer":
        path.write_text(json.dumps({**entry, "output": {"value": "many"}}))
    else:
        path.unlink()
        path.mkdir()
    assert ask(llm).value == 2 and len(server.requests) == 2  # asked the model again
    unreadable = [e for e in ws.read_audit() if e["event"] == "llm_answer_unreadable"]
    assert len(unreadable) == 1 and unreadable[0]["key"] == "plan"
    if damage != "directory":
        assert ask(llm).value == 2 and len(server.requests) == 2  # the new answer replaced it


def test_clear_starts_over(tmp_path):
    ws = Workspace(tmp_path / "w")
    server = Server()
    journal = AnswerJournal(ws, "design")
    ask(journal.wrap(local(server, ws)))
    assert journal.clear() and len(journal) == 0
    assert ask(journal.wrap(local(server, ws))).value == 2
    assert AnswerJournal(Workspace(tmp_path / "new"), "design").clear()  # nothing to clear


def test_a_journal_that_cannot_be_cleared_is_not_used(tmp_path, monkeypatch):
    """Asked to start over, a journal whose old answers cannot be removed must not supply them."""
    ws = Workspace(tmp_path / "w")
    server = Server()
    journal = AnswerJournal(ws, "design")
    ask(journal.wrap(local(server, ws)))

    def refuse(self, *a, **k):
        raise PermissionError("read-only")

    monkeypatch.setattr(type(ws.root), "unlink", refuse)
    assert not journal.clear()
    assert ask(journal.wrap(local(server, ws))).value == 2 and len(server.requests) == 2
    assert [e for e in ws.read_audit() if e["event"] == "llm_answers_not_cleared"]


def test_providers_that_opt_out_are_passed_through(tmp_path):
    ws = Workspace(tmp_path / "w")
    replay = tmp_path / "replay"
    save_recording(replay, "design", "plan", {"kind": "structured", "output": {"value": 1}})
    journal = AnswerJournal(ws, "design")
    llm = journal.wrap(ReplayLLM(replay, ws))
    assert ask(llm).value == 1
    save_recording(replay, "design", "plan", {"kind": "structured", "output": {"value": 7}})
    assert ask(llm).value == 7  # an edited recording is used, not a remembered answer
    assert len(journal) == 0


def test_the_identity_of_each_provider(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    claude = AnthropicLLM(LLMConfig(provider="anthropic", effort="max")).answer_identity()
    assert claude["provider"] == "anthropic" and claude["model"] == "claude-opus-5-5" and claude["effort"] == "max"
    assert "sk-ant-test" not in json.dumps(claude)
    local_id = local(Server(), api_key_env=["X"]).answer_identity()
    assert local_id["base_url"] == "http://127.0.0.1:8080/v1" and local_id["model"] == "gpt-oss-120b"
