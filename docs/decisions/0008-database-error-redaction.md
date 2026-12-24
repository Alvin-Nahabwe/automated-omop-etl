# 0008. Database errors sent to a model are withheld when in doubt

Status: accepted, 2026-12-10

## Context

The designing model and the repair agent need to see why their SQL failed. A PostgreSQL error can
quote a record value, in quotes or bare, and the message arrives as one string in which a value may
itself contain `DETAIL:` or `HINT:`. Errors from the R checks arrive through a Java driver, with
labels in the JVM's language and long messages cut by R.

## Decision

`redact_error` (`omop_agent/quality/repair.py`) keeps a part of an error only when it is known to
be safe:

* Quoted text is kept only when it is a real name: a CDM or ETL table or field, a profiled source
  table or column, or a schema. Words the model wrote itself (an alias, a filter value) do not
  count, because an error that echoed one would confirm a guess at a record value.
* Everything from the first `DETAIL:` on is withheld. A hint is kept only when its start can be
  trusted.
* Numbers and hex outside quoted names are withheld, because PostgreSQL prints some values bare.
* Text that was cut is marked with "…" and redacted as cut text, because a cut can drop the quote
  that closes a value.

## Consequences

* Errors are less specific. A hint naming `v.visit_date` comes back withheld, because `v` is an
  alias, and limits such as a `varchar` length no longer reach the model.
* On a server whose `lc_messages` is not English, everything from the first translated quotation
  mark on is withheld.
* The full error stays in the run's own files.
* The summary of a failed R run can stop before the last error. `dqd/rscript.log` has all of it.
* A summary that an older version stored on one line can lose part of its message in the shareable
  report.
