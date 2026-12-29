"""Shared fixtures.

Tests marked ``postgres`` need a PostgreSQL database; point ``OMOP_AGENT_TEST_DB_URL`` at one
(the role must be allowed to create schemas). Tests marked ``slow`` (scale measurements) run only
with ``OMOP_AGENT_SLOW_TESTS=1``. Each test gets its own uniquely named schemas,
which are dropped afterwards, so tests can share one database.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

from omop_agent.config import ProjectConfig
from omop_agent.db import Schemas, connect, execute, qi

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures"
FIXTURE_VOCAB = REPO / "omop_agent" / "demo" / "fixtures" / "vocab"
DB_URL = os.environ.get("OMOP_AGENT_TEST_DB_URL")


def pytest_collection_modifyitems(config, items):
    skip_pg = pytest.mark.skip(reason="set OMOP_AGENT_TEST_DB_URL to run PostgreSQL tests")
    skip_slow = pytest.mark.skip(reason="set OMOP_AGENT_SLOW_TESTS=1 to run the slow scale tests")
    for item in items:
        if "postgres" in item.keywords and not DB_URL:
            item.add_marker(skip_pg)
        if "slow" in item.keywords and not os.environ.get("OMOP_AGENT_SLOW_TESTS"):
            item.add_marker(skip_slow)


@pytest.fixture(autouse=True)
def _links_confirmed(request, monkeypatch):
    """Confirm how each table leads to a person as soon as a pipeline asks, so that a test about
    something else runs through. A test marked ``people_gate`` meets the gate as a user does."""
    if request.node.get_closest_marker("people_gate"):
        return
    from omop_agent import people_review
    from omop_agent.approvals import record_approval
    from omop_agent.models import SourceProfile
    from omop_agent.people import (RULE, PeopleFacts, PeopleLinks, PersonLink, TableFacts, links_digest, load_links,
                                   save_facts, save_links)
    from omop_agent.pipeline import Pipeline

    gate = Pipeline._people_gate

    def confirmed(self):
        written = self.ws.profile_json.exists()
        if load_links(self.ws) is None and not written:
            return None  # nothing was staged or profiled: a test of what the later steps say to that
        profile = self.ws.load_json(self.ws.profile_json, SourceProfile) if written else None
        if load_links(self.ws) is None:  # a test that writes the profile itself
            links = PeopleLinks(tables={t.name: PersonLink(link="not_people") for t in profile.tables})
            save_links(self.ws, links)
            save_facts(self.ws, PeopleFacts(tables={
                t.name: TableFacts(rows=t.n_rows, columns=[c.name for c in t.columns]) for t in profile.tables}))
        if profile is not None and profile.rule == RULE and profile.links is None:  # one built by ``counted``
            self.ws.save_json(self.ws.profile_json, profile.model_copy(
                update={"links": links_digest(load_links(self.ws))}))
        people_review.refresh(self.cfg, self.ws)
        record_approval(self.ws, "people", "the test", accept_warnings=True)
        return gate(self)

    monkeypatch.setattr(Pipeline, "_people_gate", confirmed)


@pytest.fixture(scope="session")
def demo_data_dir(tmp_path_factory) -> Path:
    from omop_agent.demo.synth import generate

    d = tmp_path_factory.mktemp("demo_data")
    generate(d, n_people=400, seed=7)
    return d


def _new_schemas() -> Schemas:
    tag = uuid.uuid4().hex[:8]
    return Schemas(cdm=f"t{tag}_cdm", vocab=f"t{tag}_vocab", src=f"t{tag}_src", etl=f"t{tag}_etl", results=f"t{tag}_res")


def _drop(schemas: Schemas) -> None:
    conn = connect(DB_URL, autocommit=True)  # type: ignore[arg-type]
    for s in {schemas.cdm, schemas.vocab, schemas.src, schemas.etl, schemas.results}:
        execute(conn, f"DROP SCHEMA IF EXISTS {qi(s)} CASCADE")
    conn.close()


@pytest.fixture
def pg():
    """(connection, schemas) with fresh, empty schemas."""
    schemas = _new_schemas()
    conn = connect(DB_URL)  # type: ignore[arg-type]
    try:
        yield conn, schemas
    finally:
        conn.rollback()
        conn.close()
        _drop(schemas)


def make_config(tmp_path: Path, data_dir: Path, schemas: Schemas, **llm) -> ProjectConfig:
    return ProjectConfig.model_validate(
        {
            "name": "test",
            "workdir": str(tmp_path / "work"),
            "source": {"type": "csv", "path": str(data_dir)},
            "target": {
                "url": DB_URL or "postgresql://unused",
                "cdm_schema": schemas.cdm,
                "vocab_schema": schemas.vocab,
                "staging_schema": schemas.src,
                "etl_schema": schemas.etl,
                "results_schema": schemas.results,
            },
            "vocabulary": {"athena_dir": str(FIXTURE_VOCAB)},
            "llm": llm or {"provider": "none"},
        }
    )


@pytest.fixture
def staged(pg, tmp_path, demo_data_dir):
    """Demo CSVs staged + fixture vocabulary loaded + CDM/ETL tables created.

    Yields (conn, schemas, cfg).
    """
    from omop_agent.cdm.ddl import create_cdm_tables, create_etl_tables
    from omop_agent.profiling.loader import stage_source
    from omop_agent.vocab.loader import load_athena

    conn, schemas = pg
    cfg = make_config(tmp_path, demo_data_dir, schemas)
    stage_source(cfg, conn, schemas)
    load_athena(conn, schemas, FIXTURE_VOCAB)
    create_cdm_tables(conn, schemas, include_vocab=False)
    create_etl_tables(conn, schemas)
    conn.commit()
    yield conn, schemas, cfg


SQL_LITERAL = "Nakato Sarah"  # a literal of the SQL that was stopped: must not reach a message


def real_lock_wait() -> Exception:
    """A LockNotAvailable raised by the test database, whose ``str()`` carries the statement
    excerpt (LINE 1: ... 'Nakato Sarah' ...), as a real lock wait in a build does."""
    import psycopg

    schema = f"t{uuid.uuid4().hex[:8]}lock"
    admin = connect(DB_URL, autocommit=True)  # type: ignore[arg-type]
    execute(admin, f"CREATE SCHEMA {schema}; CREATE TABLE {schema}.t (name text)")
    holder, waiter = connect(DB_URL), connect(DB_URL)  # type: ignore[arg-type]
    try:
        execute(holder, f"LOCK TABLE {schema}.t IN ACCESS EXCLUSIVE MODE")
        execute(waiter, "SET lock_timeout = 200")
        try:
            execute(waiter, f"SELECT * FROM {schema}.t WHERE name = '{SQL_LITERAL}'")
        except psycopg.errors.LockNotAvailable as e:
            assert SQL_LITERAL in str(e), str(e)  # the raw error does carry the excerpt
            return e
        raise AssertionError("the lock wait did not time out")
    finally:
        for c in (holder, waiter):
            c.rollback()
            c.close()
        execute(admin, f"DROP SCHEMA {schema} CASCADE")
        admin.close()


def real_sql_error() -> Exception:
    """A database error that is not one of the server's limits (an undefined column), raised by the
    test database, whose ``str()`` carries the statement excerpt with SQL_LITERAL."""
    import psycopg

    conn = connect(DB_URL)  # type: ignore[arg-type]
    try:
        execute(conn, f"SELECT '{SQL_LITERAL}' AS n, no_such_column FROM (SELECT 1 AS x) s")
    except psycopg.Error as e:
        assert SQL_LITERAL in str(e), str(e)
        return e
    finally:
        conn.rollback()
        conn.close()
    raise AssertionError("the statement did not fail")


def row_links(conn, schemas):
    """People links that say no staged table describes people, so its values are counted in rows (a
    test about something else than who the rows belong to)."""
    from omop_agent.db import list_tables
    from omop_agent.people import PeopleLinks, PersonLink

    return PeopleLinks(tables={t: PersonLink(link="not_people") for t in list_tables(conn, schemas.src)})


def person_links(conn, schemas):
    """The links the tool proposes, as if the owner had confirmed them."""
    from omop_agent.people import propose_links

    return propose_links(conn, schemas.src)[0]


def row_terms(conn, schemas, spec, *args, **kw):
    """``collect_terms`` with each record counted as another person's (row_links)."""
    from omop_agent.vocab.mapper import collect_terms

    return collect_terms(conn, schemas, spec, *args, links=row_links(conn, schemas), **kw)


def counted(profile):
    """A profile written by hand in a test, as if each record were another person's."""
    from omop_agent.people import RULE

    def people(values):
        return [v.model_copy(update={"people": v.count if v.people is None else v.people}) for v in values]

    lists = ("top_values", "value_shapes", "nonconforming_shapes", "tz_offsets")
    return profile.model_copy(update={"rule": RULE, "tables": [
        t.model_copy(update={"counted_in": t.counted_in or "rows", "columns": [
            c.model_copy(update={x: people(getattr(c, x)) for x in lists}) for c in t.columns]})
        for t in profile.tables]})


def complete_profile(profile, conn, schemas, cfg):
    """``profile`` with every other staged table added as ``profile_staging`` describes it, with no
    column flagged as an identifier: a real profile describes every staged table, and the identifier
    check refuses reads of a table the profile does not describe."""
    from omop_agent.profiling.profiler import profile_staging

    have = {t.name for t in profile.tables}
    extra = [t.model_copy(update={"columns": [c.model_copy(update={"is_pii": False, "pii_reason": None})
                                              for c in t.columns]})
             for t in profile_staging(conn, schemas, cfg, links=row_links(conn, schemas)).tables if t.name not in have]
    return profile.model_copy(update={"tables": [*profile.tables, *extra]})
