"""Identifier detection, the privacy overrides and the privacy review gate."""

from __future__ import annotations

import io
import json

import pytest

from omop_agent.approvals import gate_state, record_approval, recorded_approver
from omop_agent.config import PrivacyConfig, ProjectConfig
from omop_agent.models import ColumnAnnotation, ColumnProfile, SourceAnnotations, SourceProfile, TableProfile, ValueFreq
from omop_agent.pipeline import Pipeline, PipelineStopped
from omop_agent.privacy import apply_overrides, detect_pii, llm_view
from omop_agent.config import LLMConfig
from omop_agent.privacy_review import REVIEW_MD, build_review, refresh, review_path
from omop_agent.workspace import Workspace, utcnow
from conftest import counted, row_links

NAMES = ["deceased_name", "respondent_name", "informant_name", "hh_head_name", "interviewer_name", "fname", "lname",
         "othername", "mother_s_name", "patient_s_name", "name_of_mother", "chv_name", "provider_name", "clinician",
         "seen_by", "surname", "first_name", "name", "patientname", "clientname", "mothersname", "guardianname",
         "clinic_patient_name", "facility_client_name", "household_head_name", "name_of_patient"]
OTHER_IDENTIFIERS = ["id10007", "id10017", "id10018", "ccc_no", "upi", "birth_cert_no", "huduma_no", "opd_no", "ip_no",
                     "plot_no", "house_no", "geopoint", "coordinates", "latlong", "hh_long", "x_coord", "easting",
                     "phone", "mobile", "email", "national_id", "va_narrative", "comments", "other_specify", "id10476",
                     "cell", "cell_no", "cell_number", "patientphone", "emergency_contact", "contact_person"]
CLINICAL = ["cd4_cell_count", "cell_count", "tb_contact", "contact_screened", "mobile_clinic", "name_of_facility",
            "drug_name", "test_name", "village_name", "facility_name", "sub_location_name", "cause_of_death",
            "long_term_illness", "house_type", "sex", "dob", "individual_id", "notes_count", "respondent_relationship",
            "brand_name", "unit_name", "file_name", "contacts_traced", "contact_tracing_status"]


@pytest.mark.parametrize("column", NAMES + OTHER_IDENTIFIERS)
def test_identifier_columns_are_detected_by_name(column):
    assert detect_pii("t", column, [], PrivacyConfig()), column


@pytest.mark.parametrize("column", CLINICAL)
def test_clinical_columns_are_not_flagged(column):
    assert detect_pii("t", column, [], PrivacyConfig()) is None, column


def test_identifiers_are_detected_by_value():
    cfg = PrivacyConfig()
    phones = ["0712345678", "0722 333 444", "+254711222333", "712345678", "0101234567"]
    assert "phone" in detect_pii("t", "contact", phones, cfg)
    assert detect_pii("t", "individual_id", phones, cfg) is None  # an id column: long numbers are ids
    assert detect_pii("t", "ts", [str(1_700_000_000 + i) for i in range(5)], cfg) is None  # epoch seconds
    gps = ["-1.3000 36.8000 1650.0 5.0", "-1.3001 36.8001 1650.0 5.0", "-1.29,36.80", "-1.2921 36.8219", "-1.33 36.83"]
    assert "GPS" in detect_pii("t", "loc", gps, cfg)
    stories = ["The deceased had fever for three days and was taken to hospital",
               "She complained of chest pain and difficulty breathing before she died",
               "He was coughing for two weeks then he collapsed at home one night",
               "Mother said the child had diarrhoea and vomiting for two days", "x"]
    assert "free text" in detect_pii("t", "story", stories, cfg)
    drugs = ["Paracetamol 500mg", "Amoxicillin 250mg caps", "ORS sachets", "Zinc 20mg", "Metformin 500mg"]
    assert detect_pii("t", "drug", drugs, cfg) is None
    # Long coded labels are not free text: LOINC names, drug strengths, ICD titles.
    labels = ["Glucose [Mass/volume] in Serum or Plasma --fasting", "Cholesterol in LDL [Mass/volume] in Serum or Plasma by calculation",
              "Amoxicillin 250 MG / Clavulanate 62.5 MG Oral Suspension 100 ML bottle",
              "Artemether 20 MG / Lumefantrine 120 MG Oral Tablet 24 tablets pack",
              "Other and unspecified disorders of the circulatory system in diseases classified elsewhere"]
    assert detect_pii("t", "test_description", labels, cfg) is None
    # A key-like name does not hide phone numbers when the name says phone.
    assert "phone" in detect_pii("t", "alt_cell_ref", phones, cfg)
    assert detect_pii("t", "contact_id", ["123456789", "712345678", "100000001", "100000002", "100000003"], cfg) is None


def test_allow_list_and_explicit_list():
    cfg = PrivacyConfig(not_pii_columns=["t.tb_contact_phone"], pii_columns=["t.weight", "t.tb_contact_phone"])
    assert detect_pii("t", "tb_contact_phone", [], cfg) == "listed in privacy.pii_columns"  # pii_columns wins
    cfg = PrivacyConfig(not_pii_columns=["T.Mobile"])
    assert detect_pii("t", "mobile", [], cfg) is None
    assert detect_pii("t", "weight", [], PrivacyConfig(pii_columns=["t.weight"])) == "listed in privacy.pii_columns"


def _profile() -> SourceProfile:
    def col(name, values=(), pii=None):
        return ColumnProfile(
            name=name, inferred_type="string", n_rows=100, n_null=0, n_distinct=len(values) or 50, unique=False,
            top_values=[ValueFreq(value=v, count=20) for v in values], is_pii=pii is not None, pii_reason=pii,
        )

    return counted(SourceProfile(
        generated_at=utcnow(), min_cell_count=5, source_type="csv",
        tables=[TableProfile(name="va", n_rows=100, columns=[
            col("informant", ["Kamau Mwangi", "Mary Achieng"]),
            col("cause", ["Malaria", "Pneumonia"]),
            col("cd4_count", pii="the column name suggests a phone number"),
            col("story", ["fever then cough"]),
        ])],
    ))


def _labels(origin="llm") -> SourceAnnotations:
    return SourceAnnotations(tables=[], columns=[
        ColumnAnnotation(table="va", column="informant", semantic_type="pii", description="name", origin=origin),
        ColumnAnnotation(table="va", column="story", semantic_type="free_text", description="narrative", origin=origin),
    ])


def test_overrides_and_the_models_labels_are_applied():
    annotations = _labels()
    cfg = PrivacyConfig(not_pii_columns=["va.cd4_count"])
    profile = apply_overrides(_profile(), cfg, annotations)
    cols = {c.name: c for c in profile.tables[0].columns}
    assert cols["informant"].is_pii and "labelled an identifier" in cols["informant"].pii_reason
    assert cols["informant"].top_values == []
    assert cols["story"].is_pii and "free text" in cols["story"].pii_reason
    assert not cols["cd4_count"].is_pii and not cols["cause"].is_pii
    text = "\n".join(str(c.top_values) for c in llm_view(profile, cfg).tables[0].columns)
    assert "Kamau" not in text and "Malaria" in text

    # The rule-based fallback calls any long string free text: its labels withhold nothing.
    cols = {c.name: c for c in apply_overrides(_profile(), cfg, _labels("rules")).tables[0].columns}
    assert not cols["informant"].is_pii and not cols["story"].is_pii


def test_label_origin_is_not_part_of_the_models_answer_schema():
    from omop_agent.profiling.annotate import heuristic_annotations, reconcile

    assert "origin" not in str(SourceAnnotations.model_json_schema())
    profile = _profile()
    answer = SourceAnnotations(tables=[], columns=[
        ColumnAnnotation(table="va", column="story", semantic_type="free_text", description="narrative"),
    ])
    origins = {c.column: c.origin for c in reconcile(answer, profile).columns}
    assert origins["story"] == "llm" and origins["cause"] == "rules"  # filled in by the fallback
    assert {c.origin for c in heuristic_annotations(profile).columns} == {"rules"}


def test_current_setting_suppresses_values_a_laxer_profile_kept():
    profile = _profile()  # profiled with min_cell_count 5; every value seen 20 times
    view = llm_view(profile, PrivacyConfig(min_cell_count=25))
    assert all(c.top_values == [] for c in view.tables[0].columns)


@pytest.mark.parametrize("kind, ends", [
    ("integer", ("1001", "1060")), ("float", ("41.2", "97.5")), ("date", ("1931-02-03", "2019-05-06")),
    ("datetime", ("1931-02-03T10:00:00", "2019-05-06T10:00:00")), ("time", ("03:10", "22:50")), ("string", ("Asthma", "Zoster"))])
def test_a_range_checked_against_a_laxer_limit_is_not_shown(kind, ends):
    column = ColumnProfile(name="x", inferred_type=kind, n_rows=1000, n_null=940, n_distinct=60, unique=True,
                           min_value=ends[0], max_value=ends[1], mean=62.5)
    profile = _profile()
    profile.tables[0].columns = [column]
    same, stricter = (llm_view(profile, PrivacyConfig(min_cell_count=k)).tables[0].columns[0] for k in (5, 10))
    assert same.min_value and same.max_value and same.mean == 62.5
    assert (stricter.min_value, stricter.max_value, stricter.mean) == (None, None, None)
    # ends that enough people have, by the stricter limit, are listed values
    column.top_values = [ValueFreq(value=v, count=30, people=30) for v in ends]
    listed = llm_view(profile, PrivacyConfig(min_cell_count=10)).tables[0].columns[0]
    assert listed.min_value and listed.max_value


def _project(tmp_path, provider="openai_compatible", **privacy) -> ProjectConfig:
    llm = {"provider": provider, **({"replay_dir": str(tmp_path / "replay")} if provider == "replay" else {})}
    return ProjectConfig.model_validate({
        "name": "p", "workdir": str(tmp_path / "work"), "source": {"type": "csv", "path": str(tmp_path)},
        "target": {"url": "postgresql://nobody@127.0.0.1:1/none"}, "llm": llm, "privacy": privacy,
    })


def test_privacy_review_and_gate(tmp_path):
    cfg = _project(tmp_path)
    ws = Workspace(cfg.workdir)
    assert refresh(cfg, ws) is None  # nothing profiled yet
    ws.save_json(ws.profile_json, _profile())
    assert refresh(cfg, ws) == review_path(ws)
    review = build_review(cfg, ws)
    assert [w["column"] for w in review["withheld"]] == ["cd4_count"]
    assert "Kamau Mwangi" in review["profile_text"]  # the reviewer sees exactly what would be sent
    assert "Withheld columns (1)" in (ws.root / REVIEW_MD).read_text()

    # A pipeline step that would send data stops until the review is approved.
    p = Pipeline(cfg, approver=recorded_approver(ws), log=lambda m: None)
    with pytest.raises(PipelineStopped) as e:
        p._privacy_gate()
    assert e.value.stage == "privacy" and "approve privacy" in str(e.value)
    record_approval(ws, "privacy", "rita")
    Pipeline(cfg, approver=recorded_approver(ws), log=lambda m: None)._privacy_gate()

    # Withholding another column changes what is sent, so the approval no longer holds.
    cfg2 = _project(tmp_path, pii_columns=["va.informant"])
    refresh(cfg2, ws)
    assert not gate_state(ws, "privacy").current
    with pytest.raises(PipelineStopped):
        Pipeline(cfg2, approver=recorded_approver(ws), log=lambda m: None)._privacy_gate()


def test_the_models_later_labels_keep_the_approval(tmp_path):
    cfg = _project(tmp_path)
    ws = Workspace(cfg.workdir)
    ws.save_json(ws.profile_json, _profile())
    refresh(cfg, ws)
    record_approval(ws, "privacy", "rita")
    ws.save_json(ws.annotations_json, _labels())  # the model labels two more columns: they are withheld from now on
    refresh(cfg, ws)
    review = build_review(cfg, ws)
    assert [w["column"] for w in review["also_withheld"]] == ["informant", "story"]
    assert "Kamau Mwangi" in review["profile_text"]  # what was approved and sent first
    assert gate_state(ws, "privacy").current  # withholding more needs no new approval
    assert "Also withheld from later prompts (2)" in (ws.root / REVIEW_MD).read_text()
    Pipeline(cfg, approver=recorded_approver(ws), log=lambda m: None)._privacy_gate()
    assert ws.stage_status("privacy") == "done"


def test_nothing_is_sent_without_a_profile(tmp_path):
    cfg = _project(tmp_path)
    with pytest.raises(RuntimeError, match="Profile the source first"):
        Pipeline(cfg, approver=recorded_approver(Workspace(cfg.workdir)), log=lambda m: None)._privacy_gate()


def test_no_privacy_review_without_a_model(tmp_path):
    for provider in ("none", "replay"):
        cfg = _project(tmp_path, provider=provider)
        ws = Workspace(cfg.workdir)
        ws.save_json(ws.profile_json, _profile())
        assert refresh(cfg, ws) is None
        Pipeline(cfg, approver=recorded_approver(ws), log=lambda m: None)._privacy_gate()  # does not stop


# Every class of address the old rule read as "the model runs here", and a public one: none of them
# says where the model runs (an SSH tunnel to a rented GPU, a gateway, an Ollama cloud model).
ADDRESSES = (
    "http://127.0.0.1:8080/v1", "http://localhost:11434/v1", "http://[::1]:8080/v1",  # loopback
    "http://10.20.0.5:8000/v1", "http://172.16.4.2/v1", "http://192.168.1.40/v1",  # RFC 1918
    "http://169.254.10.1/v1",  # link-local
    "http://llm:8080/v1",  # no dot (a Docker service)
    "http://gpu.local/v1", "http://llm.internal/v1", "http://0.0.0.0:8080/v1",
    "https://llm.example.org/v1",  # public
    None,  # the provider's default URL
)


def _openai_cfg(tmp_path, **llm):
    return _project(tmp_path, provider="openai_compatible").model_copy(
        update={"llm": LLMConfig(provider="openai_compatible", **llm)}
    )


def test_privacy_review_applies_unless_on_premises_is_declared(tmp_path):
    from omop_agent.privacy_review import sends_to_llm

    for url in ADDRESSES:
        kw = {"base_url": url} if url else {}
        # unset or false: the address alone never skips the review
        assert sends_to_llm(_openai_cfg(tmp_path, **kw)), url
        assert sends_to_llm(_openai_cfg(tmp_path, on_premises=False, **kw)), url
        # declared on premises by the operator: no review, wherever the address points
        assert not sends_to_llm(_openai_cfg(tmp_path, on_premises=True, **kw)), url
    for provider in ("replay", "none"):
        assert not sends_to_llm(_project(tmp_path, provider=provider))
    # a provider this code does not know (a config built without validation) is reviewed, whatever
    # it declares: the review is lifted only for the cases above
    unknown = _project(tmp_path).model_copy(
        update={"llm": LLMConfig.model_construct(provider="future", on_premises=True)})
    assert sends_to_llm(unknown)


def test_privacy_gate_stops_until_on_premises_is_declared(tmp_path):
    ws = Workspace(tmp_path / "work")
    ws.save_json(ws.profile_json, _profile())
    logged: list[str] = []
    unset = _openai_cfg(tmp_path, base_url="http://127.0.0.1:8080/v1")
    ws.mark("privacy", "awaiting_review")
    with pytest.raises(PipelineStopped):
        Pipeline(unset, approver=recorded_approver(ws), log=logged.append)._privacy_gate()
    assert ws.stage_status("privacy") == "awaiting_review"  # never marked done without a review
    assert any("on_premises: true" in m for m in logged), logged  # says how to declare it
    assert refresh(unset, ws) == review_path(ws)

    # declared: the review is not needed, as before
    local = _openai_cfg(tmp_path, base_url="http://127.0.0.1:8080/v1", on_premises=True)
    assert refresh(local, ws) is None
    Pipeline(local, approver=recorded_approver(ws), log=lambda m: None)._privacy_gate()  # does not stop
    assert ws.stage_status("privacy") == "done"


@pytest.mark.parametrize("make, asks", [
    (lambda p: _openai_cfg(p, base_url="https://llm.example.org/v1"), True),
    (lambda p: _openai_cfg(p, base_url="http://127.0.0.1:8080/v1", on_premises=False), True),
    (lambda p: _openai_cfg(p, base_url="http://127.0.0.1:8080/v1", on_premises=True), True),
    (lambda p: _project(p, provider="replay"), False),
    (lambda p: _project(p, provider="none"), False),
], ids=["openai-unset", "openai-off-premises", "openai-on-premises", "replay", "none"])
def test_every_model_provider_needs_a_profiled_source(tmp_path, make, asks):
    """The on-premises declaration lifts the privacy review, not the profile: the columns that
    identify people, which the repair agent's tools never show to any model, are found by it. A
    model is called only after the source is profiled; with no model (none, replay) nothing is
    asked."""
    cfg = make(tmp_path)
    pipeline = Pipeline(cfg, approver=recorded_approver(Workspace(cfg.workdir)), log=lambda m: None)
    if asks:
        with pytest.raises(RuntimeError, match="Profile the source first"):
            pipeline._privacy_gate()
    else:
        pipeline._privacy_gate()


def test_on_premises_warnings_advise_but_never_decide(tmp_path, monkeypatch):
    from omop_agent.privacy_review import on_premises_warnings, sends_to_llm

    secret = "s3cr3t-token-value"
    monkeypatch.setenv("OMOP_AGENT_LLM_API_KEY", secret)
    public = _openai_cfg(tmp_path, base_url=f"https://user:{secret}@llm.example.org/v1", on_premises=True)
    warnings = on_premises_warnings(public)
    assert warnings and "llm.example.org" in warnings[0]
    assert not any(secret in w or "user:" in w for w in warnings)  # no credentials in the message
    assert not sends_to_llm(public)  # advisory only: the operator's declaration stands
    ws = Workspace(tmp_path / "work")
    ws.save_json(ws.profile_json, _profile())  # the gate refuses any live model before the profile
    logged: list[str] = []
    p = Pipeline(public, approver=recorded_approver(Workspace(tmp_path / "w")), log=logged.append)
    p._privacy_gate()
    p._privacy_gate()  # every stage that calls the model passes the gate: the warning is said once per run
    assert sum("public address" in m for m in logged) == 1, logged

    for model in ("gpt-oss:120b-cloud", "qwen3-coder:480b-cloud", "deepseek-v3.1:cloud"):
        cloud = _openai_cfg(tmp_path, base_url="http://127.0.0.1:11434/v1", model=model, on_premises=True)
        assert any("cloud" in w for w in on_premises_warnings(cloud)), model

    assert on_premises_warnings(_openai_cfg(tmp_path, base_url="http://127.0.0.1:8080/v1", on_premises=True)) == []
    assert on_premises_warnings(_openai_cfg(tmp_path, base_url="http://llm:8080/v1", on_premises=True)) == []
    # a malformed address does not raise: it is reported, and the gate never depended on it
    assert on_premises_warnings(_openai_cfg(tmp_path, base_url="http://[::1/v1", on_premises=True))
    # the pipeline log is printed with markup (cli._pipeline): an odd model name must not break the run
    from rich.console import Console

    odd = _openai_cfg(tmp_path, base_url="https://llm.example.org/v1", model="[/]x:cloud", on_premises=True)
    Pipeline(odd, approver=recorded_approver(ws), log=lambda m: Console(file=io.StringIO()).print(m, highlight=False))._privacy_gate()
    # not declared, or not this provider: the review applies, nothing to warn about
    assert on_premises_warnings(_openai_cfg(tmp_path, base_url="https://llm.example.org/v1")) == []
    assert on_premises_warnings(_project(tmp_path)) == []


def test_stage_commands_need_a_recorded_privacy_review(tmp_path):
    from typer.testing import CliRunner

    from omop_agent.cli import app

    cfg_path = tmp_path / "omop_agent.yaml"
    cfg_path.write_text(
        "name: p\nworkdir: ./work\nsource: {type: csv, path: .}\n"
        "target: {url: 'postgresql://nobody@127.0.0.1:1/none'}\nllm: {provider: openai_compatible}\n"
    )
    ws = Workspace(tmp_path / "work")
    ws.save_json(ws.profile_json, _profile())
    result = CliRunner().invoke(app, ["annotate", "-c", str(cfg_path)])
    assert result.exit_code == 2 and "Waiting for a reviewer" in result.output
    result = CliRunner().invoke(app, ["approve", "privacy", "--by", "rita", "-c", str(cfg_path)])
    assert result.exit_code == 0 and "Privacy review approved by rita" in result.output
    assert gate_state(ws, "privacy").current


# --------------------------------------------------------------------------------------
# value shapes, offsets and the counts of values that do not fit
# --------------------------------------------------------------------------------------

def test_an_old_profile_loads_and_shows_no_values(tmp_path):
    """A profile.json of an earlier version chose its values by counting rows: none of them is shown,
    and the review of the profile made again needs a new approval."""
    from omop_agent.privacy import profile_prompt_text

    new_fields = {"n_na_markers", "n_nonconforming", "nonconforming_shapes", "n_partial_dates", "value_shapes",
                  "tz_offsets", "n_rare_offsets", "format_notes", "withheld"}
    old = _profile().model_dump(mode="json")
    old.pop("rule")
    for t in old["tables"]:
        t.pop("counted_in")
        for c in t["columns"]:
            for f in new_fields:
                c.pop(f)
            for v in c["top_values"]:
                v.pop("people")
    profile = SourceProfile.model_validate(old)
    text = profile_prompt_text(profile, PrivacyConfig())
    values = {v.value for t in _profile().tables for c in t.columns for v in c.top_values}
    assert values and not [v for v in values if f"'{v}'" in text]

    cfg = _project(tmp_path)
    ws = Workspace(cfg.workdir)
    ws.root.mkdir(parents=True, exist_ok=True)
    ws.profile_json.write_text(json.dumps(old))
    refresh(cfg, ws)
    record_approval(ws, "privacy", "rita")
    profile = _profile()
    ws.save_json(ws.profile_json, profile)
    refresh(cfg, ws)
    assert not gate_state(ws, "privacy").current
    record_approval(ws, "privacy", "rita")
    # profiled again with shapes: what is sent changes, so the review needs a new approval
    profile.tables[0].columns[1].value_shapes = [ValueFreq(value="Aaaaaaa", count=40, people=40)]
    ws.save_json(ws.profile_json, profile)
    refresh(cfg, ws)
    assert not gate_state(ws, "privacy").current
    assert "value shapes (9 digit, a/A letter): 'Aaaaaaa'×40" in build_review(cfg, ws)["profile_text"]


def _shaped_profile() -> SourceProfile:
    def col(name, **kw):
        base = dict(name=name, inferred_type="string", n_rows=100, n_null=0, n_distinct=60, unique=False)
        return ColumnProfile(**{**base, **kw})

    return counted(SourceProfile(
        generated_at=utcnow(), min_cell_count=5, source_type="csv",
        tables=[TableProfile(name="visits", n_rows=100, columns=[
            col("visit_ref", value_shapes=[ValueFreq(value="A9999", count=80), ValueFreq(value="AAA-99", count=6)]),
            col("submitted", inferred_type="datetime", date_format="%Y-%m-%dT%H:%M:%S", n_nonconforming=3,
                n_partial_dates=12, n_na_markers=4, tz_offsets=[ValueFreq(value="+03:00", count=70),
                                                                ValueFreq(value="Z", count=6)],
                nonconforming_shapes=[ValueFreq(value="aaaaaaa", count=6)], format_notes=["a note"]),
            # an identifier that (wrongly) still carries shapes must not leak them
            col("phone", is_pii=True, pii_reason="phone", value_shapes=[ValueFreq(value="9999999999", count=90)],
                format_notes=["a note on the phone"]),
        ])],
    ))


def test_shapes_and_offsets_follow_the_small_cell_rule():
    from omop_agent.privacy import profile_prompt_text
    from omop_agent.profiling.render import render_profile_md

    profile = _shaped_profile()
    text = profile_prompt_text(profile, PrivacyConfig())
    assert "value shapes (9 digit, a/A letter): 'A9999'×80; 'AAA-99'×6" in text
    assert "time zone offsets '+03:00'×70; 'Z'×6" in text
    assert "<5 values do not fit the format %Y-%m-%dT%H:%M:%S" in text  # 3: a small count
    assert "12 partial dates" in text and "<5 missing-value markers" in text and "note: a note" in text
    assert "shapes of the values that do not fit: 'aaaaaaa'×6" in text
    phone_line = next(line for line in text.splitlines() if line.startswith("  - phone:"))
    assert "PII" in phone_line and "9999999999" not in text and "a note on the phone" not in text
    # a stricter current threshold hides what the profile kept
    strict = profile_prompt_text(profile, PrivacyConfig(min_cell_count=10))
    for gone in ("'AAA-99'", "'Z'", "'aaaaaaa'"):
        assert gone not in strict
    assert "'A9999'×80" in strict and "<10 values do not fit" in strict
    # without values: counts and notes only
    bare = profile_prompt_text(profile, PrivacyConfig(send_values_to_llm=False))
    assert "value shapes" not in bare and "offsets" not in bare and "shapes of the values" not in bare
    assert "note: a note" in bare and "12 partial dates" in bare
    # profile.md shows the same, under the same rule
    md = render_profile_md(profile)
    assert "`A9999`×80, `AAA-99`×6" in md and "`+03:00`×70, `Z`×6" in md and "| <5 |" in md
    assert "9999999999" not in md and "a note on the phone" not in md
    # a column withheld later (privacy.pii_columns) loses its shapes and offsets too
    hidden = apply_overrides(profile, PrivacyConfig(pii_columns=["visits.submitted"]))
    sub = hidden.tables[0].columns[1]
    assert sub.is_pii and sub.tz_offsets == [] and sub.value_shapes == [] and sub.nonconforming_shapes == []
    assert "+03:00" not in profile_prompt_text(hidden, PrivacyConfig())


@pytest.mark.postgres
def test_profiled_shapes_never_leak_rare_or_identifier_values(pg, tmp_path):
    from conftest import make_config

    from omop_agent.db import ensure_schema, execute
    from omop_agent.privacy import profile_prompt_text
    from omop_agent.profiling.profiler import profile_staging
    from omop_agent.profiling.render import render_profile_md

    conn, schemas = pg
    cfg = make_config(tmp_path, tmp_path, schemas)
    ensure_schema(conn, schemas.src)
    execute(conn, f"""CREATE TABLE {schemas.src}.visits AS SELECT
        'V' || lpad(g::text, 5, '0') AS visit_ref,
        CASE WHEN g = 1 THEN 'Special-Ward-7' ELSE 'OPD-' || (g % 90) END AS ward_code,
        '07' || lpad((g * 7919 % 100000000)::text, 8, '0') AS phone,
        to_char(TIMESTAMP '2020-01-01' + g * interval '1 hour', 'YYYY-MM-DD"T"HH24:MI:SS')
          || CASE WHEN g = 2 THEN '+01:00' WHEN g % 3 = 0 THEN 'Z' ELSE '+03:00' END AS submitted,
        CASE WHEN g = 3 THEN '1/1' ELSE g::text END AS qty,
        CASE WHEN g <= 7 THEN 'TEMP_A1' ELSE 'KMR' || lpad((g / 3)::text, 5, '0') END AS individual_id
        FROM generate_series(1, 400) g""")
    profile = profile_staging(conn, schemas, cfg, links=row_links(conn, schemas))
    k = profile.min_cell_count
    cols = {c.name: c for c in profile.table("visits").columns}
    assert cols["phone"].is_pii
    assert (cols["phone"].value_shapes, cols["phone"].nonconforming_shapes, cols["phone"].format_notes) == ([], [], [])
    for c in cols.values():
        assert all(v.count >= k for v in [*c.value_shapes, *c.nonconforming_shapes, *c.tz_offsets]), c.name
    assert cols["visit_ref"].value_shapes == [ValueFreq(value="A99999", count=400, people=400)]
    assert {v.value for v in cols["submitted"].tz_offsets} == {"+03:00", "Z"}
    assert cols["qty"].n_nonconforming == 1 and cols["qty"].nonconforming_shapes == []
    # a key's shape is listed only when enough different keys have it: the 7 rows of 'TEMP_A1' are
    # one person's records
    assert (cols["individual_id"].top_values, cols["individual_id"].value_shapes) == (
        [], [ValueFreq(value="AAA99999", count=393, people=393)])
    # the rare values (a ward code, an offset, a fraction, a key) and their shapes appear nowhere;
    # the value with the rare offset is counted as "<k"
    prompt = profile_prompt_text(profile, cfg.privacy)
    texts = [profile.model_dump_json(), prompt, render_profile_md(profile)]
    for leaked in ("Special", "Aaaaaaa-Aaaa-9", "+01:00", "1/1", "9/9", "TEMP", "AAAA_A9"):
        assert all(leaked not in t for t in texts), leaked
    assert cols["submitted"].n_rare_offsets == 1
    assert f"<{k} values with a time zone offset fewer than {k} people have" in prompt
    assert f"<{k} with rarer offsets" in texts[2]
    # nor do the identifier's values or shape
    phones = [r["phone"] for r in conn.execute(f"SELECT phone FROM {schemas.src}.visits").fetchall()]
    assert all(p not in t for p in phones for t in texts)
    assert all("9999999999" not in t for t in texts)


@pytest.mark.postgres
def test_sparse_identifier_columns_are_still_detected(pg, tmp_path):
    """A mostly empty phone or e-mail column in a large table, under a name the rules miss: the
    spread sample holds too few of its values, so the profiler reads the column's first values to
    judge it (household phones repeat, and would otherwise be listed)."""
    from conftest import make_config

    from omop_agent.db import ensure_schema, execute
    from omop_agent.profiling.profiler import profile_staging

    conn, schemas = pg
    cfg = make_config(tmp_path, tmp_path, schemas)
    ensure_schema(conn, schemas.src)
    execute(conn, f"""CREATE TABLE {schemas.src}.individuals AS SELECT 'P' || g AS perm_id,
        CASE WHEN g % 3750 = 0 THEN '07' || lpad((g / 18750)::text, 8, '0') END AS hh_contact,
        CASE WHEN g % 3750 = 0 THEN 'house' || (g / 18750) || '@mail.example.org' END AS hh_alt
        FROM generate_series(1, 150000) g""")
    cols = {c.name: c for c in profile_staging(conn, schemas, cfg, links=row_links(conn, schemas)).table("individuals").columns}
    for name, reason in [("hh_contact", "phone numbers"), ("hh_alt", "e-mail addresses")]:
        c = cols[name]
        assert (c.n_rows - c.n_null, c.is_pii, c.top_values) == (40, True, []), name
        assert reason in (c.pii_reason or ""), name


def test_an_approval_names_the_address_and_lapses_when_it_changes(tmp_path):
    """The reviewer sees the destination (scheme, host, port; never a user, password, path or query). The
    approval covers the whole address, its path included, but not the credentials in it."""
    from omop_agent.privacy_review import digest_payload, render_md

    ws = Workspace(tmp_path / "work")
    ws.save_json(ws.profile_json, _profile())
    cfg = _openai_cfg(tmp_path, base_url="https://user:pw-secret@gpu.example.com:8443/v1?key=q-secret")
    review = build_review(cfg, ws)
    assert review["destination"] == "https://gpu.example.com:8443"
    md = render_md(review)
    assert "https://gpu.example.com:8443" in md
    assert not any(s in md for s in ("pw-secret", "q-secret", "user@", "/v1"))
    assert digest_payload(review)["destination"] == review["destination"]

    refresh(cfg, ws)
    record_approval(ws, "privacy", "rita")
    refresh(_openai_cfg(tmp_path, base_url="https://user:rotated@gpu.example.com:8443/v1/?key=new"), ws)
    assert gate_state(ws, "privacy").current  # the same server: only the credentials changed
    for moved in ("http://llm:8080/v1", "https://gpu.example.com:8443/tenant-b/v1", "https://gpu.example.com/v1"):
        refresh(_openai_cfg(tmp_path, base_url=moved), ws)
        state = gate_state(ws, "privacy")
        assert not state.current and any("address" in r for r in state.reasons), moved
    assert "https://gpu.example.com" in (ws.root / REVIEW_MD).read_text()


def test_a_declared_skip_is_recorded(tmp_path):
    from omop_agent.report.inspection import _reviews

    # port 1 on loopback refuses at once: no DNS lookup, no wait
    declared = _openai_cfg(tmp_path, base_url="http://user:pw-secret@127.0.0.1:1/v1", on_premises=True,
                           http_retries=0)  # the refusal is final at once: no backoff to wait out
    ws = Workspace(declared.workdir)
    ws.save_json(ws.profile_json, _profile())
    Pipeline(declared, approver=recorded_approver(ws), log=lambda m: None)._privacy_gate()
    [e] = [e for e in ws.read_audit() if e["event"] == "privacy_review_not_needed"]
    assert "llm.on_premises: true" in e["reason"] and e["destination"] == "http://127.0.0.1:1"
    import psycopg

    with pytest.raises(psycopg.OperationalError):  # no database here: only the start is recorded
        Pipeline(declared, log=lambda m: None).run_all()
    [start] = [e for e in ws.read_audit() if e["event"] == "pipeline_start"]
    assert start["on_premises"] is True and start["destination"] == "http://127.0.0.1:1"
    # nothing the run wrote (the audit, including the model client's connection error, and the
    # model-call records) carries the credentials in the URL
    written = [ws.audit_log, *(ws.root / "llm_calls").glob("*")]
    assert len(written) > 1 and any("cannot reach the model server" in p.read_text() for p in written)
    assert not [p for p in written if "pw-secret" in p.read_text()]
    [down] = [e for e in ws.read_audit() if e["event"] == "llm_server_down"]  # the breaker opened
    assert down["destination"] == "http://127.0.0.1:1"
    rows, _ = _reviews(declared, ws, ws.read_audit(), None, None)
    waived = {r["gate"]: r for r in rows if r["state"] == "not needed"}
    assert waived and all("llm.on_premises" in r["note"] for r in waived.values())
    replay = _project(tmp_path, provider="replay")
    rows, _ = _reviews(replay, Workspace(replay.workdir), [], None, None)
    assert "llm.on_premises" not in [r for r in rows if r["state"] == "not needed"][0]["note"]


def test_on_premises_has_no_effect_for_other_providers(tmp_path):
    from omop_agent.privacy_review import on_premises_warnings, sends_to_llm

    for provider in ("replay", "none"):
        cfg = _project(tmp_path, provider=provider)
        cfg = cfg.model_copy(update={"llm": cfg.llm.model_copy(update={"on_premises": True})})
        [w] = on_premises_warnings(cfg)
        assert "no effect" in w and provider in w
        assert not sends_to_llm(cfg)


def test_vocabulary_mapper_keeps_remembered_text_out_by_default():
    import inspect

    from omop_agent.vocab.mapper import _VocabMapper, map_terms

    assert inspect.signature(map_terms).parameters["memory_text"].default is False
    assert inspect.signature(_VocabMapper).parameters["memory_text"].default is False
