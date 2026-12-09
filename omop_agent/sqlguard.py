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

# Literals ('...', E'...', $tag$...$tag$), quoted identifiers ("...") and comments are removed
# before scanning, so a column called "comment" or a string containing ';' is not a problem. They
# are lexed as PostgreSQL does with standard_conforming_strings on (the default, and pinned for
# spec SQL by etl.session): a backslash escapes only inside E'...', so '\' is a whole string.
# The E must start a token: in name'\' it ends the type name and the string is a plain one. Any
# non-ASCII character can be part of a name or a dollar-quote tag, and a line comment ends at a
# carriage return as well as a newline.
_TAG_CHAR = "A-Za-z0-9_\x80-\U0010ffff"
_NAME_CHAR = _TAG_CHAR + "$"
_STRIP = re.compile(
    rf"(?P<dollar>\$(?P<tag>[{_TAG_CHAR}]*)\$.*?\$(?P=tag)\$)"
    rf"|(?<![{_NAME_CHAR}])[Ee]'(?:[^'\\]|\\.|'')*'"
    r"|'(?:[^']|'')*'"
    r'|"(?:[^"]|"")*"'
    r"|--[^\n\r]*"
    r"|/\*.*?\*/",
    re.S,
)
# A dollar quote opens with $tag$, the tag possibly empty.
_DOLLAR_QUOTE = re.compile(rf"\$[{_TAG_CHAR}]*\$")
# Two strings with only white space and line comments between them, a line break among it, are one
# string to PostgreSQL, read with the escapes of the first.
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
_QUOTED_NAME = re.compile(r'"((?:[^"]|"")*)"')
# The U& prefix of a Unicode-escaped identifier or string (U&"\006Fmop_count"), whose escapes can
# spell any name: such names are refused rather than decoded.
_UNICODE_PREFIX = re.compile(r"(?:^|[^\w$])U&$", re.I)


def _incomplete(sql: str) -> str | None:
    """Why ``sql`` cannot be read on its own, or None when it can. A fragment is checked on its own
    and joined with other text to run, so a comment, string or quoted name left open would carry
    into that text, and a string continued on another line reads differently from its parts. Read
    with PostgreSQL's rules for comments (block comments nest; a line comment ends at a line break
    or carriage return), strings (a backslash escapes only inside E'...') and names. Dollar quotes
    are not followed here: fragment_issues refuses them."""
    i, n = 0, len(sql)
    while i < n:
        two = sql[i:i + 2]
        if two == "--":
            end = min((e for e in (sql.find("\n", i), sql.find("\r", i)) if e >= 0), default=n)
            i = end + 1
        elif two == "/*":
            depth, i = 1, i + 2
            while depth and i < n:
                if sql.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif sql.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
            if depth:
                return "leaves a comment open"
        elif sql[i] in "'\"":
            quote = sql[i]
            escapes = quote == "'" and i > 0 and sql[i - 1] in "Ee" and (i < 2 or not re.match(f"[{_NAME_CHAR}]", sql[i - 2]))
            i += 1
            while True:
                if i >= n:
                    return "leaves a string open" if quote == "'" else "leaves a quoted name open"
                if escapes and sql[i] == "\\":
                    i += 2
                elif sql[i] == quote:
                    if sql[i + 1:i + 2] == quote:
                        i += 2
                    else:
                        i += 1
                        if quote == "'" and _CONTINUED.match(sql, i):
                            return "continues a string on another line"
                        break
                else:
                    i += 1
        else:
            i += 1
    return None


def strip_literals(sql: str) -> str:
    return _STRIP.sub(" ", sql)


def code_text(sql: str) -> str:
    """``sql`` as it runs: without string literals and comments, with quoted identifiers unquoted."""
    return _unquote_names(sql)


def _unquote_names(sql: str) -> str:
    """``sql`` with string literals and comments removed and quoted identifiers unquoted, so a
    quoted name ("pg_catalog"."set_config"(...)) is seen as the schema or function it names."""
    kept = _STRIP.sub(lambda m: m.group(0) if m.group(0).startswith('"') else " ", sql)
    return _QUOTED_NAME.sub(lambda m: m.group(1).replace('""', '"'), kept)


def _unicode_escapes(sql: str) -> bool:
    return any(
        m.group(0)[0] in "'\"" and _UNICODE_PREFIX.search(sql[max(0, m.start() - 3) : m.start()])
        for m in _STRIP.finditer(sql)
    )


def fragment_issues(fragment: str | None) -> list[str]:
    """Problems that make an LLM-written SQL fragment unsafe to execute (empty when fine)."""
    if not fragment:
        return []
    bare = strip_literals(fragment)
    calls = _unquote_names(fragment)
    issues = []
    if ";" in bare:
        issues.append("contains ';' (only a single expression is allowed)")
    if (left_open := _incomplete(fragment)) is not None:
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
    if _unicode_escapes(fragment):
        issues.append("Unicode-escaped names and strings (U&\"...\", U&'...') are not allowed")
    return issues
