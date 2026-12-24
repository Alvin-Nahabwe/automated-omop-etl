# 0007. Person and visit keys are written in a small grammar

Status: accepted, 2026-12-10

## Context

The build joins each person or visit key to an id map, and fills the map only with keys that are
not NULL. A key that tests a value therefore selects records, as a filter would, and a key is the
one place where a mapping may read a direct identifier.

## Decision

A key is written only from column references, standard text literals, `||`, `COALESCE` and casts to
`text` or `varchar`. This covers the spec's `person_key` and `visit_key` and every field of kind
`person_id` or `visit_id` (`key_grammar_issue`, `omop_agent/design/validate.py`).

Every name must be a column of a staged source table, and a key must be NULL wherever every column
it reads is NULL. A literal fallback (`COALESCE(x.id, 'UNKNOWN')`) would give every record without
the column one shared key, and merge people into one, so it is refused, inside `||` too.

## Consequences

* `CASE`, `NULLIF`, comparisons, subqueries and every function are refused, including the harmless
  `upper` and `trim`: the rule lists what is allowed.
* A placeholder key such as `NA` is staged as NULL through `source.na_values`. A key that needs any
  other normalising is added to the source extract as a column.

## Alternatives

* A key that must equal the spec's key: it refuses most of the 16 key fields of the HDSS test spec (a
  second source of people, `COALESCE` fallbacks, prefixed admission numbers).
* Refusing only tests inside keys: a list of what is refused, which a new construct passes.
