# Limitations

What omop-agent does not do, or does only within the limits below. Defects that are known and not yet
fixed are in [known-issues.md](known-issues.md).

## Privacy

* **What counts can still tell.** `count_records` refuses pairs of answers that differ by few people and
  rounds the rest, but three or more answers can still be combined, counts of different tables are not
  compared, and a missing group says that few people are in it or beside it. Exact row counts of whole tables,
  in the reports and prompts, can differ by a few rows. Closing this needs added noise. If the first is not
  acceptable, set `quality.max_repair_iterations: 0` (no repair agent) or `privacy.send_values_to_llm: false`.
* **People are counted by the number you confirm.** Somebody registered twice counts as two people, and so
  does somebody whose number is written with a prefix in one row and without it in another. Rows that
  share a placeholder such as `TEMP-1` count as one person.
  A person can be linked by one column only: where a patient number is unique only within a site, add a
  column that joins the two before you export.
* **Names and long numbers are recognised by rule.** The list of given names knows some regions better than
  others, and a single name that is not in it is not recognised. Read the privacy review with your own
  region's names in mind.
* **Children's birth dates** are recognised only by the column's name ([privacy.md](privacy.md#what-the-model-sees)).
* **Identifier detection is rule-based** (column names and value patterns). The privacy review exists
  because a person still has to look.
* **Site-specific concepts** loaded into the vocabulary schema (ids of 2,000,000,000 and above) are
  treated as reference data and are not suppressed.
* **The web app has local accounts only**, with no single sign-on or two-factor login. Keep it on the
  internal network or VPN, behind HTTPS.
* **Roles are not per project.** An account sees every project the web app serves, with the same role in
  each. To keep projects apart, run one instance for each group of users.

## Platform

* The target database is PostgreSQL only. Source databases can be anything SQLAlchemy reads.
* `omop-agent init` gives each project its own copy of the vocabulary, in its CDM schema. Set
  `target.vocab_schema` to share one.
* Nothing caps the number of projects that run at the same time.
* Not read or written: a data dictionary of the source, and mappings made in Usagi. The registration of
  the CDM in ATLAS/WebAPI is listed in the report and done by hand.
* The ETL design is reviewed in the browser but edited on the server (`etl_spec.yaml`).
* **A review gate's approval has no withdraw action**, in the browser or on the command line. It stops
  counting while what was approved is changed, and counts again if the change is undone.
* **Nothing in the bundle schedules backups or sends alerts.** Docker restarts a container that exits, not
  one that is only unhealthy. Failed stages are in `audit.jsonl`.
* The demo vocabulary and the recorded model answers are synthetic and hand-written. Never load the
  fixture vocabulary into a real CDM.

## The CDM a build produces

**Each extract must hold everything.** A build replaces the CDM with what is in the staging schema:
people and records missing from a new extract leave the CDM without a warning, and a file missing from it
is read from the previous extract (`KI-143` in [known-issues.md](known-issues.md)). Condition, drug,
measurement and other event ids are numbered again, so an old id can name another person's record.

Left out on purpose:

* **`dose_era`**: OHDSI publishes no script for it. Spec SQL that loads an era table replaces the
  build's step; it cannot post-process the eras the build made.
* **Some moves by domain.** Records are not moved out of `observation`, because DQD has no domain check
  there, nor by their source concept when their concept is 0. Concepts of other domains (values, units)
  stay where they are, and `fkDomain` reports them, except in `observation`, where no check does.
  `specimen` records are not moved. The value of a "Maps to value" relationship is not used, so ICD-10 "history of" codes become observations
  without a value.
* **Links to moved records.** Moved records get new ids, and links to them are not repointed. The build
  loads `cost`, `fact_relationship` and `episode_event` after moving records, so spec SQL for them sees
  the final ids.
* **A visit map keyed by person and visit number.** When visit numbers restart for each person, the
  visit key must include the person key (`v.individual_id || ':' || v.visit_no`).
* **Joining observation periods a few days apart.** Periods merge only when they overlap or are back to
  back, as DQD defines it.
* **A birth date from the earliest record** when only the year of birth is known: `birth_datetime` is
  left NULL.
* **Other markers of an unknown day or month**, such as `15` or `UN`: only `00` and `97`-`99` are read
  as unknown.
* **Reconciling each source table's records one by one**, and de-duplication of `location` and
  `care_site`.
* **Design guidance for HDSS events beyond residency**: migrations, births and pregnancies, mother-child
  links.

Other tables:

* `note_nlp` is not produced.
* `visit_detail`, `note` and `cost` are drafted like any other table but get no build conventions beyond
  their mappings. There is no visit_detail id map or field kind, so an event's `visit_detail_id` and
  `cost.cost_event_id` must be written as expressions or joins.
* Custom SQL that writes event records and an era table in one step runs at the era table's place, so its
  event records are not moved by domain and the observation periods do not read them. Split it in two.
* The rules that recognise routing written by hand see only a literal event-domain name next to
  `domain_id` in a `WHERE` or inner-join condition, and the same codes of the same rows in two mappings
  of one source table.

## Reading values

* **Speed.** An ISO date or a numeric template such as `DD/MM/YYYY` takes 1-3 s per million values, ODK
  timestamps with offsets about 6 s, and other templates (`DD/MM/YY`, `DDMonYYYY`, `HH12 AM`) about 13 s,
  against 0.2-0.5 s for a plain cast. A template that is not a literal, in SQL written by hand, is read
  at about 150 µs a value.
* **Double counts.** A field that converts the same unreadable value twice (`COALESCE(a::date, b::date)`)
  counts it twice. An unreadable value that a `COALESCE` replaces is still counted: in an optional date
  field it fails `etlInvalidValue` at convention severity although the field has a value.
* **JSON.** A cast of a `jsonb` value (`(j->'x')::int`) fails validation. Cast the text instead
  (`(j->>'x')::int`).
* **Unreadable exit dates.** An exit date that exists but cannot be read is loaded as an open episode,
  which runs to the release date or to death. `etlObservationPeriodMerge` counts such episodes.
* **Profile and build can differ** on whether a value fits, in rare cases:
  * one-digit minutes (`7:5`) count as not fitting;
  * a two-digit year-first date (`19/03/05`) is read day-first;
  * day numbers are read as Excel serial days, while Stata, SAS and Unix count from other dates (the
    profile's note says so);
  * ratios such as `1:16` are profiled as times of day;
  * offsets that are each too rare to list are counted but not checked against `etl.timezone`.

## Quality checks

* The built-in checks cover most of DQD's table and field checks (20 of 27 check types), and agree with
  DQD wherever both run.
* Concept-level checks (plausible gender, plausible units), the schema checks and Achilles need the
  official R route: the R image ([deploy.md](deploy.md#two-images)), or R installed with
  `deploy/r/install_r_dqd.sh`, and `quality.use_r_dqd: true`. It runs once, on the final CDM, and adds
  about 2-3 minutes.
* The checks `etl*`, `measureDrugEraCompleteness`, `measureDrugEraCoverage`, `fkVisitPerson`,
  `measureDuplicateDeaths` and `withinObservationPeriod` are this tool's own. DQD in R does not run them.
* **The default gate does not block on unmapped or misplaced codes.** `standardConceptRecordCompleteness`
  and `fkDomain` fail at convention severity, so a CDM with many unmapped events can pass. To block, list
  the check of each main concept field in `quality.blocking_checks`, for example
  `standardConceptRecordCompleteness.condition_occurrence.condition_concept_id`. The bare check name also
  blocks on units and other secondary fields, which are often unmapped in clinic data.
* **No check catches a wrong concept** that is standard and in the right domain. Only a reviewer can.

## Performance

* The build steps were timed on synthetic sources of a million people, on a vocabulary without a
  `concept_id` index ([architecture.md](architecture.md#measured-performance)). A build on a vocabulary
  that has the index, as `load_vocabulary` creates it, was not timed; each concept check then avoids a
  hash join of the concept table that takes 1-2 s.

## What has not been tested

* **Upgrading an existing install.** The steps in [upgrading.md](upgrading.md) were derived from the code
  and the test suite, not from an upgrade of a site.
* **Restoring a backup, or going back to an older version.** [deploy.md](deploy.md#backups) says what to
  back up; no restore procedure has been written.
* **The pinned llama.cpp image and gpt-oss-120b**, the bundle's default model service. The start-up and
  key checks were run against a llama.cpp server built from the same release, with a smaller model.
* **Mapping quality on real data.** The demo uses recorded answers and a small synthetic vocabulary, so a
  change to a prompt cannot fail the test suite.
* **ATLAS on real data.** ATLAS 2.15.0 with WebAPI 2.15.1 opened the demo's CDM on 2026-12-29, after two
  steps the report leaves out (`KI-130` in [known-issues.md](known-issues.md)). No other version, and no
  larger CDM, was tried.
