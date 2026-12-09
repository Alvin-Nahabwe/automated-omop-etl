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
from collections.abc import Callable, Sequence

import psycopg
from psycopg.rows import tuple_row

from .db import Schemas, execute, short_error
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
    assert row is not None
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


def source_reads(
    conn: psycopg.Connection, schemas: Schemas, tm: TableMapping, expressions: Sequence[str],
    timeout_ms: int = TIMEOUT_MS,
) -> set[tuple[str, str]]:
    """``(table, column)`` of the staging schema that ``expressions`` read, evaluated over the rows
    of ``tm``'s source and joins (join conditions and filter left out: they select rows, and the
    expressions are what is checked). A whole row of a staging table counts as a read of every
    column it has. Raises :class:`IdentifierCheckError` when the expressions do not compile, when
    a whole row is read that belongs to no table (a subquery's or a CTE's row), or when the stored
    query cannot be read."""
    exprs = [e for e in expressions if e and e.strip()]
    if not exprs:
        return set()
    rows = tm.model_copy(update={"where": None, "joins": [j.model_copy(update={"on": "TRUE"}) for j in tm.joins]})
    select = "SELECT " + ",\n".join(f"{paren(e)} AS c{n}" for n, e in enumerate(exprs))
    select = schemas.render(f"{select}\n{source_from_sql(rows)}")
    tag = uuid.uuid4().hex[:12]
    try:
        with conn.transaction(force_rollback=True):
            execute(conn, f"SET LOCAL statement_timeout = {int(timeout_ms)}")
            _check_canary(conn, tag)
            view = _create_view(conn, f"omop_agent_reads_{tag}", select)
            with conn.cursor(row_factory=tuple_row) as cur:
                cur.execute(
                    """SELECT DISTINCT c.relname, a.attname FROM pg_depend d
                       JOIN pg_rewrite r ON r.oid = d.objid AND d.classid = 'pg_rewrite'::regclass
                       JOIN pg_class c ON c.oid = d.refobjid AND d.refclassid = 'pg_class'::regclass
                       JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = d.refobjsubid
                       WHERE r.ev_class = %s AND d.refobjsubid > 0 AND c.relnamespace = %s::regnamespace""",
                    [view, schemas.src],
                )
                reads = {(t.lower(), col.lower()) for t, col in cur.fetchall()}
                types = _whole_row_types(conn, view)
                if types:
                    cur.execute(
                        """SELECT c.reltype, c.relnamespace = %s::regnamespace, c.relname, a.attname
                           FROM pg_class c LEFT JOIN pg_attribute a
                             ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
                           WHERE c.reltype = ANY(%s)""",
                        [schemas.src, list(types)],
                    )
                    found = cur.fetchall()
                    if types - {int(r[0]) for r in found}:
                        raise IdentifierCheckError(
                            "it reads a whole row of a subquery or CTE as a value; name the columns instead")
                    reads |= {(t.lower(), col.lower()) for _, staged, t, col in found if staged and col}
    except psycopg.Error as e:
        raise IdentifierCheckError(short_error(e)) from e
    return reads


def identifier_reads(
    conn: psycopg.Connection, schemas: Schemas, tm: TableMapping, expressions: Sequence[str],
    is_identifier: Callable[[str, str], bool],
) -> list[str]:
    """``table.column`` of the direct identifiers (``is_identifier(table, column)``) that
    ``expressions`` read, sorted (see :func:`source_reads`)."""
    return sorted(f"{t}.{c}" for t, c in source_reads(conn, schemas, tm, expressions) if is_identifier(t, c))
