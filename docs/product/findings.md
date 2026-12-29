# Findings and coverage register

Assessed at commit `51dfa98` on 2026-12-23, and again from scratch at `eefd6de` on 2026-12-29, with synthetic data only. Findings new in the second pass are marked **new**; the others were read again, and [section 1](#1-environment-and-checks-run) says which were rerun. **[Section 2](#2-findings)** lists what is wrong or missing, **[section 3](#3-coverage-register)** what exists and how well it was checked.

**Labels.** *Reproduced*: run, and the output seen. *Read*: seen in code, not run. *Inference*: concluded from other facts. *Hypothesis*: needs users or data nobody here has.

**Priorities.** P0: can expose a patient, or can pass a CDM with a large part missing or replaced while no check says so. It must be fixed before real data is used. P1: stops the product doing its job for the people it is for. P2: real cost, with a workaround. P3: polish. A priority may depend on the setting; the entry says so.

## 1. Environment and checks run

| Check | Result |
|---|---|
| Machine | Cloud container: 4 CPU, 15 GB memory, Python 3.13.18, PostgreSQL 16, Java, no R |
| Full suite with the test database | 2,195 passed, 1 skipped (`tests/test_tolerant.py:704`, needs `OMOP_AGENT_SLOW_TESTS=1`), 0 failed. Run as three parts on separate databases, 3 to 10 minutes each |
| Offline demo | Exit 0, `PASSED`, about 10 s |
| Web app | Chromium, all three roles, review steps on, 1280 and 390 px; a 3,019-code project; a broken project file |
| ETL against hand-worked answers | A 40-person source with 18 single defects and one combined; 14 less common CDM tables |
| Not run in either pass | A real Athena download, real patient data, real users |

Second pass, 2026-12-29, same kind of machine:

| Check | Result |
|---|---|
| Full suite | All 2,232 tests passed, in four parts at once and two later runs: the slow scale test needs its own switch, and one test with a 2-second limit failed while the machine was overloaded and passed when its file ran again |
| Offline demo | Exit 0, `PASSED`, about 15 s. On a database with `SQL_ASCII` encoding: a traceback and exit 1 (`OPS-5`) |
| R image, built and run here | 2,384 DataQualityDashboard checks on the demo, 6 failed, none blocking; Achilles results filled. 3 min 49 s |
| ATLAS 2.15.0 with WebAPI 2.15.1, on that output | Worked after two steps the product does not mention (`ATL-1`). All 13 report requests then answered, and a malaria cohort built through WebAPI held 740 people, the number in the source files |
| No model (`llm.provider: none`) | Stops at the design stage with a traceback, 0 rows loaded (`AI-1`) |
| A real local model | Qwen3-4B in llama.cpp on this machine's CPU. It passed 6 of 6 compatibility checks and mapped the demo's 28 open codes in 17 minutes, partly beside other work. It chose the recorded concept for 23. Of the other five, string search never offered the concept for two (`TLD` and "HIV/AIDS related death"), and the model did not ask for a second search. Two it was offered and did not recognise (`ORS sachets`, `MRDT`), and for "Diarrhoeal diseases" it chose gastroenteritis (`MAP-1`, `MAP-3`, `MAP-6`). All 23 answers it gave 0.9 or more matched. The demo is small and most of its codes are easy. Asked for a design, it took 20 min 35 s on four CPU cores for the outline that comes before the table drafts. The outline matched the recorded design's source file for 6 of 7 tables, but left deaths out, gave no visit key, and took the local lab codes for LOINC. We stopped there and gave the design to gpt-oss-20b at low reasoning effort. That model used the recorded source file for 7 of 7 tables and added `care_site`. The plan, eight table drafts and five corrections took 87 minutes, and then our 90-minute limit ended the run. The design could no longer pass, because `visit_occurrence` had used both of its allowed corrections (`AI-2`). By hand, we set the visit key, corrected one field and removed three. The design then built without errors, with the recorded design's row counts for people, visits, diagnoses, results, drugs, deaths and observation periods. Five mistakes remained. The quality checks failed the build for one: no visit pointed to a real care site. A check that does not block reported another: all 856 malaria test results (`POS` or `NEG`) had lost their coded value. Another showed that no death had a coded cause: the draft loaded the wrong column of the code map, though 72 of the 91 deaths had a mapped cause. No check noticed that none of the 6,643 drug records was linked to its visit, or that `care_site` held 3,228 rows for 3 facilities. Of the 10 other failed checks, 7 come from codes left unmapped for this test, 2 from fields the draft set to 0, and 1 from a field that is also 0 in the recorded design |
| Data2Evidence | The scanner, the mapping pages and the mapping code ran on four invented patients. The installed product did not: its images come from a host this environment blocks. The mapping step stopped on a text patient ID, on a birth date of `1990` and on a visit date of `02/04/2024`, and refused `measurement` as a target. We ran the mapping code twice |
| ETL against hand-worked answers | A second, separate 20-person source with about 25 one-change variants, by an auditor that listed its own findings before reading this file |
| Security and privacy | 18 of 19 routes as anonymous, viewer, reviewer and operator, and the sign-in request as anonymous; 5 of the 19 in the Docker bundle behind a proxy; 46 hostile SQL fragments; 2,859 provoked database errors. Weaknesses that could help someone past a control are listed by area only, in [known-issues.md](../known-issues.md#entries-with-withheld-details) |
| Web app | Chromium, all three roles, an empty install, a run through both review steps, and a run stopped part-way |

In the first pass five investigators worked separately on security, ETL correctness, AI use, architecture and published facts, and one more surveyed the alternatives. In the second, three worked on the OMOP output, security and the alternatives, and two checked the finished documents. Their most serious claims were then run again before going in here; an entry says "run twice" where that happened. They are all AI agents from the same family, so their agreement is weaker than a second opinion from a person.

This repository is public. Entries on access and approvals describe the weakness and leave out how to use it. The owner has the full detail.

## 2. Findings

### P0: fix before real data

**ETL-1. A mapping can lose every row and the build still passes.** *Reproduced, run twice.*
- **Who:** everyone who relies on the verdict.
- **Now:** source rows are counted after a rule's filter and joins, and a step that reads 0 rows gets no loss check. A one-word filter typo on the demo loaded 0 of 4,183 diagnoses. The build printed `PASS`, exited 0, and the report said "Verdict: PASSED".
- **Effect:** a whole clinical domain can go missing. At `51dfa98` the README said "A PASS means the data is there".
- **Should be:** count the source table before filters. Fail when a mapping loses half of its rows or more, unless a person accepted that.
- **Counterargument:** filters are often right, and the report prints the filter's text. It gives no count, so a reader cannot tell a good filter from a typo.
- **Accept when:** the typo fails and says "4,183 of 4,183 rows excluded by the filter".

**PRIV-1. The small-cell rule counts rows, not people.** *Reproduced, run twice. Fixed in S1, 2026-12-29.* P0 before any model outside the institution or any outside viewer; P1 on a closed site, because a person reviews the text first.
- **Who:** patients in any table with several rows per person.
- **Now:** a value may be shown once it occurs in five rows. One patient with enough visits passes alone. Names, ID numbers, exact birth dates and a rare diagnosis of single synthetic patients reached the text prepared for the model, because the column names gave no hint.
- **Cause:** `_top_values` in `omop_agent/profiling/profiler.py` uses `count(*)`; the code mapper applies the same rule. The person key is identified later than the profile.
- **Effect:** `docs/privacy.md`'s promise about values "seen fewer than 5 times" is literally kept and does not protect a person.
- **Should be:** count distinct people, and withhold where rows cannot be linked to people (A6 in [architecture.md](architecture.md)).
- **Counterargument:** the default model runs on site, and a person reviews the profile text before it is sent. But that review is skipped when the model is declared on-premises, and prompts are kept on disk.
- **Accept when:** a visit-level fixture leaks none of the four kinds of value into any prompt, viewer page or shareable report.

**ETL-13. A file missing from the next extract is replaced by the old one, silently. New.** *Reproduced, run twice.*
- **Who:** everyone who uses a refreshed CDM.
- **Now:** with `prescriptions.csv` removed from the demo, `run --yes --fresh` said "staged 6 tables" and then "profiled 7 tables". It loaded the 6,643 old drug records and passed. `--fresh` promises to start over.
- **Cause:** staging replaces the tables it is given and never removes the others (`omop_agent/profiling/loader.py:102`); the profile then reads every table in the schema.
- **Effect:** a CDM that mixes two extract dates. Drugs stop at the old date, and records the source has withdrawn stay.
- **Should be:** a missing table that the design needs stops the run and is named.
- **Counterargument:** a site may have put a table there by hand. Recording which tables staging made tells the two apart.
- **Accept when:** removing a mapped file stops the run and names the table, and `--fresh` leaves nothing from the earlier extract.

**ETL-14. A damaged or partial extract is taken for the whole truth, and nothing compares a build with the last one. New.** *Reproduced, run twice.*
- **Now:** a second extract with 500 of the demo's 1,500 people rebuilt the CDM with 500 people and passed. The only trace is "1,000 keys retired" in the step table. Four more changed extracts also ended in `PASSED`:

  | Change to the files | What the CDM then held |
  |---|---|
  | `prescriptions.csv` cut to its header line | 0 drug records, 6,643 before |
  | `lab_results.csv` cut to 2,999 rows | 2,999 measurements, 6,423 before |
  | Every person ID changed | 1,500 people, none of them the earlier ones |
  | A new code for female, on 762 people | 787 people of unknown sex, 25 before |

  Only the last of these is reported: a non-blocking check says that 52% of people have no known sex. Otherwise the report gives the new totals and nothing to compare them with.
- **Effect:** a site that sends monthly additions loses its history each month. Until this review no document said that an extract must be complete; `docs/limitations.md` now does.
- **Should be:** compare people by key, rows per table and unknown codes with the last accepted build, before the CDM in use is touched. A large loss needs a person's acceptance.
- **Counterargument:** loading the full extract again restores everything, person and visit IDs included.
- **Accept when:** the 1,500 to 500 build says "1,000 of 1,500 people gone since the last accepted build" and does not pass unaccepted, and each of the four changes above is refused with its own reason.

### P1: stops the product doing its job

**MAP-13. A person's code decisions are lost when a code is missing from one extract. New.** *Reproduced, run twice.*
- **Now:** a reviewer changed one lab code to another concept, with a note. The next extract lacked that code, and the one after had it again. The decision and note were gone, and the model's original answer was back, marked approved. The mapping memory forgets such codes too.
- **Cause:** only decisions whose code is present are kept (`omop_agent/pipeline.py:483`), and the memory is rewritten from what is left (`omop_agent/vocab/memory.py:627`).
- **Effect:** rare codes, which take a reviewer longest, are the ones most likely to be absent from a month's data.
- **Counterargument:** the approval of the whole set lapses, so a careful reviewer could notice. The work is still gone.
- **Accept when:** the code returns with its concept, note, reviewer and date.

**AI-1. Without a working model there is no way to begin a design. New.** *Reproduced.*
- **Who:** a site whose server cannot run a model, or whose model gives an invalid design.
- **Now:** with `llm.provider: none`, profiling and the vocabulary work, then `run` ends in a traceback that says to write `etl_spec.yaml` by hand. `docs/usage.md` says the same. The file's fields are described only in `docs/architecture.md`, for developers.
- **Effect:** the product depends on the part whose quality is least known. Browser editing (S6) does not help, because it edits a draft.
- **Should be:** start any CDM table by hand, with column suggestions from rules. The model fills in the same form.
- **Counterargument:** drafting is the attraction, and people who can design an ETL alone have other tools. They would still gain the compiler, the checks and the row account.
- **Accept when:** a person builds `person` and one event table in the browser with no model configured.

**AI-2. When the plan and the first visit draft give no visit key, the model's corrections cannot supply it. New.** *Reproduced; it happened with a live model.*
- **Now:** both local models we tried left the visit key out of the plan. The product can work the key out from the visit table's mapping, but only once, before the corrections. gpt-oss-20b then corrected its visit table properly and was told that the design has no visit key, so its second attempt undid the fix. Six errors were left, and the build refuses such a design.
- **Cause:** the key is worked out at `omop_agent/design/designer.py:686` and not again in the correction loop at line 705 (`KI-148`).
- **Effect:** three of the five corrections (23 minutes) were wasted, and a person has to finish the design in YAML.
- **Test of the cause:** we replayed the same model answers and worked the key out again after each correction. Two errors were left instead of six, both in tables the run had not yet corrected.
- **Counterargument:** the recorded demo design names its key, and a stronger model may do so every time.
- **Accept when:** a plan without a visit key, followed by a correct visit table, gives a design with the key set.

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

**ETL-9. A plain rerun ignores changed source files.** *Reproduced in both passes.* Raised from P2. With new CSV files in place, `run --yes` kept the old people, including a deleted one, and wrote a newly dated report that says PASSED. The reuse is documented in `docs/usage.md` and logged as "reusing the staged source and profile.json". *Counterargument:* reuse is wanted while someone edits a design, so keep it and show the mismatch. *Accept when* a changed, new or missing file is named beside the verdict.

**ETL-10. One project can silently overwrite another's CDM from the command line.** *Reproduced, run twice.* Two projects with the same schema prefix: the second replaced 1,500 people with 200 and exited 0. The first project still shows every stage as done. The web app has a check for this (see also `KI-141`); the command line has none. *Should be:* record the owning project in the schemas and refuse from every entry point. *Counterargument:* `init` derives the prefix from the folder, so projects made as documented rarely collide. *Accept when* the second run is refused before staging.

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

**PRIV-2. Viewers can read the text prepared for the model.** *Reproduced. Fixed in S1.* The Privacy page needs only the viewer role. With PRIV-1, that includes identifiers. This was a recorded decision that rested on the small-cell rule. *Accept when* no response to a viewer contains the privacy text, or a source value held by fewer than five people.

**PRIV-3. A privacy approval survives a change of model server.** *Reproduced. Fixed in S1.* *Accept when* a changed address asks again.

**PRIV-4. Mapping memory crosses projects without consent.** *Reproduced; partly known, `KI-009`. New projects share nothing since S1.* `init` turns on a memory shared by all projects on the server. A wrong decision for "RBS" in one project was loaded in another as haemoglobin for 916 glucose results, and the quality check passed. The other project's name was shown too. *Should be:* sharing is the owner's choice, and a remembered concept is a candidate until confirmed. *Counterargument:* it is marked for review and saves real work. *Accept when* a new project shares nothing by default, and the same test loads no wrong row.

**ACC-1. Every account sees and acts on every project.** *Reproduced.* P0 before anyone outside the institution gets an account. There are three server-wide roles and no project owner or member. *Should be:* A4. *Until then:* one installation per group. *Counterargument:* the documents describe an internal tool for one team, and for that it is enough. *Accept when* roadmap S7's route test passes.

**UX-1. A project cannot be started, given data or configured in the browser.** *Reproduced.* An empty install tells the user to run a command on the server. A first project needs a 77-line YAML file. *Counterargument:* for a trusted team, server access is also the control over patient data. *Accept when* roadmap S5's criteria pass.

**UX-2. Missing prerequisites surface late.** *Reproduced.* In a test project set up the way a first-time user would, a reviewer had already approved the privacy text when the run failed on a missing vocabulary file, with a traceback in the log. An unreachable model was replaced by simple rules, and the stage still showed "done". *Accept when* every prerequisite is checked before a run starts.

**UX-3. The design cannot be reviewed in parts or corrected in the browser.** *Reproduced.* It is one read-only page of 5,108 px (9,527 px on a phone) with "Approve" above the content. Corrections mean editing YAML on the server, and a redraft drops them into a backup file. *Accept when* roadmap S6's criteria pass.

### P2 and P3

| ID | P | Finding and evidence | Effect, and who | What to do; the case against | Accept when |
|---|---|---|---|---|---|
| ETL-6 | 2 | Tables and columns that nothing reads are not listed. The demo drops `village`, `hh_id` and others without a word. *Reproduced* | Data owners find out after loading | List them and ask why. Long lists: group by table | Every unread column has a decision |
| ETL-7 | 2 | The value part of "Maps to value" is lost and not counted (Z82.4, R73.9; in the second pass Z85.3 and, in `measurement`, R77.0). *Reproduced; `docs/limitations.md` lists it* | "Family history of" what, is unknown | Fill `value_as_concept_id`, or count the loss | Z82.4 carries its value |
| ETL-8 | 2 | −99 and 999 load as results. `<5` becomes empty without its operator. *Reproduced* | Wrong averages; censored results lost | Split operator and number; ask about sentinels. An empty value is safer than a guess, so keep strict reading | `<5` loads as 5 with "<" |
| ETL-11 | 2 | Half of a table may be lost before the build fails, and no reason for 50% is recorded. Keys that differ only by case or zeros look like unknown patients, and the obvious repair, `upper(trim(id))`, is refused in a key. *Reproduced* | Large losses under a pass | Show every loss above 5% beside the verdict. Poor linkage is common, so do not block at 5% | The two kinds of lost key have separate counts |
| MAP-9 | 2 | One local code cannot go to several concepts, and a second row for it in the review file replaces the first without a message, the relation can be edited only in the CSV, and "no suitable concept" is counted as unmapped. *Read, partly reproduced* | Legitimate decisions cannot be recorded | Extend the record. One to one covers most codes | Each outcome survives export and import |
| MAP-10 | 2 | A reviewed concept that a vocabulary update made non-standard stays approved and loads. *Reproduced* | 1,053 records under an invalid concept | Check kept decisions at mapping time. A non-blocking check does report it | It returns to the queue |
| MAP-11 | 2 | Mapping is saved after the last batch only. *Read.* 5,000 codes would take 9 to 28 h on CPU (*estimate*) | An interruption loses hours | Save each batch | A killed run resumes |
| MAP-12 | 2 | Text in the data can address the model. It reached a prompt; whether a real model obeys is a *hypothesis*. In one try, Qwen3-4B noticed the planted instruction and refused it, but left the code unmatched | A concept chosen by the data | Say in the prompt that values are data. APP-2 removes most of the harm | Such a term never loads without a person |
| PRIV-5 | 2 | No way to delete a project. Its schemas and memory entries stay. *Reproduced* | Retention promises cannot be kept | A guarded delete that lists what it removes. Manual steps exist | A search finds nothing afterwards |
| PRIV-6 | 2 | The CDM keeps source patient IDs and full birth dates, as OMOP allows. *Reproduced* | A shared backup identifies people | A sharing export without them, if sharing is ever approved | The export holds neither |
| PRIV-7 | 2 | The repair agent's counting tool can narrow down small groups. *Reproduced. The known patterns are refused since S1; `KI-149` holds the rest* | A model could learn about one person | Apply PRIV-1's rule here; A2 lowers the need | The known patterns are refused |
| PRIV-8 | 2 | Prompts are readable by other accounts on the server. *Reproduced. Fixed in S1 for new projects* | Patient data seen by other server users | Restrict new files. A dedicated server may have one account | New files are private |
| ACC-2 | 2 | Page views are not recorded, weak passwords are accepted, and people cannot change their own. *Reproduced* | Little to show after an incident | Log views by account and project; refuse common passwords | S7's criteria |
| AUD-1 | 2 | The approval record cannot prove who approved to someone who doubts the server's administrators. *Reproduced; partly accepted by the owner on 2026-12-14, see [usage.md](../usage.md#the-mapping-memory).* P1 if approvals must serve as evidence | Auditors | Link approvals and log entries so that changes show. File access already gives full control | A changed record is flagged |
| UX-4 | 2 | The report leaves the app and runs to 13,721 px; the activity page shows raw JSON; design and report miss contrast in 4 places each. *Reproduced* | Readers lose their place | S2 and S3 move the result into the app; contrast in S8 | axe finds nothing |
| UX-5 | 2 | A damaged approvals or status file in one project breaks the projects page for everyone. A damaged configuration file does not. *Reproduced. Fixed in S1* | All users | Show that project as unreadable | Other projects still open |
| OPS-1 | 2 | Accounts are created and changed only on the server. *Read* | Administrators | A page in S7 | No shell for routine changes |
| OPS-2 | 2 | No restore instructions, releases or lock file; `/healthz` is constant. Two builds of one commit can differ. *Reproduced in part* | Administrators | Tag releases, lock versions, document a tested restore. Unpinned versions do bring security fixes | A restore on a clean server is shown |
| OPS-3 | 2 | A build step has no time limit. *Reproduced* | One bad rule can occupy the shared database | A generous limit per step. Stop exists | The limit ends a runaway step |
| OPS-4 | 2 | `check` during a build writes a false result. One database role serves all projects. Each project loads its own vocabulary, about 11 GB (*estimate*). *First: reproduced; others: read* | Operators | Take the run lock; a database role per project (`KI-039`); allow one versioned vocabulary | `check` refuses during a build |
| ATL-1 | 1 | The report's ATLAS steps are not enough. *Reproduced with ATLAS 2.15.0 and WebAPI 2.15.1.* Followed exactly, 7 of 13 reports fail (condition, drug, measurement, observation, procedure and both eras), because WebAPI's own results tables are missing. Patient profiles also fail when the vocabulary has its own schema, as in the demo; `init` keeps both in one. After both steps everything we tried worked | Researchers, and the owner's aim of "up to ATLAS" | Give the two steps as tested commands and check them (S3). Running ATLAS stays with the institution | A person who follows the page gets every report without an error |
| ETL-12 | 2 | Condition, drug and measurement IDs are numbered afresh, so a new extract gives an old ID to someone else. *Reproduced:* after the smaller extract above, all 1,435 condition IDs named a different person than before | Anyone who saved those IDs, for example for chart review. Raised from P3 | Never reuse a number, as for people and visits. OMOP asks only for unique IDs, and most studies start again from each release | An ID once given never names another record, or the documents say that it can |
| ETL-15 | 2 | Observation periods worked out from events follow any bad date. **New.** *Reproduced:* one result typed as 2062 gave a period to 2062, one visit in 1900 started one there, and a period ran past a death | Every rate that divides by time at risk | Bound the derived period by birth, death and the release date, and count the people changed. Events after death may mean a wrong death date, so keep the events | The four cases are bounded and counted |
| ETL-16 | 2 | Records in `observation` whose concept belongs elsewhere stay there, and no check says so. **New.** *Reproduced* with 20 weights. ATLAS's reports leave out a record whose concept belongs to another table | Researchers looking in `measurement` | Count them in a check first; moving them comes later. DataQualityDashboard has no such check either, but OMOP's own field table says such records "MUST go to the corresponding table" | The 20 records are reported |
| ETL-17 | 2 | One person known to two source systems keeps only the first system's row. **New.** *Reproduced:* 20 of 20 people lost their sex, which the second system had, and the same diagnosis loaded twice | Sites joining a clinic system and a register | Count people whose skipped row held a value the kept one lacks. The validator does warn that rows are "skipped, not merged" | The report says "20 people: sex known in the second system, not loaded" |
| OPS-5 | 2 | On a PostgreSQL database that is not UTF-8, the pipeline stops with "cannot use a string pattern on a bytes-like object". **New.** *Reproduced: the demo stopped, and 585 of 2,231 tests failed* | Administrators whose server was created without a UTF-8 locale | Check the encoding first and name the fix. The bundle's own database is UTF-8 | The first command says what is wrong |
| APP-4 | 2 | The report does not record every condition of the build it describes (`KI-145`, details withheld). **New.** *Reproduced; the owner has the detail* | Reviewers comparing two builds | Record them with each build and list the differences. Asking for a new approval at every refresh would be ignored | Two builds made under different conditions say so |
| ETL-18 | 3 | A vocabulary whose content changed under the same version name is not loaded again. **New.** *Reproduced* | Sites with their own vocabulary files | Compare sizes as well. `--force` exists | A changed file gives a message |
| DOC-1 | 3 | `CLAUDE.md` says the suite prints 650 passed in 3 minutes; it was 2,195 on 23 December. The README's "A PASS means the data is there" is wrong (ETL-1). `docs/local-llm.md` says each retrieval addition "is measured" before it is enabled, a rule for planned features; no mapping benchmark exists yet (`MAP-5`). *Corrected since `51dfa98`: the first two statements are gone, and the third now says "has to be measured"* | Contributors | None | Done |

## 3. Coverage register

Evidence: **D** demo or fixture run, **B** browser, **C** code read, **T** existing tests, **CI** the repository's CI run. Statuses are the mandate's.

| Capability | What a user needs | What exists and what was seen | Evidence | Status | Then |
|---|---|---|---|---|---|
| Read CSV files | Load an extract as it is | Encodings, bad rows, null words, one table per file | D T | Implemented and verified | Keep; add upload |
| Read a source database | Connect once | Any SQLAlchemy URL in YAML | C T | Implemented, not verified by us | Keep; test in S5 |
| Profile | See what is in the data | Thorough `profile.md`; no page | D B | Partially implemented | S5 |
| Withhold identifiers | Know nothing personal leaves | By column name and pattern; counts rows | D | Replaced in S1 | |
| Privacy review | See and approve the exact text | Works, bound to the text shown | D B | Partially implemented | Keep. `PRIV-2`, `PRIV-3` fixed in S1 |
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
| DQD and Achilles in R | Standard results | Optional R image, built and run on the demo in both CI and the second pass; not on real data | D CI | Implemented and verified on the demo | Keep; tie to a release in S3 |
| Automatic repair | Get unstuck | Works on the demo's planted faults | D B | Implemented but unsuitable | S3 |
| Report | Understand the result | Accurate and complete; very long | B D | Implemented and verified | Results page |
| Shareable report | Share without small cells | Hides small counts; inherited PRIV-1 until S1 | B D | Replaced in S1 | |
| Accounts and roles | Control access | Three roles, checked on every route | B D | Implemented and verified; not enough | S7 |
| Members per project | Share one project | None | B D | Missing | S7 |
| Public projects | Show work to the community | None | C | Unnecessary now, and unsafe for patient data | Share designs and mappings as files |
| Activity log | Know what happened | Complete events, raw JSON | B D | Partially implemented | S3, S7 |
| Run history and versions | Go back | Latest only | D C | Missing | S3 |
| Interrupt and resume | Lose nothing | Runs resume; the CDM is partial meanwhile | D | Partially implemented | S3 |
| Simultaneous edits | Not overwrite others | Second save refused, naming the first editor | D | Implemented and verified | Keep |
| ATLAS connection | Use the CDM | Written steps that leave out two needed ones. With them, 13 of 13 reports and a cohort worked in 2.15 | D | Partially implemented | S3 |
| Cohorts | Study | None | C | Unnecessary (ATLAS does this) | Exclude |
| Docker install | Run it on site | Image built, stack healthy, demo passed; not by CI's exact command | D | Implemented and verified | Keep |
| Backup and restore | Survive a disk failure | Restore of the demo worked by hand | D | Partially implemented | OPS-2 |
| Updates | Move to a new version | `git pull`; not tried | C | Implemented, not verified | OPS-2 |
| Accessibility | Everyone can use it | axe: five pages clean, two with contrast faults; keyboard long on Codes | B | Partially implemented | S4, S6 |
| Local model | No data leaves | A 4-billion-parameter model ran on this machine's CPU and mapped the demo's codes, but a 20-billion-parameter model produced no valid design in 90 minutes (section 1). Unless the configuration declares the server on the premises, a person must approve the text first. A local address is not taken as proof | D | Partially implemented: quality on real codes unknown | V3, S2 (`AI-2`) |
| Work without a model | Begin anyway | Profile, vocabulary, exact names, build and checks work; no design can be started | D | Partially implemented | S6 (`AI-1`) |
| Second extract | Refresh the CDM | Person and visit IDs stay; missing files, partial extracts and absent codes go wrong without a word | D | Implemented but unsuitable | S2 to S4 |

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
| Value that a value map does not know, such as a new code for sex | Concept 0 | D | As a share of records | No |
| Wrong but valid concept | Loaded | G | No | By code |
| Concept of another domain | Moved to that domain's table | E | Yes | No |
| Concept of another domain, in `observation` | Stays | G | No | No |
| Rows of a file missing from this extract | Loaded from the old extract | G | No | No |
| File present but empty or cut short | The table loads empty or short | G | No | No |
| People missing from this extract | Leave the CDM; their IDs are kept | F | As "keys retired" | No |
| Same person in two source systems | First system's row kept | E | As skipped rows | No |
| Impossible or far-off date in an event | Stretches a derived observation period | G | No | No |
| Value part of "Maps to value" | Lost | F | **No** | No |
| One code, several concepts | Several rows (standard vocabularies only) | E | Yes | No |
| Unused table or column | Not loaded | F | **No** | n/a |

### Conventions a CDM must follow

From CDM v5.4 guidance, THEMIS and DataQualityDashboard. "Stops" means the build cannot pass.

| Rule | Today |
|---|---|
| Domain decides the table | Moves records among five event tables and into `observation`. **Never out of `observation`** (documented), and no check reports those (`ETL-16`). For the event tables `fkDomain` warns |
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
| An Observation concept in `measurement` stops ATLAS from rendering | Worse. In WebAPI 2.15.1 the concept disappears from the measurement report and nothing says so. The other concepts still show. Checking the domain before loading is right, for a stronger reason |
| 39 CDM tables plus about nine vocabulary tables | The 39 in v5.4 already include 10 vocabulary and 2 results tables |
| Use a current ATLAS and WebAPI | There are two incompatible lines. Name one (A9) |
| A restricted viewer can be given only the ATLAS cohort interface | Not by access to a source: that also opens single patients' timelines |
| Partners can inspect a shared backup at once | Only with the same CDM and vocabulary versions and the right to use the vocabulary. The backup identifies patients (PRIV-6) |
| One vocabulary can serve all datasets | Fine within one institution. Across institutions, some vocabularies need a licence per user |

## 5. Worth keeping

These worked when tested, often under attack. Changes must not lose them.

- **The executable design.** One reviewed file compiles to the SQL that runs, and unsafe SQL is refused again at build time.
- **Strict reading.** 31 February is never shifted and `1,5` never becomes 15. Unreadable values are counted per field.
- **Identity.** Person and visit IDs stay the same across rebuilds and new extracts, and a visit never links to another person. Other record IDs do not (`ETL-12`).
- **Domain routing** keeps numbers and units when it moves a result.
- **Approvals bound to content.** An approval is tied to a fingerprint of the text or file that was shown, and a stale page cannot save over someone else's change.
- **Model limits in code.** Invented concept IDs cannot load (28 of 28 blocked). The model never writes to the CDM directly, and every prompt and answer is kept.
- **Text that admits limits.** "Not fully reviewed", "INCOMPLETE" and `docs/limitations.md`.
- **Access controls.** A role check and form protection on every route, sessions that end at once when an account is disabled, sign-in throttling, and containment of project paths.
- **Operations.** A locked-down Docker setup, a run lock that survives crashes, pages that work without JavaScript, and a demo that runs offline in 10 to 15 seconds.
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
| The dictionary | No | S4 for a CSV, S5 in full |
| Changing the design | No | S6 |
| Accounts and passwords | No | S7 |
| Going back to an earlier version | Not possible at all | S3 |
| Deleting a project | In part; it must be guarded | S7 |
| ATLAS | Yes for use, no for registration | S3; registration from the application S8 |

## 8. Questions for legal, governance or licensing advice

We claim no compliance with any law. Before real data, the owner needs answers on: the legal basis and approvals for converting and reusing each dataset; whether prompts and profiles count as patient data under local law (they should be treated as such); retention and deletion periods; whether people from another institution may see local terms; vocabulary licences for each user and any shared vocabulary; and the terms of this repository, which is public and has no licence although its Docker images are labelled Apache-2.0.

## 9. Compared with the audit of 2026-12-08

[That audit](https://github.com/Alvin-Nahabwe/automated-omop-etl/blob/51dfa98fc257b484e87668405ec910ad8e7347ee/docs/audit/2026-12-08-phase1-audit.md) reached the same overall view: strong engine, missing product. It was read after our first conclusions, but the authors are alike, so this is weak confirmation. Its main gaps are still open (dictionary, project setup, members, versions, mapping evaluation).

New in the first pass: ETL-1, ETL-3, ETL-4, ETL-5, ETL-10, PRIV-1, the cross-project result of PRIV-4, MAP-6, MAP-7, the comparison with Data2Evidence's source code, and the corrected ATLAS facts.

New in the second pass: ETL-13 to ETL-18, MAP-13, AI-1, AI-2, OPS-5, APP-4, the ATLAS test, and several points listed by area only. `ETL-13`, `ETL-14` and `MAP-13` appear only on a second extract, which the first pass hardly tried. An AI wrote both passes, so agreement between them is weak evidence.
