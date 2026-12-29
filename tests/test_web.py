"""The review web app: sign-in, protections, mapping review, review gates and background runs."""

from __future__ import annotations

import base64
import csv
import json
import os
import re
import shutil
import signal
import time
import uuid
from pathlib import Path

import pytest
import yaml
from conftest import counted

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from omop_agent.approvals import gate_state, record_approval  # noqa: E402
from omop_agent.config import load_config  # noqa: E402
from omop_agent.db import connect, execute, qi  # noqa: E402
from omop_agent.models import ConceptCandidate, MappingDecision  # noqa: E402
from omop_agent.vocab.review import export_review, import_review  # noqa: E402
from omop_agent.web.app import create_app, term_anchor  # noqa: E402
from omop_agent.web.jobs import Job, JobBusy, JobStore  # noqa: E402
from omop_agent.web.security import REPORT_CSP  # noqa: E402
from omop_agent.web.users import UserError, UserStore  # noqa: E402
from omop_agent.workspace import Workspace  # noqa: E402

SPEC = Path(__file__).parent / "fixtures" / "demo_etl_spec.yaml"
DB_URL = os.environ.get("OMOP_AGENT_TEST_DB_URL")
PASSWORDS = {"olive": "operator-password", "rita": "reviewer-password", "vera": "viewer-password"}
UNREACHABLE_DB = "postgresql://nobody@127.0.0.1:1/none"


def _candidate(cid: int, name: str) -> ConceptCandidate:
    return ConceptCandidate(
        concept_id=cid, concept_name=name, domain_id="Drug", vocabulary_id="RxNorm",
        concept_class_id="Clinical Drug", standard_concept="S", concept_code=str(cid),
    )


def _decisions() -> list[MappingDecision]:
    return [
        MappingDecision(
            source_vocabulary_id="SRC_DRUG", source_code="Paracetamol 500mg", source_name="Paracetamol 500mg",
            frequency=900, people=900, target_domain="Drug", target_concept_id=11, target_concept_name="acetaminophen 500 MG",
            equivalence="EQUAL", confidence=0.85, status="UNCHECKED", method="llm", rationale="Strength matches.",
            candidates=[_candidate(11, "acetaminophen 500 MG"), _candidate(12, "acetaminophen 500 MG Oral Tablet")],
        ),
        MappingDecision(
            source_vocabulary_id="SRC_DRUG", source_code="TLD (TDF/3TC/DTG)", source_name="TLD (TDF/3TC/DTG)",
            frequency=287, people=287, target_domain="Drug", status="UNCHECKED", method="llm",
        ),
    ]


def _write_project(root: Path, pid: str = "demo", db_url: str = UNREACHABLE_DB, prefix: str = "t") -> Path:
    d = root / pid
    (d / "data").mkdir(parents=True)
    (d / "omop_agent.yaml").write_text(
        f"""name: Test project
workdir: ./work
source: {{type: csv, path: ./data}}
target:
  url: "{db_url}"
  cdm_schema: {prefix}_cdm
  vocab_schema: {prefix}_vocab
  staging_schema: {prefix}_src
  etl_schema: {prefix}_etl
  results_schema: {prefix}_results
llm: {{provider: none}}
"""
    )
    return d


@pytest.fixture
def site(tmp_path):
    """A projects directory with one project (spec and mappings, no database) and three accounts."""
    projects, data = tmp_path / "projects", tmp_path / "data"
    d = _write_project(projects)
    ws = Workspace(d / "work")
    shutil.copy(SPEC, ws.spec_yaml)
    export_review(ws, _decisions())
    users = UserStore(data)
    users.add("olive", PASSWORDS["olive"], "operator", "Olive O.")
    users.add("rita", PASSWORDS["rita"], "reviewer")
    users.add("vera", PASSWORDS["vera"], "viewer")
    app = create_app(projects, data, secret_key="Zq7" + "abcdefghij" * 4)
    return TestClient(app), ws, users, data


def _csrf(client: TestClient, path: str = "/login") -> str:
    html = client.get(path).text
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def login(client: TestClient, name: str, password: str | None = None):
    token = _csrf(client)
    return client.post(
        "/login", data={"username": name, "password": password or PASSWORDS[name], "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )


def _decide(client, ws, code, action, concept_id=None, note="", expected=None):
    d = next(x for x in import_review(ws) if x.source_code == code)
    exp_target, exp_status = expected or (d.target_concept_id, d.status)
    data = {
        "csrf_token": _csrf(client, "/p/demo/mappings?filter=all"), "vocab_id": "SRC_DRUG", "code": code,
        "action": action, "note": note, "expected_target": str(exp_target), "expected_status": exp_status,
        "back_filter": "all",
    }
    if concept_id is not None:
        data["concept_id"] = str(concept_id)
    return client.post("/p/demo/mappings/decide", data=data, follow_redirects=False)


# ---- accounts ------------------------------------------------------------------------


@pytest.mark.parametrize("name, shown", [("olive", "Olive O."), ("vera", "vera")])
def test_every_page_names_the_signed_in_user(site, name, shown):
    """The full name, or the account's name when it has none."""
    client, *_ = site
    login(client, name)
    assert re.search(rf'<span class="who">\s*<span>{re.escape(shown)} ', client.get("/").text)


def test_user_store(tmp_path):
    users = UserStore(tmp_path)
    u = users.add("Alice", "long-enough-pw", "reviewer", "Alice N.")
    assert u.name == "alice" and u.can("viewer") and u.can("reviewer") and not u.can("operator")
    assert oct((tmp_path / "users.json").stat().st_mode & 0o777) == "0o600"
    assert "long-enough-pw" not in (tmp_path / "users.json").read_text()
    assert users.authenticate("ALICE", "long-enough-pw").name == "alice"
    assert users.authenticate("alice", "wrong-password") is None
    assert users.authenticate("nobody", "long-enough-pw") is None
    with pytest.raises(UserError):
        users.add("bob", "short", "viewer")
    with pytest.raises(UserError):
        users.add("bob", "long-enough-pw", "admin")
    with pytest.raises(UserError):
        users.add("alice", "long-enough-pw", "viewer")
    with pytest.raises(UserError):
        users.add("../x", "long-enough-pw", "viewer")
    epoch = users.get("alice").epoch
    users.set_active("alice", False)
    assert users.get("alice").epoch == epoch + 1
    assert users.authenticate("alice", "long-enough-pw") is None
    assert not users.get("alice").can("viewer")


# ---- sign-in and protections ---------------------------------------------------------


def test_pages_need_sign_in_and_send_security_headers(site):
    client, *_ = site
    r = client.get("/p/demo/mappings", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Fp%2Fdemo%2Fmappings"
    for k in ("content-security-policy", "x-frame-options", "x-content-type-options", "referrer-policy"):
        assert k in r.headers
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert client.get("/healthz").text == "ok"
    page = client.get("/login")
    assert page.headers["cache-control"] == "no-store"
    assert "<script>" not in page.text and " style=" not in page.text  # nothing inline, so the CSP can forbid it


def test_sign_in_and_out(site):
    client, *_ = site
    r = login(client, "olive", "wrong password!")
    assert r.status_code == 401 and "Wrong user name or password" in r.text
    r = login(client, "olive")
    assert r.status_code == 303 and r.headers["location"] == "/"
    home = client.get("/")
    assert home.status_code == 200 and "Test project" in home.text and "Olive O." in home.text
    token = _csrf(client, "/")
    client.post("/logout", data={"csrf_token": token}, follow_redirects=False)
    assert client.get("/", follow_redirects=False).status_code == 303


def test_repeated_failures_lock_the_account_out(site):
    client, *_ = site
    for _ in range(5):
        assert login(client, "rita", "not the password").status_code == 401
    r = login(client, "rita")
    assert r.status_code == 429 and "Too many failed sign-ins" in r.text


def test_open_redirects_are_refused(site):
    client, *_ = site
    token = _csrf(client)
    r = client.post(
        "/login", data={"username": "olive", "password": PASSWORDS["olive"], "csrf_token": token, "next": "//evil.example/"},
        follow_redirects=False,
    )
    assert r.headers["location"] == "/"


def test_forms_need_the_csrf_token(site):
    client, ws, *_ = site
    login(client, "rita")
    r = client.post("/p/demo/mappings/approve", data={"note": "x"})
    assert r.status_code == 403
    r = client.post("/login", data={"username": "rita", "password": PASSWORDS["rita"], "csrf_token": "forged"})
    assert r.status_code == 403
    assert not gate_state(ws, "vocab_map").approval


def test_sessions_end_when_the_account_changes(site):
    client, _, users, _ = site
    login(client, "rita")
    assert client.get("/", follow_redirects=False).status_code == 200
    users.set_role("rita", "viewer")
    assert client.get("/", follow_redirects=False).status_code == 303


def test_unknown_and_malformed_projects_are_not_found(site):
    client, *_ = site
    login(client, "vera")
    assert client.get("/p/nope").status_code == 404
    assert client.get("/p/..%2F..%2Fetc").status_code == 404
    assert client.get("/p/.hidden").status_code == 404


def test_an_audit_value_that_is_not_text_does_not_break_its_readers(site):
    """A lone surrogate (half of a \\uXXXX pair a model wrote, decoded by json.loads) in an audit
    field is written as U+FFFD: the activity page and every later report still render, rather
    than failing on each read of the append-only log."""
    from omop_agent.report.inspection import build_report

    client, ws, *_ = site
    ws.audit("repair", iteration=1, summary="could not fix it \ud800 sorry", key="k\udcff")
    [event] = [e for e in ws.read_audit() if e["event"] == "repair"]
    assert event["summary"] == "could not fix it \ufffd sorry" and event["key"] == "k\ufffd"
    login(client, "rita")  # a summary is free text, which viewers are not shown
    page = client.get("/p/demo/audit")
    assert page.status_code == 200 and "could not fix it \ufffd sorry" in page.text
    cfg = load_config(ws.root.parent / "omop_agent.yaml")
    for _ in range(2):  # the line stays in the log: the next report must render too
        md, html = build_report(cfg, ws)
        assert html.read_text(encoding="utf-8")


def test_roles(site):
    client, ws, *_ = site
    login(client, "vera")
    page = client.get("/p/demo/mappings?filter=all").text
    assert "Paracetamol 500mg" in page and "Approve selection" not in page
    assert _decide(client, ws, "Paracetamol 500mg", "approve").status_code == 403
    token = _csrf(client, "/p/demo")
    assert client.post("/p/demo/runs", data={"csrf_token": token, "kind": "continue"}).status_code == 403
    assert "Continue the pipeline" not in client.get("/p/demo").text

    client.cookies.clear()
    login(client, "rita")
    token = _csrf(client, "/p/demo")
    assert client.post("/p/demo/runs", data={"csrf_token": token, "kind": "continue"}).status_code == 403


# ---- mapping review ------------------------------------------------------------------


def test_reviewer_approves_flags_and_rejects(site):
    client, ws, *_ = site
    login(client, "rita")
    page = client.get("/p/demo/mappings").text
    assert "Paracetamol 500mg" in page and "Strength matches." in page

    # Pick the other listed candidate (no database needed for a listed one).
    r = _decide(client, ws, "Paracetamol 500mg", "approve", concept_id=12, note="tablet form")
    assert r.status_code == 303 and r.headers["location"].endswith("#" + term_anchor("SRC_DRUG", "Paracetamol 500mg"))
    para = next(d for d in import_review(ws) if d.source_code == "Paracetamol 500mg")
    assert (para.target_concept_id, para.status, para.method, para.reviewed_by, para.review_note) == (
        12, "APPROVED", "manual", "rita", "tablet form",
    )
    with (ws.mappings_dir / "SRC_DRUG.csv").open(newline="") as fh:
        row = next(r for r in csv.DictReader(fh) if r["source_code"] == "Paracetamol 500mg")
    assert row["reviewed_by"] == "rita" and row["target_concept_id"] == "12"

    _decide(client, ws, "TLD (TDF/3TC/DTG)", "flag", note="ask pharmacy")
    tld = next(d for d in import_review(ws) if d.source_code.startswith("TLD"))
    assert tld.status == "FLAGGED" and tld.review_note == "ask pharmacy"
    _decide(client, ws, "TLD (TDF/3TC/DTG)", "reject")
    assert next(d for d in import_review(ws) if d.source_code.startswith("TLD")).status == "REJECTED"

    events = [e for e in ws.read_audit() if e["event"] == "mapping_reviewed"]
    assert [e["action"] for e in events] == ["approve", "flag", "reject"]
    assert events[0]["before"] == {"target_concept_id": 11, "status": "UNCHECKED"}
    assert events[0]["after"] == {"target_concept_id": 12, "status": "APPROVED"} and events[0]["by"] == "rita"


def test_mapping_edits_are_checked_against_the_current_spec(site, monkeypatch):
    """The CSV edits and the approve action use the domains the spec accepts now (as the command
    line does), not those stored when the terms were mapped."""
    import omop_agent.web.app as webapp

    client, ws, *_ = site
    seen: list = []
    real = webapp.import_review

    def spy(*args, **kwargs):
        seen.append(kwargs.get("domains"))
        return real(*args, **kwargs)

    monkeypatch.setattr(webapp, "import_review", spy)
    login(client, "rita")
    assert client.get("/p/demo/mappings?filter=all").status_code == 200
    assert seen[-1]["SRC_DRUG"].accepted == ["Drug", "Device"]  # drug_exposure is routed by domain
    ws.spec_yaml.write_text("table_mappings: [unclosed")
    assert client.get("/p/demo/mappings?filter=all").status_code == 200 and seen[-1] is None


def test_unlisted_concepts_need_the_database_and_stale_pages_are_refused(site):
    client, ws, *_ = site
    login(client, "rita")
    r = _decide(client, ws, "Paracetamol 500mg", "approve", concept_id=999)
    assert r.status_code == 303
    assert "cannot be reached" in client.get(r.headers["location"]).text
    assert next(d for d in import_review(ws) if d.source_code == "Paracetamol 500mg").status == "UNCHECKED"

    _decide(client, ws, "Paracetamol 500mg", "approve")  # someone else approves it first
    r = _decide(client, ws, "Paracetamol 500mg", "reject", expected=(11, "UNCHECKED"))
    assert "was changed by rita after you opened the page" in client.get(r.headers["location"]).text
    assert next(d for d in import_review(ws) if d.source_code == "Paracetamol 500mg").status == "APPROVED"


def test_mapping_gate_approves_only_what_the_reviewer_saw(site):
    client, ws, *_ = site
    login(client, "rita")
    page = client.get("/p/demo/mappings").text
    digest = re.search(r'name="expected_digest" value="([^"]+)"', page).group(1)
    _decide(client, ws, "TLD (TDF/3TC/DTG)", "flag")  # the mappings change after the page was loaded
    token = _csrf(client, "/p/demo/mappings")
    r = client.post("/p/demo/mappings/approve", data={"csrf_token": token, "expected_digest": digest})
    assert "changed after you opened the page" in r.text
    assert not gate_state(ws, "vocab_map").current

    page = client.get("/p/demo/mappings").text
    digest = re.search(r'name="expected_digest" value="([^"]+)"', page).group(1)
    client.post("/p/demo/mappings/approve", data={"csrf_token": token, "expected_digest": digest, "note": "ok"})
    g = gate_state(ws, "vocab_map")
    assert g.current and g.approval.by == "rita" and g.approval.note == "ok"


def test_spec_page_shows_the_design_and_changes_since_approval(site):
    client, ws, *_ = site
    login(client, "rita")
    page = client.get("/p/demo/spec").text
    assert "Approve the ETL design" in page and "condition_occurrence" in page
    assert "<dt>Eras</dt><dd>condition_era derived by the build from condition_occurrence (OHDSI era logic)" in page
    record_approval(ws, "design", "rita")
    ws.spec_yaml.write_text(ws.spec_yaml.read_text().replace("Sex code 9", "Sex code 9 (edited)"))
    page = client.get("/p/demo/spec").text
    assert "changed since approval" in page and "Sex code 9 (edited)" in page and 'class="add"' in page


@pytest.mark.parametrize("name", ["vera", "rita", "olive"])  # viewer, reviewer, operator
def test_spec_page_shows_repair_agent_edits_that_were_not_applied(site, name):
    """Each change the repair agent recorded says in words whether it was applied: one recorded as
    reverted (dropped after its agent run, undone after its build, or not kept after a stop) reads
    "not applied", at every role that can open the page."""
    from omop_agent.models import RepairAction

    client, ws, *_ = site
    kept = RepairAction(iteration=1, target_table="person", target_field="gender_concept_id", change="kept change",
                        rationale="r", trigger="t")
    gone = RepairAction(iteration=2, target_table="visit_occurrence", target_field="visit_start_date",
                        change="dropped change", rationale="r", trigger="t", reverted=True)
    ws.save_json(ws.repairs_json, [kept, gone])
    login(client, name)
    page = client.get("/p/demo/spec").text
    rows = re.findall(r"<tr><td class=\"n\">\d+</td>.*?</tr>", page, re.S)
    assert any(">applied<" in r and ("kept change" in r) == (name != "vera") for r in rows), rows
    assert any(">not applied<" in r and ("dropped change" in r) == (name != "vera") for r in rows), rows
    assert "<th>Status</th>" in page


@pytest.mark.parametrize("name, sees", [("vera", False), ("rita", True), ("olive", True)])
def test_viewers_see_no_more_of_an_edit_that_was_not_applied_than_the_shareable_report(site, name, sees):
    """The shareable report leaves out the expression and the rationale of an edit that was not
    applied (``_repairs_section``, ``report/inspection.py``), and viewers get only that report; the
    spec page shows them no more of it. An entry whose ``reverted`` is not a plain false, from a file
    edited by hand, is shown to them as not applied too, and so is an entry that is not a valid edit,
    with nothing of it. This file has such an entry, so the shareable report shows none of its edits
    and viewers see no edit's text, round, place or trigger: only whether each was applied."""
    client, ws, *_ = site
    entries = [
        {"iteration": 1, "target_table": "person", "target_field": "gender_concept_id", "change": "KEPT-EXPR",
         "rationale": "KEPT-WHY", "trigger": "TRIG-1", "reverted": False},
        {"iteration": 2, "target_table": "visit_occurrence", "target_field": "visit_start_date",
         "change": "GONE-EXPR", "rationale": "GONE-WHY", "trigger": "TRIG-2", "reverted": True},
        {"iteration": 3, "target_table": "death", "change": "ODD-EXPR", "rationale": "ODD-WHY", "trigger": "TRIG-3",
         "reverted": "no"},
        {"iteration": 4, "target_table": "death", "change": "MISSING-EXPR", "rationale": "MISSING-WHY",
         "trigger": "TRIG-4"},
        {"iteration": "five", "target_table": "death", "change": "BAD-EXPR", "rationale": "BAD-WHY",
         "trigger": {"BAD-TRIG": 1}, "reverted": True},
        "not an entry",
    ]
    ws.repairs_json.write_text(json.dumps(entries))
    login(client, name)
    page = client.get("/p/demo/spec").text
    # the file has entries that are not valid edits: viewers see no edit's text, applied ones included
    assert ("KEPT-EXPR" in page) == sees and ("KEPT-WHY" in page) == sees
    assert all((f"TRIG-{i}" in page) == sees for i in range(1, 5))
    for withheld in ("GONE-EXPR", "GONE-WHY", "ODD-EXPR", "ODD-WHY", "MISSING-EXPR", "MISSING-WHY",
                     "BAD-EXPR", "BAD-WHY", "BAD-TRIG"):
        assert (withheld in page) == sees, withheld
    if not sees:
        table = page.split("Changes made by the repair agent", 1)[1].split("</table>", 1)[0]
        rows = re.findall(r"<tr><td class=\"n\">.*?</tr>", table, re.S)
        assert len(rows) == 6, rows
        assert sum(">not applied<" in r for r in rows) == 5 and sum(">applied<" in r for r in rows) == 1, rows
        assert "None" not in table


def test_viewers_see_no_edit_text_from_a_repairs_file_the_shareable_report_cannot_read(site):
    """The shareable report shows no edit at all from a ``repairs.json`` with an entry that is not
    a valid edit; viewers then see no edit's text on the spec page either, applied ones included."""
    client, ws, *_ = site
    ws.repairs_json.write_text(json.dumps([
        {"iteration": 1, "target_table": "person", "change": "APPLIED-EXPR", "rationale": "APPLIED-WHY",
         "trigger": "TRIG-1", "reverted": False},
        "not an entry",
    ]))
    login(client, "vera")
    page = client.get("/p/demo/spec").text
    assert "APPLIED-EXPR" not in page and "APPLIED-WHY" not in page and "TRIG-1" not in page
    login(client, "rita")
    page = client.get("/p/demo/spec").text
    assert "APPLIED-EXPR" in page and "APPLIED-WHY" in page


def test_viewers_see_no_text_of_the_model_server_in_a_mapping(site):
    """A term the model gave no usable answer for keeps the model server's words in its rationale
    (``MappingAgent._call``, ``vocab/mapper.py``); the shareable report never shows a model error's
    message, and viewers do not see it on the mappings page, wherever it stands in the rationale: the
    page's own check of the mappings can put a note before it, and a decision written by an earlier
    version holds the same words. Reviewers see it."""
    from omop_agent.llm import LLMError, LLMUnavailable
    from omop_agent.models import SourceTerm
    from omop_agent.vocab.mapper import _lexical, model_failure

    client, ws, *_ = site
    decisions = []
    for code, error in (("Ibuprofen 400mg", LLMUnavailable("SRV-DOWN-1")), ("Amoxicillin", LLMError("SRV-BAD-2"))):
        t = SourceTerm(source_vocabulary_id="SRC_DRUG", source_code=code, source_name=code, frequency=500, people=500,
                       target_domain="Drug")
        decisions.append(_lexical(t, [], model_failure(error)))
    # a best match in a domain the field does not accept: reading the mappings puts a note first
    decisions.append(MappingDecision(
        source_vocabulary_id="SRC_DRUG", source_code="Metformin", source_name="Metformin", frequency=500, people=500,
        target_domain="Drug", target_concept_id=77, target_concept_name="some condition", target_domain_id="Condition",
        target_vocabulary_id="SNOMED", status="UNCHECKED", method="lexical", confidence=0.8,
        rationale=f"No LLM review ({model_failure(LLMError('SRV-RECHECK-3'))}). Best lexical match, score 0.80; "
                  "check it before approving."))
    # as an earlier version wrote it, word for word
    decisions.append(MappingDecision(
        source_vocabulary_id="SRC_DRUG", source_code="Zinc", source_name="Zinc", frequency=500, people=500, target_domain="Drug",
        status="UNCHECKED", method="lexical",
        rationale="No LLM review (LLM unavailable: SRV-OLD-4) and no lexical match scored 0.5 or more; map it manually."))
    export_review(ws, decisions + _decisions())
    login(client, "vera")
    page = client.get("/p/demo/mappings?filter=all").text
    for code in ("Ibuprofen 400mg", "Amoxicillin", "Metformin", "Zinc"):
        assert code in page, code
    for server_text in ("SRV-DOWN-1", "SRV-BAD-2", "SRV-RECHECK-3", "SRV-OLD-4"):
        assert server_text not in page, server_text
    assert "Strength matches." not in page  # nor any other reason: only the mapping itself is shown
    login(client, "rita")
    page = client.get("/p/demo/mappings?filter=all").text
    for server_text in ("SRV-DOWN-1", "SRV-BAD-2", "SRV-RECHECK-3", "SRV-OLD-4"):
        assert server_text in page, server_text
    assert re.search(r"no longer accepts.{0,400}SRV-RECHECK-3", page, re.S)  # the note was put first


def test_viewers_see_an_activitys_error_type_only_when_it_is_a_types_name(site):
    """The activity log shows viewers an event's ``error_type``, which every writer fills with a
    type's name; anything else in that field (a line edited by hand) is not shown to them."""
    client, ws, *_ = site
    ws.audit("llm_call", stage="design", error="SENT-ERR-6", error_type="LLMError SENT-TYPE-5")
    ws.audit("llm_call", stage="design", error="SENT-ERR-7", error_type="LLMUnavailable")
    login(client, "vera")
    page = client.get("/p/demo/audit").text
    assert "SENT-TYPE-5" not in page and "SENT-ERR-6" not in page and "SENT-ERR-7" not in page
    assert "LLMUnavailable" in page
    login(client, "rita")
    assert "SENT-TYPE-5" in client.get("/p/demo/audit").text


def test_the_activity_log_skips_lines_it_cannot_read_and_says_so(site):
    """A line of ``audit.jsonl`` that is not a JSON object (a line edited by hand, or cut short) is
    left out of the activity page, which shows the rest and how many lines it left out; a log that
    cannot be read at all is said so, and the page still answers."""
    client, ws, *_ = site
    ws.audit("approved", stage="design")
    with ws.audit_log.open("a", encoding="utf-8") as f:
        f.write('{"event": "cut short\n["a list"]\n')
    ws.audit("run_finished", status="passed")
    login(client, "vera")
    r = client.get("/p/demo/audit")
    assert r.status_code == 200
    assert "approved" in r.text and "run finished" in r.text
    assert "2 lines of the activity log could not be read" in r.text
    ws.audit_log.unlink()
    ws.audit_log.mkdir()
    r = client.get("/p/demo/audit")
    assert r.status_code == 200 and "The activity log could not be read" in r.text


@pytest.mark.parametrize("name", ["vera", "rita"])
def test_the_spec_page_says_when_a_file_of_edits_or_checks_cannot_be_read(site, name, caplog):
    """``repairs.json`` or ``design_issues.json`` that is not valid JSON, not a list, or not a file
    is named on the spec page with what is wrong (never its contents, nor the error's text), and
    the page still answers."""
    client, ws, *_ = site
    login(client, name)
    ws.repairs_json.unlink(missing_ok=True)
    (ws.root / "design_issues.json").unlink(missing_ok=True)
    page = client.get("/p/demo/spec")  # files not written yet: no notice
    assert page.status_code == 200 and "could not be read" not in page.text
    assert "could not be read" not in caplog.text
    ws.repairs_json.write_text('[{"iteration": 1, "change": "SENT-CUT')
    page = client.get("/p/demo/spec")
    assert page.status_code == 200
    assert "repairs.json could not be read (not valid JSON)" in page.text and "SENT-CUT" not in page.text
    ws.repairs_json.write_text('{"not": "a list"}')
    assert "repairs.json could not be read (not a list)" in client.get("/p/demo/spec").text
    assert "repairs.json could not be read: not a list" in caplog.text
    ws.repairs_json.unlink()
    ws.repairs_json.mkdir()
    issues = ws.root / "design_issues.json"
    issues.unlink(missing_ok=True)
    issues.mkdir()
    page = client.get("/p/demo/spec")
    assert page.status_code == 200
    assert ">repairs.json could not be read (not a readable file); it is not shown here.</div>" in page.text
    assert ">design_issues.json could not be read (not a readable file); it is not shown here.</div>" in page.text


def _deny_reading(monkeypatch, name: str) -> None:
    """Reading a file called ``name`` raises PermissionError (the tests run as root, so a mode
    cannot make it fail)."""
    import pathlib

    for method in ("read_text", "read_bytes"):
        real = getattr(pathlib.Path, method)

        def deny(self, *a, _real=real, **k):
            if self.name == name:
                raise PermissionError(13, "Permission denied", str(self))
            return _real(self, *a, **k)

        monkeypatch.setattr(pathlib.Path, method, deny)


@pytest.mark.parametrize("name", ["vera", "rita"])
def test_the_activity_log_leaves_out_records_it_cannot_show_and_says_so(site, name, monkeypatch, caplog):
    """A line of ``audit.jsonl`` that is a JSON object but not an event the page can show (a time
    or an event that is missing or not text, a record nested too deeply to read) or that is not UTF-8 is left
    out and counted, like a line that is not JSON, the last line included; a lone surrogate in a
    record is shown as U+FFFD; a byte-order mark is ignored; a dangling link or a permission error
    in place of the log is said to be unreadable, and the cause is logged on the server. The page
    answers 200 at each role."""
    client, ws, *_ = site
    ws.audit("approved", stage="design")
    ws.audit_log.write_bytes(b"\xef\xbb\xbf" + ws.audit_log.read_bytes())
    with ws.audit_log.open("ab") as f:
        f.write(b'{"ts": 5, "event": "int time"}\n')
    login(client, name)
    r = client.get("/p/demo/audit")
    assert r.status_code == 200
    assert ">1 line of the activity log could not be read and is not shown.</div>" in r.text
    with ws.audit_log.open("ab") as f:
        f.write(b'{"event": "no time"}\n')
        f.write(b'{"ts": null, "event": "null time"}\n')
        f.write(b'{"ts": "2026-12-15T00:00:00+00:00", "event": 5}\n')
        f.write(b'{"ts": "2026-12-15T00:00:00+00:00", "no": "event"}\n')
        f.write(b'{"ts": "2026-12-15T00:00:00+00:00", "event": "bad bytes \xff"}\n')
        f.write(b'{"event": "deep", "x": ' + b"[" * 5000 + b"]" * 5000 + b"}\n")
        f.write(b'{"ts": "2026-12-15T00:00:00+00:00", "event": "half \\ud800 pair", "by": "x\\udc00"}\n')
        f.write(b'{"ts": "2026-12-15T00:00:00+00:00", "event": "still being wri')
    r = client.get("/p/demo/audit")
    assert r.status_code == 200
    assert ">8 lines of the activity log could not be read and are not shown.</div>" in r.text
    assert "half � pair" in r.text and "approved" in r.text
    ws.audit_log.unlink()
    ws.audit_log.symlink_to(ws.root / "no-such-log.jsonl")
    r = client.get("/p/demo/audit")
    assert r.status_code == 200 and "The activity log could not be read" in r.text
    assert "audit.jsonl could not be read: a link to nothing" in caplog.text
    ws.audit_log.unlink()
    ws.audit("approved", stage="design")
    _deny_reading(monkeypatch, "audit.jsonl")
    r = client.get("/p/demo/audit")
    assert r.status_code == 200 and "The activity log could not be read" in r.text
    assert "Permission denied" not in r.text and str(ws.root) not in r.text
    assert "audit.jsonl could not be read: PermissionError" in caplog.text


def test_an_activity_log_removed_while_it_is_read_is_shown_as_missing(site, monkeypatch, caplog):
    """A log removed between the page's check and its read is shown as a missing log is, with no
    events and no notice, and nothing is logged; a read that reports the log missing while it is
    still there is said to be unreadable, and the cause is logged."""
    import pathlib

    client, ws, *_ = site
    ws.audit("approved", stage="design")
    real = pathlib.Path.read_bytes

    def removed_while_read(self, *a, **k):
        if self.name == "audit.jsonl":
            self.unlink()
        return real(self, *a, **k)

    monkeypatch.setattr(pathlib.Path, "read_bytes", removed_while_read)
    login(client, "rita")
    r = client.get("/p/demo/audit")
    assert r.status_code == 200 and "No events yet." in r.text and not ws.audit_log.exists()
    assert "could not be read" not in r.text and "could not be read" not in caplog.text
    ws.audit("approved", stage="design")

    def missing_but_there(self, *a, **k):
        if self.name == "audit.jsonl":
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return real(self, *a, **k)

    monkeypatch.setattr(pathlib.Path, "read_bytes", missing_but_there)
    r = client.get("/p/demo/audit")
    assert r.status_code == 200 and "The activity log could not be read" in r.text
    assert "audit.jsonl could not be read: FileNotFoundError" in caplog.text
    target = ws.root / "elsewhere.jsonl"
    ws.audit_log.rename(target)
    ws.audit_log.symlink_to(target)
    caplog.clear()
    r = client.get("/p/demo/audit")  # a link to a file that is there: not called a link to nothing
    assert "The activity log could not be read" in r.text and "a link to nothing" not in caplog.text
    assert "audit.jsonl could not be read: FileNotFoundError" in caplog.text

    from omop_agent.web import app as web_app

    class _Os:
        path = web_app.os.path

        def __getattr__(self, attr):
            return getattr(web_app.os, attr)

        @staticmethod
        def lstat(path, *args, **kwargs):
            if Path(path).name == "audit.jsonl":
                raise PermissionError(13, "Permission denied", str(path))
            return web_app.os.lstat(path, *args, **kwargs)

    monkeypatch.setattr(web_app, "os", _Os())
    r = client.get("/p/demo/audit")  # whether the log is still there cannot be told: said unreadable
    assert r.status_code == 200 and "The activity log could not be read" in r.text
    assert "audit.jsonl could not be read: PermissionError" in caplog.text


@pytest.mark.parametrize("name", ["vera", "rita"])
def test_the_spec_page_counts_entries_it_cannot_show(site, name, monkeypatch, caplog):
    """An entry of ``repairs.json`` or ``design_issues.json`` that is not a valid edit or check (not
    an object, a field of the wrong type) is counted on the page; reviewers see nothing of one that
    is not an object and see an object's fields as written, as before; viewers see nothing of an
    invalid check, and an invalid edit is a row marked not applied with no text; a file nested too
    deeply to read is named; a lone surrogate is shown as U+FFFD; a file that is not UTF-8, a
    dangling link or a permission error is named as unreadable. The page answers 200 at each role
    and shows no error text or server path."""
    from omop_agent.models import RepairAction

    client, ws, *_ = site
    login(client, name)
    kept = RepairAction(iteration=1, target_table="person", change="kept change", rationale="r", trigger="t")
    ws.repairs_json.write_text(json.dumps(
        ["SENT-X", 7, None, {"iteration": "two", "change": "SENT-Y"}, kept.model_dump()]
    ).replace("kept change", "kept \\ud800 change"))
    issues = ws.root / "design_issues.json"
    issues.write_text('["SENT-Z", {"severity": "SENT-SEV", "message": "m2"},'
                      ' {"severity": "error", "target_table": "t\\ud800", "message": "m"}]')
    page = client.get("/p/demo/spec")
    assert page.status_code == 200
    assert "4 entries of repairs.json are not valid" in page.text
    assert "2 entries of design_issues.json are not valid" in page.text
    assert ("SENT-SEV" in page.text) == (name == "rita")  # viewers see nothing of an invalid check
    assert "SENT-X" not in page.text and "SENT-Z" not in page.text
    assert ("SENT-Y" in page.text) == (name == "rita")
    if name == "rita":
        assert "kept � change" in page.text
    ws.repairs_json.write_text("[" * 50000 + "]" * 50000)  # too deep for json.loads on every version
    page = client.get("/p/demo/spec")
    assert page.status_code == 200
    assert ">repairs.json could not be read (not valid JSON); it is not shown here.</div>" in page.text
    assert "repairs.json could not be read: not valid JSON" in caplog.text
    ws.repairs_json.write_bytes(b'[{"change": "\xff"}]')
    page = client.get("/p/demo/spec").text
    assert ">repairs.json could not be read (not valid UTF-8); it is not shown here.</div>" in page
    issues.unlink()
    issues.symlink_to(ws.root / "no-such-issues.json")
    assert "design_issues.json could not be read (not a readable file)" in client.get("/p/demo/spec").text
    ws.repairs_json.write_text("[]")
    import pathlib

    real_read_text = pathlib.Path.read_text

    def missing_but_there(self, *a, **k):
        if self.name == "repairs.json":
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return real_read_text(self, *a, **k)

    monkeypatch.setattr(pathlib.Path, "read_text", missing_but_there)
    page = client.get("/p/demo/spec")  # reported missing while it is there: named, not hidden
    assert page.status_code == 200 and "repairs.json could not be read (not a readable file)" in page.text
    assert "repairs.json could not be read: FileNotFoundError" in caplog.text
    monkeypatch.setattr(pathlib.Path, "read_text", real_read_text)
    _deny_reading(monkeypatch, "repairs.json")
    page = client.get("/p/demo/spec")
    assert page.status_code == 200 and "repairs.json could not be read (not a readable file)" in page.text
    assert "Permission denied" not in page.text and str(ws.root) not in page.text
    assert "repairs.json could not be read: PermissionError" in caplog.text
    assert "design_issues.json could not be read: a link to nothing" in caplog.text
    assert "repairs.json could not be read: not valid UTF-8" in caplog.text


@pytest.mark.parametrize("name", ["vera", "rita"])
def test_the_spec_page_answers_when_an_entry_is_nested_too_deeply(site, name, monkeypatch):
    """An entry of ``repairs.json`` nested too deeply for the page's surrogate check is counted as
    not valid, and the page still answers 200. ``json.loads`` is replaced here for that file, so
    the nesting reaches the page whatever depth this Python version's parser accepts."""
    from omop_agent.models import RepairAction
    from omop_agent.web import app as web_app

    deep: list = []
    for _ in range(5000):
        deep = [deep]
    kept = RepairAction(iteration=1, target_table="person", change="kept change", rationale="r", trigger="t")

    class _Json:
        def __getattr__(self, attr):
            return getattr(json, attr)

        @staticmethod
        def loads(text, *args, **kwargs):
            if "DEEP-SENTINEL" in text:
                return [{"change": deep}, kept.model_dump()]
            return json.loads(text, *args, **kwargs)

    monkeypatch.setattr(web_app, "json", _Json())
    client, ws, *_ = site
    ws.repairs_json.write_text('{"DEEP-SENTINEL": 1}')  # not a list unless the replacement is used
    login(client, name)
    page = client.get("/p/demo/spec")
    assert page.status_code == 200
    assert "1 entry of repairs.json is not valid" in page.text
    assert ("kept change" in page.text) == (name == "rita")


def test_an_entry_nested_too_deeply_to_go_through_is_counted_and_not_shown():
    """An item of a work/ JSON list nested too deeply for the page's surrogate check (built here
    in Python, so it does not depend on how deep ``json.loads`` goes on this version) becomes None,
    which is counted as not valid and is not a row."""
    from omop_agent.models import RepairAction
    from omop_agent.web.app import _entries, _readable

    deep: list = []
    for _ in range(5000):
        deep = [deep]
    kept = RepairAction(iteration=1, target_table="person", change="c \ud800", rationale="r", trigger="t").model_dump()
    items = [_readable(x) for x in ({"change": deep}, kept)]
    assert items[0] is None and items[1]["change"] == "c \ufffd"
    problems: list[str] = []
    assert _entries(items, RepairAction, "repairs.json", problems) == [items[1]]
    assert problems == ["1 entry of repairs.json is not valid (edited by hand?)."]


def test_spec_page_shows_key_sources_and_dedup_order(site):
    from omop_agent.models import ETLSpec, FieldMapping, TableMapping

    client, ws, *_ = site
    login(client, "rita")
    spec = ETLSpec.model_validate(yaml.safe_load(ws.spec_yaml.read_text()))
    spec.mapping_for("death").dedup_order = "x.dod::date DESC"
    spec.table_mappings.append(TableMapping(
        target_table="person", source={"table": "emr_patients", "alias": "e"}, fields=[
            FieldMapping(target_field="person_id", kind="person_id", expression="'EMR:' || e.patient_no")]))
    ws.save_yaml(ws.spec_yaml, spec)
    page = client.get("/p/demo/spec").text
    assert "also <code>emr_patients</code> keyed by <code>&#39;EMR:&#39; || e.patient_no</code>" in page
    assert "one row per key, the best row first by <code>x.dod::date DESC</code>" in page
    # the build's merge of observation periods
    assert ("ends open ones (no end date) at the source release date (cdm_source.source_release_date, configured or "
            "derived from the exit dates) or at death") in page
    # what the build does with every spec: one row per key, periods, routing, eras
    assert "<dt>One row per key</dt><dd>person and death keep one row per person" in page
    assert "<dt>Routing by domain</dt><dd>after loading" in page


def test_spec_page_lists_every_table_the_build_fills(site):
    client, ws, *_ = site
    login(client, "rita")
    page = client.get("/p/demo/spec").text
    filled = page.split("<dt>CDM tables filled</dt><dd>")[1].split("</dd>")[0]
    assert filled.startswith("person, observation_period, visit_occurrence")
    assert "also by the build: condition_era, drug_era, cdm_source" in filled
    assert "records moved by domain can also go to: procedure_occurrence, device_exposure, observation" in filled


def test_spec_diff_leaves_out_the_new_fields_at_their_default(site):
    """A spec approved before route_by_domain, derive_eras and dedup_order existed gains those lines
    the first time this version saves it; the diff shows the edit, not them."""
    from omop_agent.models import ETLSpec

    client, ws, *_ = site
    login(client, "rita")
    old = ws.spec_yaml.read_text()
    assert "route_by_domain" not in old and "dedup_order" not in old  # an older spec
    record_approval(ws, "design", "rita")
    spec = ETLSpec.model_validate(yaml.safe_load(old))
    spec.table_mappings[0].rationale = "edited by repair"
    ws.save_yaml(ws.spec_yaml, spec)
    assert "route_by_domain: true" in ws.spec_yaml.read_text()
    page = client.get("/p/demo/spec").text
    assert "changed since approval" in page and "edited by repair" in page
    diff = page.split('<pre class="diff"')[1].split(">", 1)[1].split("</pre>")[0]
    assert "edited by repair" in diff
    assert "route_by_domain" not in diff and "derive_eras" not in diff and "dedup_order: null" not in diff


def test_a_passed_run_says_what_failed_without_failing_it(site, monkeypatch):
    """A route or era step that failed without failing the build is named in the run's message."""
    from datetime import datetime, timezone

    from omop_agent.models import DQReport, ETLRunResult, TableLoadResult
    from omop_agent.pipeline import Pipeline
    from omop_agent.web import projects, worker
    from omop_agent.web.jobs import Job

    _, ws, *_ = site
    now = datetime.now(timezone.utc)
    cfg_path = ws.root.parent / "omop_agent.yaml"
    ws.save_json(ws.etl_run_json, ETLRunResult(started_at=now, steps=[
        TableLoadResult(target_table="measurement", step="11_route_prepare", kind="route", blocking=False,
                        error="boom in route_prepare")]))
    monkeypatch.setattr(Pipeline, "run_all", lambda self, **kw: DQReport(run_at=now, results=[], passed=True))
    monkeypatch.setattr(projects, "schema_conflicts_for", lambda *a: [])
    store = JobStore(ws)
    job = Job(id="20261008T064045-700b39", kind="continue", by="olive", config_path=str(cfg_path), created_at=now)
    worker._run(job, load_config(cfg_path), ws, store)
    assert job.status == "passed" and job.message.startswith("The CDM passed the data-quality gate.")
    assert ("11_route_prepare failed without failing the build: no records were moved to the table of their "
            "concept's domain") in job.message


@pytest.mark.postgres
def test_a_run_stopped_by_a_lock_wait_says_so(site, monkeypatch):
    """A lock_timeout from the role or the server ends the run with the server's hint, not
    with the exception's class name."""
    from datetime import datetime, timezone

    from omop_agent.pipeline import Pipeline
    from omop_agent.web import projects, worker
    from omop_agent.web.jobs import Job

    _, ws, *_ = site
    cfg_path = ws.root.parent / "omop_agent.yaml"

    from conftest import SQL_LITERAL, real_lock_wait

    error = real_lock_wait()

    def wait(self, **kw):
        raise error

    monkeypatch.setattr(Pipeline, "run_all", wait)
    monkeypatch.setattr(projects, "schema_conflicts_for", lambda *a: [])
    store = JobStore(ws)
    job = Job(id="20261208T064045-700b39", kind="continue", by="olive", config_path=str(cfg_path),
              created_at=datetime.now(timezone.utc))
    worker._run(job, load_config(cfg_path), ws, store)
    assert job.status == "failed" and "lock_timeout" in job.message, job.message
    assert "not a problem of the ETL spec" in job.message and not job.message.startswith("LockNotAvailable")
    assert "canceling statement due to lock timeout" in job.message
    assert SQL_LITERAL not in job.message and "LINE" not in job.message  # viewers see job messages


@pytest.mark.postgres
def test_a_run_stopped_by_a_database_error_keeps_the_sql_out(site, monkeypatch):
    """Any database error that ends a run is shown to the project's viewers without the statement
    excerpt it carries (LINE/QUERY/CONTEXT), which can hold the literals of the SQL."""
    from datetime import datetime, timezone

    from omop_agent.pipeline import Pipeline
    from omop_agent.web import projects, worker
    from omop_agent.web.jobs import Job
    from conftest import SQL_LITERAL, real_sql_error

    _, ws, *_ = site
    cfg_path = ws.root.parent / "omop_agent.yaml"
    error = real_sql_error()

    def fail(self, **kw):
        raise error

    monkeypatch.setattr(Pipeline, "run_all", fail)
    monkeypatch.setattr(projects, "schema_conflicts_for", lambda *a: [])
    store = JobStore(ws)
    job = Job(id="20261208T064046-700b3a", kind="continue", by="olive", config_path=str(cfg_path),
              created_at=datetime.now(timezone.utc))
    worker._run(job, load_config(cfg_path), ws, store)
    assert job.status == "failed" and "no_such_column" in job.message, job.message
    assert SQL_LITERAL not in job.message and "LINE" not in job.message


@pytest.mark.postgres
@pytest.mark.parametrize("chained", [False, True])
def test_a_failed_run_keeps_the_sql_out_of_the_job_log(site, monkeypatch, capsys, chained):
    """The worker's stdout and stderr are the job log, which every viewer of the project reads on the
    run page: the traceback printed there keeps its frames but replaces each database error's str()
    (which carries the statement excerpt with the SQL's literals) with short_error, also for a
    database error that is only the cause or context of the exception that ended the run."""
    from datetime import datetime, timezone

    from omop_agent.pipeline import Pipeline
    from omop_agent.web import projects, worker
    from omop_agent.web.jobs import Job
    from conftest import SQL_LITERAL, real_sql_error

    _, ws, *_ = site
    cfg_path = ws.root.parent / "omop_agent.yaml"
    error = real_sql_error()
    assert SQL_LITERAL in str(error)

    def fail_in_run_all(self, **kw):
        if not chained:
            raise error
        try:
            raise error
        except Exception:
            raise RuntimeError("the build failed")  # noqa: B904 - an implicit context, as in real code

    monkeypatch.setattr(Pipeline, "run_all", fail_in_run_all)
    monkeypatch.setattr(projects, "schema_conflicts_for", lambda *a: [])
    job = Job(id="20261208T064046-700b3b", kind="continue", by="olive", config_path=str(cfg_path),
              created_at=datetime.now(timezone.utc))
    capsys.readouterr()
    worker._run(job, load_config(cfg_path), ws, JobStore(ws))
    log = "".join(capsys.readouterr())
    assert SQL_LITERAL not in log and "LINE 1" not in log, log
    assert "fail_in_run_all" in log and "no_such_column" in log, log  # still enough to find the cause
    if chained:
        assert "RuntimeError: the build failed" in log, log


def test_a_yaml_error_in_the_configuration_does_not_quote_its_lines(tmp_path):
    """A YAML syntax error quotes the offending line, which can hold the database password; the
    message names the line and column instead. It is shown to every account on the home and project
    pages, in a run's message and in the command line's output."""
    d = _write_project(tmp_path / "projects", db_url="postgresql://etl:pw-SECRET-123@db.example:5432/omop")
    cfg = d / "omop_agent.yaml"
    cfg.write_text(cfg.read_text().replace('omop"\n', 'omop" x: [\n'))
    with pytest.raises(ValueError) as exc:
        load_config(cfg)
    assert "pw-SECRET" not in str(exc.value) and "line 5" in str(exc.value), str(exc.value)
    assert exc.value.__cause__ is None and exc.value.__suppress_context__  # not printed in a traceback
    UserStore(tmp_path / "data").add("vera", PASSWORDS["vera"], "viewer")
    client = TestClient(create_app(tmp_path / "projects", tmp_path / "data", secret_key="Zq7" + "abcdefghij" * 4))
    login(client, "vera")
    for path in ("/", "/p/demo"):
        r = client.get(path)
        assert r.status_code == 200 and "pw-SECRET" not in r.text and "line 5" in r.text, (path, r.text)


def test_report_is_served_with_a_strict_policy(site):
    from omop_agent.report.inspection import RULE_MARK

    client, ws, *_ = site
    login(client, "rita")
    assert client.get("/p/demo/report").status_code == 404
    ws.report_html.write_text("<html><body>report</body></html>")
    (ws.root / "report.shareable.html").write_text(f"<html><head>{RULE_MARK}</head><body>shareable</body></html>")
    r = client.get("/p/demo/report")
    assert r.status_code == 200 and r.headers["content-security-policy"] == REPORT_CSP
    client.cookies.clear()
    login(client, "vera")  # viewers get the shareable copy, under the same policy
    r = client.get("/p/demo/report")
    assert r.status_code == 200 and "shareable" in r.text and r.headers["content-security-policy"] == REPORT_CSP


# ---- runs ----------------------------------------------------------------------------


def _wait(store: JobStore, job_id: str, timeout: float = 60) -> str:
    t0 = time.time()
    while time.time() - t0 < timeout:
        status = store.status(store.get(job_id))
        if status not in ("queued", "running"):
            return status
        time.sleep(0.3)
    raise TimeoutError(job_id)


def test_a_run_started_from_the_app_reports_its_failure(site):
    client, ws, *_ = site
    login(client, "olive")
    token = _csrf(client, "/p/demo")
    r = client.post("/p/demo/runs", data={"csrf_token": token, "kind": "fresh"}, follow_redirects=False)
    assert "confirmation box" in client.get(r.headers["location"]).text  # destructive kinds need a tick

    r = client.post("/p/demo/runs", data={"csrf_token": token, "kind": "continue"}, follow_redirects=False)
    job_id = r.headers["location"].rsplit("/", 1)[-1]
    store = JobStore(ws)
    assert _wait(store, job_id) == "failed"  # the database in this project does not exist
    job = store.get(job_id)
    assert job.by == "olive" and job.message
    page = client.get(f"/p/demo/runs/{job_id}").text
    assert "failed" in page and "Run " in page
    assert {"web_run_started", "web_run_finished"} <= {e["event"] for e in ws.read_audit()}


def test_one_run_at_a_time(site):
    _, ws, *_ = site
    store = JobStore(ws)
    cfg = ws.root.parent / "omop_agent.yaml"
    job = store.start("continue", "olive", cfg, command=["python3", "-c", "import time; time.sleep(30)"])
    try:
        with pytest.raises(JobBusy):
            store.start("continue", "olive", cfg)
        assert store.active().id == job.id
        assert store.get("../../etc/passwd") is None
    finally:
        os.killpg(job.pid, signal.SIGTERM)


# ---- the whole review cycle on PostgreSQL --------------------------------------------


def _drop(prefix: str) -> None:
    conn = connect(DB_URL, autocommit=True)  # type: ignore[arg-type]
    for s in ("cdm", "vocab", "src", "etl", "results"):
        execute(conn, f"DROP SCHEMA IF EXISTS {qi(f'{prefix}_{s}')} CASCADE")
    conn.close()


@pytest.mark.postgres
def test_review_cycle_with_recorded_approvals(tmp_path):
    from omop_agent.demo import create_demo_project
    from omop_agent.web.jobs import Job
    from omop_agent.web.worker import run_job
    from omop_agent.workspace import utcnow

    prefix = f"t{uuid.uuid4().hex[:8]}web"
    projects, data = tmp_path / "projects", tmp_path / "data"
    cfg_path = create_demo_project(projects / "demo", DB_URL, provider="replay", schema_prefix=prefix)  # type: ignore[arg-type]
    try:
        ws = Workspace(load_config(cfg_path).workdir)
        store = JobStore(ws)

        def run(kind: str = "continue") -> Job:
            job = Job(id=f"{utcnow():%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}", kind=kind, by="olive",
                      config_path=str(cfg_path), created_at=utcnow())
            store.save(job)
            return run_job(store.path(job.id))

        first = run()
        assert (first.status, first.stage) == ("waiting_review", "design")
        record_approval(ws, "design", "rita")
        second = run()
        assert (second.status, second.stage) == ("waiting_review", "vocab_map")

        users = UserStore(data)
        users.add("rita", PASSWORDS["rita"], "reviewer")
        client = TestClient(create_app(projects, data, secret_key="Yw3" + "klmnopqrst" * 4))
        login(client, "rita")
        # a concept the domain check rejects (a Unit concept for a lab code) is FLAGGED with the concept
        # the term had, never the rejected id under that concept's labels; approving it is refused
        from omop_agent.db import Schemas
        from omop_agent.vocab.review import update_review_row

        before = next(x for x in import_review(ws) if x.source_vocabulary_id == "SRC_LAB" and x.source_code == "HB")
        update_review_row(ws, "SRC_LAB", "HB", {"target_concept_id": "2000005001"})

        def checked():  # the decision as the app sees it: imported with the vocabulary database
            vconn = connect(DB_URL)  # type: ignore[arg-type]
            try:
                return next(x for x in import_review(ws, vconn, Schemas.from_config(load_config(cfg_path).target))
                            if x.source_vocabulary_id == "SRC_LAB" and x.source_code == "HB")
            finally:
                vconn.close()

        d = checked()
        assert (d.status, d.target_concept_id, d.target_concept_name) == (
            "FLAGGED", before.target_concept_id, before.target_concept_name)
        assert "target_concept_id 2000005001 rejected" in d.rationale and "domain Unit" in d.rationale
        r = client.post("/p/demo/mappings/decide", data={
            "csrf_token": _csrf(client, "/p/demo/mappings"), "vocab_id": "SRC_LAB", "code": "HB", "action": "approve",
            "concept_id": "2000005001", "expected_target": str(d.target_concept_id), "expected_status": d.status,
        }, follow_redirects=False)
        page = client.get(r.headers["location"]).text
        assert "Not saved" in page and "domain Unit" in page
        assert checked().status == "FLAGGED"
        anchor = term_anchor(d.source_vocabulary_id, d.source_code)
        page = client.get(f"/p/demo/mappings?filter=all&vocab=SRC_LAB&term={anchor}&q=hemoglobin").text
        assert "Hemoglobin" in page  # the vocabulary search works against the database
        r = client.post("/p/demo/mappings/decide", data={
            "csrf_token": _csrf(client, "/p/demo/mappings"), "vocab_id": "SRC_LAB", "code": "HB", "action": "approve",
            "concept_id": "2000004001", "expected_target": str(d.target_concept_id), "expected_status": d.status,
        }, follow_redirects=False)
        assert "approved" in client.get(r.headers["location"]).text
        page = client.get("/p/demo/mappings").text
        digest = re.search(r'name="expected_digest" value="([^"]+)"', page).group(1)
        client.post("/p/demo/mappings/approve", data={"csrf_token": _csrf(client, "/p/demo/mappings"), "expected_digest": digest})
        assert gate_state(ws, "vocab_map").current

        third = run()
        assert third.status == "passed", third.message
        hb = next(x for x in import_review(ws) if x.source_code == "HB")
        assert (hb.status, hb.reviewed_by) == ("APPROVED", "rita")
        assert client.get("/p/demo/report").status_code == 200
    finally:
        _drop(prefix)


# ---- broken specs, shared schemas, other runs, sign-in limits -------------------------


def test_a_broken_spec_file_does_not_break_the_pages(site):
    client, ws, *_ = site
    record_approval(ws, "design", "rita")
    ws.spec_yaml.write_text("table_mappings: [unclosed\n  - : :")
    login(client, "vera")
    assert client.get("/").status_code == 200
    assert client.get("/p/demo").status_code == 200
    page = client.get("/p/demo/spec")
    assert page.status_code == 200 and "has errors" in page.text and "changed since approval" in page.text


def test_projects_sharing_schemas_are_flagged_and_not_run(site, tmp_path):
    from omop_agent.web.projects import schema_conflicts_for

    client, ws, *_ = site
    projects = ws.root.parent.parent
    other = _write_project(projects, "other")  # same URL and the same schema names as "demo"
    third = _write_project(projects, "third", prefix="third")
    cfg = load_config(projects / "demo" / "omop_agent.yaml")
    assert schema_conflicts_for(projects / "demo", cfg) == ["other: t_cdm, t_etl, t_results, t_src"]
    assert schema_conflicts_for(third, load_config(third / "omop_agent.yaml")) == []
    login(client, "olive")
    assert "shares database schemas with another project" in client.get("/p/demo").text
    token = _csrf(client, "/p/demo")
    r = client.post("/p/demo/runs", data={"csrf_token": token, "kind": "continue"}, follow_redirects=False)
    job_id = r.headers["location"].rsplit("/", 1)[-1]
    store = JobStore(ws)
    assert _wait(store, job_id) == "failed"
    assert "another project uses" in store.get(job_id).message
    assert other.exists()


def test_mapping_edits_wait_for_a_run_started_elsewhere(site):
    from omop_agent.runlock import run_lock

    client, ws, *_ = site
    login(client, "rita")
    with run_lock(ws, "command line, pid 1"):
        assert "A run started outside this app is in progress" in client.get("/p/demo").text
        assert "edits are paused" in client.get("/p/demo/mappings").text
        r = _decide(client, ws, "TLD (TDF/3TC/DTG)", "reject")
        assert "Mapping edits are paused" in client.get(r.headers["location"]).text
    assert next(d for d in import_review(ws) if d.source_code.startswith("TLD")).status == "UNCHECKED"
    _decide(client, ws, "TLD (TDF/3TC/DTG)", "reject")
    assert next(d for d in import_review(ws) if d.source_code.startswith("TLD")).status == "REJECTED"


def test_command_line_stages_refuse_to_run_during_another_run(site):
    from typer.testing import CliRunner

    from omop_agent.cli import app as cli
    from omop_agent.runlock import run_lock

    _, ws, *_ = site
    cfg = str(ws.root.parent / "omop_agent.yaml")
    with run_lock(ws, "web run 20261001T000000-abcdef"):
        result = CliRunner().invoke(cli, ["map", "-c", cfg])
    assert result.exit_code == 3 and "another run of this project is in progress" in result.output


def test_sign_in_input_is_bounded_and_the_log_is_private(site):
    client, _, users, data = site
    r = login(client, "x" * 100_000, "whatever-password")
    assert r.status_code == 401
    log = (data / "access.jsonl").read_text()
    assert "xxxxxxxxxx" not in log and "(not a user name)" in log
    assert oct((data / "access.jsonl").stat().st_mode & 0o777) == "0o600"
    assert login(client, "olive", "p" * 5000).status_code == 401


def test_signing_out_ends_the_users_other_sessions(site):
    client, _, users, data = site
    other = TestClient(client.app)
    login(client, "rita")
    login(other, "rita")
    assert other.get("/", follow_redirects=False).status_code == 200
    client.post("/logout", data={"csrf_token": _csrf(client, "/")})
    assert other.get("/", follow_redirects=False).status_code == 303


def test_one_persons_typos_do_not_lock_others_out():
    from omop_agent.web.security import LoginThrottle

    t = LoginThrottle()
    for _ in range(5):
        t.failure(*t.keys("rita", "10.0.0.5"))
    assert t.blocked(*t.keys("rita", "10.0.0.5"))
    assert not t.blocked(*t.keys("rita", "10.0.0.9"))  # rita from her own machine
    assert not t.blocked(*t.keys("olive", "10.0.0.5"))  # others on the shared machine
    for i in range(30):
        t.failure(*t.keys(f"user{i}", "10.0.0.66"))
    assert t.blocked(*t.keys("olive", "10.0.0.66"))  # one machine trying many accounts


def test_worker_waits_briefly_for_the_run_lock(site):
    import threading

    from omop_agent.runlock import run_lock
    from omop_agent.web.jobs import Job
    from omop_agent.web.worker import run_job
    from omop_agent.workspace import utcnow

    _, ws, *_ = site
    store = JobStore(ws)
    job = Job(id=f"{utcnow():%Y%m%dT%H%M%S}-abc123", kind="continue", by="olive",
              config_path=str(ws.root.parent / "omop_agent.yaml"), created_at=utcnow())
    store.save(job)
    held, release = threading.Event(), threading.Event()

    def hold():
        with run_lock(ws, "someone checking"):
            held.set()
            release.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    held.wait(5)
    threading.Timer(1.0, release.set).start()
    done = run_job(store.path(job.id))
    t.join()
    assert "Another run" not in done.message  # it waited, then ran (and failed on the missing database)


def test_config_errors_do_not_echo_secrets(tmp_path, monkeypatch):
    from omop_agent.web.projects import list_projects

    monkeypatch.setenv("SECRET_URL", "postgresql://omop:Sup3rS3cret@db/omop")
    d = tmp_path / "p" / "bad"
    d.mkdir(parents=True)
    (d / "omop_agent.yaml").write_text("name: bad\ntarget: {url: ${SECRET_URL}, cdm_schema: [not, a, name]}\n")
    [proj] = list_projects(tmp_path / "p")
    assert proj.error and "Sup3rS3cret" not in proj.error


@pytest.mark.parametrize("content", [b"", b"  \n", b"Zq7shortkey\n", b"k" * 31 + b"\n", b"\xffZq7" + b"k" * 40,
                                     b"\x00" * 65, b"\x01\x02" * 16 + b"\n", "\ufeff".encode() + b"k" * 31,
                                     b"k" * 31 + "\u200b".encode(), b"k" * 20 + b"\x00" + b"k" * 20,
                                     "Zq7\u00e9".encode() + b"k" * 40])
def test_a_session_key_file_that_is_short_or_not_text_is_refused_and_kept(tmp_path, content):
    from omop_agent.web.security import SecretKeyError, load_secret_key

    path = tmp_path / "secret_key"
    path.write_bytes(content)
    with pytest.raises(SecretKeyError) as err:
        load_secret_key(tmp_path)
    message = str(err.value)
    assert str(path) in message and "32" in message and "signs everyone out" in message
    assert "Zq7" not in message and "kkkk" not in message and "0xff" not in message
    assert path.read_bytes() == content  # never regenerated: a new key would sign everyone out


@pytest.mark.parametrize("target", ["missing", "loop"])
def test_a_session_key_link_to_nothing_is_refused_and_kept(tmp_path, target):
    from omop_agent.web.security import SecretKeyError, load_secret_key

    path = tmp_path / "secret_key"
    path.symlink_to(tmp_path / "mounted" / "key" if target == "missing" else path)
    with pytest.raises(SecretKeyError) as err:
        load_secret_key(tmp_path)
    assert str(path) in str(err.value)
    assert path.is_symlink()


def test_a_session_key_link_to_a_key_file_is_used(tmp_path):
    from omop_agent.web.security import load_secret_key

    (tmp_path / "mounted").mkdir()
    (tmp_path / "mounted" / "key").write_text("Mq9" + "abcdefghij" * 4 + "\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "secret_key").symlink_to(tmp_path / "mounted" / "key")
    assert load_secret_key(tmp_path / "data") == "Mq9" + "abcdefghij" * 4


def test_a_session_key_that_is_a_directory_or_a_pipe_is_refused_without_waiting(tmp_path):
    import threading

    from omop_agent.web.security import SecretKeyError, load_secret_key

    for kind in ("directory", "pipe"):
        data = tmp_path / kind
        data.mkdir()
        path = data / "secret_key"
        path.mkdir() if kind == "directory" else os.mkfifo(path)
        caught: list[BaseException] = []

        def load(data=data, caught=caught):
            try:
                load_secret_key(data)
            except BaseException as e:  # noqa: BLE001 - the test inspects what was raised
                caught.append(e)

        worker = threading.Thread(target=load, daemon=True)
        worker.start()
        worker.join(5)
        if worker.is_alive():  # unblock the reader, then fail
            with open(path, "w"):
                pass
            pytest.fail(f"reading a {kind} blocked")
        assert len(caught) == 1 and type(caught[0]) is SecretKeyError and str(path) in str(caught[0])


def test_a_session_key_file_that_cannot_be_read_is_refused_with_why(tmp_path, monkeypatch):
    from omop_agent.web.security import SecretKeyError, load_secret_key

    (tmp_path / "secret_key").write_text("Zq7" + "k" * 40 + "\n")

    def refuse(self):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "read_bytes", refuse)
    with pytest.raises(SecretKeyError) as err:
        load_secret_key(tmp_path)
    assert "Permission denied" in str(err.value) and "Zq7" not in str(err.value)


def test_a_session_key_that_cannot_be_created_is_refused_with_why(tmp_path):
    from omop_agent.web.security import SecretKeyError, load_secret_key

    (tmp_path / "data").write_text("a file where the data directory should be\n")
    with pytest.raises(SecretKeyError) as err:
        load_secret_key(tmp_path / "data")
    assert str(tmp_path / "data") in str(err.value)


def test_a_session_key_file_of_32_characters_is_used(tmp_path):
    from omop_agent.web.security import load_secret_key

    (tmp_path / "secret_key").write_text(" " + "abcdefgh" * 4 + "\n")
    assert load_secret_key(tmp_path) == "abcdefgh" * 4


def test_a_missing_session_key_file_is_generated_private(tmp_path):
    from omop_agent.web.security import load_secret_key

    key = load_secret_key(tmp_path / "data")
    path = tmp_path / "data" / "secret_key"
    assert len(key) == 64 and path.read_text() == key + "\n"
    assert path.stat().st_mode & 0o777 == 0o600
    assert load_secret_key(tmp_path / "data") == key


def test_the_session_key_from_the_environment_comes_before_the_file(tmp_path):
    from omop_agent.web.security import SecretKeyError, load_secret_key

    (tmp_path / "secret_key").write_text("short\n")
    assert load_secret_key(tmp_path, "e" * 20 + "abcdefghij" * 2) == "e" * 20 + "abcdefghij" * 2
    with pytest.raises(SecretKeyError) as err:
        load_secret_key(tmp_path, "Zq7" + "e" * 20)
    assert "OMOP_AGENT_WEB_SECRET" in str(err.value) and "Zq7" not in str(err.value)
    with pytest.raises(SecretKeyError):
        load_secret_key(tmp_path, " " * 40)
    (tmp_path / "secret_key").unlink()
    assert len(load_secret_key(tmp_path, "")) == 64  # empty, as the bundle passes it when unset: the file is used


def test_serve_stops_on_a_short_session_key_file_without_echoing_it(tmp_path, monkeypatch):
    import uvicorn
    from typer.testing import CliRunner

    from omop_agent.cli import app as cli_app

    monkeypatch.delenv("OMOP_AGENT_WEB_SECRET", raising=False)
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: pytest.fail("the server started"))
    data = tmp_path / "data"
    data.mkdir()
    (data / "secret_key").write_text("Zq7shortkey\n")
    (tmp_path / "projects").mkdir()
    r = CliRunner().invoke(cli_app, ["serve", "--projects", str(tmp_path / "projects"), "--data-dir", str(data)])
    assert r.exit_code == 1, r.output
    flat = "".join(r.output.split())
    assert str(data / "secret_key") in flat and "32" in flat and "Zq7" not in flat
    assert r.exception is None or isinstance(r.exception, SystemExit)


def test_the_command_line_never_prints_local_values_in_a_traceback():
    """Typer releases that print every frame's locals would print the session key with them."""
    from omop_agent.cli import app as cli_app

    assert cli_app.pretty_exceptions_show_locals is False


def test_reviewer_credit_follows_the_edit(site):
    client, ws, *_ = site
    login(client, "rita")
    _decide(client, ws, "Paracetamol 500mg", "approve")
    first = next(d for d in import_review(ws) if d.source_code == "Paracetamol 500mg")
    export_review(ws, import_review(ws))  # a pipeline run folds the edit into decisions.json
    time.sleep(1.1)
    _decide(client, ws, "Paracetamol 500mg", "flag")
    second = next(d for d in import_review(ws) if d.source_code == "Paracetamol 500mg")
    assert second.reviewed_by == "rita" and second.reviewed_at > first.reviewed_at
    export_review(ws, import_review(ws))
    # A spreadsheet edit that changes the status without a new stamp is not credited to rita.
    path = ws.mappings_dir / "SRC_DRUG.csv"
    with path.open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    for r in rows:
        if r["source_code"] == "Paracetamol 500mg":
            r["status"] = "REJECTED"
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    third = next(d for d in import_review(ws) if d.source_code == "Paracetamol 500mg")
    assert third.status == "REJECTED" and third.reviewed_by is None


def test_a_row_deleted_from_the_csv_can_still_be_reviewed(site):
    client, ws, *_ = site
    path = ws.mappings_dir / "SRC_DRUG.csv"
    lines = path.read_text().splitlines(keepends=True)
    path.write_text("".join(line for line in lines if not line.startswith("UNCHECKED,SRC_DRUG,TLD")))
    login(client, "rita")
    r = _decide(client, ws, "TLD (TDF/3TC/DTG)", "reject")
    assert r.status_code == 303
    assert next(d for d in import_review(ws) if d.source_code.startswith("TLD")).status == "REJECTED"


def test_record_approval_refuses_a_stale_digest(site):
    from omop_agent.approvals import ApprovalConflict, artifact_digest

    _, ws, *_ = site
    digest = artifact_digest(ws, "vocab_map")
    from omop_agent.vocab.review import update_review_row

    update_review_row(ws, "SRC_DRUG", "TLD (TDF/3TC/DTG)", {"status": "FLAGGED"})
    with pytest.raises(ApprovalConflict):
        record_approval(ws, "vocab_map", "rita", expected_digest=digest)
    a = record_approval(ws, "vocab_map", "rita", expected_digest=artifact_digest(ws, "vocab_map"))
    assert gate_state(ws, "vocab_map").current and a.by == "rita"


def test_a_damaged_run_record_does_not_hide_the_run_before_it(site):
    from datetime import datetime, timezone

    client, ws, *_ = site
    login(client, "rita")
    jobs = JobStore(ws)
    jobs.save(Job(id="20260101T000000-aaaaaa", kind="continue", status="passed", by="olive", config_path="x",
                  created_at=datetime(2026, 1, 1, tzinfo=timezone.utc)))
    (jobs.dir / "20260102T000000-bbbbbb.json").write_text("{")
    assert [j.id for j in jobs.list(limit=1)] == ["20260101T000000-aaaaaa"]
    assert "never" not in client.get("/").text


@pytest.mark.parametrize("damage", [b"\xff\xfe\x00", b"{", b"[1, 2]", b'[["a"]]', b'[[1, "a", 1, "x"]]'])
@pytest.mark.parametrize("stage", ["design", "vocab_map"])
def test_a_damaged_copy_of_an_approval_is_named_and_breaks_no_page(site, stage, damage):
    from omop_agent.vocab.review import update_review_row

    client, ws, *_ = site
    login(client, "rita")
    record_approval(ws, stage, "rita")
    ws.spec_yaml.write_text(ws.spec_yaml.read_text().replace("Sex code 9", "Sex code 9 (edited)"))
    update_review_row(ws, "SRC_DRUG", "TLD (TDF/3TC/DTG)", {"status": "FLAGGED"})
    [copy] = (ws.root / "approvals").iterdir()
    copy.write_bytes(damage)
    for page in ("/", "/p/demo", "/p/demo/spec", "/p/demo/mappings"):
        assert client.get(page).status_code == 200, page
    assert not gate_state(ws, stage).current
    if stage == "vocab_map":
        assert "The copy of what was approved (vocab_map.json) cannot be read" in client.get("/p/demo/mappings").text
    elif damage == b"\xff\xfe\x00":  # any other text shows as a change
        assert "The copy of what was approved (design.yaml) cannot be read" in client.get("/p/demo/spec").text


def test_privacy_review_page(site):
    from omop_agent.models import ColumnProfile, SourceProfile, TableProfile, ValueFreq
    from omop_agent.workspace import utcnow

    client, ws, *_ = site
    login(client, "rita")
    assert "Not needed" in client.get("/p/demo/privacy").text  # this project's provider is none
    cfg_path = ws.root.parent / "omop_agent.yaml"
    cfg_path.write_text(cfg_path.read_text().replace(
        "llm: {provider: none}", "llm: {provider: openai_compatible, base_url: 'https://llm.example.org/v1', on_premises: false}"))
    ws.save_json(ws.profile_json, counted(SourceProfile(source_type="csv", generated_at=utcnow(), min_cell_count=5, tables=[
        TableProfile(name="va", n_rows=100, columns=[
            ColumnProfile(name="deceased_name", inferred_type="string", n_rows=100, n_null=0, n_distinct=80,
                          unique=False, is_pii=True, pii_reason="the column name suggests a person's name"),
            ColumnProfile(name="cause", inferred_type="string", n_rows=100, n_null=0, n_distinct=2, unique=False,
                          top_values=[ValueFreq(value="Malaria", count=60)]),
        ])])))
    page = client.get("/p/demo/privacy").text
    assert "deceased_name" in page and "a person&#39;s name" in page and "Malaria" in page
    assert "Check what is sent to the model" in client.get("/p/demo").text
    digest = re.search(r'name="expected_digest" value="([^"]+)"', page).group(1)
    client.post("/p/demo/privacy/approve", data={"csrf_token": _csrf(client, "/p/demo/privacy"),
                                                  "expected_digest": digest, "note": "checked the VA columns"})
    g = gate_state(ws, "privacy")
    assert g.current and g.approval.by == "rita"
    client.cookies.clear()
    login(client, "vera")
    assert "Approve the privacy review" not in client.get("/p/demo/privacy").text
    assert "on_premises" not in page  # declared off premises: nothing to declare
    assert "https://llm.example.org" in page  # where the data goes
    # a local model server not declared on premises: the review applies, and the page says how to declare
    text = cfg_path.read_text()
    cfg_path.write_text(text.replace("llm: {provider: openai_compatible, base_url: 'https://llm.example.org/v1', on_premises: false}",
                                     "llm: {provider: openai_compatible, base_url: 'http://llm:8080/v1'}"))
    page = client.get("/p/demo/privacy").text
    assert "on_premises: true" in page and "deceased_name" in page
    assert "http://llm:8080" in page  # where the data goes
    cfg_path.write_text(text.replace(
        "llm: {provider: openai_compatible, base_url: 'https://llm.example.org/v1', on_premises: false}",
        "llm: {provider: openai_compatible, base_url: 'http://llm:8080/v1', on_premises: true}"))
    page = client.get("/p/demo/privacy").text
    assert "Not needed" in page and "declared on premises" in page


def test_an_account_attacked_from_elsewhere_still_signs_in_from_its_owners_browser(site):
    """Failures from many addresses lock an account for browsers it has never signed in from, not
    for the owner's own browser, which carries a signed device cookie from an earlier sign-in
    (OWASP, "Slow Down Online Guessing Attacks with Device Cookies")."""
    from omop_agent.web.security import DEVICE_COOKIE

    client, *_ = site

    def browser(ip: str) -> TestClient:
        return TestClient(client.app, client=(ip, 50000))

    owner = browser("10.0.0.9")
    assert login(owner, "olive").status_code == 303
    cookie = owner.cookies.get(DEVICE_COOKIE)
    payload = base64.urlsafe_b64decode(cookie.split(".")[0] + "==").decode()
    assert "olive" not in payload  # the account is named by a keyed hash
    owner.post("/logout", data={"csrf_token": _csrf(owner, "/")}, follow_redirects=False)

    for i in range(20):  # someone guessing olive's password from 20 addresses
        assert login(browser(f"203.0.113.{i}"), "olive", "not the password").status_code == 401
    assert login(browser("10.0.0.10"), "olive").status_code == 429  # a browser olive never used
    assert login(owner, "olive").status_code == 303  # olive's own browser

    # a device cookie exempts only the account it was issued for, and only when its signature holds
    shared = browser("10.0.0.11")
    assert login(shared, "rita").status_code == 303
    assert login(shared, "olive").status_code == 429
    forged = browser("10.0.0.12")
    forged.cookies.set(DEVICE_COOKIE, cookie[:-4] + ("AAAA" if not cookie.endswith("AAAA") else "BBBB"))
    assert login(forged, "olive").status_code == 429

    # guessing from a stolen device cookie is limited like guessing from one address
    for _ in range(5):
        assert login(owner, "olive", "not the password").status_code == 401
    assert login(owner, "olive").status_code == 429


def test_a_device_cookie_stops_exempting_a_browser_once_the_password_changes(site):
    """A browser keeps its exemption from the account lock across sign-outs, but not past a password
    change: a cookie copied from a lost or shared browser must not outlive the owner changing the
    password that browser knew."""
    client, _, users, _ = site

    def browser(ip: str) -> TestClient:
        return TestClient(client.app, client=(ip, 50000))

    lost, kept = browser("10.0.0.9"), browser("10.0.0.8")
    assert login(lost, "olive").status_code == 303
    password = "a different long password"
    users.set_password("olive", password)
    assert login(kept, "olive", password).status_code == 303
    kept.post("/logout", data={"csrf_token": _csrf(kept, "/")}, follow_redirects=False)

    for i in range(20):  # someone guessing olive's password from 20 addresses
        assert login(browser(f"203.0.113.{i}"), "olive", "not the password").status_code == 401
    assert login(lost, "olive", password).status_code == 429  # signed in only before the change
    assert login(kept, "olive", password).status_code == 303  # signed in since, then signed out


# ---- what viewers see of a failed run ------------------------------------------------

CANARY = "Zyxquay-0451"  # a record value a failed run's text can quote


def _seed_failed_run(ws: Workspace) -> str:
    """A failed run that left a record value in every place a run leaves text: the stage note, the
    job's message and log, the activity log, the design checks and the full report. Also the values a
    project keeps outside a run: a rare term (its code, name, rationale and the candidates its name
    found), a reviewer's note, a change since the mappings were approved, and the notes of the design
    and privacy approvals. The shareable report is built by the real builder."""
    import json as _json
    from datetime import datetime, timezone

    from omop_agent.models import ColumnProfile, SourceProfile, TableProfile, ValueFreq
    from omop_agent.privacy_review import refresh
    from omop_agent.report.inspection import build_report
    from omop_agent.workspace import utcnow

    ws.mark("build", "failed", error=f'invalid input syntax for type date: "{CANARY}"')
    ws.audit("stage_failed", stage="build", error=f'DETAIL: Failing row contains ({CANARY}, 1990-01-01)')
    ws.audit("web_run_finished", job="20261210T120000-abcdef", status="failed", message=f"DataError: {CANARY}")
    ws.audit("a_future_event", stage="build", whatever=f"free text {CANARY}")
    job = Job(
        id="20261210T120000-abcdef", kind="continue", by="olive", config_path=str(ws.root.parent / "omop_agent.yaml"),
        created_at=datetime(2026, 12, 10, 12, tzinfo=timezone.utc), status="failed",
        message=f'DataError: invalid input syntax for type date: "{CANARY}"',
    )
    store = JobStore(ws)
    store.save(job)
    store.log_path(job.id).write_text(f"▶ build\nTraceback ...\nDataError: {CANARY}\n")
    (ws.root / "design_issues.json").write_text(_json.dumps([{
        "severity": "warning", "target_table": "person", "target_field": None,
        "message": f'concepts unchecked: invalid input syntax for type integer: "{CANARY}"',
    }]))
    ws.audit("etl_run", rows={f"death_{CANARY}": 2})  # an exact small count, and a key holding text
    # the record values a project keeps outside a run's text
    export_review(ws, _decisions())
    record_approval(ws, "vocab_map", "rita")  # then a term seen once is added: a change since approval
    rare = _decisions()
    rare[0] = rare[0].model_copy(update={"review_note": f"same as {CANARY}"})
    rare.append(rare[1].model_copy(update={
        "source_code": CANARY, "source_name": CANARY, "frequency": 1, "people": 1, "rationale": f"{CANARY} looks like a brand",
        "candidates": [_candidate(99, CANARY)],  # the search for the term's own name finds it
    }))
    export_review(ws, rare)
    record_approval(ws, "design", "rita", note=f"checked against {CANARY}")
    cfg_path = ws.root.parent / "omop_agent.yaml"  # a project that sends its profile to a model
    cfg_path.write_text(cfg_path.read_text().replace(
        "llm: {provider: none}", "llm: {provider: openai_compatible, base_url: 'http://127.0.0.1:9/v1', model: m}"))
    ws.save_json(ws.profile_json, counted(SourceProfile(source_type="csv", generated_at=utcnow(), min_cell_count=5, tables=[
        TableProfile(name="drugs", n_rows=400, columns=[ColumnProfile(
            name="drug", inferred_type="string", n_rows=400, n_null=0, n_distinct=2, unique=False,
            top_values=[ValueFreq(value="Paracetamol 500mg", count=398), ValueFreq(value=CANARY, count=2)])])])))
    cfg = load_config(cfg_path)
    refresh(cfg, ws)
    record_approval(ws, "privacy", "rita", note=f"profile checked, {CANARY} is rare")
    ws.report_html.write_text(f"<html><body>full report {CANARY}</body></html>")
    build_report(cfg, ws, shareable=True)
    return job.id


def _pages(client: TestClient, job_id: str) -> dict[str, str]:
    """Every page the app serves on GET, generated from its routes, plus the report's two versions."""
    params = {"pid": "demo", "job_id": job_id}
    out = {}
    for route in client.app.routes:
        if "GET" not in getattr(route, "methods", ()) or route.path in ("/login", "/healthz", "/favicon.ico"):
            continue
        if route.path.startswith(("/static", "/docs", "/redoc", "/openapi")):
            continue
        path = route.path.format(**params)
        out[path] = path
    out["/p/demo/report?version=full"] = "/p/demo/report?version=full"
    out["/p/demo/report?version=shareable"] = "/p/demo/report?version=shareable"
    out["/p/demo/mappings?filter=all"] = "/p/demo/mappings?filter=all"
    out[f"/p/demo/mappings?filter=all&term={term_anchor('SRC_DRUG', CANARY)}"] = ""  # a viewer asking for it
    return out


def test_viewers_see_no_record_value_from_a_failed_run(site):
    """A failed run's text can quote a source value (a database error's message and DETAIL, a log).
    Viewers are outside the circle that sees record values: every page they can open leaves that
    text out. Reviewers and operators, who fix the cause, still see it."""
    client, ws, *_ = site
    job_id = _seed_failed_run(ws)
    pages = _pages(client, job_id)
    assert {"/p/demo", f"/p/demo/runs/{job_id}", "/p/demo/audit", "/p/demo/spec", "/p/demo/report"} <= set(pages)

    login(client, "vera")
    for path in pages:
        r = client.get(path)
        assert r.status_code in (200, 404), (path, r.status_code)
        assert CANARY not in r.text, path
    assert "Shareable version" in client.get("/p/demo/report").text  # viewers get the shareable copy
    run = client.get(f"/p/demo/runs/{job_id}").text
    assert "failed" in run and "reviewer" in run  # the status, and who can see why
    audit = client.get("/p/demo/audit").text
    assert "stage failed" in audit and "build" in audit  # the event and its stage stay
    assert "rows" not in audit.split("etl run", 1)[1].split("</tr>", 1)[0]  # no exact small counts
    mappings = client.get("/p/demo/mappings?filter=all").text
    assert "Paracetamol 500mg" in mappings and "(withheld 1)" in mappings  # the rule of the shareable report
    assert '<span class="n hide-sm">1</span>' not in mappings and '<span class="n hide-sm">withheld</span>' in mappings

    for name in ("rita", "olive"):
        client.cookies.clear()
        login(client, name)
        for path in (f"/p/demo/runs/{job_id}", "/p/demo", "/p/demo/audit", "/p/demo/spec", "/p/demo/report",
                     "/p/demo/mappings?filter=all", "/p/demo/privacy"):
            assert CANARY in client.get(path).text, (name, path)


def test_viewers_are_not_given_a_shareable_report_older_than_the_full_one(site):
    """``report --no-shareable``, or a copy that failed to build, leaves an earlier copy behind: it
    describes another build, so it is not served in place of the current report."""
    client, ws, *_ = site
    old = ws.root / "report.shareable.html"
    old.write_text("<html><body>shareable report of an earlier build</body></html>")
    os.utime(old, (time.time() - 3600, time.time() - 3600))
    ws.report_html.write_text(f"<html><body>full report {CANARY}</body></html>")
    login(client, "vera")
    for path in ("/p/demo/report", "/p/demo/report?version=shareable"):
        r = client.get(path)
        assert r.status_code == 404 and "earlier build" not in r.text and "older" in r.text, path
    client.cookies.clear()
    login(client, "rita")
    assert CANARY in client.get("/p/demo/report").text
    assert client.get("/p/demo/report?version=shareable").status_code == 404


def test_viewers_without_a_shareable_report_are_told_who_can_open_the_full_one(site):
    client, ws, *_ = site
    ws.report_html.write_text(f"<html><body>full report {CANARY}</body></html>")
    login(client, "vera")
    for path in ("/p/demo/report", "/p/demo/report?version=shareable"):
        r = client.get(path)
        assert r.status_code == 404 and CANARY not in r.text and "reviewer" in r.text, path


def _scroll_selectors(css: str | None = None) -> list[tuple[str, str]]:
    """(tag or '', class) of every selector in a stylesheet whose rule makes the element scroll (app.css
    unless css is given). A selector it cannot read as `tag.class` stops the test: teach it here."""
    if css is None:
        css = (Path(__file__).parent.parent / "omop_agent" / "web" / "static" / "app.css").read_text()
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    found = []
    for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        if not re.search(r"overflow(-x|-y)?\s*:[^;}]*\b(auto|scroll)\b", body):
            continue
        for sel in selectors.split(","):
            m = re.fullmatch(r"\s*([a-z0-9]*)\.([\w-]+)\s*", sel)
            assert m, f"the stylesheet makes {sel.strip()!r} scroll: teach this test to find it"
            found.append((m.group(1), m.group(2)))
    return found


def _scroll_containers(html: str) -> list[dict]:
    from html.parser import HTMLParser

    selectors = _scroll_selectors()
    out: list[dict] = []

    class Find(HTMLParser):
        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            classes = (a.get("class") or "").split()
            if any(c in classes and t in ("", tag) for t, c in selectors):
                out.append({"tag": tag, **a})

    Find().feed(html)
    return out


def test_every_scroll_container_has_an_accessible_name_and_takes_the_keyboard(site):
    """A box that scrolls is a region with a name (`aria-label`) a screen reader can announce, and
    can be focused (`tabindex=0`) so the keyboard can scroll it. The scroll containers are found
    from app.css (every rule with overflow auto or scroll), on the pages that hold them."""
    from datetime import datetime, timezone

    from omop_agent.models import ColumnProfile, SourceProfile, TableProfile, ValueFreq
    from omop_agent.workspace import utcnow

    client, ws, *_ = site
    assert ("", "tw") in _scroll_selectors() and ("pre", "log") in _scroll_selectors()
    cfg_path = ws.root.parent / "omop_agent.yaml"
    cfg_path.write_text(cfg_path.read_text().replace(
        "llm: {provider: none}", "llm: {provider: openai_compatible, base_url: 'https://llm.example.org/v1', on_premises: false}"))
    ws.save_json(ws.profile_json, counted(SourceProfile(source_type="csv", generated_at=utcnow(), min_cell_count=5, tables=[
        TableProfile(name="va", n_rows=100, columns=[
            ColumnProfile(name="deceased_name", inferred_type="string", n_rows=100, n_null=0, n_distinct=80,
                          unique=False, is_pii=True, pii_reason="the column name suggests a person's name"),
            ColumnProfile(name="cause", inferred_type="string", n_rows=100, n_null=0, n_distinct=2, unique=False,
                          top_values=[ValueFreq(value="Malaria", count=60)])])])))
    job = Job(id="20261214T100000-abcdef", kind="continue", by="olive", config_path=str(cfg_path),
              created_at=datetime(2026, 12, 14, 10, tzinfo=timezone.utc), status="failed", message="stopped")
    store = JobStore(ws)
    store.save(job)
    store.log_path(job.id).write_text("build started\n")
    ws.audit("stage_started", stage="build")
    login(client, "rita")
    record_approval(ws, "design", "rita")
    ws.spec_yaml.write_text(ws.spec_yaml.read_text().replace("Sex code 9", "Sex code 9 (edited)"))  # a diff to show
    pages = {"/": 1, "/p/demo": 1, "/p/demo/audit": 1, "/p/demo/spec": 3, "/p/demo/privacy": 2,
             f"/p/demo/runs/{job.id}": 1}  # the least each page holds, so a page that loses them fails too
    for path, least in pages.items():
        found = _scroll_containers(client.get(path).text)
        assert len(found) >= least, (path, found)
        for el in found:
            assert el.get("role") == "region", (path, el)
            assert (el.get("aria-label") or "").strip(), (path, el)
            assert el.get("tabindex") == "0", (path, el)
    # the name says what the box holds: two boxes on one page are told apart
    spec = _scroll_containers(client.get("/p/demo/spec").text)
    labels = [e["aria-label"] for e in spec if e["tag"] == "pre"]
    assert len(labels) == len(set(labels)), labels


def test_the_privacy_page_marks_configuration_names_as_code(site):
    client, ws, *_ = site
    login(client, "rita")
    assert "(<code>llm.provider: none</code>)" in client.get("/p/demo/privacy").text
    cfg_path = ws.root.parent / "omop_agent.yaml"
    cfg_path.write_text(cfg_path.read_text().replace(
        "llm: {provider: none}", "llm: {provider: openai_compatible, base_url: 'http://llm:8080/v1', on_premises: true}"))
    assert "declared on premises (<code>llm.on_premises: true</code>)" in client.get("/p/demo/privacy").text


def test_every_scroll_container_in_every_template_is_named_whatever_branch_renders_it():
    """The same rule as above, read from the template files, so a box in a branch no fixture renders
    (a spec that cannot be read, custom SQL, a failed check of a derived table) is held to it too. The
    report carries its own stylesheet: its scrolling classes count too. A scrolling class name built by a
    template expression, an inline overflow style, and two boxes of one template with the same name, are refused."""
    from html.parser import HTMLParser

    root = Path(__file__).parent.parent / "omop_agent"
    selectors = _scroll_selectors()
    files = sorted((root / "web" / "templates").glob("*.j2")) + sorted((root / "report" / "templates").glob("*.j2"))
    problems, seen = [], 0

    class Find(HTMLParser):
        def __init__(self, name, selectors):
            super().__init__()
            self.name, self.selectors, self.labels = name, selectors, {}

        def handle_starttag(self, tag, attrs):
            nonlocal seen
            a = dict(attrs)
            where = (self.name, self.getpos()[0], tag, a.get("class"))
            for expr in re.findall(r"\{\{.*?\}\}|\{%.*?%\}", a.get("class") or ""):
                if any(re.search(rf"\b{c}\b", expr) for _, c in self.selectors):
                    problems.append(("a scrolling class built by an expression: this test cannot see it", *where))
            if re.search(r"overflow", a.get("style") or ""):
                problems.append(("inline overflow style", *where))
            classes = (a.get("class") or "").split()
            if any(c in classes and t in ("", tag) for t, c in self.selectors):
                seen += 1
                label = (a.get("aria-label") or "").strip()
                if a.get("role") != "region" or a.get("tabindex") != "0" or not label:
                    problems.append(("missing role, tabindex or aria-label", *where))
                if label in self.labels:
                    problems.append((f"same name as line {self.labels[label]}", *where))
                self.labels[label] = self.getpos()[0]

    for f in files:
        text = f.read_text()
        style = "".join(re.findall(r"<style[^>]*>(.*?)</style>", text, flags=re.S))
        Find(f.name, selectors + (_scroll_selectors(style) if style else [])).feed(text)
    assert len(files) >= 10 and seen >= 30, (len(files), seen)  # the directories moved: this looked at nothing
    assert not problems, problems


@pytest.mark.parametrize("css, found", [
    (".a, .b { overflow-x: auto; }", [("", "a"), ("", "b")]),
    ("pre.log, pre.diff { color: red; overflow: hidden auto; }", [("pre", "log"), ("pre", "diff")]),
    (".c { overflow: hidden; } /* .d { overflow: auto } */", []),
])
def test_the_scroll_selector_reader_sees_lists_two_valued_overflow_and_ignores_the_rest(css, found):
    assert _scroll_selectors(css) == found


def test_the_scroll_selector_reader_stops_on_a_selector_it_cannot_read():
    with pytest.raises(AssertionError, match="teach this test"):
        _scroll_selectors(".card .box { overflow: auto; }")
