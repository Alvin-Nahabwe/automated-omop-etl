# Known issues

Open defects, accepted risks and parked decisions, with what should prompt picking each one up. Limits
of the product's scope are in [limitations.md](limitations.md).

An entry is added when a change knowingly leaves something undone, and removed by the change that
resolves it. Its number is permanent and never reused. **Next number: KI-152**; raise it with each entry you
add. The list is what the maintainers know of, not a complete audit.
Security-relevant entries whose details are withheld are in the
[last section](#entries-with-withheld-details).

## Mapping memory

* `KI-002` **Reuse runs before the privacy limit.** A term that fewer than `privacy.min_cell_count` people
  have can take a remembered concept (`_VocabMapper._reuse`, `omop_agent/vocab/mapper.py`): this project's own,
  or another's that enough people had there. The mapping is UNCHECKED and nothing is sent to the model.
  *Pick up:* a change to the memory's privacy handling.
* `KI-009` **The source vocabulary id is a label, not a code system.** Reuse across projects needs
  identical labels, and one label used for different code systems still matches. Fixing it needs a
  code-system identity the spec does not carry. *Pick up:* a report of missed or wrong reuse between
  projects.
* `KI-010` **`--remap` sends a project's own reviewed mappings back to UNCHECKED.** Keeping them would
  change what `--remap` means. *Pick up:* a report of repeated review work, or the next change to
  `--remap`.
* `KI-016` **One project's `llm.on_premises: true` releases the remembered descriptions of every project that
  shares its memory** to that project's model, within the conditions in
  [privacy.md](privacy.md#the-mapping-memory). A new project shares a memory only when its owner sets
  `mapping.memory_path`. A server-level setting needs its own decision. *Pick up:* a site whose projects use
  different model servers and share one memory.
* `KI-027` **Store faults.** A corrupt memory file aborts mapping, while a failed write only logs. The
  project key is the workspace's absolute path, so one project run from the host and from Docker counts
  twice. *Pick up:* the next change to `omop_agent/vocab/memory.py`, or a report of `database is locked`.
* `KI-028` **Near-miss candidates look strong.** "Hepatitis C positive" retrieves "Hepatitis B positive"
  at 0.945, and "No fracture of left femur" retrieves "Fracture of left femur" at 0.925. *Pick up:* work
  on semantic concept search, measured on a gold set first.
* `KI-100` `Pipeline.remember_mappings` is documented as never fatal but raises when `audit.jsonl` cannot
  be written. *Pick up:* the next change to it.

## The model client

* `KI-020` **A query string in `llm.base_url` does not work.** The client appends the endpoint path to
  the whole URL, so it lands inside the query (`openai_compatible.py`). *Pick up:* a gateway that needs a
  token in the query.
* `KI-017` **Some re-encoded credentials are not masked in error messages**: a query string the server
  encodes differently, or a password echoed with JSON escapes. No server was seen doing either. *Pick
  up:* one that does.
* `KI-023` **`llm-check` can pass a server that ignores the schema.** It reports "schema accepted" on any
  HTTP 200. Such a server fails later, in design. *Pick up:* support for a second server family.
* `KI-024` **A tool call returned as plain text ends a repair run without an error**, when the server's
  chat template or parser does not match the model. *Pick up:* a repair run with 0 tool calls on a
  failing check.
* `KI-025` **Two misleading errors.** An answer cut off because the context filled says "raise
  llm.max_tokens", and context overflow reaches the user as the server's raw HTTP 400 text. *Pick up:*
  the next change to error handling in `openai_compatible.py`.
* `KI-019` **`llm-check` waits out the retries** (about 35 s) before it reports a server that is down.
  *Pick up:* a report that it hangs.
* `KI-026` **Projects queue on one model server.** The bundled server runs one slot, and waiting counts
  against `llm.timeout_seconds`. *Pick up:* a site that runs two projects at once.
* `KI-030` **`llm.max_tokens: 16384` cannot finish within `llm.timeout_seconds: 3600`** below about 4.6
  tokens per second, which a small CPU server does not reach. *Pick up:* the site's hardware is known.
* `KI-112` When the server refuses the credentials and the call's log cannot be written either, the
  command line shows the log's error as a traceback. *Pick up:* the next change to the command line's
  errors.
* `KI-068` "Cannot reach the model server" does not suggest reading the bundled server's own log. *Pick
  up:* the next change to that message.

## Review gates and runs

* `KI-127` **An approval by the model looks like a person's.** The mappings page counts mappings approved
  at `mapping.auto_approve_confidence` or more together with those a reviewer approved. The decision's
  method and `reviewed_by` tell them apart. *Pick up:* the next change to the mappings page.
* `KI-128` **The project page shows a green "passed" before review.** The badge gives the quality gate
  only; the report's verdict says "not fully reviewed". *Pick up:* the next change to that page.
* `KI-012` **The build validates the spec with a weaker rule than the gate.** `Pipeline.validated_spec`
  stops on errors only, while the design gate also stops on a check that could not run. *Pick up:* the
  next change to `validated_spec`.
* `KI-013` **An approval can miss the design check in a narrow window**: both approval paths test whether
  the spec exists before they choose the checked path. *Pick up:* the next change to either path.
* `KI-011` **A web run started while an approval holds the run lock** waits 10 s and then fails with "Not
  started". *Pick up:* a report of it.
* `KI-018` **A pending redesign is dropped when a repair rewrites the spec in between.** It is logged as
  `redesign_dropped`; pass `--redesign` again. *Pick up:* the next change to `pending_run.json`.

## Design and validation

* `KI-029` **`auto_id` on `care_site`, `provider` and `location`.** `omop_agent/design/tidy.py` fills a
  missing primary key on these tables, which have no id map, so other tables can point at ids that do not
  match, and nothing checks it. *Pick up:* before a site whose source has provider or care-site tables
  runs.
* `KI-034` **Custom SQL is not checked for direct identifiers** loaded into the CDM. Only a person can
  write it. *Pick up:* custom SQL becomes writable by a model.
* `KI-035` **The mapping review in the web app reads source vocabulary domains from the SQL text only**,
  so it can still offer them for a field the database check skips. *Pick up:* the next change to the
  review import.

## Quality checks

* `KI-129` **A failed count switches off two checks.** When the query that counts a mapping's source rows
  fails, the error is dropped (`omop_agent/etl/runner.py`) and neither `etlRecordRetention` nor the fatal
  `etlRecordLoss` is reported for that mapping. No cause of such a failure is known. The fix is to report
  the check as not evaluated and block on it. *Pick up:* the next change to those counts.
* `KI-130` **The report's ATLAS step is incomplete.** It names a results schema that only an R run
  (Achilles) fills. It also leaves out WebAPI's own tables in that schema, without which 7 of 13 reports
  fail in WebAPI 2.15.1 (`ATL-1` in [findings.md](product/findings.md)). *Pick up:* slice S3 of the
  [roadmap](product/roadmap.md), or the next change to the report's next steps.

## Database roles and identifiers

* `KI-039` **Every project's build in the bundle runs as one database role.** What keeps a project's SQL
  to its own schemas is the check in `omop_agent/pii_reads.py`, not database privileges. A role per
  project would add a second barrier, and needs a one-time step at existing installs. *Pick up:* a site
  that runs two projects on one database.
* `KI-037` **The identifier check trusts the roles that own the helper functions and the extension.** It
  does not compare their definitions with the ones shipped. *Pick up:* spec SQL runs under a role that
  may replace functions it does not own.
* `KI-109` **A missing grant shows up in two ways.** Where `target.etl_role` lacks one, the repair
  agent's edit is refused; where the connection's role lacks one, the run stops. *Pick up:* a report of
  repairs refused for grants.

## The repair agent

* `KI-108` **The model is not told that a changed table failed to compile or plan.** The repair loop ends
  instead. *Pick up:* audit logs that show loops ended with cause `plan_failed`.
* `KI-111` `repairs.json` is written before the spec. If writing the spec then fails, the file lists as
  applied an edit that was not. *Pick up:* the next change to how a repair writes its files.
* `KI-110` A job cancelled from the web app during a repair writes no `reverted` record for that round.
  Nothing of the round is kept. *Pick up:* a consumer of `repairs.json` that needs every round.
* `KI-113` A run log that cannot be written after a dropped round raises without a `stage_failed` record.
  *Pick up:* the next change to `build_check_repair`.
* `KI-106` A prepared statement can stay in the session when the lookup of its parameters fails. It holds
  no data and goes with the connection. *Pick up:* prepared statements seen piling up.

* `KI-149` **Combined counts can still single out few people.** `count_records` compares each answer with
  every earlier one about the same table, not with combinations of them or with counts of another table, so
  several rounded answers may together tell a small group, and a group left out of an answer is known to be
  small or to stand beside a small one (`omop_agent/quality/counting.py`). Accepted while the agent's prompts
  are recorded and its counts are rounded; added noise would close it. *Pick up:* repairs as proposals (slice S3 of the
  [roadmap](product/roadmap.md)), or a site whose model server is not its own.
* `KI-150` **A small model gets little from the repair agent's counts.** In one round with Qwen3-4B on the demo,
  12 of 32 tool calls failed because the model took the schema's name in the database from the failed checks'
  SQL (`omop_agent/quality/repair.py`), while the tools accept only `src`, `cdm`, `vocab`
  and `etl`. Of the 8 counts it then asked for correctly, 1 gave a number, 1 used a filter that is not allowed,
  and 6 were about nobody or everybody, which reads as "fewer than 5 people". It ended by describing three
  edits and making none, and the report said so. *Pick up:* repairs as proposals (slice S3 of the
  [roadmap](product/roadmap.md)).
* `KI-151` **The report can stop saying that codes were sent without approval.** The note rests on
  `codes_review.json`, which holds the last list of codes only. When a run with `--yes` sent codes and a later
  run asks about other codes, the new list replaces the old one (`omop_agent/codes_review.py`). The audit trail
  keeps both runs. *Pick up:* the record of a build, slice S2 of the [roadmap](product/roadmap.md).

## Files, reports and the web app

* `KI-135` **The vocabulary download accepts any kind of address and has no size limit**
  (`omop_agent/vocab/download.py`). The operator supplies the link. *Pick up:* the link comes from anyone
  else, such as a form in the web app.
* `KI-120` **The web app does not say when a result file is damaged.** With a damaged `dq_results.json` the
  project list says "not checked", and a damaged `report.html` is served as it is. The files that decide a
  review are named when they cannot be read, and approve nothing. *Pick up:* slice S2, which changes how a
  result is shown.
* `KI-131` **`audit.jsonl` is written in the locale's encoding and read as UTF-8**, and the report and
  the activity page do not skip the same unreadable lines. A deleted file is shown as one never written.
  *Pick up:* the next change to `append_audit` or its readers.
* `KI-132` **A relative `workdir` that is a link to nothing** has its target created by the next command
  or page that opens the project. *Pick up:* the next change to `Workspace`.
* `KI-121` **An event can join a cut line of `audit.jsonl`.** After a crash or a full disk,
  `append_audit` (`omop_agent/workspace.py`) writes the next event onto the unfinished line. It stays in
  the file, but the activity page and the report skip it. The fix is to start a new line when the file
  does not end in one. *Pick up:* the next change to `append_audit`.
* `KI-118` **An audit line edited by hand** with a field of the wrong type stops the report. *Pick up:* a
  report that fails this way.
* `KI-004` **The report counts model calls, not reused answers**, so a resumed design shows fewer calls
  than its spec drew on. The `llm_answer_reused` audit events have the rest. *Pick up:* the next change
  to the report's model section.
* `KI-007` **The web app does not show the warnings about a doubtful `on_premises` declaration.** The
  log, `status` and `llm-check` do. *Pick up:* the next change to the privacy page.
* `KI-059` **A value in R's own words would not be redacted.** The redaction reads PostgreSQL's message
  shapes, and no path was found by which R prints a record value itself. *Pick up:* an R error seen to
  carry one.
* `KI-072` The first-run hint can appear once while `users.json` goes missing under overlapping reads. No
  account is created by it. *Pick up:* a report of it.
* `KI-133` The Privacy page splits the prose of `not_needed_reason` instead of being given the setting,
  and the report names scroll regions with `aria-label` where the heading above could name them. *Pick
  up:* the next change to that markup.
* `KI-134` The model server's entrypoint does not check that the model files can be read; its log should
  then name "Permission denied" (not reproduced). *Pick up:* a restart loop caused by file modes.

## Second extracts and database setup

* `KI-143` **A file missing from a new extract is replaced by the one before it**, also with `--fresh`, and an
  extract that is much smaller, empty in part or about other people passes. Staging replaces the tables it is
  given and leaves the others (`profiling/loader.py`), and no build is compared with the last. Until this is
  fixed, rename or drop the staging schema before a run with `--fresh`: the run then stops and names the
  missing table. Compare the number of people, and of rows per table, yourself. *Pick up:* slice S2 of the
  [roadmap](product/roadmap.md), or the first site that loads a second extract.
* `KI-144` **A PostgreSQL database that is not UTF-8 fails with an error that does not name the cause**
  ("cannot use a string pattern on a bytes-like object"). The bundle's own database is UTF-8. *Pick up:* the
  first site that brings its own PostgreSQL server.

## Designing with a model

* `KI-148` **A visit key that a correction supplies is not used.** When the model's plan names no visit key,
  the design step works it out from the `visit_occurrence` mapping, once, before it sends tables back for
  correction (`design/designer.py`). If only the corrected mapping holds the key, every table that links to a
  visit keeps failing. Until this is fixed, edit `etl_spec.yaml` by hand: set
  `visit_key`, give `visit_occurrence_id` the kind `visit_id` with that key, and remove any `visit_key` field
  from the mapping. *Pick up:* slice S2 of the [roadmap](product/roadmap.md), before check V3.

## Product direction

* `KI-123` **Most of the product review in [docs/product/](product/README.md) is open.** Its direction and slices
  S1 and S2 are approved ([decision 0015](decisions/0015-direction-and-first-slices.md)) and S1 is built. The
  findings in [findings.md](product/findings.md), section 2, are open unless marked fixed. Three are rated
  P0: a mapping that loses every row still passes (`ETL-1`), a file missing from a new extract is silently
  replaced by the old one (`ETL-13`), and a damaged or partial extract passes (`ETL-14`). Do not load real
  patient data before they are fixed. *Pick up:* slice S2, next. Slice S3 needs the comparison with
  Data2Evidence and the names in decision 4 of the review.
* `KI-124` **What that review did not verify:** the design and mapping quality of a live model on real
  codes; DataQualityDashboard, Achilles and ATLAS on real data or a CDM of real size (all three ran on the
  demo); a full Athena vocabulary; Data2Evidence installed as a whole (parts of it ran); and the design
  with any user. Each needs a model server, a larger host, licensed vocabulary files or people. *Pick up:*
  validation steps V1 (Data2Evidence), V2 (users) and V3 (the model) in
  [roadmap.md](product/roadmap.md); for R and ATLAS at real size, the first real source; for the
  vocabulary, the first site with an Athena download.

## Tests

* `KI-045` `tests/test_design.py::test_only_the_builds_helpers_and_pg_trgm_may_be_called` creates a
  database-wide extension, so two runs of the suite on one database at the same time can fail it. *Pick
  up:* CI runs suites in parallel on one database.

## Entries with withheld details

The security-relevant details of these are not published. Before changing code in one of the areas, ask
for them by number as [CONTRIBUTING.md](../CONTRIBUTING.md#security-details) describes. "Decision" means
that someone has to choose between options before anything is built.

| Number | What it concerns | Where | Pick up |
|---|---|---|---|
| `KI-040` | the scope check of spec SQL | `pii_reads.py` (`mapping_scope`) | the next change to where the compiler writes spec text; an accepted mapping that the build refuses |
| `KI-041` | sign-in exemptions of known browsers | `web/security.py` (`device_cookie`) | the next change to the `users.json` format; a request to end one browser's exemption |
| `KI-043` | `llm.allow_http_key` | `config.py` (`LLMConfig`) | the next change to the `llm` settings; the bundle serving its model over https |
| `KI-046` | how the build rewrites spec SQL | `etl/tolerant.py`, `sqlguard.py` | the next change to `tolerant.py`; work on `KI-040` |
| `KI-051` | the key grammar and error redaction | `design/validate.py`, `quality/repair.py` | the next change to the key rules or to `redact_error`; decision |
| `KI-055` | the messages of the scope check | `pii_reads.py` | the next change to those messages or to `redact_error` |
| `KI-064` | batch statements in the output of the R checks | `quality/repair.py` (`_withhold_batch_statements`) | a statement the rule misreads; a change of the R image's driver or Java options; the next change to this function |
| `KI-073` | what the repair agent learns from a build step or a count | `quality/repair.py` | the next change to what it is told about them; the next change to the dry-run guards' counts; decision |
| `KI-077` | small repairs that are not undone | `pipeline.py` | the next change to the build history or the repair loop; decision |
| `KI-078` | the check that a required field gets no value of its own | `quality/repair.py` (`_filled_issue`) | the next change to the edit checks; decision |
| `KI-082` | the scope check in some schema layouts | `pii_reads.py` | the next change to the scope check or the schema layout; decision |
| `KI-087` | what decides whether a repair is kept | `pipeline.py` (`build_check_repair`) | the next change to undo-and-stop; the next change to how the build runs a repaired mapping; decision |
| `KI-092` | a mapping memory that cannot be written | `vocab/memory.py` | a site that mounts the memory read-only for some accounts; a design that lets readers check the recording project's current settings |
| `KI-094` | a changed location of the mapping memory | `vocab/memory.py`, `pipeline.py` (`remember_mappings`) | the next change to how the location is kept; a report of entries still offered; decision |
| `KI-096` | what is kept of a model server's errors | `llm/openai_compatible.py` | the next change to how they are reported; a site that finds more of a request than expected in its files |
| `KI-098` | masking of credentials in a model server's errors | `llm/openai_compatible.py` (`_mask`) | the next change to `_mask`; part of a credential found in a log |
| `KI-107` | what the design validator sends back to the model | `design/validate.py`, `design/designer.py` (`_revision_prompt`) | **before the design stage runs on a live model at a site**, or the next change to either |
| `KI-117` | how the shareable report recognises model errors | `pipeline.py` (`_error_kind`), `report/inspection.py` | the next stage, audit event or report reader that shows text from an error; the first test that lists from disk what the report reads |
| `KI-119` | rationales edited in the review spreadsheet | `vocab/review.py` (`import_review`) | the next change to how reviewers edit a rationale; decision |
| `KI-138` | the link between an approved design and the build | `pipeline.py`, `report/inspection.py` | slice S2, or the next change to either file |
| `KI-139` | hand-written SQL in a design | `design/validate.py`, `etl/runner.py` | the date given to the owner, or slice S7, whichever is first; decision |
| `KI-140` | what an approval record says about its approver | `cli.py`, `approvals.py` | approvals needed as evidence, or slice S7; decision |
| `KI-141` | the check for projects that share schemas | `web/projects.py` | slice S2 |
| `KI-145` | what a report records about its build | `pipeline.py`, `report/inspection.py` | slice S2 |
| `KI-146` | files written for use outside the application | `vocab/review.py`, `report/inspection.py` | the next change to the mapping export or the shareable report |
| `KI-147` | sign-in limits | `web/security.py` | the next change to them |

Paths are under `omop_agent/`.
