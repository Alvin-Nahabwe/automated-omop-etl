# Roadmap

Status: **proposed**, 2026-12-23, revised 2026-12-29. No slice is approved. Each one delivers something a person can use and stops for review. Decisions `A1` to `A14` are in [architecture.md](architecture.md), findings in [findings.md](findings.md), requirements `REQ-1` to `REQ-32` in [prd.md](prd.md).

## Order and reasons

| Order | Slice | Size | After it, a person can |
|---|---|---|---|
| 1 | S1 Counts people | S to M | Approve what the model sees, knowing each value belongs to several people |
| 2 | S2 A result you can believe | M to L | Believe the result page |
| 3 | S3 Candidate and release | L | Rebuild without touching the data in use, go back, and open the release in ATLAS |
| 4 | S4 Codes in context | M to L | Decide codes with the evidence in view |
| 5 | S5 Start in the browser, with a dictionary | L | Begin without a shell |
| 6 | S6 Design one table at a time | L | Write, correct and approve the design in the browser, with or without a model. **MVP complete** |
| 7 | S7 Members | M | Invite someone to one project |
| 8 | S8 Later | | |
| Beside 1 to 4 | V Validation | | Decide whether to go on |

- **S1 and S2 come first whatever V shows.** They protect patients and stop a wrong result from looking right, and both are worth having even if the engine ends up inside another tool.
- **V1, the comparison with Data2Evidence, is read before S3 starts.** It is about a week of one person's work (an estimate) and can run while S1 and S2 are built. The owner names that person and the machine (README.md, decision 4). If the answer is to contribute there, a release mechanism and a new code page may be wasted. One exception: if researchers already read a CDM that this tool rebuilds, do S3 anyway, because the next failed build empties it.
- **V3, the mapping benchmark, finishes before S4**, which is measured against it. **V2, the interviews, finishes before S5.**
- **S4 comes before the browser work** because published evidence names vocabulary mapping as the longest step, and today's page let a wrong concept through with the old concept's evidence beside it.
- **S7 can move earlier, but not later than the first outside user.** Until it is done, use one installation per group. Today's roles stand in for the ones in the PRD: an operator does the data owner's work and runs builds, a reviewer approves, and a viewer reads without source values.

**What the second pass changed.** The first version treated a CDM as something built once. A site sends a new extract every month or year, and that is when six of the findings do their harm: old rows stay (`ETL-13`), people or whole tables vanish (`ETL-14`), an unchanged run looks new (`ETL-9`), decisions are lost (`MAP-13`), IDs move to other people (`ETL-12`) and the verdict does not say all it rests on (`APP-4`). Reviewed decisions and a row account pay off on the second extract, so each of S2, S3 and S4a now has to work on two extracts. Two more changes: ATLAS hand-over moved from S8 to S3, because it turned out to need little, and S6 can begin without a model.

Sizes are relative. They are the author's judgement from reading the code and not a schedule.

**The strongest objection to this order** is that S1 to S3 pass before the browser gets better, and the browser is what the owner asked for. S1 is small, S2 changes every page that shows a result, and going faster to a nicer interface would put a friendlier front on results that cannot yet be trusted. If interviews show that nobody will try the tool without S5, S4 and S5 can swap.

**Before the first real patient row goes in,** whoever runs the tool needs S1 and S2, a server that only the project's staff can sign in to, and a backup that they have restored once by hand. Three known problems remain after that, and the owner should accept them by name: a failed build empties the CDM until it is rebuilt (`ETL-4`, S3), end dates such as 2062 stretch observation periods (`ETL-15`, S6), and a wrong but plausible concept still loads if a reviewer accepts it.

---

## V. Test the assumptions that could stop the work

**Outcome.** The owner decides on S3 to S7 with evidence.
**Not included.** Product code.

| Part | What is done | Who | Decides |
|---|---|---|---|
| V1, before S3 | Convert one synthetic or public source to a checked CDM in an installed Data2Evidence, in Auto-OMOP, and with White Rabbit, Usagi and hand-written SQL. Do it for a first extract and a second one. Log person-hours, hand-written steps, wrong rows found by a separate check, and hardware. Then have a second person rerun it. The second pass ran parts of Data2Evidence and could not download the rest ([README.md](README.md), section 3) | One person with a Docker host that can reach GitHub's image store | H1 |
| V2, before S5 | Six to eight interviews and the prototype tasks in prd.md, section 12 | Owner arranges; needs consent | H2, H5, H6, H7. The owner can answer H7 for the first site now |
| V3, before S4 | Mapping benchmark: 200 codes from a real local list, two reviewers, the site's model against string search alone, and against Lettuce or OHDSI's trexsql agent on the same codes. If one of those is as good, use it and build only the review page. Sixty of the codes are decided on paper, half with column, unit and dictionary line and half without. Also, once S2 has fixed `AI-2`, one design drafted by that model on the site's server: hours taken, errors, and tables an OMOP lead would keep | Two reviewers and an OMOP lead | H3, H4, and how much of S6 must work by hand (`AI-1`). Counted by hand; S4a turns the count into a command (`MAP-5`) |

The rule is written down before V1 starts, because we already know that Data2Evidence needs some hand-written steps. Proposed, for the owner to change:

**Change** direction if Data2Evidence, with its hand-written steps, reaches a checked CDM on both extracts in no more than one and a half times our hours and with no more wrong rows. Then contribute the compiler, row account or review page there.
**Go** if it takes longer than that, loads more wrong rows, or does not run on the site's hardware, *and* interviews name reviewing or accounting for data as a real burden.
**Stop** S5 onwards if interviews show that staff time and data access are the limit and tooling is not.

V1 can also show that White Rabbit, Usagi and hand-written SQL beat both. That is a reason to stop as well.

**Register entries.** V3 meets the trigger of `KI-107` (details withheld): settle it before a model at a site drafts a design.

---

## S1. What the model and viewers see is counted in people. Size S to M

**User problem.** A data owner approves the text that goes to the model, trusting that a listed value belongs to at least five people. It may belong to one.
**Closes.** `PRIV-1`, `PRIV-2`, `PRIV-3`, `PRIV-7`, `PRIV-8`, and the sharing default of `PRIV-4`. Two related points, `KI-137` and `KI-142` in [known-issues.md](../known-issues.md#entries-with-withheld-details), belong here; their details are with the owner. **Decision** A6. **Requirement** REQ-9. **Register entries to settle or carry on** `KI-002`, `KI-003`, `KI-014`, `KI-056`, `KI-073`, `KI-074`, `KI-136`.

*Source value* here means anything copied from source rows, including local codes and terms, and constants in filters and value maps. *Common* means held by at least five different people.

**Scope**
1. Before profiling, the owner confirms the person key and which tables link to it. The tool proposes both from column statistics, and warns when a key looks like a card number: several per person elsewhere in the data, or a different value on nearly every row of a table of repeated events, as a visit number has.
2. Only common source values can reach a prompt, a viewer page or a shareable report. That includes the repair agent's counting tool, which counts records today.
3. Tables with no link to a person withhold values until the owner says they do not describe people.
4. No exact birth date is listed. Lowest and highest dates and numbers stay coarsened, as now. Values that look like a person's name or a long ID number are withheld, with a visible reason and an override.
5. Viewers see which columns are withheld and whether the privacy text is approved, and no longer see the text itself. On the Codes, Design and Activity pages, a source value that is not common reads "withheld", and small counts read "fewer than 5".
6. The approval names the model server's address and lapses if the address changes.
7. The rule on common values holds in every mode. Confirming the person key is required even with `run --yes` or a model declared on-premises, which skip the review of the text today. Where the review is skipped, the result says so.
8. A new project shares no mapping memory until its owner turns sharing on. New prompt files can be read only by the account that made them.
9. An existing project is told that its old prompts and profile were written under the row rule, and gets a command that lists them and, once confirmed, deletes them.

**Not in scope.** Per-project members, a retention period for new prompts, noise added to counts.

**Touches.** Profiler, privacy rules and review, code mapper, mapping memory, the repair agent's counting tool, shareable report, and the Privacy, Codes, Design and Activity pages. The privacy digest changes, which is on the expensive-to-reverse list: run `what-if-oracle` before building.
**Compatibility.** Existing approvals are asked for once more, with the reason. `min_cell_count` keeps its name and now means people; the upgrade note says so.

**Accept when**
- On a visit-level table where one person has twelve rows, no name, ID number, exact birth date or diagnosis held by fewer than five people appears in any request sent to the model (column meaning, design, redraft after a failed check, mapping, repair), viewer page or shareable report. The same holds with `--yes` and with an on-premises model.
- The demo still completes, and every value that the text no longer lists has a reason beside its column: too few people, or looks like a name or ID.
- No response to a viewer on that project contains a source value that is not common, or any of the privacy text.
- The tool warns before the owner confirms a card number as the person key, on a fixture where patients hold several cards, and a visit number, on the visit table.
- Changing the model server's address stops the next run until someone approves.
- The owner can see how many values each rule withheld.
- The known pairs of counts that single out one person are refused.
- A code decided in one new project does not appear in another, and a second account on the server cannot read a new project's prompts.
- The owner's private criteria for `KI-137` and `KI-142` pass.

**Verify.** Fixture tests over the captured request bodies, a browser check in each role, the full suite, the demo, and an independent Opus review.
**Risk.** Withholding more may weaken designs. Compare the design and mapping results on the demo before and after, and report the difference.
**Done when** `docs/privacy.md` describes the new rule and the fixture is part of the suite.

---

## S2. The result page says what happened. Size M to L

**User problem.** An OMOP lead sees "passed" and cannot tell that every diagnosis was filtered out. That the design changed after approval is only in a separate label.
**Closes.** `ETL-1`, `ETL-2` in part (see below), `ETL-3`, `ETL-9`, `ETL-10`, `ETL-11` (large losses), `ETL-13`, `ETL-14`, `APP-1` (labels), `APP-2`, `APP-4`, `MAP-2`, `AI-2`, and `KI-138`, `KI-141` and `KI-145` (details withheld). **Decisions** A2 (labels), A7 (counts), A12 (the record of a build), A13. **Requirements** REQ-17, REQ-23, REQ-25 (counts), REQ-26 (warnings), REQ-32. **Register entries to settle** `KI-127`, `KI-128`, `KI-129`, `KI-143`, `KI-148`.

This is two pull requests if one is too large to review: items 1, 2 and 10 to 13 first (what was read and what was lost), then the rest (what the pages say).

**Checks run before anything is emptied.** Items 2, 5, 9, 10, 12 and 13 read the staged data. If one refuses, the CDM in use stays as it was. A fault that shows only while loading still leaves a broken CDM until S3. *The last accepted build* is the last one that passed or that a person accepted; a refused or failed build never becomes the one to compare with. `run --yes` accepts nothing: a loss is accepted by an option that names the person and the cause.

**Scope**
1. For each mapping, the report counts the rows of its main source table before filters and joins, and says how many were used, merged into another record or excluded, by reason. Those three must add up to the rows read, or the difference shows as "unexplained". Records produced are a separate number, since one row can give several. Rows that no mapping uses are listed per table.
2. The existing limit of half now applies to that count. A mapping that loses half of its rows or more, for any reason including a filter, fails the build unless a person accepted it by name. Every loss above 5% is shown beside the verdict.
3. The verdict reads "Structural checks passed" and appears together with the approval state on the project list, overview, run list and report. After a repair changes an approved design, all four say "Design changed after approval".
4. Named warnings for: the same mapping twice, a join that multiplies rows, a result such as −99 or 999 that looks like a code for "missing", mixed units under one code, and a yes/no or status column loaded as a fixed diagnosis.
5. A build fails when more than 5% of person keys cover conflicting birth dates or sexes, the limit already used for visits.
6. A code that only the model decided is shown as "proposed", and every count of unreviewed codes includes it. This is worked out from the reviewer field that already exists, so stored decisions do not change.
7. Choosing another concept clears the model's reason, score and relation, and marks earlier results out of date.
8. Starting a build marks the earlier result as out of date, and a killed build never leaves "passed" on a page.
9. A run refuses schemas that belong to another project, from the browser and the command line alike.
10. Staging records which tables it made. A table missing from the new extract is removed, and if the design needs it, the run stops and names it.
11. Each build records what it was made from: source fingerprints, design, codes and vocabulary, and the points held privately under `KI-138` and `KI-145`. The result page names anything that has changed since.
12. The result page shows people, and rows per table, beside the last accepted build. The build is refused unless a person accepts it when: more than 10% of the earlier *people*, found by their keys, are gone, however many new ones came; a table the design needs is empty or lost more than 10% of its rows; or a value map meets values it does not know in more than 5% of rows. Each unknown value is counted. It is named if it is common by S1's rule. The limits are starting guesses, to be revised on real refreshes.
13. A column that the design needs and the new file lacks stops the run by name. A new column is listed as unread.
14. The design step works out the visit key again after each correction (`AI-2`). It is a small fix with nothing to do with the result page. It is here because check V3 needs it.

**Not in scope.** Row-level links, a candidate schema, other new limits.
**Compatibility.** Some builds that pass today will fail. The message names the mapping and how to accept it. A schema that holds data but has no recorded owner is accepted only if this project's own log shows that it built it. Otherwise someone confirms the takeover with a command. `dq_results.json` gains fields and loses none.

**Accept when**
- The filter typo that loads 0 of 4,183 demo diagnoses fails, and says "4,183 of 4,183 rows excluded by the filter".
- A filter that keeps one diagnosis of 4,183 also fails. A filter that rightly keeps a small share of a shared table passes once someone accepts it, and the acceptance is recorded.
- Merging people by household number fails, and one re-registered patient does not.
- Each of the five cases in item 4 gives its warning on a fixture, and the clean fixture gives none.
- Four changed extracts are refused, each with its own reason: prescriptions cut to the header line, lab results cut to 2,999 rows, every person ID changed, and an unknown code for sex on 762 people. All four pass today.
- After each refusal the CDM still holds the earlier build, checked by row counts. Running again without an acceptance is refused again.
- A concept changed by a reviewer shows no reason, score or relation from the earlier proposal.
- After a build is killed, every page says "not finished".
- The demo report says that no person reviewed any of its 28 loaded codes.
- A second project with the same schema prefix is refused before it changes anything.
- With `prescriptions.csv` removed, the run stops and names the table. `--fresh` leaves nothing from the earlier extract.
- The 1,500 to 500 people extract is refused with "1,000 of 1,500 people gone since the last accepted build", and passes once accepted.
- After a source file, the design, a code or the vocabulary changes, the old result names the change.
- On the demo, rows read equal rows used + merged + excluded for every mapping, checked by a separate query. The same holds on a fixture where one row feeds two mappings and one code gives two records.
- No page shows a bare "passed" for a CDM whose design or codes no person approved.
- A plan without a visit key, followed by a corrected visit table that holds one, gives a design with the key set.
- Two builds made under different conditions say so (`APP-4`), and the owner's private criteria for `KI-138`, `KI-141` and `KI-145` pass.

**What stays open in `ETL-2`.** Swapped sexes, a wrong drug that a reviewer accepts and one wrong unit used throughout still pass. S4 puts evidence beside each code and S6 shows examples before approval; neither can prove meaning.

**Risk.** Warnings that are often wrong get ignored. Count false alarms on the demo and on one public dataset before turning each on. Every limit also needs an acceptance, and ten acceptances per build would be clicked through: ask once per cause, and carry an acceptance to the next build only while its numbers stay close. The limit in item 2 may stop designs that split one table by type; if that is common, ask for the acceptance at design approval.

---

## S3. Candidate and release. Size L

**User problem.** Researchers read the CDM while it is emptied and refilled. A failed build leaves it broken, and no earlier version can be brought back.
**Closes.** `ETL-4`, `ETL-5`, `ETL-12`, `ETL-16`, `APP-1` in full, `APP-3`, `ATL-1`. **Decisions** A1, A2, A7, A9, A12. **Requirements** REQ-22 to REQ-25, REQ-27 (keeping releases), REQ-28, REQ-29. **Register entries to settle or carry on** `KI-077`, `KI-087`, `KI-111`, `KI-130`.

**Scope.** Build in a separate schema; release by moving the tables across (A1); keep the previous release; repairs as proposals, shown on the candidate's page with the change and its effect on row counts, to accept or refuse there; a manifest and stored design and codes for every release; a release page, where a release found wrong can be marked "withdrawn" with a reason; backup and restore steps that cover the kept release and the excluded rows; row numbers and an excluded-rows table; record IDs that are never reused; on the candidate's page, a count of records whose concept belongs to another table, `observation` included; and the ATLAS hand-over: a page of tested commands for ATLAS 2.15 with WebAPI 2.15, and a check that every report's tables exist. The institution runs ATLAS. Achilles comes from the optional R image.
**Not in scope.** Comparing two releases, approval per table (S6), a sharing export.
**Dependencies.** S2, and the result of V1. Approval stays for the whole design until S6.
**Limits.** Loading a new vocabulary still replaces the one that the released CDM reads. S3 makes that command ask first and mark the release. Two versions side by side need the shared vocabulary in S8. A patient withdrawn from the source leaves the next release, but not the kept one or a backup: the owner sets how long those are kept, and the page says how to delete them.
**Compatibility.** Schema names stay. The command-line `build` prepares a candidate; so does `run --yes`. An option releases at once for existing scripts; it names the person who accepts the release unreviewed, and the release says so. The demo keeps its present behaviour. Sites need disk for a second CDM and re-stage once. This changes what a build does, which is on the expensive-to-reverse list: run `what-if-oracle` before building.

**Accept when**
- A reader polling through a build, a kill, a rule that fails at run time and a release sees only complete versions.
- A failed candidate leaves person and visit IDs exactly as they were.
- A release needs approved design and codes, or a named acceptance of what was not reviewed.
- One action brings back the previous release, with its design and codes, and says what it cannot bring back.
- After going back and adding a new patient, no ID that any release ever gave out belongs to someone else.
- All of this holds on a project with the layout `init` creates, where vocabulary and CDM share a schema.
- Read permissions are the same before and after, and a view into the CDM is either rebuilt or reported.
- An operator can find any excluded row, and a viewer cannot.
- A person without SQL accepts one repair and refuses another in the browser, and only the accepted one is in the next candidate.
- A release marked "withdrawn" says so wherever it is offered, with the reason.
- The documented backup, restored to an empty server, brings back both releases.
- 20 weights loaded into `observation` appear on the candidate's page as 20 records in the wrong table.
- After a smaller extract and then a full one, no condition, drug or measurement ID names a different source record than before.
- Following the page, a person registers a demo release in ATLAS 2.15 and all 13 reports and one patient profile open. One cohort's count matches a separate query of the source. A second release leaves saved cohort definitions in place.

**Risk.** Dependent views and permissions break quietly, as the swap test showed. The release step checks both.

---

## S4. Decide codes with the evidence in view. Two parts, size M each

**User problem.** A terminology reviewer sees `TB01` and a proposal, without the column, the unit or the dictionary line that would settle it.
**Dependencies.** S1 (what may be shown), S2 (evidence cleared on change), V3 (the baseline).
**Not in scope.** A second reviewer, Usagi import, live co-editing.
**Compatibility.** Current decisions and review CSVs load unchanged.

### S4a. Context and safe decisions

**Closes.** `MAP-1` (review side), `MAP-3`, `MAP-4`, `MAP-13`, `MAP-5`, `MAP-7`, `MAP-8`, and the rest of `PRIV-4`. **Decision** A5 (first step, only if files are too slow). **Requirements** REQ-15 to REQ-18.
**Scope.** The Codes page of the prototype on real data: column, units, values and co-recorded codes for each term; a queue ordered by risk; keyboard, undo, notes and bulk accept for exact names. Reviewers' decisions survive `--remap` and an extract that lacks their codes, codes the model never judged are asked again, and remembered concepts are candidates only. A dictionary CSV can be attached to a project here, and S5 adds the full import. Where there is no dictionary, a reviewer types what a column or code means once and it is shown wherever that code appears.

**Accept when**
- A reviewer decides 60 codes on a 3,000-code project without the page returning to the top, and each decision is confirmed within 200 ms on the reference machine.
- The queue puts every item of a labelled set of negated, ambiguous and unit-conflict terms ahead of exact names. The miss rate is measured and published.
- A command reports accuracy against a double-reviewed list, and gives the figures that V3 counted by hand.
- After a model outage, the next run asks only about the codes the model never judged.
- A code decided by a person, absent from one extract and back in the next, returns with its concept, note, reviewer and date.
- No reviewer's decision is lost by `--remap`, and none crosses to another project without its owner's consent.
- Keyboard-only use and axe-core both pass.

### S4b. Harder codes, scale and exchange

**Closes.** `MAP-6`, `MAP-9` to `MAP-12`. **Requirements** REQ-19, REQ-20, REQ-30 (codes).
**Scope.** Several concepts per code; "no suitable concept", kept with the reviewer's reason and exported, since local custom concepts are not supported; a site abbreviation list; results saved after each batch; kept decisions checked against the current vocabulary; Usagi and `source_to_concept_map` export.
**Accept when** the Usagi file opens in Usagi with statuses and comments intact; a mapping run killed halfway resumes without repeating answered codes; and a concept that a vocabulary update retired returns to the queue.

**Measure.** Time per decision and later reversals, against the V3 baseline.

---

## S5. Start a project in the browser, with its dictionary. Size L. After V2

**User problem.** A data owner cannot begin without a shell on the server. In our test project, a missing vocabulary file was reported only after a reviewer had approved the privacy text.
**Closes.** `UX-1`, `UX-2`, `MAP-1`. **Decision** A8. **Requirements** REQ-1, REQ-2, REQ-6 to REQ-8. **Findings touched** `OPS-5`. **Register entries** `KI-135` if a vocabulary link can be pasted into a form.

**Scope.** Create a project; upload CSV files or connect a database; check vocabulary, model, database and disk before anything runs; import a dictionary and match it; browse the profile; ask the data owner questions and use the answers; upload the next extract to the same project, with S2's checks.
**Not in scope.** Excel source data, FHIR, scheduled refresh.
**Privacy and security.** Uploads are a new way in: size limits, storage outside the web root, no execution, a stated retention. Database passwords are stored apart from the project and never shown again.

**Accept when** a person who has never used the server goes from ten CSV files and a dictionary to "design being drafted" in the browser; each missing prerequisite, a database that is not UTF-8 included, is reported before any long step; a dictionary code label appears beside its code in the design and the code list; and the same person uploads a second extract with one file missing and reads which one.
**Risk.** Server access is also a control over patient data today. Uploading becomes a permission of its own, and a site can turn it off.

---

## S6. Review the design one table at a time. Size L. Completes the MVP

**User problem.** The design is one long read-only page, and any correction means editing YAML on the server. Without a working model there is no page at all.
**Closes.** `UX-3`, `AI-1`, `ETL-6` to `ETL-8`, `ETL-11` (keys that nearly match), `ETL-15`, `ETL-17`. **Decisions** A3, A14. **Requirements** REQ-11 to REQ-14, REQ-31. **Register entries** `KI-029`, before a source with providers or care sites.

**Scope.** A page per CDM table, started by the model or by hand from the same form, with column suggestions from rules; edits with the same validation as the file, before and after on the data, unused columns, comments on a field or rule, and approval per table. The YAML stays downloadable and editable for what the page does not cover. Five data rules come with it, each a visible choice on the table it concerns: "Maps to value" is filled or its loss counted (`ETL-7`); a marker such as −99 is set to empty and `<5` keeps its sign (`ETL-8`); keys that differ only by case or leading zeros are counted apart from unknown ones (`ETL-11`); a worked-out observation period ends at death or the extract date and never starts before birth (`ETL-15`); and people whose skipped row held a value the kept one lacks are counted (`ETL-17`).
**Accept when** with no model configured, a lead builds `person`, `visit_occurrence` and one event table for the demo source in the browser and it loads; a lead corrects a date rule and re-approves only that table; every unused column has a decision before approval; a comment stays with its field through later versions; an edit in the browser and the same edit in YAML give identical SQL; and each of the five findings' own "accept when" in [findings.md](findings.md) passes on a fixture.
**Risk.** This is the largest slice, and a site with someone who writes YAML needs it least. V2 may show that forms for three or four tables are enough.

---

## S7. Invite people to one project. Size M

**User problem.** Anyone with an account sees every project, so a partner who should read one study's mappings sees all the others.
**Dependencies.** S1's rule on common values. S3, if partners are to read releases.
**Compatibility.** `users.json` gains fields. Existing accounts keep access to the existing projects until the owner removes it, and the upgrade note says so.
**Closes.** `ACC-1`, `ACC-2`, `AUD-1`, `OPS-1`, `PRIV-5`, and `KI-139` and `KI-140` (details withheld). **Decision** A4. **Requirements** REQ-3 to REQ-5.
**Accept when** the generated route test passes for every role, with and without the source-value switch, on a project the person belongs to and one they do not; a collaborator without the switch receives no source value that is not common, by the S1 rule; removing someone takes effect on their next request; opening source values is logged with the person's name; an administrator adds, disables and resets an account without a shell; a changed approval record is flagged; and deleting a project lists what goes, asks for its name, and leaves nothing that a search of files, schemas and mapping memory finds.
**Risk.** `KI-139` has its own due date, which the owner has and which may come before S7.

---

## S8. Later, each on a real request

Any slice may pick up the P2 findings it touches (`UX-4`, `UX-5`, `PRIV-6`, `OPS-2` to `OPS-4`) and the P3 `ETL-18`. The rest of `OPS-2`, tagged releases and locked versions, is due before the first site that is not the owner's.

Requirement REQ-21. Registering in ATLAS from the application, and ATLAS 3 with WebAPI 3. Achilles as a fixed part of every release, after a trial on a real-sized CDM. One versioned vocabulary shared by several projects. Usagi import. A second reviewer. Release comparison. CDM v5.5. White Rabbit scan import. Database sources beyond those tested.

---

## What this roadmap leaves out on purpose

More work on unattended repair. Under A2 the repair agent's output becomes a proposal that a person reads, so further hardening buys little. The 105 commits since the last audit's baseline (`ec070d6`, 2026-11-24) added about 27,300 lines, most of them tests. The largest addition to the application was to `quality/repair.py` (1,301 lines), followed by the model client (838), the mapping memory (789) and design validation (599). That work made the engine safer. None of it closed the gaps that S3 to S7 address.
