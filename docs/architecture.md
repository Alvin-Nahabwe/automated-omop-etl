# Architecture

`omop-agent` automates the OHDSI ETL pipeline that data teams (for example at APHRC) run by
hand with White Rabbit, Rabbit-in-a-Hat, Athena, Usagi, SQL/R, Achilles and the Data Quality
Dashboard. The same stages remain, but each is either automated deterministically or drafted
by an LLM (an open-weight model the site hosts itself) and checked by code. A human can review
and edit every hand-off between stages.

```mermaid
flowchart LR
    SRC[(Source data<br/>CSV / database)] --> STAGE[Stage to Postgres<br/><i>text copy</i>]
    STAGE --> PROF[Profile<br/><i>White Rabbit</i>]
    PROF -->|privacy review| ANN[Interpret profile<br/><b>LLM</b>]
    ATH[Athena download] --> VLOAD[Load vocabulary]
    ANN --> DES[Design ETL<br/><i>Rabbit-in-a-Hat</i><br/><b>LLM</b> + validator]
    VLOAD --> DES
    DES -->|human review| VEVAL[Evaluate vocabulary<br/>coverage]
    VEVAL --> MAP[Map source codes<br/><i>Usagi</i><br/>lexical search + <b>LLM</b> rerank]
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
   types, counts, coarsened ranges and frequent values. Values seen fewer than
   `min_cell_count` times, and every value of a detected direct identifier (names, phones,
   e-mail, ID numbers, addresses, GPS, free text), are withheld by construction
   (`omop_agent/privacy.py`). Detection uses column-name rules (including common local ones
   such as `nupi`, `ccc_no` and the WHO verbal-autopsy name fields) and value patterns; a
   column the LLM labels as an identifier or free text is withheld from then on. Before the
   first call a reviewer approves the profile exactly as the LLM will see it (the privacy
   review, `privacy_review.py`). The repair agent can
   only count records through a tool that builds the query itself, withholds small groups and
   refuses identifiers. Database errors are redacted before they reach the model. Every prompt
   and tool result is stored verbatim in `work/llm_calls/` for audit; a model call whose record
   cannot be written keeps nothing from its round (if a stop ended the call, the round's edits are
   recorded as reverted and the stop takes its course; any other such failure is raised, after the
   round's edits are recorded as reverted, and fails its stage).
3. **Human in the loop at the right places.** What is sent to the LLM, the ETL spec
   (`etl_spec.yaml`) and the vocabulary mappings (`mappings/*.csv`, Usagi-like columns) are
   each reviewed before the pipeline moves on, unless `--yes` is passed. Spec and mappings are
   plain files; edits are picked up on the next step.
4. **Deterministic replays.** Every LLM call has a `(stage, key)` name. With
   `llm.record_dir` a live run is recorded; with `provider: replay` it runs offline. The demo
   and the test-suite use hand-written replays.
5. **Everything is audited.** `work/audit.jsonl` records stage transitions, LLM calls (with
   token usage), each review gate and its outcome, SQL errors and each repair made to the
   spec.
6. **The model runs where the data is.** The only live provider is `openai_compatible`, a
   model server the site runs (llama.cpp, Ollama, vLLM); `replay` and `none` run without a
   model. The hosted Claude provider (`llm.provider: anthropic`, the `anthropic` SDK, the
   `llm.effort` and `llm.use_fallbacks` settings and the `ANTHROPIC_API_KEY` variable) was
   removed on 2026-12-09 at the owner's request: the product targets institutions that keep
   health data on their own servers, and a second, hosted provider kept a second code path, a
   second set of privacy rules and an outbound host in every install for a use the product no
   longer supports. A configuration that still names it, or either of its settings, is
   refused when it is loaded (`LLMConfig._removed_provider`, `omop_agent/config.py`) with a
   message naming the change, instead of being quietly read as the default provider: a site
   that relied on Claude must choose and declare its own server, and its project is then
   gated like any self-hosted project (the privacy review until `llm.on_premises: true`). An
   `openai_compatible` server may still be remote (a tunnel, a gateway, a hosted API with the
   same interface), which is why the privacy gate stays and the declaration is the operator's.

## Stages and modules

| Stage | Module | Output |
|---|---|---|
| Stage source | `profiling/loader.py` | `src.*` text tables, `staging_manifest.json` |
| Profile | `profiling/profiler.py`, `profiling/render.py` | `profile.json`, `profile.md` |
| Privacy review | `privacy.py`, `privacy_review.py` | `privacy_review.json`, `privacy_review.md` |
| Interpret | `profiling/annotate.py` | `annotations.json` |
| Load vocabulary | `vocab/loader.py` | vocabulary tables |
| Design | `design/designer.py`, `design/validate.py`, `design/render.py`, `llm/resume.py` | `etl_spec.yaml`, `etl_spec.md`; `llm_answers/design/` while unfinished |
| Evaluate vocabulary | `vocab/evaluate.py` | `vocab_evaluation.json` |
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
written after the times. Shapes, offsets and listed values follow the small-cell rule: rarer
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

A mapping may read a direct identifier only in a person or visit key resolved through the id maps,
and in a join condition that links two tables on it. No value it loads into a CDM field may read
one (`loading_view` in `design/validate.py`), and neither may its filter, its dedup order or any
other join condition (`selecting_view`; decision of 2026-12-10 below). Which columns are identifiers comes from the reviewed
profile and `privacy.pii_columns`, and from the columns the model labelled as identifiers or free text
when it interpreted the profile (`privacy.apply_overrides`); the mapper and the repair agent also
apply the identifier name rules.

Decision (2026-12-09): the database decides what a loaded value reads. The SQL text is still
scanned for `alias.column` references first (`privacy.pii_references`), but SQL has other ways
to name a column, and a text scan did not converge in review. `pii_reads.py` puts the loaded
expressions in a temporary view over the mapping's tables, with the join conditions and the filter
left out, and reads the view's dependencies (`pg_depend`): PostgreSQL records each column the
stored query reads, however it was spelled. A read of a whole row is recorded there only for some
queries, so whole-row references are read from the stored query itself (`pg_rewrite`), and a
whole row of a table counts as a read of every column it has. Reads are counted in the staging
schema and in the ETL schema, where the id maps keep a copy of every source key: since a key may
read an identifier, a loaded value may not read those copies. Whatever the check cannot see
through is refused: a table outside the source, ETL and vocabulary schemas (the schemas spec SQL
reads), a view, a staging table the profile does not describe (which of its columns are identifiers
is not known), and any function other than PostgreSQL's own (created by `initdb`), those of the
extensions in `pii_reads.EXTENSIONS` (`pg_trgm`) and the build's helpers in the ETL schema
(the signatures `etl/functions.sql` defines, `_DEFINED_SIGNATURES` in `cdm/ddl.py`): any other
function, whoever made it and wherever it lives, may read tables its caller's stored query does not
show. The check trusts the roles that own those helpers and extensions, as the build does. Like the
validator's `EXPLAIN`, it first installs the helpers this release defines inside its rolled-back
transaction, so helpers left by an older release do not decide what is allowed. It runs whatever the
profile flags: the id maps' key copies are identifiers in every project. The SQL is read under the build's session settings (`etl/session.py`), so a server
default cannot change how it is lexed. The view is created as one prepared
statement inside a transaction that is always rolled back: nothing is executed or kept, and no
record is read. The check fails closed: when the view cannot be created, when a whole row of a
subquery or CTE is read as a value, or when a canary (a known whole-row read, checked on every
call) is not found in the stored query (a PostgreSQL release that stores queries differently), the
mapping is refused, not passed. It runs in the design validator once a mapping passes the scope
check below and `EXPLAIN`s cleanly (an error of the design gate), in the repair agent's edit check
after its `EXPLAIN`, and in the
mapper for each `concept_map` field and the unit values sent with measurement codes (a field that
fails is skipped and audited as `vocab_pii_fields_skipped`). The connection needs the right to create temporary objects (PostgreSQL grants it to
every role by default). Considered and rejected: a stricter text scan, and an allow-list of
expression forms (it would refuse much of what designs need).

Decision (2026-12-09): all of a mapping's SQL, not only the values it loads, may use only the
project's own schemas and the allowed functions, and the database decides this too (`mapping_scope`
and `key_scope` in `pii_reads.py`). The view holds every field, the joins with their conditions,
the filter, the dedup order (in the window the compiler writes it in) and the person and visit
keys. PostgreSQL records no dependency on its pinned objects (those initdb creates), so the
functions, operators, aggregates and tables the stored query names, the types of its values and its
row locks are read from it as well (with a canary on every call, as for whole rows). Refused
besides what the identifier check refuses: a table of the system catalogs, a volatile function (it
acts on state outside the row) other than the few that only make random numbers or read the clock
(`VOLATILE_ALLOWED`), the build's own volatile helpers (they keep the counts the checks read),
PostgreSQL's functions that read beyond their arguments, whatever their volatility
(`CATALOG_READERS`: other tables' rows by name, other sessions, the catalogs, statistics,
definitions, privileges, the server's settings and addresses, and the session's user and
transaction), and a row lock (`FOR UPDATE`, `FOR SHARE`). Also refused, by type
(`CATALOG_HANDLE_TYPES`): a value whose type names the database's own objects, holds catalog names,
prints role names or numbers transactions (the `reg*` types, `oid`, `name`, `aclitem`, `xid`), or
holds one through an array, a domain, a range or a composite's columns, and a value of a row type
of PostgreSQL's own tables and views. The types are those of every node in the stored query and
every type, OUT columns included, of the functions it calls. This refuses named text-search
configurations and encoding names too; `to_tsvector(x)`, which uses the session's configuration,
passes. Two tests generated from `pg_proc` fail when a PostgreSQL release adds a function that no
rule refuses and that is not judged: every STABLE function, and every IMMUTABLE one whose name
suggests the catalogs, the server or the session. The check runs as `target.etl_role`, as the
build's steps do, under the build's session settings. It runs before anything plans or runs the
same SQL, because an `EXPLAIN` evaluates some functions to estimate a filter and its errors can
go back to a model: first in the design validator (a mapping or
key it refuses, or whose SQL the database cannot read, is never `EXPLAIN`ed), in the repair agent's
edit check right after the static checks, in the build before any table is emptied (a refused
mapping's steps are not run), and before the coverage measure that runs the repaired spec. The SQL
guard (`sqlguard.py`) still refuses by name first; the two checks overlap on purpose. The guard
also refuses a fragment that leaves a comment, a string or a quoted name open at its end, or that
continues a string on another line: each fragment must be complete on its own. What the design
validator sends back to the designing model is redacted as the repair agent's errors are
(`redact_error`): a database error can quote a value.
Not done: a database role per project, which would stop by privilege what neither check names
(`docs/deferred.md`, row 39), and reading the compiled statement instead of one built from the
mapping (row 40).

Decision (2026-12-10): a mapping's filter, dedup order and join conditions may not read a direct
identifier either: they decide which records load, and what a model is told about a build depends
on that. `selecting_view` and `selecting_expressions` (`design/validate.py`) give the text check
and the database check (`pii_reads`) the filter, the dedup order (in the window the compiler writes
it in) and every join condition. Left out is a link: an operand of a top-level AND that reads
`a.x = b.y`, both names written bare, between flagged columns of two different staged source
tables. The AND of a `BETWEEN` is not a top-level AND, and a condition with an `OR` at the top
level, a `CASE` or brackets has no link left out. Which columns may link is judged by the reviewed
flags only (the profile and `privacy.pii_columns`, as the privacy review lists them:
`privacy.link_columns`, which every caller of the validator and the repair agent passes as
`link_columns`, a required argument with no default); the repair agent's name rules and
the model's labels widen what counts as a read of an identifier, never what counts as a link. The
profile text the designer and the repair agent read marks each identifier column a join may not
link on (names only; the privacy review's text carries no mark, so its digest does not move), and a
refused link names that column and the columns of the mapping's tables that may link. Joining records on a clinic's record
number stays possible; comparing it with anything else does not. The check runs where the
identifier check on loaded values runs, and now before the mapping is planned: in the design
validator a mapping it refuses, or cannot check, is never `EXPLAIN`ed, and in the repair agent it
runs right after the scope check, before the edit is planned or dry-run. A spec that used to pass is
refused at its next validation; the remedy is to stage the result of the test as its own column and
filter on that.

Decision (2026-12-10): quoted text in a database error sent to a model is kept only when it is a
real name: a CDM or ETL table or field, a profiled source table or column, or a schema
(`redact_error(message, *, known=...)` in `quality/repair.py`, with `known_identifiers`). Words
the model wrote (its SQL, its previous mapping, an alias, a filter value of `count_records`) no
longer count: an error that echoed one back would confirm a guess at a record value. The cost is
less specific errors: a hint naming `v.visit_date` comes back withheld, because `v` is an alias.

Decision (2026-12-10): a person or visit key, the spec's `person_key` and `visit_key` and every
mapping field of kind `person_id` or `visit_id`, is written only from column references, standard
text literals, `||`, COALESCE and casts to `text` or `varchar` (`key_grammar_issue` in
`design/validate.py`, applied by the validator to mappings and spec keys and by the repair agent's
`mapping_issues`). The grammar is an allowlist parsed token by token. A bare word that PostgreSQL
reserves is not a column (`KEY_RESERVED_WORDS`, checked against `pg_get_keywords()` by a test).
Every name must resolve to a column of a staged source table (a key names a source record; a
vocabulary or ETL table is never read by one, joined in or as the spec key's table): in a mapping it
is `alias.column` of a declared alias, over a key table (itself a staged source table) it is bare
(the visit id map reads the key table under an alias of its own), and it exists in the source,
compared as PostgreSQL reads the name, quoted or not (the validator with the profile or staging
catalog, the repair agent against the database). A bare alias is a whole row, and `alias.f` is
PostgreSQL's attribute notation for `f(alias)`, so neither is a column. A key is NULL wherever every
column it reads is NULL, so it is never a value no column gave: a literal is never NULL, `||` is
NULL when any part is, and COALESCE only when every argument is (a literal fallback would give every
record without the column one shared key, merging people). A COALESCE that falls back to a literal
is refused inside `||` as well, where it would key those records on the other parts alone. System
columns are refused (they change when a table is rewritten). Why: the build joins a key to the id
map (an inner join) and fills the map only with keys that are not NULL, so a key that tests a value
selects records, and a key may read a direct identifier. The alternatives were a key equal to the
spec key (it refuses 9 of the 16 key fields of the HDSS spec: a second source of people, COALESCE
fallbacks, prefixed admission numbers) and refusing only tests inside keys (a list of what is
refused, which a new construct passes). The rule is about the key expression; join conditions and
filters are judged by their own rules. A key is written with COALESCE where a part may be missing.
Normalising functions (`upper`, `trim`) never give NULL but are refused with the rest; a placeholder
key such as `NA` is staged as NULL by `source.na_values` instead of being turned into NULL in the
key.

Decision (2026-12-10): `redact_error` fails closed on the parts of a database error it cannot split
reliably. A record value can hold the text `DETAIL:` or `HINT:`, and the message arrives as one
string (`db.short_error` joins PostgreSQL's fields). So everything from the first `DETAIL:` is
withheld, a hint after it included, and a hint without a DETAIL is kept only when its start can be
trusted (one marker, quotes balanced on both sides, PostgreSQL's sentence shape, and a message
shorter than `short_error`'s limit: a cut can drop the quote that closes a value). Error text is
cut with `clip` (`omop_agent/textclip.py`), which ends a cut with "…", or, in the two places that
cut by hand (`_short` in the report, the web app's notice), marked with "…" the same way, so a cut
text never has the shape of a hint; a test generated from the source finds any other `[:N]` slice
(three or more digits, or a named constant), and the R log's line cut is marked the same way. The
markers are matched as words in any case. The Java driver, whose errors the R checks record, writes
its fields on indented lines of their own with labels translated to the JVM's language (`Detail:`,
`Détail :`, `詳細:`, `详细：`), so everything from the first indented line that starts with a short label
and a colon (ASCII or full-width) is withheld, a hint is kept only in an error of one line, and the
R summary never opens on such a line; the line DatabaseConnector writes before the driver's message
(`Error executing SQL:`) is not a field. The summary sent on is cut from R's error output only after
the whole of it is redacted, with the project's names kept (`known_identifiers`): the server prints
a value's line breaks as they are, so a cut made first could open inside a value. Line breaks are
made uniform first, and the output is redacted as if a line break came before it. R's error
output is the run's stderr alone, kept in memory and in `dqd/rscript.stderr`, so no line of the
output can move where it starts; never `dqd/rscript.log`, whose first part is R's standard output.
Each R run, and a check that finds R missing, removes both files first and writes the cause of
every failure there, after R's own output, on a line of omop-agent's own (a run stopped by a
signal is named by it in words, whatever R printed before; one that exits with an error status
without a word of its own, the JVM's start-up lines aside, says so in words, the status being in
the audit log; a failed run with no cause to give ends with `(end of R's output)`, so R's own last
line is never read as a cause). That line holds no value, so the summary shows it first, as written, and redacts
only R's output after it, which a withheld line of R's could otherwise take the cause with; the
summary is about that run; the files
are written whole or not at all, a file that cannot be written is recorded in the audit log with
why and is then absent, the summary being taken from the run's output in memory, and the run still
counts by its own outcome. Results that are not a list of checks, or hold none, are a failed run.
A fault of omop-agent's own while reading the results is raised once the logs are kept, not
reported as unreadable results. When the run's folder cannot be made or an earlier run's files in
it removed, or the R script cannot be written, no R run is made and the checks fall back to the
built-in engine, saying why. R's error output is always redacted as text that was cut: R cuts a long message itself
(`R_WarnLength`) and marks the cut in its own language, so the cut cannot be found. With the
older DatabaseConnector frame (`rJava::.jcall(..., "V", ...)`) the summary therefore stops at
that frame's first quoted argument (docs/deferred.md row 58). The run's log, which the web app shows to reviewers and operators as the job log,
carries the redacted summary, not R's output. Redaction withholds from the first doubtful quoted text through the last
quote of the text, or to the end of the text when the text was cut (by `clip`, by the caller, at
a field or hint marker, at a translated quotation mark, or R's error output): a cut
can fall inside a value, after a quote the value holds. A cut can also fall inside a value that
begins with a known name and a quote of its own, so after a cut the text after the last quoted name
is kept only when it is one of PostgreSQL's own phrases (`does not exist`, `violates not-null
constraint`, ...), and a hint only when nothing was cut. So when earlier output holds such text the
summary shows what came before it rather than the last error (docs/deferred.md row 58). The
patterns for whitespace and numbers start a match only where a run begins, so redaction time grows
linearly with the text (a test bounds it on runs of 30,000 characters). The R run also sets the JVM's language, display language and number format to
English, and clears a locale extension, script or variant the site gives (`JAVA_TOOL_OPTIONS`, after
any value the site gives), so the labels and the numbers in the driver's messages are English unless
the JVM's locale is set elsewhere (`_JAVA_OPTIONS`, R's `java.parameters`); the redaction does not depend on it, and is tested with the labels of every language the driver
ships. Numbers and hex outside quoted names are withheld (with `0x`, with a digit, or four
upper-case hex digits), because PostgreSQL prints some values unquoted (`chr`, `get_byte`, `unistr`,
byte sequences in an encoding error), and so are the names PostgreSQL prints without quotes (a
name with too many dots, a cross-database reference, an operator's name: a value cast to a name
type). An operator's name is printed as it was given, line breaks included, to the end of the
message, so an operator error is kept only when the rest of its message is, on one line, an
operator between types (`integer = text`): such a name holds no space away from a dot, so it
cannot be printed that way. A symbol alone is withheld, since a value can be one (`+++`, `+/-`). The quoting rules read English messages: from a translated
quotation mark on (a server whose `lc_messages` is not English), the rest is withheld. The cost is
that limits such as a `varchar` length, the numbers in the validator's own messages to the designing
model, and the hints of errors that also carry a DETAIL no longer reach the model.

### Resuming a design that failed part-way

Decision (2026-12-08). On a CPU-served open-weight model one design call takes 8-28 minutes and a
design is about 16 calls; a live run lost 67 minutes of answers when the model server was killed
(out of memory) during the fifth table, because the drafted tables lived only in memory and the
rerun drafted the plan and every table again. Two mechanisms, both provider-neutral:

* **Transport retries for short blips** (`llm.http_retries`, default 3). `OpenAICompatibleLLM._post`
  sends the same request to the same endpoint again after a refused connection or a connect
  timeout, or a connection that dropped or an HTTP 429/502/503/504 that came within 30 s
  (`QUICK_FAILURE_SECONDS`) of sending, waiting 5, 10, 20 s or the server's `Retry-After` (at most
  60 s). That is about 35 s in all: it covers network blips and a server that is briefly busy, not a
  model restart (llama-server sends no `Retry-After` with "Loading model"); a restart ends the call
  and the journal below resumes the stage. Not retried: 400 (context overflow), 401/403, 404, 500
  (assumed to come from the request itself, not checked against each server's source; a crashed
  server drops the connection instead), read timeouts, and a drop or gateway error after 30 s or
  more (the server had started on the answer: the same request would do that work again and may
  fail the same way, as an out-of-memory kill on a large table does). Worst case per call: about
  `timeout_seconds` + `http_retries` × 90 s. Once a call found the server unreachable through all
  its retries, later calls on the same client make one attempt each, with no wait, until the server
  answers (`llm_server_down` in the audit), so the stages that carry on without the model (mapping
  batches, annotation, repair) do not each wait out the backoff. Schema-validation
  failures keep their own loop (`structured_retries`). The retry is in `_post`, so it also covers
  the repair agent's turns and `omop-agent llm-check`. A server that stays unreachable through the
  retries during a revision call stops the design (the rerun resumes) instead of saving the mapping
  unrevised; only a replay with no recorded revision (`ReplayMissing`) still keeps the issue.
* **An answer journal** (`omop_agent/llm/resume.py`). `design_etl` wraps its client in
  `AnswerJournal(ws, "design")`: each validated answer is written, after the normal call returned
  it, to `work/llm_answers/design/<sha256>.json` (folder 0700, files 0600, holding the answer and
  the digest, not the prompt). The digest covers the provider's `answer_identity()` (provider,
  configured model, endpoint, request settings; never a key), stage, key, system prompt, prompt and
  output schema. For `openai_compatible` the identity also holds the model the server reports
  serving (`GET {base_url}/models` `data[0].id`, and llama-server's `/props` `model_path`), asked
  once per client through the same HTTP client as the completions: llama-server answers with the
  model it loaded whatever the request names. If the server does not report it, the identity is
  None and nothing is kept or reused for that call (asked again at the next call). So an answer is
  reused only for a byte-identical request to the same served model in the same project. Not
  covered: server settings outside the request (chat template, context size, sampling defaults when
  `llm.temperature` is unset); after changing them, `--redesign`. A table's prompt lists the tables
  drafted before it, so a resumed run reproduces the same prompts and continues where the failure
  was. The journal is emptied when the design is saved, and when a run is asked for `--redesign`
  or `--fresh`: at the start of that run, before any gate, after recording the request
  (`discard_answers` in `pending_run.json`), so a run that cannot empty it stops and every later
  run tries again before it could reuse anything. `omop-agent design` records a pending `redesign`
  before drafting, with the digest of `etl_spec.yaml` (or "absent") as `redesign_over_spec`, so a
  plain `run` after a failed `design` continues the draft; if the spec on disk no longer has that
  digest (written or edited by hand since), `run` uses it, drops the request and logs
  `redesign_dropped`. Each `omop-agent design` records the digest afresh, so asking again after
  editing the spec keeps the request. The check is on the bytes, not on who wrote them: a spec the
  repair loop rewrote or restored in the meantime (`quality/repair.py`, `Pipeline.build`) also
  drops a pending redesign (Deferred register, row 18). The journal's folders must not be symbolic links (`clear` fails, `lookup` misses, `store` skips); a symbolic-link
  entry is a miss. An unreadable or mismatched entry is a miss, logged as `llm_answer_unreadable`; a
  reused answer is logged as `llm_answer_reused` and makes no `llm_calls/` record, since nothing
  was sent. `replay` and `none` do not take part (`answer_identity()` is None), and `run_agent` is
  passed through: the repair agent's tool calls change the project as they run.

Not chosen: catching the error in `design_etl` and continuing with the tables that were drafted (a
design missing a table is not what the reviewer should approve), and journalling every stage's
calls (the mapper and repair agent have their own reuse rules: the mapping memory and earlier
decisions).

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
map or retired. (Versions before the retired tables deleted such keys, so the first build after
an upgrade can give a deleted key's id to a new key once.) The visit pruning step also records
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

The mapping stage (`vocab/mapper.py`) has no section of its own above; this records one decision
in it. The mapping memory (`vocab/memory.py`) is used in two ways, with different trust:

* **Reuse** (`MappingMemory.same(name, source_vocabulary_id)`, `_VocabMapper._reuse`): a term takes
  the concept reviewers chose for the same normalised description, and only from remembered
  entries of the **same source vocabulary**. The same words mean different things in different
  source vocabularies (a code system's own meaning of "Potassium" or "1"), and a lookup that
  ignored the vocabulary would carry an approval across them. The argument is required, so a
  caller cannot leave it out. The reused mapping is **UNCHECKED** (method `memory`) unless
  `mapping.memory_auto_approve` is true; the default was true before and is now false, because a
  person approved the concept for a term in another project, not for this one. Its confidence
  is the wording similarity of the term and the concept (as for `lexical`), 1.0 only when it is
  auto-approved. UNCHECKED mappings are loaded into the ETL while `mapping.use_unchecked_in_etl`
  is true, and the report flags them. A project's own remembered rows are treated like
  any other: after `--remap` they come back UNCHECKED and are confirmed again (`docs/deferred.md`,
  row 10).
* **Retrieval** (`MappingMemory.similar`, `_VocabMapper._recall`): the concepts of similar
  remembered terms join the candidates and the prompt's examples. This stays across source
  vocabularies: it offers candidates the model weighs and a reviewer sees. A prompt line whose
  remembered vocabulary differs from the term's ends with a fixed phrase, "(approved for another
  source vocabulary)", and nothing else about that vocabulary or project. When the model picks a
  concept that the memory brought in and that the term's own search does not support (its own
  search score is below `LEXICAL_MIN_SCORE`, 0.85, or it is absent), the mapping is UNCHECKED with
  a note unless `mapping.memory_auto_approve` is true. So by default a concept recalled from the
  memory without strong lexical support of its own is never approved automatically, by reuse or
  through the model. A recalled concept the term's own search scores at `LEXICAL_MIN_SCORE` or
  more can still be approved by the model at `auto_approve_confidence`.
* **The source vocabulary id is a label, not a code system.** It is the name the project's design
  gave the field (for example `SRC_DRUG`), so reuse across projects needs identical labels
  (`SRC_DRUG` and `SRC_MEDICATION` do not match), and two projects that use one label for
  different code systems still match. `docs/deferred.md`, row 9.

Decision (2026-12-09): a remembered description is source text from another project, so it goes
into a prompt only under that project's own rules. Each entry carries how often its project saw
the term and whether its project lets values reach a model (`values_to_llm`). That flag is set
only while the project's privacy review is not needed or is approved for what it sends now
(`Pipeline.remember_mappings`, which every path that records goes through). A receiving project
puts the text in a prompt only when the flag is set, the term was seen at least its own
`privacy.min_cell_count` times, and its own prompts stay on the site (`sends_to_llm` is false);
otherwise the prompt
gets the concept without the text. The flag is the project's setting when it last recorded,
cleared earlier when those settings change (the decision below); what the flag is used for across
projects is row 16. The file holds reviewed descriptions and reviewer names, so other
accounts get no access to it. Mapping only reads it, read-only, so a site can share it through a
group or mount it read-only; only a record creates or upgrades it, in one write transaction.

Decision (2026-12-14, the owner's): a project's "may be shared" flag is cleared when its privacy
settings change, not only at its next record. Only the project's own processes see its config, so
"when they change" means the next time any omop-agent command loads that config and finds settings
that differ from those recorded with its entries. Each entry carries a fingerprint
(`privacy_fingerprint`, `vocab/memory.py`) of what decides sharing: the `privacy` settings named in
`_SHARING_SETTINGS` (whether values reach a model, the small-cell threshold, which columns are
identifiers), and `llm.provider`, `llm.on_premises` and `llm.model` (whether the privacy review is
needed, and what an approved review covers). The settings are named rather than taken as the whole
`privacy` section, so a setting added to `privacy` later does not change any fingerprint; adding one
to `_SHARING_SETTINGS` changes every project's fingerprint, and so withholds every shared
description at the upgrade until each project records again, which a change must expect. The digest
of the named settings equals the one an earlier build of this decision recorded for the whole
section, so entries it wrote keep their fingerprints. One function, `withhold_on_privacy_change`, compares and clears; it is
called at the end of `config.load_config`, the one config loader, which every command that takes a
project config calls: each CLI command (through `_pipeline` or directly: `init`, `vocab-download`,
`status`, `approve`, `llm-check`, `show-spec`), the web worker (`web/worker.py`) and the web app's
project list (`web/projects.py`). It reads the file first and writes only when an entry must
change, waits at most two seconds for another process's write, and never creates the file. Each
withhold, and each failure, is printed on stderr as a warning and recorded in the project's audit
log; a failure does not stop the command, since loading a config must not fail on a shared file
another process holds, and the next load tries again. The project's workspace keeps where it last
recorded (`mapping_memory.json`: memory path and key; other keys are ignored), and the entries
written there are withheld when that location changes. A location file that cannot be read or
used is reported with its path and the remedy (check it, remove it, and the next record writes it
again), and a recording writes nothing while it stands; a recording first withholds the project's
entries in the memory, so nothing it stops on leaves them offered to other projects' prompts, then
saves the location before any entry is written: a location that cannot be saved stops the
recording, logged and audited, with nothing written. A recording first withholds the entries at the recorded
location when it is not the current one, and writes nothing while it cannot. Each recording that
succeeds names in the audit log the memory file it wrote (resolved path, device and inode) and the
key it wrote under: fields added to `audit.jsonl`, so `mapping_memory.json` keeps its format
(decided for row 57's fix, 2026-12-14). A recording first withholds the project's entries in every
file so named that it finds again, other than the current one, under the key each was written
under (a key that is another live project's own, as in a copied workspace, is left alone); one it
cannot withhold is logged and audited and does not stop it, since the audit log keeps it for the
next. A failed recording's `withheld` is true only when every such file was found and withheld and
the current file offers none: a file not found again, a record that names no file (an earlier
release's), a location no record names, an audit log that cannot be read and a line of it that is
not a JSON object all count as entries that may still be offered. A config load withholds in the
current file and at the location the workspace keeps. A missing fingerprint
counts as changed, and the reader enforces that by itself (`Remembered.text_allowed`), so entries
an earlier version wrote are withheld at once, everywhere, until their project records again. Any
difference counts, so a change that would not alter the decision (a reordered list, a new model
whose review is approved) also withholds until the next record: clearing errs toward withholding.
A recording withholds the project's earlier entries in a transaction of its own before replacing
them, so a replacement that fails leaves them withheld. When the shared mapping memory cannot be
written, a privacy change may not take effect at once; details are kept with the maintainers.

Consequences for existing sites are in the README, "Upgrading". Not changed here: the near-miss
similarity score, and the order of the small-cell check against reuse (`docs/deferred.md`, row 2).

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
| `etlRecordRetention` | source rows of a mapping not kept after the person and visit joins and the required-field rules | convention, 5% | yes |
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
because analyses in ATLAS need every person to have one). So a build that silently drops most
records cannot pass (`etlRecordLoss`). Otherwise the repair agent gets the failures and a set of
tools:

* `get_table_mapping`, `get_cdm_table`, `get_source_profile`: read context;
* `count_records`: counts only. The tool builds `SELECT g…, COUNT(*) AS n FROM <table>
  WHERE <typed filters> GROUP BY g HAVING COUNT(*) >= min_cell_count` itself, with bound
  parameters. Identifiers, patient keys and record ids can't be grouped or filtered.
  Vocabulary tables are reference data and are not suppressed;
* `update_field_mapping`, `replace_table_mapping`: change the spec. A change is applied only
  if it passes the SQL guard (`sqlguard.py`) and the PII and person-link rules, the checks that
  read no record, and the table still compiles and its SQL is valid (`PREPARE`d, never planned
  while the agent runs). An edit identical to the current mapping is a no-op.
  The repair agent may not make a check pass by removing data: adding or changing a `WHERE`
  filter, adding an inner join, changing the source table, blanking a field or removing a
  field mapping is rejected, and the agent is told to leave such failures to a person. So are
  edits that change who exists in the CDM or whose records are whose: a changed person_id
  expression (in any table, unless the mapping cannot run at all, e.g. a misspelled key column),
  a changed key of `person` or `visit_occurrence`, a new mapping into `person`,
  `visit_occurrence` or `death`, or a removed or changed filter of those tables. An edit that
  makes a record's visit key NULL where it was not (a blank or NA-marker key aside) is refused
  too: it would hide records that lost their visit from `etlVisitLinkage`.

While the agent runs, no answer to an edit depends on a record (the owner's decision of 2026-12-14,
"merge now, then count at end"): the edit tools answer from the spec, the database catalog and the
model's own input, and only checks that read no record answer an edit during the run;
`count_records` answers with counts (on patient data, totals and groups below
`privacy.min_cell_count` withheld), a refusal or an error decided from the catalog and its input,
or one fixed error text when its count's SQL fails. Decision (2026-12-14): a
changed table that does not compile or cannot be planned after the run ends the repair loop, as a
failed count does, rather than dropping the round (register row 108). The end step's checks,
the plan of each changed table and the dry-run counts, run after the agent run, once per round, on
every way the run ends that keeps edits (it returns, reaches its iteration limit, or the model fails
part-way; `end_of_round`), and their outcome reaches the model only as the fixed note, or not at
all. For each table mapping the round changed, the checks that read no record are run from the
round's start to its end, then the plan, then the counts; every count runs. If any count fails on
what it computes, or a changed table does not compile (the spec compiler refuses it) or cannot be
planned, the round's edits are not kept and the repair loop ends (`RepairStopped`; the audit log
names the error's type only). Any other error of the end step is recorded the same way
(`repair_dry_run_failed`) and raised, and the quality stage is marked failed. Otherwise, if any
check refuses, every edit of the round is dropped: the spec stays as it was, `repairs.json` marks the edits reverted, the audit log has
`repair_edits_dropped`, and the next round, on the same build, is told only that the previous
round's edits were not kept (`DROPPED_ROUND_NOTE`, one fixed sentence that names no check, table
or count).

Decision (2026-12-14): one rule tells an error about the SQL a check reads from a database that
cannot run the check, `pii_reads.about_the_sql`: an error is about the SQL when its SQLSTATE class is
one of `pii_reads._SQL_CLASSES`. A refused permission (42501) is about the SQL in the scope and
identifier checks, which run as `target.etl_role` when one is set, whose grants define the scope
(without one they run as the connection's role, and a refused permission in reading the mapping's
SQL still refuses the edit as SQL the database cannot read; an error in a scope check's own setup is
the database's, and stops the run, or ends the repair loop at a statement timeout); it is not in every
other check (the validity check, the plan, the dry-run counts, the check of a value of its own,
`count_records` and the setup of each), which run as the connection's role, which must be able to
read everything the scope allows. During the run and after it, an error about the SQL keeps the
check's answer. A check that the database cancels at its statement timeout (SQLSTATE 57014) took
too long, which says nothing about the SQL or the database: it ends the repair loop as a failed
count does (`CheckTimedOut`, a `RepairStopped`; the call gets no answer, the round's edits are
recorded as reverted, the audit log has `repair_check_timed_out` with the check and the error's
type, and the run goes on). Any other database error (a lost connection, a lock that cannot be
taken, a permission the connection's role lacks) stops the run (`ToolStopped`; the quality stage
fails). Neither is told to the model. So where `target.etl_role` lacks a grant the scope allows, an edit that
reads through it is refused as SQL the database cannot read; where the connection's role lacks one
that the build's role has, the check that meets it stops the run (register row 109). An accepted edit is told whether it is counted,
from the edit alone. `count_records` answers an error about its count's SQL with one fixed text
(`COUNT_RECORDS_FAILED`). The inline stop (`RepairStopped` raised from a tool) ends the agent run when
a check made during it takes too long; no other check made during the run triggers it.

The dry run after the agent run refuses: an edit that makes a required value whose NULL drops the
row (a start date, `year_of_birth`, `death_date`) NULL for rows where it was not, that makes a
record's visit key NULL, or that opens closed observation-period episodes (or closes open ones on
their start date) is refused when it affects at least `privacy.min_cell_count` (k) records. Fewer
than k affected records give the same answer as none, as `count_records` shows counts below k only
as `<k` (the owner's decision of 2026-12-14), so an edit that drops fewer than k records is applied, and the build counts what
it drops (`etlRequiredFieldNull`, `etlRecordRetention`). A build after a repair that loads fewer
rows into any CDM table than the build before it (any decrease, `_BuildHistory.lost_rows`) undoes
the repair and ends the repair loop (the owner's decision of 2026-12-14, "undo and stop"): the spec
before it is restored and rebuilt, and the model gets no further prompt or tool result, so nothing
about the loss reaches it; the audit log and the report say the repair was undone because records
were lost. The comparison is with the build before the repair: a build is kept only when it lost
nothing, so the counts the history keeps are those of the last kept build. Rows are counted as
loaded per mapping, before the build moves records to the table of their concept's domain, so a
move is not a loss; a fix that loads fewer rows (fewer duplicates, a code mapped to fewer concepts)
is undone too, and left to a person. A count that cannot be built refuses the edit with one fixed
text, without its error or a count. A count that fails on what it computes ends the repair loop,
as undo-and-stop does (`RepairStopped`), and so does one that the database cancels at
`COUNT_TIMEOUT_MS` (`CheckTimedOut`), while one the database cannot run otherwise stops the run
(`ToolStopped`): the model gets no further turn, in that iteration or a later one; the edits of
that iteration are not kept (`repairs.json` marks them reverted) and the build before them stands. A count whose SQL is not valid because the old value
reads a name the new mapping does not have (a renamed or removed alias) cannot pair the records of
the two mappings, so it cannot count what the edit drops: that edit is refused while the agent runs,
with its own fixed text, whatever the data holds (`_unpaired_issue`; the edit can keep the aliases, or be left to a
person). A current mapping that does not compile, or whose SQL names a table, column, function or
schema that is not there, never loaded a record, so an edit of it is not counted, and a changed key
of it is not refused as an identity change; either is written to the run's log and the audit log
(`repair_guard_skipped`). An error of the dry run's own setup is the database's (it stops the run,
or, at a statement timeout, ends the repair loop),
or, when it is about the setup's SQL, a bug: during the run that refuses the edit with the error's
type only, and after it is recorded and raised (`repair_dry_run_failed`). The check of a value of its
own runs the current expression only when the current mapping passes the scope check the new mapping
gets; otherwise the current value cannot be judged, and the edit is refused with the fixed text. Each failure is
written to the run's log and the audit log (`repair_guard_failed`, with its cause, `count_failed`
for a count that failed while it ran) by the error's type, never its text, and the report says
when the repair loop stopped because a dry run could not count; a repair tool that raises (a bug)
is refused, and the model gets only the error's type (`repair_tool_failed`). For open ends one placeholder exit date, shared
by at least k of the episodes, may become NULL, and an old fallback onto the start date may be
removed; a correct fix of unreadable exits that gives episodes of one day is refused too, and left
to a person. An edit that gives such a required value a value of its own where the source has none
(a literal, a constant, the build date) is refused; whether it does is decided on one row whose
source and joined columns are all NULL, without reading a record, and an expression that reads a
table (a subquery), or that cannot be evaluated on that row, is refused with a fixed text.

Some failures are never given to the repair agent, because its tools cannot fix their cause, or
because a person has to decide:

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
scored: losing data (a CDM table keeping under 95% of the rows an earlier build loaded, or of
its records with a visit key or linked to their visit, or checks that applied before becoming
not applicable; not for an era table, or a table that only receives moved records, since both
follow the loaded records) ranks below any number of failing checks,
then ETL errors, then blocking and repairable failures. An iteration that makes the score worse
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
(`withinObservationPeriod` under a second). Profiling these sources took 65 s for the
5-million-row residency table (three columns, two of them day-first dates), 18 s for the 2 million
records and 17 s for the register.

**Candidate search of the vocab_map stage**, per local term, for 30 drug, 30 lab and 30 diagnosis
names, each with the other domains its field accepts (median and 90th percentile, in seconds):

| Terms (other domains) | No `concept_id` index | With the indexes of `load_vocabulary` |
|---|---:|---:|
| drugs (Device) | 4.1, 7.8 | 2.9, 6.0 |
| lab tests (Observation) | 3.3, 7.1 | 3.1, 7.0 |
| diagnoses (Observation, Procedure, Measurement) | 4.0, 12.2 | 3.8, 9.7 |

So a list of 1,000 local terms takes about an hour of searching on a full vocabulary, whatever the
model does. Most of it is pg_trgm rechecking the names and synonyms that share trigrams with a
short term (common trigrams match hundreds of thousands of them). Two changes made the search
faster, without changing the candidates. The retrieval reads the concept table once per term
instead of twice, which made every term faster. It also runs first at a higher similarity
threshold and again at the normal one only for the domains whose pool that leaves short. This
helps the drug terms, whose pools usually fill at the higher threshold: they took twice as long
before. For lab and diagnosis terms the other domains rarely fill their pools at the higher
threshold, so both retrievals run, and the first one adds about a tenth to their time.

## Review gates, the web app and deployment

The pipeline stops three times for people:

* **privacy**: before the first call to a model not declared to run on your infrastructure
  (`openai_compatible` without `llm.on_premises: true`). The
  reviewer sees the withheld columns and the profile text exactly as it will be sent. The
  digest covers that text, the privacy settings and the LLM provider and model, so a new source
  extract or a change to one of those needs a new approval. The review also shows the destination
  (scheme, host and port of `llm.base_url`, never its user, password, path or query), but the
  digest leaves it out: changing `base_url` does not withdraw an approval (docs/deferred.md);
* **design**: after the ETL design;
* **vocab_map**: after code mapping.

Before the design gate asks anyone, `design/gate.py:check_design` validates `etl_spec.yaml` as
it is on disk (`validate_spec`, with the database), not from `design_issues.json`, which a hand
edit leaves stale; the result is written back to `design_issues.json` for the web app's design
page. A spec with a validator error does not pass, whoever the approver is (`--yes`, a recorded
approval, the terminal): the design stage is marked `failed`, a `design_blocked` event is
audited, and the run stops with `SpecInvalid`, saying to fix the YAML or redraft. After the
approver answers, the gate compares the spec on disk with the one it checked; a spec that changed
meanwhile is checked and put to the approver again (three rounds at most, then the run stops), and
the terminal prompt records its approval of the checked spec only (`Pipeline.checked_design_digest`).
The check fails closed: a spec that does not load, a database that cannot be reached, a lock it
waited on for more than `LOCK_TIMEOUT_MS` (the check stops at the first such wait, with one "database
is busy" issue), any exception from the validator (only its type is shown; the traceback goes to
stderr and a `design_check_failed` audit event), and the validator's
warnings that a check did not run (`validate.UNCHECKED_PREFIXES`: the EXPLAINs, the concept ids,
the vocabularies) block too; other warnings do not. In a run, the mapping stage maps the spec the gate
checked; `omop-agent map` on its own (which skips the gate) runs the same check first. The build
still validates the spec again with its own rule (`Pipeline.validated_spec`, `docs/deferred.md` row 12). `omop-agent approve
design` and the web app's approve button go through `gate.approve_design`: both refuse while a web
job of the project is queued or running (`JobStore.active()`, checked by the callers so that
`design` does not import `web`), and `approve_design` refuses while another run holds the run lock; it holds the run lock while it checks and records the approval
of the spec it checked (its digest), so neither records an approval of a spec with errors, nor
runs the check beside a build (whose locks it could otherwise make the build wait on, or deadlock
with). Decided after a live run whose design had an EXPLAIN error, passed `run --yes`, and failed
in the mapping stage with a traceback; the build already refused such a spec, so the gate is
where the run now stops instead. The approval digest is unchanged, so earlier approvals stay
valid.

**Decision: "on premises" is declared, not inferred.** `sends_to_llm` (`privacy_review.py`) is
false only for `replay`, `none`, and `openai_compatible` with `llm.on_premises: true`. It
decides two things: whether the privacy gate applies, and whether the mapping memory's
remembered source text goes into prompts. An earlier version also treated an unset
`on_premises` as true for loopback, private-network, link-local, `.local`/`.internal` and
dotless addresses. That was wrong whenever a local address fronts a remote model: an SSH
tunnel, a gateway or VPN, or an Ollama `:cloud` model served through the local API. So the
address now feeds only `on_premises_warnings`, which is advisory. It flags a declared server
whose host is public or whose model name ends in `:cloud`/`-cloud`, and names the host only,
never the URL with its credentials. Nor does a log line: httpx logs each request at INFO with the
full URL, so `llm/base.py` sets the `httpx` logger (the `openai_compatible` client) to WARNING
whatever the root logger's level; a person tracing requests sets them back after import. `init` writes the line commented out, so a new project
gates until someone declares it. The demo does not declare it either: its data is synthetic and
it runs with gates skipped, so the only effect is that it does not send other projects'
remembered text. This is a behaviour change for existing sites (README, "Upgrading"). The
review's digest is unchanged, so earlier approvals still count. A declaration is not a review,
so it is recorded where reviews are:
- a skipped gate writes a `privacy_review_not_needed` audit event with its reason and destination;
- `pipeline_start` records `on_premises` and the destination;
- the report, `status` and the web app give the declaration as the reason no review was needed.

`map_terms` and `_VocabMapper` default to `memory_text=False`, so a caller that does not decide
sends no remembered text.

How a gate decides depends on how the pipeline is run:

* `omop-agent run` asks at the terminal; `--yes` skips all gates (for demos and CI), and the
  report then says the run was not fully reviewed.
* `omop-agent run --recorded-approvals`, and every run started from the web app, continue only
  when a reviewer approved what the gate shows *as it is now*. `approvals.py` stores each
  approval in `work/approvals.json` with a sha256 digest. For the design, the digest covers the
  validated spec, so formatting and comments don't count. For the mappings, it covers each
  term's target concept and status. A hand edit, a redraft, a repair, a changed mapping or a
  new source code changes the digest, and the run stops with status `waiting_review`. A copy of
  what was approved is kept under `work/approvals/`, so the web app can show what changed.

A stopped run is continued by a plain run. What the stopped run was asked to redo (start over,
redraft the design, map again) is kept in `work/pending_run.json` until that step has run, so
stopping at the privacy review, which comes before that work, doesn't lose the request.

Every gate writes a `review_gate` audit event (approved, skipped, stopped or not checked). The
report's Reviews table is built from those events and the approvals, and a PASSED verdict
carries a "Not fully reviewed" caveat when a gate was skipped, the repair agent changed the
design after it was approved, or mappings nobody reviewed (`UNCHECKED`) were loaded.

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

Decision (2026-12-09): repeated failed sign-ins lock an account (`web/security.py`,
`LoginThrottle`) for every browser except the one the account last signed in from, which carries
a signed device cookie and has a limit of its own. Without it, anyone who knows a user name can
keep its owner out. The cookie names the account by a keyed hash of its name and password hash, so
a password change ends every device cookie issued before. A sign-out does not end them, because
the exemption has to survive the owner signing out, and a plain sign-out already signs the account
out everywhere. Ending them separately needs a field in `users.json` (`docs/deferred.md`, row 41).

Decision (2026-12-09): a credential for the model server (`OMOP_AGENT_LLM_API_KEY`, or a user,
password or query string in `llm.base_url`) is sent only over https, or over http to this machine
(`llm/openai_compatible.py`, `_in_clear`). A project whose network between the two machines is its
own can allow http with `llm.allow_http_key`. A server whose certificate comes from a private CA is
reached with `llm.ca_file`: for a private address the client ignores the environment's
certificate settings, so the CA has to be named in the project.

Decision (2026-12-10): the app does not start on a session key it cannot use (`load_secret_key`,
`web/security.py`): `OMOP_AGENT_WEB_SECRET` with fewer than 32 characters besides spaces, or a
`data/secret_key` that is not a readable file of at least 32 printable ASCII characters. The file
is never replaced, even when refused: a new key signs everyone out, and a key that was cut short or
damaged is something the site's owner should see. A missing file is still generated, 0600.
Decision (2026-12-14, the owner's answer to `docs/deferred.md` row 62): a data-directory file
(`secret_key`, `users.json`, `access.jsonl`) that gives group or other any permission is narrowed to
0600 with a warning naming the path (`narrow_file_mode`, `web/security.py`), and the app starts
even when the mode cannot be narrowed, the warning then saying what to run; a session key with fewer
than 8 distinct characters is refused at start, from the file or `OMOP_AGENT_WEB_SECRET`, and never
replaced. A `users.json` that is a link to nothing, a link loop or not a regular file stops the start
(`UserStore.check_path`, `web/users.py`) and is never replaced; a link to a real file stops the start too
(the app writes the file at every sign-out and will not write through a link), and a sign-out ends the
browser's session even when the store cannot be read or written (the user is told on the sign-in
page that the account's other sessions were not ended, and the audit log records `logout_partial`). The warning advises `chown` to the app's uid when the file belongs to another
account, never a bare `chmod` (which would leave the app unable to read it), and a link's target is
warned about, not changed. A sign-in's outcome does not depend on the audit log being writable
(failed writes are reported on stderr), except a successful one, which is refused (503) without its
record, so that no session exists without one (`_login`, `web/app.py`).

Decision (2026-12-14): `users.json` is read only in the shape every version has written: each account
under a name `omop-agent users add` accepts, with its six fields (`role`, `password`, `full_name`,
`active`, `epoch`, `created_at`) and their types, in a file that is not empty (`_accounts_problem`
and `UserStore._read`, `web/users.py`). Anything else is refused, never completed with defaults: a
default for `active` or `epoch` would re-enable a disabled account or revive sessions that were
ended. While the file cannot
be read, every page answers 503 "Sign-in unavailable" with no sign-in form, sessions are kept and a
sign-out is offered, and the reason goes to the server log (`accounts_unavailable`, `web/app.py`); the
app and the `users` commands do not start on such a file. A file that goes missing after the app has
seen accounts (it reads the file at start) is an outage too; a missing file at start, or one reset by
hand to `{}`, is a first run. When reads overlap, one that found accounts counts unless a later
read began after it ended and found none: in doubt, a missing file is an outage (`UserStore._load`).
A file this program wrote is read as before (README, "Upgrading").

Decision (2026-12-10, the owner's answer to `docs/deferred.md` rows 21 and 63): viewers are outside
the circle that sees record values; they see what the shareable report shows. A run's free text can
quote a value: a database error's message and DETAIL (`short_error`, `db.py`), a line of the run's
log, a design check's message (`design/validate.py` keeps the database's error), an activity's
details. So can reviewers' and approvers' notes, and a source code or term seen fewer than
`privacy.min_cell_count` times. The routes, not the templates, decide what a page receives
(`sees_run_text` and the `*_for_viewer` helpers, `web/app.py`): a viewer gets the status and a fixed
sentence for a job and a failed stage (`summary()` included), no run log, the design checks without
their messages, an activity's fields only from `AUDIT_VIEWER_FIELDS` (names and states; a field
added later stays hidden until it is listed, and exact counts are not listed, as the shareable
report hides small ones), rare terms withheld by the shareable report's rule, together with the
candidates the search for their name found, and their counts shown as `<k` (`decisions_for_viewer`,
before a `?term=` is looked up), no notes, the repair agent's edits that were not applied without
their expression and rationale (`repairs_for_viewer`, added 2026-12-15: never more of an edit than the shareable
report shows in `_repairs_section`, and stricter where the two differ: an entry counts as applied
only when it is a valid edit whose `reverted` is a JSON `false`, and from a file with an entry that
is not, only whether each entry was applied), and the
shareable report in place of the full one, refused when it is older than the full one. The shareable report leaves out approvers' notes too
(`_reviews`, `report/inspection.py`). The privacy page is unchanged: its profile text holds only
values seen at least `min_cell_count` times (`llm_view`, `privacy.py`). Reviewers and operators, who
fix the cause, see everything as before. Nothing stored changes: `work/` keeps the full text, so a
site can widen this again by giving an account the reviewer role, which also lets it approve. A role
that may read errors but not approve does not exist; adding one changes the role model.

Decision (2026-12-15, `docs/deferred.md` row 96): the shareable report shows a model error
(`LLMError`, `LLMUnavailable`, `LLMCredentialsRefused`, `llm/base.py`) by its type and a fixed
sentence, never its message, which comes from the model server (`_withhold_model_errors`,
`report/inspection.py`, applied to the stage states and audit events before any section reads
them). A failed stage records whether a model error failed it, found through the errors that caused
the one raised (its cause and its context, each followed to the end, and the errors a group holds;
one whose chain cannot all be read counts as a model error when none is found in the part that
can), and that error's type (`model_error`,
`error_type`; `_error_kind`, `pipeline.py`);
a failed model call records its type (`error_type`, `LLMClient._log_call`). A stage error recorded
without `model_error` (by an earlier version) is left out of the shareable report; one recorded
with `model_error: false` keeps the database redaction. Of a stage's record the shareable report
shows only its known fields, and a recorded type only when it is a type's name. The full report shows
every message as before. Viewers of the web app do not see a rationale that holds the reason the
model did not review a term when calling it failed, which ends with the server's words, wherever it
stands in the text (`model_failed_review`, `vocab/mapper.py`, beside the writer; `decisions_for_viewer`),
nor an activity's `error_type` that is not a type's name (`is_type_name`, `report/inspection.py`,
which the shareable report applies to audit events too).

`deploy/` packages it for one server: an image with the CLI and the app (non-root), and
PostgreSQL 16 with `pg_trgm` and an application role that owns its database but is not a
superuser. The database is not published outside the compose network. See `docs/deploy.md`.
