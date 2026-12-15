# Installing omop-agent on a server (Docker)

This sets up omop-agent on the server that holds the source data. Patient data stays on that
server, and so does the LLM: an open-weight model served by llama.cpp in a third container
(see [local-llm.md](local-llm.md) for choosing the model). Only a project pointed at a model
server outside your machines sends anything out, and then only aggregates (see "Privacy and
safety" in the README).

You get two containers, started together by `deploy/compose.yaml`:

| Container | What it is |
|---|---|
| `db` | PostgreSQL 16 for the staged source, the vocabulary and the OMOP CDM. It is not reachable from outside the server. The app uses its own `omop` role, which is not a superuser. |
| `app` | The omop-agent command line and the review web app on port 8000. It runs as an ordinary user. |

It also uses four folders next to `compose.yaml`:

| Folder | Holds |
|---|---|
| `projects/` | One sub-folder per project: `omop_agent.yaml` and its `work/` (specs, mappings, logs, reports). |
| `data/` | The web app's accounts, its session key and the sign-in log. |
| `athena/` | The unpacked Athena vocabulary download. |
| `source/` | Source CSV exports. The app can read them but not change them. |

## Two images

* `Dockerfile` (the default): the command line and the web app. Quality checks use the
  built-in engine.
* `Dockerfile.r`: the same plus R, Java, Achilles and the official OHDSI DataQualityDashboard,
  about 1 GB larger. Projects created in it run Achilles and the full DQD on every final CDM
  (`quality.use_r_dqd`), and a run fails rather than silently skipping them if R cannot run
  (`quality.require_r_dqd`). Achilles' results in the results schema are what ATLAS needs for
  its Data Sources pages. To use it, set in `.env`:

  ```bash
  OMOP_AGENT_DOCKERFILE=Dockerfile.r
  OMOP_AGENT_IMAGE_TAG=local-r
  ```

## Requirements

* Linux with Docker Engine and Docker Compose v2.
* For the app and the database: about 4 CPU cores and 16 GB RAM. Disk: about 10 GB for a full
  vocabulary, plus your data.
* For the model (the `llm` service): RAM for its weights plus about 20 %, and as many cores as
  you can give it. gpt-oss-120b, the default, needs 96 GB or more of RAM and 65 GB of disk; a
  smaller model fits less (see [local-llm.md](local-llm.md)). It can also run on a separate
  server on your network.
* Outbound HTTPS to `huggingface.co` (and its download hosts) once, to fetch the model
  weights, or copy them in. Outbound HTTPS to `athena.ohdsi.org` only if you download the
  vocabulary from the server; otherwise copy the unpacked bundle into `athena/`.

## Install

```bash
git clone https://github.com/Alvin-Nahabwe/automated-omop-etl.git
cd automated-omop-etl/deploy
cp .env.example .env
chmod 600 .env
```

Edit `.env`:

* `POSTGRES_PASSWORD` and `OMOP_DB_PASSWORD`: two different passwords made of letters and
  digits, for example from `openssl rand -hex 24`.
* `LLM_MODEL_FILE`, `LLM_MODEL_NAME`, `LLM_CONTEXT`: the model's GGUF file in `models/` (the first
  part, for a model split into several files), the
  name projects use for it, and its context length. The defaults are for gpt-oss-120b.
* `OMOP_AGENT_LLM_API_KEY`: the model server's key, needed to start the `llm` service, which
  refuses to start without one (so nobody else on the compose network can use the model).
  At least 16 letters and digits only, for example from `openssl rand -hex 24`. The app sends the same key to
  it, and a key is sent over plain `http` only to this machine's own loopback address, so each
  project that uses the `llm` service needs `allow_http_key: true` under `llm:` in its
  `omop_agent.yaml`.
* `LLAMA_CPP_IMAGE`: only to run another llama.cpp release than the pinned one, or to pull it
  from a mirror (see "Updating").
* `ATHENA_DOWNLOAD_URL`: the link Athena e-mails you, if you download the vocabulary here.
  Treat it like a password.
* `OMOP_AGENT_WEB_SECRET`: optional. A key of at least 32 characters, with at least 8
  different ones, for signing sessions, for example from `openssl rand -hex 32`. If it is empty,
  one is generated in `data/secret_key` and kept across restarts. The app does not start on a key
  file it cannot use (fewer than 32 printable characters, fewer than 8 different characters, or
  not a readable file); see Troubleshooting.
* `OMOP_AGENT_UID` and `OMOP_AGENT_GID`: the output of `id -u` and `id -g`. The app then writes
  files as you, and you can edit them.

Download the model weights into `models/` (about 65 GB for gpt-oss-120b; any machine with
Python and access to Hugging Face can do it, then copy the folder):

```bash
pip install -U huggingface_hub
hf download ggml-org/gpt-oss-120b-GGUF gpt-oss-120b-MXFP4.gguf --local-dir models/
```

Then start it:

```bash
mkdir -p projects data athena source models
docker compose --profile llm up -d --build --wait  # waits until healthy: up to the model server's 15-minute start period
docker compose ps                                   # all three should be "healthy"
docker compose run --rm app users add YOUR-NAME --role operator --full-name "Your Name"
```

Without `--profile llm` the model container is not started: use that when the model runs on
another server (set `OMOP_AGENT_LLM_URL` in `.env`) or no project needs it.

The app now listens on `http://127.0.0.1:8000` on the server. For other people to use it, put
it behind HTTPS (next section).

To try it first, create the demo project (synthetic data, recorded answers, no model needed).
Then sign in and press **Continue the pipeline** on its page:

```bash
docker compose run --rm app demo /srv/projects/demo --no-run
```

To check the model, create a project (below) and run
`docker compose run --rm app llm-check -c /srv/projects/<name>/omop_agent.yaml`, or run the demo
against it: `docker compose run --rm app demo /srv/projects/demo-llm --provider openai_compatible
--llm-url http://llm:8080/v1 --llm-model gpt-oss-120b --no-run`. On a CPU the demo's design and
mapping take a while (see "Speed" in [local-llm.md](local-llm.md)).

## HTTPS

Keep the app on `127.0.0.1` (`OMOP_AGENT_BIND`) and let your usual web server terminate HTTPS
and forward to it. Example for nginx on the same server:

```nginx
server {
    listen 443 ssl;
    server_name omop.example.org;
    ssl_certificate     /etc/ssl/certs/omop.crt;
    ssl_certificate_key /etc/ssl/private/omop.key;
    client_max_body_size 2m;
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto https;
        proxy_read_timeout 120s;
    }
}
```

Then set `OMOP_AGENT_SECURE_COOKIES=true` in `.env`, so the session cookie is only sent over
HTTPS, and run `docker compose up -d`.

The app slows down password guessing per user and per client address. Inside the container,
every connection appears to come from Docker's gateway, so the app uses the address your proxy
reports in `X-Forwarded-For`. `FORWARDED_ALLOW_IPS=*` (the default) trusts that header. This is
safe while the port is bound to 127.0.0.1, because only programs on the server can reach it.
If you bind the app to a network address instead, set `FORWARDED_ALLOW_IPS` to the gateway
address your proxy's requests come from.

The app has no single sign-on or two-factor login yet. Make it reachable only from your
internal network or VPN.

## A first real project

1. Put the source exports in `source/<name>/`, one CSV per table.
2. Get the vocabulary, in one of two ways:
   * Copy the unpacked Athena bundle into `athena/`.
   * Download it from the server:
     `docker compose run --rm app vocab-download --dest /srv/athena -c /srv/projects/<name>/omop_agent.yaml`.
     Run this after step 3, because it needs the project's config file.
3. Create the project:
   ```bash
   docker compose run --rm app init /srv/projects/<name> --name "<name>" \
       --source /srv/source/<name> --athena-dir /srv/athena
   ```
   This writes `projects/<name>/omop_agent.yaml`. Its database URL is
   `${OMOP_AGENT_DB_URL}`, so no password is stored in it. Its schemas are named after the
   project (`<name>_cdm`, `<name>_src`, ...), so projects in the same database don't overwrite
   each other; the app refuses to run a project whose schemas another project uses. Review the
   privacy settings in that file. If the model runs on this server (the `llm` service) or on
   another machine you control, uncomment `on_premises: true` under `llm:`. Until then the
   project stops for the privacy review. Leave it commented when the
   address forwards to a model elsewhere, such as a tunnel, a gateway or an Ollama cloud model.
   The bundle's `llm` service needs a key (see `.env`), and the app sends a key over plain
   `http` only to this machine's own loopback address, so for this service also uncomment
   `allow_http_key: true` under `llm:`: it is not set for you.
   Set two values the build cannot know:
   * `cdm_source.source_release_date`: the date of the data extract. Residency episodes that are
     still open (no exit date) end on it. Unset, the build derives a date from the exit dates and
     writes it to `cdm_source`; the `etlSourceReleaseDate` check fails while open episodes end on
     it (and is fatal when that date is after the day of the build).
   * `etl.timezone`: the site's time zone, e.g. `Africa/Nairobi`, when times in the source carry an
     offset or `Z` (ODK submission times do). The build converts them to it. Unset, each time is
     kept as written, and a design that reads times with `Z` or with several different offsets
     fails validation.
4. In the browser, open the project and press **Continue the pipeline**. The first run
   profiles the source. A project whose prompts may leave the server (a model server
   without `llm.on_premises: true`) then stops for the
   **privacy review**, before anything is sent. A reviewer opens the **Privacy** tab, checks the withheld columns and the profile
   exactly as the model will see it (look for names, phone numbers, local ID numbers, GPS or free
   text among the listed values), fixes the settings if needed and approves it. A column added
   to `privacy.pii_columns` is withheld at once. One released with `privacy.not_pii_columns`
   only shows values after the source is profiled again (**Start over**).
5. **Continue the pipeline** again: the model interprets the profile, the vocabulary is loaded (a
   few minutes for a full bundle) and the ETL design is drafted. The run then stops until a
   reviewer approves the design.
6. A reviewer reads **ETL design** and approves it, or asks for changes. Changes are made by
   editing `projects/<name>/work/etl_spec.yaml` on the server and approving again. The page
   shows what changed.
7. **Continue the pipeline** again: the codes are mapped and the run stops at the mappings.
   Reviewers work through **Code mappings** (the "Needs review" filter first) and approve them.
8. **Continue the pipeline**: the CDM is built, checked and repaired, and the report is written.

A run pauses at a review step whenever what was approved has changed. That happens after a
hand edit, after the repair agent changes the design, or when new source codes appear. The
spec page shows those changes as a diff.

## Data protection

Before the first real project, agree the following with APHRC's data protection officer or
ethics committee. With the self-hosted model nothing leaves the server. Pointing a project at a
model server you do not control (`llm.base_url` elsewhere, without `llm.on_premises: true`) sends
aggregates derived from health records to that service, possibly outside Kenya, which the Data
Protection Act expects to be covered.

* **What leaves the server**, and only for projects whose model server is not on your
  machines: column names and statistics, values seen at least `privacy.min_cell_count` times
  (5 by default), the source codes being mapped with their counts, aggregate counts from the
  repair agent, and
  database error messages with their values removed. Never patient rows, rare values or the
  values of withheld columns. Every prompt and answer is kept in the project's
  `work/llm_calls/`. `privacy.send_values_to_llm: false` sends statistics only;
  `llm.provider: none` sends nothing (you then write the ETL design yourself).
* **The privacy review** is the control point for those projects: a named reviewer approves
  what will be sent before the first call, and again whenever the source or the settings change.
  Projects on the self-hosted model that declare `llm.on_premises: true` skip it, because
  nothing is sent; the same data-minimisation
  rules still decide what the model sees, and every prompt is still kept in `work/llm_calls/`.
* **What stays on the server**: the staged copy of the source (including identifier columns)
  in the `<project>_src` schema, the CDM, the work folders and the backups. Keep the server,
  the backups and `.env` under the same controls as the source data.
* **Ending a project**: drop its schemas (`DROP SCHEMA <project>_src, <project>_cdm, ... CASCADE`
  as the `postgres` user), delete `projects/<project>/` (which holds `llm_calls/`) and remove it
  from the backups, as your retention policy requires.

## Roles

| Role | Can |
|---|---|
| viewer | read the designs, the mappings and the shareable report, and follow runs and the audit trail; not what can quote source data (see below) |
| reviewer | also edit mappings and approve the design and the mappings |
| operator | also start and stop pipeline runs |

Viewers are not shown what can quote a value from the source data: a run's log and error messages,
the messages of the design checks, the details of each activity other than names and states,
reviewers' and approvers' notes, source codes and terms seen fewer than `privacy.min_cell_count`
times, and the full report (they get the shareable copy). Give an account that needs them the
reviewer role.

Manage accounts on the server:

```bash
docker compose run --rm app users list
docker compose run --rm app users add NAME --role reviewer
docker compose run --rm app users passwd NAME
docker compose run --rm app users set-role NAME operator
docker compose run --rm app users disable NAME
```

Changing an account signs it out everywhere, and so does signing out. Approvals and edits are recorded with the user name
in each project's `work/audit.jsonl` (the **Audit trail** tab). Sign-ins are logged in
`data/access.jsonl`.

## Backups

Back up three things: the database, the `projects/` and `data/` folders, and `.env`.

```bash
umask 077   # the backups contain patient data and secrets
docker compose exec -T db pg_dump -U postgres -Fc omop > omop-$(date +%F).dump
tar czf omop-files-$(date +%F).tgz projects data .env
```

`data/` holds the session key and the account password hashes. `.env` holds the database
passwords and API keys. Store both like other secrets. Files restored from a backup must be owned
by the account the app runs as (`OMOP_AGENT_UID`) with mode 0600: the app narrows wider modes at
start and warns, but cannot do so for a file owned by another account.

## Updating

```bash
git pull
docker compose up -d --build
```

Accounts, projects, approvals and the database are kept.

`docker compose up` leaves the model server alone, because it is in the `llm` profile. After an
update that changes it, or after setting `LLAMA_CPP_IMAGE`, recreate it, together with the app (which
takes the same key):

```bash
docker compose --profile llm up -d --wait
```

`--wait` returns when every container is healthy, and fails when one is not: a server that refuses to
start, or one whose health check never passes. Loading the weights can take up to the health check's
start period (15 minutes) plus five failed checks 30 seconds apart before it reports a failure. Without
`--wait`, `up -d` prints "Started" for a container that then restarts in a loop.

The bundle runs llama.cpp release b13043, pinned by digest. Releases are listed at
https://github.com/ggml-org/llama.cpp/releases (tags `b<number>`). To move to a newer one, read the
digest of its `server-b<release>` tag from the `Digest:` line of:

```bash
docker buildx imagetools inspect ghcr.io/ggml-org/llama.cpp:server-b13043
```

with that release's number in place of 13043. Set
`LLAMA_CPP_IMAGE=ghcr.io/ggml-org/llama.cpp:server-b<release>@sha256:<digest>` in `.env`, recreate
the service as above, and check it with
`docker compose run --rm app llm-check -c /srv/projects/<name>/omop_agent.yaml`, which also sends one
request without the key and fails when the server does not refuse it. The image must contain
`/bin/sh`, `curl` and `/app/llama-server`, and its server must read its key from `LLAMA_API_KEY` and
require it on `/props`, as the releases from b6000 to b13043 do (their source lists the paths that are
open: `/props` is on none of the lists): the service's health check asks `/props` with and without
the key. When a digest is
given the tag is not checked: a new tag with the old digest still runs the old image.

The database image is pinned the same way (`postgres:16` by digest, read from Docker Hub on
2026-12-14); `POSTGRES_IMAGE` in `.env` replaces it. A PostgreSQL major version cannot be started on
the data of another: dump and restore first.

All containers run with `no-new-privileges`. The app and the model server also run with every Linux
capability dropped and a read-only root file system (the app writes only to its three writable mounted
folders and `/tmp`); the model server reads the files in `models/` as root without the
capability that bypasses file permissions, so they must be readable by everyone on the server.

Run on 2026-12-08: the `imagetools inspect` command, which printed
`Digest: sha256:fd349ea1bebb5b2eb1e31987260d955261d6c9f2d72bf7768d7922e76f0dcb1a`. Run on 2026-12-14:
`docker compose --profile llm up -d --wait` with an empty key (exit 1 after 7 s, `container ... is
unhealthy`, the reason in `docker compose logs llm`) and with a key (exit 0 in 7 s, all three containers
healthy), with a llama.cpp b13043 server built from source in place of the pinned image (a model of
1 MB), and the check of the key sent without it (`llm-check`'s first check) against that server,
against one started without a key (failed, as intended) and against stand-ins. Not run: the pinned
llama.cpp image itself (its download host was refused), a full `llm-check` on the bundle's model and
the `docker compose --profile llm up -d` of the pinned image.

An update can change the CDM that an unchanged design builds. The update that added one row per
key, the observation-period merge, routing by domain and the eras does: the first build of each
project after it says so in its log and in the **Audit trail** (an `upgrade_notice` event), and
the README's "Upgrading" section lists the changes. Approved designs and mappings stay
approved. Things to check after an update:

* The first build installs a new version of the helper functions in the project's ETL schema. The
  app's `omop` role owns that schema, so this needs nothing from you. If a project sets
  `target.etl_role`, the build grants the ETL tables it creates to that role; the role needs the
  privileges listed under "Privacy and safety" in the README, now including DELETE on the CDM
  tables (the observation-period merge and the route steps move rows by deleting them).
* Every build now empties all the tables records can be moved to by domain, also those the
  design does not load: rows put into the CDM schema by anything other than the design are lost.
* CSV sources: staging now stores `NA`, `NULL`, `\N` and `.` as empty values. This takes effect
  when the source is staged again:
  `docker compose run --rm app profile -c /srv/projects/<name>/omop_agent.yaml`, then **Continue
  the pipeline**. A project that goes through the privacy review then needs a new approval.
  Don't use **Start over** for this: it also redrafts the ETL design and maps every code again. Set
  `source.na_values: []` in the project's config to keep these values as data.
* A project on the `llm` service (or another model server) no longer skips the privacy review
  because its address is local (`http://llm:8080/v1`). If the model runs on machines you
  control, add `on_premises: true` under `llm:` in `projects/<name>/omop_agent.yaml`; otherwise
  a reviewer approves the **Privacy** tab at the next run. Until one of the two happens, the
  project stops at the privacy review. `docker compose run --rm app status -c
  /srv/projects/<name>/omop_agent.yaml` says which applies. Not run.
* Set `cdm_source.source_release_date` and, where needed, `etl.timezone` (see "A first real
  project", step 3), and read the new failed checks in the report: the build now reports what it
  could not read, what it merged and what it moved.

## Troubleshooting

* **`429 Too Many Requests` from Docker Hub.** Set
  `PYTHON_IMAGE=mirror.gcr.io/library/python:3.12-slim` and
  `POSTGRES_IMAGE=mirror.gcr.io/library/postgres:16` in `.env`.
* **Your network inspects TLS** and `pip` fails during the build. Build the image once, giving
  it your proxy's CA certificate:
  `docker build --secret id=extra_ca,src=/path/to/ca.crt --build-arg HTTPS_PROXY=$HTTPS_PROXY -t omop-agent:local ..`.
  Then run `docker compose up -d` without `--build`.
* **The `llm` container keeps restarting.** `docker compose logs llm` says why, and
  `docker compose --profile llm up -d` reports "Started" either way (use `--wait`), so look there
  first. One `unauthorized: Invalid API Key` line per container start is the health check asking
  whether a request without a key is refused, and each `llm-check` run adds one; any others come
  from a client with a wrong or missing key. Without
  `OMOP_AGENT_LLM_API_KEY` in `.env` (or with a key of fewer than 16 characters or with anything but
  letters and digits in it) the model server refuses to start. A variable of the same name exported in
  your shell overrides `.env`: unset it. After fixing `.env`, run
  `docker compose --profile llm up -d --wait`, not `up -d llm`: the app has to be recreated too, to
  receive the new key. Another cause: the files in `models/` must be readable by the model
  container's user (root, without the capability that bypasses file permissions): `chmod a+r
  models/*.gguf` (every part of a split model) and `chmod a+rx models` (Not run: the log then names
  "Permission denied"). A third: the log restarts in the middle of loading with no error, which is a
  kill for lack of memory (the model needs about its file size in free RAM, besides the context):
  `docker inspect --format '{{.State.OOMKilled}}' <container>` says true for a limit set on the
  container (Run: it printed false for a healthy container), and for a kill by the host `dmesg` or
  `journalctl -k` holds an "Out of memory" line (Not run in this bundle; seen in a session that loaded a
  model larger than the free memory).
* **"cannot reach the model server" from a project on the `llm` service.** Check
  `docker compose logs llm` first: while that container is restarting its name does not resolve, and
  the cause is in its own log, not in the project's configuration. A "refused the credentials"
  message after setting the key usually means the app was not recreated: run
  `docker compose --profile llm up -d --wait`.
* **"Permission denied" under `projects/` or `data/`.** Set `OMOP_AGENT_UID` and
  `OMOP_AGENT_GID` in `.env` to the folders' owner, or `chown` the folders to 10001:10001.
* **The `app` container keeps restarting.** `docker compose logs app` says why. When it names the
  session key file, delete `data/secret_key` (a new key is generated, which signs everyone out), or
  write a key into it as the README describes under "Upgrading".
* **Every page says "Sign-in unavailable"** (HTTP 503). The accounts file `data/users.json` cannot
  be read, went missing after accounts were seen, or holds something this program does not write: an
  empty file, a missing field, a value of another type, or an account name `omop-agent users add`
  would refuse (a hand edit, for example). `docker compose logs app` names the file, the account and
  the field while pages are requested: again when the reason changes, otherwise at most once a minute,
  and a `WARNING` line says when the file can be read again. Restore it from a backup, owned by
  `OMOP_AGENT_UID` with mode 0600, or correct the named field by hand; no restart is needed. A browser
  that stayed signed in through the outage is checked as usual once the file is back, so the page
  offers it a sign-out meanwhile. `/healthz`, which the container's health check reads, reports only
  that the app answers, so the container stays healthy during this. When the file cannot be read at
  start, the app does not start: the container keeps restarting and its log gives the same reason. A
  missing file at start is a first run: the app starts with no accounts. (Not run in this bundle; the
  page and the log lines were seen with `omop-agent serve` outside Docker.)
* **"The vocabulary database cannot be reached"** on the mappings page. Check
  `docker compose ps` and `docker compose logs db`.
* **`init` scripts did not run** (no `omop` role). They only run when the database volume is
  first created. To start the database from scratch, run `docker compose down -v`; this
  deletes the database.
