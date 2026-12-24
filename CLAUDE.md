# Operating instructions for AI coding sessions

These rules are for AI agents working in this repository. The project itself (setup, tests, layout,
sensitive code, conventions) is described for every contributor in `CONTRIBUTING.md`, which this
line loads:

@CONTRIBUTING.md

## Project facts

Rules below refer to these by name.

| Name used below | Value for this project |
|---|---|
| **Project** | `omop-agent`: an AI agent that automates the OHDSI ETL pipeline, converting patient-level source data into the OMOP CDM v5.4 on PostgreSQL. It handles health data. |
| **Deferred register** | `docs/known-issues.md`, for defects, accepted risks and parked decisions about the software. Records about how a session worked go in the pull request description (B6). |
| **Decision records** | `docs/decisions/` |
| **Test database** | PostgreSQL 16 with `pg_trgm`, reached through `OMOP_AGENT_TEST_DB_URL` (`CONTRIBUTING.md`, "Setting up"; in a cloud session, the Debian commands). With the variable unset the PostgreSQL tests are skipped, and a skipped test is not a passed one. |
| **Narrowest checks** | One test: `pytest -q tests/test_core.py::test_expand_env`; one file: `pytest -q tests/test_eras.py`. The project configures no linter and no type checker; do not report either as run. |
| **Full suite** | `pytest -q` with `OMOP_AGENT_TEST_DB_URL` set, then the offline demo (`CONTRIBUTING.md`, "Checking a change"). The only expected skip is the slow scale test. |
| **Live verification** | The offline demo for the pipeline, the build, the quality gate and the report; a browser session for the web app; the CI job steps for the Docker bundle and the R image. A page that answers shows the app started, not that a change works: sign in and drive the changed page at the role the change concerns. A live model run needs a model server and is not routine. |
| **Expensive-to-reverse choices** | `CONTRIBUTING.md`, "What installed sites depend on". |
| **Access-gating surfaces** | `CONTRIBUTING.md`, "Who may see or change what". That list was written by hand and may be incomplete (B3): a change that decides who may see or change something, or what leaves the server, is on a gating surface whether or not it is listed. |

Shell variables do not carry from one tool call to the next: run the setup and the check in one call, or
repeat the `export` and the `WORK=` line. Start the web app in the background (`omop-agent serve ... &`)
and wait for `curl -fsS http://127.0.0.1:8765/healthz` to print `ok`. Two sessions on one database overwrite each other's demo
unless each passes its own `--schema-prefix`.

---

# Part A: how the session is run

## A1. How work is organised: one session by default; lanes only when asked

- **By default the main session does the work** and stays the single controller. It may dispatch a
  subagent where the work needs one: an independent review (always required), a scoped build that
  runs while the session does something else, or a read across many files whose conclusion is all
  that is needed. Subagents are authorised for those without asking each time.
- **Lanes, a coordinator and multi-agent workflows run only when the user asks for them** in that
  piece of work's request. The `dispatch-rules` skill says how to run them.
- **True either way:** every change gets an independent review before it counts as done, and the
  Full suite runs on what is merged. A helper agent's output is pulled from a file, not awaited
  (`dispatch-rules` skill).

## A2. Models for dispatched work

The main-loop model is the user's setting; leave it. Name the model on every dispatch, because an
omitted model falls to the agent definition's or the session's. This section and the
`dispatch-rules` skill, which has the full rules, win over any other skill's model advice.

| Model | Work |
|---|---|
| Haiku | read-only lookups, one narrow question each; check the answer before relying on it |
| Sonnet | well-scoped tasks, bugs whose cause is known, unit tests, documents, routine reviews |
| Opus | work that needs judgment, bugs whose cause is unknown, every review that is not routine |
| Fable | a second opinion, work that Opus is stuck on, and the coordination and four kinds of building the skill names |

Before any dispatch, load the `dispatch-rules` skill: effort levels, the test for a routine review,
what a brief must carry, and where stuck work goes. It and `plan-checks` are files in this
repository: if either does not resolve as a skill, read `.claude/skills/<name>/SKILL.md`.

**Session suggestions.** Suggest only, in one line, before an expensive multi-turn loop; the
switch is the user's.

- A routine, well-scoped edit or lookup on Fable, or on Opus at high effort or above:
  `/effort low` or `/model sonnet`.
- A multi-file feature: Plan mode, or `/model opusplan`.
- The session itself stuck: `/effort high` first, then a stronger model.
- A model switch discards the prompt cache: suggest it right after `/clear` or `/compact`, not
  mid-session on a large warm cache.

## A3. Verifying a change versus re-reading a file

Edit and Write fail loudly, so do not re-read a file to confirm a write landed. Do run the command
or drive the app before claiming that anything works (C5).

## A4. Token and context hygiene

This lowers no bar set elsewhere: the evidence rules and the reviews stand.

- **Read surgically.** Go to the symbol or line range before the whole file. Never pull large
  logs, lockfiles, build artifacts or raw CSV/JSON into context; query them with `jq`, `grep`,
  `python3`, `head` or `tail`. Here that covers the demo's `work/` files, `dq_results.json`,
  `audit.jsonl`, the vocabulary fixtures and `docs/architecture.md`.
- **Prefer a CLI to an MCP server** where both exist (`gh`, `git`), except where a rule or the
  session names the tool.
- **Narrowest check while working.** After an edit, run the narrowest relevant test and report its
  output; do not repeat a check nothing has invalidated, and do not restyle working code unasked.
  C5, the independent review and the Full suite on what is merged are unchanged.
- **Isolate noisy work.** Log triage, dependency audits and searches whose output would crowd the
  main context can go to a subagent. A search that a few commands will settle stays inline.
- **Stay scoped.** When a multi-file change is ambiguous, give a short plan or ask before editing.

## Compact Instructions

When compacting this conversation (auto-compact or `/compact`), preserve:

1. The active task's goal, acceptance criteria and unresolved blockers.
2. Exact paths modified, key symbol and API signatures, and decisions made.
3. The latest failing test or compiler output and the exact verification commands to re-run.

Drop raw exploration logs, superseded diffs and verbose tool output.

---

# Part B: operating rules, organised by moment

## B0. How to use Part B

**These rules are organised by moment, not by topic.** The question is never "am I violating
something?", which requires holding the whole document in mind. The question is **"which
checkpoint am I at, and what fires here?"** Go to that section and do what it says.

> **An obligation that names no observable trigger will not fire. Adding emphasis does not change
> this.** If you cannot say what event makes a rule fire, it is a wish, not a rule.

Maintaining these rules:

1. Any amendment states which checkpoint it binds to. One that binds to none is rejected.
2. Before adding anything, check whether an existing principle already covers it.
3. Prefer converting a rule into a script, hook or test over restating it. Mechanism beats prose.
4. Record the incident that prompted a new rule, in the same commit that adds the rule.

## B1. Checkpoints

| # | Checkpoint | Fires when |
|---|---|---|
| **C1** | Task start | You begin any non-trivial task |
| **C2** | Before dispatch | You are about to hand work to a subagent |
| **C3** | Mid-execution | One of the B2 conditions occurs, not on a schedule |
| **C4** | On receiving work | A subagent reports, or you finish a chunk yourself |
| **C5** | Before claiming done | You are about to say complete, passing, working or fixed |
| **C6** | Phase exit | A plan or phase is finished, a branch is ready to merge, or work on the default branch is about to be pushed |
| **C7** | Before committing | You are about to run `git commit` |

### C1. Task start

- Scan the session's skill list and invoke the fitting skills **before** executing. The always-on
  tier applies by default, each skill at its own moment: `superpowers:brainstorming` here,
  before feature or behaviour work (not when executing an approved plan; its design notes stay out
  of the repository, like the plans `CONTRIBUTING.md` excludes, so do not commit them to
  `docs/superpowers/specs/`); `superpowers:test-driven-development` before implementation code;
  `superpowers:systematic-debugging` at its B2 trigger; `code-review` at C4;
  `superpowers:verification-before-completion` at C5; `security-review` at C6. Skills for a
  particular area of work apply when the task enters that area.
- If the work is executing a written plan, read the plan.
- **Work touching an Access-gating surface or data access gets the preventive security pass here**,
  before code exists (B7.1), whatever an orchestration skill reports.
- **A skill or agent this file names that does not resolve in the session's list fails silently.**
  A name may resolve under another prefix; use the form the session lists. When one is missing
  altogether, say so and report it to the controller, who corrects the name where an equivalent
  resolves. Where none does, the job the rule gives it is still owed: a checklist is derived in
  writing in the brief, and an agent's job goes to a fresh agent briefed with it, never to the
  agent that wrote the code. The miss is reported in the pull request description.
- **A process or orchestration skill never discharges the always-on tier.** Skills that decide how
  work is sequenced and reviewed supply no domain expertise, and their reviews check a diff
  against a brief after code exists. Symptom to catch: "the review loop already covers this."
- State the task's **single responsibility and what is explicitly not its job**, and **what it
  interacts with, including layers it does not call directly** (B3).
- Do **not** try to predict your mid-task triggers. C3 replaces prediction with observation.

### C2. Before dispatch

Load the `dispatch-rules` skill and follow it. The dispatch must carry the process, not just the
task.

### C3. Mid-execution

The conditions in B2. Binds the controller and every subagent.

### C4. On receiving work

- `git status --porcelain --untracked-files=all`. Untracked residue is a finding: a reviewer
  handed `git diff` never sees an untracked file.
- Verify the claims yourself; a report is a set of assertions (B5).
- **Apply the `code-review` lens, then the `simplify` lens to what you are keeping.** A
  spec-compliance verdict ("does this diff match its brief?") discharges neither. The discharge is
  a separate, explicit verdict per lens, from the controller invoking the skills or from a
  dispatched reviewer applying both by direct analysis. A lens that finds nothing says so plainly.
- Assess **reach** (B3): what does this change affect beyond the files it edited?
- Security here is the preventive pass (B7.1), not the diff scan. The diff scan is at C6.

### C5. Before claiming done

- **Live end-to-end verification is the definition of done**: observed working by the project's
  Live verification method, not merely building or passing tests. State plainly what was and was
  not verified live. If one way of running it fails, try another before concluding none is
  available.
- Run the verification command **in this message**. A previous run is not evidence about the
  current state.
- **A test run counts only with the Test database reachable.** Report the skip count and what was
  skipped; "all passed" over skipped PostgreSQL tests is a false claim.
- Never declare work sound if a mandated process was bypassed. Say what was skipped.

### C6. Phase exit

- Run `security-review` over the **whole branch diff**. The skill diffs against `origin/HEAD`,
  which a fresh clone may lack: check with `git rev-parse --abbrev-ref origin/HEAD` and set it
  with `git remote set-head origin -a`. Per task it re-reviews reviewed code at compounding cost;
  the per-task security work is the preventive pass (B7.1).
- Review the Deferred register in full. No phase exits with an open entry targeted at that phase
  unless it is re-targeted with justification.
- List in the pull request description which skills and agents named in this file ran and which did
  not, for every session on the branch. Take it from the transcripts (JSONL under
  `~/.claude/projects/`), not from recollection, and say so where an earlier session's transcript is
  unavailable. Confirm every skill name this file uses still resolves.
- When the branch is ready to merge, `superpowers:finishing-a-development-branch`.

### C7. Before committing

- **Check the branch.** On `main` or `master`, implementation work is not committed without the
  user's explicit consent; offer a branch or worktree first.
- **Read the message as someone who was not present.** It describes the change, not the doing of
  the change.
- **Qualify every identifier on first use**: which file, which register, which plan.
- **Every load-bearing claim carries a file and line, or a command and its output.**
- **Never cite a path under a gitignored directory.** If the evidence matters, commit it somewhere
  it survives.
- Session narrative (what was run, reviewed, audited or skipped) goes to the pull request description or
  a workspace outside the repository, never into a committed file.

## B2. Mid-execution triggers

Each is an observable condition, not a prediction. When one occurs, stop and do the action before
continuing. This applies to subagents exactly as it applies to the controller.

| When you notice… | Stop and… |
|---|---|
| You are about to work around something that failed | Investigate it first (B5): `superpowers:systematic-debugging`. One failed attempt is where investigating starts, not where it concludes. |
| You are about to write error handling, a fallback or a default value that could hide a failure or let something through | Dispatch `pr-review-toolkit:silent-failure-hunter` (an agent, not a skill). Tell it that `logForDebugging`, `logError`, `logEvent`, Sentry, Statsig and `constants/errorIds.ts`, which its definition mentions, do not exist here. It is aimed at the silent fail-open shape. |
| The same failure survives two distinct fixes, a cause stays unknown after two tested hypotheses, or a review is undecided after two distinct checks | You are stuck. A subagent stops and reports. The controller, also when working inline, follows "Stuck work moves up" in the `dispatch-rules` skill. |
| You are about to write or say *cannot*, *too costly*, *not applicable*, *unsupported* | Treat it as a factual claim needing evidence (B5). |
| You are touching a file the brief did not name | Ask whether this is still the task's scope. If it is scope creep, stop. If the brief was wrong, say so. |
| An assumption in the brief turns out to be false | Report it. Do not silently correct and continue; the brief's author needs to know. |
| You are about to write anything on an Access-gating surface | `ecc:security-review` applies now, not at the end. It is a checklist: derive this task's obligations and put them in the brief (B7.1). |
| You reach one of the Expensive-to-reverse choices | `what-if-oracle:what-if-oracle`. Mandatory at these forks. |
| The change is reaching further than the task described | Assess reach (B3) and report the divergence. |
| You are about to reuse a previously derived conclusion | Re-derive it, or state that you are reusing it and why that is valid now (B5). |
| You have just produced an enumeration that will be treated as complete: a file list, a test matrix, a task sequence, a set of proof obligations | Run the decomposition steps in the `plan-checks` skill before going further. Do not skip it because the list feels thorough; that feeling is the failure mode. |
| You have finished a design artifact (a spec, a decision record, a plan, a decomposition) and are about to show it to the user | Dispatch a **fresh agent that did not write it**, on Opus, briefed to attack the decomposition ("what is missing, and what lens would reveal it?"), not to review the content. Self-review does not catch this class. |
| You are about to hand over anything another person or agent will act on without re-deriving it: a plan, a brief, a list of commands, a runbook | The five hand-over checks in the `plan-checks` skill. |
| You are about to record an obligation as discharged, in a report, a commit message, a coverage map or the removal of a register entry | State the obligation's **property** in your own words. State what the test actually **causes to happen**. Ask whether the second entails the first: could the property be violated by another mechanism while this test still passes? If yes, name the gap; do not close it. |
| You are editing an environment file, a container or deployment config, a provisioning script, or any secret-bearing config (here: `deploy/`, `Dockerfile`, `Dockerfile.r`, `.github/workflows/`, any `omop_agent.yaml`) | `ecc:security-review` (secrets); for `deploy/compose.yaml` also `ecc:docker-patterns`. Never write a connection string out on a command line or in a committed file; pass it by reference to an environment variable. `omop-agent demo` and `omop-agent init` read `OMOP_AGENT_DB_URL`, and `omop_agent.yaml` takes `${VAR}` references (`omop_agent/config.py`). The throwaway Test database URL is the one exception. |
| You are about to write or edit HTML, CSS or client-side JS (here: `omop_agent/web/templates/`, `omop_agent/web/static/`, `omop_agent/report/templates/`) | `modern-web-guidance:modern-web-guidance` first. |
| You are about to defer, substitute or park anything | B6. |

## B3. Design and change

**Designing something new.** State in writing: (a) this unit's single responsibility and what is
explicitly not its job; (b) how it interacts with every layer it touches, including the ones it
does not call directly. Most defects are interaction defects: components verified in isolation
compose into a broken system. Architectural decisions get an entry in Decision records.

**Changing something that exists: determine its reach.** Before and after:

- What else reads, writes or depends on this?
- Do the parts I changed still form a consistent whole, or is each merely locally correct?
- What did this change make possible that was not possible before?
- What now happens on the paths I did not touch?

The fourth is the one that does not get asked. Its failure class is a control whose enforcement
point moved while its trigger stayed behind. It is invisible in any single task's diff, so no
diff-scoped review can catch it; only whole-tree analysis can, which is why C6 runs at branch
granularity. Where the project can, enumerate from disk the callers of guards that must be wired
and the read-sites of values that gate behaviour, in a test that fails when one has none. No test
here does this yet for the web routes' `need(request, role)` checks or the callers of
`sqlguard.fragment_issues`.

**Decomposing something into parts: check the relations, not the elements.** Every element can be
right while the list is wrong (B2 gives the trigger, `plan-checks` the steps). Where a list must be
complete, generate it; do not write it by hand.

## B4. Delegation

Subagents are bound by these rules, not exempt. The rules for a dispatch are in the
`dispatch-rules` skill (C2). These bind whoever does the work:

- **Nothing is written outside assigned scope**, not even as a head start for a later task.
- **Everything written is committed or declared**, including probe scripts and uncommitted tests.
- **Reports are evidence, not assurances.** State what was run and what the output was.
- **The controller does not stage or commit while a subagent is running** in the same worktree.

## B5. Evidence

**An assertion is a hypothesis until checked, wherever it came from.** The ranking of danger runs
opposite to intuition:

| Source of claim | Danger | Why |
|---|---|---|
| Inherited from a document | Moderate | Visibly second-hand, so doubt comes naturally. |
| Generated by you to explain an obstacle | **Highest** | Arrives already feeling like an observation. |
| Derived by you earlier and reused | High | Was true when derived; silently ages. |

- **One error message is a symptom, not a diagnosis.**
- **Effort claims are claims.** "Too costly" or "large refactor" needs the same grounding as any
  other. Do not assert a cost you have not scoped.
- **Look at the thing itself.** Read the tool, skill or config definition before theorising.
- **Escalate with findings, not verdicts**: "I ran X, got Y, cause is Z, here are the options",
  not "X doesn't work here."
- **Cite the file and line, or the command and its output**, for load-bearing claims.
- **Agreement between two checks is not corroboration when both use the same lens.**

## B6. Recording what is not done

Every conscious decision to not do something now about the software (a deferral, a parked decision, an
accepted risk, a known bug) gets an entry in the Deferred register **in the same commit that creates
it**, with why and a concrete pick-up trigger. "Later" is not a trigger. The commit that resolves an
entry deletes it and says what was verified live; git history keeps the entry. A todo is not
sufficient: todos are session-local and take the obligation with them.

A record about the work itself (a triggered skill not run, a review pass, a skill audit) goes in the pull
request description, not the register.

**An entry is not a substitute for trying.** Opening one on "I cannot" grounds requires evidence of the
attempt (the command and its output, or the source read), exactly as resolving one does. "I have chosen not to" needs only justification and a trigger.

## B7. Standing principles

These have no single checkpoint; they bind everywhere.

1. **Security is foundational.** Authorisation and data isolation are verified on every change
   touching an Access-gating surface or data access, not deferred. Here data isolation includes
   the LLM boundary: no patient row, small cell or direct identifier reaches a prompt, a tool
   result or an error message sent to the model. Two halves, both required:

   | | Instrument | Fires | Catches |
   |---|---|---|---|
   | **Preventive** | `ecc:security-review`, a checklist: threat-model this task, derive what it must prove, put the obligations in the brief | Every such task, at C1, before code exists | Design defects, including fail-opens |
   | **Detective** | `security-review`, a scan of the diff | C6, over the whole branch | What got built, as opposed to what was intended |

   Derive the preventive obligations fresh per task. Reusing an earlier task's threat table is the
   B2 "reusing a previously derived conclusion" trigger.
2. **Honesty over completion.** Label unverified work unverified. Surface assumptions and gaps.
3. **A process decision is judged at the moment it was made, not by how it turned out.** "It was
   adequate" is survivorship reasoning.
