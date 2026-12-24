# 0003. A design with errors does not pass its review gate

Status: accepted, 2026-12-08

## Context

In a live run a design had an `EXPLAIN` error, passed the design gate under `run --yes`, and
failed later in the mapping stage with a traceback. The build already refused such a spec, so
nothing wrong was loaded, but the run stopped far from the cause.

## Decision

Before the design gate asks anyone, it validates `etl_spec.yaml` as it is on disk, against the
database (`check_design`, `omop_agent/design/gate.py`). A spec with an error does not pass,
whoever the approver is: `--yes`, a recorded approval or the terminal.

The check fails closed. A spec that does not load, a database that cannot be reached, a lock wait
that times out, any exception from the validator, and a check the validator could not run all
block. Other warnings do not.

`omop-agent approve design` and the web app's approve button run the same check, and hold the
run's lock while they check and record.

## Consequences

* Approving a design needs the project's database, and is refused while a run of the project is in
  progress.
* A spec that changes while the reviewer is asked is checked and put to them again, three rounds at
  most.
* The approval digest did not change, so earlier approvals stay valid.
* The build still validates the spec again, with its own rule. See
  [../known-issues.md](../known-issues.md#review-gates-and-runs).

## Alternatives

Reading the stored `design_issues.json` was rejected, because a hand edit of the spec leaves it
stale.
