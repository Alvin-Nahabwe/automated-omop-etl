"""The OpenAI-compatible client for self-hosted open-weight models (llama.cpp, Ollama, vLLM)."""

from __future__ import annotations

import base64
import json
import re
from urllib.parse import quote

import httpx
import pytest
from pydantic import BaseModel, Field

from omop_agent.config import LLMConfig
from omop_agent.llm import AgentTool, LLMCredentialsRefused, LLMError, LLMUnavailable, make_llm
from omop_agent.llm.openai_compatible import OpenAICompatibleLLM, endpoint_is_private, extract_json
from omop_agent.workspace import Workspace
from conftest import counted


class Answer(BaseModel):
    value: int = Field(ge=0)
    label: str = ""


class Server:
    """A scripted chat-completions endpoint: answers in order, records every request."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        self.requests.append(json.loads(request.content))
        a = self.answers.pop(0)
        if isinstance(a, httpx.Response):
            return a
        return httpx.Response(200, json=a)


def reply(content="", tool_calls=None, finish="stop", prompt_tokens=100, completion_tokens=20):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {
        "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


def call(name, args, id_="c1"):
    return {"id": id_, "type": "function", "function": {"name": name, "arguments": json.dumps(args) if isinstance(args, dict) else args}}


def llm_for(server, ws=None, sleeps=None, **cfg) -> OpenAICompatibleLLM:
    cfg.setdefault("base_url", "http://127.0.0.1:8080/v1")
    llm = OpenAICompatibleLLM(LLMConfig(**cfg), ws)
    # the client the provider built, with the scripted server in place of the network: the same
    # headers (the Authorization header of a key in llm.api_key_env) reach the server
    llm.client = httpx.Client(transport=httpx.MockTransport(server), headers=llm.client.headers)
    llm._sleep = (sleeps if sleeps is not None else []).append  # no real waiting between retries
    return llm


def test_defaults_and_factory():
    cfg = LLMConfig()
    assert (cfg.provider, cfg.model, cfg.base_url, cfg.max_tokens) == (
        "openai_compatible", "gpt-oss-120b", "http://127.0.0.1:8080/v1", 16384,
    )
    assert cfg.api_key_env == ["OMOP_AGENT_LLM_API_KEY"]
    assert isinstance(make_llm(cfg), OpenAICompatibleLLM)
    explicit = LLMConfig(model="qwen3.6-35b-a3b", base_url="http://127.0.0.1:11434/v1", max_tokens=4096)
    assert (explicit.model, explicit.base_url, explicit.max_tokens) == ("qwen3.6-35b-a3b", "http://127.0.0.1:11434/v1", 4096)


def test_structured_sends_the_schema_and_records(tmp_path):
    server = Server(reply('{"value": 7, "label": "ok"}'))
    ws = Workspace(tmp_path / "w")
    llm = llm_for(server, ws, model="gpt-oss-120b", reasoning_effort="high", temperature=0.2,
                  record_dir=tmp_path / "rec", extra_body={"top_k": 20})
    out = llm.structured(stage="design", key="plan", system="sys", prompt="hello", output=Answer)
    assert out == Answer(value=7, label="ok")
    body = server.requests[0]
    assert body["model"] == "gpt-oss-120b" and body["max_tokens"] == 16384
    assert body["messages"] == [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello"}]
    rf = body["response_format"]
    assert rf["type"] == "json_schema" and rf["json_schema"]["schema"] == Answer.model_json_schema()
    assert (body["reasoning_effort"], body["temperature"], body["top_k"]) == ("high", 0.2, 20)
    record = json.loads(next((ws.root / "llm_calls").glob("*.json")).read_text())
    assert record["provider"] == "openai_compatible" and record["response"] == {"value": 7, "label": "ok"}
    assert record["usage"] == {"prompt_tokens": 100, "completion_tokens": 20}
    saved = json.loads((tmp_path / "rec" / "design" / "plan.json").read_text())
    assert saved == {"kind": "structured", "output": {"value": 7, "label": "ok"}}


def test_invalid_answers_are_sent_back_with_the_errors(tmp_path):
    server = Server(reply('{"value": -3}'), reply('<think>fix it</think>```json\n{"value": 3}\n```'))
    ws = Workspace(tmp_path / "w")
    out = llm_for(server, ws).structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert out.value == 3
    retry = server.requests[1]["messages"]
    assert retry[2] == {"role": "assistant", "content": '{"value": -3}'}
    assert "does not validate" in retry[3]["content"] and "greater than or equal to 0" in retry[3]["content"]
    record = json.loads(next((ws.root / "llm_calls").glob("*.json")).read_text())
    assert record["usage"]["prompt_tokens"] == 200 and len(record["transcript"]) == 2


def test_gives_up_after_the_configured_retries(tmp_path):
    server = Server(reply("no json here"), reply('{"value": "x"}'))
    ws = Workspace(tmp_path / "w")
    with pytest.raises(LLMError, match="did not validate after 2 attempt"):
        llm_for(server, ws, structured_retries=1).structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert ws.read_audit()[-1]["error"]  # the failed call is logged


def test_prompt_mode_puts_the_schema_in_the_prompt():
    server = Server(reply('Sure! {"value": 1}'))
    out = llm_for(server, structured_output="prompt").structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert out.value == 1
    body = server.requests[0]
    assert "response_format" not in body and '"value"' in body["messages"][1]["content"]


def test_truncation_and_server_errors():
    with pytest.raises(LLMError, match="raise llm.max_tokens"):
        llm_for(Server(reply('{"val', finish="length"))).structured(stage="s", key="k", system="", prompt="p", output=Answer)
    with pytest.raises(LLMError, match="HTTP 500"):
        llm_for(Server(httpx.Response(500, text="boom"))).structured(stage="s", key="k", system="", prompt="p", output=Answer)
    with pytest.raises(LLMCredentialsRefused, match="HTTP 401, and no API key was sent"):
        llm_for(Server(httpx.Response(401))).structured(stage="s", key="k", system="", prompt="p", output=Answer)

    def down(request):
        raise httpx.ConnectError("connection refused")

    with pytest.raises(LLMUnavailable, match="cannot reach the model server"):
        llm_for(down).structured(stage="s", key="k", system="", prompt="p", output=Answer)


def test_a_server_that_is_loading_is_retried_with_backoff(tmp_path):
    ws = Workspace(tmp_path / "w")
    server = Server(httpx.Response(503, json={"error": {"message": "Loading model"}}), reply('{"value": 3}'))
    sleeps: list[float] = []
    out = llm_for(server, ws, sleeps).structured(stage="design", key="plan", system="", prompt="p", output=Answer)
    assert out.value == 3 and len(server.requests) == 2 and sleeps == [5.0]
    retries = [e for e in ws.read_audit() if e["event"] == "llm_http_retry"]
    assert [(e["stage"], e["key"], e["attempt"], e["reason"]) for e in retries] == [("design", "plan", 1, "HTTP 503")]


def test_a_dropped_connection_is_retried():
    """The model server was killed mid-answer (out of memory) and restarted."""
    answers = iter([httpx.RemoteProtocolError("Server disconnected without sending a response"),
                    httpx.ConnectError("connection refused"), reply('{"value": 1}')])
    seen: list[str] = []

    def server(request):
        seen.append(str(request.url))
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return httpx.Response(200, json=a)

    sleeps: list[float] = []
    assert llm_for(server, sleeps=sleeps).structured(stage="s", key="k", system="", prompt="p", output=Answer).value == 1
    assert seen == ["http://127.0.0.1:8080/v1/chat/completions"] * 3  # the same endpoint every time
    assert sleeps == [5.0, 10.0]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 500])
def test_errors_that_a_repeat_would_not_fix_are_not_retried(status):
    server = Server(httpx.Response(status, text="the request exceeds the available context size"), reply('{"value": 1}'))
    with pytest.raises((LLMError, LLMUnavailable, LLMCredentialsRefused)):
        llm_for(server).structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert len(server.requests) == 1


@pytest.mark.parametrize("failure", ["drop", "reset", "gateway_timeout"])
def test_a_failure_after_real_work_is_not_retried(failure):
    """A connection that drops (or a gateway that gives up) after the server worked on the request for
    a while: the same request would do that work again, and may fail the same way (an OOM kill)."""
    now = [0.0]
    n = []

    def server(request):
        n.append(1)
        now[0] += 120  # two minutes into the answer
        if failure == "drop":
            raise httpx.RemoteProtocolError("Server disconnected without sending a response")
        if failure == "reset":
            raise httpx.ReadError("connection reset by peer")
        return httpx.Response(504)

    llm = llm_for(server)
    llm._clock = lambda: now[0]
    with pytest.raises(LLMError):
        llm.structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert len(n) == 1


def test_a_refused_connection_is_retried_however_long_it_took():
    now = [0.0]
    answers = iter([httpx.ConnectError("connection refused"), reply('{"value": 1}')])

    def server(request):
        now[0] += 120
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return httpx.Response(200, json=a)

    llm = llm_for(server)
    llm._clock = lambda: now[0]
    assert llm.structured(stage="s", key="k", system="", prompt="p", output=Answer).value == 1


def test_a_server_that_stayed_down_is_not_waited_for_on_every_call(tmp_path):
    """Stages that carry on without the model (mapping batches, annotation, repair) must not pay the
    whole backoff on each of their calls; the first answer from the server restores the retries."""
    up = [False]
    n = []

    def server(request):
        n.append(1)
        if not up[0]:
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, json=reply('{"value": 1}'))

    sleeps: list[float] = []
    llm = llm_for(server, Workspace(tmp_path / "w"), sleeps)
    with pytest.raises(LLMUnavailable):
        llm.structured(stage="vocab_map", key="b1", system="", prompt="p", output=Answer)
    assert len(n) == 4 and len(sleeps) == 3
    for key in ("b2", "b3"):
        with pytest.raises(LLMUnavailable):
            llm.structured(stage="vocab_map", key=key, system="", prompt="p", output=Answer)
    assert len(n) == 6 and len(sleeps) == 3  # one attempt each, no waiting
    opened = [e for e in llm.workspace.read_audit() if e["event"] == "llm_server_down"]
    assert len(opened) == 1
    up[0] = True
    assert llm.structured(stage="vocab_map", key="b4", system="", prompt="p", output=Answer).value == 1
    up[0] = False
    with pytest.raises(LLMUnavailable):
        llm.structured(stage="vocab_map", key="b5", system="", prompt="p", output=Answer)
    assert len(n) == 7 + 4 and len(sleeps) == 6  # retried again after the success


def test_the_served_model_is_not_asked_for_while_the_server_is_down():
    """No extra wait per call for the identity lookup either; nothing is kept meanwhile."""
    gets = []

    def server(request):
        if request.method == "GET":
            gets.append(request.url.path)
            return httpx.Response(200, json={"data": [{"id": "m"}]})
        raise httpx.ConnectError("connection refused")

    llm = llm_for(server, http_retries=0)
    with pytest.raises(LLMUnavailable):
        llm.structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert llm.answer_identity() is None and gets == []


def test_a_connect_timeout_says_it_could_not_connect():
    def unreachable(request):
        raise httpx.ConnectTimeout("timed out")

    with pytest.raises(LLMError) as e:
        llm_for(unreachable, http_retries=0).structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert "could not connect" in str(e.value) and "did not answer within" not in str(e.value)


def test_a_read_timeout_is_not_retried():
    """The server worked on the answer for llm.timeout_seconds: the same request would take as long."""
    n = []

    def slow(request):
        n.append(1)
        raise httpx.ReadTimeout("timed out")

    with pytest.raises(LLMError, match="did not answer within"):
        llm_for(slow).structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert len(n) == 1


def test_retries_are_bounded_and_honour_retry_after():
    server = Server(*[httpx.Response(429, headers={"Retry-After": "7"}) for _ in range(2)],
                    httpx.Response(503, headers={"Retry-After": "3600"}), httpx.Response(503))
    sleeps: list[float] = []
    with pytest.raises(LLMError, match="HTTP 503"):
        llm_for(server, sleeps=sleeps, http_retries=3).structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert len(server.requests) == 4 and sleeps == [7.0, 7.0, 60.0]  # Retry-After, capped at a minute
    server = Server(httpx.Response(503), reply('{"value": 1}'))
    with pytest.raises(LLMError, match="HTTP 503"):
        llm_for(server, http_retries=0).structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert len(server.requests) == 1
    with pytest.raises(ValueError):
        LLMConfig(http_retries=-1)


def test_a_server_that_stays_down_is_unavailable_after_the_retries():
    n = []

    def down(request):
        n.append(1)
        raise httpx.ConnectError("connection refused")

    with pytest.raises(LLMUnavailable, match="cannot reach the model server"):
        llm_for(down, http_retries=2).structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert len(n) == 3


# credentials in a plain-http address to another machine are refused unless the site allows them
# (llm.allow_http_key); the tests that use one allow it, so what they test is the scrubbing
SECRET_URL = "http://user:pw-secret@llm:8080/v1?token=q-secret"


@pytest.mark.parametrize("failure", ["connect", "connect_timeout", "timeout", "http_error", "unauthorized",
                                     "server_error", "bad_body", "query_echo"])
def test_errors_never_carry_the_url_credentials(failure, tmp_path, caplog):
    """A user and password in llm.base_url (sent by httpx as Basic auth) never reach an error
    message, the audit trail (llm_server_down, llm_http_retry) or the log, which end up in
    audit.jsonl and the web job log; the server is named by scheme://host:port only."""

    def server(request: httpx.Request) -> httpx.Response:
        echo = f"{request.url} {request.headers.get('authorization')}"  # a server that echoes the request
        if failure == "connect":
            raise httpx.ConnectError(f"cannot connect to {request.url}", request=request)
        if failure == "connect_timeout":
            raise httpx.ConnectTimeout(f"no answer from {request.url}", request=request)
        if failure == "timeout":
            raise httpx.ReadTimeout(f"timed out reading {request.url}", request=request)
        if failure == "http_error":
            raise httpx.RemoteProtocolError(f"broken answer from {request.url}", request=request)
        if failure == "query_echo":  # only the query, not the whole URL
            return httpx.Response(500, text=f"bad parameters: {request.url.query.decode()}")
        status = {"unauthorized": 401, "server_error": 500, "bad_body": 200}[failure]
        return httpx.Response(status, text=f"error at {echo}")

    ws = Workspace(tmp_path / "w")
    # WARNING: what the default (last-resort) handler prints; nothing configures logging lower, and
    # httpx's own INFO request line quotes the full URL
    caplog.set_level("WARNING")
    with pytest.raises((LLMError, LLMUnavailable, LLMCredentialsRefused)) as e:
        llm_for(server, ws, base_url=SECRET_URL, allow_http_key=True).structured(stage="s", key="k", system="", prompt="p", output=Answer)
    msg = str(e.value)
    audit = ws.audit_log.read_text() if ws.audit_log.exists() else ""
    for text in (msg, audit, caplog.text):
        assert "pw-secret" not in text and "q-secret" not in text and "dXNlcjpwdy1zZWNyZXQ" not in text, text
    # nor through the exception chain, which a logged traceback prints
    assert e.value.__cause__ is None and e.value.__suppress_context__, failure
    if failure in ("connect", "connect_timeout", "unauthorized"):
        assert "http://llm:8080" in msg, msg
    if failure in ("connect", "connect_timeout"):  # the breaker opened, naming the server the same way
        down = [json.loads(line) for line in audit.splitlines() if '"llm_server_down"' in line]
        assert len(down) == 1 and down[0]["destination"] == "http://llm:8080", down
        assert "base_url" not in down[0]
        assert "http://llm:8080 cannot be reached" in caplog.text


@pytest.mark.parametrize("path", ["/tenant/PATHSECRET/v1", "/tenant/PATH%2FSECRET/v1"])
def test_errors_never_carry_a_key_in_the_url_path(path, tmp_path):
    """Some gateways take their key in the URL path; a server that echoes the request path (as an
    Express "Cannot POST <path>" page does) must not put it into the error, the audit trail or the
    reports that quote errors."""

    def server(request: httpx.Request) -> httpx.Response:
        # as sent and as decoded, the two ways a server can quote it
        return httpx.Response(404, text=f"Cannot POST {request.url.raw_path.decode()} ({request.url.path})")

    ws = Workspace(tmp_path / "w")
    with pytest.raises(LLMError) as e:
        llm_for(server, ws, base_url=f"http://llm:8080{path}").structured(
            stage="s", key="k", system="", prompt="p", output=Answer)
    audit = ws.audit_log.read_text() if ws.audit_log.exists() else ""
    for text in (str(e.value), audit):
        assert "PATHSECRET" not in text and "PATH%2FSECRET" not in text and "PATH/SECRET" not in text, text
    assert "HTTP 404" in str(e.value), str(e.value)


def test_errors_never_carry_the_api_key(monkeypatch):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "sk-BEARERSECRET")

    def server(request):  # echoes the header the real client sends (llm_for's test client has none)
        return httpx.Response(400, text="bad header Bearer sk-BEARERSECRET")

    llm = llm_for(server)
    assert OpenAICompatibleLLM(llm.cfg).client.headers["authorization"] == "Bearer sk-BEARERSECRET"
    with pytest.raises(LLMError) as e:
        llm.structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert "BEARERSECRET" not in str(e.value) and "HTTP 400" in str(e.value), str(e.value)


@pytest.mark.parametrize("status", [500, 200])
def test_a_secret_at_the_cut_is_scrubbed_before_cutting(status):
    """The body is cut to 500 characters: scrubbed first, so no head of a secret survives the cut."""
    url = "http://user:pwSECRETVALUE@llm:8080/v1"

    def server(request):
        return httpx.Response(status, text="x" * 494 + "pwSECRETVALUE")

    with pytest.raises(LLMError) as e:
        llm_for(server, base_url=url, allow_http_key=True).structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert "pwSECR" not in str(e.value), str(e.value)[-40:]


@pytest.mark.parametrize("host", ["ll\x00m", "ex\udcff.com"])
def test_an_unusable_url_is_an_llm_error_without_credentials(host):
    url = f"http://user:pw-secret@{host}:8080/v1"
    with pytest.raises(LLMError) as e:
        llm_for(Server(reply("{}")), base_url=url, allow_http_key=True).structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert "pw-secret" not in str(e.value) and e.value.__cause__ is None and e.value.__suppress_context__


def test_llm_check_names_the_server_without_credentials(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from omop_agent.cli import app

    monkeypatch.setenv("OMOP_AGENT_LLM_URL", "http://user:pw-secret@127.0.0.1:1/v1")
    (tmp_path / "omop_agent.yaml").write_text(
        "name: p\nworkdir: ./work\nsource: {type: csv, path: .}\ntarget: {url: 'postgresql://x@127.0.0.1:1/x'}\n"
        "llm: {provider: openai_compatible, base_url: '${OMOP_AGENT_LLM_URL}', timeout_seconds: 2, http_retries: 0}\n"
    )
    out = CliRunner().invoke(app, ["llm-check", "--no-schemas", "-c", str(tmp_path / "omop_agent.yaml")])
    assert "pw-secret" not in out.output and "http://127.0.0.1:1" in out.output, out.output


def test_api_key_comes_from_the_configured_variable(monkeypatch):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "local-key")
    llm = OpenAICompatibleLLM(LLMConfig())
    assert llm.client.headers["Authorization"] == "Bearer local-key"
    monkeypatch.delenv("OMOP_AGENT_LLM_API_KEY")
    assert "Authorization" not in OpenAICompatibleLLM(LLMConfig()).client.headers


def test_agent_runs_the_tool_loop(tmp_path):
    server = Server(
        reply("", [call("double", {"value": 4}), call("double", {"value": -1}, "c2")], finish="tool_calls"),
        reply("", [call("nope", {}), call("double", "{not json", "c4")], finish="tool_calls"),
        reply("<think>done</think>Fixed: doubled 4."),
    )
    ws = Workspace(tmp_path / "w")
    seen: list[int] = []

    def double(a: Answer) -> str:
        seen.append(a.value)
        return str(a.value * 2)

    tool = AgentTool("double", "double a value", Answer, double)
    res = llm_for(server, ws, agent_max_tokens=8000).run_agent(
        stage="repair", key="iteration:1", system="s", prompt="p", tools=[tool],
    )
    assert res.final_text == "Fixed: doubled 4." and seen == [4]
    results = [c["result"] for c in res.tool_calls]
    assert results[0] == "8" and results[1].startswith("REJECTED: invalid arguments")
    assert results[2].startswith("REJECTED: no tool named 'nope'") and "not valid JSON" in results[3]
    first = server.requests[0]
    assert first["tools"][0]["function"]["name"] == "double" and first["max_tokens"] == 8000
    assert first["tools"][0]["function"]["parameters"] == Answer.model_json_schema()
    second = server.requests[1]["messages"]
    assert second[2]["role"] == "assistant" and len(second[2]["tool_calls"]) == 2
    assert second[3] == {"role": "tool", "tool_call_id": "c1", "content": "8"}
    record = json.loads(next((ws.root / "llm_calls").glob("*.json")).read_text())
    assert record["usage"]["prompt_tokens"] == 300 and len(record["transcript"]) == 3


def test_agent_text_and_tool_arguments_carry_no_lone_surrogates(tmp_path):
    """A model can write half of a \\uXXXX surrogate pair, in its final text (decoded from the
    response) or inside the tool arguments (decoded again by json.loads). Neither reaches a tool,
    the result or the audit as a lone surrogate: it becomes U+FFFD where it enters."""
    first = json.dumps({"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "note", "arguments": '{"note": "bad \\ud800 arg"}'}}]},
        "finish_reason": "tool_calls"}], "usage": {}})
    last = '{"choices":[{"message":{"role":"assistant","content":"done \\udcff text"},"finish_reason":"stop"}],"usage":{}}'
    answers = iter([first, last])

    def server(request):
        return httpx.Response(200, content=next(answers).encode(), headers={"Content-Type": "application/json"})

    class Note(BaseModel):
        note: str

    seen: list[str] = []
    ws = Workspace(tmp_path / "w")
    tool = AgentTool("note", "record a note", Note, lambda a: (seen.append(a.note), "ok")[1])
    res = llm_for(server, ws).run_agent(stage="repair", key="k", system="", prompt="p", tools=[tool])
    assert seen == ["bad \ufffd arg"] and res.final_text == "done \ufffd text"
    assert res.tool_calls[0]["input"] == {"note": "bad \ufffd arg"}, res.tool_calls


def test_agent_stops_at_the_iteration_limit(tmp_path):
    loop = reply("", [call("double", {"value": 1})], finish="tool_calls")
    ws = Workspace(tmp_path / "w")
    tool = AgentTool("double", "d", Answer, lambda a: "2")
    res = llm_for(Server(loop, loop), ws).run_agent(
        stage="repair", key="k", system="s", prompt="p", tools=[tool], max_iterations=2,
    )
    assert "iteration limit of 2 reached" in res.final_text and len(res.tool_calls) == 2
    assert any(e["event"] == "agent_iteration_limit" for e in ws.read_audit())


def test_a_tool_can_stop_the_agent_at_once(tmp_path):
    """A tool that raises ``AgentStopped`` ends the run at that call: the model gets no result for it
    (nor for the calls after it in the same answer) and no further turn. The call is logged with a
    fixed note in place of a result, and the exception reaches the caller."""
    from omop_agent.llm.base import STOPPED_RESULT, AgentStopped

    server = Server(
        reply("", [call("double", {"value": 2}, "c1")], finish="tool_calls"),
        reply("", [call("double", {"value": 3}, "c2"), call("double", {"value": 4}, "c3")], finish="tool_calls"),
        reply("never asked"),
    )
    seen: list[int] = []

    def double(a: Answer) -> str:
        seen.append(a.value)
        if a.value == 3:
            raise AgentStopped("a reason that is not logged")
        return str(a.value * 2)

    ws = Workspace(tmp_path / "w")
    with pytest.raises(AgentStopped):
        llm_for(server, ws).run_agent(stage="repair", key="k", system="s", prompt="p",
                                      tools=[AgentTool("double", "d", Answer, double)])
    assert seen == [2, 3] and len(server.requests) == 2
    assert [m["content"] for m in server.requests[-1]["messages"] if m["role"] == "tool"] == ["4"]
    record = json.loads(next((ws.root / "llm_calls").glob("*.json")).read_text())
    assert [c["input"] for c in record["tool_calls"]] == [{"value": 2}, {"value": 3}]
    assert record["tool_calls"][1]["result"] == STOPPED_RESULT and "not logged" not in json.dumps(record)


def test_agent_error_is_raised_after_logging(tmp_path):
    ws = Workspace(tmp_path / "w")
    tool = AgentTool("double", "d", Answer, lambda a: "2")
    server = Server(reply("", [call("double", {"value": 1})], finish="tool_calls"), httpx.Response(500, text="oom"))
    with pytest.raises(LLMError, match="HTTP 500"):
        llm_for(server, ws).run_agent(stage="repair", key="k", system="s", prompt="p", tools=[tool])
    record = json.loads(next((ws.root / "llm_calls").glob("*.json")).read_text())
    assert len(record["tool_calls"]) == 1 and "HTTP 500" in record["error"]


def test_helpers():
    assert extract_json('<think>{"a": 1}</think> Here: {"value": 2} thanks') == '{"value": 2}'
    assert extract_json('```json\n{"value": 2}\n```') == '{"value": 2}'
    assert endpoint_is_private("http://127.0.0.1:8080/v1") and endpoint_is_private("http://172.16.4.2/v1")
    assert not endpoint_is_private("https://api.example.com/v1") and not endpoint_is_private(None)


def test_llm_check_reports_each_check(tmp_path):
    from omop_agent.llm.check import EXPECTED, PIPELINE_SCHEMAS, run_checks

    choices = [{"source_code": c, "chosen_concept_id": min(ids), "equivalence": "EQUAL" if min(ids) else "UNMATCHED",
                "confidence": 0.9, "rationale": "r"} for c, ids in EXPECTED.items()]
    schema_ok = [reply("{") for _ in PIPELINE_SCHEMAS]
    server = Server(
        *schema_ok,
        reply(json.dumps({"choices": choices})),
        reply("", [call("count_records", {"table": "condition_occurrence"})], finish="tool_calls"),
        reply("There are 412 records."),
    )
    report = run_checks(llm_for(server))
    assert report.ok, report.checks
    assert [c.name for c in report.checks][-2:] == ["structured answer (code mapping)", "tool call round trip"]
    assert all(r["max_tokens"] == 1 for r in server.requests[: len(PIPELINE_SCHEMAS)])

    # a server that cannot compile a schema stops the check there, with the fix in the detail
    refused = Server(httpx.Response(400, text="failed to parse grammar"), *schema_ok[1:])
    report = run_checks(llm_for(refused))
    assert not report.ok and "structured_output: json_object" in report.checks[0].detail
    assert len(report.checks) == len(PIPELINE_SCHEMAS)


def test_the_served_model_lookup_names_the_server_without_credentials(caplog):
    """answer_identity runs before any completion (resume.py): its GET /models failing, or an
    unusable llm.base_url, is a None identity and a warning naming scheme://host:port only."""

    def refuses(request):
        raise httpx.ConnectError(f"cannot connect to {request.url}", request=request)

    caplog.set_level("WARNING")
    assert llm_for(refuses, base_url=SECRET_URL, allow_http_key=True).answer_identity() is None
    assert "pw-secret" not in caplog.text and "q-secret" not in caplog.text and "http://llm:8080" in caplog.text
    for host in ("ll\x00m", "ex\udcff.com"):
        assert llm_for(Server(), base_url=f"http://user:pw-secret@{host}:8080/v1", allow_http_key=True).answer_identity() is None
    assert "pw-secret" not in caplog.text


def test_a_request_that_cannot_be_encoded_is_not_called_a_url_problem(tmp_path):
    """A lone surrogate in the prompt cannot be sent as UTF-8: the error says so, rather than
    blaming llm.base_url (both are UnicodeErrors), and nothing is sent or retried. With a workspace
    (every pipeline run) the call record and the audit line are still written, so the error that
    reaches the stage is this LLMError, not a UnicodeEncodeError from writing the record."""
    ws = Workspace(tmp_path / "w")
    server = Server(reply('{"value": 1}'))
    sleeps: list[float] = []
    with pytest.raises(LLMError) as e:
        llm_for(server, ws, sleeps).structured(stage="s", key="k\udcff", system="", prompt="bad \ud800 text",
                                               output=Answer)
    msg = str(e.value)
    assert "llm.base_url" not in msg and "could not be encoded" in msg, msg
    assert server.requests == [] and sleeps == []
    assert e.value.__cause__ is None and e.value.__suppress_context__
    [path] = (ws.root / "llm_calls").glob("*.json")
    record = json.loads(path.read_text())
    assert record["prompt"] == "bad \ud800 text" and "could not be encoded" in record["error"]
    [logged] = [a for a in ws.read_audit() if a["event"] == "llm_call"]
    assert logged["key"] == "k\ufffd" and "could not be encoded" in logged["error"]


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
def test_no_credential_reaches_the_log_at_any_level(level, caplog):
    """httpx logs every request at INFO with the full URL (user, password, query): with logging
    configured at INFO or below (a --verbose flag, basicConfig), no credential is written."""

    def ok(request):
        if request.method == "GET":  # /models
            return httpx.Response(200, json={"data": [{"id": "m"}]})
        return httpx.Response(200, json=reply('{"value": 1}'))

    caplog.set_level(level)  # the root logger, as basicConfig(level=...) sets it
    llm = llm_for(ok, base_url=SECRET_URL, allow_http_key=True)
    assert llm.answer_identity()["served_model"] == "m"
    assert llm.structured(stage="s", key="k", system="", prompt="p", output=Answer).value == 1
    assert "pw-secret" not in caplog.text and "q-secret" not in caplog.text, caplog.text


@pytest.mark.parametrize("url", ["http://10.0.0.5:8080/v1", "http://llm:8080/v1", "http://localhost.example.org/v1",
                                 "HTTP://10.0.0.5/v1"])
def test_the_api_key_is_never_sent_over_plain_http_to_another_machine(url, monkeypatch):
    """A key set for the model server stays unsent while llm.base_url is plain http to another host:
    every call refuses before a request is made, and the client carries no Authorization header."""
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "sk-PLAINHTTP")
    server = Server(reply('{"value": 1}'))
    llm = OpenAICompatibleLLM(LLMConfig(base_url=url), client=httpx.Client(transport=httpx.MockTransport(server)))
    assert "authorization" not in OpenAICompatibleLLM(LLMConfig(base_url=url)).client.headers
    with pytest.raises(LLMError) as e:
        llm.structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert "llm.allow_http_key" in str(e.value) and "https" in str(e.value)
    assert llm.answer_identity() is None
    assert server.requests == []


@pytest.mark.parametrize("url", ["https://10.0.0.5:8080/v1", "http://127.0.0.1:8080/v1", "http://127.8.0.1/v1",
                                 "http://localhost:11434/v1", "http://[::1]:8080/v1"])
def test_the_api_key_is_sent_over_https_or_to_this_machine(url, monkeypatch):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "sk-FINE")
    assert OpenAICompatibleLLM(LLMConfig(base_url=url)).client.headers["authorization"] == "Bearer sk-FINE"


def test_plain_http_to_another_machine_works_without_a_key_or_when_allowed(monkeypatch):
    server = Server(reply('{"value": 1}'))
    assert llm_for(server, base_url="http://10.0.0.5:8080/v1").structured(
        stage="s", key="k", system="", prompt="p", output=Answer).value == 1
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "sk-ALLOWED")
    cfg = LLMConfig(base_url="http://10.0.0.5:8080/v1", allow_http_key=True)
    assert OpenAICompatibleLLM(cfg).client.headers["authorization"] == "Bearer sk-ALLOWED"
    server = Server(reply('{"value": 2}'))
    assert llm_for(server, base_url="http://10.0.0.5:8080/v1", allow_http_key=True).structured(
        stage="s", key="k", system="", prompt="p", output=Answer).value == 2


@pytest.mark.parametrize("url", ["http://user:s3cret@10.0.0.5:8080/v1", "http://10.0.0.5:8080/v1?api_key=s3cret"])
def test_credentials_written_in_the_url_are_never_sent_over_plain_http_to_another_machine(url, monkeypatch):
    monkeypatch.delenv("OMOP_AGENT_LLM_API_KEY", raising=False)
    server = Server(reply('{"value": 1}'))
    llm = OpenAICompatibleLLM(LLMConfig(base_url=url), client=httpx.Client(transport=httpx.MockTransport(server)))
    with pytest.raises(LLMError) as e:
        llm.structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert "llm.allow_http_key" in str(e.value) and "s3cret" not in str(e.value)
    assert llm.answer_identity() is None  # the model list is not asked for either
    assert server.requests == []


@pytest.mark.parametrize("url", ["ftp://10.0.0.5/v1", "ws://localhost/v1", "10.0.0.5:8080/v1"])
def test_the_api_key_is_sent_only_where_https_or_this_machine_is_certain(url, monkeypatch):
    """Only https, or http to this machine, carries the key: any other scheme is refused."""
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "sk-ODD")
    assert "authorization" not in OpenAICompatibleLLM(LLMConfig(base_url=url)).client.headers


def test_llm_check_reports_the_refusal_without_a_wrong_hint(monkeypatch):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "sk-PLAINHTTP")
    llm = OpenAICompatibleLLM(LLMConfig(base_url="http://10.0.0.5:8080/v1"))
    ok, detail = llm.schema_accepted(Answer)
    assert not ok and "llm.allow_http_key" in detail and "structured_output" not in detail


@pytest.fixture
def private_ca_server(tmp_path):
    """An https chat-completions server on this machine whose certificate a private CA signed."""
    import http.server
    import shutil
    import ssl
    import subprocess
    import threading

    if shutil.which("openssl") is None:
        pytest.skip("openssl is not installed")

    def run(*args):
        subprocess.run(["openssl", *args], check=True, capture_output=True, cwd=tmp_path)

    run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days", "2",
        "-subj", "/CN=omop-agent test CA", "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-addext", "subjectKeyIdentifier=hash")
    run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "srv.key", "-out", "srv.csr", "-subj", "/CN=127.0.0.1")
    (tmp_path / "ext.cnf").write_text("subjectAltName=IP:127.0.0.1\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
                                      "extendedKeyUsage=serverAuth\nauthorityKeyIdentifier=keyid\n")
    run("x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-out", "srv.pem",
        "-days", "2", "-extfile", "ext.cnf")
    body = json.dumps(reply('{"value": 7}')).encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("content-length", 0)))
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(tmp_path / "srv.pem", tmp_path / "srv.key")
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"https://127.0.0.1:{httpd.server_address[1]}/v1", tmp_path / "ca.pem"
    httpd.shutdown()


def test_https_to_a_server_whose_certificate_a_private_ca_signed(private_ca_server, monkeypatch):
    """The remedy the key refusal names, https, works for a server on the site's network: llm.ca_file
    names the CA that signed its certificate (the system's CAs do not know it)."""
    url, ca = private_ca_server
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "sk-TLS")
    with pytest.raises((LLMUnavailable, LLMError)):
        llm = OpenAICompatibleLLM(LLMConfig(base_url=url, http_retries=0))
        llm._sleep = lambda s: None
        llm.structured(stage="s", key="k", system="", prompt="p", output=Answer)
    llm = OpenAICompatibleLLM(LLMConfig(base_url=url, ca_file=ca))
    assert llm.structured(stage="s", key="k", system="", prompt="p", output=Answer).value == 7


def test_ca_file_is_read_relative_to_the_project(tmp_path):
    from omop_agent.config import load_config

    (tmp_path / "omop_agent.yaml").write_text(
        "name: x\nsource: {type: csv, path: ./data}\ntarget: {url: 'postgresql://u@h/d'}\nllm: {ca_file: certs/ca.pem}\n")
    assert load_config(tmp_path / "omop_agent.yaml").llm.ca_file == (tmp_path / "certs/ca.pem").resolve()


@pytest.mark.parametrize("without_key, passes", [(401, True), (403, True), (200, False), (204, False), (404, False), (503, False)])
def test_llm_check_fails_when_the_server_accepts_a_request_without_the_key(monkeypatch, without_key, passes):
    """With a key configured, one request is sent without it. A server that does not refuse it (an
    image that does not read the key it was given, or a key lost on the way) is open to its network."""
    from omop_agent.llm.check import run_checks

    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "sk-KEYED-CHECK")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        if "authorization" not in request.headers:
            return httpx.Response(without_key, json={"error": "x"})
        return httpx.Response(400, text="failed to parse grammar")  # the keyed requests: not what this tests

    llm = OpenAICompatibleLLM(LLMConfig(base_url="http://127.0.0.1:8080/v1"),
                              client=httpx.Client(transport=httpx.MockTransport(handler),
                                                  headers={"Authorization": "Bearer sk-KEYED-CHECK"}))
    first = run_checks(llm, schemas=False).checks[0]
    assert first.name == "requests without the key are refused" and first.ok is passes, first
    assert None in seen and seen.count(None) == 1  # one request without the key
    if not passes:
        assert "sk-KEYED-CHECK" not in first.detail
        if 200 <= without_key < 300:
            assert "accepts requests without a key" in first.detail
        else:  # an answer that says nothing about the key is not "open"
            assert "accepts" not in first.detail and "could not tell" in first.detail and f"HTTP {without_key}" in first.detail
            assert "expected 401" in first.detail and "503 means the model is still loading" in first.detail


def test_llm_check_sends_no_request_without_the_key_when_none_is_configured(monkeypatch):
    from omop_agent.llm.check import run_checks

    monkeypatch.delenv("OMOP_AGENT_LLM_API_KEY", raising=False)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(400, text="failed to parse grammar")

    llm = OpenAICompatibleLLM(LLMConfig(base_url="http://127.0.0.1:8080/v1"),
                              client=httpx.Client(transport=httpx.MockTransport(handler)))
    report = run_checks(llm, schemas=False)
    assert "requests without the key are refused" not in [c.name for c in report.checks]


def _keyed_check_entry(llm):
    from omop_agent.llm.check import CheckReport, _check_key_is_required

    report = CheckReport(provider=llm.provider, model=llm.model)
    _check_key_is_required(llm, report)
    return [c for c in report.checks if c.name == "requests without the key are refused"]


def _open_keyed_llm(monkeypatch):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "sk-Q4KEY0123456789")
    return OpenAICompatibleLLM(
        LLMConfig(base_url="http://127.0.0.1:8080/v1"),
        client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})),
                            headers={"Authorization": "Bearer sk-Q4KEY0123456789"}))


@pytest.mark.parametrize("how", ["method returns None", "method missing", "key would not be sent"])
def test_llm_check_fails_when_a_key_is_configured_and_no_request_without_it_could_be_sent(monkeypatch, how):
    """A configured key must never skip the check: nothing may pass when the probe cannot run."""
    llm = _open_keyed_llm(monkeypatch)
    if how == "method returns None":
        llm.probe_without_key = lambda: None
    elif how == "method missing":
        class NoProbe(OpenAICompatibleLLM):
            probe_without_key = property(lambda s: (_ for _ in ()).throw(AttributeError()))
        llm.__class__ = NoProbe
    else:  # http to another machine without llm.allow_http_key: the client does not send the key
        llm = OpenAICompatibleLLM(LLMConfig(base_url="http://10.0.0.5:8080/v1"),
                                  client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200))))
    (entry,) = _keyed_check_entry(llm)
    assert entry.ok is False and "could not send a request without the key" in entry.detail, entry
    assert "sk-Q4KEY0123456789" not in entry.detail


@pytest.mark.parametrize("make", ["missing", "directory", "not_pem"])
def test_an_unusable_ca_file_is_named_by_its_setting(tmp_path, make):
    """A missing, directory or non-PEM llm.ca_file fails at once with the setting's name and what is
    wrong with the path, not with the ssl module's bare error."""
    path = tmp_path / "ca.pem"
    if make == "directory":
        path.mkdir()
    elif make == "not_pem":
        path.write_text("not a certificate\n")
    with pytest.raises(ValueError) as e:
        OpenAICompatibleLLM(LLMConfig(base_url="https://models.example.org/v1", ca_file=path))
    msg = str(e.value)
    assert "llm.ca_file" in msg and str(path) in msg
    assert {"missing": "does not exist", "directory": "is not a file", "not_pem": "PEM"}[make] in msg


class EchoingRefusal:
    """A server that refuses every request and echoes the Authorization header in its body."""

    def __init__(self, status=401):
        self.status, self.requests, self.authorization = status, 0, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        self.authorization.append(request.headers.get("authorization"))
        return httpx.Response(self.status, text=f"bad credentials: {request.headers.get('authorization')}")


@pytest.mark.parametrize("status", [401, 403])
def test_refused_credentials_stop_at_the_first_call_and_name_the_setting(monkeypatch, tmp_path, status):
    """A model server that refuses the credentials answers the same to every later call: the first
    refusal raises LLMCredentialsRefused (which no stage takes for "no model, carry on"), naming
    llm.api_key_env and the variable, never the key; later calls raise it again without a request."""
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "sk-SECRET-123")
    server = EchoingRefusal(status)
    ws = Workspace(tmp_path / "w")
    llm = llm_for(server, ws)
    for _ in range(3):  # three mapping batches
        with pytest.raises(LLMCredentialsRefused) as e:
            llm.structured(stage="vocab_map", key="batch", system="", prompt="p", output=Answer)
        msg = str(e.value)
        assert f"HTTP {status}" in msg and "llm.api_key_env" in msg and "OMOP_AGENT_LLM_API_KEY" in msg
        assert "sk-SECRET" not in msg
        assert not isinstance(e.value, (LLMUnavailable, LLMError))
    assert server.requests == 1
    assert server.authorization == ["Bearer sk-SECRET-123"]  # the key was sent, and echoed back
    with pytest.raises(LLMCredentialsRefused):
        llm.run_agent(stage="repair", key="k", system="", prompt="p", tools=[])
    assert server.requests == 1
    assert "sk-SECRET" not in json.dumps(ws.read_audit())


def test_refused_credentials_are_not_taken_for_a_missing_model_by_the_stages(monkeypatch, tmp_path):
    """The mapper's batches and the source annotation carry on without a model when it is
    unavailable; a refused credential is not that, and stops them."""
    from omop_agent.config import ProjectConfig
    from omop_agent.models import ColumnProfile, SourceProfile, TableProfile
    from omop_agent.profiling.annotate import annotate
    from omop_agent.vocab.mapper import _VocabMapper

    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "sk-SECRET-123")
    cfg = ProjectConfig.model_validate({"name": "x", "source": {"type": "csv", "path": str(tmp_path)},
                                        "target": {"url": "postgresql://u@h/d"}})
    server = EchoingRefusal()
    vm = _VocabMapper(None, llm_for(server), cfg, "SRC")
    with pytest.raises(LLMCredentialsRefused):
        vm._call("batch:1", "prompt")
    profile = counted(SourceProfile(source_type="csv", generated_at="2026-12-14T00:00:00Z", min_cell_count=5, tables=[TableProfile(name="t", n_rows=10, columns=[ColumnProfile(
        name="c", dtype="text", inferred_type="string", n_rows=10, n_null=0, n_distinct=2, pct_null=0.0, unique=False)])]))
    with pytest.raises(LLMCredentialsRefused):
        annotate(profile, cfg, llm_for(EchoingRefusal()))


def test_llm_check_reports_refused_credentials_as_a_failed_check(monkeypatch):
    from omop_agent.llm.check import run_checks

    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "sk-SECRET-123")
    report = run_checks(llm_for(EchoingRefusal(403)), schemas=True)
    assert not report.ok and report.checks
    # the keyless probe (a 403 without the key is what it expects) passes; the refusal is the first failed check
    failed = next(c for c in report.checks if not c.ok)
    assert "llm.api_key_env" in failed.detail
    assert all("sk-SECRET" not in c.detail for c in report.checks)


def test_a_tool_that_stops_ends_the_agent_run_without_telling_the_model(tmp_path):
    """ToolStopped (the database failed under a repair tool) is re-raised by the tool loop, live and
    replayed: the model gets no tool result for it and no further request is made; the live call is
    still logged."""
    from omop_agent.llm import ReplayLLM, ToolStopped
    from omop_agent.llm.replay import save_recording

    def stops(a: Answer) -> str:
        raise ToolStopped("the database could not run the check of this edit (OperationalError)")

    tool = AgentTool("double", "double a value", Answer, stops)
    server = Server(reply("", [call("double", {"value": 4})], finish="tool_calls"), reply("never sent"))
    ws = Workspace(tmp_path / "w")
    with pytest.raises(ToolStopped):
        llm_for(server, ws).run_agent(stage="repair", key="k", system="s", prompt="p", tools=[tool])
    assert len(server.requests) == 1  # the result was never sent back
    record = json.loads(next((ws.root / "llm_calls").glob("*.json")).read_text())
    assert "could not run the check" in record["error"]

    save_recording(tmp_path / "rec", "repair", "k", {"kind": "agent", "tool_calls": [
        {"name": "double", "input": {"value": 4}}], "final_text": "done"})
    with pytest.raises(ToolStopped):
        ReplayLLM(tmp_path / "rec").run_agent(stage="repair", key="k", system="s", prompt="p", tools=[tool])


def test_a_401_with_no_key_set_says_no_key_was_sent(monkeypatch):
    """With no API key in any llm.api_key_env variable, a 401 does not say that credentials were
    refused (none were sent): it says no key was sent and names the variables that supply one."""
    from omop_agent.llm import LLMCredentialsRefused

    monkeypatch.delenv("OMOP_AGENT_LLM_API_KEY", raising=False)
    with pytest.raises(LLMCredentialsRefused) as e:
        llm_for(EchoingRefusal(401)).structured(stage="s", key="k", system="", prompt="p", output=Answer)
    msg = str(e.value)
    assert "refused the credentials" not in msg
    assert "no API key was sent" in msg and "llm.api_key_env" in msg and "OMOP_AGENT_LLM_API_KEY" in msg


def test_the_annotation_falls_back_with_a_warning_when_no_model_answers(tmp_path, caplog):
    """No model (provider none, or no recording): the annotation uses its heuristics, and says so in
    a warning naming the error type, with nothing of the source data."""
    from omop_agent.config import ProjectConfig
    from omop_agent.llm import NullLLM
    from omop_agent.models import ColumnProfile, SourceProfile, TableProfile
    from omop_agent.profiling.annotate import annotate

    cfg = ProjectConfig.model_validate({"name": "x", "source": {"type": "csv", "path": str(tmp_path)},
                                        "target": {"url": "postgresql://u@h/d"}})
    profile = counted(SourceProfile(source_type="csv", generated_at="2026-12-14T00:00:00Z", min_cell_count=5, tables=[
        TableProfile(name="t", n_rows=10, columns=[ColumnProfile(
            name="c", dtype="text", inferred_type="string", n_rows=10, n_null=0, n_distinct=2, pct_null=0.0,
            unique=False, top_values=[{"value": "Nakato Sarah", "count": 9}])])]))
    with caplog.at_level("WARNING"):
        annotate(profile, cfg, NullLLM())
    [w] = [r for r in caplog.records if "heuristic" in r.getMessage()]
    assert "LLMUnavailable" in w.getMessage() and "Nakato" not in w.getMessage()


def test_a_refusal_of_the_model_list_stops_the_run_like_a_refused_completion(monkeypatch, tmp_path):
    """A resumed design asks GET /models before its first completion: a 401 there is a refused
    credential (the run stops, nothing more is sent), not "the server did not say its model"."""
    from omop_agent.llm import LLMCredentialsRefused

    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "sk-SECRET-123")
    requests: list[str] = []

    def refuses(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(401, text="invalid api key")

    ws = Workspace(tmp_path / "w")
    llm = llm_for(refuses, ws)
    with pytest.raises(LLMCredentialsRefused, match="OMOP_AGENT_LLM_API_KEY"):
        llm.answer_identity()
    with pytest.raises(LLMCredentialsRefused):
        llm.structured(stage="design", key="plan", system="", prompt="p", output=Answer)
    assert requests == ["/v1/models"]
    assert [e["event"] for e in ws.read_audit()].count("llm_credentials_refused") == 1


@pytest.mark.parametrize("body, about_the_key", [
    ({"error": {"message": "model gpt-oss-120b is not enabled for this project"}}, False),
    ({"error": {"message": "Invalid API key: sk-SECRET-123"}}, True),
    ({"error": {"message": "you are not authorized to use model gpt-oss-120b"}}, False),
    ({"error": {"message": "token limit exceeded for this organisation"}}, False),
    ({"error": {"message": "Authentication failed"}}, True),
])
def test_a_403_keeps_the_servers_reason_and_blames_the_key_only_when_the_reason_does(monkeypatch, body,
                                                                                     about_the_key):
    from omop_agent.llm import LLMCredentialsRefused

    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "sk-SECRET-123")
    with pytest.raises(LLMCredentialsRefused) as e:
        llm_for(Server(httpx.Response(403, json=body))).structured(stage="s", key="k", system="", prompt="p",
                                                                    output=Answer)
    msg = str(e.value)
    assert "HTTP 403" in msg and "sk-SECRET" not in msg
    assert body["error"]["message"].replace("sk-SECRET-123", "***") in msg
    assert ("check that key" in msg) is about_the_key
    assert "OMOP_AGENT_LLM_API_KEY" in msg



B1_KEY = "sk-Ab/cd+ef/GH1234567890xyz"  # with characters some JSON writers escape and URLs encode
B1_CASES = {
    "plain echo": f"invalid token: Bearer {B1_KEY}",
    "error.message echo": json.dumps({"error": {"message": f"invalid key {B1_KEY}"}}),
    "escaped slash in another field": json.dumps({"detail": "bad", "got": f"Bearer {B1_KEY}"}).replace("/", "\\/"),
    "server-masked prefix": f"Incorrect API key provided: {B1_KEY[:12]}*****{B1_KEY[-4:]}",
    "url-encoded": "bad key " + B1_KEY.replace("/", "%2F").replace("+", "%2B"),
    "split across lines": f"bad key {B1_KEY[:10]}\n{B1_KEY[10:]}",
}


def _b1_leaks(msg: str) -> list[str]:
    from urllib.parse import quote

    pieces = (B1_KEY, B1_KEY[:10], B1_KEY[10:], B1_KEY[:12], B1_KEY[-12:], B1_KEY.replace("/", "\\/"),
              B1_KEY.replace("/", "%2F"), quote(B1_KEY, safe=""))
    return [x for x in pieces if x in msg]


@pytest.mark.parametrize("wrapped", [False, True], ids=["as sent", "in error.message"])
@pytest.mark.parametrize("status", [401, 403, 400, 500])
@pytest.mark.parametrize("case", list(B1_CASES))
def test_no_form_of_the_key_a_server_echoes_reaches_an_error(monkeypatch, case, status, wrapped):
    """A refusal shows the status line and at most the server's JSON error message or code, never
    the raw body; that, and the body other errors show, has the key masked in whatever form the
    server wrote it (escaped, URL-encoded, split, masked by the server but for a prefix), and
    anything after Bearer or Basic."""
    from omop_agent.llm import LLMCredentialsRefused

    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", B1_KEY)
    body = B1_CASES[case]
    if wrapped:
        body = json.dumps({"error": {"message": body}})
    sent: list[str | None] = []

    def server(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get("authorization"))
        return httpx.Response(status, text=body, headers={"content-type": "application/json" if wrapped else "text/plain"})

    llm = llm_for(server, base_url="https://llm.example.org/v1", http_retries=0)
    with pytest.raises((LLMCredentialsRefused, LLMError)) as e:
        llm.structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert sent[0] == f"Bearer {B1_KEY}"
    msg = str(e.value)
    assert f"{status}" in msg
    assert _b1_leaks(msg) == []


def test_a_refusal_shows_the_json_error_code_when_there_is_no_message(monkeypatch):
    from omop_agent.llm import LLMCredentialsRefused

    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", B1_KEY)
    with pytest.raises(LLMCredentialsRefused) as e:
        llm_for(Server(httpx.Response(403, json={"error": {"code": "model_not_allowed"}, "echo": B1_KEY})),
                base_url="https://llm.example.org/v1").structured(stage="s", key="k", system="", prompt="p",
                                                                   output=Answer)
    assert "403 Forbidden: model_not_allowed" in str(e.value) and _b1_leaks(str(e.value)) == []


# ---- what an error shows of the server's answer --------------------------------------------------
SHORT_PASSWORD = "Ab3/x9z"  # a short password in llm.base_url (written there URL-encoded)
_B64 = base64.b64encode
PATHS = {401: "refusal", 403: "refusal", 400: "error", 500: "error", 200: "unexpected"}


def _said(monkeypatch, status, body, ctype="application/json", ws=None, prompt="p"):
    """The error message of one structured call answered ``status`` with ``body``."""
    from omop_agent.llm import LLMCredentialsRefused

    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", B1_KEY)
    llm = llm_for(Server(httpx.Response(status, content=body.encode(), headers={"content-type": ctype})), ws,
                  base_url="https://user:Ab3%2Fx9z@llm.example.org/v1", http_retries=0)
    with pytest.raises((LLMCredentialsRefused, LLMError)) as e:
        llm.structured(stage="s", key="k", system="", prompt=prompt, output=Answer)
    return str(e.value)


def _b64_leaks(msg: str) -> list[str]:
    """Runs of 8 or more characters of a secret's base64 (at each byte alignment) found in ``msg``."""
    found = []
    for secret in (B1_KEY, SHORT_PASSWORD, f"Bearer {B1_KEY}"):
        for k in range(3):
            enc = _B64(b"\0" * k + secret.encode()).decode()[4 if k else 0:]
            found += [enc[i:i + 8] for i in range(len(enc) - 8) if enc[i:i + 8] in msg]
    return found


SECRET_FORMS = {
    "base64 of the key": _B64(B1_KEY.encode()).decode(),
    "base64 of the header": _B64(f"Bearer {B1_KEY}".encode()).decode(),
    "short password": SHORT_PASSWORD,
    "short password URL-encoded": "Ab3%2Fx9z",
    "short password base64": _B64(SHORT_PASSWORD.encode()).decode(),
}


@pytest.mark.parametrize("where", ["error.message", "body"])
@pytest.mark.parametrize("status", list(PATHS), ids=[f"{s} {p}" for s, p in PATHS.items()])
@pytest.mark.parametrize("form", list(SECRET_FORMS))
def test_no_encoding_of_a_secret_reaches_an_error_on_any_path(monkeypatch, form, status, where):
    """A refusal, another error answer and an unexpected answer each show the status line and at most
    the server's own error text, masked; never the body. Base64 of the key (alone or inside a header
    value) and a short password from llm.base_url are masked as well."""
    text = f"rejected: {SECRET_FORMS[form]}"
    body = json.dumps({"error": {"message": text}}) if where == "error.message" else text
    msg = _said(monkeypatch, status, body, "application/json" if where == "error.message" else "text/plain")
    assert f"{status}" in msg
    assert SHORT_PASSWORD not in msg and "Ab3%2Fx9z" not in msg and _b64_leaks(msg) == [] and _b1_leaks(msg) == []
    if where == "error.message":
        assert "rejected" in msg  # the server's own message is kept, masked
    else:
        assert "rejected" not in msg and "text/plain" not in msg  # never the body, nor its headers


@pytest.mark.parametrize("status", list(PATHS), ids=[f"{s} {p}" for s, p in PATHS.items()])
def test_an_answer_without_an_error_message_shows_only_its_status(monkeypatch, status):
    """With no error message of the server's own, an error shows the status code and its standard
    phrase: nothing the server wrote, a header such as its content type included."""
    msg = _said(monkeypatch, status, "AL 20/120 tabs, 7 patients", "text/x-artemether-seven")
    assert f"{status} {httpx.codes.get_reason_phrase(status)}" in msg
    for server_text in ("artemether", "x-", "text/", "AL 20", "patients"):
        assert server_text not in msg, server_text


@pytest.mark.parametrize("status", [400, 500, 200])
@pytest.mark.parametrize("body,kept", [
    (json.dumps({"object": "error", "message": "maximum context length is 4096 tokens", "code": 400}),
     "maximum context length is 4096 tokens"),  # an older vLLM: a top-level message
    (json.dumps({"detail": "Model qwen-x does not exist"}), "Model qwen-x does not exist"),  # FastAPI
    (json.dumps({"error": "model 'qwen-x' not found, try pulling it first"}), "model 'qwen-x' not found"),  # Ollama
    (json.dumps({"error": {"code": "context_length_exceeded"}}), "context_length_exceeded"),
])
def test_what_a_server_says_about_an_error_is_kept(monkeypatch, status, body, kept):
    assert kept in _said(monkeypatch, status, body)


@pytest.mark.parametrize("status", [500, 200])
def test_an_answer_that_is_not_json_shows_neither_its_body_nor_its_content_type(monkeypatch, status):
    page = "<html><title>Sign in to Example SSO</title><body>CUDA out of memory</body></html>"
    msg = _said(monkeypatch, status, page, "text/html; charset=utf-8")
    assert f"HTTP {status}" in msg and "text/html" not in msg
    assert "Sign in" not in msg and "CUDA" not in msg and "charset" not in msg


PROMPT_WITH_VALUES = ("Source vocabulary DRUG. Terms:\n1. code AL; description 'AL 20/120 tabs'; 37 records\n"
                      "2. code PCM; description 'paracetamol 500mg'")


@pytest.mark.parametrize("echo", ["one field", "whole request"])
def test_a_validation_error_that_echoes_the_request_keeps_it_out_of_error_audit_and_rationale(tmp_path, monkeypatch,
                                                                                              echo):
    """A FastAPI 422 (``detail`` a list whose ``input`` echoes what was sent) is not read: the error,
    the audit log and the mapping rationale built from it carry none of the prompt."""
    from omop_agent.config import ProjectConfig
    from omop_agent.vocab.mapper import _VocabMapper

    def server(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)
        echoed = sent["messages"][1]["content"] if echo == "one field" else sent
        return httpx.Response(422, json={"detail": [{"type": "string_too_long", "loc": ["body", "messages", 1, "content"],
                                                     "msg": "String should have at most 64 characters",
                                                     "input": echoed}]})

    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", B1_KEY)
    ws = Workspace(tmp_path / "w")
    cfg = ProjectConfig.model_validate({"name": "x", "source": {"type": "csv", "path": str(tmp_path)},
                                        "target": {"url": "postgresql://u@h/d"}})
    llm = llm_for(server, ws, base_url="https://llm.example.org/v1", http_retries=0)
    with pytest.raises(LLMError) as e:
        llm.structured(stage="mapping", key="DRUG:1", system="s", prompt=PROMPT_WITH_VALUES, output=Answer)
    rationale = _VocabMapper(None, llm, cfg, "DRUG")._call("DRUG:2", PROMPT_WITH_VALUES)
    audit = (tmp_path / "w" / "audit.jsonl").read_text()
    assert "HTTP 422" in str(e.value) and "application/json" not in str(e.value)
    assert "HTTP 422" in audit  # the error is in the audit log: what it carries is checked below
    for text in (str(e.value), rationale, audit):
        assert "AL 20/120" not in text and "37 records" not in text and "paracetamol" not in text


@pytest.mark.parametrize("said", ["Basic authentication failed", "Bearer token expired", "Bearer realm required"])
def test_words_after_bearer_or_basic_are_kept_when_they_are_not_a_credential(monkeypatch, said):
    from omop_agent.llm import LLMCredentialsRefused

    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", B1_KEY)
    with pytest.raises(LLMCredentialsRefused) as e:
        llm_for(Server(httpx.Response(403, json={"error": {"message": said}})),
                base_url="https://llm.example.org/v1").structured(stage="s", key="k", system="", prompt="p",
                                                                   output=Answer)
    assert said in str(e.value) and "check that key" in str(e.value)


@pytest.mark.parametrize("token", ["xK9_unrelated-T0ken", "sk-other-K3y99", "dXNlcjpwYXNz", "YWJj+ZGVm", "abc.def.ghi"])
@pytest.mark.parametrize("scheme", ["Bearer", "Basic"])
def test_a_credential_after_bearer_or_basic_is_masked_whether_or_not_it_is_configured(monkeypatch, scheme, token):
    from omop_agent.llm import LLMCredentialsRefused

    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", B1_KEY)
    with pytest.raises(LLMCredentialsRefused) as e:
        llm_for(Server(httpx.Response(403, json={"error": {"message": f"bad header: {scheme} {token} rejected"}})),
                base_url="https://llm.example.org/v1").structured(stage="s", key="k", system="", prompt="p",
                                                                   output=Answer)
    assert token not in str(e.value) and f"{scheme} *** rejected" in str(e.value)


# ---- an unusable answer names its defect; list-root errors; short secrets -------------------------
@pytest.mark.parametrize("body,ctype,defect", [
    ('{"choices": []}', "application/json", "`choices` is empty"),
    ('{"id": "x", "object": "chat.completion"}', "application/json", "no `choices`"),
    ('{"message": {"role": "assistant", "content": "AL 20/120 tabs"}}', "application/json", "no `choices`"),
    ('{"object": "text_completion", "choices": [{"text": "AL 20/120 tabs", "finish_reason": "stop"}]}',
     "application/json", "`choices[0]` has no `message` (finish_reason: stop)"),
    ('{"choices": [{"finish_reason": "content_filter"}]}', "application/json",
     "`choices[0]` has no `message` (finish_reason: content_filter)"),
    ('{"choices": [{"finish_reason": "AL 20/120 tabs, 37 records, paracetamol"}]}', "application/json",
     "`choices[0]` has no `message` (finish_reason withheld)"),
    ('{"choices": [{"finish_reason": "Stop"}]}', "application/json", "`choices[0]` has no `message` (finish_reason withheld)"),
    ('{"choices": [{"finish_reason": "paracetamol 500 mg"}]}', "application/json",
     "`choices[0]` has no `message` (finish_reason withheld)"),
    ('{"choices": [{"finish_reason": "al_tabs_x"}]}', "application/json",
     "`choices[0]` has no `message` (finish_reason withheld)"),
    ('{"choices": [{"finish_reason": "tool_calls"}]}', "application/json",
     "`choices[0]` has no `message` (finish_reason: tool_calls)"),
    ('{"choices": [{"finish_reason": "stop\\n"}]}', "application/json",
     "`choices[0]` has no `message` (finish_reason withheld)"),
    ('{"choices": ["AL 20/120 tabs"]}', "application/json", "`choices[0]` is not an object"),
    ('[{"choices": []}]', "application/json", "not a JSON object"),
    ("AL 20/120 tabs", "text/plain", "not JSON"),
])
def test_an_answer_the_client_cannot_use_names_its_defect_and_nothing_of_its_content(monkeypatch, body, ctype, defect):
    msg = _said(monkeypatch, 200, body, ctype)
    assert "unexpected response" in msg and "HTTP 200" in msg and defect in msg, msg
    assert "AL 20/120" not in msg and "paracetamol" not in msg and "37" not in msg and "Stop" not in msg
    assert "al_tabs" not in msg


@pytest.mark.parametrize("status", [400, 403])
def test_an_error_body_whose_root_is_a_list_is_read(monkeypatch, status):
    body = json.dumps([{"error": {"code": status, "message": "model not found: gemini-x", "status": "NOT_FOUND"}}])
    assert "model not found: gemini-x" in _said(monkeypatch, status, body)


@pytest.mark.parametrize("status", [500, 401])
def test_a_body_that_is_not_read_is_said_to_be_withheld_with_its_size(monkeypatch, status):
    page = "upstream connect error: model worker OOM, request AL 20/120 tabs"
    msg = _said(monkeypatch, status, page, "text/plain")
    assert f"{len(page.encode())} bytes" in msg and "withheld" in msg and "AL 20/120" not in msg


def test_a_short_key_is_masked_in_any_case_and_inside_words(monkeypatch):
    """A short secret of 4 or more characters (vLLM's placeholder EMPTY) is masked wherever it
    appears, in any case, even inside a word: masking too much of an error is the safe way."""
    from omop_agent.llm import LLMCredentialsRefused

    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "EMPTY")
    llm = llm_for(Server(httpx.Response(400, json={"error": {"message": "The messages list is empty; key EMPTY."}})),
                  base_url="https://llm.example.org/v1", http_retries=0)
    with pytest.raises(LLMError) as e:
        llm.structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert "The messages list is ***; key ***." in str(e.value)
    with pytest.raises(LLMCredentialsRefused) as e:
        llm_for(Server(httpx.Response(401, json={"error": {"message": "no such key: EMPTY"}})),
                base_url="https://llm.example.org/v1").structured(stage="s", key="k", system="", prompt="p",
                                                                   output=Answer)
    assert "empty" not in str(e.value).lower()


@pytest.mark.parametrize("said", [
    "invalid credentials key-Ab3/x9z", "invalid credentials pwAb3/x9z", "invalid credentials Ab3/x9z_x",
    "invalid credentials ab3/x9z", "invalid credentials AB3/X9Z", "invalid credentials Ab3/\nx9z",
    "invalid credentials Ab3/ x9z", "invalid credentials Ab\n3/\nx9z", "invalid credentials A b 3 / x 9 z",
])
def test_a_short_password_is_masked_inside_a_longer_token_in_any_case_and_split_across_a_line(monkeypatch, said):
    msg = _said(monkeypatch, 400, json.dumps({"error": {"message": said}}))
    assert "invalid credentials" in msg, msg
    assert SHORT_PASSWORD.lower() not in re.sub(r"\s+", "", msg.lower()), msg


@pytest.mark.parametrize("key", [" abcd", "abcd ", "ab cd"])
def test_masking_a_credential_with_spaces_in_it_takes_linear_time(monkeypatch, key):
    import time

    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", key)
    llm = llm_for(Server(httpx.Response(200, json={})), base_url="https://llm.example.org/v1")
    for body in (" " * 1_000_000, "a" + " " * 1_000_000 + "x", (key.strip()[:2] + " " * 1000) * 1000):
        started = time.perf_counter()
        llm._mask(body)
        assert time.perf_counter() - started < 2
    assert "abcd" not in llm._mask(f"got {key.strip()} and A B C D here").lower().replace(" ", "")


def test_a_url_password_that_starts_with_a_space_is_masked_in_linear_time(monkeypatch):
    import time

    monkeypatch.delenv("OMOP_AGENT_LLM_API_KEY", raising=False)
    said = "password  abc refused" + " " * 1_000_000 + "."
    llm = llm_for(Server(httpx.Response(400, json={"error": {"message": said}})),
                  base_url="https://user:%20abc@llm.example.org/v1", http_retries=0)
    started = time.perf_counter()
    with pytest.raises(LLMError) as e:
        llm.structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert time.perf_counter() - started < 2
    assert "abc" not in str(e.value)


def test_a_reason_phrase_that_echoes_the_key_is_not_shown_over_http(monkeypatch):
    """The server's own status-line text is not shown: only the standard phrase for the status."""
    import http.server
    import threading

    from omop_agent.llm import LLMCredentialsRefused

    class Echo(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length", 0)))
            self.send_response(401, "bad key " + self.headers.get("authorization", "").split()[-1])
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Echo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", B1_KEY)
        llm = OpenAICompatibleLLM(LLMConfig(base_url=f"http://127.0.0.1:{server.server_port}/v1", http_retries=0), None)
        with pytest.raises(LLMCredentialsRefused) as e:
            llm.structured(stage="s", key="k", system="", prompt="p", output=Answer)
    finally:
        server.shutdown()
    assert B1_KEY not in str(e.value) and "HTTP 401" in str(e.value) and "Unauthorized" in str(e.value)


@pytest.mark.parametrize("status", [400, 500, 403])
def test_a_reason_phrase_that_echoes_the_key_is_not_shown(monkeypatch, status):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", B1_KEY)
    answer = httpx.Response(status, json={"error": {"message": "no"}},
                            extensions={"reason_phrase": f"bad key {B1_KEY}".encode()})
    llm = llm_for(Server(answer), base_url="https://llm.example.org/v1", http_retries=0)
    with pytest.raises((LLMError, LLMCredentialsRefused)) as e:
        llm.structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert B1_KEY not in str(e.value) and httpx.codes.get_reason_phrase(status) in str(e.value)


# keys of 4 to 7 characters with whitespace in them, as the server may echo them re-spaced
WHITESPACE_KEYS = [" abc", "a bc", "ab c", "abc ", "  ab", "a  b", " ab ", " a b ", "ab cd", " abcd", "a b c d",
                   "Zq9Y  01bW", "9b\tqZ ab\tZZ", "Z\taabZ ", " Z\tZa9 ", "Z\t Zb"]


def _respaced(key: str) -> list[str]:
    nonws = "".join(c for c in key if not c.isspace())
    cuts = [f"{key[:i]}{sep}{key[i:]}" for i in range(1, len(key)) for sep in (" ", "\n", " \n ")]
    dropped = [nonws] if len(nonws) >= 4 else []  # with 3 or fewer other characters, whitespace stays part of it
    return [key, key.upper(), *cuts, *(sep.join(nonws) for sep in (" ", "  ", "\n", "\t")), *dropped]


@pytest.mark.parametrize("key", WHITESPACE_KEYS)
def test_a_key_with_whitespace_in_it_is_masked_as_written_and_re_spaced(monkeypatch, key):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", key)
    llm = llm_for(Server(httpx.Response(200, json={})), base_url="https://llm.example.org/v1")
    nonws = "".join(c for c in key if not c.isspace()).lower()
    for said in [f"got {x} here" for x in _respaced(key)] + [f"got{key}here", f"got{key.upper()}here"]:
        masked = llm._mask(said).lower()
        assert nonws not in "".join(masked.split()).replace("gothere", ""), (said, masked)


@pytest.mark.parametrize("key", WHITESPACE_KEYS)
def test_a_key_with_whitespace_in_it_is_masked_whole_after_its_scheme(monkeypatch, key):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", key)
    llm = llm_for(Server(httpx.Response(200, json={})), base_url="https://llm.example.org/v1")
    nonws = "".join(key.split()).lower()
    for said in (f"Authorization: Bearer {key}", f"Authorization: Bearer {key} was refused"):
        shown = "".join(llm._mask(said).split()).lower()
        run = max((n for n in range(1, len(nonws) + 1) for i in range(len(nonws) - n + 1) if nonws[i:i + n] in shown),
                  default=0)
        assert run < min(4, len(nonws)), (said, llm._mask(said))


@pytest.mark.parametrize("key", [k for k in WHITESPACE_KEYS if len("".join(k.split())) < 4])
def test_a_short_key_with_whitespace_in_it_is_not_masked_inside_other_words(monkeypatch, key):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", key)
    llm = llm_for(Server(httpx.Response(200, json={})), base_url="https://llm.example.org/v1")
    said = f"no column x{''.join(key.split())}x in the table"
    assert llm._mask(said) == said


@pytest.mark.parametrize("key", ["ab\tcd", "Zq9Y\t01bW-77", 'Zq"9Y\\01bW'])
def test_a_key_quoted_as_json_text_in_an_error_is_masked(monkeypatch, key):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", key)
    llm = llm_for(Server(httpx.Response(200, json={})), base_url="https://llm.example.org/v1")
    for quoted in (json.dumps(key), json.dumps(key, ensure_ascii=False)):
        masked = llm._mask(f'bad request: {{"api_key": {quoted}}}')
        assert quoted[1:-1] not in masked and "bad request" in masked, masked


@pytest.mark.parametrize("key", WHITESPACE_KEYS)
def test_masking_a_key_with_whitespace_in_it_is_fast_on_whitespace(monkeypatch, key):
    import time

    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", key)
    llm = llm_for(Server(httpx.Response(200, json={})), base_url="https://llm.example.org/v1")
    for body in (" " * 1_000_000, " \n" * 500_000, (key.strip()[:1] + " ") * 500_000):
        started = time.perf_counter()
        llm._mask(body)
        assert time.perf_counter() - started < 2, body[:10]


@pytest.mark.parametrize("key", ["1qz1U", "7NYATx", "Zr8#;Yd", " 91ZZ", "Z\taabZ "])
def test_a_short_key_the_server_partly_masked_is_masked(monkeypatch, key):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", key)
    llm = llm_for(Server(httpx.Response(200, json={})), base_url="https://llm.example.org/v1")
    nonws = "".join(key.split()).lower()
    for said in (f"key {key[:4]}****{key[-4:]} invalid", f"key {key[:4]}**** invalid", f"key ****{key[-4:]} invalid",
                 f"key '{key[:3]}***{key[-3:]}' invalid"):
        shown = "".join(llm._mask(said).split()).lower()
        run = max((n for n in range(1, len(nonws) + 1) for i in range(len(nonws) - n + 1) if nonws[i:i + n] in shown),
                  default=0)
        assert run < 3 and "invalid" in shown, (said, llm._mask(said))


@pytest.mark.parametrize("key", ["1qz1U", "Zr8#;Yd"])
def test_stars_in_an_error_are_kept_when_what_is_around_them_is_not_the_key(monkeypatch, key):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", key)
    llm = llm_for(Server(httpx.Response(200, json={})), base_url="https://llm.example.org/v1")
    said = "field **name** is required; key sk-****wxyz is not known; pattern z1**md matched nothing"
    assert llm._mask(said) == said


def test_a_short_word_cut_off_in_an_error_is_kept_though_a_long_key_holds_it(monkeypatch):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "Zq9Y01bWtoK7mPx2")
    llm = llm_for(Server(httpx.Response(200, json={})), base_url="https://llm.example.org/v1")
    said = "invalid input: 'convert to...' and 'k7\u2026'"
    assert llm._mask(said) == said


@pytest.mark.parametrize("cut", ["...", "\u2026", "****"])
def test_a_key_the_server_shortened_around_dots_or_stars_is_masked(monkeypatch, cut):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "Zq9Y01bWtoK7mPx2")
    llm = llm_for(Server(httpx.Response(200, json={})), base_url="https://llm.example.org/v1")
    assert llm._mask(f"key Zq9Y{cut}mPx2 invalid") == "key *** invalid"


def test_a_password_echoed_json_escaped_with_its_other_letters_as_written_is_masked(monkeypatch):
    """A JSON writer that escapes quotes but writes other letters as they are (``ensure_ascii=False``)."""
    password = 'ä"bcdefg"ö'
    llm = llm_for(Server(httpx.Response(200, json={})),
                  base_url=f"https://user:{quote(password, safe='')}@llm.example.org/v1")
    shown = llm._mask(f"credentials {json.dumps(password, ensure_ascii=False)[1:-1]} rejected")
    assert shown == "credentials *** rejected"


def test_a_word_of_fewer_than_6_characters_in_an_error_is_kept_though_a_long_key_holds_it(monkeypatch):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", "Zq9Y01bWtoK7mPx2")
    llm = llm_for(Server(httpx.Response(200, json={})), base_url="https://llm.example.org/v1")
    said = "unknown field 01bwt in the request"
    assert llm._mask(said) == said


PUNCTUATED_KEY = "(Zr8#;Yd)k2"  # a credential with punctuation in it


@pytest.mark.parametrize("sep", [" ", "\n"])
@pytest.mark.parametrize("cut", range(1, len(PUNCTUATED_KEY)))
def test_credentials_with_punctuation_are_masked(monkeypatch, cut, sep):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", PUNCTUATED_KEY)
    said = f"got {PUNCTUATED_KEY[:cut]}{sep}{PUNCTUATED_KEY[cut:]} here"
    llm = llm_for(Server(httpx.Response(400, json={"error": {"message": said}})),
                  base_url="https://llm.example.org/v1", http_retries=0)
    with pytest.raises(LLMError) as e:
        llm.structured(stage="s", key="k", system="", prompt="p", output=Answer)
    msg = str(e.value).lower()
    key = PUNCTUATED_KEY.lower()
    assert not [key[i:i + 6] for i in range(len(key) - 5) if key[i:i + 6] in msg], msg


@pytest.mark.parametrize("key,said,kept", [
    ("x", "max_tokens exceeds context of 4096 tokens", "max_tokens exceeds context of 4096 tokens"),
    ("sk1", "risk1 too high; key sk1", "risk1 too high; key ***"),
    ("none", "model no-such not found; nonexistent, key none", "model no-such not found; ***xistent, key ***"),
])
def test_a_key_under_4_characters_is_masked_only_where_it_stands_alone(monkeypatch, key, said, kept):
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", key)
    llm = llm_for(Server(httpx.Response(400, json={"error": {"message": said}})),
                  base_url="https://llm.example.org/v1", http_retries=0)
    with pytest.raises(LLMError) as e:
        llm.structured(stage="s", key="k", system="", prompt="p", output=Answer)
    assert kept in str(e.value)


def test_a_replayed_run_logs_a_stopped_tool_as_a_live_run_does(tmp_path):
    """The replayed tool loop logs a ToolStopped by its message, as the live client does; a plain stop
    (AgentStopped) is logged as "stopped by a tool" in both."""
    from pydantic import BaseModel

    from omop_agent.llm import ReplayLLM, ToolStopped
    from omop_agent.llm.base import AgentStopped, AgentTool
    from omop_agent.llm.replay import save_recording
    from omop_agent.workspace import Workspace

    class Inp(BaseModel):
        n: int = 0

    for error, logged in ((ToolStopped("the database could not run the check (OperationalError)"),
                           "the database could not run the check (OperationalError)"),
                          (AgentStopped(), "stopped by a tool")):
        rec = tmp_path / type(error).__name__
        save_recording(rec, "repair", "iteration:1", {"kind": "agent", "tool_calls": [{"name": "t", "input": {}}],
                                                      "final_text": ""})
        ws = Workspace(rec / "w")

        def fail(_i, error=error):
            raise error

        with pytest.raises(type(error)):
            ReplayLLM(rec, workspace=ws).run_agent(stage="repair", key="iteration:1", system="s", prompt="p",
                                                   tools=[AgentTool("t", "d", Inp, fail)], max_iterations=2)
        [call] = [json.loads(f.read_text()) for f in (ws.root / "llm_calls").glob("*.json")]
        assert call["error"] == logged


def test_a_stop_survives_a_model_call_log_that_cannot_be_written(tmp_path, monkeypatch, caplog):
    """When a tool stops the run (ToolStopped) and the log of that model call cannot be written, the
    tool loop, live and replayed, still raises the stop, and the module logger names the stop's type
    and the log's error's."""
    from omop_agent.llm import ReplayLLM, ToolStopped
    from omop_agent.llm.base import LLMClient
    from omop_agent.llm.replay import save_recording

    def stops(a: Answer) -> str:
        raise ToolStopped("the database could not run the check of this edit (OperationalError)")

    def log_call(self, **kwargs):
        raise OSError("the call log could not be written")

    monkeypatch.setattr(LLMClient, "_log_call", log_call)
    tool = AgentTool("double", "double a value", Answer, stops)
    server = Server(reply("", [call("double", {"value": 4})], finish="tool_calls"), reply("never sent"))
    save_recording(tmp_path / "rec", "repair", "k", {"kind": "agent", "tool_calls": [
        {"name": "double", "input": {"value": 4}}], "final_text": "done"})
    for llm in (llm_for(server, Workspace(tmp_path / "w")),
                ReplayLLM(tmp_path / "rec", workspace=Workspace(tmp_path / "r"))):
        caplog.clear()
        with caplog.at_level("ERROR"), pytest.raises(ToolStopped):
            llm.run_agent(stage="repair", key="k", system="s", prompt="p", tools=[tool])
        assert any("ToolStopped" in r.getMessage() and "OSError" in r.getMessage() for r in caplog.records), (
            type(llm).__name__, [r.getMessage() for r in caplog.records])
    assert len(server.requests) == 1


def test_a_structured_call_whose_log_cannot_be_written_raises_the_log_error_caused_by_its_own(tmp_path, monkeypatch):
    """When a structured call fails (here no model answers) and its log cannot be written, the log's
    error is raised, caused by the call's own error, so the stage fails and the cause is kept."""
    from omop_agent.llm.base import LLMClient

    llm = llm_for(Server(), Workspace(tmp_path / "w"))

    def post(*args, **kwargs):
        raise LLMUnavailable("no model server answered")

    def log_call(self, **kwargs):
        raise OSError("the call log could not be written")

    monkeypatch.setattr(llm, "_post", post)
    monkeypatch.setattr(LLMClient, "_log_call", log_call)
    with pytest.raises(OSError) as raised:
        llm.structured(stage="annotate", key="k", system="s", prompt="p", output=Answer)
    assert isinstance(raised.value.__cause__, LLMUnavailable)


def test_a_failed_model_call_is_audited_with_its_type(tmp_path):
    """The audit record of a model call that failed names the error's type (the shareable report
    shows that type in place of the message); a call that succeeded has none."""
    server = Server(reply("no json here"), reply('{"value": 3}'))
    ws = Workspace(tmp_path / "w")
    with pytest.raises(LLMError):
        llm_for(server, ws, structured_retries=0).structured(stage="s", key="k", system="", prompt="p", output=Answer)
    llm_for(server, ws).structured(stage="s", key="k2", system="", prompt="p", output=Answer)
    failed, ok = [e for e in ws.read_audit() if e["event"] == "llm_call"]
    assert failed["error"] and failed["error_type"] == "LLMError"
    assert "error_type" not in ok
    tool = AgentTool("double", "d", Answer, lambda a: "2")
    agent = Server(reply("", [call("double", {"value": 1})], finish="tool_calls"), httpx.Response(500, text="oom"))
    with pytest.raises(LLMError):
        llm_for(agent, ws).run_agent(stage="repair", key="k", system="s", prompt="p", tools=[tool])
    assert ws.read_audit()[-1]["error_type"] == "LLMError"
