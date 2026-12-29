"""On-disk layout of a project's artifacts, plus the audit trail and stage state.

Everything the agent produces lands in ``<workdir>/`` so that each step can be reviewed,
edited by a human, re-run, and traced afterwards::

    work/
      state.json            stage status (lets `omop-agent run` resume)
      audit.jsonl           every LLM call, human approval, SQL error and repair
      people.yaml           stage 1  - how each table leads to a person (human-editable)
      profile.json/.md      stage 1  - source scan (aggregates only)
      annotations.json      stage 1b - LLM interpretation of the scan
      etl_spec.yaml/.md     stage 2  - ETL design (human-editable)
      llm_answers/design/   stage 2  - answers of a design that has not finished (lets a rerun resume)
      mappings/*.csv        stage 3  - vocabulary mapping review files
      sql/*.sql             stage 4  - generated ETL SQL
      etl_run.json          stage 4  - load results
      etl_tables.json       stage 4  - the tables a build that has not finished may have written
      dq_results.json       stage 5  - quality checks
      repairs.json          stage 5b - changes the repair agent made
      report.md/.html       stage 6  - inspection report
"""

from __future__ import annotations

import codecs
import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar

import yaml
from pydantic import BaseModel, ValidationError

from .fsutil import UnreadableFile, atomic_write_text

T = TypeVar("T", bound=BaseModel)

STAGES = ["staging", "profile", "annotate", "design", "vocab_map", "build", "quality", "report"]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def without_lone_surrogates(value: Any) -> Any:
    """``value`` (a string, or lists and dicts of them) with each lone surrogate replaced by U+FFFD.

    A lone surrogate is half of a ``\\uXXXX`` pair: ``json.loads`` decodes one from text a model
    wrote, but no reader can encode it as UTF-8, so a page or report that shows it fails."""
    if isinstance(value, str):
        return _LONE_SURROGATE.sub("\ufffd", value)
    if isinstance(value, list):
        return [without_lone_surrogates(v) for v in value]
    if isinstance(value, dict):
        return {without_lone_surrogates(k): without_lone_surrogates(v) for k, v in value.items()}
    return value


def append_audit(audit_log: Path, event: str, **fields: Any) -> None:
    """Append one event to an ``audit.jsonl`` (:meth:`Workspace.audit`, which also serialises its
    threads; usable where no Workspace is made, as a config load makes none)."""
    record = {"ts": utcnow().isoformat(), "event": event, **fields}
    # a lone surrogate (from a prompt or a model's answer) is written as U+FFFD: an escaped one
    # would read back as a surrogate and fail the activity page and every later report, since
    # the log is append-only. Text the locale cannot encode is written as its \uXXXX escape.
    line = _LONE_SURROGATE.sub("\ufffd", json.dumps(record, default=str, ensure_ascii=False))
    with audit_log.open("a", errors="backslashreplace") as fh:
        fh.write(line + "\n")


def _audit_record(line: bytes) -> dict[str, Any] | None:
    """One line of ``audit.jsonl`` as an event (:meth:`Workspace.read_audit`), or None."""
    try:
        record = without_lone_surrogates(json.loads(line.decode("utf-8")))
    except (ValueError, RecursionError):  # not UTF-8 or not JSON, or nested too deeply to read
        return None
    if not isinstance(record, dict) or not isinstance(record.get("event"), str) or not isinstance(record.get("ts"), str):
        return None
    return record


class Workspace:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.parent.mkdir(parents=True, exist_ok=True)
        # a new project's files are its account's own; the mode of a folder that exists is left alone
        self.root.mkdir(mode=0o700, exist_ok=True)
        (self.root / "mappings").mkdir(exist_ok=True)
        (self.root / "sql").mkdir(exist_ok=True)
        self._lock = threading.Lock()

    # ---- paths -------------------------------------------------------------------------
    @property
    def profile_json(self) -> Path:
        return self.root / "profile.json"

    @property
    def profile_md(self) -> Path:
        return self.root / "profile.md"

    @property
    def annotations_json(self) -> Path:
        return self.root / "annotations.json"

    @property
    def spec_yaml(self) -> Path:
        return self.root / "etl_spec.yaml"

    @property
    def spec_md(self) -> Path:
        return self.root / "etl_spec.md"

    @property
    def mappings_dir(self) -> Path:
        return self.root / "mappings"

    @property
    def decisions_json(self) -> Path:
        return self.mappings_dir / "decisions.json"

    @property
    def llm_calls_dir(self) -> Path:
        return self.root / "llm_calls"

    @property
    def llm_answers_dir(self) -> Path:
        """Per stage, the model's answers to a stage that has not finished, so a rerun resumes from
        them (omop_agent/llm/resume.py); a stage's folder is emptied when the stage finishes or the
        user asks for a new draft."""
        return self.root / "llm_answers"

    @property
    def sql_dir(self) -> Path:
        return self.root / "sql"

    @property
    def etl_run_json(self) -> Path:
        return self.root / "etl_run.json"

    @property
    def etl_tables_json(self) -> Path:
        """The CDM tables a running build may write (it emptied them first); removed once the build
        saved etl_run.json. A build that was cancelled or crashed leaves it, so the next build
        empties those tables too, whatever its spec writes."""
        return self.root / "etl_tables.json"

    @property
    def dq_json(self) -> Path:
        return self.root / "dq_results.json"

    @property
    def repairs_json(self) -> Path:
        return self.root / "repairs.json"

    @property
    def vocab_eval_json(self) -> Path:
        return self.root / "vocab_evaluation.json"

    @property
    def report_md(self) -> Path:
        return self.root / "report.md"

    @property
    def report_html(self) -> Path:
        return self.root / "report.html"

    @property
    def audit_log(self) -> Path:
        return self.root / "audit.jsonl"

    @property
    def state_json(self) -> Path:
        return self.root / "state.json"

    @property
    def pending_json(self) -> Path:
        """What a stopped run was asked to redo (start over, redraft, map again)."""
        return self.root / "pending_run.json"

    @property
    def jobs_dir(self) -> Path:
        return self.root / "jobs"

    @property
    def run_lock(self) -> Path:
        """Held by whoever is running the pipeline on this project (see runlock.py)."""
        return self.jobs_dir / "run.lock"

    @property
    def run_holder(self) -> Path:
        return self.jobs_dir / "current"

    # ---- model I/O ---------------------------------------------------------------------
    def save_json(self, path: Path, model: BaseModel | list[BaseModel]) -> Path:
        if isinstance(model, list):
            data: Any = [m.model_dump(mode="json") for m in model]
        else:
            data = model.model_dump(mode="json")
        return atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    def load_json(self, path: Path, cls: type[T]) -> T:
        """Raises UnreadableFile for a damaged file, without its content and with the way to repair it."""
        try:
            return cls.model_validate_json(path.read_text())
        except ValueError as e:
            repair = {self.profile_json: ". Write it again with `omop-agent profile`",
                      self.annotations_json: ". Delete it and run `omop-agent annotate`"}.get(path, "")
            raise UnreadableFile(f"{path.name} cannot be read ({type(e).__name__}){repair}") from e

    def load_json_list(self, path: Path, cls: type[T]) -> list[T]:
        try:
            return [cls.model_validate(x) for x in json.loads(path.read_text())]
        except (ValueError, TypeError) as e:
            raise UnreadableFile(f"{path.name} cannot be read ({type(e).__name__})") from e

    def save_yaml(self, path: Path, model: BaseModel, header: str = "") -> Path:
        body = yaml.safe_dump(
            model.model_dump(mode="json", exclude_defaults=False),
            sort_keys=False,
            allow_unicode=True,
            width=110,
        )
        return atomic_write_text(path, (header + "\n" if header else "") + body)

    @staticmethod
    def load_yaml(path: Path, cls: type[T], empty: Any = None) -> T:
        """Raises UnreadableFile for a file that is damaged or not valid, with the places to correct.
        ``empty`` stands for the content of an empty file."""
        try:
            data = yaml.safe_load(path.read_text())
            return cls.model_validate(empty if data is None else data)
        except yaml.YAMLError as e:
            mark = getattr(e, "problem_mark", None)
            why = f"it is not valid YAML{f' (line {mark.line + 1})' if mark is not None else ''}"
        except ValidationError as e:
            found = [f"{'.'.join(map(str, x['loc'])) or 'the file'}: {x['msg']}" for x in e.errors()]
            why = "; ".join(found[:5]) + (f"; and {len(found) - 5} more" if len(found) > 5 else "")
        except (ValueError, RecursionError) as e:
            why = type(e).__name__
        raise UnreadableFile(f"{path.name} cannot be read: {why}")

    # ---- audit trail -------------------------------------------------------------------
    def audit(self, event: str, **fields: Any) -> None:
        with self._lock:
            append_audit(self.audit_log, event, **fields)

    def read_audit(self, skipped: list[int] | None = None) -> list[dict[str, Any]]:
        """The events of ``audit.jsonl``, each with any lone surrogate as U+FFFD. A line that is not
        a UTF-8 JSON object whose ``event`` and ``ts`` are text (a line edited by hand, or cut
        short), or that is nested too deeply to read, is left out, and its number appended to
        ``skipped`` when given; a last line still being written counts as such a line until it is
        complete. A byte-order mark at the start is ignored. A log that cannot be read at all, or
        a link to nothing in its place, raises ``OSError``."""
        if not self.audit_log.exists() and not self.audit_log.is_symlink():
            return []
        data = self.audit_log.read_bytes()
        events: list[dict[str, Any]] = []
        for n, line in enumerate(data.removeprefix(codecs.BOM_UTF8).split(b"\n"), start=1):
            if not line.strip():
                continue
            record = _audit_record(line)
            if record is not None:
                events.append(record)
            elif skipped is not None:
                skipped.append(n)
        return events

    # ---- stage state -------------------------------------------------------------------
    def state(self) -> dict[str, Any]:
        if not self.state_json.exists():
            return {"stages": {}}
        try:
            state = json.loads(self.state_json.read_text())
            if not all(isinstance(x, dict) for x in (state["stages"], *state["stages"].values())):
                raise TypeError("a stage is not a record")
            return state
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise UnreadableFile(f"{self.state_json.name} cannot be read ({type(e).__name__}). Restore it from a backup, or "
                                 "delete it: the next run writes it again") from e

    def mark(self, stage: str, status: str, **extra: Any) -> None:
        st = self.state()
        st["stages"][stage] = {"status": status, "at": utcnow().isoformat(), **extra}
        atomic_write_text(self.state_json, json.dumps(st, indent=2) + "\n")

    def stage_status(self, stage: str) -> str | None:
        return self.state()["stages"].get(stage, {}).get("status")
