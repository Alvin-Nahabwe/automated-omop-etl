"""Which staging-schema columns a table mapping's values read, as the database records it.

``privacy.pii_references`` finds direct identifiers by reading the SQL text for ``alias.column``,
and SQL has other ways to name a column. Here the database itself says what a query reads: the
expressions are put in a temporary view over the mapping's tables (never executed, and always
rolled back), and the view's dependencies (``pg_depend``) list each column it reads, however it
was written. A read of a whole row (``to_jsonb(i)``, ``i::text``) is recorded there only for some
queries, so whole-row references are taken from the stored query itself, and a canary checks on
every call that they still can be. Whatever cannot be decided raises :class:`IdentifierCheckError`,
and every caller refuses what it was checking. A database that cannot run a check at all (a lost
connection, a lock wait or statement timeout, the server's limits) raises its own error instead:
that is not a fact about the SQL, and the caller's stage fails as for any other database error.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Collection, Sequence

import psycopg
from psycopg.rows import tuple_row

from .cdm.ddl import _DEFINED_SIGNATURES, create_etl_tables
from .config import ProjectConfig
from .db import Schemas, execute, qi, rollback_only, short_error
from .etl.session import apply_session
from .models import KeySpec, TableMapping
from .vocab.evaluate import paren, source_from_sql, source_ref

# a reference to a whole row in a stored query (PostgreSQL's node text): its type is the row type
_WHOLE_ROW = re.compile(r"\{VAR :varno \d+ :varattno 0 :vartype (\d+)")
TIMEOUT_MS = 30_000
# PostgreSQL's volatile functions that change and read nothing outside their own result (random
# numbers, the clock): every other volatile function of PostgreSQL or of an extension is refused.
# Any other, including one a new PostgreSQL release adds, is refused until it is judged and listed
# here; tests/test_design.py checks that each listed one exists and is volatile.
VOLATILE_ALLOWED = ("random", "random_normal", "gen_random_uuid", "clock_timestamp", "timeofday",
                    "array_sample", "array_shuffle")


class IdentifierCheckError(Exception):
    """The columns a mapping reads could not be determined."""


# SQLSTATE classes of the errors the database raises about the SQL it is given: it does not compile
# (42: syntax, unknown names, and permissions on what it names where ``about_the_sql`` counts them;
# 22: a value no type accepts; 0A: a feature PostgreSQL does not have; 3F: an unknown schema; 21 and
# 54: too many values or columns).
# Any other error while a check runs (a lost connection, a lock wait or statement timeout, the
# server's limits, a deadlock, a shutdown) says nothing about the SQL, and is raised as it is: the
# caller's stage fails as it does for other database errors, and the SQL is not called a defect.
_SQL_CLASSES = ("0A", "21", "22", "3F", "42", "54")


class _Unreadable(Exception):
    """The database refused to read the SQL itself (``error``, one of :data:`_SQL_CLASSES`)."""

    def __init__(self, error: psycopg.Error) -> None:
        super().__init__(short_error(error))
        self.error = error


INSUFFICIENT_PRIVILEGE = "42501"


def about_the_sql(e: psycopg.Error, *, permission_is_sql: bool) -> bool:
    """Whether the database refused the SQL a check reads (its SQLSTATE class is one of
    :data:`_SQL_CLASSES`), not the work of checking it. An error without an SQLSTATE comes from the
    client library (a lost or closed connection, ...), never from the database reading the SQL (a NUL
    character in a prepared statement is a 42601).

    A refused permission (42501) depends on the role the check runs as, which the caller states:

    - ``permission_is_sql=True`` for the scope and identifier checks (:func:`mapping_scope` and
      :func:`identifier_reads`), which run as ``target.etl_role`` when one is set. That role's
      grants define what spec SQL may read, so a refused permission means the SQL names something
      outside them: it is about the SQL. Without one they run as the connection's role, and a
      refused permission still counts as about the SQL: the edit is refused, not the run stopped.
    - ``permission_is_sql=False`` for a check that runs as the connection's role (the repair's
      validity check, plan, dry-run counts and their setup). That role must be able to read
      everything the scope allows, so a refused permission means its grants are wrong, which says
      nothing about the SQL: the caller stops."""
    if not e.sqlstate or e.sqlstate[:2] not in _SQL_CLASSES:
        return False
    return permission_is_sql or e.sqlstate != INSUFFICIENT_PRIVILEGE


def _view_of(conn: psycopg.Connection, name: str, select: str) -> int:
    """:func:`_create_view`, raising :class:`_Unreadable` when the SQL itself is refused and the
    database's error when the database could not do the work."""
    try:
        return _create_view(conn, name, select)
    except psycopg.Error as e:
        if about_the_sql(e, permission_is_sql=True):  # read as target.etl_role (_check_scope, identifier_reads)
            raise _Unreadable(e) from e
        raise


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


# PostgreSQL's own functions that read what is outside their arguments (other tables' rows, other
# sessions' queries, the catalogs and statistics, definitions, privileges, the server, the session
# and its transaction), by name, whatever their volatility. tests/test_design.py lists every other
# STABLE function of PostgreSQL, and every IMMUTABLE one of these name roots, so one a new release
# adds is judged.
CATALOG_READERS = (
    r"^((table|schema|database|query|cursor)_to_xml.*|pg_stat_get_.*|pg_get_.*|pg_cursor|pg_prepared_statement"
    r"|pg_mcv_list.*|has_.*_privilege|pg_has_role|pg_relation_.*|pg_tablespace_.*|pg_identify_object.*"
    r"|pg_describe_object|pg_filenode_relation|pg_sequence_.*|pg_options_to_table|pg_event_trigger_.*"
    r"|pg_extension_.*|pg_index.*|pg_column_is_updatable|row_security_active|.*description|.*_is_visible"
    r"|format_type|oidvectortypes|_pg_.*|pg_partition_.*|to_reg.*|inet_(client|server)_.*"
    r"|current_(database|schemas?|setting|user|role|query)|session_user|system_user|getpgusername|version"
    r"|pg_backend_pid|pg_available_.*|pg_conf_load_time|pg_config|pg_current_.*|pg_input_.*|pg_listening_channels"
    r"|pg_postmaster_start_time|pg_settings_get_flags|pg_show_all_settings|pg_trigger_depth|txid_.*"
    r"|pg_snapshot_.*|pg_visible_in_snapshot|pg_xact_.*|pg_jit_available|pg_is_in_recovery|pg_last_.*"
    r"|pg_(safe_snapshot_)?blocking_pids|pg_isolation_test_session_is_blocked|pg_my_temp_schema"
    r"|pg_is_other_temp_schema|pg_notification_queue_usage|pg_collation_for|pg_column_compression"
    r"|pg_ddl_command.*|pg_dependencies.*|pg_ndistinct.*|pg_node_tree.*|aclexplode)$"
)
# PostgreSQL's types that name its own objects (reg*, oid and its vectors), hold catalog names
# (name), print role names (aclitem) or number transactions (xid, xid8): a value of one of them
# turns a number or a string into what the catalogs or the server hold, so spec SQL may not use
# one, or a function that takes or returns one, or a value whose type holds one (an array, a
# domain, a range, or a composite with such a column). The row types of PostgreSQL's own tables
# and views are refused too.
CATALOG_HANDLE_TYPES = r"^_?(reg[a-z]*|oid|oidvector|name|aclitem|xid|xid8)$"
# in a stored query (PostgreSQL's node text): the functions a node calls and the relations it reads
_CALLED = re.compile(r":(funcid|opfuncid|aggfnoid|winfnoid|opno) (\d+)")
_OPNOS = re.compile(r":opnos \(o ([0-9 ]+)\)")
_RELID = re.compile(r":relid (\d+)")
# the type of every node's value (a column, a constant, a cast, a function's result), and the lists
# of column types of a VALUES list or a function in FROM
# (:rctype is a row comparison's kind, not a type)
_TYPED = re.compile(r":(?!rctype )[a-z_]*type(?:id)? (\d+)")
_TYPE_LISTS = re.compile(r":[a-z_]*types \(o ([0-9 ]+)\)")
# a lock on the rows read (FOR UPDATE, FOR SHARE and their variants)
_LOCKS = re.compile(r":hasForUpdate true|:rowMarks \(")
# the functions a stored query calls, operators by the function they run
_PROCS = """procs AS (SELECT unnest(%(funcs)s::oid[]) AS id
                      UNION SELECT oprcode::oid FROM pg_operator WHERE oid = ANY(%(ops)s::oid[]))"""


def _stored_query(conn: psycopg.Connection, view: int) -> str:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT ev_action::text FROM pg_rewrite WHERE ev_class = %s", [view])
        return "\n".join(action for (action,) in cur.fetchall())


def _listed_types(query: str) -> set[int]:
    """The types in the column type lists of a stored query."""
    return {int(n) for group in _TYPE_LISTS.findall(query) for n in group.split()}


def _types(query: str) -> set[int]:
    """The types of the values in a stored query."""
    return {int(n) for n in _TYPED.findall(query)} | _listed_types(query)


def _calls_and_reads(query: str) -> tuple[set[int], set[int], set[int]]:
    """``(functions, operators, relations)`` named in a stored query: every call of a function,
    operator, aggregate and window function, and every table read, subqueries and CTEs included.
    PostgreSQL records no dependency on its pinned objects (those initdb creates), so these are not
    all in ``pg_depend``."""
    funcs = {int(n) for f, n in _CALLED.findall(query) if f != "opno"}
    ops = {int(n) for f, n in _CALLED.findall(query) if f == "opno"}
    ops |= {int(n) for group in _OPNOS.findall(query) for n in group.split()}
    return funcs, ops, {int(n) for n in _RELID.findall(query)}


def _calls_canary(conn: psycopg.Connection, tag: str) -> None:
    """Fail unless the calls, reads, types and locks of a known query are found in its stored form:
    a function, a window function, an aggregate in a subquery, an operator, the operators of a row
    comparison, a table, the types of nodes and of a column definition list, and a row lock."""
    view = _create_view(conn, f"omop_agent_calls_v_{tag}",
                        "SELECT length(c.relname::text) + count(*) OVER () AS c,"
                        " (SELECT max(x.relpages) FROM pg_catalog.pg_class x) AS m,"
                        " (c.relpages, c.relnatts) < (1, 2) AS r,"
                        " (SELECT y.b FROM json_to_record('{}') AS y(a numeric, b integer)) AS j,"
                        " (SELECT 1 FROM pg_catalog.pg_class z LIMIT 1 FOR SHARE) AS k FROM pg_catalog.pg_class c")
    query = _stored_query(conn, view)
    funcs, ops, rels = _calls_and_reads(query)
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT 'pg_catalog.length(text)'::regprocedure::oid, 'pg_catalog.count()'::regprocedure::oid,"
                    " 'pg_catalog.max(integer)'::regprocedure::oid, 'pg_catalog.+(integer,bigint)'::regoperator::oid,"
                    " 'pg_catalog.<(integer,integer)'::regoperator::oid,"
                    " 'pg_catalog.<(smallint,integer)'::regoperator::oid, 'pg_catalog.pg_class'::regclass::oid")
        row = cur.fetchone()
    # relname is of type name (19), relpages of integer (23), and the cast to text gives text (25);
    # numeric (1700) is only in the column definition list
    if (row is None or not ({row[0], row[1], row[2]} <= funcs and {row[3], row[4], row[5]} <= ops and row[6] in rels)
            or not {19, 23, 25} <= _types(query) or 1700 not in _listed_types(query) or not _LOCKS.search(query)):
        raise IdentifierCheckError("this PostgreSQL version stores queries in a form the check does not read")


def _refuse_what_cannot_be_followed(conn: psycopg.Connection, schemas: Schemas, view: int) -> None:
    """Raise unless everything the view depends on is something whose reads the check sees: a
    table of the source, ETL or vocabulary schema (the schemas spec SQL reads; a view there could
    rename what it reads, and staging makes tables only), a function, operator, type or other
    object PostgreSQL itself defines, an object of an extension in :data:`EXTENSIONS`, or one of
    the build's helper functions in the ETL schema (by signature: another function of the same
    name is not one of them). Any other function may read any table, and its
    reads are not in the view's dependencies. The functions it calls must also act on nothing
    outside the row (no volatile function but :data:`VOLATILE_ALLOWED`, and none of
    :data:`CATALOG_READERS`), every table it reads must be one of those schemas' tables, no value
    it has or function it calls may be of a type :data:`CATALOG_HANDLE_TYPES` refuses, and it may
    lock no row: these are read from the stored query, since PostgreSQL's pinned objects are not in
    its dependencies."""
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
        query = _stored_query(conn, view)
        funcs, ops, rels = _calls_and_reads(query)
        cur.execute(
            f"""WITH {_PROCS}
               SELECT DISTINCT o.type, o.identity FROM procs JOIN pg_proc p ON p.oid = procs.id
               CROSS JOIN LATERAL pg_identify_object('pg_proc'::regclass, p.oid, 0) o
               WHERE (p.provolatile = 'v' AND NOT (p.oid < %(first_normal)s AND p.proname = ANY(%(volatile_ok)s)))
                  OR (p.oid < %(first_normal)s AND p.proname ~ %(readers)s)""",
            {"funcs": sorted(funcs), "ops": sorted(ops), "first_normal": _FIRST_NORMAL_OID,
             "volatile_ok": list(VOLATILE_ALLOWED), "readers": CATALOG_READERS},
        )
        acting = cur.fetchall()
        # every type a value of the query has, or a function it calls takes or returns (OUT columns
        # included), and every type those hold (an array's elements, a domain's base type, a range's
        # subtype, a composite's columns): none may be a catalog-handle type or a row type of
        # PostgreSQL's own tables and views, since printing or reading such a value reads the catalogs
        cur.execute(
            f"""WITH RECURSIVE {_PROCS},
                    reach(oid) AS (
                        SELECT unnest(%(types)s::oid[])
                        UNION SELECT unnest(COALESCE(p.proallargtypes, p.proargtypes::oid[]) || p.prorettype)
                              FROM procs JOIN pg_proc p ON p.oid = procs.id
                        UNION SELECT n.x FROM reach r JOIN pg_type t ON t.oid = r.oid CROSS JOIN LATERAL (
                            SELECT t.typelem UNION ALL SELECT t.typbasetype
                            UNION ALL SELECT a.atttypid FROM pg_attribute a
                                      WHERE a.attrelid = t.typrelid AND a.attnum > 0 AND NOT a.attisdropped
                            UNION ALL SELECT g.rngsubtype FROM pg_range g WHERE g.rngtypid = t.oid
                            UNION ALL SELECT g.rngtypid FROM pg_range g WHERE g.rngmultitypid = t.oid) n(x)
                        WHERE n.x <> 0)
               SELECT 'a value of type ' || format_type(t.oid, NULL) FROM reach JOIN pg_type t ON t.oid = reach.oid
               WHERE t.oid < %(first_normal)s AND (t.typname ~ %(handles)s OR t.typrelid <> 0)""",
            {"types": sorted(_types(query)), "funcs": sorted(funcs), "ops": sorted(ops),
             "first_normal": _FIRST_NORMAL_OID, "handles": CATALOG_HANDLE_TYPES},
        )
        handles = sorted(h for (h,) in cur.fetchall())
        cur.execute(
            """SELECT DISTINCT o.type, o.identity FROM pg_class c
               CROSS JOIN LATERAL pg_identify_object('pg_class'::regclass, c.oid, 0) o
               WHERE c.oid = ANY(%(rels)s::oid[]) AND c.oid <> %(view)s
                 AND NOT (c.relnamespace IN (SELECT oid FROM pg_namespace WHERE nspname = ANY(%(readable)s))
                          AND c.relkind IN ('r', 'p', 'f'))""",
            {"rels": sorted(rels), "view": view, "readable": readable},
        )
        refused += cur.fetchall()
    if acting:
        kind, identity = sorted(acting)[0]
        raise IdentifierCheckError(f"it calls {kind} {identity}, which acts on or reads what is outside the row "
                                   "it is evaluated for (a volatile function, or one that reads other tables, "
                                   "the session, the server or the catalogs), and spec SQL may not")
    if refused:
        kind, identity = sorted(refused)[0]
        raise IdentifierCheckError(f"it uses {kind} {identity}, whose reads the check cannot follow; only the "
                                   "tables of the source, ETL and vocabulary schemas, the database's own functions "
                                   "and the build's helper functions may be used")
    if _LOCKS.search(query):
        raise IdentifierCheckError("it locks the rows it reads (FOR UPDATE or FOR SHARE), and spec SQL may not")
    if handles:
        raise IdentifierCheckError(f"it uses {handles[0]}, which turns values into the names of the database's "
                                   "own objects or reads them, and spec SQL may not")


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
            role = cfg.target.etl_role if cfg is not None else None
            if role:  # names resolve as they do for the build's steps, which run as this role
                execute(conn, f"SET LOCAL ROLE {qi(role)}")
            apply_session(conn, cfg)  # the SQL is read as the build reads it
            _check_canary(conn, tag)
            _calls_canary(conn, tag)
            view = _view_of(conn, f"omop_agent_reads_{tag}", select)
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
    except _Unreadable as e:  # any other database error is raised as it is (_SQL_CLASSES)
        raise IdentifierCheckError(str(e)) from e.error
    return reads


def relations_read(conn: psycopg.Connection, select: str) -> set[tuple[str, str]]:
    """``(schema, table)`` of every relation ``select`` names, subqueries included, as the database
    records it: the query is put in a temporary view (never executed) and its stored form read. A
    table read inside a called function is not seen: refusing such functions is the scope check's
    job (``mapping_scope``), which runs before. Run
    it inside a transaction that is rolled back. Raises ``psycopg.Error`` when the query does not
    compile."""
    view = _create_view(conn, f"omop_agent_relations_{uuid.uuid4().hex[:12]}", select)
    rels = sorted(r for r in _calls_and_reads(_stored_query(conn, view))[2] if r and r != view)
    if not rels:
        return set()
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE c.oid = ANY(%s::oid[])", [rels])
        found = {(n, t) for n, t in cur.fetchall()}
    if len(found) < len(rels):  # a relation the catalog no longer has: report it as read, unnamed
        found.add(("", ""))
    return found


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


# how the validator, the repair agent and the build name a refusal of the scope check
SCOPE_REFUSED = "its SQL may use only the project's source, ETL and vocabulary tables and the allowed functions"


SQL_UNREADABLE = "the database cannot read its SQL"


class SQLScopeError(Exception):
    """The SQL of a mapping or key uses something outside its project (``refused``), or the
    database could not read it (it does not compile): either way it is not planned or run. A
    database that could not run the check raises its own error, not this one. ``str()`` is the reason, with :data:`SCOPE_REFUSED` or :data:`SQL_UNREADABLE`
    in front."""

    def __init__(self, detail: str, refused: bool = True) -> None:
        super().__init__(f"{SCOPE_REFUSED if refused else SQL_UNREADABLE}: {detail}")
        self.detail = detail
        self.refused = refused


def mapping_scope(conn: psycopg.Connection, schemas: Schemas, tm: TableMapping, cfg: ProjectConfig | None = None,
                  timeout_ms: int = TIMEOUT_MS) -> None:
    """Raise :class:`SQLScopeError` unless all the SQL of ``tm`` (every field, the joins with their
    conditions, the filter and the dedup order) reads only the project's source, ETL and vocabulary
    schemas and calls only what :func:`_refuse_what_cannot_be_followed` allows. The database says
    what the query uses: it is put in a temporary view that is never executed and always rolled back."""
    exprs = [f.expression for f in tm.fields
             if f.kind not in ("null", "auto_id") and f.expression and f.expression.strip()]
    select = "SELECT " + (",\n".join(f"{paren(e)} AS c{n}" for n, e in enumerate(exprs)) or "1")
    if tm.dedup_order and tm.dedup_order.strip():  # where the build writes it (compiler: RANK() OVER)
        select += f",\n RANK() OVER (ORDER BY {tm.dedup_order}\n) AS dedup"  # \n: a trailing -- comment
    _check_scope(conn, schemas, f"{select}\n{source_from_sql(tm, cfg.etl if cfg is not None else None)}",
                 cfg, timeout_ms)


def key_scope(conn: psycopg.Connection, schemas: Schemas, key: KeySpec, cfg: ProjectConfig | None = None,
              timeout_ms: int = TIMEOUT_MS) -> None:
    """:func:`mapping_scope` for a person or visit key."""
    _check_scope(conn, schemas, f"SELECT {paren(key.expression)}::text\nFROM {source_ref(key.table)}", cfg, timeout_ms)


def _check_scope(conn: psycopg.Connection, schemas: Schemas, sql: str, cfg: ProjectConfig | None,
                 timeout_ms: int) -> None:
    try:
        with rollback_only(conn, timeout_ms):
            with conn.transaction():  # the helpers this release defines, as the build installs them
                create_etl_tables(conn, schemas)
            role = cfg.target.etl_role if cfg is not None else None
            if role:  # names resolve as they do for the build's steps, which run as this role
                execute(conn, f"SET LOCAL ROLE {qi(role)}")
            apply_session(conn, cfg)  # the SQL is read as the build reads it
            tag = uuid.uuid4().hex[:12]
            _calls_canary(conn, tag)
            view = _view_of(conn, f"omop_agent_scope_{tag}", schemas.render(sql))
            _refuse_what_cannot_be_followed(conn, schemas, view)
    except IdentifierCheckError as e:
        raise SQLScopeError(str(e)) from e
    except _Unreadable as e:  # read by the parser only: its errors quote the SQL, not the data
        raise SQLScopeError(str(e), refused=False) from e.error
    # any other database error is raised as it is: the database could not run the check, which says
    # nothing about the SQL (_SQL_CLASSES)
