# Deferred register

Work this project has consciously not done yet: deferrals, parked decisions, accepted risks, known
bugs, and skills a rule called for that were not run. The rules for this file are in `CLAUDE.md`,
section B6. In short:

- A row is added in the same commit that creates the deferral, with why and a concrete pick-up
  trigger. "Later" is not a trigger.
- A row opened because something could not be done cites the attempt: the command and its output,
  or the source read.
- Rows are closed, never deleted. Closing a row cites the commit and states what was verified live.

Product limits that users should know about are in the README, under "Limitations and roadmap".

| # | Opened | What is not done | Why | Pick-up trigger | Status |
|---|---|---|---|---|---|
| 1 | 2026-11-24 | Four names that `CLAUDE.md` gives a job to are not run in cloud sessions: the skills `ecc:security-review` (B2, B7.1), `ecc:docker-patterns` (B2) and `modern-web-guidance:modern-web-guidance` (B2), and the agent `pr-review-toolkit:silent-failure-hunter` (B2). Their jobs are still owed and are done as `CLAUDE.md` C1 says: a checklist derived in writing in the brief, an agent's job given to a fresh agent. | None of the four is in the skill list or the agent types offered to the Claude Code cloud session that installed `CLAUDE.md` on 2026-11-24. That list has `rigor-loop` and `what-if-oracle` only under the `anthropic-skills:` prefix. | The `ecc`, `pr-review-toolkit` or `modern-web-guidance` plugin appears in a session's skill list; or `CLAUDE.md` is changed to name an equivalent that does resolve. Check at every phase exit (`CLAUDE.md` C6, "Confirm every skill name this file uses still resolves"). | Open |
| 2 | 2026-12-08 | Not done with the mapping-memory reuse change: reuse (`_VocabMapper._reuse`, `omop_agent/vocab/mapper.py`) still runs before the small-cell check in `run`, so a term seen fewer than `privacy.min_cell_count` times can take a remembered concept (now UNCHECKED, not sent to the LLM, so no cell reaches a prompt); the privacy flags of the memory itself and the near-miss similarity score (`MappingMemory.similar`) were left as they are. | Out of the task's scope (cross-vocabulary reuse and the approval default); the reuse path sends nothing to the LLM, so the ordering is not a leak. | A change to the memory's privacy handling, or a report of a wrong near-miss candidate. | Open |
| 3 | 2026-12-08 | The source vocabulary id that the mapping memory matches on (`MappingMemory.same`, `omop_agent/vocab/memory.py`) is a per-project label the design gave the field (for example `SRC_DRUG`), not a code-system identity: cross-project reuse needs identical labels, and one label used for different code systems in two projects still matches. | Fixing it needs a code-system identity the spec does not carry; the retrieval design under review may replace this matching. Reuse stays UNCHECKED by default, which limits the harm of a false match. | A site reports missed or wrong cross-project reuse, or the retrieval design under review is approved. | Open |
| 4 | 2026-12-08 | On `--remap`, a project's own reviewed mappings come back UNCHECKED and must be confirmed again (reuse treats the project's own remembered rows like any other); keeping them would need `--remap` to read the reviewed decisions in `decisions.json`, a change to what `--remap` means. | Not decided: it changes the meaning of `--remap`; reading the shared memory instead can be stale (a rejection made in the web app is not in it). | A site reports re-review burden after `--remap`, or `--remap`'s behaviour is next changed. | Open |
