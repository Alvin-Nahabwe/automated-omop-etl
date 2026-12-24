# 0004. An unfinished design resumes from its kept answers

Status: accepted, 2026-12-08

## Context

On an open-weight model served from a CPU, one design call took 8 to 28 minutes and a design is
about 16 calls. A live run lost 67 minutes of answers when the model server ran out of memory
during the fifth table: the drafted tables were only in memory, and the rerun started again.

## Decision

Two mechanisms, both independent of the provider:

* **Retries for short blips.** A refused connection, a connect timeout, or a drop or HTTP 429, 502,
  503 or 504 that comes within 30 seconds of sending is retried a few times
  (`llm.http_retries`), for about 35 seconds in all. A model restart takes longer and ends the call.
* **An answer journal** (`omop_agent/llm/resume.py`). Each validated design answer is kept in
  `work/llm_answers/design/` until the design is saved. It is reused only for a byte-identical
  request to the same served model in the same project.

## Consequences

* A request that fails after 30 seconds is not retried. The server had started on the answer, and
  the same request may fail the same way, as an out-of-memory kill on a large table does.
* If the server does not say which model it serves, nothing is kept or reused.
* Server settings outside the request (chat template, context size, sampling defaults) are not
  covered. After changing them, start over with `--redesign`.
* A design that lost the server stops instead of saving a table unrevised.

## Alternatives

* Catching the error and continuing with the tables already drafted: a design that lacks a table is
  not what a reviewer should approve.
* Journalling every stage: the mapper and the repair agent have reuse rules of their own (the
  mapping memory, earlier decisions), and the repair agent's tool calls change the project as they
  run.
