# 0010. The repair agent's edits are counted once, after its run

Status: accepted, 2026-12-14. Replaces the rule under which each edit was
dry-run, and answered, while the agent ran.

## Context

The repair agent edits the spec through tools. Whether an edit drops records has to be counted
against patient data. When the count's outcome was the answer to the edit, a model could learn
about individual records by trying edits.

## Decision

* **No answer to an edit depends on a record while the agent runs.** The edit tools answer from the
  spec, the database catalog and the model's own input. `count_records` answers with counts above
  the small-cell threshold, a refusal, or one fixed error text.
* **The counts run once, after the agent run.** If they refuse one edit, every edit of the round is
  dropped, and the next round is told only that, in one fixed sentence. A count that fails, or a
  changed table that no longer compiles or plans, ends the repair loop.
* **Fewer than `privacy.min_cell_count` affected records count as none**, as `count_records` shows
  them.
* **Undo and stop.** A repair after which any CDM table loads fewer rows than the build before it is
  undone, the loop ends, and the model gets no further prompt.
* **One rule classifies database errors** (`pii_reads.about_the_sql`). An error about the SQL is the
  edit's fault and keeps the check's answer. A statement timeout ends the repair loop. Any other
  database error stops the run. The model is told about neither of the last two.

## Consequences

* An accepted edit can still be dropped with its round. Its answer says whether it is counted, so a
  model can put a counted edit in a round of its own.
* An edit that drops fewer than `min_cell_count` records is applied, and the build counts what it
  drops.
* A repair that rightly loads fewer rows (fewer duplicates, a code mapped to fewer concepts) is
  undone too, and left to a person.
* Rows are counted as loaded per mapping, before routing by domain, so a moved record is not a loss.

## Alternatives

Telling the model which table failed to compile or plan, and letting it go on, was not chosen:
ending the loop keeps that outcome from reaching the model.
