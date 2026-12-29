# 0015. A reviewed workspace for one institution, built in slices

Status: accepted, 2026-12-29.

## Context

A review of the product ([../product/README.md](../product/README.md)) found that the engine is worth
building on, that its verdict and its privacy limit could not be trusted, and that the people it is meant
for cannot start without a shell. It put three questions to the owner before any code was written.

## Decision

* **Direction.** omop-agent becomes a reviewed workspace for one institution. It is compared with an
  installed Data2Evidence before slice S3 starts, and the comparison may still change this.
* **First work.** Slices S1 (the privacy limit counts people) and S2 (a result you can believe) of the
  [roadmap](../product/roadmap.md) are approved, in that order. Later slices are not.
* **Repairs by the model become proposals** that a person accepts. S2 labels them and S3 makes the change.
  The demo keeps automatic repair.

## Consequences

* No real patient data is loaded before S1 and S2 are done.
* The comparison needs a person, a machine and a dataset that only the owner can name. S3 waits for it.
* Some projects that ran without stopping now stop to ask, and in S2 some builds that pass will fail.

## Alternatives

* Offer the engine to Data2Evidence and stop adding features. Less to maintain, but it gives up control of
  the product, and in a partial run their mapping step failed a whole table over one birth date.
* Keep a command-line tool for specialists. Cheapest, and it leaves out the people the product is for.
* Start with the visible features. Users would get a friendlier page whose results can still be wrong.
