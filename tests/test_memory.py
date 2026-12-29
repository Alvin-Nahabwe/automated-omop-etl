"""The mapping memory: reviewed mappings kept across projects, reused and retrieved."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from omop_agent.config import MappingConfig, load_config
from omop_agent.llm import LLMClient
from omop_agent.models import MappingBatchDecision, MappingDecision, SourceTerm
from omop_agent.vocab.mapper import map_terms
from omop_agent.vocab.memory import MappingMemory, human_approved, meaningful, name_key
from omop_agent.vocab.review import recheck

FP = "0" * 64  # a privacy fingerprint (64 hex characters, as privacy_fingerprint gives)
AL_TAB = 2000003001  # artemether 20 MG / lumefantrine 120 MG Oral Tablet
PCM_TAB = 2000003002  # acetaminophen 500 MG Oral Tablet
MALARIA = 2000001001  # Condition
ICD10_MALARIA = 2000002001  # not standard
WEIGHT = 2000004004
SBP = 2000004006


def decision(code: str, name: str, cid: int, *, status: str = "APPROVED", method: str = "llm",
             reviewed_at: str | None = "2026-11-01T10:00:00Z", freq: int = 50, svid: str = "SRC_DRUG",
             domain: str = "Drug") -> MappingDecision:
    return MappingDecision(
        source_vocabulary_id=svid, source_code=code, source_name=name, frequency=freq, people=freq, target_domain=domain,
        target_concept_id=cid, target_concept_name=f"concept {cid}", target_domain_id=domain,
        equivalence="EQUAL" if cid else "UNMATCHED", status=status, method=method,
        reviewed_by="amina" if reviewed_at else None, reviewed_at=reviewed_at,
    )


# --------------------------------------------------------------------------------------
# the store
# --------------------------------------------------------------------------------------


def test_only_decisions_a_person_approved_are_remembered():
    assert human_approved(decision("A", "a", 1))                                        # approved in the web app
    assert human_approved(decision("A", "a", 1, method="manual", reviewed_at=None))     # a reviewer's concept
    assert not human_approved(decision("A", "a", 1, reviewed_at=None))                  # automatic approval
    assert not human_approved(decision("A", "a", 1, method="memory", reviewed_at=None))  # reused, not re-reviewed
    assert not human_approved(decision("A", "a", 1, status="UNCHECKED"))
    assert not human_approved(decision("A", "a", 0, method="manual"))                   # no concept


def test_meaningful_descriptions():
    assert meaningful(name_key("AL 20/120 tabs")) and meaningful(name_key("MAL-RDT+"))
    assert not meaningful(name_key("1")) and not meaningful(name_key("M")) and not meaningful(name_key("2b"))


def test_record_replaces_a_projects_entries(tmp_path):
    mem = MappingMemory(tmp_path / "sub" / "memory.sqlite")
    assert mem.stats() == {"mappings": 0, "projects": 0, "concepts": 0}  # no file yet
    n = mem.record("/p/one", "one", [
        decision("AL", "AL 20/120 tabs", AL_TAB),
        decision("PCM", "Paracetamol 500mg tab", PCM_TAB, reviewed_at=None),  # automatic: not remembered
        decision("RARE", "Quinine inj 600mg", 99, freq=2),                     # below the small-cell threshold
    ], min_count=5)
    assert n == 1
    mem.record("/p/two", "two", [decision("PCM", "Paracetamol 500mg tab", PCM_TAB, method="manual")])
    assert mem.stats() == {"mappings": 2, "projects": 2, "concepts": 2}
    # the reviewer of project one changed their mind: its entries are replaced, two's are kept
    mem.record("/p/one", "one", [decision("AL", "AL 20/120 tabs", AL_TAB, status="REJECTED")])
    fresh = MappingMemory(mem.path)
    assert fresh.stats() == {"mappings": 1, "projects": 1, "concepts": 1}
    assert [r.target_concept_id for r in fresh.same("paracetamol 500 MG tab", "SRC_DRUG", min_people=1)] == [PCM_TAB]
    with sqlite3.connect(mem.path) as conn:
        assert conn.execute("SELECT project, reviewed_by FROM mapping").fetchall() == [("/p/two", "amina")]


def test_same_and_similar(tmp_path):
    mem = MappingMemory(tmp_path / "m.sqlite")
    mem.record("/p/a", "a", [
        decision("AL", "AL 20/120 tabs", AL_TAB),
        decision("PCM", "Paracetamol 500mg tablet", PCM_TAB),
        decision("1", "1", WEIGHT, svid="SRC_SEX"),
    ])
    assert [r.source_code for r in mem.same("al 20/120 TABS", "SRC_DRUG", min_people=1)] == ["AL"]
    assert mem.same("al 20/120 TABS", "SRC_RX", min_people=1) == []  # the same words in another source vocabulary
    assert mem.same("1", "SRC_SEX", min_people=1) == [] and mem.similar("1", min_people=1) == []  # local codes are never matched
    sim = mem.similar("Paracetamol 500 mg tabs", min_people=1)
    assert [r.target_concept_id for r in sim] == [PCM_TAB] and 0.6 <= sim[0].score < 1
    assert mem.similar("ceftriaxone injection", min_people=1) == []


def test_memory_path_config(tmp_path):
    assert MappingConfig(memory_path="").memory_path is None
    (tmp_path / "p.yaml").write_text(
        "name: x\nsource: {type: csv, path: .}\ntarget: {url: 'postgresql://u'}\n"
        "mapping: {memory_path: shared/memory.sqlite}\n"
    )
    assert load_config(tmp_path / "p.yaml").mapping.memory_path == tmp_path / "shared" / "memory.sqlite"


def test_recheck_treats_memory_approvals_as_automatic():
    d = decision("AL", "AL 20/120 tabs", AL_TAB, method="memory", reviewed_at=None)
    d.accepted_domains = ["Drug"]
    assert recheck(d, auto_approve=False).status == "UNCHECKED"


# --------------------------------------------------------------------------------------
# mapping with the memory
# --------------------------------------------------------------------------------------


class CapturingLLM(LLMClient):
    provider = "capture"

    def __init__(self, answers: dict[str, int] | None = None):
        super().__init__(None)
        self.prompts: list[str] = []
        self.answers = answers or {}

    def structured(self, *, stage, key, system, prompt, output):
        self.prompts.append(prompt)
        codes = [json.loads(x.split("source_code: ", 1)[1]) for x in prompt.splitlines() if "source_code: " in x]
        return MappingBatchDecision.model_validate({"choices": [
            {"source_code": c, "chosen_concept_id": self.answers.get(c, 0),
             "equivalence": "EQUAL" if self.answers.get(c) else "UNMATCHED", "confidence": 0.95, "rationale": "t"}
            for c in codes]})

    def run_agent(self, **kw):  # pragma: no cover - not used
        raise NotImplementedError


def term(code: str, name: str, freq: int = 40, domain: str = "Drug", svid: str = "SRC_RX", **kw) -> SourceTerm:
    return SourceTerm(source_vocabulary_id=svid, source_code=code, source_name=name, frequency=freq, people=freq,
                      target_domain=domain, **kw)


def _remember_earlier(tmp_path, svid="SRC_RX"):
    mem = MappingMemory(tmp_path / "m.sqlite")
    mem.record("/p/earlier", "Kisumu HDSS", [
        decision("AL", "Coartem tabs", AL_TAB, svid=svid),
        decision("PCM", "Panadol", PCM_TAB, svid=svid),
        decision("PCM2", "Panadol", AL_TAB, svid=svid),              # reviewers disagree: not reused
        decision("MAL", "Fever tabs", MALARIA, domain="Condition", svid=svid),  # another domain: not reused for a drug
        decision("ICD", "Old code tabs", ICD10_MALARIA, svid=svid),  # no longer a standard concept
        decision("1", "1", AL_TAB, svid=svid),                       # a bare local code
    ])
    return mem


def _map_earlier_terms(staged, mem, answers=None):
    conn, schemas, cfg = staged
    llm = CapturingLLM(answers)
    terms = [term("X1", "coartem TABS"), term("X2", "Panadol"), term("X3", "Fever tabs"), term("X4", "Old code tabs"),
             term("1", "1"), term("X5", "Coartem tabs", freq=2)]
    by = {d.source_code: d for d in map_terms(conn, schemas, terms, llm, cfg, memory=mem)}
    return by, llm


@pytest.mark.postgres
def test_a_reused_mapping_waits_for_a_reviewer_by_default(staged, tmp_path):
    assert MappingConfig().memory_auto_approve is False
    by, llm = _map_earlier_terms(staged, _remember_earlier(tmp_path))

    for code in ("X1", "X5"):  # reused without the model, even below the small-cell threshold
        d = by[code]
        assert (d.method, d.target_concept_id, d.status) == ("memory", AL_TAB, "UNCHECKED")
        assert d.confidence < 1.0  # no model was certain of this: it is the wording similarity, as for 'lexical'
        # another project's reviewer and date stay with that project
        assert "in project Kisumu HDSS." in d.rationale and "amina" not in d.rationale
        assert "similarity of the term to the concept's name" in d.rationale
        assert d.candidates[0].concept_id == AL_TAB
    for code in ("X2", "X3", "X4", "1"):
        assert by[code].method == "llm"
    sent = "\n".join(llm.prompts)
    assert "coartem" not in sent.lower()


@pytest.mark.postgres
def test_a_reused_mapping_is_approved_when_memory_auto_approve_is_true(staged, tmp_path):
    conn, schemas, cfg = staged
    cfg.mapping.memory_auto_approve = True
    by, _ = _map_earlier_terms(staged, _remember_earlier(tmp_path))
    for code in ("X1", "X5"):
        d = by[code]
        assert (d.method, d.target_concept_id, d.status, d.confidence) == ("memory", AL_TAB, "APPROVED", 1.0)


@pytest.mark.postgres
@pytest.mark.parametrize("auto", [False, True])
def test_a_mapping_is_not_reused_in_another_source_vocabulary(staged, tmp_path, auto):
    conn, schemas, cfg = staged
    cfg.mapping.memory_auto_approve = auto  # the strongest setting must not make it cross vocabularies
    mem = _remember_earlier(tmp_path, svid="SRC_DRUG")  # remembered under SRC_DRUG, the terms are SRC_RX
    by, llm = _map_earlier_terms(staged, mem, {"X1": AL_TAB})
    assert "memory" not in {d.method for d in by.values()}
    assert by["X5"].method == "suppressed"  # below the small-cell threshold and nothing reusable: held back
    assert by["X1"].method == "llm" and llm.prompts  # the first term went to the model
    # the model answers the remembered concept at 0.95: with only the memory behind it, a reviewer confirms it
    assert by["X1"].target_concept_id == AL_TAB
    assert by["X1"].status == ("APPROVED" if auto else "UNCHECKED")
    if not auto:
        assert "remembered from an earlier review" in by["X1"].rationale
    assert "(approved for another source vocabulary)" in "\n".join(llm.prompts)


@pytest.mark.postgres
def test_a_reused_mapping_in_a_field_that_mixes_domains_waits_for_a_reviewer(staged, tmp_path):
    conn, schemas, cfg = staged
    cfg.mapping.memory_auto_approve = True  # even on, a field that mixes domains needs a reviewer
    mem = MappingMemory(tmp_path / "m.sqlite")
    mem.record("/p/a", "a", [decision("AL", "Coartem tabs", AL_TAB, svid="SRC_RX")])
    mixed = term("X1", "Coartem tabs", accepted_domains=["Drug", "Observation"], auto_approve=False)
    [d] = map_terms(conn, schemas, [mixed], CapturingLLM(), cfg, memory=mem)
    assert (d.method, d.status) == ("memory", "UNCHECKED")


@pytest.mark.postgres
@pytest.mark.parametrize("memory_text", [True, False])
def test_similar_reviewed_terms_are_retrieved_for_the_model(staged, tmp_path, memory_text):
    conn, schemas, cfg = staged
    cfg.mapping.candidates_per_term = 2
    mem = MappingMemory(tmp_path / "m.sqlite")
    mem.record("/p/a", "a", [decision("AL", "Artemether lumefantrine 20/120 tabs", AL_TAB)], values_to_llm=True,
               fingerprint=FP)
    llm = CapturingLLM({"AL6": AL_TAB})
    [d] = map_terms(conn, schemas, [term("AL6", "Artemether lumefantrine tabs x6")], llm, cfg, memory=mem,
                    memory_text=memory_text)
    [prompt] = llm.prompts
    assert "approved by reviewers in earlier projects:" in prompt
    assert f"-> {AL_TAB} | artemether 20 MG / lumefantrine 120 MG Oral Tablet | Drug" in prompt
    assert ('"Artemether lumefantrine 20/120 tabs" ->' in prompt) is memory_text
    assert "a similar term ->" in prompt if not memory_text else True
    assert prompt.count(f"   {AL_TAB} | ") == 1  # among the (2) candidates shown
    assert (d.method, d.target_concept_id) == ("llm", AL_TAB)
    assert d.status == "UNCHECKED"  # the term's own search scores the concept below LEXICAL_MIN_SCORE
    assert "(approved for another source vocabulary)" in prompt
    assert "similarity" in prompt  # the similarity note stays


@pytest.mark.postgres
def test_a_recalled_concept_with_strong_support_of_its_own_can_be_approved_by_the_model(staged, tmp_path):
    conn, schemas, cfg = staged
    mem = MappingMemory(tmp_path / "m.sqlite")
    mem.record("/p/a", "a", [decision("AL", "Artemether lumefantrine 20/120 tabs", AL_TAB)])
    # the term equals the concept's name: its own search scores it >= LEXICAL_MIN_SCORE
    llm = CapturingLLM({"AL6": AL_TAB})
    [d] = map_terms(conn, schemas, [term("AL6", "artemether 20 MG / lumefantrine 120 MG Oral Tablet")], llm, cfg,
                    memory=mem)
    assert (d.target_concept_id, d.status) == (AL_TAB, "APPROVED")


@pytest.mark.postgres
def test_pipeline_records_reviewed_mappings(staged, tmp_path):
    from omop_agent.pipeline import Pipeline

    conn, schemas, cfg = staged
    cfg.mapping.memory_path = tmp_path / "shared" / "m.sqlite"
    p = Pipeline(cfg, log=lambda _m: None)
    assert p.remember_mappings([decision("AL", "Coartem tabs", AL_TAB), decision("PCM", "Panadol", PCM_TAB,
                                                                               reviewed_at=None)]) == 1
    st = MappingMemory(cfg.mapping.memory_path).stats()
    assert st == {"mappings": 1, "projects": 1, "concepts": 1}
    # whether this project's descriptions may reach other projects' prompts follows its own settings
    for send, provider, stored in ((True, "replay", 1), (False, "replay", 0), (True, "none", 0)):
        cfg.privacy.send_values_to_llm, cfg.llm.provider = send, provider
        p.remember_mappings([decision("AL", "Coartem tabs", AL_TAB)])
        with sqlite3.connect(cfg.mapping.memory_path) as db:
            assert db.execute("SELECT values_to_llm, frequency FROM mapping").fetchall() == [(stored, 50)]
    cfg.mapping.memory_path = tmp_path  # a directory: cannot be opened as a database
    assert p.remember_mappings([decision("AL", "Coartem tabs", AL_TAB)]) is None
    p.close()


# --------------------------------------------------------------------------------------
# a project's own remembered rows are treated like any other
# --------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_a_projects_own_remembered_mapping_waits_for_a_reviewer_too(staged, tmp_path):
    from omop_agent.workspace import Workspace

    conn, schemas, cfg = staged
    ws = Workspace(tmp_path / "proj")
    mem = MappingMemory(tmp_path / "m.sqlite")
    mem.record(str(ws.root), "p", [decision("AL", "Coartem tabs", AL_TAB, svid="SRC_RX")])
    [d] = map_terms(conn, schemas, [term("X1", "Coartem tabs")], CapturingLLM(), cfg, ws=ws, memory=mem)
    assert (d.method, d.status, d.reviewed_by) == ("memory", "UNCHECKED", None)
    assert "by amina on 2026-11-01" in d.rationale  # the project's own reviewer is named


# --------------------------------------------------------------------------------------
# another project's privacy settings travel with its remembered terms
# --------------------------------------------------------------------------------------


def _recall_prompt(staged, mem, min_cell_count=5) -> str:
    conn, schemas, cfg = staged
    cfg.privacy.min_cell_count = min_cell_count
    llm = CapturingLLM()
    map_terms(conn, schemas, [term("AL6", "Artemether lumefantrine tabs x6")], llm, cfg, memory=mem, memory_text=True)
    return "\n".join(llm.prompts)


@pytest.mark.postgres
@pytest.mark.parametrize("allowed", [False, True])
def test_a_remembered_description_reaches_a_prompt_only_if_its_project_allowed_values(staged, tmp_path, allowed):
    mem = MappingMemory(tmp_path / "m.sqlite")
    mem.record("/p/a", "a", [decision("AL", "Artemether lumefantrine 20/120 tabs", AL_TAB)], values_to_llm=allowed,
               fingerprint=FP)
    prompt = _recall_prompt(staged, mem)
    assert f"-> {AL_TAB} | " in prompt  # the reviewed concept is offered either way
    assert ("Artemether lumefantrine 20/120 tabs" in prompt) is allowed


@pytest.mark.postgres
def test_a_remembered_description_below_this_projects_small_cell_threshold_stays_out(staged, tmp_path):
    mem = MappingMemory(tmp_path / "m.sqlite")
    mem.record("/p/a", "a", [decision("AL", "Artemether lumefantrine 20/120 tabs", AL_TAB, freq=7)],
               min_count=3, values_to_llm=True, fingerprint=FP)  # project a's threshold is lower than this one's
    assert "Artemether lumefantrine 20/120 tabs" not in _recall_prompt(staged, mem, min_cell_count=10)
    assert "Artemether lumefantrine 20/120 tabs" in _recall_prompt(staged, mem, min_cell_count=5)


def _old_format(path: Path) -> None:
    """A memory file as a release before the privacy columns wrote it, with one entry."""
    with sqlite3.connect(path) as conn:
        conn.executescript("""CREATE TABLE mapping (project TEXT NOT NULL, project_name TEXT,
            source_vocabulary_id TEXT NOT NULL, source_code TEXT NOT NULL, source_name TEXT NOT NULL,
            name_key TEXT NOT NULL, target_domain TEXT, target_concept_id INTEGER NOT NULL,
            target_concept_name TEXT, target_domain_id TEXT, target_vocabulary_id TEXT, equivalence TEXT,
            reviewed_by TEXT, reviewed_at TEXT, recorded_at TEXT NOT NULL,
            PRIMARY KEY (project, source_vocabulary_id, source_code));""")
        conn.execute("INSERT INTO mapping VALUES ('/p/old', 'old', 'SRC_DRUG', 'AL', "
                     "'Artemether lumefantrine 20/120 tabs', 'artemether lumefantrine 20 120 tabs', 'Drug', ?, "
                     "'c', 'Drug', 'RxNorm', 'EQUAL', 'amina', '2026-11-01', '2026-11-01')", (AL_TAB,))
    conn.close()


def _columns(path: Path) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(mapping)")}
    finally:
        conn.close()


@pytest.mark.postgres
def test_a_description_recorded_by_an_earlier_release_stays_out_of_prompts(staged, tmp_path):
    """Entries written before people were counted do not say how many had the term: neither their text
    nor their concept is offered to another project until their own records again. Reading leaves the
    file as it is; the next record adds the new columns."""
    path = tmp_path / "m.sqlite"
    _old_format(path)
    mem = MappingMemory(path)
    prompt = _recall_prompt(staged, mem)
    assert "earlier projects" not in prompt and "Artemether lumefantrine 20/120 tabs" not in prompt
    assert not {"frequency", "values_to_llm", "people"} & _columns(path)
    mem.record("/p/new", "new", [decision("PCM", "Paracetamol 500mg tabs", PCM_TAB)])
    assert {"frequency", "values_to_llm", "people"} <= _columns(path)


def test_reading_the_memory_never_writes_to_it(tmp_path, monkeypatch):
    """Mapping only reads the memory, so it works on a file the app may read but not write (another
    account's, shared through a group, or mounted read-only): it opens the file read-only, and an
    older file's missing columns read as unset, which keeps its descriptions out of prompts."""
    import hashlib
    import os

    path = tmp_path / "ro" / "m.sqlite"
    path.parent.mkdir()
    _old_format(path)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    path.chmod(0o444)
    path.parent.chmod(0o550)

    def no_chmod(*a, **kw):
        raise PermissionError(1, "Operation not permitted")  # as for a file another account owns

    monkeypatch.setattr(os, "chmod", no_chmod)
    try:
        mem = MappingMemory(path)
        assert mem.stats() == {"mappings": 1, "projects": 1, "concepts": 1}
        assert not mem.same("Artemether lumefantrine 20/120 tabs", "SRC_DRUG", min_people=1)  # nobody counted its people
        [hit] = mem.same("Artemether lumefantrine 20/120 tabs", "SRC_DRUG", min_people=1, project="/p/old")
        assert hit.target_concept_id == AL_TAB and not hit.text_allowed(0)
        assert "open to other accounts (mode 444)" in mem.warning  # reported for the pipeline to log
        assert MappingMemory(tmp_path / "ro" / "absent.sqlite").stats()["mappings"] == 0
    finally:
        monkeypatch.undo()
        path.parent.chmod(0o750)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert sorted(p.name for p in path.parent.iterdir()) == ["m.sqlite"]  # no journal, nothing created


def test_two_processes_recording_on_an_older_file_at_once_both_succeed(tmp_path):
    """The first record on a file an earlier release made adds the new columns; two processes doing
    that at the same moment must not fail on each other's change."""
    import multiprocessing as mp

    ctx = mp.get_context("fork")
    failures = []
    for i in range(20):
        path = tmp_path / f"m{i}.sqlite"
        _old_format(path)
        barrier, errors = ctx.Barrier(2), ctx.Queue()
        procs = [ctx.Process(target=_record_after, args=(path, f"/p/{n}", barrier, errors)) for n in "ab"]
        for p in procs:
            p.start()
        for p in procs:
            p.join(30)
        while not errors.empty():
            failures.append(errors.get())
    assert failures == []


def _record_after(path, project, barrier, errors):
    try:
        barrier.wait(10)
        MappingMemory(path).record(project, project, [decision("PCM", "Paracetamol 500mg tabs", PCM_TAB)])
    except Exception as e:  # noqa: BLE001 - reported to the parent
        errors.put(f"{type(e).__name__}: {e}")


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def test_the_memory_file_is_not_readable_by_other_accounts(tmp_path, monkeypatch):
    """The memory holds reviewed source descriptions and reviewer names, so a file it creates (and
    its journal, which SQLite gives the database file's mode) is 0600, and a directory it creates
    0700, whatever the umask; an existing file keeps only its owner's and group's access."""
    import os

    old = os.umask(0o022)
    try:
        mem = MappingMemory(tmp_path / "data" / "memory.sqlite")
        mem.record("/p/one", "one", [decision("AL", "AL 20/120 tabs", AL_TAB)])
        assert _mode(mem.path) == 0o600
        assert _mode(mem.path.parent) == 0o700
        # the journal SQLite writes during a write transaction
        conn = sqlite3.connect(mem.path)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM mapping")
        journal = mem.path.with_name(mem.path.name + "-journal")
        assert journal.exists() and _mode(journal) == 0o600
        conn.rollback()
        conn.close()

        # a file an earlier release made 0644 loses its other-user bits when it is next written or
        # read; a group the site shares it with keeps its access; an existing directory's mode is the
        # site's, and is left as it is
        shared = tmp_path / "shared"
        shared.mkdir(mode=0o755)
        old_file = shared / "memory.sqlite"
        sqlite3.connect(old_file).close()
        old_file.chmod(0o644)
        MappingMemory(old_file).stats()
        assert _mode(old_file) == 0o640
        old_file.chmod(0o666)
        MappingMemory(old_file).record("/p/one", "one", [decision("AL", "AL 20/120 tabs", AL_TAB)])
        assert _mode(old_file) == 0o660
        assert _mode(shared) == 0o755
    finally:
        os.umask(old)


def test_a_memory_file_without_its_table_reads_as_empty_with_a_notice(tmp_path):
    """An empty database (what a first write that did not finish leaves) reads as no mappings and
    says so; a file that is not SQLite, or a database without the memory's table but with other
    tables (not a memory file), raises instead of reading as empty."""
    empty = tmp_path / "empty.sqlite"
    empty.write_bytes(b"")
    mem = MappingMemory(empty)
    assert mem.stats()["mappings"] == 0
    assert mem.notice and str(empty) in mem.notice and "no mappings table" in mem.notice
    assert mem.warning is None  # the slot for the file's access stays for that

    garbage = tmp_path / "garbage.sqlite"
    garbage.write_bytes(b"this is not a database" * 100)
    with pytest.raises(sqlite3.DatabaseError):
        MappingMemory(garbage).stats()

    other = tmp_path / "other.sqlite"
    with sqlite3.connect(other) as conn:
        conn.execute("CREATE TABLE something_else (x INTEGER)")
    conn.close()
    with pytest.raises(ValueError, match="not a mapping memory file"):
        MappingMemory(other).stats()


def test_the_pipeline_logs_and_audits_a_memory_without_its_table(tmp_path):
    from omop_agent.pipeline import Pipeline

    path = tmp_path / "m.sqlite"
    path.write_bytes(b"")
    logged: list[str] = []
    p = Pipeline.__new__(Pipeline)  # only the logging helper is exercised: no database, no model
    p.log, p._memory_warned = logged.append, set()
    from omop_agent.workspace import Workspace

    p.ws = Workspace(tmp_path / "w")
    mem = MappingMemory(path)
    mem.stats()
    p._memory_warning(mem)
    assert any("no mappings table" in line for line in logged)
    assert any(e["event"] == "mapping_memory_empty" for e in p.ws.read_audit())


# --------------------------------------------------------------------------------------
# a project's entries stop being shared when its privacy setting changes, or a write fails
# --------------------------------------------------------------------------------------


def _shared(path: Path) -> dict[str, list[tuple[str, int]]]:
    """project -> [(source_code, values_to_llm)] as stored."""
    conn = sqlite3.connect(path)
    try:
        out: dict[str, list[tuple[str, int]]] = {}
        for project, code, v in conn.execute("SELECT project, source_code, values_to_llm FROM mapping "
                                             "ORDER BY project, source_code"):
            out.setdefault(project, []).append((code, v))
        return out
    finally:
        conn.close()


def test_a_failed_write_leaves_the_projects_earlier_entries_unshared(tmp_path):
    """record() withholds the project's entries in a transaction of its own before it replaces
    them: when the replacement fails, the earlier entries are kept, but no longer offered to other
    projects' prompts, and the error says so."""
    from omop_agent.vocab.memory import MemoryWriteError

    mem = MappingMemory(tmp_path / "m.sqlite")
    mem.record("/p/a", "a", [decision("AL", "AL 20/120 tabs", AL_TAB)], values_to_llm=True, fingerprint=FP)
    mem.record("/p/b", "b", [decision("PCM", "Paracetamol 500mg tab", PCM_TAB)], values_to_llm=True, fingerprint=FP)
    twice = [decision("X", "Quinine 300mg tabs", 7), decision("X", "Quinine 300mg tabs", 8)]  # one key twice
    with pytest.raises(MemoryWriteError) as e:
        mem.record("/p/a", "a", twice, values_to_llm=True, fingerprint=FP)
    assert e.value.withheld and isinstance(e.value.__cause__, sqlite3.IntegrityError)
    assert _shared(mem.path) == {"/p/a": [("AL", 0)], "/p/b": [("PCM", 1)]}  # only a's, and kept
    [r] = MappingMemory(mem.path).same("AL 20/120 tabs", "SRC_DRUG", min_people=1)
    assert not r.text_allowed(0)


def test_the_pipeline_reports_a_failed_memory_write_and_whether_it_was_withheld(tmp_path):
    from omop_agent.config import ProjectConfig
    from omop_agent.pipeline import Pipeline

    path = tmp_path / "m.sqlite"
    cfg = ProjectConfig.model_validate({"name": "x", "workdir": str(tmp_path / "w"),
                                        "source": {"type": "csv", "path": str(tmp_path)},
                                        "target": {"url": "postgresql://unused"},
                                        "llm": {"provider": "replay", "replay_dir": str(tmp_path)},
                                        "mapping": {"memory_path": str(path)}})
    logged: list[str] = []
    p = Pipeline(cfg, log=logged.append)
    assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) == 1
    assert _shared(path) == {str(p.ws.root): [("AL", 1)]}
    assert p.remember_mappings([decision("X", "Quinine tabs", 7), decision("X", "Quinine tabs", 8)]) is None
    assert _shared(path) == {str(p.ws.root): [("AL", 0)]}
    [event] = [e for e in p.ws.read_audit() if e["event"] == "mapping_memory_failed"]
    assert event["withheld"] is True
    assert any("withheld from other projects' prompts" in line for line in logged)


def _project(tmp_path: Path, memory: Path, **privacy) -> Path:
    cfg = tmp_path / "proj" / "omop_agent.yaml"
    cfg.parent.mkdir(exist_ok=True)
    cfg.write_text(json.dumps({"name": "x", "source": {"type": "csv", "path": "."},
                               "target": {"url": "postgresql://unused"},
                               "llm": {"provider": "openai_compatible", "on_premises": True},
                               "privacy": privacy, "mapping": {"memory_path": str(memory)}}))
    return cfg


@pytest.mark.parametrize("change", [{"send_values_to_llm": False}, {"min_cell_count": 11},
                                    {"pii_columns": ["individuals.phone"]}])
def test_a_privacy_change_withholds_the_projects_entries_at_the_next_config_load(tmp_path, change):
    """The settled rule: a project's "may be shared" flag is cleared the next time any command loads
    its config and finds the privacy setting differs from the one recorded with its entries, not
    only at its next map. Other projects' entries are not touched, nor this one's when nothing
    changed."""
    from omop_agent.vocab.memory import privacy_fingerprint, project_key

    memory = tmp_path / "m.sqlite"
    cfg_path = _project(tmp_path, memory)
    cfg = load_config(cfg_path)
    mem = MappingMemory(memory)
    mem.record(project_key(cfg), "x", [decision("AL", "AL 20/120 tabs", AL_TAB)], values_to_llm=True,
               fingerprint=privacy_fingerprint(cfg))
    mem.record("/p/other", "o", [decision("PCM", "Paracetamol 500mg tab", PCM_TAB)], values_to_llm=True,
               fingerprint="other")
    load_config(cfg_path)  # unchanged: still shared
    assert _shared(memory)[project_key(cfg)] == [("AL", 1)]
    _project(tmp_path, memory, **change)
    load_config(cfg_path)
    assert _shared(memory) == {project_key(cfg): [("AL", 0)], "/p/other": [("PCM", 1)]}


def test_an_older_memory_file_keeps_working_and_its_entries_are_withheld_until_the_next_record(tmp_path):
    """A file written before the fingerprint was recorded: it reads as before, its entries count as
    "changed" (withheld from prompts) until their project records again, and a config load does not
    fail on it; a memory file that does not exist is not created by a config load."""
    from omop_agent.vocab.memory import privacy_fingerprint, project_key

    memory = tmp_path / "m.sqlite"
    cfg_path = _project(tmp_path, memory)
    load_config(cfg_path)
    assert not memory.exists()
    cfg = load_config(cfg_path)
    _old_format(memory)
    with sqlite3.connect(memory) as conn:  # the release before this one: the privacy columns, no fingerprint
        conn.execute("ALTER TABLE mapping ADD COLUMN frequency INTEGER")
        conn.execute("ALTER TABLE mapping ADD COLUMN values_to_llm INTEGER")
        conn.execute("UPDATE mapping SET frequency = 50, values_to_llm = 1, project = ?", (project_key(cfg),))
    conn.close()
    [r] = MappingMemory(memory).same("Artemether lumefantrine 20/120 tabs", "SRC_DRUG", min_people=1,
                                     project=project_key(cfg))
    assert r.values_to_llm and not r.text_allowed(0)  # read, and withheld
    load_config(cfg_path)
    assert _shared(memory) == {project_key(cfg): [("AL", 0)]}
    MappingMemory(memory).record(project_key(cfg), "x", [decision("AL", "Artemether lumefantrine 20/120 tabs",
                                                                   AL_TAB)], values_to_llm=True,
                                 fingerprint=privacy_fingerprint(cfg))
    [r] = MappingMemory(memory).same("Artemether lumefantrine 20/120 tabs", "SRC_DRUG", min_people=1)
    assert r.text_allowed(0)


def test_a_privacy_change_that_cannot_be_written_is_reported_and_the_config_still_loads(tmp_path, monkeypatch, capsys):
    """A withhold the memory refuses: the config still loads, the operator is told on stderr at
    WARNING with the command to run, and the project's audit log records it (no values)."""
    from omop_agent.vocab import memory as memory_module
    from omop_agent.vocab.memory import privacy_fingerprint, project_key

    memory = tmp_path / "m.sqlite"
    cfg_path = _project(tmp_path, memory)
    cfg = load_config(cfg_path)
    Path(cfg.workdir).mkdir(parents=True)
    MappingMemory(memory).record(project_key(cfg), "x", [decision("AL", "AL 20/120 tabs", AL_TAB)],
                                 values_to_llm=True, fingerprint=privacy_fingerprint(cfg))
    _project(tmp_path, memory, send_values_to_llm=False)

    def locked(self, timeout=30):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(memory_module.MappingMemory, "_write_conn", locked)
    capsys.readouterr()
    assert load_config(cfg_path).privacy.send_values_to_llm is False
    err = capsys.readouterr().err
    [line] = [x for x in err.splitlines() if str(memory) in x]
    assert line.startswith("WARNING: ") and "`omop-agent mapping-memory`" in line
    assert _shared(memory)[project_key(cfg)] == [("AL", 1)]  # left for the next load to retry
    [event] = [e for e in _audit(cfg) if e["event"] == "mapping_memory_withhold_failed"]
    assert event == {"ts": event["ts"], "event": "mapping_memory_withhold_failed", "path": str(memory),
                     "error": "OperationalError"}


def _audit(cfg) -> list[dict]:
    log = Path(cfg.workdir) / "audit.jsonl"
    return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


def test_a_withhold_at_config_load_is_said_on_stderr_and_audited(tmp_path, capsys):
    from omop_agent.vocab.memory import privacy_fingerprint, project_key

    memory = tmp_path / "m.sqlite"
    cfg_path = _project(tmp_path, memory)
    cfg = load_config(cfg_path)
    Path(cfg.workdir).mkdir(parents=True)
    MappingMemory(memory).record(project_key(cfg), "x", [decision("AL", "AL 20/120 tabs", AL_TAB)],
                                 values_to_llm=True, fingerprint=privacy_fingerprint(cfg))
    load_config(cfg_path)
    assert _audit(cfg) == []  # nothing changed: nothing said
    capsys.readouterr()
    _project(tmp_path, memory, min_cell_count=11)
    load_config(cfg_path)
    [line] = [x for x in capsys.readouterr().err.splitlines() if str(memory) in x]
    assert line.startswith("WARNING: ") and "1 " in line
    [event] = [e for e in _audit(cfg) if e["event"] == "mapping_memory_withheld"]
    assert (event["path"], event["entries"], event["why"]) == (str(memory), 1, "privacy settings changed")
    assert "AL" not in json.dumps(event)


def test_a_withhold_at_config_load_does_not_wait_long_for_a_held_memory(tmp_path):
    """Another process holding the memory's write lock delays a config load by a second or two,
    not SQLite's 30 s; the stale entries are left for the next load."""
    import time

    from omop_agent.vocab.memory import privacy_fingerprint, project_key

    memory = tmp_path / "m.sqlite"
    cfg_path = _project(tmp_path, memory)
    cfg = load_config(cfg_path)
    MappingMemory(memory).record(project_key(cfg), "x", [decision("AL", "AL 20/120 tabs", AL_TAB)],
                                 values_to_llm=True, fingerprint=privacy_fingerprint(cfg))
    _project(tmp_path, memory, min_cell_count=11)
    holder = sqlite3.connect(memory, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        load_config(cfg_path)
        assert time.monotonic() - started < 5
    finally:
        holder.rollback()
        holder.close()
    assert _shared(memory)[project_key(cfg)] == [("AL", 1)]
    load_config(cfg_path)  # the next load retries
    assert _shared(memory)[project_key(cfg)] == [("AL", 0)]


def _replay_project(root: Path, memory: Path | None, **privacy) -> Path:
    """A project whose values may be shared (replay sends nothing, so no privacy review is needed)."""
    cfg = root / "omop_agent.yaml"
    root.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"name": root.name, "source": {"type": "csv", "path": "."},
                               "target": {"url": "postgresql://unused"},
                               "llm": {"provider": "replay", "replay_dir": "."},
                               "privacy": privacy,
                               "mapping": {"memory_path": str(memory) if memory else None}}))
    return cfg


def _record(cfg_path: Path) -> str:
    from omop_agent.pipeline import Pipeline

    p = Pipeline(load_config(cfg_path), log=lambda _m: None)
    try:
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) == 1
        return str(p.ws.root)
    finally:
        p.close()


@pytest.mark.parametrize("move", ["memory_path changed", "memory_path removed", "project moved"])
def test_a_privacy_change_made_with_a_move_still_withholds_the_old_entries(tmp_path, move):
    """The memory path and project key the entries were written under are kept in the workspace:
    a privacy change made in the same edit as a change of either still withholds them."""
    import shutil

    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    written = json.loads((Path(key) / "mapping_memory.json").read_text())
    assert written == {"memory_path": str(memory), "project": key}  # nothing a reader does not use
    assert _shared(memory) == {key: [("AL", 1)]}
    if move == "memory_path changed":
        _replay_project(tmp_path / "projA", tmp_path / "other.sqlite", min_cell_count=11)
    elif move == "memory_path removed":
        _replay_project(tmp_path / "projA", None, min_cell_count=11)
    else:
        shutil.move(tmp_path / "projA", tmp_path / "projB")
        cfg_path = _replay_project(tmp_path / "projB", memory, min_cell_count=11)
    load_config(cfg_path)
    assert _shared(memory) == {key: [("AL", 0)]}
    assert not (tmp_path / "other.sqlite").exists()  # a config load never creates a memory


def test_a_copied_project_does_not_withhold_the_entries_of_the_one_it_was_copied_from(tmp_path):
    import shutil

    memory = tmp_path / "m.sqlite"
    key = _record(_replay_project(tmp_path / "projA", memory))
    shutil.copytree(tmp_path / "projA", tmp_path / "projB")
    load_config(_replay_project(tmp_path / "projB", memory, min_cell_count=11))
    assert _shared(memory) == {key: [("AL", 1)]}  # projA's own, under projA's unchanged settings


def test_a_record_at_a_new_location_withholds_the_old_one_first(tmp_path, monkeypatch):
    """remember_mappings withholds the entries at the location it last wrote before it writes at a
    new one; when that fails it does not write the new one, so the old location stays the one the
    workspace names."""
    from omop_agent.vocab import memory as memory_module

    memory, other = tmp_path / "m.sqlite", tmp_path / "other.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    _replay_project(tmp_path / "projA", other)
    # the config load does not withhold (the old location cannot be written then) ...
    real = memory_module.MappingMemory._write_conn
    monkeypatch.setattr(memory_module.MappingMemory, "_write_conn",
                        lambda self, timeout=30: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    from omop_agent.pipeline import Pipeline

    p = Pipeline(load_config(cfg_path), log=lambda _m: None)
    try:
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) is None
        assert not other.exists()
        assert json.loads((Path(key) / "mapping_memory.json").read_text())["memory_path"] == str(memory)
        monkeypatch.setattr(memory_module.MappingMemory, "_write_conn", real)
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) == 1
    finally:
        p.close()
    assert _shared(memory) == {key: [("AL", 0)]} and _shared(other) == {key: [("AL", 1)]}
    assert json.loads((Path(key) / "mapping_memory.json").read_text())["memory_path"] == str(other)


def test_remember_mappings_writes_under_the_key_the_withhold_reads(tmp_path, monkeypatch):
    from omop_agent.vocab import memory as memory_module

    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    monkeypatch.setattr(memory_module, "project_key", lambda cfg: "the-key")
    _record(cfg_path)
    assert list(_shared(memory)) == ["the-key"]


def test_an_empty_or_malformed_fingerprint_is_not_taken_as_recorded(tmp_path):
    mem = MappingMemory(tmp_path / "m.sqlite")
    for i, fp in enumerate(["", "f", "z" * 64, FP]):
        mem.record(f"/p/{i}", "p", [decision(f"C{i}", f"Artemether brand {i} tabs", AL_TAB)], values_to_llm=True,
                   fingerprint=fp)
    allowed = {r.project: r.text_allowed(0) for r in MappingMemory(mem.path)._all()}
    assert allowed == {"/p/0": False, "/p/1": False, "/p/2": False, "/p/3": True}


def test_the_fingerprint_reads_only_the_settings_that_decide_sharing():
    """The digest stays as it is across releases (another would withhold every shared entry), and a
    setting added to ``privacy`` later does not change it."""
    from omop_agent.config import PrivacyConfig, ProjectConfig
    from omop_agent.vocab.memory import privacy_fingerprint

    cfg = ProjectConfig.model_validate({
        "name": "x", "source": {"type": "csv", "path": "."}, "target": {"url": "postgresql://unused"},
        "llm": {"provider": "openai_compatible", "on_premises": True, "model": "m1"},
        "privacy": {"min_cell_count": 7, "pii_columns": ["a.b", "c.d"], "pii_name_patterns": ["^x"]}})
    assert privacy_fingerprint(cfg) == "6d7d75a95698ebfc8e89244d9fb339cdbb1fdff28efda98b31a39c75c4705ced"

    class Later(PrivacyConfig):
        an_unrelated_setting: bool = True

    cfg.privacy = Later(**cfg.privacy.model_dump())
    assert privacy_fingerprint(cfg) == "6d7d75a95698ebfc8e89244d9fb339cdbb1fdff28efda98b31a39c75c4705ced"


def test_the_mapping_memory_command_fails_when_its_record_fails(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from omop_agent.cli import app
    from omop_agent.pipeline import Pipeline

    cfg_path = _replay_project(tmp_path / "projA", tmp_path / "m.sqlite")
    mappings = tmp_path / "projA" / "work" / "mappings"
    mappings.mkdir(parents=True)
    (mappings / "decisions.json").write_text("[]")
    monkeypatch.setattr("omop_agent.vocab.review.import_review", lambda ws: [])
    monkeypatch.setattr(Pipeline, "remember_mappings", lambda self, decisions: None)
    r = CliRunner().invoke(app, ["mapping-memory", "-c", str(cfg_path)])
    assert r.exit_code == 1, r.output



@pytest.mark.parametrize("content", ['{"memory_path": 5, "project": "/p/k"}', '{"memory_path": "/m", "project": "rel"}',
                                     '{"memory_path": "", "project": "/p/k"}', '{"memory_path": "/m", "project": 5}',
                                     "", "[]"])
def test_a_malformed_location_file_never_stops_a_config_load_and_says_what_to_do(tmp_path, capsys, content):
    """A location file the project cannot use is reported, by name and with the remedy, at every
    config load and at a record, which writes nothing while it stands; the config still loads."""
    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    location = Path(key) / "mapping_memory.json"
    location.write_text(content)
    capsys.readouterr()
    cfg = load_config(cfg_path)  # does not raise
    [line] = [x for x in capsys.readouterr().err.splitlines() if str(location) in x]
    assert line.startswith("WARNING: ") and "remove it" in line and "next record writes it again" in line
    from omop_agent.pipeline import Pipeline

    logged: list[str] = []
    p = Pipeline(cfg, log=logged.append)
    try:
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) is None
    finally:
        p.close()
    [msg] = [x for x in logged if "not updated" in x]
    assert str(location) in msg and "remove it" in msg and "next record writes it again" in msg


def test_a_location_that_cannot_be_saved_stops_the_record_before_anything_is_written(tmp_path, monkeypatch):
    """The location is saved before the entries are written: a workspace that cannot hold it gets no
    entries it could not find again. Nothing stays shared after the memory then moves together with
    a privacy change."""
    from omop_agent.pipeline import Pipeline
    from omop_agent.vocab import memory as memory_module

    def full(*a, **k):
        raise OSError(28, "No space left on device")

    real = memory_module.save_location
    monkeypatch.setattr(memory_module, "save_location", full)
    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    logged: list[str] = []
    p = Pipeline(load_config(cfg_path), log=logged.append)
    try:
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) is None
        [event] = [e for e in p.ws.read_audit() if e["event"] == "mapping_memory_failed"]
        assert "not saved" in event["error"] and "nothing was written" in event["error"]
        assert not [e for e in p.ws.read_audit() if e["event"] == "mapping_memory_recorded"]
    finally:
        p.close()
    assert any("not saved" in x and "nothing was written" in x for x in logged)
    monkeypatch.setattr(memory_module, "save_location", real)
    _replay_project(tmp_path / "projA", tmp_path / "other.sqlite", min_cell_count=11)
    load_config(cfg_path)
    shared = _shared(memory) if memory.exists() else {}
    assert not [e for entries in shared.values() for e in entries if e[1] == 1]


def test_a_memory_path_that_cannot_be_resolved_is_compared_as_written(tmp_path, monkeypatch, capsys):
    """Python 3.11 and 3.12 raise RuntimeError for a symlink loop in Path.resolve() (emulated here,
    for paths under a real loop): a config load does not fail on a recorded location under one, and
    paths that cannot be resolved are compared as written."""
    from omop_agent.vocab.memory import _same_file

    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    resolve = type(Path()).resolve

    def as_in_312(self, strict=False):
        if str(self).startswith(str(loop)):
            raise RuntimeError(f"Symlink loop from {str(self)!r}")
        return resolve(self, strict)

    monkeypatch.setattr(type(Path()), "resolve", as_in_312)
    location = Path(key) / "mapping_memory.json"
    location.write_text(json.dumps({"memory_path": str(loop / "m.sqlite"), "project": key}))
    load_config(cfg_path)  # does not raise
    assert "Traceback" not in capsys.readouterr().err
    assert _same_file(loop / "m.sqlite", loop / "m.sqlite") == (True, False)
    assert _same_file(loop / "m.sqlite", memory) == (False, False)


def test_a_path_that_cannot_be_resolved_is_logged_once_however_often_the_config_loads(tmp_path, monkeypatch, caplog):
    """The web app loads every project's config on each page: the warning is logged once per pair
    of paths, and the comparison is still made, as written, on every load."""
    from omop_agent.vocab.memory import _same_file

    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    resolve = type(Path()).resolve

    def as_in_312(self, strict=False):
        if str(self).startswith(str(loop)):
            raise RuntimeError(f"Symlink loop from {str(self)!r}")
        return resolve(self, strict)

    monkeypatch.setattr(type(Path()), "resolve", as_in_312)
    (Path(key) / "mapping_memory.json").write_text(json.dumps({"memory_path": str(loop / "m.sqlite"), "project": key}))
    with caplog.at_level("WARNING"):
        for _ in range(3):
            load_config(cfg_path)
        assert _same_file(loop / "m.sqlite", memory) == (False, False)  # still compared, as written
        assert len([r for r in caplog.records if "could not be resolved" in r.getMessage()]) == 1
        _same_file(loop / "other.sqlite", memory)  # another pair is logged
        assert len([r for r in caplog.records if "could not be resolved" in r.getMessage()]) == 2


def test_the_location_file_is_written_to_disk_before_it_replaces_the_old_one(tmp_path, monkeypatch):
    from omop_agent import fsutil
    from omop_agent.vocab.memory import save_location

    synced: list[int] = []
    real = fsutil.os.fsync
    monkeypatch.setattr(fsutil.os, "fsync", lambda fd: (synced.append(fd), real(fd))[1])
    save_location(tmp_path, tmp_path / "m.sqlite", str(tmp_path))
    assert synced


def test_a_location_file_with_keys_it_does_not_use_is_read(tmp_path):
    from omop_agent.vocab.memory import recorded_location

    (tmp_path / "mapping_memory.json").write_text(json.dumps(
        {"memory_path": "/m.sqlite", "project": "/p/k", "fingerprint": "f", "later": 1}))
    assert recorded_location(tmp_path) == {"memory_path": "/m.sqlite", "project": "/p/k"}


def test_every_privacy_setting_is_decided_for_the_fingerprint():
    """A setting added to ``privacy`` must be put in one of the two sets: whether it changes what
    may be shared is a decision, not a default."""
    from omop_agent.config import PrivacyConfig
    from omop_agent.vocab.memory import _NOT_SHARING, _SHARING_SETTINGS

    assert _NOT_SHARING == set()
    assert set(PrivacyConfig.model_fields) == _SHARING_SETTINGS | _NOT_SHARING


def test_a_memory_path_reached_through_a_symlink_is_the_same_location(tmp_path):
    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    (tmp_path / "link.sqlite").symlink_to(memory)
    load_config(_replay_project(tmp_path / "projA", tmp_path / "link.sqlite"))
    assert _shared(memory) == {key: [("AL", 1)]}


# ---- every early return of a record leaves nothing shared -------------------------------------------
def _fail_save(monkeypatch, memory_module, cfg_path):
    monkeypatch.setattr(memory_module, "save_location", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device")))


def _fail_withhold_previous(monkeypatch, memory_module, cfg_path):
    monkeypatch.setattr(memory_module, "withhold_previous",
                        lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))


def _unreadable_location(monkeypatch, memory_module, cfg_path):
    (Path(load_config(cfg_path).workdir) / "mapping_memory.json").write_text("[]")


@pytest.mark.parametrize("fail,withheld,said", [
    (_fail_save, True, "withheld from other projects' prompts until a record succeeds"),
    (_fail_withhold_previous, False, "are still offered to other projects' prompts"),
    (_unreadable_location, False, "may still be offered to other projects' prompts"),
], ids=["location not saved", "earlier location not withheld", "location unreadable"])
def test_a_record_that_stops_early_leaves_none_of_the_projects_entries_shared(tmp_path, monkeypatch, fail,
                                                                               withheld, said):
    """The privacy review no longer holds while the settings are unchanged (so a config load
    withholds nothing), and the record stops before it writes: the project's entries here are
    withheld from other projects' prompts all the same. The audit says the entries are withheld
    only when none can still be offered: not when an earlier location could not be withheld (or
    read), which the log says."""
    from omop_agent.pipeline import Pipeline
    from omop_agent.vocab import memory as memory_module

    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    assert _shared(memory) == {key: [("AL", 1)]}
    monkeypatch.setattr(Pipeline, "_privacy_holds", lambda self: False)
    fail(monkeypatch, memory_module, cfg_path)
    logged: list[str] = []
    p = Pipeline(load_config(cfg_path), log=logged.append)
    try:
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) is None
        [event] = [e for e in p.ws.read_audit() if e["event"] == "mapping_memory_failed"]
    finally:
        p.close()
    assert _shared(memory) == {key: [("AL", 0)]}
    assert event["withheld"] is withheld
    assert any("not updated" in x and said in x for x in logged)
    if withheld:
        assert not any("offered" in x for x in logged)


def _lock(path):
    """Another process's write transaction on the SQLite file at ``path``."""
    c = sqlite3.connect(path, timeout=0, isolation_level=None)
    c.execute("BEGIN EXCLUSIVE")
    return c


def test_a_record_that_cannot_withhold_the_earlier_location_says_its_entries_are_still_offered(tmp_path, monkeypatch):
    """The memory moved, and the earlier file is held by another process: its entries are still
    offered to other projects' prompts, and the audit and log say so."""
    import functools

    from omop_agent.pipeline import Pipeline
    from omop_agent.vocab import memory as memory_module

    a, b = tmp_path / "a.sqlite", tmp_path / "b.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", a)
    key = _record(cfg_path)
    data = json.loads(cfg_path.read_text())
    data["mapping"]["memory_path"] = str(b)
    cfg_path.write_text(json.dumps(data))
    monkeypatch.setattr(Pipeline, "_privacy_holds", lambda self: True)
    monkeypatch.setattr(memory_module, "withhold_previous", functools.partial(memory_module.withhold_previous, timeout=1))
    monkeypatch.setattr(memory_module, "withhold_recorded", functools.partial(memory_module.withhold_recorded, timeout=1))
    logged: list[str] = []
    lock = _lock(a)  # from before the config load, whose own withhold it stops too
    try:
        p = Pipeline(load_config(cfg_path), log=logged.append)
        try:
            assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) is None
            [event] = [e for e in p.ws.read_audit() if e["event"] == "mapping_memory_failed"]
        finally:
            p.close()
    finally:
        lock.rollback()
        lock.close()
    assert _shared(a) == {key: [("AL", 1)]}  # still offered
    assert event["withheld"] is False
    assert any("not updated" in x and "still offered to other projects' prompts" in x for x in logged)


def test_a_record_that_fails_after_withholding_first_says_the_entries_are_withheld(tmp_path, monkeypatch):
    """The entries are withheld first; the record's own write then fails: the audit and log say
    they are withheld, as the file shows."""
    from omop_agent.pipeline import Pipeline

    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    monkeypatch.setattr(Pipeline, "_privacy_holds", lambda self: True)
    real = MappingMemory._write_conn
    calls: list[int] = []

    def second_fails(self, *a, **k):  # the first is the withhold-first, the next the record's
        calls.append(1)
        if len(calls) >= 2:
            raise sqlite3.OperationalError("database is locked")
        return real(self, *a, **k)

    monkeypatch.setattr(MappingMemory, "_write_conn", second_fails)
    logged: list[str] = []
    p = Pipeline(load_config(cfg_path), log=logged.append)
    try:
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) is None
        [event] = [e for e in p.ws.read_audit() if e["event"] == "mapping_memory_failed"]
    finally:
        p.close()
    monkeypatch.setattr(MappingMemory, "_write_conn", real)
    assert len(calls) >= 2
    assert _shared(memory) == {key: [("AL", 0)]}
    assert event["withheld"] is True
    assert any("not updated" in x and "withheld from other projects' prompts" in x for x in logged)
    assert not any("offered" in x for x in logged)


def test_a_record_that_cannot_withhold_first_says_the_entries_are_still_offered(tmp_path, monkeypatch):
    from omop_agent.pipeline import Pipeline
    from omop_agent.vocab.memory import MappingMemory

    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    _record(cfg_path)
    monkeypatch.setattr(MappingMemory, "withhold",
                        lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    logged: list[str] = []
    p = Pipeline(load_config(cfg_path), log=logged.append)
    try:
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) is None
        [event] = [e for e in p.ws.read_audit() if e["event"] == "mapping_memory_failed"]
    finally:
        p.close()
    assert event["withheld"] is False
    assert any("still offered to other projects' prompts" in x for x in logged)



def test_a_record_that_fails_where_the_file_appeared_after_the_check_says_the_entries_are_still_offered(
        tmp_path, monkeypatch):
    """The memory file is not there when the record withholds first (another process writes it
    just after), and the record then fails before it can withhold: the entries the file holds are
    still offered, and the audit and log say so."""
    from omop_agent.pipeline import Pipeline

    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    monkeypatch.setattr(Pipeline, "_privacy_holds", lambda self: True)
    logged: list[str] = []
    p = Pipeline(load_config(cfg_path), log=logged.append)
    exists = type(Path()).exists
    monkeypatch.setattr(type(Path()), "exists",
                        lambda self, **k: False if str(self) == str(memory) else exists(self, **k))
    monkeypatch.setattr(MappingMemory, "_write_conn",
                        lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    try:
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) is None
        [event] = [e for e in p.ws.read_audit() if e["event"] == "mapping_memory_failed"]
    finally:
        p.close()
    monkeypatch.undo()
    assert _shared(memory) == {key: [("AL", 1)]}
    assert event["withheld"] is False
    assert any("not updated" in x and "still offered to other projects' prompts" in x for x in logged)


def _run_record(cfg_path):
    """One record with the privacy review holding: (the audit event of its failure, its log)."""
    from omop_agent.pipeline import Pipeline

    logged: list[str] = []
    p = Pipeline(load_config(cfg_path), log=logged.append)
    try:
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) is None
        [event] = [e for e in p.ws.read_audit() if e["event"] == "mapping_memory_failed"]
    finally:
        p.close()
    return event, logged


def test_a_record_into_a_moved_memory_whose_folder_cannot_be_made_says_nothing_is_offered(tmp_path, monkeypatch):
    """The memory moves to a path whose folder cannot be made (a file is in the way): the entries at
    the earlier location are withheld, none exist at the new one, and the audit and log say so."""
    from omop_agent.pipeline import Pipeline

    a = tmp_path / "a.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", a)
    key = _record(cfg_path)
    (tmp_path / "blocker").write_text("x")
    b = tmp_path / "blocker" / "b.sqlite"
    data = json.loads(cfg_path.read_text())
    data["mapping"]["memory_path"] = str(b)
    cfg_path.write_text(json.dumps(data))
    monkeypatch.setattr(Pipeline, "_privacy_holds", lambda self: True)
    event, logged = _run_record(cfg_path)
    assert _shared(a) == {key: [("AL", 0)]} and not b.exists()
    assert event["withheld"] is True
    assert any("not updated" in x and "withheld from other projects' prompts" in x for x in logged)
    assert not any("offered" in x for x in logged + [event["error"]])


def test_a_first_record_into_a_memory_whose_folder_cannot_be_made_says_nothing_is_offered(tmp_path, monkeypatch):
    from omop_agent.pipeline import Pipeline

    (tmp_path / "blocker").write_text("x")
    b = tmp_path / "blocker" / "b.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", b)
    monkeypatch.setattr(Pipeline, "_privacy_holds", lambda self: True)
    event, logged = _run_record(cfg_path)
    assert not b.exists()
    assert event["withheld"] is True
    assert not any("offered" in x for x in logged + [event["error"]])


def test_a_location_not_saved_where_the_file_appeared_after_the_check_says_the_entries_are_still_offered(
        tmp_path, monkeypatch):
    """The memory file is not there when the record withholds first, and the location then cannot
    be saved: the entries the file holds are still offered, and the audit and log say so."""
    from omop_agent.pipeline import Pipeline
    from omop_agent.vocab import memory as memory_module

    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    monkeypatch.setattr(Pipeline, "_privacy_holds", lambda self: True)
    cfg = load_config(cfg_path)
    exists = type(Path()).exists
    monkeypatch.setattr(type(Path()), "exists",
                        lambda self, **k: False if str(self) == str(memory) else exists(self, **k))
    monkeypatch.setattr(memory_module, "save_location",
                        lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, "Permission denied")))
    logged: list[str] = []
    p = Pipeline(cfg, log=logged.append)
    try:
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) is None
        [event] = [e for e in p.ws.read_audit() if e["event"] == "mapping_memory_failed"]
    finally:
        p.close()
    monkeypatch.undo()
    assert _shared(memory) == {key: [("AL", 1)]}
    assert event["withheld"] is False
    assert [x for x in logged if "not updated" in x and "still offered to other projects' prompts" in x]
    assert len([x for x in logged if "not updated" in x]) == 1


def test_a_first_record_that_cannot_save_its_location_says_nothing_is_offered(tmp_path, monkeypatch):
    """No memory file at the path and none ever written by the project: nothing of it is offered."""
    from omop_agent.pipeline import Pipeline
    from omop_agent.vocab import memory as memory_module

    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    monkeypatch.setattr(Pipeline, "_privacy_holds", lambda self: True)
    _fail_save(monkeypatch, memory_module, cfg_path)
    logged: list[str] = []
    p = Pipeline(load_config(cfg_path), log=logged.append)
    try:
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) is None
        [event] = [e for e in p.ws.read_audit() if e["event"] == "mapping_memory_failed"]
    finally:
        p.close()
    assert not memory.exists()
    assert event["withheld"] is True
    assert not [x for x in logged if "still offered" in x]


def _repoint(link, how, tmp_path):
    """Point the symlink ``link`` (the memory path) somewhere no file can be written."""
    os.unlink(link)
    if how == "missing folder":  # ENOENT
        os.symlink(tmp_path / "gone" / "m.sqlite", link)
    elif how == "file for a folder":  # ENOTDIR
        (tmp_path / "blocker").write_text("x")
        os.symlink(tmp_path / "blocker" / "m.sqlite", link)
    else:  # ELOOP
        os.symlink(tmp_path / "loop2", link)
        os.symlink(link, tmp_path / "loop2")


@pytest.mark.parametrize("location", ["saved", "none: recorded before locations were kept", "unreadable"])
@pytest.mark.parametrize("how", ["missing folder", "file for a folder", "symlink loop"])
def test_a_memory_path_that_no_longer_leads_to_the_file_finds_the_file_it_wrote_again(
        tmp_path, monkeypatch, how, location):
    """The project wrote through a symlink, which now leads nowhere a file can be: the file it wrote
    is found again by the identity its record names and withheld, and the audit and log say so. A
    location that cannot be read stops the record: it may name a file no record names, so the audit
    and log do not say all are withheld."""
    from omop_agent.pipeline import Pipeline

    real = tmp_path / "share" / "m.sqlite"
    real.parent.mkdir()
    link = tmp_path / "m.sqlite"
    os.symlink(real, link)
    cfg_path = _replay_project(tmp_path / "projA", link)
    key = _record(cfg_path)
    if location.startswith("none"):  # a project that recorded before the workspace kept the location
        (Path(key) / "mapping_memory.json").unlink()
    elif location == "unreadable":
        (Path(key) / "mapping_memory.json").write_text("{not json")
    _repoint(link, how, tmp_path)
    monkeypatch.setattr(Pipeline, "_privacy_holds", lambda self: True)
    event, logged = _run_record(cfg_path)
    assert _shared(real) == {key: [("AL", 0)]}
    if location == "unreadable":
        assert event["withheld"] is False
        assert any("not updated" in x and "may still be offered to other projects' prompts" in x for x in logged)
    else:
        assert event["withheld"] is True
        assert any("not updated" in x and "withheld from other projects' prompts" in x for x in logged)
        assert not any("offered" in x for x in logged)


def test_a_memory_path_that_cannot_be_used_as_a_path_is_logged_not_raised(tmp_path, monkeypatch):
    """A record is logged, never fatal: a memory path the system cannot take (a NUL byte in it) too."""
    from omop_agent.pipeline import Pipeline

    cfg_path = _replay_project(tmp_path / "projA", tmp_path / "m\0.sqlite")
    monkeypatch.setattr(Pipeline, "_privacy_holds", lambda self: True)
    event, logged = _run_record(cfg_path)
    assert event["withheld"] is False  # in doubt
    assert any("not updated" in x and "still offered to other projects' prompts" in x for x in logged)


def test_a_memory_path_changed_to_one_that_cannot_be_used_is_logged_not_raised(tmp_path, monkeypatch):
    """A project that recorded, whose memory path is then changed to one the system cannot take: its
    config still loads, its earlier entries are withheld (the paths cannot be compared), and the
    record is logged."""
    from omop_agent.pipeline import Pipeline

    memory = tmp_path / "m.sqlite"
    key = _record(_replay_project(tmp_path / "projA", memory))
    cfg_path = _replay_project(tmp_path / "projA", tmp_path / "m\0.sqlite")
    monkeypatch.setattr(Pipeline, "_privacy_holds", lambda self: True)
    event, logged = _run_record(cfg_path)
    assert event["withheld"] is False  # in doubt
    assert any("not updated" in x and "still offered to other projects' prompts" in x for x in logged)
    assert _shared(memory) == {key: [("AL", 0)]}  # withheld at the earlier location


@pytest.mark.parametrize("fail", ["location unreadable", "earlier location not withheld"])
def test_a_record_that_stops_before_saving_the_location_says_what_the_file_still_offers(tmp_path, monkeypatch, fail):
    """The file is not there when the record withholds first (another process writes it just
    after), and the record then stops: the log does not say the entries here are withheld."""
    from omop_agent.pipeline import Pipeline
    from omop_agent.vocab import memory as memory_module

    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    monkeypatch.setattr(Pipeline, "_privacy_holds", lambda self: True)
    cfg = load_config(cfg_path)
    if fail == "location unreadable":
        (Path(key) / "mapping_memory.json").write_text("{not json")
    else:
        monkeypatch.setattr(memory_module, "withhold_previous",
                            lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    exists = type(Path()).exists
    monkeypatch.setattr(type(Path()), "exists",
                        lambda self, **k: False if str(self) == str(memory) else exists(self, **k))
    logged: list[str] = []
    p = Pipeline(cfg, log=logged.append)
    try:
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) is None
        [event] = [e for e in p.ws.read_audit() if e["event"] == "mapping_memory_failed"]
    finally:
        p.close()
    monkeypatch.undo()
    assert _shared(memory) == {key: [("AL", 1)]}
    assert event["withheld"] is False
    assert any("its entries here are still offered to other projects' prompts" in x for x in logged)
    assert not any("are withheld" in x for x in logged)


def test_a_memory_file_that_is_gone_from_its_path_is_recreated_and_said_to_be(tmp_path, monkeypatch):
    """The folder of the memory was renamed (or a share unmounted): the record writes a new file
    there, and the log and audit say the earlier copy, wherever it is now, may still offer entries."""
    from omop_agent.pipeline import Pipeline

    memory = tmp_path / "share" / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    (tmp_path / "share").rename(tmp_path / "share2")
    monkeypatch.setattr(Pipeline, "_privacy_holds", lambda self: True)
    logged: list[str] = []
    p = Pipeline(load_config(cfg_path), log=logged.append)
    try:
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) == 1
        events = [e for e in p.ws.read_audit() if e["event"] == "mapping_memory_missing"]
    finally:
        p.close()
    assert _shared(tmp_path / "share2" / "m.sqlite") == {key: [("AL", 1)]}
    assert [set(e) - {"ts"} for e in events] == [{"event", "path"}] and events[0]["path"] == str(memory)
    assert any("was not there" in x and "may still be offered to other projects' prompts" in x for x in logged)


def test_a_first_record_does_not_say_a_memory_file_was_missing(tmp_path, monkeypatch):
    from omop_agent.pipeline import Pipeline

    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    monkeypatch.setattr(Pipeline, "_privacy_holds", lambda self: True)
    logged: list[str] = []
    p = Pipeline(load_config(cfg_path), log=logged.append)
    try:
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) == 1
        assert not [e for e in p.ws.read_audit() if e["event"] == "mapping_memory_missing"]
    finally:
        p.close()
    assert not any("was not there" in x for x in logged)


def test_whether_a_memory_file_offers_a_projects_entries_is_read_from_it_and_in_doubt_is_yes(tmp_path, monkeypatch):
    key = "/p/a/work"
    memory = MappingMemory(tmp_path / "m.sqlite")
    assert memory.offered(key) is False  # no file
    junk = tmp_path / "junk.sqlite"
    junk.write_bytes(b"not a database, just text" * 100)
    assert MappingMemory(junk).offered(key) is True
    old = tmp_path / "old.sqlite"  # an earlier release's table, without values_to_llm: nothing is shared
    with sqlite3.connect(old) as c:
        c.execute("CREATE TABLE mapping (project TEXT, source_code TEXT)")
        c.execute("INSERT INTO mapping VALUES (?, 'AL')", (key,))
    c.close()
    assert MappingMemory(old).offered(key) is False
    assert MappingMemory(tmp_path / "m\0.sqlite").offered(key) is True
    assert MappingMemory(tmp_path / "m\ud800.sqlite").offered(key) is True
    stat = os.stat
    denied = tmp_path / "denied.sqlite"

    def no_access(path, *a, **k):
        if str(path) == str(denied):
            raise PermissionError(13, "Permission denied")
        return stat(path, *a, **k)

    monkeypatch.setattr(os, "stat", no_access)
    assert MappingMemory(denied).offered(key) is True


def test_a_withhold_because_a_path_could_not_be_resolved_says_so(tmp_path, monkeypatch, caplog, capsys):
    """A recorded memory path that cannot be resolved is compared as written (fail closed): the
    withhold it leads to is logged and audited as that, not as a change of the memory location."""
    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    link = tmp_path / "link.sqlite"
    link.symlink_to(memory)
    resolve = type(Path()).resolve
    failed: list[str] = []

    def fails_for_link(self, strict=False):  # once: the comparison fails, the withhold that follows opens it
        if str(self) == str(link) and not failed:
            failed.append(str(self))
            raise OSError(2, "No such file or directory")  # e.g. a relative path whose folder is gone
        return resolve(self, strict)

    monkeypatch.setattr(type(Path()), "resolve", fails_for_link)
    (Path(key) / "mapping_memory.json").write_text(json.dumps({"memory_path": str(link), "project": key}))
    capsys.readouterr()
    with caplog.at_level("WARNING"):
        load_config(cfg_path)
    assert any("could not be resolved" in r.getMessage() for r in caplog.records)
    events = [json.loads(x) for x in (Path(key) / "audit.jsonl").read_text().splitlines()]
    [event] = [e for e in events if e["event"] == "mapping_memory_withheld"]
    assert "could not be resolved" in event["why"] and event["why"] != "memory location changed"
    assert "could not be resolved" in capsys.readouterr().err  # said on stderr with the withhold
    assert _shared(memory) == {key: [("AL", 0)]}  # compared as written: withheld, the safe way


# ---- every memory file a project recorded to: found again by its identity, withheld, and only then said withheld --
_IDENTITY_FIELDS = ("resolved", "st_dev", "st_ino", "project")


def _as_recorded_before_this_release(workdir) -> None:
    """The workspace as an earlier release left it: no location file, no file identity in the audit."""
    (Path(workdir) / "mapping_memory.json").unlink(missing_ok=True)
    audit = Path(workdir) / "audit.jsonl"
    events = [json.loads(line) for line in audit.read_text().splitlines() if line.strip()]
    for e in events:
        if e.get("event") == "mapping_memory_recorded":
            for k in _IDENTITY_FIELDS:
                e.pop(k, None)
    audit.write_text("".join(json.dumps(e) + "\n" for e in events))


def _no_space(*a, **k):
    raise OSError(28, "No space left on device")


def _record_fails(monkeypatch, how):
    from omop_agent.vocab import memory as memory_module

    if how == "save_location":
        monkeypatch.setattr(memory_module, "save_location", _no_space)
    else:  # the record's own first transaction withheld the entries in the file, then it failed
        def record(self, *a, **k):
            raise memory_module.MemoryWriteError(OSError(28, "No space left on device"), withheld=True)
        monkeypatch.setattr(memory_module.MappingMemory, "record", record)


def _lines(audit_log: Path) -> list[str]:
    return audit_log.read_text().splitlines() if audit_log.exists() else []


def _record_or_fail(cfg_path, monkeypatch, fail=None):
    """One record, the privacy review holding, failing as ``fail`` says (None: not at all): (its
    return, its mapping_memory events, its log); the patches are undone after it."""
    from omop_agent.pipeline import Pipeline

    with monkeypatch.context() as m:
        m.setattr(Pipeline, "_privacy_holds", lambda self: True)
        if fail:
            _record_fails(m, fail)
        logged: list[str] = []
        p = Pipeline(load_config(cfg_path), log=logged.append)
        try:
            before = len(_lines(p.ws.audit_log))
            n = p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)])
            events = [json.loads(x) for x in _lines(p.ws.audit_log)[before:]]
            events = [e for e in events if e["event"].startswith("mapping_memory")]
        finally:
            p.close()
    return n, events, logged


def _says(event, logged, withheld: bool) -> None:
    """The audit's flag and the log say the same: withheld, or that some entries may still be offered."""
    assert event["event"] == "mapping_memory_failed" and event["withheld"] is withheld
    line = [x for x in logged if "not updated" in x][-1]
    assert ("may still be offered" in line or "still offered" in line) is (not withheld), line


@pytest.mark.parametrize("before", ["location removed", "recorded before this release"])
@pytest.mark.parametrize("new_exists", [False, True])
@pytest.mark.parametrize("fail", ["save_location", "record"])
def test_a_memory_path_changed_without_a_saved_location_withholds_the_earlier_file(
        tmp_path, monkeypatch, fail, new_exists, before):
    """The project recorded at A, its workspace keeps no location (an earlier release's), and its memory
    path is now B: A is found from the audit log and withheld, and the failed record at B says
    withheld only when A's identity was known."""
    a = tmp_path / "a" / "m.sqlite"
    a.parent.mkdir()
    b = tmp_path / "b" / "m.sqlite"
    b.parent.mkdir()
    key = _record(_replay_project(tmp_path / "projA", a))
    if before == "location removed":
        (Path(key) / "mapping_memory.json").unlink()
    else:
        _as_recorded_before_this_release(key)
    if new_exists:
        _record(_replay_project(tmp_path / "projB", b))
    n, events, logged = _record_or_fail(_replay_project(tmp_path / "projA", b), monkeypatch, fail)
    assert n is None
    assert _shared(a) == {key: [("AL", 0)]}
    _says(events[-1], logged, withheld=before == "location removed")


@pytest.mark.parametrize("before", ["location removed", "recorded before this release"])
def test_a_success_at_the_new_memory_path_withholds_the_earlier_file(tmp_path, monkeypatch, before):
    a = tmp_path / "a" / "m.sqlite"
    a.parent.mkdir()
    b = tmp_path / "b" / "m.sqlite"
    b.parent.mkdir()
    key = _record(_replay_project(tmp_path / "projA", a))
    if before == "location removed":
        (Path(key) / "mapping_memory.json").unlink()
    else:
        _as_recorded_before_this_release(key)
    cfg_path = _replay_project(tmp_path / "projA", b)
    assert _record_or_fail(cfg_path, monkeypatch)[0] == 1
    assert _shared(a) == {key: [("AL", 0)]} and _shared(b) == {key: [("AL", 1)]}
    n, events, logged = _record_or_fail(cfg_path, monkeypatch, "save_location")
    _says(events[-1], logged, withheld=before == "location removed")
    assert not [e for e in _audit_events(key) if e["event"] == "mapping_memory_missing"]  # A was elsewhere


def _audit_events(workdir) -> list[dict]:
    return [json.loads(x) for x in _lines(Path(workdir) / "audit.jsonl")]


@pytest.mark.parametrize("old_file", ["where it was", "moved away"])
def test_a_symlink_repointed_at_another_existing_file_finds_the_file_it_wrote_by_its_identity(
        tmp_path, monkeypatch, old_file):
    """The project wrote through a symlink, which now leads to another memory file: the file it wrote
    is withheld where its identity is found, and the record says withheld only then."""
    real = tmp_path / "share" / "m.sqlite"
    real.parent.mkdir()
    other = tmp_path / "other" / "m.sqlite"
    other.parent.mkdir()
    link = tmp_path / "m.sqlite"
    os.symlink(real, link)
    cfg_path = _replay_project(tmp_path / "projA", link)
    key = _record(cfg_path)
    _record(_replay_project(tmp_path / "projB", other))
    os.unlink(link)
    os.symlink(other, link)
    if old_file == "moved away":
        real.parent.rename(tmp_path / "share.old")
        real = tmp_path / "share.old" / "m.sqlite"
    n, events, logged = _record_or_fail(cfg_path, monkeypatch, "save_location")
    if old_file == "where it was":
        assert _shared(real) == {key: [("AL", 0)]}
        _says(events[-1], logged, withheld=True)
    else:
        assert _shared(real) == {key: [("AL", 1)]}
        _says(events[-1], logged, withheld=False)


def test_a_failed_record_into_the_same_file_says_withheld(tmp_path, monkeypatch):
    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    n, events, logged = _record_or_fail(cfg_path, monkeypatch, "save_location")
    assert _shared(memory) == {key: [("AL", 0)]}
    _says(events[-1], logged, withheld=True)


@pytest.mark.parametrize("location", ["kept", "removed"])
def test_a_record_known_only_from_an_earlier_release_leaves_it_unknown(tmp_path, monkeypatch, location):
    """An earlier release's record names a path, not the file: what it wrote may be elsewhere now."""
    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    loc = (Path(key) / "mapping_memory.json").read_text()
    _as_recorded_before_this_release(key)
    if location == "kept":
        (Path(key) / "mapping_memory.json").write_text(loc)
    n, events, logged = _record_or_fail(cfg_path, monkeypatch, "save_location")
    assert _shared(memory) == {key: [("AL", 0)]}
    _says(events[-1], logged, withheld=False)


def test_an_earlier_file_whose_identity_cannot_be_read_is_unknown(tmp_path, monkeypatch):
    from omop_agent.vocab import memory as memory_module

    a = tmp_path / "a" / "m.sqlite"
    a.parent.mkdir()
    key = _record(_replay_project(tmp_path / "projA", a))
    (Path(key) / "mapping_memory.json").unlink()
    stat = os.stat

    def denied(path, *args, **kwargs):
        if str(path).startswith(str(a.parent)):
            raise PermissionError(13, "Permission denied", str(path))
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(memory_module.os, "stat", denied)
    n, events, logged = _record_or_fail(_replay_project(tmp_path / "projA", tmp_path / "b.sqlite"), monkeypatch,
                                        "save_location")
    _says(events[-1], logged, withheld=False)
    failed = [e for e in events if e["event"] == "mapping_memory_withhold_failed"]
    assert [(e["path"], e["error"]) for e in failed] == [(str(a), "PermissionError")]
    assert any(str(a) in x and "could not be withheld" in x and "may still be offered" in x for x in logged)


def test_every_earlier_file_is_withheld_not_only_the_last(tmp_path, monkeypatch):
    """A1 could not be reached when the project moved on to A2; it can again when the project is at B."""
    a1 = tmp_path / "a1" / "m.sqlite"
    a1.parent.mkdir()
    a2 = tmp_path / "a2" / "m.sqlite"
    a2.parent.mkdir()
    key = _record(_replay_project(tmp_path / "projA", a1))
    a1.parent.rename(tmp_path / "a1.away")
    assert _record_or_fail(_replay_project(tmp_path / "projA", a2), monkeypatch)[0] == 1
    (tmp_path / "a1.away").rename(a1.parent)
    assert _shared(a1) == {key: [("AL", 1)]}
    n, events, logged = _record_or_fail(_replay_project(tmp_path / "projA", tmp_path / "b.sqlite"), monkeypatch,
                                        "save_location")
    assert _shared(a1) == {key: [("AL", 0)]} and _shared(a2) == {key: [("AL", 0)]}
    _says(events[-1], logged, withheld=True)


def test_a_record_names_the_file_it_wrote_by_its_identity(tmp_path, monkeypatch):
    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    n, events, logged = _record_or_fail(cfg_path, monkeypatch)
    [event] = [e for e in events if e["event"] == "mapping_memory_recorded"]
    st = os.stat(memory)
    assert (event["resolved"], event["st_dev"], event["st_ino"]) == (str(memory.resolve()), st.st_dev, st.st_ino)
    assert event["project"] == str(Path(load_config(cfg_path).workdir)) and event["path"] == str(memory)


def test_the_identity_of_a_file_that_cannot_be_read_is_none(tmp_path):
    from omop_agent.vocab.memory import file_identity

    memory = tmp_path / "m.sqlite"
    memory.write_bytes(b"")
    st = os.stat(memory)
    assert file_identity(memory) == {"resolved": str(memory.resolve()), "st_dev": st.st_dev, "st_ino": st.st_ino}
    assert file_identity(tmp_path / "gone.sqlite") is None
    assert file_identity(tmp_path / "m\0.sqlite") is None


@pytest.mark.parametrize("line", ["[1, 2]", '{"event": "mapping_memory_rec'])
def test_an_audit_line_that_is_not_an_object_is_unknown_not_raised(tmp_path, monkeypatch, line):
    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    key = _record(cfg_path)
    (Path(key) / "mapping_memory.json").unlink()
    with (Path(key) / "audit.jsonl").open("a") as fh:
        fh.write(line + "\n")
    n, events, logged = _record_or_fail(cfg_path, monkeypatch, "save_location")
    _says(events[-1], logged, withheld=False)
    assert _record_or_fail(cfg_path, monkeypatch)[0] == 1


def test_a_memory_file_never_written_is_not_said_to_be_missing(tmp_path, monkeypatch):
    """The first record saved the location, then failed before any file was made: the next one makes
    the file, and nothing was missing."""
    memory = tmp_path / "m.sqlite"
    cfg_path = _replay_project(tmp_path / "projA", memory)
    assert _record_or_fail(cfg_path, monkeypatch, "record")[0] is None
    assert not memory.exists()
    n, events, logged = _record_or_fail(cfg_path, monkeypatch)
    assert n == 1
    assert [e["event"] for e in events] == ["mapping_memory_recorded"]
    assert not [x for x in logged if "was not there" in x]


@pytest.mark.parametrize("now", ["another file", "the same file"])
def test_a_moved_workspace_withholds_what_it_recorded_under_its_earlier_key(tmp_path, monkeypatch, now):
    """The project's folder moved and its workspace keeps no location: the file it recorded to is
    found from the audit log, and its entries are withheld under the key they were written under."""
    import shutil

    a = tmp_path / "a" / "m.sqlite"
    a.parent.mkdir()
    key = _record(_replay_project(tmp_path / "projA", a))
    shutil.move(tmp_path / "projA", tmp_path / "projC")
    (tmp_path / "projC" / "work" / "mapping_memory.json").unlink()
    n, events, logged = _record_or_fail(
        _replay_project(tmp_path / "projC", tmp_path / "b.sqlite" if now == "another file" else a), monkeypatch,
        "save_location")
    assert _shared(a) == {key: [("AL", 0)]}
    _says(events[-1], logged, withheld=True)


def test_a_copied_workspace_leaves_what_the_project_it_was_copied_from_recorded(tmp_path, monkeypatch):
    """A copied workspace's audit log names the records of the project it was copied from, which keeps
    its entries under its own settings: they are not withheld, and the copy, which recorded nothing,
    has nothing offered."""
    import shutil

    a = tmp_path / "a" / "m.sqlite"
    a.parent.mkdir()
    key = _record(_replay_project(tmp_path / "projA", a))
    shutil.copytree(tmp_path / "projA", tmp_path / "projB")
    n, events, logged = _record_or_fail(_replay_project(tmp_path / "projB", tmp_path / "b.sqlite"), monkeypatch,
                                        "save_location")
    assert _shared(a) == {key: [("AL", 1)]}
    _says(events[-1], logged, withheld=False)  # a copy cannot be told from a moved workspace


def test_an_audit_log_that_cannot_be_read_leaves_every_earlier_file_unknown(tmp_path, monkeypatch):
    """The record still runs; the audit's flag says nothing is known withheld."""
    from omop_agent.pipeline import Pipeline
    from omop_agent.vocab import memory as memory_module

    a = tmp_path / "a" / "m.sqlite"
    a.parent.mkdir()
    key = _record(_replay_project(tmp_path / "projA", a))
    (Path(key) / "mapping_memory.json").unlink()
    audit = Path(key) / "audit.jsonl"
    with audit.open("ab") as fh:
        fh.write(b"\xff\xfe not text\n")
    monkeypatch.setattr(Pipeline, "_privacy_holds", lambda self: True)
    monkeypatch.setattr(memory_module, "save_location", _no_space)
    logged: list[str] = []
    p = Pipeline(load_config(_replay_project(tmp_path / "projA", tmp_path / "b.sqlite")), log=logged.append)
    try:
        assert p.remember_mappings([decision("AL", "AL 20/120 tabs", AL_TAB)]) is None
    finally:
        p.close()
    event = json.loads(audit.read_bytes().splitlines()[-1])
    _says(event, logged, withheld=False)


def test_an_earlier_file_that_cannot_be_withheld_is_said_to_be_still_offered(tmp_path, monkeypatch):
    a = tmp_path / "a" / "m.sqlite"
    a.parent.mkdir()
    key = _record(_replay_project(tmp_path / "projA", a))
    (Path(key) / "mapping_memory.json").unlink()
    real = MappingMemory.withhold

    def locked(self, *args, **kwargs):
        if self.path == a:
            raise sqlite3.OperationalError("database is locked")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(MappingMemory, "withhold", locked)
    n, events, logged = _record_or_fail(_replay_project(tmp_path / "projA", tmp_path / "b.sqlite"), monkeypatch,
                                        "save_location")
    assert _shared(a) == {key: [("AL", 1)]}
    assert [(e["path"], e["error"]) for e in events if e["event"] == "mapping_memory_withhold_failed"] == [
        (str(a), "OperationalError")]
    _says(events[-1], logged, withheld=False)


def test_a_record_that_withheld_first_says_so_though_the_file_cannot_be_read_back(tmp_path, monkeypatch):
    """The file appeared after the check before the record (another process wrote it), the record's
    own first transaction withheld the entries there, then it failed, and the file cannot be read
    back (offered: in doubt): the record knows they are withheld."""
    cfg_path = _replay_project(tmp_path / "projA", tmp_path / "m.sqlite")
    monkeypatch.setattr(MappingMemory, "offered", lambda self, project, timeout=1.0: True)
    n, events, logged = _record_or_fail(cfg_path, monkeypatch, "record")
    _says(events[-1], logged, withheld=True)


def test_a_location_no_record_names_leaves_its_file_unknown(tmp_path, monkeypatch):
    """The workspace names where the project last wrote, but its audit log no longer holds that record
    (cleared): what is at that path is withheld, but the file written there may be elsewhere now."""
    a = tmp_path / "a" / "m.sqlite"
    a.parent.mkdir()
    key = _record(_replay_project(tmp_path / "projA", a))
    (Path(key) / "audit.jsonl").unlink()
    n, events, logged = _record_or_fail(_replay_project(tmp_path / "projA", tmp_path / "b.sqlite"), monkeypatch,
                                        "save_location")
    assert _shared(a) == {key: [("AL", 0)]}
    _says(events[-1], logged, withheld=False)


def test_a_file_written_whose_identity_cannot_be_read_back_is_said_so_and_left_unknown(tmp_path, monkeypatch):
    from omop_agent.vocab import memory as memory_module

    a = tmp_path / "a" / "m.sqlite"
    a.parent.mkdir()
    cfg_path = _replay_project(tmp_path / "projA", a)
    with monkeypatch.context() as m:
        m.setattr(memory_module, "file_identity", lambda path: None)
        n, events, logged = _record_or_fail(cfg_path, monkeypatch)
    assert n == 1 and not set(events[-1]) & {"resolved", "st_dev", "st_ino"}
    assert any(str(a) in x and "could not be read back" in x for x in logged)
    n, events, logged = _record_or_fail(_replay_project(tmp_path / "projA", tmp_path / "b.sqlite"), monkeypatch,
                                        "save_location")
    assert _shared(a) == {str(Path(load_config(cfg_path).workdir)): [("AL", 0)]}  # withheld where its path leads
    _says(events[-1], logged, withheld=False)


@pytest.mark.parametrize("workspace", ["kept", "moved"])
def test_a_memory_file_moved_to_the_new_memory_path_is_found_there(tmp_path, monkeypatch, workspace):
    """The memory file itself was moved to the path the project now names: it is the file the project
    wrote, found by its identity at the current path, and the record says withheld."""
    import shutil

    a = tmp_path / "a" / "m.sqlite"
    a.parent.mkdir()
    b = tmp_path / "b" / "m.sqlite"
    b.parent.mkdir()
    key = _record(_replay_project(tmp_path / "projA", a))
    (Path(key) / "mapping_memory.json").unlink()
    os.rename(a, b)
    root = tmp_path / "projA"
    if workspace == "moved":
        shutil.move(root, tmp_path / "projC")
        root = tmp_path / "projC"
    n, events, logged = _record_or_fail(_replay_project(root, b), monkeypatch, "save_location")
    assert _shared(b) == {key: [("AL", 0)]}
    _says(events[-1], logged, withheld=True)


@pytest.mark.parametrize("fields,named", [
    ({"path": "/m/a.sqlite", "project": "/p/work", "resolved": "/m/a.sqlite", "st_dev": 1, "st_ino": 2}, True),
    ({"path": "/m/a.sqlite", "project": "/p/work", "resolved": "/m/a.sqlite", "st_dev": True, "st_ino": 2}, False),
    ({"path": "/m/a.sqlite", "project": "/p/work", "resolved": "/m/a.sqlite", "st_dev": 1, "st_ino": "2"}, False),
    ({"path": "/m/a.sqlite", "project": "/p/work", "resolved": "", "st_dev": 1, "st_ino": 2}, False),
    ({"path": "/m/a.sqlite", "project": "p/work", "resolved": "/m/a.sqlite", "st_dev": 1, "st_ino": 2}, False),
], ids=["named", "a flag for a number", "text for a number", "no resolved path", "a relative key"])
def test_a_record_names_a_file_only_with_every_part_of_its_identity(tmp_path, fields, named):
    from omop_agent.vocab.memory import _written_files

    (tmp_path / "audit.jsonl").write_text(json.dumps({"event": "mapping_memory_recorded", **fields}) + "\n")
    [written], complete = _written_files(tmp_path)
    assert complete and (written.identity == (1, 2)) is named
    assert written.key == ("/p/work" if fields["project"] == "/p/work" else None)


@pytest.mark.parametrize("fields", [{}, {"path": ""}, {"path": 7}], ids=["no path", "an empty path", "a number"])
def test_a_record_that_names_no_path_leaves_the_log_not_read_in_full(tmp_path, fields):
    from omop_agent.vocab.memory import _written_files

    (tmp_path / "audit.jsonl").write_text(json.dumps({"event": "mapping_memory_recorded", **fields}) + "\n")
    assert _written_files(tmp_path) == ([], False)


def test_an_audit_line_nested_too_deeply_to_parse_counts_as_one_not_read(tmp_path, monkeypatch):
    """Such a line may have been a record: the log is not read in full, and the record still runs."""
    from omop_agent.vocab.memory import _written_files

    a = tmp_path / "a" / "m.sqlite"
    a.parent.mkdir()
    key = _record(_replay_project(tmp_path / "projA", a))
    with (Path(key) / "audit.jsonl").open("a") as fh:
        fh.write("[" * 100000 + "\n")
    assert _written_files(key)[1] is False
    n, events, _logged = _record_or_fail(_replay_project(tmp_path / "projA", a), monkeypatch, None)
    assert n == 1 and [e["event"] for e in events] == ["mapping_memory_recorded"]
    assert _shared(a) == {key: [("AL", 1)]}


def test_a_workspace_moved_and_a_new_project_at_its_old_path_leave_the_flag_false(tmp_path, monkeypatch):
    """The code cannot tell a moved workspace from a copied one: the key is another live project's,
    so its entries are left alone, and the failed record says they may still be offered."""
    import shutil

    b, d = tmp_path / "b" / "m.sqlite", tmp_path / "d" / "m.sqlite"
    b.parent.mkdir()
    d.parent.mkdir()
    k1 = _record(_replay_project(tmp_path / "w1", b))
    shutil.move(tmp_path / "w1", tmp_path / "w2")
    assert _record(_replay_project(tmp_path / "w1", d)) == k1  # a new project at the old folder
    n, events, logged = _record_or_fail(_replay_project(tmp_path / "w2", b), monkeypatch, "record")
    assert n is None
    assert _shared(b) == {k1: [("AL", 1)]}  # the other project's rows are left as they were
    _says(events[-1], logged, withheld=False)


def test_a_key_in_an_earlier_file_is_withheld_though_another_key_there_is_the_locations(tmp_path, monkeypatch):
    """One earlier file holds the old key and the new one; the location names another file. Both keys
    are withheld in it, so the flag holds."""
    import shutil

    b, c, d = (tmp_path / x / "m.sqlite" for x in "bcd")
    for p in (b, c, d):
        p.parent.mkdir()
    _record(_replay_project(tmp_path / "w1", b))
    shutil.move(tmp_path / "w1", tmp_path / "w2")
    _record(_replay_project(tmp_path / "w2", b))
    k2 = _record(_replay_project(tmp_path / "w2", d))  # the location now names D
    conn = sqlite3.connect(b)
    conn.execute("UPDATE mapping SET values_to_llm = 1")
    conn.commit()
    conn.close()
    n, events, logged = _record_or_fail(_replay_project(tmp_path / "w2", c), monkeypatch, "record")
    assert all(v == [("AL", 0)] for v in _shared(b).values()) and len(_shared(b)) == 2 and k2 in _shared(b)
    _says(events[-1], logged, withheld=True)


def test_a_copy_whose_original_has_an_unreadable_location_is_not_taken_for_a_live_project(tmp_path, monkeypatch):
    """An original whose location file cannot be read is not known to be a live project's own: the
    entries recorded under its key are withheld, as the copy cannot tell it from a past of its own."""
    import shutil

    b, c = tmp_path / "b" / "m.sqlite", tmp_path / "c" / "m.sqlite"
    b.parent.mkdir()
    c.parent.mkdir()
    k1 = _record(_replay_project(tmp_path / "w1", b))
    shutil.copytree(tmp_path / "w1", tmp_path / "w2")
    (tmp_path / "w1" / "work" / "mapping_memory.json").write_text("not json")
    n, events, logged = _record_or_fail(_replay_project(tmp_path / "w2", c), monkeypatch, "record")
    assert _shared(b) == {k1: [("AL", 0)]}
    _says(events[-1], logged, withheld=True)


def test_a_file_with_the_inode_number_but_another_device_is_not_the_recorded_one(tmp_path, monkeypatch):
    """Identity is the device and the inode number together."""
    from omop_agent.vocab import memory as memory_module

    a, b = tmp_path / "a" / "m.sqlite", tmp_path / "b" / "m.sqlite"
    a.parent.mkdir()
    b.parent.mkdir()
    key = _record(_replay_project(tmp_path / "w", a))
    real = memory_module.file_identity

    def other_device(path):
        found = real(path)
        if found is not None and Path(path).resolve() == a.resolve():
            found["st_dev"] += 1
        return found
    monkeypatch.setattr(memory_module, "file_identity", other_device)
    n, events, logged = _record_or_fail(_replay_project(tmp_path / "w", b), monkeypatch, "save_location")
    assert _shared(a) == {key: [("AL", 0)]}  # withheld all the same, at the path it was written to
    _says(events[-1], logged, withheld=False)


def test_a_memory_file_whose_existence_cannot_be_told_is_said_to_leave_entries_offered(tmp_path, monkeypatch):
    a = tmp_path / "a" / "m.sqlite"
    a.parent.mkdir()
    key = _record(_replay_project(tmp_path / "w", a))
    from omop_agent.pipeline import Pipeline

    real, remember = os.stat, Pipeline.remember_mappings

    def stat(p, *args, **kw):
        if str(p) == str(a):
            raise PermissionError(13, "Permission denied", str(p))
        return real(p, *args, **kw)

    def remember_without_access(self, decisions):  # only the record sees the folder as closed
        with monkeypatch.context() as m:
            m.setattr(os, "stat", stat)
            return remember(self, decisions)
    monkeypatch.setattr(Pipeline, "remember_mappings", remember_without_access)
    n, events, logged = _record_or_fail(_replay_project(tmp_path / "w", a), monkeypatch, None)
    assert n is None
    assert _shared(a) == {key: [("AL", 1)]}
    assert events[-1]["event"] == "mapping_memory_failed" and events[-1]["withheld"] is False
    assert any("PermissionError" in x and "still offered" in x for x in logged)


def test_a_generic_failure_to_withhold_the_earlier_location_says_other_files_may_still_offer_entries(
        tmp_path, monkeypatch):
    from omop_agent.vocab import memory as memory_module

    a = tmp_path / "a" / "m.sqlite"
    a.parent.mkdir()
    key = _record(_replay_project(tmp_path / "w", a))
    _as_recorded_before_this_release(key)  # no identity: the file cannot be found again

    def fail(cfg, timeout=30.0):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(memory_module, "withhold_previous", fail)
    n, events, logged = _record_or_fail(_replay_project(tmp_path / "w", a), monkeypatch, None)
    assert n is None and events[-1]["withheld"] is False
    line = [x for x in logged if "not updated" in x][-1]
    assert "another mapping memory file may still be offered" in line, line


@pytest.mark.parametrize("bad", ["nested", "long_path"])
def test_a_location_file_that_cannot_be_read_in_any_way_is_reported_as_unreadable(tmp_path, bad):
    """A location file nested too deeply to parse, or a workspace path the system will not take, is
    reported as an unreadable location (LocationUnreadable), never as another exception."""
    from omop_agent.vocab.memory import LocationUnreadable, recorded_location

    if bad == "nested":
        (tmp_path / "mapping_memory.json").write_text("[" * 100000 + "]" * 100000)
        where = tmp_path
    else:
        where = tmp_path / ("a" * 300)
    with pytest.raises(LocationUnreadable):
        recorded_location(where)


def test_a_config_load_survives_a_memory_path_the_system_will_not_take(tmp_path, capsys):
    """A memory path whose name is too long for the system is reported like a memory that cannot be
    updated: the config still loads."""
    from omop_agent.vocab.memory import withhold_on_privacy_change

    cfg = load_config(_project(tmp_path, tmp_path / ("m" * 300 + ".sqlite")))
    capsys.readouterr()
    assert withhold_on_privacy_change(cfg) is None
    assert "could not be updated (OSError" in capsys.readouterr().err


def test_a_failed_record_is_not_withheld_when_only_its_location_is_another_projects_own(tmp_path, monkeypatch):
    """A copied workspace whose audit log names no record, so that only the location it copied names
    another live project's key: a failed record says its entries may still be offered."""
    import shutil

    from omop_agent.workspace import Workspace

    a = tmp_path / "a" / "m.sqlite"
    a.parent.mkdir()
    _record(_replay_project(tmp_path / "projA", a))
    shutil.copytree(tmp_path / "projA", tmp_path / "projB")
    Workspace(load_config(_replay_project(tmp_path / "projB", tmp_path / "b.sqlite")).workdir).audit_log.unlink()
    n, events, logged = _record_or_fail(_replay_project(tmp_path / "projB", tmp_path / "b.sqlite"), monkeypatch,
                                        "record")
    assert n is None
    _says(events[-1], logged, withheld=False)


def test_a_failed_record_is_not_withheld_when_only_a_recorded_key_is_another_projects_own(tmp_path, monkeypatch):
    """A workspace moved, a new project at its old path, and a successful record from the moved one (so
    its location is its own): a later failed record still says its entries may be offered, since
    the audit log names a file under the key the new project now owns."""
    import shutil

    b, d = tmp_path / "b" / "m.sqlite", tmp_path / "d" / "m.sqlite"
    b.parent.mkdir()
    d.parent.mkdir()
    k1 = _record(_replay_project(tmp_path / "w1", b))
    shutil.move(tmp_path / "w1", tmp_path / "w2")
    assert _record(_replay_project(tmp_path / "w1", d)) == k1
    n0, _, _ = _record_or_fail(_replay_project(tmp_path / "w2", b), monkeypatch)
    assert n0 == 1
    n, events, logged = _record_or_fail(_replay_project(tmp_path / "w2", b), monkeypatch, "record")
    assert n is None
    _says(events[-1], logged, withheld=False)
