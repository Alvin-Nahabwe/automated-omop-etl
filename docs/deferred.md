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
| 2 | 2026-12-08 | The single-stage command `omop-agent map` on a spec with validator errors still fails with a raw `ValueError` traceback from `collect_terms` (`omop_agent/vocab/mapper.py`, "could not read source codes"). `run`, `run --yes`, `demo` and web runs stop at the design gate first (`omop_agent/design/gate.py`, `Pipeline._design_check`). | Stage commands skip the design gate by design (`_pipeline` mode `stage` in `omop_agent/cli.py`); validating the spec in `map_vocabulary` or catching the error in the `map` command widens the design-gate change into the mapping stage, which its brief excluded. Reproduced: `map_vocabulary()` on a spec whose measurement WHERE is `r.test = 1` raised `ValueError: measurement.measurement_concept_id: could not read source codes: operator does not exist: text = integer`. | Whoever next changes `Pipeline.map_vocabulary` or the `map` command, or a decision that stage commands validate the spec they read. | Open |
| 3 | 2026-12-08 | `omop-agent build` prints a `SpecInvalid` message as rich markup without escaping it (`console.print(f"[red]{e}[/]")` in the `build` command, `omop_agent/cli.py`), so a validator message holding text such as `[/x]` raises `rich.errors.MarkupError`, and the build ends in a traceback instead of the error list. `run`, `design`, `demo` and `approve` escape it. | Found while making the design gate's messages safe; the `build` command is outside that change. Checked: `Console().print('[red]bad [/x] close[/]')` raised `MarkupError: closing tag '[/x]' at position 9 doesn't match any open tag`. | The next change to the `build` command, or a build that ends in a `MarkupError`. | Open |
