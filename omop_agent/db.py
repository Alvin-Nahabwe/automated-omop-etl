"""PostgreSQL helpers (psycopg 3)."""

from __future__ import annotations

import re
import traceback
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Sequence

import psycopg
from psycopg.rows import dict_row

from .config import TargetConfig
from .textclip import clip

_SIMPLE_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")


def normalize_url(url: str) -> str:
    """Accept SQLAlchemy-style URLs (``postgresql+psycopg://``) as well as libpq ones."""
    return re.sub(r"^postgres(ql)?\+\w+://", "postgresql://", url)


def connect(url: str, autocommit: bool = False, **params: Any) -> psycopg.Connection:
    """Open a connection (rows as dicts). ``params`` are extra libpq settings, e.g. connect_timeout."""
    return psycopg.connect(normalize_url(url), autocommit=autocommit, row_factory=dict_row, **params)


def qi(name: str) -> str:
    """Quote an identifier for generated SQL text (left bare when it is already safe)."""
    if _SIMPLE_IDENT.match(name) and name not in _RESERVED:
        return name
    return '"' + name.replace('"', '""') + '"'


def ql(value: Any) -> str:
    """Render a Python value as a SQL literal for generated SQL text."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


# PostgreSQL 16 reserved words (pg_get_keywords() categories R and T) plus a few common type
# names; identifiers matching these are always quoted.
_RESERVED = {
    "all", "analyse", "analyze", "and", "any", "array", "as", "asc", "asymmetric", "authorization",
    "binary", "both", "case", "cast", "check", "collate", "collation", "column", "concurrently",
    "constraint", "create", "cross", "current_catalog", "current_date", "current_role",
    "current_schema", "current_time", "current_timestamp", "current_user", "date", "day",
    "default", "deferrable", "desc", "distinct", "do", "else", "end", "except", "false", "fetch",
    "for", "foreign", "freeze", "from", "full", "grant", "group", "having", "ilike", "in",
    "initially", "inner", "intersect", "into", "is", "isnull", "join", "lateral", "leading",
    "left", "like", "limit", "localtime", "localtimestamp", "month", "name", "natural", "not",
    "notnull", "null", "offset", "on", "only", "or", "order", "outer", "overlaps", "placing",
    "position", "primary", "references", "returning", "right", "select", "session_user", "similar",
    "some", "symmetric", "system_user", "table", "tablesample", "then", "time", "timestamp", "to",
    "trailing", "true", "type", "union", "unique", "user", "using", "value", "values", "variadic",
    "verbose", "when", "where", "window", "with", "year",
}


@dataclass(frozen=True)
class Schemas:
    cdm: str
    vocab: str
    src: str
    etl: str
    results: str

    @classmethod
    def from_config(cls, t: TargetConfig) -> "Schemas":
        return cls(t.cdm_schema, t.vocab_schema, t.staging_schema, t.etl_schema, t.results_schema)

    def render(self, sql: str) -> str:
        """Substitute ``{cdm}``, ``{vocab}``, ``{src}``, ``{etl}``, ``{results}`` placeholders.

        Only these five tokens are replaced, so other braces in SQL (regex quantifiers, JSON)
        are left alone.
        """
        for key in ("cdm", "vocab", "src", "etl", "results"):
            sql = sql.replace("{" + key + "}", qi(getattr(self, key)))
        return sql


def fetch_all(conn: psycopg.Connection, sql: str, params: Sequence[Any] | dict | None = None) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(sql, params)  # type: ignore[arg-type]
        return list(cur.fetchall()) if cur.description else []


def fetch_one(conn: psycopg.Connection, sql: str, params: Sequence[Any] | dict | None = None) -> dict | None:
    rows = fetch_all(conn, sql, params)
    return rows[0] if rows else None


def scalar(conn: psycopg.Connection, sql: str, params: Sequence[Any] | dict | None = None) -> Any:
    row = fetch_one(conn, sql, params)
    return None if row is None else next(iter(row.values()))


def execute(conn: psycopg.Connection, sql: str, params: Sequence[Any] | dict | None = None) -> int:
    with conn.cursor() as cur:
        cur.execute(sql, params)  # type: ignore[arg-type]
        return cur.rowcount


def ensure_schema(conn: psycopg.Connection, schema: str) -> None:
    execute(conn, f"CREATE SCHEMA IF NOT EXISTS {qi(schema)}")


def table_exists(conn: psycopg.Connection, schema: str, table: str) -> bool:
    return bool(
        scalar(
            conn,
            "SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = %s",
            (schema, table),
        )
    )


def list_tables(conn: psycopg.Connection, schema: str) -> list[str]:
    rows = fetch_all(
        conn,
        "SELECT table_name FROM information_schema.tables WHERE table_schema = %s ORDER BY table_name",
        (schema,),
    )
    return [r["table_name"] for r in rows]


def list_columns(conn: psycopg.Connection, schema: str, table: str) -> list[dict]:
    return fetch_all(
        conn,
        """SELECT column_name, data_type FROM information_schema.columns
           WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position""",
        (schema, table),
    )


def row_count(conn: psycopg.Connection, schema: str, table: str) -> int:
    return int(scalar(conn, f"SELECT COUNT(*) FROM {qi(schema)}.{qi(table)}") or 0)


@contextmanager
def rollback_only(conn: psycopg.Connection, timeout_ms: int = 60_000) -> Iterator[psycopg.Connection]:
    """Run statements in a transaction that is always rolled back (for dry runs)."""
    with conn.transaction(force_rollback=True):
        execute(conn, f"SET LOCAL statement_timeout = {int(timeout_ms)}")
        yield conn


def dry_run(conn: psycopg.Connection, sql: str, timeout_ms: int = 60_000) -> tuple[int | None, str | None]:
    """Execute ``sql`` and roll back. Returns (rowcount, error)."""
    try:
        with rollback_only(conn, timeout_ms):
            n = execute(conn, sql)
        return n, None
    except psycopg.Error as e:
        return None, short_error(e)


def readonly_query(
    conn: psycopg.Connection, sql: str, limit: int = 50, timeout_ms: int = 30_000
) -> list[dict]:
    """Run a query in a READ ONLY transaction that is rolled back, returning at most ``limit`` rows."""
    with conn.transaction(force_rollback=True):
        execute(conn, "SET TRANSACTION READ ONLY")
        execute(conn, f"SET LOCAL statement_timeout = {int(timeout_ms)}")
        with conn.cursor() as cur:
            cur.execute(sql)  # type: ignore[arg-type]
            return list(cur.fetchmany(limit)) if cur.description else []


def error_trace(e: BaseException) -> str:
    """The traceback of ``e`` and the exceptions it was raised from or during, as Python prints it,
    with each exception's line given by short_error: a database error's str() carries the statement
    excerpt (LINE/QUERY/CONTEXT) with the SQL's literals, and a web run's output is read by every
    signed-in account (web/worker.py). So each line is cut at 2000 characters, whatever the
    exception, and notes are dropped. An ExceptionGroup is shown by its own line only, without its
    sub-exceptions (nothing in omop_agent raises one)."""
    chain: list[BaseException] = []
    while e is not None and all(e is not x for x in chain):
        chain.append(e)
        e = e.__cause__ if e.__cause__ is not None else (None if e.__suppress_context__ else e.__context__)
    blocks = [
        "Traceback (most recent call last):\n" + "".join(traceback.format_tb(x.__traceback__))
        + f"{type(x).__name__}: {short_error(x)}\n"
        for x in reversed(chain)
    ]
    return "\nThe above exception led to the following one:\n\n".join(blocks)


SHORT_ERROR_LIMIT = 2000  # characters short_error keeps


def short_error(e: BaseException) -> str:
    msg = str(e).strip()
    diag = getattr(e, "diag", None)
    if diag is not None and getattr(diag, "message_primary", None):
        msg = diag.message_primary
        if diag.message_detail:
            msg += f" DETAIL: {diag.message_detail}"
        if diag.message_hint:
            msg += f" HINT: {diag.message_hint}"
    return clip(msg, SHORT_ERROR_LIMIT)
