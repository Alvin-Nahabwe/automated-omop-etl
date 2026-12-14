"""Self-hosted open-weight models behind an OpenAI-compatible chat-completions server.

This works with llama.cpp's ``llama-server`` (start it with ``--jinja`` so tool calls work),
ik_llama.cpp, Ollama (``/v1``), vLLM and SGLang. Nothing here is specific to one model.

Two things make a smaller local model dependable on our tasks:

* constrained decoding: ``structured`` sends the answer's JSON Schema as ``response_format``,
  so the server can only produce JSON of that shape (llama.cpp compiles it to a grammar);
* validate and retry: an answer that still fails the pydantic model (a value out of range, a
  missing field the grammar could not express) goes back to the model with the validation
  errors, up to ``llm.structured_retries`` times.

The repair agent's tool loop is driven here (the server only proposes tool calls), so every
call goes through ``AgentTool.invoke``, which validates its arguments and reports errors to the
model as text. Reasoning models (gpt-oss, Qwen thinking) may put their reasoning in a separate field
or in ``<think>`` tags; only the final answer is used.

Keep the system prompt identical across calls: llama-server reuses the cached prefix, which
saves most of the (slow, on CPU) prompt processing.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
import re
import ssl
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import pydantic

from ..config import LLMConfig
from ..textclip import clip
from ..workspace import Workspace, without_lone_surrogates
from .base import STOPPED_RESULT, AgentResult, AgentStopped, AgentTool, LLMClient, LLMError, LLMUnavailable, T
from .replay import save_recording

log = logging.getLogger(__name__)

# Transient failures, worth sending the same request again (llm.http_retries times): a short blip
# (the server is loading the model, a gateway in front of it hiccuped, the connection was refused or
# dropped at once). A failure that came after QUICK_FAILURE_SECONDS or more is not retried (except a
# refused connection or a connect timeout, which send nothing): the server had started on the answer,
# so the same request would do that work again and may fail the same way (a server killed for lack
# of memory on a large table). Likewise never a read timeout. Not 500: an internal error that we
# assume (not checked against each server's source) comes from the request itself; a crashed server
# drops the connection instead. Not 400/401/403/404.
_TRANSIENT = (httpx.NetworkError, httpx.RemoteProtocolError, httpx.ConnectTimeout, httpx.PoolTimeout)
_NOTHING_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
RETRY_STATUS = frozenset({429, 502, 503, 504})
QUICK_FAILURE_SECONDS = 30.0
# what httpx raises for an llm.base_url it cannot send to (IDNA, control characters): no retry, and
# an unknown served model for answer_identity
_UNUSABLE_URL = (httpx.InvalidURL, UnicodeError)
BACKOFF_FIRST_SECONDS = 5.0
BACKOFF_MAX_SECONDS = 60.0


def _retry_after(r: httpx.Response) -> float | None:
    """The server's Retry-After in seconds, when it gives a number (an HTTP date is ignored)."""
    try:
        seconds = float(r.headers["retry-after"])
    except (KeyError, ValueError):
        return None
    return seconds if math.isfinite(seconds) else None


_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def endpoint_is_private(base_url: str | None) -> bool:
    """True for a loopback or private-network address (the model runs on our own machines).

    That is an IP address in a loopback, private or link-local range, ``localhost``, a name under
    ``.internal``, ``.local`` or ``.localhost``, or a name without dots (a Docker service such as
    ``llm``, or a host on the local network): none of these is reachable on the public internet.
    """
    return host_is_private(urlparse(base_url or "").hostname)


def safe_url(url: str | None) -> str:
    """A model server's address as it may be shown or logged: scheme, host and port only. A user,
    password, path or query (any of which can carry a credential) is never included."""
    try:
        parts = urlparse(url or "")
        host = parts.hostname
    except ValueError:  # a malformed address: say so, show nothing of it
        host = None
    if not host:
        return "(llm.base_url could not be read)"
    try:
        port = parts.port
    except ValueError:  # an out-of-range port: show the host without it
        port = None
    name = f"[{host}]" if ":" in host else host
    return f"{parts.scheme or 'http'}://{name}" + (f":{port}" if port else "")


def _in_clear(url: str) -> bool:
    """A credential sent to ``url`` could be read on the way: true unless it is https to a host, or
    http to this machine (loopback). An address that cannot be read counts as in clear."""
    try:
        parts = urlparse(url)
        host = parts.hostname
    except ValueError:
        return True
    if not host:
        return True
    scheme = parts.scheme.lower()
    if scheme == "https":
        return False
    if scheme != "http":
        return True
    if host == "localhost":
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


def _url_credentials(url: str) -> bool:
    """``url`` carries a credential itself: a user or password, or a query string."""
    try:
        parts = urlparse(url)
        return bool(parts.username or parts.password or parts.query)
    except ValueError:
        return True


def url_secrets(url: str | None) -> list[str]:
    """The parts of ``url`` that can carry a credential, in every form a message could quote them:
    the user and password (as written, decoded, and as httpx sends them, Basic-auth encoded) and
    the query string, and a path other than ``/v1`` (some gateways take their key in it), as written
    and decoded. Longest first, so that a part inside another is replaced after it."""
    import base64
    from urllib.parse import unquote

    try:
        parts = urlparse(url or "")
        netloc = parts.netloc
    except ValueError:
        return [url] if url else []  # unreadable: the whole text is withheld
    found: set[str] = set()
    if "@" in netloc:
        userinfo = netloc.rsplit("@", 1)[0]
        user, _, password = userinfo.partition(":")
        found |= {userinfo + "@", unquote(userinfo) + "@"}
        found |= {p for p in (password, unquote(password)) if p}
        found.add(base64.b64encode(f"{unquote(user)}:{unquote(password)}".encode()).decode())
    if parts.query:
        found |= {parts.query, unquote(parts.query)}
    if parts.path.rstrip("/") not in ("", "/v1"):
        path = parts.path.rstrip("/")
        found |= {path, unquote(path)}
    return sorted(found, key=len, reverse=True)


def host_is_private(host: str | None) -> bool:
    """:func:`endpoint_is_private` for a host name or IP address already read from a URL."""
    host = (host or "").lower().rstrip(".")
    if not host:
        return False
    if "." not in host and ":" not in host:
        return True
    if host.endswith((".localhost", ".internal", ".local")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def schema_name(model: type[pydantic.BaseModel]) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", model.__name__)[:64] or "answer"


def extract_json(text: str) -> str:
    """The JSON part of a model's answer: drop reasoning tags and code fences, keep the outer object."""
    text = _THINK.sub("", text or "").strip()
    fenced = _FENCE.search(text)
    if fenced:
        text = fenced.group(1).strip()
    if text and text[0] not in "{[":
        start = min((i for i in (text.find("{"), text.find("[")) if i >= 0), default=-1)
        if start >= 0:
            text = text[start:]
    if text and text[0] in "{[":
        close = "}" if text[0] == "{" else "]"
        end = text.rfind(close)
        if end >= 0:
            text = text[: end + 1]
    return text


def _usage(body: dict[str, Any]) -> dict[str, int]:
    u = body.get("usage") or {}
    return {k: int(u[k]) for k in ("prompt_tokens", "completion_tokens") if isinstance(u.get(k), (int, float))}


def _add_usage(total: dict[str, int], more: dict[str, int]) -> None:
    for k, v in more.items():
        total[k] = total.get(k, 0) + v


class OpenAICompatibleLLM(LLMClient):
    provider = "openai_compatible"

    def __init__(self, cfg: LLMConfig, workspace: Workspace | None = None, client: httpx.Client | None = None):
        super().__init__(workspace)
        self.cfg = cfg
        self.model = cfg.model
        self.base_url = (cfg.base_url or "").rstrip("/")
        self.server = safe_url(self.base_url)  # how messages name the server
        api_key = next((os.environ[v] for v in cfg.api_key_env if os.environ.get(v)), None)
        # a server may echo the Authorization header in an error body
        self._secrets = sorted({*url_secrets(self.base_url), *([api_key] if api_key else [])}, key=len, reverse=True)
        # a key, or credentials in the URL, are never sent in clear text to another machine
        # (llm.allow_http_key)
        self._refused = (
            f"llm.base_url {self.server} is not https to another machine, so the API key or the credentials "
            "in the address would cross the network unencrypted: use https (llm.ca_file names a private CA), "
            "or set llm.allow_http_key: true if that network is yours"
            if (api_key or _url_credentials(self.base_url)) and not cfg.allow_http_key and _in_clear(self.base_url)
            else None
        )
        headers = {"Authorization": f"Bearer {api_key}"} if api_key and not self._refused else {}
        self.client = client or httpx.Client(
            headers=headers,
            timeout=httpx.Timeout(cfg.timeout_seconds, connect=30.0),
            # A local server must not be reached through the outbound proxy.
            trust_env=not endpoint_is_private(self.base_url),
            # trust_env off ignores SSL_CERT_FILE: a private CA is named in the config instead
            verify=ssl.create_default_context(cafile=str(cfg.ca_file)) if cfg.ca_file else True,
        )
        self.record_dir: Path | None = cfg.record_dir
        self._sleep = time.sleep
        self._clock = time.monotonic
        self._served: dict[str, str] | None = None  # the model the server reports (answer_identity)
        self._down = False  # a call found the server unreachable through all its retries (see _post)

    # ---- HTTP ----------------------------------------------------------------------------
    def _post(self, payload: dict[str, Any], stage: str, key: str) -> dict[str, Any]:
        if self._refused:
            raise LLMError(self._refused)
        body = {"model": self.cfg.model, **self.cfg.extra_body, **payload}
        if self.cfg.temperature is not None:
            body.setdefault("temperature", self.cfg.temperature)
        if self.cfg.reasoning_effort:
            body.setdefault("reasoning_effort", self.cfg.reasoning_effort)
        url = f"{self.base_url}/chat/completions"
        # encoded here, with the settings httpx 0.28+ uses for json= (compact, UTF-8; httpx 0.27
        # sent ASCII escapes with spaces, the same JSON), so that a body that cannot be UTF-8 (an
        # unpaired surrogate in a prompt) is not mistaken for an unusable llm.base_url below
        try:
            content = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except UnicodeEncodeError as e:
            raise LLMError(f"{stage}/{key}: the request could not be encoded as UTF-8 ({e.reason} at "
                           f"position {e.start}); nothing was sent") from None
        # once a call found the server unreachable through all its retries, later calls make one
        # attempt each until the server answers again (stages that carry on without the model, such
        # as the mapping batches, would otherwise wait out the whole backoff on every call).
        # httpx's own messages and a server's error body can quote the request URL: every message
        # below goes through _scrub, and names the server by self.server
        retries = 0 if self._down else self.cfg.http_retries
        for attempt in range(retries + 1):
            started = self._clock()
            try:
                r = self.client.post(url, content=content, headers={"Content-Type": "application/json"})
            except _TRANSIENT as e:
                quick = isinstance(e, _NOTHING_SENT) or self._clock() - started < QUICK_FAILURE_SECONDS
                if attempt < retries and quick:
                    self._wait_before_retry(stage, key, attempt + 1, type(e).__name__, None)
                    continue
                if isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)) and not self._down:
                    self._down = True
                    log.warning("the model server at %s cannot be reached; later calls try once each, "
                                "without waiting, until it answers again", self.server)
                    if self.workspace is not None:
                        self.workspace.audit("llm_server_down", stage=stage, key=key, destination=self.server,
                                             error=type(e).__name__)
                raise self._transport_error(e, stage, key) from None
            except httpx.HTTPError as e:
                raise self._transport_error(e, stage, key) from None
            except _UNUSABLE_URL as e:
                raise LLMError(self._scrub(f"{stage}/{key}: llm.base_url cannot be used ({type(e).__name__}: {e})")) from None
            self._down = False  # the server answered
            quick = self._clock() - started < QUICK_FAILURE_SECONDS
            if r.status_code in RETRY_STATUS and attempt < retries and quick:
                self._wait_before_retry(stage, key, attempt + 1, f"HTTP {r.status_code}", _retry_after(r))
                continue
            break
        if r.status_code in (401, 403):
            raise LLMUnavailable(f"the model server at {self.server} refused the credentials (HTTP {r.status_code})") from None
        # scrubbed before it is cut, so that no head of a secret survives at the cut
        if r.status_code >= 400:
            raise LLMError(f"{stage}/{key}: the model server answered HTTP {r.status_code}: "
                           f"{clip(self._scrub(r.text), 500)}") from None
        try:
            data = r.json()
            data["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise LLMError(f"{stage}/{key}: unexpected response from the model server: {clip(self._scrub(r.text), 500)}") from None
        return data

    def answer_identity(self) -> dict[str, Any] | None:
        """The request settings plus the model the server reports serving: llama-server answers with
        the model it loaded whatever the request's ``model`` says. None (nothing is kept for a resumed
        design) when the server does not say which model it serves. Server flags outside the request
        (chat template, context size, sampling defaults when ``llm.temperature`` is unset) are not
        covered."""
        served = self._served_model()
        if served is None:
            return None
        c = self.cfg
        return {
            "provider": self.provider, "model": c.model, "base_url": self.base_url, "temperature": c.temperature,
            "reasoning_effort": c.reasoning_effort, "structured_output": c.structured_output,
            "extra_body": c.extra_body, "max_tokens": c.max_tokens, **served,
        }

    def _served_model(self) -> dict[str, str] | None:
        """``GET {base_url}/models`` (data[0].id) and, from llama-server, ``GET /props`` (model_path),
        once per client, through the same client (credentials, proxy settings) as the completions.
        A failure is not remembered, so the next call asks again."""
        if self._served is not None:
            return self._served
        if self._down or self._refused:
            return None  # not worth another wait; nothing is kept until the server answers again
        try:
            r = self.client.get(f"{self.base_url}/models", timeout=30.0)
            r.raise_for_status()
            served = r.json()["data"][0]["id"]
        except (httpx.HTTPError, *_UNUSABLE_URL, ValueError, KeyError, IndexError, TypeError) as e:
            log.warning("the model server at %s did not say which model it serves (%s); design answers "
                        "are not kept for a resumed run", self.server, type(e).__name__)
            return None
        if not isinstance(served, str) or not served:
            return None
        out = {"served_model": served}
        if self.base_url.endswith("/v1"):  # llama-server: which file is loaded under that name
            try:
                p = self.client.get(f"{self.base_url[:-3]}/props", timeout=30.0)
                path = p.json().get("model_path") if p.status_code == 200 else None
            except (httpx.HTTPError, *_UNUSABLE_URL, ValueError, AttributeError):
                path = None  # Ollama, vLLM: no /props; the name above is what they report
            if isinstance(path, str) and path:
                out["served_model_path"] = path
        self._served = out
        return out

    def _transport_error(self, e: httpx.HTTPError, stage: str, key: str) -> LLMError | LLMUnavailable:
        if isinstance(e, httpx.ConnectError):
            return LLMUnavailable(self._scrub(
                f"cannot reach the model server at {self.server} ({e}). Start it (e.g. llama-server "
                "--jinja ...) or set llm.base_url."
            ))
        if isinstance(e, httpx.ConnectTimeout):
            return LLMError(self._scrub(f"{stage}/{key}: could not connect to the model server at {self.server} ({e})"))
        if isinstance(e, httpx.TimeoutException):
            return LLMError(self._scrub(
                f"{stage}/{key}: the model server did not answer within llm.timeout_seconds ({e})"))
        return LLMError(self._scrub(f"{stage}/{key}: {type(e).__name__}: {e}"))

    def _wait_before_retry(self, stage: str, key: str, attempt: int, reason: str, retry_after: float | None) -> None:
        """Wait before sending the same request to the same endpoint again (logged in the audit trail)."""
        wait = BACKOFF_FIRST_SECONDS * 2 ** (attempt - 1) if retry_after is None else retry_after
        wait = min(max(wait, 0.0), BACKOFF_MAX_SECONDS)
        log.warning("%s/%s: %s from the model server; retry %d of %d in %.0f s",
                    stage, key, reason, attempt, self.cfg.http_retries, wait)
        if self.workspace is not None:
            self.workspace.audit("llm_http_retry", stage=stage, key=key, attempt=attempt, reason=reason, wait_seconds=wait)
        self._sleep(wait)

    def _scrub(self, text: str) -> str:
        """``text`` with the server's URL shown as :func:`safe_url` and every credential part of it removed."""
        text = text.replace(self.base_url, self.server) if self.base_url else text
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text

    def _response_format(self, output: type[pydantic.BaseModel]) -> dict[str, Any] | None:
        mode = self.cfg.structured_output
        if mode == "json_schema":
            return {
                "type": "json_schema",
                "json_schema": {"name": schema_name(output), "schema": output.model_json_schema(), "strict": True},
            }
        if mode == "json_object":
            return {"type": "json_object"}
        return None

    def probe_without_key(self) -> int | None:
        """The HTTP status of one chat request sent without the API key; None when no key is configured.
        Raises LLMError when a key is configured but this client would not send it (llm.allow_http_key);
        httpx errors propagate."""
        if self._refused:
            raise LLMError(self._refused)
        if "authorization" not in self.client.headers:
            return None
        request = self.client.build_request("POST", f"{self.base_url}/chat/completions", timeout=30.0, json={
            "model": self.cfg.model, "messages": [{"role": "user", "content": "ok"}], "max_tokens": 1})
        del request.headers["authorization"]
        return self.client.send(request).status_code

    def schema_accepted(self, output: type[pydantic.BaseModel]) -> tuple[bool, str]:
        """Whether the server can constrain an answer to this schema (asks for one token)."""
        if self._refused:
            return False, self._refused
        fmt = self._response_format(output)
        if fmt is None or fmt["type"] != "json_schema":
            return True, f"not checked (llm.structured_output: {self.cfg.structured_output})"
        try:
            self._post(
                {"messages": [{"role": "user", "content": "{}"}], "max_tokens": 1, "response_format": fmt},
                "llm_check", output.__name__,
            )
        except LLMError as e:
            return False, f"{e} (try llm.structured_output: json_object)"
        return True, "accepted"

    def _schema_instruction(self, output: type[pydantic.BaseModel]) -> str:
        return (
            "\n\nAnswer with one JSON object only (no prose, no code fences) that validates against "
            f"this JSON Schema:\n{json.dumps(output.model_json_schema(), separators=(',', ':'))}"
        )

    # ---- structured answers --------------------------------------------------------------
    def structured(self, *, stage: str, key: str, system: str, prompt: str, output: type[T]) -> T:
        started = time.time()
        usage: dict[str, int] = {}
        transcript: list[dict[str, Any]] = []
        user = prompt if self.cfg.structured_output == "json_schema" else prompt + self._schema_instruction(output)
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        payload: dict[str, Any] = {"max_tokens": self.cfg.max_tokens}
        fmt = self._response_format(output)
        if fmt is not None:
            payload["response_format"] = fmt
        parsed: T | None = None
        error: LLMError | LLMUnavailable | None = None
        for attempt in range(self.cfg.structured_retries + 1):
            try:
                data = self._post({**payload, "messages": messages}, stage, key)
            except (LLMError, LLMUnavailable) as e:
                error = e
                break
            _add_usage(usage, _usage(data))
            choice = data["choices"][0]
            content = choice["message"].get("content") or ""
            transcript.append({"attempt": attempt + 1, "finish_reason": choice.get("finish_reason"), "content": content})
            if choice.get("finish_reason") == "length":
                error = LLMError(f"{stage}/{key}: response truncated at max_tokens; raise llm.max_tokens")
                break
            try:
                parsed = output.model_validate_json(extract_json(content))
                error = None
                break
            except pydantic.ValidationError as e:
                error = LLMError(f"{stage}/{key}: the structured answer did not validate after {attempt + 1} attempt(s): {e}")
                messages += [
                    {"role": "assistant", "content": content},
                    {
                        "role": "user",
                        "content": "That answer does not validate against the schema:\n"
                        f"{e}\nReply with the corrected JSON object only.",
                    },
                ]
        if parsed is None:
            err = error or LLMError(f"{stage}/{key}: no structured output in response")
            self._log_call(
                stage=stage, key=key, kind="structured", system=system, prompt=prompt, response=None,
                started=started, usage=usage, transcript=transcript, error=str(err),
            )
            raise err
        self._log_call(
            stage=stage, key=key, kind="structured", system=system, prompt=prompt,
            response=parsed.model_dump(mode="json"), started=started, usage=usage,
            transcript=transcript if len(transcript) > 1 else None,
        )
        if self.record_dir:
            save_recording(self.record_dir, stage, key, {"kind": "structured", "output": parsed.model_dump(mode="json")})
        return parsed

    # ---- tool-using agent ----------------------------------------------------------------
    @staticmethod
    def _tool_spec(tool: AgentTool) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.input_model.model_json_schema(),
            },
        }

    def run_agent(
        self,
        *,
        stage: str,
        key: str,
        system: str,
        prompt: str,
        tools: list[AgentTool],
        max_iterations: int | None = None,
    ) -> AgentResult:
        started = time.time()
        by_name = {t.name: t for t in tools}
        specs = [self._tool_spec(t) for t in tools]
        calls: list[dict[str, Any]] = []
        transcript: list[dict[str, Any]] = []
        usage: dict[str, int] = {}
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        limit = max_iterations or self.cfg.max_agent_iterations
        text = ""
        error: LLMError | LLMUnavailable | AgentStopped | None = None
        stopped_at_limit = False
        try:
            for i in range(limit):
                data = self._post(
                    {"messages": messages, "tools": specs, "tool_choice": "auto", "max_tokens": self.cfg.agent_max_tokens},
                    stage, key,
                )
                _add_usage(usage, _usage(data))
                choice = data["choices"][0]
                # the model's own text and arguments carry no lone surrogate (half of a \uXXXX pair)
                # into the tools, the result or the audit: no reader could encode it
                msg = without_lone_surrogates(choice["message"])
                content = _THINK.sub("", msg.get("content") or "").strip()
                tool_calls = msg.get("tool_calls") or []
                transcript.append({
                    "finish_reason": choice.get("finish_reason"),
                    "text": [content] if content else [],
                    "tool_uses": [(tc.get("function") or {}).get("name") for tc in tool_calls],
                })
                if not tool_calls:
                    if choice.get("finish_reason") == "length":
                        raise LLMError(f"{stage}/{key}: response truncated at max_tokens; raise llm.agent_max_tokens")
                    text = content
                    break
                messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": tool_calls})
                for n, tc in enumerate(tool_calls):
                    fn = tc.get("function") or {}
                    name = fn.get("name") or ""
                    raw = fn.get("arguments")
                    try:
                        args = raw if isinstance(raw, dict) else without_lone_surrogates(json.loads(raw or "{}"))
                        if not isinstance(args, dict):
                            raise ValueError("arguments must be a JSON object")
                    except ValueError as e:
                        args, result = {"_raw": raw}, f"REJECTED: arguments for {name} are not valid JSON: {e}"
                    else:
                        tool = by_name.get(name)
                        if tool is None:
                            result = f"REJECTED: no tool named {name!r}; the tools are: {', '.join(by_name)}"
                        else:
                            try:
                                result = tool.invoke(args)
                            except AgentStopped:  # no result for the model, and no further turn
                                calls.append({"name": name, "input": args, "result": STOPPED_RESULT})
                                raise
                            except pydantic.ValidationError as e:
                                result = f"REJECTED: invalid arguments for {name}: {e}"
                            except Exception as e:  # a tool bug must not abort the run; the model sees the error
                                result = f"ERROR: {type(e).__name__}: {e}"
                    calls.append({"name": name, "input": args, "result": result})
                    messages.append({"role": "tool", "tool_call_id": tc.get("id") or f"call_{i}_{n}", "content": result})
                text = content
            else:
                stopped_at_limit = True
        except (LLMError, LLMUnavailable, AgentStopped) as e:
            error = e
        if stopped_at_limit:
            text = (text + "\n" if text else "") + f"(stopped: iteration limit of {limit} reached)"
            if self.workspace:
                self.workspace.audit("agent_iteration_limit", stage=stage, key=key, limit=limit)
        self._log_call(
            stage=stage, key=key, kind="agent", system=system, prompt=prompt, response=text,
            started=started, usage=usage, tool_calls=calls, transcript=transcript,
            error=("stopped by a tool" if isinstance(error, AgentStopped) else str(error)) if error else None,
        )
        if error is not None:
            # Tool calls already made (e.g. applied repairs) stay visible to the caller via the log.
            raise error
        if self.record_dir:
            save_recording(
                self.record_dir, stage, key,
                {"kind": "agent", "tool_calls": [{"name": c["name"], "input": c["input"]} for c in calls], "final_text": text},
            )
        return AgentResult(final_text=text, tool_calls=calls)
