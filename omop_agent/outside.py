"""What people outside the review circle are shown: viewers of the web app and readers of the
shareable report.

Reviewers and operators see source values as they are. Everybody else sees a value only when enough
different people have it (``privacy.common``), a count of people or records only when neither it nor
what is left of its total is small, and no text a person or a model wrote about the data: a note can
tell of one patient without repeating any value that could be looked for.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from .config import PrivacyConfig
from .literals import Masks, common_values
from .models import MappingDecision, SourceAnnotations, SourceProfile
from .privacy import apply_overrides, common
from .workspace import Workspace

WITHHELD = "<withheld>"


def masks_for(ws: Workspace, privacy: PrivacyConfig) -> Masks:
    """What masks the design for these readers, by the columns withheld now. Where the profile or the
    labels of its columns cannot be read no value is known to be common, so every constant is masked."""
    try:
        labels = ws.load_json(ws.annotations_json, SourceAnnotations) if ws.annotations_json.exists() else None
        profile = apply_overrides(ws.load_json(ws.profile_json, SourceProfile), privacy, labels)
    except (OSError, ValueError):
        profile = None
    return Masks(common_values(profile, privacy))


def mappings_outside(decisions: Iterable[MappingDecision], min_cell_count: int) -> tuple[list[MappingDecision], set[str]]:
    """Mappings without the codes few people have, and the names that stand for those codes. The concept
    a rare code was mapped to is the diagnosis itself, so it goes with the code. Reviewers' notes and
    the model's reasons are left out of every mapping."""
    out, hidden = [], set()
    for d in decisions:
        if common(d, min_cell_count):
            out.append(d.model_copy(update={"review_note": "", "rationale": ""}))
            continue
        name = f"(withheld {len(hidden) + 1})"
        hidden.add(name)
        out.append(MappingDecision(source_vocabulary_id=d.source_vocabulary_id, source_code=name, source_name="",
                                   frequency=0, status=d.status, method=d.method, target_domain=d.target_domain,
                                   accepted_domains=d.accepted_domains, reviewed_by=d.reviewed_by,
                                   reviewed_at=d.reviewed_at))
    return out, hidden


def count_pair(n: int, of: int, k: int) -> tuple[str | int, str | int]:
    """``n`` of ``of`` for these readers (and for a prompt): a number from 1 to k - 1 is '<k', and so is
    what is left of the total when it is that small."""
    if 0 < of < k:
        return (f"<{k}" if n else 0), f"<{k}"
    if 0 < n < k:
        return f"<{k}", of
    return (f">{of - k}", of) if 0 < of - n < k else (n, of)


# "<n> of <m>", with the percentage a check's summary adds: how the checks' texts give counts (not
# inside a date or a decimal number)
_COUNTS = re.compile(r"(?<![\w.<>-])(\d+) of (\d+)\b(?![.-]\d)( \([\d.]+%\))?")


def small_counts_withheld(text: str, k: int) -> str:
    """``text`` of a quality check with its small counts withheld (``count_pair``)."""
    def pair(m: re.Match[str]) -> str:
        n, of = count_pair(int(m[1]), int(m[2]), k)
        exact = isinstance(n, int) and isinstance(of, int)
        return f"{n} of {of}{(m[3] or '') if exact else ''}"

    return _COUNTS.sub(pair, text)


def withhold_small(rows: list[dict[str, Any]], k: int) -> tuple[list[dict[str, Any]], int]:
    """The groups of one total that can be shown, and how many are not. ``rows`` have ``n`` (the records)
    and ``people``. A group of fewer than ``k`` people is left out; so is the smallest of the others
    until what is left out is at least two groups of ``k`` records together, or the total would give
    the one that is missing."""
    small = [r for r in rows if r["n"] and (r["people"] is None or r["people"] < k)]
    kept = [r for r in rows if r not in small]
    while small and kept and (len(small) < 2 or sum(r["n"] for r in small) < k):
        least = min(kept, key=lambda r: r["n"])
        kept.remove(least)
        small.append(least)
    return kept, len(small)
