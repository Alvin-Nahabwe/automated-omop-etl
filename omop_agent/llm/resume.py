"""Keep the model's answers to a stage that has not finished, so a rerun resumes instead of starting over.

On a CPU-served model one design call can take half an hour; a stage of sixteen calls that fails on
the twelfth (the server was killed, the connection dropped) would otherwise ask all sixteen again.

``AnswerJournal(ws, "design").wrap(llm)`` returns a client whose ``structured`` first looks for an
answer to exactly this request in ``<workdir>/llm_answers/design/<digest>.json``. The digest covers
everything that decides the answer: the provider's ``answer_identity()`` (provider, model, endpoint
and sampling settings), the stage, the key, the system prompt, the prompt and the output schema. A
request that differs in one byte is a new call. Only answers the provider returned and that
validated are written, after the call went through the normal path; the journal never sends anything
itself. The stage empties the journal when it finishes (``clear``), and when the user asks for a new
draft.

An entry that cannot be read, belongs to another request or no longer validates is a miss (logged as
``llm_answer_unreadable``), never an answer. Providers whose ``answer_identity()`` is None (replay,
none) are not journalled. ``run_agent`` is passed through: the repair agent's tool calls change the
project as they run, so they cannot be replayed from a journal.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
from typing import Any

import pydantic

from ..fsutil import atomic_write_text
from ..workspace import Workspace
from .base import AgentResult, AgentTool, LLMClient, T, safe_key

log = logging.getLogger(__name__)

FORMAT = 1


def request_digest(identity: dict[str, Any], stage: str, key: str, system: str, prompt: str, output: type) -> str:
    doc = {
        "format": FORMAT,
        "identity": identity,
        "stage": stage,
        "key": key,
        "system": system,
        "prompt": prompt,
        "output": f"{output.__module__}.{output.__qualname__}",
        "schema": output.model_json_schema(),
    }
    return hashlib.sha256(json.dumps(doc, sort_keys=True, default=str).encode()).hexdigest()


class AnswerJournal:
    """The validated answers of one stage of one project, private to the account that runs it."""

    def __init__(self, workspace: Workspace, stage: str):
        self.workspace = workspace
        self.stage = stage
        self.root = workspace.llm_answers_dir / safe_key(stage)
        self.enabled = True

    def __len__(self) -> int:
        return len(list(self.root.glob("*.json"))) if self.root.is_dir() else 0

    def wrap(self, llm: LLMClient) -> LLMClient:
        if not self.enabled or llm.answer_identity() is None:
            return llm
        return JournalledLLM(llm, self)

    def clear(self) -> bool:
        """Remove every answer. If one cannot be removed, the journal is not used again by this
        object (so nothing old is reused) and False is returned."""
        try:
            if self.root.is_dir():
                for p in self.root.iterdir():
                    if p.is_dir() and not p.is_symlink():
                        shutil.rmtree(p)
                    else:
                        p.unlink()
        except OSError as e:
            self.enabled = False
            log.warning("could not clear %s (%s); its answers will not be reused", self.root, e)
            self.workspace.audit("llm_answers_not_cleared", stage=self.stage, error=f"{type(e).__name__}: {e}")
            return False
        return True

    def _private_dirs(self) -> None:
        for d in (self.root.parent, self.root):
            d.mkdir(mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)

    def lookup(self, digest: str, stage: str, key: str, output: type[T]) -> T | None:
        if not self.enabled:
            return None
        path = self.root / f"{digest}.json"
        if not path.exists() and not path.is_symlink():
            return None
        try:
            if path.is_symlink():
                raise ValueError("the entry is a symbolic link")
            entry = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(entry, dict) or entry.get("format") != FORMAT or entry.get("request") != digest:
                raise ValueError("the entry does not belong to this request")
            return output.model_validate(entry["output"])
        except (OSError, ValueError, KeyError, pydantic.ValidationError) as e:
            # a miss: the model is asked again and its answer replaces the entry
            log.warning("ignoring the unreadable saved answer %s (%s)", path, type(e).__name__)
            self.workspace.audit("llm_answer_unreadable", stage=stage, key=key, file=path.name, error=type(e).__name__)
            return None

    def store(self, digest: str, stage: str, key: str, answer: pydantic.BaseModel) -> None:
        if not self.enabled:
            return
        entry = {"format": FORMAT, "request": digest, "stage": stage, "key": key, "output": answer.model_dump(mode="json")}
        try:
            self._private_dirs()
            atomic_write_text(self.root / f"{digest}.json", json.dumps(entry, ensure_ascii=False) + "\n", mode=0o600)
        except OSError as e:
            # the answer is still used; a rerun would only have to ask for it again
            log.warning("could not keep the answer to %s/%s (%s)", stage, key, e)
            self.workspace.audit("llm_answer_not_kept", stage=stage, key=key, error=f"{type(e).__name__}: {e}")


class JournalledLLM(LLMClient):
    """A client that answers a request it has a journalled answer for, and asks ``inner`` otherwise."""

    def __init__(self, inner: LLMClient, journal: AnswerJournal):
        super().__init__(inner.workspace)
        self.inner = inner
        self.journal = journal
        self.provider = inner.provider
        self.model = inner.model
        identity = inner.answer_identity()
        if identity is None:
            raise ValueError(f"the {inner.provider} provider does not take part in the answer journal")
        self._identity: dict[str, Any] = identity

    @property
    def available(self) -> bool:
        return self.inner.available

    def answer_identity(self) -> dict[str, Any] | None:
        return self._identity

    def structured(self, *, stage: str, key: str, system: str, prompt: str, output: type[T]) -> T:
        digest = request_digest(self._identity, stage, key, system, prompt, output)
        answer = self.journal.lookup(digest, stage, key, output)
        if answer is not None:
            self.journal.workspace.audit(
                "llm_answer_reused", stage=stage, key=key, provider=self.provider, model=self.model,
                prompt_sha256=hashlib.sha256((system + "\n" + prompt).encode()).hexdigest(),
                record=f"{self.journal.root.relative_to(self.journal.workspace.root)}/{digest}.json",
            )
            return answer
        answer = self.inner.structured(stage=stage, key=key, system=system, prompt=prompt, output=output)
        self.journal.store(digest, stage, key, answer)
        return answer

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
        return self.inner.run_agent(
            stage=stage, key=key, system=system, prompt=prompt, tools=tools, max_iterations=max_iterations
        )
