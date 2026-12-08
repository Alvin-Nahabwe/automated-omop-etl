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
| 2 | 2026-12-08 | The web app does not show `on_premises_warnings` (`omop_agent/privacy_review.py`): a declared `llm.on_premises: true` with a public host or an Ollama `:cloud`/`-cloud` model name is flagged in the pipeline log (which the web app's job log shows), `omop-agent status` and `llm-check`, but not on the project or Privacy page. The page does say how to declare the setting when it is missing. | Scope: the change that made `on_premises` a declaration covered the gate, the CLI and the hint; showing the doubts on the web pages is a template change for its own review. The warnings are advisory and never change the gate. | A site reports a declaration it later found wrong, or the next change to `omop_agent/web/templates/privacy.html.j2` or `project.html.j2`. | Open |
| 3 | 2026-12-08 | `omop-agent llm-check` (`omop_agent/cli.py`, `llm_check`) prints `llm.base_url` in full, so a URL written with a user and password (`https://user:pass@host/v1`) shows them on the terminal. The new `on_premises` warnings name the host only. | Already there before the `on_premises` change, and outside its scope; the key itself (`OMOP_AGENT_LLM_API_KEY`) goes only into the request header (`openai_compatible.py`), not into this output. | The next change to `llm_check`, or any change that logs or stores `base_url`. | Open |
