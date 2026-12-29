"""Source codes reach the mapping prompts, and other projects, only when enough different people have them."""

from __future__ import annotations

import pytest

from conftest import FIXTURE_VOCAB, make_config
from omop_agent.config import PrivacyConfig
from omop_agent.models import ETLSpec, MappingDecision, SourceTerm
from omop_agent.people import PeopleLinks, PersonLink
from omop_agent.privacy import common
from omop_agent.profiling.loader import stage_source
from omop_agent.vocab.evaluate import evaluate_vocabulary
from omop_agent.vocab.mapper import collect_terms, map_terms
from omop_agent.vocab.memory import MappingMemory, privacy_fingerprint
from people_cases import CANARIES, FEW, SHARED_NAME, THE_PERSON, write_source
from test_profile_people import RIGHT, links
from test_vocab import CapturingLLM

VISITS = {"table": "visits", "alias": "v"}
PROBLEM = "d.problem"


def mapping(target: str, source: dict, *fields: tuple[str, str, str, str], joins=(), where=None) -> dict:
    return {"target_table": target, "source": source, "joins": list(joins), "where": where,
            "fields": [{"target_field": f, "kind": k, "expression": e,
                        **({"vocabulary": v, "target_domain": "Condition"} if v else {})} for f, k, e, v in fields]}


def spec(*tables: dict) -> ETLSpec:
    return ETLSpec.model_validate({"person_key": {"table": "people", "expression": "study"}, "table_mappings": list(tables)})


def problems(expression: str = PROBLEM, source=None, joins=None) -> ETLSpec:
    """The diagnoses, read with a join to the visits as a generated spec does."""
    return spec(mapping(
        "condition_occurrence", source or {"table": "diagnoses", "alias": "d"},
        ("condition_concept_id", "concept_map", expression, "SRC_DX"),
        joins=[{"table": "visits", "alias": "v", "on": "v.visit_id = d.visit_id"}] if joins is None else joins))


@pytest.fixture
def source(pg, tmp_path):
    conn, schemas = pg
    cfg = make_config(tmp_path, write_source(tmp_path / "data"), schemas)
    stage_source(cfg, conn, schemas)
    return conn, schemas, cfg


@pytest.fixture
def vocab(pg):
    from omop_agent.cdm.ddl import create_etl_tables
    from omop_agent.vocab.loader import load_athena

    conn, schemas = pg
    load_athena(conn, schemas, FIXTURE_VOCAB)
    create_etl_tables(conn, schemas)
    conn.commit()


def by_code(source, etl_spec, tables=RIGHT, **kw) -> dict[str, SourceTerm]:
    conn, schemas, cfg = source
    return {t.source_code: t for t in collect_terms(
        conn, schemas, etl_spec, None, cfg.privacy, cfg=cfg, links=links(tables), **kw)}


@pytest.mark.postgres
@pytest.mark.parametrize("etl_spec", [
    problems(), problems(joins=[]), problems("upper(d.problem)"), problems("problem"),
    problems(source=VISITS, joins=[{"table": "diagnoses", "alias": "d", "on": "v.visit_id = d.visit_id"}]),
], ids=["joined", "alone", "function", "unqualified", "from visits"])
def test_codes_are_counted_by_the_people_who_have_them(source, etl_spec):
    terms = {c.lower(): t for c, t in by_code(source, etl_spec).items()}
    mine, few = terms[THE_PERSON["problem"].lower()], terms[FEW.lower()]
    assert (mine.frequency, mine.people) == (12, 1)
    assert (few.frequency, few.people) == (15, 3)
    assert terms["malaria"].people > 50
    assert not common(mine, 5) and not common(few, 5) and common(terms["malaria"], 5)


@pytest.mark.postgres
def test_a_value_of_a_joined_table_counts_the_fewest_people_of_the_tables_it_is_read_with(source):
    # each diagnosis row is joined to a list of clinics: the clinic's name says nothing of people, so the
    # people are those of the diagnoses; a list nobody decided about is withheld
    join = [{"table": "clinics", "alias": "c", "on": "c.code = 'A1'"}]
    etl_spec = problems("c.place", joins=join)
    assert by_code(source, etl_spec)["Kisumu"].people > 50
    undecided = {**RIGHT, "clinics": {"link": "undecided"}}
    assert by_code(source, etl_spec, undecided)["Kisumu"].people is None


@pytest.mark.postgres
def test_a_value_made_of_two_tables_has_the_people_of_the_one_with_fewest(source):
    # one woman's row beside every diagnosis: many people have malaria, one has the letter joined to it
    join = [{"table": "people", "alias": "p", "on": "p.study = 'ST0002'"}]
    terms = by_code(source, problems("d.problem || p.sex", joins=join))
    assert terms["MalariaF"].people == 1 < terms["MalariaF"].frequency


@pytest.mark.postgres
@pytest.mark.parametrize("tables,expression", [
    ({**RIGHT, "diagnoses": {"link": "undecided"}}, PROBLEM),
    ({t: v for t, v in RIGHT.items() if t != "diagnoses"}, PROBLEM),
    (RIGHT, "(SELECT max(x.problem) FROM {src}.diagnoses x WHERE x.visit_id = d.visit_id)"),
], ids=["undecided", "not named", "a query inside"])
def test_codes_whose_people_cannot_be_counted_are_withheld(source, tables, expression):
    terms = by_code(source, problems(expression), tables)
    assert terms and all(t.people is None for t in terms.values())


@pytest.mark.postgres
def test_without_links_nothing_is_common(source):
    conn, schemas, cfg = source
    assert all(t.people is None for t in collect_terms(conn, schemas, problems(), None, cfg.privacy, cfg=cfg))


@pytest.mark.postgres
def test_a_table_that_is_not_about_people_counts_its_rows(source):
    terms = by_code(source, spec(mapping("care_site", {"table": "clinics", "alias": "c"},
                                         ("place_of_service_concept_id", "concept_map", "c.place", "SRC_PLACE"))))
    assert terms["Kisumu"].people == terms["Kisumu"].frequency == 1


@pytest.mark.postgres
def test_only_common_codes_reach_a_mapping_prompt(source, vocab):
    conn, schemas, cfg = source
    etl_spec = spec(
        problems().table_mappings[0].model_dump(),
        mapping("observation", VISITS, ("observation_concept_id", "concept_map", "v.jina", "SRC_WHO"),
                ("value_as_concept_id", "concept_map", "v.weight", "SRC_WT")))
    terms = collect_terms(conn, schemas, etl_spec, None, cfg.privacy, cfg=cfg, links=links(RIGHT))
    llm = CapturingLLM()
    decisions = {d.source_code: d for d in map_terms(conn, schemas, terms, llm, cfg)}
    prompts = "\n".join(p for _, p in llm.calls)
    assert "Malaria" in prompts
    assert not [c for c in [*CANARIES, FEW, SHARED_NAME] if c in prompts]
    assert decisions[THE_PERSON["problem"]].method == "suppressed"
    assert "fewer than 5 people" in decisions[FEW].rationale
    assert decisions[SHARED_NAME].method == "suppressed" and "name" in decisions[SHARED_NAME].rationale
    assert decisions["Malaria"].people > 50


@pytest.mark.postgres
def test_an_owner_can_release_a_column_from_the_name_rule(source):
    source[2].privacy = PrivacyConfig(not_pii_columns=["visits.jina"])
    etl_spec = spec(mapping("observation", VISITS, ("observation_concept_id", "concept_map", "v.jina", "SRC_WHO")))
    assert common(by_code(source, etl_spec)[SHARED_NAME], 5)


@pytest.mark.postgres
def test_units_beside_a_code_are_counted_in_people(source):
    etl_spec = spec(mapping(
        "measurement", {"table": "diagnoses", "alias": "d"},
        ("measurement_concept_id", "concept_map", "'all'", "SRC_LAB"),
        ("unit_source_value", "column", "d.problem", ""),
    ))
    units = by_code(source, etl_spec)["all"].units
    assert units and THE_PERSON["problem"] not in {u.value for u in units} and all(u.people >= 5 for u in units)


@pytest.mark.postgres
def test_a_name_that_many_people_have_is_no_unit_and_no_unmatched_code(source, vocab):
    conn, schemas, cfg = source
    etl_spec = spec(mapping("measurement", VISITS, ("measurement_concept_id", "concept_map", "'all'", "SRC_LAB"),
                            ("unit_source_value", "column", "v.jina", "")))
    assert by_code(source, etl_spec)["all"].units == []
    etl_spec = spec(mapping("condition_occurrence", VISITS, ("condition_concept_id", "vocab_code", "v.jina", "ICD10")))
    ev = evaluate_vocabulary(conn, schemas, etl_spec, cfg, links(RIGHT))
    assert ev.coverage and SHARED_NAME not in ev.model_dump_json()


@pytest.mark.postgres
def test_unmatched_vocabulary_codes_are_counted_in_people(source, vocab):
    conn, schemas, cfg = source
    etl_spec = spec(mapping("condition_occurrence", {"table": "diagnoses", "alias": "d"},
                            ("condition_concept_id", "vocab_code", PROBLEM, "ICD10")))
    ev = evaluate_vocabulary(conn, schemas, etl_spec, cfg, links(RIGHT))
    unmatched = {u.value for u in ev.coverage[0].unmatched}
    assert "Malaria" in unmatched and not unmatched & {THE_PERSON["problem"], FEW}
    assert not [c for c in [THE_PERSON["problem"], FEW] if c in ev.model_dump_json()]


# --------------------------------------------------------------------------------------
# the mapping memory
# --------------------------------------------------------------------------------------


def approved(code: str, people: int | None, concept: int = 2000001001) -> MappingDecision:
    return MappingDecision(source_vocabulary_id="SRC_DX", source_code=code, source_name=code, frequency=20,
                           people=people, target_domain="Condition", target_concept_id=concept, status="APPROVED",
                           method="manual", reviewed_by="amina", reviewed_at="2026-01-01T00:00:00")


def test_only_codes_of_enough_people_are_remembered(tmp_path):
    mem = MappingMemory(tmp_path / "m.sqlite")
    n = mem.record("/p/a", "a", [approved("Malaria", 9), approved(THE_PERSON["problem"], 1), approved(FEW, None)],
                   min_count=5)
    assert n == 1 and [r.source_code for r in mem._all()] == ["Malaria"]


def test_another_projects_entry_is_used_only_when_enough_people_had_it(tmp_path):
    mem = MappingMemory(tmp_path / "m.sqlite")
    mem.record("/p/a", "a", [approved("Takayasu arteritis", 3)])
    for project, found in (("/p/b", False), ("/p/a", True)):  # a project may always see its own
        assert bool(mem.same("Takayasu arteritis", "SRC_DX", min_people=5, project=project)) is found
        assert bool(mem.similar("Takayasu arteritis type", min_people=5, project=project)) is found


def test_the_memory_counts_a_changed_link_or_address_as_a_changed_setting(tmp_path, pg):
    from omop_agent.people import save_links
    from omop_agent.workspace import Workspace

    cfg = make_config(tmp_path, tmp_path, pg[1], provider="openai_compatible", base_url="http://a.example/v1", model="m")
    seen = {privacy_fingerprint(cfg)}
    save_links(Workspace(cfg.workdir), PeopleLinks(tables={"visits": PersonLink(link="person", column="study")}))
    seen.add(privacy_fingerprint(cfg))
    save_links(Workspace(cfg.workdir), PeopleLinks(tables={"visits": PersonLink(link="person", column="card")}))
    seen.add(privacy_fingerprint(cfg))
    cfg.llm.base_url = "http://b.example/v1"
    seen.add(privacy_fingerprint(cfg))
    assert len(seen) == 4
