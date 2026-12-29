"""The files that versions before the people rule wrote for the model.

They chose source values by how many rows held them, so they can hold values of one person. A run
reads none of them any more: what it needs of them it makes again. ``omop-agent old-prompts`` lists
them and, once confirmed, deletes them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .people import RULE
from .workspace import Workspace

# written with "rule" as its first key by this version, so that a long prompt need not be read
_BY_HEAD = ("llm_calls/*.json", "llm_answers/*/*.json")
# rule files, with the files that are made from each
_BY_KEY = {"profile.json": ("profile.md",), "privacy_review.json": ("privacy_review.md",), "approvals/privacy.json": (),
           "annotations.json": ()}
# Other files that may hold such values. Reviewers and operators can see them; they stay, because a run
# uses them, somebody may have edited them, or they record what was done.
KEPT = ("etl_spec.yaml", "etl_spec.*.yaml", "etl_spec.md", "approvals/design.yaml", "mappings/*", "vocab_evaluation.*",
        "design_issues.json", "sql/*.sql", "etl_run.json", "dq_results.json", "repairs.json", "report.md", "report.html",
        "dqd/*", "jobs/*.log", "audit.jsonl")


def _is_file(path: Path) -> bool:
    """A file of the project itself: nothing is read or deleted through a symbolic link."""
    return path.is_file() and not path.is_symlink() and not path.parent.is_symlink()


def _is_new(path: Path) -> bool:
    """Whether a record of a model call names the present rule. One that cannot be read does not."""
    try:
        with path.open("rb") as fh:
            return b"".join(fh.read(200).split()).startswith(f'{{"rule":"{RULE}"'.encode())
    except OSError:
        return False


def _rule_of(path: Path) -> Any:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data.get("rule") if isinstance(data, dict) else None


def find(ws: Workspace) -> list[Path]:
    from .report.inspection import RULE_MARK

    out = [p for pattern in _BY_HEAD for p in sorted(ws.root.glob(pattern)) if _is_file(p) and not _is_new(p)]
    for name, made_from_it in _BY_KEY.items():
        path = ws.root / name
        if _is_file(path) and _rule_of(path) != RULE:
            out += [path, *(p for x in made_from_it if _is_file(p := ws.root / x))]
    shareable = ws.root / "report.shareable.html"
    if _is_file(shareable) and RULE_MARK not in shareable.read_text(errors="replace"):
        out += [shareable, *(p for p in [ws.root / "report.shareable.md"] if _is_file(p))]
    return out


def not_looked_at(ws: Workspace) -> list[str]:
    """The names behind which such files may be, that :func:`find` leaves alone: symbolic links."""
    names = {p.relative_to(ws.root) for pattern in (*_BY_HEAD, *KEPT) for p in ws.root.glob(pattern)}
    names |= {Path(n) for name, made in _BY_KEY.items() for n in (name, *made)} | {Path("report.shareable.html")}
    names |= {parent for n in names for parent in n.parents if parent != Path(".")}
    return sorted(str(n) for n in names if (ws.root / n).is_symlink())


def kept(ws: Workspace) -> list[Path]:
    return [p for pattern in KEPT for p in sorted(ws.root.glob(pattern)) if _is_file(p)]


def notice(n: int) -> str:
    return (f"{n} file(s) of this project were written for the model by an earlier version, which counted rows and not "
            "people: they can hold values of single people. `omop-agent old-prompts` lists and deletes them.")
