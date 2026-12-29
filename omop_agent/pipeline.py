"""The orchestrator: runs the ETL pipeline stage by stage, with review gates and the repair loop.

::

    stage source ─┐
                  ▼  (confirm who each row belongs to: people.yaml)
             profile ─ interpret ─ load vocabulary ─ design ─┐
                                                                  ▼  (review etl_spec.yaml)
                          evaluate vocabulary ─ map source codes ─┐
                                                                  ▼  (review mappings/*.csv)
                              build ─ quality ──fail──▶ repair ─▶ build ...
                                         └─pass──▶ report

Each stage reads the artifacts of the previous ones from the workspace, so any stage can be
re-run on its own (``omop-agent <stage>``) after a human edits an artifact.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable

import psycopg

from .cdm.ddl import create_cdm_tables, create_etl_tables
from .config import ProjectConfig
from .db import Schemas, connect, short_error
from .textclip import clip
from .fsutil import UnreadableFile, atomic_write_text
from .llm import LLMClient, make_llm
from .llm.base import model_error_type
from .models import (
    DQReport, ETLRunResult, ETLSpec, MappingDecision, SavedAnnotations, SourceAnnotations, SourceProfile, SourceTerm,
    TableLoadResult,
)
from .workspace import Workspace

# Called at review gates with (stage, message, artifact paths); returns True to continue. An
# approver may have a ``mode`` attribute, recorded with each gate: "interactive" (asked at the
# terminal), "recorded" (passes only with a recorded approval of the artifact as it is now),
# "skip" (--yes: gates are not checked) or "stage" (a single stage command: the design and mapping
# gates are not checked there, the privacy gate needs a recorded approval). Whatever the approver
# answers, the ``people`` gate passes only with a recorded confirmation (``Pipeline._people_gate``).
Approver = Callable[[str, str, list[str]], bool]


def _log_quietly(msg: str, *args: object) -> None:
    """An error on the module logger that never raises: it is used where a stop is being raised, and
    a logging filter or handler that fails must not replace it."""
    try:
        logging.getLogger(__name__).error(msg, *args)
    except Exception:  # noqa: BLE001, S110 - logging must never change what is raised
        pass



def auto_approve(stage: str, message: str, paths: list[str]) -> bool:
    return True


auto_approve.mode = "skip"  # type: ignore[attr-defined]


class StepNeeded(RuntimeError):
    """An earlier step must be run first: the message names its command."""


class NoProfile(StepNeeded, FileNotFoundError):
    """There is no profile yet."""


class PipelineStopped(Exception):
    """Raised when a reviewer declines to continue at a gate."""

    def __init__(self, message: str, stage: str | None = None):
        super().__init__(message)
        self.stage = stage


def _error_kind(e: BaseException) -> dict[str, Any]:
    """What a failed stage's record says of its error besides the text: whether a model error failed
    it, and the type (the model error's, if one did). The shareable report shows a model error by
    that type only, and a stage error recorded without ``model_error`` not at all. An error whose
    chain cannot all be read counts as a model error when none is found in what can (its text is then
    left out of that copy), and the log says so."""
    try:
        model, complete = model_error_type(e)
    except Exception as walk_error:  # noqa: BLE001 - fail closed; the stage's own error is what is raised
        _log_quietly("a failed stage's error chain could not be read (%s); it is recorded as a model error",
                     type(walk_error).__name__)
        return {"error_type": type(e).__name__, "model_error": True}
    if model is None and not complete:
        _log_quietly("a failed stage's error chain could not all be read; it is recorded as a model error")
        return {"error_type": type(e).__name__, "model_error": True}
    return {"error_type": model or type(e).__name__, "model_error": model is not None}


class SpecInvalid(Exception):
    """Raised when the ETL spec on disk has validation errors (e.g. after a hand edit)."""


_NOT_REMEASURED = "Vocabulary coverage could not be re-measured"


@dataclass
class Pipeline:
    cfg: ProjectConfig
    approver: Approver = auto_approve
    log: Callable[[str], None] = print
    ws: Workspace = field(init=False)
    schemas: Schemas = field(init=False)
    llm: LLMClient = field(init=False)
    _conn: psycopg.Connection | None = field(default=None, init=False)
    _privacy_checked: bool = field(default=False, init=False)
    _memory_warned: set[str] = field(default_factory=set, init=False)
    # the digest of the spec the design gate checked, while it asks its approver: an approver that
    # records an approval records it of that spec only (cli.py, the terminal prompt)
    checked_design_digest: str | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.ws = Workspace(self.cfg.workdir)
        self.schemas = Schemas.from_config(self.cfg.target)
        self.llm = make_llm(self.cfg.llm, self.ws)

    # ---- plumbing ----------------------------------------------------------------------
    @property
    def conn(self) -> psycopg.Connection:
        if self._conn is None or self._conn.closed:
            self._conn = connect(self.cfg.target.url)
        return self._conn

    def close(self) -> None:
        if self._conn is not None and not self._conn.closed:
            self._conn.close()

    def _gate(self, stage: str, message: str, paths: list[str]) -> None:
        mode = getattr(self.approver, "mode", "custom")
        if mode == "stage":
            mode = "recorded" if stage in RECORDED_GATES else "stage"
        ok = self.approver(stage, message, paths)
        outcome = "stopped" if not ok else {"skip": "skipped", "stage": "not_checked"}.get(mode, "approved")
        self.ws.audit("review_gate", stage=stage, outcome=outcome, mode=mode, artifacts=paths)
        if outcome == "skipped" and stage == "privacy":
            self.log("  ! privacy review skipped (--yes): data goes to the model without a recorded review")
        if not ok:
            self.ws.mark(stage, "awaiting_review")
            if mode == "recorded":
                from .approvals import GATE_PHRASES, gate_state

                again = "; ".join(gate_state(self.ws, stage).reasons)
                if again:
                    self.log(f"  the earlier approval no longer holds: {again}")
                raise PipelineStopped(
                    f"Waiting for a reviewer to approve the {GATE_PHRASES.get(stage, stage)} (in the web app, or "
                    f"`omop-agent approve {stage} --by NAME` after checking {', '.join(paths)}).",
                    stage,
                )
            raise PipelineStopped(f"Stopped for review at '{stage}'. Edit {', '.join(paths)} and re-run.", stage)

    def _people_gate(self) -> None:
        """Before the source is profiled and before any model call: a person has confirmed how each
        table leads to a person, for where the prompts go now. Unlike the other gates this one reads the
        recorded confirmation itself: no mode of running and no approver passes it without one."""
        from . import people_review
        from .approvals import gate_state

        review = people_review.refresh(self.cfg, self.ws)
        if review is None:
            raise StepNeeded("Stage the source first (`omop-agent profile`): how each table leads to a person must "
                             "be confirmed before the source is profiled or a model is called.")
        state = gate_state(self.ws, "people")
        path = self.ws.root / people_review.REVIEW_MD
        mode = getattr(self.approver, "mode", "custom")
        passes = state.current and not review["errors"]
        if not passes and not review["errors"] and getattr(self.approver, "confirms_people", False):
            # it records what the person at the terminal says; the record is then read as in any mode
            self.approver("people", "Check the column that identifies the person in each table.", [str(path)])
            state = gate_state(self.ws, "people")
            passes = state.current
        self.ws.audit("review_gate", stage="people", outcome="approved" if passes else "stopped", mode=mode,
                      artifacts=[str(path)])
        if passes:
            if self.ws.stage_status("people") != "done":
                self.ws.mark("people", "done")
            return
        self.ws.mark("people", "awaiting_review")
        warnings = people_review.serious_warnings(review)
        said = [f"Waiting for someone to confirm how each table leads to a person. Check {path}, then confirm it in the "
                f"web app or with `omop-agent approve people --by NAME{' --accept-warnings' if warnings else ''}`, and "
                "run again."]
        if state.reasons:
            said.append(f"The earlier confirmation no longer holds: {'; '.join(state.reasons)}.")
        said += [f"Error: {e}." for e in review["errors"]]
        said += [f"Warning: {w}" for w in warnings]
        said.append(f"If the source files are corrected, copy them again: {people_review.RESTAGE}.")
        raise PipelineStopped("\n".join(said), "people")

    def _profile_is_current(self) -> bool:
        """Whether profile.json was made by this version's counting rule and the links as they are now."""
        from .people import RULE, links_digest, load_links

        if not self.ws.profile_json.exists():
            return False
        profile, links = self._read_profile(), load_links(self.ws)
        return profile.rule == RULE and links is not None and profile.links == links_digest(links)

    def _read_profile(self) -> SourceProfile:
        """The profile as staged. A damaged file is named, with the command that writes it again."""
        try:
            return self.ws.load_json(self.ws.profile_json, SourceProfile)
        except FileNotFoundError as e:
            raise NoProfile("Profile the source first (`omop-agent profile`).") from e

    def _annotations_are_current(self) -> bool:
        """Whether the model wrote annotations.json from a profile made as the present one."""
        if not self.ws.annotations_json.exists():
            return False
        ann = self.ws.load_json(self.ws.annotations_json, SavedAnnotations)
        profile = self._read_profile()
        return (ann.rule, ann.links) == (profile.rule, profile.links)

    def _privacy_gate(self) -> None:
        """Before any step that sends source data to the model: the links to a person are confirmed,
        the profile was made by them, and the privacy review is approved."""
        from .privacy_review import (
            REVIEW_MD, declare_hint, destination, not_needed_reason, on_premises_warnings, refresh, sends_to_llm,
        )

        self._people_gate()  # also when the rest was checked in this run: people.yaml can be edited meanwhile
        if self.ws.profile_json.exists() and not self._profile_is_current():
            raise StepNeeded(
                "Profile the source again (`omop-agent profile`): the profile was made by an earlier version or "
                "with other links to a person, so its values may not be used."
            )
        if self._privacy_checked:
            return
        if self.cfg.llm.provider not in ("replay", "none") and not self.ws.profile_json.exists():
            # also when the review is not needed: the profile finds the columns that identify
            # people, which the repair agent's tools keep from any model (quality/repair.py)
            raise StepNeeded(
                "Profile the source first (`omop-agent profile`): it finds the columns that identify "
                "people, which are kept from the model wherever it runs."
            )
        for warning in on_premises_warnings(self.cfg):
            self.log(f"  ! {warning}")
        if not sends_to_llm(self.cfg):
            # what lifted the gate, kept with the run: an operator's declaration is not a review
            reason = not_needed_reason(self.cfg)
            self.ws.audit("privacy_review_not_needed", reason=reason, destination=destination(self.cfg))
            if self.ws.stage_status("privacy") == "awaiting_review":
                self.ws.mark("privacy", "done", note=reason)
            self._privacy_checked = True  # the config does not change within a run: decided once
            return
        hint = declare_hint(self.cfg)
        if hint:
            self.log(f"  {hint}")
        if not self.ws.profile_json.exists() or refresh(self.cfg, self.ws) is None:
            raise StepNeeded(
                "Profile the source first (`omop-agent profile`): the privacy review is built from the "
                "profile and must be approved before anything is sent to the model."
            )
        self._gate(
            "privacy",
            "Check what will be sent to the model: the withheld columns and the profile exactly as the model will see it.",
            [str(self.ws.root / REVIEW_MD)],
        )
        if self.ws.stage_status("privacy") != "done":
            self.ws.mark("privacy", "done")
        self._privacy_checked = True

    def _codes_gate(self, terms: list[SourceTerm], profile: SourceProfile | None) -> None:
        """Before source codes are sent for mapping: those the approved profile text did not show."""
        from . import codes_review
        from .privacy_review import sends_to_llm

        if codes_review.refresh(self.cfg, self.ws, terms, profile) is None:
            self.ws.audit("codes_review_not_needed")
            waiting = self.ws.stage_status("codes") == "awaiting_review"
            if waiting:
                self.ws.mark("codes", "done", note="no code to show: nothing new is sent")
            if waiting or not sends_to_llm(self.cfg):
                codes_review.discard(self.ws)
            return  # otherwise the review of the codes sent earlier stays, approved or not, for the report
        self._gate("codes", "Check the source codes that will be sent to the model for mapping.",
                   [str(self.ws.root / codes_review.REVIEW_MD)])
        self.ws.mark("codes", "done")

    # A run that stops at a review gate is continued by a plain run, so what the operator asked
    # for (start over, redraft, map again) is kept here until the step has been done.
    def _pending_raw(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.ws.pending_json.read_text()) if self.ws.pending_json.exists() else {}
        except ValueError:
            raw = {}
        return raw if isinstance(raw, dict) else {}

    def _pending(self) -> dict[str, bool]:
        return {k: bool(v) for k, v in self._pending_raw().items() if k in PENDING_STEPS and v}

    def _spec_digest(self) -> str:
        """sha256 of etl_spec.yaml as it is on disk, or "absent"."""
        p = self.ws.spec_yaml
        return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else "absent"

    def _save_pending(self, flags: dict[str, bool], spec: str | None = None) -> None:
        """Save the steps still asked for. With a pending redesign, also the digest of the spec it was
        asked over (``spec``, or the one already recorded), so a spec written or edited by hand
        afterwards is recognised (``run_all``)."""
        out: dict[str, Any] = {k: True for k, v in flags.items() if v}
        if out.get("redesign"):
            recorded = spec or self._pending_raw().get(REDESIGN_SPEC_KEY)
            if isinstance(recorded, str):
                out[REDESIGN_SPEC_KEY] = recorded
        if out:
            atomic_write_text(self.ws.pending_json, json.dumps(out, indent=2) + "\n")
        elif self.ws.pending_json.exists():
            self.ws.pending_json.unlink()

    def _done_pending(self, step: str) -> None:
        flags = self._pending()
        if flags.pop(step, False):
            self._save_pending(flags)

    def _run_stage(self, stage: str, fn: Callable[[], object]) -> object:
        self.log(f"▶ {stage}")
        self.ws.mark(stage, "running")
        try:
            result = fn()
        except Exception as e:
            # a database error's str() carries the statement excerpt (LINE/QUERY/CONTEXT), with the
            # literals of the SQL that failed; viewers see the stage state and the audit log
            error = short_error(e)  # a database error without its statement excerpt (the SQL's literals)
            if isinstance(e, PipelineStopped):  # a review the stage itself asks for (codes): it has not failed
                self.ws.mark(stage, "pending")
                raise
            self.ws.mark(stage, "failed", error=clip(error, 500), **_error_kind(e))
            self.ws.audit("stage_failed", stage=stage, error=clip(error, 2000))
            raise
        self.ws.mark(stage, "done")
        return result

    # ---- artifacts ---------------------------------------------------------------------
    def load_profile(self) -> SourceProfile:
        """The profile with the current privacy decisions applied (privacy.pii_columns /
        not_pii_columns, and columns the model labelled as identifiers or free text)."""
        from .privacy import apply_overrides

        profile = self._read_profile()
        return apply_overrides(profile, self.cfg.privacy, self.load_annotations())

    def link_columns(self) -> dict[str, set[str]]:
        """The columns a join may link on: the reviewed flags only (``privacy.link_columns`` of the
        profile as staged, without the model's labels). Its callers run on a profiled source."""
        from .privacy import link_columns

        return link_columns(self._read_profile(), self.cfg.privacy)

    def load_annotations(self) -> SourceAnnotations | None:
        p = self.ws.annotations_json
        return self.ws.load_json(p, SourceAnnotations) if p.exists() else None

    def load_spec(self) -> ETLSpec:
        return self.ws.load_yaml(self.ws.spec_yaml, ETLSpec)

    # ---- stages ------------------------------------------------------------------------
    def _staged_manifest(self) -> dict[str, Any] | None:
        """The manifest of the tables staged now, or None when they (or it) are not there."""
        from .db import list_tables
        from .profiling.loader import MANIFEST

        path = self.ws.root / MANIFEST
        if not path.exists():
            return None
        try:
            manifest = json.loads(path.read_text())
        except ValueError as e:
            from .people_review import RESTAGE

            raise UnreadableFile(f"{MANIFEST} cannot be read ({type(e).__name__}). Copy the source again: {RESTAGE}.") from e
        there = set(list_tables(self.conn, self.schemas.src))
        return manifest if manifest and set(manifest) <= there else None

    def stage_and_profile(self, restage: bool | None = None) -> SourceProfile:
        """Copy the source, have the links to a person confirmed, and profile the copy.

        A run that stopped for the confirmation goes on with the tables it staged (``restage`` None);
        ``restage=False`` profiles the staged tables again whatever staged them, when they are there."""
        from .people import FACTS_JSON, load_links, update_links
        from .people_review import review_path
        from .quality.counting import HISTORY_JSON
        from .profiling.loader import stage_source
        from .profiling.profiler import profile_staging
        from .profiling.render import render_profile_md

        def stage() -> dict[str, Any]:
            # until the statistics of the new tables are written, nothing confirmed for the old ones holds
            self._done_pending("staged")
            for path in (self.ws.root / FACTS_JSON, review_path(self.ws)):
                path.unlink(missing_ok=True)
            manifest = stage_source(self.cfg, self.conn, self.schemas, self.ws, strict=not self.cfg.source.skip_ragged_rows)
            self.log(f"  staged {len(manifest)} tables into schema '{self.schemas.src}'")
            update_links(self.conn, self.schemas.src, self.ws)
            (self.ws.root / HISTORY_JSON).unlink(missing_ok=True)  # the repair's counts of the tables replaced
            self._save_pending({**self._pending(), "staged": True})
            return manifest

        if restage is None:
            restage = not self._pending().get("staged")
        manifest = None if restage else self._staged_manifest()
        if manifest is None:
            manifest = self._run_stage("staging", stage)  # type: ignore[assignment]
        else:
            self.log(f"▶ staging: using the {len(manifest)} tables staged earlier")
            if load_links(self.ws) is None:  # staged by a version that asked for no links
                update_links(self.conn, self.schemas.src, self.ws)
        self._privacy_checked = False
        self._people_gate()

        def run() -> SourceProfile:
            profile = profile_staging(self.conn, self.schemas, self.cfg, manifest, links=load_links(self.ws))
            self.ws.save_json(self.ws.profile_json, profile)
            self.ws.profile_md.write_text(render_profile_md(profile))
            n_pii = sum(c.is_pii for t in profile.tables for c in t.columns)
            self.log(f"  profiled {len(profile.tables)} tables; {n_pii} identifier columns withheld from the LLM")
            return profile

        profile = self._run_stage("profile", run)
        self._privacy_checked = False  # a new profile needs its own review
        self._done_pending("profile")
        self._done_pending("staged")
        return profile  # type: ignore[return-value]

    def annotate(self) -> SourceAnnotations:
        from .profiling.annotate import annotate

        self._privacy_gate()

        def run() -> SourceAnnotations:
            profile = self.load_profile()
            ann = annotate(profile, self.cfg, self.llm)
            self.ws.save_json(self.ws.annotations_json, SavedAnnotations(
                **ann.model_dump(), rule=profile.rule, links=profile.links))
            for note in ann.notes:
                self.log(f"  note: {note}")
            return ann

        ann = self._run_stage("annotate", run)
        self._done_pending("annotate")
        return ann  # type: ignore[return-value]

    def load_vocabulary(self, force: bool = False) -> None:
        from .vocab.loader import ensure_indexes, load_athena, vocab_loaded

        def run() -> None:
            create_cdm_tables(self.conn, self.schemas, include_vocab=True)
            create_etl_tables(self.conn, self.schemas, self.cfg.target.etl_role)
            self.conn.commit()
            if self.cfg.vocabulary.athena_dir:
                counts = load_athena(self.conn, self.schemas, self.cfg.vocabulary.athena_dir, self.ws, force=force)
                self.log(f"  vocabulary: {counts.get('concept', 'already loaded')} concepts")
            elif not vocab_loaded(self.conn, self.schemas):
                raise StepNeeded(
                    "No vocabulary loaded. Download vocabularies from https://athena.ohdsi.org and set "
                    "vocabulary.athena_dir, or load them into the vocab schema yourself."
                )
            else:  # loaded by someone else: add the indexes the mapping and the build rely on
                skipped = ensure_indexes(self.conn, self.schemas)
                if skipped:
                    self.log(f"  vocabulary indexes not created (the vocabulary tables belong to another role, are "
                             f"views or are read-only): {', '.join(skipped)}"
                             + ("; the build finds the concepts to route by domain with a join of the concept table"
                                if "idx_concept_concept_id" in skipped else ""))
                    self.ws.audit("vocab_indexes_not_created", indexes=skipped)

        self._run_stage("vocab_load", run)

    def design(self, redraft: bool = True) -> ETLSpec:
        """Draft the ETL spec, or (``redraft=False``) keep the existing, possibly hand-edited one.

        Redrafting over an existing spec first backs it up as ``etl_spec.<n>.yaml``. The draft is
        recorded as asked for (``pending_run.json``) until it is saved, so a later ``run`` continues
        one that failed rather than building the old spec. A draft that failed part-way kept the
        model's answers (``work/llm_answers/design``) and the next draft resumes from them;
        ``run_all`` discards them when a new draft is asked for.
        """
        from .design.designer import design_etl
        from .llm.resume import AnswerJournal

        reused = not redraft and self.ws.spec_yaml.exists()
        if reused:
            self.log(f"▶ design: using the existing {self.ws.spec_yaml.name} (pass --redesign to redraft)")
        else:
            # recorded over the spec as it is now, on every request: a later plain run continues
            # this draft unless etl_spec.yaml changes after it (run_all)
            self._save_pending({**self._pending(), "redesign": True}, spec=self._spec_digest())
            self._privacy_gate()
            annotations = self.load_annotations()
            if annotations is not None and not self._annotations_are_current():
                self.log("  the notes in annotations.json were written from an earlier profile and are not sent: "
                         "`omop-agent annotate` writes them again")
                annotations = None

            def run() -> ETLSpec:
                if self.ws.spec_yaml.exists():
                    n = 1
                    while (backup := self.ws.root / f"etl_spec.{n}.yaml").exists():
                        n += 1
                    backup.write_bytes(self.ws.spec_yaml.read_bytes())
                    self.log(f"  previous spec saved as {backup.name}")
                    self.ws.audit("spec_backup", path=backup.name)
                try:
                    spec = design_etl(
                        self.load_profile(), annotations, self.cfg, self.llm, self.conn, self.schemas,
                        self.ws, link_columns=self.link_columns(),
                    )
                except Exception:
                    kept = len(AnswerJournal(self.ws, "design"))
                    if kept:
                        self.log(
                            f"  {kept} model answer(s) of this draft are kept in llm_answers/design: `omop-agent run` "
                            "or `omop-agent design` resumes from them; `omop-agent run --redesign` starts the "
                            "draft over"
                        )
                    raise
                self.log(f"  designed {len(spec.table_mappings)} table mappings -> {self.ws.spec_yaml.name}")
                return spec

            self._run_stage("design", run)
            self._done_pending("redesign")
        spec = self._reviewed_design(reused)
        self.ws.mark("design", "done")
        return spec

    def _reviewed_design(self, reused: bool) -> ETLSpec:
        """The design gate: check the spec, ask the approver, and check again if the spec changed
        while the approver was asked (a hand edit during the terminal prompt), until what was
        checked is what was approved. Raises SpecInvalid when the spec has errors or keeps changing."""
        from .design.gate import current_digest

        for _ in range(DESIGN_REVIEW_ROUNDS):
            check = self._design_check()
            if reused:
                self.ws.audit("design_reused", tables=[m.target_table for m in check.spec.table_mappings])  # type: ignore[union-attr]
                reused = False
            self.checked_design_digest = check.digest
            try:
                self._gate(
                    "design",
                    "Review the ETL design (etl_spec.md). Edit etl_spec.yaml to change it.",
                    [str(self.ws.spec_md), str(self.ws.spec_yaml)],
                )
            finally:
                self.checked_design_digest = None
            if current_digest(self.ws) == check.digest:
                return check.spec  # type: ignore[return-value]
            self.log(f"  {self.ws.spec_yaml.name} changed during the review: checking it again")
            self.ws.audit("design_changed_during_review")
        self.ws.mark("design", "failed", error=f"{self.ws.spec_yaml.name} changed during review; run again",
                     error_type="SpecInvalid", model_error=False)
        raise SpecInvalid(f"{self.ws.spec_yaml.name} changed during review; run again once it is no longer being edited.")

    def _design_check(self):
        """Check etl_spec.yaml as it is now (design.gate.check_design): a spec with validator
        errors, or one that could not be checked, passes no approver. Raises SpecInvalid (the
        design stage is left 'failed'); returns the DesignCheck otherwise."""
        from .design.gate import check_design
        from .design.render import render_spec_md

        check = check_design(self.cfg, self.ws, self.schemas, lambda: self.conn)
        atomic_write_text(self.ws.root / "design_issues.json",  # what the web app's design page lists
                          json.dumps([i.model_dump(mode="json") for i in check.issues], indent=2, ensure_ascii=False) + "\n")
        if check.spec is not None:
            self.ws.spec_md.write_text(render_spec_md(check.spec))
        for i in check.issues:
            if i.severity != "error" and i not in check.blocking:
                self.log(f"  spec warning: {i.message}")
        if check.ok:
            return check
        message = check.message(
            f"edit {self.ws.spec_yaml.name} in the project's work directory to fix what is listed below and run "
            "again, or run again with --redesign to redraft it (in the web app: \"Redraft the ETL design\")."
        )
        # the stage state is shown on the project page and in the report (the shareable one too):
        # the count and what to do, not the validator's text, which the design page lists
        self.ws.mark("design", "failed", error=f"{len(check.blocking)} problem(s) in {self.ws.spec_yaml.name} "
                                                 "(see the design page or design_issues.json); fix it or redraft it",
                     error_type="SpecInvalid", model_error=False)
        self.ws.audit("design_blocked", errors=[str(i) for i in check.blocking])
        raise SpecInvalid(message)

    def map_vocabulary(self, remap: bool = False, spec: ETLSpec | None = None) -> list[MappingDecision]:
        """Evaluate the vocabulary and map source codes. ``spec`` is the spec the design gate
        checked in this run (``run_all``); without it, the spec on disk is checked first.

        Decisions from an earlier run, including a reviewer's CSV edits, are kept for terms that
        are still present; only new terms are mapped. ``remap=True`` maps everything again.
        """
        from .vocab.evaluate import evaluate_vocabulary, render_vocab_evaluation_md
        from .vocab.mapper import (
            collect_terms,
            map_terms,
            mapping_summary,
            pii_concept_fields,
            source_vocabulary_domains,
            write_source_to_concept_map,
        )
        from .people import load_links
        from .privacy_review import sends_to_llm
        from .vocab.review import export_review, import_review

        self._privacy_gate()
        # the mapping reads source codes through the spec's SQL: a spec with errors (`omop-agent map`
        # skips the design gate) stops here, and what is mapped is the spec that was checked
        if spec is None:
            spec = self._design_check().spec

        def run() -> list[MappingDecision]:
            # the mapping's WHERE is read with the ETL helper functions (try_*): install this
            # version's, as the vocabulary load does (a project mapped again after an upgrade)
            create_etl_tables(self.conn, self.schemas, self.cfg.target.etl_role)
            self.conn.commit()
            links = load_links(self.ws)
            ev = evaluate_vocabulary(self.conn, self.schemas, spec, self.cfg, links)
            self.ws.save_json(self.ws.vocab_eval_json, ev)
            (self.ws.root / "vocab_evaluation.md").write_text(render_vocab_evaluation_md(ev))
            for issue in ev.issues:
                self.log(f"  vocabulary: {issue}")
            profile = self.load_profile() if self.ws.profile_json.exists() else None
            for f in pii_concept_fields(spec, profile, self.cfg.privacy, self.conn, self.schemas, self.cfg):
                self.log(f"  skipped {f}: direct identifiers are never mapped or loaded")
            terms = collect_terms(self.conn, self.schemas, spec, profile, self.cfg.privacy, self.ws, cfg=self.cfg,
                                  links=links)
            prior: dict[tuple[str, str], MappingDecision] = {}
            if not remap and self.ws.decisions_json.exists():
                # the domains the spec accepts now, before the reviewer's edits are checked against them
                domains = source_vocabulary_domains(spec, profile, self.cfg.privacy, self.conn, self.schemas, self.cfg)
                prior = {(d.source_vocabulary_id, d.source_code): d
                         for d in import_review(self.ws, self.conn, self.schemas, domains=domains)}
            by_key = {(t.source_vocabulary_id, t.source_code): t for t in terms}
            kept = [d.model_copy(update={"frequency": by_key[k].frequency, "people": by_key[k].people,
                                         "looks_like": by_key[k].looks_like, "target_domain": by_key[k].target_domain,
                                         "accepted_domains": list(by_key[k].accepted_domains)})
                    for k, d in prior.items() if k in by_key]
            new_terms = [t for t in terms if (t.source_vocabulary_id, t.source_code) not in prior]
            if kept:
                self.log(f"  kept {len(kept)} earlier/reviewed decisions; mapping {len(new_terms)} new terms")
            self._codes_gate(new_terms, profile)
            memory = self.mapping_memory()
            decisions = kept + (map_terms(self.conn, self.schemas, new_terms, self.llm, self.cfg, self.ws, memory=memory,
                                          memory_text=not sends_to_llm(self.cfg)) if new_terms else [])
            self._memory_warning(memory)
            decisions.sort(key=lambda d: (d.source_vocabulary_id, -d.frequency, d.source_code))
            export_review(self.ws, decisions)
            n = write_source_to_concept_map(
                self.conn, self.schemas, decisions, include_unchecked=self.cfg.mapping.use_unchecked_in_etl
            )
            self.conn.commit()
            self.remember_mappings(decisions)
            for row in mapping_summary(decisions):
                self.log(
                    f"  {row['source_vocabulary_id']}: {row['terms']} terms, {row['approved']} approved, "
                    f"{row['unchecked']} unchecked, {row['unmapped']} unmapped"
                )
            self.log(f"  wrote {n} rows to {self.schemas.etl}.source_to_concept_map")
            return decisions

        decisions = self._run_stage("vocab_map", run)
        self._done_pending("remap")
        self._gate(
            "vocab_map",
            "Review the code mappings in mappings/*.csv (set status/target_concept_id), then continue.",
            [str(self.ws.mappings_dir)],
        )
        return decisions  # type: ignore[return-value]

    def apply_reviewed_mappings(self) -> int:
        """Re-import edited mapping CSVs into source_to_concept_map. The edits are checked against
        the domains the current spec accepts for each source vocabulary."""
        from .vocab.mapper import source_vocabulary_domains, write_source_to_concept_map
        from .vocab.review import import_review

        domains = None
        if self.ws.spec_yaml.exists():
            profile = self.load_profile() if self.ws.profile_json.exists() else None
            domains = source_vocabulary_domains(self.load_spec(), profile, self.cfg.privacy, self.conn, self.schemas, self.cfg)
        decisions = import_review(self.ws, self.conn, self.schemas, domains=domains)
        n = write_source_to_concept_map(
            self.conn, self.schemas, decisions, include_unchecked=self.cfg.mapping.use_unchecked_in_etl
        )
        self.conn.commit()
        self.ws.audit("mappings_reimported", rows=n)
        self.remember_mappings(decisions)
        return n

    def mapping_memory(self):
        """The shared mapping memory (``mapping.memory_path``), or None."""
        from .vocab.memory import MappingMemory

        path = self.cfg.mapping.memory_path
        return MappingMemory(path) if path is not None else None

    def _privacy_holds(self) -> bool:
        """Whether this project's privacy review is not needed, or approved for what it sends now."""
        from .approvals import gate_state
        from .privacy_review import refresh, sends_to_llm

        if not sends_to_llm(self.cfg):
            return True
        return refresh(self.cfg, self.ws) is not None and gate_state(self.ws, "privacy").current

    def remember_mappings(self, decisions: list[MappingDecision]) -> int | None:
        """Replace this project's entries in the mapping memory with its human-approved decisions.
        A memory that cannot be written is logged, never fatal."""
        from .vocab import memory as memory_module
        from .vocab.memory import LocationUnreadable, MemoryWriteError, privacy_fingerprint, project_key

        memory = self.mapping_memory()
        if memory is None:
            return None
        project = project_key(self.cfg)  # the key the config load's withhold reads
        # this project's descriptions may reach other projects' prompts only if its own values may
        # reach a model, under a privacy review that is approved and unchanged since (or not needed)
        values = self.cfg.privacy.send_values_to_llm and self.cfg.llm.provider != "none"
        if values:
            try:
                values = self._privacy_holds()
            except Exception as e:  # noqa: BLE001 - recorded as not allowed: a review not checked does not hold
                values = False
                self.log(f"  ! privacy review not checked ({e}): this project's descriptions are kept from other "
                         "projects' prompts")
                self.ws.audit("privacy_review_unchecked", error=str(e))
        # the project's entries here are withheld from other projects' prompts before anything that can
        # stop the record: whatever stops it, none of them stays offered (the record replaces them)
        first = False  # whether the entries the file holds were withheld here
        existed = False
        try:
            existed = memory.path.exists()
            if existed:
                memory.withhold(project)
                first = True
        except (sqlite3.Error, OSError, ValueError) as e:  # OSError: also an existence that cannot be told
            error = (f"this project's entries could not be withheld first ({type(e).__name__}: {e}); they are "
                     "still offered to other projects' prompts as recorded before; nothing was written, and the "
                     "next record retries")
            self.log(f"  ! mapping memory {memory.path} not updated: {error}")
            self.ws.audit("mapping_memory_failed", path=str(memory.path), error=error, withheld=False)
            return None
        held = "; its entries here are withheld from other projects' prompts until a record succeeds"
        still = "; its entries here are still offered to other projects' prompts as recorded before"
        elsewhere = ("; those it wrote to another mapping memory file may still be offered to other projects' "
                     "prompts")

        def withheld_now() -> bool:  # none offered here (withheld above, or none in the file, as read now)
            return first or not memory.offered(project)

        def state(here: bool = False) -> tuple[bool, str]:  # the audit's flag, and what the log says of it
            here = here or withheld_now()  # and none offered by another file it recorded to
            return here and earlier.confirmed, (held if here else still) + ("" if earlier.confirmed else elsewhere)

        # every other memory file this project recorded to, found again by the identity each record
        # names, is withheld before any entry is written here. One that cannot be does not stop the
        # record: the audit log keeps it, and the next record tries again
        earlier = memory_module.withhold_recorded(self.cfg)
        for path, kind in earlier.failures:
            self.log(f"  ! mapping memory {path}: the entries this project wrote there could not be withheld "
                     f"({kind}); they may still be offered to other projects' prompts, and the next record retries")
            self.ws.audit("mapping_memory_withhold_failed", path=path, error=kind)
        # so are those at the location the workspace names, if that is no longer this one: the
        # workspace then names only the new location. When this fails nothing is written, and the
        # audit says the entries may still be offered (withheld: False)
        try:
            moved, why = memory_module.withhold_previous(self.cfg)
        except LocationUnreadable as e:  # names the file and what to do about it
            error = f"{e}; nothing was written{state()[1]}"
            self.log(f"  ! mapping memory {memory.path} not updated: {error}")
            self.ws.audit("mapping_memory_failed", path=str(memory.path), error=error, withheld=False)
            return None
        except (sqlite3.Error, OSError, ValueError) as e:
            error = (f"the entries this project wrote at its earlier mapping memory location could not be "
                     f"withheld first ({type(e).__name__}: {e}); they are still offered to other projects' "
                     f"prompts as recorded before; nothing was written, and the next record retries"
                     f"{state()[1]}")
            self.log(f"  ! mapping memory {memory.path} not updated: {error}")
            self.ws.audit("mapping_memory_failed", path=str(memory.path), error=error, withheld=False)
            return None
        moved += earlier.withheld
        if moved:
            self.log(f"  {moved} entries this project wrote at its earlier mapping memory location are withheld ({why})")
            self.ws.audit("mapping_memory_withheld", entries=moved, why=why)
        # the location is saved before any entry is written: an entry is never where the workspace
        # does not say, so a later move or privacy change always finds it (if the record then fails,
        # the workspace names the current memory, which is still right)
        try:
            memory_module.save_location(self.ws.root, memory.path, project)
        except OSError as e:
            withheld, said = state()  # a file that was not there above may have been written since
            error = (f"where this project writes to the mapping memory (the location) was not saved in "
                     f"{self.ws.root / memory_module.LOCATION_FILE} ({type(e).__name__}: {e}); nothing was "
                     f"written, and the next record retries{said}")
            self.log(f"  ! mapping memory {memory.path} not updated: {error}")
            self.ws.audit("mapping_memory_failed", path=str(memory.path), error=error, withheld=withheld)
            return None
        fingerprint = privacy_fingerprint(self.cfg)
        try:
            n = memory.record(project, self.cfg.name, decisions, self.cfg.privacy.min_cell_count, values_to_llm=values,
                              fingerprint=fingerprint)
        except MemoryWriteError as e:  # a shared file another process holds, a read-only disk, ...
            withheld, said = state(e.withheld)  # or withheld by the record's own first transaction
            error = f"{e.cause}; nothing was written{said}"
            self.log(f"  ! mapping memory {memory.path} not updated: {error}")
            self.ws.audit("mapping_memory_failed", path=str(memory.path), error=error, withheld=withheld)
            self._memory_warning(memory)
            return None
        identity = memory_module.file_identity(memory.path)  # how the next records find this file again
        if identity is None:
            self.log(f"  ! mapping memory {memory.path}: the file just written could not be read back; if its "
                     "path later leads elsewhere, a failed record says its entries may still be offered")
        self.ws.audit("mapping_memory_recorded", path=str(memory.path), mappings=n, project=project, **(identity or {}))
        if not existed and memory_module.same_path_in(memory.path, earlier.gone):
            # a renamed folder, a share not mounted: the file it wrote at this path is elsewhere
            self.log(f"  ! the mapping memory file this project last wrote to, {memory.path}, was not there: a new "
                     "one was created, and the entries in the earlier file, if it still exists elsewhere, may "
                     "still be offered to other projects' prompts")
            self.ws.audit("mapping_memory_missing", path=str(memory.path))
        self._memory_warning(memory)
        return n

    def _memory_warning(self, memory) -> None:
        """Log and audit, once per run, that the memory file is open to other accounts, or that it
        has no mappings table (read as empty)."""
        if memory is None:
            return
        for event, text in (("mapping_memory_open", memory.warning), ("mapping_memory_empty", memory.notice)):
            if text and text not in self._memory_warned:
                self._memory_warned.add(text)
                self.log(f"  ! {text}")
                self.ws.audit(event, path=str(memory.path), warning=text)

    def validated_spec(self) -> ETLSpec:
        """Load etl_spec.yaml and validate it again: it may have been edited by hand since it was
        designed. Errors (unsafe SQL, identifiers loaded into the CDM, events not linked through
        the id maps, unknown fields, ...) stop the build; warnings are logged. A source never
        profiled is refused, as by the design gate: without the profile the columns that identify
        people cannot be told apart."""
        from .design.validate import format_issues, validate_spec

        spec = self.load_spec()
        if not self.ws.profile_json.exists():
            message = (f"the source has not been profiled ({self.ws.profile_json.name} is missing), so the columns "
                       "that identify people cannot be checked; run `omop-agent profile` first")
            self.ws.audit("spec_invalid", errors=[message])
            raise SpecInvalid(message)
        profile = self.load_profile()
        issues = validate_spec(spec, profile, self.conn, self.schemas, privacy=self.cfg.privacy, cfg=self.cfg,
                               link_columns=self.link_columns())
        self.conn.rollback()
        errors = [i for i in issues if i.severity == "error"]
        for i in issues:
            if i.severity != "error":
                self.log(f"  spec warning: {i.message}")
        if errors:
            self.ws.audit("spec_invalid", errors=[str(i) for i in errors])
            raise SpecInvalid(f"{self.ws.spec_yaml.name} has {len(errors)} error(s):\n{format_issues(errors)}")
        return spec

    def build(self, spec: ETLSpec | None = None) -> ETLRunResult:
        from .etl.runner import UPGRADE_NOTICE, run_etl, upgrade_notice

        def run() -> ETLRunResult:
            # a spec the validator refuses builds nothing: the notice waits for a build that runs
            valid = spec or self.validated_spec()
            behaviours = upgrade_notice(self.ws)
            if behaviours:  # the first build since the update: say once what builds now do
                self.log("  note: the first build of this project with the new version, which changes the CDM it "
                         f"builds: {'; '.join(behaviours)} (docs/upgrading.md)")
                self.ws.audit("upgrade_notice", notice=UPGRADE_NOTICE, behaviours=behaviours)
            result = run_etl(self.conn, self.schemas, valid, self.cfg, self.ws)
            derived, moved = result.rows_derived(), result.rows_moved()
            n_errors, n_blocking = len(result.errors()), len(result.blocking_errors())
            self.log(f"  {len(result.steps)} steps, {result.rows_loaded()} rows loaded"
                     + (f", {derived} derived by the build (observation periods, eras)" if derived else "")
                     + (f", {moved} records moved to the table of their concept's domain" if moved else "")
                     + f", {n_errors} errors"
                     + (f" ({n_errors - n_blocking} in steps that do not block the build)" if n_errors > n_blocking
                        else ""))
            for s in result.errors():
                self.log(f"  ✗ {s.step}{'' if s.blocking else ' (not blocking)'}: {s.error}")
            return result

        return self._run_stage("build", run)  # type: ignore[return-value]

    def check(
        self, spec: ETLSpec | None = None, etl_result: ETLRunResult | None = None, include_r: bool = True
    ) -> DQReport:
        """Run the data-quality checks: the built-in engine, plus the official R Achilles and
        DataQualityDashboard when ``quality.use_r_dqd`` is set and ``include_r`` (the repair loop
        checks with the built-in engine only and runs R once, on the final CDM)."""
        from .quality.checks import gate, run_builtin_checks
        from .quality.dqd_r import (
            R_LOG, R_RUN_FAILED, RunNotStarted, dqd_output_dir, mark_r_unavailable, merge_results, r_available,
            r_failure_summary, r_missing_result, run_r_dqd,
        )

        def run() -> DQReport:
            spec_ = spec or self.load_spec()
            etl = etl_result or (
                self.ws.load_json(self.ws.etl_run_json, ETLRunResult) if self.ws.etl_run_json.exists() else None
            )
            from .etl.runner import OLDER_BUILD_NOTE, built_by_older_version

            if built_by_older_version(etl):
                self.log(f"  note: {OLDER_BUILD_NOTE}")
            report = run_builtin_checks(self.conn, self.schemas, self.cfg, spec_, etl)
            if self.cfg.quality.use_r_dqd and include_r:
                problem = None
                if not r_available(self.cfg):
                    problem = (
                        f"R, or one of the R packages DatabaseConnector, Achilles and DataQualityDashboard, "
                        f"is not installed or could not be loaded (quality.rscript: {self.cfg.quality.rscript})"
                    )
                    self.log(f"  ✗ {problem}; built-in checks only")
                    try:
                        mark_r_unavailable(self.ws)
                    except RunNotStarted as e:
                        self.log(f"  note: {e}")
                    r_report = None
                else:
                    outcome: dict[str, str] = {}
                    try:
                        r_report = run_r_dqd(self.cfg, self.ws, outcome=outcome)
                    except RunNotStarted as e:  # no run, and no earlier run's error read as this one's
                        r_report, problem = None, f"the R run did not start: {e}"
                        self.log(f"  ✗ R Achilles/DataQualityDashboard: {problem}; built-in checks only")
                    if r_report is None and problem is None:
                        from .quality.repair import known_identifiers

                        try:  # the profile only adds names the summary may keep
                            profile = self.load_profile() if self.ws.profile_json.exists() else None
                        except (OSError, ValueError):
                            profile = None
                            self.log(f"  note: {self.ws.profile_json.name} could not be read; "
                                     "the R summary keeps only CDM and ETL names")
                        known = known_identifiers(profile, self.schemas)
                        summary = r_failure_summary(
                            self.ws, known=known, stderr=outcome.get("stderr"), cause=outcome.get("cause"))
                        problem = R_RUN_FAILED + summary
                        # the summary is redacted wherever it is shown, this log (the web app's job log)
                        # included; the full error stays in dqd/rscript.log
                        where = {"written": f" (full error in {dqd_output_dir(self.ws) / R_LOG})",
                                 "unwritten": " (R's output could not be written; see the audit log)"}
                        self.log(f"  ✗ R Achilles/DataQualityDashboard failed; built-in checks only"
                                 f"{where.get(outcome.get('log', ''), '')}: {problem}")
                if problem is not None:
                    self.ws.audit("dqd_r_fallback_builtin", reason=clip(problem, 500))
                    if self.cfg.quality.require_r_dqd:
                        results = report.results + [r_missing_result(problem)]
                        passed, blocking = gate(results, self.cfg, etl)
                        report = report.model_copy(
                            update={"results": results, "passed": passed, "blocking_failures": blocking}
                        )
                if r_report is not None:
                    results = merge_results(report.results, r_report.results)
                    passed, blocking = gate(results, self.cfg, etl)
                    self.log(
                        f"  R DataQualityDashboard: {len(r_report.results)} checks, "
                        f"{len(r_report.failed())} failed; Achilles results in {self.schemas.results}"
                    )
                    report = report.model_copy(
                        update={
                            "engine": "builtin+dqd",
                            "results": results,
                            "passed": passed,
                            "blocking_failures": blocking,
                        }
                    )
            self.ws.save_json(self.ws.dq_json, report)
            failed = report.failed()
            self.log(
                f"  {len(report.results)} checks, {len(failed)} failed "
                f"({len(report.blocking_failures)} blocking) -> {'PASS' if report.passed else 'FAIL'}"
            )
            return report

        return self._run_stage("quality", run)  # type: ignore[return-value]

    def build_check_repair(self) -> DQReport:
        """Build, check, and let the repair agent fix the spec until the gate passes.

        A repair iteration that makes the result worse (an ETL error or more failing checks) is
        rolled back: the last best spec is restored, rebuilt and re-checked.
        """
        from .quality.repair import RepairStopped, repair_spec

        if self.ws.repairs_json.exists():  # repairs.json describes this build session only
            self.ws.repairs_json.replace(self.ws.root / "repairs.previous.json")
        if self.ws.spec_yaml.exists():  # the spec exactly as reviewed, before any automatic repair
            (self.ws.root / "etl_spec.before_repair.yaml").write_bytes(self.ws.spec_yaml.read_bytes())
        spec = self.validated_spec()
        profile = self.load_profile()
        link_cols = self.link_columns()
        max_iter = self.cfg.quality.max_repair_iterations
        iteration = 0
        best: tuple[tuple, ETLSpec, int] | None = None  # (score, spec, iteration)
        seen = _BuildHistory()
        while True:
            etl = self.build(spec)
            report = self.check(spec, etl, include_r=False) if etl.ok else None
            losses = seen.losses(etl, report) if iteration > 0 else []
            score = self._score(etl, report, losses, spec)
            if best is not None and score < best[0]:
                # what the build lost goes to this run's records only: the loop ends here, so the
                # model gets no further prompt or tool result after a build that lost records
                lost = seen.lost_rows(etl) if iteration > 0 else []
                why = f" ({'; '.join(losses[:3])})" if losses else ""
                if lost:
                    self.log(f"  repair iteration {iteration} lost records{why}; the repair is undone and the "
                             "repair loop ends")
                else:
                    self.log(f"  repair iteration {iteration} made the result worse{why}; restoring the previous spec")
                self.ws.audit("repair_reverted", iteration=iteration, reasons=losses[:20],
                              cause="records_lost" if lost else "worse")
                _mark_reverted(self.ws, after_iteration=best[2])
                spec = best[1]
                self.ws.save_yaml(self.ws.spec_yaml, spec, header=SPEC_HEADER)
                from .design.render import render_spec_md

                self.ws.spec_md.write_text(render_spec_md(spec))
                etl, report = self.build(spec), None
                break
            if best is None or score >= best[0]:
                best = (score, spec, iteration)
            seen.add(etl, report)
            if report is not None and report.passed and not self._repairable(report, etl, spec):
                break
            if iteration >= max_iter:
                self.log(f"  stopping after {max_iter} repair iterations")
                break
            # rounds on this build: a round whose edits the dry run dropped after the agent run leaves
            # the spec and the CDM as they were, so the next round runs on the same build and triggers,
            # and its prompt says only that the previous round was dropped
            dropped, result = False, None
            while True:
                iteration += 1
                self._privacy_gate()
                self.log(f"▶ repair (iteration {iteration})")
                try:
                    result = repair_spec(
                        spec, iteration=iteration, dq=report, etl_result=etl, llm=self.llm, conn=self.conn,
                        schemas=self.schemas, cfg=self.cfg, ws=self.ws, profile=profile,
                        link_columns=link_cols, log=self.log, previous_dropped=dropped,
                    )
                except RepairStopped:  # a check that took too long too (CheckTimedOut): the run goes on
                    # as after undo-and-stop: no further prompt or tool result, and the build of the spec
                    # before this iteration stands (``spec`` and the CDM are unchanged)
                    line = (f"  repair iteration {iteration}: a check of the repair took too long, or the dry run "
                            "after the agent run could not count an edit, or could not compile or plan a changed "
                            "table, or the agent run failed after the repair stopped; the edits of this iteration "
                            "are not applied and the repair loop ends")
                    try:
                        self.log(line)
                    except Exception as log_error:  # noqa: BLE001 - the stop is what happens; the line goes elsewhere
                        _log_quietly("%s; the run's log failed (%s)", line.strip(), type(log_error).__name__)
                    result = None
                    break
                except Exception as e:  # noqa: BLE001 - recorded, then raised as it is
                    # a refused credential, a database that could not run a check (ToolStopped), or any
                    # other error: the repair runs outside a stage of its own, so it is the quality
                    # stage's loop that stops, and the stage is marked failed as _run_stage does
                    error = short_error(e)
                    kind = _error_kind(e)
                    for record in (lambda: self.ws.mark("quality", "failed", error=clip(error, 500), **kind),
                                   lambda: self.ws.audit("stage_failed", stage="quality", error=clip(error, 2000),
                                                         during="repair")):
                        try:
                            record()
                        except Exception as record_error:  # noqa: BLE001 - the stop is what is raised; this is logged
                            _log_quietly("the quality stage's failure could not be recorded (%s)",
                                         type(record_error).__name__)
                    raise
                if not result.dropped:
                    break
                dropped = True
                self.log(f"  repair iteration {iteration}: the dry run refused an edit; none of this iteration's "
                         "edits were applied")
                if iteration >= max_iter:
                    self.log(f"  stopping after {max_iter} repair iterations")
                    break
            if result is None or result.dropped:
                break  # stopped, or the last iteration was dropped: the build of ``spec`` stands
            spec, actions = result.spec, result.actions
            for a in actions:
                self.log(f"  ✎ {a.target_table}.{a.target_field or '*'}: {a.change}")
            if not actions:
                self.log("  repair agent made no changes")
                break
        # The final CDM: the official R checks (if enabled) run once, here, not in every iteration.
        if report is None or (self.cfg.quality.use_r_dqd and etl.ok):
            report = self.check(spec, etl)
        self._refresh_vocab_evaluation(spec)
        return report

    def _refresh_vocab_evaluation(self, spec: ETLSpec) -> None:
        """Re-measure vocabulary coverage for the spec that built the CDM: repairs and hand edits
        change the vocab_code expressions after the mapping stage measured them."""
        from .people import load_links
        from .vocab.evaluate import VocabEvaluation, evaluate_vocabulary, render_vocab_evaluation_md

        from .pii_reads import SQLScopeError, mapping_scope

        if not self.ws.vocab_eval_json.exists():
            return
        # the build refused what reads outside the project, and the spec may still hold it: the
        # measure executes the mappings' SQL, so it runs only what the build would
        kept, left_out = [], []
        try:
            for tm in spec.table_mappings:
                try:
                    mapping_scope(self.conn, self.schemas, tm, self.cfg)
                    kept.append(tm)
                except SQLScopeError as e:
                    self.log(f"  {tm.target_table}: left out of the vocabulary re-measure: {e}")
                    left_out.append({"target_table": tm.target_table, "why": "refused" if e.refused else "unreadable"})
            ev = evaluate_vocabulary(self.conn, self.schemas, spec.model_copy(update={"table_mappings": kept}), self.cfg,
                                     load_links(self.ws))
        except psycopg.Error as e:  # the database, not the spec: the earlier measure stays, marked as such
            if not self.conn.closed:
                self.conn.rollback()
            what = type(e).__name__  # only the type: a database message can quote values
            self.log(f"  could not re-measure vocabulary coverage: {what}")
            self.ws.audit("vocab_remeasure_failed", error=what)
            try:
                ev = self.ws.load_json(self.ws.vocab_eval_json, VocabEvaluation)
            except (OSError, ValueError):  # the earlier measure is unreadable too: the audit says why
                return
            # the measure kept is the last one saved: the mapping stage's, or an earlier build's re-measure
            ev.issues = [i for i in ev.issues if not i.startswith(_NOT_REMEASURED)]
            ev.issues.append(f"{_NOT_REMEASURED} after the build (the database failed: {what}); the coverage shown is "
                             "the last measure saved (by the mapping stage, or after an earlier build), and may not "
                             "be that of the spec that built this CDM.")
        else:
            if left_out:
                # table and kind only: the reason can quote the spec's SQL, and stays in the run's log
                why = {"refused": "refused by the scope check", "unreadable": "its SQL could not be read"}
                ev.issues.append(
                    f"{len(left_out)} mapping(s) were left out of this re-measure, as the build left them out: "
                    + ", ".join(f"{x['target_table']} ({why[x['why']]})" for x in left_out)
                    + ". Their vocabulary coverage is not measured.")
                self.ws.audit("vocab_remeasure_left_out", mappings=len(left_out), left_out=left_out)
        self.ws.save_json(self.ws.vocab_eval_json, ev)
        (self.ws.root / "vocab_evaluation.md").write_text(render_vocab_evaluation_md(ev))

    def _score(
        self, etl: ETLRunResult, report: DQReport | None, losses: list[str] | None = None, spec: ETLSpec | None = None
    ) -> tuple:
        """Higher is better: no records or data lost compared with earlier builds, then gate passed,
        fewer blocking ETL errors, fewer blocking and repairable failures. Losing data ranks below
        any failing check, so a repair that drops records or blanks fields to pass is rolled back."""
        from .quality.checks import derived_tables, repairable

        no_loss = not losses
        if report is None:
            return (no_loss, False, -len(etl.blocking_errors()), -10**9, -10**9)
        sev = set(self.cfg.quality.repair_severities)
        derived = derived_tables(etl, spec)
        n_repairable = sum(repairable(r, sev, derived=derived) for r in report.results)
        return (no_loss, report.passed, -len(etl.blocking_errors()), -len(report.blocking_failures), -n_repairable)

    def _repairable(self, report: DQReport, etl: ETLRunResult | None = None, spec: ETLSpec | None = None) -> bool:
        """True when ``report`` has a failure the repair agent should be given (``checks.repairable``;
        not the checks of the era tables the build of ``etl`` derived, or that ``spec`` loads itself
        while the build derives eras)."""
        from .quality.checks import derived_tables, repairable

        sev = set(self.cfg.quality.repair_severities)
        derived = derived_tables(etl, spec)
        return any(repairable(r, sev, derived=derived) for r in report.results)

    def report(self, shareable: bool = True) -> None:
        """Write the inspection report, and (by default) the shareable copy beside it, so the two
        always describe the same build."""
        from .report.inspection import build_report

        def run() -> None:
            md, html = build_report(self.cfg, self.ws, self.conn, self.schemas)
            self.log(f"  inspection report: {md} and {html}")
            if shareable:
                md, html = build_report(self.cfg, self.ws, self.conn, self.schemas, shareable=True)
                self.log(f"  shareable version (rare source terms and database error values withheld): {md}")

        self._run_stage("report", run)

    # ---- everything --------------------------------------------------------------------
    def run_all(self, fresh: bool = False, redesign: bool = False, remap: bool = False) -> DQReport:
        """Run every stage. Existing artifacts are reused unless ``fresh`` is set: the staged
        source and profile, the annotations, the (possibly hand-edited) ETL spec unless
        ``redesign``, and earlier or reviewed mapping decisions unless ``remap``."""
        from .privacy_review import destination

        self.ws.audit(
            "pipeline_start", project=self.cfg.name, llm=self.cfg.llm.provider, model=self.cfg.llm.model,
            on_premises=self.cfg.llm.on_premises, destination=destination(self.cfg),
            fresh=fresh, redesign=redesign, remap=remap,
        )
        try:
            asked = {"staged": False, "profile": fresh, "annotate": fresh, "redesign": fresh or redesign, "remap": fresh or remap}
            earlier = self._pending()
            if earlier.get("redesign") and not asked["redesign"]:
                # The spec was written or edited since the redesign was asked for (e.g. by hand after
                # a draft failed for want of a model): use it rather than redraft over it.
                over = self._pending_raw().get(REDESIGN_SPEC_KEY)
                if isinstance(over, str) and over != self._spec_digest():
                    del earlier["redesign"]
                    self.log(
                        f"  {self.ws.spec_yaml.name} was written or changed since the redesign was asked for: "
                        "using it (pass --redesign to redraft)"
                    )
                    self.ws.audit("redesign_dropped", reason="spec changed since the redesign was asked for")
            if earlier:
                self.log(f"  continuing an earlier request: {', '.join(sorted(earlier))}")
            todo = {k: v or earlier.get(k, False) for k, v in asked.items()}
            # A new draft was asked for: answers kept from an unfinished earlier draft must not be
            # reused, even if this run stops (e.g. at the privacy review) before the design stage. The
            # request is saved first, so a run that cannot discard them is remembered and tries again.
            todo["discard_answers"] = asked["redesign"] or earlier.get("discard_answers", False)
            self._save_pending(todo, spec=self._spec_digest() if asked["redesign"] else None)
            if todo["discard_answers"]:
                from .llm.resume import AnswerJournal

                journal = AnswerJournal(self.ws, "design")
                if not journal.clear():
                    raise RuntimeError(
                        f"A new design was asked for, but the answers kept from an earlier draft in {journal.root} "
                        "cannot be removed. Remove that folder and run again with --redesign."
                    )
                self._done_pending("discard_answers")
            if asked["profile"]:
                self.stage_and_profile(restage=True)
            elif todo["profile"] or todo["staged"] or not self.ws.profile_json.exists():
                self.stage_and_profile()
            elif not self._profile_is_current():
                self.log("  the profile was made by an earlier version or with other links to a person: profiling again")
                self.stage_and_profile(restage=False)
            else:
                self.log("▶ profile: reusing the staged source and profile.json")
            self._privacy_gate()
            if todo["annotate"] or not self._annotations_are_current():
                self.annotate()
            self.load_vocabulary()
            spec = self.design(redraft=todo["redesign"] or not self.ws.spec_yaml.exists())
            self.map_vocabulary(remap=todo["remap"], spec=spec)  # the spec the design gate checked
            report = self.build_check_repair()
            self.report()
            self.ws.audit("pipeline_end", passed=report.passed)
            return report
        finally:
            self.close()


# Gates that a single stage command checks too: they decide what may reach a model.
RECORDED_GATES = ("people", "privacy", "codes")
# "staged": the source is staged and waits for its links to a person to be confirmed
PENDING_STEPS = ("staged", "profile", "annotate", "redesign", "remap", "discard_answers")
# How often the design gate checks a spec that changed while its approver was asked, before it stops.
DESIGN_REVIEW_ROUNDS = 3
# in pending_run.json beside a pending redesign: the digest of etl_spec.yaml (or "absent") when it was asked for
REDESIGN_SPEC_KEY = "redesign_over_spec"

SPEC_HEADER = "# ETL specification (restored by the repair loop). Edit and re-run `omop-agent build`."

# A table whose records with a visit key (or linked to their visit) fall below this share of an
# earlier build's has lost links. Rows are compared exactly: any decrease is a loss (lost_rows).
LOSS_TOLERANCE = 0.95


class _BuildHistory:
    """What earlier builds of one repair session loaded, to spot a repair that loses data."""

    def __init__(self) -> None:
        self.rows: dict[str, int] = {}
        self.links: dict[str, tuple[int, int]] = {}  # table -> (records with a visit key, linked to a visit)
        self.applicable: set[str] = set()
        self.route_only: set[str] = set()  # tables that received records moved by domain and nothing else

    @staticmethod
    def _rows(etl: ETLRunResult) -> dict[str, int]:
        """Rows loaded per CDM table (the id-map and pruning steps write no CDM table and are left out).
        When its periods were merged, observation_period counts the valid episodes the merge took
        (episodes, or event periods, less those dropped because they end before they start). Not the
        merged periods: a repair that fixes an episode's dates can join two periods into one, and must
        not count as a loss. Nor the fill's periods: a repair that inverts a person's only episode
        would get that person a period from their first to their last record instead, and the count
        must still see the episode lost (a person the fill covered who gets a valid episode adds one,
        and leaving the fill makes no loss). The route
        steps move records between tables after they were counted here, so moves change no total. The
        eras the build derives are left out: they follow the condition and drug records counted here."""
        from .cdm.spec import load_cdm_spec

        cdm = load_cdm_spec()
        out: dict[str, int] = {}
        merge = next((s for s in etl.steps if s.kind == "merge" and not s.error and "episodes" in s.stats), None)
        for s in etl.steps:
            if s.error or not s.target_table or not cdm.has_table(s.target_table) or _is_era_step(s):
                continue
            n = int(s.rows_inserted or 0)
            if merge is not None and s.target_table == "observation_period":
                if s is merge:
                    n = int(s.stats.get("episodes") or 0) - int(s.stats.get("dropped_inverted") or 0)
                else:
                    continue  # the episodes (or event periods) the merge took, counted above; the fill's
                    # periods are no measure of what was loaded (they make up for lost episodes)
            out[s.target_table] = out.get(s.target_table, 0) + n
        return out

    @staticmethod
    def _links(etl: ETLRunResult) -> dict[str, tuple[int, int]]:
        """Per CDM table, the records with a visit key and those linked to a visit of their person
        (``stats['visit_links']``): a repair that makes visit keys NULL or breaks them loses links."""
        out: dict[str, tuple[int, int]] = {}
        for s in etl.steps:
            links = s.stats.get("visit_links") if not s.error and s.target_table else None
            if links:
                with_key, linked = out.get(s.target_table, (0, 0))  # type: ignore[arg-type]
                out[s.target_table] = (with_key + int(links.get("with_key") or 0),  # type: ignore[index]
                                       linked + int(links.get("linked") or 0))
        return out

    @staticmethod
    def _route_only(etl: ETLRunResult) -> set[str]:
        """Tables that received records moved by domain but that no mapping or custom SQL loaded."""
        moved = {m.to_table for s in etl.steps if not s.error for m in s.moved}
        return moved - {s.target_table for s in etl.steps if s.kind in (None, "insert", "custom")}

    def add(self, etl: ETLRunResult, report: DQReport | None) -> None:
        self.route_only |= self._route_only(etl)
        for table, n in self._rows(etl).items():
            self.rows[table] = max(self.rows.get(table, 0), n)
        for table, (with_key, linked) in self._links(etl).items():
            before = self.links.get(table, (0, 0))
            self.links[table] = (max(before[0], with_key), max(before[1], linked))
        if report is not None:
            self.applicable |= {r.key for r in report.results if not r.not_applicable and r.check_level != "ETL"}

    def lost_rows(self, etl: ETLRunResult) -> list[str]:
        """The CDM tables that loaded fewer rows than before: any decrease is a loss. Each build the
        history holds was kept only because it lost nothing, so the counts never decrease from one
        kept build to the next, and the highest count is that of the build before the repair."""
        now = self._rows(etl)
        return [f"{table} loaded {now.get(table, 0)} rows, {before} before"
                for table, before in sorted(self.rows.items()) if now.get(table, 0) < before]

    def losses(self, etl: ETLRunResult, report: DQReport | None) -> list[str]:
        out = self.lost_rows(etl)
        links = self._links(etl)
        for table, (with_key, linked) in sorted(self.links.items()):
            now_key, now_linked = links.get(table, (0, 0))
            if with_key > 0 and now_key < LOSS_TOLERANCE * with_key:
                out.append(f"{table} has {now_key} records with a visit key, {with_key} before")
            elif linked > 0 and now_linked < LOSS_TOLERANCE * linked:
                out.append(f"{table} has {now_linked} records linked to their visit, {linked} before")
        if report is not None:
            # a table that only received records moved by domain empties when a repair maps their codes
            # to concepts of the loaded tables' domains: that is not data lost; nor is an era table the
            # build derives that empties (its condition or drug records are tracked themselves)
            written = {s.target_table for s in etl.steps if s.kind in (None, "insert", "custom")}
            exempt = ((self.route_only | self._route_only(etl)) - written) | {
                s.target_table for s in etl.steps if _is_era_step(s)}
            blanked = sorted(r.key for r in report.results
                             if r.not_applicable and r.key in self.applicable and r.table not in exempt)
            if blanked:
                out.append(f"{len(blanked)} check(s) no longer apply, e.g. {blanked[0]} (a field or table emptied)")
        return out


def _is_era_step(s: TableLoadResult) -> bool:
    """A step that derived an era table (``cdm.spec.DERIVED_ERAS``) from the loaded records."""
    from .cdm.spec import DERIVED_ERAS

    return s.kind == "derived" and s.target_table in DERIVED_ERAS


def _mark_reverted(ws: Workspace, after_iteration: int) -> None:
    """Mark the repairs made after ``after_iteration`` as rolled back in repairs.json."""
    from .models import RepairAction

    if not ws.repairs_json.exists():
        return
    actions = ws.load_json_list(ws.repairs_json, RepairAction)
    ws.save_json(
        ws.repairs_json,
        [a.model_copy(update={"reverted": True}) if a.iteration > after_iteration else a for a in actions],
    )
