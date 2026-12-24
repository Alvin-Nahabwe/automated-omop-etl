# Proposed target architecture

Status: **proposed**, 2026-12-23. [docs/architecture.md](../architecture.md) describes what exists, and [docs/decisions/](../decisions/README.md) records why. When the owner approves a decision below and it is built, its entry moves to a decision record.

## 1. Direction

Keep the engine and add the product around it. The profiler, spec, compiler, domain routing, checks, model client and SQL guard stay. What changes is how people reach them, who may do what, and when a CDM counts as released. It stays one Python application, one PostgreSQL server and one background worker.

**Why not rewrite.** The engine is about 30,000 lines with 2,196 collected tests (2,195 passed and 1 slow test skipped on 2026-12-23), and its handling of dates, keys and domains held up against hand-worked expectations. None of the main gaps in [findings.md](findings.md) comes from the language, framework or database.

**Why not leave it.** Four present structures block the target: roles are global, approvals cover a whole design, a build overwrites the CDM in use, and decisions live in files rewritten whole. Each has a decision below.

**Strongest counterargument.** Data2Evidence already has a user interface, accounts and ATLAS 3. The compiler and row account might reach more people as a component there. Slice V in [roadmap.md](roadmap.md) tests this before S3 starts. The design, SQL and mapping exports keep that route open.

```
Browser ─▶ web app ─┬─ projects, members, permissions ─▶ app schema (new)
                    ├─ decisions, approvals, history  ─▶ app schema (new)
                    └─ start / stop ─▶ worker ─▶ engine (kept)
                                          │   profile · dictionary (new) · design · codes · compile · check
                                          ├─▶ model server at the site  (only text that passed the disclosure rule)
                                          └─▶ PostgreSQL: src · etl · vocab · cdm_candidate (new) ⇄ cdm · results
```

## 2. Decisions

### A1. A build makes a candidate, and a person releases it

- **Problem.** A build empties the CDM tables and commits before it reloads them. In the demo, an error in one rule took `measurement` from 6,423 rows to 0 in the CDM that researchers would be reading. Readers saw empty tables during the build, too.
- **Alternatives.** (a) One transaction for the whole build: simple, but one failed table loses the report on all the others, and that per-step report is worth keeping. (b) A copy of the last good CDM before each build: readers still see a half-built CDM. (c) Build in a second schema and swap the schema names. (d) Build in a second schema and move the CDM tables across.
- **Recommendation: (d).** Projects made by `init` keep the vocabulary in the CDM schema (`omop_agent/cli.py:171-172`), so (c) takes the vocabulary away with it. In a test of that layout on PostgreSQL 16, about half the reads after renaming found no vocabulary table. Moving 27 tables in one transaction took 19 ms. Over 59 releases and about 39,000 reads that each looked at two tables, no reader got an error, a mixture of two versions or a missing vocabulary.
- **Grants and views.** Permissions and dependent views stay attached to the old tables. In an earlier test a read-only role lost access after a swap, and a view kept showing old data without an error. Release must re-apply grants, and refuse or rebuild views that point into the CDM.

| Stored thing | On release | After going back to the previous release |
|---|---|---|
| CDM tables | Moved | Restored |
| Design, codes, manifest | Stored with the release (A12) | Restored |
| Person and visit ID tables | The candidate works on a copy, and release puts the copy in place | Restored |
| Highest ID ever given out | Kept outside the swap and never lowered | **Not** restored, on purpose |
| Row links and excluded rows | Stored per release | Restored |
| Achilles and quality results | Marked with the release they describe | Marked out of date and run again |
| Staged source copy | Replaced by the next load | Not restored; the manifest shows whether it still matches |
| Vocabulary | Loaded in place, shared | Not restored; going back warns if its version changed |

- **Why the highest ID stays.** New IDs are numbered after the largest one in the ID tables. If going back restored the older tables alone, the next new patient could receive an ID that the withdrawn release had given to someone else, and a saved cohort would point at the wrong person. This follows from `omop_agent/etl/compiler.py:1307-1319`. It has not been run.
- **Cost.** Disk for a second CDM during a build, and for each earlier release kept. The vocabulary is not copied. The preflight checks disk space.
- **Compatibility.** `cdm_schema` keeps its name, so ATLAS and scripts keep working. The command-line `build` gets the same behaviour, with an option for scripts that releases at once. The option must name the person who accepts the release unreviewed, and the release says so.
- **Verify.** On a project with the `init` layout, not only the demo's: a reader polling during a build, a failed build and a release sees only complete versions. Grants match before and after. Release, add a person, go back, add another person: no ID is shared.

### A2. Repairs by the model are proposals

- **Problem.** After both approvals, the repair loop changed the approved design three times in one gated run. The changed design was built and loaded, and the project page said "passed".
- **Alternatives.** (a) Label it better: cheap and needed anyway, but the data is already loaded. (b) Remove the repair agent: `quality/repair.py` is the largest module (2,881 lines) and has taken most recent work. (c) Allow repairs in a candidate and never in a release.
- **Recommendation: (c), with (a) at once.** People keep the benefit, since the candidate shows whether the fix works. Each proposal lists the change, the reason and its row effect.
- **Counterargument.** Unattended runs finish more often with automatic repair. That holds for the demo, which keeps it. A clinical dataset needs a person.
- **What would change this.** If reviewers accept nearly every repair unchanged over several projects, classes of repair could be approved in advance. If they reject most, remove the agent.
- **Verify.** After approval, no path from the web app releases a design whose digest has no approval by a person.

### A3. Approve one CDM table at a time

- **Problem.** One digest covers the whole design, so changing one date rule asks for a new review of everything.
- **Recommendation.** One digest per table mapping. It includes the shared parts the table depends on (person and visit keys) and the settings that change its result, such as time zone and partial-date rules. The whole-design digest remains for the command line.
- **Codes are separate.** A code decision can move records to another table, because the concept's domain decides where they go. It does not reopen the approval of a table's rules. It makes a new candidate necessary, and the candidate shows how many records moved and where, before anyone releases it.
- **Migration.** An existing approval becomes an approval of every table at that version. No one's approval is lost.
- **Risk.** A missed dependency would leave an approval standing that should have fallen. Dependencies are derived from the compiled steps, not listed by hand, and a test changes each spec field and setting in turn and expects the right tables to reopen. It also changes a code so that records move, and expects the release to be blocked until a new candidate exists.

### A4. Projects have members

- **Problem.** Every account sees every project, and a reviewer can approve all of them.
- **Alternatives.** (a) One installation per group: works today, needs no code, and is the right answer until this ships. (b) Today's three roles, held per project, plus one switch for "may see source values". (c) Seven separate permissions with presets.
- **Recommendation: (b).** The switch covers the case that ordered roles cannot express, someone who may read the mappings but not the data. One function answers `can(user, project, action)`, and every route calls it. Go to (c) only when a real project needs a split that (b) cannot make.
- **Migration.** The first start gives current accounts their present role on every existing project and asks the administrator to review the list. New accounts start with none.
- **Verify.** A test lists the routes from the application itself, and checks each against each role, with and without the switch, on a project the person belongs to and one they do not. A new route without a check fails.
- **Database accounts are separate.** Anyone with a PostgreSQL login to the CDM bypasses the app. The People page says so.

### A5. Decisions and approvals move into PostgreSQL

- **Problem.** Mapping decisions, approvals and the activity log are files. Each mapping decision rewrites and reloads the lot (2.2 to 2.9 s at 3,019 codes), one damaged file can break pages, and history is kept only as log lines.
- **Alternatives.** (a) Keep files and update the page in place: enough for speed at a few thousand codes. (b) SQLite: a second database to back up. (c) A schema in the PostgreSQL server that every installation already has.
- **Recommendation: (c), in two steps.** Members and mapping decisions first, because they need concurrent edits and history. Approvals and activity follow. Specs, SQL, reports and prompts stay as files, since people read and version them.
- **Counterargument.** Files are easy to inspect, copy and repair, and (a) may do. If slice S4 reaches its response target with files, step one can wait until membership needs it.
- **Condition.** The SQL that a design runs must not be able to write approvals. Today a separate database role for that SQL is optional and off in a new project (`omop_agent/cli.py`), and each project names its own database. Before approvals move, that role becomes required and the application schema gets its own server-wide connection setting. Until both are true, approvals stay in files.
- **Migration.** Import once, keep the old files read-only, and export back to the same CSV and JSON. This is an expensive-to-reverse choice under `CONTRIBUTING.md`, "What installed sites depend on", and needs its own approval.

### A6. Disclosure counts people

- **Problem.** A value counts as common once it appears in five rows, so one patient with twelve visits can put their own name above the limit.
- **Recommendation.** Count distinct people wherever a table links to the person key. Where it does not, withhold values until the data owner says that the table does not describe people (a facility list, for example). Never list exact birth dates.
- **Consequence.** The person key is found today by the annotation step, *after* the profile the model reads. The rule needs it before, so the owner confirms the person key and links first. On a first run this adds one question.
- **Counterargument.** More values are withheld, so proposals may get worse, and people already review the text before it is sent. The review is a person reading long lists. The rule is what `docs/privacy.md` promises.
- **Compatibility.** The text to approve changes, so a project that has a privacy approval asks for it once more. That is intended.

### A7. Every row can be accounted for and found

- **Problem.** Source rows are counted after a rule's filter and joins. A filter that matches nothing reports 0 of 0 rows and passes. Rejected rows are counts only.
- **Recommendation.** Count each source table before filters. Give each staged row a number and its file. Keep a table of excluded rows with the rule and the reason in the ETL schema, never in reports or prompts.
- **Alternatives.** Counts alone would close the pass-with-nothing-loaded gap. They come first (slice S2), and row links follow.
- **Risk.** Links from CDM to source rows are identifying. They need the source-value permission and are deleted with the project.

### A8. The dictionary is a source of evidence with its own record

- Imported entries hold table, column, code, label, unit, missing-value codes and where they came from. Each links to a source column or is listed as unmatched. Design, codes and review pages read it.
- Dictionary text is untrusted input. It is quoted to the model as data and escaped on pages. It can contain patient examples, so it passes the privacy review.
- **Alternative.** Paste a description into the project notes. Free, but it cannot tie code 3 of `tb_status` to "No signs", which is the part that prevents a wrong mapping.

### A9. ATLAS: support one named pair

- **Constraint.** ATLAS 3.0 needs WebAPI 3.0, and the 2.x line is not compatible with it. OHDSI's bundled deployment, Broadsea, pins 2.15.x.
- **Recommendation.** Do not put this in the first release. When a user needs it, start with the pair their institution runs. Without one, use 2.15.x as Broadsea pins it, and review when Broadsea moves.
- **Limits to state.** Both lines report on 13 areas, not every CDM table. Access to a source in WebAPI also opens single patients' timelines, so it is not an aggregate-only view.
- **Lighter option.** `ohdsi-circepy` turned a cohort definition into SQL that ran on PostgreSQL without ATLAS, Java or R. That was one trivial cohort, so it is a lead and not a plan.

### A10. The interface stays server-rendered

The pages are fast to load, work without JavaScript and pass most accessibility checks. The code list and table editor need about as much script as the prototype has. A front-end framework would add a build chain for a single maintainer and solve nothing in the findings. Reconsider if live co-editing becomes a requirement.

### A11. Target CDM v5.4 on PostgreSQL

CDM v5.5 has been current since 25 August 2026. It removes and renames nothing, so v5.4 output is not a dead end. Keep the version in one place and add 5.5 when a user's network asks for it.

### A12. Every release can be reproduced

- **Problem.** After a second approval, only the digest of the first design is left. Nothing records the tool version or a fingerprint of the source files.
- **Recommendation.** Store each approved design and code set under its digest, and write a manifest per build: those digests, the vocabulary version, source file fingerprints, tool version and result.
- **Alternative.** Tell sites to keep `work/` in git. That costs nothing and is worth documenting now, but it depends on every site doing it and does not tie a version to a CDM.
- **Limit.** The source data itself is not kept, so an old release can be rebuilt only while the site still has that extract. The fingerprint shows whether it does.

### A13. A schema belongs to one project

Two command-line projects with the same prefix overwrote each other's CDM without a word. The project's identity is recorded in every schema it writes (staging, ETL, CDM and results), because two configurations can share a CDM schema and still differ in the others. The pipeline refuses to stage or build on a mismatch. A moved project folder keeps its identity. A copied or restored one is refused until someone confirms with a command that it takes over. The check sits in the pipeline, not in the web layer where today's check is.

## 3. What each decision touches

| Decision | Stored formats | Command line | Existing sites must act |
|---|---|---|---|
| A1 | One new record of the highest IDs | `build` keeps the old CDM until release | Disk space; re-apply own views |
| A2 | `repairs.json` gains a status | `run --yes` stops at a candidate; the demo is unchanged | No |
| A3 | `approvals.json` | No | No |
| A4 | New tables; accounts file imported | New `members` command | Administrator reviews the member list |
| A5 | New tables; decisions imported | Export unchanged | Set up a separate role for design SQL |
| A6 | Profile fields added | No | Confirm the person key; approve the text again |
| A7 | New columns in the staging and ETL schemas | No | Re-stage once |
| A8 | New tables | `dictionary import` | No |
| A12 | New folder of versions; a manifest per build | No | No |
| A13 | One new table in each written schema | A run on another project's schemas is refused | Only sites that share a prefix on purpose |
