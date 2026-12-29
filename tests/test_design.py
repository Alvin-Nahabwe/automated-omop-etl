"""ETL design: static/DB validation, the replayed design flow with revisions, markdown rendering."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import pytest
import yaml

from omop_agent.config import PrivacyConfig, ProjectConfig
from omop_agent.db import Schemas, execute, fetch_all, list_columns, list_tables, row_count, scalar
from omop_agent.design.designer import DESIGN_SYSTEM, design_etl, reference_concepts_text
from omop_agent.design.render import render_spec_md
from omop_agent.design.validate import KEY_GRAMMAR, SpecIssue, sql_safety_issues, validate_spec, validate_table_mapping
from omop_agent.llm import LLMError, LLMUnavailable, NullLLM, ReplayLLM
from omop_agent.llm.replay import save_recording
from omop_agent.models import (
    ColumnProfile,
    CustomSQL,
    ETLSpec,
    FieldMapping,
    JoinSpec,
    PlannedTable,
    SourceAnnotations,
    SourceProfile,
    SourceTableRef,
    KeySpec,
    TablePlan,
    TableProfile,
)
from omop_agent.privacy import link_columns
from omop_agent.workspace import Workspace
from conftest import counted

FIXTURES = Path(__file__).parent / "fixtures"


def load_ref() -> ETLSpec:
    return ETLSpec.model_validate(yaml.safe_load((FIXTURES / "demo_etl_spec.yaml").read_text()))


def set_field(spec: ETLSpec, table: str, field: str, **changes) -> ETLSpec:
    spec = spec.model_copy(deep=True)
    tm = spec.mapping_for(table)
    fm = next((f for f in tm.fields if f.target_field == field), None)
    if fm is None:
        tm.fields.append(FieldMapping(target_field=field, **changes))
    else:
        tm.fields[tm.fields.index(fm)] = fm.model_copy(update=changes)
    return spec


def drop_field(spec: ETLSpec, table: str, field: str) -> ETLSpec:
    spec = spec.model_copy(deep=True)
    tm = spec.mapping_for(table)
    tm.fields = [f for f in tm.fields if f.target_field != field]
    return spec


def profile_from_db(conn, schemas) -> SourceProfile:
    """A minimal profile of the staged tables (names and row counts only)."""
    tables = []
    for t in list_tables(conn, schemas.src):
        n = row_count(conn, schemas.src, t)
        cols = [
            ColumnProfile(name=c["column_name"], inferred_type="string", n_rows=n, n_null=0, n_distinct=1, unique=False)
            for c in list_columns(conn, schemas.src, t)
        ]
        tables.append(TableProfile(name=t, n_rows=n, columns=cols))
    return counted(SourceProfile(source_type="csv", generated_at=datetime.now(timezone.utc), min_cell_count=5, tables=tables))


DEMO_COLUMNS = {
    "individuals": ["individual_id", "sex", "dob", "village", "hh_id", "first_name", "last_name", "phone"],
    "residency_episodes": ["individual_id", "start_date", "start_event", "end_date", "end_event"],
    "clinic_visits": ["visit_id", "individual_id", "visit_date", "discharge_date", "visit_type", "facility"],
    "diagnoses": ["visit_id", "individual_id", "icd10", "dx_text", "dx_date"],
    "prescriptions": ["visit_id", "individual_id", "drug", "qty", "days", "date_prescribed"],
    "lab_results": ["visit_id", "individual_id", "test", "result", "unit", "test_date"],
    "deaths": ["individual_id", "dod", "va_cause"],
}
PII = {"first_name", "last_name", "phone"}


def demo_profile() -> SourceProfile:
    """The demo dataset's tables and columns, with its direct identifiers flagged (no database)."""
    def col(name: str) -> ColumnProfile:
        return ColumnProfile(name=name, inferred_type="string", n_rows=10, n_null=0, n_distinct=10, unique=False,
                             is_pii=name in PII, pii_reason="name" if name in PII else None)

    tables = [TableProfile(name=t, n_rows=10, columns=[col(c) for c in cols]) for t, cols in DEMO_COLUMNS.items()]
    return counted(SourceProfile(source_type="csv", generated_at=datetime.now(timezone.utc), min_cell_count=5, tables=tables))


def errors(issues: list[SpecIssue]) -> list[SpecIssue]:
    return [i for i in issues if i.severity == "error"]


def has(issues: list[SpecIssue], table: str | None, field: str | None, text: str) -> bool:
    return any(
        i.severity == "error" and i.target_table == table and i.target_field == field and text in i.message
        for i in issues
    )


# --------------------------------------------------------------------------------------
# static validation (no database)
# --------------------------------------------------------------------------------------


def test_reference_spec_is_statically_valid():
    for profile in (None, demo_profile()):
        issues = validate_spec(load_ref(), profile, link_columns={})
        assert errors(issues) == []
        # the verbal-autopsy cause mapping has no target domain: the only warning
        assert [(i.target_table, i.target_field) for i in issues] == [("death", "cause_concept_id")]


@pytest.mark.parametrize(
    "make, table, field, text",
    [
        (lambda s: drop_field(s, "person", "year_of_birth"), "person", "year_of_birth", "required field is not mapped"),
        (lambda s: drop_field(s, "condition_occurrence", "condition_occurrence_id"), "condition_occurrence",
         "condition_occurrence_id", "auto_id"),
        (lambda s: set_field(s, "person", "race_concept_id", kind="null", expression=None), "person", "race_concept_id", "NULL"),
        (lambda s: set_field(s, "person", "gender_concept_id", expression="CASE z.sex WHEN '1' THEN 8507 ELSE 0 END"),
         "person", "gender_concept_id", "alias 'z' is not declared"),
        (lambda s: set_field(s, "person", "shoe_size", kind="constant", expression="42"), "person", "shoe_size", "not a field"),
        (lambda s: set_field(s, "drug_exposure", "drug_concept_id", vocabulary=None), "drug_exposure", "drug_concept_id",
         "needs a vocabulary"),
        (lambda s: set_field(s, "condition_occurrence", "condition_concept_id", vocabulary=None), "condition_occurrence",
         "condition_concept_id", "needs a vocabulary"),
        (lambda s: set_field(s, "person", "year_of_birth", kind="auto_id", expression=None), "person", "year_of_birth",
         "primary key"),
        (lambda s: set_field(s, "person", "gender_source_value", expression=None), "person", "gender_source_value",
         "needs an expression"),
    ],
)
def test_static_errors(make, table, field, text):
    issues = validate_spec(make(load_ref()), link_columns={})
    assert has(issues, table, field, text), issues


def test_static_spec_level_errors():
    spec = load_ref().model_copy(deep=True)
    spec.table_mappings = [tm for tm in spec.table_mappings if tm.target_table not in ("observation_period", "person")]
    spec.mapping_for("death").fields.append(spec.mapping_for("death").fields[0].model_copy())
    spec.table_mappings[0].target_table = "visits"
    issues = validate_spec(spec, link_columns={})
    assert has(issues, "person", None, "no table mapping loads person")
    assert has(issues, "observation_period", None, "no mapping loads observation_period")
    assert has(issues, "death", "person_id", "mapped 2 times")
    assert has(issues, "visits", None, "not an OMOP CDM v5.4 table")

    spec = load_ref().model_copy(update={"visit_key": None})
    assert has(validate_spec(spec, link_columns={}), "visit_occurrence", "visit_occurrence_id", "needs a visit_key")


def test_duplicate_aliases_and_function_qualifiers():
    spec = set_field(load_ref(), "person", "birth_datetime", expression="public.to_timestamp(i.dob, 'DD/MM/YYYY')")
    assert errors(validate_spec(spec, link_columns={})) == []  # a schema-qualified function call is not an alias
    spec = spec.model_copy(deep=True)
    spec.mapping_for("person").joins.append(JoinSpec(table="individuals", alias="i", on="TRUE"))
    assert has(validate_spec(spec, link_columns={}), "person", None, "alias 'i' is declared twice")
    # system catalogs are refused by the SQL guard
    spec = set_field(load_ref(), "person", "birth_datetime", expression="pg_catalog.to_timestamp(i.dob, 'DD/MM/YYYY')")
    assert has(validate_spec(spec, link_columns={}), "person", "birth_datetime", "not allowed in ETL SQL: pg_catalog")
    # ... and public.<table> is not a silent read of another schema
    spec = set_field(load_ref(), "person", "gender_source_value", expression="public.secrets.x")
    assert has(validate_spec(spec, link_columns={}), "person", "gender_source_value", "alias 'public' is not declared")


# --------------------------------------------------------------------------------------
# person/visit links, SQL safety, direct identifiers
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "make, table, field, text",
    [
        # an auto_id person_id follows row order, while events resolve the key through the map
        (lambda s: set_field(s, "person", "person_id", kind="auto_id", expression=None), "person", "person_id",
         "must use kind person_id"),
        (lambda s: set_field(s, "person", "person_id", kind="column", expression="i.individual_id"), "person",
         "person_id", "must use kind person_id"),
        (lambda s: set_field(s, "measurement", "person_id", kind="expression", expression="r.individual_id::int"),
         "measurement", "person_id", "must use kind person_id"),
        (lambda s: drop_field(s, "death", "person_id"), "death", "person_id", "use kind person_id with the column"),
        (lambda s: drop_field(s, "person", "person_id"), "person", "person_id", "use kind person_id with the source key"),
        (lambda s: set_field(s, "visit_occurrence", "visit_occurrence_id", kind="column", expression="v.visit_id"),
         "visit_occurrence", "visit_occurrence_id", "must use kind visit_id"),
        (lambda s: set_field(s, "visit_occurrence", "visit_occurrence_id", kind="auto_id", expression=None),
         "visit_occurrence", "visit_occurrence_id", "auto_id is not allowed here"),
    ],
)
def test_person_and_visit_ids_come_from_the_id_maps(make, table, field, text):
    assert has(validate_spec(make(load_ref()), link_columns={}), table, field, text)


def test_visit_links_without_a_visit_key():
    spec = load_ref().model_copy(update={"visit_key": None}, deep=True)
    for tm in spec.table_mappings:
        tm.fields = [f for f in tm.fields if f.kind != "visit_id"]
    spec = set_field(spec, "visit_occurrence", "visit_occurrence_id", kind="expression", expression="substr(v.visit_id, 2)::int")
    assert errors(validate_spec(spec, link_columns={})) == []  # without a visit map any expression will do ...
    spec = set_field(spec, "visit_occurrence", "visit_occurrence_id", kind="auto_id", expression=None)
    assert has(validate_spec(spec, link_columns={}), "visit_occurrence", "visit_occurrence_id", "auto_id is not allowed here")  # ... but not auto_id
    # an event's visit link that bypasses the visit map is suspicious
    spec = set_field(load_ref(), "measurement", "visit_occurrence_id", kind="expression", expression="r.visit_id::int")
    issues = validate_spec(spec, link_columns={})
    assert errors(issues) == []
    assert any(i.severity == "warning" and i.target_field == "visit_occurrence_id" and "visit_id" in i.message for i in issues)


@pytest.mark.parametrize(
    "make, table, field, text",
    [
        (lambda s: set_field(s, "person", "gender_source_value", expression="pg_read_file('/etc/passwd')"),
         "person", "gender_source_value", "pg_read_file()"),
        (lambda s: set_field(s, "person", "gender_source_value", expression="i.sex); DROP TABLE x; SELECT (1"),
         "person", "gender_source_value", "contains ';'"),
        (lambda s: set_field(s, "person", "gender_source_value", expression="current_setting('server_version')"),
         "person", "gender_source_value", "current_setting()"),
        (lambda s: set_field(s, "person", "gender_source_value", expression="$$x$$"),
         "person", "gender_source_value", "dollar-quoted"),
        (lambda s: set_field(s, "person", "gender_source_value",
                             expression="(SELECT MIN(p.gender_source_value) FROM {cdm}.person p)"),
         "person", "gender_source_value", "table '{cdm}.person' may not be read"),
        (lambda s: set_field(s, "person", "gender_source_value",
                             expression="(SELECT MIN(r.rolname) FROM other.roles AS r)"),
         "person", "gender_source_value", "table 'other.roles' may not be read"),
        (lambda s: _replace(s, "death", where="EXISTS (SELECT 1 FROM information_schema.tables)"),
         "death", None, "information_schema"),
        (lambda s: _replace(s, "death", joins=[JoinSpec(table="{cdm}.person", alias="cp", on="cp.person_id = 1")]),
         "death", None, "table '{cdm}.person' may not be read"),
        (lambda s: _replace(s, "death", joins=[JoinSpec(table="individuals", alias="q", on="pg_sleep(10) IS NULL")]),
         "death", None, "pg_sleep()"),
        (lambda s: _replace(s, "death", source={"table": "cdm.death", "alias": "x"}), "death", None,
         "table 'cdm.death' may not be read"),
    ],
)
def test_unsafe_sql_is_rejected(make, table, field, text):
    spec = load_ref().model_copy(deep=True)
    assert has(validate_spec(make(spec), link_columns={}), table, field, text)


def _replace(spec: ETLSpec, table: str, **update) -> ETLSpec:
    spec = spec.model_copy(deep=True)
    i = next(i for i, tm in enumerate(spec.table_mappings) if tm.target_table == table)
    spec.table_mappings[i] = spec.table_mappings[i].model_validate({**spec.table_mappings[i].model_dump(), **update})
    return spec


def test_placeholders_and_keys():
    spec = _replace(load_ref(), "death", source={"table": "{src}.deaths", "alias": "x"},
                    joins=[JoinSpec(table="{vocab}.concept", alias="vc", on="vc.concept_code = x.va_cause")])
    assert errors(validate_spec(spec, demo_profile(), link_columns={})) == []
    spec = load_ref().model_copy(deep=True)
    spec.person_key.expression = "individual_id || current_setting('x')"
    spec.visit_key.table = "{cdm}.visit_occurrence"
    issues = errors(validate_spec(spec, demo_profile(), link_columns={}))
    assert any(i.message.startswith("person_key: unsafe SQL in the key expression") for i in issues)
    assert any(i.message.startswith("visit_key: table '{cdm}.visit_occurrence' may not be read") for i in issues)
    assert sql_safety_issues(spec.person_key) and sql_safety_issues(spec.visit_key)
    assert sql_safety_issues(load_ref().person_key) == [] and sql_safety_issues(load_ref().mapping_for("death")) == []


def test_custom_sql_is_reviewed_and_guarded():
    spec = load_ref().model_copy(deep=True)
    spec.custom_sql = [
        CustomSQL(name="fix ends", target_table="drug_exposure", sql=(
            "UPDATE {cdm}.drug_exposure SET drug_exposure_end_date = drug_exposure_start_date "
            "WHERE drug_exposure_end_date < drug_exposure_start_date;\n"
            "DELETE FROM {cdm}.drug_exposure WHERE drug_concept_id IS NULL;")),
    ]
    issues = validate_spec(spec, link_columns={})
    assert errors(issues) == []  # several statements and DML are what custom SQL is for
    assert any(i.severity == "warning" and "executed as written; review it" in i.message for i in issues)
    spec.custom_sql.append(CustomSQL(name="evil", target_table="death",
                                     sql="INSERT INTO {cdm}.death SELECT * FROM {src}.deaths; DROP TABLE {cdm}.person"))
    spec.custom_sql.append(CustomSQL(name="files", target_table="note", sql="SELECT pg_read_file('/etc/passwd')"))
    assert has(validate_spec(spec, link_columns={}), "death", None, "custom SQL 'evil': unsafe custom SQL")
    assert has(validate_spec(spec, link_columns={}), "note", None, "pg_read_file()")
    assert sql_safety_issues(spec.custom_sql[0]) == [] and "DROP" in sql_safety_issues(spec.custom_sql[1])[0]
    # statements that could leave the ETL role or the step's transaction
    for sql in ("RESET ROLE; DELETE FROM {cdm}.death", "SET ROLE NONE", "COMMIT; INSERT INTO {cdm}.death SELECT 1",
                "DO 'BEGIN PERFORM 1; END'", "-- note\nCALL {etl}.p()"):
        problems = sql_safety_issues(CustomSQL(name="x", target_table="death", sql=sql))
        assert problems and all(p.startswith("custom SQL 'x': unsafe custom SQL") for p in problems), sql
    ok = "WITH d AS (SELECT 1 AS x) SELECT x FROM d; -- trailing comment\n"
    assert sql_safety_issues(CustomSQL(name="x", target_table="death", sql=ok)) == []


def test_sqlguard_denies_internal_counters():
    from omop_agent.sqlguard import fragment_issues

    # the build's own helper functions keep the counts of values it could not load as written
    for sql in ("{etl}.omop_count('visit_end_date', 'defaulted')", "etl . omop_drop (ARRAY['x'], ARRAY[true])",
                "{etl}.omop_as_date_at('visit_start_date', 'first', v.d)", "{etl}.omop_walk(v.d, ARRAY['ISO'], 'mid')",
                'COALESCE(v.d, "etl"."omop_derived_date"(\'visit_end_date\', v.s))', "omop_default_int('x', 0)"):
        assert any("internal function of the build" in x for x in fragment_issues(sql)), sql
    # a quoted name is the function or schema it names
    assert any("set_config()" in x for x in fragment_issues('"set_config"(\'a\', \'b\', true)'))
    assert any("ETL SQL: pg_catalog" in x for x in fragment_issues('"pg_catalog"."set_config"(\'role\', \'none\', true)'))
    assert fragment_issues('x."update" + x."pg_catalog"') == []  # quoted columns are fine
    # a catalog schema named after the database's name
    assert any("pg_catalog" in x for x in fragment_issues('"omop_test".pg_catalog.lower(\'a\')'))
    assert any("information_schema" in x for x in fragment_issues("omop_test . information_schema.columns"))
    # a backslash escapes only in E'...' strings (standard_conforming_strings, pinned by the
    # session settings), so a call between two '\' strings is seen
    for sql, call in ((r"v.d + (length('\' || {etl}.omop_count('visit_end_date', 'defaulted')::text || '\') * 0)",
                       "omop_count()"),
                      (r"v.visit_type || ('\' || set_config('role', 'none', true) || '\')", "set_config()"),
                      (r"name'\' || omop_count('x', 'defaulted')::text || '\'", "omop_count()")):
        assert any(call in x for x in fragment_issues(sql)), sql
    for sql in (r"regexp_replace(d.icd10, '\.', '')", r"E'it\'s ' || x", r"replace(x, '\', '/')"):
        assert fragment_issues(sql) == [], sql
    # a Unicode-escaped name can spell any function
    for sql in (r"""U&"\006Fmop_count"('a', 'b')""", r"x || u&'\0041'"):
        assert any("Unicode-escaped" in x for x in fragment_issues(sql)), sql
    assert fragment_issues("x.u & 1") == []
    # columns, literals and other functions are fine
    for sql in ("v.omop_count + 1", "'omop_count(1)'", "{etl}.try_date(x.d)", "{etl}.try_integer(x.n)",
                "{etl}.try_timestamp(x.d, 'DD/MM/YYYY HH24:MI', 'first')", "my_omop_code(x)", '"omop_code"'):
        assert fragment_issues(sql) == [], sql
    spec = set_field(load_ref(), "visit_occurrence", "visit_end_date",
                     expression="COALESCE(v.discharge_date::date, {etl}.omop_derived_date('visit_end_date', v.visit_date::date))")
    assert has(validate_spec(spec, link_columns={}), "visit_occurrence", "visit_end_date", "may not call: omop_derived_date()")
    spec = load_ref().model_copy(deep=True)
    spec.custom_sql = [CustomSQL(name="x", target_table="death", sql="SELECT {etl}.omop_drop(ARRAY['a'], ARRAY[true])")]
    assert "omop_drop()" in sql_safety_issues(spec.custom_sql[0])[0]


def dated_profile(**formats: str) -> SourceProfile:
    """The demo profile with the date formats the profiler detects (``table__column=format``
    overrides one)."""
    profile = demo_profile()
    formats = {("individuals", "dob"): "%d/%m/%Y", ("clinic_visits", "visit_date"): "%Y-%m-%d",
               ("clinic_visits", "discharge_date"): "%Y-%m-%d", ("deaths", "dod"): "%Y-%m-%d",
               ("prescriptions", "date_prescribed"): "%Y/%m/%d",
               **{tuple(k.split("__")): v for k, v in formats.items()}}
    for t in profile.tables:
        for c in t.columns:
            c.date_format = formats.get((t.name, c.name))
    return profile


def _issues(spec: ETLSpec, severity: str, table: str | None = None, field: str | None = None,
            profile: SourceProfile | None = None) -> list[str]:
    return [i.message for i in validate_spec(spec, profile or dated_profile(), link_columns={})
            if i.severity == severity and (table is None or i.target_table == table)
            and (field is None or i.target_field == field)]


def _with_column(profile: SourceProfile, table: str, column: str, **changes) -> SourceProfile:
    for c in profile.table(table).columns:
        if c.name == column:
            for k, v in changes.items():
                setattr(c, k, v)
    return profile


def test_timestamps_with_offsets_need_the_site_time_zone():
    """DTA3: 'Z' or several offsets in a column the spec reads, and etl.timezone unset: an error."""
    from omop_agent.models import ValueFreq

    ref = load_ref()
    cfg = ProjectConfig.model_validate({"name": "t", "source": {"type": "csv", "path": "."},
                                        "target": {"url": "postgresql://unused"}})
    zoned = cfg.model_copy(update={"etl": cfg.etl.model_copy(update={"timezone": "Africa/Nairobi"})})

    def offset_errors(offsets: list[str], config: ProjectConfig | None = cfg, spec: ETLSpec = ref,
                      rare: int = 0) -> list[SpecIssue]:
        profile = _with_column(dated_profile(), "clinic_visits", "visit_date", n_rare_offsets=rare,
                               tz_offsets=[ValueFreq(value=o, count=50) for o in offsets])
        return [i for i in validate_spec(spec, profile, cfg=config, link_columns={}) if "etl.timezone" in i.message]

    (issue,) = offset_errors(["+03:00", "Z"])
    assert issue.severity == "error" and issue.target_table == "visit_occurrence"
    assert issue.target_field == "visit_start_date"  # the first field that reads the column
    assert "v.visit_date" in issue.message and "several time zone offsets ('+03:00', 'Z')" in issue.message
    assert "Set etl.timezone" in issue.message
    assert len(offset_errors(["Z"])) == 1 and "'Z' (UTC)" in offset_errors(["Z"])[0].message
    assert offset_errors(["+03:00"]) == []  # one offset: every time is on one clock
    # UTC written as an offset; one offset plus offsets too rare to list (counted only)
    assert "'+00:00' (UTC)" in offset_errors(["+00:00"])[0].message
    # the message does not claim the build ignores an offset an explicit AT TIME ZONE converts
    message = offset_errors(["Z"])[0].message
    assert "so it needs etl.timezone" in message and "AT TIME ZONE conversion aside" in message
    assert "ignore its offset" not in message
    (issue,) = offset_errors(["+03:00"], rare=2)
    assert "several time zone offsets ('+03:00' and others seen too rarely to name)" in issue.message
    assert "2 values" not in issue.message  # a count below min_cell_count is not quoted
    assert offset_errors([], rare=3) == []  # rare offsets alone may all be one: not flagged
    assert offset_errors(["+03:00", "Z"], zoned) == []  # converted to the site's zone
    assert len(offset_errors(["Z"], None)) == 1  # without a config: the default (unset)
    # a column the spec does not read does not matter
    unread = set_field(ref, "visit_occurrence", "visit_start_date", expression="v.discharge_date::date")
    unread = set_field(unread, "visit_occurrence", "visit_start_datetime", expression="NULL::timestamp", kind="constant")
    assert offset_errors(["Z"], spec=unread) == []
    # nor is the per-mapping validation (the designer's and repair agent's loops) told: they cannot fix it
    profile = _with_column(dated_profile(), "clinic_visits", "visit_date", tz_offsets=[ValueFreq(value="Z", count=50)])
    assert not [i for i in validate_table_mapping(ref.mapping_for("visit_occurrence"), ref, profile, link_columns={})
                if "etl.timezone" in i.message]


def test_new_profiled_formats_in_the_validator():
    from omop_agent.profiling.profiler import EXCEL_NOTE

    ref = load_ref()
    # Excel day numbers: no date conversion reads them
    excel = _with_column(dated_profile(), "clinic_visits", "visit_date", date_format=None, format_notes=[EXCEL_NOTE],
                         inferred_type="date")
    msgs = _issues(ref, "error", "visit_occurrence", "visit_start_date", profile=excel)
    assert any("day numbers" in m and "DATE '1899-12-30' + v.visit_date::integer" in m for m in msgs)
    fixed = set_field(ref, "visit_occurrence", "visit_start_date", expression="DATE '1899-12-30' + v.visit_date::integer")
    assert _issues(fixed, "error", "visit_occurrence", "visit_start_date", profile=excel) == []
    # SAS timestamps (05MAR2019:14:30:00) are not read by ::timestamp; Stata dates (05mar2019) are
    sas = dated_profile(clinic_visits__visit_date="%d%b%Y:%H:%M:%S")
    msgs = _issues(ref, "error", "visit_occurrence", "visit_start_datetime", profile=sas)
    assert any("to_timestamp(v.visit_date, 'DDMonYYYY:HH24:MI:SS')" in m for m in msgs)
    assert _issues(ref, "error", "visit_occurrence", profile=dated_profile(clinic_visits__visit_date="%d%b%Y")) == []
    # a time of day joined to an ISO date reads with ::timestamp
    timed = dated_profile(clinic_visits__discharge_date="%H:%M")
    spec = set_field(ref, "visit_occurrence", "visit_start_datetime",
                     expression="(v.visit_date || ' ' || v.discharge_date)::timestamp")
    assert _issues(spec, "error", "visit_occurrence", "visit_start_datetime", profile=timed) == []


def test_conversion_issues():
    ref = load_ref()
    assert errors(validate_spec(ref, dated_profile(), link_columns={})) == []
    # an ISO cast of a day-first column reads none of its values: an error naming the template
    spec = set_field(ref, "person", "birth_datetime", expression="i.dob::timestamp")
    (msg,) = _issues(spec, "error", "person", "birth_datetime")
    assert "profiled as %d/%m/%Y" in msg and "to_timestamp(i.dob, 'DD/MM/YYYY')" in msg
    two_digit_year = dated_profile(deaths__dod="%d-%b-%y")
    assert any("to_date(x.dod, 'DD-Mon-YY')" in m
               for m in _issues(ref, "error", "death", "death_date", profile=two_digit_year))
    assert _issues(ref, "error", "death", profile=dated_profile(deaths__dod="%d-%b-%Y")) == []  # a month name
    # also in the WHERE, a join condition and a key
    spec = ref.model_copy(deep=True)
    spec.mapping_for("person").where = "i.dob::date > DATE '1900-01-01'"
    assert any("where: i.dob::date reads i.dob" in m for m in _issues(spec, "error", "person"))
    spec = ref.model_copy(deep=True)
    spec.mapping_for("death").joins.append(JoinSpec(table="individuals", alias="i", join_type="left",
                                                    on="i.individual_id = x.individual_id AND i.dob::date < now()"))
    assert any("join 'i' condition: i.dob::date reads i.dob" in m for m in _issues(spec, "error", "death"))
    # a key converts nothing: the key grammar refuses a conversion in it, and gives no advice on one
    for expression in ("dob::date", "{etl}.try_date(dob)"):
        spec = ref.model_copy(update={"person_key": ref.person_key.model_copy(update={"expression": expression})})
        msgs = [m for m in _issues(spec, "error") + _issues(spec, "warning") if m.startswith("person_key")]
        assert msgs and all(KEY_GRAMMAR in m for m in msgs), (expression, msgs)
    # so does custom SQL, which runs as written
    spec = ref.model_copy(update={"custom_sql": [CustomSQL(
        name="deaths_too", target_table="death", sql="INSERT INTO {cdm}.death (person_id, death_date, death_type_concept_id) "
        "SELECT pm.person_id, d.dod::date, 32879 FROM {src}.\"deaths\" d JOIN {etl}.person_map pm ON pm.source_value = "
        "d.individual_id")]})
    assert any(m.startswith("custom SQL 'deaths_too': d.dod::date reads d.dod") and "to_date(d.dod, 'DD/MM/YYYY')" in m
               for m in _issues(spec, "error", "death", profile=dated_profile(deaths__dod="%d/%m/%Y")))
    # a branch of a regex guard on the same column: a warning, which says the template reads both
    spec = set_field(ref, "person", "birth_datetime", expression="CASE WHEN i.dob ~ '^[0-9]{4}-' THEN i.dob::timestamp "
                     "ELSE to_timestamp(i.dob, 'DD/MM/YYYY') END")
    assert _issues(spec, "error", "person", "birth_datetime") == []
    assert any("reads ISO values too" in m for m in _issues(spec, "warning", "person", "birth_datetime"))
    # year-first and month-name formats an ISO cast reads: fine
    assert _issues(set_field(ref, "drug_exposure", "drug_exposure_start_date", expression="p.date_prescribed::date"),
                   "error", "drug_exposure") == []
    # a strftime template is refused; another template than the profiled one is a warning
    spec = set_field(ref, "person", "birth_datetime", expression="to_date(i.dob, '%d/%m/%Y')::timestamp")
    assert any("strftime" in m for m in _issues(spec, "error", "person", "birth_datetime"))
    spec = set_field(ref, "person", "birth_datetime", expression="to_date(i.dob, 'MM/DD/YYYY')::timestamp")
    assert any("differs from the profiled format of i.dob (%d/%m/%Y, PostgreSQL 'DD/MM/YYYY')" in m
               for m in _issues(spec, "warning", "person", "birth_datetime"))
    assert not any("differs" in m for m in _issues(
        set_field(ref, "person", "birth_datetime", expression="to_date(i.dob, 'FMDD/FMMM/YYYY')::timestamp"), "warning"))
    # a conversion the build has to leave as written, and casts in keys and joins, are warnings
    spec = set_field(ref, "person", "birth_datetime", expression="to_date(i.dob, i.sex)::timestamp")
    assert any("is left as written by the build (the template is not a literal)" in m
               for m in _issues(spec, "warning", "person", "birth_datetime"))
    spec = ref.model_copy(update={"person_key": ref.person_key.model_copy(update={"expression": "individual_id::int"})})
    assert any(m.startswith("person_key") and KEY_GRAMMAR in m for m in _issues(spec, "error"))
    assert not any("try_integer" in m for m in _issues(spec, "warning"))
    spec = ref.model_copy(deep=True)
    spec.mapping_for("drug_exposure").joins.append(JoinSpec(
        table="clinic_visits", alias="cv", join_type="left", on="cv.visit_id = p.visit_id AND cv.visit_date::date = "
        "p.date_prescribed::date"))
    assert any("cv.visit_date::date is evaluated as written" in m and "{etl}.try_date" in m
               for m in _issues(spec, "warning", "drug_exposure"))
    spec = set_field(ref, "condition_occurrence", "condition_concept_id", expression="d.icd10::int")
    assert any("vocab_code expression: d.icd10::int is evaluated as written" in m
               for m in _issues(spec, "warning", "condition_occurrence", "condition_concept_id"))
    # the uncounted functions drop the records whose key they cannot read: a key does not use them
    for expression in ("{etl}.try_integer(individual_id)", "{etl}.try_date(dob, 'DD/MM/YYYY')::text"):
        spec = ref.model_copy(update={"person_key": ref.person_key.model_copy(update={"expression": expression})})
        assert any(m.startswith("person_key") and KEY_GRAMMAR in m for m in _issues(spec, "error")), expression
    # the person mapping writing the key in another form than the person_key: its keys are another
    # source of the person id map, which is reported
    spec = ref.model_copy(update={"person_key": ref.person_key.model_copy(update={
        "expression": "'P:' || individual_id"})})
    assert not any(m.startswith("person_key") for m in _issues(spec, "error"))
    assert any("writes the key as i.individual_id, not as the person_key" in m for m in _issues(spec, "warning"))
    # (the person mapping now writes the key in another form than the person_key: its keys are
    # another source of the person id map, which is reported)
    assert any("writes the key as i.individual_id, not as the person_key" in m for m in _issues(spec, "warning"))
    # in a field, try_* is counted like a cast: nothing to warn about
    spec = set_field(ref, "person", "birth_datetime", expression="{etl}.try_timestamp(i.dob, 'DD/MM/YYYY')")
    assert _issues(spec, "warning", "person", "birth_datetime") == []
    # a drug end date that ignores the mapped days_supply
    spec = set_field(ref, "drug_exposure", "drug_exposure_end_date", expression="p.date_prescribed::date")
    assert any("days_supply is mapped but drug_exposure_end_date does not use it" in m
               for m in _issues(spec, "warning", "drug_exposure", "drug_exposure_end_date"))
    assert not any("days_supply" in m for m in _issues(ref, "warning"))


def test_design_prompt_date_rules(tmp_path):
    from omop_agent.config import EtlConfig
    from omop_agent.design.designer import design_system, staging_conventions

    # required fields follow the CDM convention; a better fallback is the designer's to write
    assert "Required fields must never be NULL" not in DESIGN_SYSTEM
    assert "a required concept becomes 0; visit_end_date" in " ".join(DESIGN_SYSTEM.split())
    assert "start + days_supply - 1" in DESIGN_SYSTEM
    cfg = ProjectConfig.model_validate({"name": "t", "source": {"type": "csv", "path": str(tmp_path)},
                                        "target": {"url": "postgresql://x/y"}})
    text = " ".join(staging_conventions(cfg).split())
    assert "<PARTIAL_DATES>" not in text and "<OFFSETS>" not in text
    assert ("start dates take the first day, end dates the last day (the widest interval; an end computed from the "
            "start's columns reads them as the start does), other dates the 15th") in text
    assert "keep the time as written (no site time zone is configured" in text
    # the prompt and the validator agree: such a column needs etl.timezone, AT TIME ZONE or not
    assert "needs etl.timezone: the validator stops the build until a person sets it" in text
    assert "only when you need another zone" not in text
    assert "Do not add regex guards only to avoid cast errors" in text and "value_as_string" in text
    assert "{etl}.try_date(x, 'DD/MM/YYYY')" in text and "Never pass a strftime pattern" in text
    nairobi = cfg.model_copy(update={"etl": EtlConfig(timezone="Africa/Nairobi", partial_dates="reject")})
    text = " ".join(staging_conventions(nairobi).split())
    assert "converted to the site time zone (Africa/Nairobi)" in text and "left NULL (etl.partial_dates: reject)" in text
    system = design_system("REF", "ICD10", None, nairobi)
    assert system.startswith(DESIGN_SYSTEM) and "Africa/Nairobi" in system
    assert design_system("REF", "ICD10", None) == design_system("REF", "ICD10", None, cfg)  # defaults without cfg


def test_direct_identifiers_are_not_loaded():
    profile = demo_profile()
    spec = set_field(load_ref(), "person", "person_source_value", expression="i.first_name || ' ' || i.last_name")
    issues = validate_spec(spec, profile, link_columns={})
    assert has(issues, "person", None, "loads direct identifier column(s) individuals.first_name, individuals.last_name")
    # a filter may not read one either: it decides which records the CDM gets
    spec = _replace(load_ref(), "death", joins=[JoinSpec(table="individuals", alias="q", on="q.individual_id = x.individual_id")],
                    where="q.phone IS NOT NULL")
    assert has(validate_spec(spec, profile, link_columns={}), "death", None, "selects its rows by direct identifier column(s) individuals.phone")
    # an id-map key may (its value goes to the id map, the CDM gets the integer id)
    spec = set_field(load_ref(), "death", "person_id", expression="x.individual_id || q.phone")
    spec = _replace(spec, "death", joins=[JoinSpec(table="individuals", alias="q", on="q.individual_id = x.individual_id")])
    assert errors(validate_spec(spec, profile, link_columns={})) == []
    # privacy.pii_columns applies without a profile too
    spec = set_field(load_ref(), "person", "gender_source_value", expression="i.village")
    assert errors(validate_spec(spec, link_columns={})) == []
    assert has(validate_spec(spec, None, privacy=PrivacyConfig(pii_columns=["individuals.village"]), link_columns={}),
               "person", None, "individuals.village")
    # ... and through a correlated subquery
    spec = set_field(load_ref(), "death", "cause_source_value",
                     expression="(SELECT MIN(q.phone) FROM {src}.individuals q WHERE q.individual_id = x.individual_id)")
    assert has(validate_spec(spec, profile, link_columns={}), "death", "cause_source_value", "direct identifier column 'individuals.phone'")


@pytest.mark.parametrize("expression", [
    "CASE WHEN q.phone LIKE '07%' THEN x.individual_id END",  # drops the records the test fails
    "NULLIF(x.individual_id, '')",
    "x.individual_id || NULLIF(q.phone, '0722000000')",
    "upper(x.individual_id)",
    "x.individual_id || (SELECT 'a')",
    "x.individual_id || current_user",
    "x.individual_id || NULL",
    "x.individual_id = q.individual_id",
    "x.individual_id::int",
    "CAST(x.individual_id AS integer)",
    "COALESCE(x.individual_id, q.phone LIKE '07%')",
    "x.individual_id -- a comment",
    "E'EMR:' || x.individual_id",
    "$$EMR:$$ || x.individual_id",
    "x.individual_id || 1",
    "x.individual_id ||",
    "(x.individual_id",
    "x.individual_id[1]",
    "COALESCE()",
    "x..individual_id",
    "x.individual_id /* none */",
], ids=["case", "nullif", "concat-nullif", "function", "subquery", "session-value", "null", "comparison",
        "cast-int", "cast-call-int", "coalesce-test", "comment", "escape-string", "dollar-string", "number",
        "dangling-concat", "unbalanced", "subscript", "empty-coalesce", "double-dot",
        "block-comment"])
def test_a_key_field_never_tests_a_value(expression):
    """A person or visit key names a record: the build joins it to the id map, so a key that is
    NULL for some values drops those records, as a filter would. It is written only from columns,
    text, ||, COALESCE and casts to text, whatever it reads."""
    spec = set_field(load_ref(), "death", "person_id", expression=expression)
    spec = _replace(spec, "death", joins=[JoinSpec(table="individuals", alias="q", on="q.individual_id = x.individual_id")])
    assert has(validate_spec(spec, demo_profile(), link_columns={}), "death", "person_id", KEY_GRAMMAR), expression
    spec = set_field(load_ref(), "drug_exposure", "visit_occurrence_id", expression=expression.replace("x.", "p."))
    assert has(validate_spec(spec, link_columns={}), "drug_exposure", "visit_occurrence_id", KEY_GRAMMAR), expression


@pytest.mark.parametrize("expression", [
    "x.individual_id",
    "'EMR:' || x.individual_id",
    "COALESCE(x.individual_id, 'EMR:' || q.individual_id)",
    "x.individual_id::text",
    "x.individual_id :: varchar",
    "CAST(x.individual_id AS text)",
    '"x"."individual_id"',
    "(x.individual_id)",
    "'it''s:' || x.individual_id",
])
def test_a_key_field_may_be_built_from_columns_and_text(expression):
    spec = set_field(load_ref(), "death", "person_id", expression=expression)
    spec = _replace(spec, "death", joins=[JoinSpec(table="individuals", alias="q", on="q.individual_id = x.individual_id")])
    assert not any(KEY_GRAMMAR in i.message for i in validate_spec(spec, demo_profile(), link_columns={})), expression


def test_the_spec_keys_never_test_a_value():
    spec = load_ref().model_copy(deep=True)
    spec.person_key = KeySpec(table="individuals", expression="CASE WHEN phone LIKE '07%' THEN individual_id END")
    assert any(KEY_GRAMMAR in i.message and i.message.startswith("person_key") for i in validate_spec(spec, link_columns={}))
    spec = load_ref().model_copy(deep=True)
    spec.visit_key = KeySpec(table="clinic_visits", expression="NULLIF(visit_id, '')")
    assert any(KEY_GRAMMAR in i.message and i.message.startswith("visit_key") for i in validate_spec(spec, link_columns={}))


@pytest.mark.parametrize("expression, why", [
    ("x", "whole row"),                      # the death row cast to text: every column, no column of it
    ('"x"', "whole row"),
    ("individual_id", "unqualified"),        # in a mapping, a column is alias.column
    ("x.ctid", "system column"),
    ("'EMR:'", "no column"),                 # every record the same key
    ("''", "no column"),
    ("(" * 400 + "x.individual_id" + ")" * 400, "nesting"),
    ("z.individual_id", "undeclared"),
    ("x.ann\u00e9e", "non-ASCII"),
    ("COALESCE('EMR:', x.individual_id)", "constant first"),  # never NULL, so always 'EMR:'
    ("COALESCE('', x.individual_id) || 'a'", "constant first"),
    # every record without the column would share one key: unrelated people merged into one
    ("COALESCE(x.individual_id, 'UNKNOWN')", "constant fallback"),
    ("'P:' || COALESCE(x.individual_id, q.individual_id, '')", "constant fallback"),
    # the same inside ||: every record without x.individual_id gets the key of q's column alone
    ("q.individual_id || COALESCE(x.individual_id, 'UNKNOWN')", "constant fallback"),
    ("x.individual_id || coalesce(q.individual_id, '')", "constant fallback"),
    ("CAST(COALESCE(x.individual_id, 'U') AS text) || q.individual_id", "constant fallback"),
], ids=["alias", "quoted-alias", "unqualified", "ctid", "constant", "empty-text", "deep-nesting", "undeclared",
        "non-ascii", "coalesce-constant", "coalesce-constant-concat", "coalesce-fallback",
        "coalesce-fallback-concat", "coalesce-fallback-in-concat", "coalesce-empty-suffix",
        "coalesce-fallback-cast"])
def test_a_key_names_columns_never_a_row_or_a_constant(expression, why):
    spec = set_field(load_ref(), "death", "person_id", expression=expression)
    spec = _replace(spec, "death", joins=[JoinSpec(table="individuals", alias="q", on="q.individual_id = x.individual_id")])
    assert has(validate_spec(spec, demo_profile(), link_columns={}), "death", "person_id", KEY_GRAMMAR), (why, expression)


@pytest.mark.parametrize("key, table, expression", [
    ("person_key", "{etl}.person_map", "source_value"),
    ("person_key", "{etl}.person_map", "v"),  # the visit id map's own alias: the whole row as text
    ("visit_key", "{vocab}.concept", "concept_code"),
])
def test_the_spec_keys_read_a_source_table_only(key, table, expression):
    """A spec key names a source record, so its table is a staged source table, never a
    vocabulary or ETL table (whose columns no source check covers)."""
    spec = load_ref().model_copy(deep=True)
    setattr(spec, key, KeySpec(table=table, expression=expression))
    assert any(i.message.startswith(key) and "is not a source table" in i.message
               for i in validate_spec(spec, demo_profile(), link_columns={})), (key, table, expression)


def test_a_key_name_that_is_not_a_column_is_refused():
    """``x.row_to_json`` is PostgreSQL's attribute notation for ``row_to_json(x)``: the whole row."""
    spec = set_field(load_ref(), "death", "person_id", expression="x.row_to_json")
    assert has(validate_spec(spec, demo_profile(), link_columns={}), "death", "person_id", "does not exist")
    for expression in ("individuals.row_to_json", "row_to_json", "individuals", "x.individual_id"):
        spec = load_ref().model_copy(deep=True)
        spec.person_key = KeySpec(table="individuals", expression=expression)
        assert any(i.message.startswith("person_key") and i.severity == "error"
                   for i in validate_spec(spec, demo_profile(), link_columns={})), expression
    # the visit id map reads the key table under an alias, so a column of it is written bare
    for key, attr in [(KeySpec(table="individuals", expression="individuals.individual_id"), "person_key"),
                      (KeySpec(table="clinic_visits", expression="clinic_visits.visit_id"), "visit_key")]:
        spec = load_ref().model_copy(deep=True)
        setattr(spec, attr, key)
        assert any(i.message.startswith(attr) and KEY_GRAMMAR in i.message
                   for i in validate_spec(spec, demo_profile(), link_columns={})), attr


@pytest.mark.parametrize("expression", ['x."row_to_json"', '"x".row_to_json', "x . row_to_json", 'x."to_jsonb"'])
def test_a_key_column_written_any_way_must_be_a_column_of_its_table(expression):
    """However the name is written (quoted, spaced), a key field reads a column of its alias's
    table, never a function over the whole row in attribute notation."""
    spec = set_field(load_ref(), "death", "person_id", expression=expression)
    assert has(validate_spec(spec, demo_profile(), link_columns={}), "death", "person_id", "is not a column of"), expression


@pytest.mark.parametrize("name", ["demo_etl_spec.yaml", "hdss_etl_spec.yaml"])
def test_every_shipped_key_is_built_from_columns_and_text(name):
    spec = ETLSpec.model_validate(yaml.safe_load((FIXTURES / name).read_text()))
    keys = [spec.person_key.expression] + ([spec.visit_key.expression] if spec.visit_key else [])
    keys += [f.expression for tm in spec.table_mappings for f in tm.fields if f.kind in ("person_id", "visit_id")]
    assert len(keys) >= 13
    assert not any(KEY_GRAMMAR in i.message for i in validate_spec(spec, link_columns={}))


@pytest.mark.postgres
def test_the_words_a_key_may_not_name_are_postgresqls_reserved_words(pg):
    """A bare word in a key is a column only if PostgreSQL does not reserve it (``null``,
    ``current_user``): the list is the server's own."""
    from omop_agent.design.validate import KEY_RESERVED_WORDS

    conn, _ = pg
    words = {r["word"] for r in fetch_all(conn, "SELECT word FROM pg_get_keywords() WHERE catcode IN ('R', 'T')")}
    assert len(words) > 90
    assert words <= KEY_RESERVED_WORDS, sorted(words - KEY_RESERVED_WORDS)


@pytest.mark.parametrize("update", [
    {"where": "i.first_name = 'Amina'"},
    {"where": "i.dob IS NOT NULL AND length(i.phone) > 9"},
    {"dedup_order": "i.phone DESC"},
    {"dedup_order": "i.dob DESC, i.last_name"},
], ids=["where", "where-conjunct", "dedup", "dedup-second-key"])
def test_rows_are_not_selected_by_direct_identifiers(update):
    """A filter or the dedup order decides which source records reach the CDM: one that reads a
    direct identifier tests its values, and the counts and checks of the build tell the result."""
    spec = _replace(load_ref(), "person", **update)
    assert has(validate_spec(spec, demo_profile(), link_columns={}), "person", None, "selects its rows by direct identifier column(s)"), update


# record numbers flagged as identifiers in two different tables, as a clinic's patient number is
_LINKED = PrivacyConfig(pii_columns=["individuals.individual_id", "deaths.individual_id"])


@pytest.mark.parametrize("on, refused", [
    ("q.individual_id = x.individual_id", False),  # a link: identifier columns of two different tables
    ("Q.INDIVIDUAL_ID = X.Individual_Id", False),
    ("q.individual_id = x.individual_id AND x.dod > '2000-01-01'", False),
    ("q.individual_id = x.individual_id AND x.dod BETWEEN '2000-01-01' AND '2030-01-01'", False),
    ("q.individual_id = x.individual_id AND q.phone = '0722000000'", True),
    ("q.individual_id = x.individual_id AND q.phone LIKE '07%'", True),
    ("q.individual_id = x.individual_id OR x.dod IS NULL", True),  # not at the top level
    ("q.phone = q.phone", True),  # one row: NOT NULL in disguise
    ("q.individual_id = x.individual_id AND q.phone = q2.phone", True),  # one table: q and q2 are one row
    ("q.individual_id = x.dod", True),  # one side is not an identifier column
    ("x.dod IS NOT NULL AND NOT q.individual_id = x.individual_id", True),
    ("(q.individual_id = x.individual_id)", True),
    ("x.dod BETWEEN q.phone AND q2.phone", True),
    # (x.dod BETWEEN '2000-01-01' AND q.individual_id) = x.individual_id: the AND belongs to the BETWEEN
    ("x.dod IS NOT NULL AND x.dod BETWEEN '2000-01-01' AND q.individual_id = x.individual_id", True),
    ('q."individual_id" = x.individual_id', True),  # quoted: not judged as a link
    ("CASE WHEN TRUE AND q.individual_id = x.individual_id AND TRUE THEN FALSE ELSE TRUE END", True),
    ("ARRAY[TRUE AND q.individual_id = x.individual_id AND TRUE] = ARRAY[FALSE]", True),
    ("q.individual_id\u2003= x.individual_id", True),  # not a space to PostgreSQL
], ids=lambda v: str(v))
def test_a_join_condition_may_read_a_direct_identifier_only_to_link_on_it(on, refused):
    joins = [JoinSpec(table="individuals", alias="q2", on="q2.individual_id = x.individual_id"),
             JoinSpec(table="individuals", alias="q", on=on)]
    spec = _replace(load_ref(), "death", joins=joins)
    issues = validate_spec(spec, demo_profile(), privacy=_LINKED, link_columns=link_columns(demo_profile(), _LINKED))
    assert has(issues, "death", None, "selects its rows by direct identifier column(s)") is refused, (on, issues)


@pytest.mark.parametrize("joins", [
    # a keyword PostgreSQL reads as part of a name is not an AND
    [JoinSpec(table="clinic_visits", alias="éand", on="TRUE"),
     JoinSpec(table="individuals", alias="q", on="x.dod BETWEEN éand.visit_date AND q.individual_id = x.individual_id")],
    [JoinSpec(table="individuals", alias="q",
              on="x.dod BETWEEN x . and AND q.individual_id = x.individual_id")],
    [JoinSpec(table="individuals", alias="q",
              on="x.dod BETWEEN x.\vand AND q.individual_id = x.individual_id")],  # read as a space or not, never split on
], ids=["accented-and", "dotted-and", "tab-dotted-and"])
def test_no_link_is_read_where_the_text_could_mislead(joins):
    spec = _replace(load_ref(), "death", joins=joins)
    privacy = PrivacyConfig(pii_columns=[*_LINKED.pii_columns, "individuals.phone"])
    assert has(validate_spec(spec, demo_profile(), privacy=privacy, link_columns=link_columns(demo_profile(), privacy)),
               "death", None, "selects its rows by direct identifier column(s)")


def test_aliases_that_differ_only_in_case_link_nothing():
    """The build quotes aliases as written, so q and Q are two tables to PostgreSQL: no link is
    read from a mapping whose aliases differ only in case."""
    from omop_agent.design.validate import selecting_expressions

    tm = load_ref().mapping_for("death").model_copy(update={
        "source": SourceTableRef(table="individuals", alias="q"),
        "joins": [JoinSpec(table="individuals", alias="i2", on="i2.individual_id = q.individual_id"),
                  JoinSpec(table="deaths", alias="Q", on="q.phone = i2.phone")]})
    assert selecting_expressions(tm, lambda t, c: c in ("phone", "individual_id"))[-1] == "q.phone = i2.phone"


def test_only_staged_source_tables_are_linked():
    """A link joins records of the staged source; a vocabulary or ETL column is not a record
    number, whatever its name, so comparing an identifier with it tests the identifier's value."""
    privacy = PrivacyConfig(pii_columns=["individuals.phone", "deaths.individual_id", "concept.concept_name",
                                         "person_map.source_value"])
    for table, on in [("{vocab}.concept", "c.concept_name = x.individual_id AND c.concept_id = 8507"),
                      ("{etl}.person_map", "c.source_value = x.individual_id")]:
        spec = _replace(load_ref(), "death", joins=[JoinSpec(table=table, alias="c", on=on)])
        issues = validate_spec(spec, demo_profile(), privacy=privacy, link_columns=link_columns(demo_profile(), privacy))
        assert has(issues, "death", None, "selects its rows by direct identifier column(s)"), (table, issues)


def test_correlated_subquery_aliases():
    profile = demo_profile()
    last_residence = (
        "COALESCE(x.dod::date, (SELECT MAX(r.end_date::date) FROM {src}.residency_episodes r "
        "WHERE r.individual_id = x.individual_id))"
    )
    spec = set_field(load_ref(), "death", "death_date", expression=last_residence)
    assert errors(validate_spec(spec, link_columns={})) == [] and errors(validate_spec(spec, profile, link_columns={})) == []
    joined = (
        "(SELECT MIN(v.visit_date::date) FROM {src}.clinic_visits AS v JOIN {src}.diagnoses dd "
        "ON dd.visit_id = v.visit_id WHERE v.individual_id = x.individual_id AND dd.icd10 = 'B54')"
    )
    spec = set_field(load_ref(), "death", "death_datetime", kind="expression", expression=joined)
    assert errors(validate_spec(spec, profile, link_columns={})) == []
    # columns of subquery aliases are still checked
    spec = set_field(load_ref(), "death", "death_date", expression=last_residence.replace("r.end_date", "r.end_dt"))
    assert has(validate_spec(spec, profile, link_columns={}), "death", "death_date",
               "column 'r.end_dt' does not exist in source table 'residency_episodes'")
    # a bare source table inside an expression would be looked up in the search_path, not {src}
    spec = set_field(load_ref(), "death", "death_date", expression=last_residence.replace("{src}.", ""))
    assert has(validate_spec(spec, profile, link_columns={}), "death", "death_date", "write the source table as {src}.residency_episodes")
    # an alias used outside any declaration is still reported; EXTRACT(... FROM <column>) declares nothing
    spec = set_field(load_ref(), "person", "year_of_birth",
                     expression="EXTRACT(YEAR FROM to_date(i.dob, 'DD/MM/YYYY'))::int + 0 * EXTRACT(YEAR FROM z.dob::date)")
    assert has(validate_spec(spec, profile, link_columns={}), "person", "year_of_birth", "alias 'z' is not declared")
    spec = set_field(load_ref(), "person", "year_of_birth", expression="EXTRACT(YEAR FROM i.dob::date AT TIME ZONE 'UTC')::int")
    assert errors(validate_spec(spec, profile, link_columns={})) == []


# --------------------------------------------------------------------------------------
# validation against the staged source and the vocabulary
# --------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_reference_spec_is_valid_against_db(staged):
    conn, schemas, cfg = staged
    profile = profile_from_db(conn, schemas)
    # neither deliberate bug is detectable before running: the dot bug is semantic and the
    # visit_end_date NULLs only exist in the data
    assert errors(validate_spec(load_ref(), profile, conn, schemas, link_columns={})) == []
    assert errors(validate_spec(load_ref(), None, conn, schemas, link_columns={})) == []  # columns from the staging schema



# Forms of SQL that read a direct identifier without spelling ``alias.column``: the database's own
# record of what a query reads (pg_depend, and the stored query for whole rows) catches them.
_IDENTIFIER_READS = [
    ("phone", ["individuals.phone"]),
    ('i."phone"', ["individuals.phone"]),
    ("(i).phone", ["individuals.phone"]),
    ("left(to_jsonb(i)::text, 200)", ["individuals.first_name", "individuals.last_name", "individuals.phone"]),
    ("left(i::text, 200)", ["individuals.first_name", "individuals.last_name", "individuals.phone"]),
    ("left(row(i.*)::text, 200)", ["individuals.first_name", "individuals.last_name", "individuals.phone"]),
    ("(SELECT MIN(z.p) FROM (SELECT phone AS p FROM {src}.individuals) z)", ["individuals.phone"]),
    ("(SELECT MIN(z.f) FROM {src}.individuals AS z(a, b, c, d, e, f) WHERE z.a = i.individual_id)",
     ["individuals.first_name"]),
    ("(WITH w AS (SELECT phone FROM {src}.individuals) SELECT MIN(phone) FROM w)", ["individuals.phone"]),
    ("(SELECT left(q::text, 200) FROM {src}.individuals q WHERE q.individual_id = i.individual_id)",
     ["individuals.first_name", "individuals.last_name", "individuals.phone"]),
]


@pytest.mark.postgres
@pytest.mark.parametrize("expression, read", _IDENTIFIER_READS)
def test_source_reads_find_every_spelling(staged, expression, read):
    from omop_agent.pii_reads import identifier_reads

    conn, schemas, _ = staged
    tm = load_ref().mapping_for("person")
    assert identifier_reads(conn, schemas, tm, [expression], lambda t, c: c in PII) == read


# the validator's alias checks refuse the other two before the database is asked
@pytest.mark.postgres
@pytest.mark.parametrize("expression, read", [r for r in _IDENTIFIER_READS if " z" not in r[0]])
def test_identifier_reads_are_found_by_the_database(staged, expression, read):
    conn, schemas, _ = staged
    spec = set_field(load_ref(), "person", "person_source_value", kind="expression", expression=expression)
    issues = validate_spec(spec, demo_profile(), conn, schemas, link_columns={})
    assert has(issues, "person", None, f"loads direct identifier column(s) {', '.join(read)} into the CDM"), issues
    tm = spec.mapping_for("person")
    assert has(validate_table_mapping(tm, spec, demo_profile(), conn, schemas, link_columns={}), "person", None, read[0]), read



# Rows selected by an identifier in spellings the text check does not read: the database does.
_SELECTING_READS = [
    {"where": 'i."phone" IS NOT NULL'},
    {"where": "left(i::text, 200) LIKE '%07%'"},
    {"where": "EXISTS (SELECT 1 FROM {src}.individuals z WHERE z.\"first_name\" = 'Amina')"},
    {"dedup_order": 'i."last_name"'},
    {"joins": [{"table": "individuals", "alias": "q", "on": "q.individual_id = i.individual_id AND q.\"phone\" > '07'"}]},
]


@pytest.mark.postgres
@pytest.mark.parametrize("update", _SELECTING_READS, ids=range(len(_SELECTING_READS)))
def test_rows_selected_by_identifiers_are_found_by_the_database(staged, update):
    conn, schemas, _ = staged
    spec = _replace(load_ref(), "person", **update)
    message = "selects its rows by direct identifier column(s)"
    issues = validate_spec(spec, demo_profile(), conn, schemas, link_columns={})
    assert has(issues, "person", None, message), issues
    tm = spec.mapping_for("person")
    assert has(validate_table_mapping(tm, spec, demo_profile(), conn, schemas, link_columns={}), "person", None, message)


@pytest.mark.postgres
def test_a_link_on_identifiers_and_a_key_that_reads_one_pass_the_database(staged):
    conn, schemas, _ = staged
    spec = set_field(load_ref(), "death", "person_id", expression="x.individual_id || q.phone")
    spec = _replace(spec, "death", joins=[JoinSpec(table="individuals", alias="q", on="q.individual_id = x.individual_id")])
    # (person loads individual_id as person_source_value, which _LINKED flags: only death is judged here)
    links = link_columns(demo_profile(), _LINKED)
    assert [i for i in errors(validate_spec(spec, demo_profile(), conn, schemas, privacy=_LINKED, link_columns=links))
            if i.target_table == "death"] == []
    tm = spec.mapping_for("death")
    assert errors(validate_table_mapping(tm, spec, demo_profile(), conn, schemas, privacy=_LINKED,
                                         link_columns=links)) == []
    # every join condition goes to the database, a quoted name alone included
    spec = _replace(spec, "death", joins=[JoinSpec(table="individuals", alias="q",
                                                   on='q.individual_id = x.individual_id AND "phone" > \'07\'')])
    assert has(validate_spec(spec, demo_profile(), conn, schemas, privacy=_LINKED, link_columns=links), "death", None,
               "selects its rows")


@pytest.mark.postgres
def test_a_mapping_refused_for_identifiers_is_not_planned(staged, monkeypatch):
    """The validator's EXPLAIN can report what a filter found (its row estimates, a cast error
    on a value): a mapping that selects rows by an identifier is refused before it is planned."""
    import omop_agent.design.validate as validate

    conn, schemas, _ = staged
    planned: list[str] = []
    explain = validate._explain_all
    monkeypatch.setattr(validate, "_explain_all", lambda spec, tables, *a, **k: (
        planned.extend(tm.target_table for tm in tables), explain(spec, tables, *a, **k))[1])
    spec = _replace(load_ref(), "person", where='i."phone" IS NOT NULL')
    assert has(validate_spec(spec, demo_profile(), conn, schemas, link_columns={}), "person", None, "selects its rows")
    assert "person" not in planned and "death" in planned, planned
    planned.clear()
    validate_table_mapping(spec.mapping_for("person"), spec, demo_profile(), conn, schemas, link_columns={})
    assert planned == [], planned


@pytest.mark.postgres
@pytest.mark.parametrize("expression", [
    "(SELECT MIN(m.source_value) FROM {etl}.person_map m)",
    "(SELECT MIN(m.person_source_value) FROM {etl}.visit_map m)",
    "(SELECT MIN(left(m::text, 200)) FROM {etl}.person_map_retired m)",
])
def test_copies_of_source_keys_are_identifier_reads(staged, expression):
    """A key may read an identifier, and the id maps keep a copy of each key: a loaded value may
    not read those copies."""
    conn, schemas, _ = staged
    spec = set_field(load_ref(), "person", "person_source_value", kind="expression", expression=expression)
    issues = validate_spec(spec, demo_profile(), conn, schemas, link_columns={})
    assert has(issues, "person", None, "loads direct identifier column(s)"), issues
    assert has(issues, "person", None, "_map"), issues



@pytest.mark.postgres
def test_reads_the_check_cannot_follow_are_refused(staged):
    """Only the tables of the staging, ETL and vocabulary schemas are read by spec SQL: a read of a
    table in another schema (written out or found through the search path), of a view, or a call
    of a function the site created, is refused, since what it reads is not known."""
    conn, schemas, _ = staged
    other = schemas.src[:-3] + "Other"
    table = schemas.src[:-3] + "pubcopy"
    function = schemas.src[:-3] + "lookup"
    execute(conn, f'CREATE SCHEMA "{other}"; CREATE TABLE "{other}".individuals AS SELECT * FROM {schemas.src}.individuals;'
                  f"CREATE TABLE public.{table} AS SELECT * FROM {schemas.src}.individuals;"
                  f"CREATE FUNCTION public.{function}(k text) RETURNS text LANGUAGE sql STABLE AS "
                  f"'SELECT min(phone) FROM {schemas.src}.individuals WHERE individual_id = k';"
                  f"CREATE VIEW {schemas.src}.contacts AS SELECT individual_id, phone AS tel FROM {schemas.src}.individuals")
    conn.commit()
    try:
        for expression in [f'(SELECT MIN(phone) FROM "{other}".individuals)',
                           f"(SELECT MIN(phone) FROM {table})",
                           f"(SELECT MIN(left(t::text, 200)) FROM {table} t)",
                           f"{function}(i.individual_id)",
                           "(SELECT MIN(c.tel) FROM {src}.contacts c)"]:  # a view renames what it reads
            spec = set_field(load_ref(), "person", "person_source_value", kind="expression", expression=expression)
            issues = validate_spec(spec, demo_profile(), conn, schemas, link_columns={})
            assert has(issues, "person", None, "whose reads the check cannot follow"), (expression, issues)
        # the build's own helper functions, and the vocabulary, may be used
        for expression in ["{etl}.try_date(i.dob)::text",
                           "(SELECT MIN(c.concept_name) FROM {vocab}.concept c WHERE c.concept_id = 8507)"]:
            spec = set_field(load_ref(), "person", "person_source_value", kind="expression", expression=expression)
            assert errors(validate_spec(spec, demo_profile(), conn, schemas, link_columns={})) == [], expression
    finally:
        execute(conn, f'DROP SCHEMA "{other}" CASCADE; DROP TABLE public.{table}; DROP FUNCTION public.{function}(text);'
                      f"DROP VIEW {schemas.src}.contacts")
        conn.commit()

def fetch_all_rows(conn, sql: str, params: list[tuple]) -> list[tuple]:
    """The first row of ``sql`` for each of ``params``."""
    from psycopg.rows import tuple_row

    with conn.cursor(row_factory=tuple_row) as cur:
        return [cur.execute(sql, p).fetchone() for p in params]


@pytest.mark.postgres
def test_only_the_builds_helpers_and_pg_trgm_may_be_called(staged):
    """A function in the staging, ETL or vocabulary schema that is not one of the build's own
    helpers, or a function of an extension other than pg_trgm, may read any table, so a call of it
    is refused; the helpers and pg_trgm's functions are still allowed."""
    conn, schemas, _ = staged
    body = (f"(k text) RETURNS text LANGUAGE sql STABLE AS "
            f"'SELECT min(phone) FROM {schemas.src}.individuals WHERE individual_id = k'")
    from omop_agent.cdm.ddl import _DEFINED_SIGNATURES, _functions_sql

    # the allowed helpers are exactly the functions the build installed in the ETL schema
    assert len(_DEFINED_SIGNATURES) == _functions_sql().count("CREATE OR REPLACE FUNCTION {etl}.")
    allowed = {r[0] for r in fetch_all_rows(conn, "SELECT to_regprocedure(%s)::oid",
                                            [(f"{schemas.etl}.{h}",) for h in _DEFINED_SIGNATURES])}
    installed = {r["oid"] for r in fetch_all(conn, "SELECT p.oid FROM pg_proc p JOIN pg_namespace n ON "
                                             "n.oid = p.pronamespace WHERE n.nspname = %s", (schemas.etl,))}
    assert None not in allowed and allowed == installed
    ext = schemas.src[:-3] + "ext"
    catalog = schemas.src[:-3] + "lookup"  # made by a superuser in pg_catalog, so not PostgreSQL's own
    overload = (f"(k text, n int) RETURNS date LANGUAGE sql STABLE AS "
                f"'SELECT min(dob)::date FROM {schemas.src}.individuals WHERE phone = k'")
    execute(conn, f"CREATE FUNCTION pg_catalog.{catalog}{body};"
                  f"CREATE FUNCTION {schemas.src}.lookup{body}; CREATE FUNCTION {schemas.etl}.lookup{body};"
                  f"CREATE FUNCTION {schemas.vocab}.lookup{body}; CREATE FUNCTION {schemas.etl}.try_date{overload};"
                  f"CREATE SCHEMA {ext}; CREATE EXTENSION tablefunc SCHEMA {ext}")
    conn.commit()
    try:
        for expression in ["{src}.lookup(i.individual_id)", "{etl}.lookup(i.individual_id)",
                           "{vocab}.lookup(i.individual_id)",
                           "{etl}.try_date(i.individual_id, 1)::text",  # a helper's name, not its signature
                           f"{catalog}(i.individual_id)",
                           f"(SELECT MIN(v) FROM {ext}.crosstab('SELECT individual_id, ''k'', phone FROM "
                           f"{schemas.src}.individuals') AS ct(k text, v text))"]:
            spec = set_field(load_ref(), "person", "person_source_value", kind="expression", expression=expression)
            issues = validate_spec(spec, demo_profile(), conn, schemas, link_columns={})
            assert has(issues, "person", None, "whose reads the check cannot follow"), (expression, issues)
        for expression in ["{etl}.try_date(i.dob)::text", "similarity(i.individual_id, 'x')::text"]:
            spec = set_field(load_ref(), "person", "person_source_value", kind="expression", expression=expression)
            assert errors(validate_spec(spec, demo_profile(), conn, schemas, link_columns={})) == [], expression
    finally:
        execute(conn, f"DROP FUNCTION pg_catalog.{catalog}(text);"
                      f"DROP FUNCTION {schemas.src}.lookup(text); DROP FUNCTION {schemas.etl}.lookup(text);"
                      f"DROP FUNCTION {schemas.vocab}.lookup(text); DROP FUNCTION {schemas.etl}.try_date(text, int);"
                      f"DROP SCHEMA {ext} CASCADE")
        conn.commit()


@pytest.mark.postgres
def test_reads_of_a_staging_table_the_profile_does_not_describe_are_refused(staged):
    """Which columns are identifiers is known only for the tables the profile describes, so a read
    of another table in the staging schema is refused rather than passed."""
    conn, schemas, _ = staged
    execute(conn, f"CREATE TABLE {schemas.src}.extra AS SELECT individual_id, phone FROM {schemas.src}.individuals")
    conn.commit()
    try:
        for expression in ["(SELECT MIN(x.phone) FROM {src}.extra x)", "(SELECT MIN(individual_id) FROM {src}.extra)"]:
            spec = set_field(load_ref(), "person", "person_source_value", kind="expression", expression=expression)
            issues = validate_spec(spec, demo_profile(), conn, schemas, link_columns={})
            assert has(issues, "person", None, "could not check which source columns"), (expression, issues)
            assert has(issues, "person", None, "`omop-agent profile`"), issues
    finally:
        execute(conn, f"DROP TABLE {schemas.src}.extra")
        conn.commit()


@pytest.mark.postgres
def test_the_identifier_check_runs_when_no_column_is_flagged(staged):
    """With no column flagged as an identifier, what the check cannot follow is still refused: the
    id maps' key copies are identifiers whatever the profile says, and an unknown function or table
    may read anything."""
    conn, schemas, _ = staged
    profile = demo_profile()
    profile = profile.model_copy(update={"tables": [t.model_copy(update={"columns": [
        c.model_copy(update={"is_pii": False, "pii_reason": None}) for c in t.columns]}) for t in profile.tables]})
    execute(conn, f"CREATE FUNCTION {schemas.src}.lookup(k text) RETURNS text LANGUAGE sql STABLE AS "
                  f"'SELECT min(phone) FROM {schemas.src}.individuals WHERE individual_id = k'")
    conn.commit()
    try:
        spec = set_field(load_ref(), "person", "person_source_value", kind="expression",
                         expression="{src}.lookup(i.individual_id)")
        assert has(validate_spec(spec, profile, conn, schemas, link_columns={}), "person", None, "whose reads the check cannot follow")
        spec = set_field(load_ref(), "person", "person_source_value", kind="expression",
                         expression="(SELECT MIN(m.source_value) FROM {etl}.person_map m)")
        assert has(validate_spec(spec, profile, conn, schemas, link_columns={}), "person", None, "person_map.source_value")
    finally:
        execute(conn, f"DROP FUNCTION {schemas.src}.lookup(text)")
        conn.commit()


@pytest.mark.postgres
def test_the_identifier_check_uses_the_current_helpers(staged):
    """Helpers installed by an older release are replaced, inside the check's rolled-back
    transaction, by the ones this release defines, as the build will install them: a spec that
    calls a helper is not refused because the installed ones are out of date."""
    from omop_agent.cdm.ddl import install_etl_functions

    conn, schemas, _ = staged
    etl = schemas.etl
    execute(conn, f"DROP FUNCTION {etl}.try_date(text, text, text);"
                  f"CREATE FUNCTION {etl}.try_date(x text, fmt text DEFAULT 'ISO') RETURNS date LANGUAGE sql "
                  f"IMMUTABLE AS 'SELECT NULL::date';"
                  f"CREATE OR REPLACE FUNCTION {etl}.omop_agent_functions_version() RETURNS text LANGUAGE sql "
                  f"IMMUTABLE AS $$SELECT 'an older release'$$")
    conn.commit()
    try:
        spec = set_field(load_ref(), "person", "person_source_value", kind="expression",
                         expression="{etl}.try_date(i.dob)::text")
        assert errors(validate_spec(spec, demo_profile(), conn, schemas, link_columns={})) == []
    finally:
        execute(conn, f"DROP FUNCTION IF EXISTS {etl}.try_date(text, text)")
        install_etl_functions(conn, schemas)
        conn.commit()


@pytest.mark.postgres
def test_identifier_check_reads_a_mixed_case_staging_schema(staged):
    """The staging schema is found by its exact name: with a lower-case schema of the same name
    beside it, the reads of the mixed-case one are still seen."""
    import dataclasses

    from omop_agent.pii_reads import identifier_reads

    conn, schemas, _ = staged
    mixed = schemas.src[:-3] + "Src"
    execute(conn, f'CREATE SCHEMA "{mixed}"; CREATE TABLE "{mixed}".individuals AS '
                  f"SELECT * FROM {schemas.src}.individuals LIMIT 0")
    conn.commit()
    try:
        tm = load_ref().mapping_for("person")
        mixed_schemas = dataclasses.replace(schemas, src=mixed)
        assert identifier_reads(conn, mixed_schemas, tm, ["i.first_name"], lambda t, c: c in PII) == [
            "individuals.first_name"]
        assert identifier_reads(conn, mixed_schemas, tm, ["left(i::text, 200)"], lambda t, c: c in PII) == [
            "individuals.first_name", "individuals.last_name", "individuals.phone"]
    finally:
        execute(conn, f'DROP SCHEMA "{mixed}" CASCADE')
        conn.commit()


@pytest.mark.postgres
def test_identifier_check_reads_sql_as_the_build_does(staged):
    """The check lexes the SQL under the build's session settings, whatever the server's are."""
    conn, schemas, _ = staged
    spec = set_field(load_ref(), "person", "person_source_value", kind="expression",
                     expression="'\\' || left(i::text, 200) || ' -- '")
    execute(conn, "SET standard_conforming_strings = off")
    conn.commit()
    try:
        issues = validate_spec(spec, demo_profile(), conn, schemas, link_columns={})
    finally:
        execute(conn, "SET standard_conforming_strings = on")
        conn.commit()
    assert has(issues, "person", None, "individuals.first_name, individuals.last_name, individuals.phone"), issues

@pytest.mark.postgres
@pytest.mark.parametrize("expression", [
    "i.village",
    "upper(trim(i.village))",
    "i.individual_id || '-' || i.sex",
    "(SELECT MIN(q.village) FROM {src}.individuals q WHERE q.individual_id = i.individual_id)",
    "(SELECT count(*) FROM {src}.individuals q WHERE q.village = i.village)::text",
])
def test_reads_of_other_columns_pass_the_database_check(staged, expression):
    conn, schemas, _ = staged
    spec = set_field(load_ref(), "person", "person_source_value", kind="expression", expression=expression)
    assert errors(validate_spec(spec, demo_profile(), conn, schemas, link_columns={})) == []


@pytest.mark.postgres
def test_a_key_may_read_an_identifier_but_a_filter_may_not(staged):
    """A person key's value goes to the id map, not the CDM, so it may read an identifier; a filter
    or a join condition that tests one decides which records load, so it may not."""
    conn, schemas, _ = staged
    spec = set_field(load_ref(), "person", "person_id", expression="COALESCE(i.individual_id, i.phone)")
    assert errors(validate_spec(spec, demo_profile(), conn, schemas, link_columns={})) == []
    spec = _replace(spec, "death", joins=[JoinSpec(table="individuals", alias="q", on="q.phone IS NOT NULL "
                                                   "AND q.individual_id = x.individual_id")],
                    where="q.first_name IS NOT NULL")
    assert has(validate_spec(spec, demo_profile(), conn, schemas, link_columns={}), "death", None,
               "selects its rows by direct identifier column(s) individuals.first_name, individuals.phone")


@pytest.mark.postgres
def test_identifier_check_fails_closed(staged, monkeypatch):
    """When the stored query cannot be read for whole-row reads (the canary is not found), every
    mapping is refused rather than passed."""
    import re

    from omop_agent import pii_reads

    conn, schemas, _ = staged
    monkeypatch.setattr(pii_reads, "_WHOLE_ROW", re.compile(r"(?!x)x"))
    issues = validate_spec(load_ref(), demo_profile(), conn, schemas, link_columns={})
    assert has(issues, "person", None, "could not check which source columns"), issues
    # with no column flagged the check still runs (the id maps' key copies are identifiers), so it
    # still refuses when it cannot run
    issues = validate_spec(load_ref(), profile_from_db(conn, schemas), conn, schemas, link_columns={})
    assert has(issues, "person", None, "could not check which source columns"), issues

@pytest.mark.postgres
@pytest.mark.parametrize("use_profile", [True, False])
@pytest.mark.parametrize(
    "make, table, field, text",
    [
        (lambda s: set_field(s, "person", "person_source_value", expression="i.patient_no"),
         "person", "person_source_value", "column 'i.patient_no' does not exist in source table 'individuals'"),
        (lambda s: set_field(s, "person", "race_concept_id", expression="999999999"),
         "person", "race_concept_id", "concept_id 999999999 does not exist"),
        (lambda s: set_field(s, "person", "gender_concept_id", expression="CASE i.sex WHEN '1' THEN 9202 WHEN '2' THEN 8532 ELSE 0 END"),
         "person", "gender_concept_id", "not in the expected domain Gender"),
        (lambda s: set_field(s, "visit_occurrence", "visit_type_concept_id", expression="8507"),
         "visit_occurrence", "visit_type_concept_id", "not in the expected domain Type Concept"),
        (lambda s: set_field(s, "condition_occurrence", "condition_type_concept_id", expression="2000002001"),
         "condition_occurrence", "condition_type_concept_id", "not a standard concept"),
        (lambda s: set_field(s, "condition_occurrence", "condition_concept_id", vocabulary="ICD9CM"),
         "condition_occurrence", "condition_concept_id", "vocabulary 'ICD9CM' is not loaded"),
    ],
)
def test_db_errors(staged, use_profile, make, table, field, text):
    conn, schemas, cfg = staged
    profile = profile_from_db(conn, schemas) if use_profile else None
    issues = validate_spec(make(load_ref()), profile, conn, schemas, link_columns={})
    assert has(issues, table, field, text), issues


@pytest.mark.postgres
def test_explain_and_source_table_errors(staged):
    conn, schemas, cfg = staged
    profile = profile_from_db(conn, schemas)
    spec = set_field(load_ref(), "person", "year_of_birth", expression="no_such_function(i.dob)")
    issues = validate_spec(spec, profile, conn, schemas, link_columns={})
    # read by the database before anything is planned: what does not compile is never EXPLAINed
    assert any(i.target_table == "person" and "cannot read its SQL" in i.message and "no_such_function" in i.message
               for i in issues)
    # the other tables are still EXPLAINed cleanly, and the connection is usable afterwards
    assert [i.target_table for i in errors(issues)] == ["person"]

    spec = load_ref().model_copy(deep=True)
    spec.mapping_for("death").source.table = "mortality"
    spec.person_key.table = "people"
    issues = validate_spec(spec, profile, conn, schemas, link_columns={})
    assert has(issues, "death", None, "source table 'mortality' does not exist")
    assert any(i.severity == "error" and "person_key table 'people'" in i.message for i in issues)

    spec = load_ref().model_copy(deep=True)
    spec.person_key.expression = "no_such_column"
    issues = validate_spec(spec, None, conn, schemas, link_columns={})
    assert any("person_key column 'no_such_column'" in i.message for i in errors(issues))

    tm_issues = validate_table_mapping(load_ref().mapping_for("measurement"), load_ref(), profile, conn, schemas, link_columns={})
    assert errors(tm_issues) == []
    assert conn.execute("SELECT 1").fetchone()


@pytest.mark.postgres
def test_explain_runs_under_the_build_session_settings(staged):
    """EXPLAIN folds constants, under the session settings of the build (DateStyle 'ISO, YMD'):
    a month-first date the server's own DateStyle would accept is an error, as in the build."""
    conn, schemas, cfg = staged
    server_style = scalar(conn, "SELECT current_setting('DateStyle')")
    assert scalar(conn, "SELECT '03/04/2020'::date IS NOT NULL") is True  # the server's DateStyle reads it
    spec = set_field(load_ref(), "death", "death_date", kind="expression", expression="'03/04/2020'::date")
    issues = validate_table_mapping(spec.mapping_for("death"), spec, None, conn, schemas, cfg=cfg, link_columns={})
    assert any("cannot read its SQL" in i.message and "out of range" in i.message for i in errors(issues)), issues
    assert has(validate_spec(spec, None, conn, schemas, cfg=cfg, link_columns={}), "death", None, "cannot read its SQL")
    spec = set_field(load_ref(), "death", "death_date", kind="expression", expression="'2020/03/04'::date")
    assert errors(validate_table_mapping(spec.mapping_for("death"), spec, None, conn, schemas, cfg=cfg, link_columns={})) == []
    assert scalar(conn, "SELECT current_setting('DateStyle')") == server_style  # rolled back


@pytest.mark.postgres
def test_correlated_subquery_against_db(staged):
    conn, schemas, cfg = staged
    spec = set_field(load_ref(), "death", "death_date", expression=(
        "COALESCE(x.dod::date, (SELECT MAX(r.end_date::date) FROM {src}.residency_episodes r "
        "WHERE r.individual_id = x.individual_id))"))
    assert errors(validate_spec(spec, None, conn, schemas, link_columns={})) == []
    spec = set_field(spec, "death", "death_datetime", kind="expression",
                     expression="(SELECT MAX(r.end_date::timestamp) FROM residency_episodes r)")
    issues = validate_spec(spec, None, conn, schemas, link_columns={})  # a bare name inside an expression is not the staged table
    assert has(issues, "death", "death_datetime", "write the source table as {src}.residency_episodes")
    spec = set_field(spec, "death", "death_datetime", expression="(SELECT MAX(r.x::timestamp) FROM elsewhere r)")
    issues = validate_spec(spec, None, conn, schemas, link_columns={})  # unknown to the catalog: the database reports it
    assert any(i.target_table == "death" and "cannot read its SQL" in i.message and "elsewhere" in i.message
               for i in errors(issues))


@pytest.mark.postgres
def test_reference_concepts_text(staged):
    conn, schemas, cfg = staged
    text = reference_concepts_text(conn, schemas)
    lines = text.splitlines()
    assert lines[0] == "concept_id | concept_name | domain | vocabulary"
    assert "8507 | MALE | Gender | Gender" in lines
    assert "9202 | Outpatient Visit | Visit | Visit" in lines
    assert "32817 | EHR | Type Concept | Type Concept" in lines
    assert not any("SNOMED" in ln for ln in lines)
    assert lines.index("8507 | MALE | Gender | Gender") < lines.index("9201 | Inpatient Visit | Visit | Visit")
    assert len(reference_concepts_text(conn, schemas, limit_per_domain=1, type_concept_limit=1).splitlines()) == 1 + 3

    # relevance, not concept_id: the domain's own vocabulary first, common provenance types first
    execute(conn, f"""INSERT INTO {schemas.vocab}.concept (concept_id, concept_name, domain_id, vocabulary_id,
        concept_class_id, standard_concept, concept_code, valid_start_date, valid_end_date) VALUES
        (8, 'Ambulance - Land', 'Visit', 'CMS Place of Service', 'Visit', 'S', '41', '1970-01-01', '2099-12-31'),
        (9, 'Aardvark legacy type', 'Type Concept', 'Type Concept', 'Type Concept', 'S', 'X1', '1970-01-01', '2099-12-31'),
        (10, 'Registry', 'Type Concept', 'Type Concept', 'Type Concept', 'S', 'X2', '1970-01-01', '2099-12-31')""")
    lines = reference_concepts_text(conn, schemas).splitlines()
    visits = [ln.split(" | ")[1] for ln in lines if " | Visit | " in ln]
    assert visits == ["Emergency Room Visit", "Inpatient Visit", "Outpatient Visit", "Ambulance - Land"]
    types = [ln.split(" | ")[1] for ln in lines if " | Type Concept | " in ln]
    assert types == ["EHR", "Registry", "Aardvark legacy type"]
    lines = reference_concepts_text(conn, schemas, limit_per_domain=1, type_concept_limit=2).splitlines()
    assert [ln.split(" | ")[1] for ln in lines[1:]] == ["FEMALE", "Emergency Room Visit", "EHR", "Registry"]
    conn.rollback()


# --------------------------------------------------------------------------------------
# design flow with recorded answers
# --------------------------------------------------------------------------------------


def record_reference(replay_dir: Path, spec: ETLSpec) -> None:
    plan = TablePlan(
        person_key=spec.person_key,
        visit_key=spec.visit_key,
        observation_period=spec.observation_period,
        tables=[
            PlannedTable(target_table=tm.target_table, source_tables=[tm.source.table], rationale=tm.rationale)
            for tm in spec.table_mappings
        ],
        assumptions=spec.assumptions,
        open_questions=spec.open_questions,
    )
    save_recording(replay_dir, "design", "plan", {"kind": "structured", "output": plan.model_dump(mode="json")})
    for tm in spec.table_mappings:
        save_recording(
            replay_dir, "design", f"table:{tm.target_table}", {"kind": "structured", "output": tm.model_dump(mode="json")}
        )


@pytest.mark.postgres
def test_design_reproduces_reference_spec(staged, tmp_path):
    conn, schemas, cfg = staged
    ref = load_ref()
    replay = tmp_path / "replay"
    record_reference(replay, ref)
    ws = Workspace(tmp_path / "work")
    llm = ReplayLLM(replay, ws)

    spec = design_etl(profile_from_db(conn, schemas), None, cfg, llm, conn, schemas, ws, link_columns={})
    assert spec.model_dump() == ref.model_dump()

    text = ws.spec_yaml.read_text()
    assert text.startswith("# ETL specification for omop-agent")
    assert ws.load_yaml(ws.spec_yaml, ETLSpec).model_dump() == ref.model_dump()
    assert "## Table mappings" in ws.spec_md.read_text()
    issues = json.loads((ws.root / "design_issues.json").read_text())
    assert [i for i in issues if i["severity"] == "error"] == []
    audit = ws.read_audit()
    done = [e for e in audit if e["event"] == "design_complete"]
    assert done and done[0]["tables"] == [tm.target_table for tm in ref.table_mappings] and done[0]["errors"] == 0

    calls = sorted((ws.root / "llm_calls").glob("*.json"))
    assert len(calls) == 1 + len(ref.table_mappings)
    person_call = json.loads(next(c for c in calls if c.name.endswith("table_person.json")).read_text())
    # one system prompt for every call (cached by the provider): instructions + shared reference
    system = person_call["system"]
    assert system.startswith(DESIGN_SYSTEM)
    assert {json.loads(c.read_text())["system"] for c in calls} == {system}
    assert "concept_map  local codes" in system and "8507 | MALE" in system
    assert "all columns typed text" in system and "VOCABULARIES LOADED: " in system
    assert "to_date(x, 'DD/MM/YYYY')" in system and "Never pass a strftime pattern" in system
    assert "never auto_id" in system and "normally kind auto_id" not in system
    prompt = person_call["prompt"]
    assert "TABLE person:" in prompt and "SOURCE TABLE individuals" in prompt
    assert "SOURCE TABLE diagnoses" not in prompt  # only this table's sources
    assert "concept_map  local codes" not in prompt and "8507 | MALE" not in prompt  # not repeated per table
    assert "Person key: individuals.individual_id" in prompt


@pytest.mark.postgres
def test_design_drafts_in_load_order(staged, tmp_path):
    """A plan that lists the records before the people: the person and visit mappings are drafted first,
    so the prompts of the records show their keys, and the spec keeps the plan's order."""
    conn, schemas, cfg = staged
    ref = load_ref()
    first = ["condition_occurrence", "drug_exposure"]
    reordered = ref.model_copy(update={"table_mappings": [tm for tm in ref.table_mappings if tm.target_table in first]
                                       + [tm for tm in ref.table_mappings if tm.target_table not in first]})
    replay = tmp_path / "replay"
    record_reference(replay, reordered)
    ws = Workspace(tmp_path / "work")

    spec = design_etl(profile_from_db(conn, schemas), None, cfg, ReplayLLM(replay, ws), conn, schemas, ws, link_columns={})
    assert spec.model_dump() == reordered.model_dump()
    calls = [json.loads(c.read_text()) for c in sorted((ws.root / "llm_calls").glob("*.json"))]
    assert [c["key"] for c in calls] == [
        "plan", "table:person", "table:visit_occurrence", "table:condition_occurrence", "table:drug_exposure",
        "table:measurement", "table:death", "table:observation_period"]
    prompts = {c["key"]: c["prompt"] for c in calls}
    for key in ("table:condition_occurrence", "table:drug_exposure"):
        assert "Person mappings drafted so far" in prompts[key] and "  - individuals (i): i.individual_id" in prompts[key]
        assert "Visit mappings drafted so far" in prompts[key] and "  - clinic_visits (v): v.visit_id" in prompts[key]
    assert "Person mappings drafted so far" not in prompts["table:person"]


@pytest.mark.postgres
def test_design_prompts_carry_the_notes(staged, tmp_path):
    conn, schemas, cfg = staged
    ref = load_ref()
    replay = tmp_path / "replay"
    record_reference(replay, ref)
    ws = Workspace(tmp_path / "work")
    notes = ["individuals.sex code 9 means unknown.", "12 lab results belong to people missing from the registry."]
    annotations = SourceAnnotations(tables=[], columns=[], notes=notes)
    design_etl(profile_from_db(conn, schemas), annotations, cfg, ReplayLLM(replay, ws), conn, schemas, ws, link_columns={})
    calls = [json.loads(c.read_text()) for c in (ws.root / "llm_calls").glob("*.json")]
    assert len(calls) == 1 + len(ref.table_mappings)
    for call in calls:  # the plan and every table see the notes
        assert "NOTES ON THE SOURCE DATA" in call["system"]
        assert all(f"- {n}" in call["system"] for n in notes)


@pytest.mark.postgres
def test_design_revises_invalid_mapping(staged, tmp_path):
    conn, schemas, cfg = staged
    ref = load_ref()
    replay = tmp_path / "replay"
    record_reference(replay, ref)
    broken = drop_field(ref, "person", "year_of_birth")
    broken = set_field(broken, "person", "gender_concept_id", expression="CASE p.sex WHEN '1' THEN 8507 ELSE 0 END")
    save_recording(replay, "design", "table:person",
                   {"kind": "structured", "output": broken.mapping_for("person").model_dump(mode="json")})
    save_recording(replay, "design", "table:person:revision1",
                   {"kind": "structured", "output": ref.mapping_for("person").model_dump(mode="json")})
    ws = Workspace(tmp_path / "work")

    spec = design_etl(profile_from_db(conn, schemas), None, cfg, ReplayLLM(replay, ws), conn, schemas, ws, link_columns={})
    assert spec.model_dump() == ref.model_dump()
    rev = [e for e in ws.read_audit() if e["event"] == "design_revision"]
    assert [e["key"] for e in rev] == ["table:person:revision1"]
    assert any("year_of_birth" in x for x in rev[0]["issues"])
    call = next((ws.root / "llm_calls").glob("*_table_person_revision1.json"))
    prompt = json.loads(call.read_text())["prompt"]
    assert "YOUR PREVIOUS MAPPING" in prompt and "alias 'p' is not declared" in prompt


@pytest.mark.postgres
def test_design_keeps_remaining_issues(staged, tmp_path):
    conn, schemas, cfg = staged
    ref = load_ref()
    replay = tmp_path / "replay"
    record_reference(replay, ref)
    broken = drop_field(ref, "death", "death_date")
    save_recording(replay, "design", "table:death",
                   {"kind": "structured", "output": broken.mapping_for("death").model_dump(mode="json")})
    ws = Workspace(tmp_path / "work")

    spec = design_etl(profile_from_db(conn, schemas), None, cfg, ReplayLLM(replay, ws), conn, schemas, ws, link_columns={})
    assert spec.mapping_for("death").model_dump() == broken.mapping_for("death").model_dump()
    issues = json.loads((ws.root / "design_issues.json").read_text())
    assert any(i["severity"] == "error" and i["target_field"] == "death_date" for i in issues)
    assert [e["key"] for e in ws.read_audit() if e["event"] == "design_revision_unavailable"] == ["table:death:revision1"]


class _FlakyModel(ReplayLLM):
    """Recorded answers from a 'model' that fails once on the calls listed in ``fail_on``, and that
    takes part in the answer journal like a live provider does."""

    def __init__(self, replay_dir, ws, fail_on=()):
        super().__init__(replay_dir, ws)
        self.fail_on = set(fail_on)
        self.asked: list[str] = []

    def answer_identity(self):
        return {"provider": "flaky", "model": "test"}

    def structured(self, *, stage, key, system, prompt, output):
        self.asked.append(key)
        if key in self.fail_on:
            self.fail_on.discard(key)
            raise LLMError(f"{stage}/{key}: RemoteProtocolError: Server disconnected without sending a response")
        return super().structured(stage=stage, key=key, system=system, prompt=prompt, output=output)


@pytest.mark.postgres
def test_a_design_that_failed_part_way_resumes(staged, tmp_path):
    """The model server died on the fifth table (measurement): the rerun asks only for it and the rest."""
    conn, schemas, cfg = staged
    ref = load_ref()
    replay = tmp_path / "replay"
    record_reference(replay, ref)
    ws = Workspace(tmp_path / "work")
    profile = profile_from_db(conn, schemas)
    order = ["plan", "table:person", "table:visit_occurrence", "table:condition_occurrence", "table:drug_exposure",
             "table:measurement", "table:death", "table:observation_period"]  # the drafting order

    first = _FlakyModel(replay, ws, fail_on={"table:measurement"})
    with pytest.raises(LLMError, match="Server disconnected"):
        design_etl(profile, None, cfg, first, conn, schemas, ws, link_columns={})
    assert first.asked == order[:6] and not ws.spec_yaml.exists()
    assert len(list((ws.llm_answers_dir / "design").glob("*.json"))) == 5

    again = _FlakyModel(replay, ws)
    spec = design_etl(profile, None, cfg, again, conn, schemas, ws, link_columns={})
    assert again.asked == order[5:]  # nothing asked again for the plan and the four tables already drafted
    assert spec.model_dump() == ref.model_dump()
    assert [e["key"] for e in ws.read_audit() if e["event"] == "llm_answer_reused"] == order[:5]
    # a finished design leaves nothing behind, so the next one is a new draft
    assert list((ws.llm_answers_dir / "design").glob("*.json")) == []
    third = _FlakyModel(replay, ws)
    design_etl(profile, None, cfg, third, conn, schemas, ws, link_columns={})
    assert third.asked == order


@pytest.mark.postgres
def test_a_design_asked_to_start_over_does_not_resume(staged, tmp_path):
    conn, schemas, cfg = staged
    replay = tmp_path / "replay"
    record_reference(replay, load_ref())
    ws = Workspace(tmp_path / "work")
    profile = profile_from_db(conn, schemas)
    with pytest.raises(LLMError):
        design_etl(profile, None, cfg, _FlakyModel(replay, ws, fail_on={"table:death"}), conn, schemas, ws, link_columns={})
    assert list((ws.llm_answers_dir / "design").glob("*.json"))
    again = _FlakyModel(replay, ws)
    design_etl(profile, None, cfg, again, conn, schemas, ws, resume=False, link_columns={})
    assert again.asked[0] == "plan" and len(again.asked) == 8
    assert [e for e in ws.read_audit() if e["event"] == "llm_answer_reused"] == []


@pytest.mark.postgres
def test_a_changed_prompt_is_not_answered_from_the_journal(staged, tmp_path):
    """E.g. a changed privacy setting changes what the prompts show: every call is made again."""
    conn, schemas, cfg = staged
    replay = tmp_path / "replay"
    record_reference(replay, load_ref())
    ws = Workspace(tmp_path / "work")
    profile = profile_from_db(conn, schemas)
    with pytest.raises(LLMError):
        design_etl(profile, None, cfg, _FlakyModel(replay, ws, fail_on={"table:death"}), conn, schemas, ws, link_columns={})
    annotations = SourceAnnotations(tables=[], columns=[], notes=["individuals.sex code 9 means unknown."])
    again = _FlakyModel(replay, ws)
    design_etl(profile, annotations, cfg, again, conn, schemas, ws, link_columns={})
    assert len(again.asked) == 8


@pytest.mark.postgres
def test_a_server_that_goes_away_during_a_revision_stops_the_design(staged, tmp_path):
    """A live server that cannot be reached for a revision (it was killed and did not come back within
    the retries) stops the design so the rerun resumes; it is not saved with the error unrevised.
    A recording that has no revision (replay) still keeps the remaining issue, as before."""
    conn, schemas, cfg = staged
    ref = load_ref()
    replay = tmp_path / "replay"
    record_reference(replay, ref)
    broken = drop_field(ref, "person", "year_of_birth")
    save_recording(replay, "design", "table:person",
                   {"kind": "structured", "output": broken.mapping_for("person").model_dump(mode="json")})
    save_recording(replay, "design", "table:person:revision1",
                   {"kind": "structured", "output": ref.mapping_for("person").model_dump(mode="json")})
    ws = Workspace(tmp_path / "work")
    profile = profile_from_db(conn, schemas)

    class Down(_FlakyModel):
        def structured(self, *, stage, key, system, prompt, output):
            if key == "table:person:revision1" and "down" in self.fail_on:
                self.asked.append(key)
                raise LLMUnavailable("cannot reach the model server at http://127.0.0.1:8080/v1 (connection refused)")
            return super().structured(stage=stage, key=key, system=system, prompt=prompt, output=output)

    with pytest.raises(LLMUnavailable, match="cannot reach"):
        design_etl(profile, None, cfg, Down(replay, ws, fail_on={"down"}), conn, schemas, ws, link_columns={})
    assert not ws.spec_yaml.exists()
    again = Down(replay, ws)
    spec = design_etl(profile, None, cfg, again, conn, schemas, ws, link_columns={})
    assert again.asked == ["table:person:revision1"]  # the drafts were kept; only the revision is asked
    assert spec.model_dump() == ref.model_dump()


def test_a_new_draft_whose_old_answers_cannot_be_removed_does_not_start(tmp_path, monkeypatch):
    """Otherwise the old answers would stay behind for the next run to reuse."""
    from omop_agent.llm.resume import AnswerJournal

    profile = counted(SourceProfile(source_type="csv", generated_at=datetime.now(timezone.utc), min_cell_count=5, tables=[]))
    cfg = ProjectConfig.model_validate(
        {"name": "t", "source": {"type": "csv", "path": str(tmp_path)}, "target": {"url": "postgresql://unused"}}
    )
    monkeypatch.setattr(AnswerJournal, "clear", lambda self: False)
    with pytest.raises(RuntimeError, match="cannot be removed"):
        design_etl(profile, None, cfg, NullLLM(), None, Schemas("cdm", "cdm", "src", "etl", "results"),
                   Workspace(tmp_path / "w"), resume=False, link_columns={})


@pytest.mark.postgres
def test_a_saved_design_whose_answers_cannot_be_removed_says_so(staged, tmp_path, monkeypatch):
    """Otherwise the next `omop-agent design` would quietly reuse every answer instead of drafting anew."""
    from omop_agent.llm.resume import AnswerJournal

    conn, schemas, cfg = staged
    replay = tmp_path / "replay"
    record_reference(replay, load_ref())
    ws = Workspace(tmp_path / "work")
    monkeypatch.setattr(AnswerJournal, "clear", lambda self: False)
    with pytest.raises(RuntimeError, match="cannot be removed"):
        design_etl(profile_from_db(conn, schemas), None, cfg, _FlakyModel(replay, ws), conn, schemas, ws, link_columns={})
    assert ws.spec_yaml.exists()


def test_design_needs_an_llm(tmp_path):
    profile = counted(SourceProfile(source_type="csv", generated_at=datetime.now(timezone.utc), min_cell_count=5, tables=[]))
    cfg = ProjectConfig.model_validate(
        {"name": "t", "source": {"type": "csv", "path": str(tmp_path)}, "target": {"url": "postgresql://unused"}}
    )
    with pytest.raises(RuntimeError, match="needs an LLM"):
        design_etl(profile, None, cfg, NullLLM(), None, Schemas("cdm", "cdm", "src", "etl", "results"), link_columns={})


# --------------------------------------------------------------------------------------
# markdown
# --------------------------------------------------------------------------------------


def test_render_spec_md():
    spec = set_field(
        load_ref(), "condition_occurrence", "condition_concept_id",
        expression="CASE WHEN d.icd10 ~ '^[A-Z][0-9]{3}$' THEN substr(d.icd10,1,3)||'.'||substr(d.icd10,4) ELSE d.icd10 END",
    )
    md = render_spec_md(spec)
    assert md.startswith("# ETL specification")
    assert "**Person key:** `individuals`.`individual_id`" in md
    assert "**Observation periods:** loaded by a table mapping" in md
    assert "| 1 | individuals | → | person | 11 |" in md
    assert "### condition_occurrence ← `diagnoses` (d)" in md
    assert "| CDM field | kind | source / expression | vocabulary | rationale |" in md
    assert "\\|\\|'.'\\|\\|" in md  # pipes in expressions are escaped
    assert "| condition_concept_id | vocab_code |" in md and "ICD10 (standard)" in md
    assert "SRC_DRUG → Drug" in md
    assert "| drug_exposure_id | auto_id | *generated surrogate key* |" in md
    assert "## Assumptions" in md and "- HDSS residency episodes define observation periods." in md
    assert "## Open questions" in md
    # escaped pipes keep the row at five cells
    rows = [ln for ln in md.splitlines() if ln.startswith("| condition_concept_id")]
    assert rows and rows[0].replace("\\|", "").count("|") == 6


@pytest.mark.parametrize("sql, name", [
    # functions that run the SQL given to them as text, which the checks above never see
    ("(SELECT string_agg(word, ' ') FROM ts_stat('SELECT to_tsvector(description) FROM etl.code_map'))", "ts_stat"),
    ("ts_rewrite('a'::tsquery, 'SELECT q, r FROM etl.code_map')::text", "ts_rewrite"),
    # catalog relations named without pg_catalog. (it is on every search_path)
    ("(SELECT histogram_bounds::text FROM pg_stats WHERE tablename = 'code_map')", "pg_stats"),
    ("(SELECT query FROM pg_stat_activity LIMIT 1)", "pg_stat_activity"),
    ("(SELECT query FROM pg_stat_get_activity(NULL) LIMIT 1)", "pg_stat_get_activity"),
])
def test_spec_sql_cannot_read_through_text_queries_or_the_catalog(sql, name):
    """A fragment may not run SQL handed to a function as text, or read a catalog relation: both
    reach tables and other sessions' statements that the fragment never names."""
    from omop_agent.sqlguard import fragment_issues

    issues = fragment_issues(sql)
    assert any(name in i for i in issues), issues


# fragments PostgreSQL leaves open (an unterminated comment, string or quoted name), or reads in a
# way a single fragment's checks cannot follow (a string continued on another line)
_INCOMPLETE = [
    "x /* note",
    "x /* outer /* inner */ still open",
    "'Nakato",
    "E'it\\'s",
    '"first_name',
    "'it''s",
    "E'a''\\'",  # a doubled quote stays inside the string, so the escaped quote leaves it open
    "xE'\\''",  # the E does not start a token, so the string is a plain one, and a quote is left open
    "x --\r'",  # a line comment ends at a carriage return too
    "E'a'\n'\\'",  # a string continued on the next line keeps the backslash escapes of E''
    "'a'\n'b'",  # a string continued on another line, refused even when it is complete
    "0x1E'\\''",  # the E ends a number, so the string is a plain one, and a quote is left open
    "\u20acE'\\''",  # a non-ASCII character is part of a name, so E'' does not start here
    "\u00a0E'\\''",
]


@pytest.mark.parametrize("fragment", _INCOMPLETE)
def test_a_fragment_must_be_complete_on_its_own(fragment):
    """A comment, string or quoted name left open in one fragment would run on into the text that
    follows it, which differs between the SQL the checks read and the SQL the build runs."""
    from omop_agent.sqlguard import fragment_issues

    assert any("not complete on its own" in x for x in fragment_issues(fragment)), fragment


@pytest.mark.parametrize("fragment", [
    "x /* note */ + 1",
    "x /* outer /* inner */ closed */",
    "'it''s' || \"a\"\"b\"",
    "E'it\\'s'",
    "x -- a note at the end",
    "'/* not a comment'",
    "x - -1",
    "x -- it's",
    "'\\'",
    "'a' || 'b'",
])
def test_a_complete_fragment_is_not_refused_as_incomplete(fragment):
    from omop_agent.sqlguard import fragment_issues

    assert not any("not complete on its own" in x for x in fragment_issues(fragment)), fragment


@pytest.mark.parametrize("fragment, issue", [
    ("E''\n'\\' ' || current_setting('server_version') || E'\\''", "current_setting"),
    ("i.sex --\r || current_setting('data_directory')", "current_setting"),
    ("$\u20ac$'$\u20ac$ || current_setting('server_version') || $\u20ac$'$\u20ac$", "dollar"),
    ("$\u00a0$ x $\u00a0$", "dollar"),
    ("1 /* /* */ ' */ || current_setting('server_version') || /* ' */ ''", "current_setting"),
    ("$E'\\'' || current_setting('server_version') || '", "current_setting"),
])
def test_the_static_checks_read_strings_and_comments_as_postgresql_does(fragment, issue):
    """No string, comment or dollar quote may hide a call from the static checks: each case is
    refused for the call or the dollar quote itself, not only for some other reason."""
    from omop_agent.sqlguard import fragment_issues

    assert any(issue in i for i in fragment_issues(fragment)), (fragment, fragment_issues(fragment))


@pytest.mark.parametrize("sql, code, not_code", [
    ("x /* a /* b */ c */ || y", "|| y", "c"),
    ("i.sex || /* /* */ ' */ i.first_name || /* ' */ ''", "i.first_name", "'"),
    ("a$E'b' || y", "|| y", "b"),
    ("$E'\\'' || y || '", "|| y ||", "\\"),
    ("x --\r y", "y", "--"),
    ("'it''s' || y", "|| y", "s"),
    ("\"it\"\"s\" || y", "|| y", "\""),
    ("x$a$ || y || z$a$ || 'q'", "|| y ||", "q"),  # a '$' inside a name opens no dollar quote
    ("x || E'a' || y", "|| y", "E"),  # the E of E'' belongs to the string
])
def test_code_text_is_what_postgresql_reads_as_code(sql, code, not_code):
    """strip_literals and code_text, which the static checks and the privacy check read, keep
    exactly the text PostgreSQL reads as code."""
    from omop_agent.sqlguard import code_text, strip_literals

    for read in (strip_literals(sql), code_text(sql)):
        assert code in read, (sql, read)
    assert not_code not in strip_literals(sql), (sql, strip_literals(sql))


@pytest.mark.parametrize("sql", ["x" + "$" * 20000, "--\n" * 100000, "a$b " * 20000, "/* */ 'a' \"b\" " * 20000])
def test_reading_a_fragment_takes_time_in_proportion_to_its_length(sql):
    """A long fragment, written by the model or by hand, is read in one pass: it cannot stall the
    checks that run before every build."""
    import time

    from omop_agent.sqlguard import fragment_issues

    start = time.perf_counter()
    fragment_issues(sql)
    assert time.perf_counter() - start < 2, len(sql)


def test_code_text_reads_a_doubled_quote_in_a_quoted_name_as_one_quote():
    from omop_agent.sqlguard import code_text

    assert code_text('"a""b" || y') == 'a"b || y'


# pieces placed around a call to build fragments whose call PostgreSQL may or may not run
_JUNK = ["'", '"', "E'", "$E'", "--", "/*", "*/", "\\", "\n", "\r", " ", "''", "x", "/* /* */"]


@pytest.mark.postgres
def test_every_call_postgresql_runs_is_seen_by_the_static_checks(pg):
    """Differential: no fragment the guard accepts runs a call the static checks did not see."""
    import itertools

    from omop_agent.sqlguard import fragment_issues

    conn, _ = pg
    marker = "current_setting('server_version')"
    version = conn.execute("SHOW server_version").fetchone()["server_version"]
    pieces = ["".join(p) for k in range(4) for p in itertools.product(_JUNK, repeat=k)]
    ran = []
    for a, b in itertools.product(pieces, ["", *_JUNK]):
        for fragment in (f"'' || {a} {marker} {b} || ''", f"'' || {a} || {marker} || {b} || ''"):
            if fragment_issues(fragment):
                continue
            try:
                with conn.transaction():
                    value = conn.execute(f"SELECT ({fragment}\n)::text AS v").fetchone()["v"]
            except psycopg.Error:
                continue
            if value and value.startswith(version):
                ran.append(fragment)
    assert ran == []


@pytest.mark.postgres
def test_every_fragment_postgresql_leaves_open_is_refused(pg):
    """Differential: each fragment the server reports as unterminated is refused by the guard."""
    from omop_agent.sqlguard import fragment_issues

    conn, _ = pg
    corpus = _INCOMPLETE + ["x /* a */ + 1", "'a' || 'b'", "x -- note", "$$ a", "$t$ a", "'a'\n'b'", "U&'a",
                            "B'01", "X'0f", "N'a", "x /*/ y", "x */ y", "e'\\\\'", "\"a\"\"b"]
    left_open = []
    for fragment in corpus:
        try:
            with conn.transaction():
                conn.execute(f"SELECT {fragment}\n")
        except psycopg.Error as e:
            if "unterminated" in str(e):
                left_open.append(fragment)
    assert left_open, "the corpus must hold fragments the server leaves open"
    assert [f for f in left_open if not fragment_issues(f)] == []


def test_a_comment_opened_in_one_field_and_closed_in_another_is_refused():
    spec = set_field(load_ref(), "person", "person_source_value", kind="expression", expression="i.sex /* ")
    spec = set_field(spec, "person", "gender_source_value", kind="expression", expression="*/ i.sex")
    assert has(validate_spec(spec, None, link_columns={}), "person", "person_source_value", "not complete on its own")


def test_a_column_named_like_a_catalog_relation_is_fine():
    from omop_agent.sqlguard import fragment_issues

    assert fragment_issues("s.pg_stats + s.ts_stat") == []


@pytest.mark.parametrize("sql, name", [
    ("nextval('etl.some_seq')", "nextval"),
    ("setval('etl.some_seq', 1)", "setval"),
    ("currval('etl.some_seq')", "currval"),
    ("lastval()", "lastval"),
    ("setseed(0.5)", "setseed"),
    ("lo_unlink(16400)", "lo_unlink"),
    ("lo_from_bytea(0, 'a')", "lo_from_bytea"),
    ("lo_creat(-1)", "lo_creat"),
    ("lowrite(0, 'a')", "lowrite"),
    ("loread(0, 1)", "loread"),
    ("brin_summarize_range('etl.code_map'::regclass, 0)", "brin_summarize_range"),
    ("gin_clean_pending_list('etl.code_map'::regclass)", "gin_clean_pending_list"),
])
def test_spec_sql_cannot_call_functions_with_side_effects(sql, name):
    """Sequences, large objects, index maintenance and the random seed are state outside the row
    being loaded: spec SQL may not change or read them."""
    from omop_agent.sqlguard import fragment_issues

    assert any(f"{name}()" in x for x in fragment_issues(sql)), sql


def test_columns_named_like_those_functions_are_fine():
    from omop_agent.sqlguard import fragment_issues

    assert fragment_issues("s.nextval + s.lo_size + s.lowrite") == []


# --------------------------------------------------------------------------------------
# what all of a mapping's SQL may read and call (pii_reads.mapping_scope)
# --------------------------------------------------------------------------------------


@pytest.fixture
def other_project(staged):
    """A copy of the staged source in another schema of the same database, as another project's
    staging would be."""
    conn, schemas, _ = staged
    other = schemas.src[:-3] + "otherproj"
    execute(conn, f'CREATE SCHEMA "{other}"; CREATE TABLE "{other}".individuals AS SELECT * FROM {schemas.src}.individuals')
    conn.commit()
    yield f'"{other}".individuals'
    execute(conn, f'DROP SCHEMA "{other}" CASCADE')
    conn.commit()


def _person(**changes) -> ETLSpec:
    spec = load_ref().model_copy(deep=True)
    tm = spec.mapping_for("person")
    for k, v in changes.items():
        setattr(tm, k, v)
    return spec


def _out_of_scope_specs(o: str) -> dict[str, ETLSpec]:
    """The SQL of a mapping other than the values it loads, each reading another schema."""
    return {
        "join": _person(joins=[JoinSpec(table=o, alias="o", on="o.individual_id = i.individual_id")]),
        "filter": _person(where=f"i.individual_id IN (SELECT individual_id FROM {o})"),
        "dedup order": _person(dedup_order=f"(SELECT MIN(phone) FROM {o})"),
    }


@pytest.fixture
def no_static_guard(monkeypatch):
    """The static reading of spec SQL switched off, so what is tested is the database's own record
    of what the SQL reads: the second of the two checks, which holds when the first misses."""
    import omop_agent.design.validate as v

    monkeypatch.setattr(v, "_mapping_sql_problems", lambda tm: [])
    monkeypatch.setattr(v, "_key_sql_problems", lambda key: [])


def _refuses(issues, other: str, **where) -> bool:
    return any(other in i.message and all(getattr(i, k) == x for k, x in where.items()) for i in errors(issues))


@pytest.mark.postgres
def test_spec_sql_may_read_only_the_projects_own_schemas(staged, other_project, no_static_guard):
    """Joins, filters, dedup orders and keys select rows rather than load values, so the identifier
    check leaves them out; they may still read only the project's source, ETL and vocabulary schemas."""
    conn, schemas, _ = staged
    other = other_project.split(".")[0].strip('"')
    assert errors(validate_spec(load_ref(), demo_profile(), conn, schemas, link_columns={})) == []
    for what, spec in _out_of_scope_specs(other_project).items():
        issues = validate_spec(spec, demo_profile(), conn, schemas, link_columns={})
        assert _refuses(issues, other, target_table="person"), (what, issues)
        tm = spec.mapping_for("person")
        assert _refuses(validate_table_mapping(tm, spec, demo_profile(), conn, schemas, link_columns={}), other), what
    spec = load_ref().model_copy(deep=True)
    spec.person_key.expression = f"(SELECT MIN(o.individual_id) FROM {other_project} o)"
    issues = validate_spec(spec, demo_profile(), conn, schemas, link_columns={})
    assert any(i.message.startswith("key individuals.") and other in i.message for i in errors(issues)), issues


@pytest.mark.postgres
def test_the_build_refuses_spec_sql_outside_the_project_however_the_spec_reached_it(staged, other_project,
                                                                                     no_static_guard):
    """A spec handed to the build without the validator (as the repair loop does) is checked again
    by the database right before it runs: the mapping is not built."""
    from omop_agent.etl.runner import run_etl

    conn, schemas, cfg = staged
    other = other_project.split(".")[0].strip('"')
    for what, spec in _out_of_scope_specs(other_project).items():
        result = run_etl(conn, schemas, spec, cfg)
        person = [s for s in result.steps if s.target_table == "person" and s.error]
        assert person and other in person[0].error and "may use only the project's" in person[0].error, (
            what, [(s.step, s.error) for s in result.steps])
        assert all(s.rows_inserted == 0 for s in result.steps if s.target_table == "person"), what


@pytest.mark.postgres
def test_the_build_runs_no_sql_of_a_refused_key(staged, other_project, no_static_guard, monkeypatch):
    """Other steps embed a key's SQL too (the visit links counted for every table that links to a
    visit, when custom SQL also writes visits): once the key is refused, no statement the build runs
    holds its SQL. The check's own views, which are never run, are the only statements that do."""
    import psycopg

    from omop_agent.etl.runner import run_etl
    from omop_agent.models import CustomSQL

    conn, schemas, cfg = staged
    other = other_project.split(".")[0].strip('"')
    spec = load_ref().model_copy(deep=True)
    spec.visit_key.expression = (f"CASE WHEN EXISTS (SELECT 1 FROM {other_project}) THEN ({spec.visit_key.expression}) END")
    spec.custom_sql.append(CustomSQL(name="more_visits", target_table="visit_occurrence",
                                     sql="INSERT INTO {cdm}.visit_occurrence SELECT * FROM {cdm}.visit_occurrence WHERE false"))
    ran: list[str] = []
    real = psycopg.Cursor.execute

    def spy(cur, query, *a, **kw):
        text = query if isinstance(query, str) else str(query)
        if other in text and not text.lstrip().startswith("CREATE TEMP VIEW omop_agent_"):
            ran.append(text[:120])
        return real(cur, query, *a, **kw)

    monkeypatch.setattr(psycopg.Cursor, "execute", spy)
    result = run_etl(conn, schemas, spec, cfg)
    assert any(s.error and "may use only the project's" in s.error for s in result.steps)
    assert ran == []


@pytest.mark.postgres
@pytest.mark.parametrize("expression, refused", [
    ("nextval('{etl}.x_seq')::text", True),
    ("setval('{etl}.x_seq', 1)::text", True),
    ("lo_unlink(1)::text", True),
    ("pg_notify('c', 'x')::text", True),
    ("set_limit(0.1)::text", True),            # pg_trgm's: it changes the session's threshold
    ("(WITH x AS (SELECT setval('{etl}.x_seq', 1) AS n) SELECT n FROM x)::text", True),
    ("random()::text", False),
    ("gen_random_uuid()::text", False),
    ("clock_timestamp()::text", False),
    ("similarity(i.individual_id, 'x')::text", False),
])
def test_the_database_refuses_functions_that_act_outside_the_row(staged, expression, refused):
    """Checked by the database itself, without the static guard (which refuses most of these by name
    first): a volatile function of PostgreSQL or an extension is refused unless it only makes a
    random number or reads the clock."""
    from omop_agent.pii_reads import SQLScopeError, mapping_scope

    conn, schemas, cfg = staged
    execute(conn, f"CREATE SEQUENCE IF NOT EXISTS {schemas.etl}.x_seq")
    conn.commit()
    tm = set_field(load_ref(), "person", "person_source_value", kind="expression",
                   expression=expression.replace("{etl}", schemas.etl)).mapping_for("person")
    if refused:
        with pytest.raises(SQLScopeError, match="volatile function"):
            mapping_scope(conn, schemas, tm, cfg)
    else:
        mapping_scope(conn, schemas, tm, cfg)


@pytest.mark.postgres
def test_the_allowed_volatile_functions_exist_and_are_volatile(staged):
    from omop_agent.pii_reads import VOLATILE_ALLOWED

    conn, _, _ = staged
    rows = fetch_all(conn, "SELECT DISTINCT proname FROM pg_proc WHERE oid < 16384 AND provolatile = 'v' "
                           "AND proname = ANY(%s)", (list(VOLATILE_ALLOWED),))
    assert {r["proname"] for r in rows} == set(VOLATILE_ALLOWED)


@pytest.mark.postgres
def test_an_extensions_relations_are_refused(staged):
    """A site may install an extension whose views read the server's activity (pg_stat_statements);
    spec SQL may not read them, wherever the extension put them."""
    from omop_agent.pii_reads import SQLScopeError, mapping_scope

    conn, schemas, cfg = staged
    ext = schemas.src[:-3] + "stats"
    execute(conn, f"CREATE SCHEMA {ext}; CREATE EXTENSION pg_stat_statements SCHEMA {ext}")
    conn.commit()
    try:
        for spec in (_person(where=f"EXISTS (SELECT 1 FROM {ext}.pg_stat_statements s)"),
                     set_field(load_ref(), "person", "person_source_value", kind="expression",
                               expression=f"(SELECT MIN(left(s.query, 20)) FROM {ext}.pg_stat_statements s)")):
            with pytest.raises(SQLScopeError, match="pg_stat_statements"):
                mapping_scope(conn, schemas, spec.mapping_for("person"), cfg)
    finally:
        execute(conn, f"DROP EXTENSION pg_stat_statements; DROP SCHEMA {ext} CASCADE")
        conn.commit()


@pytest.mark.postgres
@pytest.mark.parametrize("expression", [
    "(SELECT MIN(s.stanullfrac)::text FROM pg_catalog.pg_statistic s)",  # sample values of every column
    "(SELECT MIN(c.relname)::text FROM pg_catalog.pg_class c)",
    "(SELECT MIN(column_name)::text FROM information_schema.columns)",
    "(SELECT MIN(a.query) FROM pg_catalog.pg_stat_activity a)",
])
def test_the_database_refuses_reads_of_its_catalogs(staged, expression):
    """PostgreSQL's own relations are not in a view's dependencies; they are read from the stored query."""
    from omop_agent.pii_reads import SQLScopeError, mapping_scope

    conn, schemas, cfg = staged
    tm = set_field(load_ref(), "person", "person_source_value", kind="expression",
                   expression=expression).mapping_for("person")
    with pytest.raises(SQLScopeError, match="may use only the project's.*it uses .*whose reads the check cannot"):
        mapping_scope(conn, schemas, tm, cfg)


@pytest.mark.postgres
@pytest.mark.parametrize("pattern, regex", [
    ("_CALLED", r"(?!x)x"),
    ("_CALLED", r":(funcid|opfuncid|winfnoid|opno) (\d+)"),  # aggregates no longer found
    ("_CALLED", r":(funcid|opfuncid|aggfnoid|winfnoid) (\d+)"),  # operators no longer found
    ("_OPNOS", r"(?!x)x"),
    ("_RELID", r"(?!x)x"),
    ("_TYPED", r"(?!x)x"),
    ("_TYPE_LISTS", r"(?!x)x"),
    ("_LOCKS", r"(?!x)x"),
])
def test_a_stored_query_the_check_cannot_read_refuses_everything(staged, monkeypatch, pattern, regex):
    """The node text is PostgreSQL's own and may change between versions: a canary query on every
    check fails it closed when any kind of call or read can no longer be found."""
    import re

    from omop_agent import pii_reads

    conn, schemas, cfg = staged
    monkeypatch.setattr(pii_reads, pattern, re.compile(regex))
    with pytest.raises(pii_reads.SQLScopeError, match="stores queries in a form the check does not read"):
        pii_reads.mapping_scope(conn, schemas, load_ref().mapping_for("person"), cfg)


@pytest.mark.postgres
@pytest.mark.parametrize("expression", [
    "table_to_xml('{src}.individuals'::regclass, true, false, '')::text",
    "schema_to_xml('{src}', true, false, '')::text",
    "pg_stat_get_backend_activity(1)",
    "pg_get_viewdef('pg_catalog.pg_stats'::regclass)",
    "has_table_privilege('pg_catalog.pg_statistic', 'SELECT')::text",
    "{etl}.omop_count('x', 'y')::text",  # the build's own counters, which the checks read
])
def test_the_database_refuses_functions_that_read_beyond_their_arguments(staged, expression):
    from omop_agent.pii_reads import SQLScopeError, mapping_scope

    conn, schemas, cfg = staged
    tm = set_field(load_ref(), "person", "person_source_value", kind="expression",
                   expression=expression).mapping_for("person")
    with pytest.raises(SQLScopeError, match="acts on or reads what is outside the row"):
        mapping_scope(conn, schemas, tm, cfg)


@pytest.mark.postgres
@pytest.mark.parametrize(("expression", "refusal"), [
    # a number turned into a schema's name, over rows that are not the source's
    ("(SELECT min(g::oid::regnamespace::text) FROM generate_series(1, 3000) g)", "names of the database's own objects"),
    ("i.individual_id::regclass::text", "names of the database's own objects"),
    ("current_user::text", "names of the database's own objects"),
    ("format_type(23, NULL)", "acts on or reads what is outside the row"),
    ("to_regclass('pg_catalog.pg_class')::text", "acts on or reads what is outside the row"),
    ("pg_partition_root('pg_catalog.pg_class')::text", "acts on or reads what is outside the row"),
    ("inet_server_addr()::text", "acts on or reads what is outside the row"),
    ("current_setting('data_directory')", "acts on or reads what is outside the row"),
    ("(SELECT x.sex FROM {src}.individuals x LIMIT 1 FOR SHARE)", "locks the rows it reads"),
    # a catalog row type, whose columns print catalog names though no node has their type
    ("(('(a,b,c,' || length(i.sex) || ',1,1,1,1,f,1,1)')::pg_catalog.pg_sequences)::text",
     "names of the database's own objects"),
    ("jsonb_populate_record(NULL::pg_catalog.pg_type, '{}')::text", "names of the database's own objects"),
    # a type only in a column definition list
    ("(SELECT x::text FROM json_to_record('{\"a\": 1259}') AS x(a regclass))", "names of the database's own objects"),
    # a catalog-handle type only among a function's OUT columns
    ("ts_debug(i.individual_id)::text", "names of the database's own objects"),
    ("age('1'::xid)::text", "names of the database's own objects"),
    ("('1'::xid8)::text", "names of the database's own objects"),
    # a row type of PostgreSQL's own, a domain over name, an array of catalog rows
    ("(NULL::pg_catalog.pg_settings)::text", "names of the database's own objects"),
    ("(NULL::information_schema.sql_identifier IS NULL)::text", "names of the database's own objects"),
    ("('{}'::pg_catalog.pg_settings[])::text", "names of the database's own objects"),
])
def test_the_database_refuses_sql_that_reads_the_catalogs_or_the_server_by_value(staged, expression, refusal):
    """The values and functions that turn numbers and strings into what the catalogs, the server
    or the session hold are refused, whatever the volatility of the function that reads them, and
    so are row locks."""
    from omop_agent.pii_reads import SQLScopeError, mapping_scope

    conn, schemas, cfg = staged
    tm = set_field(load_ref(), "person", "person_source_value", kind="expression",
                   expression=expression).mapping_for("person")
    with pytest.raises(SQLScopeError, match=refusal):
        mapping_scope(conn, schemas, tm, cfg)


@pytest.mark.postgres
@pytest.mark.parametrize("column_type", ["oid[]", "information_schema.sql_identifier", "{src}.handle_range",
                                         "{src}.handle_multirange"])
def test_a_whole_row_holding_a_catalog_name_type_is_refused(staged, column_type):
    """A source row read whole is a value of the table's row type, and printing it prints each
    column: a column whose type is (or holds, through an array, a domain, a range or a multirange)
    a catalog-handle type makes the row one too, though no node of the query has that type."""
    from omop_agent.pii_reads import SQLScopeError, mapping_scope

    conn, schemas, cfg = staged
    execute(conn, f"CREATE TYPE {schemas.src}.handle_range AS RANGE (subtype = oid, "
                  f"multirange_type_name = {schemas.src}.handle_multirange)")
    execute(conn, f"ALTER TABLE {schemas.src}.individuals ADD COLUMN extra {column_type.format(src=schemas.src)}")
    tm = set_field(load_ref(), "person", "person_source_value", kind="expression",
                   expression="row_to_json(i)::text").mapping_for("person")
    with pytest.raises(SQLScopeError, match="names of the database's own objects"):
        mapping_scope(conn, schemas, tm, cfg)


@pytest.mark.postgres
@pytest.mark.parametrize("expression", [
    "age(now()::timestamp, now()::timestamp)::text",
    "age(now())::text",
    "to_tsvector(i.sex)::text",
    "to_char(now(), 'YYYY-MM-DD')",
    "(SELECT x.a::text FROM json_to_record('{\"a\": 1}') AS x(a integer))",
    "row_to_json(i)::text",  # a whole source row whose columns hold no catalog-handle type
])
def test_the_scope_check_accepts_date_and_text_sql(staged, expression):
    """Date arithmetic and text functions that read only their arguments pass."""
    from omop_agent.pii_reads import mapping_scope

    conn, schemas, cfg = staged
    tm = set_field(load_ref(), "person", "person_source_value", kind="expression",
                   expression=expression).mapping_for("person")
    mapping_scope(conn, schemas, tm, cfg)


_IO = "(_in|_recv|_send|sel|joinsel|_out|_validator|_support|_typanalyze)$"
_REFUSED_BY_TYPE = """EXISTS (SELECT 1 FROM unnest(proargtypes::oid[] || prorettype) a JOIN pg_type t ON t.oid = a
                             WHERE (t.oid < 16384 AND t.typname ~ %(handles)s) OR t.typname = 'internal')"""
# PostgreSQL's STABLE functions that no rule refuses, judged one by one to read no table's rows,
# no statistics and no other session: they compute from their arguments and the session's settings
# for dates, numbers and text search. Those that print or build values of any type (to_jsonb,
# jsonb_populate_record, ...) or look up a text search parser read the catalogs for those types;
# the type rules refuse the types whose values are catalog names. A new release's function fails
# the test below until it is judged.
_STABLE_JUDGED = {
    "age", "anytextcat", "array_to_json", "array_to_string", "bpcharsend", "concat", "concat_ws", "date", "date_add",
    "date_cmp_timestamptz", "date_eq_timestamptz", "date_ge_timestamptz", "date_gt_timestamptz",
    "date_le_timestamptz", "date_lt_timestamptz", "date_ne_timestamptz", "date_part", "date_subtract", "date_trunc",
    "enum_first", "enum_last", "enum_range", "extract", "format", "generate_series", "in_range",
    "interval_pl_timestamptz", "json_agg", "json_agg_strict", "json_build_array", "json_build_object",
    "json_object_agg", "json_object_agg_strict", "json_object_agg_unique", "json_object_agg_unique_strict",
    "json_populate_record", "json_populate_recordset", "json_to_record", "json_to_recordset", "json_to_tsvector",
    "jsonb_agg", "jsonb_agg_strict", "jsonb_build_array", "jsonb_build_object", "jsonb_path_exists_tz",
    "jsonb_path_match_tz", "jsonb_path_query_array_tz", "jsonb_path_query_first_tz", "jsonb_path_query_tz",
    "jsonb_populate_record", "jsonb_populate_recordset", "jsonb_to_record", "jsonb_to_recordset",
    "jsonb_to_tsvector", "make_timestamptz", "money", "now", "numeric", "overlaps", "pg_column_size",
    "pg_split_walfile_name", "pg_timezone_abbrevs", "pg_timezone_names", "phraseto_tsquery", "plainto_tsquery",
    "quote_literal", "quote_nullable", "row_to_json", "statement_timestamp", "textanycat", "textsend", "time",
    "timestamp", "timestamp_cmp_timestamptz", "timestamp_eq_timestamptz", "timestamp_ge_timestamptz",
    "timestamp_gt_timestamptz", "timestamp_le_timestamptz", "timestamp_lt_timestamptz", "timestamp_ne_timestamptz",
    "timestamptz", "timestamptz_cmp_date", "timestamptz_cmp_timestamp", "timestamptz_eq_date",
    "timestamptz_eq_timestamp", "timestamptz_ge_date", "timestamptz_ge_timestamp", "timestamptz_gt_date",
    "timestamptz_gt_timestamp", "timestamptz_le_date", "timestamptz_le_timestamp", "timestamptz_lt_date",
    "timestamptz_lt_timestamp", "timestamptz_mi_interval", "timestamptz_ne_date", "timestamptz_ne_timestamp",
    "timestamptz_pl_interval", "timetz", "timezone", "to_char", "to_date", "to_json", "to_jsonb", "to_number",
    "to_timestamp", "to_tsquery", "to_tsvector", "transaction_timestamp", "ts_debug", "ts_headline", "ts_match_tq",
    "ts_match_tt", "ts_parse", "ts_token_type", "varcharsend", "websearch_to_tsquery", "xml", "xml_is_well_formed",
}
# PostgreSQL's IMMUTABLE functions whose names suggest the catalogs, the server or the session and
# that no rule refuses, judged to compute only from their arguments
_IMMUTABLE_CATALOG_NAMED_JUDGED = {
    "age", "enum_cmp", "enum_eq", "enum_ge", "enum_gt", "enum_larger", "enum_le", "enum_lt", "enum_ne", "enum_smaller",
    "inet_merge", "inet_same_family", "pg_encoding_max_length", "pg_lsn", "pg_lsn_cmp", "pg_lsn_eq", "pg_lsn_ge",
    "pg_lsn_gt", "pg_lsn_hash", "pg_lsn_hash_extended", "pg_lsn_larger", "pg_lsn_le", "pg_lsn_lt", "pg_lsn_mi",
    "pg_lsn_mii", "pg_lsn_ne", "pg_lsn_pli", "pg_lsn_smaller", "pg_size_bytes", "pg_size_pretty", "pg_wal_lsn_diff",
    "pg_walfile_name", "pg_walfile_name_offset", "ts_delete", "ts_filter", "ts_match_qv", "ts_match_vq", "ts_rank",
    "ts_rank_cd", "ts_rewrite", "xid", "xid8_larger", "xid8_smaller", "xid8cmp", "xid8eq", "xid8ge", "xid8gt",
    "xid8in", "xid8le", "xid8lt", "xid8ne", "xid8out", "xid8send", "xideq", "xideqint4", "xidin", "xidneq",
    "xidneqint4", "xidout", "xidsend",
}


@pytest.mark.postgres
def test_every_stable_function_no_rule_refuses_is_judged(staged):
    """Generated from pg_proc: every STABLE function of PostgreSQL is refused (by name, as one of
    CATALOG_READERS, or by a catalog-handle type it takes or returns) or judged to read only its
    arguments. A new PostgreSQL release's function fails this test until it is judged."""
    from omop_agent.pii_reads import CATALOG_HANDLE_TYPES, CATALOG_READERS

    conn, _, _ = staged
    rows = fetch_all(conn, f"""SELECT DISTINCT proname FROM pg_proc
        WHERE oid < 16384 AND provolatile = 's' AND prokind IN ('f', 'w', 'a') AND proname !~ %(readers)s
          AND proname !~ %(io)s AND NOT {_REFUSED_BY_TYPE}""",
                     {"readers": CATALOG_READERS, "io": _IO, "handles": CATALOG_HANDLE_TYPES})
    assert {r["proname"] for r in rows} - _STABLE_JUDGED == set()
    readers = fetch_all(conn, "SELECT DISTINCT proname FROM pg_proc WHERE oid < 16384 AND proname ~ %s",
                        (CATALOG_READERS,))
    assert {"table_to_xml", "database_to_xml", "pg_stat_get_activity", "pg_get_viewdef", "current_setting",
            "inet_server_addr", "to_regclass", "format_type"} <= {r["proname"] for r in readers}


@pytest.mark.postgres
def test_every_immutable_function_named_for_the_catalogs_or_the_server_is_judged(staged):
    """A second lens on the same rule, by name rather than volatility: an IMMUTABLE function of
    PostgreSQL whose name suggests the catalogs, the server or the session (a mislabelled
    volatility would hide it from the test above) is refused or judged."""
    from omop_agent.pii_reads import CATALOG_HANDLE_TYPES, CATALOG_READERS

    conn, _, _ = staged
    rows = fetch_all(conn, f"""SELECT DISTINCT proname FROM pg_proc
        WHERE oid < 16384 AND provolatile = 'i' AND prokind IN ('f', 'w', 'a') AND proname !~ %(readers)s
          AND proname ~ '^(pg_|has_|current|session|acl|ts_|txid|xid|age|to_reg|inet_|enum_|obj|col_)'
          AND proname !~ %(io)s AND NOT {_REFUSED_BY_TYPE}""",
                     {"readers": CATALOG_READERS, "io": _IO, "handles": CATALOG_HANDLE_TYPES})
    assert {r["proname"] for r in rows} - _IMMUTABLE_CATALOG_NAMED_JUDGED == set()


@pytest.mark.postgres
def test_the_check_reads_the_sql_as_the_builds_role(staged):
    """The build's steps run as target.etl_role, and so does the check: a name resolves, and is
    permitted, as it is for the build."""
    from omop_agent.pii_reads import SQLScopeError, mapping_scope

    conn, schemas, cfg = staged
    role = f"{schemas.cdm}_norole"
    conn.rollback()
    execute(conn, f"CREATE ROLE {role} NOLOGIN")  # no USAGE on the staging schema
    conn.commit()
    try:
        tm = load_ref().mapping_for("person")
        mapping_scope(conn, schemas, tm, cfg)
        as_role = cfg.model_copy(update={"target": cfg.target.model_copy(update={"etl_role": role})})
        with pytest.raises(SQLScopeError, match="cannot read its SQL.*permission denied"):
            mapping_scope(conn, schemas, tm, as_role)
        # the identifier check reads the values the same way
        from omop_agent.pii_reads import IdentifierCheckError, source_reads

        assert source_reads(conn, schemas, tm, ["i.sex"], cfg)
        with pytest.raises(IdentifierCheckError, match="permission denied"):
            source_reads(conn, schemas, tm, ["i.sex"], as_role)
    finally:
        conn.rollback()
        execute(conn, f"DROP ROLE {role}")
        conn.commit()


_SENTINEL = "HIV-positive-sentinel"


@pytest.fixture
def secret_elsewhere(staged):
    conn, schemas, _ = staged
    other = schemas.src[:-3] + "secret"
    execute(conn, f"CREATE SCHEMA {other}; CREATE TABLE {other}.notes AS SELECT '{_SENTINEL}'::text AS v")
    conn.commit()
    yield f"{other}.notes"
    execute(conn, f"DROP SCHEMA {other} CASCADE")
    conn.commit()


def _leaky(table: str) -> str:
    # an EXPLAIN evaluates the STABLE call to estimate the filter, and its error would quote the value
    return (f"i.individual_id = ((xpath('//v/text()', table_to_xml('{table}'::regclass, true, false, '')))[1]"
            "::text::int)::text")


@pytest.mark.postgres
def test_the_check_runs_before_anything_plans_the_sql(staged, secret_elsewhere, no_static_guard, monkeypatch):
    """Nothing plans SQL that reads outside the project, so no error or count quotes what it read:
    the validator (whose issues go to the designing model) refuses before its EXPLAIN, and never
    EXPLAINs what it refused."""
    import omop_agent.design.validate as v

    conn, schemas, _ = staged
    planned: list[str] = []
    explain = v._explain
    monkeypatch.setattr(v, "_explain", lambda c, sql: (planned.append(sql), explain(c, sql))[1])
    spec = _person(where=_leaky(secret_elsewhere))
    for issues in (validate_spec(spec, demo_profile(), conn, schemas, link_columns={}),
                   validate_table_mapping(spec.mapping_for("person"), spec, demo_profile(), conn, schemas, link_columns={})):
        assert has(issues, "person", None, "may use only the project's"), issues
        assert _SENTINEL not in repr(issues)
    assert planned and not [sql for sql in planned if "table_to_xml" in sql]


@pytest.mark.postgres
def test_a_refused_mapping_does_not_hide_another_mapping_into_the_same_table(staged, other_project, no_static_guard):
    """Only the refused mapping is left unplanned: another mapping into the same table is still
    planned (EXPLAIN), and what planning finds in it is still reported."""
    conn, schemas, _ = staged
    spec = _person(where=f"i.individual_id IN (SELECT individual_id FROM {other_project})")
    sibling = load_ref().mapping_for("person").model_copy(deep=True)
    sibling.where = "1 / 0 = 1"  # a constant: planning folds it and fails
    spec.table_mappings.append(sibling)
    messages = [i.message for i in errors(validate_spec(spec, demo_profile(), conn, schemas, link_columns={}))]
    assert any("may use only the project's" in m for m in messages), messages
    assert any("division by zero" in m for m in messages), messages


@pytest.mark.postgres
def test_a_comment_at_the_end_of_a_fragment_is_read_as_the_build_reads_it(staged):
    """A dedup order or key ending in a ``--`` comment compiles for the build, which ends each
    fragment with a new line; the check reads it the same way, so it does not refuse it."""
    from omop_agent.pii_reads import key_scope, mapping_scope

    conn, schemas, cfg = staged
    spec = _person(dedup_order="i.individual_id -- the lowest key first")
    mapping_scope(conn, schemas, spec.mapping_for("person"), cfg)
    key = spec.person_key.model_copy(update={"expression": spec.person_key.expression + " -- the person's key"})
    key_scope(conn, schemas, key, cfg)


@pytest.mark.postgres
def test_the_build_checks_before_it_empties_or_runs_anything(staged, monkeypatch):
    import omop_agent.etl.runner as runner
    import omop_agent.pii_reads as pii_reads

    conn, schemas, cfg = staged
    order: list[str] = []
    scope, truncate = pii_reads.mapping_scope, runner.truncate_cdm_tables
    monkeypatch.setattr(pii_reads, "mapping_scope", lambda *a, **k: (order.append("check"), scope(*a, **k))[1])
    monkeypatch.setattr(runner, "truncate_cdm_tables", lambda *a, **k: (order.append("empty"), truncate(*a, **k))[1])
    runner.run_etl(conn, schemas, load_ref(), cfg)
    assert "check" in order and order.index("check") < order.index("empty"), order


def test_database_errors_reach_the_designing_model_without_record_values():
    """The validator's issues are sent back to the model that wrote the mapping; a database error
    can quote a value it read, which is withheld there (the reviewer still sees the whole message)."""
    from omop_agent.design.designer import _revision_prompt

    tm = load_ref().mapping_for("person")
    issue = SpecIssue(severity="error", target_table="person",
                      message='EXPLAIN failed: invalid input syntax for type integer: "Amina Otieno"')
    prompt = _revision_prompt("BASE", tm, [issue], {"individuals"})
    assert "Amina" not in prompt and "value withheld" in prompt and "invalid input syntax for type integer" in prompt
    assert issue.message.endswith('"Amina Otieno"')
    issue = SpecIssue(severity="error", target_table="person", message='column "individuals" does not exist')
    assert '"individuals"' in _revision_prompt("BASE", tm, [issue], {"individuals"})
    # a word only the model wrote (its previous mapping) is not a known name
    tm = set_field(load_ref(), "person", "person_source_value", expression="i.Amina").mapping_for("person")
    issue = SpecIssue(severity="error", target_table="person", message='relation "Amina" does not exist')
    assert '"Amina"' not in _revision_prompt("BASE", tm, [issue], {"individuals"})


def test_the_prompts_ask_for_keys_the_validator_accepts():
    """The designing and repairing models are told the key grammar, and every key the designer's
    prompt shows as an example is one the validator accepts."""
    from omop_agent.design.designer import DESIGN_SYSTEM, STAGING_CONVENTIONS
    from omop_agent.design.validate import key_grammar_issue
    from omop_agent.quality.repair import REPAIR_SYSTEM

    design = DESIGN_SYSTEM + STAGING_CONVENTIONS
    for prompt in (design, REPAIR_SYSTEM):
        flat = " ".join(prompt.replace("\\\n", " ").split())
        assert "COALESCE and casts to text" in flat and "NULLIF" in flat, prompt[:200]
        assert "COALESCE falls back to another column, never to a literal" in flat, prompt[:200]
        assert "only columns of the source tables" in flat, prompt[:200]
    assert "person_id, visit_id, vocab_code" not in " ".join(design.split())  # no try_* advice for keys
    for example in ("'EMR:' || e.patient_no", "'IPD:' || a.admission_no", "v.individual_id || ':' || v.visit_no"):
        assert example in " ".join(design.split()), example
        assert key_grammar_issue(example, aliases=["e", "a", "v"]) is None, example


@pytest.mark.parametrize("table", ["{vocab}.concept", "{etl}.person_map"])
def test_a_key_reads_columns_of_the_source_tables_only(table):
    """A key names a source record: a column of a vocabulary or ETL table cannot be checked against
    the profile, and a name there could be a function over the whole row (``c.to_json``)."""
    spec = set_field(load_ref(), "death", "person_id", expression="c.to_json")
    spec = _replace(spec, "death", joins=[JoinSpec(table=table, alias="c", on="c.concept_id = 0")])
    assert has(validate_spec(spec, demo_profile(), link_columns={}), "death", "person_id", "source table"), table


def test_the_columns_of_a_key_outside_the_grammar_are_never_an_empty_list():
    from omop_agent.design.validate import key_column_refs

    assert key_column_refs("x.individual_id || 'a'") == [("x", "individual_id")]
    with pytest.raises(ValueError):
        key_column_refs("CASE WHEN x.a = '1' THEN x.b END")


def test_every_caller_of_the_link_rule_gives_the_reviewed_link_columns():
    """Read from disk: each call in the package of an entry point that judges links passes
    ``link_columns``. The keyword is required, so a call that leaves it out raises TypeError when
    it runs; this also covers calls no test runs, and the private entry points that take it by
    position."""
    import ast

    import omop_agent

    entry_points = {"validate_spec", "validate_table_mapping", "design_etl", "repair_spec", "RepairState",
                    "_pii_loaded_db", "_static_mapping", "_pii_selecting"}
    root = Path(omop_agent.__file__).parent
    calls: list[str] = []
    missing: list[str] = []
    for path in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
            if name not in entry_points:
                continue
            where = f"{path.relative_to(root)}:{node.lineno} {name}"
            calls.append(where)
            positional = name in ("_pii_loaded_db", "_static_mapping", "_pii_selecting") and len(node.args) >= {
                "_pii_loaded_db": 7, "_static_mapping": 5, "_pii_selecting": 4}[name]
            if not positional and not any(k.arg == "link_columns" for k in node.keywords):
                missing.append(where)
    assert len(calls) >= 12, calls
    assert missing == [], missing


@pytest.mark.postgres
@pytest.mark.parametrize("reviewed, labelled, refused", [
    (["individuals.individual_id"], ["deaths.individual_id"], True),
    (["individuals.individual_id", "deaths.individual_id"], ["deaths.individual_id"], False),
], ids=["reviewed-to-labelled", "both-reviewed"])
def test_the_database_check_links_only_on_the_reviewed_flags(staged, reviewed, labelled, refused):
    """The database check on its own (the text check runs first in validate_spec and would hide
    it): its reads are judged by the labelled profile, its links by ``link_columns`` only."""
    from omop_agent.design.validate import _pii_loaded_db
    from omop_agent.models import ColumnAnnotation, SourceAnnotations
    from omop_agent.privacy import apply_overrides

    conn, schemas, _ = staged
    privacy = PrivacyConfig(pii_columns=reviewed)
    labels = SourceAnnotations(tables=[], columns=[
        ColumnAnnotation(table=k.split(".")[0], column=k.split(".")[1], semantic_type="pii",
                         description="An identifier.", origin="llm") for k in labelled])
    tm = _replace(load_ref(), "death", joins=[
        JoinSpec(table="individuals", alias="q", on="q.individual_id = x.individual_id")]).mapping_for("death")
    issues, refused_tables = _pii_loaded_db([tm], apply_overrides(demo_profile(), privacy, labels), privacy, conn,
                                            schemas, None, link_columns(demo_profile(), privacy))
    assert any("selects its rows by direct identifier column(s)" in i.message for i in issues) is refused, issues
    assert (refused_tables == [tm]) is refused


def _labelled(profile: SourceProfile, privacy: PrivacyConfig, labelled: list[str]) -> SourceProfile:
    """``profile`` with the model's identifier labels on ``labelled`` applied, as the pipeline loads it."""
    from omop_agent.models import ColumnAnnotation, SourceAnnotations
    from omop_agent.privacy import apply_overrides

    return apply_overrides(profile, privacy, SourceAnnotations(tables=[], columns=[
        ColumnAnnotation(table=k.split(".")[0], column=k.split(".")[1], semantic_type="pii",
                         description="An identifier.", origin="llm") for k in labelled]))


@pytest.mark.parametrize("pii, not_pii, flagged, labelled, refused", [
    # a reviewed identifier compared with a column only the model labelled
    (["individuals.individual_id"], [], [], ["deaths.individual_id"], True),
    (["individuals.individual_id", "deaths.individual_id"], [], [], ["deaths.individual_id"], False),
    # a profiler flag the operator cleared with privacy.not_pii_columns links nothing
    (["individuals.individual_id"], ["deaths.individual_id"], ["deaths.individual_id"], [], True),
    (["individuals.individual_id"], [], ["deaths.individual_id"], [], False),
], ids=["reviewed-to-labelled", "both-reviewed-one-labelled", "profiler-flag-cleared", "profiler-flag"])
def test_the_text_check_links_only_on_the_reviewed_flags(pii, not_pii, flagged, labelled, refused):
    """The validator without a connection (the text check alone): reads are judged by the
    profile with the model's labels applied, links by ``privacy.link_columns`` of the profile as
    staged, with privacy.pii_columns and privacy.not_pii_columns applied."""
    privacy = PrivacyConfig(pii_columns=pii, not_pii_columns=not_pii)
    staged = demo_profile()
    for key in flagged:
        _with_column(staged, *key.split("."), is_pii=True, pii_reason="the column name suggests an id")
    spec = _replace(load_ref(), "death", joins=[
        JoinSpec(table="individuals", alias="q", on="q.individual_id = x.individual_id")])
    issues = validate_spec(spec, _labelled(staged, privacy, labelled), privacy=privacy,
                           link_columns=link_columns(staged, privacy))
    assert has(issues, "death", None, "selects its rows by direct identifier column(s)") is refused, issues


def _deaths_split() -> tuple[PrivacyConfig, SourceProfile, SourceProfile]:
    """individuals.individual_id reviewed (privacy.pii_columns), deaths.individual_id labelled by
    the model only: (privacy, profile as staged, profile with the labels applied)."""
    privacy = PrivacyConfig(pii_columns=["individuals.individual_id"])
    staged = demo_profile()
    return privacy, staged, _labelled(staged, privacy, ["deaths.individual_id"])


def _column_line(text: str, table: str, column: str) -> str:
    section = text.split(f"SOURCE TABLE {table} ", 1)[1].split("SOURCE TABLE ", 1)[0]
    return next(line for line in section.splitlines() if line.startswith(f"  - {column}:"))


def test_the_model_is_told_which_identifiers_a_join_may_not_link_on():
    """The profile the designer and the repair agent read marks an identifier column a join may
    not link on (column names and rule text only); a column the review flags is never marked, so
    the privacy review's profile text, which has no model labels, does not change."""
    from omop_agent.privacy import profile_prompt_text

    privacy, staged, labelled = _deaths_split()
    links = link_columns(staged, privacy)
    text = profile_prompt_text(labelled, privacy, link_columns=links)
    assert "a join may not link on it" in _column_line(text, "deaths", "individual_id")
    assert "a join may not link on it" not in _column_line(text, "individuals", "individual_id")
    assert text.replace("; a join may not link on it", "") == profile_prompt_text(labelled, privacy)
    reviewed = _labelled(staged, privacy, [])
    assert profile_prompt_text(reviewed, privacy, link_columns=links) == profile_prompt_text(reviewed, privacy)
    # and both prompts state the rule
    from omop_agent.quality.repair import repair_system

    from omop_agent.design.designer import design_system

    assert "a join may not link on it" in design_system("REF", "ICD10", None)
    assert "a join may not link on it" in repair_system()


def test_the_table_prompt_marks_the_columns_a_join_may_not_link_on():
    from omop_agent.design.designer import _table_prompt
    from omop_agent.models import PlannedTable

    privacy, staged, labelled = _deaths_split()
    cfg = ProjectConfig.model_validate({"name": "t", "source": {"type": "csv", "path": "."},
                                        "target": {"url": "postgresql://x/y"}, "privacy": privacy.model_dump()})
    plan = TablePlan(person_key=load_ref().person_key, visit_key=load_ref().visit_key, observation_period="from_events",
                     tables=[PlannedTable(target_table="death", source_tables=["deaths", "individuals"],
                                          rationale="r")])
    prompt = _table_prompt(plan.tables[0], plan, labelled, None, cfg, [], link_columns=link_columns(staged, privacy))
    assert "a join may not link on it" in _column_line(prompt, "deaths", "individual_id")


def test_the_plan_prompt_marks_the_columns_a_join_may_not_link_on():
    """The designer's first call, the plan, reads the same marked profile as each table prompt."""
    privacy, staged, labelled = _deaths_split()
    cfg = ProjectConfig.model_validate({"name": "t", "source": {"type": "csv", "path": "."},
                                        "target": {"url": "postgresql://x/y"}, "privacy": privacy.model_dump()})

    class _Plan(Exception):
        pass

    class _PlanLLM:
        def structured(self, *, stage, key, system, prompt, output):
            assert (stage, key) == ("design", "plan")
            raise _Plan(prompt)

    with pytest.raises(_Plan) as caught:
        design_etl(labelled, None, cfg, _PlanLLM(), None, Schemas("cdm", "cdm", "src", "etl", "results"),
                   link_columns=link_columns(staged, privacy))
    prompt = str(caught.value)
    assert "a join may not link on it" in _column_line(prompt, "deaths", "individual_id")
    assert "a join may not link on it" not in _column_line(prompt, "individuals", "individual_id")


@pytest.mark.parametrize("provider, review", [("none", False), ("openai_compatible", True)])
def test_a_refused_link_names_the_side_and_the_columns_that_may_link(provider, review):
    """The refusal says which side of the condition may not link and why, lists the columns of the
    mapping's tables a join may link on, and gives the remedy; it speaks of a privacy review only
    in a project that has one."""
    # two privacy.pii_columns entries name no profiled column, and the second condition tests a
    # column the profile does not hold (a name the model guessed): the message echoes neither
    _, staged, _ = _deaths_split()
    privacy = PrivacyConfig(pii_columns=["individuals.individual_id", "deaths.secret_nid_cfg",
                                         "individuals.secret_cfg2"])
    labelled = _labelled(staged, privacy, ["deaths.individual_id"])
    cfg = ProjectConfig.model_validate({"name": "t", "source": {"type": "csv", "path": "."},
                                        "target": {"url": "postgresql://x/y"}, "privacy": privacy.model_dump(),
                                        "llm": {"provider": provider, "base_url": "http://127.0.0.1:1/v1"}})
    spec = _replace(load_ref(), "death", joins=[JoinSpec(
        table="individuals", alias="q", on="q.individual_id = x.individual_id AND q.individual_id = x.guessed_col")])
    issues = validate_spec(spec, labelled, privacy=privacy, cfg=cfg, link_columns=link_columns(staged, privacy))
    message = next(i.message for i in issues if i.target_table == "death" and "selects its rows" in i.message)
    assert "deaths.individual_id is treated as a direct identifier when read" in message, message
    linkable = message.split("Columns of this mapping's tables a join may link on: ")[1].split(". ")[0].split(", ")
    assert "individuals.individual_id" in linkable and "deaths.individual_id" not in linkable, message
    assert "a person adds it to privacy.pii_columns" in message, message
    assert ("privacy review" in message) is review, message
    for name in ("secret_nid_cfg", "secret_cfg2", "guessed_col"):
        assert name not in message, (name, message)


def test_the_link_rule_is_a_required_keyword_everywhere():
    """No caller can leave the link columns out: the entry points that judge links have no default."""
    import inspect

    from omop_agent.quality.repair import RepairState, repair_spec

    for fn in (validate_spec, validate_table_mapping, design_etl, repair_spec, RepairState):
        p = inspect.signature(fn).parameters["link_columns"]
        assert p.kind is inspect.Parameter.KEYWORD_ONLY and p.default is inspect.Parameter.empty, fn
    # so the validator has no set of its own to fall back on: a call without them does not run
    spec = load_ref()
    with pytest.raises(TypeError, match="link_columns"):
        validate_spec(spec, None)
    with pytest.raises(TypeError, match="link_columns"):
        validate_table_mapping(spec.table_mappings[0], spec, None)


def test_every_link_predicate_is_the_link_test():
    """Read from disk: every selecting_view / selecting_expressions call in the package takes a
    direct ``link_test(link_columns)`` or ``link_test(<x>.link_columns)`` call as its predicate,
    except the one inside ``selecting_expressions``, which forwards its own; and no call passes
    ``link_columns=None``. Names only: what a local ``link_columns`` holds is left to the
    behaviour tests."""
    import ast

    import omop_agent

    def is_link_set(arg: ast.expr) -> bool:  # link_columns, or <x>.link_columns
        return (isinstance(arg, ast.Name) and arg.id == "link_columns") or (
            isinstance(arg, ast.Attribute) and arg.attr == "link_columns")

    root = Path(omop_agent.__file__).parent
    calls, exempt, bad = [], [], []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text())
        enclosing: dict[ast.AST, str] = {}
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for inner in ast.walk(fn):
                    enclosing[inner] = fn.name  # ast.walk is breadth-first: the innermost function wins
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
            where = f"{path.relative_to(root)}:{node.lineno} {name}"
            if any(k.arg == "link_columns" and isinstance(k.value, ast.Constant) and k.value.value is None
                   for k in node.keywords):
                bad.append(where + " link_columns=None")
            if name in ("selecting_view", "selecting_expressions"):
                pred = node.args[1] if len(node.args) > 1 else None
                if path.name == "validate.py" and enclosing.get(node) == "selecting_expressions":
                    exempt.append(where)  # hands its own predicate, unchanged, on to selecting_view
                    if not (isinstance(pred, ast.Name) and pred.id == "is_link_column"):
                        bad.append(where + " forwards something else")
                    continue
                calls.append(where)
                if not (isinstance(pred, ast.Call) and getattr(pred.func, "id", None) == "link_test"
                        and len(pred.args) == 1 and not pred.keywords and is_link_set(pred.args[0])):
                    bad.append(where)
    assert len(exempt) == 1, exempt
    assert len(calls) == 4, calls
    assert bad == [], bad


# --------------------------------------------------------------------------------------
# a database that cannot run the scope check is not a defect of the spec
# --------------------------------------------------------------------------------------


class _Unavailable:
    """A connection (``.conn``) on which the database cannot run the check: ``conn`` with a
    lock_timeout while another session holds a lock on a staging table the mapping reads, or a
    connection of its own whose server process was terminated (a lost connection)."""

    def __init__(self, conn, schemas, how: str):
        from conftest import DB_URL

        from omop_agent.db import connect

        self.how = how
        self.other = connect(DB_URL)  # type: ignore[arg-type]
        if how == "lock":
            self.conn = conn
            execute(conn, "SET lock_timeout = 200")
            conn.commit()
            execute(self.other, f"LOCK TABLE {schemas.src}.individuals IN ACCESS EXCLUSIVE MODE")
        else:
            self.conn = connect(DB_URL)  # type: ignore[arg-type]
            execute(self.other, "SELECT pg_terminate_backend(%s)", [self.conn.info.backend_pid])
            self.other.commit()
        self.error = psycopg.errors.LockNotAvailable if how == "lock" else psycopg.OperationalError

    def close(self) -> None:
        self.other.rollback()
        self.other.close()
        if self.how == "lock":
            self.conn.rollback()
            execute(self.conn, "RESET lock_timeout")
            self.conn.commit()
        else:
            self.conn.close()


@pytest.mark.postgres
@pytest.mark.parametrize("how", ["lock", "terminated"])
def test_a_database_that_cannot_run_the_scope_check_raises_its_error_not_a_spec_error(staged, how):
    """A lock wait that timed out or a lost connection says nothing about the mapping's SQL: the
    check raises the database's error (which the stage reports as failed, and the design gate as
    "the database could not be used"), never SQLScopeError, which is a spec issue for the repair
    agent; and so does the identifier check, for the same reason."""
    from omop_agent.pii_reads import key_scope, mapping_scope, source_reads

    conn, schemas, cfg = staged
    spec = load_ref()
    tm = spec.mapping_for("person")
    down = _Unavailable(conn, schemas, how)
    try:
        with pytest.raises(down.error):
            mapping_scope(down.conn, schemas, tm, cfg)
        with pytest.raises(down.error):
            key_scope(down.conn, schemas, spec.person_key, cfg)
        with pytest.raises(down.error):
            source_reads(down.conn, schemas, tm, ["i.sex"], cfg)
    finally:
        down.close()


@pytest.mark.postgres
def test_sql_that_does_not_compile_is_still_a_spec_error(staged):
    """The other side of the line: SQL the database cannot read (an unknown column, a syntax error,
    a value no type accepts) stays a spec issue, which the repair agent may fix."""
    from omop_agent.pii_reads import IdentifierCheckError, SQLScopeError, mapping_scope, source_reads

    conn, schemas, cfg = staged
    for expression in ("i.no_such_column", "i.sex +* 1", "'2020-13-45'::date::text", "chr(0) || 'x' || E'\\x00'"):
        tm = set_field(load_ref(), "person", "person_source_value", kind="expression",
                       expression=expression).mapping_for("person")
        with pytest.raises(SQLScopeError) as e:
            mapping_scope(conn, schemas, tm, cfg)
        assert not e.value.refused, expression
        with pytest.raises(IdentifierCheckError):
            source_reads(conn, schemas, tm, [expression], cfg)


@pytest.mark.postgres
def test_the_validator_does_not_make_an_unavailable_database_a_spec_issue(staged):
    from omop_agent.design.validate import _scope_db

    conn, schemas, cfg = staged
    spec = load_ref()
    down = _Unavailable(conn, schemas, "terminated")
    try:
        with pytest.raises(psycopg.OperationalError):
            _scope_db(spec.table_mappings, [spec.person_key], down.conn, schemas, cfg)
    finally:
        down.close()


@pytest.mark.postgres
def test_the_build_stops_before_emptying_anything_when_the_scope_check_cannot_run(staged):
    """The build checks every mapping's scope right before it runs: a lock wait there stops the
    build with the database's error, before any CDM table is emptied, instead of refusing the steps
    as spec errors and building without them."""
    from omop_agent.etl.runner import run_etl

    conn, schemas, cfg = staged
    execute(conn, f"INSERT INTO {schemas.cdm}.person (person_id, gender_concept_id, year_of_birth, "
                  "race_concept_id, ethnicity_concept_id) VALUES (999999, 0, 1970, 0, 0)")
    conn.commit()
    down = _Unavailable(conn, schemas, "lock")
    try:
        with pytest.raises(psycopg.errors.LockNotAvailable):
            run_etl(down.conn, schemas, load_ref(), cfg)
    finally:
        down.close()
    assert row_count(conn, schemas.cdm, "person") == 1  # nothing was emptied


@pytest.mark.postgres
def test_the_repair_agent_is_never_told_an_unavailable_database_is_its_sql(staged):
    """In the repair agent's tools the scope and identifier checks raise ToolStopped, which the
    tool loop re-raises (the run stops) instead of sending it to the model as a result."""
    from omop_agent.llm.base import ToolStopped
    from omop_agent.quality.repair import RepairState, identifier_issue, scope_issue

    conn, schemas, cfg = staged
    spec = load_ref()
    down = _Unavailable(conn, schemas, "terminated")
    state = RepairState(spec=spec, conn=down.conn, schemas=schemas, cfg=cfg, link_columns={})
    try:
        for check in (scope_issue, identifier_issue):
            with pytest.raises(ToolStopped) as e:
                check(state, spec.mapping_for("person"))
            assert "could not run the check" in str(e.value) and "terminat" not in str(e.value).lower()
    finally:
        down.close()


@pytest.mark.postgres
def test_the_mapper_does_not_skip_a_field_because_the_database_was_unavailable(staged):
    """The mapper reads a field's codes only if the database says its SQL reads no identifier; a
    check that could not run stops the stage instead of quietly leaving the field unmapped."""
    from omop_agent.vocab.mapper import _db_reads_pii

    conn, schemas, cfg = staged
    tm = load_ref().mapping_for("person")
    down = _Unavailable(conn, schemas, "terminated")
    try:
        with pytest.raises(psycopg.OperationalError):
            _db_reads_pii(down.conn, schemas, tm, "i.sex", None, cfg.privacy, cfg)
    finally:
        down.close()


def test_a_client_side_error_without_an_sqlstate_is_not_blamed_on_the_sql(monkeypatch):
    """Only the database's own refusal of the SQL (an SQLSTATE in the SQL classes) is a spec issue:
    an error psycopg raises with no SQLSTATE says nothing the SQL can be fixed for, and is raised."""
    import psycopg

    from omop_agent import pii_reads

    def fails(conn, name, select):
        raise psycopg.DataError("an error of the client library")

    monkeypatch.setattr(pii_reads, "_create_view", fails)
    with pytest.raises(psycopg.DataError):
        pii_reads._view_of(None, "v", "SELECT 1")
