# Privacy and safety

Health data is sensitive, so these rules are enforced in code rather than left to prompts. How they
are implemented is in [architecture.md](architecture.md), and why, in the
[decision records](decisions/README.md).

## What the model sees

* **No patient rows.** The model sees table and column names, types, counts and frequent values.
  Ranges are coarsened: dates to years, continuous numbers to two significant figures. Code-like
  ranges whose end is a rare value are withheld.
* **No small cells.** A value seen fewer than `privacy.min_cell_count` times (default 5) is never
  shown to the model. That covers the profile, vocabulary terms and the repair agent's results. Rare
  codes are left for a person to map.
* **No direct identifiers.** Column-name rules and value rules find them, the model's own labels add
  to them, and the values of such columns are withheld:
  * names (including `deceased_name`, `hh_head_name`, `fname`, "Mother's Name" and the WHO verbal
    autopsy name questions) and staff names;
  * phone numbers, e-mail, and national, health and register numbers (CCC, UPI, Huduma, OPD/IP);
  * addresses (plot and house numbers) and GPS, including ODK geopoints;
  * free text (narratives, comments, "other, specify").

  Value rules catch e-mail addresses, Kenyan and international phone numbers, coordinates and free
  text. Values of patient and parent keys are never listed, nor are those of household, visit and
  other record keys with more than 50 distinct values.
* **Withheld columns can't be used in the ETL design** or sent for mapping, except as a person or
  visit key and to link two source tables. List extra identifier columns in `privacy.pii_columns`, and
  columns flagged by mistake (a CD4 count) in `privacy.not_pii_columns`. The values of the latter are
  collected the next time the source is profiled.
* **Errors are redacted.** A database error can quote a value, so its message is redacted before the
  model sees it.

`privacy.send_values_to_llm: false` goes further. The model then sees statistics only, code mapping
is lexical only, and the repair agent can only group by concept ids. `llm.provider: none` sends
nothing.

Detection is rule-based, so it can miss a column. That is why the privacy review exists.

## Where prompts go

With a model that runs on your own machines, nothing leaves your infrastructure. The operator
declares that with `llm.on_premises: true`. The server's address is not taken as proof, because a
local address can forward to a remote model: an SSH tunnel, a gateway, an Ollama `:cloud` model. A
declaration that looks doubtful (a public host, or a model name ending in `:cloud` or `-cloud`) gets
a warning but is not overridden.

### The privacy review

A project that has not declared its model server on premises stops for a privacy review before the
first call. The review shows the withheld columns and the profile exactly as the model will see it
(`work/privacy_review.md`, or the **Privacy** tab of the web app). Nothing is sent until a reviewer
approves it. A re-staged source or a changed privacy setting needs a new approval. A changed
`llm.base_url` does not, although the review shows the destination; review again yourself when you move
an approved project to another server.

### The mapping memory

The mapping memory is shared by the projects on a server and holds source descriptions that reviewers
mapped. Another project's description goes into a prompt only when all of these hold:

* the receiving project declares `llm.on_premises: true`;
* the term was seen at least as often as the receiving project's `privacy.min_cell_count`;
* the project that recorded it lets values reach a model, under a privacy review that is approved for
  what it sends now or is not needed;
* that project's privacy settings have not changed since it recorded.

Otherwise the prompt gets the concept without the description. Descriptions already sent stay in the
`work/llm_calls/` of the project that sent them. The settings that count are `min_cell_count`,
`send_values_to_llm`, `max_values_per_column`, `pii_columns`, `not_pii_columns` and
`pii_name_patterns` under `privacy`, and `provider`, `on_premises` and `model` under `llm`.

## What the model may change

* **SQL is checked before it runs.** A spec expression must be a single expression over the staged
  source and the vocabulary. Statement separators and file, network or session functions are rejected.
  PostgreSQL is then asked which tables, columns and functions the SQL uses, and it is `EXPLAIN`ed
  before it is built.
* **Concept ids must exist** in your vocabulary, as valid standard concepts in a domain the field
  accepts. A concept from another accepted domain is never approved automatically.
* **People keep their records.** Person and visit ids always come from the id maps, and a record links
  only to a visit of its own person (checked after the load by `fkVisitPerson`).
* **The repair agent can only count.** It can't write SQL to read data. Its `count_records` tool takes a
  table, up to three grouping columns and typed filters, and builds the query itself with bound
  parameters. It withholds totals and groups below the threshold, and refuses identifiers, patient keys
  and record ids.
* **The repair agent may not make a check pass by removing data.** It may not filter out records, add
  inner joins, blank fields, or change who exists in the CDM. Its edits are counted against the data
  after its run, and one refused edit drops the whole round. A repair after which any table loads fewer
  rows is undone.

The repair agent has a residual risk: see [limitations.md](limitations.md#privacy).

## The build role

Set `target.etl_role` to a least-privilege role, and the build runs under it. Grant it these
privileges once `omop-agent vocab-load` has created the tables (shown for the default schemas; add
your vocabulary schema if it is not `cdm`):

```sql
GRANT USAGE ON SCHEMA src, cdm, etl TO omop_etl;
GRANT SELECT ON ALL TABLES IN SCHEMA src TO omop_etl;
GRANT SELECT, INSERT, DELETE ON ALL TABLES IN SCHEMA cdm, etl TO omop_etl;
GRANT omop_etl TO omop;  -- the user in target.url
```

ETL tables that the build creates later are granted to the role automatically. The role also needs
EXECUTE on the helper functions the build installs in the ETL schema, and the right to create temporary
objects. PostgreSQL gives both to every role by default. A new version of the helper functions is
installed by the first build that runs as their owner, and installing drops EXECUTE grants made
by hand to other roles.

## What a PASS means

The gate passes only when no blocking build step failed, no check of a blocking severity
(`quality.blocking_severities`, default `fatal`) failed, and no check listed in
`quality.blocking_checks` failed (by default: persons without an observation period). The verdict comes
from SQL, never from the model. Among the fatal checks:

| Check | Fails when |
|---|---|
| `etlRecordLoss` | a mapping keeps less than `quality.min_record_retention_pct` (default 50%) of the source rows left by its own filter and joins, for example because the person key has no match. Rows the filter or an inner join leaves out are not counted, except those the filter could not decide because a value was unreadable. So a wrong filter can empty a table and still pass |
| `fkVisitPerson` | a record's visit belongs to another person |
| `measureDuplicateDeaths` | a person has more than one death |
| `etlVisitLinkLoss` | more than 100 - `min_record_retention_pct` percent of a mapping's records with a visit key name a key that no visit mapping reads |

Values that could not be read, and required values that came out NULL, are counted per field and
reported ([usage.md](usage.md#what-the-build-does-beyond-the-mappings)). The steps that move records by
domain and derive the eras do not block: when one fails, the report lists it apart, with what the CDM
lacks. A CDM built from a design or mappings that nobody approved, or that automatic repairs changed
after approval, is reported as "PASSED, not fully reviewed".

**Source files are staged exactly or not at all.** CSVs are decoded strictly: set `source.encoding` for
Latin-1 or cp1252 exports. Rows with the wrong number of fields stop the run with their line numbers,
unless you set `source.skip_ragged_rows`.

## The record of a run

* `work/audit.jsonl` holds the full trail. `work/llm_calls/` holds every prompt, tool result and
  intermediate message, verbatim. `work/repairs.json` records every automatic change with its
  rationale. A model call whose record cannot be written keeps nothing from its round.
* **Reports are confidential.** The inspection report lists source terms, rare ones included, because
  reviewers need them.
* **The shareable copy** (`report.shareable.*`) is written with every report. In it, rare terms are
  withheld and error messages lose the values they can quote. Some of its tables show counts below
  `min_cell_count` as `<k`, but totals, differences and the data-quality counts are exact, so a small
  count can often be worked out from them.
