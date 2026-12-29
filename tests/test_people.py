"""The person key: how each source table is linked to the people in it (omop_agent/people.py)."""

from __future__ import annotations

import pytest

from omop_agent.db import execute, fetch_all, fetch_one, qi
from omop_agent.people import (
    PERSON, PeopleLinks, PersonLink, basis, link_errors, link_warnings, people_sql, propose_links,
)
from omop_agent.profiling.loader import stage_source

from conftest import make_config
from people_cases import write_source


def links(**tables: dict) -> PeopleLinks:
    return PeopleLinks(tables={t: PersonLink(**v) for t, v in tables.items()})


# ---- what a table is counted in -------------------------------------------------------


def test_a_table_without_a_decision_is_not_counted():
    assert basis(links(), "visits") is None
    assert basis(links(visits={"link": "undecided"}), "visits") is None


def test_a_table_that_describes_no_people_is_counted_in_rows():
    assert basis(links(clinics={"link": "not_people"}), "clinics") == "rows"


def test_a_table_linked_through_another_is_counted_in_people_only_if_that_one_is():
    through = {"link": "through", "column": "visit_id", "table": "visits", "parent_column": "visit_id"}
    assert basis(links(visits={"link": "person", "column": "study"}, diagnoses=through), "diagnoses") == "people"
    assert basis(links(visits={"link": "undecided"}, diagnoses=through), "diagnoses") is None
    assert basis(links(visits={"link": "not_people"}, diagnoses=through), "diagnoses") is None


def test_links_in_a_circle_are_not_counted():
    circle = links(
        a={"link": "through", "column": "x", "table": "b", "parent_column": "x"},
        b={"link": "through", "column": "x", "table": "a", "parent_column": "x"},
    )
    assert basis(circle, "a") is None


@pytest.mark.parametrize("bad", [
    {"link": "person"}, {"link": "through", "column": "x"}, {"link": "not_people", "column": "x"},
])
def test_an_incomplete_link_is_refused(bad):
    with pytest.raises(ValueError):
        PersonLink(**bad)


# ---- counting in the database ---------------------------------------------------------


@pytest.mark.postgres
def test_people_sql_counts_each_person_once(pg):
    conn, schemas = pg
    src = qi(schemas.src)
    execute(conn, f"CREATE SCHEMA {src}")
    execute(conn, f"CREATE TABLE {src}.visits (visit_id text, study text)")
    execute(conn, f"INSERT INTO {src}.visits VALUES ('1','a1'),('2',' A1 '),('3','b2'),('4',NULL),('5','  ')")
    execute(conn, f"CREATE TABLE {src}.dx (visit_id text, problem text)")
    execute(conn, f"INSERT INTO {src}.dx VALUES ('1','m'),('2','m'),('3','m'),('4','m'),('99','m')")
    chosen = links(visits={"link": "person", "column": "study"},
                   dx={"link": "through", "column": "visit_id", "table": "visits", "parent_column": "visit_id"})

    def count(table):
        return fetch_all(conn, f"SELECT count(*) AS rows, count(DISTINCT omop_person) AS people "
                               f"FROM {people_sql(schemas.src, chosen, table)} t")[0]

    assert count("visits") == {"rows": 5, "people": 2}  # case and spaces do not make another person
    assert count("dx") == {"rows": 5, "people": 2}      # no row is lost or repeated by the link


@pytest.mark.postgres
def test_a_parent_row_shared_by_people_counts_as_one(pg):
    conn, schemas = pg
    src = qi(schemas.src)
    execute(conn, f"CREATE SCHEMA {src}")
    execute(conn, f"CREATE TABLE {src}.cards (card text, study text)")
    execute(conn, f"INSERT INTO {src}.cards VALUES ('k','a'),('k','b')")
    execute(conn, f"CREATE TABLE {src}.stays (card text)")
    execute(conn, f"INSERT INTO {src}.stays VALUES ('k')")
    chosen = links(cards={"link": "person", "column": "study"},
                   stays={"link": "through", "column": "card", "table": "cards", "parent_column": "card"})
    rows = fetch_all(conn, f"SELECT omop_person FROM {people_sql(schemas.src, chosen, 'stays')} t")
    assert len(rows) == 1


# ---- the proposal and its warnings ------------------------------------------------------


@pytest.fixture
def visits_source(pg, tmp_path):
    conn, schemas = pg
    cfg = make_config(tmp_path, write_source(tmp_path / "data"), schemas)
    stage_source(cfg, conn, schemas)
    return conn, schemas, cfg


@pytest.mark.postgres
def test_proposal_for_the_demo_uses_the_individual_everywhere(pg, tmp_path, demo_data_dir):
    conn, schemas = pg
    cfg = make_config(tmp_path, demo_data_dir, schemas)
    stage_source(cfg, conn, schemas)
    proposal, facts = propose_links(conn, schemas.src)
    assert {t: (p.link, p.column) for t, p in proposal.tables.items()} == {
        t: ("person", "individual_id") for t in
        ("clinic_visits", "deaths", "diagnoses", "individuals", "lab_results", "prescriptions", "residency_episodes")}
    assert link_errors(proposal, facts) == []
    assert link_warnings(proposal, facts) == []


@pytest.mark.postgres
def test_proposal_links_a_table_through_its_visit(visits_source):
    conn, schemas, _ = visits_source
    proposal, _ = propose_links(conn, schemas.src)
    assert proposal.tables["diagnoses"] == PersonLink(
        link="through", column="visit_id", table="visits", parent_column="visit_id")
    assert proposal.tables["clinics"].link == "undecided"  # only the owner can say it describes no people


@pytest.mark.postgres
@pytest.mark.parametrize("table, column", [("cards", "card"), ("visits", "card"), ("stays", "card")])
def test_a_card_number_that_people_hold_several_of_is_warned_about(visits_source, table, column):
    conn, schemas, _ = visits_source
    _, facts = propose_links(conn, schemas.src)
    found = link_warnings(links(**{table: {"link": "person", "column": column}}), facts)
    assert [(w.table, w.kind) for w in found] == [(table, "several_per_person")]
    assert "study" in found[0].text and "KC-" not in found[0].text


@pytest.mark.postgres
def test_a_visit_number_is_warned_about(visits_source):
    conn, schemas, _ = visits_source
    _, facts = propose_links(conn, schemas.src)
    for table in ("visits", "diagnoses"):
        kinds = {w.kind for w in link_warnings(links(**{table: {"link": "person", "column": "visit_id"}}), facts)}
        assert kinds & {"several_per_person", "one_per_row"}, table


@pytest.mark.postgres
def test_the_right_key_brings_no_warning(visits_source):
    conn, schemas, _ = visits_source
    _, facts = propose_links(conn, schemas.src)
    right = links(**{t: {"link": "person", "column": "study"} for t in ("people", "cards", "visits")})
    assert link_warnings(right, facts) == []


@pytest.mark.postgres
def test_errors_name_what_does_not_exist(visits_source):
    conn, schemas, _ = visits_source
    _, facts = propose_links(conn, schemas.src)
    wrong = links(visits={"link": "person", "column": "nope"}, gone={"link": "not_people"},
                  stays={"link": "through", "column": "card", "table": "clinics", "parent_column": "code"},
                  clinics={"link": "not_people"})
    text = "\n".join(link_errors(wrong, facts))
    assert "visits.nope" in text and "gone" in text and "stays" in text


@pytest.mark.postgres
def test_a_link_that_finds_few_people_is_warned_about(visits_source):
    conn, schemas, _ = visits_source
    execute(conn, f"UPDATE {qi(schemas.src)}.visits SET study = NULL WHERE visit_id::int % 3 = 0")
    _, facts = propose_links(conn, schemas.src)
    found = link_warnings(links(visits={"link": "person", "column": "study"}), facts)
    assert [w.kind for w in found] == ["rows_without_person"]


@pytest.mark.postgres
def test_facts_hold_no_source_value(visits_source):
    from people_cases import CANARIES

    conn, schemas, _ = visits_source
    _, facts = propose_links(conn, schemas.src)
    text = facts.model_dump_json()
    assert not [c for c in [*CANARIES, "ST0007", "Kisumu"] if c in text]


@pytest.mark.postgres
def test_a_parent_key_that_several_people_have_leads_to_nobody(pg):
    """Visit numbers that restart per site: one person's twelve diagnoses must not become twelve people."""
    conn, schemas = pg
    src = qi(schemas.src)
    execute(conn, f"CREATE SCHEMA {src}")
    execute(conn, f"CREATE TABLE {src}.visits (visit text, person text, site text)")
    execute(conn, f"INSERT INTO {src}.visits SELECT v::text, 'P' || (s * 100 + v), s::text FROM generate_series(1,12) v, generate_series(1,3) s")
    execute(conn, f"CREATE TABLE {src}.dx (visit text, problem text)")
    execute(conn, f"INSERT INTO {src}.dx SELECT v::text, 'rare' FROM generate_series(1,12) v")
    chosen = links(visits={"link": "person", "column": "person"},
                   dx={"link": "through", "column": "visit", "table": "visits", "parent_column": "visit"})
    n = fetch_one(conn, f"SELECT count(DISTINCT {PERSON}) AS n FROM {people_sql(schemas.src, chosen, 'dx')} x")
    assert n["n"] == 0
    _, facts = propose_links(conn, schemas.src)
    assert "rows_without_person" in [w.kind for w in link_warnings(chosen, facts) if w.table == "dx"]


@pytest.mark.postgres
def test_one_person_written_several_ways_is_one_and_no_id_is_nobody(pg):
    conn, schemas = pg
    execute(conn, f"CREATE SCHEMA {qi(schemas.src)}")
    execute(conn, f"CREATE TABLE {qi(schemas.src)}.t (person text)")

    def count(*values):
        execute(conn, f"TRUNCATE {qi(schemas.src)}.t")
        for v in values:
            execute(conn, f"INSERT INTO {qi(schemas.src)}.t VALUES (%s)", [v])
        chosen = links(t={"link": "person", "column": "person"})
        return fetch_one(conn, f"SELECT count(DISTINCT {PERSON}) AS n FROM {people_sql(schemas.src, chosen, 't')} x")["n"]

    assert count("00123", "123", "123.0", " 123 ", "1-23") == 1
    assert count("P-123", "p123", "P/123") == 1
    assert count("UNKNOWN", "N/A", "0", "000", "none", "-", "not known", "99999", "Nil", "?") == 0
    assert count("P1", "P2", "10", "100") == 4
    assert count("X", "Kariobangi") == 1


@pytest.mark.parametrize("name, value", [
    ("patient_achieng_otieno", True), ("c_1961_04_17", True), ("card_778812", True), ("grace_wanjiru", True),
    ("visit_date", False), ("icd10", False), ("sex", False), ("hb_2023", False), ("individual_id", False),
    ("q1_2_a", False), ("date_of_birth", False), ("sha256", False), ("covid19_vaccine_date_2021", False),
])
def test_names_that_could_be_values(name, value):
    from omop_agent.people import looks_like_a_value

    assert looks_like_a_value(name) is value
