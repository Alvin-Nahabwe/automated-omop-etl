# Contributing

How to set up, test and change omop-agent. What the software does is in the [README](README.md); how it
is built is in [docs/architecture.md](docs/architecture.md).

## Setting up

You need Python 3.10 or later and PostgreSQL 16 with the `pg_trgm` extension.

```bash
pip install -e ".[dev]"
```

The PostgreSQL tests need a database whose user may create schemas, roles and databases. A throwaway
container will do:

```bash
docker run -d --name omop-test-db -p 127.0.0.1:5432:5432 \
  -e POSTGRES_USER=omop -e POSTGRES_PASSWORD=omop -e POSTGRES_DB=omop_test postgres:16
```

On Debian or Ubuntu with PostgreSQL 16 installed, use the local server instead (`pg_lsclusters` shows the
cluster's name and state; these commands assume `16 main`):

```bash
sudo pg_ctlcluster 16 main start
sudo -u postgres psql -c "CREATE ROLE omop LOGIN SUPERUSER PASSWORD 'omop'"
sudo -u postgres createdb -O omop omop_test
```

Then enable the extension and tell the tests where the database is:

```bash
export OMOP_AGENT_TEST_DB_URL=postgresql://omop:omop@localhost:5432/omop_test
psql "$OMOP_AGENT_TEST_DB_URL" -c "CREATE EXTENSION IF NOT EXISTS pg_trgm"
```

## Checking a change

### Tests

```bash
pytest -q
```

The suite takes between 3 and 15 minutes. With the database set, the only skipped test is the slow scale
test in `tests/test_tolerant.py`, which `OMOP_AGENT_SLOW_TESTS=1` turns on. **Without
`OMOP_AGENT_TEST_DB_URL` the PostgreSQL tests are skipped**, so look at the skip count before you
call a run a pass. Run one file with `pytest -q tests/test_eras.py`, and do not run two suites against one
database at the same time.

`tests/test_hdss.py` builds a small HDSS dataset (`tests/fixtures/hdss/`, about 35 people) in which every
source row is one named case (`tests/hdss_cases.py`): duplicate and corrected registrations, partial and
invalid dates, residency episodes that overlap, touch, stay open or end after the extract date, clinic
patients who are not HDSS residents, ward stays, diagnoses whose codes belong to other domains, drug
courses, and deaths from two sources. It checks the CDM row by row, the check results and the gate.

`tests/perf/scale.py` is not part of the suite. It measures the build on synthetic sources of a million
people and a full Athena vocabulary (see "Measured performance" in
[docs/architecture.md](docs/architecture.md#measured-performance)).

No linter or type checker is configured.

### The offline demo

The demo runs the whole pipeline on synthetic data with recorded model answers, so it needs no model:

```bash
WORK=$(mktemp -d)
OMOP_AGENT_DB_URL="$OMOP_AGENT_TEST_DB_URL" omop-agent demo "$WORK/projects/demo"
```

It ends with `PASSED ->` and the path of the report, and exits 0. Look at what your change affects in
`$WORK/projects/demo/work/`: `report.html`, `dq_results.json`, `sql/`, `etl_spec.yaml` and `audit.jsonl`.
The demo builds into schemas named `demo_*`; pass `--schema-prefix` to keep two demos in one database
apart.

Recorded answers are looked up by stage and key, not by prompt text. A changed prompt therefore passes the
tests and the demo without being tested: run it against a real model
([docs/local-llm.md](docs/local-llm.md)).

### The web app

Serve the demo project, in the same shell:

```bash
printf 'local-check-1234\n' | omop-agent users add check --role operator --password-stdin --data-dir "$WORK/data"
OMOP_AGENT_DB_URL="$OMOP_AGENT_TEST_DB_URL" omop-agent serve --projects "$WORK/projects" --data-dir "$WORK/data" --port 8765
```

Sign in at <http://127.0.0.1:8765/login> as `check` and use the page you changed, in each role it
concerns (`omop-agent users set-role`). Stop the server with Ctrl+C.

### The Docker images

The `docker` and `docker-r` jobs in [.github/workflows/ci.yml](.github/workflows/ci.yml) build both images
and run the demo inside each. Run the same steps after changing a Dockerfile, `deploy/` or
`omop_agent/quality/r/`.

CI runs the suite, the demo and both image jobs on every push and pull request.

## Where things are

| Path | Contents |
|---|---|
| `omop_agent/pipeline.py`, `cli.py` | the stages and the commands that run them |
| `omop_agent/people.py`, `people_review.py` | which person each source row belongs to, and its confirmation |
| `omop_agent/profiling/`, `privacy.py`, `privacy_review.py`, `codes_review.py`, `lookalike.py` | profiling the source, and what of it may reach a model |
| `omop_agent/literals.py`, `outside.py`, `old_prompts.py` | what viewers and shared reports see, and files of the earlier rule |
| `omop_agent/design/` | designing and validating the ETL spec |
| `omop_agent/vocab/` | the Athena vocabulary, concept mapping and the mapping memory |
| `omop_agent/etl/`, `cdm/`, `sqlguard.py`, `pii_reads.py` | compiling the spec to SQL, checking it and running it |
| `omop_agent/quality/`, `report/` | the quality checks, the repair loop and the report |
| `omop_agent/llm/` | the model client, recording and replay |
| `omop_agent/web/` | the review web app |
| `omop_agent/demo/` | the demo's data generator, vocabulary and recorded answers |
| `omop_agent/resources/ohdsi/` | OHDSI's CDM and check definitions, unmodified (see its `NOTICE`) |
| `deploy/`, `Dockerfile`, `Dockerfile.r` | the Docker bundle and its images |

Do not edit the files in `omop_agent/resources/ohdsi/`; replace them with a newer OHDSI release and update
the `NOTICE`. OHDSI's primary-key and constraint scripts are kept with the set, but the build does not
apply them.

## Changes that need extra care

### Who may see or change what

A mistake in these places can expose patient data or let unreviewed work through. Test the refusal as well
as the permitted case, and have someone else review the change. The list may be incomplete: a change that
decides who sees something, or what leaves the server, belongs here too.

* **How people are counted**: `people.py`, `people_review.py`, and `common` in `privacy.py`, the only test of
  whether enough people have a value. A count that is missing withholds; nothing falls back to rows.
* **What reaches the model**: `omop_agent/privacy.py`, `privacy_review.py`, `codes_review.py`,
  `lookalike.py`, `literals.py`, `vocab/mapper.py`, `vocab/memory.py`, the repair agent's tools and
  `redact_error` in `quality/repair.py`, `quality/counting.py`, and any code that builds a prompt or a tool
  result. No patient row, value that few people have or direct identifier may reach a prompt, a tool
  result or an error sent to the model.
* **What leaves in files**: the shareable report (`build_report(..., shareable=True)` in
  `report/inspection.py`, `outside.py`), and the refusal of mappings that load direct identifiers (`_pii_loaded` in
  `design/validate.py`).
* **Review gates**: `approvals.py`, `Pipeline._gate`, `Pipeline._people_gate` (which nothing may skip but the
  demo), and the callers that choose the approver.
  `Pipeline.approver` defaults to `auto_approve`, so a gate is only as strong as `_pipeline` in `cli.py`,
  the `approve` command and `web/worker.py`.
* **SQL from the model or the spec**: `sqlguard.py` and its callers, and the database role each build step
  runs under (`target.etl_role`, `etl/runner.py`).
* **The web app**: `need(request, role)` in `web/app.py`; accounts in `web/users.py`; sessions, CSRF,
  sign-in limits, `safe_next` and the Content-Security-Policy values in `web/security.py`; the
  `csrf_token` fields and autoescaping of the templates; path containment in `web/projects.py`;
  `WORKER_HIDDEN_ENV` in `web/jobs.py`; the 0600 modes of `users.json`, `secret_key` and `access.jsonl`.
* **Files under `work/`**: the 0700 mode of a new folder and the 0600 modes of prompts and recordings
  (`workspace.py`, `llm/base.py`).
* **Deployment**: `deploy/compose.yaml` (the bind address, `FORWARDED_ALLOW_IPS`, the unpublished database,
  the read-only `source` mount), `deploy/postgres-init/10-omop-role.sh`, and the grants to
  `target.etl_role`.
* **Downloads**: link and archive handling in `vocab/download.py`.

Never commit patient data, a real source extract, a password or a key. Pass connection strings by
environment variable (`${VAR}` in `omop_agent.yaml`).

### What installed sites depend on

A change here reaches every existing install. Keep it compatible, or say in
[docs/upgrading.md](docs/upgrading.md) what a site must do:

* the `etl_spec.yaml` and `omop_agent.yaml` schemas, and the files under `work/` that a later run reloads;
* the approval digests (`omop_agent/approvals.py`): a changed digest withdraws existing approvals;
* the id maps and the ETL schema's tables, which keep ids across builds, and the helper functions'
  version (`FUNCTIONS_VERSION` in `omop_agent/cdm/ddl.py`), because their owner must install a new version
  once at each site;
* what the build does with an unchanged spec;
* the `users.json` format and the session key (a new key signs everyone out);
* `deploy/postgres-init/10-omop-role.sh`, which runs only when the database volume is created, so a change
  never reaches an existing install, and the image's user id (10001), which owns the mounted folders;
* command, option, environment-variable and exit-code meanings;
* what may reach the model, the web roles, the CDM version and the target database.

## Conventions

* **Comments** explain what the code cannot: a constraint, an invariant, a compatibility need or a reason.
  Leave out who asked for a change, review findings and issue numbers; those belong in the commit message.
* **Documentation** describes the software as it is now. Each subject has one home, and other pages link
  to it:

  | Subject | Home |
  |---|---|
  | commands, configuration, what the build does | [docs/usage.md](docs/usage.md) |
  | privacy, safety and the build role | [docs/privacy.md](docs/privacy.md) |
  | installing and operating the bundle | [docs/deploy.md](docs/deploy.md) |
  | model servers | [docs/local-llm.md](docs/local-llm.md) |
  | what a site must do after an update | [docs/upgrading.md](docs/upgrading.md) |
  | limits of scope | [docs/limitations.md](docs/limitations.md) |
  | defects, accepted risks, parked decisions | [docs/known-issues.md](docs/known-issues.md) |
  | how it works | [docs/architecture.md](docs/architecture.md) |
  | why it works that way | [docs/decisions/](docs/decisions/README.md) |

* **Known issues.** When you leave something undone on purpose, add it to `docs/known-issues.md` in the
  same commit, with what should prompt someone to pick it up. Delete the entry when you fix it.
* **Decision records.** Record a choice that is costly to reverse or likely to be questioned again. A later
  decision supersedes an earlier record; the earlier one is not rewritten.
* **Plans, audits, review notes and session logs** stay out of the repository. Move what remains true into
  the documents above.
* **Commit messages** describe the change and why it was made, for a reader who was not there.

## Security details

This repository is public. If a weakness could help someone reach patient data or a credential, or pass a
review gate, do not describe it in an issue, a commit, a pull request or a document. Open an issue that
gives only the area (or the number in `docs/known-issues.md`) and asks the repository's owner for a
private channel. Then list the area under "Entries with withheld details".
