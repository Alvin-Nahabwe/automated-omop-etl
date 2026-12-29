# Architecture

`omop-agent` automates the OHDSI ETL pipeline that data teams run by hand with White Rabbit,
Rabbit-in-a-Hat, Athena, Usagi, SQL/R, Achilles and the Data Quality Dashboard. The same stages remain, but each is either automated deterministically or drafted
by an LLM (an open-weight model the site hosts itself) and checked by code. A human can review
and edit every hand-off between stages.

This document describes the design as it is. [decisions/](decisions/README.md) records why the
consequential choices were made, and [known-issues.md](known-issues.md) lists open defects.

```mermaid
flowchart LR
    SRC[(Source data<br/>CSV / database)] --> STAGE[Stage to Postgres<br/><i>text copy</i>]
    STAGE -->|people confirmed| PROF[Profile<br/><i>White Rabbit</i>]
    PROF -->|privacy review| ANN[Interpret profile<br/><b>LLM</b>]
    ATH[Athena download] --> VLOAD[Load vocabulary]
    ANN --> DES[Design ETL<br/><i>Rabbit-in-a-Hat</i><br/><b>LLM</b> + validator]
    VLOAD --> DES
    DES -->|human review| VEVAL[Evaluate vocabulary<br/>coverage]
    VEVAL -->|codes review| MAP[Map source codes<br/><i>Usagi</i><br/>lexical search + <b>LLM</b> rerank]
    MAP -->|human review| BUILD[Compile + run SQL<br/><i>R / PostgreSQL</i>]
    BUILD --> DQ[Quality checks<br/><i>DQD rules, Achilles-lite</i>]
    DQ -->|fail| REP[Repair agent<br/><b>LLM</b> + tools]
    REP --> BUILD
    DQ -->|after repairs| RDQD[Official DQD + Achilles<br/><i>R, optional</i>]
    RDQD -->|pass| CDM[(OMOP CDM)]
    CDM --> REPORT[Inspection report]
    CDM --> ATLAS[ATLAS / R analysis]
```

## Design principles

1. **The LLM drafts, code verifies.** Every LLM output is a pydantic model validated on
   arrival. Concept ids are checked against the loaded vocabulary, since the model can only
   choose among candidates or ids that exist. Generated SQL is `EXPLAIN`ed before it runs.
   Data-quality results come from SQL, never from the model.
2. **Patient data never goes to the LLM.** Prompts contain aggregate metadata only: names,
   types, counts, coarsened ranges and frequent values. Values that fewer than
   `min_cell_count` different people have, dates of birth, and every value of a detected direct identifier (names, phones,
   e-mail, ID numbers, addresses, GPS, free text), are withheld by construction
   (`omop_agent/privacy.py`). Detection uses column-name rules (including common local ones
   such as `nupi`, `ccc_no` and the WHO verbal-autopsy name fields) and value patterns; a
   column the LLM labels as an identifier or free text is withheld from then on. Before the
   first call a reviewer approves the profile exactly as the LLM will see it (the privacy
   review, `privacy_review.py`). The repair agent can
   only count records through a tool that builds the query itself, refuses what is about few people and
   refuses identifiers. Database errors are redacted before they reach the model. Every prompt
   and tool result is stored verbatim in `work/llm_calls/` for audit; a model call whose record
   cannot be written keeps nothing from its round (if a stop ended the call, the round's edits are
   recorded as reverted and the stop takes its course; any other such failure is raised, after the
   round's edits are recorded as reverted, and fails its stage).
3. **Human in the loop at the right places.** What is sent to the LLM, the ETL spec
   (`etl_spec.yaml`) and the vocabulary mappings (`mappings/*.csv`, Usagi-like columns) are
   each reviewed before the pipeline moves on, unless `--yes` is passed. How each table leads to a
   person is always confirmed. Spec and mappings are
   plain files; edits are picked up on the next step.
4. **Deterministic replays.** Every LLM call has a `(stage, key)` name. With
   `llm.record_dir` a live run is recorded; with `provider: replay` it runs offline. The demo
   and the test-suite use hand-written replays.
5. **Everything is audited.** `work/audit.jsonl` records stage transitions, LLM calls (with
   token usage), each review gate and its outcome, SQL errors and each repair made to the
   spec.
6. **The model runs where the data is.** The only live provider is `openai_compatible`, a
   model server the site runs (llama.cpp, Ollama, vLLM); `replay` and `none` run without a
   model ([decision 0001](decisions/0001-model-runs-where-the-data-is.md)). Such a server can
   still be remote, so the privacy gate applies until the operator declares it on premises.

## Stages and modules

| Stage | Module | Output |
|---|---|---|
| Stage source | `profiling/loader.py` | `src.*` text tables, `staging_manifest.json` |
| Confirm the links to people | `people.py`, `people_review.py` | `people.yaml`, `people_facts.json`, `people_review.json`, `people_review.md` |
| Profile | `profiling/profiler.py`, `profiling/render.py`, `lookalike.py` | `profile.json`, `profile.md` |
| Privacy review | `privacy.py`, `privacy_review.py` | `privacy_review.json`, `privacy_review.md` |
| Interpret | `profiling/annotate.py` | `annotations.json` |
| Load vocabulary | `vocab/loader.py` | vocabulary tables |
| Design | `design/designer.py`, `design/validate.py`, `design/render.py`, `llm/resume.py` | `etl_spec.yaml`, `etl_spec.md`; `llm_answers/design/` while unfinished |
| Evaluate vocabulary | `vocab/evaluate.py` | `vocab_evaluation.json` |
| Review the codes to send | `codes_review.py` | `codes_review.json`, `codes_review.md` |
| Map codes | `vocab/mapper.py`, `vocab/review.py` | `mappings/*.csv`, `etl.source_to_concept_map` |
| Build | `etl/compiler.py`, `etl/runner.py`, `etl/tolerant.py`, `etl/policies.py`, `etl/routing.py`, `etl/session.py`, `etl/functions.sql` | `sql/*.sql`, CDM tables, `etl_run.json` |
| Quality | `quality/checks.py`, `quality/dqd_r.py` | `dq_results.json` |
| Repair | `quality/repair.py` | updated `etl_spec.yaml`, `repairs.json` |
| Report | `report/inspection.py` | `report.md`, `report.html` |
| Orchestration | `pipeline.py`, `cli.py` | `state.json` |

## Staging and profiling

Staging copies every source table into the staging schema with text columns. Empty values become
NULL. So do missing-value markers (`source.na_values`): by default `NA`, `NULL`, `\N` and `.` in
CSV files, and none for database sources, where `NA` may be a real value. The marker is compared
after trimming, case-sensitively. `staging_manifest.json` counts the markers per column.

The profiler infers each column's type from a sample of up to about 20,000 values. The sample is
spread over the table (row sampling, or block sampling above 200,000 rows). When the sample holds
fewer than 100 values of a column, or fewer than 5 different values for the identifier check, the
profiler reads the column's first values instead. A type must fit 95% of the sample. Besides ISO
dates and day-first and month-first dates it knows:

* Stata and SAS dates (`05mar2019`, `05MAR2019`) and timestamps (`05MAR2019:14:30:00`);
* `dd/mm/yyyy HH:MM` timestamps, also with `-` or `.` in the date;
* two-digit years with the year last (`05/03/19`), with a note on how the build reads the century,
  and another when no year in the sample shows that it comes last;
* times of day (`14:30`);
* day numbers, only when a word of the column name says it holds dates. They are read as Excel
  serial days, with a note that Stata, SAS and Unix count days from other dates.

A note also says when no day in the sample is above 12, so that day-first is only assumed.
Partial dates (day or month 00 or 97-99, no day, a year alone) and ISO dates count towards every
date format, since the build reads them with any template. A full scan of each column then counts
the values that do not fit its type or format, and the partial dates. It reads the values as the
build does: any one of `- / . _` may stand for a separator, a time (and a time zone offset) may
follow a date, a timestamp has seconds only when its format has them, and an impossible date such
as 31/02 does not fit. Minimum and maximum use complete, valid dates only. The scan also lists
value shapes (`99/99/9999 99:99`: 9 for a digit, a / A for a letter) and the time zone offsets
written after the times. Shapes, offsets and listed values follow the same privacy limit: rarer
offsets are only counted, and a key column's shape needs that many different keys. Direct
identifiers get no shapes. A note flags a date column in which one date after the profile date is
common: in an exit-date column that is usually a "still resident" placeholder. `profile.md` and
the source section of the inspection report list these per column ("Reading the values").

## The ETL spec

`ETLSpec` (`omop_agent/models.py`) is the hand-off between design and build, in the role of
a Rabbit-in-a-Hat document, and it compiles directly to SQL. Each `TableMapping` becomes one
`INSERT INTO cdm.<table> SELECT ... FROM src.<table> <alias> [JOIN ...] [WHERE ...]`. Each
`FieldMapping.kind` compiles to:

| kind | SQL |
|---|---|
| `column`, `expression` | the expression, converted to the CDM column type tolerantly, with its own casts and `to_date` / `to_timestamp` calls (see "Tolerant conversion"); a NULL required value follows the CDM convention (see "How a mapping compiles") |
| `constant` | the literal, cast to the CDM column type (a bad constant fails `EXPLAIN`, so the validator reports it) |
| `person_id` | `JOIN etl.person_map pm ON pm.source_value = (expr)::text`: unmatched rows are dropped (and counted). Required for every `person_id` field, including `person.person_id` |
| `visit_id` | `LEFT JOIN etl.visit_map` (INNER when the field is required); in every table but `visit_occurrence` the visit must belong to the row's person |
| `auto_id` | `max(existing id) + ROW_NUMBER() OVER ()`, so several mappings can feed one table |
| `vocab_code` | `LEFT JOIN vocab.concept` on code+vocabulary, then `Maps to` for `concept_role: standard` |
| `concept_map` | `LEFT JOIN etl.source_to_concept_map` on code+`source_vocabulary_id` |
| `null` | `NULL` |

Concept lookups yield `0` when the source value exists but has no mapping. When the source
value is NULL they yield NULL, or 0 if the CDM field is required. `varchar(n)` targets are
truncated to `n` characters. The `cdm_source` row is generated from `cdm_source` in the config;
`cdm_version_concept_id` is looked up in the vocabulary (CDM vocabulary, code `CDM v5.4.0` or
`CDM v5.4`), or 0 if that vocabulary isn't loaded. Placeholders `{cdm}`, `{vocab}`, `{src}`,
`{etl}`, `{results}` in expressions and custom SQL resolve to the configured schemas.

### Keeping direct identifiers out of the CDM

A mapping may read a direct identifier in two places only: a person or visit key resolved through
the id maps, and a join condition that links two source tables on it. No value it loads into a CDM
field may read one, and neither may its filter, its dedup order or any other join condition.

A column counts as an identifier when the reviewed profile or `privacy.pii_columns` says so, or
when the model labelled it as an identifier or free text while interpreting the profile
(`privacy.apply_overrides`). The mapper and the repair agent also apply the identifier name rules.

The rule is checked in two steps. The SQL text is scanned first (`privacy.pii_references` for
identifiers, `sqlguard.py` for forbidden constructs). Then PostgreSQL is asked what the SQL uses
(`pii_reads.py`), because SQL has more ways to name a column than a text scan can list
([decision 0006](decisions/0006-database-decides-what-spec-sql-reads.md)).

**How the database check works.** The mapping's expressions are put in a temporary view, created as
one prepared statement inside a transaction that is always rolled back. Nothing is executed or
kept, and no record is read. The check then reads which columns the view depends on (`pg_depend`),
and reads the stored query itself (`pg_rewrite`) for what PostgreSQL records no dependency on:
whole-row references, built-in functions, operators, types and row locks. The SQL is read under the
build's session settings, so a server default cannot change how it is lexed. Like the validator's
`EXPLAIN`, the check first installs this release's helper functions inside its own transaction, so
helpers left by an older release do not decide what is allowed.

Three views are checked for each mapping:

| View | Holds | May not |
|---|---|---|
| scope (`mapping_scope`, and `key_scope` for the spec's keys) | every field, the joins and their conditions, the filter, the dedup order, the keys | use anything outside the project's schemas or the allowed functions |
| loaded values (`loading_view`) | the values loaded into CDM fields | read a direct identifier, or the source keys copied into the id maps |
| selection (`selecting_view`) | the filter, the dedup order, the join conditions except links | read a direct identifier |

**Scope** refuses:

* a table outside the source, ETL and vocabulary schemas, a system catalog, a view, and a staging
  table the profile does not describe (nobody has said which of its columns are identifiers);
* any function other than PostgreSQL's own, those of `pg_trgm` (`pii_reads.EXTENSIONS`) and the
  build's helpers (the signatures `etl/functions.sql` defines);
* among PostgreSQL's own functions, a volatile one, except the few that only make random numbers or
  read the clock (`VOLATILE_ALLOWED`), and one that reads beyond its arguments: other tables,
  sessions, the catalogs, the server's settings (`CATALOG_READERS`);
* a value of a type that names the database's own objects (`regclass`, `oid`, `name` and others in
  `CATALOG_HANDLE_TYPES`), also inside an array, a domain, a range or a row. Named text-search
  configurations and encoding names fall under this;
* a row lock (`FOR UPDATE`, `FOR SHARE`), and the build's own volatile helpers, which keep the
  counts the checks read.

Two tests generated from `pg_proc` fail when a PostgreSQL release adds a function that no rule
refuses and nobody has judged.

**The check fails closed.** The mapping is refused when the view cannot be created, when a whole row
of a subquery is read as a value, or when a canary, a known whole-row read checked on every call, is
not found in the stored query.

**When it runs.** The scope check comes before anything plans or runs the same SQL, because
`EXPLAIN` evaluates some functions to estimate a filter, and its errors can go back to a model. It
runs in the design validator, in the repair agent's edit check, in the build before any table is
emptied, and before the coverage measure. The identifier checks run in the design validator and in
the repair agent's edit check. The mapper checks each `concept_map` field, and the unit values sent
with measurement codes; a field that fails is skipped and audited as `vocab_pii_fields_skipped`. The
scope check runs as `target.etl_role` when one is set, as the build does. The connection needs the
right to create temporary objects, which PostgreSQL grants to every role by default.

**Links.** A link is one operand of a top-level AND in a join condition that reads `a.x = b.y`, both
names bare, between flagged columns of two different staged source tables. An `OR` at the top
level, a `CASE`, brackets and the AND of a `BETWEEN` give no link. Which columns may link is judged
by the identifiers the privacy review lists (`privacy.link_columns`, a required argument of every
caller). The profile text the designer and the repair agent read marks each identifier column a
join may not link on.

**Keys** follow a grammar of their own: column references, standard text literals, `||`, `COALESCE`
and casts to `text` or `varchar` (`key_grammar_issue`, `design/validate.py`;
[decision 0007](decisions/0007-key-grammar.md)).

* The grammar is an allowlist, parsed token by token. A bare word that PostgreSQL reserves is not a
  column (`KEY_RESERVED_WORDS`, compared with `pg_get_keywords()` by a test).
* Every name must be a column of a staged source table: `alias.column` in a mapping, a bare column
  in the spec's `person_key` and `visit_key`. A bare alias is a whole row, `alias.f` is PostgreSQL's
  notation for `f(alias)`, and system columns change when a table is rewritten, so all three are
  refused.
* A key is NULL wherever every column it reads is NULL. A `COALESCE` that falls back to a literal is
  therefore refused, inside `||` too.

**Fragments.** Each piece of spec SQL must be complete on its own: `sqlguard.py` refuses one that
leaves a comment, a string or a quoted name open, or that continues a string on another line.

### Database errors sent to a model

A database error can quote a record value, so every error is redacted before a model sees it
(`redact_error`, `quality/repair.py`), including what the design validator sends back to the
designing model. The rule is to withhold when in doubt
([decision 0008](decisions/0008-database-error-redaction.md)):

* Quoted text is kept only when it is a real name (`known_identifiers`): a CDM or ETL table or
  field, a profiled source table or column, or a schema.
* Everything from the first `DETAIL:` on is withheld. A hint without a `DETAIL` is kept only when
  its start can be trusted: one marker, balanced quotes, and a message shorter than the limit
  `db.short_error` cuts at.
* Numbers and hex outside quoted names are withheld, and so are the names PostgreSQL prints without
  quotes. An operator error is kept only when it names an operator between types
  (`integer = text`).
* The quoting rules read English messages. From a translated quotation mark on, the rest is
  withheld.
* A cut can drop the quote that closes a value. Error text is therefore cut with `textclip.clip`,
  which ends it with "…", and cut text is redacted more strictly. A test generated from the source
  finds any other cut of 100 characters or more.

Errors of the official R checks need more care, because they pass through a Java driver and R:

* The driver writes PostgreSQL's fields on indented lines, with labels in the JVM's language.
  Everything from the first such line on is withheld, in every language the driver ships. The R run
  also sets the JVM to English, but the redaction does not depend on it.
* A failed batch's statement, which the driver writes with its values in it, is withheld.
* R cuts long messages itself, so its output is always redacted as cut text. The whole output is
  redacted before the summary is cut from it.
* The summary is made from R's error output only, never from `dqd/rscript.log`, whose first part is
  R's standard output. The full text stays in `dqd/rscript.log` and `dqd/rscript.stderr`. Both are
  removed at the start of the next R run, and the cause of a failure is written there on a line of
  `omop-agent`'s own.
* When the run's folder or script cannot be written, no R run is made. The checks fall back to the
  built-in engine and say why. Results that hold no checks are a failed run.

### Resuming a design that failed part-way

A design is one model call for the plan and one or more per table, and each can take minutes on a
CPU. Two mechanisms keep a failure from losing the finished answers
([decision 0004](decisions/0004-resume-an-unfinished-design.md)).

**Retries for short blips** (`llm.http_retries`, default 3; `OpenAICompatibleLLM._post`). The same
request is sent again after a refused connection or a connect timeout, or after a dropped connection
or an HTTP 429, 502, 503 or 504 that came within 30 s of sending (`QUICK_FAILURE_SECONDS`). The waits
are 5, 10 and 20 s, or the server's `Retry-After` up to 60 s.

* Not retried: 400 (context overflow), 401 and 403, 404, 500, read timeouts, and a drop or gateway
  error after 30 s or more.
* The worst case per call is about `timeout_seconds` + `http_retries` × 90 s.
* Once a call has found the server unreachable through all its retries, later calls on the same
  client try once each, with no wait, until the server answers (`llm_server_down` in the audit log).
* Schema-validation failures have their own loop (`structured_retries`).
* The retries also cover the repair agent's turns and `omop-agent llm-check`.

**The answer journal** (`llm/resume.py`). `design_etl` wraps its client in
`AnswerJournal(ws, "design")`. Each validated answer is written to
`work/llm_answers/design/<sha256>.json` (folder 0700, files 0600), with the answer and the digest of
its request but not the prompt.

* The digest covers the provider's `answer_identity()` (provider, configured model, endpoint,
  request settings, never a key), the stage, key, prompts and output schema. For
  `openai_compatible` the identity also holds the model the server reports serving, because
  llama-server answers with the model it loaded whatever the request names. If the server does not
  report it, nothing is kept or reused.
* A table's prompt lists the tables drafted before it, so a resumed run reproduces the same prompts
  and continues where the failure was.
* The journal is emptied when the design is saved, and at the start of a run with `--redesign` or
  `--fresh`. That request is recorded first (`discard_answers` in `pending_run.json`), so a run that
  cannot empty the journal stops, and the next one tries again before it could reuse anything.
* `omop-agent design` records a pending redesign with the digest of `etl_spec.yaml`, so a plain
  `run` after a failed `design` continues the draft. If the spec on disk has changed since, `run`
  uses it, drops the request and logs `redesign_dropped`.
* The journal's folders must not be symbolic links. An unreadable or mismatched entry is a miss,
  logged as `llm_answer_unreadable`. A reused answer is logged as `llm_answer_reused` and makes no
  `llm_calls/` record, since nothing was sent.
* `replay` and `none` do not take part, and the repair agent's runs pass through.

### The order of the build steps

`compile_spec` gives every step a sort key (the load-order index of its table, a band, a
sequence) and sorts on it: band 0 holds a table's writers (its mappings in spec order, then its
custom SQL), band 1 the steps the build adds for that table, and band 2 the route block. Custom
SQL for a table without a mapping runs at that table's place too. The full order:

| # | Steps | Kind | Why here |
|---|---|---|---|
| 1 | `person_map`, `person_map_2`, ... | id_map | Every insert finds person ids through the map. Retired keys get their ids back first, then new keys are numbered after the largest id ever given. One step per extra person source, so a failing source loses only its own keys. |
| 2 | `visit_map`, `visit_map_2`, ... | id_map | The same for visits, before any insert. The runner then ANALYZEs the id maps, so the joins are planned with fresh statistics. |
| 3 | `location`, `care_site`, `provider` | insert, custom | Tables that others refer to come first. |
| 4 | `person`, `person_2`, ..., person custom SQL | insert, custom | Values are converted and the required-field rules applied inside each insert, so a person dropped for a NULL birth year is gone before the next step. |
| 5 | `person_map_prune` | prune | Retires the keys without a person, so the person join drops the records of people who were not loaded. It always runs: retiring is reversible. |
| 6 | `visit_occurrence`, `visit_occurrence_2`, ..., custom SQL | insert, custom | After the person pruning, so visits of people who were not loaded are dropped. |
| 7 | `visit_map_prune` | prune | Records each loaded visit's person in the map, then retires the keys without a visit. It comes before the records, which link only to a visit of their own person. |
| 8 | `visit_detail` | insert, custom | Needs the visits. |
| 9 | `condition_occurrence` ... `observation`, `death`, `note`, `specimen` | insert, custom | The records. |
| 10 | `route_prepare`, `route_<table>` | route, not blocking | After every writer of the six event tables. Before `cost`, `fact_relationship` and `episode_event`, which refer to records; before the observation periods from records and the fill, which read them; before the eras, which read the condition and drug records where they end up. |
| 11 | `payer_plan_period`, `cost` | insert, custom | After routing, so a cost refers to a record where it ends up. |
| 12 | `observation_period` mappings or custom SQL, or the step that derives periods from the records (`from_events`) | insert, custom, derived | After routing and death: periods from the records read the routed tables. |
| 13 | `observation_period_merge` | merge | After the last writer of `observation_period`. It reads `death`, whose writers all come earlier. |
| 14 | `observation_period_fill` | derived | With `table_mapping` only. After the merge: it fills only persons left without a period, and cannot move the release date. |
| 15 | `condition_era`, `drug_era` | derived, not blocking | From the condition and drug records as routed and de-duplicated. Spec SQL that loads an era table runs here instead of that table's step, as an ordinary insert or custom step: it blocks, and its errors fail the build like those of any spec SQL. |
| 16 | `episode`, `episode_event`, `fact_relationship`, `metadata` | insert, custom | Tables of links come last, when ids are final. |
| 17 | `cdm_source` | metadata | Reads the release date the merge stored in `etl.build_facts`. |

The demo spec compiles to `01_person_map 02_visit_map 03_person 04_person_map_prune
05_visit_occurrence 06_visit_map_prune 07_condition_occurrence 08_drug_exposure 09_measurement
10_death 11_route_prepare 12_route_condition_occurrence 13_route_drug_exposure
14_route_measurement 15_observation_period 16_observation_period_merge
17_observation_period_fill 18_condition_era 19_drug_era 20_cdm_source`.

A step runs in its own transaction, so a failing step is reported and the others still load. A
step whose `requires` (a table or a step) failed or was skipped is skipped too (an era step after
a failed load of its event table; a route step after `route_prepare`). The route and era steps
are not blocking (`TableLoadResult.blocking`): their errors are reported, and the build is still
checked. After every step that wrote rows the runner ANALYZEs the tables it wrote.

### How a mapping compiles

The `SELECT` of a mapping's `INSERT` has layers. Each one is fenced with `OFFSET 0`, so
PostgreSQL neither merges them nor evaluates a value twice:

1. **Source rows.** The mapping's `FROM`, joins and `WHERE`, the id-map joins, every
   `column` / `expression` / `constant` / id value, and the code of every lookup (`_k1`, ...).
   Each value is computed once per source row, and the tolerant conversions count, per field,
   the values they could not read.
2. **Required values.** A required field that comes out NULL follows the CDM convention
   (`etl/policies.py`, derived from the CDM v5.4 field list) instead of failing the whole table
   on its NOT NULL constraint:

   | Required field | NULL becomes | Counted as |
   |---|---|---|
   | a concept (`*_concept_id`) | 0 | `defaulted` |
   | `visit_end_date`, `visit_detail_end_date`, `drug_exposure_end_date` | the start date | `defaulted` |
   | `observation_period_end_date` | `9999-12-31`: the episode is still open (the merge ends it) | - (the merge counts open episodes) |
   | any other: start and event dates, `year_of_birth`, `death_date`, `note_text`, ... | the row is dropped | `required_null` per field, `row.dropped` |

   This layer is left out when no required field is computed from the source.
3. **Lookups.** The vocabulary and `source_to_concept_map` joins on the layer-1 codes,
   `auto_id` and `null` fields. A code with several targets inserts several rows, but the counts
   above are per source row.
4. **One row per key** (`person`, `death`: one per person; `visit_occurrence`: one per visit and
   person). The layer-3 rows become the candidates of one statement that keeps the best row of
   each key and returns its statistics (see "One row per key").

The counters are transaction-local settings (`omop_agent.<category>__<field>`) that the
helper functions in the ETL schema (`etl/functions.sql`: `omop_count`, `omop_drop`,
`omop_default_int`, `omop_derived_date`, `omop_derived_ts`) increase, only for the rows they count.
The runner reads them at the end of the step into `TableLoadResult.value_counts`, and
`retained_rows` is the rows that survived the id-map joins (`id_retained_rows`) minus the
dropped rows. So `etlRecordRetention` and the fatal `etlRecordLoss` see the drops.
`create_etl_tables` installs the functions with a version stamp: a version change must be
installed once by their owner, and a build role needs EXECUTE on them (PUBLIC by default). Spec
SQL may not call them (`sqlguard.py`).

### Session settings

Spec SQL runs in the build, in the vocabulary stage, in the repair agent's counts and in the
validator's `EXPLAIN`s. Each of them pins the same settings first (`etl/session.py`), so a value
reads the same everywhere, whatever the server's defaults: DateStyle `ISO, YMD` (a day-first text
such as `'31/12/2020'::date` is an error, not a guess; with a two-digit year, `'31/12/20'::date`
is read year-first, as 2031-12-20, so such a cast needs `to_date` with the template; field
conversions are tolerant and give NULL instead), `standard_conforming_strings` on, the time
zone `etl.timezone` when it is set, and the latest date a partial date may be completed to (the
configured `cdm_source.source_release_date`, else the current date). The files in `sql/` start
with these settings as comments.

### Id maps

The id maps are kept across re-runs, so a person keeps the same `person_id`, and no id is
given to another key. After `person` and `visit_occurrence` load, map entries for people or
visits that did not become a row (filtered out by the mappings, or a failed load) are retired
to `etl.person_map_retired` / `etl.visit_map_retired`, so events can't point at them; a retired
key that returns gets its old id back, and new keys are numbered after the largest id in the
map or retired. The visit pruning step also records
the person each loaded visit belongs to (`visit_map.person_source_value`; for a visit key loaded
for two people, the smaller person key, so the choice is the same on every run). The build
re-validates the spec first, because it may have been edited by hand. Retention is measured
before vocabulary fan-out (`TableLoadResult.retained_rows`), so one-to-many mappings can't hide
dropped records.

**Several key sources.** Besides `person_key` / `visit_key`, every `person` and
`visit_occurrence` mapping whose key is not the key expression over the key table
(`compiler.key_sources`) adds the keys of its rows (its `FROM`, joins and `WHERE`) to the id map
in its own step (`person_map_2`, `visit_map_2`, ...), restored and numbered like the others, so
one failing source loses only its own keys. A key found in two sources is one person (visit):
the validator warns about keys from another table without a prefix, about a mapping on the key
table that writes the key in another form, and about a record's visit key whose shape matches
no visit source.

**Visit links.** A record's `visit_occurrence_id` joins the visit map on the key *and* on the
row's person (`visit_map.person_source_value = person_map.source_value`), so a record never
points at another person's visit. The retained-row count of each such mapping classifies its
rows in the same pass (`stats["visit_links"]`): with a key, linked, naming another person's
visit, or filtered: no loaded visit, but a key of a visit mapping's source rows (read before
its filter, so a filtered-out or dropped visit counts here, while a `visit_key` that no visit
mapping writes and keys of an older spec do not). The rest name a key that no visit mapping
reads.

### One row per key

`person` and `death` keep one row per person, and `visit_occurrence` one row per visit and
person (`compiler.ONE_ROW_PER`), whichever mappings load them. The layer-3 rows become the
candidates of one statement (`WITH cand AS MATERIALIZED ... picked ... ins AS (INSERT ...)
SELECT <statistics>`). Among the rows of a key the mapping's `dedup_order` wins (an `ORDER BY`
list over the aliases, ranked in layer 1 and read tolerantly; `NULLS LAST` is added to every
item that does not say where NULLs go, so a missing or unreadable value never wins), then the
table's default (for death a date known to the day before one completed from a year or month,
then the latest date), then the most complete row (a concept 0 counts as missing, so an unknown
sex never wins over a known one), then an md5 hash of the source row's text (computed where the
source table is scanned, in a fenced subquery, so wide source rows are not carried through the
joins and sorts; compared byte-wise, `COLLATE "C"`): the choice is deterministic and prefers no
value. A visit takes the earliest start and
the latest end of its rows (window `MIN` / `MAX`), where the patient came from as in its first
row and where they went as in its last (`FIRST_VALUE`). Rows with a NULL drop-policy field are
gone in layer 2, so they never win. A key an earlier mapping loaded is skipped (an anti-join
outside `DISTINCT ON`); a visit key shared by two people gives two rows, so `isPrimaryKey` still
fails. The statement returns `inserted`, `source_rows_kept`, `keys`, `duplicate_rows`,
`already_loaded_keys`, `conflict_keys` (rows that disagree on sex or birth year, the date of
death, or a visit's person, among themselves or with the row an earlier mapping loaded),
`undecided_keys` (person and death: keys whose best-ranked rows still disagree), `fan_out_keys`
(a code with several concepts) and, for visits, `gap_keys` (visits whose rows are separate
stays) into `TableLoadResult.stats`. A NULL (`null`) field is a typed NULL, so it passes through
the candidates.

The checks report what the statement found (see "Quality gate and repair loop"): duplicates
(`etlDuplicateRecords`), conflicting keys (`etlKeyConflict`), keys with a code of several concepts
(`etlKeyFanOut`) and visit keys coarser than a visit (`etlVisitGrain`). Nothing is resolved
silently.

### Observation periods

With `observation_period: table_mapping` the mappings (or custom SQL) load one row per source
episode (residency, enrolment, follow-up), with a NULL end for an episode that is still open;
with `from_events` the build derives one period per person from their first to their last
record. After the last writer of `observation_period`, and so after `death`, the
`observation_period_merge` step replaces those rows by each person's periods, in one statement
that returns its statistics (`TableLoadResult.stats`):

* an episode is open when its end is NULL (loaded as `9999-12-31`) or a placeholder on or after
  2099-01-01. It ends at the source release date, or at the person's death when that comes
  first; an open episode that starts after the release date, or after the person's death, keeps
  one day. Real exits are never clipped. Periods derived from the records (`from_events`) are
  never open: the merge only renumbers them and derives the release date;
* the release date is `cdm_source.source_release_date` when configured. Otherwise it is derived
  from the data, without the build date: the k-th latest exit of the valid closed episodes,
  k = max(5, n / 10,000), so a few mistyped future exits do not move it (with too few closed
  episodes, the k-th latest start, then the earliest start). It is stored in
  `etl.build_facts` (emptied at the start of every build) and written to
  `cdm_source.source_release_date`;
* episodes that end before they start are dropped and counted; the others merge where they
  overlap or are back to back (DQD `measureObservationPeriodOverlap`: an end + 1 day = the next
  start), keeping the type of the first episode. Periods are numbered from 1.

The statistics are `episodes`, `inserted` (periods), `dropped_inverted`, `open_episodes`,
`open_closed_at_death`, `open_starting_after_death`, `open_starting_after_release`,
`exits_after_release`, `ending_from_release` (periods that end on the release date or later),
`persons_overlapping` (true overlaps, not adjacency), `persons_stale_open` (an open episode
followed by a later one), `persons`, `persons_without_period` (persons whose episodes were all
dropped), `release_date`, `configured` and `closed_episodes`; the report's ETL table shows the
episodes, periods, dropped and open episodes and the persons with overlapping or stale open
episodes. With `table_mapping` the `observation_period_fill` step then
gives every person without a period one from their first to their last record (not clipped), so
clinic-only persons and persons with only invalid episodes are observed; it returns `inserted`
and the `persons_without_period` before it. `etlObservationPeriodMerge` reports the episodes
whose dates the merge could not use as written: those dropped, and those loaded as open because
the mapping could not read their exit date (convention, 5%; a fatal `etlRecordLoss` copy when
more than 100 - `min_record_retention_pct` percent are dropped), with the other statistics.
`etlSourceReleaseDate` (convention, threshold 0, not repairable) fails while open episodes end on
a derived date (set `cdm_source.source_release_date` to the extract date), or when episodes start
(open) or end after a configured date (stale); it is fatal when the derived date is after the day
of the build (placeholder or mistyped exit dates). When the build derived periods (the fill, or
`from_events`), `measurePersonCompleteness.observation_period` counts persons without a valid
episode and without a record: it still blocks, but is not sent to the repair agent. The repair
agent may not change which episodes are open: an edit of the end date that opens episodes with
real exit dates, or gives open ones their start date, is refused (the dry run, and the
validator's end-date rules), and the build history counts the valid episodes the merge took (not
the merged periods, which a fix of an episode's dates can join).
`withinObservationPeriod` (characterization, 5%) counts the records of each event and era table
whose start date lies in no period of their person.

### Routing by domain

The CDM puts a record in the table of its standard concept's domain, but a spec maps each source
table to one table (an ICD-10 diagnosis list also holds observations such as Z34.9 and
procedures). With `route_by_domain: true` (the default) the build moves the records after every
writer of the event tables, in a block of generated steps after `specimen` and before
`payer_plan_period`, `cost`, the observation periods and the eras, which read or refer to the
records where they end up (`etl/routing.py`):

* `route_prepare` stores the largest id of each of the six event tables in `etl.id_high_water`;
  then one `route_<table>` step per table the spec loads among `condition_occurrence`,
  `procedure_occurrence`, `drug_exposure`, `device_exposure` and `measurement` deletes the
  records whose standard concept (`*_concept_id`, not 0) belongs to another of the event domains
  Condition, Procedure, Drug, Device, Measurement and Observation, and inserts them into that
  domain's table, in one statement. `observation` is a destination only (DQD has no `fkDomain`
  on `observation_concept_id`). A concept of any other domain (Meas Value, Unit, Type Concept,
  ...) is never moved, so `fkDomain` keeps reporting it, and neither is a record with concept 0;
* fields are carried by role (`cdm.spec.EVENT_FIELD_ROLES`: start date, type, source value,
  visit, ...). `drug_exposure_end_date` takes the start date when the record has no end; a
  quantity becomes an integer only when it is one (`CASE WHEN q = trunc(q) AND q BETWEEN ...`,
  so a fraction, NaN or overflow gives NULL instead of failing the step). A value the
  destination has no place for (a measurement's range or operator, a drug's days_supply) is
  dropped and the moved rows that had one are counted. A measurement with a result
  (`value_as_number`, `value_as_concept_id` or `value_source_value`) whose concept is a
  condition, procedure, drug or device goes to `observation`, which keeps the result;
* a moved record gets an id after the larger of its destination's largest id and the one stored
  before routing, so an id that a move freed is never given to another record;
* the misplaced concepts are found from the distinct concepts of the table: by an indexed lookup
  when `vocab.concept` has an index on `concept_id` (the runner probes it; `load_vocabulary`
  creates the vocabulary indexes also when the vocabulary was loaded by someone else), else by a
  hash join of the concept table.

Each route step returns one row per destination and domain (`TableLoadResult.moved`); the report
lists them ("Records moved to the table of their concept's domain"), and `etlDomainRouting`
(characterization, never failed) reports them per step. Route steps are not blocking: when one
fails, the records stay where they were loaded and the error is reported (`etlStepError`,
convention, not sent to the repair agent), and the table's `fkDomain` failure is not sent to the
repair agent either. A mapping that routes by hand (a WHERE or inner join testing
`{vocab}.concept` `domain_id` against an event domain, or the same codes of the same rows as
another mapping of its source table into another event table) loads records twice: the
validator warns, the repair agent may not add one, and each build reports it as a failed
`etlHandRouting` (convention, not repairable). Every table the route steps can write is emptied
before each build, and a destination counts as populated for the checks only when records were
moved there. Concept lookups for the main concept field of a routed table accept the other
domains of the table (`cdm.spec.ACCEPTED_DOMAINS`: a condition code may map to an Observation,
Procedure or Measurement concept, a procedure code to an Observation or Measurement concept, a
measurement to an Observation concept, a drug and a device to each other's domain): the mapper
finds the target domain's candidates as before and shows the best three of each other accepted
domain on top of them (one trigram retrieval per term serves all its domains; it runs first at a
higher similarity threshold, which a full vocabulary answers faster, and again at the normal one
for the domains whose pool it leaves short, so the candidates do not change), its exact and
lexical shortcuts pick only concepts of the target domain, and a model's choice of another domain
is never approved automatically. Fields that share a source vocabulary share one set (the union
over routed fields, the intersection over the others); the validator warns when a field can get
a concept of a domain it does not accept, and when the fields of one vocabulary expect different
target domains (then no concept of it is approved without a reviewer), when a mapping routes by
hand (a WHERE or inner join testing the domain of `vocab.concept` against an event domain), and
when two mappings of one source table read the same codes from the same rows into two event
tables, and the repair agent may not add either. Not
routed (by design): records out of `observation`, concept-0 records by their source concept,
and the value of a 'Maps to value' relationship.

### Eras

With `derive_eras: true` (the default) the build derives `condition_era` and `drug_era` with the
OHDSI era logic (the CommonDataModel / ETL-Synthea scripts), in one generated step each at its
table's place: after routing (the condition and drug records where they end up) and after the
observation periods. The records of one person and concept (for drugs: each standard Ingredient
of RxNorm or RxNorm Extension the drug rolls up to in `concept_ancestor`) that start at most 30
days after the earlier ones ended form one era, from the earliest start to the latest end;
`drug_era.gap_days` counts the days of the era no exposure covers. Records with concept 0, and
drug exposures with a negative `days_supply`, get no era. Where the published scripts are
undefined the build deviates: a condition that ends before it starts ends the day after it
starts; a drug exposure that ends before it starts ends after its `days_supply` (start +
days_supply - 1) when that is 1 to 365 days, else on its start; ties are broken by the record id
in both windows. On valid data the eras equal the published scripts (a test compares them,
`tests/fixtures/era_reference.sql`). Spec SQL that loads an era table (a mapping or custom SQL
with that target, or custom SQL with `INSERT INTO {cdm}.condition_era` / `drug_era`, also under
the schema's own name or unqualified) replaces the built-in step for that table, runs at that
table's place as an ordinary blocking step, and gets a validator warning. The build's own era
steps are not blocking (an error, such as a
vocabulary without `concept_ancestor`, is reported as `etlStepError`, convention, and the build
goes on without that table) and are skipped when a load of their event table failed. Their rows
are counted apart from the loaded rows (derived rows). `measureConditionEraCompleteness` (DQD),
`measureDrugEraCompleteness` (persons with an exposure that gets an era but no drug era) and
`measureDrugEraCoverage` (exposures that get no era: no ingredient, or a negative `days_supply`;
most are vaccines) check them. While `derive_eras` is on, no check of an era table is sent to
the repair agent, whether the build derived it or spec SQL loaded it in the build's place (a
person decides whether to keep such SQL), and the repair agent may not add a new mapping into an
era table (fix the condition and drug records instead). `dose_era` is not built: OHDSI publishes
no script for it.

### Tolerant conversion

Source columns are text, so field expressions convert them, and in PostgreSQL one value that
does not convert fails the whole statement. The compiler (`etl/tolerant.py`) rewrites every
`::date`, `::timestamp`, `::timestamptz`, `::integer` / `::bigint`, `::numeric` (and `CAST`),
`to_date(x, 'T')`, `to_timestamp(x, 'T')` and `{etl}.try_*(x, ...)` in `column` and `expression`
fields and in the mapping's `WHERE` into the counted helper functions
`omop_as_<kind>_at(field, policy, x[, 'T'])`, and then converts the field's value to its CDM type
the same way. A value they cannot read becomes NULL and is counted (`invalid`). Dates are read
strictly (31/02/2019 is invalid); a template separator matches any one separator (as in
`to_date`), a date-only template also takes a trailing time, ISO dates are read in any template,
and under ISO the year-first (`YYYYMMDD`, `YYYY/MM/DD`) and month-name (`5 Mar 2019`) forms are
read too. Words such as `today` are invalid. Floating-point casts are read as `numeric` (a later
integer conversion rounds halves away from zero, where `float8` rounds them to even).

A date with an unknown day or month (`00`, `97`-`99`, no day in the value such as `06/1975`
for `DD/MM/YYYY`, or a template without DD or MM) is completed by the field's rule
(`etl/policies.py`, `partial_policy`) and counted as `imputed`, or left NULL and counted as
`partial_null`: the start of a DQD start/end pair takes the first day, its end the last day
(a conversion in the end's expression of a column the start also reads takes the first day, so
`start + days_supply - 1` or `COALESCE(discharge_date, visit_date)` is not stretched), other dates
the 15th (`etl.partial_dates: reject` makes them NULL); birth and death dates follow
THEMIS (year and month of birth are kept, a missing birth day is the 1st and a year alone gives no
`birth_datetime`; a death date takes the last day). An imputed date is not later than the
configured `cdm_source.source_release_date` (else the build date). An offset (`Z`, `+03:00`)
converts the value to `etl.timezone` when it is set (`offset_converted`); unset, the wall clock is
kept as written (`offset_ignored`). Only offsets that are not the zone's own (unset: the
session's) are counted, since the zone's own changes nothing. A `::timestamptz` cast, and
`to_timestamp` with a `TZH` / `OF` template, keep the instant the offset gives; `to_timestamp`
with another template reads the wall clock as a timestamp does.

Constants keep their cast. Join conditions, keys and the `person_id`, `visit_id`, `vocab_code`
and `concept_map` expressions are evaluated as written (they are join keys); spec SQL may use the
uncounted `{etl}.try_date(x, 'T')`, `try_timestamp`, `try_timestamptz`, `try_integer`,
`try_bigint` and `try_number` there. The build's count queries use them for the `WHERE`, so they
stay parallel. No helper raises for any input value. Measured on 1M values (one core, as an
INSERT runs):

| values | time |
|---|---|
| ISO dates, or a numeric or month-name template with one-character separators (`DD/MM/YYYY`, `DD/MM/YYYY HH24:MI`, `DD-Mon-YYYY`): SQL fast paths | 1.2-2.7 s |
| ISO with fractional seconds or an offset (ODK `submitted_at`): SQL, PostgreSQL's own input functions after a strict check | about 6 s |
| any other template (`DD/MM/YY`, `DDMonYYYY`, `HH12 AM`, `TZH`), and invalid values: the PL/pgSQL parser `omop_walk` | about 13 s |
| the plain cast it replaces | 0.2-0.5 s |

The fast paths are SQL that PostgreSQL inlines into the statement, which it does only when the
value converted is cheap and not volatile (a column). For any other operand (one with a
conversion in it, say) the compiler writes the `*_once` form of the date functions
(`omop_as_date_once_at`), which reads the value in PL/pgSQL: about 2 s per 1M ISO values, about 13
s for another template.

The checks `etlInvalidValue` (per field and `where`; convention at 5% for date and required
fields; characterization for other fields, unless more than half of a field's values are
unreadable, then convention; characterization too for a required field none of whose rows was
left NULL, because its expression falls back to another value, as in
`start + COALESCE(days::int, 1) - 1`) and `etlPartialDate` (characterization, never failed)
report the counts, and the report lists every count per table and field ("Values not loaded as written",
with the defaulted values, the dropped rows and the offsets; counts below `min_cell_count` are
shown as `<k` in the shareable copy). A row the `WHERE` could not decide because a value in it is unreadable is left out, and
counted as a dropped record by `etlRecordRetention` and the fatal `etlRecordLoss`. The validator
warns about a conversion the build has to leave as written, and about casts in joins and keys; an
ISO cast (or `try_date` without a template) of a column profiled with a day-first or month-first
format, in a field, join, key or custom SQL, a date conversion of a column of day numbers,
and a strftime template such as `'%d/%m/%Y'`, are errors. So is a spec that reads a column whose
profile shows UTC ('Z' or '+00:00') or several time zone offsets while `etl.timezone` is not set:
the build would keep each time as written, so the times would not be on one clock. The error
stands even for an expression that converts explicitly (`::timestamptz AT TIME ZONE '<zone>'`,
which keeps the instant): such a column needs `etl.timezone`, and the design prompt says so. Offsets
too rare to list count towards "several" only next to a listed one.

## Mapping codes: the mapping memory

The mapping stage (`vocab/mapper.py`) searches the loaded vocabulary for candidates and lets the
model choose among them. The mapping memory (`vocab/memory.py`, `mapping.memory_path`) adds what
reviewers decided before. It is one SQLite file shared by the projects that name it, and it is used
in two ways with different trust ([decision 0005](decisions/0005-mapping-memory-reuse.md)):

* **Reuse** (`MappingMemory.same`). A term takes the concept reviewers chose for the same normalised
  description in the same source vocabulary, without a model call. The mapping is UNCHECKED (method
  `memory`) unless `mapping.memory_auto_approve` is true. Its confidence is the wording similarity
  of the term and the concept, and 1.0 only when it is approved automatically.
* **Retrieval** (`MappingMemory.similar`). The concepts of similar remembered terms, from any source
  vocabulary, join the candidates and the prompt's examples. An example from another vocabulary ends
  with "(approved for another source vocabulary)" and says nothing else about that vocabulary or
  project. When the model picks a concept the memory brought in and the term's own search scores it
  below 0.85 (`LEXICAL_MIN_SCORE`) or lacks it, the mapping is UNCHECKED.

The source vocabulary id is the label the project's design gave the field, not a code system.
Reuse across projects needs identical labels, and two projects that use one label for different code
systems still match.

**Whose text goes into whose prompt.** A remembered description is source text from another project
([decision 0009](decisions/0009-sharing-remembered-descriptions.md)). It goes into a prompt only when

* the project that recorded it lets values reach a model, under a privacy review that is approved
  for what it sends now or is not needed (`values_to_llm`, set by `Pipeline.remember_mappings`);
* at least the receiving project's `privacy.min_cell_count` people had the term where it was recorded;
* the receiving project's own prompts stay on the site; and
* the recording project's privacy settings are still those its entries were recorded with.

Otherwise the prompt gets the concept without the text.

**When privacy settings change.** Each entry carries a fingerprint of the settings that decide
sharing (`privacy_fingerprint`, over the settings named in `_SHARING_SETTINGS`, `llm.provider`,
`llm.on_premises`, `llm.model`, the server's address, and the rule and links by which people are
counted). `withhold_on_privacy_change` runs at the end of
`config.load_config`, which every command and the web app go through. When the fingerprint differs or
is missing, the project's entries are withheld until it records again.

* It reads the file first and writes only when an entry must change, waits at most two seconds for
  another process's write, and never creates the file.
* Each withhold, and each failure, is a warning on stderr and an event in the project's audit log. A
  failure does not stop the command, and the next load tries again.

**Where a project recorded.** `work/mapping_memory.json` keeps the memory path and key of the last
recording, and the audit log names each file written (resolved path, device and inode).

* A recording first withholds the project's earlier entries, in a transaction of its own, in the
  current file and in every file so named that it finds again. Then it saves the location, then it
  writes the entries. A replacement that fails therefore leaves them withheld.
* A location that cannot be saved, or a location file that cannot be read, stops the recording with
  nothing written.
* A failed recording says in the log and the audit event whether the earlier entries are withheld.
  Whatever it could not confirm counts as still offered.

The file holds reviewed descriptions and reviewer names, so other accounts get no access to it.
Mapping opens it read-only, so a site can share it through a group or mount it read-only. Only a
recording creates or upgrades it, in one write transaction.

## Quality gate and repair loop

The built-in checks re-implement the Data Quality Dashboard field- and table-level checks in
PostgreSQL. Names, thresholds and severities are read from DQD's own v5.4 metadata (bundled in
`resources/ohdsi`), so results line up with DQD. DQD checks the built-in engine doesn't
implement are listed as not applicable, and so is each empty table, as a single summary row.

The tool adds checks of its own for what the build does (`quality/checks.py`). The ETL-level ones
carry the step's label, so a second mapping into a table gets its own key
(`etlRecordRetention.measurement.measurement_2`):

| Check | What it counts | Severity, threshold | Given to the repair agent |
|---|---|---|---|
| `etlStepError` | a step that failed | fatal; convention for a route or era step | only for a step that runs spec SQL (a mapping, custom SQL, or an id map of a mapping's keys) and did not fail for a missing privilege |
| `etlRecordRetention` | source rows of a mapping not kept after the person and visit joins and the required-field rules; rows its own filter or inner joins leave out are not counted, except those the filter could not decide | convention, 5% | yes |
| `etlRecordLoss` | the same, when more than 100 - `quality.min_record_retention_pct` percent are lost (default: half) | fatal | yes |
| `etlInvalidValue` | values a conversion could not read, per field and for the `WHERE` | convention, 5%, for date and required fields; characterization for other fields (convention when more than half are unreadable), for a required field whose expression gave every row a value, and for the `WHERE` | yes |
| `etlPartialDate` | dates with an unknown day or month, completed or left NULL | characterization, never failed | no |
| `etlRequiredFieldNull` | rows dropped for a NULL required value, per field | convention; 0 for `person` (a dropped person takes their records along), 5% elsewhere | yes |
| `etlDefaultedValue` | NULL required values given the CDM default | convention, 5% | yes |
| `etlDuplicateRecords` | rows that lost to another row of their key | convention, 5%, for `person` (many mean a source of another grain); characterization otherwise | no |
| `etlKeyConflict` | keys whose rows disagree (sex or birth year, date of death, a visit's person) | convention, 0, for person keys whose best-ranked rows still disagree; characterization otherwise | person only (it can set a `dedup_order`) |
| `etlKeyFanOut` | keys with a code mapped to several concepts | convention, 0 | no |
| `etlVisitGrain` | visits rolled up from rows that are separate stays (a key coarser than a visit) | fatal, 5% | no |
| `etlVisitLinkage` | records whose visit key gives no visit of their own person (a key the visit mappings filtered out is not counted) | convention, 5% | yes |
| `etlVisitLinkLoss` | records whose visit key no visit mapping reads, when more than 100 - `min_record_retention_pct` percent | fatal | yes |
| `measureDuplicateDeaths`, `fkVisitPerson` | persons with more than one death; records whose visit belongs to another person (re-checked after the load, since custom SQL bypasses the build's inserts) | fatal, 0 | no |
| `etlObservationPeriodMerge` | episodes dropped because they end before they start, and those loaded as open because their exit date could not be read; a fatal `etlRecordLoss` copy as above | convention, 5% | yes |
| `etlSourceReleaseDate` | open episodes ended on a derived release date, or episodes after a configured one | convention, 0; fatal when the derived date is after the day of the build | no |
| `withinObservationPeriod` | records of an event or era table outside every period of their person (OMOP allows them) | characterization, 5% | no |
| `etlDomainRouting` | records each route step moved, and those that lost a value on the way | characterization, never failed | no |
| `etlHandRouting` | mappings that route records by hand while the build routes them (records loaded twice) | convention, 0 | no |
| `measureConditionEraCompleteness` (DQD), `measureDrugEraCompleteness` | persons with a condition (a drug that gets an era) but no era | convention, 0 | no |
| `measureDrugEraCoverage` | drug exposures that get no era (no standard ingredient, as vaccines, or a negative `days_supply`) | convention, 5% | no |

The run passes when no blocking ETL step errored (the route and era steps are not blocking), no
check with a blocking severity (default `fatal`) fails, and no check listed in
`quality.blocking_checks` fails (by default `measurePersonCompleteness` on `observation_period`,
because analyses in ATLAS need every person to have one). So a build in which a mapping loses
most of the rows left by its own filter and joins cannot pass (`etlRecordLoss`). That check does not
count the rows a mapping's own filter or inner join wrongly leaves out, except those the filter could
not decide. When the run does not pass, the repair agent gets the failures and a set of tools:

* `get_table_mapping`, `get_cdm_table`, `get_source_profile`: read context;
* `count_records`: counts only. The tool builds the query itself from typed filters, with bound
  parameters, and `quality/counting.py` decides by the number of people what it may answer (below).
  Identifiers, patient keys and record ids can't be grouped or filtered.
  Vocabulary tables are reference data and are not suppressed;
* `update_field_mapping`, `replace_table_mapping`: change the spec. A change is applied only
  if it passes the SQL guard (`sqlguard.py`) and the PII and person-link rules, the checks that
  read no record, and the table still compiles and its SQL is valid (`PREPARE`d, never planned
  while the agent runs). An edit identical to the current mapping is a no-op.

The repair agent may not make a check pass by removing data. Adding or changing a `WHERE` filter,
adding an inner join, changing the source table, blanking a field and removing a field mapping are
refused, and the agent is told to leave such failures to a person. So are edits that change who
exists in the CDM or whose records are whose:

* a changed person_id expression in any table, unless the mapping cannot run at all (a misspelled
  key column, for example);
* a changed key of `person` or `visit_occurrence`;
* a new mapping into `person`, `visit_occurrence` or `death`, or a removed or changed filter of
  those tables;
* an edit that makes a record's visit key NULL where it was not (a blank or NA-marker key aside),
  which would hide records that lost their visit from `etlVisitLinkage`.

### What the agent is told, and when edits are counted

While the agent runs, no answer to an edit depends on a record
([decision 0010](decisions/0010-repair-edits-are-counted-after-the-run.md)). The edit tools answer
from the spec, the database catalog and the model's own input. `count_records` answers with counts
(on patient data, as `quality/counting.py` allows), with a refusal or
an error decided from the catalog and its input, or with one fixed text when its count's SQL fails
(`COUNT_RECORDS_FAILED`). An accepted edit is told whether it is counted, from the edit alone.

The end step (`end_of_round`) runs once per round, after the agent run, whenever the run ends in a
way that keeps edits: it returns, reaches its iteration limit, or the model fails part-way. For each
table mapping the round changed it runs the checks that read no record, then plans the SQL, then
counts.

| Outcome of the end step | What happens | Audit event |
|---|---|---|
| every check passes | the round's edits are kept, and the CDM is rebuilt | |
| a check or a count refuses an edit | every edit of the round is dropped, and `repairs.json` marks them `reverted`. The next round, on the same build, is told only that (`DROPPED_ROUND_NOTE`) | `repair_edits_dropped` |
| a changed table does not compile or cannot be planned, or a count fails on what it computes | the round is dropped and the repair loop ends (`RepairStopped`) | `repair_guard_failed`, with cause `plan_failed` or `count_failed` |
| the database cancels a check at its statement timeout | the same (`CheckTimedOut`), and the run goes on | `repair_check_timed_out` |
| the database cannot run a check otherwise (a lost connection, a lock, a missing privilege) | the run stops (`ToolStopped`), and the quality stage fails | |
| any other error | recorded, then raised, and the quality stage fails | `repair_dry_run_failed` |

The last three rows also hold for a check made during the run. The model is told about none of them.
Events and logs name an error by its type, never its text.

**What the counts refuse.** An edit is refused when it affects at least `privacy.min_cell_count`
records in one of these ways. Fewer give the same answer as none, as `count_records` shows such
counts only as `<k`; the edit is then applied, and the build counts what it drops.

* It makes a required value whose NULL drops the row (a start date, `year_of_birth`, `death_date`)
  NULL where it was not.
* It makes a record's visit key NULL.
* It opens closed observation-period episodes, or closes open ones on their start date. One
  placeholder exit date shared by at least `min_cell_count` episodes may become NULL, and an old
  fallback onto the start date may be removed. A correct fix of unreadable exits that gives episodes
  of one day is refused too, and left to a person.

**What is refused without counting:**

* An edit that gives such a required value a value of its own where the source has none (a literal,
  the build date). This is decided on one row whose source columns are all NULL, without reading a
  record. An expression that reads a table, or that cannot be evaluated on that row, is refused with
  a fixed text.
* An edit whose old and new mappings cannot be paired because an alias was renamed or removed
  (`_unpaired_issue`), and one whose count cannot be built.

An edit of a mapping that never loaded a record (it does not compile, or names an object that does
not exist) is not counted, and a changed key of it is not an identity change. Both are audited as
`repair_guard_skipped`. A repair tool that raises tells the model the error's type only
(`repair_tool_failed`).

**Which errors are about the SQL.** One rule decides it, `pii_reads.about_the_sql`, from the
SQLSTATE class. An error about the SQL keeps the check's answer; any other belongs to the database
and follows the table above. A refused permission is about the SQL only in the scope and identifier
checks, which run as `target.etl_role`, whose grants define the scope. Every other check runs as the
connection's role, which must be able to read everything the scope allows.

**Undo and stop.** When the build after a repair loads fewer rows into any CDM table than the build
before it (`_BuildHistory.lost_rows`), the spec before the repair is restored and rebuilt, the
repair loop ends, and the model gets no further prompt. Rows are counted as loaded per mapping,
before routing by domain, so a moved record is not a loss. A fix that rightly loads fewer rows is
undone too, and left to a person.

### What is never given to the agent

Its tools cannot fix the cause of these failures, or a person has to decide:

* errors of the steps the build generates (id-map pruning, routing, the observation-period merge
  and fill, eras, `cdm_source`), and errors a spec change cannot fix (a missing privilege of the
  ETL role: the error names the GRANT to run);
* the checks of the era tables while `derive_eras` is on (derived by the build, or loaded by the
  spec's own SQL in its place), and the three era checks;
* `measurePersonCompleteness` of a table that only receives moved records, `fkDomain` of a table
  whose route step failed, and `measurePersonCompleteness.observation_period` once the build
  derived periods (it still blocks);
* `isPrimaryKey` of `person` and `visit_occurrence`, and the checks marked "no" in the table
  above.

Nor may the agent route records by hand while the build routes them (a filter or join on the
domain of `vocab.concept`, or a second mapping of the same codes into another event table), or
add a mapping into an era table while `derive_eras` is on: such an edit is refused, because it
would load records twice, or replace the OHDSI era step.

The ETL is rebuilt and re-checked, up to `quality.max_repair_iterations` times. Each build is
scored. Losing data ranks below any number of failing checks, then come ETL errors, then blocking and
repairable failures. Data is lost when a CDM table loads fewer rows than before, keeps under 95% of
its records with a visit key or linked to their visit, or loses checks that applied before (era tables
and tables that only receive moved records are left out, since both follow the loaded records). An iteration that makes the score worse
is rolled back to the best spec, rebuilt, and its repairs are marked `reverted` in
`repairs.json`. `etl_spec.before_repair.yaml` keeps the spec as it was before automatic
repairs, and every change is recorded in `repairs.json` and the audit log.

With `quality.use_r_dqd: true` and R available (the `Dockerfile.r` image, or
`deploy/r/install_r_dqd.sh`), the official Achilles and DataQualityDashboard packages run once,
on the CDM the repair loop settled on, through a generated R script
(`quality/r/run_achilles_dqd.R`). Their results replace the built-in ones for the checks DQD
ran and feed the same gate; the report's engine reads `builtin+dqd`. If R is missing or fails,
the run says so and falls back to the built-in checks, unless `quality.require_r_dqd` is set,
in which case the run fails. Vocabulary coverage is measured again on the final build.

## Measured performance

`tests/perf/scale.py` builds synthetic HDSS-like sources with the build's own compiler and runner
and times every step (it is not part of the test suite). The machine: 4 virtual CPUs (Intel Xeon,
2.8 GHz), 15 GB of memory, a virtual disk, PostgreSQL 16.13 with its default settings
(`shared_buffers` 128 MB, `work_mem` 4 MB, two parallel workers per query). The vocabulary was a
full Athena download (6.5 million concepts, 40 million relationships, 77 million ancestor rows)
without the lookups by id that `load_vocabulary` indexes (`concept (concept_id)` among them), as a
vocabulary loaded by someone else can be: the route steps used their hash-join form. The times are
those of a second run, with the vocabulary in the operating system's cache. A first run reads it
from disk and is slower: on this disk, with 20,000 people, the first drug_era step took three
minutes and the second two seconds.

**One build with 1 million people** (1.05 million register rows, 5% of them second registrations,
half of those with another sex), 2.97 million visit rows (one visit in ten in two ward rows), 3
million diagnoses with ICD-10 codes of the vocabulary and 2 million prescriptions of 2,000 local
drug names:

| Step | Rows | Seconds |
|---|---:|---:|
| `person_map`, `visit_map` | 1.0 M and 2.7 M keys | 7 and 25 |
| `person` (one row per person, `dedup_order`) | 1.0 M | 23 |
| `visit_occurrence` (one row per visit and person, ward rows rolled up) | 2.6 M | 56 |
| `person_map_prune`, `visit_map_prune` | | 1 and 10 |
| `condition_occurrence` (`Maps to`, links to the visit of the same person) | 3.5 M | 29, of which 7 for the counts |
| `drug_exposure` (`source_to_concept_map`, visit links) | 2.0 M | 23, of which 5 for the counts |
| `route_condition_occurrence`, `route_drug_exposure` | 589,000 and 40,000 moved | 7 and 3 |
| `condition_era`, `drug_era` | 2.9 M and 1.3 M eras | 9 and 8 |
| the whole build | | 204 |
| the checks (737 results; the slowest, `measureDrugEraCompleteness`, 4.5 s) | | 149 |

The count queries of a record mapping (its source rows, and the rows it keeps with their visit
links classified, which reads the distinct visit keys of the visit source) take a quarter of its
step's time.

**A wide visit source** (`--wide 150`: 150 extra ODK-like columns in `clinic_visits`, mostly
skipped questions and short codes; 60,000 people, 178,000 visit rows): the one-row-per-key steps
break ties by an md5 hash of the source row, computed where the source is scanned, so the columns
no field reads never reach the joins and sorts. The `visit_occurrence` step took 4.5 s and the
whole build wrote 302 MB of temporary files, against 6.3 s and 479 MB when the row's whole text
was carried as the tie-break. The build steps run with `jit = off` (`etl.session`): the helper
functions' default cost puts large steps above the JIT thresholds, and compiling their plans
(plpgsql cannot be inlined) cost up to 3 s a step.

**Observation periods of 1 million people from 5 million residency episodes** (overlaps,
back-to-back moves, gaps, open and inverted episodes, a death for one person in 17, and 2 million
records): the `observation_period` insert took 21 s, the merge into 3.8 million periods 33 s and
the fill (556 people without a valid episode) 4 s; the whole build 99 s and its checks 48 s
(`withinObservationPeriod` under a second). Proposing how these four tables lead to a person took
17 s. Profiling them, with people counted for every value, took 157 s for the 5-million-row
residency table (three columns, two of them day-first dates), 40 s for the 2 million records and
35 s for the register.

**Candidate search of the vocab_map stage**, per local term, for 30 drug, 30 lab and 30 diagnosis
names, each with the other domains its field accepts (median and 90th percentile, in seconds):

| Terms (other domains) | No `concept_id` index | With the indexes of `load_vocabulary` |
|---|---:|---:|
| drugs (Device) | 4.1, 7.8 | 2.9, 6.0 |
| lab tests (Observation) | 3.3, 7.1 | 3.1, 7.0 |
| diagnoses (Observation, Procedure, Measurement) | 4.0, 12.2 | 3.8, 9.7 |

So a list of 1,000 local terms takes about an hour of searching on a full vocabulary, whatever the
model does. Most of it is pg_trgm rechecking the names and synonyms that share trigrams with a
short term (common trigrams match hundreds of thousands of them). The retrieval runs first at a
higher similarity threshold, and again at the normal one only for the domains whose pool that leaves
short. This halves the time of the drug terms, whose pools usually fill at the higher threshold. For
lab and diagnosis terms the other domains rarely do, so both retrievals run, and the first one adds
about a tenth to their time.

## Review gates, the web app and deployment

The pipeline stops up to five times:

* **people**: after the source is staged and before it is profiled, always;
* **privacy**: before the first call to a model not declared to run on your infrastructure
  (`openai_compatible` without `llm.on_premises: true`);
* **design**: after the ETL design;
* **codes**: before mapping, when a project that needs the privacy gate would send codes that its review
  did not show;
* **vocab_map**: after code mapping.

### Counting people

A source value may be shown to the model, a viewer or a reader of the shareable report only when at least
`privacy.min_cell_count` different people have it
([decision 0016](decisions/0016-the-privacy-limit-counts-people.md)).

* **The links** (`people.py`). `work/people.yaml` says for each staged table how a row leads to a person.
  `people_sql` turns that into the expression every count uses: the key without its capitals, punctuation
  and leading zeros (`person_key`), or the key reached through other tables. A row that leads to several
  people counts for nobody.
* **The gate** (`people_review.py`). Its digest covers the links, `min_cell_count`, the provider, the server's
  address, `llm.on_premises`, and the columns of each table that is not about people or whose warning was
  accepted. The statistics it rests on are deleted when a copy of the source starts and written when it ends, so
  an interrupted copy has no valid confirmation. `_people_gate` in `pipeline.py` accepts a recorded approval or an answer at
  the terminal, never `auto_approve`; only the demo passes `synthetic=True`. Serious warnings have to be
  accepted by name.
* **The test** (`privacy.common`). Counts carry `people` beside `count` (`ValueFreq`, `SourceTerm`,
  `MappingDecision`, the memory's entries). A value without it is not common, and a profile without the
  current `RULE` lists nothing and is made again.
* **By look** (`lookalike.py`). Dates of birth, names and long numbers are withheld at any count, and
  `ColumnProfile.withheld` keeps how many values each reason took.
* **What others than reviewers get** (`literals.py`, `outside.py`). The repair agent, viewers and the shareable report
  get a masked spec: a text or number that is not a listed common value reads `'<withheld n>'`. What cannot
  come from a row stays readable: 0 and 1, concept ids, date templates, lengths and units. In the
  repair agent's edits the constant is put back before they are checked (`Masks.restore_in`), but only in a
  comparison it was already shown in, and a CDM column that is loaded with a withheld constant cannot be
  counted by. The reasons and comments that the agent is not shown are kept where it changed no logic.
* **The repair agent's counts** (`quality/counting.py`). Filters compare only with common values. An answer
  is refused when fewer than `min_cell_count` people match, are left out by one of its filters, or make the
  difference to an earlier answer about the same table, across rounds and runs (`work/count_queries.json`).
  Every refusal reads the same. Answers are rounded to ten.

### The privacy gate

The reviewer sees the withheld columns and the profile text exactly as it will be sent. The digest
covers that text, the privacy settings, the LLM provider and model, and the server's address, so a new
source extract or a change to one of those needs a new approval. The review shows the address as scheme,
host and port. The digest also covers its path, hashed, because two tenants of a gateway can differ in
nothing else (`destination_id`). User, password and query are in neither.

`sends_to_llm` (`privacy_review.py`) decides whether the gate applies. It is false only for
`replay`, `none`, and `openai_compatible` with `llm.on_premises: true`. The server's address is never
taken as proof ([decision 0002](decisions/0002-on-premises-is-declared.md)); it feeds only advisory
warnings (`on_premises_warnings`). A skipped gate writes a `privacy_review_not_needed` audit event
with its reason and destination, and the report, `status` and the web app give the declaration as
the reason.

A credential for the model server is sent only over https, or over http to this machine, unless the
project sets `llm.allow_http_key` ([decision 0011](decisions/0011-model-server-credentials.md)).
Credentials in a URL are also kept out of logs: httpx logs each request with its full URL at INFO, so
`llm/base.py` sets its logger to WARNING whatever the root logger's level.

### The design gate

Before the gate asks anyone, `design/gate.py:check_design` validates `etl_spec.yaml` as it is on
disk, with the database, and writes the result to `design_issues.json` for the web app. A spec with
an error does not pass, whoever the approver is
([decision 0003](decisions/0003-design-errors-block-the-gate.md)): the design stage is marked
`failed`, a `design_blocked` event is audited, and the run stops with `SpecInvalid`.

* After the approver answers, the gate compares the spec on disk with the one it checked. A spec
  that changed meanwhile is checked and put to the approver again, three rounds at most. The
  terminal prompt records its approval of the checked spec only.
* The check fails closed. A spec that does not load, a database that cannot be reached, a lock wait
  longer than `LOCK_TIMEOUT_MS`, any exception from the validator (only its type is shown; the
  traceback goes to stderr and a `design_check_failed` event) and a check the validator could not
  run (`validate.UNCHECKED_PREFIXES`) all block. Other warnings do not.
* In a run, the mapping stage maps the spec the gate checked. `omop-agent map` on its own runs the
  same check first. The build validates the spec again (`Pipeline.validated_spec`), because it may
  have been edited by hand since.
* `omop-agent approve design` and the web app's approve button go through `gate.approve_design`. Both
  refuse while a web job of the project is queued or running, or while another run holds the run
  lock. The lock is held while the spec is checked and its approval recorded, so neither can approve
  a spec with errors or run the check beside a build.

### How a gate decides

* `omop-agent run` asks at the terminal. `--yes` skips all gates but `people` (for CI), and the report
  then says the run was not fully reviewed. It does not skip the design check.
* `omop-agent run --recorded-approvals`, and every run started from the web app, continue only when
  a reviewer approved what the gate shows *as it is now*. `approvals.py` stores each approval in
  `work/approvals.json` with a sha256 digest. For the design, the digest covers the validated spec,
  so formatting and comments don't count. For the mappings, it covers each term's target concept and
  status. A hand edit, a redraft, a repair, a changed mapping or a new source code changes the
  digest, and the run stops with status `waiting_review`. A copy of what was approved is kept under
  `work/approvals/`, so the web app can show what changed.

A stopped run is continued by a plain run. What the stopped run was asked to redo (start over,
redraft the design, map again) is kept in `work/pending_run.json` until that step has run, so
stopping at the privacy review, which comes before that work, doesn't lose the request.

Every gate writes a `review_gate` audit event (approved, skipped, stopped or not checked). The
report's Reviews table is built from those events and the approvals, and a PASSED verdict
carries a "Not fully reviewed" caveat when a gate was skipped, the repair agent changed the
design after it was approved, or mappings nobody reviewed (`UNCHECKED`) were loaded.

### The web app

The web app (`omop_agent/web/`, FastAPI with server-rendered Jinja pages) is an interface to
the same files the command line uses, not a separate system:

* Mapping edits change cells of `mappings/<vocabulary>.csv` (`vocab/review.py:update_review_row`,
  under a file lock), exactly as a spreadsheet edit would. `import_review` applies them on the
  next run. Each edit records `reviewed_by`, `reviewed_at` and `review_note`, which are carried
  into `decisions.json`.
* Runs are separate processes (`web/worker.py`) that hold `work/jobs/run.lock`, one per
  project. Their records and logs are in `work/jobs/`. Mapping edits are refused while a run is
  in progress, and forms carry the state the reviewer saw (expected concept and status, gate
  digest), so nobody approves or overwrites a change they did not see.
* Accounts (`web/users.py`) are local, have three roles (viewer, reviewer, operator) and are
  managed with `omop-agent users` on the server. Sessions are signed cookies (strict SameSite,
  `Secure` behind HTTPS) that end when the account changes. Every form has a CSRF token. Pages
  load no external assets and no inline scripts, under a strict Content-Security-Policy.

**Sign-in.** Repeated failed sign-ins lock an account for every browser except the one it last
signed in from (`LoginThrottle`, `web/security.py`;
[decision 0012](decisions/0012-sign-in-limit-and-device-cookie.md)). A sign-in's outcome does not
depend on the sign-in log being writable, except that a successful one is refused (503) without its
record. A sign-out ends the browser's session even when the accounts file cannot be written; the
user is then told that the account's other sessions were not ended.

**Data files** ([decision 0013](decisions/0013-web-data-files.md)). `secret_key`, `users.json` and
`access.jsonl` are narrowed to 0600 at start (`narrow_file_mode`). When that fails, the app starts
and warns.

* The app does not start on a session key it cannot use (`load_secret_key`): fewer than 32
  characters, fewer than 8 different ones, not printable ASCII, or not a readable regular file. It
  never replaces the file. A missing one is generated.
* `users.json` is read only in the shape the program writes (`_accounts_problem`): accounts with all
  six fields, of the right types. Anything else is refused. The app and the `users` commands do not
  start on such a file, or on a link.
* While a running app cannot read the file, every page answers 503 "Sign-in unavailable", sessions
  are kept and a sign-out is offered (`accounts_unavailable`, `web/app.py`). A file that goes missing
  after the app has seen accounts is an outage too. A missing file at start, or one reset by hand to
  `{}`, is a first run.

**What viewers see** ([decision 0014](decisions/0014-what-viewers-and-shared-reports-show.md)).
Viewers see what the shareable report shows, because a run's free text can quote a record value. The
routes, not the templates, decide what a page receives (`sees_run_text` and the `*_for_viewer`
helpers, `web/app.py`). A viewer gets:

* the status and a fixed sentence for a job and a failed stage, and no run log;
* the design checks without their messages, and no reviewers' or approvers' notes;
* of an activity, only the fields in `AUDIT_VIEWER_FIELDS`. A field added later stays hidden until
  it is listed;
* terms that fewer than `min_cell_count` people have withheld, together with their candidates and concepts,
  and their counts as `<k`;
* the masked design, without YAML, changes, descriptions, reasons or questions;
* the withheld columns and the state of the privacy and codes reviews, not their text;
* the repair agent's unapplied edits without expression or rationale. An entry counts as applied only
  when it is a valid edit whose `reverted` is a JSON `false`;
* the shareable report in place of the full one, refused when it is older than the full one or was written
  before people were counted (`RULE_MARK`).

**Model errors.** The shareable report shows a model error by its type and a fixed sentence
(`_withhold_model_errors`, `report/inspection.py`), because its message comes from the model server.
A failed stage records `model_error` and `error_type` (`_error_kind`, `pipeline.py`), found through
the chain of errors behind the one raised; a chain that cannot all be read counts as a model error. A
stage error recorded without `model_error`, by an earlier version, is left out.

### Deployment

`deploy/` packages it for one server: an image with the CLI and the app (non-root), and
PostgreSQL 16 with `pg_trgm` and an application role that owns its database but is not a
superuser. The database is not published outside the compose network. See [deploy.md](deploy.md).
