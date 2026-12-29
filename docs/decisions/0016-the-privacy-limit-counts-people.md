# 0016. The privacy limit counts people, by links that a person confirms

Status: accepted, 2026-12-29.

## Context

`privacy.min_cell_count` counted rows. In a table of visits, one patient's rows repeat their name, birth
date and diagnosis, so a value that only they have could pass the limit. No rule in code can tell which
column numbers people: a card number, a visit number and a patient number look alike.

## Decision

* **Only reviewers and operators see a source value that few people have.** The limit covers prompts, tool
  results, pages a viewer sees and the shareable report, and it covers the numbers and texts written into
  the design. Rows are counted only for a table that someone said does not describe people.
* **A person confirms how each table leads to a person,** before the source is profiled and in every mode.
  The tool proposes the links and warns when a column looks like the number of a card or a visit. `--yes`
  and an on-premises model do not skip it, because every later rule rests on it. Only the demo, which
  generates its own data, confirms for itself.
* **What was not counted is withheld.** That applies to an undecided table, a file from an older version and
  a count that could not be made. Rows are never counted in place of people.
* **Some values are withheld however common they are**: dates of birth, and values that read like a name or
  a long identity number.
* **Approval covers the model server's address.** The confirmation and the privacy review lapse when it
  changes. Codes that the review did not show are reviewed before they are sent.
* **The repair agent's counts** are refused when they are about few people or differ by few people from
  the same count without one filter or from an earlier answer about the same table. The rest are rounded.
* **A new project shares no mapping memory** until its owner turns that on.

## Consequences

* Every existing project stops once for the confirmation, scheduled runs with `--yes` included.
* A wrong confirmation defeats the rule. The warnings and the wording of the page are the only guard.
* The model sees fewer values. On the demo it lost 96 dates of 308 listed values, each held by fewer than
  five people, and 16 more common dates took places they left. The mappings and check results stayed the
  same. A small local model (Qwen3-4B) chose the same concepts for the demo's 28 open codes as it had before
  the change: the recorded one for 23.
* The repair agent learns less: a count about nobody, or one that leaves nobody out, is refused like a count
  about one to four people (`KI-150` in [../known-issues.md](../known-issues.md)).
* Profiling takes longer, because people are counted for every value of every column
  ([../architecture.md](../architecture.md#measured-performance)).
* Small counts can still be worked out by combining several answers, or from exact totals of rows
  ([../limitations.md](../limitations.md#privacy)).

## Alternatives

* **Find the person column by rule.** Wrong for card and visit numbers, and nobody would know.
* **Treat a table without a confirmed link as rows.** Fails open in the case the rule is for.
* **Add noise to counts.** It closes the remaining gaps and makes counts harder to use for diagnosing a
  build. Left for a site that needs it.

This widens [0009](0009-sharing-remembered-descriptions.md) (people instead of rows, and the links and
address in the fingerprint) and [0014](0014-what-viewers-and-shared-reports-show.md) (viewers no longer see
the text of the privacy review, and the design is shown with its constants withheld). It changes one point of
[0002](0002-on-premises-is-declared.md): declaring a server on premises still skips the privacy review, but
the declaration is now part of what a named person confirms.
