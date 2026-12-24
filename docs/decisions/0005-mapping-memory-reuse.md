# 0005. Remembered mappings are reused within one source vocabulary and stay unchecked

Status: accepted, 2026-12-08. Replaces the earlier default, which reused a mapping across source
vocabularies and approved it automatically.

## Context

The mapping memory keeps what reviewers approved, for every project on a server. The same words
mean different things in different source vocabularies ("1", or a code system's own "Potassium"),
so a lookup that ignores the vocabulary carries an approval across meanings. And a person approved
the concept for a term in another project, not for this one.

## Decision

* **Reuse** needs the same normalised description and the same source vocabulary id. The argument
  is required, so a caller cannot leave it out. The reused mapping is UNCHECKED unless
  `mapping.memory_auto_approve` is true (default false).
* **Retrieval** stays across vocabularies: concepts of similar remembered terms join the candidates
  the model weighs. A concept that only the memory supports (the term's own search scores it below
  0.85, or does not find it) is UNCHECKED too.

## Consequences

* By default nothing recalled from the memory is approved without strong lexical support of its
  own, whether by reuse or through the model.
* UNCHECKED mappings are still loaded while `mapping.use_unchecked_in_etl` is true, and the report
  flags them.
* A project's own remembered rows are treated like any other, so after `--remap` they are confirmed
  again.
* The source vocabulary id is a label the design gave the field, not a code system. See
  [../known-issues.md](../known-issues.md#mapping-memory).
