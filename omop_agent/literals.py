"""An ETL spec without the source values that few people have.

A spec holds source values as SQL constants (``CASE x.dx WHEN 'B20' ...``), and a reviewer or a
hand edit can put any value there, or tell about it in a rationale. What a viewer, a shareable report
or the repair agent is given is the *masked* spec: a constant stays only if it is one of the listed
common values of the mapping's own tables, or says nothing about the data (a date template, a
separator, a concept id, the length in ``substr``); each other one is written ``'<withheld n>'``. Rationales, notes and SQL
comments are free text, so they are left out whole.

``Masks.restore_in`` puts the constants back in a mapping written from the masked spec.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .config import PrivacyConfig
from .models import CustomSQL, ETLSpec, FieldMapping, KeySpec, SourceProfile, TableMapping, staged_table
from .privacy import llm_view
from .sqlguard import _scan

_PLACEHOLDER = re.compile(r"<withheld (\d+)>")
_STAND_IN = re.compile(r"'<withheld (\d+)>'")
_NUMBER = re.compile(r"(?<![\w$.\"])(?:\d[\d_]*(?:\.[\d_]*)?(?:e[+-]?\d+)?\w*|\.\d+(?:e[+-]?\d+)?)", re.I)
_TEMPLATE = re.compile(r"(YYYY|YY|RR|MM|MON|MONTH|DD|DDD|DY|DAY|HH24|HH12|HH|MI|SS|MS|US|AM|PM|TZH|TZM|TZ|OF|T|FM|[\W_])+", re.I)
_TEMPLATE_OF = re.compile(r"(to_(date|timestamp|char|number)|(omop_)?try_(date|timestamp|timestamptz)(_once)?)", re.I)
_UNIT = re.compile(r"(century|decade|year|quarter|month|week|day|hour|minute|second|dow|isodow|doy|epoch)s?", re.I)
_UNIT_OF = ("date_trunc", "date_part")
_INTERVAL = re.compile(r"(\d{1,3} (year|month|week|day|hour|minute|second)s? ?)+", re.I)
_NO_DATA = re.compile(r"[\W_]*|[+-]?infinity|(2[1-9]\d\d|2099|[3-9]\d{3})-\d\d-\d\d", re.I)
_REGEX_PARTS = re.compile(r"\\[A-Za-z]|\[(?:\^?\]?(?:0-9|a-z|A-Z|\[:\w+:\]|\\[a-z]|[^\w\]]))+\]|\{[\d,]+\}")
# functions and types whose number arguments say how, not what
_SHAPING = frozenset("substr substring left right lpad rpad split_part round trunc repeat overlay to_char make_interval numeric "
                     "decimal varchar char character varying time timestamp timestamptz bit".split())
_TOKEN = re.compile(r'"(?:[^"]|"")*"|[\w$]+|::|[<>=!~*/+\-|&%^@#]+|\S')
_COMPARES = frozenset("= <> != < > <= >= ~ ~* !~ !~* like ilike".split())
_ENDS = frozenset(") , and or then else end when order asc desc nulls".split())


def _says_nothing(value: str) -> bool:
    """Whether a constant is about the form of a value and not one itself."""
    if _NO_DATA.fullmatch(value):
        return True
    return bool(re.search(r"[\[\\^$]", value)) and not re.search(r"[^\W_]", _REGEX_PARTS.sub("", value))


def _call(code: str, at: int) -> tuple[str, int, str]:
    """The word before the bracket that holds position ``at``, how many commas of that bracket come
    before it, and the bracket ('' for none). ``code`` is SQL with its strings and comments blanked."""
    depth = commas = 0
    for i in range(at - 1, -1, -1):
        c = code[i]
        if c in ")]":
            depth += 1
        elif c in "([":
            if depth == 0:
                word = re.search(r"([\w$]+|[)\]\"])\s*$", code[:i])
                return (word.group(1).lower() if word else ""), commas, c
            depth -= 1
        elif c == "," and depth == 0:
            commas += 1
    return "", 0, ""


def _shapes(code: str, start: int, end: int, concept: bool) -> bool:
    """Whether the number at ``start`` says how a value is made, or is a concept id, and so is no value
    of the source. ``concept``: the expression gives a concept id."""
    number, before, after = code[start:end], code[:start].rstrip(), code[end:].lstrip()
    if number in ("0", "1"):
        return True
    word, commas, bracket = _call(code, start)
    if re.search(r"concept_id\"?\s*(=|<>|!=|\bin\s*\((\s*\d+\s*,)*)$", before, re.I) or re.match(r"as\s+\"?\w*concept_id\b", after, re.I):
        return number.isdigit()
    if concept and number.isdigit() and (re.search(r"\b(then|else)$", before, re.I) or (word == "coalesce" and commas)):
        return True
    if not re.fullmatch(r"\d{1,3}|\d{1,3}\.\d+|\d{4}(\.\d+)?", number):
        return False
    short = re.fullmatch(r"\d{1,3}", number) is not None
    if short and bracket == "(" and word in _SHAPING and (commas or not re.search(r"[\w)\"']$", before)):
        return True
    if short and bracket == "[" and word != "array":
        return True
    if re.search(r"[\w)\"'\]]\s*[*/%]$", before) or re.match(r"[*/%]", after):  # a unit or a rate
        return True
    if short and (re.search(r"[\w)\"'\]]\s*[+-]$", before) or re.match(r"[+-]", after)):  # some days more or less
        return True
    return short and re.search(r"\blength\s*\([^()]*\)\s*(=|<>|!=|<=|>=|<|>)$", before, re.I) is not None


def common_values(profile: SourceProfile | None, privacy: PrivacyConfig) -> dict[str, frozenset[str]]:
    """The listed values of each staged table: those the profile text shows under ``privacy``."""
    if profile is None:
        return {}
    return {t.name.lower(): frozenset(v.value.strip().casefold() for c in t.columns for v in c.top_values)
            for t in llm_view(profile, privacy).tables}


def _staged(table: str) -> str | None:
    name = staged_table(table)
    return name.lower() if name else None


@dataclass
class Masks:
    """The constants withheld so far, and what stands for each."""

    common: dict[str, frozenset[str]]
    withheld: dict[str, int] = field(default_factory=dict)  # the constant as written in SQL -> its number

    def _stand_in(self, constant: str) -> str:
        return f"'<withheld {self.withheld.setdefault(constant, len(self.withheld) + 1)}>'"

    def sql(self, text: str, tables: Iterable[str], concept: bool = False) -> str:
        """``text`` with its rare constants masked and its comments left out. ``tables``: the staged tables
        it reads. ``concept``: it gives a concept id."""
        if concept and re.fullmatch(r"\s*'?\d+'?\s*(::\s*\w+\s*)?", text):
            return text
        listed = [self.common.get(t.lower(), frozenset()) for t in tables]
        segments, open_ended = _scan(text)
        code = _blanked(text, segments)
        out, at = [], 0
        for kind, start, end in segments:
            out.append(self._numbers(code, at, start, listed, concept))
            piece = text[start:end]
            if kind == "comment":
                piece = " "
            elif kind in ("string", "dollar") and not self._shown(piece, listed, code, start, end):
                piece = self._stand_in(piece)
            out.append(piece)
            at = end
        rest = text[at:]
        out.append(self._stand_in(rest) if open_ended and at < len(text) and re.search(r"['$/\"]", rest)
                   else self._numbers(code, at, len(text), listed, concept))
        return "".join(out)

    def _numbers(self, code: str, start: int, end: int, listed: list[frozenset[str]], concept: bool) -> str:
        """``code[start:end]``, which holds no string, with the numbers masked that could be a value."""
        out = []
        for m in _NUMBER.finditer(code, start, end):
            common = any(m.group() in values for values in listed) and _call(code, m.start())[0] not in ("make_date", "make_timestamp")
            out += [code[start:m.start()], m.group() if common or _shapes(code, *m.span(), concept) else self._stand_in(m.group())]
            start = m.end()
        return "".join([*out, code[start:end]])

    def _shown(self, literal: str, listed: list[frozenset[str]], code: str, start: int, end: int) -> bool:
        value = literal[literal.index("'") + 1:-1].replace("''", "'") if "'" in literal else literal.strip("$")
        if _says_nothing(value):
            return True
        word, commas, _ = _call(code, start)
        if (commas and _TEMPLATE_OF.fullmatch(word) and _TEMPLATE.fullmatch(value)) or (
                not commas and word in _UNIT_OF and _UNIT.fullmatch(value)):
            return True
        if _INTERVAL.fullmatch(value) and (re.search(r"\binterval\s*$", code[:start], re.I)
                                           or re.match(r"\s*::\s*interval\b", code[end:], re.I)):
            return True
        plain = value.strip().casefold()
        part = plain.strip("%")
        return any(plain in values or (part != plain and part and any(part in v for v in values)) for values in listed)

    def restore(self, text: str) -> str:
        """``text`` with every stand-in replaced by the constant it stands for. Raises ValueError for one
        that stands for nothing, or is used as a part of another string."""
        known = {f"'<withheld {n}>'": constant for constant, n in self.withheld.items()}
        out = _STAND_IN.sub(lambda m: known.get(m.group(), m.group()), text)
        if m := _PLACEHOLDER.search(out):
            raise ValueError(f"{m.group()} stands for no constant here: write '<withheld n>' as it is shown, quotes "
                             "included, as a whole constant")
        return out

    def restore_in(self, tm: TableMapping, specs: Iterable[ETLSpec]) -> TableMapping:
        """``tm``, written from the masked ``specs``, with the constants put back. A stand-in is taken only
        in a comparison that those specs make with it, or in an expression that is one of theirs unchanged:
        elsewhere its constant could be loaded into a column, or compared with guesses, and so be read.
        Raises ValueError."""
        kept: set[tuple] = set()
        for shown in specs:
            for old in shown.table_mappings:
                names = _tables_of(old)
                for slot, sql in _parts(old):
                    kept.add((old.target_table.lower(), slot, tuple(_tokens(sql, names))))
                    kept |= {(n, c) for n, c in _uses(sql, names) if c is not None}
        names = _tables_of(tm)
        for slot, sql in _parts(tm):
            if (tm.target_table.lower(), slot, tuple(_tokens(sql, names))) in kept:
                continue
            for n, comparison in _uses(sql, names):
                if (n, comparison) not in kept and n in self.withheld.values():
                    raise ValueError(f"'<withheld {n}>' may stand only in a comparison it was shown in (the same column, "
                                     "operator and table), or in an expression that you leave as it is")
        return map_sql(tm, lambda text, _: self.restore(text))

    def loads_a_stand_in(self, expression: str | None) -> bool:
        """Whether a masked expression uses a constant other than to compare a value with it."""
        return any(c is None for _, c in _uses(expression or "", {}))

    def hide(self, text: str) -> str:
        """``text`` (a message, or SQL compiled from the spec) with the constants withheld so far masked."""
        number = {c: n for c, n in self.withheld.items() if _NUMBER.fullmatch(c)}
        for constant, n in sorted(self.withheld.items(), key=lambda x: -len(x[0])):
            if constant not in number:
                text = text.replace(constant, f"'<withheld {n}>'")
        if not number:
            return text
        sql = re.search(r"\b(select|where|case)\b", text, re.I) is not None

        def one(m: re.Match) -> str:
            n = number.get(m.group().rstrip("."))
            if n is None or (len(m.group()) < 3 and not sql) or (sql and _shapes(text, *m.span(), False)):
                return m.group()
            return f"'<withheld {n}>'" + m.group()[len(m.group().rstrip(".")):]

        return re.sub(rf"{_STAND_IN.pattern}|{_NUMBER.pattern}", lambda m: m.group() if m.group()[0] == "'" else one(m), text,
                      flags=re.I)


def _blanked(text: str, segments: list[tuple[str, int, int]]) -> str:
    """``text``, as long as it was, with quotes in place of its strings, spaces in place of its comments and
    no bracket or comma in its quoted names."""
    out, at = [], 0
    for kind, start, end in segments:
        out += [text[at:start], re.sub(r"[()\[\],]", "_", text[start:end]) if kind == "name"
                else (" " if kind == "comment" else "'") * (end - start)]
        at = end
    return "".join([*out, text[at:]])


def _tables_of(tm: TableMapping) -> dict[str, str]:
    return {x.alias.lower(): "".join(x.table.split()).lower() for x in [tm.source, *tm.joins] if x.alias}


def _parts(tm: TableMapping) -> list[tuple[str, str]]:
    """Each piece of SQL of ``tm``, and where it stands."""
    parts = [("where", tm.where), ("dedup_order", tm.dedup_order), *((f"join {j.table.lower()}", j.on) for j in tm.joins),
             *((f"field {f.target_field.lower()}", f.expression) for f in tm.fields)]
    return [(slot, sql) for slot, sql in parts if sql]


def _tokens(sql: str, tables: dict[str, str]) -> list[str]:
    """The words and signs of ``sql``, with each alias replaced by its table."""
    segments, _ = _scan(sql)
    out, at = [], 0
    for kind, start, end in [*segments, ("end", len(sql), len(sql))]:
        out += [t if t[0] == '"' else t.lower() for t in _TOKEN.findall(sql[at:start])]
        if kind not in ("comment", "end"):
            out.append(sql[start:end])
        at = end
    return [f"<{tables[t]}>" if t in tables and out[i + 1:i + 2] == ["."] else t for i, t in enumerate(out)]


def _uses(sql: str, tables: dict[str, str]) -> list[tuple[int, tuple | None]]:
    """Each stand-in of ``sql`` with the comparison it is in: (what is compared, how, what follows the
    constant). None where it is anything else."""
    tokens = _tokens(sql, tables)
    return [(int(m.group(1)), _comparison(tokens, i)) for i, t in enumerate(tokens) for m in _STAND_IN.finditer(t)]


def _back(tokens: list[str], i: int, stop: Callable[[str], bool]) -> int:
    """The first position of the operand that ends before ``i``: back to a token that ``stop``s, or to the
    bracket that holds it."""
    depth = 0
    while i > 0:
        t = tokens[i - 1]
        if depth == 0 and (t in "([" or stop(t)):
            break
        depth += (t in (")", "]")) - (t in ("(", "["))
        i -= 1
    return i


def _comparison(tokens: list[str], i: int) -> tuple | None:
    end = i + 1
    while end < len(tokens) and tokens[end] not in _ENDS:
        end += 1
    tail = tuple(tokens[i + 1:end])
    if any(t in "([" or t in _COMPARES for t in tail):
        return None

    def operand(stop_at: int) -> tuple:
        start = _back(tokens, stop_at, lambda t: t in _ENDS or t in ("not", "case", "where", "on", "select") or t in _COMPARES)
        return tuple(tokens[start:stop_at])

    before = tokens[i - 1] if i else ""
    if before in _COMPARES:
        at = i - 1 - (tokens[i - 2] == "not" if i > 1 else 0)
        how = tuple(tokens[at:i])
        left = operand(at)
    elif before == "when":
        depth, at = 0, i - 1
        first = at
        while at >= 0 and not (tokens[at] == "case" and depth == 0):
            depth += (tokens[at] == "end") - (tokens[at] == "case")
            first = at if tokens[at] == "when" and depth == 0 else first
            at -= 1
        left, how = tuple(tokens[at + 1:first]) if at >= 0 else (), ("case",)
    else:
        start = _back(tokens, i, lambda t: False)
        word = tokens[start - 2] if start > 1 else ""
        if word == "in" and before in ("(", ","):
            at = start - 2 - (tokens[start - 3] == "not" if start > 2 else 0)
            how, left = tuple(tokens[at:start - 1]), operand(at)
        elif word == "nullif" and before == ",":
            left, how = tuple(tokens[start:i - 1]), ("nullif",)
        else:
            return None
    # with no column on the other side the answer is about the constant alone
    if not any(t == "." for t in left):
        return None
    return left, how, tail


def map_sql(tm: TableMapping, change: Callable[[str, bool], str]) -> TableMapping:
    """``tm`` with ``change(sql, whether it gives a concept id)`` made to each piece of SQL in it."""
    return tm.model_copy(update={
        "joins": [j.model_copy(update={"on": change(j.on, False)}) for j in tm.joins],
        "where": change(tm.where, False) if tm.where else tm.where,
        "dedup_order": change(tm.dedup_order, False) if tm.dedup_order else tm.dedup_order,
        "fields": [f.model_copy(update={"expression": change(f.expression, f.target_field.endswith("_concept_id"))})
                   if f.expression else f for f in tm.fields]})


def mask_mapping(tm: TableMapping, masks: Masks) -> TableMapping:
    tables = [t for t in (_staged(x) for x in [tm.source.table, *(j.table for j in tm.joins)]) if t]
    if tm.target_table.lower() == "cdm_source" and all(f.kind in ("constant", "null", "column") for f in tm.fields):
        # its constants name the database and its release; only a column or expression reads rows
        out = tm
    else:
        out = map_sql(tm, lambda sql, concept: masks.sql(sql, tables, concept))

    def bare(f: FieldMapping) -> FieldMapping:
        return f.model_copy(update={"rationale": ""})

    return out.model_copy(update={"rationale": "", "fields": [bare(f) for f in out.fields]})


def mask_spec(spec: ETLSpec, masks: Masks) -> ETLSpec:
    """``spec`` as it may be shown: rare constants masked, free text left out."""

    def key(k: KeySpec) -> KeySpec:
        return k.model_copy(update={"expression": masks.sql(k.expression, [_staged(k.table) or ""])})

    def custom(c: CustomSQL) -> CustomSQL:
        read = [t for t in masks.common if re.search(rf"(?<!\w){re.escape(t)}(?!\w)", c.sql, re.I)]
        return c.model_copy(update={"sql": masks.sql(c.sql, read), "rationale": ""})

    return spec.model_copy(update={
        "person_key": key(spec.person_key), "visit_key": key(spec.visit_key) if spec.visit_key else None,
        "table_mappings": [mask_mapping(tm, masks) for tm in spec.table_mappings],
        "custom_sql": [custom(c) for c in spec.custom_sql], "assumptions": [], "open_questions": []})
