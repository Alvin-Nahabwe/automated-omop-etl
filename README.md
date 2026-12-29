# omop-agent: an AI agent for automated OMOP ETL

`omop-agent` automates the OHDSI ETL pipeline for converting patient-level source data (CSV
exports or a relational database) into the **OMOP Common Data Model v5.4** on PostgreSQL.

It follows the steps a data team takes by hand with White Rabbit, Rabbit-in-a-Hat, Athena, Usagi,
R/SQL, Achilles and the Data Quality Dashboard. Each step is either automated in code or drafted by an
LLM and then checked in code. The agent stops for human review where judgement matters, and it keeps
fixing its own ETL until the data-quality gate passes or it reaches its limit.

The LLM is a **self-hosted open-weight model** (gpt-oss-120b on a CPU server by default, served by
llama.cpp, Ollama or vLLM), so prompts need never leave your infrastructure.

| OHDSI pipeline step | Tool you would use | What `omop-agent` does |
|---|---|---|
| Summarize the source data | White Rabbit | Stages the source into PostgreSQL and profiles every column in SQL (types, date formats, null %, frequencies, ranges). The LLM then interprets the scan: grain, person keys, coding systems, data issues. |
| Create the ETL design | Rabbit-in-a-Hat | The LLM drafts a table- and field-level `etl_spec.yaml`, which code validates against the CDM spec, the source profile and the vocabulary, and `EXPLAIN`s. **You review it.** |
| Download vocabulary | Athena | Loads your Athena download (COPY with indexes and trigram search). |
| Evaluate vocabulary | manual | Checks that the required vocabularies are present and measures code coverage (e.g. what % of ICD-10 records reach a standard concept). |
| Map source codes | Usagi | Lexical and trigram candidate search, then the LLM picks the best standard concept (only from real candidates) with a confidence score, re-searching after expanding abbreviations. Output is Usagi-style CSVs. **You review them.** |
| Implement the ETL | R + PostgreSQL | Compiles the spec into plain, readable SQL (`sql/*.sql`) and loads the CDM, with the OHDSI conventions built in: one row per person and visit, merged observation periods, records in the table of their domain, condition and drug eras. |
| Perform quality assessment | Achilles, DQD | Runs the DQD field and table checks in PostgreSQL using DQD's own thresholds and severities. Optionally runs the official R Achilles and DQD too. |
| Pass? No → fix | you | A **repair agent** (the LLM with tools) diagnoses failing checks or SQL errors, inspects aggregates, and patches the spec. The CDM is rebuilt and re-checked. |
| Inspection report | manual | `report.html` / `report.md`: verdict, mapping coverage, DQ results, the repairs made, CDM characterization, open questions. |
| Analysis | R, ATLAS | The CDM is ready for ATLAS/HADES; the report lists the registration steps. |

## Quick start: the offline demo

The demo uses a synthetic population (an HDSS register linked to clinic visits, ICD-10
diagnoses, prescriptions, labs and verbal-autopsy deaths) and a small synthetic vocabulary. It
runs with recorded LLM answers, so it needs no API key and no Athena download. You need Python 3.10
or later and PostgreSQL 16 with the `pg_trgm` extension.

```bash
pip install -e .
omop-agent demo ./omop-demo --db-url postgresql://user:pass@localhost:5432/omop
```

It ends with `PASSED` and the path of the report, `./omop-demo/work/report.html`.

The recorded design contains two realistic bugs: an outpatient `visit_end_date` that is NULL, and
ICD-10 codes written without the dot. The first CDM already passes the gate, but with
convention-level failures from these bugs. The repair agent fixes one per iteration, and the final
report has fewer failed checks. To run the demo against a live model, see
[docs/local-llm.md](docs/local-llm.md#checking-a-model-omop-agent-llm-check).

## Using it on your data

**On the command line**: `omop-agent init`, then `omop-agent run`, which stops for review after the
design and after the mapping. [docs/usage.md](docs/usage.md) covers the commands, the vocabulary
download and the configuration.

**For a team**, install the Docker bundle in `deploy/` on the server that holds the data: PostgreSQL 16
and a small web app. Reviewers then work in a browser instead of editing YAML and CSV files:

* **ETL design**: read the draft table by table, see what changed since it was last approved, and
  approve it.
* **Code mappings**: see each local code with how often it occurs, the proposed concept and reasoning,
  and the other candidates. Search the vocabulary, pick a concept, approve, flag for discussion or
  reject, with a note.
* **Runs**: start the pipeline in the background and watch its log. A run pauses at each review step
  until the current design or mappings are approved.
* **Report and audit trail**: the inspection report, and every approval and edit with the reviewer's
  name.

The app writes to the same files as the command line, so both can be used on the same project. Setup,
HTTPS, accounts and backups are in [docs/deploy.md](docs/deploy.md). Without Docker:
`pip install -e ".[web]"` and `omop-agent serve --projects DIR`.

## Privacy

No patient row, direct identifier or value that few people have is sent to the model, by rules enforced
in code. Every project first asks you to confirm how each table leads to a person, so that people can be
counted. A project whose model server is not declared to run on your own machines stops for a privacy review
before the first call, and shows the reviewer exactly what would be sent. Identifier detection is
rule-based, so that review matters. Read [docs/privacy.md](docs/privacy.md) and
[docs/limitations.md](docs/limitations.md#privacy) before using real data.

## Documentation

| Document | For |
|---|---|
| [docs/usage.md](docs/usage.md) | running a project: commands, vocabulary, configuration, what the build does |
| [docs/deploy.md](docs/deploy.md) | installing and operating the Docker bundle and the web app |
| [docs/local-llm.md](docs/local-llm.md) | choosing, serving and checking a model |
| [docs/privacy.md](docs/privacy.md) | what the model sees, what it may change, what a PASS means |
| [docs/limitations.md](docs/limitations.md), [docs/known-issues.md](docs/known-issues.md) | what is not covered, and open defects |
| [docs/upgrading.md](docs/upgrading.md) | what to do when updating an existing install |
| [docs/architecture.md](docs/architecture.md), [docs/decisions/](docs/decisions/README.md) | how it works inside, and why |
| [CONTRIBUTING.md](CONTRIBUTING.md) | setting up, testing and changing the code |
| [docs/product/](docs/product/README.md) | where the product should go next: slices S1 and S2 are approved, the rest is a proposal |

## Attribution

The OMOP CDM v5.4 DDL and field metadata, and the Data Quality Dashboard check metadata, come
from [OHDSI/CommonDataModel](https://github.com/OHDSI/CommonDataModel) and
[OHDSI/DataQualityDashboard](https://github.com/OHDSI/DataQualityDashboard) (Apache License
2.0). See `omop_agent/resources/ohdsi/NOTICE`. The tests compare the eras with the OHDSI era
scripts of [OHDSI/ETL-Synthea](https://github.com/OHDSI/ETL-Synthea) (Apache License 2.0),
translated to PostgreSQL; see `tests/fixtures/NOTICE`.
