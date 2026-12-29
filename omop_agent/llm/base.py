"""Provider-independent LLM interface used by every pipeline stage.

Stages ask for exactly two things:

* ``structured(...)`` - one request whose answer must validate against a pydantic model
  (source annotations, table plans, field mappings, vocabulary choices);
* ``run_agent(...)`` - a tool-using loop in which the model calls functions we control
  (the data-quality repair agent).

Every call carries a ``stage`` and a ``key``. Together they name the call in the audit trail
and let ``ReplayLLM`` return a recorded answer, which is how the demo and tests run offline.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar

from pydantic import BaseModel

from ..fsutil import atomic_write_text
from ..people import RULE
from ..workspace import Workspace

# httpx logs every request at INFO with the full URL, and llm.base_url can carry a user, password
# or query token. The openai_compatible client sends through httpx, whose request lines stay off
# whatever level the root logger is given. Our own retry and breaker lines (WARNING) name the
# server without them.
logging.getLogger("httpx").setLevel(logging.WARNING)

T = TypeVar("T", bound=BaseModel)


class LLMUnavailable(RuntimeError):
    """No model is configured (provider 'none') or no recording exists for this call."""


class LLMError(RuntimeError):
    """The model answered but the answer is unusable (refusal, truncation, invalid output)."""


class AgentStopped(Exception):
    """Raised by a tool to end the agent run at that call: the model gets no result for it and no
    further turn. The loop logs the call with ``STOPPED_RESULT`` in place of a result (never the
    exception's text) and re-raises it to the caller."""


STOPPED_RESULT = "(the run was stopped at this call; the model was given no result)"


class ToolStopped(AgentStopped, RuntimeError):
    """Raised by an agent's tool for a failure the model cannot act on (the database could not be
    used): an :class:`AgentStopped`, so the tool loop re-raises it, the agent run stops, and it is
    never sent to the model as a tool result. Its message is the tool's own words, without the
    underlying error's text."""


class LLMCredentialsRefused(RuntimeError):
    """The model server refused the credentials (HTTP 401 or 403). Neither :class:`LLMUnavailable`
    nor :class:`LLMError`, so that no stage takes it for "carry on without the model": every later
    call would be refused the same way, so the run stops at the first one. The message names the
    setting that holds the credential, never its value."""


MODEL_ERRORS = (LLMError, LLMUnavailable, LLMCredentialsRefused)


def _declares(cls: type, name: str) -> bool:
    return any(name in vars(k) for k in cls.__mro__)


def model_error_type(e: BaseException) -> tuple[str | None, bool]:
    """The type of the model error that ``e`` is, or that is behind it: its cause and its context,
    each followed to the end, and the errors a group holds (``exceptions``), nearest first; None when
    no model error is among them. Second: whether every error met could be read. An attribute that
    raises when read, or an ``exceptions`` held in anything but a list, tuple or set, is passed over
    and the walk goes on with the error's other attributes; an error whose type cannot be read is
    passed over with what is behind it."""
    seen: set[int] = set()
    pending: list[BaseException] = [e]
    complete = True
    while pending:
        cur = pending.pop(0)
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        try:
            if isinstance(cur, MODEL_ERRORS):
                return type(cur).__name__, complete
        except Exception:  # noqa: BLE001 - an unreadable error is reported through `complete`
            complete = False
            continue
        for name in ("__cause__", "__context__", "exceptions"):
            try:
                found = getattr(cur, name)
            except AttributeError:
                if name == "exceptions" and not _declares(type(cur), name):
                    continue  # not a group
                complete = False
                continue
            except Exception:  # noqa: BLE001 - as above
                complete = False
                continue
            if isinstance(found, BaseException):
                pending.append(found)
            elif name == "exceptions" and isinstance(found, (list, tuple, set, frozenset)):
                pending.extend(x for x in found if isinstance(x, BaseException))
            elif name == "exceptions" and found is not None:
                complete = False  # held in a form the walk does not read
    return None, complete


@dataclass
class AgentTool:
    """A function the agent may call. ``fn`` receives the validated input model, returns text."""

    name: str
    description: str
    input_model: type[BaseModel]
    fn: Callable[[Any], str]

    def invoke(self, raw_input: dict[str, Any]) -> str:
        return self.fn(self.input_model.model_validate(raw_input))


@dataclass
class AgentResult:
    final_text: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)


def safe_key(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", key).strip("_")[:120] or "call"


class LLMClient(ABC):
    provider: str = "abstract"
    model: str = ""

    def __init__(self, workspace: Workspace | None = None):
        self.workspace = workspace

    @property
    def available(self) -> bool:
        return True

    def answer_identity(self) -> dict[str, Any] | None:
        """What, besides the request itself, decides this client's answers: provider, model, endpoint
        and sampling settings (never a credential). None: answers are not kept for a resumed stage
        (omop_agent/llm/resume.py), as for recorded answers and no model."""
        return None

    @abstractmethod
    def structured(self, *, stage: str, key: str, system: str, prompt: str, output: type[T]) -> T: ...

    @abstractmethod
    def run_agent(
        self,
        *,
        stage: str,
        key: str,
        system: str,
        prompt: str,
        tools: list[AgentTool],
        max_iterations: int | None = None,
    ) -> AgentResult: ...

    # ---- transparency log: exactly what was sent and received -------------------------
    def _log_call(
        self,
        *,
        stage: str,
        key: str,
        kind: str,
        system: str,
        prompt: str,
        response: Any,
        started: float,
        usage: dict[str, Any] | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        transcript: list[dict[str, Any]] | None = None,
        error: str | None = None,
        error_type: str | None = None,
    ) -> None:
        if self.workspace is None:
            return
        calls_dir = self.workspace.llm_calls_dir
        calls_dir.mkdir(mode=0o700, exist_ok=True)
        record = {
            "rule": RULE,  # first: old_prompts.py reads no further
            "provider": self.provider,
            "model": self.model,
            "stage": stage,
            "key": key,
            "kind": kind,
            "system": system,
            "prompt": prompt,
            "response": response,
            "tool_calls": tool_calls or [],
            "transcript": transcript or [],
            "usage": usage or {},
            "error": error,
        }
        # after the last one: earlier records may have been deleted (old_prompts.py)
        n = max((int(m[0]) for p in calls_dir.glob("*.json") if (m := re.match(r"\d+", p.name))), default=0) + 1
        path = calls_dir / f"{n:04d}_{safe_key(stage)}_{safe_key(key)}.json"
        # a lone surrogate (text that cannot be UTF-8) is written as its \uXXXX escape, which JSON
        # reads back as the same string: the record never fails in place of the call's own error
        text = json.dumps(record, indent=2, default=str, ensure_ascii=False)
        atomic_write_text(path, text.encode("utf-8", "backslashreplace").decode("utf-8"), mode=0o600)
        self.workspace.audit(
            "llm_call",
            stage=stage,
            key=key,
            provider=self.provider,
            model=self.model,
            kind=kind,
            prompt_sha256=hashlib.sha256((system + "\n" + prompt).encode("utf-8", "surrogatepass")).hexdigest(),
            prompt_chars=len(system) + len(prompt),
            seconds=round(time.time() - started, 2),
            usage=usage or {},
            n_tool_calls=len(tool_calls or []),
            error=error,
            **({"error_type": error_type} if error_type else {}),  # what the shareable report shows of it
            record=str(path.relative_to(self.workspace.root)),
        )

    def _log_ended_call(self, ended: BaseException, **kwargs: Any) -> None:
        """``_log_call`` for a call that ends with ``ended``, which the caller raises next: a log that
        cannot be written never takes its place. Its failure is logged on the module logger by both
        types (never their text), and that logger never raises either."""
        try:
            self._log_call(**kwargs)
        except Exception as log_error:  # noqa: BLE001 - the call's own error is what is raised
            try:
                logging.getLogger(__name__).error(
                    "the log of a model call that ended with %s could not be written (%s)",
                    type(ended).__name__, type(log_error).__name__)
            except Exception:  # noqa: BLE001, S110 - last resort: nowhere is left to report a failed logger
                pass


class NullLLM(LLMClient):
    """provider: none - every call raises, and stages fall back to deterministic heuristics."""

    provider = "none"

    @property
    def available(self) -> bool:
        return False

    def structured(self, *, stage: str, key: str, system: str, prompt: str, output: type[T]) -> T:
        raise LLMUnavailable("LLM provider is 'none'")

    def run_agent(self, *, stage, key, system, prompt, tools, max_iterations=None) -> AgentResult:  # type: ignore[override]
        raise LLMUnavailable("LLM provider is 'none'")
