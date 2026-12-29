from __future__ import annotations

import json

import pytest
from pydantic import BaseModel

from omop_agent.config import LLMConfig, expand_env, load_config
from omop_agent.llm import AgentTool, LLMUnavailable, NullLLM, ReplayLLM, make_llm
from omop_agent.llm.replay import recording_path, save_recording
from omop_agent.privacy import detect_pii, llm_view, profile_prompt_text
from omop_agent.config import PrivacyConfig
from omop_agent.models import ColumnProfile, SourceProfile, TableProfile, ValueFreq
from omop_agent.workspace import Workspace
from conftest import counted


class Answer(BaseModel):
    value: int


def test_expand_env(monkeypatch):
    monkeypatch.setenv("PGPASS", "s3cret")
    assert expand_env("postgresql://u:${PGPASS}@h/db") == "postgresql://u:s3cret@h/db"
    assert expand_env("${NOT_SET_X:-fallback}") == "fallback"
    with pytest.raises(ValueError):
        expand_env("${NOT_SET_Y}")


def test_load_config_resolves_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("DBURL", "postgresql://x@y/z")
    (tmp_path / "omop_agent.yaml").write_text(
        "name: t\nsource: {type: csv, path: ./data}\ntarget: {url: '${DBURL}'}\nvocabulary: {athena_dir: ./vocab}\n"
    )
    cfg = load_config(tmp_path / "omop_agent.yaml")
    assert cfg.target.url == "postgresql://x@y/z"
    assert cfg.source.path == (tmp_path / "data").resolve()
    assert cfg.workdir == (tmp_path / "work").resolve()
    assert (cfg.llm.provider, cfg.llm.model) == ("openai_compatible", "gpt-oss-120b")


@pytest.mark.parametrize("llm_yaml, says", [
    ("{provider: anthropic}", "llm.provider 'anthropic' is no longer supported"),
    ("{provider: anthropic, model: some-model, effort: high}", "llm.provider 'anthropic' is no longer supported"),
    ("{effort: high}", "llm.effort applied only to the removed anthropic provider"),
    ("{provider: openai_compatible, use_fallbacks: false}", "llm.use_fallbacks applied only to the removed anthropic provider"),
], ids=["provider", "provider-with-settings", "effort", "use_fallbacks"])
def test_the_removed_hosted_provider_is_refused_with_directions(tmp_path, llm_yaml, says):
    """A project written for the removed provider stops at load with what to change; it is not
    quietly run on the default provider, whose privacy rules differ."""
    (tmp_path / "omop_agent.yaml").write_text(
        "name: t\nsource: {type: csv, path: ./data}\ntarget: {url: 'postgresql://x@y/z'}\n"
        f"llm: {llm_yaml}\n"
    )
    with pytest.raises(Exception) as err:
        load_config(tmp_path / "omop_agent.yaml")
    assert says in str(err.value)
    if "provider 'anthropic'" in says:
        assert "openai_compatible" in str(err.value) and "docs/local-llm.md" in str(err.value)
    with pytest.raises(Exception, match="no longer supported"):
        LLMConfig.model_validate({"provider": "anthropic"})
    with pytest.raises(ValueError, match="unknown llm.provider 'anthropic'"):
        make_llm(LLMConfig.model_construct(provider="anthropic"))  # built without validation


def test_the_demo_takes_only_the_remaining_providers(tmp_path):
    from omop_agent.demo import create_demo_project

    with pytest.raises(ValueError, match="unknown provider 'anthropic'"):
        create_demo_project(tmp_path / "d", "postgresql://unused", provider="anthropic")
    assert not (tmp_path / "d").exists()  # refused before anything is written


def test_config_etl_settings_and_release_date(tmp_path, monkeypatch):
    from datetime import date, timedelta

    from pydantic import ValidationError

    from omop_agent.config import CdmSourceConfig, EtlConfig, ProjectConfig, SourceConfig

    monkeypatch.delenv("RELEASE_DATE", raising=False)
    (tmp_path / "omop_agent.yaml").write_text(
        "name: t\nsource: {type: csv, path: ./data}\ntarget: {url: 'postgresql://x@y/z'}\n"
        "cdm_source: {source_release_date: '${RELEASE_DATE:-}'}\netl: {timezone: Africa/Nairobi}\n"
    )
    cfg = load_config(tmp_path / "omop_agent.yaml")
    assert cfg.cdm_source.source_release_date is None  # an unset ${VAR:-} means "derive it"
    assert cfg.etl == EtlConfig(timezone="Africa/Nairobi", partial_dates="widest")
    monkeypatch.setenv("RELEASE_DATE", "2023-12-31")
    assert load_config(tmp_path / "omop_agent.yaml").cdm_source.source_release_date == date(2023, 12, 31)
    # defaults: no zone (offsets ignored, wall clock kept), widest partial dates
    plain = ProjectConfig.model_validate({"name": "t", "source": {"type": "csv", "path": "."},
                                          "target": {"url": "postgresql://x@y/z"}})
    assert plain.etl.timezone is None and plain.etl.partial_dates == "widest"
    with pytest.raises(ValidationError, match="not an IANA time zone"):
        EtlConfig(timezone="Mars/Olympus_Mons")
    with pytest.raises(ValidationError):
        EtlConfig(partial_dates="middle")
    # a release date after today would fail DQD's plausibleTemporalAfter on cdm_release_date
    with pytest.raises(ValidationError, match="in the future"):
        CdmSourceConfig(source_release_date=date.today() + timedelta(days=1))
    assert CdmSourceConfig(source_release_date=date.today()).source_release_date == date.today()

    # missing-value markers: a CSV default, none for databases, or exactly the configured list
    csv_src = SourceConfig(type="csv", path=tmp_path)
    assert csv_src.effective_na_values == ["NA", "NULL", "\\N", "."]
    assert SourceConfig(type="database", url="postgresql://x@y/z").effective_na_values == []
    assert SourceConfig(type="csv", path=tmp_path, na_values=[]).effective_na_values == []
    assert SourceConfig(type="csv", path=tmp_path, na_values=["-99"]).effective_na_values == ["-99"]


def test_new_spec_fields_default_to_the_new_behaviour():
    from omop_agent.models import ETLSpec, MappingDecision, SourceTerm, TableMapping

    spec = ETLSpec.model_validate({"person_key": {"table": "p", "expression": "id"}, "table_mappings": []})
    assert spec.route_by_domain is True and spec.derive_eras is True
    tm = TableMapping.model_validate({"target_table": "death", "source": {"table": "d", "alias": "d"}, "fields": []})
    assert tm.dedup_order is None
    assert "dedup_order" in TableMapping.model_json_schema()["properties"]
    term = SourceTerm(source_vocabulary_id="V", source_code="c", source_name="c", frequency=1, people=1)
    decision = MappingDecision(source_vocabulary_id="V", source_code="c", source_name="c", frequency=1, people=1)
    assert term.accepted_domains == [] and decision.accepted_domains == []


def test_replay_structured_and_agent(tmp_path):
    ws = Workspace(tmp_path / "work")
    save_recording(tmp_path / "rec", "stage", "a:b", {"kind": "structured", "output": {"value": 3}})
    save_recording(
        tmp_path / "rec", "stage", "agent",
        {"kind": "agent", "tool_calls": [{"name": "add", "input": {"value": 2}}, {"name": "nope", "input": {}}], "final_text": "done"},
    )
    assert recording_path(tmp_path / "rec", "stage", "a:b").name == "a_b.json"
    llm = ReplayLLM(tmp_path / "rec", ws)
    assert llm.structured(stage="stage", key="a:b", system="s", prompt="p", output=Answer).value == 3

    seen = []
    tool = AgentTool("add", "add", Answer, lambda a: seen.append(a.value) or f"added {a.value}")
    res = llm.run_agent(stage="stage", key="agent", system="s", prompt="p", tools=[tool])
    assert seen == [2] and res.final_text == "done"
    assert "not found" in res.tool_calls[1]["result"]
    with pytest.raises(LLMUnavailable):
        llm.structured(stage="stage", key="missing", system="s", prompt="p", output=Answer)
    # every call is logged verbatim for audit
    records = sorted((ws.root / "llm_calls").glob("*.json"))
    assert len(records) == 2
    assert json.loads(records[0].read_text())["prompt"] == "p"
    assert [e["event"] for e in ws.read_audit()] == ["llm_call", "llm_call"]


def test_replay_stops_where_a_tool_stops_the_agent(tmp_path):
    """A replayed run ends at the call whose tool raises ``AgentStopped``, as a live one does: the
    recorded calls after it are not made."""
    from omop_agent.llm.base import STOPPED_RESULT, AgentStopped

    ws = Workspace(tmp_path / "work")
    save_recording(tmp_path / "rec", "stage", "agent", {"kind": "agent", "tool_calls": [
        {"name": "add", "input": {"value": v}} for v in (1, 2, 3)], "final_text": "done"})
    seen = []

    def add(a):
        seen.append(a.value)
        if a.value == 2:
            raise AgentStopped("not logged")
        return f"added {a.value}"

    with pytest.raises(AgentStopped):
        ReplayLLM(tmp_path / "rec", ws).run_agent(stage="stage", key="agent", system="s", prompt="p",
                                                  tools=[AgentTool("add", "add", Answer, add)])
    assert seen == [1, 2]
    record = json.loads(next((ws.root / "llm_calls").glob("*.json")).read_text())
    assert [c["result"] for c in record["tool_calls"]] == ["added 1", STOPPED_RESULT]
    assert record["error"] == "stopped by a tool"  # as the live client logs it
    assert [e["error"] for e in ws.read_audit() if e["event"] == "llm_call"] == ["stopped by a tool"]


def test_null_llm():
    llm = make_llm(LLMConfig(provider="none"))
    assert isinstance(llm, NullLLM) and not llm.available
    with pytest.raises(LLMUnavailable):
        llm.structured(stage="s", key="k", system="", prompt="", output=Answer)


def _col(name, values=None, **kw):
    return ColumnProfile(
        name=name, inferred_type="string", n_rows=100, n_null=0, n_distinct=len(values or []), unique=False,
        top_values=[ValueFreq(value=v, count=c) for v, c in (values or [])], **kw,
    )


def test_privacy_view():
    cfg = PrivacyConfig()
    assert detect_pii("people", "first_name", [], cfg)
    assert detect_pii("people", "contact", ["0712345678"] * 6, cfg)
    assert detect_pii("people", "sex", ["1", "2"], cfg) is None
    profile = counted(SourceProfile(
        source_type="csv", generated_at="2026-01-01T00:00:00Z", min_cell_count=5,
        tables=[TableProfile(name="t", n_rows=100, columns=[
            _col("drug", [("Paracetamol", 50), ("Rare drug", 2)]),
            _col("phone", [("0712", 9)], is_pii=True, pii_reason="phone", min_value="0712"),
        ])],
    ))
    view = llm_view(profile, cfg)
    drug, phone = view.tables[0].columns
    assert [v.value for v in drug.top_values] == ["Paracetamol"] and drug.n_suppressed_values == 1
    assert phone.top_values == [] and phone.min_value is None
    text = profile_prompt_text(profile, cfg)
    assert "Rare drug" not in text and "0712" not in text and "Paracetamol" in text
    assert "values withheld" in text
    no_values = profile_prompt_text(profile, PrivacyConfig(send_values_to_llm=False))
    assert "Paracetamol" not in no_values


def test_privacy_dates_are_not_phones_and_code_ranges_hide_rare_values():
    cfg = PrivacyConfig()
    assert detect_pii("visits", "visit_date", ["2019-01-05"] * 6, cfg) is None
    assert detect_pii("people", "dob", ["19/05/1942"] * 6, cfg) is None
    sex = ColumnProfile(
        name="sex", inferred_type="integer", n_rows=100, n_null=0, n_distinct=3, unique=False,
        min_value="1", max_value="9",
        top_values=[ValueFreq(value="1", count=50), ValueFreq(value="2", count=48), ValueFreq(value="9", count=2)],
    )
    profile = counted(SourceProfile(
        source_type="csv", generated_at="2026-01-01T00:00:00Z", min_cell_count=5,
        tables=[TableProfile(name="people", n_rows=100, columns=[sex])],
    ))
    view = llm_view(profile, cfg).tables[0].columns[0]
    assert view.min_value is None and view.max_value is None
    assert [v.value for v in view.top_values] == ["1", "2"]


def test_test_helpers_are_imported_by_module_name():
    """CI runs the pytest script, which puts tests/ on sys.path but not the repository root, so
    `from tests.conftest import ...` collects only under `python -m pytest`. It slipped in twice
    (fixed in c09a2b4, then again on the open-weight branch); this keeps it out."""
    import ast
    from pathlib import Path

    def names(node: ast.AST) -> list[str]:
        if isinstance(node, ast.Import):
            return [a.name for a in node.names]
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            return [node.module]
        if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if called in ("__import__", "import_module") and isinstance(node.args[0].value, str):
                return [node.args[0].value]
        return []

    here = Path(__file__).parent
    bad = [f"{p.relative_to(here)}:{node.lineno}"
           for p in sorted(here.rglob("*.py"))
           for node in ast.walk(ast.parse(p.read_text(), filename=str(p)))
           for name in names(node) if name == "tests" or name.startswith("tests.")]
    assert bad == [], bad
