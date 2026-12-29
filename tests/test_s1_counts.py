"""The repair agent's counting tool: counts are decided by people, and no answer, refusal or pair of
answers tells whether fewer than five people have a value."""

from __future__ import annotations

import itertools
import random

import pytest

from conftest import DB_URL, _drop, _new_schemas
from omop_agent.config import ProjectConfig
from omop_agent.db import connect, execute, qi
from omop_agent.models import CustomSQL, ETLSpec
from omop_agent.people import PeopleLinks, PersonLink
from omop_agent.quality.counting import HISTORY_JSON, MAX_ANSWERS
from omop_agent.quality.repair import RepairState, build_repair_tools
from omop_agent.workspace import Workspace

pytestmark = pytest.mark.postgres

LINKS = PeopleLinks(tables={
    "visits": PersonLink(link="person", column="hosp_no"),
    "beds": PersonLink(link="not_people"),
    "extra": PersonLink(),
})


@pytest.fixture
def db(tmp_path):
    conn = connect(DB_URL)
    schemas = _new_schemas()
    for name in (schemas.src, schemas.cdm, schemas.vocab, schemas.etl):
        execute(conn, f"CREATE SCHEMA {qi(name)}")
    conn.commit()
    yield conn, schemas, tmp_path
    conn.rollback()
    conn.close()
    _drop(schemas)


def _spec(expression="v.hosp_no", **kw) -> ETLSpec:
    return ETLSpec.model_validate({
        "person_key": {"table": "visits", "expression": "hosp_no"},
        "table_mappings": [{
            "target_table": "condition_occurrence", "source": {"table": "visits", "alias": "v"},
            "fields": [{"target_field": "person_id", "kind": "person_id", "expression": expression},
                       {"target_field": "condition_source_value", "kind": "column", "expression": "v.dx"}]}], **kw})


def _load(conn, schemas, visits: list[tuple], columns=("hosp_no", "dx", "clinic", "closed")) -> None:
    table = f"{qi(schemas.src)}.visits"
    execute(conn, f"DROP TABLE IF EXISTS {table}")
    execute(conn, f"CREATE TABLE {table} ({', '.join(f'{qi(c)} text' for c in columns)})")
    with conn.cursor() as cur:
        cur.executemany(f"INSERT INTO {table} VALUES ({', '.join(['%s'] * len(columns))})", visits)
    conn.commit()


def _tool(conn, schemas, tmp_path, *, spec=None, links=LINKS, ws=None, **privacy):
    cfg = ProjectConfig.model_validate({
        "name": "x", "source": {"type": "csv", "path": "."}, "target": {"url": "postgresql://unused"},
        "workdir": str(tmp_path / "work"), "privacy": privacy})
    state = RepairState(spec=spec or _spec(), conn=conn, schemas=schemas, cfg=cfg, link_columns={}, links=links, ws=ws)
    return next(t for t in build_repair_tools(state) if t.name == "count_records").invoke


def _where(column, op, value=None):
    f = {"column": column, "op": op}
    return f | ({"values": value} if isinstance(value, list) else {"value": value} if value is not None else {})


def _people(n, dx, clinic="A", start=0, visits=1):
    return [(f"H{start + i}", dx, clinic, None) for i in range(n) for _ in range(visits)]


def test_one_person_with_many_visits_is_one_person(db):
    conn, schemas, tmp = db
    _load(conn, schemas, _people(40, "MALARIA") + _people(1, "HIV", start=90, visits=12) + _people(30, "TB", start=50))
    count = _tool(conn, schemas, tmp)
    out = count({"table": "src.visits", "group_by": ["dx"]})
    assert "MALARIA" in out and "about 40" in out and "TB" in out and "HIV" not in out
    assert "one or more groups are withheld" in out and "12" not in out
    hiv = count({"table": "src.visits", "filters": [_where("dx", "=", "HIV")]})
    none = count({"table": "src.visits", "filters": [_where("dx", "=", "HIW")]})
    assert "not shown" in hiv and hiv.replace("HIV", "HIW") == none


def test_no_answer_depends_on_whether_somebody_has_a_rare_value(db):
    """The same questions are asked where nobody, one person and four people have the value. The
    people are the same: only their diagnosis is another. A group of the diagnoses is left out, since
    it says that some are withheld."""
    conn, schemas, tmp = db
    values = ["MALARIA", "TB", "HIV", "NOBODY"]
    questions = [[_where("dx", "=", v)] for v in values]
    questions += [[_where("dx", "<>", v)] for v in values]
    questions += [[_where("dx", op, list(vs))] for op in ("in", "not_in") for n in (2, 3) for vs in itertools.combinations(values, n)]
    questions += [[_where("dx", "is_null")], [_where("dx", "not_null")], []]
    questions += [[_where("dx", op, "H%")] for op in ("like", ">", "<", ">=", "<=")]
    random.Random(4).shuffle(questions)
    said = []
    for rare in (0, 1, 4):
        others = [("O%d" % i, "HIV" if i < rare else None, "A", None) for i in range(20)]
        _load(conn, schemas, _people(40, "MALARIA") + _people(30, "TB", start=50) + others)
        count = _tool(conn, schemas, tmp / str(rare))
        said.append([count({"table": "src.visits", "filters": q}) for q in questions])
    assert said[0] == said[1] == said[2]
    assert any("about 40" in s for s in said[0])


def test_two_counts_that_differ_by_one_person_are_not_both_answered(db):
    conn, schemas, tmp = db
    rows = [(f"H{i}", "MALARIA", "A", "yes") for i in range(39)] + [("H39", "MALARIA", "A", None)]
    rows += [(f"H{i}", "TB", "B", None) for i in range(50, 80)]
    _load(conn, schemas, rows)
    ask = {"malaria": [_where("dx", "=", "MALARIA")], "closed": [_where("closed", "=", "yes")],
           "clinic": [_where("clinic", "=", "A")]}
    for first, second in itertools.permutations(ask, 2):
        count = _tool(conn, schemas, tmp)
        assert "about 40" in count({"table": "src.visits", "filters": ask[first]}), first
        assert "not shown" in count({"table": "src.visits", "filters": ask[second]}), (first, second)
        assert "about 40" in count({"table": "src.visits", "filters": ask[first]}), first  # the same question again
    count = _tool(conn, schemas, tmp)  # one of its filters leaves one person out
    assert "not shown" in count({"table": "src.visits", "filters": ask["malaria"] + ask["closed"]})
    out = count({"table": "src.visits", "group_by": ["dx"], "filters": ask["closed"]})
    assert "MALARIA" not in out and "withheld" in out


def test_a_question_asked_again_after_a_rebuild_is_held_to_its_new_answer(db):
    conn, schemas, tmp = db
    ws = Workspace(tmp / "work")
    closed, malaria = [_where("closed", "=", "yes")], [_where("dx", "=", "MALARIA")]
    _load(conn, schemas, [(f"H{i}", "TB", "A", "yes" if i < 200 else None) for i in range(230)])
    assert "about 200" in _tool(conn, schemas, tmp, ws=ws)({"table": "src.visits", "filters": closed})
    _load(conn, schemas, [(f"H{i}", "MALARIA", "A", "yes" if i < 44 else None) for i in range(45)]
          + _people(30, "TB", start=50))
    count = _tool(conn, schemas, tmp, ws=ws)
    assert "about 40" in count({"table": "src.visits", "filters": closed})
    assert "not shown" in count({"table": "src.visits", "filters": malaria})
    _load(conn, schemas, _people(200, "MALARIA") + _people(30, "TB", start=300))  # and a group of a question about groups
    ws = Workspace(tmp / "groups")
    assert "about 200" in _tool(conn, schemas, tmp, ws=ws)({"table": "src.visits", "group_by": ["dx"]})
    _load(conn, schemas, [(f"H{i}", "MALARIA", "A", "yes") for i in range(44)] + [("H44", "FLU", "A", "yes")]
          + _people(30, "TB", start=50))
    count = _tool(conn, schemas, tmp, ws=ws)
    assert "about 40" in count({"table": "src.visits", "group_by": ["dx"]})
    assert "not shown" in count({"table": "src.visits", "filters": closed})


def test_groups_are_held_to_the_earlier_answers(db):
    conn, schemas, tmp = db
    rows = [(f"H{i}", "MALARIA", "A", "yes" if i < 38 else "no") for i in range(40)]
    rows += [(f"H{i}", "TB", "A", "yes" if i < 70 else "no") for i in range(50, 90)]
    _load(conn, schemas, rows)
    count = _tool(conn, schemas, tmp)
    assert "MALARIA" in count({"table": "src.visits", "group_by": ["dx"]})
    out = count({"table": "src.visits", "group_by": ["dx", "closed"]})
    # 2 people with malaria are not closed; they are all that TB leaves out of those not closed
    assert "MALARIA" not in out and "TB | yes" in out and "TB | no" not in out


def test_a_group_withheld_once_stays_withheld_when_asked_again(db):
    """H99 alone has malaria rows at clinic B: with the count of clinic A, that of malaria would give them."""
    conn, schemas, tmp = db
    rows = _people(40, "MALARIA") + [("H99", "MALARIA", "B", None)] * 25 + _people(60, "TB", "C", start=100, visits=3)
    _load(conn, schemas, rows)
    count, ask = _tool(conn, schemas, tmp), {"table": "src.visits", "group_by": ["dx"]}
    assert "about 40" in count({"table": "src.visits", "filters": [_where("clinic", "=", "A")]})
    said = [count(ask) for _ in range(3)] + [count({**ask, "limit": 3})]
    assert all("MALARIA" not in s and "TB" in s and "withheld" in s for s in said), said


def test_groups_shown_by_a_higher_limit_count_as_answers(db):
    conn, schemas, tmp = db
    rows = _people(40, "MALARIA") + [("H99", "MALARIA", "B", None)] * 25 + _people(60, "TB", "C", start=100, visits=3)
    _load(conn, schemas, rows)
    count, ask = _tool(conn, schemas, tmp), {"table": "src.visits", "group_by": ["dx"]}
    assert "MALARIA" not in count({**ask, "limit": 1})
    assert "MALARIA" in count({**ask, "limit": 50})
    assert "MALARIA" in count({**ask, "limit": 50}), "an answer is repeated"
    assert "not shown" in count({"table": "src.visits", "filters": [_where("clinic", "=", "A")]})


def test_earlier_answers_are_kept_with_the_project(db):
    conn, schemas, tmp = db
    _load(conn, schemas, [(f"H{i}", "MALARIA" if i else "TB", "A", None) for i in range(40)] + _people(20, "TB", "B", start=50))
    ws = Workspace(tmp / "work")
    count = _tool(conn, schemas, tmp, ws=ws)
    assert "about 40" in count({"table": "src.visits", "filters": [_where("clinic", "=", "A")]})
    assert (ws.root / HISTORY_JSON).exists()
    later = _tool(conn, schemas, tmp, ws=ws)
    assert "not shown" in later({"table": "src.visits", "filters": [_where("dx", "=", "MALARIA")]})
    # other links count other people: the earlier answers were about something else
    links = LINKS.model_copy(update={"tables": {**LINKS.tables, "visits": PersonLink(link="not_people")}})
    assert "about 40" in _tool(conn, schemas, tmp, ws=ws, links=links)(
        {"table": "src.visits", "filters": [_where("dx", "=", "MALARIA")]})
    (ws.root / HISTORY_JSON).write_text("{")
    assert "REFUSED" in _tool(conn, schemas, tmp, ws=ws)({"table": "src.visits"})


def test_a_table_answers_only_so_many_counts(db):
    conn, schemas, tmp = db
    _load(conn, schemas, _people(40, "MALARIA") + _people(30, "TB", start=50))
    count = _tool(conn, schemas, tmp)
    assert "MALARIA" in count({"table": "src.visits", "group_by": ["dx"]})
    for i in range(MAX_ANSWERS - 1):
        assert "REFUSED" not in count({"table": "src.visits", "group_by": ["clinic"], "filters": [
            _where("dx", "in", ["MALARIA", "TB"] * (1 + i % 5) + ["TB"] * (i // 5))]})
    assert "REFUSED: 60 counts" in count({"table": "src.visits"})
    assert "MALARIA" in count({"table": "src.visits", "group_by": ["dx"]})  # an earlier question again


def test_a_table_nobody_linked_to_people_is_not_counted(db):
    conn, schemas, tmp = db
    _load(conn, schemas, _people(40, "MALARIA"))
    for table in ("extra", "beds"):
        execute(conn, f"CREATE TABLE {qi(schemas.src)}.{table} AS SELECT clinic AS ward FROM {qi(schemas.src)}.visits")
    conn.commit()
    count = _tool(conn, schemas, tmp)
    assert "nobody has said" in count({"table": "src.extra"}) and "about 40" in count({"table": "src.beds"})
    assert "nobody has said" in _tool(conn, schemas, tmp, links=None)({"table": "src.visits"})


def test_the_cdm_is_counted_only_by_confirmed_people(db):
    conn, schemas, tmp = db
    _load(conn, schemas, _people(40, "MALARIA"))
    cdm = qi(schemas.cdm)
    execute(conn, f"CREATE TABLE {cdm}.condition_occurrence AS SELECT row_number() OVER () AS condition_occurrence_id, "
                  f"substr(hosp_no, 2)::bigint AS person_id, dx AS condition_source_value FROM {qi(schemas.src)}.visits")
    execute(conn, f"CREATE TABLE {cdm}.care_site (care_site_id int, care_site_name text)")
    conn.commit()
    ask = {"table": "cdm.condition_occurrence", "group_by": ["condition_source_value"]}
    assert "MALARIA" in _tool(conn, schemas, tmp)(ask)
    assert "MALARIA" in _tool(conn, schemas, tmp, spec=_spec('v."hosp_no"::text'))(ask)
    for expression in ("v.visit_no", "v.hosp_no || v.clinic", "COALESCE(v.hosp_no, v.visit_no)"):
        out = _tool(conn, schemas, tmp, spec=_spec(expression))(ask)
        assert out.startswith("REFUSED") and "person_id" in out, expression
    custom = {"name": "x", "target_table": "condition_occurrence", "sql": "SELECT 1", "rationale": "", "reviewed": True}
    custom = {k: v for k, v in custom.items() if k in CustomSQL.model_fields}
    assert "custom SQL" in _tool(conn, schemas, tmp, spec=_spec(custom_sql=[custom]))(ask)
    assert "name no person" in _tool(conn, schemas, tmp)({"table": "cdm.care_site"})
    # an edit of the round does not change who the loaded records are about
    cfg_tool = _tool(conn, schemas, tmp, spec=_spec("v.visit_no"))
    assert cfg_tool(ask).startswith("REFUSED")


def test_names_and_long_numbers_are_not_shown_as_groups(db):
    conn, schemas, tmp = db
    _load(conn, schemas, _people(40, "MALARIA", "Jane Achieng") + _people(30, "TB", "0712345678", start=50)
          + _people(20, "TB", "Ward 3", start=90))
    out = _tool(conn, schemas, tmp)({"table": "src.visits", "group_by": ["clinic"]})
    assert "Ward 3" in out and "Achieng" not in out and "0712345678" not in out and "withheld" in out
    out = _tool(conn, schemas, tmp, not_pii_columns=["visits.clinic"])({"table": "src.visits", "group_by": ["clinic"]})
    assert "0712345678" in out


def test_dates_of_birth_are_not_counted(db):
    conn, schemas, tmp = db
    _load(conn, schemas, [(f"H{i}", "TB", "1980-01-01", None) for i in range(40)], ("hosp_no", "dx", "dob", "closed"))
    execute(conn, f"CREATE TABLE {qi(schemas.cdm)}.person (person_id int, year_of_birth int, birth_datetime timestamp)")
    conn.commit()
    count = _tool(conn, schemas, tmp)
    assert "a date of birth" in count({"table": "src.visits", "group_by": ["dob"]})
    assert "a date of birth" in count({"table": "cdm.person", "filters": [_where("birth_datetime", "is_null")]})
    assert "a date of birth" not in count({"table": "cdm.person", "group_by": ["year_of_birth"]})
