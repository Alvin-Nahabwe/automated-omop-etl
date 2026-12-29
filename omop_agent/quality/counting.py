"""What the repair agent's ``count_records`` may answer: counts of records, decided by how many people
they are about.

The agent chooses the question, so a threshold on the answer is not enough: two answers that are
both large can differ by one person. The rules here are:

* people are counted by the links the owner of the data confirmed (``people.py``). In a CDM table they
  are counted only while every ``person_id`` of the spec reads a confirmed person column; other tables
  are refused, because a person could count as several there;
* a filter compares only with values that at least ``k`` people have. No patterns and no ranges: with
  those a value could be spelled out, or a date closed in on;
* a total is refused when fewer than ``k`` people match, when fewer than ``k`` are left out by one of its
  filters, and when fewer than ``k`` make the difference to an earlier answer. All of these, and a filter
  on a value fewer than ``k`` people have, get the same words, zero included, so a refusal says nothing;
* a group of such a size, or that leaves so few of its column's other values out, is not shown;
* counts are rounded to the nearest ten.

What remains: three or more rounded answers can still be combined, and a group that is missing says
that fewer than ``k`` people are in it or beside it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from psycopg import sql as pgsql

from ..db import qi
from ..models import ETLSpec, TableMapping, staged_table
from ..people import PERSON, PeopleLinks, basis, people_sql
from ..workspace import Workspace, atomic_write_text

HISTORY_JSON = "count_queries.json"
MAX_ANSWERS = 60  # answered counts per table, until the source is staged again
_PAIRS_PER_SCAN = 100
_MAX_PAIRS = 1000
ROUND_TO = 10
FILTER_OPS = ("=", "<>", "in", "not_in", "is_null", "not_null")

# (column, operator, values): one condition of a count. A group's own value is compared as text.
Condition = tuple[str, str, tuple[str, ...]]


def about(n: int) -> str:
    return f"about {max(ROUND_TO, ROUND_TO * ((n + ROUND_TO // 2) // ROUND_TO))}"


# ---- who the records are about -------------------------------------------------------------------

_PLAIN_COLUMN = re.compile(
    r'^\s*"?([A-Za-z_][\w$]*)"?\s*\.\s*(?:"([^"]+)"|([A-Za-z_][\w$]*))\s*(?:::\s*(?:text|varchar))?\s*$', re.I)


def _reads_the_person(tm: TableMapping, expression: str, links: PeopleLinks) -> bool:
    """Whether a ``person_id`` expression is one column, and the column confirmed as its table's person."""
    m = _PLAIN_COLUMN.match(expression)
    if not m:
        return False
    alias, column = m.group(1).lower(), m.group(2) or m.group(3)
    for a, table in [(tm.source.alias, tm.source.table), *((j.alias, j.table) for j in tm.joins)]:
        name = staged_table(table)
        if a.lower() == alias and name:
            chosen = links.tables.get(name)
            return chosen is not None and chosen.link == "person" and str(chosen.column).lower() == column.lower()
    return False


def cdm_people_issue(specs: Iterable[ETLSpec], links: PeopleLinks | None) -> str | None:
    """Why the persons of the CDM cannot be taken for the confirmed people (None: they can)."""
    if links is None:
        return "nobody has said how the source tables lead to a person"
    for spec in specs:
        if spec.custom_sql:
            return "the spec loads records with custom SQL, whose persons cannot be checked"
        for tm in spec.table_mappings:
            for fm in tm.fields:
                if fm.kind == "person_id" and not _reads_the_person(tm, fm.expression or "", links):
                    return (f"the person_id of the {tm.target_table} mapping does not read the column that was "
                            f"confirmed as the person of its source table")
    return None


def counted_from(logical: str, physical: str, table: str, columns: Iterable[str], links: PeopleLinks | None,
                 specs: Iterable[ETLSpec]) -> str:
    """The FROM item to count ``table`` by, with the column ``omop_person``. Raises ValueError with
    the reason where its people cannot be counted."""
    plain = f"{qi(physical)}.{qi(table)}"
    if logical == "src":
        how = basis(links, table)
        if how is None:
            raise ValueError("nobody has said how this table leads to a person, so its records cannot be counted "
                             "by people")
        if how == "people":
            return people_sql(physical, links, table)
        return f"(SELECT s.*, s.ctid::text AS {PERSON} FROM {plain} s)"
    if logical == "etl":  # the source_to_concept_map: its rows are codes
        return f"(SELECT s.*, s.ctid::text AS {PERSON} FROM {plain} s)"
    if "person_id" not in columns:
        raise ValueError("its records name no person, so they cannot be counted by people")
    reason = cdm_people_issue(specs, links)
    if reason:
        raise ValueError(f"{reason}, so its records cannot be counted by people")
    return f"(SELECT s.*, s.person_id::text AS {PERSON} FROM {plain} s)"


# ---- conditions ------------------------------------------------------------------------------------


def condition_sql(c: Condition, as_text: bool = False) -> tuple[pgsql.Composable, list[str]]:
    column, op, values = c
    ident: pgsql.Composable = pgsql.Identifier(column)
    if op in ("is_null", "not_null"):
        return pgsql.SQL("{} IS NULL" if op == "is_null" else "{} IS NOT NULL").format(ident), []
    if as_text:
        ident = pgsql.SQL("{}::text").format(ident)
    if op in ("in", "not_in"):
        marks = pgsql.SQL(", ").join([pgsql.Placeholder()] * len(values))
        return pgsql.SQL("{} {} ({})").format(ident, pgsql.SQL("IN" if op == "in" else "NOT IN"), marks), list(values)
    return pgsql.SQL("{} {} {}").format(ident, pgsql.SQL(op), pgsql.Placeholder()), [values[0]]


@dataclass(frozen=True)
class Cell:
    """One count that is, or was, answered: the filters of its question and the values of its group."""

    filters: tuple[Condition, ...] = ()
    group: tuple[Condition, ...] = ()
    people: int = 0

    def sql(self, without: Condition | None = None) -> tuple[pgsql.Composable, list[str]]:
        """The condition its records meet; or meet but for ``without``, which they do not."""
        parts, params = [], []
        for c, as_text in [(c, False) for c in self.filters] + [(c, True) for c in self.group]:
            sql, values = condition_sql(c, as_text)
            parts.append(pgsql.SQL("({}) IS NOT TRUE" if c is without else "({}) IS TRUE").format(sql))
            params += values
        return pgsql.SQL("({})").format(pgsql.SQL(" AND ").join(parts) if parts else pgsql.SQL("TRUE")), params

    def same(self, other: "Cell") -> bool:
        """Whether they count the same records by the same conditions, in any order."""
        return _plain(self.filters) == _plain(other.filters) and set(self.group) == set(other.group)

    def said(self, earlier: Iterable["Cell"]) -> bool:
        """Whether this answer was given before. After another build the same question can have another
        answer, and later ones are held to both."""
        return any(self.same(old) and self.people == old.people for old in earlier)

    def apart(self, other: "Cell") -> bool:
        """Whether they are groups of the same column with different values: no record is in both."""
        mine = {c[0]: c[1:] for c in self.group}
        return any(c[0] in mine and mine[c[0]] != c[1:] for c in other.group)


def _plain(filters: Iterable[Condition]) -> set[tuple]:
    return {(c, op, frozenset(values)) for c, op, values in filters}


def _signature(filters: Iterable[Condition], group_by: Iterable[str]) -> str:
    return json.dumps([sorted([c, op, sorted(values)] for c, op, values in filters), sorted(group_by)])


# ---- the counts --------------------------------------------------------------------------------------


@dataclass
class Counter:
    """Counts over one table. ``rows`` runs a query and gives its rows."""

    rows: Callable[[Any, list], list[dict]]
    source: str
    k: int
    earlier: list[Cell] = field(default_factory=list)

    def _from(self) -> pgsql.Composable:
        return pgsql.SQL("FROM " + self.source.replace("{", "{{").replace("}", "}}").replace("%", "%%") + " t").format()

    def rare_value(self, filters: Iterable[Condition]) -> bool:
        """Whether a filter compares with a value that fewer than ``k`` people have."""
        ones: list[Condition] = [(column, "=", (v,)) for column, op, values in filters if op not in ("is_null", "not_null")
                                 for v in dict.fromkeys(values)]
        if not ones:
            return False
        parts, params = [], []
        for c in ones:
            sql, values = condition_sql(c)
            parts.append(pgsql.SQL("COUNT(DISTINCT {p}) FILTER (WHERE {c})").format(p=pgsql.Identifier(PERSON), c=sql))
            params += values
        row = self.rows(pgsql.SQL("SELECT LEAST({}) AS p {}").format(pgsql.SQL(", ").join(parts), self._from()), params)[0]
        return int(row["p"]) < self.k

    def total(self, filters: tuple[Condition, ...]) -> tuple[int, int]:
        """(records, people) that meet the filters."""
        where, params = Cell(filters).sql()
        row = self.rows(pgsql.SQL("SELECT COUNT(*) AS n, COUNT(DISTINCT {}) AS p {} WHERE {}").format(
            pgsql.Identifier(PERSON), self._from(), where), params)[0]
        return int(row["n"]), int(row["p"])

    def groups(self, filters: tuple[Condition, ...], group_by: list[str], limit: int) -> tuple[list[tuple[Cell, int]], int, int]:
        """The largest groups of at least ``k`` people with their records, how many there are, and how
        many groups are smaller."""
        where, params = Cell(filters).sql()
        g = pgsql.SQL(", ").join(pgsql.SQL("{}::text").format(pgsql.Identifier(c)) for c in group_by)
        inner = pgsql.SQL("SELECT {g}, COUNT(*) AS n, COUNT(DISTINCT {p}) AS p {f} WHERE {w} GROUP BY {i}").format(
            g=pgsql.SQL(", ").join(pgsql.SQL("{}::text AS {}").format(pgsql.Identifier(c), pgsql.Identifier(f"g{i}"))
                                   for i, c in enumerate(group_by)),
            p=pgsql.Identifier(PERSON), f=self._from(), w=where, i=g)
        order = pgsql.SQL(", ").join(pgsql.SQL("{} NULLS LAST").format(pgsql.Identifier(f"g{i}")) for i in range(len(group_by)))
        rows = self.rows(pgsql.SQL(
            "SELECT s.*, COUNT(*) FILTER (WHERE p >= %s) OVER () AS shown, COUNT(*) FILTER (WHERE p < %s) OVER () AS small "
            "FROM ({}) s ORDER BY p < %s, n DESC, {} LIMIT %s").format(inner, order), [self.k, self.k, *params, self.k, limit])
        cells = []
        for r in rows:
            if int(r["p"]) < self.k:
                continue
            values = [r[f"g{i}"] for i in range(len(group_by))]
            group = tuple((c, "is_null", ()) if v is None else (c, "=", (str(v),)) for c, v in zip(group_by, values))
            cells.append((Cell(filters, group, int(r["p"])), int(r["n"])))
        return cells, int(rows[0]["shown"]) if rows else 0, int(rows[0]["small"]) if rows else 0

    def left_out(self, cells: list[Cell]) -> list[list[int]]:
        """For each cell, how many people have a record that only one of its conditions leaves out."""
        jobs = [(i, *cell.sql(without=c)) for i, cell in enumerate(cells) for c in (*cell.filters, *cell.group)]
        out: list[list[int]] = [[] for _ in cells]
        for (i, _, _), n in zip(jobs, self._people([(sql, params) for _, sql, params in jobs])):
            out[i].append(n)
        return out

    def differences(self, cells: list[Cell]) -> list[list[int]]:
        """For each cell, how many people make the difference to each earlier answer, where that can be
        fewer than ``k``: answers about ``k`` people more or less differ by at least as many."""
        jobs = []
        for i, cell in enumerate(cells):
            for old in self.earlier:
                if abs(cell.people - old.people) < self.k and not cell.apart(old) and not cell.same(old):
                    a, pa = cell.sql()
                    b, pb = old.sql()
                    jobs.append((i, pgsql.SQL("{} <> {}").format(a, b), pa + pb))
        out: list[list[int]] = [[] for _ in cells]
        for i, _, _ in jobs[_MAX_PAIRS:]:  # too many to look at: as if the difference were one person
            out[i].append(1)
        jobs = jobs[:_MAX_PAIRS]
        for (i, _, _), n in zip(jobs, self._people([(sql, params) for _, sql, params in jobs])):
            out[i].append(n)
        return out

    def _people(self, conditions: list[tuple[pgsql.Composable, list[str]]]) -> list[int]:
        """The people with a record that meets each condition."""
        out: list[int] = []
        for start in range(0, len(conditions), _PAIRS_PER_SCAN):
            part = conditions[start:start + _PAIRS_PER_SCAN]
            any_of = pgsql.SQL(", ").join(
                pgsql.SQL("bool_or({}) AS {}").format(sql, pgsql.Identifier(f"c{i}")) for i, (sql, _) in enumerate(part))
            counts = pgsql.SQL(", ").join(
                pgsql.SQL("COUNT(*) FILTER (WHERE {c}) AS {c}").format(c=pgsql.Identifier(f"c{i}")) for i in range(len(part)))
            row = self.rows(pgsql.SQL("SELECT {} FROM (SELECT {} {} WHERE {p} IS NOT NULL GROUP BY {p}) q").format(
                counts, any_of, self._from(), p=pgsql.Identifier(PERSON)), [v for _, params in part for v in params])[0]
            out += [int(row[f"c{i}"]) for i in range(len(part))]
        return out


# ---- the earlier answers -----------------------------------------------------------------------------


class History:
    """The counts answered since the source was staged, by table. Kept with the project (only the
    account that made it can read the file): a later round is held to what an earlier one was told."""

    def __init__(self, ws: Workspace | None, stamp: str) -> None:
        self.ws, self.path = ws, ws.root / HISTORY_JSON if ws is not None else None
        self.stamp, self.restarted = stamp, False
        self.tables: dict[str, list[dict]] = {}

    def _read(self) -> None:
        if self.path is None or not self.path.exists():
            return
        kept = json.loads(self.path.read_text(encoding="utf-8"))
        self.tables = kept["tables"] if kept["stamp"] == self.stamp else {}
        if kept["stamp"] != self.stamp and self.ws is not None and not self.restarted:
            self.restarted = True
            self.ws.audit("count_record_restarted", reason="the links to a person changed", tables=len(kept["tables"]))

    def answers(self, table: str) -> list[dict]:
        """Raises ValueError where the file cannot be read as the counts it should hold."""
        try:
            self._read()
            return self.tables.get(table, [])
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            raise ValueError(f"the record of the earlier counts ({HISTORY_JSON}) cannot be read ({type(e).__name__})") from e

    def cells(self, table: str) -> list[Cell]:
        def conditions(items: list) -> tuple[Condition, ...]:
            return tuple((c, op, tuple(values)) for c, op, values in items)

        return [Cell(conditions(a["filters"]), conditions(group), int(people))
                for a in self.answers(table) for group, people in a["cells"]]

    def asked(self, table: str, filters: Iterable[Condition], group_by: Iterable[str]) -> bool:
        return _signature(filters, group_by) in {a["asked"] for a in self.answers(table)}

    def add(self, table: str, filters: tuple[Condition, ...], group_by: list[str], cells: list[Cell]) -> None:
        self.tables.setdefault(table, []).append({
            "asked": _signature(filters, group_by), "filters": filters, "cells": [[c.group, c.people] for c in cells]})
        if self.path is not None:
            atomic_write_text(self.path, json.dumps({"stamp": self.stamp, "tables": self.tables}) + "\n", mode=0o600)
