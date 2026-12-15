"""The repair agent's answers during its run, and the counts that run once after it (register row 86).

While the agent runs, every answer it gets is independent of record values: the edit tools answer
with fixed texts from checks that read no record (and invoke no planner), and ``count_records``
answers with masked counts or one fixed error text. The end step's checks (the plan and the dry-run
counts) run once after the run, and their outcome reaches the model only as the fixed note, or not
at all: a round with a refused counted edit is dropped as a whole, and a table that cannot be planned
or a count that fails ends the repair."""

from __future__ import annotations

from typing import get_args

import pytest

from omop_agent.db import execute, qi
from omop_agent.quality.repair import COUNT_RECORDS_FAILED, FilterOp
from test_quality import repair_env  # noqa: F401 - the fixture

pytestmark = pytest.mark.postgres


def _analyze(conn, schema: str, table: str) -> None:
    execute(conn, f"ANALYZE {qi(schema)}.{qi(table)}")
    conn.commit()


def _probe_values() -> list[str]:
    """Filter values of several shapes: wildcards, escapes, quotes, and text that is not of the
    column's type."""
    return ["%ZQ\\", "ZQ\\", "%ZQ%\\", "ZQ", "%Z_Q%", "\\", "'ZQ'", "ZQ\\\\"]


def _filters(op: str, value: str) -> list[dict]:
    if op in ("is_null", "not_null"):
        return [{"column": "visit_type", "op": op}]
    if op in ("in", "not_in"):
        return [{"column": "visit_type", "op": op, "values": [value]}]
    return [{"column": "visit_type", "op": op, "value": value}]


def test_count_records_errs_only_on_what_the_model_wrote(repair_env):  # noqa: F811
    """For every filter operator, whether ``count_records`` answers with an error does not depend on
    the records: the same calls are made on records that differ in one value. An error is one fixed
    text."""
    state, tools = repair_env
    count = tools["count_records"].invoke
    src = state.schemas.src
    ops = list(get_args(FilterOp))
    assert {"like", "=", "in", "is_null"} <= set(ops)
    calls = [(op, v) for op in ops for v in _probe_values()]

    def run() -> list[str]:
        return [count({"table": "src.clinic_visits", "filters": _filters(op, v)}) for op, v in calls]

    _analyze(state.conn, src, "clinic_visits")
    before = run()
    execute(state.conn, f"UPDATE {qi(src)}.clinic_visits SET visit_type = 'xZQy\\z' "
                        f"WHERE visit_id = (SELECT min(visit_id) FROM {qi(src)}.clinic_visits)")
    state.conn.commit()
    _analyze(state.conn, src, "clinic_visits")
    after = run()
    for (op, v), a, b in zip(calls, before, after):
        assert a.startswith("ERROR") == b.startswith("ERROR"), (op, v, a, b)
        for out in (a, b):
            assert not out.startswith("ERROR") or out == COUNT_RECORDS_FAILED, (op, v, out)


def test_count_records_answers_an_error_with_one_fixed_text(repair_env, tmp_path):  # noqa: F811
    """A count the database refuses (a value that is not of the column's type) gives the fixed text,
    with no part of the message, and is audited by the error's type only."""
    from omop_agent.workspace import Workspace

    state, tools = repair_env
    state.ws = Workspace(tmp_path / "ws")
    count = tools["count_records"].invoke
    out = count({"table": "cdm.condition_occurrence",
                 "filters": [{"column": "condition_concept_id", "op": "=", "value": "Wafula"}]})
    assert out == COUNT_RECORDS_FAILED
    (event,) = [e for e in state.ws.read_audit() if e["event"] == "repair_count_failed"]
    assert event["error"] == "InvalidTextRepresentation" and "Wafula" not in str(event)


# ---- answers during the run ---------------------------------------------------------------------

def _ids(conn, sql: str, params=()) -> list[str]:
    return [next(iter(r.values())) for r in conn.execute(sql, params).fetchall()]


class _Data:
    """Source records that differ between runs of the same model script, with the same catalog:
    ``set(n)`` gives ``n`` of the listed visits a start date (the others none), ``n`` of the listed
    episodes a real exit date (the others are open), and, for any ``n`` > 0, one death date that
    holds the probed text; every changed table is analysed after the change."""

    def __init__(self, state, many: int):
        conn, src = state.conn, state.schemas.src
        self.conn, self.src = conn, src
        self.visits = _ids(conn, f"SELECT v.visit_id FROM {src}.clinic_visits v JOIN {src}.individuals i "
                                 "USING (individual_id) WHERE v.visit_date IS NOT NULL ORDER BY v.visit_id")[:many]
        self.episodes = _ids(conn, f"SELECT individual_id FROM {src}.residency_episodes WHERE end_date IS NOT NULL "
                                   "AND end_date::date < DATE '2099-01-01' AND end_date::date <> start_date::date "
                                   "GROUP BY individual_id HAVING COUNT(*) = 1 ORDER BY individual_id")[:many]
        self.death = _ids(conn, f"SELECT individual_id FROM {src}.deaths WHERE dod IS NOT NULL ORDER BY dod")
        self.death = self.death[len(self.death) // 2]  # an interior value
        assert len(self.visits) == many and len(self.episodes) == many
        self.dates = {r["visit_id"]: r["visit_date"] for r in conn.execute(
            f"SELECT visit_id, visit_date FROM {src}.clinic_visits WHERE visit_id = ANY(%s)", [self.visits])}
        self.exits = {r["individual_id"]: r["end_date"] for r in conn.execute(
            f"SELECT individual_id, end_date FROM {src}.residency_episodes WHERE individual_id = ANY(%s)",
            [self.episodes])}
        self.dod = conn.execute(f"SELECT dod FROM {src}.deaths WHERE individual_id = %s", [self.death]).fetchone()["dod"]

    def set(self, n: int) -> None:
        conn, src = self.conn, self.src
        for i, v in enumerate(self.visits):
            execute(conn, f"UPDATE {src}.clinic_visits SET visit_date = %s WHERE visit_id = %s",
                    [self.dates[v] if i < n else None, v])
        for i, p in enumerate(self.episodes):
            execute(conn, f"UPDATE {src}.residency_episodes SET end_date = %s WHERE individual_id = %s",
                    [self.exits[p] if i < n else None, p])
        execute(conn, f"UPDATE {src}.deaths SET dod = %s WHERE individual_id = %s",
                [self.dod[:-1] + "ZQ" + self.dod[-1] if n else self.dod, self.death])
        conn.commit()
        for t in ("clinic_visits", "residency_episodes", "deaths"):
            _analyze(conn, src, t)
        stats = conn.execute("SELECT most_common_vals::text AS m, histogram_bounds::text AS h FROM pg_stats "
                             "WHERE schemaname = %s AND tablename = 'deaths' AND attname = 'dod'", [src]).fetchone()
        assert ("ZQ" in (stats["m"] or "") + (stats["h"] or "")) == bool(n), stats  # the change is seen by ANALYZE


def _listed(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _script(state, data: _Data) -> list[tuple[str, dict]]:
    """Calls a model can make: reads, edits counted after the run (a required field and an open end
    made NULL for the listed records), and probes of the compile check and of count_records."""
    import yaml

    condition = state.spec.mapping_for("condition_occurrence").model_dump(mode="json")
    condition["joins"] = [{"table": "deaths", "alias": "dd", "join_type": "left",
                           "on": "dd.individual_id = d.individual_id AND dd.dod LIKE '%ZQ\\'"}]
    extra = {"target_table": "condition_occurrence", "source": {"table": "deaths", "alias": "dd"},
             "where": "dd.dod LIKE '%ZQ\\'",  # an added mapping may filter
             "fields": [{"target_field": "condition_occurrence_id", "kind": "auto_id"},
                        {"target_field": "person_id", "kind": "person_id", "expression": "dd.individual_id"},
                        {"target_field": "condition_concept_id", "kind": "vocab_code", "expression": "dd.va_cause",
                         "vocabulary": "ICD10"},
                        {"target_field": "condition_start_date", "kind": "expression", "expression": "dd.dod::date"},
                        {"target_field": "condition_type_concept_id", "kind": "constant", "expression": "32879"}],
             "rationale": "causes of death"}
    n_condition = sum(tm.target_table == "condition_occurrence" for tm in state.spec.table_mappings)
    return [
        ("get_table_mapping", {"target_table": "visit_occurrence"}),
        ("get_cdm_table", {"table": "visit_occurrence"}),
        ("update_field_mapping", {"target_table": "visit_occurrence", "target_field": "visit_start_date",
                                  "kind": "expression", "rationale": "x", "expression":
                                  f"CASE WHEN v.visit_id IN ({_listed(data.visits)}) THEN NULL "
                                  "ELSE v.visit_date::date END"}),
        ("update_field_mapping", {"target_table": "observation_period", "target_field": "observation_period_end_date",
                                  "kind": "expression", "rationale": "x", "expression":
                                  f"CASE WHEN r.individual_id IN ({_listed(data.episodes)}) THEN NULL "
                                  "ELSE r.end_date::date END"}),
        ("replace_table_mapping", {"target_table": "condition_occurrence", "mapping_yaml": yaml.safe_dump(condition),
                                   "rationale": "x"}),
        ("replace_table_mapping", {"target_table": "condition_occurrence", "mapping_index": n_condition,
                                   "mapping_yaml": yaml.safe_dump(extra), "rationale": "x"}),
        ("count_records", {"table": "src.deaths", "filters": [{"column": "dod", "op": "like", "value": "%ZQ\\"}]}),
        ("get_table_mapping", {"target_table": "condition_occurrence"}),
    ]


def _run_script(state, calls) -> list[str]:
    from omop_agent.quality.repair import RepairState, build_repair_tools

    fresh = RepairState(spec=state.spec, conn=state.conn, schemas=state.schemas, cfg=state.cfg, profile=state.profile,
                        link_columns=state.link_columns, iteration=1, actions=[], trigger="t")
    tools = {t.name: t for t in build_repair_tools(fresh)}
    return [tools[name].invoke(args) for name, args in calls]


def test_answers_during_the_run_do_not_depend_on_records(repair_env):  # noqa: F811
    """The same model script, run on records that differ, gets the same
    answers byte for byte: 0, 1, k-1, k and many records affected by the counted edits, and a value
    that the probes match present or absent."""
    from omop_agent.etl.runner import run_etl

    state, _ = repair_env
    k = state.cfg.privacy.min_cell_count
    assert run_etl(state.conn, state.schemas, state.spec, state.cfg).ok  # the id maps the counts join
    data = _Data(state, many=3 * k)
    calls = _script(state, data)
    answers = {}
    for n in (0, 1, k - 1, k, 3 * k):
        data.set(n)
        answers[n] = _run_script(state, calls)
    differ = [(n, i, name, b[:120]) for n, got in answers.items()
              for i, ((name, _), a, b) in enumerate(zip(calls, answers[0], got)) if a != b]
    assert differ == [], "\n".join(map(str, differ))
    # the probes reached the compile check and the edits were accepted, so they were answered there
    edits = [a for (name, _), a in zip(calls, answers[0]) if name != "count_records" and name.startswith(("update",
                                                                                                         "replace"))]
    assert all(a.startswith("OK:") for a in edits), edits


def _statements(monkeypatch, conn) -> list[str]:
    """Every statement the test connection is sent from now on, as text."""
    import psycopg

    sent: list[str] = []
    real = psycopg.Cursor.execute

    def execute_(self, query, params=None, **kwargs):
        sent.append(query if isinstance(query, str) else query.as_string(conn))
        return real(self, query, params, **kwargs)

    monkeypatch.setattr(psycopg.Cursor, "execute", execute_)
    return sent


def test_no_statement_during_the_run_is_planned_on_a_relation(repair_env, monkeypatch):  # noqa: F811
    """While the agent runs, no statement its edit tools send is planned or reads a relation: the
    edits are parsed (PREPARE), the identifier checks create views without running them, and the
    value-of-its-own probe reads no table. (count_records reads records by design and is left out.)"""
    import re

    from omop_agent.etl.runner import run_etl

    state, _ = repair_env
    k = state.cfg.privacy.min_cell_count
    assert run_etl(state.conn, state.schemas, state.spec, state.cfg).ok
    data = _Data(state, many=3 * k)
    data.set(3 * k)
    calls = [c for c in _script(state, data) if c[0] != "count_records"]
    sent = _statements(monkeypatch, state.conn)
    answers = _run_script(state, calls)
    assert any(a.startswith("OK:") for a in answers)
    relations = re.compile(rf"\b(?:{re.escape(state.schemas.src)}|{re.escape(state.schemas.cdm)})\.", re.I)
    planned = [s for s in sent if s.lstrip().upper().startswith("EXPLAIN")]
    row_types = re.compile(r"\bNULL::\S+")  # a table's row type, as the value-of-its-own probe reads it: no row
    reads = [s for s in sent if relations.search(row_types.sub("", s))
             and not re.match(r"\s*(PREPARE|CREATE\s+TEMP(ORARY)?\s+VIEW)\b", s, re.I)]
    assert planned == [] and reads == [], (planned[:2], reads[:2])
    assert any(s.lstrip().upper().startswith("PREPARE") for s in sent)


# ---- the counts after the run --------------------------------------------------------------------

def _zero(alias: str, column: str) -> str:
    return f"(length({alias}.{column}) - length({alias}.{column}))"


class _Model:
    """A model run that makes ``calls`` (keeping each answer), then returns, or raises ``then``."""

    def __init__(self, calls, then: BaseException | None = None, text: str = "done"):
        self.calls, self.then, self.text = calls, then, text
        self.answers: list[str] = []
        self.prompts: list[str] = []

    def run_agent(self, *, tools, prompt, **kwargs):
        from omop_agent.llm.base import AgentResult

        self.prompts.append(prompt)
        by_name = {t.name: t for t in tools}
        for name, args in self.calls:
            self.answers.append(by_name[name].invoke(args))
        if self.then is not None:
            raise self.then
        return AgentResult(final_text=self.text, tool_calls=[])


def _repair(state, ws, model, **kwargs):
    from omop_agent.quality.repair import repair_spec
    from test_quality import _failed_visit_step

    return repair_spec(state.spec, iteration=1, dq=None, etl_result=_failed_visit_step(), llm=model, conn=state.conn,
                       schemas=state.schemas, cfg=state.cfg, ws=ws, profile=None, link_columns={}, **kwargs)


def _edit(table: str, field: str, expression: str) -> tuple[str, dict]:
    return ("update_field_mapping", {"target_table": table, "target_field": field, "kind": "expression",
                                     "expression": expression, "rationale": "x"})


VISIT_END = _edit("visit_occurrence", "visit_end_date", "COALESCE(v.discharge_date::date, v.visit_date::date)")


@pytest.fixture
def counted(repair_env, tmp_path):  # noqa: F811
    """(state, workspace, data, the counted edit that makes the listed visits' start date NULL)."""
    from omop_agent.etl.runner import run_etl
    from omop_agent.workspace import Workspace

    state, _ = repair_env
    k = state.cfg.privacy.min_cell_count
    assert run_etl(state.conn, state.schemas, state.spec, state.cfg).ok
    data = _Data(state, many=3 * k)
    nulling = _edit("visit_occurrence", "visit_start_date",
                    f"CASE WHEN v.visit_id IN ({_listed(data.visits)}) THEN NULL ELSE v.visit_date::date END")
    return state, Workspace(tmp_path / "ws"), data, nulling


def _audit(ws, event: str) -> list[dict]:
    return [e for e in ws.read_audit() if e["event"] == event]


@pytest.mark.parametrize("n", ["k", "many"])
def test_a_round_with_a_refused_counted_edit_is_dropped_as_a_whole(counted, n):
    """From k records on, the counted edit is refused after the run, and every edit of the round is
    dropped: the spec stays as it was and is not written, the edits are recorded as reverted, and
    the audit names the tables only."""
    state, ws, data, nulling = counted
    k = state.cfg.privacy.min_cell_count
    data.set(k if n == "k" else 3 * k)
    model = _Model([VISIT_END, nulling])
    result = _repair(state, ws, model)
    assert all(a.startswith("OK:") for a in model.answers), model.answers
    assert result.dropped and result.spec == state.spec and result.actions == []
    assert not ws.spec_yaml.exists()
    saved = __import__("json").loads(ws.repairs_json.read_text())
    assert len(saved) == 2 and all(a["reverted"] for a in saved)
    (dropped,) = _audit(ws, "repair_edits_dropped")
    assert dropped["tables"] == ["visit_occurrence"] and dropped["edits"] == 2
    assert not any(ch.isdigit() for ch in str(dropped.get("refused")))
    (run,) = _audit(ws, "repair")
    assert run["actions"] == 0 and run["dropped"] == 2


@pytest.mark.parametrize("n", [0, 1, "k-1"])
def test_a_round_whose_counted_edits_pass_is_kept(counted, n):
    state, ws, data, nulling = counted
    k = state.cfg.privacy.min_cell_count
    data.set(k - 1 if n == "k-1" else n)
    result = _repair(state, ws, _Model([VISIT_END, nulling]))
    assert not result.dropped and len(result.actions) == 2 and result.spec != state.spec
    assert ws.spec_yaml.exists() and not _audit(ws, "repair_edits_dropped")
    assert not any(a["reverted"] for a in __import__("json").loads(ws.repairs_json.read_text()))


def test_a_count_that_fails_after_the_run_drops_the_round_and_stops(counted):
    """A count that fails while it runs after the agent run drops the round and ends the repair loop
    (RepairStopped); during the run the edit was answered like any other."""
    from omop_agent.quality.repair import RepairStopped

    state, ws, data, _ = counted
    failing = _edit("visit_occurrence", "visit_start_date",
                    f"v.visit_date::date + CASE WHEN v.visit_id = '{data.visits[0]}' THEN 1 / {_zero('v', 'visit_id')} "
                    "ELSE 0 END")
    model = _Model([VISIT_END, failing, ("get_table_mapping", {"target_table": "person"})])
    with pytest.raises(RepairStopped):
        _repair(state, ws, model)
    assert len(model.answers) == 3 and model.answers[1].startswith("OK:")  # the run went on after it
    assert not ws.spec_yaml.exists()
    assert all(a["reverted"] for a in __import__("json").loads(ws.repairs_json.read_text()))
    (failed,) = _audit(ws, "repair_guard_failed")
    assert (failed["cause"], failed["error"]) == ("count_failed", "DivisionByZero")


@pytest.mark.parametrize("where", ["refused first", "failing first", "two mappings"])
def test_any_failed_count_stops_whatever_else_is_refused(counted, where):
    """Every count runs: a count that fails stops the loop even when another counted edit is refused,
    in the same mapping (counted in either order) or in another one."""
    import yaml

    from omop_agent.quality.repair import RepairStopped

    state, ws, data, nulling = counted
    k = state.cfg.privacy.min_cell_count
    data.set(3 * k)
    period = state.spec.mapping_for("observation_period").model_dump(mode="json")
    fields = {f["target_field"]: f for f in period["fields"]}
    fields["observation_period_start_date"]["expression"] = (  # drops 3k episodes: refused
        f"CASE WHEN r.individual_id IN ({_listed(data.episodes)}) THEN NULL ELSE r.start_date::date END")
    fields["observation_period_end_date"]["expression"] = (  # its count fails on a row (and reads no start column)
        f"r.end_date::date + CASE WHEN r.end_date = '{data.exits[data.episodes[0]]}' THEN 1 / {_zero('r', 'end_event')} "
        "ELSE 0 END")
    if where == "two mappings":  # the refused edit is in another mapping
        fields["observation_period_start_date"]["expression"] = "r.start_date::date"
    order = ["observation_period_start_date", "observation_period_end_date"]
    if where == "failing first":
        order.reverse()
    period["fields"] = [fields[n] for n in order] + [f for n, f in fields.items() if n not in order]
    calls = [("replace_table_mapping", {"target_table": "observation_period", "mapping_yaml": yaml.safe_dump(period),
                                        "rationale": "x"})]
    if where == "two mappings":
        calls.append(nulling)  # visit_occurrence: refused
    model = _Model(calls)
    with pytest.raises(RepairStopped):
        try:
            _repair(state, ws, model)
        finally:
            assert all(a.startswith("OK:") for a in model.answers), model.answers


@pytest.mark.parametrize("exit_", ["return", "limit", "llmerror", "unavailable", "stopped", "bug", "systemexit"])
@pytest.mark.parametrize("n", ["k-1", "many"])
def test_every_exit_saves_the_start_spec_or_one_that_passed_the_counts(counted, exit_, n):
    """Whatever way the agent run ends, the spec that is saved and returned is the one at the start
    of the round, or one whose edits passed the counts after the run."""
    from omop_agent.llm.base import LLMError, LLMUnavailable
    from omop_agent.quality.repair import RepairStopped

    state, ws, data, nulling = counted
    k = state.cfg.privacy.min_cell_count
    data.set(k - 1 if n == "k-1" else 3 * k)
    then = {"return": None, "limit": None, "llmerror": LLMError("response truncated"),
            "unavailable": LLMUnavailable("no recording"), "stopped": RepairStopped(), "bug": RuntimeError("bug"),
            "systemexit": SystemExit(143)}[exit_]
    model = _Model([VISIT_END, nulling], then=then,
                   text="(stopped: iteration limit of 25 reached)" if exit_ == "limit" else "done")
    try:
        result = _repair(state, ws, model)
    except (RepairStopped, RuntimeError, SystemExit):
        result = None
    keeps = exit_ in ("return", "limit", "llmerror")
    if keeps and n == "k-1":
        assert result is not None and len(result.actions) == 2 and ws.spec_yaml.exists()
    else:
        assert not ws.spec_yaml.exists(), exit_
        assert result is None or result.spec == state.spec


@pytest.mark.parametrize("error", ["InsufficientPrivilege", "OperationalError", "RuntimeError"])
def test_an_error_of_the_dry_run_after_the_run_stops_the_repair(counted, monkeypatch, error):
    """An error of the dry run after the agent run (here of its setup) stops the repair: nothing of
    the round is kept, its edits are recorded as reverted, and the audit names the error's type only.
    A database that could not run it stops the run (ToolStopped); any other error is raised."""
    import json

    import psycopg

    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state, ws, data, nulling = counted
    data.set(0)
    real_end, real_apply = repair.end_of_round, repair.apply_session
    raised = {"InsufficientPrivilege": psycopg.errors.InsufficientPrivilege, "OperationalError": psycopg.OperationalError,
              "RuntimeError": RuntimeError}[error]

    def end_of_round(*args, **kwargs):
        def apply_session(*a, **k):
            raise raised("setup failed for 'Wafula'")
        monkeypatch.setattr(repair, "apply_session", apply_session)
        try:
            return real_end(*args, **kwargs)
        finally:
            monkeypatch.setattr(repair, "apply_session", real_apply)

    monkeypatch.setattr(repair, "end_of_round", end_of_round)
    model = _Model([VISIT_END, nulling])
    with pytest.raises(RuntimeError if error == "RuntimeError" else ToolStopped) as stop:
        _repair(state, ws, model)
    assert all(a.startswith("OK:") for a in model.answers), model.answers
    if error != "RuntimeError":  # a bug is raised as it is, to the operator; the model has no further turn
        assert "Wafula" not in str(stop.value)
    assert not ws.spec_yaml.exists()
    saved = json.loads(ws.repairs_json.read_text())
    assert len(saved) == 2 and all(a["reverted"] for a in saved)
    (failed,) = _audit(ws, "repair_dry_run_failed")
    assert failed["error"] == error and "Wafula" not in json.dumps(failed)
    assert not _audit(ws, "repair")


def test_an_edit_with_a_query_parameter_is_refused_during_the_run(repair_env):  # noqa: F811
    """PREPARE accepts a query parameter ($1) that the build cannot run: the validity check
    (``_prepare``) refuses it, and such an edit is refused during the run."""
    import psycopg

    from omop_agent.db import rollback_only
    from omop_agent.quality.repair import _prepare

    state, tools = repair_env
    with rollback_only(state.conn):
        assert isinstance(_prepare(state.conn, "SELECT $1::int AS n"), psycopg.errors.UndefinedParameter)
        assert _prepare(state.conn, "SELECT 1::int AS n") is None
    before = state.spec
    out = tools["update_field_mapping"].invoke({
        "target_table": "visit_occurrence", "target_field": "visit_end_date", "kind": "expression",
        "expression": "v.visit_date::date + $1::int", "rationale": "x"})
    assert out.startswith("REJECTED:"), out
    assert state.spec is before and state.actions == []


# ---- the next prompt ----------------------------------------------------------------------------

def test_the_next_prompt_says_only_that_the_round_was_dropped(repair_env):  # noqa: F811
    from omop_agent.quality.repair import DROPPED_ROUND_NOTE, _cdm_tables, build_repair_prompt
    from test_quality import _failed_visit_step

    state, _ = repair_env
    steps = _failed_visit_step().steps
    plain = build_repair_prompt(state.spec, 2, steps, [], state.cfg)
    noted = build_repair_prompt(state.spec, 2, steps, [], state.cfg, previous_dropped=True)
    assert DROPPED_ROUND_NOTE not in plain
    assert noted.replace("\n" + DROPPED_ROUND_NOTE, "", 1) == plain
    assert not any(ch.isdigit() for ch in DROPPED_ROUND_NOTE)
    # one coarse sentence: it names no check, no table and no cause
    words = set(DROPPED_ROUND_NOTE.lower().replace(".", " ").replace(",", " ").split())
    assert not any(w.startswith("count") for w in words), DROPPED_ROUND_NOTE
    assert not words & {t.lower() for t in _cdm_tables()} and "plan" not in DROPPED_ROUND_NOTE.lower()


def test_repair_spec_gives_the_model_the_note_when_asked(counted):
    from omop_agent.quality.repair import DROPPED_ROUND_NOTE

    state, ws, _, _ = counted
    model = _Model([])
    _repair(state, ws, model, previous_dropped=True)
    _repair(state, ws, model)
    assert DROPPED_ROUND_NOTE in model.prompts[0] and DROPPED_ROUND_NOTE not in model.prompts[1]


# ---- what the edit tools say --------------------------------------------------------------------

def test_an_accepted_edit_says_whether_it_is_counted_after_the_run(counted):
    """The answer to an accepted edit says, from the edit alone, whether the dry run counts it after
    the run, and that one refused counted edit drops every edit of the round."""
    from omop_agent.quality.repair import RepairState, build_repair_tools

    state, _, _, nulling = counted
    fresh = RepairState(spec=state.spec, conn=state.conn, schemas=state.schemas, cfg=state.cfg, profile=state.profile,
                        link_columns=state.link_columns, iteration=1, actions=[], trigger="t")
    tools = {t.name: t for t in build_repair_tools(fresh)}
    plain, counted_ = (tools[name].invoke(args) for name, args in (VISIT_END, nulling))
    assert plain.startswith("OK:") and counted_.startswith("OK:")
    assert "not counted" in plain and "is counted" in counted_
    for out in (plain, counted_):
        assert "every edit of this round is dropped" in out


def _added_mapping(start_date: str) -> dict:
    return {"target_table": "condition_occurrence", "source": {"table": "deaths", "alias": "dd"},
            "fields": [{"target_field": "condition_occurrence_id", "kind": "auto_id"},
                       {"target_field": "person_id", "kind": "person_id", "expression": "dd.individual_id"},
                       {"target_field": "condition_concept_id", "kind": "vocab_code", "expression": "dd.va_cause",
                        "vocabulary": "ICD10"},
                       {"target_field": "condition_start_date", "kind": "expression", "expression": start_date},
                       {"target_field": "condition_type_concept_id", "kind": "constant", "expression": "32879"}],
            "rationale": "causes of death"}


@pytest.mark.parametrize("mapping", ["changed", "added"])
def test_a_table_that_cannot_be_planned_after_the_run_stops_the_repair(counted, mapping):
    """A table whose SQL is valid but cannot be planned (here a constant division by zero, which only
    the planner folds) is accepted during the run; after the run it stops the repair, as a failed
    count does: no edit of the round is kept, they are recorded as reverted, the model gets no
    further turn, and the audit names the error's type only. A changed mapping and an added one are
    both planned."""
    import json

    import yaml

    from omop_agent.quality.repair import RepairStopped

    state, ws, _, _ = counted
    if mapping == "changed":
        edit = _edit("visit_occurrence", "visit_end_date", "COALESCE(v.discharge_date::date, v.visit_date::date) + (1 / 0)")
        table = "visit_occurrence"
    else:
        n = sum(tm.target_table == "condition_occurrence" for tm in state.spec.table_mappings)
        edit = ("replace_table_mapping", {"target_table": "condition_occurrence", "mapping_index": n, "rationale": "x",
                                          "mapping_yaml": yaml.safe_dump(_added_mapping("dd.dod::date + (1 / 0)"))})
        table = "condition_occurrence"
    model = _Model([VISIT_END, edit, ("get_table_mapping", {"target_table": "person"})])
    with pytest.raises(RepairStopped):
        _repair(state, ws, model)
    assert len(model.answers) == 3  # the run went on after the edit: it is planned only after the run
    assert model.answers[0].startswith("OK:") and model.answers[1].startswith("OK:"), model.answers
    assert len(model.prompts) == 1
    assert not ws.spec_yaml.exists()
    saved = json.loads(ws.repairs_json.read_text())
    assert len(saved) == 2 and all(a["reverted"] for a in saved)
    (failed,) = _audit(ws, "repair_guard_failed")
    assert (failed["guard"], failed["table"], failed["cause"], failed["error"]) == (
        "plan", table, "plan_failed", "DivisionByZero"), failed
    assert "by zero" not in json.dumps(failed).lower()  # the type only, not the message
    assert not _audit(ws, "repair_edits_dropped") and not _audit(ws, "repair")


def test_a_mapping_that_does_not_compile_after_the_run_stops_the_repair(counted, monkeypatch):
    """A changed mapping that does not compile after the run stops the repair, and the audit names
    the error's type only."""
    import json

    import omop_agent.etl.compiler as compiler
    import omop_agent.quality.repair as repair
    from omop_agent.quality.repair import RepairStopped

    state, ws, _, _ = counted
    real_end, real_compile = repair.end_of_round, compiler.compile_table

    def end_of_round(*args, **kwargs):
        def compile_table(tm, *a, **k):
            if tm.target_table == "visit_occurrence":
                raise compiler.CompileError("cannot compile 'Wafula'")
            return real_compile(tm, *a, **k)
        monkeypatch.setattr(compiler, "compile_table", compile_table)
        try:
            return real_end(*args, **kwargs)
        finally:
            monkeypatch.setattr(compiler, "compile_table", real_compile)

    monkeypatch.setattr(repair, "end_of_round", end_of_round)
    with pytest.raises(RepairStopped):
        _repair(state, ws, _Model([VISIT_END]))
    assert not ws.spec_yaml.exists()
    (failed,) = _audit(ws, "repair_guard_failed")
    assert (failed["guard"], failed["cause"], failed["error"]) == ("plan", "plan_failed", "CompileError"), failed
    assert "Wafula" not in json.dumps(failed)


def test_mappings_that_together_load_a_source_row_twice_drop_the_round(counted):
    """Edits that each pass the checks that read no record during the run, and together give two
    mappings that read the same codes from the same source, are refused after the run by those
    checks rerun over the round: the round is dropped (a check that reads no record, not a stop)."""
    import yaml

    state, ws, _, _ = counted
    n = sum(tm.target_table == "condition_occurrence" for tm in state.spec.table_mappings)
    first, second = _added_mapping("dd.dod::date"), _added_mapping("dd.dod::date")
    first["fields"][2]["expression"] = "upper(dd.va_cause)"
    calls = [
        ("replace_table_mapping", {"target_table": "condition_occurrence", "mapping_index": n,
                                   "mapping_yaml": yaml.safe_dump(first), "rationale": "x"}),
        ("replace_table_mapping", {"target_table": "condition_occurrence", "mapping_index": n + 1,
                                   "mapping_yaml": yaml.safe_dump(second), "rationale": "x"}),
        ("update_field_mapping", {"target_table": "condition_occurrence", "mapping_index": n,
                                  "target_field": "condition_concept_id", "kind": "vocab_code",
                                  "expression": "dd.va_cause", "vocabulary": "ICD10", "rationale": "x"}),
    ]
    model = _Model(calls)
    result = _repair(state, ws, model)
    assert all(a.startswith("OK:") for a in model.answers), model.answers
    assert result.dropped and result.actions == [] and not ws.spec_yaml.exists()
    (dropped,) = _audit(ws, "repair_edits_dropped")
    assert {r["check"] for r in dropped["refused"]} == {"checks"}, dropped


def test_the_sql_validity_check_refuses_an_edit_during_the_run(repair_env):  # noqa: F811
    """An edit that the checks that read no record accept but whose table's SQL the database does not
    accept (a value no function of the build takes for that field) is refused during the run by the
    validity check, and nothing is changed."""
    state, tools = repair_env
    before = state.spec
    out = tools["update_field_mapping"].invoke({
        "target_table": "visit_occurrence", "target_field": "visit_end_date", "kind": "expression",
        "expression": "v.visit_date IS NULL", "rationale": "x"})
    assert out.startswith("REJECTED: the SQL is not valid:"), out
    assert state.spec is before and state.actions == []


def test_an_edit_whose_records_cannot_be_paired_is_refused_during_the_run(counted, monkeypatch):
    """An edit that removes a join the current value of a counted field reads cannot be counted after
    the run (its records cannot be paired with the current ones): it is refused during the run with
    the fixed text, decided by parsing the count alone, whatever the records hold."""
    import yaml

    import omop_agent.quality.repair as repair
    from omop_agent.quality.repair import RepairState, build_repair_tools

    state, _, data, _ = counted
    joined = state.spec.mapping_for("condition_occurrence").model_dump(mode="json")
    joined["joins"] = [{"table": "deaths", "alias": "dd", "join_type": "left", "on": "dd.individual_id = d.individual_id"}]
    for f in joined["fields"]:
        if f["target_field"] == "condition_start_date":
            f["expression"] = "COALESCE(d.dx_date::date, dd.dod::date)"
    spec = state.spec.model_copy(deep=True)
    pos = next(i for i, tm in enumerate(spec.table_mappings) if tm.target_table == "condition_occurrence")
    spec.table_mappings[pos] = type(spec.table_mappings[pos]).model_validate(joined)
    unjoined = dict(joined, joins=[])
    for f in unjoined["fields"]:
        if f["target_field"] == "condition_start_date":
            f["expression"] = "d.dx_date::date"
    answers = []
    for n in (0, 3 * state.cfg.privacy.min_cell_count):
        data.set(n)
        fresh = RepairState(spec=spec, conn=state.conn, schemas=state.schemas, cfg=state.cfg, profile=state.profile,
                            link_columns=state.link_columns, iteration=1, actions=[], trigger="t")
        tool = {t.name: t for t in build_repair_tools(fresh)}["replace_table_mapping"]
        answers.append(tool.invoke({"target_table": "condition_occurrence", "mapping_yaml": yaml.safe_dump(unjoined),
                                    "rationale": "x"}))
        assert fresh.spec is spec and fresh.actions == []
    assert answers == ["REJECTED: " + repair._unpaired_issue("condition_occurrence", "condition_start_date")] * 2


def test_what_the_model_is_told_matches_when_edits_are_counted(tmp_path):
    """The system prompt and both edit tools say what happens: an edit is answered from checks that
    read no record and from its SQL's validity, its counts run after the agent run, and a refused
    counted edit drops every edit of the round. None of them promises an EXPLAIN during the run."""
    from omop_agent.quality.repair import REPAIR_SYSTEM, ROUND_RULE, RepairState, build_repair_tools
    from test_quality import load_ref, plain_config

    bare = RepairState(spec=load_ref(), conn=None, schemas=None, cfg=plain_config(tmp_path), profile=None,
                       link_columns={})
    text = " ".join(REPAIR_SYSTEM.split())
    assert "EXPLAIN" not in text
    assert "after you finish" in text and "every edit of that round is dropped" in text
    for name in ("update_field_mapping", "replace_table_mapping"):
        (tool,) = [t for t in build_repair_tools(bare) if t.name == name]
        assert "EXPLAIN" not in tool.description and "after you finish" in tool.description, tool.description
        assert "every edit of the round is dropped" in tool.description, tool.description
    assert "every edit of this round is dropped" in ROUND_RULE


# ---- what the checks answer when they cannot run -------------------------------------------------

def _fresh_tools(state, spec=None):
    from omop_agent.quality.repair import RepairState, build_repair_tools

    fresh = RepairState(spec=spec or state.spec, conn=state.conn, schemas=state.schemas, cfg=state.cfg,
                        profile=state.profile, link_columns=state.link_columns, iteration=1, actions=[], trigger="t")
    return fresh, {t.name: t for t in build_repair_tools(fresh)}


def test_a_statement_that_cannot_be_read_back_after_prepare_is_an_error(repair_env, monkeypatch):  # noqa: F811
    """When the validity check cannot read back the statement it prepared, it raises: that is never
    taken for a statement that names something that is not there."""
    import omop_agent.quality.repair as repair
    from omop_agent.db import rollback_only

    state, _ = repair_env
    real = repair.fetch_one
    monkeypatch.setattr(repair, "fetch_one",
                        lambda conn, sql, *a, **k: None if "pg_prepared_statements" in sql else real(conn, sql, *a, **k))
    with rollback_only(state.conn):
        with pytest.raises(RuntimeError):
            repair._prepare(state.conn, "SELECT 1::int AS n")
    with pytest.raises(RuntimeError):
        repair._plans(state.conn, state.schemas, state.cfg, "SELECT 1::int AS n")


def test_a_check_that_cannot_be_read_back_after_the_run_keeps_no_edit(counted, monkeypatch):
    """After the agent run, a validity check that cannot read back its prepared statement stops the
    repair with an error: a counted edit that would be refused is not kept, the spec is not written,
    the round's edits are recorded as reverted, and the audit names the error's type only."""
    import json

    import omop_agent.quality.repair as repair

    state, ws, data, nulling = counted
    data.set(3 * state.cfg.privacy.min_cell_count)
    real_end, real_fetch = repair.end_of_round, repair.fetch_one

    def end_of_round(*args, **kwargs):
        monkeypatch.setattr(repair, "fetch_one", lambda conn, sql, *a, **k: None if "pg_prepared_statements" in sql
                            else real_fetch(conn, sql, *a, **k))
        try:
            return real_end(*args, **kwargs)
        finally:
            monkeypatch.setattr(repair, "fetch_one", real_fetch)

    monkeypatch.setattr(repair, "end_of_round", end_of_round)
    model = _Model([nulling])
    with pytest.raises(RuntimeError):
        _repair(state, ws, model)
    assert model.answers[0].startswith("OK:"), model.answers
    assert not ws.spec_yaml.exists()
    assert all(a["reverted"] for a in json.loads(ws.repairs_json.read_text()))
    (failed,) = _audit(ws, "repair_dry_run_failed")
    assert failed["error"] == "RuntimeError"
    assert not _audit(ws, "repair_guard_skipped") and not _audit(ws, "repair")


def test_an_edit_whose_answer_cannot_be_made_is_not_applied(counted, monkeypatch):
    """An error while the answer to an accepted edit is made refuses the call with the fixed text, and
    the edit is not applied: the spec and the edits of the round are as they were."""
    import omop_agent.quality.repair as repair

    state, _, _, _ = counted

    def counted_(*args, **kwargs):
        raise RuntimeError("cannot tell 'Wafula'")

    monkeypatch.setattr(repair, "_counted", counted_)
    fresh, tools = _fresh_tools(state)
    out = tools[VISIT_END[0]].invoke(VISIT_END[1])
    assert out.startswith("ERROR: update_field_mapping failed (RuntimeError);") and "Wafula" not in out, out
    assert fresh.spec is state.spec and fresh.actions == []


# errors of a database that cannot answer; a statement timeout (QueryCanceled) ends the repair loop instead
_DATABASE_ERRORS = ["OperationalError", "LockNotAvailable", "InsufficientPrivilege", "InternalError"]


def _database_error(name: str):
    import psycopg

    return {"OperationalError": psycopg.OperationalError,
            "LockNotAvailable": psycopg.errors.LockNotAvailable,
            "InsufficientPrivilege": psycopg.errors.InsufficientPrivilege,
            "InternalError": psycopg.errors.lookup("XX000")}[name]("the database failed near 'Wafula'")


def _failing(monkeypatch, verb: str, error) -> None:
    """Make every statement that starts with ``verb`` fail with ``error`` (sent by the repair module)."""
    import omop_agent.quality.repair as repair

    real = repair.execute

    def execute(conn, sql, *args, **kwargs):
        if str(sql).lstrip().upper().startswith(verb):
            raise error
        return real(conn, sql, *args, **kwargs)

    monkeypatch.setattr(repair, "execute", execute)


@pytest.mark.parametrize("error", _DATABASE_ERRORS)
def test_a_database_that_cannot_check_an_edit_during_the_run_stops_the_run(repair_env, monkeypatch, error):  # noqa: F811
    """While the agent runs, a validity check that the database cannot run (a lost connection, a
    lock, a refused permission, an internal error) stops the run (ToolStopped), whose text
    names the error's type only; the model is never told that its SQL is not valid."""
    from omop_agent.llm.base import ToolStopped

    state, _ = repair_env
    fresh, tools = _fresh_tools(state)
    _failing(monkeypatch, "PREPARE", _database_error(error))
    with pytest.raises(ToolStopped) as stop:
        tools[VISIT_END[0]].invoke(VISIT_END[1])
    assert "Wafula" not in str(stop.value) and "not valid" not in str(stop.value)
    assert fresh.spec is state.spec and fresh.actions == []


@pytest.mark.parametrize("error", _DATABASE_ERRORS)
def test_a_database_that_cannot_plan_after_the_run_stops_the_run(counted, monkeypatch, error):
    """After the agent run, a plan that the database cannot make for a reason that is not about the
    SQL stops the run (ToolStopped): the round's edits are recorded as reverted, the spec is not
    written, and the audit names the error's type only."""
    import json

    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state, ws, _, _ = counted
    real_end = repair.end_of_round

    def end_of_round(*args, **kwargs):
        _failing(monkeypatch, "EXPLAIN", _database_error(error))
        return real_end(*args, **kwargs)

    monkeypatch.setattr(repair, "end_of_round", end_of_round)
    with pytest.raises(ToolStopped) as stop:
        _repair(state, ws, _Model([VISIT_END]))
    assert "Wafula" not in str(stop.value)
    assert not ws.spec_yaml.exists()
    assert all(a["reverted"] for a in json.loads(ws.repairs_json.read_text()))
    (failed,) = _audit(ws, "repair_dry_run_failed")
    assert failed["error"] == type(_database_error(error)).__name__ and "Wafula" not in json.dumps(failed)


def test_a_database_that_cannot_tell_a_failed_counts_plan_stops_the_run(counted, monkeypatch):
    """After a count fails, a database that cannot check that count's SQL stops the run (ToolStopped),
    not only the repair loop."""
    import psycopg

    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state, _, data, nulling = counted
    data.set(0)
    fresh, tools = _fresh_tools(state)
    assert tools[nulling[0]].invoke(nulling[1]).startswith("OK:")
    monkeypatch.setattr(repair, "_never_loaded", lambda *a, **k: False)
    monkeypatch.setattr(repair, "_guard_count", lambda *a, **k: (None, "DivisionByZero"))
    _failing(monkeypatch, "PREPARE", psycopg.OperationalError("the connection was lost"))
    with pytest.raises(ToolStopped):
        repair.end_of_round(fresh, state.spec)


def test_an_edit_whose_count_cannot_be_built_is_told_so(counted, monkeypatch):
    """During the run, an edit whose dry-run count after the run cannot be built is refused with a
    fixed text that says so, and does not say that a count ran."""
    import omop_agent.etl.compiler as compiler
    import omop_agent.quality.repair as repair

    state, _, _, nulling = counted

    def nulling_count_sql(*args, **kwargs):
        raise compiler.CompileError("cannot build")

    monkeypatch.setattr(compiler, "nulling_count_sql", nulling_count_sql)
    fresh, tools = _fresh_tools(state)
    out = tools[nulling[0]].invoke(nulling[1])
    assert out == "REJECTED: " + repair._unbuilt_count_issue("visit_occurrence"), out
    assert "failed" not in out and "took too long" not in out
    assert fresh.actions == []


def test_a_count_whose_sql_is_not_valid_is_told_so(counted, monkeypatch):
    """A dry-run count whose SQL the database does not accept (for a reason other than a name that is
    not there) refuses the edit with the same fixed text, which does not say that a count ran."""
    import psycopg

    import omop_agent.quality.repair as repair

    state, _, _, _ = counted
    old = state.spec.mapping_for("visit_occurrence")
    new = old.model_copy(deep=True)
    fm = next(f for f in new.fields if f.target_field == "visit_start_date")
    fm.kind, fm.expression = "expression", "CASE WHEN v.visit_id = 'x' THEN NULL ELSE v.visit_date::date END"
    monkeypatch.setattr(repair, "_prepare", lambda conn, sql: psycopg.errors.DatatypeMismatch("x"))
    out = repair._count_plan_issue(old, new, state.spec, state.conn, state.schemas, state.cfg)
    assert out == repair._unbuilt_count_issue("visit_occurrence", "visit_start_date"), out


def test_count_records_gives_the_fixed_text_when_its_failure_cannot_be_recorded(repair_env, tmp_path, monkeypatch):  # noqa: F811
    """count_records answers an error of its query with the one fixed text even when the record of
    that error cannot be written."""
    from omop_agent.workspace import Workspace

    state, tools = repair_env
    state.ws = Workspace(tmp_path / "ws")

    def audit(self, *args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(Workspace, "audit", audit)
    out = tools["count_records"].invoke({"table": "cdm.condition_occurrence", "filters": [
        {"column": "condition_concept_id", "op": "=", "value": "Wafula"}]})
    assert out == COUNT_RECORDS_FAILED


# ---- one rule for a database that cannot answer, wherever a check runs ---------------------------

@pytest.mark.parametrize("error", _DATABASE_ERRORS)
def test_a_database_that_cannot_set_up_a_check_during_the_run_stops_the_run(repair_env, monkeypatch, error):  # noqa: F811
    """While the agent runs, a check whose setup the database cannot do (the session settings of the
    build, here) stops the run (ToolStopped), naming the error's type only: the model is not told to
    try another way."""
    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state, _ = repair_env
    fresh, tools = _fresh_tools(state)

    def apply_session(*args, **kwargs):
        raise _database_error(error)

    monkeypatch.setattr(repair, "apply_session", apply_session)
    with pytest.raises(ToolStopped) as stop:
        tools[VISIT_END[0]].invoke(VISIT_END[1])
    assert "Wafula" not in str(stop.value) and type(_database_error(error)).__name__ in str(stop.value)
    assert fresh.spec is state.spec and fresh.actions == []


@pytest.mark.parametrize("error", _DATABASE_ERRORS)
def test_a_database_that_cannot_judge_a_value_of_its_own_during_the_run_stops_the_run(counted, monkeypatch, error):
    """While the agent runs, the check of a value of its own that the database cannot run stops the
    run (ToolStopped); it is never told to the model as an expression that cannot be judged."""
    from omop_agent.llm.base import ToolStopped

    state, _, _, nulling = counted
    fresh, tools = _fresh_tools(state)
    _failing(monkeypatch, "SET LOCAL TRANSACTION_READ_ONLY", _database_error(error))
    with pytest.raises(ToolStopped) as stop:
        tools[nulling[0]].invoke(nulling[1])
    assert "Wafula" not in str(stop.value)
    assert fresh.spec is state.spec and fresh.actions == []


@pytest.mark.parametrize("error", ["OperationalError", "InsufficientPrivilege"])
def test_a_database_that_cannot_judge_a_value_of_its_own_after_the_run_stops_the_run(counted, monkeypatch, error):
    """After the agent run, the check of a value of its own that the database cannot run stops the
    run (ToolStopped): the round is not dropped, its edits are recorded as reverted, and the spec is
    not written."""
    import json

    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state, ws, data, nulling = counted
    data.set(0)
    real_end = repair.end_of_round

    def end_of_round(*args, **kwargs):
        _failing(monkeypatch, "SET LOCAL TRANSACTION_READ_ONLY", _database_error(error))
        return real_end(*args, **kwargs)

    monkeypatch.setattr(repair, "end_of_round", end_of_round)
    with pytest.raises(ToolStopped):
        _repair(state, ws, _Model([nulling]))
    assert not ws.spec_yaml.exists() and not _audit(ws, "repair_edits_dropped")
    assert all(a["reverted"] for a in json.loads(ws.repairs_json.read_text()))
    (failed,) = _audit(ws, "repair_dry_run_failed")
    assert failed["error"] == type(_database_error(error)).__name__


def test_a_failed_counts_plan_that_the_database_cannot_set_up_stops_the_run(counted, monkeypatch):
    """After a count fails, a database that cannot set up the check of that count's SQL (a lost
    connection, or a grant the connection's role lacks) stops the run (ToolStopped); an error about
    the SQL of that setup leaves the plan untold."""
    import psycopg

    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state = counted[0]

    def plans(error):
        def raises(*args, **kwargs):
            raise error
        return raises

    for name in ("OperationalError", "InsufficientPrivilege"):
        monkeypatch.setattr(repair, "_plans", plans(_database_error(name)))
        with pytest.raises(ToolStopped) as stop:
            repair._planned(state.conn, state.schemas, state.cfg, "SELECT 1")
        assert name in str(stop.value) and "Wafula" not in str(stop.value)
    monkeypatch.setattr(repair, "_plans", plans(psycopg.errors.UndefinedTable("no such table 'Wafula'")))
    assert repair._planned(state.conn, state.schemas, state.cfg, "SELECT 1") == (None, "UndefinedTable")


def test_a_dry_run_count_that_the_database_cannot_run_stops_the_run(counted, monkeypatch):
    """A dry-run count that the database cannot run (a lost connection, or a grant the connection's
    role lacks) stops the run (ToolStopped); a count whose SQL fails on what it computes is a failed
    count."""
    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state = counted[0]
    conn, schemas, cfg = state.conn, state.schemas, state.cfg
    assert repair._guard_count(conn, schemas, cfg, "SELECT 1 / (count(*) - count(*)) AS n FROM pg_class") == (
        None, "DivisionByZero")
    for name in ("OperationalError", "InsufficientPrivilege"):
        _failing(monkeypatch, "SET LOCAL TRANSACTION_READ_ONLY", _database_error(name))
        with pytest.raises(ToolStopped) as stop:
            repair._guard_count(conn, schemas, cfg, "SELECT 1 AS n")
        assert name in str(stop.value) and "Wafula" not in str(stop.value)


def test_a_count_after_the_run_that_the_database_cannot_run_stops_the_run(counted, monkeypatch):
    """After the agent run, a dry-run count that the database cannot run stops the run (ToolStopped),
    not only the repair loop: the round's edits are recorded as reverted, the spec is not written, and
    the audit names the error's type."""
    import json

    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state, ws, data, nulling = counted
    data.set(0)
    real_end = repair.end_of_round
    monkeypatch.setattr(repair, "_filled_issue", lambda *a, **k: None)

    def end_of_round(*args, **kwargs):
        _failing(monkeypatch, "SET LOCAL TRANSACTION_READ_ONLY", _database_error("OperationalError"))
        return real_end(*args, **kwargs)

    monkeypatch.setattr(repair, "end_of_round", end_of_round)
    with pytest.raises(ToolStopped):
        _repair(state, ws, _Model([nulling]))
    assert not ws.spec_yaml.exists()
    assert all(a["reverted"] for a in json.loads(ws.repairs_json.read_text()))
    assert [(e["error"], e["raised"]) for e in _audit(ws, "repair_dry_run_failed")] == [
        ("OperationalError", "ToolStopped")]
    assert not _audit(ws, "repair_guard_failed")


def test_count_records_stops_the_run_when_the_database_cannot_count(repair_env, monkeypatch):  # noqa: F811
    """count_records stops the run (ToolStopped) when the database cannot run its count (a lost
    connection, or a grant the connection's role lacks); only an error about the count's SQL (a filter
    value its column cannot read) gets the fixed text."""
    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state, tools = repair_env
    real = repair._rows
    for name in ("OperationalError", "InsufficientPrivilege"):
        def rows(*args, name=name, **kwargs):
            raise _database_error(name)

        monkeypatch.setattr(repair, "_rows", rows)
        with pytest.raises(ToolStopped) as stop:
            tools["count_records"].invoke({"table": "cdm.condition_occurrence"})
        assert name in str(stop.value) and "Wafula" not in str(stop.value)
    monkeypatch.setattr(repair, "_rows", real)
    assert tools["count_records"].invoke({"table": "cdm.condition_occurrence", "filters": [
        {"column": "condition_concept_id", "op": "=", "value": "Wafula"}]}) == COUNT_RECORDS_FAILED


@pytest.fixture
def doomed(repair_env):  # noqa: F811
    """(state on a connection of its own, kill): ``kill()`` ends that connection's server process, as a
    lost connection does; the fixture's own connection is not touched."""
    import psycopg

    from conftest import DB_URL
    from omop_agent.db import connect

    state, _ = repair_env
    own = connect(DB_URL)
    pid = own.info.backend_pid

    def kill():
        with psycopg.connect(DB_URL, autocommit=True) as other:
            other.execute("SELECT pg_terminate_backend(%s)", [pid])

    fresh, tools = _fresh_tools(state)
    fresh.conn = own
    yield fresh, tools, kill
    own.close()


def test_a_connection_lost_during_count_records_stops_the_run(doomed, monkeypatch):
    """A connection lost while count_records runs stops the run (ToolStopped)."""
    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state, tools, kill = doomed
    real = repair._rows

    def rows(*args, **kwargs):
        kill()
        return real(*args, **kwargs)

    monkeypatch.setattr(repair, "_rows", rows)
    with pytest.raises(ToolStopped):
        tools["count_records"].invoke({"table": "cdm.condition_occurrence"})


def test_a_connection_lost_during_a_dry_run_count_stops_the_run(doomed, monkeypatch):
    """A connection lost while a dry-run count runs stops the run (ToolStopped)."""
    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state, _, kill = doomed
    real = repair.execute

    def execute(conn, sql, *args, **kwargs):
        if str(sql).lstrip().upper().startswith("SET LOCAL TRANSACTION_READ_ONLY"):
            kill()
        return real(conn, sql, *args, **kwargs)

    monkeypatch.setattr(repair, "execute", execute)
    with pytest.raises(ToolStopped):
        repair._guard_count(state.conn, state.schemas, state.cfg, "SELECT 1 AS n")


def test_a_mapping_that_the_compiler_trips_over_is_an_error(counted, monkeypatch):
    """Only the spec compiler's own refusal is a mapping that does not compile. Any other error of the
    compiler refuses the call during the run with its type only, and after the run is raised, with
    the round's edits recorded as reverted."""
    import json

    import omop_agent.etl.compiler as compiler
    import omop_agent.quality.repair as repair

    state, ws, _, _ = counted
    real = compiler.compile_table

    def compile_table(tm, *args, **kwargs):
        if tm.target_table == "visit_occurrence":
            raise KeyError("a bug that quotes 'Wafula'")
        return real(tm, *args, **kwargs)

    monkeypatch.setattr(compiler, "compile_table", compile_table)
    fresh, tools = _fresh_tools(state)
    out = tools[VISIT_END[0]].invoke(VISIT_END[1])
    assert out.startswith("ERROR: update_field_mapping failed (KeyError);") and "Wafula" not in out, out
    got = tools["get_table_mapping"].invoke({"target_table": "visit_occurrence"})
    assert got.startswith("ERROR: get_table_mapping failed (KeyError);") and "Wafula" not in got, got
    monkeypatch.setattr(compiler, "compile_table", real)
    real_end = repair.end_of_round

    def end_of_round(*args, **kwargs):
        monkeypatch.setattr(compiler, "compile_table", compile_table)
        return real_end(*args, **kwargs)

    monkeypatch.setattr(repair, "end_of_round", end_of_round)
    with pytest.raises(KeyError):
        _repair(state, ws, _Model([VISIT_END]))
    assert all(a["reverted"] for a in json.loads(ws.repairs_json.read_text()))
    assert [e["error"] for e in _audit(ws, "repair_dry_run_failed")] == ["KeyError"]
    assert not _audit(ws, "repair_guard_failed")


def test_a_plan_check_needs_somewhere_to_report(counted):
    """The plan check after the agent run is never run without a place to report what it cannot
    plan (``events``): that is what makes such a table end the repair."""
    import omop_agent.quality.repair as repair

    state = counted[0]
    tm = state.spec.mapping_for("visit_occurrence")
    with pytest.raises(TypeError):
        repair.compile_issue(tm, state.spec, state.conn, state.schemas, state.cfg, None, plan=True)
    with pytest.raises(TypeError):
        repair.validate_mapping(tm, state.spec, state.conn, state.schemas, state.cfg)


def test_a_plan_failure_keeps_its_type_when_its_record_cannot_be_written(counted, monkeypatch, caplog):
    """When the record of a table that cannot be planned after the run cannot be written, the repair
    still stops, and the log names the plan's own error type as well as the record's."""
    import json
    import logging

    from omop_agent.quality.repair import RepairStopped
    from omop_agent.workspace import Workspace

    state, ws, _, _ = counted
    real_audit = Workspace.audit

    def audit(self, event, **fields):
        if event == "repair_guard_failed":
            raise OSError("disk full")
        return real_audit(self, event, **fields)

    monkeypatch.setattr(Workspace, "audit", audit)
    caplog.set_level(logging.DEBUG, logger="omop_agent.quality.repair")
    with pytest.raises(RepairStopped):
        _repair(state, ws, _Model([_edit("visit_occurrence", "visit_end_date",
                                         "COALESCE(v.discharge_date::date, v.visit_date::date) + (1 / 0)")]))
    messages = [r.getMessage() for r in caplog.records]
    assert any("DivisionByZero" in m and "OSError" in m for m in messages), messages
    assert all(a["reverted"] for a in json.loads(ws.repairs_json.read_text()))
    assert not ws.spec_yaml.exists()


def test_count_records_logs_both_types_when_its_failure_cannot_be_recorded(repair_env, tmp_path, monkeypatch,  # noqa: F811
                                                                           caplog):
    """When count_records cannot record its failed count, the log names the count's error type and
    the record's."""
    import logging

    from omop_agent.workspace import Workspace

    state, tools = repair_env
    state.ws = Workspace(tmp_path / "ws")

    def audit(self, *args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(Workspace, "audit", audit)
    caplog.set_level(logging.DEBUG, logger="omop_agent.quality.repair")
    tools["count_records"].invoke({"table": "cdm.condition_occurrence", "filters": [
        {"column": "condition_concept_id", "op": "=", "value": "Wafula"}]})
    messages = [r.getMessage() for r in caplog.records]
    assert any("InvalidTextRepresentation" in m and "OSError" in m for m in messages), messages


def test_edits_accepted_before_the_model_became_unavailable_are_recorded_as_reverted(counted):
    """When the model becomes unavailable after edits were accepted, those edits are recorded as
    reverted, as after a stop, and the spec is not written."""
    import json

    from omop_agent.llm.base import LLMUnavailable

    state, ws, _, _ = counted
    model = _Model([VISIT_END], then=LLMUnavailable("no recording"))
    result = _repair(state, ws, model)
    assert model.answers[0].startswith("OK:"), model.answers
    assert result.spec == state.spec and result.actions == []
    saved = json.loads(ws.repairs_json.read_text())
    assert len(saved) == 1 and saved[0]["reverted"] is True
    assert not ws.spec_yaml.exists() and _audit(ws, "repair_skipped")


def test_the_current_value_is_judged_only_when_its_mapping_passes_the_scope_check(counted):
    """The check of a value of its own runs the current expression only when the current mapping
    passes the scope check the new mapping gets; otherwise the current value cannot be judged and the
    edit is refused with the fixed text."""
    import omop_agent.quality.repair as repair

    state = counted[0]
    conn, schemas, cfg = state.conn, state.schemas, state.cfg
    execute(conn, f"CREATE FUNCTION {qi(schemas.src)}.site_first_date() RETURNS date STABLE LANGUAGE sql AS "
                  f"$$ SELECT min(visit_date)::date FROM {qi(schemas.src)}.clinic_visits $$")
    conn.commit()
    tm = state.spec.mapping_for("visit_occurrence")

    def with_start(expression: str):
        new = tm.model_copy(deep=True)
        fm = next(f for f in new.fields if f.target_field == "visit_start_date")
        fm.kind, fm.expression = "expression", expression
        return new

    old = with_start(f"COALESCE(v.visit_date::date, {schemas.src}.site_first_date())")
    new = with_start("COALESCE(v.visit_date::date, DATE '2000-01-01')")
    assert repair._filled_issue(old, new, conn, schemas, cfg) == repair._unjudged_issue(
        "visit_occurrence", "visit_start_date")
    # a current mapping in scope is judged: its expression gives such rows a value too
    in_scope = with_start("COALESCE(v.visit_date::date, DATE '1999-01-01')")
    assert repair._filled_issue(in_scope, new, conn, schemas, cfg) is None


# ---- a check that takes too long ends the repair loop ---------------------------------------------

def _timeout():
    import psycopg

    return psycopg.errors.QueryCanceled("canceling statement due to statement timeout near 'Wafula'")


def test_a_count_that_takes_too_long_during_the_run_ends_the_repair_loop(counted, monkeypatch):
    """While the agent runs, a count_records query that the database cancels at its statement timeout
    ends the repair loop as a failed count does: the model gets no answer for that call and no further
    turn, the edits accepted before it are recorded as reverted, the spec is not written, and the
    audit names the check and the error's type only. The run goes on (RepairStopped, not
    ToolStopped)."""
    import json

    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state, ws, _, _ = counted
    model = _Model([VISIT_END, ("count_records", {"table": "cdm.condition_occurrence"}), VISIT_END])
    real = repair._rows

    def rows(conn, *args, **kwargs):
        if model.answers:  # after the first call: the count runs longer than its (shortened) timeout
            conn.execute("SET LOCAL statement_timeout = 200")
            conn.execute("SELECT pg_sleep(2)")
        return real(conn, *args, **kwargs)

    monkeypatch.setattr(repair, "_rows", rows)
    with pytest.raises(repair.RepairStopped) as stop:
        _repair(state, ws, model)
    assert not isinstance(stop.value, ToolStopped)
    assert len(model.answers) == 1 and model.answers[0].startswith("OK:"), model.answers
    assert not ws.spec_yaml.exists()
    assert [a["reverted"] for a in json.loads(ws.repairs_json.read_text())] == [True]
    assert [(e["check"], e["error"]) for e in _audit(ws, "repair_check_timed_out")] == [
        ("count_records", "QueryCanceled")]
    assert not _audit(ws, "repair_dry_run_failed") and not _audit(ws, "repair_stopped")
    _usable_after_a_timeout(state.conn)


def _usable_after_a_timeout(conn) -> None:
    """The connection a check timed out on can go on: no transaction is left failed, the role and the
    statement timeout are the session's own, and a query runs."""
    import psycopg

    assert conn.info.transaction_status in (psycopg.pq.TransactionStatus.IDLE, psycopg.pq.TransactionStatus.INTRANS), (
        conn.info.transaction_status)
    row = conn.execute("SELECT current_user = session_user AS own_role, "
                       "current_setting('statement_timeout') AS timeout").fetchone()
    assert row["own_role"] and row["timeout"] != "200ms", row
    conn.rollback()


@pytest.mark.parametrize("site", ["PREPARE", "setup", "SET LOCAL TRANSACTION_READ_ONLY", "mapping_scope",
                                  "identifier_reads"])
def test_a_check_that_takes_too_long_during_the_run_ends_the_repair_loop(counted, monkeypatch, tmp_path, site):
    """While the agent runs, a check of an edit that the database cancels at a statement timeout (the
    validity check, a check's setup, the check of a value of its own, the scope and identifier
    checks) ends the repair loop: the call
    gets no answer, the edit is not applied, every later call stops without running, and the audit
    names the tool and the error's type only."""
    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped
    from omop_agent.workspace import Workspace

    state, _, _, nulling = counted
    fresh, tools = _fresh_tools(state)
    fresh.ws = Workspace(tmp_path / "own")
    if site in ("setup", "mapping_scope", "identifier_reads"):
        def times_out(*args, **kwargs):
            raise _timeout()

        monkeypatch.setattr(repair, "apply_session" if site == "setup" else site, times_out)
    else:
        _failing(monkeypatch, site, _timeout())
    edit = nulling if site.startswith("SET") else VISIT_END
    with pytest.raises(repair.RepairStopped) as stop:
        tools[edit[0]].invoke(edit[1])
    assert not isinstance(stop.value, ToolStopped) and "Wafula" not in str(stop.value)
    assert fresh.stopped and fresh.actions == [] and fresh.spec is state.spec
    assert [(e["check"], e["error"]) for e in _audit(fresh.ws, "repair_check_timed_out")] == [
        ("update_field_mapping", "QueryCanceled")]
    with pytest.raises(repair.RepairStopped):
        tools["count_records"].invoke({"table": "cdm.condition_occurrence"})


@pytest.mark.parametrize("site", ["EXPLAIN", "SET LOCAL TRANSACTION_READ_ONLY"])
def test_a_check_that_takes_too_long_after_the_run_ends_the_repair_loop(counted, monkeypatch, site):
    """After the agent run, a plan or a count that the database cancels at a statement timeout ends the
    repair loop: the round is not dropped, its edits are recorded as reverted, the spec is not
    written, the model gets no further prompt, and the audit names the check and the error's type
    only. The run goes on (RepairStopped, not ToolStopped)."""
    import json

    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state, ws, data, nulling = counted
    data.set(0)
    real_end = repair.end_of_round

    def end_of_round(*args, **kwargs):
        _failing(monkeypatch, site, _timeout())
        return real_end(*args, **kwargs)

    monkeypatch.setattr(repair, "end_of_round", end_of_round)
    model = _Model([nulling])
    with pytest.raises(repair.RepairStopped) as stop:
        _repair(state, ws, model)
    assert not isinstance(stop.value, ToolStopped)
    assert len(model.prompts) == 1
    assert not ws.spec_yaml.exists() and not _audit(ws, "repair_edits_dropped")
    assert all(a["reverted"] for a in json.loads(ws.repairs_json.read_text()))
    assert [(e["check"], e["error"]) for e in _audit(ws, "repair_check_timed_out")] == [("dry run", "QueryCanceled")]
    assert not _audit(ws, "repair_dry_run_failed")
    assert "Wafula" not in json.dumps(ws.read_audit())


def test_a_dry_run_count_or_plan_that_takes_too_long_ends_the_repair_loop(counted, monkeypatch):
    """A dry-run count that the database cancels at its statement timeout, or a failed count's plan
    whose setup it cancels, ends the repair loop (RepairStopped, not ToolStopped), carrying the
    error's type."""
    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state = counted[0]
    conn, schemas, cfg = state.conn, state.schemas, state.cfg
    monkeypatch.setattr(repair, "COUNT_TIMEOUT_MS", 200)
    with pytest.raises(repair.RepairStopped) as stop:
        repair._guard_count(conn, schemas, cfg, "SELECT count(*) AS n FROM generate_series(1, 400000000)")
    assert not isinstance(stop.value, ToolStopped)
    assert isinstance(stop.value.__cause__, __import__("psycopg").errors.QueryCanceled)
    assert stop.value.error == "QueryCanceled"
    monkeypatch.setattr(repair, "COUNT_TIMEOUT_MS", 60_000)

    def plans(*args, **kwargs):
        raise _timeout()

    monkeypatch.setattr(repair, "_plans", plans)
    with pytest.raises(repair.RepairStopped) as stop:
        repair._planned(conn, schemas, cfg, "SELECT 1")
    assert not isinstance(stop.value, ToolStopped) and "Wafula" not in str(stop.value)


def test_a_real_count_timeout_after_the_run_ends_the_repair_loop_and_leaves_the_connection_usable(counted, monkeypatch):
    """After the agent run, a dry-run count that the database really cancels at its statement timeout
    ends the repair loop (RepairStopped, not ToolStopped), and the connection can go on."""
    import json

    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state, ws, data, _ = counted
    data.set(0)
    slow = _edit("visit_occurrence", "visit_start_date",
                 f"CASE WHEN v.visit_id IN ({_listed(data.visits)}) THEN NULL ELSE v.visit_date::date + "
                 "(SELECT count(*) * 0 FROM generate_series(1, 500000 + length(v.visit_id)))::int END")
    monkeypatch.setattr(repair, "COUNT_TIMEOUT_MS", 200)
    model = _Model([slow])
    with pytest.raises(repair.RepairStopped) as stop:
        _repair(state, ws, model)
    assert not isinstance(stop.value, ToolStopped)
    assert model.answers[0].startswith("OK:"), model.answers
    assert [(e["check"], e["error"]) for e in _audit(ws, "repair_check_timed_out")] == [("dry run", "QueryCanceled")]
    assert all(a["reverted"] for a in json.loads(ws.repairs_json.read_text())) and not ws.spec_yaml.exists()
    _usable_after_a_timeout(state.conn)


@pytest.mark.parametrize("site", ["compile_issue", "_never_loaded"])
def test_a_setup_that_takes_too_long_after_the_run_ends_the_repair_loop(counted, monkeypatch, site):
    """After the agent run, the setup of the plan (``compile_issue``) or of the check that the current
    mapping ever loaded (``_never_loaded``), cancelled at a statement timeout, ends the repair loop as
    any check that takes too long does: the audit records a check that took too long, not a failed dry
    run, the round's edits are recorded as reverted, and the run goes on (RepairStopped, not
    ToolStopped)."""
    import json
    import sys

    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state, ws, data, nulling = counted
    data.set(0)
    real_apply, real_end = repair.apply_session, repair.end_of_round
    after_the_run, hit = [], []

    def at_site() -> bool:
        frame = sys._getframe(2)
        if site == "compile_issue":
            return frame.f_code.co_name == "compile_issue" and bool(frame.f_locals.get("plan"))
        while frame is not None:
            if frame.f_code.co_name == "_never_loaded":
                return True
            frame = frame.f_back
        return False

    def apply_session(*args, **kwargs):
        if after_the_run and at_site():
            hit.append(site)
            raise _timeout()
        return real_apply(*args, **kwargs)

    def end_of_round(*args, **kwargs):
        after_the_run.append(True)
        return real_end(*args, **kwargs)

    monkeypatch.setattr(repair, "apply_session", apply_session)
    monkeypatch.setattr(repair, "end_of_round", end_of_round)
    model = _Model([nulling])
    with pytest.raises(repair.RepairStopped) as stop:
        _repair(state, ws, model)
    assert hit == [site]
    assert not isinstance(stop.value, ToolStopped) and stop.value.error == "QueryCanceled"
    assert model.answers[0].startswith("OK:") and len(model.prompts) == 1
    assert not ws.spec_yaml.exists()
    assert [a["reverted"] for a in json.loads(ws.repairs_json.read_text())] == [True]
    assert [(e["check"], e["error"]) for e in _audit(ws, "repair_check_timed_out")] == [("dry run", "QueryCanceled")]
    assert not _audit(ws, "repair_dry_run_failed")
    assert "Wafula" not in json.dumps(ws.read_audit())


def test_a_bug_after_a_failed_count_is_raised_as_itself(counted, monkeypatch):
    """After the agent run, a bug (an error that is not the database's) met after a count failed is
    raised as itself, so the quality stage fails: only a failed count, a table that cannot be planned
    or a check that takes too long ends the repair loop alone. The round's edits are recorded as
    reverted, and the audit names the bug's type."""
    import json

    import omop_agent.quality.repair as repair

    state, ws, data, nulling = counted
    data.set(0)

    def end_of_round(state, start):
        state.guard_failed("dropped records", "visit_occurrence", "visit_start_date", "DivisionByZero",
                           repair.COUNT_FAILED)
        raise RuntimeError("a bug near 'Wafula'")

    monkeypatch.setattr(repair, "end_of_round", end_of_round)
    with pytest.raises(RuntimeError) as raised:
        _repair(state, ws, _Model([nulling]))
    assert not isinstance(raised.value, repair.RepairStopped)
    assert not ws.spec_yaml.exists()
    assert [a["reverted"] for a in json.loads(ws.repairs_json.read_text())] == [True]
    assert [(e["error"], e["raised"]) for e in _audit(ws, "repair_dry_run_failed")] == [("RuntimeError", "RuntimeError")]


def _audit_failing(ws, event: str, monkeypatch) -> None:
    """Make the audit of ``event`` (only) fail, as a full disk would."""
    real = ws.audit

    def audit(name, **fields):
        if name == event:
            raise OSError("the audit could not be written near 'Wafula'")
        return real(name, **fields)

    monkeypatch.setattr(ws, "audit", audit)


def test_a_skip_whose_audit_cannot_be_written_is_still_a_skip(counted, monkeypatch, caplog):
    """When the model becomes unavailable and the audit of that skip cannot be written, the repair is
    still skipped (the run goes on): the edits accepted before are recorded as reverted, the spec is
    not written, and the module logger names the skip's type and the audit's."""
    import json

    from omop_agent.llm.base import LLMUnavailable

    state, ws, _, _ = counted
    _audit_failing(ws, "repair_skipped", monkeypatch)
    with caplog.at_level("ERROR"):
        result = _repair(state, ws, _Model([VISIT_END], then=LLMUnavailable("no recording")))
    assert result.spec == state.spec and result.actions == []
    assert [a["reverted"] for a in json.loads(ws.repairs_json.read_text())] == [True]
    assert not ws.spec_yaml.exists()
    assert any("LLMUnavailable" in r.getMessage() and "OSError" in r.getMessage() for r in caplog.records), (
        [r.getMessage() for r in caplog.records])
    assert all("Wafula" not in r.getMessage() for r in caplog.records)


def test_a_model_error_whose_audit_cannot_be_written_keeps_the_edits_that_pass_the_counts(counted, monkeypatch, caplog):
    """When the model gives up with an error and the audit of that error cannot be written, the edits
    it made are still counted like those of a run that returned: each is recorded once, the spec
    that passed the counts is written, and the module logger names the error's type and the
    audit's."""
    import json

    from omop_agent.llm.base import LLMError

    state, ws, _, _ = counted
    _audit_failing(ws, "repair_error", monkeypatch)
    with caplog.at_level("ERROR"):
        result = _repair(state, ws, _Model([VISIT_END], then=LLMError("response truncated")))
    assert len(result.actions) == 1 and ws.spec_yaml.exists()
    assert [a["reverted"] for a in json.loads(ws.repairs_json.read_text())] == [False]
    assert any("LLMError" in r.getMessage() and "OSError" in r.getMessage() for r in caplog.records), (
        [r.getMessage() for r in caplog.records])


def _stops_on_count_records(monkeypatch) -> None:
    """count_records stops the run (the database cannot count: ToolStopped); the catalog reads of the
    other tools (plain text queries) still run."""
    import psycopg

    import omop_agent.quality.repair as repair

    real = repair._rows

    def rows(conn, query, *args, **kwargs):
        if isinstance(query, str):
            return real(conn, query, *args, **kwargs)
        raise psycopg.OperationalError("the connection was lost near 'Wafula'")

    monkeypatch.setattr(repair, "_rows", rows)


def _model_log_failing(monkeypatch) -> None:
    """Make the record of a model call that ends with an error fail, as a full disk would."""
    from omop_agent.llm.base import LLMClient

    real = LLMClient._log_call

    def log_call(self, **kwargs):
        if kwargs.get("error"):
            raise OSError("the call log could not be written")
        return real(self, **kwargs)

    monkeypatch.setattr(LLMClient, "_log_call", log_call)


@pytest.mark.parametrize("loop", ["replayed", "live"])
def test_a_stop_whose_model_call_log_cannot_be_written_still_stops_the_repair(counted, monkeypatch, tmp_path, loop):
    """When a tool stops the run (ToolStopped) and the tool loop cannot write the log of that model
    call, the stop still reaches the repair: the edits accepted before it are recorded as reverted,
    the stop is audited, the spec is not written, and no further request is made."""
    import json

    from omop_agent.llm import ReplayLLM
    from omop_agent.llm.base import ToolStopped
    from omop_agent.llm.replay import save_recording
    from omop_agent.workspace import Workspace

    state, ws, _, _ = counted
    calls = [VISIT_END, ("count_records", {"table": "cdm.condition_occurrence"})]
    llm_ws = Workspace(tmp_path / "llm")
    if loop == "replayed":
        save_recording(tmp_path / "rec", "repair", "iteration:1", {"kind": "agent", "final_text": "done",
                       "tool_calls": [{"name": n, "input": a} for n, a in calls]})
        model = ReplayLLM(tmp_path / "rec", workspace=llm_ws)
    else:
        from test_openai_compatible import Server, call, llm_for, reply

        server = Server(reply("", [call(n, a, f"c{i}") for i, (n, a) in enumerate(calls)], finish="tool_calls"),
                        reply("never sent"))
        model = llm_for(server, llm_ws)
    _stops_on_count_records(monkeypatch)
    _model_log_failing(monkeypatch)
    with pytest.raises(ToolStopped):
        _repair(state, ws, model)
    assert not list((llm_ws.root / "llm_calls").glob("*.json"))  # the log of the call could not be written
    if loop == "live":
        assert len(server.requests) == 1
    assert [a["reverted"] for a in json.loads(ws.repairs_json.read_text())] == [True]
    assert [e["error_type"] for e in _audit(ws, "repair_stopped")] == ["OperationalError"]
    assert not ws.spec_yaml.exists()


def _in_stack(name: str):
    """The frame of ``name`` among the callers of the caller, or None."""
    import sys

    frame = sys._getframe(2)
    while frame is not None:
        if frame.f_code.co_name == name:
            return frame
        frame = frame.f_back
    return None


def test_a_skip_whose_record_cannot_be_written_after_a_failed_count_still_ends_the_repair_loop(counted, monkeypatch):
    """After the agent run, when one table's count fails while it runs and the record that another
    table's current mapping was not counted (it never loaded a record) cannot be written, the repair
    loop still ends as the failed count decided (RepairStopped, not the record's error): the round's
    edits are recorded as reverted and the spec is not written."""
    import json

    import psycopg

    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import ToolStopped

    state, ws, data, nulling = counted
    data.set(0)
    cond = _edit("condition_occurrence", "condition_start_date", "NULLIF(d.dx_date, '')::date")
    after, seen = [], []
    real_end, real_fetch, real_never = repair.end_of_round, repair.fetch_one, repair._never_loaded

    def fetch_one(conn, sql, *args, **kwargs):
        guard = _in_stack("drop_guard")
        if after and _in_stack("_guard_count") is not None and guard is not None and (
                guard.f_locals.get("table") == "visit_occurrence"):
            seen.append("count failed: visit_occurrence")
            raise psycopg.errors.DivisionByZero("division by zero")
        return real_fetch(conn, sql, *args, **kwargs)

    def never_loaded(*args, **kwargs):
        guard = _in_stack("drop_guard")
        if after and guard is not None and guard.f_locals.get("table") == "condition_occurrence":
            seen.append("never loaded: condition_occurrence")
            return True
        return real_never(*args, **kwargs)

    def end_of_round(*args, **kwargs):
        after.append(True)
        _audit_failing(ws, "repair_guard_skipped", monkeypatch)
        return real_end(*args, **kwargs)

    monkeypatch.setattr(repair, "fetch_one", fetch_one)
    monkeypatch.setattr(repair, "_never_loaded", never_loaded)
    monkeypatch.setattr(repair, "end_of_round", end_of_round)
    model = _Model([nulling, cond])
    with pytest.raises(repair.RepairStopped) as stop:
        _repair(state, ws, model)
    assert not isinstance(stop.value, ToolStopped)
    assert [a[:3] for a in model.answers] == ["OK:", "OK:"], model.answers
    assert seen[0] == "count failed: visit_occurrence" and "never loaded: condition_occurrence" in seen, seen
    assert [a["reverted"] for a in json.loads(ws.repairs_json.read_text())] == [True, True]
    assert not ws.spec_yaml.exists() and not _audit(ws, "repair_dry_run_failed")


def _model_error(name: str, message: str):
    from omop_agent.llm.base import LLMCredentialsRefused, LLMError, LLMUnavailable

    return {"LLMError": LLMError, "LLMUnavailable": LLMUnavailable,
            "LLMCredentialsRefused": LLMCredentialsRefused}[name](message)


@pytest.mark.parametrize("kind", ["LLMError", "LLMUnavailable", "LLMCredentialsRefused"])
def test_a_model_call_that_ends_with_an_error_and_cannot_be_logged_keeps_nothing(counted, monkeypatch, tmp_path, kind):
    """When the model fails part-way (after an accepted edit) and the verbatim log of that call cannot
    be written, nothing of the round is kept: the log's error is raised, caused by the model's, the
    edit is recorded as reverted, and the spec is not written."""
    import json

    from omop_agent.workspace import Workspace
    from test_openai_compatible import Server, call, llm_for, reply

    state, ws, _, _ = counted
    server = Server(reply("", [call(*VISIT_END, "c0")], finish="tool_calls"))
    model = llm_for(server, Workspace(tmp_path / "llm"))
    real_post, posts = model._post, []

    def post(*args, **kwargs):
        posts.append(1)
        if len(posts) == 2:
            raise _model_error(kind, "the model server said no")
        return real_post(*args, **kwargs)

    monkeypatch.setattr(model, "_post", post)
    _model_log_failing(monkeypatch)
    with pytest.raises(OSError) as raised:
        _repair(state, ws, model)
    assert type(raised.value.__cause__).__name__ == kind
    assert [a["reverted"] for a in json.loads(ws.repairs_json.read_text())] == [True]
    assert not ws.spec_yaml.exists()


@pytest.mark.parametrize("loop", ["replayed", "live"])
def test_a_model_call_that_returns_and_cannot_be_logged_keeps_nothing(counted, monkeypatch, tmp_path, loop):
    """When the agent run returns after an accepted edit and the verbatim log of that call cannot be
    written, nothing of the round is kept: the log's error is raised, the edit is recorded as
    reverted, and the spec is not written."""
    import json

    from omop_agent.llm import ReplayLLM
    from omop_agent.llm.base import LLMClient
    from omop_agent.llm.replay import save_recording
    from omop_agent.workspace import Workspace

    state, ws, _, _ = counted
    llm_ws = Workspace(tmp_path / "llm")
    if loop == "replayed":
        save_recording(tmp_path / "rec", "repair", "iteration:1", {"kind": "agent", "final_text": "done",
                       "tool_calls": [{"name": VISIT_END[0], "input": VISIT_END[1]}]})
        model = ReplayLLM(tmp_path / "rec", workspace=llm_ws)
    else:
        from test_openai_compatible import Server, call, llm_for, reply

        model = llm_for(Server(reply("", [call(*VISIT_END, "c0")], finish="tool_calls"), reply("done")), llm_ws)

    def log_call(self, **kwargs):
        raise OSError("the call log could not be written")

    monkeypatch.setattr(LLMClient, "_log_call", log_call)
    with pytest.raises(OSError):
        _repair(state, ws, model)
    assert [a["reverted"] for a in json.loads(ws.repairs_json.read_text())] == [True]
    assert not ws.spec_yaml.exists() and not _audit(ws, "repair")


@pytest.mark.parametrize("raises", ["OperationalError", "ToolStopped", "SyntaxError"])
def test_a_database_that_cannot_run_a_check_stops_the_run_even_after_the_repair_stopped(counted, raises):
    """A tool call that has already stopped the repair, and then meets a database that cannot run a
    check, stops the run (ToolStopped); an error about the SQL, or a bug, after the stop ends the repair
    loop (RepairStopped)."""
    import psycopg
    from pydantic import BaseModel

    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import AgentTool, ToolStopped

    state = counted[0]
    fresh, _ = _fresh_tools(state)

    class In(BaseModel):
        x: int = 0

    def fn(inp):
        fresh.stopped = True
        if raises == "ToolStopped":
            raise repair._cannot_run(psycopg.OperationalError("the connection was lost near 'Wafula'"))
        if raises == "OperationalError":
            raise psycopg.OperationalError("the connection was lost near 'Wafula'")
        raise psycopg.errors.SyntaxError("syntax error near 'Wafula'")

    tool = repair._refused_on_error(fresh, AgentTool("t", "t", In, fn))
    with pytest.raises(repair.AgentStopped) as stop:
        tool.invoke({})
    assert isinstance(stop.value, ToolStopped) == (raises != "SyntaxError"), type(stop.value)
    assert isinstance(stop.value, repair.RepairStopped) == (raises == "SyntaxError")
    assert "Wafula" not in str(stop.value)


@pytest.mark.parametrize("raises", ["OperationalError", "ToolStopped", "SyntaxError"])
def test_a_database_that_cannot_run_a_check_after_the_repair_stopped_stops_the_whole_run(counted, raises,
                                                                                         monkeypatch):
    """Through ``repair_spec``: a tool call that has already stopped the repair and then meets a database
    that cannot run a check stops the run (ToolStopped, audited as ``repair_stopped``); an error about the
    SQL after the stop ends the repair loop (RepairStopped). Either way the round's edits are recorded as
    reverted, the spec is not written, and nothing of the error reaches the model."""
    import json

    import psycopg
    from pydantic import BaseModel

    import omop_agent.quality.repair as repair
    from omop_agent.llm.base import AgentTool, ToolStopped

    state, ws, data, nulling = counted
    real_build = repair.build_repair_tools

    class In(BaseModel):
        x: int = 0

    def build(st):
        def fn(inp):
            st.stopped = True
            if raises == "ToolStopped":
                raise repair._cannot_run(psycopg.OperationalError("the connection was lost near 'Wafula'"))
            if raises == "OperationalError":
                raise psycopg.OperationalError("the connection was lost near 'Wafula'")
            raise psycopg.errors.SyntaxError("syntax error near 'Wafula'")
        return real_build(st) + [repair._refused_on_error(st, AgentTool("t", "t", In, fn))]

    monkeypatch.setattr(repair, "build_repair_tools", build)
    model = _Model([VISIT_END, ("t", {})])
    expected = repair.RepairStopped if raises == "SyntaxError" else ToolStopped
    with pytest.raises(expected) as stop:
        _repair(state, ws, model)
    assert [a["reverted"] for a in json.loads(ws.repairs_json.read_text())] == [True]
    assert not ws.spec_yaml.exists()
    assert bool(_audit(ws, "repair_stopped")) == (raises != "SyntaxError")
    assert not _audit(ws, "repair_stopped_after_error")
    assert not any("Wafula" in str(a) for a in model.answers)


def test_a_dropped_round_whose_log_line_cannot_be_written_is_still_recorded(counted, caplog):
    """When the dry run after the agent run refuses an edit and the run's log cannot take the line
    that says so, the round is still dropped and recorded: its edits are listed as reverted, the drop
    is audited, the spec is not written, and the module logger names the log's error."""
    import json

    state, ws, data, nulling = counted
    data.set(3 * state.cfg.privacy.min_cell_count)

    def log(line: str) -> None:
        if "are dropped" in line:
            raise OSError("the run log could not be written")

    with caplog.at_level("ERROR"):
        result = _repair(state, ws, _Model([nulling]), log=log)
    assert result.dropped and result.spec == state.spec
    assert [a["reverted"] for a in json.loads(ws.repairs_json.read_text())] == [True]
    assert _audit(ws, "repair_edits_dropped") and not ws.spec_yaml.exists()
    assert any("OSError" in r.getMessage() for r in caplog.records), [r.getMessage() for r in caplog.records]
