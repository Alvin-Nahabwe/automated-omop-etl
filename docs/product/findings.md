# Findings and coverage register

Assessed at commit `51dfa98` on 2026-12-23 with synthetic data only. **[Section 2](#2-findings)** lists what is wrong or missing, **[section 3](#3-coverage-register)** what exists and how well it was checked.

**Labels.** *Reproduced*: run, and the output seen. *Read*: seen in code, not run. *Inference*: concluded from other facts. *Hypothesis*: needs users or data nobody here has.

**Priorities.** P0: can expose a patient or present wrong data as good, and must be fixed before real data is used. P1: stops the product doing its job for the people it is for. P2: real cost, with a workaround. P3: polish. A priority may depend on the setting; the entry says so.

## 1. Environment and checks run

| Check | Result |
|---|---|
| Machine | Cloud container: 4 CPU, 15 GB memory, Python 3.13.18, PostgreSQL 16, Java, no R |
| Full suite with the test database | 2,195 passed, 1 skipped (`tests/test_tolerant.py:704`, needs `OMOP_AGENT_SLOW_TESTS=1`), 0 failed. Run as three parts on separate databases, 3 to 10 minutes each |
| Offline demo | Exit 0, `PASSED`, about 10 s |
| Web app | Chromium, all three roles, review steps on, 1280 and 390 px; a 3,019-code project; a broken project file |
| ETL against hand-worked answers | A 40-person source with 18 single defects and one combined; 14 less common CDM tables |
| Run in CI only | The R image: 2,384 official DataQualityDashboard checks on the demo (6 failed, none blocking) and a filled Achilles results table, in the `docker-r` job on the commit that added this review (`bd2be18`) |
| Not run | ATLAS and WebAPI, Data2Evidence (source read only), a real Athena download, real patient data, real users |

Five investigators worked separately on security, ETL correctness, AI use, architecture and published facts, and one more surveyed the alternatives. Their most serious claims were then run again before going in here; an entry says "run twice" where that happened. They are all AI agents from the same family, so their agreement is weaker than a second opinion from a person.

This repository is public. Entries on access and approvals describe the weakness and leave out how to use it. The owner has the full detail.

## 2. Findings

### P0: fix before real data

**ETL-1. A mapping can lose every row and the build still passes.** *Reproduced, run twice.*
- **Who:** everyone who relies on the verdict.
- **Now:** source rows are counted after a rule's filter and joins, and a step that reads 0 rows gets no loss check. A one-word filter typo on the demo loaded 0 of 4,183 diagnoses. The build printed `PASS`, exited 0, and the report said "Verdict: PASSED".
- **Effect:** a whole clinical domain can go missing. At `51dfa98` the README said "A PASS means the data is there".
- **Should be:** count the source table before filters. Fail when a mapping loses more than half of its rows, unless a person accepted that.
- **Counterargument:** filters are often right, and the report prints the filter's text. It gives no count, so a reader cannot tell a good filter from a typo.
- **Accept when:** the typo fails and says "4,183 of 4,183 rows excluded by the filter".

**PRIV-1. The small-cell rule counts rows, not people.** *Reproduced, run twice.* P0 before any model outside the institution or any outside viewer; P1 on a closed site, because a person reviews the text first.
- **Who:** patients in any table with several rows per person.
- **Now:** a value may be shown once it occurs in five rows. One patient with enough visits passes alone. Names, ID numbers, exact birth dates and a rare diagnosis of single synthetic patients reached the text prepared for the model, because the column names gave no hint.
- **Cause:** `_top_values` in `omop_agent/profiling/profiler.py` uses `count(*)`; the code mapper applies the same rule. The person key is identified later than the profile.
- **Effect:** `docs/privacy.md`'s promise about values "seen fewer than 5 times" is literally kept and does not protect a person.
- **Should be:** count distinct people, and withhold where rows cannot be linked to people (A6 in [architecture.md](architecture.md)).
- **Counterargument:** the default model runs on site, and the privacy review shows this exact text. But that review is skipped when the model is declared on-premises, and prompts are kept on disk.
- **Accept when:** a visit-level fixture leaks none of the four kinds of value into any prompt, viewer page or shareable report.

### P1: stops the product doing its job

**ETL-2. "PASSED" says nothing about meaning.** *Reproduced.*
- **Who:** researchers and reviewers.
- **Now:** 18 defects were introduced one at a time into a correct 40-person source, plus one combined case. All 19 builds passed, and 13 raised no failed check at all. Among those 13: "malaria: No" loaded as malaria (46 records instead of 14), sexes swapped, every drug mapped to the wrong one, −99 kept as a haemoglobin result, g/L labelled g/dL, and a join that tripled the results.
- **Should be:** call it "Structural checks passed", and add cheap named warnings for these patterns.
- **Counterargument:** no tool can prove meaning, and DataQualityDashboard has the same limit. Hence a naming and detection problem.
- **Accept when:** each of the five patterns in roadmap S2 gives a named, counted warning, and the clean source gives none.

**ETL-3. Merging different people passes.** *Reproduced.* A household number used as the person key turned 40 people into 10. The step table said "retention 100%", and only non-blocking checks failed. *Should be:* block on a high share of conflicting people, as the visit key check already does at 5%. *Counterargument:* re-registered patients conflict legitimately, so a few must pass. *Accept when* the household case fails and one re-registration does not.

**ETL-4. A build destroys the CDM in use.** *Reproduced, run twice.* P0 as soon as anyone but the operator reads the CDM.
- **Now:** tables are emptied and committed, then refilled step by step. A rule that validates but fails at run time took `measurement` from 6,423 rows to 0. A kill, the Stop button, a database restart and a container update each left a partial CDM. After a killed worker the project page still said "Quality passed".
- **Should be:** build beside the live CDM and swap on release (A1).
- **Counterargument:** rebuilding took 18 s for a million rows here, and rerunning restored every interrupted build. A bad edit is different: nothing restores the CDM until someone repairs the design.
- **Accept when:** a reader sees only complete versions during a build, a failure and a release.

**ETL-5. No loaded or excluded record can be traced to its source row.** *Reproduced.* Staging keeps no row number or file name, and every "dropped" figure is a count. A data manager told "4 of 39 dropped" cannot learn which four without writing SQL. *Should be:* row numbers and an excluded-rows table in the ETL schema (A7). *Counterargument:* such links identify people, so they need their own permission. *Accept when* a permitted person can get the source line of any excluded record.

**ETL-10. One project can silently overwrite another's CDM from the command line.** *Reproduced, run twice.* Two projects with the same schema prefix: the second replaced 1,500 people with 200 and exited 0. The first project still shows every stage as done. The web app has a check for this; the command line does not. *Should be:* record the owning project in the schemas and refuse from every entry point. *Counterargument:* `init` derives the prefix from the folder, so projects made as documented rarely collide. *Accept when* the second run is refused before staging.

**APP-1. A design changed after approval is built and shown as "passed".** *Reproduced, run twice.*
- **Who:** the OMOP lead who signed.
- **Now:** after both approvals, the repair agent changed the approved design three times, then built and loaded it. The run row and the report say so. The project list and overview still show a green "passed" for quality, beside a separate amber "changed since approval" for the design.
- **Was the model needed?** In the demo, no. One repair changed no loaded row. The other added a missing dot to ICD-10 codes, which one comparison ignoring dots finds.
- **Should be:** a repair is a proposal (A2).
- **Counterargument:** the report is honest about it, and unattended repair gets a site without a SQL developer further.
- **Accept when:** no page shows a green pass for a CDM whose design no person approved.

**APP-2. The model's own confidence marks a code "approved".** *Reproduced, run twice.*
- **Who:** terminology reviewers and everyone who uses the CDM.
- **Now:** a model answer with confidence 0.9 or more gets the same `APPROVED` status as a person's decision, whatever relation the model gave, and leaves the "Needs review" filter. Exceptions: a concept from another domain, or one that only the mapping memory suggested. In the demo 25 of 30 codes were approved this way. The report says "3 mapping(s) nobody reviewed".
- **Effect:** a confident wrong concept is the one a reviewer is least likely to open. A scripted model that answered "amlodipine" for paracetamol, marked inexact, was approved and loaded.
- **Should be:** "proposed" for anything a model chose. The count of unseen codes includes them.
- **Counterargument:** a named person must still accept the whole set, and the page shows who decided each code.
- **Accept when:** the demo report says 28 loaded codes were not reviewed by a person.

**APP-3. An earlier approved version cannot be brought back.** *Reproduced.* After a second approval, only the digest of the first design remains. Tool version and source fingerprint are not recorded either. *Should be:* keep every approved design and code set, and a manifest per build (A12). *Counterargument:* a site can put `work/` under git; nothing tells them to. *Accept when* an old release restores its design and codes and names its source, vocabulary and tool version.

**MAP-1. A data dictionary has no way in.** *Reproduced.* There is no upload, setting or field for one. A dictionary placed among the source files was treated as patient data, its descriptions were withheld as rare values, and none of five phrases checked reached the column or mapping prompts. The owner's brief calls this essential. *Should be:* A8. *Counterargument:* dictionaries can contain patient examples, so they need the privacy review too. *Accept when* a code's label from the dictionary appears in its prompt and beside it on the review page.

**MAP-2. Choosing another concept keeps the old evidence.** *Reproduced.* "HIV/AIDS related death" was changed to "Gastroenteritis" and approved. The page still showed the HIV rationale and the old relation, beside a confidence of 1.00 that the application sets for any manual choice. *Should be:* the old proposal moves to the history. *Accept when* a changed code shows only evidence about the chosen concept.

**MAP-3. Neither the model nor the reviewer sees where a code came from.** *Reproduced.* A complete prompt for one term gives `source_code: "WT"`, its frequency, the target domain, the unit "kg" and a candidate list, with no table, column, description or neighbouring values. The page lacks the same. "1", "M" or "TO" cannot be judged that way. *Counterargument:* more text slows a model on CPU. *Accept when* each code shows its table, column, dictionary text and value range to both.

**MAP-4. The queue hides risk and is slow at real size.** *Reproduced.* No order by risk, no text search over source codes, no undo or bulk action. At 3,019 codes each decision took 2.2 to 2.9 s, jumped back to the top, and left 19 tab stops before the first row. *Accept when* roadmap S4's criteria pass.

**MAP-5. Nothing measures whether mappings or designs are right.** *Read and searched.* The demo replays hand-written answers whatever the prompt says, so a worse prompt passes every test. *Should be:* a benchmark of 200 codes with two reviewers (V3). *Counterargument:* replay is the right test for the plumbing, so keep it as well. *Accept when* one command reports accuracy, wrong acceptances by confidence, and the comparison with string search, for a named model.

**MAP-6. String search misses abbreviations and brands.** *Reproduced on a small vocabulary.* The right concept was in the first ten for 24 of 50 terms chosen to be hard, 2 of 7 drug abbreviations and 1 of 5 brands. With an ideal search phrase, all 50 were found, so the second search that asks the model for a phrase is worth keeping. *Limits:* about 2,400 concepts, terms chosen by the investigator, not Athena. *Should be:* a site abbreviation list and search through "Maps to" links first, then test semantic search. *Accept when* recall is reported on the V3 set.

**MAP-7. A model outage during mapping is quiet and is not made up later.** *Reproduced.* With the model returning errors, `map` exited 0 with string matches loaded and no word about the model. The next run kept all of it and sent no request. *Counterargument:* each code's rationale does say "No LLM review". *Accept when* the stage says how many codes the model never judged, and the next run asks about only those.

**MAP-8. `--remap` discards reviewers' decisions.** *Reproduced; known, `KI-010`.* Two reviewed codes and their notes were gone afterwards, with no warning or backup. *Accept when* a person's decision survives unless they discard it.

**PRIV-2. Viewers can read the text prepared for the model.** *Reproduced.* The Privacy page needs only the viewer role. With PRIV-1, that includes identifiers. This was a recorded decision that rested on the small-cell rule. *Accept when* no response to a viewer contains the privacy text, or a source value held by fewer than five people.

**PRIV-3. A privacy approval survives a change of model server.** *Reproduced; known, `KI-014`.* *Accept when* a changed address asks again.

**PRIV-4. Mapping memory crosses projects without consent.** *Reproduced; partly known, `KI-009`.* `init` turns on a memory shared by all projects on the server. A wrong decision for "RBS" in one project was loaded in another as haemoglobin for 916 glucose results, and the quality check passed. The other project's name was shown too. *Should be:* sharing is the owner's choice, and a remembered concept is a candidate until confirmed. *Counterargument:* it is marked for review and saves real work. *Accept when* a new project shares nothing by default, and the same test loads no wrong row.

**ACC-1. Every account sees and acts on every project.** *Reproduced.* P0 before anyone outside the institution gets an account. There are three server-wide roles and no project owner or member. *Should be:* A4. *Until then:* one installation per group. *Counterargument:* the documents describe an internal tool for one team, and for that it is enough. *Accept when* roadmap S7's route test passes.

**UX-1. A project cannot be started, given data or configured in the browser.** *Reproduced.* An empty install tells the user to run a command on the server. A first project needs a 77-line YAML file. *Counterargument:* for a trusted team, server access is also the control over patient data. *Accept when* roadmap S5's criteria pass.

**UX-2. Missing prerequisites surface late.** *Reproduced.* In a test project set up the way a first-time user would, a reviewer had already approved the privacy text when the run failed on a missing vocabulary file, with a traceback in the log. An unreachable model was replaced by simple rules, and the stage still showed "done". *Accept when* every prerequisite is checked before a run starts.

**UX-3. The design cannot be reviewed in parts or corrected in the browser.** *Reproduced.* It is one read-only page of 5,108 px (9,527 px on a phone) with "Approve" above the content. Corrections mean editing YAML on the server, and a redraft drops them into a backup file. *Accept when* roadmap S6's criteria pass.

### P2 and P3

| ID | P | Finding and evidence | Effect, and who | What to do; the case against | Accept when |
|---|---|---|---|---|---|
| ETL-6 | 2 | Tables and columns that nothing reads are not listed. The demo drops `village`, `hh_id` and others without a word. *Reproduced* | Data owners find out after loading | List them and ask why. Long lists: group by table | Every unread column has a decision |
| ETL-7 | 2 | The value part of "Maps to value" is lost and not counted (Z82.4, R73.9). *Reproduced; `docs/limitations.md` lists it* | "Family history of" what, is unknown | Fill `value_as_concept_id`, or count the loss | Z82.4 carries its value |
| ETL-8 | 2 | −99 and 999 load as results. `<5` becomes empty without its operator. *Reproduced* | Wrong averages; censored results lost | Split operator and number; ask about sentinels. An empty value is safer than a guess, so keep strict reading | `<5` loads as 5 with "<" |
| ETL-9 | 2 | A plain rerun ignores changed source files. *Reproduced* | An old extract is taken for the new one | Compare fingerprints and say so. Keep the reuse | A changed file gives a warning |
| ETL-11 | 2 | Half of a table may be lost before the build fails, and no reason for 50% is recorded. Keys that differ only by case or zeros look like unknown patients. *Reproduced* | Large losses under a pass | Show every loss above 5% beside the verdict. Poor linkage is common, so do not block at 5% | The two kinds of lost key have separate counts |
| MAP-9 | 2 | One local code cannot go to several concepts, the relation can be edited only in the CSV, and "no suitable concept" is counted as unmapped. *Read, partly reproduced* | Legitimate decisions cannot be recorded | Extend the record. One to one covers most codes | Each outcome survives export and import |
| MAP-10 | 2 | A reviewed concept that a vocabulary update made non-standard stays approved and loads. *Reproduced* | 1,053 records under an invalid concept | Check kept decisions at mapping time. A non-blocking check does report it | It returns to the queue |
| MAP-11 | 2 | Mapping is saved after the last batch only. *Read.* 5,000 codes would take 9 to 28 h on CPU (*estimate*) | An interruption loses hours | Save each batch | A killed run resumes |
| MAP-12 | 2 | Text in the data can address the model. It reached a prompt; whether a real model obeys is a *hypothesis* | A concept chosen by the data | Say in the prompt that values are data. APP-2 removes most of the harm | Such a term never loads without a person |
| PRIV-5 | 2 | No way to delete a project. Its schemas and memory entries stay. *Reproduced* | Retention promises cannot be kept | A guarded delete that lists what it removes. Manual steps exist | A search finds nothing afterwards |
| PRIV-6 | 2 | The CDM keeps source patient IDs and full birth dates, as OMOP allows. *Reproduced* | A shared backup identifies people | A sharing export without them, if sharing is ever approved | The export holds neither |
| PRIV-7 | 2 | The repair agent's counting tool can narrow down small groups. *Reproduced; documented in `docs/limitations.md`* | A model could learn about one person | Apply PRIV-1's rule here; A2 lowers the need | The known patterns are refused |
| PRIV-8 | 2 | Prompts and profiles are readable by other accounts on the server. *Reproduced; `KI-003`* | Patient data seen by other server users | Restrict new files. A dedicated server may have one account | New files are private |
| ACC-2 | 2 | Page views are not recorded, weak passwords are accepted, and people cannot change their own. *Reproduced* | Little to show after an incident | Log views by account and project; refuse common passwords | S7's criteria |
| AUD-1 | 2 | The approval record cannot prove who approved to someone who doubts the server's administrators. *Reproduced; partly accepted by the owner on 2026-12-14, see [usage.md](../usage.md#the-mapping-memory).* P1 if approvals must serve as evidence | Auditors | Link approvals and log entries so that changes show. File access already gives full control | A changed record is flagged |
| UX-4 | 2 | The report leaves the app and runs to 13,721 px; the activity page shows raw JSON; design and report miss contrast in 4 places each. *Reproduced* | Readers lose their place | Results page (S3), then fix contrast | axe finds nothing |
| UX-5 | 2 | A damaged approvals or status file in one project breaks the projects page for everyone. A damaged configuration file does not. *Reproduced; related to `KI-120`* | All users | Show that project as unreadable | Other projects still open |
| OPS-1 | 2 | Accounts are created and changed only on the server. *Read* | Administrators | A page in S7 | No shell for routine changes |
| OPS-2 | 2 | No restore instructions, releases or lock file; `/healthz` is constant. Two builds of one commit can differ. *Reproduced in part* | Administrators | Tag releases, lock versions, document a tested restore. Unpinned versions do bring security fixes | A restore on a clean server is shown |
| OPS-3 | 2 | A build step has no time limit. *Read* | One bad rule can occupy the shared database | A generous limit per step. Stop exists | The limit ends a runaway step |
| OPS-4 | 2 | `check` during a build writes a false result. One database role serves all projects. Each project loads its own vocabulary, about 11 GB (*estimate*). *First: reproduced; others: read* | Operators | Take the run lock; a role per project with S7; allow one versioned vocabulary | `check` refuses during a build |
| ATL-1 | 2 | ATLAS is reached only by instructions, and Achilles only through the optional R image. *Read.* P1 for the owner's aim of "up to ATLAS" | Researchers | A9, when a user needs it | A release appears in the named ATLAS version |
| ETL-12 | 3 | Condition, drug and measurement IDs can change between identical builds. *Reproduced; one trigger not found* | Anyone who stores those IDs | Order by source row, or say so | Two builds are identical |
| DOC-1 | 3 | `CLAUDE.md` says the suite prints 650 passed in 3 minutes; it is 2,195 now. The README's "A PASS means the data is there" is wrong (ETL-1). `docs/local-llm.md` says each retrieval addition "is measured" before it is enabled, a rule for planned features; no mapping benchmark exists yet (`MAP-5`). *Corrected since `51dfa98`: the first two statements are gone, and the third now says "has to be measured"* | Contributors | None | Done |

## 3. Coverage register

Evidence: **D** demo or fixture run, **B** browser, **C** code read, **T** existing tests, **CI** the repository's CI run. Statuses are the mandate's.

| Capability | What a user needs | What exists and what was seen | Evidence | Status | Then |
|---|---|---|---|---|---|
| Read CSV files | Load an extract as it is | Encodings, bad rows, null words, one table per file | D T | Implemented and verified | Keep; add upload |
| Read a source database | Connect once | Any SQLAlchemy URL in YAML | C T | Implemented, not verified by us | Keep; test in S5 |
| Profile | See what is in the data | Thorough `profile.md`; no page | D B | Partially implemented | S5 |
| Withhold identifiers | Know nothing personal leaves | By column name and pattern; counts rows | D | Implemented but unsuitable | S1 |
| Privacy review | See and approve the exact text | Works, bound to what was seen | D B | Implemented and verified | Keep; PRIV-2, PRIV-3 |
| Data dictionary | Use what the site already knows | None | D C | Missing | S4, S5 |
| Column meaning by model | A head start | Works; rules as fallback | D | Implemented and verified (replayed answers) | Keep |
| Design draft by model | A first ETL design | Validated before review; no live model run here | D T | Implemented, not verified live | Keep; V3 |
| Design editing | Correct it | YAML file on the server | B | Implemented but unsuitable | S6 |
| Design approval | Sign what will run | Whole design, bound to a digest | B D | Partially implemented | S3, S6 |
| Design to SQL | The approved design is what runs | Joins, IDs, visits, eras, dates, routing; most traps right | D T | Implemented and verified | Keep |
| Less common tables | Load what the source has | 14 tried, all loaded; links written by hand | D | Implemented and verified | Keep |
| Vocabulary load | Use Athena files | 78-concept demo; a tenth-size synthetic one in 34 s | D | Implemented, real Athena not verified | V1 |
| Concept candidates | Find the right concept | Words, similar spelling and the model's phrase | D | Partially implemented | MAP-6 |
| Code review page | Decide quickly and safely | Works at 30 codes; slow and bare at 3,000 | B | Implemented but unsuitable | S4 |
| Mapping memory | Reuse earlier decisions | Works; shared by default | D | Implemented but unsuitable | PRIV-4 |
| Usagi exchange | Keep using known tools | Own CSV and `source_to_concept_map`; no Usagi file | C | Partially implemented | S4 |
| Build | Load the CDM | Reliable, repeatable, in place | D | Implemented but unsuitable | S3 |
| Row account | Explain every difference | Retention per step after filters | D | Partially implemented | S2 |
| Quality checks | Trust the structure | 585 on the demo, a built-in version of many DQD checks | D | Implemented and verified for structure | Keep; S2 |
| DQD and Achilles in R | Standard results | Optional R image. Both ran on the demo in CI; not run on this machine, and not on real data | CI | Implemented and verified on the demo | Keep; tie to a release in S8 |
| Automatic repair | Get unstuck | Works on the demo's planted faults | D B | Implemented but unsuitable | S3 |
| Report | Understand the result | Accurate and complete; very long | B D | Implemented and verified | Results page |
| Shareable report | Share without small cells | Hides small counts; inherits PRIV-1 | B D | Partially implemented | S1 |
| Accounts and roles | Control access | Three roles, checked on every route | B D | Implemented and verified; not enough | S7 |
| Members per project | Share one project | None | B D | Missing | S7 |
| Public projects | Show work to the community | None | C | Unnecessary now, and unsafe for patient data | Share designs and mappings as files |
| Activity log | Know what happened | Complete events, raw JSON | B D | Partially implemented | S3, S7 |
| Run history and versions | Go back | Latest only | D C | Missing | S3 |
| Interrupt and resume | Lose nothing | Runs resume; the CDM is partial meanwhile | D | Partially implemented | S3 |
| Simultaneous edits | Not overwrite others | Second save refused, naming the first editor | D | Implemented and verified | Keep |
| ATLAS connection | Use the CDM | Written advice | C | Missing | S8 |
| Cohorts | Study | None | C | Unnecessary (ATLAS does this) | Exclude |
| Docker install | Run it on site | Image built, stack healthy, demo passed; not by CI's exact command | D | Implemented and verified | Keep |
| Backup and restore | Survive a disk failure | Restore of the demo worked by hand | D | Partially implemented | OPS-2 |
| Updates | Move to a new version | `git pull`; not tried | C | Implemented, not verified | OPS-2 |
| Accessibility | Everyone can use it | axe: five pages clean, two with contrast faults; keyboard long on Codes | B | Partially implemented | S4, S6 |
| Local model | No data leaves | Client and bundle exist; our small model on a shared CPU did not finish | C | Blocked from assessment here | V3 |

## 4. OMOP rules and what happens to records

### When a problem is caught

*A* prevented before transformation. *B* found before loading. *C* found while running. *D* found only after loading. *E* corrected automatically. *F* tolerated without a word. *G* not detected.

| Record | What happens | Class | Counted | Can be traced |
|---|---|---|---|---|
| Person key not in the register | Excluded | D | Together with other losses | No |
| Key differs by case, space or zeros | Excluded as unknown | D | Not separately | No |
| No start date or birth year, or an impossible one | Excluded | C | Per field | No |
| Removed by a filter or inner join | Excluded | F | **No** | No |
| Same person twice | One kept | E | With conflicts | No |
| Two deaths for one person | Latest kept | E | Yes | No |
| Same event twice | Both loaded | G | No | No |
| One visit ID, two people | Build fails | D | Yes | ID only |
| Visit belongs to someone else | Event kept, link emptied | E | Yes | No |
| Partial date | First of the month | E | Per field | No |
| No visit end or drug end | Start date | E | Yes | No |
| End before start; date in the future or after death | Loaded | D | Yes | No |
| Birth on 1900-01-01 | Loaded as real | G | No | No |
| Day and month could be swapped | Read day first | B | A note | n/a |
| `<5`, `1,5`, `POS` in a number field | Emptied | C | As unreadable | No |
| −99 or 999 | Loaded as a result | G | No | No |
| Two units under one code | Loaded as given | F | No | n/a |
| "No malaria", "ruled out" | Loaded as the diagnosis if the design says so | G | No | No |
| Unmapped code | Kept with concept 0 | B | By code | By code |
| Wrong but valid concept | Loaded | G | No | By code |
| Concept of another domain | Moved to that domain's table | E | Yes | No |
| Value part of "Maps to value" | Lost | F | **No** | No |
| One code, several concepts | Several rows (standard vocabularies only) | E | Yes | No |
| Unused table or column | Not loaded | F | **No** | n/a |

### Conventions a CDM must follow

From CDM v5.4 guidance, THEMIS and DataQualityDashboard. "Stops" means the build cannot pass.

| Rule | Today |
|---|---|
| Domain decides the table | Moves records among five event tables and into `observation`. **Never out of `observation`** (documented). `fkDomain` warns |
| Standard, valid concept or 0 | Checked when a concept is chosen. `isStandardValidConcept` only warns after loading |
| Unmapped records kept | Yes |
| Several "Maps to" targets | Yes for standard vocabularies; not for local codes (MAP-9) |
| "Maps to value" | Lost (ETL-7) |
| One row per person | Stops |
| Observation period for everyone, none overlapping | Stops; merging matched hand-worked cases |
| Say how periods were inferred | In the design and report |
| Visits have start and end | Defaults and counts |
| One death per person | Stops |
| Drug end date | Defaults to the start date and counts; days of supply and quantity are used only if the design says so |
| Units | Mapped as codes, never converted. Mixed units not flagged |
| Negative results and operators | Not followed (ETL-8) |
| Family history, ruled-out and negative findings are not conditions | **Not checked** (ETL-2) |
| Type concept on every event | A design without one is refused. An empty value becomes 0 and is counted |
| Eras derived with a 30-day window | Condition and drug eras. `dose_era` is not built (documented) |
| One complete `cdm_source` row | Built last; release date warned about |
| Links stored both ways; custom IDs above two billion | Not checked in this assessment |
| Targets rechecked after a vocabulary update | Not at mapping time (MAP-10) |

### Corrections to the brief's technical assumptions

| The brief says | What we found |
|---|---|
| A newer ATLAS shows all CDM tables | No. ATLAS 2.15 and 3.0.2 both have the same 13 reports. Notes, devices, specimens, costs and others have none |
| An Observation concept in `measurement` stops ATLAS from rendering | Probably worse. WebAPI's report queries, which we ran by hand without ATLAS, leave such records out and nothing says so. Checking the domain before loading is right, for a stronger reason |
| 39 CDM tables plus about nine vocabulary tables | The 39 in v5.4 already include 10 vocabulary and 2 results tables |
| Use a current ATLAS and WebAPI | There are two incompatible lines. Name one (A9) |
| A restricted viewer can be given only the ATLAS cohort interface | Not by access to a source: that also opens single patients' timelines |
| Partners can inspect a shared backup at once | Only with the same CDM and vocabulary versions and the right to use the vocabulary. The backup identifies patients (PRIV-6) |
| One vocabulary can serve all datasets | Fine within one institution. Across institutions, some vocabularies need a licence per user |

## 5. Worth keeping

These worked when tested, often under attack. Changes must not lose them.

- **The executable design.** One reviewed file compiles to the SQL that runs, and unsafe SQL is refused again at build time.
- **Strict reading.** 31 February is never shifted and `1,5` never becomes 15. Unreadable values are counted per field.
- **Identity.** Person and visit IDs stay the same across rebuilds, and a visit never links to another person.
- **Domain routing** keeps numbers and units when it moves a result.
- **Approvals bound to content.** Changing what was approved cancels the approval, and a stale page cannot save over someone else's change.
- **Model limits in code.** Invented concept IDs cannot load (28 of 28 blocked). The model never writes to the CDM directly, and every prompt and answer is kept.
- **Text that admits limits.** "Not fully reviewed", "INCOMPLETE" and `docs/limitations.md`.
- **Access controls.** A role check and form protection on every route, sessions that end at once when an account is disabled, sign-in throttling, and containment of project paths.
- **Operations.** A locked-down Docker setup, a run lock that survives crashes, pages that work without JavaScript, and a demo that runs offline in 10 seconds.
- **The tests and the register of known issues.**

## 6. Measurements

| Clinical rows | Profile | Map | Build | Check | Report |
|---|---|---|---|---|---|
| about 10,000 | 1.3 s | 1.7 s | 1.9 s | 1.4 s | 1.0 s |
| about 100,000 | 5.7 s | 1.7 s | 3.8 s | 2.4 s | 1.2 s |
| about 1,000,000 | 30.5 s | 2.1 s | 18.0 s | 17.2 s | 2.4 s |

4 CPUs, 78-concept vocabulary, no model. A real vocabulary and a real model dominate: earlier project records give about an hour of candidate search per 1,000 terms (`docs/architecture.md`) and 3 h 18 min for one design on 4 cores (`docs/local-llm.md`). We measured neither. A code list with 3,019 codes loads in 1.5 s.

## 7. Where a person must leave the application

| For | Justified? | Target |
|---|---|---|
| Installing, HTTPS, model weights, updates, backups | Yes, an administrator's work | Better instructions (OPS-2) |
| Athena download and licences | Yes, each site's own agreement | Say what is missing, and accept the file |
| Creating a project, configuring it, adding data | No | S5 |
| The dictionary | No | S5 |
| Changing the design | No | S6 |
| Accounts and passwords | No | S7 |
| Going back to an earlier version | Not possible at all | S3 |
| Deleting a project | In part; it must be guarded | S7 |
| ATLAS | Yes for use, no for registration | S8 |

## 8. Questions for legal, governance or licensing advice

We claim no compliance with any law. Before real data, the owner needs answers on: the legal basis and approvals for converting and reusing each dataset; whether prompts and profiles count as patient data under local law (they should be treated as such); retention and deletion periods; whether people from another institution may see local terms; vocabulary licences for each user and any shared vocabulary; and the terms of this repository, which is public and has no licence although its Docker images are labelled Apache-2.0.

## 9. Compared with the audit of 2026-12-08

[That audit](https://github.com/Alvin-Nahabwe/automated-omop-etl/blob/51dfa98fc257b484e87668405ec910ad8e7347ee/docs/audit/2026-12-08-phase1-audit.md) reached the same overall view: strong engine, missing product. It was read after our first conclusions, but the authors are alike, so this is weak confirmation. Its main gaps are still open (dictionary, project setup, members, versions, mapping evaluation).

New here: ETL-1, ETL-3, ETL-4, ETL-5, ETL-10, PRIV-1, the cross-project result of PRIV-4, MAP-6, MAP-7, the comparison with Data2Evidence's source code, and the corrected ATLAS facts.
