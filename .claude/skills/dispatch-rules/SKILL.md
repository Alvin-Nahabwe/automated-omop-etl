---
name: dispatch-rules
description: Before dispatching any subagent, choosing its model or effort, or deciding whether a review is routine; when you or a subagent are stuck; when the user asks for lanes. This repository's rules for delegated work (checkpoint C2 in CLAUDE.md).
---

# Dispatch rules

Checkpoints (C1 to C7), sections B1 to B7 and the names in "Project facts" (Full suite,
Access-gating surface, Expensive-to-reverse choice) are in `CLAUDE.md`.

## Lanes: only when the user asks

- **Lanes, a coordinator and multi-agent workflows run only when the user asks for them** in that
  piece of work's request. When asked: a coordinator (the main session) maps the lanes, rules
  across them, merges, and runs the Full suite on every merged commit. Each lane has its own
  worktree, branch and test data, and a lead that is the controller of its lane; a lead does not
  build or review except a change smaller than its brief, still independently reviewed. How wide
  to run is established from a map of every task's files and interfaces, never assumed, and never
  wider than the machine can verify. Before the first lane run, write the team charter (roles, merge
  rules, report formats); this paragraph is only its summary.

## Models: the lightest tier that does the work cleanly

Where another skill's or a workflow reference's model advice (including advice to omit the model)
disagrees with this skill, this skill wins.

- **Name the model on every dispatch** (`haiku`, `sonnet`, `opus` or `fable`), with effort set as
  its tier says. Omitted, the model falls to the agent definition's pinned model or the session's
  and matches this skill only by luck. A fork ignores the model and runs the session's own; when
  the work belongs on another model, use a fresh agent.
- **Haiku** (effort low to medium): **read-only lookups only**: finding files and symbols,
  summarising grep output and logs. No edits, no reviews, nothing that needs judgment. Dispatch it
  as `general-purpose` or a custom agent that loads the project rules, never as the built-in
  Explore or Plan, which start without CLAUDE.md. A `general-purpose` agent can still edit, so its
  brief says read-only. One narrow question per dispatch. Check what it returns before relying on it.
- **Sonnet** (medium to high; higher only when asked): well-scoped tasks, fixing bugs whose cause
  is known, polished documents, unit tests, fan-out across files on a clear spec, and routine
  reviews.
- **Opus** (medium; high for hard bugs; on a task its tests can verify, low first and then high,
  before anything higher or an escalation): complex work requiring careful judgment, every review that
  is not routine, and a lane lead when the user has asked for lanes.
- **Fable** (medium to high; higher only after high fails): **advisor** (a second opinion on a
  decision the controller cannot settle, asked as a question), **coordinator** (the main session
  when the user runs it on Fable, or a coordinator dispatched when the user asks for lanes),
  **escalations** (stuck work, below), and building four kinds of work: a multi-hour autonomous
  migration, an outage investigation whose root cause is ambiguous, formal verification, a novel
  algorithm. Brief it with the outcome and constraints, not a step list. It does not review or
  lead a lane by default.
- **Reviews: routine on Sonnet, the rest on Opus.** A review is routine only when it passes the
  test below ("When a review is routine"). In doubt, Opus. All other reviewing, auditing or
  adversarial verifying is judgment: a lighter checker misses the plausible-looking errors it is
  there to catch. Running your own checks before a claim is not a review; every agent does that.
- **Diagnosing a bug whose cause is unknown is judgment** and goes to Opus (an outage investigation
  whose root cause is ambiguous may go to Fable, above); the settled fix can go to a lighter model.
- **A task that fits both sides is split** where it can be: settle the judgment on Opus, hand the
  settled execution to Sonnet. One that cannot be split goes to Opus. Judgment given to a lighter
  model fails quietly, as an answer that looks right; execution given to a heavier one costs only
  tokens.
- **A Haiku or Sonnet brief says to stop and report, not decide, anything that turns out to need
  careful judgment**: a bug whose fix turns out to be a design choice, or a routine review of a
  change that turns out not to be routine.
- **Stuck work moves up.** Stuck means the agent (or the controller working inline) reports it
  cannot finish, or makes no headway: the same failure survives two distinct fixes, a cause stays
  unknown after two distinct hypotheses are tested, or a reviewer is still undecided after two
  distinct checks. Repeating an approach does not count. Reviewers who each reach a verdict but
  disagree are not stuck; the controller settles the split. Every brief says to stop and report
  once stuck. Haiku's stuck work goes to Sonnet, Sonnet's to Opus, and Opus's to Fable: a fresh
  agent briefed with the goal, what was tried and why it did not settle it, not the step list that
  failed. A block only the user can clear (missing access, a decision that is theirs) goes to the
  user. If Fable is stuck too, stop and bring it to the user. If Fable is unavailable, continue
  with Opus and Sonnet: stuck Opus work goes to the user, and the four kinds Fable builds go to
  Opus.

## Delegation

Subagents are bound by these rules, not exempt. The controller does not get to launder a shortcut
by delegating it.

- **The main session alone puts questions to the user**; a lane lead does not.
- **A brief is a hand-over.** Apply the five checks in the `plan-checks` skill before sending it.
- **When a review is routine.** The change is an ordinary one Sonnet would build (well-scoped,
  clear spec, cause known) and touches none of: an Access-gating surface, an Expensive-to-reverse
  choice, secret-bearing config or a container or deployment config, a test recorded as
  discharging an obligation, `CLAUDE.md`, a skill in `.claude/skills/`, a hook or settings file that
  sets rules, or a design artifact. An audit or an adversarial verification is never routine. A
  change to data access, error handling or a fallback is therefore routine when it touches none of
  those; C1's skills, B2's triggers and B7.1's verification still apply to it, whichever model
  reviews. The dispatch says why the review is routine, requires C4's two lens verdicts, and tells
  the reviewer to stop and report if it finds the change is not routine; that review then goes to
  Opus.
- **Every dispatch carries the process.** The prompt requires the subagent to scan the session's
  skill list and invoke the fitting skill before writing code, and to name what it invoked in its
  report. A brief and constraints alone tell it what to build while exempting it from how this
  project builds.
- **The dispatch states B2 explicitly.** A subagent cannot honour triggers it was never given.
- **The dispatch names which altitude owns what**: whether security review, live verification and
  reach assessment sit with the controller or the subagent. Left unsaid, each assumes the other
  did it.
- **A helper's output is pulled, not awaited.** A subagent's completion notification routes to the
  controller, not to the peer that launched it, so an agent that launches a helper and waits will
  wait forever. The dispatch names the file each helper writes its result to; once the expected
  time has passed, read that file or proceed without it. Any dispatch that permits helpers says
  this.
- **The brief repeats the first three rules in `CLAUDE.md` B4**: scope, declared files, evidence.
- **The controller does not stage or commit while a subagent is running** in the same worktree.
  `git add -A` is repo-wide and sweeps in-progress work into a commit whose message describes
  something else. If it happens, `git reset --mixed HEAD~1` restores the index and HEAD without
  touching file contents.
