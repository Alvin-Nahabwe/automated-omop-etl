"""A spec as viewers and the repair agent see it: no constant that few people have, and no free text."""

from __future__ import annotations

import json

import pytest

from omop_agent.literals import Masks, mask_spec
from omop_agent.models import ETLSpec, JoinSpec
from omop_agent.quality.repair import RepairState, build_repair_prompt, build_repair_tools, cdm_column_denial
from test_quality import repair_env  # noqa: F401 (fixtures)

COMMON = {"visits": frozenset({"opd", "ipd", "malaria, severe"}), "people": frozenset({"1", "2"})}


@pytest.mark.parametrize("sql", [
    "CASE v.kind WHEN 'OPD' THEN 9202 WHEN 'IPD' THEN 9201 ELSE 0 END",
    "to_date(v.day, 'DD/MM/YYYY HH24:MI')", "COALESCE(v.a, '') || ' - ' || v.b",
    "v.r ~ '^-?[0-9]+(\\.[0-9]+)?$'", "NULLIF(v.day, '2099-01-01')", "upper(v.kind) = 'OPD'",
    "v.dx LIKE '%malaria%'", "v.day::date + interval '1 day'", "v.\"First Name\"", "E'\\t'",
    "substr(v.icd, 1, 3) || '.' || substr(v.icd, 4)", "round(v.w::numeric(10, 2) / 2.2046, 1)", "v.day::date + 28",
    "try_date(v.day, 'MI')", "date_trunc('month', v.day::date)", "make_interval(days => v.n::int * 7)",
    "(string_to_array(v.a, ' '))[2]", "length(v.icd) = 4", "COALESCE(c.concept_id, 0)", "v.c1 || v.t2.a3",
    "c.concept_id IN (201826, 4193704) AND c.other_concept_id = 32817", "GREATEST(COALESCE(p.days::int, 1), 1) - 1",
])
def test_what_says_nothing_about_a_person_stays(sql):
    assert Masks(COMMON).sql(sql, ["visits"], concept=True) == sql


def test_a_number_that_stands_for_a_value_is_masked_unless_common():
    masks = Masks({"visits": frozenset({"9", "300"})})
    assert masks.sql("v.a = 9 AND v.w > 300 AND v.a <> 99", ["visits"]) == "v.a = 9 AND v.w > 300 AND v.a <> '<withheld 1>'"


@pytest.mark.parametrize("sql, shown", [
    ("CASE WHEN v.dx = 'HIV' THEN 1 END", "CASE WHEN v.dx = '<withheld 1>' THEN 1 END"),
    ("v.kind = '1'", "v.kind = '<withheld 1>'"),  # common in another table
    ("v.dx ~ '[Hh][Ii][Vv]'", "v.dx ~ '<withheld 1>'"), ("v.dx ~ '^HIV$'", "v.dx ~ '<withheld 1>'"),
    ("v.dx LIKE '%HIV%'", "v.dx LIKE '<withheld 1>'"), ("v.dob = '1957-03-14'", "v.dob = '<withheld 1>'"),
    ("v.card <> 30112233", "v.card <> '<withheld 1>'"), ("v.a = E'H\\'IV'", "v.a = '<withheld 1>'"),
    ("v.a = 'O''Neil' OR v.b = 'O''Neil'", "v.a = '<withheld 1>' OR v.b = '<withheld 1>'"),
    ("v.a -- Mrs Achieng\n = 'OPD'", "v.a  \n = 'OPD'"), ("v.a /* HIV */", "v.a  "),
    ("v.a = $$HIV$$", "v.a = '<withheld 1>'"), ("v.w <> 187.4", "v.w <> '<withheld 1>'"),
    ("v.no <> 48213", "v.no <> '<withheld 1>'"), ("v.a IN (0, -17, 1e5)", "v.a IN (0, -'<withheld 1>', '<withheld 2>')"),
    ("v.a NOT IN (.5, 0x1F)", "v.a NOT IN ('<withheld 1>', '<withheld 2>')"),
    ("v.day <> make_date(1951, 3, 17)", "v.day <> make_date('<withheld 1>', '<withheld 2>', '<withheld 3>')"),
    ("v.a <> 'MI' OR v.a = 'T'", "v.a <> '<withheld 1>' OR v.a = '<withheld 2>'"),
    ("v.a <> 'YYYY-MM-DD' OR to_date('MI', 'DD') = v.b", "v.a <> '<withheld 1>' OR to_date('<withheld 2>', 'DD') = v.b"),
    ('v."a(b" = 48213', 'v."a(b" = \'<withheld 1>\''), ("v.age <> '12 months'", "v.age <> '<withheld 1>'"), ("v.code - 48213 = 0", "v.code - '<withheld 1>' = 0"),
    ("CASE WHEN v.no = 48213 THEN 5 END", "CASE WHEN v.no = '<withheld 1>' THEN '<withheld 2>' END"),
    ("ARRAY[52] || v.a", "ARRAY['<withheld 1>'] || v.a"), ("substr(v.a, 1, 48213)", "substr(v.a, 1, '<withheld 1>')"),
    ("v.a = 'HIV", "v.a = '<withheld 1>'"[:6] + "'<withheld 1>'"),
])
def test_rare_constants_and_comments_are_masked(sql, shown):
    masks = Masks(COMMON)
    out = masks.sql(sql, ["visits"])
    assert "HIV" not in out and "Achieng" not in out and "3011" not in out
    if not sql.endswith("'HIV"):
        assert out == shown
        if "--" not in sql and "/*" not in sql:
            assert masks.restore(out) == sql


def test_stand_ins_are_restored_whole_or_refused():
    masks = Masks(COMMON)
    masks.sql("v.a = 'HIV'", ["visits"])
    for text in ("v.a = '<withheld 2>'", "v.a = '<withheld 1> x'", "v.a = <withheld 1>"):
        with pytest.raises(ValueError):
            masks.restore(text)
    assert masks.hide("error near 'HIV' in 'HIVES'") == "error near '<withheld 1>' in 'HIVES'"


def test_a_withheld_number_is_hidden_where_sql_and_messages_repeat_it():
    masks = Masks(COMMON)
    masks.sql("v.a = 48213 AND v.w = 187.4 AND v.c = 3 AND v.b = 12", ["visits"])
    w = "'<withheld {}>'".format
    assert masks.hide("SELECT substr(v.a, 1, 3) FROM x v WHERE v.a = 48213 AND v.w = 187.4 AND v.c = 3 AND v.z = 1187.45") == (
        f"SELECT substr(v.a, 1, 3) FROM x v WHERE v.a = {w(1)} AND v.w = {w(2)} AND v.c = {w(3)} AND v.z = 1187.45")
    assert masks.hide("round 3 of 12: 48213 is no date (187.4)") == f"round 3 of 12: {w(1)} is no date ({w(2)})"


def test_a_stand_in_stays_in_the_comparison_it_was_shown_in():
    """Anywhere else, what the constant is could be read from the rows it is loaded into, or compared with."""
    spec = ETLSpec.model_validate({
        "person_key": {"table": "people", "expression": "no"}, "table_mappings": [{
            "target_table": "condition_occurrence", "source": {"table": "visits", "alias": "v"},
            "joins": [{"table": "people", "alias": "p", "on": "p.no = v.no"}],
            "where": "v.dx <> 'HIV' AND v.u NOT IN ('OPD', 'AIDS') AND v.n > 48213",
            "fields": [{"target_field": "condition_source_value", "kind": "expression", "expression": "CASE v.k WHEN 'TB' THEN 'IPD' END"},
                       {"target_field": "stop_reason", "kind": "expression", "expression": "COALESCE(v.stop, 'Zed')"}]}]})
    masks = Masks(COMMON)
    shown = mask_spec(spec, masks)
    tm = shown.table_mappings[0]
    assert tm.where == "v.dx <> '<withheld 1>' AND v.u NOT IN ('OPD', '<withheld 2>') AND v.n > '<withheld 3>'"
    kept = [
        ("v.dx<>'<withheld 1>'", "v.dx<>'HIV'"), ("CASE WHEN (v.dx <> '<withheld 1>') THEN 'IPD' ELSE v.a END", None),
        ("v.u NOT IN ('IPD', '<withheld 2>', 'OPD')", None), ("CASE v.k WHEN 'OPD' THEN 'IPD' WHEN '<withheld 4>' THEN 'OPD' END", None),
        ("v.N > '<withheld 3>' AND v.b = 'OPD'", None)]
    for text, sql in kept:
        out = masks.restore_in(tm.model_copy(update={"where": text}), [shown])
        assert "withheld" not in out.where and (sql is None or out.where == sql), text
    assert masks.restore_in(tm, [shown]).fields[1].expression == "COALESCE(v.stop, 'Zed')"
    refused = [
        "'<withheld 1>'", "concat('<withheld 1>', '-', '<withheld 2>')", "'<withheld 1>' LIKE 'H%'", "v.a = '<withheld 1>'",
        "v.dx > '<withheld 1>'", "v.dx <> '<withheld 1>' || 'x'", "v.dx <> '<withheld 1>' LIKE 'H%'", "p.dx <> '<withheld 1>'",
        "CASE '<withheld 1>' WHEN 'HIV' THEN 1 END", "CASE v.dx WHEN '<withheld 1>' THEN 1 END", "v.dx <> '<withheld 2>'",
        "CASE WHEN true THEN '<withheld 4>' END", "COALESCE(v.stop, '<withheld 5>') || 'x'",
        "('x' || v.dx) <> '<withheld 1>'", "v.u NOT IN (v.a, '<withheld 2>' || 'x')", "v.dx <> '<withheld 1>'::int",
        "v.b || v.dx <> '<withheld 1>'", "NOT v.dx <> '<withheld 9>'"]
    for text in refused:
        with pytest.raises(ValueError, match="stand"):
            masks.restore_in(tm.model_copy(update={"where": text}), [shown])
    # the same words over another table are another comparison
    other = tm.model_copy(update={"source": tm.source.model_copy(update={"table": "people"}), "where": "v.dx <> '<withheld 1>'"})
    with pytest.raises(ValueError, match="comparison"):
        masks.restore_in(other, [shown])
    with pytest.raises(ValueError):  # an expression that loads it can only stay in its field
        masks.restore_in(tm.model_copy(update={"where": None, "fields": [
            tm.fields[1].model_copy(update={"target_field": "condition_source_value"})]}), [shown])
    assert [f.target_field for f in tm.fields if masks.loads_a_stand_in(f.expression)] == ["stop_reason"]


def test_a_spec_is_masked_in_every_part():
    """Every text of the spec that can hold a source value holds a rare one here."""
    rare = "ZQX7"
    spec = ETLSpec.model_validate({
        "person_key": {"table": "people", "expression": f"NULLIF(no, '{rare}')"},
        "visit_key": {"table": "visits", "expression": f"NULLIF(no, '{rare}')"},
        "assumptions": [f"{rare} is rare"], "open_questions": [f"who is {rare}?"],
        "custom_sql": [{"name": "c", "target_table": "death", "sql": f"SELECT '{rare}' FROM {{src}}.visits", "rationale": rare}],
        "table_mappings": [{
            "target_table": "condition_occurrence", "source": {"table": "visits", "alias": "v"}, "rationale": rare,
            "joins": [{"table": "people", "alias": "p", "on": f"p.no = v.no AND p.x <> '{rare}'"}],
            "where": f"v.dx <> '{rare}' AND p.sex = '1'", "dedup_order": f"(v.dx = '{rare}') DESC",
            "fields": [{"target_field": "condition_concept_id", "kind": "constant", "expression": "2000000123", "rationale": rare},
                       {"target_field": "condition_source_value", "kind": "constant", "expression": f"'{rare}'"}]}]})
    assert rare in spec.model_dump_json()
    shown = mask_spec(spec, Masks(COMMON))
    text = shown.model_dump_json()
    assert rare not in text and "2000000123" in text and "p.sex = '1'" in text


@pytest.mark.postgres
@pytest.mark.parametrize("trimmed", [False, True])
def test_a_repair_keeps_the_reasons_and_comments_it_was_not_shown(repair_env, trimmed):  # noqa: F811
    base, _ = repair_env
    spec = base.spec.model_copy(deep=True)
    tm = spec.mapping_for("visit_occurrence")
    tm.rationale, tm.where = "one row per visit", "v.visit_type IS NOT NULL -- told by the ward"
    tm.joins = [JoinSpec(table="{src}.individuals", alias="i", on="i.individual_id = v.individual_id -- as the clinic says")]
    kept = next(f for f in tm.fields if f.target_field == "visit_source_value")
    kept.kind, kept.expression = "expression", "v.visit_type -- its own words"
    for f in tm.fields:
        f.rationale = f"why {f.target_field}"
    state = RepairState(spec=spec, conn=base.conn, schemas=base.schemas, cfg=base.cfg, profile=base.profile,
                        link_columns=base.link_columns, links=base.links)
    replace = {t.name: t.invoke for t in build_repair_tools(state)}["replace_table_mapping"]
    body = state.shown.mapping_for("visit_occurrence").model_dump(mode="json")
    if trimmed:  # a model leaves out the spaces where a comment was
        body["where"] = body["where"].strip()
        body["joins"][0]["on"] = body["joins"][0]["on"].strip()
        source_value = next(f for f in body["fields"] if f["target_field"] == "visit_source_value")
        source_value["expression"] = source_value["expression"].strip()
    end = next(f for f in body["fields"] if f["target_field"] == "visit_end_date")
    end.update(kind="expression", expression="v.visit_date::date + 1")
    type_ = next(f for f in body["fields"] if f["target_field"] == "visit_type_concept_id")
    type_.update(expression="32818", rationale="a new reason")
    assert replace({"target_table": "visit_occurrence", "mapping_yaml": json.dumps(body), "rationale": "x"}).startswith("OK:")
    now = state.spec.mapping_for("visit_occurrence")
    assert (now.rationale, now.where, now.joins) == (tm.rationale, tm.where, tm.joins)
    said = {f.target_field: f.rationale for f in now.fields}
    assert next(f for f in now.fields if f.target_field == "visit_source_value").expression == "v.visit_type -- its own words"
    assert said.pop("visit_type_concept_id") == "a new reason" and said == {n: f"why {n}" for n in said}
    assert next(f for f in now.fields if f.target_field == "visit_end_date").expression == "v.visit_date::date + 1"


@pytest.mark.postgres
def test_the_repair_agent_is_not_given_a_rare_constant(repair_env):  # noqa: F811
    """A constant a reviewer wrote, and free text about it, is in no prompt and no tool result. An edit can
    keep it, and what a guess is told does not depend on whether it is right."""
    from omop_agent.profiling.profiler import profile_staging

    base, _ = repair_env
    base.profile = profile_staging(base.conn, base.schemas, base.cfg, links=base.links)
    rare = "B20.7"
    spec = base.spec.model_copy(deep=True)
    tm = spec.mapping_for("visit_occurrence")
    tm.where, tm.rationale = f"v.visit_type <> '{rare}'", f"{rare} was one patient"
    fm = next(f for f in tm.fields if f.target_field == "visit_source_value")
    fm.kind, fm.expression, fm.rationale = "expression", f"CASE WHEN v.visit_type = '{rare}' THEN 'IPD' ELSE v.visit_type END", rare

    def fresh():
        state = RepairState(spec=spec, conn=base.conn, schemas=base.schemas, cfg=base.cfg, profile=base.profile,
                            link_columns=base.link_columns, links=base.links)
        return state, {t.name: t.invoke for t in build_repair_tools(state)}

    from omop_agent.etl.compiler import compile_spec
    from omop_agent.models import TableLoadResult

    step = next(s for s in compile_spec(spec, base.schemas, etl=base.cfg.etl) if s.target_table == "visit_occurrence")
    failed = TableLoadResult(target_table="visit_occurrence", step=step.name, sql=step.sql, error=f"invalid: '{rare}'")
    prompt = build_repair_prompt(spec, 1, [failed], [], base.cfg, profile=base.profile, schemas=base.schemas)
    assert rare not in prompt and "'<withheld " in prompt and "INSERT INTO" in prompt

    state, tools = fresh()
    text = tools["get_table_mapping"]({"target_table": "visit_occurrence"})
    assert rare not in text and "one patient" not in text and "'IPD'" in text and "INSERT INTO" in text
    shown = next(f.expression for f in state.shown.mapping_for("visit_occurrence").fields if f.target_field == "visit_source_value")
    edit = {"target_table": "visit_occurrence", "target_field": "visit_source_value", "kind": "expression", "rationale": "x"}
    assert tools["update_field_mapping"]({**edit, "expression": shown}).startswith("UNCHANGED")
    out = tools["update_field_mapping"]({**edit, "expression": shown.replace("ELSE v.visit_type", "ELSE upper(v.visit_type)")})
    assert out.startswith("OK:") and rare not in out
    [now] = [f.expression for f in state.spec.mapping_for("visit_occurrence").fields if f.target_field == "visit_source_value"]
    assert now == fm.expression.replace("ELSE v.visit_type", "ELSE upper(v.visit_type)")
    assert rare in state.actions[-1].change  # what a person reads says what is in the spec
    assert "stands for no constant" in tools["update_field_mapping"]({**edit, "expression": "'<withheld 99>'"})

    # loaded into a column, the constant could be read back by counting it
    [field] = [f for f in state.shown.mapping_for("visit_occurrence").fields if f.target_field == "visit_source_value"]
    for expression in ("'<withheld 1>'", "concat('<withheld 1>', '-')", "CASE WHEN '<withheld 1>' > 'C' THEN 'IPD' ELSE 'OPD' END",
                       "CASE WHEN v.visit_type > '<withheld 1>' THEN 'IPD' ELSE 'OPD' END"):
        for kind in ("expression", "constant"):
            assert tools["update_field_mapping"]({**edit, "kind": kind, "expression": expression}).startswith("REJECTED"), expression
        body = state.shown.mapping_for("visit_occurrence").model_dump(mode="json")
        next(f for f in body["fields"] if f["target_field"] == field.target_field)["expression"] = expression
        assert tools["replace_table_mapping"]({"target_table": "visit_occurrence", "mapping_yaml": json.dumps(body),
                                               "rationale": "x"}).startswith("REJECTED"), expression
    # the person who wrote the spec may load it: then the column is not counted by its values
    loaded = spec.model_copy(deep=True)
    fm = next(f for f in loaded.mapping_for("visit_occurrence").fields if f.target_field == "visit_source_value")
    fm.expression = f"COALESCE(v.visit_type, '{rare}')"
    state = RepairState(spec=loaded, conn=base.conn, schemas=base.schemas, cfg=base.cfg, profile=base.profile,
                        link_columns=base.link_columns, links=base.links)
    assert "withheld constant" in cdm_column_denial(state, "visit_occurrence", "visit_source_value")
    assert cdm_column_denial(fresh()[0], "visit_occurrence", "visit_source_value") is None
    fm = next(f for f in spec.mapping_for("visit_occurrence").fields if f.target_field == "visit_source_value")

    import yaml

    for make in ("field", "mapping"):
        said = []
        for guess in (rare, "B20.8"):
            state, tools = fresh()
            if make == "field":
                call = tools["update_field_mapping"]
                args = {**edit, "expression": fm.expression.replace(rare, guess)}
            else:
                call = tools["replace_table_mapping"]
                body = state.shown.mapping_for("visit_occurrence").model_dump(mode="json") | {"where": f"v.visit_type <> '{guess}'"}
                args = {"target_table": "visit_occurrence", "mapping_yaml": yaml.safe_dump(body), "rationale": "x"}
            said.append((call(args) + tools["get_table_mapping"]({"target_table": "visit_occurrence"})).replace(guess, "GUESS"))
        assert said[0] == said[1], make
