"""The repair agent: the model diagnoses failed ETL steps and data-quality checks and fixes the spec.

The agent never touches the data. It reads context through tools (the table mapping and its
compiled SQL, the CDM table conventions, the privacy-filtered source profile), tests hypotheses
with ``count_records``, and edits the ``ETLSpec`` through two tools that apply a change only if
it passes the static SQL and privacy checks, the checks that read no record, and its SQL is valid
(``PREPARE``, never planned). After the agent run the round's changes are planned and counted once
(``end_of_round``); if that dry run refuses any of them, every change of the round is dropped, and
if it cannot compile or plan a changed table, or a count fails on what it computes, the repair
stops. A check that the database cancels at its statement timeout ends the repair loop too, during
the run or after it (``CheckTimedOut``); a database that cannot run a check otherwise stops the run
(``ToolStopped``). Each
change is recorded as a ``RepairAction`` (``repairs.json`` and the audit log; a dropped one as
``reverted``); the pipeline then rebuilds and re-checks.

Privacy:

* ``count_records`` is not SQL. The model names a table, up to three columns to group by and a
  few filters; the tool builds the query itself (identifiers quoted, values bound as
  parameters) and runs it read-only. It returns rounded counts of records, and none that singles
  out fewer than ``min_cell_count`` people, alone or beside an earlier answer (``counting.py`` has
  the rules). Patient, visit and record keys, direct identifiers (PII), dates of birth, CDM
  ``*_id`` columns (except ``*_concept_id``), CDM fields the spec derives from identifiers or
  computes across records, and the person/visit id maps can never be grouped or filtered.
  Vocabulary tables are public reference data and are not suppressed. With
  ``privacy.send_values_to_llm: false`` only ``*_concept_id`` columns (and vocabulary tables)
  can be grouped.
* Spec edits are rejected when their SQL fails ``sqlguard.fragment_issues``, loads a direct
  identifier or selects its rows by one (``privacy.pii_references``, ``pii_reads``; only a key
  and a join's link may read one), reads tables outside the staged source, vocabulary
  and ETL schemas, or breaks the person/visit linkage (``auto_id`` person or visit keys, a
  ``person_id`` field that bypasses the person id map).
* Database errors shown to the model (failed ETL steps, check errors) go through
  ``redact_error``: DETAIL is dropped, and quoted text is kept only when it is exactly a real
  name (a CDM or ETL table or field, a profiled source table or column, a schema), never a word
  the model wrote; every value slot is withheld. Small violated-row counts of failed checks are
  shown as ``<k``.

Residual risk: three or more rounded counts can be combined to tell that a rare value exists, and
whether a build succeeds is itself one bit. These channels are low-bandwidth and need a deliberate,
multi-step effort; noise would be needed to close them.

Tool names and input fields are part of recorded replays: do not rename them.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Callable, Iterable, Iterator, Literal, NamedTuple, Protocol

import psycopg
import yaml
from psycopg import sql as pgsql
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..cdm.spec import load_cdm_spec
from ..config import PrivacyConfig, ProjectConfig
from ..db import SHORT_ERROR_LIMIT, Schemas, execute, fetch_one, rollback_only, short_error
from ..textclip import clip
from ..etl.compiler import LAYER_1_MARKER, SPEC_KINDS
from ..etl.session import apply_session
from ..llm.base import AgentStopped, AgentTool, LLMClient, LLMCredentialsRefused, LLMError, LLMUnavailable, ToolStopped
from ..models import (
    CheckResult,
    DQReport,
    ETLRunResult,
    ETLSpec,
    FieldKind,
    FieldMapping,
    RepairAction,
    SourceProfile,
    TableLoadResult,
    TableMapping,
    staged_table,
)
from ..pii_reads import (
    SCOPE_REFUSED,
    SQL_UNREADABLE,
    IdentifierCheckError,
    SQLScopeError,
    about_the_sql,
    identifier_reads,
    mapping_scope,
)
from ..literals import Masks, common_values, mask_spec
from ..outside import count_pair, small_counts_withheld
from ..lookalike import birth_date_name, looks_like
from ..people import PeopleLinks, links_digest, load_links
from ..privacy import _entries, listed_as_not_pii, name_rule, pii_columns, pii_references, profile_prompt_text, small_count
from ..profiling.profiler import KEY_MAX_LISTED_DISTINCT, _is_key_column
from ..sqlguard import fragment_issues, strip_literals, strip_values
from ..workspace import Workspace, utcnow
from .checks import derived_tables, repairable
from .counting import FILTER_OPS, MAX_ANSWERS, Cell, Counter, History, about, counted_from

log = logging.getLogger(__name__)


def _log_last_resort(level: int, msg: str, *args: object) -> None:
    """Log ``msg`` on the module logger, and never raise. A last resort, for where the repair has to
    go on to record or raise its stop, or to give the model its fixed text: a logging filter or
    handler that raises (the stdlib's own handlers already discard their OSErrors) must not decide
    whether the repair stops, or put its error in a tool result. Under pytest a malformed message is
    discarded here too (its capture handler re-raises format errors), so each call site keeps a test
    that asserts its text."""
    try:
        log.log(level, msg, *args, stacklevel=2)
    except Exception:  # noqa: BLE001 - last resort: there is nowhere left to report a failed logger
        pass


class GuardEvents(Protocol):
    """Where ``validate_mapping``'s dry-run guards say that they could not judge an edit, or did not
    count it (``RepairState``)."""

    def guard_failed(self, guard: str, table: str, field: str | None, error: str, cause: str,
                     plan_error: str | None = None) -> None: ...

    def guard_skipped(self, guard: str, table: str) -> None: ...


# why a guard could not judge an edit: a count that failed while it ran, a changed table that could
# not be compiled or planned after the agent run, or a guard that could not be built, or decided by a
# probe that reads no table row. The first two stop the repair.
COUNT_FAILED, PLAN_FAILED, NOT_JUDGED = "count_failed", "plan_failed", "not_judged"
STOPPING_CAUSES = frozenset({COUNT_FAILED, PLAN_FAILED})


class RepairStopped(AgentStopped):
    """The repair loop ends: the dry run after the agent run (``end_of_round``) could not complete (a
    count failed on what it computes, or a changed table could not be compiled or planned), or a check
    took too long, during the run or after it (:class:`CheckTimedOut`). No edit of the round is kept,
    the model gets no further turn, and the run goes on (``Pipeline.build_check_repair``)."""


# a statement the database cancelled at its statement timeout (or a cancel request)
QUERY_CANCELED = "57014"


class CheckTimedOut(RepairStopped):
    """A check of the repair that the database cancelled at its statement timeout
    (``QUERY_CANCELED``): it took too long, which says nothing about the SQL or the database. It ends
    the repair loop as a failed count does: the call that met it gets no answer, the model no further
    turn, the round's edits are recorded as reverted, and the run goes on. ``error`` is the error's
    type, the only part of it that is recorded (``RepairState.check_timed_out``)."""

    def __init__(self, error: str) -> None:
        super().__init__(f"a check of the repair took too long ({error}); the repair loop stops")
        self.error = error

MAX_FAILURES_IN_PROMPT = 30
COUNT_TIMEOUT_MS = 30_000
MAX_FILTER_VALUES = 100
# count_records' answer to an error about its query's SQL (about_the_sql): one text whatever the error, so that no
# answer depends on the records the query reads (the error's type is audited)
COUNT_RECORDS_FAILED = (
    "ERROR: the count could not run; its message is withheld. Check that each filter value can be read as the "
    "column's type (dates as YYYY-MM-DD, numbers as digits), or count without that filter."
)

REPAIR_SYSTEM = """\
You are the data-quality repair agent of an OMOP CDM v5.4 ETL pipeline: the ETL developer who \
reads the Data Quality Dashboard results and fixes the ETL.

The ETL is defined by an ETL spec. Each table mapping compiles to one
  INSERT INTO cdm.<table> SELECT ... FROM src.<source table> <alias> [JOIN ...] [WHERE ...]
with one field mapping per CDM field. Source columns are all text, so cast explicitly. Field kinds:
  column / expression / constant  a PostgreSQL expression over the source aliases, cast to the CDM type
  person_id    the source patient key, resolved through the person id map (rows without a person are
               dropped). Every person_id field must use this kind. Every person mapping adds the keys of
               its rows to the map, so people can come from several source tables.
  visit_id     the source visit key, resolved through the visit id map. An optional field (e.g.
               condition_occurrence.visit_occurrence_id) keeps the row with NULL when there is no match;
               the required visit_occurrence primary key drops rows without a visit. A record links only
               to a visit of its own person, and only when its visit key is written exactly as in the
               visit mapping (same text: case, padding, separators, prefix, date format), from a
               column that holds that text: a key cannot normalise text.
               A person_id or visit_id expression is written only from alias.column references, text
               literals, ||, COALESCE and casts to text or varchar: CASE, comparisons, NULLIF, upper,
               trim, try_* and other functions, numbers and subqueries are refused, because a key that is
               NULL for some values drops those records. A key reads only columns of the source tables,
               and a COALESCE falls back to another column, never to a literal (records without the
               column would share one key). Missing-value markers (NA, ...) are already NULL.
  auto_id      generated surrogate key (only for the table's own primary key; never for person.person_id
               or visit_occurrence.visit_occurrence_id, which come from the id maps)
  vocab_code   a code of an OMOP vocabulary: expression = the code as in concept_code, vocabulary = its
               vocabulary_id; concept_role 'standard' follows 'Maps to', 'source' returns the source concept
  concept_map  a local code/label mapped through the project's source_to_concept_map: vocabulary = the
               source_vocabulary_id, target_domain = the OMOP domain of the targets; concept_role 'source'
               returns the map's source_concept_id
  null         leave the field NULL
person, death and visit_occurrence keep one row per key (person and death: one per person; visit_occurrence:
one per visit and person, from the earliest start to the latest end of its rows). A mapping's dedup_order (an
ORDER BY list over its aliases, best row first, e.g. "x.verified = '1' DESC"; a missing or unreadable value
ranks last) says which row of a key is loaded; without one the most complete row is (for death, a date
known to the day, then the latest). It ranks the rows of its own mapping only: between the mappings of one
table, the first in spec order that loads a key wins, and later mappings skip that key. Set it when
etlKeyConflict reports person rows that disagree on sex or birth year, ranking the row that should win first. Who exists in the CDM is decided by people: changes to a
person_id expression (in any table, unless the mapping cannot run at all), to the key of person or
visit_occurrence, to the filter of person, visit_occurrence or death, and new mappings into those tables
are refused. A record that names another person's visit, or a key no visit mapping reads (etlVisitLinkage,
etlVisitLinkLoss), is fixed in its visit_id expression so that it gives the visit mapping's key, never by
changing its person_id and never by making the visit key NULL: an edit that takes the visit key away from
at least the minimum cell count of records that have one is refused.
Concept lookups yield 0 when a source value exists but has no mapping. Casts (::date, ::numeric, ...)
and to_date / to_timestamp in column and expression fields and in the filter are tolerant: a value that
cannot be read as written (31/02/2019, a date in another layout than the template, a number with text in
it) becomes NULL and is counted per field (etlInvalidValue) instead of failing the whole table. Fix the
expression when the source holds the value in another form (the to_date template the profile shows; a
regex guard for a column that mixes numbers and text, so the text goes to value_as_string), never by
filtering rows, and never by hiding the values: {etl}.try_date and the other try_* functions are counted
like a cast in a field or the filter, and a regex guard that makes unreadable dates or numbers NULL
before the cast only hides them. A date with an unknown day or month (00/06/1975) <PARTIAL_DATES> and is
reported as etlPartialDate. A required value that comes out NULL follows the CDM convention
automatically and is counted: required concepts default to 0 and visit_end_date, visit_detail_end_date
and drug_exposure_end_date to the start date (etlDefaultedValue tells you where a better fallback may
exist); a row without another required value (a start date, year_of_birth, death_date) is dropped
(etlRequiredFieldNull). Keep such a field's value where it has one: an edit that makes it NULL for at
least the minimum cell count of records is refused (an edit the dry run cannot judge is refused too;
an edit that renames or removes an alias that its current expression reads is refused as well). Those
counts run once, after you finish, over every edit of the round, with a plan of each table you
changed: if the dry run refuses any edit (a counted edit, or edits that together fail a check), every
edit of that round is dropped and the spec stays as it was (an accepted edit says whether it is
counted); if it cannot compile or plan a table you changed, every edit of that round is dropped and
the repair ends. A repair after which a CDM table loads fewer records than the build before it is undone and ends the
repair. observation_period is loaded one row per episode, with a NULL end for an
episode that is still open: the build merges each person's overlapping and back-to-back episodes,
ends open ones at cdm_source.source_release_date or at death, drops episodes that end before they
start (etlObservationPeriodMerge) and gives persons without a valid episode a period from their
events; never write merging, filters or a fallback into the observation_period end date (an edit that
opens at least the minimum cell count of episodes with an exit date, or closes as many open ones, is
refused). When the spec routes by domain (the
"Routing by domain" line of the prompt says whether it does), after loading the build moves every
condition_occurrence, procedure_occurrence, drug_exposure, device_exposure and measurement record whose
standard concept belongs to another event domain (Condition, Procedure, Drug, Device, Measurement,
Observation) to that domain's table (route_* steps, etlDomainRouting; a measurement with a result goes to
observation). Never route records by hand: a mapping that filters or joins on the domain of
{vocab}.concept, or a second mapping of the same codes into another table, loads records twice and is
refused. fkDomain failures that remain on those tables come from concepts outside the six event domains
(a value, unit or type concept in the main concept field: fix the lookup) or from records the build could
not move (its route step failed). Steps named
*_map_prune, route_*, observation_period_merge, observation_period_fill, condition_era, drug_era and
cdm_source (and observation_period when periods are 'from_events') are generated by the build and
cannot be changed with the tools; the eras are built from the condition and drug records as loaded,
so a new mapping into condition_era or drug_era is refused (fix those records instead). Source and join
tables are staged source table names (or {src}., {vocab}., {etl}.-qualified names). Spec SQL must be a
single expression or condition: no statement separators, no catalog, file or session functions, and no
direct identifiers (names, phone numbers, national ids, addresses, GPS): those are never loaded into the
CDM, and a filter, dedup_order or join condition never tests one (a join may only link two tables on it,
a.col = b.col, and never on a column the profile marks "a join may not link on it").

How to work:
1. Diagnose the root cause of each failure before changing anything. Read the mapping and its compiled
   SQL (get_table_mapping), the CDM conventions (get_cdm_table) and the source profile
   (get_source_profile), and test hypotheses with count_records.
2. Fix the ETL spec, not the data: update_field_mapping changes one field, replace_table_mapping changes
   the source, joins, filter or several fields at once. A change is applied only if it passes the SQL and
   privacy checks and the checks that read no record, and the table's SQL is valid; if it comes back
   REJECTED, read the reason and try again. It is counted after you finish, as said above.
3. Prefer the smallest change that follows OMOP conventions (for example, a visit without an end date
   ends on its start date; an unknown value maps to concept 0 rather than to a guessed concept).
4. Do not paper over real data problems. Never filter out or delete records just to make a check pass,
   and never invent concept ids, dates or values. Edits that can only remove data are refused: a new or
   changed filter, a new or changed inner join, another source table, or blanking a populated field. When the cause lies in the source data or in the
   vocabulary coverage (unmapped local codes, implausible dates recorded at source), leave the spec as
   it is and explain the problem for a human.
5. Privacy: you only ever see aggregates. count_records returns rounded counts of records, optionally
   grouped by up to three columns. A count or group that is about fewer people than the minimum cell
   count, or that would differ from another one by so few, is not shown. Filter only on values you have
   been shown. Patient, visit and record identifiers, direct identifiers, dates of birth and CDM *_id
   columns (except *_concept_id) cannot be grouped or filtered. Never try to retrieve or reconstruct
   individual records or rare values.

Finish with a short summary: what you changed and why, and what remains for a human to review."""


# --------------------------------------------------------------------------------------
# State and tool inputs
# --------------------------------------------------------------------------------------


@dataclass
class RepairState:
    """What the repair tools read and change during one repair iteration."""

    spec: ETLSpec
    conn: Any
    schemas: Schemas
    cfg: ProjectConfig
    profile: SourceProfile | None = None
    # the columns a join may link on (privacy.link_columns: the reviewed flags only); every caller gives them
    link_columns: dict[str, set[str]] = field(kw_only=True)
    # how each staged table leads to a person, as the owner confirmed it: what count_records counts by
    links: PeopleLinks | None = None
    counted: History = field(init=False)  # the counts already answered
    # the spec as the model sees it (literals.py): the constants few people have are masked, and an edit
    # stands there as the model wrote it
    masks: Masks = field(init=False)
    shown: ETLSpec = field(init=False)
    start_shown: ETLSpec = field(init=False)  # and as it was at the start of this round
    iteration: int = 1
    actions: list[RepairAction] = field(default_factory=list)
    trigger: str = ""
    table_triggers: dict[str, list[str]] = field(default_factory=dict)
    ws: Workspace | None = None  # where failures of the tools and the dry run are audited
    log: Callable[[str], None] | None = None  # the run's log
    # the repair stops (RepairStopped): a dry-run count failed while it ran, a changed table could not be
    # compiled or planned after the agent run, or a check took too long
    stopped: bool = False
    # the spec at the start of this round (iteration): what the counts after the agent run compare with
    start_spec: ETLSpec | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if self.start_spec is None:
            self.start_spec = self.spec
        self.masks = Masks(common_values(self.profile, self.cfg.privacy) if self.cfg is not None else {})
        self.shown = mask_spec(self.spec, self.masks)
        self.start_shown = mask_spec(self.start_spec, self.masks)
        self.counted = History(self.ws, links_digest(self.links) if self.links is not None else "")

    def guard_failed(self, guard: str, table: str, field: str | None, error: str, cause: str,
                     plan_error: str | None = None) -> None:
        """Record that a dry-run guard could not judge an edit (it was refused): the guard, the
        table and field, the error's type (never its text, which can quote the SQL) and the cause,
        and the type of the error that kept a failed count's plan from being told, if one did. A
        count that failed while it ran (``COUNT_FAILED``), or a changed table that could not be
        compiled or planned after the agent run (``PLAN_FAILED``), also stops the repair, as
        undo-and-stop does (``RepairStopped``); the stop is set before anything is written, so a
        failed write cannot keep it from happening. It never raises: a record that cannot be written
        is logged with the failure's own type and the record's."""
        if cause in STOPPING_CAUSES:
            self.stopped = True
        where = f"{table}.{field}" if field else table
        try:
            if self.ws is not None:
                self.ws.audit("repair_guard_failed", iteration=self.iteration, guard=guard, table=table,
                              field=field, error=error, cause=cause,
                              **({"plan_error": plan_error} if plan_error else {}))
            if cause == COUNT_FAILED:
                self._say(f"  ! repair dry run: a count of the {guard} check could not run for an edit of {where} "
                          f"({error}); the edits of this round are not applied and the repair loop stops", loud=True)
            elif cause == PLAN_FAILED:
                self._say(f"  ! repair dry run: the changed {where} mapping could not be compiled or planned after "
                          f"the agent run ({error}); the edits of this round are not applied and the repair loop "
                          "stops", loud=True)
            else:
                self._say(f"  ! repair dry run: the {guard} check could not judge an edit of {where} ({error}); "
                          "the edit was refused")
        except Exception as record_error:  # noqa: BLE001 - the guard's outcome stands; its own type is kept here
            _log_last_resort(logging.ERROR, "repair dry run: the %s check could not judge an edit of %s (%s, %s); "
                             "its record could not be written (%s)", guard, where, error, cause,
                             type(record_error).__name__)

    def guard_skipped(self, guard: str, table: str) -> None:
        """Record that a guard did not count an edit because the current mapping never loaded a
        record (``_never_loaded``): the guard and the table only. It never raises: a record that
        cannot be written is logged with its type, and cannot replace the outcome of the dry run."""
        try:
            if self.ws is not None:
                self.ws.audit("repair_guard_skipped", iteration=self.iteration, guard=guard, table=table)
            self._say(f"  repair dry run: the current {table} mapping never loaded a record, so this edit was not "
                      f"counted by the {guard} check")
        except Exception as record_error:  # noqa: BLE001 - the guard's outcome stands; its own type is kept here
            _log_last_resort(logging.ERROR, "repair dry run: the %s check did not count an edit of %s (its current "
                             "mapping never loaded a record); its record could not be written (%s)", guard, table,
                             type(record_error).__name__)

    def check_timed_out(self, check: str, error: str) -> None:
        """Record that a check took too long (:class:`CheckTimedOut`): the check (a tool, or ``dry run``
        after the agent run) and the error's type only. The repair stops; the stop is set before
        anything is written, and this never raises: a record that cannot be written is logged by its
        type."""
        self.stopped = True
        try:
            if self.ws is not None:
                self.ws.audit("repair_check_timed_out", iteration=self.iteration, check=check, error=error)
            self._say(f"  ! repair: a check of {check} took too long ({error}); the edits of this round are not "
                      "applied and the repair loop stops", loud=True)
        except Exception as record_error:  # noqa: BLE001 - the stop stands; its record is logged by type
            _log_last_resort(logging.ERROR, "repair: a check of %s took too long (%s); its record could not be "
                             "written (%s)", check, error, type(record_error).__name__)

    def tool_failed(self, tool: str, error: str) -> None:
        """Record that a repair tool raised (a bug): the tool and the error's type only."""
        if self.ws is not None:
            self.ws.audit("repair_tool_failed", iteration=self.iteration, tool=tool, error=error)
        self._say(f"  ! repair tool {tool} failed ({error}): a bug; its call was refused", loud=True)

    def count_failed(self, error: str) -> None:
        """Record that a query of ``count_records`` failed: the error's type only (the model gets
        ``COUNT_RECORDS_FAILED``)."""
        if self.ws is not None:
            self.ws.audit("repair_count_failed", iteration=self.iteration, error=error)
        self._say(f"  repair tool count_records: the count could not run ({error}); the model was told so")

    def _say(self, line: str, loud: bool = False) -> None:
        if self.log is not None:
            self.log(line)
        else:
            _log_last_resort(logging.ERROR if loud else logging.WARNING, line.strip())

    def trigger_for(self, table: str) -> str:
        """The failures on ``table`` if there are any, else every failure of this iteration."""
        keys = self.table_triggers.get(table.lower())
        return ", ".join(keys)[:500] if keys else self.trigger

    @property
    def min_cell_count(self) -> int:
        return self.cfg.privacy.min_cell_count

    def known_identifiers(self) -> set[str]:
        """Identifiers that may appear verbatim in a redacted error message."""
        return known_identifiers(self.profile, self.schemas)


class _ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GetTableMappingInput(_ToolInput):
    target_table: str = Field(..., description="CDM table the mapping loads, e.g. 'visit_occurrence'.")
    mapping_index: int = Field(0, ge=0, description="Which mapping when several feed the same table (0 = the first).")


class GetCdmTableInput(_ToolInput):
    table: str = Field(..., description="OMOP CDM v5.4 table name, e.g. 'condition_occurrence'.")


class GetSourceProfileInput(_ToolInput):
    table: str = Field(..., description="Source table name as staged, e.g. 'clinic_visits'.")


FilterOp = Literal["=", "<>", "<", ">", "<=", ">=", "is_null", "not_null", "in", "not_in", "like"]


class RecordFilter(_ToolInput):
    column: str = Field(..., description="A column of the counted table.")
    op: FilterOp = Field(
        ...,
        description="Comparison: = and <> take `value`; in / not_in take `values`; is_null / not_null take "
        "neither. For vocabulary tables also <, >, <=, >= and like (SQL LIKE pattern: % matches any text, _ one "
        "character, and every other character, a backslash included, matches itself), with `value`.",
    )
    value: str | int | float | None = Field(None, description="The value compared with (cast to the column's type).")
    values: list[str | int | float] = Field(
        default_factory=list, max_length=MAX_FILTER_VALUES, description="The list of values for in / not_in."
    )


class CountRecordsInput(_ToolInput):
    table: str = Field(
        ...,
        description="'<schema>.<table>' where schema is src (staged source tables), cdm (CDM tables), vocab "
        "(vocabulary tables) or etl (only etl.source_to_concept_map), e.g. 'cdm.condition_occurrence', "
        "'src.clinic_visits', 'vocab.concept'.",
    )
    group_by: list[str] = Field(
        default_factory=list,
        max_length=3,
        description="Up to 3 columns of the table to count by. Empty: one total count.",
    )
    filters: list[RecordFilter] = Field(
        default_factory=list, max_length=10, description="Conditions on columns of the table, combined with AND."
    )
    limit: int = Field(50, ge=1, le=50, description="Largest groups shown (at most 50).")


class UpdateFieldMappingInput(_ToolInput):
    target_table: str = Field(..., description="CDM table, e.g. 'visit_occurrence'.")
    target_field: str = Field(..., description="CDM field to (re)map, e.g. 'visit_end_date'.")
    kind: FieldKind = Field(..., description="Field kind (see the system prompt).")
    expression: str | None = Field(
        None, description="SQL expression over the source aliases (required for every kind except auto_id and null)."
    )
    vocabulary: str | None = Field(
        None, description="vocab_code: the OMOP vocabulary_id of the codes; concept_map: the source_vocabulary_id."
    )
    target_domain: str | None = Field(None, description="concept_map: OMOP domain of the target concepts.")
    concept_role: Literal["standard", "source"] = Field(
        "standard",
        description="vocab_code / concept_map: 'standard' yields the standard concept, 'source' the source concept "
        "(for *_source_concept_id fields).",
    )
    rationale: str = Field(..., description="Why this change fixes the failure (kept in the spec and repairs.json).")
    mapping_index: int = Field(0, ge=0, description="Which mapping when several feed the same table (0 = the first).")


class ReplaceTableMappingInput(_ToolInput):
    target_table: str = Field(..., description="CDM table the mapping loads.")
    mapping_yaml: str = Field(
        ...,
        description="The complete new TableMapping as YAML, in the format get_table_mapping returns "
        "(target_table, source {table, alias}, joins, where, dedup_order, fields, rationale).",
    )
    rationale: str = Field(..., description="Why this change fixes the failure.")
    mapping_index: int = Field(
        0,
        ge=0,
        description="Which mapping to replace when several feed the same table (0 = the first). Use the number "
        "of existing mappings for the table to add a new one.",
    )


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def _yaml(model: BaseModel) -> str:
    return yaml.safe_dump(model.model_dump(mode="json"), sort_keys=False, allow_unicode=True, width=110)


def _locate(spec: ETLSpec, table: str, index: int) -> tuple[int | None, int]:
    """(position in spec.table_mappings, number of mappings for the table)."""
    positions = [i for i, tm in enumerate(spec.table_mappings) if tm.target_table.lower() == table.lower()]
    return (positions[index] if 0 <= index < len(positions) else None), len(positions)


def _mapped_tables(spec: ETLSpec) -> str:
    return ", ".join(sorted({tm.target_table for tm in spec.table_mappings})) or "(none)"


def _fm_text(fm: FieldMapping | None) -> str:
    if fm is None:
        return "(unmapped)"
    text = f"{fm.kind}: {fm.expression}" if fm.expression is not None else fm.kind
    if fm.vocabulary:
        role = f", {fm.concept_role}" if fm.kind in {"vocab_code", "concept_map"} else ""
        text += f" [{fm.vocabulary}{role}]"
    return text


def _trimmed(value: Any) -> Any:
    """``value`` without the spaces around its texts: a masked comment leaves some, which a model may not repeat."""
    if isinstance(value, BaseModel):
        return {k: _trimmed(v) for k, v in value}
    if isinstance(value, list):
        return [_trimmed(v) for v in value]
    return value.strip() if isinstance(value, str) else value


def _same_logic(a: FieldMapping, b: FieldMapping) -> bool:
    return _trimmed(a) | {"rationale": None} == _trimmed(b) | {"rationale": None}


def _same_mapping_logic(a: TableMapping, b: TableMapping) -> bool:
    """Same source, joins, filter, dedup_order and field logic (rationales and field order aside)."""
    if a.target_table.lower() != b.target_table.lower() or (a.source, a.joins) != (b.source, b.joins):
        return False
    if (a.where or "").strip() != (b.where or "").strip():
        return False
    if (a.dedup_order or "").strip() != (b.dedup_order or "").strip():
        return False
    fa = {f.target_field: f for f in a.fields}
    fb = {f.target_field: f for f in b.fields}
    return fa.keys() == fb.keys() and all(_same_logic(fa[n], fb[n]) for n in fa)


def _with_what_was_not_shown(
    new: TableMapping, seen: TableMapping, old: TableMapping, old_seen: TableMapping
) -> TableMapping:
    """``new`` with the reasons and SQL comments of ``old``, which the model was not shown, wherever it
    changed no logic. It wrote ``seen`` from ``old_seen``; ``new`` and ``old`` are the same two mappings
    with the withheld constants in them."""
    was = {f.target_field: (f, s) for f, s in zip(old.fields, old_seen.fields)}

    def field(f: FieldMapping, s: FieldMapping) -> FieldMapping:
        if f.target_field not in was:
            return f
        before, shown = was[f.target_field]
        kept = before if _same_logic(shown, s) else f
        return kept.model_copy(update={"rationale": f.rationale or before.rationale})

    same = {n: getattr(old, n) for n in ("where", "dedup_order", "joins")
            if _trimmed(getattr(seen, n)) == _trimmed(getattr(old_seen, n))}
    return new.model_copy(update={**same, "rationale": new.rationale or old.rationale,
                                  "fields": [field(f, s) for f, s in zip(new.fields, seen.fields)]})


def _mapping_diff(old: TableMapping | None, new: TableMapping) -> str:
    if old is None:
        return f"added table mapping {new.target_table} <- {new.source.table} ({len(new.fields)} fields)"
    parts: list[str] = []
    if old.source != new.source:
        parts.append(f"source {old.source.table} {old.source.alias} → {new.source.table} {new.source.alias}")
    if old.joins != new.joins:
        parts.append("joins changed")
    if (old.where or "") != (new.where or ""):
        parts.append(f"where: {old.where or '(none)'} → {new.where or '(none)'}")
    if (old.dedup_order or "").strip() != (new.dedup_order or "").strip():
        parts.append(f"dedup_order: {old.dedup_order or '(none)'} → {new.dedup_order or '(none)'}")
    old_f = {f.target_field: f for f in old.fields}
    new_f = {f.target_field: f for f in new.fields}
    for name, fm in new_f.items():
        if name in old_f and not _same_logic(old_f[name], fm):
            parts.append(f"{name}: {_fm_text(old_f[name])} → {_fm_text(fm)}")
    added = [n for n in new_f if n not in old_f]
    removed = [n for n in old_f if n not in new_f]
    if added:
        parts.append("added " + ", ".join(f"{n} ({_fm_text(new_f[n])})" for n in added))
    if removed:
        parts.append("removed " + ", ".join(removed))
    return "replaced table mapping: " + ("; ".join(parts) if parts else "no functional change")


@contextmanager
def _readonly(conn: psycopg.Connection, timeout_ms: int = COUNT_TIMEOUT_MS) -> Iterator[psycopg.Connection]:
    """A READ ONLY transaction (or savepoint) with a statement timeout, always rolled back."""
    with conn.transaction(force_rollback=True):
        execute(conn, "SET TRANSACTION READ ONLY")
        execute(conn, f"SET LOCAL statement_timeout = {int(timeout_ms)}")
        yield conn


def _rows(conn: psycopg.Connection, query: Any, params: Iterable[Any] = (), limit: int | None = None) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(query, list(params))
        if not cur.description:
            return []
        return list(cur.fetchmany(limit) if limit is not None else cur.fetchall())


def _tables_in(conn: psycopg.Connection, schema: str) -> list[str]:
    rows = _rows(conn, "SELECT table_name FROM information_schema.tables WHERE table_schema = %s", [schema])
    return sorted(r["table_name"] for r in rows)


def _columns_of(conn: psycopg.Connection, schema: str, table: str) -> dict[str, str]:
    """column name -> data type, in table order."""
    rows = _rows(
        conn,
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
        [schema, table],
    )
    return {r["column_name"]: r["data_type"] for r in rows}


def _find_name(name: str, names: Iterable[str]) -> str | None:
    """``name`` as it exists in ``names``: exact, else the one case-insensitive match."""
    names = list(names)
    if name in names:
        return name
    matches = [n for n in names if n.lower() == name.lower()]
    return matches[0] if len(matches) == 1 else None


_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_QUOTED_IDENT = re.compile(r'"((?:[^"]|"")+)"')


def _tokens(text: str | None) -> set[str]:
    """Lower-cased identifiers and words of a SQL fragment, literals and comments removed."""
    bare = strip_values(text or "")
    quoted = {m.replace('""', '"').lower() for m in _QUOTED_IDENT.findall(bare)}
    return quoted | {m.lower() for m in _IDENT.findall(_QUOTED_IDENT.sub(" ", bare))}


# ---- which columns may be grouped or filtered ----------------------------------------


def _pii_pattern(name: str, state: RepairState) -> bool:
    return name_rule(name, state.cfg.privacy) is not None


BIRTH_DATE = "a date of birth"


def source_column_denial(state: RepairState, table: str, column: str) -> str | None:
    """Why a staged source column may not be grouped or filtered (None if it may)."""
    col = column.lower()
    if col in pii_columns(state.profile, state.cfg.privacy).get(table.lower(), set()) or _pii_pattern(col, state):
        return "a direct identifier (PII)"
    released = listed_as_not_pii(table, column, state.cfg.privacy)
    if birth_date_name(column) and not released:
        return BIRTH_DATE
    tp = state.profile.table(table) if state.profile is not None else None
    if tp is None and state.profile is not None:
        tp = next((t for t in state.profile.tables if t.name.lower() == table.lower()), None)
    cp = next((c for c in tp.columns if c.name.lower() == col), None) if tp is not None else None
    if cp is None:  # no profile for it: judge by the name alone, as if it had very many values
        if _is_key_column(col, sys.maxsize):
            return "a patient, visit or record key"
        return None
    if cp.is_pii:
        return "a direct identifier (PII)"
    if "birth" in cp.withheld and not released:
        return BIRTH_DATE
    if _is_key_column(cp.name, cp.n_distinct):
        return "a patient, visit or record key"
    if cp.unique and cp.n_distinct >= state.min_cell_count and (
        col.endswith("id") or (cp.n_distinct > KEY_MAX_LISTED_DISTINCT and cp.inferred_type in ("string", "integer"))
    ):
        return "a unique record identifier"
    return None


_WINDOW_OR_SUBQUERY = re.compile(r"\b(select|over)\b", re.I)


def _derived_from_identifier(state: RepairState, fm: FieldMapping, tm: TableMapping) -> str | None:
    """Why a CDM field's values may reveal identifiers or individual records, per its spec mapping."""
    if fm.kind not in ("column", "expression", "constant") or not fm.expression:
        return None
    bare = strip_literals(fm.expression)
    if _WINDOW_OR_SUBQUERY.search(bare):
        return "computed across records in the ETL spec (subquery or window function)"
    for alias in [tm.source.alias] + [j.alias for j in tm.joins]:
        if re.search(rf"(?<![\w.$]){re.escape(alias)}\b(?!\s*\.)", bare, re.I):
            return f"built from whole source rows ({alias}) in the ETL spec"
    tables = [t for t in (staged_table(r) for r in [tm.source.table] + [j.table for j in tm.joins]) if t]
    for token in sorted(_tokens(fm.expression)):
        for t in tables or [""]:
            reason = source_column_denial(state, t, token)
            if reason and not (reason == BIRTH_DATE and fm.target_field.lower() in ("year_of_birth", "month_of_birth")):
                return f"loaded from {token}, {reason}, in the ETL spec"
    return None


def cdm_column_denial(state: RepairState, table: str, column: str) -> str | None:
    """Why a CDM column may not be grouped or filtered (None if it may)."""
    col = column.lower()
    if col in ("person_id", "person_source_value"):
        return "a person identifier"
    if col in ("birth_datetime", "day_of_birth"):
        return BIRTH_DATE
    if col.endswith("_id") and not col.endswith("_concept_id"):
        return "a record identifier (CDM *_id column)"
    if _pii_pattern(col, state):
        return "a direct identifier (PII)"
    # the build was made by the spec of the round's start; an edit does not change what it loaded
    for spec, shown in ((state.start_spec, state.start_shown), (state.spec, state.shown)):
        for tm, seen in zip(spec.table_mappings, shown.table_mappings):  # type: ignore[union-attr]
            if tm.target_table.lower() != table.lower():
                continue
            fm = next((f for f in tm.fields if f.target_field.lower() == col), None)
            reason = _derived_from_identifier(state, fm, tm) if fm is not None else None
            if reason:
                return reason
            if any(f.target_field.lower() == col and state.masks.loads_a_stand_in(f.expression) for f in seen.fields):
                return "loaded with a withheld constant in the ETL spec"
    return None


# ---- count_records -------------------------------------------------------------------

LOGICAL_SCHEMAS = ("src", "cdm", "vocab", "etl")
ETL_COUNTABLE = ("source_to_concept_map",)
# its rows are source codes, some of them one person's: how many there are, by vocabulary, says no more
STCM_COUNTABLE = ("source_vocabulary_id", "target_vocabulary_id", "invalid_reason")
ETL_DENIED = ("person_map", "visit_map", "person_map_retired", "visit_map_retired")
# ETL tables that only generated steps use. Their columns are generic words ('name', 'value') that
# spec SQL never names, so redact_error does not treat them as identifiers.
_ETL_BOOKKEEPING = ("id_high_water", "build_facts")


@lru_cache(maxsize=1)
def _cdm_tables() -> frozenset[str]:
    return frozenset(t.name for t in load_cdm_spec().cdm_tables)


@lru_cache(maxsize=1)
def _public_vocab_tables() -> frozenset[str]:
    """The standardized vocabularies (Athena): public reference data. The source_to_concept_map is
    site-specific (it lists local source values) and is not part of it."""
    return frozenset(t.name for t in load_cdm_spec().vocab_tables if t.name != "source_to_concept_map")


def _resolve_table(state: RepairState, name: str) -> tuple[str, str, str] | str:
    """(logical schema, physical schema, table) or a message saying why the table can't be counted."""
    m = re.fullmatch(r"\s*\{?([A-Za-z_]+)\}?\s*\.\s*\"?([^\".]+?)\"?\s*", name)
    if not m or m.group(1).lower() not in LOGICAL_SCHEMAS:
        return (
            f"ERROR: table must be '<schema>.<table>' with schema one of {', '.join(LOGICAL_SCHEMAS)} "
            f"(e.g. 'cdm.condition_occurrence' or 'src.clinic_visits'), got {name!r}"
        )
    logical, wanted = m.group(1).lower(), m.group(2)
    if logical == "etl" and wanted.lower() in ETL_DENIED:
        return (
            f"REFUSED: etl.{wanted.lower()} maps source identifiers to CDM ids and cannot be queried. "
            "Count the CDM table instead (unmatched records are reported as etlRecordRetention)."
        )
    physical = getattr(state.schemas, logical)
    existing = _tables_in(state.conn, physical)
    if logical == "cdm":
        existing = [t for t in existing if t.lower() in _cdm_tables()]
    elif logical == "vocab":
        existing = [t for t in existing if t.lower() in _public_vocab_tables()]
    elif logical == "etl":
        existing = [t for t in existing if t.lower() in ETL_COUNTABLE]
    table = _find_name(wanted, existing)
    if table is None:
        listed = ", ".join(existing) or "(none)"
        return f"ERROR: no table {logical}.{wanted} that can be counted. {logical} tables: {listed}"
    return logical, physical, table


def _denial(state: RepairState, logical: str, table: str, column: str) -> str | None:
    if logical == "src":
        return source_column_denial(state, table, column)
    if logical == "cdm":
        return cdm_column_denial(state, table, column)
    if logical == "etl" and column.lower() not in STCM_COUNTABLE:
        return "a code or its description"
    return None  # vocab is public


def _filter_sql(f: RecordFilter, column: str) -> tuple[pgsql.Composable, list[str]] | str:
    ident = pgsql.Identifier(column)
    if f.op in ("is_null", "not_null"):
        return pgsql.SQL("{} IS NULL" if f.op == "is_null" else "{} IS NOT NULL").format(ident), []
    if f.op in ("in", "not_in"):
        if not f.values:
            return f"filter on {f.column}: op '{f.op}' needs a non-empty `values` list"
        marks = pgsql.SQL(", ").join([pgsql.Placeholder()] * len(f.values))
        keyword = pgsql.SQL("IN" if f.op == "in" else "NOT IN")
        return pgsql.SQL("{} {} ({})").format(ident, keyword, marks), [str(v) for v in f.values]
    if f.value is None:
        return f"filter on {f.column}: op '{f.op}' needs a `value` (use is_null / not_null for NULL)"
    if f.op == "like":  # no escape character: a backslash in the pattern matches a backslash
        return pgsql.SQL("{}::text LIKE {} ESCAPE ''").format(ident, pgsql.Placeholder()), [str(f.value)]
    return pgsql.SQL("{} {} {}").format(ident, pgsql.SQL(f.op), pgsql.Placeholder()), [str(f.value)]


def _describe_filter(f: RecordFilter, column: str) -> str:
    if f.op in ("is_null", "not_null"):
        return f"{column} {'IS NULL' if f.op == 'is_null' else 'IS NOT NULL'}"
    if f.op in ("in", "not_in"):
        return f"{column} {'IN' if f.op == 'in' else 'NOT IN'} ({', '.join(repr(v) for v in f.values)})"
    return f"{column} {f.op.upper()} {f.value!r}"


def _cell(v: Any) -> str:
    s = "NULL" if v is None else str(v)
    s = " ".join(s.split())
    return s if len(s) <= 60 else s[:57] + "..."


def _table_text(rows: list[dict], cols: list[str]) -> list[str]:
    cells = [[_cell(r.get(c)) for c in cols] for r in rows]
    widths = [max([len(c)] + [len(row[i]) for row in cells]) for i, c in enumerate(cols)]
    lines = [" | ".join(c.ljust(w) for c, w in zip(cols, widths)).rstrip(), "-+-".join("-" * w for w in widths)]
    lines += [" | ".join(v.ljust(w) for v, w in zip(row, widths)).rstrip() for row in cells]
    return lines


def count_records(state: RepairState, inp: CountRecordsInput) -> str:
    """Counts only: the query is built here from the structured input, never from model SQL, and records
    of people are counted by the rules of ``counting``. An error
    about the count's SQL (a filter value its column cannot read) gets one fixed text
    (``COUNT_RECORDS_FAILED``). A count the database cancels at its statement timeout ends the repair
    loop (``CheckTimedOut``); one it cannot run otherwise (a lost connection, a refused permission of
    the connection's role) stops the run (``ToolStopped``)."""
    try:
        with _readonly(state.conn):
            apply_session(state.conn, state.cfg)  # compare dates and times as the build does
            resolved = _resolve_table(state, inp.table)
            if isinstance(resolved, str):
                return resolved
            logical, physical, table = resolved
            public = logical == "vocab"
            columns = _columns_of(state.conn, physical, table)

            def column(name: str) -> str | None:
                bare = name.strip().strip('"')
                if "." in bare and bare.split(".", 1)[0].lower() in (table.lower(), logical):
                    bare = bare.split(".", 1)[1]
                return _find_name(bare, columns)

            group_by: list[str] = []
            for name in inp.group_by:
                col = column(name)
                if col is None:
                    return f"ERROR: {logical}.{table} has no column {name!r}. Columns: {', '.join(columns)}"
                if col not in group_by:
                    group_by.append(col)
            filters: list[tuple[RecordFilter, str]] = []
            for f in inp.filters:
                col = column(f.column)
                if col is None:
                    return f"ERROR: {logical}.{table} has no column {f.column!r}. Columns: {', '.join(columns)}"
                filters.append((f, col))

            for col in dict.fromkeys(group_by + [c for _, c in filters]):
                reason = _denial(state, logical, table, col)
                if reason:
                    return (
                        f"REFUSED: {logical}.{table}.{col} is {reason}; it cannot be grouped or filtered. "
                        "Identifiers can only be counted: drop it from group_by and filters."
                    )
            if group_by and not public and not state.cfg.privacy.send_values_to_llm:
                values = [c for c in group_by if not c.lower().endswith("_concept_id")]
                if values:
                    return (
                        f"REFUSED: privacy.send_values_to_llm is false, so only *_concept_id columns (and vocabulary "
                        f"tables) can be grouped; {', '.join(values)} would show source values. Use filters and "
                        "totals instead."
                    )

            where: list[pgsql.Composable] = []
            params: list[str] = []
            for f, col in filters:
                built = _filter_sql(f, col)
                if isinstance(built, str):
                    return f"ERROR: {built}"
                where.append(built[0])
                params += built[1]
            label = f"{logical}.{table}"
            if filters:
                label += " WHERE " + " AND ".join(_describe_filter(f, c) for f, c in filters)
            if group_by:
                label += " GROUP BY " + ", ".join(group_by)
            if not public:
                return _count_people(state, logical, physical, table, columns, filters, group_by, inp.limit, label)

            src = pgsql.SQL("FROM {} WHERE {}").format(
                pgsql.Identifier(physical, table), pgsql.SQL(" AND ").join(where) if where else pgsql.SQL("TRUE")
            )
            if not group_by:
                n = int(_rows(state.conn, pgsql.SQL("SELECT COUNT(*) AS n {}").format(src), params)[0]["n"])
                return f"{label}: n = {n}"
            idents = pgsql.SQL(", ").join(pgsql.Identifier(c) for c in group_by)
            n_name = "n" if "n" not in group_by else "n_records"
            # positional ORDER BY: the count column, then the group columns
            order = ", ".join([f"{len(group_by) + 1} DESC"] + [f"{i + 1} NULLS LAST" for i, _ in enumerate(group_by)])
            rows = _rows(state.conn, pgsql.SQL("SELECT {g}, COUNT(*) AS {n} {src} GROUP BY {g} ORDER BY {o} LIMIT %s").format(
                g=idents, n=pgsql.Identifier(n_name), src=src, o=pgsql.SQL(order)), [*params, inp.limit])
            shown = int(_rows(state.conn, pgsql.SQL("SELECT COUNT(*) AS n FROM (SELECT 1 {src} GROUP BY {g}) s").format(
                src=src, g=idents), params)[0]["n"])
    except psycopg.Error as e:  # about the SQL: one fixed text, its type audited, never its text
        _raise_unless_about_the_sql(e)
        try:
            state.count_failed(type(e).__name__)
        except Exception as record_error:  # noqa: BLE001 - the answer is the same whether or not it is recorded
            _log_last_resort(logging.ERROR, "repair tool count_records: the failed count (%s) could not be recorded "
                             "(%s)", type(e).__name__, type(record_error).__name__)
        return COUNT_RECORDS_FAILED

    lines = [label]
    if rows:
        lines += _table_text(rows, group_by + [n_name])
    footer = f"({len(rows)} group(s) shown"
    if shown > len(rows):
        footer += f" of {shown}; raise limit (max 50) or add filters to see the rest"
    lines.append(footer + "; vocabulary tables are public reference data, not suppressed)")
    return "\n".join(lines)


def _count_people(state: RepairState, logical: str, physical: str, table: str, columns: dict[str, str],
                  filters: list[tuple[RecordFilter, str]], group_by: list[str], limit: int, label: str) -> str:
    """The answer of ``count_records`` about records of people, by the rules of ``counting``."""
    k, name = state.min_cell_count, f"{logical}.{table}"
    for f, _ in filters:
        if f.op not in FILTER_OPS:
            return (f"REFUSED: '{f.op}' filters are only for vocabulary tables. Filter with "
                    "=, <>, in, not_in, is_null or not_null, on values you have been shown.")
    try:
        source = counted_from(logical, physical, table, columns, state.links, (state.start_spec, state.spec))
        earlier = state.counted.cells(name)
        answers = state.counted.answers(name)
    except ValueError as e:
        return f"REFUSED: {name}: {e}."
    conditions = tuple(dict.fromkeys(
        (c, f.op, tuple(str(v) for v in (f.values if f.op in ("in", "not_in") else [f.value] if f.value is not None else [])))
        for f, c in filters))
    asked = state.counted.asked(name, conditions, group_by)
    if not asked and len(answers) >= MAX_ANSWERS:
        return (f"REFUSED: {MAX_ANSWERS} counts of {name} have been answered, the most until the source is staged "
                "again. Work with those, or leave the question to a human.")
    counter = Counter(lambda query, params: _rows(state.conn, query, params), source, k, earlier)
    refused = (f"{label}: not shown: fewer than {k} people match, or have one of the filter's values, or are left out "
               "by one of the filters, or make the difference to an earlier count")
    if counter.rare_value(conditions):
        return refused

    if not group_by:
        n, people = counter.total(conditions)
        cell = Cell(conditions, (), people)
        if people < k or min([*counter.left_out([cell])[0], *counter.differences([cell])[0], k]) < k:
            return refused
        if not cell.said(earlier):
            state.counted.add(name, conditions, group_by, [cell])
        return f"{label}: n = {about(n)}"

    groups, n_groups, small = counter.groups(conditions, group_by, limit)
    cells = [c for c, _ in groups]
    near = [out + diff for out, diff in zip(counter.left_out(cells), counter.differences(cells))]
    kept = [(c, n) for (c, n), counts in zip(groups, near)
            if not any(0 < x < k for x in counts) and not _reads_like_a_person(state, logical, table, c)]
    # a repeated question is held to every answer since, and a group that only now is shown is an answer too
    new = [c for c, _ in kept if not c.said(earlier)]
    if new or not asked:
        state.counted.add(name, conditions, group_by, new)
    n_name = "n" if "n" not in group_by else "n_records"
    rows = [{**{g: (c[2][0] if c[2] else None) for g, c in zip(group_by, cell.group)}, n_name: about(n)}
            for cell, n in sorted(kept, key=lambda x: (-round(x[1], -1), [str(c[2]) for c in x[0].group]))]
    footer = f"({len(rows)} group(s) shown"
    if n_groups > len(groups):
        footer += "; there are more: raise limit (max 50) or add filters to see the rest"
    if small or len(kept) < len(groups):
        footer += f"; one or more groups are withheld (they single out fewer than {k} people, or read like a person's name or number)"
    return "\n".join([label, *(_table_text(rows, group_by + [n_name]) if rows else []), footer + ")"])


def _reads_like_a_person(state: RepairState, logical: str, table: str, cell: Cell) -> bool:
    """Whether a value of the group reads like a person's name or a long number of theirs, in a column
    the owner has not released from that rule."""
    for column, _, values in cell.group:
        if column.lower().endswith("_concept_id") or not values or looks_like(values[0]) is None:
            continue
        if not (logical == "src" and listed_as_not_pii(table, column, state.cfg.privacy)):
            return True
    return False


# ---- error redaction -----------------------------------------------------------------

WITHHELD = "<value withheld>"
# psycopg writes "DETAIL:" and "HINT:" (matched as words, in any case: "visit_detail:" is a name).
# The Java driver, whose messages the R checks record, writes its fields ("Detail:", "Hint:",
# "Where:") on indented lines of their own, with labels translated to the JVM's language
# ("Détail :", "Подробности:", "詳細:", "详细："): any indented line that starts with a label of one to
# three words and a colon, ASCII or full-width, starts the withheld part. Words may hold a hyphen or
# an apostrophe, and any space or zero-width character may stand between them and before the colon.
# A match starts only where a run of whitespace starts, so the search is linear in the message.
# DatabaseConnector's own "  Error executing SQL:" line, which the R checks record, is not a field.
_ERROR_SPACE = r"(?:[^\S\r\n]|[\u200b-\u200d\u2060\ufeff])"
_ERROR_LABEL_WORD = r"[^\W\d_]+(?:['\u2019-][^\W\d_]+)*"
_ERROR_DETAIL_START = re.compile(
    rf"(?<!\s)\s*(?<![\w$])(?i:detail):|\n(?!{_ERROR_SPACE}+Error executing SQL:){_ERROR_SPACE}+{_ERROR_LABEL_WORD}(?:{_ERROR_SPACE}+{_ERROR_LABEL_WORD}){{0,2}}"
    rf"{_ERROR_SPACE}*[:\uff1a]"
)
# earlier versions stored R's error lines stripped and joined by single spaces: from the database's
# message on, a label of one to three words and a colon is where the Java driver's next field line was.
# The message starts after its severity: the first word and colon after the driver's exception name,
# in the server's language, or an English one.
_ERROR_SEVERITY = re.compile(r"PSQLException: [^\s:]+:|\b(?:ERROR|FATAL|PANIC):|\w*Exception:")
_ERROR_JOINED_FIELD = re.compile(
    rf"(?<![\s\u200b-\u200d\u2060\ufeff]){_ERROR_SPACE}+({_ERROR_LABEL_WORD}(?:{_ERROR_SPACE}+{_ERROR_LABEL_WORD}){{0,2}}{_ERROR_SPACE}*[:\uff1a])")


def split_joined_fields(text: str) -> str:
    """``text`` with each field label after the database's message on a line of its own again, as
    the Java driver wrote it, so that ``redact_error`` withholds from the first one."""
    severity = _ERROR_SEVERITY.search(text)
    if not severity:
        return text
    return text[: severity.end()] + _ERROR_JOINED_FIELD.sub(r"\n \1", text[severity.end() :])


_HINT_WITHHELD = " HINT: (withheld: may contain record values)"
# the Java driver writes a failed batch's statement with its values in it, doubling every ' inside a
# value: "Batch entry <n> <statement> was aborted: <server message>  Call getNextException ...", or,
# in older releases, "... was aborted.  Call getNextException ...". Its Russian, Japanese and Korean
# translations (pgjdbc's org/postgresql/translation/messages_{ru,ja,ko}) keep the same shape.
_BATCH_FORMS = (
    ("Batch entry", "was aborted"),
    ("Пакетный запрос", "прерван"),
    ("バッチ", "はアボートしました"),
    ("배치 항목", "이(가) 중단되었습니다"),
)
# words that mark a message as the driver's batch error in any language
_BATCH_SIGNS = ("getNextException", "BatchUpdateException")


def _words(text: str) -> str:
    return r"\s+".join(map(re.escape, text.split()))


# <n> is formatted for the JVM's locale: "1,000", "12.345", "1 000" (U+00A0, U+202F), "1’000"
# (U+2019; older JDKs wrote an ASCII '), "١٬٠٠٠" (U+066C), U+2E41; the JDK 21 locales' grouping separators
_BATCH_ENTRY = re.compile(
    "(?i:" + "|".join(_words(a) for a, _ in _BATCH_FORMS) + ")\\s+\\d(?:[\\d,.' \u00a0\u202f\u2019\u2e41\u066c]*\\d)? "
)
_BATCH_SCAN = re.compile(
    "'|\\s(?i:(?:" + "|".join(_words(b) for _, b in _BATCH_FORMS) + r")(?::|\.\s+Call getNextException|\Z))"
)


def _batch_statement_end(msg: str, start: int) -> int:
    """Where the statement that starts at ``start`` ends: the first end marker outside single
    quotes (a value can hold the words, but only inside quotes), or -1 when there is none (a cut
    message has no end)."""
    quoted = False
    for m in _BATCH_SCAN.finditer(msg, start):
        if m.group() == "'":
            quoted = not quoted
        elif not quoted:
            return m.start()
    return -1


# a quote that can open a literal the driver writes ('x', E'x'): not an apostrophe after a letter,
# as in French and Italian server messages ("d'une", "dell'")
_BATCH_LITERAL = re.compile(r"(?<![^\W\d_])[Ee]?'")


def _withhold_batch_statements(msg: str) -> str:
    """``msg`` with each batch entry's statement withheld, to the end of ``msg`` when the
    statement's end cannot be told apart from its values. In a batch error, the text outside the
    statements is kept up to the first quote that can open a literal, and the rest of ``msg`` is
    withheld: an entry in a form not recognised (another language, another number format) may
    start there, and what follows it cannot be read."""
    batch = any(sign in msg for sign in _BATCH_SIGNS)
    out, pos = [], 0
    while True:
        m = _BATCH_ENTRY.search(msg, pos)
        outside = msg[pos : m.start() if m else len(msg)]
        literal = _BATCH_LITERAL.search(outside) if batch else None
        if literal:
            return "".join(out) + outside[: literal.start()] + WITHHELD
        if not m:
            return "".join(out) + outside
        out.append(outside + msg[m.start() : m.end()] + WITHHELD)
        pos = _batch_statement_end(msg, m.end())
        if pos < 0:
            return "".join(out)


_ERROR_HINT = re.compile(r"(?<!\s)\s*(?<![\w$])(?i:hint):")
_ERROR_HINT_SHAPE = re.compile(r"[A-Z].*\.", re.S)  # PostgreSQL's hints are sentences ending in a period
# numbers and hex, which PostgreSQL prints unquoted for some values (chr, get_byte, encodings): a
# number, 0x and hex digits ("0xfc"), a hex string with a digit ("12AB34"), and four or more
# upper-case hex digits (a code point is printed as %04X: "invalid Unicode code point: ABCDEF")
_ERROR_NUMBER = re.compile(
    r"(?<![\w$])(?:0x[0-9A-Fa-f]+|[0-9A-F]{4,}|(?=[0-9A-Fa-f]*\d)[0-9A-Fa-f]+(?:\.\d+)?(?:[eE][+-]?\d+)?)(?![\w$])"
)
# quotation marks of a translated message (lc_messages other than English): the quoting rules above
# cannot read them, so the rest of the text is withheld
_ERROR_FOREIGN_QUOTE = re.compile("[\u00ab\u00bb\u2018-\u201f\u2039\u203a\u300c-\u300f\uff02]")
_ERROR_QUOTED_SPLIT = re.compile(r'("[^"]*")')
_ERROR_OUT_OF_RANGE = re.compile(r"(out of range: )(?!\")(\S+)")
# names PostgreSQL prints without quotes, which a value cast to a name type can be: the rest of the line
_ERROR_UNQUOTED_NAME = re.compile(r"((?:too many dotted names\)|cross-database references are not implemented): )([^\n]+)")
# a value read as an operator's name is printed as it was given, without quotes, to the end of the
# message: "operator does not exist: Doe", "Doe.+ (int, int)", with space and line breaks around its
# dots and at either end. Such a name holds no space away from a dot, so the rest of the message is
# kept only when it is, on one line, an operator between types ("integer = text", "- text",
# "integer public.+ integer"). A symbol alone is withheld: a value can be one ("+++", "+/-").
_ERROR_OPERATOR = re.compile(r"(operator does not exist: |operator is not unique: |more than one operator named )"
                             r"(.*?)(?= HINT: | DETAIL: |\Z)", re.S)
_OPERATOR_NAME = r"[A-Za-z_][\w$]*"
_OPERATOR_TYPE = rf"{_OPERATOR_NAME}(?:\.{_OPERATOR_NAME})?(?: {_OPERATOR_NAME})*(?:\[\])?"
_OPERATOR_SYMBOL = r"[-+*/<>=~!@#%^&|`?]+"
_ERROR_OPERATOR_TYPES = re.compile(
    rf"(?:{_OPERATOR_TYPE} )?(?:{_OPERATOR_NAME}\.)?{_OPERATOR_SYMBOL} {_OPERATOR_TYPE}")


def _operator_name(m: re.Match[str]) -> str:
    return m.group(0) if _ERROR_OPERATOR_TYPES.fullmatch(m.group(2)) else m.group(1) + WITHHELD


# PostgreSQL's own words after the last quoted name of a message; after a cut, anything else there can
# be the rest of a value that began with a name and a quote of its own
_ERROR_OWN_TAIL = re.compile(
    r"\s*(?:(?:does not exist|already exists|violates not-null constraint|is ambiguous|not recognized)\s*)?")
_ERROR_QUOTED = re.compile(r'"([^"]*)"')
# PostgreSQL message fragments that may separate two quoted identifiers, e.g.
# 'column "x" of relation "y"', 'relation "t" violates check constraint "c"'.
_ERROR_CONNECTOR = re.compile(
    r"\s+(of relation|of table|on table|in table|for|for table|or the column|and|violates "
    r"(check|foreign key|unique|not-null|exclusion) constraint)\s+",
    re.I,
)
# Text right before a quoted slot that holds a value, never an identifier: 'syntax for type date: "..."',
# 'value "..." is out of range', 'invalid value "..." for "MM"'.
_ERROR_VALUE_SLOT = re.compile(r"(:|\bvalue)\s*$", re.I)


@lru_cache(maxsize=1)
def _static_identifiers() -> frozenset[str]:
    from ..cdm.ddl import ETL_TABLES

    cdm = load_cdm_spec()
    names = {t.name for t in cdm.tables.values()} | {f.name for t in cdm.tables.values() for f in t.fields}
    names |= {f"xpk_{t.name}" for t in cdm.tables.values()}  # official primary key constraint names
    for table, ddl in ETL_TABLES.items():
        names |= {table, f"{table}_pkey"}
        if table not in _ETL_BOOKKEEPING:
            names |= set(re.findall(r"^\s+(\w+)\s", ddl, re.M))
    names |= {"person_map_person_id_key", "visit_map_visit_occurrence_id_key",
              "person_map_retired_person_id_key", "visit_map_retired_visit_occurrence_id_key"}
    return frozenset(n.lower() for n in names)


def known_identifiers(profile: SourceProfile | None, schemas: Schemas | None) -> set[str]:
    """CDM and ETL table/field names, staged source table/column names and the schema names."""
    known = set(_static_identifiers())
    if profile is not None:
        for t in profile.tables:
            known.add(t.name)
            known |= {c.name for c in t.columns}
    if schemas is not None:
        known |= {schemas.cdm, schemas.vocab, schemas.src, schemas.etl, schemas.results}
    return known


def _redact_segment(seg: str, known: set[str], cut: bool = False) -> str:
    """Keep quoted text only when it is exactly a known identifier in an identifier slot.

    Values can contain double quotes, so from the first doubtful quoted token everything up to the
    last quote of the segment is withheld (text after it is PostgreSQL's own), or, when the text was
    cut (``cut``), everything to its end: the cut can fall inside a value, after a quote the value
    holds, so the segment's last quote is not where the value ends."""
    if '"' not in seg:
        return seg
    tokens = list(_ERROR_QUOTED.finditer(seg))
    start: int | None = None
    for i, m in enumerate(tokens):
        before = seg[tokens[i - 1].end() if i else 0 : m.start()]
        if i and not _ERROR_CONNECTOR.fullmatch(before):
            start = tokens[i - 1].start()  # unexpected text between two quoted tokens: may be a value
            break
        value = m.group(1)
        if _ERROR_VALUE_SLOT.search(before) or not value or not all(p in known for p in value.split(".")):
            start = m.start()
            break
    if start is None:
        if seg.count('"') == 2 * len(tokens):
            end = tokens[-1].end()
            if cut and not _ERROR_OWN_TAIL.fullmatch(seg[end:]):
                return seg[:end] + f" {WITHHELD}"
            return seg
        start = seg.index('"')  # a stray quote: the pairing above can't be trusted
    last = len(seg) if cut else seg.rfind('"')
    return seg[:start] + f'"{WITHHELD}"' + (seg[last + 1 :] if last > start else "")


def redact_error(message: str | None, *, known: Iterable[str] | None = None, cut: bool = False) -> str:
    """A database error message with record values removed, fit for a prompt.

    PostgreSQL errors can quote data: ``DETAIL: Failing row contains (...)``, ``Key (id)=(42)``,
    ``invalid input syntax for type date: "31/02/1990"``, ``relation "<value>" does not exist``
    (a value cast to ``regclass``), and print some values unquoted (``chr(2000000)``, byte
    sequences). Fails closed on all three:

    - everything from the first ``DETAIL:`` on is withheld, a HINT after it included (a value can
      hold the text ``HINT:``, so where the DETAIL ends cannot be told); the markers are matched as
      words in any case, and so is everything from the Java driver's first indented field line on,
      whatever language its label is in (the R checks record the driver's errors);
    - a HINT without a DETAIL is kept only where the split can be trusted: one ``HINT:`` marker,
      an even number of quotes before it, balanced quotes in it, the shape of PostgreSQL's hints
      (a capitalised sentence ending in a period), a message of one line (lines are cut from the R
      checks' logs), and one short enough not to have been cut (``short_error`` keeps
      ``SHORT_ERROR_LIMIT`` characters, and a cut can drop the quote that closes a value);
      otherwise it is withheld;
    - quoted text is kept only when it is exactly a real name - a CDM or ETL table or field name,
      or one of ``known`` (``known_identifiers``: the profiled source tables and columns, the
      schema names) - and does not sit in a value slot; everything else becomes
      ``"<value withheld>"``. A word the model wrote (in its SQL, an alias, a filter value) is
      never a name here: echoed back, it would confirm a guess at a record value;
    - numbers and hex strings outside quoted names are withheld, and so is everything from a
      translated message's quotation mark on (a server with lc_messages other than English).
    """
    msg = _withhold_batch_statements(message or "")
    names = set(_static_identifiers()) | set(known or ())
    # a cut by the caller (``cut``, or "…" from ``clip``) can fall inside a value
    clipped = cut or "\u2026" in msg
    detail = _ERROR_DETAIL_START.search(msg)
    hint: str | None = None
    tail = ""
    if detail:
        msg, tail = msg[: detail.start()], " DETAIL: (withheld: may contain record values)"
    else:
        marks = list(_ERROR_HINT.finditer(msg))
        if marks:
            head, rest = msg[: marks[0].start()], msg[marks[0].end() :].strip()
            if len(marks) == 1 and not clipped and len(msg) < SHORT_ERROR_LIMIT and "\n" not in msg and head.count('"') % 2 == 0 \
                    and rest.count('"') % 2 == 0 and _ERROR_HINT_SHAPE.fullmatch(rest):
                hint = rest
            else:
                tail = _HINT_WITHHELD
            msg = head
    foreign = _ERROR_FOREIGN_QUOTE.search(msg)
    if foreign:
        msg, tail = msg[: foreign.start()] + WITHHELD, tail or (_HINT_WITHHELD if hint else "")
        hint = None
    elif hint and _ERROR_FOREIGN_QUOTE.search(hint):
        hint, tail = None, _HINT_WITHHELD
    # so can a cut at a marker or at a translated quote (both shorten ``msg``): a doubtful value is
    # then withheld to the end of the text, and so is what follows the last quoted name
    cut_here = clipped or msg != (message or "")
    out = _redact_segment(msg, names, cut_here) + (f" HINT: {_redact_segment(hint, names, clipped)}" if hint else "") + tail
    out = _ERROR_UNQUOTED_NAME.sub(rf"\1{WITHHELD}", _ERROR_OUT_OF_RANGE.sub(rf"\1{WITHHELD}", out))
    out = _ERROR_OPERATOR.sub(_operator_name, out)
    return "".join(p if i % 2 else _ERROR_NUMBER.sub(WITHHELD, p) for i, p in enumerate(_ERROR_QUOTED_SPLIT.split(out)))


# ---- spec edits ----------------------------------------------------------------------

_TABLE_REF = re.compile(
    r"(?:\{(?P<ph>src|vocab|etl)\}\.)?(?:(?P<bare>[A-Za-z_][A-Za-z0-9_$]*)|\"(?P<quoted>[^\"]+)\")"
)


def _ref_columns(state: RepairState, ref: str) -> dict[str, str]:
    """The columns of a table reference as the compiler emits it (empty when it is not one)."""
    m = _TABLE_REF.fullmatch(ref.strip())
    if not m:
        return {}
    schema = getattr(state.schemas, m.group("ph") or "src")
    name = m.group("quoted") or (m.group("bare").lower() if m.group("ph") else m.group("bare"))
    return _columns_of(state.conn, schema, name)


def _table_ref_issue(state: RepairState, ref: str) -> str | None:
    m = _TABLE_REF.fullmatch(ref.strip())
    if not m:
        return (
            f"table {ref!r} must be a staged source table name, or a table qualified with {{src}}, {{vocab}} or "
            "{etl} (other schemas and subqueries are not allowed)"
        )
    schema = getattr(state.schemas, m.group("ph") or "src")
    # as the compiler emits it: a bare name is quoted as written, a qualified one is folded by PostgreSQL
    name = m.group("quoted") or (m.group("bare").lower() if m.group("ph") else m.group("bare"))
    if name not in _tables_in(state.conn, schema):
        where = f"{{{m.group('ph')}}}" if m.group("ph") else "the staged source"
        return f"table {ref!r} does not exist in {where}"
    return None


def _cleared(state: RepairState) -> set[str]:
    """``table.column`` entries ``privacy.not_pii_columns`` clears, lower case; one
    ``privacy.pii_columns`` also lists stays an identifier, as in ``privacy.apply_overrides``."""
    return _entries(state.cfg.privacy.not_pii_columns) - _entries(state.cfg.privacy.pii_columns)


def _pii_tokens(state: RepairState, tm: TableMapping) -> list[str]:
    """Direct-identifier columns of the mapping's source tables named anywhere in its SQL (also
    unqualified); complements ``privacy.pii_references``, which follows alias.column references.
    A column ``privacy.not_pii_columns`` clears is not one, whatever its name, unless
    ``privacy.pii_columns`` also lists it."""
    pii = pii_columns(state.profile, state.cfg.privacy)
    cleared = _cleared(state)
    texts = [f.expression for f in tm.fields] + [tm.where, tm.dedup_order] + [j.on for j in tm.joins]
    tokens = set().union(*(_tokens(t) for t in texts))
    hits: list[str] = []
    for ref in [tm.source.table] + [j.table for j in tm.joins]:
        table = staged_table(ref)
        if table is None:
            continue
        cols = set(pii.get(table.lower(), set()))
        cols |= {c.lower() for c in _columns_of(state.conn, state.schemas.src, table) if _pii_pattern(c, state)}
        hits += [f"{table}.{c}" for c in sorted(tokens & cols) if f"{table.lower()}.{c}" not in cleared]
    return hits


def _identifier_test(state: RepairState):
    """``(table, column) -> bool``: a direct identifier, as ``_pii_tokens`` judges one."""
    pii = pii_columns(state.profile, state.cfg.privacy)
    cleared = _cleared(state)

    def is_identifier(table: str, column: str) -> bool:
        return f"{table}.{column}" not in cleared and (column in pii.get(table, set()) or _pii_pattern(column, state))

    return is_identifier


_ID_MAP_KEYS = {
    ("person", "person_id"): "person id map (kind person_id)",
    ("visit_occurrence", "visit_occurrence_id"): "visit id map (kind visit_id)",
}


def mapping_issues(state: RepairState, tm: TableMapping) -> list[str]:
    """Why ``tm`` may not be applied (empty when it may); checked before compiling."""
    from ..design.validate import (SELECTS_BY_IDENTIFIERS, _staged_name, key_column_refs, key_grammar_issue,
                                   link_refusal, link_test, loading_view, selecting_view)

    issues: list[str] = []
    aliases = {tm.source.alias.lower(): tm.source.table, **{j.alias.lower(): j.table for j in tm.joins}}
    keys = []  # key fields inside the grammar: their columns are checked against the tables below
    for fm in tm.fields:
        issues += [f"{fm.target_field} expression {i}" for i in fragment_issues(fm.expression)]
        if fm.kind in ("person_id", "visit_id") and (fm.expression or "").strip():
            grammar = key_grammar_issue(fm.expression, aliases=aliases)
            if grammar:
                issues.append(f"{fm.target_field} {grammar}")
            else:
                keys.append(fm)
    issues += [f"where {i}" for i in fragment_issues(tm.where)]
    issues += [f"dedup_order {i}" for i in fragment_issues(tm.dedup_order)]
    if tm.dedup_order:
        from ..design.validate import dedup_order_issue, paren_problem

        problem = paren_problem(tm.dedup_order)
        if problem:
            issues.append(f"dedup_order has unbalanced parentheses ({problem}); it must be an ORDER BY list")
        volatile = dedup_order_issue(tm.dedup_order)
        if volatile:
            issues.append(volatile)
    for j in tm.joins:
        issues += [f"join {j.alias} condition {i}" for i in fragment_issues(j.on)]
    with _readonly(state.conn):
        for ref in [tm.source.table] + [j.table for j in tm.joins]:
            issue = _table_ref_issue(state, ref)
            if issue:
                issues.append(issue)
        columns: dict[str, dict[str, str]] = {}  # alias -> its table's columns, read once
        for fm in keys:  # a name that is not a column may be a whole row or a function in attribute notation
            for alias, column in key_column_refs(fm.expression):
                ref = aliases[(alias or "").lower()]
                if _staged_name(ref) is None:
                    issues.append(f"{fm.target_field} key column '{alias}.{column}' is not read from a source "
                                  "table: a key names a source record and reads only columns of the staged "
                                  "source tables")
                elif column not in columns.setdefault(ref, _ref_columns(state, ref)):
                    issues.append(f"{fm.target_field} key column '{alias}.{column}' is not a column of its table "
                                  "(a key reads columns, never a whole row or a function)")
        # as the validator judges it: a person or visit key resolved through the id maps may read an
        # identifier (a clinic's patient_no keys its patients), and a join may link two tables on one;
        # a value field, a filter, the dedup_order or another join condition may not
        loading = loading_view(tm)
        pii = list(dict.fromkeys(pii_references(loading, state.profile, state.cfg.privacy)
                                 + _pii_tokens(state, loading)))
        selecting = selecting_view(tm, link_test(state.link_columns))
        selecting_pii = list(dict.fromkeys(pii_references(selecting, state.profile, state.cfg.privacy)
                                           + _pii_tokens(state, selecting)))
    if pii:
        issues.append(
            f"loads direct-identifier (PII) column(s) {', '.join(pii)} into a CDM field; direct identifiers must never "
            "be loaded into the CDM (only a person_id or visit_id key may read one)"
        )
    if selecting_pii:
        issues.append(f"selects its rows by direct identifier column(s) {', '.join(selecting_pii)}; {SELECTS_BY_IDENTIFIERS}"
                      + link_refusal(tm, _identifier_test(state), state.link_columns, state.profile, cfg=state.cfg))
    target = tm.target_table.lower()
    for fm in tm.fields:
        name = fm.target_field.lower()
        id_map = _ID_MAP_KEYS.get((target, name))
        if fm.kind == "auto_id" and id_map:
            issues.append(f"{target}.{name} cannot be auto_id: it must come from the {id_map}")
        if name == "person_id" and fm.kind != "person_id":
            issues.append(f"{target}.person_id must use kind person_id (the person id map), not {fm.kind}")
    return issues


def identifier_issue(state: RepairState, tm: TableMapping) -> str | None:
    """Why ``tm`` may not be applied because of the direct identifiers its values read, or its
    filter, dedup order or join conditions test, as the database records the columns they read
    (``pii_reads``): it also finds the spellings ``mapping_issues`` cannot see in the text (a whole
    row, a quoted name). Run right after ``scope_issue``, before anything plans or counts the
    mapping; a mapping that cannot be checked is refused."""
    from ..design.validate import (SELECTS_BY_IDENTIFIERS, link_refusal, link_test, loaded_expressions,
                                   selecting_expressions)

    is_identifier = _identifier_test(state)
    profiled = [t.name for t in state.profile.tables] if state.profile else None
    try:
        pii = identifier_reads(state.conn, state.schemas, tm, loaded_expressions(tm), is_identifier, state.cfg,
                               profiled=profiled)
        selecting = identifier_reads(state.conn, state.schemas, tm, selecting_expressions(tm, link_test(state.link_columns)),
                                     is_identifier, state.cfg, profiled=profiled)
    except IdentifierCheckError as e:
        why = redact_error(str(e), known=state.known_identifiers())
        return (f"could not check which source columns its SQL reads ({why}); a mapping that may load a direct "
                "identifier, or select its rows by one, cannot be applied until the check can run")
    except psycopg.Error as e:  # raised only when the database could not run the check (pii_reads)
        raise _cannot_run(e) from e
    if pii:
        return (f"loads direct-identifier (PII) column(s) {', '.join(pii)} into a CDM field; direct identifiers must "
                "never be loaded into the CDM (only a person_id or visit_id key may read one)")
    if selecting:
        return (f"selects its rows by direct identifier column(s) {', '.join(selecting)}; {SELECTS_BY_IDENTIFIERS}"
                + link_refusal(tm, is_identifier, state.link_columns, state.profile, cfg=state.cfg))
    return None


def _cannot_run(e: psycopg.Error) -> CheckTimedOut | ToolStopped:
    """What a check raises for a database error that is not about its SQL; the model is told nothing,
    and only the error's type is named. A statement the database cancelled at its timeout
    (``QUERY_CANCELED``) took too long: the repair loop ends (:class:`CheckTimedOut`). Any other
    error means the database could not run the check: the run stops (``ToolStopped``). Every check of
    the repair other than the scope and identifier checks runs as the connection's role, so it tells an
    error about its SQL from the database's with ``about_the_sql(e, permission_is_sql=False)``: a
    refused permission there means the connection's grants are wrong, and stops the run."""
    if e.sqlstate == QUERY_CANCELED:
        return CheckTimedOut(type(e).__name__)
    return ToolStopped(f"the database could not run the check of this edit ({type(e).__name__}); this is not a "
                       "problem of the spec, and the repair stops")


def _database_stop(e: BaseException) -> BaseException:
    """The stop (``_cannot_run``, caused by ``e``) for a database error that is not about the SQL of a
    check run as the connection's role, which is every check of the repair but the scope and
    identifier checks (``about_the_sql(e, permission_is_sql=False)``: a refused permission is the
    connection's grants, not the SQL); ``e`` itself for any other error."""
    if isinstance(e, psycopg.Error) and not about_the_sql(e, permission_is_sql=False):
        stop = _cannot_run(e)
        stop.__cause__ = e
        return stop
    return e


def _raise_unless_about_the_sql(e: BaseException) -> None:
    """Raise the stop of a database error that is not about the SQL of a check run as the connection's
    role (``_database_stop``); return for an error about the SQL, and for any other error."""
    stop = _database_stop(e)
    if stop is not e:
        raise stop


def scope_issue(state: RepairState, tm: TableMapping) -> str | None:
    """Why ``tm`` may not be applied because its SQL reads or calls something outside the project,
    as the database records it (``pii_reads.mapping_scope``); a mapping that cannot be checked is
    refused. A database that could not run the check raises as ``_cannot_run`` decides."""
    try:
        mapping_scope(state.conn, state.schemas, tm, state.cfg)
    except SQLScopeError as e:
        reason = redact_error(e.detail, known=state.known_identifiers())
        return f"{SCOPE_REFUSED if e.refused else SQL_UNREADABLE}: {reason}"
    except psycopg.Error as e:  # raised only when the database could not run the check (pii_reads)
        raise _cannot_run(e) from e
    return None


def validate_mapping(
    tm: TableMapping,
    spec: ETLSpec,
    conn: psycopg.Connection,
    schemas: Schemas,
    cfg: ProjectConfig | None = None,
    old: TableMapping | None = None,
    known: set[str] | None = None,
    *,
    events: GuardEvents,
) -> str | None:
    """None if ``tm`` compiles and its INSERT EXPLAINs cleanly (under the build's session
    settings), else the error, with only the names in ``known`` (``known_identifiers``) and the
    CDM's kept in it. With ``old`` (the mapping ``tm`` replaces) the edit is also
    dry-run: a change that makes a required field whose NULL drops the row (a start date,
    year_of_birth, death_date) NULL for rows where it was not would drop those records, one that
    makes a record's visit key NULL would hide the records that lose their visit, and one that
    opens closed observation period episodes or closes open ones on their start date would change
    observation time, which the repair agent may not do (``drop_guard``; refused from
    ``privacy.min_cell_count`` records on, so fewer give the same answer as none; an edit it cannot
    judge is refused, and reported to ``events``). A mapping that does not compile or cannot be
    planned is reported to ``events`` (required) by the error's type (``PLAN_FAILED``, which stops the
    repair); a database that could not plan it raises as ``_cannot_run`` decides. This runs only after the agent run
    (``end_of_round``), never for an answer the model gets during it (``compile_issue`` with
    ``plan=False``)."""
    error = compile_issue(tm, spec, conn, schemas, cfg, known, plan=True, events=events)
    if error:
        return error
    return drop_guard(old, tm, spec, conn, schemas, cfg, events) if old is not None else None


def compile_issue(
    tm: TableMapping,
    spec: ETLSpec,
    conn: psycopg.Connection,
    schemas: Schemas,
    cfg: ProjectConfig | None,
    known: set[str] | None,
    *,
    plan: bool,
    events: GuardEvents | None = None,
) -> str | None:
    """None if ``tm`` compiles and its INSERT is valid, else the error (only the names in
    ``known`` and the CDM's kept). ``plan`` EXPLAINs it, after the agent run only, and needs
    ``events``: a mapping that the spec compiler refuses (``CompileError``) or that cannot be planned
    is reported there by the error's type (``PLAN_FAILED``, which ends the repair). Without ``plan`` it
    is only parsed and analysed (``_prepare``), which is what an answer during the agent run may
    depend on. Any other error of the compiler is raised. Either way, a database error of the check
    that is not about the SQL (``about_the_sql``) raises as ``_cannot_run`` decides; an error of its
    setup (``rollback_only``, the ETL helper functions, the session settings) is raised as it is, and
    its callers (``_refused_on_error``, the catch around ``end_of_round``) convert it the same way."""
    from ..cdm.ddl import create_etl_tables
    from ..etl.compiler import CompileError, compile_table

    if plan and events is None:
        raise TypeError("compile_issue(plan=True) needs events: a table that cannot be planned ends the repair")
    etl = cfg.etl if cfg is not None else None
    try:
        sql = compile_table(tm, spec, schemas, etl=etl)
    except CompileError as e:  # the compiler's own refusal; anything else it trips over is raised
        if plan:
            _report(events, "plan", tm.target_table, None, type(e).__name__, PLAN_FAILED)
        return f"does not compile: {e}"
    names = known or known_identifiers(None, schemas)
    statement = sql.rstrip().rstrip(";")
    with rollback_only(conn):
        create_etl_tables(conn, schemas)  # the INSERT calls the ETL helper functions
        apply_session(conn, cfg)
        if plan:
            try:
                execute(conn, "EXPLAIN\n" + statement)
            except psycopg.Error as e:
                _raise_unless_about_the_sql(e)
                _report(events, "plan", tm.target_table, None, type(e).__name__, PLAN_FAILED)
                return f"EXPLAIN failed: {redact_error(short_error(e), known=names)}"
            return None
        error = _prepare(conn, statement)
    return f"the SQL is not valid: {redact_error(short_error(error), known=names)}" if error is not None else None


def _prepare(conn: psycopg.Connection, sql: str) -> psycopg.Error | None:
    """Parse, analyse and rewrite ``sql`` without planning or running it (PREPARE, then DEALLOCATE: a
    prepared statement outlives the transaction): the error, or None. No row is read and the
    planner is never invoked. A statement with a query parameter ($1), which PREPARE accepts and
    the build cannot run, is refused as an undefined parameter. Only an error about the SQL
    (``about_the_sql``) is returned; any other database error raises as ``_cannot_run`` decides, and a
    prepared statement that cannot be read back raises ``RuntimeError`` (it is never taken for a
    statement that names something that is not there). Call it inside a transaction that is rolled
    back."""
    name = f"omop_agent_check_{uuid.uuid4().hex}"
    try:
        execute(conn, f"PREPARE {name} AS\n{sql}")
    except psycopg.Error as e:
        _raise_unless_about_the_sql(e)
        return e
    try:
        params = fetch_one(conn, "SELECT cardinality(parameter_types) AS n FROM pg_prepared_statements "
                                 "WHERE name = %s", [name])
        execute(conn, f"DEALLOCATE {name}")
    except psycopg.Error as e:  # our own statements: an error here is the database's, not the SQL's
        raise _cannot_run(e) from e
    if params is None:
        raise RuntimeError("the prepared statement of the validity check could not be read back")
    if params["n"]:
        return psycopg.errors.UndefinedParameter("the SQL holds a query parameter ($n), which spec SQL cannot have")
    return None


def repair_system(cfg: ProjectConfig | None = None) -> str:
    """``REPAIR_SYSTEM`` with the partial-date rule of this project (``cfg.etl.partial_dates``)."""
    if cfg is not None and cfg.etl.partial_dates == "reject":
        rule = ("is left NULL (etl.partial_dates: reject; birth and death dates follow THEMIS: the known year and "
                "month of birth are kept, a death date takes the last day of the known period)")
    else:
        rule = ("is completed by a fixed rule (a start date takes the first day, an end date the last, other dates "
                "the 15th; birth and death dates follow THEMIS)")
    return REPAIR_SYSTEM.replace("<PARTIAL_DATES>", rule)


def drop_guard(
    old: TableMapping, new: TableMapping, spec: ETLSpec, conn: psycopg.Connection, schemas: Schemas,
    cfg: ProjectConfig | None = None, events: GuardEvents | None = None,
) -> str | None:
    """Why the edit ``old`` -> ``new`` may not be applied because it would drop records, take their
    visit key away, or change which observation period episodes are open (None: it may). For each
    changed required field whose NULL drops the row, and each changed visit key of a record's visit
    link, the rows where it becomes NULL are counted (``etl.compiler.nulling_count_sql``; for an
    open end, the episodes it opens or closes, ``_open_end_issue``) under ``COUNT_TIMEOUT_MS``;
    when that count cannot be planned because the old value reads a name the new mapping does not
    have (a renamed or removed alias), the records of the two cannot be paired and the edit is
    refused with a fixed text (``_unpaired_issue``), whatever the data holds. An edit is refused
    only when it affects at least ``privacy.min_cell_count`` (k) records: fewer than k affected
    records give the same answer as none. An edit that drops fewer than k records is therefore
    applied: the build counts what it drops (etlRequiredFieldNull, etlRecordRetention), and a build after the
    repair that loads fewer rows is undone (``pipeline._BuildHistory``). A count that cannot be
    built or fails on what it computes refuses the edit with a fixed text (``_uncounted_issue``) and is
    reported to ``events`` by the error's type; one that failed while it ran (``COUNT_FAILED``) also
    stops the repair (``RepairState.guard_failed``). Every count runs before the first refusal is
    returned, so a count that fails is reported whatever the others find. A current mapping that does not compile, or
    whose plan names something that is not there, never loaded a record: the edit is not counted
    (``_never_loaded``), and that is reported to ``events``. (``spec`` differs from the spec the
    current mapping ran under only in the edited mapping, and compiling a mapping reads no other
    mapping of the spec into its INSERT.)
    It also refuses the opposite edit (``_filled_issue``): giving such a field a value of its own
    (a literal, a constant, the build date) for rows whose source has none, which brings back
    records the CDM convention leaves out with an invented value."""
    from ..etl.compiler import CompileError, nulling_count_sql

    table = new.target_table
    filled = _filled_issue(old, new, conn, schemas, cfg, events)
    if filled:
        return filled
    try:
        counts = nulling_count_sql(old, new, spec, schemas, etl=cfg.etl if cfg is not None else None,
                                   na_values=cfg.source.effective_na_values if cfg is not None else ())
    except CompileError as e:  # validate_mapping compiled the new mapping: refuse what cannot be counted
        _report(events, "counts", table, None, type(e).__name__, NOT_JUDGED)
        return _uncounted_issue(table)
    if not counts:
        return None
    if _never_loaded(old, spec, conn, schemas, cfg):
        if events is not None:
            events.guard_skipped("dropped records", table)
        return None
    k = cfg.privacy.min_cell_count if cfg is not None else PrivacyConfig().min_cell_count
    issues: list[str] = []  # every count runs, so that one that fails is reported whatever the others find
    for name, sql in counts.items():
        row, error = _guard_count(conn, schemas, cfg, sql.rows)
        if sql.what == "open":
            if row is None:
                _report(events, "open episodes", table, name, error, COUNT_FAILED)
                issues.append(_uncounted_issue(table, name))
                continue
            issue = _open_end_issue(row, table, name, k)
            if issue:
                issues.append(issue)
            continue
        guard = "visit key" if sql.what == "visit_key" else "dropped records"
        if row is not None:
            n = int(row["n"])
        else:
            planned, plan_error = _planned(conn, schemas, cfg, sql.rows)
            if planned is False:
                # the old value reads a name the new mapping does not have: the records of the two cannot
                # be paired, so the records it drops cannot be counted. Refused whatever the data holds.
                issues.append(_unpaired_issue(table, name))
                continue
            # it is valid (or that cannot be told): the count failed while it ran
            _report(events, guard, table, name, error, COUNT_FAILED, plan_error)
            issues.append(_uncounted_issue(table, name))
            continue
        if n >= k and sql.what == "visit_key":
            issues.append(
                f"it would take the visit key away from {n} rows of {table}: "
                f"{table}.{name} becomes NULL for them (their key is not NULL with the current mapping), "
                "which hides records that lose their visit instead of linking them. Keep the key: write it so that it "
                "gives the visit mapping's key (etlVisitLinkage counts the records whose key links to no visit of "
                "their person)"
            )
        elif n >= k:
            issues.append(
                f"it would drop {n} rows of {table}: the required field "
                f"{table}.{name} becomes NULL for them (it is not NULL with the current mapping), and a "
                "record without it cannot be loaded. Keep the rows: fix the expression so it still gives a value "
                "for them"
            )
    return issues[0] if issues else None


def _report(events: GuardEvents | None, guard: str, table: str, name: str | None, error: str | None,
            cause: str, plan_error: str | None = None) -> None:
    """Tell ``events`` that ``guard`` could not judge an edit: the error's type only, and why."""
    if events is not None:
        events.guard_failed(guard, table, name, error or "unknown", cause, plan_error)


def _uncounted_issue(table: str, name: str | None = None) -> str:
    """The fixed refusal of ``drop_guard`` when a count cannot be built or fails on what it computes:
    no error text, no count, the same whatever the edit changes."""
    field = f"{table}.{name}" if name else f"the required fields of {table}"
    return (
        f"the dry run could not count the records this edit changes in {field} (a count could not be built "
        "or failed), so the edit is refused. Write the expression so that it is quick to evaluate on every row, "
        "or leave it for a person to decide"
    )


def _unbuilt_count_issue(table: str, name: str | None = None) -> str:
    """The fixed refusal, during the agent run, of an edit whose dry-run count after the run cannot be
    built, or whose count SQL the database does not accept (``_count_plan_issue``): no count ran, and
    the text is the same whatever the edit changes."""
    field = f"{table}.{name}" if name else f"the required fields of {table}"
    return (
        f"the dry run after you finish could not build or validate the count of the records this edit changes "
        f"in {field}, so the edit is refused. Keep the current expression's form for that field, or leave it for a "
        "person to decide"
    )


def _unpaired_issue(table: str, name: str) -> str:
    """The fixed refusal of ``drop_guard`` when the current value does not fit the new mapping's
    sources (a renamed or removed alias), so the records of the two cannot be paired and what the
    edit drops cannot be counted. Decided while planning, without reading a record."""
    return (
        f"the dry run cannot count the records this edit changes in {table}.{name}: the current expression "
        "reads a name the new mapping does not have (an alias renamed or removed), so the records of the two "
        "cannot be paired. Keep the current aliases and joins in the same edit, or leave it for a person to "
        "decide"
    )


def _never_loaded(
    old: TableMapping, spec: ETLSpec, conn: psycopg.Connection, schemas: Schemas, cfg: ProjectConfig | None,
) -> bool:
    """Whether the current mapping cannot run (it does not compile, or its INSERT names a table,
    column, function or schema that is not there), so its build step loaded no record and an edit
    can drop none. Decided from its SQL alone (``_plans``: never planned or executed); an error of
    the dry run's setup is raised."""
    from ..etl.compiler import CompileError, compile_table

    try:
        sql = compile_table(old, spec, schemas, etl=cfg.etl if cfg is not None else None)
    except CompileError:
        return True
    return _plans(conn, schemas, cfg, sql.rstrip().rstrip(";")) is False


# SQLSTATEs of a name that is not there: undefined table, column, function, parameter and object,
# an ambiguous column (a join added beside an unqualified column), and an unknown schema
NOT_THERE = frozenset({"42P01", "42703", "42883", "42P02", "42704", "42702", "3F000"})


def _planned(
    conn: psycopg.Connection, schemas: Schemas, cfg: ProjectConfig | None, sql: str,
) -> tuple[bool | None, str | None]:
    """``_plans`` for a count that failed while it ran, and the type of the error that kept the plan
    from being told: an error about the SQL, or a bug, means it cannot be told (None), so the outcome
    stays a count that could not run. A database that cannot check the SQL or set up the check raises
    as ``_cannot_run`` decides."""
    try:
        return _plans(conn, schemas, cfg, sql), None
    except AgentStopped:  # the database could not check the SQL (``_prepare``): that stops the run
        raise
    except Exception as e:  # noqa: BLE001 - after a failed count, anything that cannot tell the plan stops the repair
        _raise_unless_about_the_sql(e)  # the dry run's setup (``_dry_run``) could not be done
        _log_last_resort(logging.WARNING, "repair dry run: the plan of a failed count could not be told (%s)",
                         type(e).__name__)
        return None, type(e).__name__


def _plans(conn: psycopg.Connection, schemas: Schemas, cfg: ProjectConfig | None, sql: str) -> bool | None:
    """Whether ``sql`` is valid as written (``_prepare``: parsed and analysed, never planned or
    run). False when it names something that is not there (``NOT_THERE``), None when the database
    refuses it otherwise. A database that could not check it raises as ``_cannot_run`` decides, and an error of
    the dry run's setup is raised, not judged (its caller tells the database's from a bug)."""
    with _dry_run(conn, schemas, cfg):
        error = _prepare(conn, sql)
    if error is None:
        return True
    return False if error.sqlstate in NOT_THERE else None


def _filled_issue(
    old: TableMapping, new: TableMapping, conn: psycopg.Connection, schemas: Schemas, cfg: ProjectConfig | None,
    events: GuardEvents | None = None,
) -> str | None:
    """Why an edit may not give a required field whose NULL drops the row (year_of_birth, a start
    date, death_date) a value of its own: with every source column NULL the new expression still
    gives one (``etl.compiler.filled_without_source_sql``: a COALESCE onto 1900, a constant, the
    build date) and the old one did not. Such rows are left out by the CDM convention; a value the
    source does not hold would bring them back (people with an invented birth year, deaths with an
    invented date). It is decided without reading a record (``_filled``); when it cannot be (the
    expression reads any table, or its probe cannot be built or fails on what it computes) the edit
    is refused with a fixed text (``_unjudged_issue``), which tells nothing about the data, and a
    failure is reported to ``events`` by the error's type. The current expression is run only when
    the current mapping passes the scope check the new mapping gets (``mapping_scope``); otherwise
    its value cannot be judged either. Such a refusal does not stop the repair: its probe reads no
    table row. A database that cannot run the probe raises as ``_cannot_run`` decides."""
    from ..etl.compiler import CompileError, filled_without_source_sql

    table = new.target_table
    try:
        queries = filled_without_source_sql(old, new, schemas, etl=cfg.etl if cfg is not None else None)
    except CompileError as e:  # validate_mapping compiled it already: refuse what cannot be judged
        _report(events, "value of its own", table, None, type(e).__name__, NOT_JUDGED)
        return _unjudged_issue(table)
    scoped: bool | None = None  # whether the current mapping passes the scope check, once asked

    def old_in_scope() -> bool:
        nonlocal scoped
        if scoped is None:
            scoped = _in_scope(old, conn, schemas, cfg)
        return scoped

    for name, (new_sql, old_sql) in queries.items():
        def failed(error: str, name: str = name) -> None:
            _report(events, "value of its own", table, name, error, NOT_JUDGED)

        now = _filled(conn, schemas, cfg, new_sql, failed)
        if now is None:
            return _unjudged_issue(table, name)
        if not now:
            continue
        if old_sql is None:
            was: bool | None = False
        elif old_in_scope():
            was = _filled(conn, schemas, cfg, old_sql, failed)
        else:  # the current expression is not run: what it would give cannot be judged
            was = None
        if was is None:
            return _unjudged_issue(table, name)
        if was:
            continue  # the old expression gave such rows a value too
        return (
            f"it would give {table}.{name} a value of its own for rows whose source has none (the new "
            "expression is not NULL when every source column is NULL: a literal, a constant or the build date). A "
            f"record without {name} is left out by the CDM convention and counted (etlRequiredFieldNull); a value "
            "the source does not hold would bring it back with an invented value, which changes who or what exists "
            "in the CDM. Read the value from the source (another column, another layout), or leave it for a person "
            "to decide"
        )
    return None


def _in_scope(tm: TableMapping, conn: psycopg.Connection, schemas: Schemas, cfg: ProjectConfig | None) -> bool:
    """Whether ``tm`` passes the scope check (``pii_reads.mapping_scope``) that an edited mapping gets
    (``scope_issue``): a mapping refused for its scope, or whose SQL the check cannot read, is not.
    A database that cannot run the check raises as ``_cannot_run`` decides."""
    try:
        mapping_scope(conn, schemas, tm, cfg)
    except SQLScopeError:
        return False
    except psycopg.Error as e:  # raised only when the database could not run the check (pii_reads)
        raise _cannot_run(e) from e
    return True


def _unjudged_issue(table: str, name: str | None = None) -> str:
    """The fixed refusal of ``_filled_issue`` when it cannot decide: no error text, no count."""
    field = f"{table}.{name}" if name else f"a required field of {table} whose NULL drops the record"
    return (
        f"the dry run cannot judge whether the new or the current expression of {field} gives a value when the "
        "source has none, without reading records (it reads a table, or it could not be evaluated on a row whose "
        "source columns are all NULL). A record without such a value is left out by the CDM convention; write the "
        "expression from the row's own source columns, or leave it for a person to decide"
    )


def _filled(
    conn: psycopg.Connection, schemas: Schemas, cfg: ProjectConfig | None, sql: str,
    failed: Callable[[str], None] | None = None,
) -> bool | None:
    """Whether a probe of ``filled_without_source_sql`` gives a value, read without reading a table
    row: a probe that reads any table (a subquery), or that fails on what it computes (an error
    about its SQL), is None (cannot be judged); a failure's type is passed to ``failed``. A database
    that cancels it at ``COUNT_TIMEOUT_MS`` ends the repair loop (``CheckTimedOut``); one that cannot
    run it or set it up otherwise (the connection is lost, the connection's role lacks a grant) stops
    the run (``ToolStopped``)."""
    from ..pii_reads import relations_read

    try:
        with _dry_run(conn, schemas, cfg):
            if relations_read(conn, sql):
                return None
            execute(conn, "SET LOCAL transaction_read_only = on")
            row = fetch_one(conn, sql)
    except (psycopg.Error, IdentifierCheckError) as e:
        _raise_unless_about_the_sql(e)
        if failed is not None:
            failed(type(e).__name__)
        return None
    return None if row is None or row.get("filled") is None else bool(row["filled"])


def _open_end_issue(row: dict, table: str, name: str, k: int) -> str | None:
    """Why an edit of an open end (``etl.compiler.nulling_count_sql``, what 'open') changes which
    episodes are open: it opens at least k episodes with real exit dates (the episodes it opens,
    less those that share one placeholder exit date, the most common one when at least k share it),
    or closes at least k open ones on their start date. Fewer than k give the same answer as none,
    as ``count_records`` tells them."""
    opened, shared, closed = int(row.get("n") or 0), int(row.get("v") or 0), int(row.get("m") or 0)
    real = opened - (shared if shared >= k else 0)
    if real >= k:
        return (
            f"it would turn {opened} closed episodes of {table} into open ones that run to the "
            f"release date (or death): {table}.{name} becomes NULL for them where the current mapping reads an exit "
            "date. Keep the exit dates: an episode that ends before it starts is dropped and counted "
            "(etlObservationPeriodMerge), so fix how its dates are read, or leave it for a person to decide. (A "
            f"placeholder exit date, one value shared by at least {k} such episodes, may become NULL.)"
        )
    if closed >= k:
        return (
            f"it would close {closed} open episodes of {table} on their start date: {table}.{name} "
            "gets the start date where the current mapping has no exit date. Leave the end NULL for open episodes: "
            "the build ends them at the release date or at death"
        )
    return None


@contextmanager
def _dry_run(conn: psycopg.Connection, schemas: Schemas, cfg: ProjectConfig | None) -> Iterator[None]:
    """A transaction for one dry-run statement, rolled back, under ``COUNT_TIMEOUT_MS`` and the
    build's session settings, with the ETL helper functions the build's SQL calls."""
    from ..cdm.ddl import create_etl_tables

    with rollback_only(conn, COUNT_TIMEOUT_MS):
        create_etl_tables(conn, schemas)
        apply_session(conn, cfg)
        yield


def _guard_count(
    conn: psycopg.Connection, schemas: Schemas, cfg: ProjectConfig | None, sql: str,
) -> tuple[dict | None, str | None]:
    """One read-only count of ``drop_guard`` under ``COUNT_TIMEOUT_MS``: (its row, None), or (None,
    the error's type) when it failed on what it computes (an error about its SQL). One the database
    cancels at that timeout ends the repair loop (``CheckTimedOut``); a database that cannot run it
    otherwise (the connection is lost, the connection's role lacks a grant) stops the run
    (``ToolStopped``)."""
    try:
        with _dry_run(conn, schemas, cfg):
            execute(conn, "SET LOCAL transaction_read_only = on")
            row = fetch_one(conn, sql)
    except psycopg.Error as e:
        _raise_unless_about_the_sql(e)
        return None, type(e).__name__
    return (dict(row), None) if row else (None, "no row")


def _norm_sql(text: str | None) -> str:
    return " ".join((text or "").split()).lower()


def data_loss_issues(old: TableMapping | None, new: TableMapping) -> list[str]:
    """Edits that can only remove records or data, which the repair agent may not make: a new or
    changed filter, a new or changed inner join, a different source table, or a populated field
    turned to NULL. (An added mapping may filter: it adds records, for example the visits of a
    clinic not loaded yet. It must not route records by the domain of their concept: the build
    moves them itself, so such a mapping loads them twice, see ``routing_issues``.)"""
    if old is None:
        return []
    out: list[str] = []
    if old.source.table.lower() != new.source.table.lower():
        out.append(f"it changes the source table ({old.source.table} → {new.source.table})")
    if new.where and _norm_sql(new.where) != _norm_sql(old.where):
        out.append(f"it {'changes' if old.where else 'adds'} the filter (where: {new.where})")
    old_joins = {j.alias.lower(): j for j in old.joins}
    for j in new.joins:
        before = old_joins.get(j.alias.lower())
        if j.join_type == "inner" and (
            before is None
            or before.join_type != "inner"
            or _norm_sql(before.on) != _norm_sql(j.on)
            or before.table.lower() != j.table.lower()
        ):
            out.append(f"it adds or changes an inner join ({j.table} {j.alias} on {j.on})")
    old_fields = {f.target_field: f for f in old.fields}
    for f in new.fields:
        before = old_fields.get(f.target_field)
        if f.kind == "null" and before is not None and before.kind != "null":
            out.append(f"it blanks {new.target_table}.{f.target_field} (was {before.kind})")
    for name, before in old_fields.items():
        if before.kind != "null" and name not in {f.target_field for f in new.fields}:
            out.append(f"it removes the mapping of {new.target_table}.{name}")
    return out


def routing_issues(old: TableMapping | None, new: TableMapping, spec: ETLSpec, new_spec: ETLSpec) -> list[str]:
    """Edits that route records by the domain of their concept by hand while the build routes them
    (``ETLSpec.route_by_domain``), which load records twice: a filter on the domain of
    {vocab}.concept that the mapping did not have (``etl.routing.hand_routing_issue``), or a new
    or retargeted mapping that reads the same codes from the same rows of a source table as one
    into another event table (``etl.routing.shared_codes``). The pairs are compared by source and
    target tables, so an edit of mappings that were already a pair (the same fix made to both) is
    not refused."""
    from ..etl.routing import hand_routing_issue, shared_codes, source_table_pairs

    out: list[str] = []
    issue = hand_routing_issue(new, new_spec)
    if issue and (old is None or hand_routing_issue(old, spec) is None):
        out.append(f"{new.target_table}: {issue}")
    before = source_table_pairs(spec)
    out += [p.message for p in shared_codes(new_spec) if p.key not in before]
    return out


def era_issues(spec: ETLSpec, new: TableMapping, old: TableMapping | None = None) -> list[str]:
    """A new mapping into an era table while the build derives eras (``ETLSpec.derive_eras``): it
    would replace the OHDSI era step (``etl.compiler.derived_era_tables``), or load the eras of an
    era table that the spec's own SQL loads a second time; either is for a person to decide. An
    edit of a mapping the spec already has into an era table (``old``: it replaced the step
    before) is allowed like any other."""
    from ..cdm.spec import DERIVED_ERAS
    from ..etl.compiler import derived_era_tables, spec_era_tables

    t = new.target_table.lower()
    if not spec.derive_eras or t not in DERIVED_ERAS or (old is not None and old.target_table.lower() == t):
        return []
    source = DERIVED_ERAS[t]
    if t in derived_era_tables(spec):
        return [f"the build derives {t} from {source} with the OHDSI era logic (derive_eras), and a mapping into {t} "
                f"would replace it: fix the {source} records (their concepts and dates) instead"]
    if t in spec_era_tables(spec):
        return [f"the spec's own SQL already loads {t}, and a new mapping into it would load its eras twice: fix the "
                f"{source} records instead"]
    return [f"the build derives {t} from the {source} records (derive_eras), and the spec loads none: load the "
            f"{source} records instead of mapping into {t}"]


def observation_period_end_issues(old: TableMapping | None, new: TableMapping) -> list[str]:
    """An edit of observation_period_end_date that closes the episodes the source leaves open, or
    opens those it closes (``design.validate.observation_period_end_issue``: a fallback onto the start
    date, a date literal or the build date, a constant, or a NULL that depends on the start date),
    which the repair agent may not make: it would change observation time to make a check pass. An
    end the edit leaves as it was is not judged again (it was approved with the spec)."""
    if new.target_table.lower() != "observation_period":
        return []
    from ..design.validate import observation_period_end_issue

    def end(tm: TableMapping | None) -> tuple[str, str] | None:
        fm = next((f for f in tm.fields if f.target_field == "observation_period_end_date"), None) if tm else None
        return (fm.kind, _norm_sql(fm.expression)) if fm is not None else None

    if old is not None and end(old) == end(new):
        return []
    issue = observation_period_end_issue(new)
    return [f"observation_period.observation_period_end_date: {issue}"] if issue else []


# Tables whose rows decide who exists in the CDM (people, visits, deaths).
IDENTITY_TABLES = ("person", "visit_occurrence", "death")
_KEY_FIELDS = {"person": ("person_id", "person_id"), "visit_occurrence": ("visit_occurrence_id", "visit_id")}


def identity_issues(old: TableMapping | None, new: TableMapping, *, old_runs: bool = True) -> list[str]:
    """Edits that change who exists in the CDM or whose records are whose, which only a person may
    decide: a changed person_id expression (in any table: it re-attributes records), a changed key
    of person or visit_occurrence, a new mapping into person, visit_occurrence or death, and a
    removed or changed filter of those tables (a new or changed filter is also data loss). When
    the old mapping cannot run at all (``old_runs`` False: it does not compile or names something
    that is not there, ``_never_loaded``, e.g. a misspelled key column), it never loaded a record, so its keys may be fixed."""
    target = new.target_table.lower()
    if old is None:
        if target in IDENTITY_TABLES:
            return [f"it adds a mapping into {target}, which decides who (or which visits and deaths) exist in "
                    "the CDM"]
        return []
    out: list[str] = []
    before = {f.target_field: f for f in old.fields}
    after = {f.target_field: f for f in new.fields}
    key_field, key_kind = _KEY_FIELDS.get(target, (None, None))
    for name in sorted(set(before) | set(after)) if old_runs else []:
        a, b = before.get(name), after.get(name)
        ids = {f.kind for f in (a, b) if f is not None} & {"person_id", "visit_id"}
        if "person_id" not in ids and not (name == key_field and key_kind in ids):
            continue
        if a is None or b is None or (a.kind, _norm_sql(a.expression)) != (b.kind, _norm_sql(b.expression)):
            what = "the key" if name == key_field else "the person key"
            out.append(f"it changes {what} of {target}.{name} ({_fm_text(a)} → {_fm_text(b)}), which re-attributes "
                       "records or changes who exists in the CDM")
    if target in IDENTITY_TABLES and old.where and _norm_sql(old.where) != _norm_sql(new.where):
        out.append(f"it {'changes' if new.where else 'removes'} the filter of {target} (where: {old.where})")
    return out


def _apply(
    state: RepairState,
    pos: int | None,
    new_tm: TableMapping,
    *,
    target_field: str | None,
    change: str,
    rationale: str,
    seen: TableMapping,
    told: str,
) -> str:
    """Check an edit and make it. ``seen`` and ``told`` are ``new_tm`` and ``change`` as the model wrote them:
    the checks that compare texts compare what it was shown, and its answer names no constant withheld from it."""
    old_tm = state.spec.table_mappings[pos] if pos is not None else None
    old_seen = state.shown.table_mappings[pos] if pos is not None else None
    eras = era_issues(state.shown, seen, old_seen)
    if eras:
        return ("REJECTED: " + "; ".join(eras) + ". Describe the change you would make in your summary, for a person "
                "to decide.")
    loss = data_loss_issues(old_seen, seen)
    if loss:
        return (
            "REJECTED: " + "; ".join(loss) + ". The repair agent may not remove records or data to make a check "
            "pass. If records really should be excluded, leave the spec as it is and explain why in your summary, "
            "for a person to decide."
        )
    periods = observation_period_end_issues(old_seen, seen)
    if periods:
        return (
            "REJECTED: " + "; ".join(periods) + ". The repair agent may not change how long people are observed to "
            "make a check pass. If the exit dates are read wrongly, fix how they are read; otherwise leave the spec as "
            "it is and explain in your summary, for a person to decide."
        )
    if pos is None:
        from ..etl.routing import same_table_twin

        twin = same_table_twin(state.shown, seen)
        if twin is not None:
            index = sum(1 for tm in state.spec.table_mappings[:twin]
                        if tm.target_table.lower() == new_tm.target_table.lower())  # its mapping_index
            return (
                f"REJECTED: {new_tm.target_table} mapping #{index} already reads the same codes from "
                f"{new_tm.source.table}: a source row both mappings select would be loaded twice (no check counts "
                "records loaded twice). Change that mapping instead (with update_field_mapping, e.g. a CASE "
                "expression for the rows that need another value), or describe the change in your summary, for a "
                "person to decide."
            )
    mappings = list(state.spec.table_mappings)
    if pos is None:
        mappings.append(new_tm)
    else:
        mappings[pos] = new_tm
    new_spec = state.spec.model_copy(update={"table_mappings": mappings}, deep=True)
    seen_mappings = list(state.shown.table_mappings)
    if pos is None:
        seen_mappings.append(seen)
    else:
        seen_mappings[pos] = seen
    new_shown = state.shown.model_copy(update={"table_mappings": seen_mappings}, deep=True)
    routed = routing_issues(old_seen, seen, state.shown, new_shown)
    if routed:
        return (
            "REJECTED: " + "; ".join(routed) + ". The build moves every record to the table of its concept's domain "
            "itself. Leave the mappings as they are; fix a wrong concept in its lookup."
        )
    issues = mapping_issues(state, new_tm)
    if issues:
        return "REJECTED: " + state.masks.hide("; ".join(issues))
    # before anything prepares the new SQL: what is told to the model during the run is decided
    # from the spec, the catalog and the model's own input, never from a record
    error = scope_issue(state, new_tm) or identifier_issue(state, new_tm)
    if error:
        return f"REJECTED: {state.masks.hide(error)}"
    identity = identity_issues(old_seen, seen)
    if identity and old_tm is not None and _never_loaded(old_tm, state.spec, state.conn, state.schemas, state.cfg):
        identity = identity_issues(old_seen, seen, old_runs=False)  # it never loaded a record
        state.guard_skipped("identity", old_tm.target_table)
    if identity:
        return (
            "REJECTED: " + "; ".join(identity) + ". Who exists in the CDM, and whose records are whose, is decided "
            "by people: leave the spec as it is and describe the change you would make in your summary, for a "
            "person to decide."
        )
    # only checks that read no record and invoke no planner answer the model during its run; the
    # plan and the dry-run counts run once after it (``end_of_round``)
    error = compile_issue(new_tm, new_spec, state.conn, state.schemas, state.cfg, state.known_identifiers(), plan=False)
    if error is None and old_tm is not None:
        error = (_filled_issue(old_tm, new_tm, state.conn, state.schemas, state.cfg, state)
                 or _count_plan_issue(old_tm, new_tm, new_spec, state.conn, state.schemas, state.cfg, state))
    if state.stopped:  # a defence: a check made during the run stops the repair by raising, never by returning
        raise RepairStopped()
    if error:
        return f"REJECTED: {state.masks.hide(error)}"
    # the answer and the record are made first, and the edit is applied last: a failure before that
    # point leaves the spec and the round's edits as they were, as the refusal on error says
    start = state.start_spec.table_mappings if state.start_spec is not None else []
    first = start[pos] if pos is not None and pos < len(start) else None  # this mapping at the start of the round
    answer = (
        f"OK: {new_tm.target_table}{'.' + target_field if target_field else ''} updated ({told}). "
        "It passed the checks that read no record, and the table's SQL is valid; after you finish, the dry run plans "
        "each table you changed, and runtime errors (e.g. NOT NULL violations) show up when the ETL is rebuilt. "
        + (COUNTED_EDIT if _counted(first, new_tm, new_spec, state.schemas, state.cfg) else UNCOUNTED_EDIT)
        + " " + ROUND_RULE
    )
    action = RepairAction(
        iteration=state.iteration,
        target_table=new_tm.target_table,
        target_field=target_field,
        change=change,
        rationale=rationale,
        trigger=state.trigger_for(new_tm.target_table),
    )
    state.spec, state.shown = new_spec, new_shown
    state.actions.append(action)
    return answer


# What an accepted edit is told: whether the dry run counts it after the agent run (decided from the
# edit alone), the rule that one refusal after the run (a count, or the checks that read no record,
# rerun over the round) drops every edit of the round, and that a table it cannot plan ends the repair.
COUNTED_EDIT = ("This edit is counted: after you finish, the dry run counts the records it changes (a required field "
                "whose NULL drops the record, a visit key or an open end).")
UNCOUNTED_EDIT = "This edit is not counted by the dry run after you finish."
ROUND_RULE = ("If the dry run after you finish refuses any edit of this round (a counted edit, or edits that "
              "together fail a check), every edit of this round is dropped and the spec stays as it was; to keep "
              "other edits, make a counted edit in a round of its own. If it cannot compile or plan a table you "
              "changed, every edit of this round is dropped and the repair ends.")


def _counted(
    first: TableMapping | None, new: TableMapping, spec: ETLSpec, schemas: Schemas, cfg: ProjectConfig,
) -> bool:
    """Whether ``end_of_round`` counts records for the change of ``first`` (the mapping at the start
    of the round; None for an added one, which is not counted) into ``new``: a pure function of the
    two mappings, read without the database. One whose counts cannot be built is counted (it is
    refused after the run)."""
    from ..etl.compiler import CompileError, filled_without_source_sql, nulling_count_sql

    if first is None:
        return False
    try:
        return bool(nulling_count_sql(first, new, spec, schemas, etl=cfg.etl, na_values=cfg.source.effective_na_values)
                    or filled_without_source_sql(first, new, schemas, etl=cfg.etl))
    except CompileError:
        return True


def _count_plan_issue(
    old: TableMapping, new: TableMapping, spec: ETLSpec, conn: psycopg.Connection, schemas: Schemas,
    cfg: ProjectConfig | None, events: GuardEvents | None = None,
) -> str | None:
    """Why the dry run after the agent run could not count the edit ``old`` -> ``new``, decided
    without reading a record or invoking the planner: its counts cannot be built (``_unbuilt_count_issue``),
    or one is not valid as written (``_prepare``) because the old value reads a name the new mapping
    does not have (``_unpaired_issue``) or for another reason (``_unbuilt_count_issue``). A current
    mapping that never loaded a record (``_never_loaded``) is not counted, as in ``drop_guard``."""
    from ..etl.compiler import CompileError, nulling_count_sql

    table = new.target_table
    try:
        counts = nulling_count_sql(old, new, spec, schemas, etl=cfg.etl if cfg is not None else None,
                                   na_values=cfg.source.effective_na_values if cfg is not None else ())
    except CompileError as e:
        _report(events, "counts", table, None, type(e).__name__, NOT_JUDGED)
        return _unbuilt_count_issue(table)
    if not counts or _never_loaded(old, spec, conn, schemas, cfg):
        return None
    for name, sql in counts.items():
        with _dry_run(conn, schemas, cfg):
            error = _prepare(conn, sql.rows)
        if error is None:
            continue
        if error.sqlstate in NOT_THERE:
            return _unpaired_issue(table, name)
        _report(events, "counts", table, name, type(error).__name__, NOT_JUDGED)
        return _unbuilt_count_issue(table, name)
    return None


def end_of_round(state: RepairState, start: ETLSpec) -> list[tuple[str, str]]:
    """After the agent run: for every mapping position whose logic changed between ``start`` (the
    spec at the start of the round) and ``state.spec``, the checks that read no record again from
    start to final (an added mapping: from nothing), then the EXPLAIN of the final INSERT and the
    dry-run counts (``validate_mapping`` with ``old``). Returns (table, check) for each mapping that
    is refused: empty when every edit may be kept. A position refused by a check that reads no
    record is not planned or counted; every other position is, so a count that fails or a table that
    cannot be compiled or planned (either sets ``state.stopped``) is found whatever the others find.
    Names only: the refusals' texts, which hold counts, are neither returned nor told to the model."""
    from ..etl.routing import same_table_twin

    final = state.spec
    conn, schemas, cfg = state.conn, state.schemas, state.cfg
    refused: list[tuple[str, str]] = []
    for i, new in enumerate(final.table_mappings):
        old = start.table_mappings[i] if i < len(start.table_mappings) else None
        if old is not None and _same_mapping_logic(old, new):
            continue
        others = final.model_copy(update={"table_mappings": [tm for j, tm in enumerate(final.table_mappings)
                                                               if j != i]})
        free = (era_issues(start, new, old) + data_loss_issues(old, new) + observation_period_end_issues(old, new)
                + routing_issues(old, new, start, final))
        if old is None and same_table_twin(others, new) is not None:
            free.append("twin")
        identity = identity_issues(old, new)
        if identity and old is not None and _never_loaded(old, start, conn, schemas, cfg):
            identity = identity_issues(old, new, old_runs=False)
        if free or identity:
            refused.append((new.target_table, "checks"))
            continue
        if validate_mapping(new, final, conn, schemas, cfg, old=old, known=state.known_identifiers(), events=state):
            refused.append((new.target_table, "dry run"))
    return refused


# --------------------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------------------


def build_repair_tools(state: RepairState) -> list[AgentTool]:
    """The repair agent's tools, bound to ``state`` (spec edits are applied to ``state.spec``)."""

    def get_table_mapping(inp: GetTableMappingInput) -> str:
        pos, n = _locate(state.spec, inp.target_table, inp.mapping_index)
        if pos is None:
            return (
                f"ERROR: no mapping #{inp.mapping_index} for {inp.target_table} (it has {n}). "
                f"Mapped tables: {_mapped_tables(state.spec)}"
            )
        tm = state.shown.table_mappings[pos]
        text = f"# TableMapping {tm.target_table} #{inp.mapping_index} ({n} mapping(s) feed this table)\n{_yaml(tm)}"
        from ..etl.compiler import CompileError, compile_table

        try:
            text += "\n-- compiled SQL\n" + compile_table(tm, state.shown, state.schemas, etl=state.cfg.etl)
        except CompileError as e:  # the compiler's own refusal; anything else is a bug (``_refused_on_error``)
            text += f"\n-- the mapping does not compile: {e}"
        return text

    def get_cdm_table(inp: GetCdmTableInput) -> str:
        try:
            return load_cdm_spec().describe(inp.table)
        except KeyError as e:
            return f"ERROR: {e.args[0] if e.args else e}"

    def get_source_profile(inp: GetSourceProfileInput) -> str:
        if state.profile is None:
            return "profile not available"
        if state.profile.table(inp.table) is None:
            names = ", ".join(t.name for t in state.profile.tables)
            return f"ERROR: no source table named {inp.table!r}. Profiled tables: {names}"
        return profile_prompt_text(state.profile, state.cfg.privacy, tables=[inp.table], link_columns=state.link_columns)

    def count(inp: CountRecordsInput) -> str:
        return count_records(state, inp)

    def update_field_mapping(inp: UpdateFieldMappingInput) -> str:
        pos, n = _locate(state.spec, inp.target_table, inp.mapping_index)
        if pos is None:
            return (
                f"REJECTED: no mapping #{inp.mapping_index} for {inp.target_table} (it has {n}); use "
                f"replace_table_mapping to add one. Mapped tables: {_mapped_tables(state.spec)}"
            )
        old_tm = state.spec.table_mappings[pos]
        target_field = inp.target_field.strip().lower()
        cdm = load_cdm_spec()
        if cdm.has_table(old_tm.target_table) and cdm.table(old_tm.target_table).field(target_field) is None:
            return f"REJECTED: {old_tm.target_table} has no field {target_field!r}"
        # ``seen``: the mapping as the model sees it. What it is told is decided by that one, so a constant
        # it guessed is not confirmed by an answer that it changed nothing
        seen_tm = state.shown.table_mappings[pos]
        seen_fm = FieldMapping(
            target_field=target_field,
            kind=inp.kind,
            expression=inp.expression,
            vocabulary=inp.vocabulary,
            target_domain=inp.target_domain,
            concept_role=inp.concept_role,
            rationale=inp.rationale,
        )
        old_seen = next((f for f in seen_tm.fields if f.target_field == target_field), None)
        if old_seen is not None and _same_logic(old_seen, seen_fm):
            return (
                f"UNCHANGED: {old_tm.target_table}.{target_field} already maps as {_fm_text(old_seen)}; nothing to "
                "apply (no repair recorded)."
            )

        def put(tm: TableMapping, new: FieldMapping) -> TableMapping:
            fields = [new if f.target_field == target_field else f for f in tm.fields]
            return tm.model_copy(update={"fields": fields if any(f is new for f in fields) else [*fields, new]})

        try:
            restored = state.masks.restore_in(put(seen_tm, seen_fm), [state.start_shown, state.shown])
            new_fm = next(f for f in restored.fields if f.target_field == target_field)
        except ValueError as e:
            return f"REJECTED: {e}"
        old_fm = next((f for f in old_tm.fields if f.target_field == target_field), None)
        return _apply(state, pos, put(old_tm, new_fm), target_field=target_field,
                      change=f"{_fm_text(old_fm)} → {_fm_text(new_fm)}", rationale=inp.rationale,
                      seen=put(seen_tm, seen_fm), told=f"{_fm_text(old_seen)} → {_fm_text(seen_fm)}")

    def replace_table_mapping(inp: ReplaceTableMappingInput) -> str:
        try:
            data = yaml.safe_load(inp.mapping_yaml)
        except yaml.YAMLError as e:
            return f"REJECTED: invalid YAML: {e}"
        if isinstance(data, list) and len(data) == 1:
            data = data[0]
        if not isinstance(data, dict):
            return "REJECTED: mapping_yaml must be one TableMapping written as a YAML mapping"
        data.setdefault("target_table", inp.target_table)
        if str(data["target_table"]).lower() != inp.target_table.lower():
            return f"REJECTED: mapping_yaml is for {data['target_table']!r}, not {inp.target_table!r}"
        try:
            seen = TableMapping.model_validate(data)
        except ValidationError as e:
            return clip(f"REJECTED: not a valid TableMapping: {e}", 2000)
        try:
            new_tm = state.masks.restore_in(seen, [state.start_shown, state.shown])
        except ValueError as e:
            return f"REJECTED: {e}"
        pos, n = _locate(state.spec, inp.target_table, inp.mapping_index)
        if pos is None and inp.mapping_index != n:
            return f"REJECTED: {inp.target_table} has {n} mapping(s); mapping_index must be 0..{n}"
        old_tm = state.spec.table_mappings[pos] if pos is not None else None
        old_seen = state.shown.table_mappings[pos] if pos is not None else None
        if old_seen is not None and _same_mapping_logic(old_seen, seen):
            return (
                f"UNCHANGED: the new {inp.target_table} mapping #{inp.mapping_index} is the same as the current "
                "one; nothing to apply (no repair recorded)."
            )
        if old_tm is not None and old_seen is not None:
            new_tm = _with_what_was_not_shown(new_tm, seen, old_tm, old_seen)
        return _apply(state, pos, new_tm, target_field=None, change=_mapping_diff(old_tm, new_tm),
                      rationale=inp.rationale, seen=seen, told=_mapping_diff(old_seen, seen))

    k = state.min_cell_count
    return [_refused_on_error(state, tool) for tool in [
        AgentTool(
            "get_table_mapping",
            "Show one table mapping of the ETL spec as YAML, followed by the INSERT ... SELECT it compiles to.",
            GetTableMappingInput,
            get_table_mapping,
        ),
        AgentTool(
            "get_cdm_table",
            "Describe an OMOP CDM v5.4 table: its fields, which are required, and the OHDSI ETL conventions.",
            GetCdmTableInput,
            get_cdm_table,
        ),
        AgentTool(
            "get_source_profile",
            "Show the privacy-filtered profile of one source table: column types, null rates, distinct counts, "
            "ranges and frequent values (rare values and identifiers withheld).",
            GetSourceProfileInput,
            get_source_profile,
        ),
        AgentTool(
            "count_records",
            "Count the records of one table - a staged source table (src.<table>), a CDM table (cdm.<table>), a "
            "vocabulary table (vocab.<table>) or etl.source_to_concept_map - optionally grouped by up to 3 of "
            "its columns and filtered with simple conditions (combined with AND). Returns rounded counts only, "
            f"largest groups first. A count that singles out fewer than {k} people, alone or beside an earlier one, "
            "is not shown. Vocabulary tables are public reference data: exact and not suppressed. Patient, visit "
            "and record identifiers, direct identifiers (PII), dates of birth and CDM *_id columns (except "
            "*_concept_id) cannot be grouped or filtered, and the person/visit id maps cannot be counted.",
            CountRecordsInput,
            count,
        ),
        AgentTool(
            "update_field_mapping",
            "Set how one CDM field is populated (replaces the field's mapping, or adds it). Applied only if it "
            "passes the SQL and privacy checks and the checks that read no record, and the table's SQL is valid; "
            "otherwise returns REJECTED with the reason. The dry run plans the table after you finish, and counts a "
            "counted edit: if it refuses any edit, every edit of the round is dropped.",
            UpdateFieldMappingInput,
            update_field_mapping,
        ),
        AgentTool(
            "replace_table_mapping",
            "Replace a whole table mapping (source, joins, where, fields) with a new one given as YAML. Applied "
            "only if it passes the SQL and privacy checks and the checks that read no record, and its SQL is "
            "valid; otherwise returns REJECTED with the reason. The dry run plans the table after you finish, and "
            "counts a counted edit: if it refuses any edit, every edit of the round is dropped.",
            ReplaceTableMappingInput,
            replace_table_mapping,
        ),
    ]]


def _refused_on_error(state: RepairState, tool: AgentTool) -> AgentTool:
    """``tool``, refusing a call that raises (a bug) with a fixed text that names the error's type
    only: its text can quote SQL or a value, and must not reach the model. A database error that is
    not about the SQL (``about_the_sql``; the setup of a check, run as the connection's role) raises
    as ``_cannot_run`` decides; a check that took too long (``CheckTimedOut``) is recorded
    (``RepairState.check_timed_out``) and left to the tool loop, so the call gets no answer and the
    agent run ends. The failure is audited
    and logged (``RepairState.tool_failed``); if that record cannot be written, the model still gets
    the fixed text, and the failed record is logged by its type. Invalid arguments
    (``ValidationError``) are left to the tool loop, as before; so is ``RepairStopped``. Once the
    repair has stopped, every call that reaches the tool raises it: a call that stopped it, whether it
    raised or returned, and every later call, without running. (A call with invalid arguments is
    refused by the tool loop before it reaches the tool.)"""
    fn = tool.fn

    def call(inp: Any) -> str:
        if state.stopped:
            raise RepairStopped()
        try:
            out = fn(inp)
        except Exception as raised:  # noqa: BLE001 - a stop is raised; any bug: the call is refused, recorded by type
            # a database error that is not about the SQL (a check's setup) becomes its stop, here, once
            e = _database_stop(raised)
            # in this order: a run stop before the repair's own stop, so a database that cannot run a
            # check stops the run even after this call stopped the repair
            if isinstance(e, CheckTimedOut):  # a check took too long: recorded, then left to the tool loop
                state.check_timed_out(tool.name, e.error)
                raise e
            if isinstance(e, ToolStopped):  # the database could not run or set up a check: the run stops
                raise e
            if isinstance(e, AgentStopped):  # a stop: left to the tool loop
                raise e
            if state.stopped:  # the repair stopped inside this call (recording it may be what failed)
                _log_last_resort(logging.ERROR, "repair: the repair loop stops; %s failed after the stop (%s)",
                                 tool.name, type(e).__name__)
                raise RepairStopped() from raised
            if isinstance(e, ValidationError):  # invalid arguments: left to the tool loop
                raise e
            try:
                state.tool_failed(tool.name, type(e).__name__)
            except Exception as record_error:  # noqa: BLE001 - its text must not reach the model; logged by type
                _log_last_resort(logging.ERROR, "repair: the failure of %s could not be fully recorded (%s)", tool.name,
                                 type(record_error).__name__)
            return (f"ERROR: {tool.name} failed ({type(e).__name__}); its message is withheld and nothing was "
                    "changed. Try another way, or leave it for a person to decide")
        if state.stopped:  # the call stopped the repair and returned: its result does not reach the model
            raise RepairStopped()
        return out

    return AgentTool(tool.name, tool.description, tool.input_model, call)


# --------------------------------------------------------------------------------------
# The repair step
# --------------------------------------------------------------------------------------


def repair_triggers(
    dq: DQReport | None, etl_result: ETLRunResult | None, cfg: ProjectConfig, spec: ETLSpec | None = None
) -> tuple[list[TableLoadResult], list[CheckResult]]:
    """The errors of blocking steps that run spec SQL, if there are any; otherwise the repairable DQ
    failures in ``repair_severities`` (``checks.repairable``). Errors of steps the build generates
    (id-map pruning, routing, eras, ...) and errors a spec change cannot fix (a missing privilege,
    ``TableLoadResult.repairable``) are never given to the agent: its tools cannot change them; nor
    are the checks of the era tables the build derived, or that ``spec`` loads itself while the
    build derives eras (``checks.derived_tables``)."""
    if etl_result is not None:
        fixable = [
            s for s in etl_result.blocking_errors() if (s.kind is None or s.kind in SPEC_KINDS) and s.repairable
        ]
        if fixable:
            return fixable, []
    if dq is None:
        return [], []
    severities = set(cfg.quality.repair_severities)
    order = {"fatal": 0, "convention": 1, "characterization": 2}
    derived = derived_tables(etl_result, spec)
    failures = [r for r in dq.results if repairable(r, severities, derived=derived)]
    return [], sorted(failures, key=lambda r: (order.get(r.severity, 3), -r.pct_violated_rows))


def _clip(text: str | None, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[:n] + "\n... (truncated)"


def _clip_sql(sql: str | None, n: int) -> str:
    """``_clip`` for the SQL of a step or check. A table mapping's INSERT computes the spec's values
    in its innermost layer, at the end of the text, after the column list and the outer SELECTs:
    when it is too long, it is shown from that layer."""
    text = (sql or "").strip()
    start = text.find(LAYER_1_MARKER)
    if len(text) > n and start > 0:
        text = "-- (the INSERT column list and the outer SELECTs are left out)\n" + text[start:]
    return _clip(text, n)


def _check_summary(r: CheckResult, k: int) -> tuple[str, str]:
    """(one-line summary, description) with small counts withheld (``outside.count_pair``): the violated
    and denominator counts, and every other "<n> of <m>" count of the description."""
    n, of = count_pair(r.num_violated_rows, r.num_denominator_rows, k)
    description = small_counts_withheld(r.description, k)
    if isinstance(n, int) and isinstance(of, int):
        head = f"{r.key} ({r.severity}): {n} of {of} ({r.pct_violated_rows:.2%}) violated, threshold {r.threshold_pct:g}%"
        return head, description
    pct = f"<{k / of:.2%}" if n == f"<{k}" and isinstance(of, int) else "percentage withheld"
    head = (f"{r.key} ({r.severity}): {n} of {of} ({pct}) violated, threshold {r.threshold_pct:g}% (counts below {k} are "
            "not shown)")
    return head, description


def _routing_line(spec: ETLSpec) -> str:
    """The prompt line on routing by domain (``ETLSpec.route_by_domain``), which the system prompt
    describes as it works when it is on."""
    from ..design.render import routing_text

    if spec.route_by_domain:
        return f"Routing by domain: on: {routing_text(spec)}. Never route records by hand."
    return ("Routing by domain: off (route_by_domain: false): records stay in the table that loads them and nothing "
            "is moved, so the rules above on the build moving records and on routing by hand do not apply. An fkDomain "
            "failure for a main concept of another event domain (an ICD-10 Z code with an Observation concept in "
            "condition_occurrence) is then expected and not a wrong lookup: leave a correct lookup as it is, and leave "
            "routing for a person to decide.")


# The one thing the next prompt says about a round that was dropped (``end_of_round``): no table,
# field, count, check, cause, or which edit.
DROPPED_ROUND_NOTE = "The previous round's edits were not kept. Propose a different fix."


WITHHELD_NOTE = ("A constant written '<withheld n>' is a source value that few people have. To keep it in an edit, write "
                 "'<withheld n>' as it is shown; do not guess what it is.")


def build_repair_prompt(
    spec: ETLSpec,
    iteration: int,
    etl_errors: list[TableLoadResult],
    checks: list[CheckResult],
    cfg: ProjectConfig,
    *,
    profile: SourceProfile | None = None,
    schemas: Schemas | None = None,
    previous_dropped: bool = False,
) -> str:
    k = cfg.privacy.min_cell_count
    known = known_identifiers(profile, schemas)
    masks = Masks(common_values(profile, cfg.privacy))
    spec = mask_spec(spec, masks)
    lines: list[str] = [f"Repair iteration {iteration} of at most {cfg.quality.max_repair_iterations}."]
    if previous_dropped:
        lines.append(DROPPED_ROUND_NOTE)
    if etl_errors:
        lines.append(f"The last ETL build failed: {len(etl_errors)} step(s) raised an error.\n\nFAILED ETL STEPS")
        for i, s in enumerate(etl_errors, 1):
            lines.append(f"{i}. step {s.step} (target table {s.target_table})")
            lines.append(f"   error: {masks.hide(redact_error(s.error, known=known))}")
            if s.source_rows is not None:
                lines.append(f"   source rows: {small_count(s.source_rows, k)}")
            if s.sql:
                lines.append("   failing SQL:\n```sql\n" + _clip_sql(masks.hide(s.sql), 4000) + "\n```")
    else:
        lines.append(
            f"The data-quality checks found {len(checks)} failure(s) with a severity the pipeline repairs "
            f"({', '.join(cfg.quality.repair_severities)}; blocking: {', '.join(cfg.quality.blocking_severities)}). "
            "Percentages are of the check's denominator; a check fails when the percentage exceeds its threshold."
            f" Counts below the minimum cell count are shown as <{k}."
            "\n\nFAILED CHECKS"
        )
        for i, r in enumerate(checks[:MAX_FAILURES_IN_PROMPT], 1):
            if r.error:  # the description of an errored check can repeat the error text
                head = f"{r.key} ({r.severity}): ERROR {redact_error(r.error, known=known)}"
                description = redact_error(r.description, known=known)
            else:
                head, description = _check_summary(r, k)
            lines.append(f"{i}. {masks.hide(head)}")
            lines.append(f"   {r.check_level} check: {masks.hide(description)}")
            if r.sql:
                lines.append("   check SQL:\n```sql\n" + _clip_sql(masks.hide(r.sql), 1500) + "\n```")
        if len(checks) > MAX_FAILURES_IN_PROMPT:
            lines.append(f"... and {len(checks) - MAX_FAILURES_IN_PROMPT} more failures (fix the ones above first).")
    lines.append("\nTABLE MAPPINGS IN THE ETL SPEC")
    if masks.withheld:
        lines.append(WITHHELD_NOTE)
    counts: dict[str, int] = {}
    for tm in spec.table_mappings:
        idx = counts.get(tm.target_table, 0)
        counts[tm.target_table] = idx + 1
        joins = f" + {', '.join(f'{j.table} {j.alias}' for j in tm.joins)}" if tm.joins else ""
        where = f" WHERE {tm.where}" if tm.where else ""
        order = f" dedup_order {tm.dedup_order}" if (tm.dedup_order or "").strip() else ""
        lines.append(
            f"- {tm.target_table} (mapping_index {idx}) <- {{src}}.{tm.source.table} {tm.source.alias}{joins}{where}"
            f"{order} [{len(tm.fields)} fields]"
        )
    if spec.custom_sql:
        lines.append(
            "Custom SQL steps (the tools cannot edit these; describe needed changes for a human): "
            + ", ".join(f"{c.name} -> {c.target_table}" for c in spec.custom_sql)
        )
    if spec.observation_period == "table_mapping":
        lines.append(
            "Observation periods: table_mapping (one row per episode). The build merges each person's episodes, ends "
            "open ones (NULL end) at cdm_source.source_release_date or at death, and gives persons without a valid "
            "episode a period from their events (steps *_observation_period_merge and *_observation_period_fill, "
            "generated); never write merging, filters or a fallback into the observation_period end date: leave it "
            "NULL for open episodes."
        )
    else:
        lines.append("Observation periods: from_events (one period per person from their first to their last record, "
                     "generated by the build).")
    lines.append(_routing_line(spec))
    lines.append(_eras_line(spec))
    lines.append(
        "\nDiagnose the root cause of each failure, inspect with the tools, and fix the ETL spec (not the data) "
        "with the smallest change that follows OMOP conventions. Do not paper over real data problems: never "
        "drop records just to pass a check; if the issue is in the source data or in vocabulary coverage, "
        "explain it instead of hacking around it. Finish with a short summary of what you changed and what "
        "remains for a human."
    )
    return "\n".join(lines)


def _eras_line(spec: ETLSpec) -> str:
    """How the spec's era tables are built, for the repair prompt."""
    from ..cdm.spec import DERIVED_ERAS
    from ..etl.compiler import derived_era_tables, spec_era_tables

    derived, own = derived_era_tables(spec), sorted(spec_era_tables(spec))
    parts = []
    if derived:
        one = len(derived) == 1
        records = " and ".join(DERIVED_ERAS[t].split("_")[0] for t in derived)  # condition, drug
        parts.append(f"{' and '.join(derived)} {'is' if one else 'are'} derived by the build from "
                     f"{' and '.join(DERIVED_ERAS[t] for t in derived)} with the OHDSI era logic "
                     f"(step{'' if one else 's'} {', '.join('*_' + t for t in derived)}, generated): never add a "
                     f"mapping into {'it' if one else 'them'}; {'its' if one else 'their'} checks are not yours to fix, "
                     f"fix the {records} records instead")
    if own:
        one = len(own) == 1
        parts.append(f"{' and '.join(own)} {'is' if one else 'are'} loaded by the spec's own SQL"
                     + (f" in place of the build's era step: {'its' if one else 'their'} checks are not yours to fix (a "
                        "person decides whether the build should derive the eras instead), and you may change that SQL "
                        "only to fix an error that stops it from running" if spec.derive_eras else ""))
    if not spec.derive_eras:
        parts.append("the build derives no eras (derive_eras: false)")
    return "Eras: " + ("; ".join(parts) if parts else "none (no condition or drug records are loaded)") + "."


SPEC_HEADER = """\
# ETL specification for omop-agent (updated by the repair agent, iteration {iteration}, {when}).
# Every change the repair agent made is listed in repairs.json with its rationale and trigger.
# Edit freely: each table_mappings entry compiles to one INSERT ... SELECT (see sql/ after a build);
# field kinds are described in the FieldMapping docstring (omop_agent/models.py). Changes are picked
# up by the next build."""


def _save_repairs(ws: Workspace, actions: list[RepairAction]) -> None:
    existing: list[RepairAction] = []
    if ws.repairs_json.exists():
        try:
            existing = ws.load_json_list(ws.repairs_json, RepairAction)
        except (ValueError, json.JSONDecodeError):
            ws.audit("repairs_json_unreadable", path=str(ws.repairs_json))
    ws.save_json(ws.repairs_json, existing + actions)


class RepairResult(NamedTuple):
    """What one repair iteration (round) gives: the spec after it, the edits kept, and whether the
    round's edits were dropped after the agent run (``end_of_round``), which ``Pipeline.build_check_repair``
    follows with another round on the same build, unlike a round with no edits."""

    spec: ETLSpec
    actions: list[RepairAction]
    dropped: bool = False


def repair_spec(
    spec: ETLSpec,
    *,
    iteration: int,
    dq: DQReport | None,
    etl_result: ETLRunResult | None,
    llm: LLMClient,
    conn: psycopg.Connection,
    schemas: Schemas,
    cfg: ProjectConfig,
    ws: Workspace | None,
    profile: SourceProfile | None,
    link_columns: dict[str, set[str]],
    links: PeopleLinks | None = None,
    log: Callable[[str], None] | None = None,
    previous_dropped: bool = False,
) -> RepairResult:
    """Let the repair agent fix ``spec`` for the current failures.
    ``link_columns``: the columns a join may link on (``privacy.link_columns``: the reviewed flags only).
    ``links``: how each staged table leads to a person (default: as confirmed in ``ws``).
    ``previous_dropped``: the previous round's edits were dropped (the prompt says so, and nothing more).
    During the agent run each edit is answered from checks that read no record; on every exit that
    keeps edits (the run returns, reaches its iteration limit, or the model fails with ``LLMError``)
    the dry run then plans and counts them (``end_of_round``). If it refuses any, every edit of the
    round is dropped: they are recorded as reverted, the spec is not written, and the result says
    ``dropped``. Raises ``RepairStopped`` when a dry-run count failed while it ran, or a changed table
    could not be compiled or planned: the edits of this iteration are recorded as reverted and not
    applied, and the repair loop is to end. Any other error of that dry run is recorded the same way,
    and raised (a database that could not run it as ``ToolStopped``). A check that took too long,
    during the run or after it, ends the repair loop the same way (``CheckTimedOut``, a
    ``RepairStopped``)."""
    etl_errors, checks = repair_triggers(dq, etl_result, cfg, spec)
    if not etl_errors and not checks:
        return RepairResult(spec, [])

    table_triggers: dict[str, list[str]] = {}
    if etl_errors:
        keys = [f"etl:{s.step}" for s in etl_errors]
        for s in etl_errors:
            table_triggers.setdefault(s.target_table.lower(), []).append(f"etl:{s.step}")
    else:
        keys = [r.key for r in checks]
        for r in checks:
            table_triggers.setdefault(r.table.lower(), []).append(r.key)
    state = RepairState(
        spec=spec,
        conn=conn,
        schemas=schemas,
        cfg=cfg,
        profile=profile,
        link_columns=link_columns,
        iteration=iteration,
        actions=[],
        trigger=", ".join(keys)[:500],
        table_triggers=table_triggers,
        ws=ws,
        log=log,
        start_spec=spec,
        links=links if links is not None or ws is None else load_links(ws),
    )
    prompt = build_repair_prompt(spec, iteration, etl_errors, checks, cfg, profile=profile, schemas=schemas,
                                 previous_dropped=previous_dropped)
    try:
        result = llm.run_agent(
            stage="repair",
            key=f"iteration:{iteration}",
            system=repair_system(cfg),
            prompt=prompt,
            tools=build_repair_tools(state),
            max_iterations=cfg.llm.max_agent_iterations,
        )
        final_text = result.final_text
        if state.stopped:  # the run returned after a stop (its tool loop kept it as text): it still stops
            raise RepairStopped()
    except Exception as e:  # noqa: BLE001 - a stop first; then the model's errors; anything else is raised
        if isinstance(e, RepairStopped) or (state.stopped and not isinstance(e, ToolStopped)):
            # the run stopped at a tool call (and may then have failed to log it): the edits made
            # before the stop are not kept, the spec (and the build) stand as they were, and the
            # repair loop ends as after undo-and-stop. A database that cannot run a check stops the
            # run even after the repair stopped (the ToolStopped branch below)
            _record_stop(state, ws, iteration)
            if isinstance(e, RepairStopped):
                raise
            # on the module logger: ``log`` here is the run's log, which may be what failed
            _log_last_resort(logging.ERROR, "repair: the repair loop stops; the agent run failed after the stop (%s)",
                             type(e).__name__)
            if ws is not None:
                try:
                    ws.audit("repair_stopped_after_error", iteration=iteration, error=type(e).__name__)
                except Exception as audit_error:  # noqa: BLE001 - recording it never changes the outcome
                    _log_last_resort(logging.ERROR, "repair: the audit of that stop could not be written (%s)",
                                     type(audit_error).__name__)
            raise RepairStopped() from e
        if isinstance(e, (ToolStopped, LLMCredentialsRefused)):
            # the database failed under a tool, or the model server refused the credentials: the run
            # stops, the spec as it was: the edits made before it are recorded as reverted
            _record_stop(state, ws, iteration)
            if ws is not None:
                try:
                    # the type of the database error under a ToolStopped (whose text names only it), or the stop's
                    ws.audit("repair_stopped", iteration=iteration, error=str(e), error_type=_error_type(e),
                             trigger=state.trigger)
                except Exception as audit_error:  # noqa: BLE001 - recording it never changes the outcome
                    _log_last_resort(logging.ERROR, "repair: the audit of the stop (%s) could not be written (%s)",
                                     type(e).__name__, type(audit_error).__name__)
            raise
        if isinstance(e, LLMUnavailable):
            # the edits accepted before the model became unavailable are not kept: recorded as reverted
            _record_stop(state, ws, iteration)
            if ws is not None:
                try:
                    ws.audit("repair_skipped", iteration=iteration, reason=str(e), trigger=state.trigger)
                except Exception as audit_error:  # noqa: BLE001 - recording it never changes the outcome
                    _log_last_resort(logging.ERROR, "repair: the audit of the skip (%s) could not be written (%s)",
                                     type(e).__name__, type(audit_error).__name__)
            return RepairResult(spec, [])
        if not isinstance(e, LLMError):
            # any other error (a model-call log that could not be written, a bug): nothing of the round is
            # kept, and its edits are recorded as reverted before it is raised
            _record_stop(state, ws, iteration)
            raise
        # the edits made before the model gave up are counted like those of a run that returned
        final_text = f"(the repair agent stopped with an error: {e})"
        if ws is not None:
            try:
                ws.audit("repair_error", iteration=iteration, error=str(e))
            except Exception as audit_error:  # noqa: BLE001 - recording it never changes the outcome
                _log_last_resort(logging.ERROR, "repair: the audit of the model's error (%s) could not be written "
                                 "(%s)", type(e).__name__, type(audit_error).__name__)

    # the dry run of the round, once, after the agent run: any error of it stops the repair, before
    # the spec is written: the round's edits are recorded as reverted and the error audited by type
    try:
        refused = end_of_round(state, spec) if state.actions else []
    except Exception as raised:  # noqa: BLE001 - recorded by type; then the database's stop, a stop, or the error
        # a database error that is not about the SQL (a check's setup) becomes its stop, here, once
        e = _database_stop(raised)
        if isinstance(e, CheckTimedOut):  # a check took too long: the repair loop ends, the run goes on
            state.check_timed_out("dry run", e.error)
            _record_stop(state, ws, iteration)
            raise e
        error = _error_type(e)
        _record_stop(state, ws, iteration)
        _log_last_resort(logging.ERROR, "repair: the repair loop stops; the dry run after the agent run failed (%s)",
                         error)
        if ws is not None:
            try:
                # ``raised``: what follows, a run stop (ToolStopped) or the error itself
                ws.audit("repair_dry_run_failed", iteration=iteration, error=error, raised=type(e).__name__)
            except Exception as audit_error:  # noqa: BLE001 - recording it never changes the outcome
                _log_last_resort(logging.ERROR, "repair: the audit of that failure could not be written (%s)",
                                 type(audit_error).__name__)
        # the database could not run a check (ToolStopped), or a stop; any other error, a bug among
        # them, is raised as itself, even after a count failed or a table could not be planned
        raise e
    if state.stopped:  # a count failed, or a table could not be planned: no edit is kept and the loop ends
        _record_stop(state, ws, iteration)
        raise RepairStopped()
    dropped = state.actions if refused else []
    kept = [] if refused else state.actions
    if refused:
        tables = sorted({t for t, _ in refused})
        line = (f"  repair iteration {iteration}: the dry run after the agent run refused an edit of "
                f"{', '.join(tables)}; the {len(dropped)} edit(s) of this iteration are dropped (not applied)")
        try:
            state._say(line)
        except Exception as log_error:  # noqa: BLE001 - the drop is recorded below whatever the run's log does
            _log_last_resort(logging.ERROR, "%s; the run's log failed (%s)", line.strip(), type(log_error).__name__)
    if ws is not None:
        _save_repairs(ws, [a.model_copy(update={"reverted": True}) for a in dropped] + kept)
        if refused:
            ws.audit("repair_edits_dropped", iteration=iteration, edits=len(dropped),
                     tables=sorted({t for t, _ in refused}),
                     refused=[{"table": t, "check": c} for t, c in refused])
        if kept:
            when = utcnow().strftime("%Y-%m-%d %H:%M UTC")
            ws.save_yaml(ws.spec_yaml, state.spec, header=SPEC_HEADER.format(iteration=iteration, when=when))
            try:
                from ..design.render import render_spec_md

                ws.spec_md.write_text(render_spec_md(state.spec))
            except Exception:  # the Markdown view is a convenience; the YAML is the source of truth
                pass
        ws.audit(
            "repair",
            iteration=iteration,
            actions=len(kept),
            changes=[f"{a.target_table}.{a.target_field or '*'}: {a.change}" for a in kept],
            trigger=state.trigger,
            summary=final_text[:2000],
            **({"dropped": len(dropped)} if refused else {}),
        )
    if refused:
        return RepairResult(spec, [], dropped=True)
    return RepairResult(state.spec, state.actions)


def _error_type(e: BaseException) -> str:
    """The type of ``e`` for a record: under a ``ToolStopped``, the database error's (its own text
    names only that type)."""
    return type(e.__cause__ if isinstance(e, ToolStopped) and e.__cause__ is not None else e).__name__


def _record_stop(state: RepairState, ws: Workspace | None, iteration: int) -> None:
    """The edits of a round that stopped are not kept: record them as reverted. A failure to record
    them is logged and audited by its type, and never keeps the stop from happening."""
    if ws is None or not state.actions:
        return
    try:
        _save_repairs(ws, [a.model_copy(update={"reverted": True}) for a in state.actions])
    except Exception as save_error:  # noqa: BLE001 - the stop is what is raised; this is logged
        line = (f"  ! repair iteration {iteration} stopped, and its {len(state.actions)} edit(s) could "
                f"not be recorded as reverted in repairs.json ({type(save_error).__name__})")
        try:
            state._say(line, loud=True)
        except Exception as log_error:  # noqa: BLE001 - the run's log failed too: the module logger has it
            _log_last_resort(logging.ERROR, "%s; the run's log failed too (%s)", line.strip(),
                             type(log_error).__name__)
        try:
            ws.audit("repairs_not_recorded", iteration=iteration, error=type(save_error).__name__)
        except Exception as audit_error:  # noqa: BLE001 - recording it never changes the outcome
            _log_last_resort(logging.ERROR, "repair: the audit of the unrecorded edits could not be "
                             "written (%s)", type(audit_error).__name__)
