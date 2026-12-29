"""Whether the ETL spec on disk may pass the design review gate.

A spec the validator finds errors in fails later, in the mapping stage or the build, so no
reviewer can let it through: the pipeline stops at the gate before it asks its approver (``run
--yes``, recorded approvals, the terminal prompt) and checks again if the spec changed while the
approver was asked; ``map`` checks it before mapping; the web app and ``omop-agent approve``
refuse to record an approval of it (``approve_design``). The spec is checked as it is on disk,
not from ``design_issues.json``, which a hand edit leaves behind.

Not this module's job: what the validator checks (``validate.validate_spec``), or what an
approval covers (``approvals``). Warnings do not block, except those saying a check did not run
(``validate.UNCHECKED_PREFIXES``). Any check that could not run blocks: the spec does not load,
the database is out of reach or busy, the validator fails. The gate is not passed on a spec
nobody could check.
"""

from __future__ import annotations

import sys
import traceback
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Callable

import psycopg
import yaml

from ..approvals import Approval
from ..config import ProjectConfig
from ..db import Schemas, error_trace
from ..fsutil import UnreadableFile
from ..textclip import clip
from ..models import ETLSpec, SourceAnnotations, SourceProfile
from ..workspace import Workspace
from .validate import UNCHECKED_PREFIXES, SpecIssue, format_issues, validate_spec

# A check waits this long for a lock another session holds, then gives up (and blocks): it must
# not queue behind a build, nor hold locks a build then waits for.
LOCK_TIMEOUT_MS = 3000


@dataclass
class DesignCheck:
    spec: ETLSpec | None  # the spec that was checked (None if it does not load)
    digest: str | None  # its approval digest (approvals.artifact_digest of the same text)
    issues: list[SpecIssue] = field(default_factory=list)  # what to show: all the validator found
    blocking: list[SpecIssue] = field(default_factory=list)  # why the gate may not pass

    @property
    def ok(self) -> bool:
        return not self.blocking

    def message(self, fix: str) -> str:
        """What stops the gate. ``fix`` (what the operator can do) comes first: callers cut the
        message short (the web app's run status)."""
        return (f"The ETL design cannot pass its review: {fix}\n"
                f"{len(self.blocking)} problem(s) in etl_spec.yaml:\n{format_issues(self.blocking)}")


def _unchecked(spec: ETLSpec | None, digest: str | None, why: str) -> DesignCheck:
    issue = SpecIssue(severity="error", message=f"the design could not be checked: {why}")
    return DesignCheck(spec=spec, digest=digest, issues=[issue], blocking=[issue])


def current_digest(ws: Workspace) -> str | None:
    """The approval digest of etl_spec.yaml as it is now (None if it cannot be read)."""
    from ..approvals import spec_digest

    try:
        return spec_digest(ws.spec_yaml.read_text())
    except (OSError, UnicodeDecodeError):
        return None


def check_design(
    cfg: ProjectConfig, ws: Workspace, schemas: Schemas, open_conn: Callable[[], psycopg.Connection]
) -> DesignCheck:
    """Validate ``etl_spec.yaml`` as it is now. ``open_conn`` gives the connection the validator
    EXPLAINs with; everything runs in a transaction that is rolled back (on the caller's
    connection too: call it between stages, with nothing uncommitted); the caller closes it."""
    from ..approvals import spec_digest
    from ..privacy import apply_overrides, link_columns

    try:
        text = ws.spec_yaml.read_text()
    except (OSError, UnicodeDecodeError) as e:
        return _unchecked(None, None, f"{ws.spec_yaml.name} cannot be read ({type(e).__name__})")
    digest = spec_digest(text)
    try:
        spec = ETLSpec.model_validate(yaml.safe_load(text))
    except (ValueError, yaml.YAMLError) as e:  # pydantic's ValidationError is a ValueError
        return _unchecked(None, digest, f"{ws.spec_yaml.name} is not a valid ETL spec: {clip(str(e), 1500)}")
    if not ws.profile_json.exists():  # without it the validator cannot tell which columns identify people
        return _unchecked(spec, digest, f"the source has not been profiled ({ws.profile_json.name} is missing), "
                                        "so the columns that identify people cannot be checked; run "
                                        "`omop-agent profile` first")
    try:  # the privacy decisions decide which columns are identifiers that must not be loaded
        ann = ws.load_json(ws.annotations_json, SourceAnnotations) if ws.annotations_json.exists() else None
        staged = ws.load_json(ws.profile_json, SourceProfile)
        profile = apply_overrides(staged, cfg.privacy, ann)
        links = link_columns(staged, cfg.privacy)  # the reviewed flags only: the model's labels never link
    except (OSError, ValueError) as e:
        return _unchecked(spec, digest, str(e) if isinstance(e, UnreadableFile)
                          else f"the source profile cannot be read ({type(e).__name__})")
    conn = None
    try:
        conn = open_conn()
        conn.execute(f"SET LOCAL lock_timeout = {int(LOCK_TIMEOUT_MS)}")  # until the rollback below
        issues = validate_spec(spec, profile, conn, schemas, privacy=cfg.privacy, cfg=cfg, link_columns=links)
    except psycopg.errors.LockNotAvailable:  # the validator stops at the first lock wait that timed out
        return _unchecked(spec, digest, "the database is busy (a table it needs is locked by another session, "
                                        "e.g. a run); try again when it is done")
    except psycopg.Error as e:  # only the exception's type: a database message can quote values
        return _unchecked(spec, digest, f"the database could not be used ({type(e).__name__})")
    except Exception as e:  # noqa: BLE001 - any failure of the check blocks the gate; its type only
        # the operator is told the type; the traceback, needed to find the cause, goes to the audit
        # log (the web app does not show it: web/app.py AUDIT_HIDDEN) and to stderr, which in a web
        # run is the job log its viewers read, so without a database error's statement excerpt
        print(f"design check failed:\n{error_trace(e)}", file=sys.stderr, flush=True)
        ws.audit("design_check_failed", error_type=type(e).__name__, traceback=traceback.format_exc())
        return _unchecked(spec, digest, f"the check failed ({type(e).__name__})")
    finally:
        if conn is not None and not conn.closed:
            with suppress(psycopg.Error):  # cleanup only: the outcome is decided above
                conn.rollback()
    blocking = [i for i in issues if i.severity == "error" or i.message.startswith(UNCHECKED_PREFIXES)]
    return DesignCheck(spec=spec, digest=digest, issues=issues, blocking=blocking)


def check_design_at(cfg: ProjectConfig, ws: Workspace, connect_timeout: int = 10) -> DesignCheck:
    """``check_design`` on a connection of its own to the project's database (closed after).
    The validator's statements write (in transactions that are rolled back): a read-only
    connection cannot run them, and the design then does not pass."""
    from ..db import connect

    opened: list[psycopg.Connection] = []

    def open_conn() -> psycopg.Connection:
        opened.append(connect(cfg.target.url, connect_timeout=connect_timeout))
        return opened[-1]

    try:
        return check_design(cfg, ws, Schemas.from_config(cfg.target), open_conn)
    finally:
        for c in opened:
            with suppress(psycopg.Error):
                c.close()


def approve_design(
    cfg: ProjectConfig, ws: Workspace, by: str, note: str = "", expected_digest: str | None = None,
    holder: str = "design approval", connect_timeout: int = 10,
) -> tuple[DesignCheck, Approval | None]:
    """Check etl_spec.yaml and, if it may pass, record ``by``'s approval of the spec that was
    checked. Returns (check, approval), or (check, None) when the design may not pass.

    Raises RunInProgress while a run holds the project's run lock (the check would compete with it
    for the same tables), and ApprovalConflict when the spec is not the one ``expected_digest``
    names or changed during the check. Callers also refuse while a web run is queued and has not
    taken the lock yet (``web.jobs.JobStore.active``), as mapping edits do."""
    from ..approvals import ApprovalConflict, record_approval
    from ..runlock import run_lock

    with run_lock(ws, holder, wait_s=2):  # no run starts while the spec is checked and approved
        check = check_design_at(cfg, ws, connect_timeout)
        if expected_digest is not None and check.digest != expected_digest:
            raise ApprovalConflict("the ETL design changed after the page was loaded")
        if not check.ok:
            return check, None
        return check, record_approval(ws, "design", by, note, expected_digest=check.digest)
