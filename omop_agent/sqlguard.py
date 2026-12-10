"""Static safety checks for SQL fragments written by the LLM (spec expressions, joins, filters).

Spec SQL is executed by the build, so a fragment must stay a single expression over the staged
source and vocabulary: no statement separators, no access to server files, other databases or
session settings, no catalog snooping (a catalog schema, or any pg_ relation or function, which
the search_path reaches without one), no function that runs SQL given as text, and no calls of the
build's own helper functions (``{etl}.omop_*``, which count the values the build could not load as
written). A quoted name
("set_config", "pg_catalog") is checked as the name it is, and a Unicode-escaped one (U&"...") is
refused. This complements (it does not replace) running the build under a least-privilege role
(``target.etl_role``).
"""

from __future__ import annotations

import re

# Literals ('...', E'...', $tag$...$tag$), quoted identifiers ("...") and comments are read by
# one scanner (_scan) and left out before the checks below read the text, so a column called
# "comment" or a string containing ';' is not a problem. The scanner follows PostgreSQL's lexer
# (src/backend/parser/scan.l) with standard_conforming_strings on, which is the default and is
# pinned for spec SQL by etl.session:
# - block comments nest, and a line comment ends at a line break or a carriage return;
# - a backslash escapes only inside E'...', and the E must start a token: in name'\' it ends the
#   type name and the string is a plain one;
# - any non-ASCII character can be part of a name or of a dollar-quote tag, and a '$' inside a name
#   does not open a dollar quote;
# - a string followed by white space with a line break in it, then another string, continues as
#   one string with the escapes of the first.
# A name is read whole, so neither an E nor a '$' inside one (xE'..', 0x1E'..', a$b$) starts a
# string or a dollar quote. A digit directly followed by letters (1E'..') is an error to PostgreSQL.
_NAME = re.compile(r"[A-Za-z_\x80-\U0010ffff][A-Za-z0-9_$\x80-\U0010ffff]*")
_LINE_END = re.compile(r"[\n\r]")
_DOLLAR_OPEN = re.compile(r"\$(?:[A-Za-z_\x80-\U0010ffff][A-Za-z0-9_\x80-\U0010ffff]*)?\$")
# Any text shaped like a dollar-quote delimiter, wherever it is: fragment_issues refuses them all.
_DOLLAR_QUOTE = re.compile(r"\$[A-Za-z0-9_\x80-\U0010ffff]*\$")
_CONTINUED = re.compile(r"[ \t\f\v]*(?:--[^\n\r]*)?[\n\r](?:[ \t\n\r\f\v]+|--[^\n\r]*[\n\r])*'")
_DENIED_FUNCTIONS = re.compile(
    r"(?<![.\w])(pg_read_file|pg_read_binary_file|pg_ls_\w+|pg_stat_file|lo_import|lo_export|lo_get|lo_put|"
    r"dblink\w*|query_to_xml\w*|table_to_xml\w*|schema_to_xml\w*|database_to_xml\w*|cursor_to_xml\w*|"
    r"query_to_xmlschema|pg_sleep\w*|set_config|pg_terminate_backend|pg_cancel_backend|pg_reload_conf|"
    r"pg_rotate_logfile|pg_promote|pg_switch_wal|pg_create_\w+|pg_drop_\w+|pg_advisory\w*|txid_\w+|"
    r"current_setting|pg_file_\w+|pg_logdir_ls|copy|execute|do|"
    # these run SQL given to them as text, which no check here sees
    r"ts_stat|ts_rewrite|"
    # state outside the row being loaded: sequences, large objects, index maintenance, the random seed
    r"nextval|setval|currval|lastval|setseed|lo_\w+|loread|lowrite|brin_\w+|gin_clean_pending_list)\s*\(",
    re.I,
)
# The build's own helper functions in the ETL schema ({etl}.omop_count, omop_drop, ...): they keep
# the counts of values the build could not load as written, which spec SQL must not change.
_INTERNAL_FUNCTIONS = re.compile(r"(?<![\w$])(omop_\w+)\s*\(", re.I)
# Catalog schemas (also when quoted, and also after a database name: db.pg_catalog.x), and
# statement keywords that can never appear in a single expression. A word right after a '.' that
# no other '.' follows is a column (alias.update), not a keyword or a schema.
_DENIED_SCHEMAS = re.compile(
    r"(?:(?<![.\w])|(?<=\.)(?=\w+\s*\.))(pg_catalog|information_schema|pg_temp\w*|pg_toast)\b", re.I
)
# The catalog's relations and functions are on every search_path without their schema (pg_stats
# holds sample values of every table, pg_stat_activity other sessions' statements): no pg_ name is
# allowed. After a '.' it is a column (alias.pg_x).
_CATALOG_NAMES = re.compile(r"(?<![.\w$])(pg_\w+)", re.I)
_DENIED_WORDS = re.compile(
    r"(?<![.\w])(insert|update|delete|truncate|drop|alter|create|grant|revoke|copy|vacuum)\b",
    re.I,
)
# The U& prefix of a Unicode-escaped identifier or string (U&"\006Fmop_count"), whose escapes can
# spell any name: such names are refused rather than decoded.
_UNICODE_PREFIX = re.compile(r"(?:^|[^\w$])U&$", re.I)


def _string_end(sql: str, i: int, escapes: bool) -> int | None:
    """The index after the quote that closes the string opened at ``sql[i]``, or None."""
    j, n = i + 1, len(sql)
    while j < n:
        if escapes and sql[j] == "\\":
            j += 2
        elif sql[j] == "'":
            if sql[j + 1:j + 2] != "'":
                return j + 1
            j += 2
        else:
            j += 1
    return None


def _scan(sql: str) -> tuple[list[tuple[str, int, int]], str | None]:
    """The comments, strings, quoted names and dollar quotes of ``sql`` as (kind, start, end), in
    order, and why ``sql`` cannot be read on its own (None when it can). A fragment is checked on
    its own and joined with other text to run, so a comment, string or quoted name left open would
    carry into that text, and a string continued on another line reads differently from its parts.
    Scanning stops where something is left open; the rest is read as code. One pass, in time
    proportional to the length of ``sql``."""
    segments: list[tuple[str, int, int]] = []
    continued = False
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if sql.startswith("--", i):
            line_end = _LINE_END.search(sql, i)
            end = line_end.start() if line_end else n
            segments.append(("comment", i, end))
            i = end
        elif sql.startswith("/*", i):
            depth, j = 1, i + 2
            while depth and j < n:
                if sql.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif sql.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            if depth:
                return segments, "leaves a comment open"
            segments.append(("comment", i, j))
            i = j
        elif c == "'" or (c in "Ee" and sql.startswith("'", i + 1)):
            # an E that the main loop reaches starts a token: one inside a name was read with it
            escapes = c != "'"
            j = i + 1 if escapes else i
            while True:
                end = _string_end(sql, j, escapes)
                if end is None:
                    return segments, "leaves a string open"
                if not (more := _CONTINUED.match(sql, end)):
                    break
                continued, j = True, more.end() - 1
            segments.append(("string", i, end))
            i = end
        elif c == '"':
            j = i + 1
            while (close := sql.find('"', j)) >= 0 and sql.startswith('""', close):
                j = close + 2
            if close < 0:
                return segments, "leaves a quoted name open"
            segments.append(("name", i, close + 1))
            i = close + 1
        elif c == "$" and (tag := _DOLLAR_OPEN.match(sql, i)):
            close = sql.find(tag.group(0), tag.end())
            if close < 0:
                return segments, "leaves a dollar quote open"
            segments.append(("dollar", i, close + len(tag.group(0))))
            i = close + len(tag.group(0))
        elif word := _NAME.match(sql, i):
            i = word.end()
        else:
            i += 1
    return segments, ("continues a string on another line" if continued else None)


def _replace_segments(sql: str, segments: list[tuple[str, int, int]], names: str) -> str:
    """``sql`` with its strings, comments and dollar quotes blanked, and its quoted names blanked
    (``names="blank"``), unquoted ("unquote") or kept as written ("keep")."""
    parts, at = [], 0
    for kind, start, end in segments:
        parts.append(sql[at:start])
        if kind == "name" and names == "unquote":
            parts.append(sql[start + 1:end - 1].replace('""', '"'))
        elif kind == "name" and names == "keep":
            parts.append(sql[start:end])
        else:
            parts.append(" ")
        at = end
    parts.append(sql[at:])
    return "".join(parts)


def blank_quoted(sql: str) -> str | None:
    """``sql`` with its strings, comments, quoted names and dollar quotes replaced by as many
    spaces, so offsets in it are offsets in ``sql``; None when one is left open or a string is
    continued on another line (the text cannot be read on its own)."""
    segments, problem = _scan(sql)
    if problem:
        return None
    chars = list(sql)
    for _, start, end in segments:
        chars[start:end] = " " * (end - start)
    return "".join(chars)


def strip_literals(sql: str) -> str:
    """``sql`` without its strings, comments and quoted names."""
    return _replace_segments(sql, _scan(sql)[0], "blank")


def strip_values(sql: str) -> str:
    """``sql`` without its strings and comments, its quoted names kept as written ("First Name")."""
    return _replace_segments(sql, _scan(sql)[0], "keep")


def code_text(sql: str) -> str:
    """``sql`` as it runs: without strings and comments, quoted names unquoted, so a quoted name
    ("pg_catalog"."set_config"(...)) is seen as the schema or function it names."""
    return _replace_segments(sql, _scan(sql)[0], "unquote")


def _unicode_escapes(sql: str, segments: list[tuple[str, int, int]]) -> bool:
    return any(
        kind in ("string", "name") and _UNICODE_PREFIX.search(sql[max(0, start - 3) : start])
        for kind, start, _ in segments
    )


def fragment_issues(fragment: str | None) -> list[str]:
    """Problems that make an LLM-written SQL fragment unsafe to execute (empty when fine)."""
    if not fragment:
        return []
    segments, left_open = _scan(fragment)
    bare = _replace_segments(fragment, segments, "blank")
    calls = _replace_segments(fragment, segments, "unquote")
    issues = []
    if ";" in bare:
        issues.append("contains ';' (only a single expression is allowed)")
    if left_open is not None:
        issues.append(f"is not complete on its own: it {left_open}")
    for pattern, text, template in (
        (_DENIED_FUNCTIONS, calls, "calls a function that is not allowed in ETL SQL: {}()"),
        (_INTERNAL_FUNCTIONS, calls, "calls an internal function of the build, which ETL SQL may not call: {}()"),
        (_DENIED_SCHEMAS, calls, "uses a keyword or schema that is not allowed in ETL SQL: {}"),
        (_CATALOG_NAMES, calls, "uses a server catalog name, which ETL SQL may not use (a source column named pg_... needs its table alias): {}"),
        (_DENIED_WORDS, bare, "uses a keyword or schema that is not allowed in ETL SQL: {}"),
    ):
        seen: set[str] = set()
        for m in pattern.finditer(text):
            if m.group(1).lower() not in seen:
                seen.add(m.group(1).lower())
                issues.append(template.format(m.group(1)))
    if "$" in fragment and _DOLLAR_QUOTE.search(fragment):
        issues.append("dollar-quoted strings are not allowed")
    if _unicode_escapes(fragment, segments):
        issues.append("Unicode-escaped names and strings (U&\"...\", U&'...') are not allowed")
    return issues
