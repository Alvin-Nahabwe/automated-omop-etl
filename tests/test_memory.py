"""The mapping memory: reviewed mappings kept across projects, reused and retrieved."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from omop_agent.config import MappingConfig, load_config
from omop_agent.llm import LLMClient
from omop_agent.models import MappingBatchDecision, MappingDecision, SourceTerm
from omop_agent.vocab.mapper import map_terms
from omop_agent.vocab.memory import MappingMemory, human_approved, meaningful, name_key
from omop_agent.vocab.review import recheck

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
        source_vocabulary_id=svid, source_code=code, source_name=name, frequency=freq, target_domain=domain,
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
    assert [r.target_concept_id for r in fresh.same("paracetamol 500 MG tab", "SRC_DRUG")] == [PCM_TAB]
    with sqlite3.connect(mem.path) as conn:
        assert conn.execute("SELECT project, reviewed_by FROM mapping").fetchall() == [("/p/two", "amina")]


def test_same_and_similar(tmp_path):
    mem = MappingMemory(tmp_path / "m.sqlite")
    mem.record("/p/a", "a", [
        decision("AL", "AL 20/120 tabs", AL_TAB),
        decision("PCM", "Paracetamol 500mg tablet", PCM_TAB),
        decision("1", "1", WEIGHT, svid="SRC_SEX"),
    ])
    assert [r.source_code for r in mem.same("al 20/120 TABS", "SRC_DRUG")] == ["AL"]
    assert mem.same("al 20/120 TABS", "SRC_RX") == []  # the same words in another source vocabulary
    assert mem.same("1", "SRC_SEX") == [] and mem.similar("1") == []  # local codes are never matched
    sim = mem.similar("Paracetamol 500 mg tabs")
    assert [r.target_concept_id for r in sim] == [PCM_TAB] and 0.6 <= sim[0].score < 1
    assert mem.similar("ceftriaxone injection") == []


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
    return SourceTerm(source_vocabulary_id=svid, source_code=code, source_name=name, frequency=freq,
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
    mem.record("/p/a", "a", [decision("AL", "Artemether lumefantrine 20/120 tabs", AL_TAB)], values_to_llm=True)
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
    mem.record("/p/a", "a", [decision("AL", "Artemether lumefantrine 20/120 tabs", AL_TAB)], values_to_llm=allowed)
    prompt = _recall_prompt(staged, mem)
    assert f"-> {AL_TAB} | " in prompt  # the reviewed concept is offered either way
    assert ("Artemether lumefantrine 20/120 tabs" in prompt) is allowed


@pytest.mark.postgres
def test_a_remembered_description_below_this_projects_small_cell_threshold_stays_out(staged, tmp_path):
    mem = MappingMemory(tmp_path / "m.sqlite")
    mem.record("/p/a", "a", [decision("AL", "Artemether lumefantrine 20/120 tabs", AL_TAB, freq=7)],
               min_count=3, values_to_llm=True)  # project a's threshold is lower than this project's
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
    """Entries written before the privacy settings were stored carry none: their text is withheld
    until their project records again. Reading leaves the file as it is; the next record adds the
    new columns."""
    path = tmp_path / "m.sqlite"
    _old_format(path)
    mem = MappingMemory(path)
    prompt = _recall_prompt(staged, mem)
    assert f"-> {AL_TAB} | " in prompt and "Artemether lumefantrine 20/120 tabs" not in prompt
    assert not {"frequency", "values_to_llm"} & _columns(path)
    mem.record("/p/new", "new", [decision("PCM", "Paracetamol 500mg tabs", PCM_TAB)])
    assert {"frequency", "values_to_llm"} <= _columns(path)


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
        [hit] = mem.same("Artemether lumefantrine 20/120 tabs", "SRC_DRUG")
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
