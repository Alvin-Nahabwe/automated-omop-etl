# 0014. Viewers and shared reports see no text that can quote a record

Status: accepted, 2026-12-10. Extended 2026-12-15 (model errors, unapplied
repair edits).

## Context

The web app has three roles, and the report has a copy meant to be shared. A run's free text can
quote a source value: a database error and its `DETAIL`, a log line, a design check's message, a
reviewer's note, or a rare code or term.

## Decision

* **2026-12-10.** Viewers are outside the circle that sees record values. They see what the
  shareable report shows: a status and a fixed sentence in place of a message or log, design checks
  without their messages, rare terms withheld with counts as `<k`, no notes, and the shareable
  report in place of the full one. The routes decide what a page receives, not the templates. A
  field added to an activity later stays hidden from viewers until it is listed.
* **2026-12-15, model errors.** The shareable report shows a model error by its type and a fixed
  sentence, never its message, which comes from the model server. A failed stage records whether a
  model error failed it.
* **2026-12-15, repair edits.** An edit that was not applied is shown to viewers, and in the
  shareable report, without its expression and rationale.

## Consequences

* An account that needs the details needs the `reviewer` role, which also lets it approve. A role
  that may read errors but not approve does not exist; adding one would change the role model.
* `work/` keeps the full text. Only what is shown is narrowed.
* A stage error recorded by a version that did not mark model errors is left out of the shareable
  report.
* Totals and data-quality counts in the shareable report are exact, so a small count can often be
  worked out from them.
