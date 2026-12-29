"""The ``people`` review gate: a person confirms how each staged table leads to a person (people.py).

Everything the privacy limit protects rests on this answer, so it is confirmed before the source is
profiled, in every mode: also with ``run --yes``, and when the model is on premises or none is called.
The review is written to ``<workdir>/people_review.json`` (what the confirmation's digest covers) and
``people_review.md``, and rebuilt whenever it is shown or checked. It names where prompts are sent
and whether the operator declared that server on premises, so the confirmation also says who vouched
for that and when, and a changed address asks again even where the privacy review does not apply.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import ProjectConfig
from .fsutil import UnreadableFile, atomic_write_text
from .people import FACTS_JSON, RULE, PeopleLinks, link_errors, link_warnings, load_facts, load_links
from .workspace import Workspace

REVIEW_JSON = "people_review.json"
REVIEW_MD = "people_review.md"


RESTAGE = "`omop-agent profile --restage`"


def review_path(ws: Workspace) -> Path:
    return ws.root / REVIEW_JSON


def build_review(cfg: ProjectConfig, ws: Workspace) -> dict[str, Any] | None:
    """The review content, or None before the source has been staged. Raises ValueError when
    people.yaml cannot be read: it is never taken as undecided."""
    from .privacy_review import destination, destination_id

    links = load_links(ws)
    if links is None:
        return None
    if not (ws.root / FACTS_JSON).exists():  # removed when a copy starts, written when it ends
        raise UnreadableFile(f"{FACTS_JSON} is missing: the source was not copied to the end. Copy it again: "
                             f"{RESTAGE}, or \"Start over from the source data\" in the web app")
    facts = load_facts(ws)
    warnings = [{"table": w.table, "kind": w.kind, "about": w.about, "text": w.text, "serious": w.serious}
                for w in link_warnings(links, facts)]
    if cfg.privacy.min_cell_count == 1:
        warnings.insert(0, {"table": "every table", "kind": "limit_of_one", "serious": True, "text": (
            "privacy.min_cell_count is 1, so values that only one person has are shown to the model and to viewers.")})
    return {
        "rule": RULE,
        "min_cell_count": cfg.privacy.min_cell_count,
        "links": links.model_dump(mode="json", exclude_none=True)["tables"],
        "rows": {t: f.rows for t, f in facts.tables.items()},
        "columns": {t: f.columns for t, f in facts.tables.items()},
        "warnings": warnings,
        "errors": link_errors(links, facts),
        "provider": cfg.llm.provider,
        "destination": destination(cfg),
        "destination_id": destination_id(cfg),
        "on_premises": cfg.llm.on_premises is True,
    }


def digest_payload(review: dict[str, Any]) -> dict[str, Any]:
    """What a confirmation covers: the links, the serious warnings about them (which table and columns
    and what kind, not the percentages, which every extract moves), and where the data goes. Where only the
    owner's word says what the rows count as (a table that is not about people, a warning that was accepted),
    it covers the table's columns too: a new one could be about a person."""
    by_word = {t for t, v in review["links"].items() if v["link"] == "not_people"}
    by_word |= {w["table"] for w in review["warnings"] if w["serious"]}
    return {
        **{k: review[k] for k in ("rule", "min_cell_count", "links", "provider", "destination", "destination_id",
                                  "on_premises")},
        "columns": {t: sorted(review["columns"][t]) for t in sorted(by_word & review["columns"].keys())},
        "warnings": sorted({f"{w['table']}: {w['kind']} ({w.get('about', '')})" for w in review["warnings"] if w["serious"]}),
    }


def serious_warnings(review: dict[str, Any]) -> list[str]:
    return [w["text"] for w in review["warnings"] if w["serious"]]


def changes(before: dict[str, Any], now: dict[str, Any]) -> list[str]:
    """Why a confirmation of ``before`` no longer holds, for the person asked again."""
    out = []
    if before.get("links") != now["links"]:
        a, b = before.get("links") or {}, now["links"]
        tables = sorted(t for t in a.keys() | b.keys() if a.get(t) != b.get(t))
        out.append(f"the link to a person changed for: {', '.join(tables)}")
    a, b = before.get("columns"), now["columns"]
    if a is None:
        out.append("this version also covers the columns of tables whose people cannot be told")
    elif moved := sorted(t for t in a.keys() & b.keys() if a[t] != b[t]):
        out.append(f"the columns changed of {', '.join(moved)}")
    new = sorted(set(now["warnings"]) - set(before.get("warnings") or []))
    if new:
        out.append(f"the staged data gives a new warning about: {', '.join(sorted({w.split(':')[0] for w in new}))}")
    elif before.get("warnings") != now["warnings"] and before.get("links") == now["links"]:
        out.append("a warning that was accepted no longer applies")
    if before.get("rule") != now["rule"]:
        out.append("this version counts people in another way")
    if before.get("min_cell_count") != now["min_cell_count"]:
        out.append("privacy.min_cell_count changed")
    return out + destination_changes(before, now)


def destination_changes(before: dict[str, Any], now: dict[str, Any]) -> list[str]:
    out = []
    if before.get("provider") != now["provider"]:
        out.append(f"the kind of model server changed (llm.provider: {now['provider']})")
    if (before.get("destination"), before.get("destination_id")) != (now["destination"], now["destination_id"]):
        out.append(f"the address of the model server changed (now {now['destination'] or 'none'})")
    if "on_premises" in now and before.get("on_premises") != now["on_premises"]:
        out.append(f"llm.on_premises is now {str(now['on_premises']).lower()}")
    return out


def render_md(review: dict[str, Any]) -> str:
    links = PeopleLinks.model_validate({"tables": review["links"]})
    k = review["min_cell_count"]
    where = "No model is called." if review["destination"] is None and review["provider"] != "openai_compatible" else (
        f"Prompts go to `{review['destination'] or 'an unknown address'}`, which is "
        + ("declared on premises (`llm.on_premises: true`)." if review["on_premises"] else "not declared on premises."))
    return "\n".join([
        "# How each table leads to a person",
        "",
        f"A value is shown to the model, to viewers and in the shareable report only when at least {k} different "
        "people have it. That count follows the links below. Check that each named column identifies a person: with "
        "the number of a card or a visit instead, one person counts several times and their own values are shown.",
        "",
        "| Table | Rows | Link |",
        "|---|---|---|",
        *[f"| {t} | {review['rows'].get(t, '')} | {v.describe()} |" for t, v in links.tables.items()],
        "",
        *(["## Errors", "", *[f"* {e}" for e in review["errors"]], ""] if review["errors"] else []),
        *(["## Warnings", "", *[f"* {'' if w['serious'] else '(for information) '}{w['text']}" for w in review["warnings"]], ""]
          if review["warnings"] else []),
        where,
        "",
        "Change a link on the People page of the web app or in `people.yaml`. Confirm the links there, or with "
        "`omop-agent approve people --by NAME`"
        + (" and `--accept-warnings` if the warnings do not apply." if serious_warnings(review) else "."),
        f"If the source files are corrected, copy them again: {RESTAGE}.",
        "",
    ])


def refresh(cfg: ProjectConfig, ws: Workspace) -> dict[str, Any] | None:
    """Write the review files from people.yaml and the settings as they are now, and return the review
    (None before the source was staged). When it cannot be built the files are removed, so that nothing
    earlier passes for the review, and the error is raised."""
    try:
        review = build_review(cfg, ws)
    except ValueError:
        for p in (review_path(ws), ws.root / REVIEW_MD):
            p.unlink(missing_ok=True)
        raise
    if review is None:
        for p in (review_path(ws), ws.root / REVIEW_MD):
            p.unlink(missing_ok=True)
        return None
    atomic_write_text(review_path(ws), json.dumps(review, indent=1, sort_keys=True) + "\n")
    atomic_write_text(ws.root / REVIEW_MD, render_md(review))
    return review
