# Using omop-agent

From a source export to a checked CDM on the command line. For the web app and the Docker bundle see
[deploy.md](deploy.md); for choosing and serving a model see [local-llm.md](local-llm.md).

## Running a project

```bash
pip install -e .
# a local model server, e.g. llama.cpp:  llama-server -m gpt-oss-120b-MXFP4.gguf --jinja -c 32768
omop-agent init my-project --source ./exports \
  --db-url 'postgresql://${PGUSER}:${PGPASSWORD}@db:5432/omop' --athena-dir ./athena
cd my-project
omop-agent llm-check                  # is the model server ready? (synthetic prompts only)
omop-agent run                        # stops for each review; run it again to go on
```

Every project stops first for you to confirm how each table leads to a person
([privacy.md](privacy.md#how-people-are-counted)), then after the design and after the mapping. A project
whose model server is not declared on your own machines also stops for a privacy review before anything is
sent, and for a review of codes that the first one did not show ([privacy.md](privacy.md#the-privacy-review)).

`omop-agent run` again resumes. It reuses the staged source, the annotations, your edited
`etl_spec.yaml` and your reviewed mappings.

| Option of `run` | What it does |
|---|---|
| `--redesign` | drafts the spec again, after backing up the current one as `etl_spec.<n>.yaml` |
| `--remap` | maps every code again |
| `--fresh` | starts over |
| `--recorded-approvals` | stops at a gate unless its current artifact was approved |
| `--yes` | skips the review gates except the confirmation of the [links to people](privacy.md#how-people-are-counted); the report then says the run was not fully reviewed. A design with errors still stops it |

| Exit code | Meaning |
|---|---|
| 0 | done; for `run`, `build` and `check`, the quality gate passed (`build --no-repair` runs no checks, so it means that no blocking step failed; the log lists the others) |
| 1 | an error, a design with errors, or a failed quality gate |
| 2 | the run stopped at a review gate, or the command line was wrong |
| 3 | another run of the project is in progress |

The stages can also be run one at a time:

```text
omop-agent profile          # stage source -> src.*, write profile.md (scan report)
omop-agent annotate         # the LLM interprets the profile -> annotations.json
omop-agent vocab-download   # fetch + unpack the bundle from the link in $ATHENA_DOWNLOAD_URL
omop-agent vocab-load       # load Athena CSVs
omop-agent design           # the LLM drafts etl_spec.yaml / etl_spec.md   <- review & edit
omop-agent map              # evaluate vocabulary + map codes -> mappings/*.csv  <- review & edit
omop-agent apply-mappings   # load your CSV edits (saved as UTF-8) into source_to_concept_map
omop-agent mapping-memory   # record the reviewed mappings in the shared memory (also done by map/apply-mappings)
omop-agent build            # compile + load + DQ checks + repair loop
omop-agent check            # DQ checks only
omop-agent report [--shareable]   # report.md / report.html
omop-agent status           # stages and review gates
omop-agent approve design --by NAME     # record a review (also: people, privacy, codes, vocab_map); a design with errors is refused
omop-agent old-prompts [--delete]      # list, and delete, what versions that counted rows wrote for the model
```

Everything lands in `work/`: the profile, spec, mappings, generated SQL, DQ results, repairs,
`audit.jsonl`, and `llm_calls/` (every prompt and answer, verbatim).

## Getting the vocabulary from Athena

1. Log in at [athena.ohdsi.org](https://athena.ohdsi.org). On the **Download** tab, keep the
   pre-selected infrastructure vocabularies and add the ones your source codes need. For
   African HDSS or EMR data that usually means **ICD10** (WHO, not only ICD10CM), **SNOMED**,
   **LOINC**, **UCUM** and **RxNorm**, plus **RxNorm Extension** for drug products outside
   the US.
2. Athena e-mails a download link when the bundle is ready. The link gives access to your
   licensed download, so keep it out of the config file and chat: put it in the
   `ATHENA_DOWNLOAD_URL` environment variable.
3. Run `omop-agent vocab-download` (streams and unpacks into `vocabulary.athena_dir`; the link is
   never printed), then `omop-agent vocab-load`. Athena may send the zip gzip-encoded; the
   download command handles that. A full bundle is about 2 GB unpacked and takes several
   minutes to load.

`omop-agent map` reports which vocabularies your spec needs but the download lacks (for
example WHO `ICD10` when only `ICD10CM` was selected).

## Configuration (`omop_agent.yaml`)

`omop-agent init` writes a commented template. The main settings:

* `source`: `type: csv` with `path`, or `type: database` with a SQLAlchemy `url` and `schema`.
  `na_values` lists the missing-value markers staged as NULL (default `NA`, `NULL`, `\N` and `.`
  for CSV files, none for databases; `[]` keeps them as data).
* `target`: the PostgreSQL URL and the names of the schemas: `cdm`, `src` (staging), `etl` (working
  tables), `results`, and the vocabulary, which is in the CDM schema by default; `etl_role` is an optional least-privilege role for the build (see
  [privacy.md](privacy.md#the-build-role)).
* `vocabulary.athena_dir`: an unzipped Athena download.
* `llm`: `provider` (`openai_compatible` (default) | `replay` | `none`), `model`,
  `base_url` (default `http://127.0.0.1:8080/v1`, llama-server), `reasoning_effort`,
  `timeout_seconds`, `http_retries`, `structured_retries`, `on_premises` (`true` only when the model
  runs on your own machines; see [privacy.md](privacy.md#where-prompts-go)),
  `record_dir`/`replay_dir`. See [local-llm.md](local-llm.md).
* `privacy`: `min_cell_count` (default 5): how many different people must have a source value before the
  model or a viewer sees it; `send_values_to_llm`; extra `pii_columns`; `not_pii_columns` for columns
  withheld by mistake.
* `mapping.memory_path`: a mapping memory shared by the projects that name the same file (see
  [below](#the-mapping-memory)), unset in a new project; `mapping.memory_auto_approve` (default false: a reused mapping waits for a reviewer).
* `mapping.auto_approve_confidence`, `quality.max_repair_iterations`, `quality.blocking_severities`, `quality.use_r_dqd`.
* `cdm_source`: the `cdm_source` row; `source_release_date` is the date of the data extract.
  Observation periods still open there (no exit date) end on it. Unset, the build derives it from
  the exit dates and reports it (`etlSourceReleaseDate`); a derived date after the day of the build
  (placeholder or mistyped exit dates) fails the gate until it is set.
* `etl.timezone`: the site's time zone, e.g. `Africa/Nairobi`. Times written with an offset or `Z`
  (ODK submission times, for example) are converted to it. Unset, an offset is ignored and the
  time is kept as written; a spec that reads a column with `Z`, `+00:00` or several different
  offsets then fails validation (also when its expression converts explicitly with `AT TIME
  ZONE`), because the CDM's times must be on one clock: set `etl.timezone` for such a source.
* `etl.partial_dates`: how a date with an unknown day or month (`00`, `97`-`99`, or no day, as in
  `06/1975`) is read, except birth and death dates, which follow the THEMIS rules. `widest` (the
  default): a start date takes the first day, an end date the last day, any other date the 15th.
  An end computed from the start's columns (`start + days_supply - 1`, or a fallback onto the start
  column) reads them as the start does, so it is not stretched to the end of the month or year.
  `reject`: the date is left NULL.

`${VAR}` references are read from the environment, so credentials stay out of the file.

## What the build does beyond the mappings

The spec says how each source table fills a CDM table. The build applies these OHDSI conventions
to every spec, and reports what each one did, in the inspection report and as checks. How each one
works is in [architecture.md](architecture.md):

* **People and visits from several tables.** Every person and visit_occurrence mapping adds the
  keys of its rows to the id map (prefix the keys of a source that numbers its own, e.g.
  `'EMR:' || patient_no`). `person` and `death` keep one row per person and `visit_occurrence` one
  row per visit and person (several rows of a visit span its earliest start to its latest end); a
  mapping's `dedup_order` chooses the row (a missing value ranks last), and duplicates and
  conflicting rows are reported (`etlDuplicateRecords`, `etlKeyConflict`), never resolved
  silently. A visit key shared by two people still fails `isPrimaryKey`, and one coarser than a
  visit (rows that are separate stays) fails `etlVisitGrain`. A record links only to a visit of
  its own person.
* **Stable ids.** Person and visit ids are kept across re-runs and are never given to another key.
  People and visits that a load filtered out are retired from the id maps with their ids
  (`etl.person_map_retired`, `etl.visit_map_retired`) and get the same ids back when they return.
* **Values that cannot be read.** A value a field cannot convert (a date such as 31/02/2019, text
  in a number) becomes NULL and is counted per field (`etlInvalidValue`), instead of failing the
  whole table. A required value that is NULL follows the CDM convention and is counted: a concept
  becomes 0 and a visit, visit detail or drug end date the start date (`etlDefaultedValue`); a row
  without a start date, birth year or death date is dropped (`etlRequiredFieldNull`). Partial
  dates follow `etl.partial_dates` and time zone offsets `etl.timezone`. The report lists them per
  field ("Values not loaded as written").
* **Observation periods.** With `observation_period: table_mapping`, residency or follow-up
  episodes are loaded one row per episode, with no end date while an episode is still open. The
  build merges each person's overlapping and back-to-back episodes, ends open ones at the source
  release date or at death (real exits are kept), drops and counts episodes that end before they
  start (`etlObservationPeriodMerge`), and gives persons without a valid episode a period from
  their first to their last record.
* **Records in the table of their domain** (`route_by_domain`, on by default). A condition,
  procedure, drug, device or measurement record whose standard concept is a condition,
  procedure, drug, device, measurement or observation of another table is moved to that table
  after loading; a measurement with a result whose concept is not a measurement or an
  observation goes to `observation`, which keeps the result. Moves are reported
  (`etlDomainRouting` and the report's "Records moved" table).
* **Eras** (`derive_eras`, on by default). `condition_era` and `drug_era` are derived with the
  OHDSI era logic; drug eras per standard RxNorm or RxNorm Extension ingredient, so vaccines
  without an ingredient get none (`measureDrugEraCoverage`). Spec SQL that loads an era table
  replaces the build's step for that table, and the validator warns about it.

The steps that move records and derive eras do not block the build: when one fails, the CDM is
still checked, and the report names the step and what the CDM lacks because of it.

## How the model is used

Each stage asks the model for one of two things (`omop_agent/llm/base.py`): an answer that must
validate against a schema, or a loop over tools the agent controls.

* **Constrained decoding.** Each answer's JSON Schema is sent as `response_format`, so the server can
  only produce JSON of that shape. An answer that still fails validation goes back to the model with
  the errors (`llm.structured_retries`, default 2).
* **Real concepts only.** Mapping candidates come from your Athena vocabulary, and the model chooses
  among them.
* **Tool use.** The repair agent's loop runs in omop-agent, so every tool call is validated the same
  way whichever model proposes it.
* **Failures.** Short blips are retried, and a design that failed part-way resumes
  ([local-llm.md](local-llm.md#when-the-server-fails-during-a-call)).
* **Record and replay.** Set `llm.record_dir` to capture a live run. `provider: replay` with
  `llm.replay_dir` then reruns it without a model, for audits, CI and teaching.
* **No model.** `provider: none` runs every deterministic stage (staging, profiling, lexical mapping,
  build, checks, report). You then write `etl_spec.yaml` yourself.

### The mapping memory

The mapping memory (`mapping.memory_path`) is a SQLite file shared by the projects that name it. A new
project has none until you uncomment the setting in its `omop_agent.yaml`. The file
holds every mapping a person approved, for terms that at least `privacy.min_cell_count` people have. In a
mapping spreadsheet, a value entered in `reviewed_at` marks the approval as a person's, so whoever can
write `work/mappings/` can approve.
The line `init` writes for you to uncomment names `~/.omop-agent/mapping_memory.sqlite`, or
`$OMOP_AGENT_MAPPING_MEMORY` when that is set. In the Docker bundle it is `/srv/data/mapping_memory.sqlite`.

* **The same term.** When every reviewer who mapped the same description (after normalising case,
  spacing and punctuation) in the same source vocabulary chose the same concept, and that concept is
  still a valid standard concept of a domain the field accepts, the term takes it without a model
  call (method `memory`). The mapping is UNCHECKED until a reviewer confirms it, unless
  `mapping.memory_auto_approve` is true. It is loaded meanwhile when `mapping.use_unchecked_in_etl`
  is true.
* **Similar terms.** The concepts chosen for the three most similar remembered terms, from any source
  vocabulary, join the candidates and are listed in the prompt as examples. If the model picks one that
  the term's own search does not score strongly, the mapping is UNCHECKED too.
* Local codes without a word of three or more letters ("1", "M") are never matched, because they mean
  different things in different sources.
* The source vocabulary id is the label the project's design gave the field (for example `SRC_DRUG`).
  Reuse across projects needs identical labels, and two projects that use one label for different code
  systems still match.
* Each project's entries are replaced whenever its mappings are written, so a corrected mapping
  replaces the old one. After `--remap` a project's own remembered mappings come back UNCHECKED and are
  confirmed again.
* A remembered description is source text. When it may go into another project's prompt is described in
  [privacy.md](privacy.md#the-mapping-memory).
