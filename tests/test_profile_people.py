"""The profile lists only values that enough different people have, and says why it withholds others."""

from __future__ import annotations

import pytest

from conftest import make_config
from omop_agent.models import ColumnProfile, SourceProfile, TableProfile, ValueFreq
from omop_agent.people import PeopleLinks, PersonLink
from omop_agent.privacy import common, llm_view, profile_prompt_text
from omop_agent.profiling.loader import stage_source
from omop_agent.profiling.profiler import profile_staging
from omop_agent.workspace import utcnow
from people_cases import CANARIES, FEW, SHARED_NAME, write_source

VISIT = {"link": "through", "column": "visit_id", "table": "visits", "parent_column": "visit_id"}
CARD = {"link": "through", "column": "card", "table": "cards", "parent_column": "card"}
STUDY = {"link": "person", "column": "study"}
RIGHT = {"people": STUDY, "cards": STUDY, "visits": STUDY, "diagnoses": VISIT, "stays": CARD,
         "clinics": {"link": "not_people"}}


def links(tables: dict) -> PeopleLinks:
    return PeopleLinks(tables={t: PersonLink(**v) for t, v in tables.items()})


@pytest.fixture
def source(pg, tmp_path):
    conn, schemas = pg
    cfg = make_config(tmp_path, write_source(tmp_path / "data"), schemas)
    stage_source(cfg, conn, schemas)
    return conn, schemas, cfg


def values(profile: SourceProfile, table: str, column: str) -> set[str]:
    return {v.value for v in profile.table(table).column(column).top_values}


@pytest.mark.postgres
def test_one_persons_values_are_not_listed_however_often_they_repeat(source):
    conn, schemas, cfg = source
    profile = profile_staging(conn, schemas, cfg, links=links(RIGHT))
    text = profile_prompt_text(profile, cfg.privacy)
    assert not [c for c in [*CANARIES, FEW] if c in text]
    assert not [c for c in [*CANARIES, FEW] if c in profile.model_dump_json()]
    assert {"Malaria", "Pneumonia"} <= values(profile, "diagnoses", "problem")
    listed = profile.table("diagnoses").column("problem").top_values[0]
    assert listed.people < listed.count  # records are still what is shown


@pytest.mark.postgres
def test_every_column_with_unlisted_values_says_why(source):
    conn, schemas, cfg = source
    profile = profile_staging(conn, schemas, cfg, links=links(RIGHT))
    text = profile_prompt_text(profile, cfg.privacy)

    def withheld(table, column):
        return profile.table(table).column(column).withheld

    assert withheld("diagnoses", "problem") == {"few": 2}
    assert withheld("visits", "jina")["name"] == 1  # shared by enough people, but a name
    assert SHARED_NAME not in text
    assert set(withheld("visits", "dob")) == {"birth"}
    assert "2 held by fewer than 5 people" in text
    assert "looks like a person's name" in text and "no values listed: dates of birth" in text
    unlisted = [f"{t.name}.{c.name}" for t in profile.tables for c in t.columns
                if c.n_distinct > len(c.top_values) and not c.withheld and not c.is_pii]
    assert unlisted == []


@pytest.mark.postgres
def test_a_table_nobody_decided_lists_nothing(source):
    conn, schemas, cfg = source
    profile = profile_staging(conn, schemas, cfg, links=links({**RIGHT, "diagnoses": {"link": "undecided"}}))
    c = profile.table("diagnoses").column("problem")
    assert (c.top_values, c.value_shapes, c.min_value, c.max_value) == ([], [], None, None)
    assert set(c.withheld) == {"undecided"}
    assert "nobody has said how" in profile_prompt_text(profile, cfg.privacy, tables=["diagnoses"])


@pytest.mark.postgres
def test_without_links_nothing_is_listed(source):
    conn, schemas, cfg = source
    profile = profile_staging(conn, schemas, cfg)
    assert not any(c.top_values or c.value_shapes or c.min_value or c.mean for t in profile.tables for c in t.columns)


@pytest.mark.postgres
def test_a_table_that_describes_no_people_counts_rows(source):
    conn, schemas, cfg = source
    cfg.privacy.min_cell_count = 1
    profile = profile_staging(conn, schemas, cfg, links=links(RIGHT))
    assert values(profile, "clinics", "place") == {"Kisumu", "Siaya"}


@pytest.mark.postgres
def test_a_column_filled_for_few_people_shows_no_range_or_mean(source):
    conn, schemas, cfg = source
    from omop_agent.db import execute, qi

    src = qi(schemas.src)
    execute(conn, f"ALTER TABLE {src}.visits ADD COLUMN viral_load text")
    execute(conn, f"UPDATE {src}.visits SET viral_load = (1000 + visit_id::int)::text WHERE study = 'ST0007'")
    c = profile_staging(conn, schemas, cfg, links=links(RIGHT)).table("visits").column("viral_load")
    assert (c.min_value, c.max_value, c.mean, c.top_values) == (None, None, None, [])


@pytest.mark.postgres
def test_the_ends_of_a_range_are_shared_by_enough_people(source):
    conn, schemas, cfg = source
    from omop_agent.db import execute, qi

    src = qi(schemas.src)
    execute(conn, f"ALTER TABLE {src}.visits ADD COLUMN age text, ADD COLUMN gone text")
    execute(conn, f"UPDATE {src}.visits SET age = (20 + visit_id::int % 60)::text, gone = '2020-05-05'")
    execute(conn, f"UPDATE {src}.visits SET age = '97', gone = '1911-02-03' WHERE study = 'ST0007'")
    table = profile_staging(conn, schemas, cfg, links=links(RIGHT)).table("visits")
    assert (table.column("age").min_value, table.column("age").max_value) == ("20", "79")
    assert table.column("gone").min_value == "2020-05-05"


@pytest.mark.postgres
def test_an_unnamed_birth_date_is_told_by_its_age_and_can_be_released(source):
    conn, schemas, cfg = source
    from omop_agent.db import execute, qi

    execute(conn, f"ALTER TABLE {qi(schemas.src)}.people RENAME COLUMN dob TO tarehe")
    execute(conn, f"UPDATE {qi(schemas.src)}.people SET tarehe = '1960-01-01' WHERE study < 'ST0020'")
    c = profile_staging(conn, schemas, cfg, links=links(RIGHT)).table("people").column("tarehe")
    assert not c.top_values and "birth" in c.withheld
    cfg.privacy.not_pii_columns = ["people.tarehe"]
    c = profile_staging(conn, schemas, cfg, links=links(RIGHT)).table("people").column("tarehe")
    assert [v.value for v in c.top_values] == ["1960-01-01"]


def _profile(**kw) -> SourceProfile:
    column = ColumnProfile(name="c", inferred_type="string", n_rows=99, n_null=0, n_distinct=2, unique=False,
                           top_values=[ValueFreq(value="secret", count=50)], min_value="secret", max_value="secret")
    return SourceProfile(source_type="csv", generated_at=utcnow(), min_cell_count=5,
                         tables=[TableProfile(name="t", n_rows=99, columns=[column])], **kw)


def test_a_profile_counted_in_rows_shows_no_value():
    from omop_agent.config import PrivacyConfig

    old = _profile()  # as an earlier version wrote it
    assert "secret" not in profile_prompt_text(old, PrivacyConfig())
    assert llm_view(old, PrivacyConfig()).tables[0].columns[0].min_value is None


def test_a_value_whose_people_were_not_counted_is_not_common():
    assert not common(ValueFreq(value="x", count=1000), 5)
    assert not common(ValueFreq(value="x", count=1000, people=4), 5)
    assert common(ValueFreq(value="x", count=5, people=5), 5)


def test_a_raised_limit_also_hides_the_ends_of_a_text_range():
    from omop_agent.config import PrivacyConfig
    from omop_agent.people import RULE

    ward = ColumnProfile(name="ward", inferred_type="string", n_rows=90, n_null=0, n_distinct=3, unique=False,
                         min_value="Acacia",
                         max_value="Teak", top_values=[ValueFreq(value="Oak", count=60, people=40),
                                                       ValueFreq(value="Teak", count=20, people=20),
                                                       ValueFreq(value="Acacia", count=10, people=6)])
    profile = SourceProfile(generated_at=utcnow(), source_type="csv", min_cell_count=5, rule=RULE, tables=[
        TableProfile(name="stays", n_rows=90, counted_in="people", columns=[ward])])

    def ends(k):
        c = llm_view(profile, PrivacyConfig(min_cell_count=k)).tables[0].columns[0]
        return c.min_value, c.max_value

    assert ends(5) == ("Acacia", "Teak")
    assert ends(10) == (None, None)  # six people have the first one
