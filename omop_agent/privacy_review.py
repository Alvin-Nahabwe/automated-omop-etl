"""The privacy review: what this project will send to the model, for a person to approve first.

Identifier detection is heuristic, so before the first live call a reviewer checks the profile as
the model will see it and the columns that are withheld, and approves it (the ``privacy`` review
gate, in the web app or with ``omop-agent approve privacy``). The review is written to
``<workdir>/privacy_review.json`` (what the approval's digest covers) and ``privacy_review.md``.
It is rebuilt from the current profile and privacy settings whenever it is shown or checked, so a
re-staged source or a changed setting needs a fresh approval. Columns that the model later labels as
identifiers or free text are withheld from then on; they are listed, but they only remove data
from what was approved, so they don't need a new approval (``also_withheld`` is left out of the
digest).

Every project that calls a model needs the review, unless its operator declared the model server
on premises (``openai_compatible`` with ``llm.on_premises: true``). ``replay`` and ``none`` call no
model and need none. Where the server's address points is not taken as evidence either way.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import ProjectConfig
from .fsutil import atomic_write_text
from .models import SourceAnnotations, SourceProfile
from .privacy import apply_overrides, profile_prompt_text
from .workspace import Workspace

REVIEW_JSON = "privacy_review.json"
REVIEW_MD = "privacy_review.md"

LATER_SENDS = [
    "The profile below (column statistics and frequent values), when the model interprets the source, "
    "drafts the ETL design and repairs it.",
    "Source codes and labels of the fields being mapped to concepts, each seen at least "
    "{k} times, with their counts and the units recorded with them.",
    "Aggregate counts (never below {k}) that the repair agent asks for, and database error "
    "messages with the values in them removed.",
    "Never: patient rows, values of the withheld columns below, or values seen fewer than {k} times.",
]


DECLARE_ON_PREMISES = (
    "llm.on_premises is not set, so the privacy review applies. If the model itself runs on "
    "infrastructure you control (not a tunnel, gateway or cloud model behind a local address), "
    "set `on_premises: true` under `llm:` in omop_agent.yaml and no review is needed."
)


def sends_to_llm(cfg: ProjectConfig) -> bool:
    """True unless this project's prompts are known to stay on infrastructure you control.

    Known means: no model is called (``replay``, ``none``), or the operator declared an
    ``openai_compatible`` server on premises (``llm.on_premises: true``). The address of the model
    server is not evidence: a local address can front a remote model (an SSH tunnel, a gateway, an
    Ollama cloud model), so it only feeds the advisory :func:`on_premises_warnings`.
    """
    if cfg.llm.provider in ("replay", "none"):
        return False
    if cfg.llm.provider == "openai_compatible":
        return cfg.llm.on_premises is not True
    return True


def declare_hint(cfg: ProjectConfig) -> str | None:
    """How to declare the model server on premises, for a project that has not said either way."""
    if cfg.llm.provider == "openai_compatible" and cfg.llm.on_premises is None:
        return DECLARE_ON_PREMISES
    return None


def not_needed_reason(cfg: ProjectConfig) -> str:
    """Why a project needs no privacy review (only meaningful when :func:`sends_to_llm` is False)."""
    if cfg.llm.provider == "openai_compatible" and cfg.llm.on_premises is True:
        return "declared on premises (llm.on_premises: true)"
    return f"no model is called (llm.provider: {cfg.llm.provider})"


def _host(base_url: str | None) -> str | None:
    """The host of ``base_url``, or None if there is none or it cannot be read."""
    from urllib.parse import urlparse

    try:
        return urlparse(base_url or "").hostname or None
    except ValueError:  # a malformed address: the caller reports it; no gate depends on it
        return None


def destination(cfg: ProjectConfig) -> str | None:
    """Where prompts go: scheme, host and port only (never a user, password, path or query, which
    can carry credentials). None for a provider that calls no model."""
    from .llm.openai_compatible import safe_url

    import os

    llm = cfg.llm
    if llm.provider == "anthropic" and not llm.base_url:
        # the SDK (anthropic 2.18.0, _client.py) takes base_url, then ANTHROPIC_BASE_URL, then a
        # profile's, then api.anthropic.com; llm.base_url is passed only when set (anthropic_client.py)
        if os.environ.get("ANTHROPIC_BASE_URL"):
            return safe_url(os.environ["ANTHROPIC_BASE_URL"])
        return "the Anthropic SDK's default (api.anthropic.com unless ANTHROPIC_BASE_URL or a profile says otherwise)"
    if llm.provider not in ("anthropic", "openai_compatible"):
        return None
    return safe_url(llm.base_url)


def on_premises_warnings(cfg: ProjectConfig) -> list[str]:
    """Reasons to doubt a declared ``llm.on_premises: true``. Advisory: they never change the gate.

    They name the server's host only (never the full URL, which can carry a user and password)."""
    llm = cfg.llm
    if llm.on_premises is True and llm.provider != "openai_compatible":
        return [f"llm.on_premises has no effect with llm.provider: {llm.provider} (it applies to "
                "openai_compatible only); the privacy review is decided by the provider."]
    if llm.provider != "openai_compatible" or llm.on_premises is not True:
        return []
    from .llm.openai_compatible import host_is_private

    out = []
    host = _host(llm.base_url)
    if not host:
        out.append("llm.on_premises is true, but no host could be read from llm.base_url: check where the model runs.")
    elif not host_is_private(host):
        out.append(f"llm.on_premises is true, but the model server's host ({host}) is a public address: "
                   "check that it is your own server.")
    model = (llm.model or "").lower()
    if model.endswith((":cloud", "-cloud")):
        # the name is not echoed: it is free text, and the log is printed with markup
        out.append("llm.on_premises is true, but llm.model ends in ':cloud' or '-cloud': an Ollama cloud "
                   "model runs in Ollama's cloud, not on the server at base_url.")
    return out


def review_path(ws: Workspace) -> Path:
    return ws.root / REVIEW_JSON


def current_profile(cfg: ProjectConfig, ws: Workspace, with_labels: bool = True) -> SourceProfile | None:
    """The profile with the current privacy settings (and, with ``with_labels``, the model's
    identifier labels) applied."""
    if not ws.profile_json.exists():
        return None
    profile = ws.load_json(ws.profile_json, SourceProfile)
    annotations = None
    if with_labels and ws.annotations_json.exists():
        annotations = ws.load_json(ws.annotations_json, SourceAnnotations)
    return apply_overrides(profile, cfg.privacy, annotations)


def _withheld(profile: SourceProfile) -> list[dict[str, Any]]:
    return [
        {"table": t.name, "column": c.name, "reason": c.pii_reason or "identifier", "n_distinct": c.n_distinct}
        for t in profile.tables
        for c in t.columns
        if c.is_pii
    ]


def build_review(cfg: ProjectConfig, ws: Workspace) -> dict[str, Any] | None:
    """The review content, or None before the source has been profiled."""
    profile = current_profile(cfg, ws, with_labels=False)
    if profile is None:
        return None
    k = cfg.privacy.min_cell_count
    withheld = _withheld(profile)
    labelled = current_profile(cfg, ws)
    before = {(w["table"], w["column"]) for w in withheld}
    also = [w for w in _withheld(labelled) if (w["table"], w["column"]) not in before] if labelled else []
    return {
        "provider": cfg.llm.provider,
        "model": cfg.llm.model,
        "destination": destination(cfg),
        "settings": {
            "min_cell_count": k,
            "send_values_to_llm": cfg.privacy.send_values_to_llm,
            "max_values_per_column": cfg.privacy.max_values_per_column,
            "pii_columns": sorted(cfg.privacy.pii_columns),
            "not_pii_columns": sorted(cfg.privacy.not_pii_columns),
        },
        "sent": [s.format(k=k) for s in LATER_SENDS],
        "tables": [{"name": t.name, "rows": t.n_rows, "columns": len(t.columns)} for t in profile.tables],
        "withheld": withheld,
        "also_withheld": also,
        "profile_text": profile_prompt_text(profile, cfg.privacy),
    }


def digest_payload(review: dict[str, Any]) -> dict[str, Any]:
    """The part of the review an approval covers. Later labels only withhold more; the destination
    is shown to the reviewer but left out, so that adding it did not withdraw existing approvals
    (a moved ``base_url`` is therefore not caught by the digest: docs/deferred.md)."""
    return {k: v for k, v in review.items() if k not in ("also_withheld", "destination")}


def render_md(review: dict[str, Any]) -> str:
    s = review["settings"]
    lines = [
        "# Privacy review: what this project sends to the language model",
        "",
        f"Provider `{review['provider']}`, model `{review['model']}`, sent to "
        f"`{review.get('destination') or 'nowhere'}`. Values seen fewer than "
        f"{s['min_cell_count']} times are never sent; values are sent: {'yes' if s['send_values_to_llm'] else 'no'}.",
        "",
        "## What is sent, and when",
        "",
        *[f"* {x}" for x in review["sent"]],
        "",
        f"## Withheld columns ({len(review['withheld'])}): counts only, never values",
        "",
        "| Table | Column | Why |",
        "|---|---|---|",
        *[f"| {w['table']} | {w['column']} | {w['reason']} |" for w in review["withheld"]],
        "",
        *(
            [
                f"Also withheld from later prompts ({len(review['also_withheld'])}), because the model labelled them "
                "as identifiers or free text: " + ", ".join(f"{w['table']}.{w['column']}" for w in review["also_withheld"]),
                "",
            ]
            if review.get("also_withheld")
            else []
        ),
        "Check the columns that are NOT in this list too. To withhold another column, add it to "
        "`privacy.pii_columns`. To release a column flagged by mistake, add it to `privacy.not_pii_columns`; "
        "its values were never collected, so they are sent only after the source is profiled again.",
        "",
        "## The profile exactly as the model will see it",
        "",
        "```text",
        review["profile_text"].rstrip(),
        "```",
        "",
        "Approve it in the web app (Privacy review) or with `omop-agent approve privacy --by NAME`.",
        "",
    ]
    return "\n".join(lines)


def refresh(cfg: ProjectConfig, ws: Workspace) -> Path | None:
    """Write the review files from the current profile and settings. Returns the JSON path, or None
    when there is no profile yet (or when the project does not send data to the model)."""
    path = review_path(ws)
    review = build_review(cfg, ws) if sends_to_llm(cfg) else None
    if review is None:
        for p in (path, ws.root / REVIEW_MD):
            p.unlink(missing_ok=True)
        return None
    atomic_write_text(path, json.dumps(review, indent=1, sort_keys=True) + "\n")
    atomic_write_text(ws.root / REVIEW_MD, render_md(review))
    return path
