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
| 3 | 2026-12-08 | `work/llm_calls/` (every prompt and answer, verbatim) is written with the process umask: under the usual 022 the folder is 0755 and the files 0644, readable by every account on the server. The design answer journal added beside it (`work/llm_answers/`) is 0700/0600. | Found while matching the journal's modes to `llm_calls` (`LLMClient._log_call` in `omop_agent/llm/base.py` uses `mkdir` and `write_text`; a test run showed `drwxr-xr-x` and `-rw-r--r--`). Tightening it changes what other accounts and the web app's user can read on existing installs, which is outside the retry/resume task. | The next change to `omop_agent/llm/base.py` or to the workspace's file modes, or a deployment where the work folder is not owned by a single service account. | Open |
| 4 | 2026-12-08 | The report's LLM summary (`omop_agent/report/inspection.py`) counts the `llm_call` audit events only, so a design that resumed shows fewer design calls than its spec drew on; the reused answers are visible only as `llm_answer_reused` events in `audit.jsonl`. | Not needed for resuming; the report's LLM table was not part of the task. | A reviewer asks where a resumed design's answers came from, or the next change to the report's LLM section. | Open |
