"""The documents' links resolve, and what the code says about a document is true of it."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
DOCS = ROOT / "docs"
pytestmark = pytest.mark.skipif(not DOCS.is_dir(), reason="the documents are not in a source distribution")

PAGES = sorted([*ROOT.glob("*.md"), *DOCS.rglob("*.md")])
SOURCES = sorted(
    p
    for pattern in ("omop_agent/**/*", "tests/**/*", "deploy/**/*", ".github/**/*", "Dockerfile*", "*.toml")
    for p in ROOT.glob(pattern)
    if p.suffix in {".py", ".sql", ".R", ".sh", ".j2", ".yaml", ".yml", ".toml", ".example", ".r"} or p.name == "Dockerfile"
)
FENCE = re.compile(r"^( *)```.*?^\1```", re.M | re.S)


def _headings(page: Path) -> list[str]:
    return re.findall(r"^#{1,6} (.+?) *$", FENCE.sub("", page.read_text(encoding="utf-8")), flags=re.M)


def _anchors(page: Path) -> set[str]:
    """The anchors GitHub gives the page's headings."""
    seen: dict[str, int] = {}
    out = set()
    for heading in _headings(page):
        text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
        slug = re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        out.add(f"{slug}-{n}" if n else slug)
    return out


@pytest.mark.parametrize("page", PAGES, ids=lambda p: str(p.relative_to(ROOT)))
def test_links_between_documents_resolve(page):
    broken = []
    for target in re.findall(r"\]\(([^)\s]+)\)", FENCE.sub("", page.read_text(encoding="utf-8"))):
        if re.match(r"[a-z]+:", target):
            continue  # an outside address
        path, _, anchor = target.partition("#")
        to = (page.parent / path).resolve() if path else page
        if not to.exists() or (anchor and anchor not in _anchors(to)):
            broken.append(target)
    assert not broken


def _named_documents(text: str) -> list[tuple[str, str]]:
    """(document, section) for each ``docs/x.md`` in the text; the section it is quoted with, or ""."""
    text = re.sub(r"\s*\n[ #]*", " ", text)  # a reference can wrap over comment lines
    return [
        (m[1], m[2] or m[3] or "")
        for m in re.finditer(r"""\b(docs/[\w/.-]+\.md|CONTRIBUTING\.md|README\.md)`{0,2}(?:,? \(?(?:"([^"]+)"|'([^']+)'))?""", text)
    ]


def test_the_code_names_documents_and_sections_that_exist():
    named = [(p, *ref) for p in SOURCES for ref in _named_documents(p.read_text(encoding="utf-8"))]
    assert named
    wrong = [
        f"{p.relative_to(ROOT)}: {doc} {section}"
        for p, doc, section in named
        if p != Path(__file__) and (not (ROOT / doc).is_file() or (section and section not in _headings(ROOT / doc)))
    ]
    assert not wrong


def test_known_issues_have_one_entry_each_and_references_name_one():
    text = (DOCS / "known-issues.md").read_text(encoding="utf-8")
    entries = [int(n) for n in re.findall(r"^(?:\*|\|) `KI-(\d+)`", text, flags=re.M)]
    following = int(re.search(r"Next number: KI-(\d+)", text)[1])
    assert len(entries) == len(set(entries)) and max(entries) < following
    known = set(entries)
    gone = {
        f"{p.relative_to(ROOT)}: KI-{n}"
        for p in [*SOURCES, *PAGES]
        for n in re.findall(r"(?<!Next number: )KI-(\d+)", p.read_text(encoding="utf-8"))
        if int(n) not in known
    }
    assert not gone
