# Upgrading

What a site has to do, or will see change, when it moves an existing install to a newer version.
How to update the Docker bundle itself is in [deploy.md](deploy.md#updating).

There are no numbered releases yet, so changes are listed by date, newest first. Find the date of
your current checkout before you update:

```bash
git log -1 --format=%cs
```

Then read every section with that date or a later one, in the new version's copy of this page. Before
you update, `git fetch origin main` and `git show FETCH_HEAD:docs/upgrading.md` show it.

In the Docker bundle, `omop-agent <command>` is
`docker compose run --rm app <command> -c /srv/projects/<name>/omop_agent.yaml`; leave out `-c ...`
for the `users` commands.

What holds for every update so far:

* Existing files keep loading: `omop_agent.yaml` (except for the settings removed on 2026-12-09),
  `etl_spec.yaml`, `etl_run.json`, `dq_results.json`, `profile.json` and `decisions.json`.
* Approved designs and mappings stay approved, and the update of 2026-12-29 asks for the privacy review
  again. The validator may still refuse an approved design under a newer rule; the message names the field
  and the rule.
* Person and visit ids are kept.

Back up the database and the project folders first ([deploy.md](deploy.md#backups)). These steps have not
been tested on an existing install.

After any update, run `omop-agent status` in each project. It says which reviews apply. Then run
`omop-agent llm-check` if the project uses a model.

## 2026-12-29

**`privacy.min_cell_count` now counts different people, not rows** ([privacy.md](privacy.md#how-people-are-counted)).
Every project stops once, before its next run, until someone confirms how each table leads to a person.

What to do in each project:

1. **Before the first scheduled run**, start one by hand: `omop-agent run`. It uses the staged source,
   proposes the links and stops. Until the links are confirmed, every run exits with code 2, including
   `run --yes`, `--recorded-approvals`, and projects with an on-premises model or none.
2. Check the links on the **People** page or in `work/people.yaml`, then confirm them there or with
   `omop-agent approve people --by NAME`.
3. Run again. The source is profiled anew. A project that needs a privacy review is asked for it once
   more, and may be asked to approve codes that the review did not show.
4. **Look at what the old rule wrote.** `omop-agent status` says when prompts, profiles and shareable
   reports from before are still there. `omop-agent old-prompts` lists them, and
   `omop-agent old-prompts --delete` removes them after asking. Backups keep their copies.
5. **Close the work folder** to other accounts of the server: `chmod 700 work`. Only new projects get
   this by themselves. In the Docker bundle, `sudo chmod 700 projects/<name>/work`.

What changes:

* **Approvals lapse when the model server's address changes.** The privacy review and the confirmation of
  the links are asked again, with the reason.
* **Viewers of the web app** no longer see the text of the privacy review, the YAML and the changes of the
  design, descriptions and reasons in it, or constants that are not common source values.
* **A shareable report from before is not shown in the web app** until the report is written again
  (`omop-agent report`, or the next run). New ones leave out all text that a person or the model wrote.
* **The mapping memory.** New projects have none until `mapping.memory_path` is uncommented. Existing
  configurations keep theirs. Mappings that other projects recorded before the update are not used until
  those projects record again, because nobody counted the people who had each term.
* **The repair agent's counts** are rounded to ten, refused more often, and refused for the CDM when
  the design takes persons from a column other than the confirmed one or loads tables with custom SQL.
* **`privacy.min_cell_count` must be at least 1.** A configuration with 0 or less no longer loads. With 1,
  the values of single people are shown, and the links are confirmed only when somebody accepts that warning.
* **A source column named `omop_person` must be renamed**, because the tool uses that name. The links cannot
  be confirmed until it is.
* **Profiling takes two to four times as long** ([architecture.md](architecture.md#measured-performance)).
  It runs once for each extract.
* `--remap` asks for the review of the codes again when codes are sent that nobody has seen.
* **Going back to an older version** drops the two new reviews from `work/approvals.json` when that version
  writes the file, and it counts rows again.

## 2026-12-15

* **Shareable reports show a model error by its type and a fixed sentence.** A shareable report
  written before the update is not rewritten: run `omop-agent report`, or wait for the next run. The
  message of a stage that failed before the update is left out of it.
* **Viewers of the web app** no longer see a mapping's rationale when it holds a model server's
  error message.
* **The repair agent's edits are counted once, after its run, and a round is kept or dropped as a
  whole.** A dropped round's edits are listed in `repairs.json` with `reverted: true`, which before
  only meant "rolled back". The shareable report shows such edits without expression or rationale. New
  audit events: `repair_edits_dropped`, `repair_check_timed_out`, `repair_dry_run_failed` and
  `repair_count_failed`.

## 2026-12-14

### The web app and accounts

* **`data/users.json` is refused unless this program wrote it.** Each account needs all six fields
  (`role`, `password`, `full_name`, `active`, `epoch`, `created_at`) with their types, under a name
  `omop-agent users add` accepts. If a script writes the file, correct the script, or move the file
  aside and create the accounts again. The file may not be a link.
* **Data files are narrowed to mode 0600 at start.** If a file belongs to another account, the app
  warns, starts anyway and prints the `chown` command to run.
* **A weak session key stops the app.** A key in `data/secret_key` or `OMOP_AGENT_WEB_SECRET` needs at
  least 8 different characters. To go on, delete `data/secret_key` or set a new
  `OMOP_AGENT_WEB_SECRET`, for example from `openssl rand -hex 32`. Either signs everyone out. A key
  the app generated is never refused.
* The sign-in log gains the events `login_busy`, `login_error` and `logout_partial`.

### The Docker bundle

* **The `llm` service needs a key.** Set `OMOP_AGENT_LLM_API_KEY` in `.env` (at least 16 letters and
  digits), and `allow_http_key: true` under `llm:` in each project that uses the service. Without the
  `llm` profile nothing changes.
* **Containers are locked down**: read-only root file system for the app and the model server, all
  capabilities dropped, `no-new-privileges`. The files in `models/` must be readable by everyone on the
  server (`chmod a+r`).
* Recreate all containers, so that the app receives the key too:
  `docker compose --profile llm up -d --wait`.
* A replacement `LLAMA_CPP_IMAGE` must contain `/bin/sh`, `curl` and `/app/llama-server`, and its
  server must read its key from `LLAMA_API_KEY`.

### Designs and builds

* **A join may link only on columns the privacy review flags.** A spec whose join compares another
  column with an identifier is refused with "selects its rows by direct identifier column(s)". If the
  column is a record number to join on, add it to `privacy.pii_columns`. Where the privacy review
  applies, it then needs a new approval.
* **`omop-agent build` refuses a source that has not been profiled.** Run `omop-agent profile` first.
  Only a project whose `work/profile.json` was deleted is affected.
* **A database that cannot run the scope check stops the stage** with the database's error. Before, it
  was reported as an error of the spec.

### The repair agent

* **A repair after which any CDM table loads fewer rows is undone, and the repair loop ends.** This
  includes a repair that rightly loads fewer rows, such as one that removes duplicates. A person makes
  such a change. Before, only a loss of more than 5% of a table was rolled back.
* An edit is refused only when it affects at least `privacy.min_cell_count` records.

### The model server

* **HTTP 401 or 403 stops the run** with an error that says where the key was read from. Before, terms
  were left unmapped. `omop-agent llm-check` shows the refusal as a failed check.
* A missing or unreadable `llm.ca_file` fails with the setting's name.

### The mapping memory

* **A project's descriptions stop being shared as soon as its privacy settings change**, until it
  records again.
* **Descriptions recorded before the update are withheld** from other projects' prompts, because they
  carry no fingerprint of those settings. To share them again, run `omop-agent mapping-memory` in each
  project. Their concepts are still offered meanwhile.
* The first command after the update adds a column to the memory file, and
  `work/mapping_memory.json` now names where the project last recorded. If a warning says that file
  could not be read, check it, then remove it; the next record writes it again.
* `omop-agent mapping-memory` exits 1 when recording fails. For a project that recorded before the
  update, a failed recording always reports that its entries may still be offered
  (`withheld: false`), because the older record names no file.

## 2026-12-10

* **Viewers no longer see what can quote source data**: run logs and error messages, design-check
  messages, notes, rare codes and terms, small counts and the full report. An account that needs them
  needs the `reviewer` role (`omop-agent users set-role NAME reviewer`), which also lets it approve. A
  viewer gets no report while the shareable copy is missing or older than the full one; run
  `omop-agent report`. Do the same for a shareable copy written before this version: it still holds
  approvers' notes and values from database errors.
* **The web app stops on a session key it cannot use**: fewer than 32 characters, not printable ASCII,
  not a regular file, or unreadable. It never replaces the file. Delete it, and a new key is generated
  at the next start, which signs everyone out. Or write a key as the app's account, in the data
  directory:

  ```bash
  (umask 077; openssl rand -hex 32 > secret_key)
  ```

* **Person and visit keys follow a small grammar**: columns, text literals, `||`, `COALESCE` and casts
  to `text` or `varchar`.
  * Functions (`upper`, `trim`, `{etl}.try_*`), `CASE`, `NULLIF`, comparisons and subqueries are
    refused.
  * So is a literal fallback such as `COALESCE(x.id, 'UNKNOWN')`, which merges people into one.
  * In a mapping a column is written `alias.column`; in `person_key` and `visit_key` it is a bare
    column of the key table, which must be a staged source table.
  * If a key turned a placeholder such as `NA` into no key, list the placeholder in
    `source.na_values`. If it normalised a value, add the normalised value to the source extract as a
    column of its own.
* **A filter, dedup order or join condition may not read a direct identifier.** Keys and links between
  record numbers stay allowed. To keep such a filter, add the result of the test to the source extract
  as a column (a flag, for example) and filter on that.
* **Errors withhold more**, in prompts and in the shareable report: everything from `DETAIL:` on, and
  numbers outside quoted names. The full error is in the run's own files.
* **An R run that returns no checks now fails.** It used to count as passed, even with
  `quality.require_r_dqd`. R's error output is in `dqd/rscript.stderr`, and the full log in
  `dqd/rscript.log`.
* **A suggestion approved in the web app stays approved** in a vocabulary whose fields expect different
  domains. One that an earlier run turned back to UNCHECKED stays so. It shows "Reviewed" with its
  reviewer's name; approve it again to keep it.

## 2026-12-09

* **The hosted Claude provider is removed.** A project with `provider: anthropic`, `llm.effort` or
  `llm.use_fallbacks` stops when its configuration is loaded.
  * Set `provider: openai_compatible` and `llm.base_url` to your model server
    ([local-llm.md](local-llm.md)), use `llm.reasoning_effort` in place of `llm.effort`, delete the
    old settings, and run `omop-agent llm-check`.
  * The project stops for a privacy review unless it declares `llm.on_premises: true`.
  * Remove `ANTHROPIC_API_KEY` from `deploy/.env`.
* **A key is sent only over https, or over http to this machine.** This also covers a user, password or
  query string in `llm.base_url`. Use an `https://` address, with `llm.ca_file` for a private
  certificate authority, or set `llm.allow_http_key: true` when the network between the machines is
  yours.
* **A spec's SQL may use only its project's own tables, and functions that act on the row.** Refused,
  among others: tables outside the source, ETL and vocabulary schemas, the system catalogs, functions a
  site created, row locks, a named text-search configuration (`to_tsvector('english', x)`) and an
  encoding name (`convert_from(x, 'UTF8')`). Fix the field in the review, or let the designer revise
  it.
* **The database checks which columns each loaded value reads.** A spec that passed before can fail
  with `loads direct identifier column(s) ...`; change or clear the field it names. A staging table
  added since the last profile needs `omop-agent profile` again.
  * The role in `target.url`, and `target.etl_role` when set, need the right to create temporary
    objects. PostgreSQL grants it to every role unless the site revoked it.
  * The mapper may skip `concept_map` fields it read before. They are listed in the log and in the
    `vocab_pii_fields_skipped` audit event. Files that earlier runs wrote are not cleaned: check
    `work/mappings/` for values of such a field, and remove them.
* **The mapping memory records each project's privacy settings, and its file loses other accounts'
  access** when it is next opened. Access through the file's group is kept. An earlier version can
  still read the file but no longer record in it. Descriptions already sent stay in the
  `work/llm_calls/` of the projects that sent them.
* **Sign-in sets a second cookie**, `omop_agent_device`, sent only to `/login`, so that failed sign-ins
  from elsewhere do not lock out the browser an account last used. A new session key makes every browser
  a new one again.

## 2026-12-08

* **Where the model runs is declared, not inferred from its address.** A project on a local address,
  including the bundle's `llm` service, stops for the privacy review at its next model call unless it
  sets `llm.on_premises: true`. Set it only when the model runs on machines you control.
* **Mappings reused from the memory are UNCHECKED**, and are reused only within the same source
  vocabulary.
  * They are still loaded while `mapping.use_unchecked_in_etl` is true (the default). With it false,
    newly reused mappings are not loaded until a reviewer approves them.
  * `mapping.memory_auto_approve: true` restores automatic approval.
  * Mappings already approved stay approved until terms are mapped again. After `--remap` the reused
    ones, the project's own included, need approving again.
* **A design with errors stops at its review gate**, also with `--yes`. Fix `etl_spec.yaml`, or run
  with `--redesign`. `omop-agent approve design` and the web app's approval now need the project's
  database, and are refused while a run of the project is in progress.

  | Command | Exit code |
  |---|---|
  | `run`, design with errors | 1 |
  | `run`, spec changed during the review | 2 at the prompt, 1 with `--yes` |
  | `design`, draft with errors (the draft is kept) | 1 |
  | `approve design`, design with errors | 1 |
  | `approve design`, a run in progress | 3 |

* **A design that failed part-way resumes** from the answers kept in `work/llm_answers/design/`.

## 2026-11-24

* **The default provider is a self-hosted model** at `http://127.0.0.1:8080/v1`, `gpt-oss-120b`. A
  project that names no provider needs a model server ([local-llm.md](local-llm.md)).

## 2026-10-08

This update changes the CDM that an unchanged design builds. The first build of each project after it
says so in its log and in an `upgrade_notice` event of `audit.jsonl`. The conventions are described in
[usage.md](usage.md#what-the-build-does-beyond-the-mappings).

### Before the first build

* **Grant DELETE to `target.etl_role`**, if the project sets one. Without it the first build fails at
  `observation_period_merge`. The full grants are in [privacy.md](privacy.md#the-build-role).
* **Run the first build as the owner of the helper functions.** The build installs a new version of
  them in the ETL schema, and stops with a message when it runs as another user. In the Docker bundle
  the app's `omop` role is the owner, so nothing needs doing there. Installing drops
  EXECUTE grants made by hand to other roles; PUBLIC and `etl_role` get theirs.
* **Move other loads into the spec.** Every build now empties all the tables records can be moved to by
  domain (`condition_occurrence`, `procedure_occurrence`, `drug_exposure`, `device_exposure`,
  `measurement`, `observation`) when the spec loads any of them. Rows loaded into them outside the spec
  are lost.
* **Remove routing written by hand** (a second mapping of the same codes with a filter on
  `{vocab}.concept.domain_id`), or set `route_by_domain: false`. Otherwise its records load twice, which
  the build reports as `etlHandRouting`.
* **Set `cdm_source.source_release_date`**, the date of the extract, and **`etl.timezone`**, when times
  in the source carry an offset or `Z`.
* **Profile CSV sources again** (`omop-agent profile`) to stage `NA`, `NULL`, `\N` and `.` as NULL. An
  old profile keeps its approved privacy review; a new one needs a new review where one applies. Set
  `source.na_values: []` to keep the markers as data. Do not use `--fresh` for this: it also redrafts
  the design and maps every code again.

### Specs that are now refused

* A call of a function named `omop_*`, or Unicode-escaped names and strings (`U&"..."`).
* A column with `Z`, `+00:00` or several offsets, read while `etl.timezone` is unset.
* A date conversion of a column of day numbers, or an ISO cast of a day-first or month-first column.
* Kind `null` on `observation_period_end_date`. Write kind `constant` with `NULL::date`; it now means
  that the episode is open.
* `from_events` together with an `observation_period` mapping or custom SQL.

### What a build does differently

| Area | Change |
|---|---|
| Session | Spec SQL runs with DateStyle `ISO, YMD`. In custom SQL, `'31/12/2020'::date` now fails, and `'31/12/20'::date` is read as 2031-12-20 without an error. Use `to_date(x, 'DD/MM/YYYY')`. |
| Values | An unreadable value becomes NULL and is counted instead of failing the table. A required NULL follows the CDM convention. Dropped rows count as lost for `etlRecordLoss`. |
| People and visits | `person`, `death` and `visit_occurrence` load one row per key. Duplicates and conflicts are counted. A record loses its link to another person's visit. |
| Ids | Keys a load filters out are retired with their ids instead of deleted. A key deleted by an older version gets a new id once, and the id of a deleted key above the largest one still in the map can be given to a new key once. |
| Observation periods | Overlapping and back-to-back episodes are merged, open ones end at the release date or at death, and persons without an episode get a period from their records. |
| Routing | Records move to the table of their concept's domain. |
| Eras | `condition_era` and `drug_era` are derived, unless spec SQL loads them. |
| Custom SQL | SQL for a table without a mapping runs at that table's place in the load order, no longer after everything else. SQL that reads a later table has to move to that table, or be split. |
| Code mapping | A concept of another accepted domain can be chosen, but is never approved automatically. A vocabulary whose fields expect different domains gets no automatic approvals. |

New fatal checks: `etlVisitGrain`, `etlVisitLinkLoss`, `measureDuplicateDeaths` and `fkVisitPerson`. All added
checks are listed in [architecture.md](architecture.md#quality-gate-and-repair-loop).

The repair agent may no longer change who exists in the CDM or which episodes are open. Failures of
that kind are left to a person.
