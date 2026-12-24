---
name: plan-checks
description: Before handing over a plan, brief, command list, runbook or anything else another person or agent will act on without re-deriving it; after producing a list that will be treated as complete (a file list, test matrix, task sequence or set of obligations). This repository's hand-over and decomposition checks.
---

# Plan and hand-over checks

Checkpoints and sections B1 to B7 are in `CLAUDE.md`.

## Hand-over

**The five hand-over checks.**

1. **Execute the claims.** Any statement about how a library, database or tool behaves is run
   before the brief ships, and the brief cites the command and its output. If it cannot be run,
   mark it as an assumption for the implementer to check.
2. **Pair reads and writes.** Every value the plan says is read has a named writer, and every
   value written a named reader, verified by grep, not memory.
3. **Commands for a person are complete.** No placeholder and no unset name. A value that exists
   only on another machine is read there by a command into a variable, never guessed. What a
   command must print is shown as expected output.
4. **Machine facts come from the command that reads them.** Names that exist on this machine
   (containers, volumes, networks, databases, schemas) and local ports are pasted into the brief
   from that command's output; name only what it lists.
5. **A runbook command has been run, or the document says it is untested.** The run itself (date, output)
   goes in the pull request, not the document. This covers commands added to
   `README.md` and `docs/deploy.md`.

## Decomposition

**Decomposing something into parts: check the relations, not the elements.** A list's correctness
is entirely in its relations; every element can be right while the list is wrong. Whenever you
produce one:

1. **Name the property that generated it.**
2. **Generate it again from a different property and diff.** Vary the search **root**, not only
   the predicate: three questions asked of the same subtree are one lens. Ask "what is the root I
   keep searching, and what lives outside it?"
3. **State what connects the items**, not only what they are.
4. **For each verification item, state the claim it proves**, then check it proves that claim and
   not a neighbouring one.
5. **Run `what-if-oracle:what-if-oracle` on the decomposition itself**, asking "what if this ships
   exactly as specified?" This is a separate invocation from the B2 fork trigger, which explores
   only a decision you have already named.

**Where a list must be complete, generate it; do not write it by hand.**
