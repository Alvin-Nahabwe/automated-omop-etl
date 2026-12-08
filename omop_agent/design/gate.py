"""Whether the ETL spec on disk may pass the design review gate.

A spec the validator finds errors in fails later, in the mapping stage or the build, so no
reviewer can let it through: the pipeline stops at the gate before it asks its approver (``run
--yes``, recorded approvals, the terminal prompt), and the web app and ``omop-agent approve``
refuse to record an approval of it. The spec is checked as it is on disk when the gate is
reached, not from ``design_issues.json``, which a hand edit leaves behind.

Not this module's job: what the validator checks (``validate.validate_spec``), or what an
approval covers (``approvals``). Warnings do not block. A check that could not run (the spec
does not load, the database is out of reach, the EXPLAINs could not run) blocks: the gate is
not passed on a spec nobody could check.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
from typing import Callable

import psycopg
import yaml

from ..config import ProjectConfig
from ..db import Schemas
from ..models import ETLSpec, SourceAnnotations, SourceProfile
from ..workspace import Workspace
from .validate import EXPLAIN_UNAVAILABLE, SpecIssue, format_issues, validate_spec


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
        message short (the web app's run status, the stage state)."""
        return (f"The ETL design cannot pass its review: {fix}\n"
                f"{len(self.blocking)} problem(s) in etl_spec.yaml:\n{format_issues(self.blocking)}")


def _unchecked(spec: ETLSpec | None, digest: str | None, why: str) -> DesignCheck:
    issue = SpecIssue(severity="error", message=f"the design could not be checked: {why}")
    return DesignCheck(spec=spec, digest=digest, issues=[issue], blocking=[issue])


def check_design(
    cfg: ProjectConfig, ws: Workspace, schemas: Schemas, open_conn: Callable[[], psycopg.Connection]
) -> DesignCheck:
    """Validate ``etl_spec.yaml`` as it is now. ``open_conn`` gives the connection the validator
    EXPLAINs with (statements run in transactions that are rolled back); the caller closes it."""
    from ..approvals import spec_digest
    from ..privacy import apply_overrides

    try:
        text = ws.spec_yaml.read_text()
    except OSError as e:
        return _unchecked(None, None, f"{ws.spec_yaml.name} cannot be read ({type(e).__name__})")
    digest = spec_digest(text)
    try:
        spec = ETLSpec.model_validate(yaml.safe_load(text))
    except (ValueError, yaml.YAMLError) as e:  # pydantic's ValidationError is a ValueError
        return _unchecked(None, digest, f"{ws.spec_yaml.name} is not a valid ETL spec: {str(e)[:1500]}")
    try:  # the privacy decisions decide which columns are identifiers that must not be loaded
        profile = None
        if ws.profile_json.exists():
            ann = ws.load_json(ws.annotations_json, SourceAnnotations) if ws.annotations_json.exists() else None
            profile = apply_overrides(ws.load_json(ws.profile_json, SourceProfile), cfg.privacy, ann)
    except (OSError, ValueError) as e:
        return _unchecked(spec, digest, f"the source profile cannot be read ({type(e).__name__})")
    conn = None
    try:
        conn = open_conn()
        issues = validate_spec(spec, profile, conn, schemas, privacy=cfg.privacy, cfg=cfg)
    except psycopg.Error as e:  # only the exception's type: a database message can quote values
        return _unchecked(spec, digest, f"the database could not be used ({type(e).__name__})")
    finally:
        if conn is not None and not conn.closed:
            with suppress(psycopg.Error):  # cleanup only: the outcome is decided above
                conn.rollback()
    blocking = [i for i in issues if i.severity == "error" or i.message.startswith(EXPLAIN_UNAVAILABLE)]
    return DesignCheck(spec=spec, digest=digest, issues=issues, blocking=blocking)
