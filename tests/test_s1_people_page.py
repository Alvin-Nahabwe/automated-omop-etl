"""The People page, where the links to people are changed and confirmed, and the page of the codes sent
for mapping: who may do what, and what each role sees."""

from __future__ import annotations

import json
import re

import pytest
import yaml
from fastapi.testclient import TestClient

from conftest import make_config
from omop_agent import codes_review, people_review
from omop_agent.approvals import gate_state, record_approval
from omop_agent.models import SourceTerm
from omop_agent.people import load_links, save_links
from omop_agent.pipeline import Pipeline, PipelineStopped
from omop_agent.runlock import run_lock
from omop_agent.web.app import create_app
from omop_agent.web.users import UserStore
from people_cases import write_source
from test_web import PASSWORDS, login

pytestmark = [pytest.mark.people_gate, pytest.mark.postgres]  # nothing confirms the links for these tests

PAGE = "/p/demo/people"


@pytest.fixture
def site(pg, tmp_path):
    """The visit-level source, staged and waiting for its links to be confirmed."""
    _, schemas = pg
    folder = tmp_path / "projects" / "demo"
    folder.mkdir(parents=True)
    cfg = make_config(folder, write_source(folder / "data"), schemas)
    (folder / "omop_agent.yaml").write_text(yaml.safe_dump(json.loads(cfg.model_dump_json(exclude_none=True))))
    p = Pipeline(cfg, log=lambda m: None)
    try:
        with pytest.raises(PipelineStopped):
            p.stage_and_profile()
        yield create_app(tmp_path / "projects", tmp_path / "data", secret_key="Zq7" + "abcdefghij" * 4), p
    finally:
        p.close()


def signed_in(app, name: str) -> TestClient:
    client = TestClient(app)
    assert login(client, name).status_code == 303
    return client


@pytest.fixture(autouse=True)
def accounts(tmp_path):
    users = UserStore(tmp_path / "data")
    for name, role in (("olive", "operator"), ("rita", "reviewer"), ("vera", "viewer")):
        users.add(name, PASSWORDS[name], role)


def fields(page: str) -> dict[str, str]:
    """The links form as a browser would send it unchanged."""
    form = page.split('action="/p/demo/people/save"')[1].split("</form>")[0]
    out = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form))
    for name, body in re.findall(r'<select [^>]*name="([^"]+)"[^>]*>(.*?)</select>', form, re.S):
        chosen = re.search(r'<option value="([^"]*)" selected', body)
        out[name] = chosen.group(1) if chosen else ""
    return out


def approve_fields(page: str, path: str) -> dict[str, str]:
    form = page.split(f'action="{path}"')[1].split("</form>")[0]
    return dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form))


def position(p, table: str) -> int:
    return list(load_links(p.ws).tables).index(table)


def test_the_form_sent_back_unchanged_changes_nothing(site):
    app, p = site
    before = load_links(p.ws)
    client = signed_in(app, "rita")
    r = client.post(f"{PAGE}/save", data=fields(client.get(PAGE).text))
    assert "Nothing changed" in r.text and load_links(p.ws) == before
    assert before.tables["diagnoses"].link == "through"  # a link through another table came back whole


def test_a_reviewer_changes_a_link_and_confirms_it_with_its_warning(site):
    app, p = site
    client = signed_in(app, "rita")
    i = position(p, "visits")
    page = client.post(f"{PAGE}/save", data={**fields(client.get(PAGE).text), f"column_{i}": "card"}).text
    assert load_links(p.ws).tables["visits"].column == "card"
    assert "Warning:" in page and "accept_warnings" in page and not gate_state(p.ws, "people").current

    send = approve_fields(page, f"{PAGE}/approve")
    r = client.post(f"{PAGE}/approve", data=send)  # the box is not ticked
    assert "tick the box" in r.text and not gate_state(p.ws, "people").current
    r = client.post(f"{PAGE}/approve", data={**send, "accept_warnings": "yes", "note": "one card each"})
    gate = gate_state(p.ws, "people")
    assert gate.current and gate.approval.by == "rita" and gate.approval.note == "one card each"
    events = [json.loads(x) for x in p.ws.audit_log.read_text().splitlines()]
    assert [e["tables"] for e in events if e["event"] == "people_links_changed"] == [["visits"]]


def test_the_proposed_links_are_confirmed_without_a_box(site):
    app, p = site
    client = signed_in(app, "olive")
    page = client.get(PAGE).text
    assert "accept_warnings" not in page
    client.post(f"{PAGE}/approve", data=approve_fields(page, f"{PAGE}/approve"))
    assert gate_state(p.ws, "people").current


@pytest.mark.parametrize("change, said", [
    ({"link": "person", "column": ""}, "choose the column that identifies the person"),
    ({"link": "person", "column": "nope"}, "there is no such column"),
    ({"link": "through", "target": ""}, "its column and the column it refers to"),
    ({"link": "through", "target": "99:card"}, "its column and the column it refers to"),
    ({"link": "anything"}, "one of the answers"),
    ({"link": "undecided"}, "visits, which it goes through, does not lead to a person"),  # diagnoses goes through it
])
def test_a_link_that_cannot_be_is_not_saved(site, change, said):
    app, p = site
    before, i = load_links(p.ws), position(p, "visits")
    client = signed_in(app, "rita")
    r = client.post(f"{PAGE}/save", data={**fields(client.get(PAGE).text), **{f"{k}_{i}": v for k, v in change.items()}})
    assert "Not saved" in r.text and said in r.text and load_links(p.ws) == before


def test_links_changed_since_the_page_was_opened_are_neither_overwritten_nor_confirmed(site):
    app, p = site
    client = signed_in(app, "rita")
    page = client.get(PAGE).text
    client.post(f"{PAGE}/save", data={**fields(page), f"link_{position(p, 'stays')}": "undecided"})
    assert load_links(p.ws).tables["stays"].link == "undecided"
    r = client.post(f"{PAGE}/save", data={**fields(page), f"column_{position(p, 'visits')}": "card"})
    assert "changed after you opened the page" in r.text and load_links(p.ws).tables["visits"].column == "study"
    r = client.post(f"{PAGE}/approve", data={**approve_fields(page, f"{PAGE}/approve"), "accept_warnings": "yes"})
    assert "changed after you opened the page" in r.text and not gate_state(p.ws, "people").current


def test_links_edited_in_the_file_after_the_page_was_opened_are_not_confirmed(site):
    app, p = site
    client = signed_in(app, "rita")
    send = approve_fields(client.get(PAGE).text, f"{PAGE}/approve")
    links = load_links(p.ws)
    links.tables["stays"] = links.tables["stays"].model_copy(update={
        "link": "not_people", "column": None, "table": None, "parent_column": None})
    save_links(p.ws, links)
    r = client.post(f"{PAGE}/approve", data={**send, "accept_warnings": "yes"})
    assert "changed after you opened the page" in r.text and not gate_state(p.ws, "people").current


def test_links_are_not_changed_during_a_run(site):
    app, p = site
    client, before = signed_in(app, "rita"), load_links(p.ws)
    page = client.get(PAGE).text
    with run_lock(p.ws, "a run"):
        assert "Save the links" not in client.get(PAGE).text
        r = client.post(f"{PAGE}/save", data={**fields(page), f"link_{position(p, 'visits')}": "undecided"})
    assert "run is in progress" in r.text and load_links(p.ws) == before


def test_a_viewer_sees_the_links_and_can_change_nothing(site):
    app, p = site
    reviewer = signed_in(app, "rita").get(PAGE).text
    client = signed_in(app, "vera")
    page = client.get(PAGE).text
    assert "study identifies the person" in page and "<select" not in page and 'method="post" action="/p/' not in page
    before = load_links(p.ws)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    for path, form in ((f"{PAGE}/save", fields(reviewer)), (f"{PAGE}/approve", approve_fields(reviewer, f"{PAGE}/approve"))):
        assert client.post(path, data={**form, "csrf_token": token}).status_code == 403
    assert load_links(p.ws) == before and not gate_state(p.ws, "people").current


def test_what_is_wrong_in_a_damaged_links_file_is_told_to_reviewers_only(site):
    app, p = site
    (p.ws.root / "people.yaml").write_text("tables: {visits: {link: person, column: study, note: Zyx-0451}}")
    assert "tables.visits" not in signed_in(app, "vera").get(PAGE).text
    page = signed_in(app, "rita").get(PAGE).text
    assert "people.yaml cannot be read: tables.visits" in page and "Zyx-0451" not in page and "Save the links" not in page


def test_the_overview_names_the_open_confirmation(site):
    app, p = site
    page = signed_in(app, "vera").get("/p/demo").text
    assert "Check how each table leads to a person" in page and "awaiting review" in page


def test_the_page_before_the_source_was_copied(site):
    app, p = site
    (p.ws.root / "people.yaml").unlink()
    page = signed_in(app, "rita").get(PAGE).text
    assert "has not been copied yet" in page and "<select" not in page


# ---- the codes sent for mapping --------------------------------------------------------


@pytest.fixture
def codes(site):
    app, p = site
    people_review.refresh(p.cfg, p.ws)
    record_approval(p.ws, "people", "Asha")
    cfg = p.cfg.model_copy(update={"llm": p.cfg.llm.model_copy(update={
        "provider": "openai_compatible", "base_url": "http://127.0.0.1:9/v1", "model": "m"})})
    terms = [SourceTerm(source_vocabulary_id="SRC_DX", source_code=c, source_name=c, frequency=60, people=n, target_domain="Condition")
             for c, n in (("Kala-azar", 50), ("Rabies-0451", 2))]
    assert codes_review.refresh(cfg, p.ws, terms, None)
    return app, p


def test_a_reviewer_reads_and_approves_the_codes(codes):
    app, p = codes
    client, path = signed_in(app, "rita"), "/p/demo/codes"
    page = client.get(path).text
    assert "Kala-azar" in page and "Rabies-0451" not in page and "127.0.0.1" in page
    stale = {**approve_fields(page, f"{path}/approve"), "expected_digest": "0" * 64}
    assert "changed after you opened the page" in client.post(f"{path}/approve", data=stale).text
    assert not gate_state(p.ws, "codes").current
    client.post(f"{path}/approve", data=approve_fields(page, f"{path}/approve"))
    assert gate_state(p.ws, "codes").current
    assert "Codes sent to the model for mapping" in client.get("/p/demo/mappings").text


def test_a_viewer_sees_how_many_codes_and_none_of_them(codes):
    app, p = codes
    client = signed_in(app, "vera")
    page = client.get("/p/demo/codes").text
    assert "1 code for" in page and "Kala-azar" not in page and "shown to reviewers and operators only" in page
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    r = client.post("/p/demo/codes/approve", data={"csrf_token": token, "expected_digest": gate_state(p.ws, "codes").digest})
    assert r.status_code == 403 and not gate_state(p.ws, "codes").current


def test_the_codes_page_with_nothing_to_review(site):
    app, _ = site
    assert "Nothing to review" in signed_in(app, "vera").get("/p/demo/codes").text


@pytest.mark.postgres
def test_a_stopped_run_leads_to_the_page_of_its_review(site):
    from omop_agent.approvals import GATE_PHRASES
    from omop_agent.workspace import utcnow
    from omop_agent.web.jobs import Job, JobStore

    app, p = site
    client = signed_in(app, "rita")
    pages = {}
    for i, stage in enumerate(GATE_PHRASES):
        job = Job(id=f"20260101T00000{i}-abcdef", kind="run", by="olive", config_path="x", created_at=utcnow(),
                  status="waiting_review", stage=stage)
        JobStore(p.ws).save(job)
        page = client.get(f"/p/demo/runs/{job.id}").text
        [pages[stage]] = re.findall(r'<a href="(/p/demo/\w+)">[^<]+</a>,\s+then continue the pipeline', page)
        assert client.get(pages[stage]).status_code == 200
    assert len(set(pages.values())) == len(GATE_PHRASES)
    assert pages["people"] == "/p/demo/people" and pages["codes"] == "/p/demo/codes"
