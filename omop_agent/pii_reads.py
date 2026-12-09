"""Which staging-schema columns a table mapping's values read, as the database records it.

``privacy.pii_references`` finds direct identifiers by reading the SQL text for ``alias.column``,
and SQL has other ways to name a column. Here the database itself says what a query reads: the
expressions are put in a temporary view over the mapping's tables (never executed, and always
rolled back), and the view's dependencies (``pg_depend``) list each column it reads, however it
was written. A read of a whole row (``to_jsonb(i)``, ``i::text``) is recorded there only for some
queries, so whole-row references are taken from the stored query itself, and a canary checks on
every call that they still can be. Whatever cannot be decided raises :class:`IdentifierCheckError`,
and every caller refuses what it was checking.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Collection, Sequence

import psycopg
from psycopg.rows import tuple_row

from .cdm.ddl import _DEFINED_SIGNATURES, create_etl_tables
from .config import ProjectConfig
from .db import Schemas, execute, rollback_only, short_error
from .etl.session import apply_session
from .models import TableMapping
from .vocab.evaluate import paren, source_from_sql

# a reference to a whole row in a stored query (PostgreSQL's node text): its type is the row type
_WHOLE_ROW = re.compile(r"\{VAR :varno \d+ :varattno 0 :vartype (\d+)")
TIMEOUT_MS = 30_000


class IdentifierCheckError(Exception):
    """The columns a mapping reads could not be determined."""


def _create_view(conn: psycopg.Connection, name: str, select: str) -> int:
    # one statement only (a prepared statement cannot hold two), so nothing can follow the view
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(f"CREATE TEMP VIEW {name} AS {select}", prepare=True)  # type: ignore[arg-type]
        cur.execute("SELECT %s::regclass::oid", [f"pg_temp.{name}"])
        row = cur.fetchone()
    if row is None:
        raise IdentifierCheckError("the view made for the check was not found")
    return int(row[0])


def _whole_row_types(conn: psycopg.Connection, view: int) -> set[int]:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT ev_action::text FROM pg_rewrite WHERE ev_class = %s", [view])
        return {int(t) for (action,) in cur.fetchall() for t in _WHOLE_ROW.findall(action)}


def _check_canary(conn: psycopg.Connection, tag: str) -> None:
    """Fail unless a known whole-row read is found in a stored query (the node text format is
    PostgreSQL's own and may change between versions)."""
    table = f"omop_agent_canary_{tag}"
    execute(conn, f"CREATE TEMP TABLE {table} (a text)")
    view = _create_view(conn, f"omop_agent_canary_v_{tag}", f"SELECT to_jsonb(t)::text AS c FROM {table} t")
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT reltype FROM pg_class WHERE oid = %s::regclass", [f"pg_temp.{table}"])
        row = cur.fetchone()
    if row is None or int(row[0]) not in _whole_row_types(conn, view):
        raise IdentifierCheckError("this PostgreSQL version stores queries in a form the check does not read")


# extensions whose functions spec SQL may call: they compute from their arguments and read no table
EXTENSIONS = ("pg_trgm",)
# objects created by initdb have oids below this (FirstNormalObjectId); anything at or above it
# was created later, by the site, an extension or the build
_FIRST_NORMAL_OID = 16384


def _refuse_what_cannot_be_followed(conn: psycopg.Connection, schemas: Schemas, view: int) -> None:
    """Raise unless everything the view depends on is something whose reads the check sees: a
    table of the source, ETL or vocabulary schema (the schemas spec SQL reads; a view there could
    rename what it reads, and staging makes tables only), a function, operator, type or other
    object PostgreSQL itself defines, an object of an extension in :data:`EXTENSIONS`, or one of
    the build's helper functions in the ETL schema (by signature: another function of the same
    name is not one of them). Any other function may read any table, and its
    reads are not in the view's dependencies."""
    readable = [schemas.src, schemas.etl, schemas.vocab]
    with conn.cursor(row_factory=tuple_row) as cur:
        # pg_identify_object gives the schema name quoted where it needs quoting
        cur.execute(
            """SELECT DISTINCT o.type, o.identity FROM pg_depend d
               JOIN pg_rewrite r ON r.oid = d.objid AND d.classid = 'pg_rewrite'::regclass
               CROSS JOIN LATERAL pg_identify_object(d.refclassid, d.refobjid, 0) o
               LEFT JOIN LATERAL (SELECT x.extname FROM pg_depend e JOIN pg_extension x ON x.oid = e.refobjid
                                  WHERE e.classid = d.refclassid AND e.objid = d.refobjid AND e.deptype = 'e'
                                    AND e.refclassid = 'pg_extension'::regclass LIMIT 1) ext ON TRUE
               LEFT JOIN pg_proc p ON d.refclassid = 'pg_proc'::regclass AND p.oid = d.refobjid
               WHERE r.ev_class = %(view)s AND NOT (d.refclassid = 'pg_class'::regclass AND d.refobjid = %(view)s)
                 AND NOT COALESCE(CASE
                     WHEN ext.extname IS NOT NULL THEN ext.extname = ANY(%(extensions)s)
                     WHEN d.refclassid = 'pg_class'::regclass THEN
                          o.schema IN (SELECT quote_ident(x) FROM unnest(%(readable)s::text[]) x)
                          AND o.type NOT IN ('view', 'materialized view')
                     WHEN d.refobjid < %(first_normal)s THEN TRUE
                     WHEN p.oid IS NOT NULL THEN p.oid IN (
                          SELECT to_regprocedure(quote_ident(%(etl)s) || '.' || h) FROM unnest(%(helpers)s::text[]) h)
                     ELSE FALSE END, FALSE)""",
            {"view": view, "extensions": list(EXTENSIONS), "readable": readable,
             "first_normal": _FIRST_NORMAL_OID, "etl": schemas.etl, "helpers": list(_DEFINED_SIGNATURES)},
        )
        refused = cur.fetchall()
    if refused:
        kind, identity = refused[0]
        raise IdentifierCheckError(f"it uses {kind} {identity}, whose reads the check cannot follow; only the "
                                   "tables of the source, ETL and vocabulary schemas, the database's own functions "
                                   "and the build's helper functions may be used")


def source_reads(
    conn: psycopg.Connection, schemas: Schemas, tm: TableMapping, expressions: Sequence[str],
    cfg: ProjectConfig | None = None, timeout_ms: int = TIMEOUT_MS,
) -> set[tuple[str, str, str]]:
    """``(schema, table, column)`` that ``expressions`` read in the staging schema and the ETL
    schema, evaluated over the rows of ``tm``'s source and joins (join conditions and filter left
    out: they select rows, and the expressions are what is checked), with the SQL read under the
    build's session settings (``cfg``). A whole row of a table counts as a read of every column it
    has. Raises :class:`IdentifierCheckError` when the expressions do not compile, when a whole row
    is read that belongs to no table (a subquery's or a CTE's row), or when the stored query cannot
    be read."""
    exprs = [e for e in expressions if e and e.strip()]
    if not exprs:
        return set()
    rows = tm.model_copy(update={"where": None, "joins": [j.model_copy(update={"on": "TRUE"}) for j in tm.joins]})
    select = "SELECT " + ",\n".join(f"{paren(e)} AS c{n}" for n, e in enumerate(exprs))
    select = schemas.render(f"{select}\n{source_from_sql(rows)}")
    tag = uuid.uuid4().hex[:12]
    # schemas by their exact names (a ::regnamespace cast would fold a mixed-case name)
    checked = "(SELECT oid FROM pg_namespace WHERE nspname = ANY(%s))"
    names = [schemas.src, schemas.etl, schemas.vocab]
    try:
        with rollback_only(conn, timeout_ms):
            # the helpers this release defines, as the build installs them (the design validator's
            # EXPLAIN does the same): the ones a site installed may be from an older release
            with conn.transaction():
                create_etl_tables(conn, schemas)
            apply_session(conn, cfg)  # the SQL is read as the build reads it
            _check_canary(conn, tag)
            view = _create_view(conn, f"omop_agent_reads_{tag}", select)
            _refuse_what_cannot_be_followed(conn, schemas, view)
            with conn.cursor(row_factory=tuple_row) as cur:
                cur.execute(
                    f"""SELECT DISTINCT n.nspname, c.relname, a.attname FROM pg_depend d
                       JOIN pg_rewrite r ON r.oid = d.objid AND d.classid = 'pg_rewrite'::regclass
                       JOIN pg_class c ON c.oid = d.refobjid AND d.refclassid = 'pg_class'::regclass
                       JOIN pg_namespace n ON n.oid = c.relnamespace
                       JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = d.refobjsubid
                       WHERE r.ev_class = %s AND d.refobjsubid > 0 AND c.relnamespace IN {checked}""",
                    [view, names],
                )
                reads = {(n, t.lower(), col.lower()) for n, t, col in cur.fetchall()}
                types = _whole_row_types(conn, view)
                if types:
                    cur.execute(
                        f"""SELECT c.reltype, n.nspname, c.relnamespace IN {checked}, c.relname, a.attname
                           FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                           LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
                           WHERE c.reltype = ANY(%s)""",
                        [names, list(types)],
                    )
                    found = cur.fetchall()
                    if types - {int(r[0]) for r in found}:
                        raise IdentifierCheckError(
                            "it reads a whole row of a subquery or CTE as a value; name the columns instead")
                    if not all(ours for _, _, ours, _, _ in found):
                        raise IdentifierCheckError("it reads a whole row of a table outside the source, ETL and "
                                                   "vocabulary schemas")
                    reads |= {(n, t.lower(), col.lower()) for _, n, _, t, col in found if col}
    except psycopg.Error as e:
        raise IdentifierCheckError(short_error(e)) from e
    return reads


# The id maps keep a copy of every source key, and a key may read an identifier (cdm/ddl.py).
KEY_COPIES = {(t, c) for t in ("person_map", "visit_map", "person_map_retired", "visit_map_retired")
              for c in ("source_value", "person_source_value")}


def identifier_reads(
    conn: psycopg.Connection, schemas: Schemas, tm: TableMapping, expressions: Sequence[str],
    is_identifier: Callable[[str, str], bool], cfg: ProjectConfig | None = None,
    profiled: Collection[str] | None = None,
) -> list[str]:
    """The direct identifiers that ``expressions`` read, sorted: ``table.column`` of the staging
    columns that ``is_identifier(table, column)`` flags, and ``schema.table.column`` of the copies
    of source keys in the id maps, so labelled (see :func:`source_reads`). With ``profiled`` (the
    staging tables the profile describes, the only ones ``is_identifier`` can judge), a read of
    another staging table raises :class:`IdentifierCheckError`."""
    known = None if profiled is None else {t.lower() for t in profiled}
    out = set()
    for schema, table, column in sorted(source_reads(conn, schemas, tm, expressions, cfg)):
        if schema == schemas.src and known is not None and table not in known:
            raise IdentifierCheckError(f"it reads staging table {table}, which the source profile does not describe, "
                                       "so which of its columns are identifiers is not known (profile the source again: "
                                       "`omop-agent profile`)")
        if schema == schemas.src and is_identifier(table, column):
            out.add(f"{table}.{column}")
        elif schema == schemas.etl and (table, column) in KEY_COPIES:
            out.add(f"{schema}.{table}.{column} (a copy of a source key, which may be one)")
    return sorted(out)
