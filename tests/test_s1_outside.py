"""What viewers of the web app and readers of the shareable report are shown: no source value that few
people have, from any page, in any state of the project."""

from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest
import yaml
from fastapi.testclient import TestClient

from conftest import DB_URL, _drop, _new_schemas, make_config
from omop_agent import approvals
from omop_agent.db import Schemas, fetch_all, qi
from omop_agent.models import CheckResult, ETLSpec, MappingDecision, RepairAction, SourceAnnotations, TableAnnotation
from omop_agent.outside import mappings_outside, withhold_small
from omop_agent.pipeline import Pipeline, PipelineStopped
from omop_agent.quality.checks import release_date_text
from omop_agent.report.inspection import _dq_section, build_report, characterize_cdm
from omop_agent.web.app import create_app
from omop_agent.web.jobs import Job, JobStore
from omop_agent.web.users import UserStore
from omop_agent.workspace import utcnow
from people_cases import CANARIES, FEW, SHARED_NAME, THE_PERSON, write_source
from test_s1_codes_gate import SPEC
from test_web import PASSWORDS, login

RARE_CONCEPT = "Pulmonary tuberculosis"  # what the one person's diagnosis is mapped to
NEVER = [*CANARIES, FEW, SHARED_NAME, RARE_CONCEPT, "2000001007"]
PROSE = "PROSE-ONLY-REVIEWERS-SEE"


def _spec() -> ETLSpec:
    """The design with constants and notes a reviewer wrote about the rare values."""
    spec = ETLSpec.model_validate(SPEC)
    condition = spec.mapping_for("condition_occurrence")
    condition.where = f"d.problem <> 'nothing' AND v.weight <> '{THE_PERSON['weight']}x'"
    condition.rationale = f"{PROSE}: {THE_PERSON['problem']} is one patient"
    condition.fields[3].expression = (f"CASE WHEN v.dob = '{THE_PERSON['dob']}x' THEN DATE '{THE_PERSON['dob']}' "
                                      "ELSE v.seen::date END")
    condition.fields[3].rationale = f"{PROSE} {THE_PERSON['jina']}"
    spec.assumptions, spec.open_questions = [f"{PROSE} {FEW}"], [f"{PROSE} {THE_PERSON['card']}?"]
    return spec


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    """A project built on the visit-level source, its files filled with everything a person or a model
    could have written about the rare values, served by the web app."""
    if not DB_URL:
        pytest.skip("set OMOP_AGENT_TEST_DB_URL to run PostgreSQL tests")
    tmp_path = tmp_path_factory.mktemp("outside")
    projects, folder, schemas = tmp_path / "projects", tmp_path / "projects" / "demo", _new_schemas()
    folder.mkdir(parents=True)
    cfg = make_config(folder, write_source(folder / "data"), schemas)
    (folder / "omop_agent.yaml").write_text(yaml.safe_dump(json.loads(cfg.model_dump_json(exclude_none=True))))
    p = Pipeline(cfg, log=lambda m: None)
    try:
        with pytest.raises(PipelineStopped):
            p.stage_and_profile()
        from omop_agent.people import load_links

        assert load_links(p.ws).tables["visits"].column == "study"  # the right key, as proposed
        approvals_people(p)
        p.stage_and_profile()
        p.load_vocabulary()
        p.ws.save_yaml(p.ws.spec_yaml, _spec())
        p.map_vocabulary()
        write_mappings(p)
        p.build()
        p.check()
        write_prose(p)
        p.report()
        users = UserStore(tmp_path / "data")
        for name, role in (("olive", "operator"), ("rita", "reviewer"), ("vera", "viewer")):
            users.add(name, PASSWORDS[name], role)
        yield create_app(projects, tmp_path / "data", secret_key="Zq7" + "abcdefghij" * 4), p
    finally:
        p.close()
        _drop(schemas)


def approvals_people(p: Pipeline) -> None:
    from omop_agent import people_review

    people_review.refresh(p.cfg, p.ws)
    approvals.record_approval(p.ws, "people", "Asha", note=f"{PROSE} people", accept_warnings=True)


def write_mappings(p: Pipeline) -> None:
    from omop_agent.vocab.review import export_review, import_review

    concepts = {THE_PERSON["problem"]: (2000001007, RARE_CONCEPT), FEW: (2000001007, RARE_CONCEPT),
                "Malaria": (2000001001, "Malaria")}
    out = []
    for d in import_review(p.ws):
        target, name = concepts.get(d.source_code, (d.target_concept_id, d.target_concept_name))
        out.append(d.model_copy(update={"target_concept_id": target, "target_concept_name": name, "status": "APPROVED",
                                        "review_note": f"{PROSE} {d.source_code}", "rationale": f"matches {d.source_code}",
                                        # what a search of this small vocabulary finds for a common name tells of
                                        # nobody, but would name the concept the test looks for
                                        "candidates": [c for c in d.candidates if c.concept_name != RARE_CONCEPT]}))
    assert {THE_PERSON["problem"], FEW} <= {d.source_code for d in out}
    export_review(p.ws, out)
    approvals.record_approval(p.ws, "vocab_map", "Asha")
    export_review(p.ws, [d.model_copy(update={"status": "FLAGGED"}) if d.source_code == THE_PERSON["problem"] else d
                         for d in out])  # changed since, so the page lists it as a change
    p.apply_reviewed_mappings()
    export_review(p.ws, [d.model_copy(update={"status": "UNCHECKED"}) for d in out])
    p.apply_reviewed_mappings()


def write_prose(p: Pipeline) -> None:
    ws, said = p.ws, "; ".join([PROSE, *CANARIES, FEW, SHARED_NAME])
    ws.save_json(ws.annotations_json, SourceAnnotations(
        tables=[TableAnnotation(table="visits", description=said, grain=said)], columns=[], notes=[said]))
    (ws.root / "design_issues.json").write_text(json.dumps([
        {"severity": "warning", "target_table": "person", "target_field": None, "message": said}]))
    ws.save_json(ws.repairs_json, [
        RepairAction(iteration=1, target_table="person", target_field="gender_concept_id", change=said, rationale=said,
                     trigger="isRequired.person.gender_concept_id", reverted=r) for r in (False, True)])
    approvals.record_approval(ws, "design", "Asha", note=said)
    spec = _spec()
    spec.mapping_for("person").where = f"p.study <> '{THE_PERSON['card']}'"
    ws.save_yaml(ws.spec_yaml, spec)  # changed since it was approved
    ws.mark("design", "failed", error=said, model_error=False)
    ws.audit("stage_failed", stage="design", error=said, message=said, rows={FEW: 3})
    ws.audit("llm_call", stage="design", key="k", prompt=said, response=said, error=said, error_type="LLMError")
    jobs, now = JobStore(ws), utcnow()
    jobs.save(Job(id=f"{now:%Y%m%dT%H%M%S}-abcdef", kind="continue", by="olive", config_path="x", created_at=now,
                  ended_at=now + timedelta(seconds=1), status="failed", message=said))
    jobs.log_path(f"{now:%Y%m%dT%H%M%S}-abcdef").write_text(said)


def pages(app, p: Pipeline) -> list[str]:
    """Every page of the app that is read with GET, with the variants a viewer can ask for."""
    from omop_agent.web.app import term_anchor

    paths = sorted({r.path for r in app.routes if "GET" in (getattr(r, "methods", None) or ())})
    job = JobStore(p.ws).list()[0].id
    filled = [x.replace("{pid}", "demo").replace("{job_id}", job) for x in paths if "{path" not in x]
    assert not [x for x in filled if "{" in x], filled
    term = term_anchor("SRC_DX", THE_PERSON["problem"])
    return [*filled, "/p/demo/mappings?filter=all", f"/p/demo/mappings?filter=all&term={term}&q=tuberculosis",
            "/p/demo/report?version=full", "/p/demo/report?version=shareable"]


def shown(app, p, who) -> dict[str, str]:
    client = TestClient(app)
    assert login(client, who).status_code == 303
    return {x: client.get(x).text for x in pages(app, p)}


@pytest.mark.postgres
def test_a_viewer_is_shown_no_rare_value_and_no_free_text_on_any_page(site):
    app, p = site
    for path, text in shown(app, p, "vera").items():
        found = [x for x in [*NEVER, PROSE] if x in text]
        assert not found, (path, found)


@pytest.mark.postgres
def test_a_reviewer_still_sees_them(site):
    app, p = site
    text = shown(app, p, "rita")
    assert THE_PERSON["problem"] in text["/p/demo/mappings?filter=all"] and RARE_CONCEPT in text["/p/demo/mappings?filter=all"]
    assert PROSE in text["/p/demo/spec"] and THE_PERSON["card"] in text["/p/demo/spec"]


@pytest.mark.postgres
def test_a_viewer_is_told_what_is_withheld(site):
    app, p = site
    text = shown(app, p, "vera")
    assert "withheld" in text["/p/demo/mappings?filter=all"] and "Malaria" in text["/p/demo/mappings?filter=all"]
    assert "changed since it was approved" in text["/p/demo/spec"] and "condition_occurrence" in text["/p/demo/spec"]
    assert "&#39;&lt;withheld " in text["/p/demo/spec"]


@pytest.mark.postgres
def test_a_viewer_sees_which_columns_are_withheld_but_not_the_privacy_text(site, monkeypatch):
    app, p = site
    monkeypatch.setattr("omop_agent.privacy_review.sends_to_llm", lambda cfg: True)
    config = p.ws.root.parent / "omop_agent.yaml"
    before = config.read_text()
    data = yaml.safe_load(before)
    data["privacy"]["pii_columns"] = ["visits.weight"]
    try:
        config.write_text(yaml.safe_dump(data))
        text = shown(app, p, "vera")["/p/demo/privacy"]
        assert re.search(r"<td>visits</td><td><code>weight</code></td>", text)
        assert "The profile exactly as the model will see it" not in text
        profile_line = next(x for x in shown(app, p, "rita")["/p/demo/privacy"].splitlines() if "Malaria" in x)
        assert profile_line not in text and "Malaria" not in text
    finally:
        config.write_text(before)


@pytest.mark.postgres
def test_a_broken_design_file_is_not_quoted_to_a_viewer(site):
    app, p = site
    before = p.ws.spec_yaml.read_text()
    try:
        p.ws.spec_yaml.write_text(f"person_key: {THE_PERSON['jina']}\ntable_mappings: '{FEW}'\n")
        for path, text in shown(app, p, "vera").items():
            assert not [x for x in NEVER if x in text], path
        assert "etl_spec.yaml has errors" in shown(app, p, "vera")["/p/demo/spec"]
        assert FEW in shown(app, p, "rita")["/p/demo/spec"]
        for path in build_report(p.cfg, p.ws, p.conn, Schemas.from_config(p.cfg.target), shareable=True):
            assert not [x for x in NEVER if x in path.read_text()], path
    finally:
        p.ws.spec_yaml.write_text(before)
        p.report()


@pytest.mark.postgres
def test_the_shareable_report_has_no_rare_value_and_no_free_text(site):
    _, p = site
    for name in ("report.shareable.md", "report.shareable.html"):
        text = (p.ws.root / name).read_text()
        assert not [x for x in [*NEVER, PROSE] if x in text], name
        assert "condition_occurrence" in text and "Malaria" in text
    full = (p.ws.root / "report.md").read_text()
    assert PROSE in full and RARE_CONCEPT in full


@pytest.mark.postgres
def test_a_concept_few_people_have_is_left_out_however_many_records_it_has(site):
    _, p = site
    schemas = Schemas.from_config(p.cfg.target)
    n = fetch_all(p.conn, f"SELECT COUNT(*) AS n, COUNT(DISTINCT person_id) AS people FROM {qi(schemas.cdm)}."
                          "condition_occurrence WHERE condition_concept_id = 2000001007")[0]
    assert n["n"] >= 20 and n["people"] == 4, n
    full, shared = characterize_cdm(p.conn, schemas, 5), characterize_cdm(p.conn, schemas, 5, shareable=True)
    (a,), (b,) = ([t for t in x["top_concepts"] if t["table"] == "condition_occurrence"] for x in (full, shared))
    assert RARE_CONCEPT in {r["concept_name"] for r in a["rows"]} and RARE_CONCEPT not in {r["concept_name"] for r in b["rows"]}
    assert b["withheld"] >= 2  # a second one goes with it: the table's total would give the first


# ---- counts --------------------------------------------------------------------------


def _rows(*counts):
    return [{"name": f"c{i}", "n": n, "people": n} for i, n in enumerate(counts)]


@pytest.mark.parametrize("counts, kept", [
    ((30, 28), (30, 28)),  # nothing small
    ((30, 28, 2), (30,)),  # 28 goes too: the total less 30 and 28 would give the 2
    ((30, 28, 2, 1), (30,)),  # two small ones that together are fewer than 5
    ((30, 28, 4, 3), (30, 28)),  # together 7: neither can be worked out
    ((2,), ()),
])
def test_a_small_group_cannot_be_worked_out_from_the_total(counts, kept):
    rows, hidden = withhold_small(_rows(*counts), 5)
    assert tuple(r["n"] for r in rows) == kept and hidden == len(counts) - len(kept)


@pytest.mark.parametrize("violated, of, expected", [
    (2, 1500, ("<5", 1500, None)),
    (0, 1500, (0, 1500, 0.0)),
    (1498, 1500, (">1495", 1500, None)),  # the two that pass are as few
    (1500, 1500, (1500, 1500, 100.0)),
    (700, 1500, (700, 1500, 100 * 700 / 1500)),
    (2, 3, ("<5", "<5", None)),
])
def test_small_check_counts_are_not_in_the_shareable_report(tmp_path, violated, of, expected):
    from omop_agent.models import DQReport

    r = CheckResult(check_name="isRequired", check_level="FIELD", table="person", field="gender_concept_id",
                    description=f"Rows without a value: {violated} of {of} rows.", category="Completeness", severity="fatal",
                    num_violated_rows=violated, num_denominator_rows=of, pct_violated_rows=violated / of,
                    threshold_pct=0, failed=True)
    from omop_agent.quality.checks import summarize

    cfg = make_config(tmp_path, tmp_path, Schemas(cdm="c", vocab="v", src="s", etl="e", results="r"))
    dq = DQReport(run_at=utcnow(), engine="builtin", results=[r], passed=False, blocking_failures=[summarize(r)])
    data = _dq_section(dq, cfg, shareable=True)
    (row,) = data["failed"]
    assert (row["violated"], row["denominator"], row["pct"]) == expected
    if isinstance(expected[0], str):
        assert not re.search(rf"(?<![\d,]){violated:,}(?![\d,])|(?<!\d){violated}(?!\d)",
                             json.dumps([row["description"], data["blocking_failures"]]))
    assert _dq_section(dq, cfg)["failed"][0]["violated"] == violated


def test_a_release_date_the_build_derived_is_given_by_its_month():
    st = {"release_date": "2023-12-28", "closed_episodes": 70}
    assert release_date_text(st).startswith("2023-12 (") and "28" not in release_date_text(st)
    assert release_date_text({**st, "configured": True}).startswith("2023-12-28")


def test_an_older_shareable_report_is_not_served(tmp_path):
    """One written before values were counted in people can hold a value that few people have."""
    from test_web import _write_project

    d = _write_project(tmp_path / "projects")
    users = UserStore(tmp_path / "data")
    users.add("vera", PASSWORDS["vera"], "viewer")
    client = TestClient(create_app(tmp_path / "projects", tmp_path / "data", secret_key="Zq7" + "abcdefghij" * 4))
    login(client, "vera")
    (d / "work").mkdir(exist_ok=True)
    for name in ("report.html", "report.shareable.html"):
        (d / "work" / name).write_text("<html><body>an earlier version's</body></html>")
    r = client.get("/p/demo/report")
    assert r.status_code == 404 and "earlier version" in r.text and "an earlier version&#39;s" not in r.text


def test_a_mapping_whose_people_were_not_counted_is_withheld(tmp_path):
    d = MappingDecision(source_vocabulary_id="V", source_code="X", source_name="X", frequency=900, target_concept_id=7,
                        target_concept_name="Seven", rationale="X is Seven", reviewed_by="rita")
    (out,), hidden = mappings_outside([d], 5)
    assert "X" not in out.source_code and out.target_concept_id == 0 and "Seven" not in out.model_dump_json()
    assert out.source_code in hidden
