# 0006. PostgreSQL decides what spec SQL reads and calls

Status: accepted, 2026-12-09. Extended 2026-12-10 (filters, dedup orders, joins) and 2026-12-14
(which columns may link).

## Context

A model writes SQL expressions into the ETL spec. No value they load into the CDM may read a direct
identifier, and no part of them may reach outside the project. Reading the SQL text for
`alias.column` finds the ordinary case, but SQL has other ways to name a column, and repeated
reviews kept finding one more.

## Decision

The text checks stay as the first filter (`omop_agent/sqlguard.py`, `privacy.pii_references`).
After them the database decides (`omop_agent/pii_reads.py`): the expressions are put in a temporary
view, inside a transaction that is always rolled back, and the check reads from the catalogs which
columns, tables, functions and types the stored query uses. Nothing is executed and no record is
read.

* **2026-12-09, loaded values.** A value loaded into a CDM field may not read a direct identifier,
  nor the copies of source keys the id maps hold.
* **2026-12-09, scope.** All of a mapping's SQL may use only the project's own schemas, and only
  functions that act on the row: PostgreSQL's own (less the ones that read other tables, sessions,
  the catalogs or the server), those of `pg_trgm`, and the build's helpers. The check runs as
  `target.etl_role`, as the build does.
* **2026-12-10, record selection.** A mapping's filter, dedup order and join conditions may not
  read a direct identifier either, because they decide which records load, and what a model is told
  about a build depends on that. The one exception is a link: `a.x = b.y` between flagged columns
  of two staged source tables.
* **2026-12-14, links.** Which columns may link is judged by the identifiers the privacy review
  lists (`privacy.link_columns`), in every caller. The repair agent's name rules and the model's
  labels widen what counts as reading an identifier, never what counts as a link. The list counts
  whether or not the review has been approved: a run that skips the review with `--yes` would
  otherwise link nothing.

The check fails closed. What it cannot see through is refused, and a canary query on every call
detects a PostgreSQL release that stores queries differently. Tests generated from `pg_proc` fail
when a release adds a function that nobody has judged.

## Consequences

* The scope check runs before anything plans the same SQL, because `EXPLAIN` evaluates some
  functions, and its errors can go back to a model.
* The connection needs the right to create temporary objects, which PostgreSQL grants to every role
  by default.
* A function a site created is refused, as is a staging table the profile does not describe.
* A spec that filters on an identifier is refused. The remedy is to stage the result of the test as
  a column of its own and filter on that.
* The check trusts the roles that own the helper functions and the extension, as the build does.
* Projects in one database are kept apart by this check, not by database privileges. See
  [../known-issues.md](../known-issues.md#database-roles-and-identifiers).

## Alternatives

* A stricter text scan: it did not converge.
* A database role per project, so that privileges keep projects apart: not built, because it needs a
  one-time step at every existing install.
* An allow-list of expression forms: it would refuse much of what designs need. For keys, which need
  little, that is the rule chosen ([0007](0007-key-grammar.md)).
