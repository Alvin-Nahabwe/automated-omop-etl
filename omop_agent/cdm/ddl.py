"""Create the CDM, vocabulary and ETL working tables in PostgreSQL.

Uses the official OHDSI v5.4 PostgreSQL DDL. Vocabulary tables go to ``vocab_schema`` and all
other tables to ``cdm_schema`` (they may be the same schema). The ETL schema also gets the
helper functions the compiled ETL SQL calls (``etl/functions.sql``).
"""

from __future__ import annotations

import hashlib
import re
from importlib import resources

import psycopg

from ..db import Schemas, ensure_schema, execute, fetch_all, qi, scalar, short_error, table_exists
from .spec import RESOURCE_PKG, load_cdm_spec

_CREATE = re.compile(r"CREATE TABLE @cdmDatabaseSchema\.(\w+)\s*\((.*?)\);", re.S | re.I)
_PK = re.compile(r"ALTER TABLE @cdmDatabaseSchema\.(\w+)\s+ADD CONSTRAINT (\w+) PRIMARY KEY \((\w+)\);", re.I)


def _ddl_text(name: str) -> str:
    return resources.files(RESOURCE_PKG).joinpath(name).read_text(encoding="utf-8")


def cdm_create_statements(schemas: Schemas) -> dict[str, str]:
    """Map table name -> CREATE TABLE statement in the right schema."""
    spec = load_cdm_spec()
    out: dict[str, str] = {}
    for m in _CREATE.finditer(_ddl_text("OMOPCDM_postgresql_5.4_ddl.sql")):
        table, body = m.group(1).lower(), m.group(2)
        schema = schemas.vocab if spec.has_table(table) and spec.table(table).schema_class == "VOCAB" else schemas.cdm
        out[table] = f"CREATE TABLE IF NOT EXISTS {qi(schema)}.{qi(table)} ({body});"
    return out


def schema_for(table: str, schemas: Schemas) -> str:
    spec = load_cdm_spec()
    if spec.has_table(table) and spec.table(table).schema_class == "VOCAB":
        return schemas.vocab
    return schemas.cdm


def create_cdm_tables(
    conn: psycopg.Connection,
    schemas: Schemas,
    include_vocab: bool = True,
    drop_existing: bool = False,
) -> list[str]:
    """Create any missing CDM tables. Returns the tables created."""
    spec = load_cdm_spec()
    for s in {schemas.cdm, schemas.vocab}:
        ensure_schema(conn, s)
    created = []
    for table, stmt in cdm_create_statements(schemas).items():
        is_vocab = spec.has_table(table) and spec.table(table).schema_class == "VOCAB"
        if is_vocab and not include_vocab:
            continue
        schema = schemas.vocab if is_vocab else schemas.cdm
        if drop_existing and not is_vocab:
            execute(conn, f"DROP TABLE IF EXISTS {qi(schema)}.{qi(table)} CASCADE")
        if not table_exists(conn, schema, table):
            execute(conn, stmt)
            created.append(table)
    return created


def add_primary_keys(conn: psycopg.Connection, schemas: Schemas, tables: list[str] | None = None) -> None:
    """Add the official primary keys (after loading; duplicate keys raise)."""
    for m in _PK.finditer(_ddl_text("OMOPCDM_postgresql_5.4_primary_keys.sql")):
        table, cname, col = m.group(1).lower(), m.group(2), m.group(3)
        if tables is not None and table not in tables:
            continue
        schema = schema_for(table, schemas)
        exists = scalar(
            conn,
            "SELECT 1 FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace "
            "WHERE n.nspname = %s AND c.conname = %s",
            (schema, cname),
        )
        if exists:
            continue
        execute(conn, f"ALTER TABLE {qi(schema)}.{qi(table)} ADD CONSTRAINT {qi(cname)} PRIMARY KEY ({qi(col)})")


# The id maps give each source key its CDM id. A key that did not become a row is moved to the
# matching *_retired table with its id, and gets that id back when it returns, so ids are never
# reused or lost. id_high_water keeps the largest id a table had before records were moved out of
# it (rewritten by the step that uses it), and build_facts holds values that one build step derives
# for later steps (emptied at the start of every build, like the CDM tables).
ETL_TABLES = {
    "person_map": """
        CREATE TABLE IF NOT EXISTS {etl}.person_map (
            source_value text PRIMARY KEY,
            person_id integer NOT NULL UNIQUE
        )""",
    "visit_map": """
        CREATE TABLE IF NOT EXISTS {etl}.visit_map (
            source_value text PRIMARY KEY,
            visit_occurrence_id integer NOT NULL UNIQUE,
            person_source_value text
        )""",
    "person_map_retired": """
        CREATE TABLE IF NOT EXISTS {etl}.person_map_retired (
            source_value text PRIMARY KEY,
            person_id integer NOT NULL UNIQUE
        )""",
    "visit_map_retired": """
        CREATE TABLE IF NOT EXISTS {etl}.visit_map_retired (
            source_value text PRIMARY KEY,
            visit_occurrence_id integer NOT NULL UNIQUE,
            person_source_value text
        )""",
    "id_high_water": """
        CREATE TABLE IF NOT EXISTS {etl}.id_high_water (
            table_name text PRIMARY KEY,
            max_id bigint NOT NULL
        )""",
    "build_facts": """
        CREATE TABLE IF NOT EXISTS {etl}.build_facts (
            name text NOT NULL,
            value text
        )""",
    "source_to_concept_map": """
        CREATE TABLE IF NOT EXISTS {etl}.source_to_concept_map (
            source_code varchar(255) NOT NULL,
            source_concept_id integer NOT NULL DEFAULT 0,
            source_vocabulary_id varchar(50) NOT NULL,
            source_code_description varchar(255),
            target_concept_id integer NOT NULL,
            target_vocabulary_id varchar(20),
            valid_start_date date NOT NULL DEFAULT DATE '1970-01-01',
            valid_end_date date NOT NULL DEFAULT DATE '2099-12-31',
            invalid_reason varchar(1),
            PRIMARY KEY (source_vocabulary_id, source_code, target_concept_id)
        )""",
}


def _functions_sql() -> str:
    return resources.files("omop_agent.etl").joinpath("functions.sql").read_text(encoding="utf-8")


# The version stamp of etl/functions.sql: its content, so any change to the file installs it again.
FUNCTIONS_VERSION = hashlib.sha256(_functions_sql().encode()).hexdigest()[:16]
# The names of the functions etl/functions.sql defines.
_DEFINED_FUNCTIONS = sorted(set(re.findall(r"CREATE OR REPLACE FUNCTION \{etl\}\.(\w+)\s*\(", _functions_sql())))


def _signature(name: str, params: str) -> str:
    """``name(type, ...)`` of a ``CREATE FUNCTION`` parameter list, as ``to_regprocedure`` reads
    it: the input parameters' types, without their names, defaults or OUT parameters."""
    types = []
    for param in filter(None, (p.strip() for p in params.split(","))):
        words = re.split(r"\s+(?:DEFAULT\b|=)", param, maxsplit=1, flags=re.I)[0].split()
        if words[0].upper() == "OUT":
            continue
        if words[0].upper() in ("IN", "INOUT", "VARIADIC"):
            words = words[1:]
        types.append(" ".join(words[1:]))
    return f"{name}({', '.join(types)})"


# The signatures of the functions etl/functions.sql defines, schema left out (``try_date(text, text, text)``).
_DEFINED_SIGNATURES = sorted({_signature(n, a) for n, a in re.findall(
    r"CREATE OR REPLACE FUNCTION \{etl\}\.(\w+)\s*\(([^()]*)\)", _functions_sql())})


def installed_functions_version(conn: psycopg.Connection, schemas: Schemas) -> str | None:
    """The version of the helper functions installed in the ETL schema (None: not installed)."""
    probe = f"{qi(schemas.etl)}.omop_agent_functions_version()"
    if scalar(conn, "SELECT to_regprocedure(%s) IS NOT NULL", (probe,)) is not True:
        return None
    return scalar(conn, f"SELECT {probe}")


def install_etl_functions(conn: psycopg.Connection, schemas: Schemas, role: str | None = None) -> bool:
    """Install the helper functions the compiled SQL calls (``etl/functions.sql``) into the ETL
    schema, unless that version is there already. Returns True when they were installed.

    Every installed function of those names is dropped first, because ``CREATE OR REPLACE
    FUNCTION`` cannot change a parameter name or the return type. Dropping (and replacing) a
    function needs its ownership, so a version change must be installed once by the role that owns
    them; a build that only finds them installed needs EXECUTE (PUBLIC has it by default; with
    ``role`` it is also granted to that role)."""
    if installed_functions_version(conn, schemas) == FUNCTIONS_VERSION:
        return False
    sql = schemas.render(_functions_sql()).replace("{functions_version}", FUNCTIONS_VERSION)
    try:
        with conn.transaction():  # a savepoint: the error below is raised with the transaction usable
            installed = fetch_all(conn, """
                SELECT p.proname, pg_get_function_identity_arguments(p.oid) AS args
                FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = %s AND p.proname = ANY(%s)""", (schemas.etl, _DEFINED_FUNCTIONS))
            for f in installed:  # compiled SQL is not stored, so nothing depends on them
                execute(conn, f"DROP FUNCTION {qi(schemas.etl)}.{qi(f['proname'])}({f['args']})")
            execute(conn, sql)
    except psycopg.errors.InsufficientPrivilege as e:
        raise psycopg.errors.InsufficientPrivilege(
            f"the ETL helper functions in schema {schemas.etl} belong to another role and must be updated: run "
            f"`omop-agent build` once as their owner ({short_error(e)})"
        ) from e
    if role and scalar(conn, "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)):
        execute(conn, f"GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA {qi(schemas.etl)} TO {qi(role)}")
    return True


def create_etl_tables(conn: psycopg.Connection, schemas: Schemas, role: str | None = None) -> list[str]:
    """Create any missing ETL working tables, and install the ETL helper functions
    (``install_etl_functions``). Returns the tables created.

    With ``role`` (``target.etl_role``), the role gets SELECT, INSERT and DELETE on the tables this
    call creates, so a table that a new version adds does not fail the next build run under the
    role. Grants on existing tables are left to the administrator."""
    ensure_schema(conn, schemas.etl)
    created = []
    for table, stmt in ETL_TABLES.items():
        if not table_exists(conn, schemas.etl, table):
            execute(conn, schemas.render(stmt))
            created.append(table)
    # a role that does not exist fails every step with a clear error when the build sets it
    if role and created and scalar(conn, "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)):
        for table in created:
            execute(conn, f"GRANT SELECT, INSERT, DELETE ON {qi(schemas.etl)}.{qi(table)} TO {qi(role)}")
    install_etl_functions(conn, schemas, role)
    return created


def truncate_cdm_tables(conn: psycopg.Connection, schemas: Schemas, tables: list[str]) -> None:
    for t in tables:
        if table_exists(conn, schemas.cdm, t):
            execute(conn, f"TRUNCATE TABLE {qi(schemas.cdm)}.{qi(t)}")
