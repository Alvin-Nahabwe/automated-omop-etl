"""Mapping memory: the code mappings people approved in earlier projects, retrieved when new
source terms are mapped.

The memory is one SQLite file (``mapping.memory_path``), normally shared by all the projects on
a server. Each project's entries are replaced whenever its decisions are written to
``source_to_concept_map``, so the memory always holds the project's current reviewed answers.
Only decisions a person approved are remembered: a reviewer's own concept (method ``manual``)
or a suggestion a reviewer approved in the web app (a ``reviewed_at`` stamp). Automatic
approvals (exact matches, confident model answers, earlier memory reuse) are not, so the
memory never learns from itself. Terms that fewer than ``privacy.min_cell_count``
people have are left out.

When terms are mapped (``vocab.mapper``), the memory is used in two ways:

* **reuse**: a term whose description is the same as a remembered one (after normalisation) *in
  the same source vocabulary*, where every remembered answer names the same concept and that
  concept is still a valid standard concept of a domain the term accepts, takes that concept
  (method ``memory``) without asking the model. The mapping is UNCHECKED for a reviewer to
  confirm, unless ``mapping.memory_auto_approve`` is true;
* **retrieval**: for the terms the model maps, the concepts reviewers chose for the most similar
  remembered terms (in any source vocabulary; a line from another one is marked as such) are added
  to the candidates, and listed in the prompt as reviewed examples. A model answer that picks a
  concept the memory offered is UNCHECKED, like a reuse, unless the term's own search scores that
  concept at ``LEXICAL_MIN_SCORE`` or more, or ``mapping.memory_auto_approve`` is true.

A description without a word of three or more letters ("1", "M", "2b") is never reused or
retrieved: such local codes mean different things in different sources.

A remembered description goes into another project's prompt only if its project let its values
reach a model when it recorded (``values_to_llm``) and the entry carries the fingerprint of that
project's privacy settings then (:func:`privacy_fingerprint`). Whenever a command loads a project's
config and the fingerprint differs (:func:`withhold_on_privacy_change`, called by
``config.load_config``), that project's entries are withheld until it records again; an entry
without a fingerprint (written by an earlier release) counts as changed. The project's workspace
keeps where it last wrote (``mapping_memory.json``: the memory path, its key and the fingerprint),
so that the entries are also withheld when the memory path or the project's folder changed since,
and each record names in the project's audit log the file it wrote, which later records find again
and withhold in (:func:`withhold_recorded`). A write that fails withholds the project's earlier
entries first (:meth:`MappingMemory.record`).
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from ..config import ProjectConfig
from ..fsutil import atomic_write_text
from ..models import MappingDecision
from ..privacy import common
from ..workspace import append_audit, utcnow

log = logging.getLogger(__name__)

# the privacy settings that decide whether a project's descriptions may be shared, by name: a
# setting added to ``privacy`` later does not change the fingerprints already recorded
_SHARING_SETTINGS = {"min_cell_count", "send_values_to_llm", "max_values_per_column", "pii_columns",
                     "not_pii_columns", "pii_name_patterns"}
# the privacy settings decided not to change what may be shared (each must be in one of the two sets)
_NOT_SHARING: set[str] = set()
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")  # a sha256 hex digest, as privacy_fingerprint gives
LOCATION_FILE = "mapping_memory.json"  # in the project's workspace: where it last wrote
LOAD_TIMEOUT = 2.0  # seconds a config load waits for another process's write to the memory

SIMILAR_MIN_SCORE = 0.6  # text_score of two descriptions for a remembered term to be retrieved
SIMILAR_LIMIT = 3  # remembered terms retrieved per source term
SIMILAR_POOL = 200  # remembered terms scored per source term (those sharing the most word starts)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mapping (
    project TEXT NOT NULL,
    project_name TEXT,
    source_vocabulary_id TEXT NOT NULL,
    source_code TEXT NOT NULL,
    source_name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    target_domain TEXT,
    target_concept_id INTEGER NOT NULL,
    target_concept_name TEXT,
    target_domain_id TEXT,
    target_vocabulary_id TEXT,
    equivalence TEXT,
    reviewed_by TEXT,
    reviewed_at TEXT,
    recorded_at TEXT NOT NULL,
    frequency INTEGER,
    values_to_llm INTEGER,
    privacy_fingerprint TEXT,
    people INTEGER,
    PRIMARY KEY (project, source_vocabulary_id, source_code)
);
CREATE INDEX IF NOT EXISTS mapping_name_key ON mapping (name_key);
"""

# Columns added after the first release: a file an earlier release made gains them when a project next
# records, and its rows have NULL there, which counts as not allowed (their text stays out of prompts).
_ADDED_COLUMNS = {"frequency": "INTEGER", "values_to_llm": "INTEGER", "privacy_fingerprint": "TEXT", "people": "INTEGER"}
_COLUMNS = ("project", "project_name", "source_vocabulary_id", "source_code", "source_name", "name_key",
            "target_domain", "target_concept_id", "target_concept_name", "target_domain_id", "target_vocabulary_id",
            "equivalence", "reviewed_by", "reviewed_at", "recorded_at", "frequency", "values_to_llm",
            "privacy_fingerprint", "people")

_WORD = re.compile(r"[a-z]{3,}")


@dataclass(frozen=True)
class Remembered:
    """One remembered mapping."""

    project: str
    project_name: str | None
    source_vocabulary_id: str
    source_code: str
    source_name: str
    target_concept_id: int
    target_concept_name: str | None
    target_domain_id: str | None
    equivalence: str | None
    reviewed_by: str | None
    reviewed_at: str | None
    frequency: int | None = None  # how often the recording project saw the term
    values_to_llm: bool = False  # the recording project let its source values reach a model
    privacy_fingerprint: str | None = None  # of the recording project's privacy settings then
    people: int | None = None  # how many different people of that project had it (NULL: rows were counted)
    score: float = 1.0  # similarity of its description to the term it was retrieved for

    def where(self, project: str | None = None) -> str:
        """In which project it was approved (for rationales); who approved it and when only when
        ``project`` is that project: a reviewer's name stays with the project they reviewed in."""
        if project != self.project:
            return f"in project {self.project_name or self.project}"
        who = f" by {self.reviewed_by}" if self.reviewed_by else ""
        when = f" on {self.reviewed_at[:10]}" if self.reviewed_at else ""
        return f"in project {self.project_name or self.project}{who}{when}"

    def text_allowed(self, min_count: int) -> bool:
        """Whether its description may go into a prompt of a project whose small-cell threshold is
        ``min_count``: only if the recording project let its values reach a model under the privacy
        settings recorded with it (an entry without them, from an earlier release, counts as changed),
        and at least ``min_count`` people had the term."""
        return (self.values_to_llm and self.privacy_fingerprint is not None
                and _FINGERPRINT.fullmatch(self.privacy_fingerprint) is not None
                and common(self, min_count))


def name_key(text: str) -> str:
    """The form descriptions are compared in (the mapper's normalisation)."""
    from .mapper import normalize

    return normalize(text)


def meaningful(key: str) -> bool:
    """A normalised description that says what it is (a word of three letters or more), unlike
    local codes such as '1' or 'M'."""
    return bool(_WORD.search(key))


def _prefixes(key: str) -> set[str]:
    return {w[:3] for w in key.split() if len(w) >= 3 and w[:3].isalpha()}


def privacy_fingerprint(cfg: ProjectConfig) -> str:
    """A digest of the settings that decide whether a project's descriptions may be shared: the
    ``privacy`` settings named in :data:`_SHARING_SETTINGS` (whether values reach a model, the
    small-cell threshold, which columns are identifiers), and the model settings its privacy review
    covers and depends on (``llm.provider``, the server's address, ``llm.on_premises``, ``llm.model``),
    and how its people are counted (the rule and the links, people.py). Any change of these counts,
    which errs toward withholding; a setting outside them does not."""
    from ..people import RULE, links_digest, load_links
    from ..privacy_review import destination_id

    try:
        links = load_links(cfg.workdir)
        counted = links_digest(links) if links is not None else None
    except (OSError, ValueError):  # a people.yaml that cannot be read: a value no recorded entry has
        counted = "unreadable"
    payload = {"privacy": cfg.privacy.model_dump(mode="json", include=_SHARING_SETTINGS),
               "llm": {"provider": cfg.llm.provider, "on_premises": cfg.llm.on_premises, "model": cfg.llm.model,
                       "destination": destination_id(cfg)},
               "people": {"rule": RULE, "links": counted}}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def project_key(cfg: ProjectConfig) -> str:
    """The project's key in the memory: its workspace path, as ``Pipeline.remember_mappings`` writes it."""
    return str(Path(cfg.workdir))


class LocationUnreadable(ValueError):
    """A workspace's :data:`LOCATION_FILE` exists but cannot be read or used. The message names the
    file and what to do; ``kind`` is the underlying error's type name."""

    def __init__(self, path: Path, kind: str) -> None:
        super().__init__(f"{path} could not be read ({kind}): where this project last wrote to the mapping "
                         "memory is not known; check it, then remove it, and the next record writes it again")
        self.path, self.kind = path, kind


def recorded_location(workdir: str | Path) -> dict[str, str] | None:
    """Where the project with workspace ``workdir`` last wrote to the memory (``memory_path`` and
    ``project``, its key there: an absolute path), or None if it never did. Other keys in the file
    are ignored. A file that cannot be read or does not hold both raises :class:`LocationUnreadable`."""
    path = Path(workdir) / LOCATION_FILE
    try:
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as e:  # ValueError: not JSON, or not UTF-8; RecursionError: too deep
        raise LocationUnreadable(path, type(e).__name__) from e
    keys = ("memory_path", "project")
    if (not isinstance(data, dict) or not all(isinstance(data.get(k), str) and data[k] for k in keys)
            or not Path(data["project"]).is_absolute()):
        raise LocationUnreadable(path, "not a memory path and an absolute project key")
    return {k: data[k] for k in keys}


def save_location(workdir: str | Path, memory_path: str | Path, project: str) -> None:
    atomic_write_text(Path(workdir) / LOCATION_FILE,
                      json.dumps({"memory_path": str(memory_path), "project": project}, indent=2) + "\n")


MOVED = "memory location changed"
UNRESOLVED = "the memory path could not be resolved"


# the pairs of paths already logged as not resolvable: a config load runs on every web page
_UNRESOLVED_LOGGED: set[tuple[str, str]] = set()


def _same_file(a: str | Path, b: str | Path) -> tuple[bool, bool]:
    """Whether two paths name one file (through a symlink, say), whether or not it exists yet, and
    whether both could be resolved. When either cannot be (a symlink loop: RuntimeError before
    Python 3.13; a relative path whose folder is gone; a path the system cannot take, with a NUL
    byte in it: ValueError), they are compared as written, which can only
    say "not the same" wrongly (the safe way: the entries are withheld), and that is logged, once
    per pair of paths in a process."""
    try:
        return Path(a).resolve() == Path(b).resolve(), True
    except (OSError, RuntimeError, ValueError) as e:
        pair = tuple(sorted((str(a), str(b))))
        if pair not in _UNRESOLVED_LOGGED:
            _UNRESOLVED_LOGGED.add(pair)
            log.warning("mapping memory: %s and %s could not be resolved (%s: %s); they are compared as written",
                        a, b, type(e).__name__, e)
        return Path(a) == Path(b), False


def same_path_in(path: str | Path, paths: Iterable[str]) -> bool:
    """Whether one of ``paths`` names the file at ``path`` (:func:`_same_file`)."""
    return any(_same_file(p, path)[0] for p in paths)


def _earlier_location(cfg: ProjectConfig) -> tuple[tuple[Path, str, str] | None, bool]:
    """:func:`earlier_location`, and whether it left the location out because its key is another
    live project's own."""
    recorded = recorded_location(cfg.workdir)
    if recorded is None:
        return None, False
    path, key = Path(recorded["memory_path"]), recorded["project"]
    current = cfg.mapping.memory_path
    if key == project_key(cfg):
        if current is None:
            return (path, key, MOVED), False
        same, resolved = _same_file(current, path)
        return (None if same else (path, key, MOVED if resolved else UNRESOLVED)), False
    if _anothers_own(key):
        return None, True
    return (path, key, MOVED), False


def earlier_location(cfg: ProjectConfig) -> tuple[Path, str, str] | None:
    """The memory path and key the project last wrote under (its workspace's :data:`LOCATION_FILE`),
    when either is not the current one, and why they are taken for another (:data:`MOVED`, or
    :data:`UNRESOLVED` when the paths could not be compared); None when they are the current ones,
    when it never wrote, and when that key is another project's own (a copied workspace names the
    project it was copied from, which keeps its entries under its own settings). Raises
    :class:`LocationUnreadable`."""
    return _earlier_location(cfg)[0]


def _anothers_own(key: str) -> bool:
    """Whether the project key ``key`` is the key of a live project's own workspace (which names it
    as its own): a copied workspace names the project it was copied from."""
    try:
        theirs = recorded_location(key)
    except (OSError, ValueError):  # not a live project's workspace: its key is this project's past
        return False
    return theirs is not None and theirs["project"] == key


def withhold_previous(cfg: ProjectConfig, timeout: float = 30.0) -> tuple[int, str]:
    """Withhold all of the project's shared entries at the location it last wrote, when that is not
    its current one; returns how many, and why (:func:`earlier_location`). Raises when the location
    or the memory cannot be read or written."""
    earlier = earlier_location(cfg)
    if earlier is None or not earlier[0].exists():
        return 0, MOVED
    return MappingMemory(earlier[0]).withhold(earlier[1], None, timeout=timeout), earlier[2]


def file_identity(path: str | Path) -> dict[str, str | int] | None:
    """The file at ``path`` as a record of a write names it (``resolved``: its resolved path, and its
    ``st_dev`` and ``st_ino``), so that it can be found again where a path no longer leads to it;
    None when the file cannot be read (not there, no access, a path the system cannot take)."""
    try:
        st = os.stat(path)
        return {"resolved": str(Path(path).resolve()), "st_dev": st.st_dev, "st_ino": st.st_ino}
    except (OSError, RuntimeError, ValueError):
        return None


def _same_identity(path: str, identity: tuple[int, int]) -> bool:
    found = file_identity(path)
    return found is not None and (found["st_dev"], found["st_ino"]) == identity


@dataclass(frozen=True)
class _Written:
    """A memory file the project's audit log says it recorded to: the path and key it wrote under
    (key None: an earlier release's record, which names none), and the file's identity, when the
    record names it (``resolved``, then ``(st_dev, st_ino)``)."""
    path: str
    key: str | None
    resolved: str | None = None
    identity: tuple[int, int] | None = None


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _written_files(workdir: str | Path) -> tuple[list[_Written], bool]:
    """Every memory file the project's audit log (``audit.jsonl`` in ``workdir``) says it recorded
    to (each ``mapping_memory_recorded`` event), and whether the log was read in full: False when it
    cannot be read, or holds a line that is not a JSON object (which may have been such a record)."""
    try:
        text = (Path(workdir) / "audit.jsonl").read_text()
    except FileNotFoundError:
        return [], True
    except (OSError, ValueError):  # ValueError: not in the locale's encoding
        return [], False
    files: dict[_Written, None] = {}
    complete = True
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except (ValueError, RecursionError):  # not JSON, or nested too deeply to parse: not read
            complete = False
            continue
        if not isinstance(e, dict):
            complete = False
            continue
        if e.get("event") != "mapping_memory_recorded":
            continue
        path, key = e.get("path"), e.get("project")
        if not isinstance(path, str) or not path:
            complete = False
            continue
        key = key if isinstance(key, str) and Path(key).is_absolute() else None
        resolved, dev, ino = e.get("resolved"), e.get("st_dev"), e.get("st_ino")
        if key is not None and isinstance(resolved, str) and resolved and _is_int(dev) and _is_int(ino):
            files[_Written(path, key, resolved, (dev, ino))] = None
        else:
            files[_Written(path, key)] = None
    return list(files), complete


@dataclass
class EarlierFiles:
    """What :func:`withhold_recorded` did. ``withheld``: how many entries it withheld; ``confirmed``:
    whether every memory file the project recorded to, other than the current one, is known to
    offer none of its entries now; ``gone``: the paths it recorded to whose file was not found
    again; ``failures``: (path, error type name) of each file that could not be withheld."""
    withheld: int = 0
    confirmed: bool = True
    gone: list[str] = field(default_factory=list)
    failures: list[tuple[str, str]] = field(default_factory=list)


def withhold_recorded(cfg: ProjectConfig, timeout: float = 30.0) -> EarlierFiles:
    """Withhold the project's shared entries in every memory file its audit log says it recorded to,
    other than its current one, each found again by the identity its record names (at its resolved
    path, the path it wrote to or the current path, where the same file is found). A file that is not found
    there, a record that names no identity (an earlier release's), an audit log not read in full
    and a location (:data:`LOCATION_FILE`) that no such record covers leave ``confirmed`` False:
    such a file may still offer the project's entries. A key that is another live project's own is
    left alone (:func:`earlier_location`) and leaves ``confirmed`` False too: a moved workspace cannot
    be told from a copied one. Never raises: a file that cannot be withheld is listed
    in ``failures``, and the next record tries again (the audit log keeps every record)."""
    out = EarlierFiles()
    written, out.confirmed = _written_files(cfg.workdir)
    own = project_key(cfg)
    current = cfg.mapping.memory_path
    here = file_identity(current) if current is not None else None
    here_id = (here["st_dev"], here["st_ino"]) if here is not None else None
    try:
        location, skipped = _earlier_location(cfg)
    except LocationUnreadable:
        out.confirmed, location, skipped = False, None, False
    if skipped:
        out.confirmed = False  # a moved workspace looks like a copied one: its entries may still be offered
    if location is not None and not any(w.identity is not None and (w.path, w.key) == (str(location[0]), location[1])
                                        for w in written):
        out.confirmed = False  # its file is not named by any record: it cannot be found again
    done: set[tuple[str, str]] = set()
    for w in written:
        key = w.key or own
        if key != own and _anothers_own(key):
            out.confirmed = False  # left alone, and not known to be a copy's original rather than a moved project's past
            continue
        where = None
        if w.identity is not None:
            where = next((p for p in (w.resolved, w.path) if p and _same_identity(p, w.identity)), None)
            if where is None and w.identity == here_id:  # the file itself was moved to the current path
                where = str(current)
        if where is not None and w.identity == here_id and key == own:
            continue  # the current file: the record withholds there itself
        if where is None:
            out.confirmed = False
            out.gone.append(w.path)
        target = where or w.path  # not found: whatever is at the path now is withheld all the same
        if (target, key) in done:
            continue
        done.add((target, key))
        try:  # a file found above and gone since cannot be opened: a failure
            if where is not None or Path(target).exists():
                out.withheld += MappingMemory(target).withhold(key, None, timeout=timeout)
        except (sqlite3.Error, OSError, RuntimeError, ValueError) as e:
            out.confirmed = False
            out.failures.append((target, type(e).__name__))
    return out


def _tell(cfg: ProjectConfig, event: str, message: str, **fields: object) -> None:
    """Say ``message`` on stderr at WARNING (a config load has no log of its own), and record
    ``event`` in the project's audit log, once while it repeats unchanged (the web app loads every
    project's config on each page)."""
    print(f"WARNING: {message}", file=sys.stderr, flush=True)
    audit_log = Path(cfg.workdir) / "audit.jsonl"
    if not audit_log.parent.is_dir():  # a project that never ran: nothing to record it in
        return
    try:
        if _last_event(audit_log) == {"event": event, **fields}:
            return
        append_audit(audit_log, event, **fields)
    except OSError as e:
        print(f"WARNING: {audit_log} could not be written ({type(e).__name__}: {e})", file=sys.stderr, flush=True)


def _last_event(audit_log: Path) -> dict | None:
    if not audit_log.exists():
        return None
    with audit_log.open("rb") as fh:
        fh.seek(max(0, fh.seek(0, os.SEEK_END) - 4096))
        lines = fh.read().splitlines()
    try:
        last = json.loads(lines[-1]) if lines else None
    except ValueError:
        return None
    if isinstance(last, dict):
        last.pop("ts", None)
    return last


def withhold_on_privacy_change(cfg: ProjectConfig) -> int | None:
    """Withhold ``cfg``'s project's shared entries from other projects' prompts when its privacy
    settings differ from those recorded with them (or none were recorded), and all of those it
    wrote at another memory path or under another key (its folder moved). Called whenever a command
    loads the project's config. Reads first and writes only when an entry must change, waiting at
    most :data:`LOAD_TIMEOUT` for another process's write; never creates a file. Each withhold and
    each failure is said on stderr and audited in the project's ``audit.jsonl``. Returns how many
    entries were withheld, or None when one could not be (never raised: loading a config does not
    fail on the memory, and the next load tries again)."""
    failed, earlier = False, None
    try:
        earlier = earlier_location(cfg)
    except LocationUnreadable as e:
        failed = True
        _tell(cfg, "mapping_memory_withhold_failed", f"project {cfg.name}: {e}", path=str(e.path), error=e.kind)
    targets: list[tuple[Path, str, str | None, str]] = []
    if earlier is not None:
        targets.append((earlier[0], earlier[1], None, earlier[2]))
    if cfg.mapping.memory_path is not None:
        targets.append((Path(cfg.mapping.memory_path), project_key(cfg), privacy_fingerprint(cfg),
                        "privacy settings changed"))
    total = 0
    for path, project, fingerprint, why in targets:
        try:
            if not path.exists():
                continue
            n = MappingMemory(path).withhold(project, fingerprint, timeout=LOAD_TIMEOUT)
        except (sqlite3.Error, OSError, ValueError) as e:
            failed = True
            _tell(cfg, "mapping_memory_withhold_failed",
                  f"the mapping memory {path} could not be updated ({type(e).__name__}: {e}): a change of project "
                  f"{cfg.name}'s privacy settings or memory location may not have taken effect there yet; run "
                  "`omop-agent mapping-memory` once it can be written", path=str(path), error=type(e).__name__)
            continue
        if n:
            total += n
            _tell(cfg, "mapping_memory_withheld",
                  f"mapping memory {path}: {n} entries of project {cfg.name} are no longer offered to other "
                  f"projects' prompts ({why}); its next record (the mapping stage, or `omop-agent mapping-memory`) "
                  "offers them as its current settings allow", path=str(path), entries=n, why=why)
    return None if failed else total


def _stale_where(fp_column: str, fingerprint: str | None) -> str:
    """The WHERE clause of :meth:`MappingMemory.withhold`: a project's shared entries, all of them or
    (with ``fingerprint``) those whose ``fp_column`` is missing or another. Takes the project and,
    with ``fingerprint``, the fingerprint as parameters."""
    changed = f" AND ({fp_column} IS NULL OR {fp_column} != ?)" if fingerprint is not None else ""
    return "project = ? AND values_to_llm = 1" + changed


class MemoryWriteError(Exception):
    """:meth:`MappingMemory.record` failed. ``withheld`` says whether the project's earlier entries in
    this file were withheld from other projects' prompts before the failure (otherwise they are as
    they were). It says nothing of other memory files (:func:`withhold_recorded`)."""

    def __init__(self, error: BaseException, withheld: bool) -> None:
        state = ("its earlier entries in this file are withheld from other projects' prompts" if withheld else
                 "its earlier entries in this file could not be withheld either, and are still offered to other "
                 "projects' prompts as recorded before")
        self.cause = f"{type(error).__name__}: {error}"
        super().__init__(f"{self.cause}; {state}")
        self.withheld = withheld


def human_approved(d: MappingDecision) -> bool:
    """A mapping a person chose or approved (not an automatic approval)."""
    return d.status == "APPROVED" and d.target_concept_id != 0 and (d.method == "manual" or bool(d.reviewed_at))


def _offered(r: Remembered, min_people: int, project: str | None) -> bool:
    """Whether a project may use the entry: its own, or one that enough people had where it was made
    (that another project has a rare term at all can say something about a person there)."""
    return r.project == project or common(r, min_people)


class MappingMemory:
    """The SQLite store. Opened per use; safe to share between projects and processes."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._rows: list[Remembered] | None = None
        self._keys: list[str] = []  # name_key of each row
        self._by_key: dict[str, list[int]] = {}
        self._by_prefix: dict[str, set[int]] = {}  # first 3 letters of a word -> rows (similar())
        self.warning: str | None = None  # set when the file stays open to other accounts
        self.notice: str | None = None  # set when the file has no mappings table yet (read as empty)

    def _tighten(self) -> None:
        # Reviewed descriptions and reviewer names: no access for other accounts. The group the
        # site may share the file with keeps its access.
        try:
            mode = os.stat(self.path).st_mode
        except OSError:
            return
        if mode & 0o007:
            try:
                os.chmod(self.path, mode & 0o770)
            except OSError as e:  # another account's file, or a read-only mount: reported, not fatal
                self.warning = (f"{self.path} is open to other accounts (mode {mode & 0o777:o}) and this "
                                f"account cannot change that ({e.strerror}): remove their access")

    def _write_conn(self, timeout: float = 30.0) -> sqlite3.Connection:
        """A connection that may create and upgrade the file, inside an open write transaction."""
        # A directory made here is 0700 (an existing one is the site's to set); the file is created
        # 0600. SQLite gives its journal the file's mode.
        if not self.path.parent.is_dir():
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.path.parent.chmod(0o700)  # mkdir's mode is reduced by the umask
        self._tighten()  # before the open, so that a file this account cannot write is still reported
        os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
        self._tighten()
        conn = sqlite3.connect(self.path, timeout=timeout, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            # one write transaction for the schema, its upgrade and the change, so that processes
            # opening a file an earlier release made at the same moment upgrade it one at a time
            conn.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    conn.execute(statement)
            have = {r[1] for r in conn.execute("PRAGMA table_info(mapping)")}
            for name, kind in _ADDED_COLUMNS.items():
                if name not in have:
                    conn.execute(f"ALTER TABLE mapping ADD COLUMN {name} {kind}")
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            conn.close()
            raise
        return conn

    def _read_conn(self, timeout: float = 30.0) -> sqlite3.Connection:
        """A read-only connection: reading never creates, upgrades or rewrites the file, so it works
        on a file the app may read but not write."""
        self._tighten()
        conn = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=timeout)
        conn.row_factory = sqlite3.Row
        return conn

    def record(
        self, project: str, project_name: str | None, decisions: Iterable[MappingDecision], min_count: int = 1,
        values_to_llm: bool = False, fingerprint: str | None = None,
    ) -> int:
        """Replace ``project``'s entries with its human-approved decisions; returns how many.
        ``values_to_llm`` says whether that project lets its source values reach a model, and
        ``fingerprint`` is its :func:`privacy_fingerprint`: only with both may its descriptions go
        into other projects' prompts (:meth:`Remembered.text_allowed`). The earlier entries are
        withheld from those prompts first, in a transaction of their own: if the replacement fails,
        they stay withheld. Any failure raises :class:`MemoryWriteError`."""
        now = utcnow().isoformat(timespec="seconds")
        rows = [
            (project, project_name, d.source_vocabulary_id, d.source_code, d.source_name, name_key(d.source_name),
             d.target_domain, d.target_concept_id, d.target_concept_name, d.target_domain_id,
             d.target_vocabulary_id, d.equivalence, d.reviewed_by, d.reviewed_at, now, d.frequency,
             int(values_to_llm), fingerprint, d.people)
            for d in decisions
            if human_approved(d) and common(d, min_count)
        ]
        withheld = False
        try:
            conn = self._write_conn()
        except Exception as e:  # an interrupt is not wrapped: it stops the run as it would anywhere
            raise MemoryWriteError(e, withheld) from e
        try:
            conn.execute("UPDATE mapping SET values_to_llm = 0 WHERE project = ? AND values_to_llm = 1", (project,))
            conn.commit()
            withheld = True
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM mapping WHERE project = ?", (project,))
            conn.executemany(f"INSERT INTO mapping ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))})",
                             rows)
            conn.commit()
        except BaseException as e:
            if conn.in_transaction:
                conn.rollback()
            if isinstance(e, Exception):
                raise MemoryWriteError(e, withheld) from e
            raise
        finally:
            conn.close()
            self._rows = None
        return len(rows)

    def offered(self, project: str, timeout: float = 1.0) -> bool:
        """Whether some of ``project``'s entries in this file are offered to other projects' prompts,
        read from the file: True when that cannot be told; False when none is, or when no file can
        be at the path (a file the project wrote that a path no longer leads to is found again by
        :func:`withhold_recorded`)."""
        try:
            os.stat(self.path)
        except OSError as e:
            return e.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)
        except ValueError:  # a path the system cannot take (a NUL byte, a lone surrogate)
            return True
        try:
            conn = self._read_conn(timeout)
            try:
                if "values_to_llm" not in {r[1] for r in conn.execute("PRAGMA table_info(mapping)")}:
                    return False  # no table yet, or an earlier release's: nothing is shared
                return conn.execute(f"SELECT 1 FROM mapping WHERE {_stale_where('privacy_fingerprint', None)} "
                                    "LIMIT 1", (project,)).fetchone() is not None
            finally:
                conn.close()
        except (sqlite3.Error, OSError, RuntimeError, ValueError):
            return True

    def withhold(self, project: str, fingerprint: str | None = None, timeout: float = 30.0) -> int:
        """Withhold ``project``'s shared entries, all of them or (with ``fingerprint``) those whose
        recorded privacy fingerprint is another or missing; returns how many. Reads first: writes
        only when one must change."""
        conn = self._read_conn(timeout)
        try:
            have = {r[1] for r in conn.execute("PRAGMA table_info(mapping)")}
            if "values_to_llm" not in have:  # no table yet, or an earlier release's: nothing is shared
                return 0
            args = (project,) if fingerprint is None else (project, fingerprint)
            fp = "privacy_fingerprint" if "privacy_fingerprint" in have else "NULL"  # NULL: an earlier release's file
            stale = conn.execute(f"SELECT count(*) FROM mapping WHERE {_stale_where(fp, fingerprint)}",
                                 args).fetchone()[0]
        finally:
            conn.close()
        if not stale:
            return 0
        conn = self._write_conn(timeout)  # adds the fingerprint column to an earlier release's file
        try:
            n = conn.execute(f"UPDATE mapping SET values_to_llm = 0 WHERE {_stale_where('privacy_fingerprint', fingerprint)}",
                             args).rowcount
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
        self._rows = None
        log.info("mapping memory %s: %d entries of project %s withheld from other projects' prompts",
                 self.path, n, project)
        return n

    def _all(self) -> list[Remembered]:
        if self._rows is None:
            if not self.path.exists():
                self._rows = []
                return self._rows
            conn = self._read_conn()
            try:
                have = {r[1] for r in conn.execute("PRAGMA table_info(mapping)")}
                if not have:
                    # an empty database is what a first write that did not finish leaves (the file is
                    # created before its table): read as empty, and said so. A database with other
                    # tables is not a memory file (mapping.memory_path names the wrong file), and a
                    # file that is not SQLite raises from the PRAGMA above: neither reads as empty.
                    if conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
                        raise ValueError(f"{self.path} is not a mapping memory file: it is an SQLite database "
                                         "without the memory's mappings table (check mapping.memory_path)")
                    self.notice = (f"{self.path} has no mappings table yet (an empty file): no remembered "
                                   "mappings were read")
                # a file an earlier release made lacks the added columns until a project records
                # again: they read as unset, which keeps its descriptions out of prompts
                cols = ", ".join(c if c in have else f"NULL AS {c}" for c in _COLUMNS)
                rows = conn.execute(
                    f"SELECT {cols} FROM mapping ORDER BY project, source_vocabulary_id, source_code"
                ) if have else []
                self._rows = [
                    Remembered(
                        project=r["project"], project_name=r["project_name"],
                        source_vocabulary_id=r["source_vocabulary_id"], source_code=r["source_code"],
                        source_name=r["source_name"], target_concept_id=r["target_concept_id"],
                        target_concept_name=r["target_concept_name"], target_domain_id=r["target_domain_id"],
                        equivalence=r["equivalence"], reviewed_by=r["reviewed_by"], reviewed_at=r["reviewed_at"],
                        frequency=r["frequency"], values_to_llm=r["values_to_llm"] == 1,
                        privacy_fingerprint=r["privacy_fingerprint"], people=r["people"],
                    )
                    for r in rows
                ]
            finally:
                conn.close()
            self._keys = [name_key(r.source_name) for r in self._rows]
            self._by_key, self._by_prefix = {}, {}
            for i, key in enumerate(self._keys):
                if meaningful(key):
                    self._by_key.setdefault(key, []).append(i)
                    for p in _prefixes(key):
                        self._by_prefix.setdefault(p, set()).add(i)
        return self._rows

    def same(self, source_name: str, source_vocabulary_id: str, *, min_people: int, project: str | None = None
             ) -> list[Remembered]:
        """Remembered terms of the same source vocabulary with the same (normalised, meaningful)
        description. The vocabulary is required: the same words mean different things in different
        source vocabularies, so a mapping is only ever reused within the one it was approved in.
        Another project's entry counts only if at least ``min_people`` people there had the term;
        ``project``'s own always do."""
        key = name_key(source_name)
        if not meaningful(key):
            return []
        rows = self._all()
        return [rows[i] for i in self._by_key.get(key, [])
                if rows[i].source_vocabulary_id == source_vocabulary_id and _offered(rows[i], min_people, project)]

    def similar(self, source_name: str, limit: int = SIMILAR_LIMIT, min_score: float = SIMILAR_MIN_SCORE,
                *, min_people: int, project: str | None = None) -> list[Remembered]:
        """The remembered terms whose descriptions are most like ``source_name`` (best first, one per
        concept), of those :meth:`same` may use."""
        from .mapper import text_score

        key = name_key(source_name)
        if not meaningful(key):
            return []
        rows = self._all()
        # only the rows that share the start of a word with the description can score: the
        # SIMILAR_POOL rows that share the most are scored
        shared: Counter[int] = Counter()
        for p in _prefixes(key):
            shared.update(i for i in self._by_prefix.get(p, ()) if _offered(rows[i], min_people, project))
        near = sorted(shared, key=lambda i: (-shared[i], i))[:SIMILAR_POOL]
        scored: dict[int, Remembered] = {}
        for i in near:
            r = rows[i]
            s = round(text_score(key, self._keys[i]), 3)
            if s >= min_score and (r.target_concept_id not in scored or s > scored[r.target_concept_id].score):
                scored[r.target_concept_id] = Remembered(**{**r.__dict__, "score": s})
        return sorted(scored.values(), key=lambda r: (-r.score, r.target_concept_id))[:limit]

    def stats(self) -> dict[str, int]:
        rows = self._all()
        return {
            "mappings": len(rows),
            "projects": len({r.project for r in rows}),
            "concepts": len({r.target_concept_id for r in rows}),
        }


__all__ = ["MappingMemory", "MemoryWriteError", "Remembered", "human_approved", "meaningful", "name_key",
           "privacy_fingerprint", "project_key", "recorded_location", "save_location", "withhold_on_privacy_change",
           "withhold_previous"]
