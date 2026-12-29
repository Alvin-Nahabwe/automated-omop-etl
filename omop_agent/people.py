"""Which person each source row belongs to, so that the privacy limit can count people.

A value may reach the model, a viewer or a shareable report only when enough different people have
it (``privacy.min_cell_count``). Rows are no measure of that: one person's twelve visits repeat
their name, birth date and diagnosis twelve times. So the owner of the data says, for each staged
table, how a row leads to a person (``work/people.yaml``), and confirms it before the source is
profiled (the ``people`` review gate, approvals.py):

* ``person``: a column of the table identifies the person;
* ``through``: a column refers to a row of another table, which leads to the person;
* ``not_people``: the table does not describe people (a list of clinics); its values are counted in rows;
* ``undecided``: nobody has said, so none of its values are used.

``propose_links`` suggests the links from column names and statistics, and ``link_warnings`` says
when a chosen key looks like the number of a card or a visit, which would count one person several
times. Everything here works on column names and counts; no value is kept.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Literal

import psycopg
import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .db import fetch_one, list_columns, list_tables, qi
from .fsutil import UnreadableFile, atomic_write_text
from .lookalike import looks_like
from .workspace import Workspace

PEOPLE_YAML = "people.yaml"
FACTS_JSON = "people_facts.json"
# The version of the counting rule. It is part of what the reviews approve, so changing how people
# are counted asks for them again.
RULE = "people-1"

PERSON = "omop_person"  # the column people_sql adds


class PersonLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    link: Literal["person", "through", "not_people", "undecided"] = "undecided"
    column: str | None = None
    table: str | None = None
    parent_column: str | None = None

    @model_validator(mode="after")
    def _complete(self) -> "PersonLink":
        need = {"person": ("column",), "through": ("column", "table", "parent_column")}.get(self.link, ())
        for name in ("column", "table", "parent_column"):
            if (name in need) != bool(getattr(self, name)):
                raise ValueError(f"a link of kind '{self.link}' {'needs' if name in need else 'takes no'} {name}")
        return self

    def describe(self) -> str:
        return {
            "person": f"{self.column} identifies the person",
            "through": f"{self.column} refers to {self.table}.{self.parent_column}, which leads to the person",
            "not_people": "does not describe people",
            "undecided": "not decided: its values are withheld",
        }[self.link]


class PeopleLinks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tables: dict[str, PersonLink] = Field(default_factory=dict)


Basis = Literal["people", "rows"]
# what is written where a person has no number, as person_key reads it
_NO_NUMBER = ("UNKNOWN|UNK|NOTKNOWN|NA|NONE|NULL|NIL|MISSING|BLANK|EMPTY|NOID|NONUMBER|NOTAVAILABLE|NOTAPPLICABLE|"
              "NOTASSIGNED|HAKUNA|X+|9{3,}")


def basis(links: PeopleLinks | None, table: str) -> Basis | None:
    """What the values of ``table`` are counted in. None: not known, so none of them may be used."""
    seen: set[str] = set()
    while links is not None and table not in seen:
        seen.add(table)
        chosen = links.tables.get(table)
        if chosen is None or chosen.link == "undecided":
            return None
        if chosen.link == "person":
            return "people"
        if chosen.link == "not_people":
            return "rows" if len(seen) == 1 else None
        table = chosen.table  # type: ignore[assignment]
    return None


def person_key(expr: str) -> str:
    """SQL of a person or record key as it is compared, NULL where it says there is no number. Capitals,
    punctuation and leading zeros are left out, so one person written two ways is one person. Two people
    whose numbers then read the same count as one: that withholds more, never less."""
    plain = f"ltrim(regexp_replace(regexp_replace(upper({expr}::text), '[.]0+ *$', ''), '[^[:alnum:]]+', '', 'g'), '0')"
    return f"nullif(regexp_replace({plain}, '^({_NO_NUMBER})$', ''), '')"


def _parent_sql(schema: str, links: PeopleLinks, chosen: PersonLink) -> str:
    """``k, p``: for each key of the parent table, its person. A key that several people have (visit
    numbers that restart at each site) leads to nobody: any of them could be the wrong one, and one
    person's rows would count as several people."""
    source = people_sql(schema, links, chosen.table)  # type: ignore[arg-type]
    key = person_key(f"x.{qi(chosen.parent_column)}")  # type: ignore[arg-type]
    return (f"SELECT {key} AS k, min(x.{PERSON}) AS p FROM {source} x WHERE {key} IS NOT NULL GROUP BY 1 "
            f"HAVING min(x.{PERSON}) = max(x.{PERSON})")


def people_sql(schema: str, links: PeopleLinks | None, table: str) -> str:
    """``table`` as a FROM item with the column ``omop_person``: the person of each row, NULL where
    there is none or it is not known. Every row of the table appears once."""
    tbl = f"{qi(schema)}.{qi(table)}"
    if basis(links, table) != "people":
        return f"(SELECT s.*, NULL::text AS {PERSON} FROM {tbl} s)"
    chosen = links.tables[table]  # type: ignore[union-attr]
    column = person_key(f"s.{qi(chosen.column)}")  # type: ignore[arg-type]
    if chosen.link == "person":
        return f"(SELECT s.*, {column} AS {PERSON} FROM {tbl} s)"
    parent = _parent_sql(schema, links, chosen)  # type: ignore[arg-type]
    return f"(SELECT s.*, l.p AS {PERSON} FROM {tbl} s LEFT JOIN ({parent}) l ON l.k = {column})"


# --------------------------------------------------------------------------------------
# What the proposal and the warnings are based on
# --------------------------------------------------------------------------------------


class ColumnFacts(BaseModel):
    filled: int
    distinct: int  # different keys, as person_key compares them
    # "table.column" of columns whose values these are (this one refers to them), with the matched share
    refers_to: dict[str, float] = Field(default_factory=dict)
    # "table.column" of columns with this one's name that hold some of its values, also where they repeat
    same_as: list[str] = Field(default_factory=list)
    # columns of this table that repeat over several of this column's keys, with the share of their
    # values that do: how one person's several cards or visits show
    several_per: dict[str, float] = Field(default_factory=dict)


class TableFacts(BaseModel):
    rows: int
    columns: list[str]
    keys: dict[str, ColumnFacts] = Field(default_factory=dict)  # the columns that could be a key


class PeopleFacts(BaseModel):
    tables: dict[str, TableFacts] = Field(default_factory=dict)


class LinkWarning(BaseModel):
    table: str
    kind: Literal["several_per_person", "one_per_row", "rows_without_person", "not_examined",
                  "names_like_values", "leads_to_people"]
    text: str
    about: str = ""  # the columns it is about: a warning that was accepted covers no other ones

    @property
    def serious(self) -> bool:
        """A value could be shown that should not be: the owner must accept it to confirm the links.
        Rows that lead to no person only withhold more."""
        return self.kind != "rows_without_person"


_PERSON_NAME = re.compile(
    r"^(patient|person|individual|indiv|client|subject|participant|member|resident|respondent|hdss|study|perm|"
    r"beneficiary|child|infant|case)_?(id|no|num|number|uuid|ref|code|key)?$|^(pid|upi|nupi|mrn)$", re.I)
_RECORD_NAME = re.compile(
    r"(visit|encounter|episode|admission|attendance|appointment|event|record|row|sample|specimen|lab|order|"
    r"result|test|form|submission|instance|prescription|rx|diag|card|invoice|claim|serial)", re.I)
# keys that several people share by design: "each household has several people" is no warning
_GROUP_NAME = re.compile(
    r"(^|_)(hh|household|family|compound|house|plot|home|location|village|ward|bed|room|facility|clinic|site|"
    r"provider|doctor|clinician|nurse|staff|user|mother|father|parent|guardian|head|spouse|cluster|round|batch)"
    r"(_|$)|(household|family|facility|village)(id|no)?$", re.I)
_DATE_VALUE = r"^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}([ T].*)?$|:\d{2}"
_KEY_MAX_LENGTH = 40
_SAMPLE = 2000  # values read to tell which columns could be keys, and to match keys between tables
_PAIR_ROWS = 500_000  # rows read, whole keys at a time, to see which columns repeat over a key
_MATCH = 0.9  # share of a column's keys found in another column for it to refer to it
_REPEATS = 0.01  # share of a column's values that must have several keys before it is said
_NEARLY_UNIQUE = 0.98
_WITHOUT_PERSON = 0.05


def _possible_keys(conn: psycopg.Connection, tbl: str, columns: list[str]) -> list[str]:
    """The columns whose values could number people or records: short, mostly with a digit, not dates
    or decimal numbers, and more than a few of them (whatever the column is called)."""
    out = []
    for c in columns:
        key = person_key(qi(c))
        s = fetch_one(conn, f"""
            SELECT count(*) AS n, count(DISTINCT v) AS d, max(length(v)) AS longest,
                   count(*) FILTER (WHERE v ~ '[0-9]' OR length(v) >= 32) AS digits,
                   count(*) FILTER (WHERE v ~ $re${_DATE_VALUE}$re$ OR v ~ '^[+-]?[0-9]*[.][0-9]+$') AS other
            FROM (SELECT upper(btrim({qi(c)}::text)) AS v FROM {tbl} WHERE {key} IS NOT NULL LIMIT {_SAMPLE}) x""") or {}
        n = int(s.get("n") or 0)
        if not n or int(s["longest"]) > _KEY_MAX_LENGTH or int(s["other"]) > 0.05 * n:
            continue
        named = bool(_PERSON_NAME.search(c))
        if named or (int(s["digits"]) >= 0.9 * n and int(s["d"]) >= min(20, max(2, 0.05 * n))):
            out.append(c)
    return out


def _several_per(conn: psycopg.Connection, tbl: str, rows: int, key: str, per: str) -> float:
    """Of the values of ``per`` that have a ``key``, the share with several, when each key has one
    ``per`` (0 otherwise). Large tables are read for a part of the ``per`` values, whole."""
    k, p = person_key(qi(key)), person_key(qi(per))
    part = max(1, rows // _PAIR_ROWS)
    some = f" AND abs(hashtext({p})::bigint) % {part} = 0" if part > 1 else ""
    r = fetch_one(conn, f"""
        WITH g AS (SELECT DISTINCT {k} AS k, {p} AS p FROM {tbl} WHERE {k} IS NOT NULL AND {p} IS NOT NULL{some})
        SELECT (SELECT count(*) FROM g) AS pairs, (SELECT count(DISTINCT k) FROM g) AS keys,
               (SELECT count(*) FROM (SELECT p FROM g GROUP BY p) x) AS per,
               (SELECT count(*) FROM (SELECT p FROM g GROUP BY p HAVING count(*) > 1) x) AS several""") or {}
    pairs, keys, n, several = (int(r.get(x) or 0) for x in ("pairs", "keys", "per", "several"))
    if not n or keys < 0.95 * pairs:  # a key with several of them: not the number of one person's card
        return 0.0
    return several / n


def looks_like_a_value(name: str) -> bool:
    """Whether a table's or column's name reads like data: a file without a header line, or with a
    column for each patient, turns names, dates and card numbers into column names, which are shown."""
    words = " ".join(w for w in re.split(r"_+", name) if w)
    return bool(re.search(r"(^| )(19|20)\d\d \d{1,2} \d{1,2}( |$)|\d{5}", words)) or looks_like(words) == "name"


def _tokens(name: str) -> set[str]:
    words = {w.rstrip("s") for w in re.split(r"[_\W]+", name.lower())}
    return {w for w in words if w and w not in {"id", "no", "num", "number", "ref", "code", "key", "uuid"}}


def _related(table: str, column: str, parent: str, parent_column: str) -> bool:
    """Whether the names say that ``column`` refers to ``parent``: small whole numbers match any
    other numbering by chance, so for them the values alone are no evidence."""
    return column == parent_column or bool(_tokens(column) & (_tokens(parent_column) | _tokens(parent)))


def _matched(conn: psycopg.Connection, schema: str, a: tuple[str, str], b: tuple[str, str]) -> tuple[float, bool]:
    """(share of a sample of a's keys that b holds, whether the sampled keys are plain numbers)."""
    ka, kb = person_key(qi(a[1])), person_key(f"b.{qi(b[1])}")
    r = fetch_one(conn, f"""
        WITH a AS MATERIALIZED (SELECT DISTINCT k FROM (
               SELECT {ka} AS k FROM {qi(schema)}.{qi(a[0])} WHERE {ka} IS NOT NULL LIMIT {5 * _SAMPLE}) x LIMIT {_SAMPLE}),
             m AS (SELECT DISTINCT a.k FROM a JOIN {qi(schema)}.{qi(b[0])} b ON {kb} = a.k)
        SELECT count(*) AS n, count(*) FILTER (WHERE k ~ '^[0-9]+$') AS plain,
               (SELECT count(*) FROM m) AS hit FROM a""") or {}
    n = int(r.get("n") or 0)
    return (int(r["hit"]) / n if n else 0.0), bool(n and int(r["plain"]) == n)


def _shape(conn: psycopg.Connection, tbl: str, column: str) -> str:
    """The commonest shape of a column's keys (letters A, runs of digits 9), to compare only alike ones."""
    key = person_key(qi(column))
    r = fetch_one(conn, f"""SELECT regexp_replace(translate(v, 'BCDEFGHIJKLMNOPQRSTUVWXYZ', repeat('A', 25)), '[0-9]+', '9', 'g')
                            AS s FROM (SELECT {key} AS v FROM {tbl} WHERE {key} IS NOT NULL LIMIT {_SAMPLE}) x
                            GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1""")
    return str(r["s"]) if r else ""


def gather_facts(conn: psycopg.Connection, schema: str) -> PeopleFacts:
    """Column statistics of every staged table, for the proposal and the warnings."""
    facts = PeopleFacts()
    shapes: dict[tuple[str, str], str] = {}
    for table in list_tables(conn, schema):
        tbl = f"{qi(schema)}.{qi(table)}"
        columns = [r["column_name"] for r in list_columns(conn, schema, table)]
        keys = _possible_keys(conn, tbl, columns)
        parts = [f"count({person_key(qi(c))}) AS f{i}, count(DISTINCT {person_key(qi(c))}) AS d{i}"
                 for i, c in enumerate(keys)]
        row = fetch_one(conn, f"SELECT {', '.join(['count(*) AS n', *parts])} FROM {tbl}") or {"n": 0}
        found = {c: ColumnFacts(filled=int(row[f"f{i}"]), distinct=int(row[f"d{i}"])) for i, c in enumerate(keys)}
        for c in keys:
            shapes[(table, c)] = _shape(conn, tbl, c)
        facts.tables[table] = TableFacts(rows=int(row["n"]), columns=columns, keys=found)

    # a column refers to another table's column that has each of its values once
    unique = [(t, c) for t, f in facts.tables.items() for c, k in f.keys.items()
              if k.distinct > 1 and k.distinct >= _NEARLY_UNIQUE * k.filled]
    for t, f in facts.tables.items():
        for c, k in f.keys.items():
            for parent, column in unique:
                if parent == t or shapes[(t, c)] != shapes[(parent, column)] and c != column:
                    continue
                share, plain = _matched(conn, schema, (t, c), (parent, column))
                if share >= _MATCH and (not plain or _related(t, c, parent, column)):
                    k.refers_to[f"{parent}.{column}"] = round(share, 4)

    # one name in two tables and values in common: enough to ask, where the other column identifies people.
    # A column whose name says that it does needs no comparison (_numbers_people)
    for t, f in facts.tables.items():
        for c, k in f.keys.items():
            if _named_as_a_person(c):
                continue
            k.same_as = [f"{o}.{d}" for o, g in facts.tables.items() if o != t for d in g.keys
                         if d.lower() == c.lower() and _matched(conn, schema, (t, c), (o, d))[0] >= _REPEATS]

    # a column that repeats over several keys tells something only if it numbers people itself: it is
    # named so, refers to another table, or has nearly as many values (a weight or a village has few)
    for t, f in facts.tables.items():
        for c, k in f.keys.items():
            for per, p in f.keys.items():
                if per == c or _GROUP_NAME.search(per) or p.distinct >= k.distinct or not (
                        _PERSON_NAME.search(per) or p.refers_to or p.distinct >= max(30, 0.3 * k.distinct)):
                    continue
                share = _several_per(conn, f"{qi(schema)}.{qi(t)}", f.rows, c, per)
                if share >= _REPEATS:
                    k.several_per[per] = round(share, 4)
    return facts


def propose_links(conn: psycopg.Connection, schema: str) -> tuple[PeopleLinks, PeopleFacts]:
    """A link per staged table, for the owner to check, and the statistics it rests on. A table
    that nothing links to a person stays undecided."""
    facts = gather_facts(conn, schema)
    return links_by(facts), facts


def _named_as_a_person(column: str) -> bool:
    return bool(_PERSON_NAME.search(column)) and not _GROUP_NAME.search(column)


def _numbers_people(f: TableFacts) -> list[str]:
    """The columns that could identify the person: by their names, or by the name of what they refer to."""
    named = [c for c in f.keys if _named_as_a_person(c)]
    return named + [c for c, k in f.keys.items() if c not in named and any(
        _PERSON_NAME.search(ref.split(".", 1)[1]) for ref in k.refers_to)]


def _same_name_as_a_person(facts: PeopleFacts, table: str, links: PeopleLinks) -> list[str]:
    """The columns named as another table's person column that hold some of its values, or whose values were
    not compared because one of the two does not look like a key."""
    people = [(t, str(x.column)) for t, x in links.tables.items()
              if t != table and x.link == "person" and t in facts.tables]
    f = facts.tables[table]
    return [c for c in f.columns if any(
        c.lower() == p.lower() and (c not in f.keys or p not in facts.tables[t].keys or f"{t}.{p}" in f.keys[c].same_as)
        for t, p in people)]


def _refers_to_people(f: TableFacts, links: PeopleLinks) -> list[tuple[str, str]]:
    """(column, "table.column" it refers to) wherever that table leads to a person."""
    return [(c, ref) for c, k in f.keys.items() for ref in k.refers_to
            if not _GROUP_NAME.search(c) and basis(links, ref.split(".", 1)[0]) == "people"]


def links_by(facts: PeopleFacts) -> PeopleLinks:
    """The links the statistics speak for."""
    links = PeopleLinks(tables={t: PersonLink() for t in facts.tables})

    def score(t: str, c: str) -> tuple:
        k = facts.tables[t].keys[c]
        return (not _several(facts, t, c), bool(_PERSON_NAME.search(c)), k.filled, -k.distinct, c)

    for t, f in facts.tables.items():
        good = _numbers_people(f)
        if good:
            links.tables[t] = PersonLink(link="person", column=max(good, key=lambda c: score(t, c)))
    for _ in facts.tables:  # a table through one that is linked, then those through it
        for t, f in facts.tables.items():
            if links.tables[t].link != "undecided":
                continue
            options = [(f.keys[c].filled, f.keys[c].refers_to[ref], c, ref) for c, ref in _refers_to_people(f, links)]
            if options:
                _, _, c, ref = max(options)
                parent, column = ref.split(".", 1)
                links.tables[t] = PersonLink(link="through", column=c, table=parent, parent_column=column)
    return links


# --------------------------------------------------------------------------------------
# Checking the owner's choice
# --------------------------------------------------------------------------------------


def link_errors(links: PeopleLinks, facts: PeopleFacts) -> list[str]:
    """What makes the links unusable: they cannot be confirmed while there is any."""
    out = [f"{t}: the links do not mention this staged table" for t in facts.tables if t not in links.tables]
    for t, chosen in links.tables.items():
        f = facts.tables.get(t)
        if f is None:
            out.append(f"{t}: there is no staged table with this name")
            continue
        if PERSON in f.columns:
            out.append(f"{t}.{PERSON}: the tool uses this name itself; rename the column in the source")
        if chosen.column and chosen.column not in f.columns:
            out.append(f"{t}.{chosen.column}: there is no such column")
        if chosen.link == "through":
            parent = facts.tables.get(chosen.table or "")
            if parent is None or chosen.parent_column not in parent.columns:
                out.append(f"{t}: {chosen.table}.{chosen.parent_column}, which it refers to, does not exist")
            elif basis(links, t) != "people":
                out.append(f"{t}: {chosen.table}, which it goes through, does not lead to a person")
    return out


def _several(facts: PeopleFacts, table: str, column: str) -> list[tuple[str, str, str, float]]:
    """(table, key, column that repeats over it, share) wherever this key, or the column it refers
    to or that refers to it, is seen to be one of several that another column has."""
    same = {(table, column)}
    for ref in facts.tables[table].keys[column].refers_to if column in facts.tables[table].keys else ():
        same.add(tuple(ref.split(".", 1)))  # type: ignore[arg-type]
    for t, f in facts.tables.items():
        for c, k in f.keys.items():
            if any(f"{a}.{b}" in k.refers_to for a, b in list(same)) or (c == column and t != table):
                same.add((t, c))
    out = []
    for t, c in sorted(same, key=lambda x: (x != (table, column), x)):
        keys = facts.tables[t].keys
        found = keys[c].several_per if c in keys else {}
        # the column that most surely numbers people first
        out += [(t, c, per, found[per]) for per in sorted(
            found, key=lambda x: (not _PERSON_NAME.search(x), not keys[x].refers_to, -found[x]))]
    return out


def link_warnings(links: PeopleLinks, facts: PeopleFacts) -> list[LinkWarning]:
    """Signs that a chosen key does not number people, and tables where many rows lead to nobody."""
    out: list[LinkWarning] = []

    def warn(table: str, kind: Any, text: str, about: str = "") -> None:
        out.append(LinkWarning(table=table, kind=kind, text=text, about=about))

    proposed = links_by(facts)
    for t, chosen in links.tables.items():
        f = facts.tables.get(t)
        if chosen.link == "not_people" and f is not None:
            leads = ", ".join(sorted({
                *_numbers_people(f), *_same_name_as_a_person(facts, t, links),
                *(c for by in (proposed, links) for c, _ in _refers_to_people(f, by))}))
            if leads:
                warn(t, "leads_to_people",
                     f"{t} is set as not about people, but these columns seem to lead to a person: {leads}. Its rows would "
                     "be counted instead of people, so a value that one person has on several rows would be shown.", leads)
        if f is None or not chosen.column or chosen.column not in f.columns:
            continue
        k = f.keys.get(chosen.column)
        if chosen.link == "person":
            several = _several(facts, t, chosen.column)
            if several:
                where, key, per, share = several[0]
                warn(t, "several_per_person",
                     f"In {where}, {share:.0%} of the values of {per} have several values of {key}. If {per} identifies "
                     f"a person, {t}.{chosen.column} numbers cards or visits, and one person would be counted several "
                     "times." + (f" The same shows for {', '.join(others)}." if (others := sorted(
                         {f'{w}.{p}' for w, _, p, _ in several[1:]} - {f'{where}.{per}'})) else ""),
                     ", ".join(sorted({f"{w}.{x} by {p}" for w, x, p, _ in several})))
            elif k is not None and k.filled > 1 and k.distinct >= _NEARLY_UNIQUE * k.filled and (
                    _RECORD_NAME.search(chosen.column) or (
                        _RECORD_NAME.search(t) and not _PERSON_NAME.search(chosen.column))):
                warn(t, "one_per_row",
                     f"{t}.{chosen.column} is different on nearly every row, as the number of a visit or a form is. "
                     "If a person can have several rows here, each would be counted as another person.")
            elif k is None:
                warn(t, "not_examined",
                     f"The values of {t}.{chosen.column} do not look like numbers of people. Check that each person has "
                     "one value of their own.")
        missing = 1.0 - (k.filled / f.rows if k is not None and f.rows else 1.0)
        if chosen.link == "through" and k is not None:
            matched = k.refers_to.get(f"{chosen.table}.{chosen.parent_column}", 0.0)
            missing = 1.0 - (1.0 - missing) * matched
        if missing > _WITHOUT_PERSON:
            warn(t, "rows_without_person",
                 f"About {missing:.0%} of the rows of {t} lead to no person this way. They count for nobody, so more of "
                 "its values are withheld.")
    for t, f in facts.tables.items():
        odd = [x for x in (t, *f.columns) if looks_like_a_value(x)]
        n = len(odd)
        if n:
            warn(t, "names_like_values",
                 f"{n} name(s) of the table {t} or its columns read like data (a person's name, a date, a long number), "
                 "as when a file has no header line. Names are shown to the model and to viewers whatever is withheld: "
                 "correct the source, or accept this if they are true names.",
                 hashlib.sha256("\n".join(sorted(odd)).encode()).hexdigest()[:12])  # not the names: they may be data
    return out


# --------------------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------------------

HEADER = """\
# How each staged table leads to a person. Values are shown to the model and to viewers only when
# enough different people have them (privacy.min_cell_count), so check every line, then confirm:
#   omop-agent approve people --by NAME      (or the People page of the web app)
# link: person      column: the column that identifies the person
# link: through     column: refers to table.parent_column, a table that leads to the person
# link: not_people  the table does not describe people; its values are counted in rows
# link: undecided   none of the table's values are used
"""


def links_path(ws: Workspace) -> Path:
    return ws.root / PEOPLE_YAML


def load_links(at: Workspace | Path | str) -> PeopleLinks | None:
    """The links of a workspace (or of the folder of one that need not exist yet)."""
    path = links_path(at) if isinstance(at, Workspace) else Path(at) / PEOPLE_YAML
    if not path.exists():
        return None
    try:
        return PeopleLinks.model_validate(yaml.safe_load(path.read_text()) or {})
    except yaml.YAMLError as e:
        raise UnreadableFile(f"{PEOPLE_YAML} cannot be read: it is not valid YAML ({type(e).__name__})") from e
    except ValueError as e:
        raise UnreadableFile(f"{PEOPLE_YAML} cannot be read: {e}") from e


def save_links(ws: Workspace, links: PeopleLinks) -> Path:
    body = yaml.safe_dump(links.model_dump(mode="json", exclude_none=True), sort_keys=False, allow_unicode=True)
    return atomic_write_text(links_path(ws), HEADER + body)


def load_facts(ws: Workspace) -> PeopleFacts:
    path = ws.root / FACTS_JSON
    try:
        return PeopleFacts.model_validate_json(path.read_text()) if path.exists() else PeopleFacts()
    except ValueError as e:
        raise UnreadableFile(f"{FACTS_JSON} cannot be read ({type(e).__name__}). Copy the source again to write it: "
                         "`omop-agent profile --restage`") from e


def save_facts(ws: Workspace, facts: PeopleFacts) -> None:
    atomic_write_text(ws.root / FACTS_JSON, facts.model_dump_json(indent=1) + "\n")


def links_digest(links: PeopleLinks) -> str:
    """Kept with a profile, to see that it was made by the links as they are now."""
    return hashlib.sha256(links.model_dump_json().encode()).hexdigest()


def update_links(conn: psycopg.Connection, schema: str, ws: Workspace) -> PeopleLinks:
    """Write the statistics of the tables staged now, and the links: the owner's, with a proposal for
    each table they do not name and without the tables that are gone."""
    proposal, facts = propose_links(conn, schema)
    have = load_links(ws)
    if have is not None:
        proposal = PeopleLinks(tables={t: have.tables.get(t, p) for t, p in proposal.tables.items()})
    save_facts(ws, facts)
    save_links(ws, proposal)
    return proposal
