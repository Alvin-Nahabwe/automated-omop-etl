# Roadmap

Status: **proposed**, 2026-12-23. No slice is approved. Each one delivers something a person can use and stops for review. Decisions `A1` to `A13` are in [architecture.md](architecture.md), findings in [findings.md](findings.md), requirements `REQ-1` to `REQ-30` in [prd.md](prd.md).

## Order and reasons

| Order | Slice | Size | After it, a person can |
|---|---|---|---|
| 1 | S1 Counts people | S to M | Approve what the model sees, knowing each value belongs to several people |
| 2 | S2 A result you can believe | M to L | Believe the result page |
| 3 | S3 Candidate and release | L | Rebuild without touching the data in use, and go back |
| 4 | S4 Codes in context | M to L | Decide codes with the evidence in view |
| 5 | S5 Start in the browser, with a dictionary | L | Begin without a shell |
| 6 | S6 Design one table at a time | L | Correct and approve the design in the browser. **MVP complete** |
| 7 | S7 Members | M | Invite someone to one project |
| 8 | S8 Later | | |
| Beside 1 to 4 | V Validation | | Decide whether to go on |

- **S1 and S2 come first whatever V shows.** They protect patients and stop a wrong result from looking right, and both are worth having even if the engine ends up inside another tool.
- **V1, the comparison with Data2Evidence, is read before S3 starts.** It is about a week of one person's work and can run while S1 and S2 are built. If the answer is to contribute there, a release mechanism and a new code page may be wasted. One exception: if researchers already read a CDM that this tool rebuilds, do S3 anyway, because the next failed build empties it.
- **V3, the mapping benchmark, finishes before S4**, which is measured against it. **V2, the interviews, finishes before S5.**
- **S4 comes before the browser work** because published evidence names vocabulary mapping as the longest step, and today's page let a wrong concept through with the old concept's evidence beside it.
- **S7 can move earlier, but not later than the first outside user.** Until it is done, use one installation per group. Today's roles stand in for the ones in the PRD: an operator does the data owner's work and runs builds, a reviewer approves, and a viewer reads without source values.

Sizes are relative. They are the author's judgement from reading the code and not a schedule.

**The strongest objection to this order** is that S1 to S3 pass before the browser gets better, and the browser is what the owner asked for. S1 is small, S2 changes every page that shows a result, and going faster to a nicer interface would put a friendlier front on results that cannot yet be trusted. If interviews show that nobody will try the tool without S5, S4 and S5 can swap.

---

## V. Test the assumptions that could stop the work

**Outcome.** The owner decides on S3 to S7 with evidence.
**Not included.** Product code.

| Part | What is done | Who | Decides |
|---|---|---|---|
| V1, before S3 | Convert one synthetic or public source to a checked CDM in Data2Evidence and in Auto-OMOP. Log hours, manual steps, wrong rows and hardware | One person with a Docker host | H1 |
| V2, before S5 | Six to eight interviews and the prototype tasks in prd.md, section 12 | Owner arranges; needs consent | H2, H3, H5, H6 |
| V3, before S4 | Mapping benchmark: 200 codes from a real local list, two reviewers, the site's model against string search alone | Two reviewers | H4. Closes `MAP-5` with the reporting command built in S4 |

**Go** if Data2Evidence needs hand-written code for visits, IDs or joins on that source, or does not run on the site's hardware, *and* interviews name reviewing or accounting for data as a real burden.
**Change** if it does the structural work well: contribute the compiler, row account or review page there.
**Stop** S5 onwards if interviews show that staff time and data access are the limit and tooling is not.

---

## S1. What the model and viewers see is counted in people. Size S to M

**User problem.** A data owner approves the text that goes to the model, trusting that a listed value belongs to at least five people. It may belong to one.
**Closes.** `PRIV-1`, `PRIV-2`, `PRIV-3`, and the counting half of `PRIV-7`. **Decision** A6. **Requirement** REQ-9.

*Source value* here means anything copied from source rows, including local codes and terms, and constants in filters and value maps. *Common* means held by at least five different people.

**Scope**
1. Before profiling, the owner confirms the person key and which tables link to it. The tool proposes both from column statistics, and warns when a key looks like a card number: several per person elsewhere in the data, or many people with one row each in a table of repeated events.
2. Only common source values can reach a prompt, a viewer page or a shareable report. That includes the repair agent's counting tool, which counts records today.
3. Tables with no link to a person withhold values until the owner says they do not describe people.
4. No exact birth date is listed. Lowest and highest dates and numbers stay coarsened, as now. Values that look like a person's name or a long ID number are withheld, with a visible reason and an override.
5. Viewers see which columns are withheld and whether the privacy text is approved, and no longer see the text itself. On the Codes, Design and Activity pages, a source value that is not common reads "withheld", and small counts read "fewer than 5".
6. The approval names the model server's address and lapses if the address changes.

**Not in scope.** Per-project members, retention of prompts, noise added to counts.

**Touches.** Profiler, privacy rules and review, code mapper, mapping memory, the repair agent's counting tool, shareable report, and the Privacy, Codes, Design and Activity pages. The privacy digest changes, which is on the expensive-to-reverse list: run `what-if-oracle` before building.
**Compatibility.** Existing approvals are asked for once more, with the reason. `min_cell_count` keeps its name and now means people; the upgrade note says so.

**Accept when**
- On a visit-level table where one person has twelve rows, no name, ID number, exact birth date or diagnosis held by fewer than five people appears in any saved prompt (profile, design, mapping and repair), viewer page or shareable report.
- The demo still completes, and the text lists every value it listed before that belongs to five or more people.
- No response to a viewer on that project contains a source value that is not common, or any of the privacy text.
- With a card number chosen as the person key on a fixture where patients hold several cards, the tool warns before the owner confirms.
- Changing the model server's address stops the next run until someone approves.
- The owner can see how many values each rule withheld.

**Verify.** Fixture tests over the captured request bodies, a browser check in each role, the full suite, the demo, and an independent Opus review.
**Risk.** Withholding more may weaken designs. Compare the design and mapping results on the demo before and after, and report the difference.
**Done when** the README's privacy section describes the new rule and the fixture is part of the suite.

---

## S2. The result page says what happened. Size M to L

**User problem.** An OMOP lead sees "passed" and cannot tell that every diagnosis was filtered out. That the design changed after approval is only in a separate label.
**Closes.** `ETL-1`, `ETL-2` (naming and first detectors), `ETL-3`, `ETL-10`, `ETL-11` (large losses), `APP-1` (labels), `APP-2`, `MAP-2`, `DOC-1`. **Decisions** A2 (labels), A7 (counts), A13. **Requirements** REQ-17, REQ-23, REQ-25 (counts), REQ-26 (warnings).

**Scope**
1. For each mapping, the report counts the rows of its main source table before filters and joins, and says how many were used, merged into another record or excluded, by reason. Those three must add up to the rows read, or the difference shows as "unexplained". Records produced are a separate number, since one row can give several. Rows that no mapping uses are listed per table.
2. The existing limit of half now applies to that count. A mapping that loses more than half of its rows, for any reason including a filter, fails the build unless a person accepted it by name. Every loss above 5% is shown beside the verdict.
3. The verdict reads "Structural checks passed" and appears together with the approval state on the project list, overview, run list and report. After a repair changes an approved design, all four say "Design changed after approval".
4. Named warnings for: the same mapping twice, a join that multiplies rows, negative results, mixed units under one code, and a yes/no or status column loaded as a fixed diagnosis.
5. A build fails when more than 5% of person keys cover conflicting birth dates or sexes, the limit already used for visits.
6. A code that only the model decided is shown as "proposed", and every count of unreviewed codes includes it. This is worked out from the reviewer field that already exists, so stored decisions do not change.
7. Choosing another concept clears the model's reason, score and relation, and marks earlier results out of date.
8. Starting a build marks the earlier result as out of date, and a killed build never leaves "passed" on a page.
9. A run refuses schemas that belong to another project, from the browser and the command line alike.

**Not in scope.** Row-level links, a candidate schema, other new limits.
**Compatibility.** Some builds that pass today will fail. The message names the mapping and how to accept it. A schema that holds data but has no recorded owner is accepted only if this project's own log shows that it built it. Otherwise someone confirms the takeover with a command. `dq_results.json` gains fields and loses none.

**Accept when**
- The filter typo that loads 0 of 4,183 demo diagnoses fails, and says "4,183 of 4,183 rows excluded by the filter".
- A filter that keeps one diagnosis of 4,183 also fails. A filter that rightly keeps a small share of a shared table passes once someone accepts it, and the acceptance is recorded.
- Merging people by household number fails, and one re-registered patient does not.
- Each of the five cases in item 4 gives its warning on a fixture, and the clean fixture gives none.
- The demo report says that no person reviewed any of its 28 loaded codes.
- A second project with the same schema prefix is refused before it changes anything.
- On the demo, rows read equal rows used + merged + excluded for every mapping, checked by a separate query. The same holds on a fixture where one row feeds two mappings and one code gives two records.
- No page shows a bare "passed" for a CDM whose design or codes no person approved.

**Risk.** Warnings that are often wrong get ignored. Count false alarms on the demo and on one public dataset before turning each on. The limit in item 2 may stop designs that split one table by type; if that is common, ask for the acceptance at design approval.

---

## S3. Candidate and release. Size L

**User problem.** Researchers read the CDM while it is emptied and refilled. A failed build leaves it broken, and no earlier version can be brought back.
**Closes.** `ETL-4`, `ETL-5`, `APP-1` in full, `APP-3`. **Decisions** A1, A2, A7, A12. **Requirements** REQ-22 to REQ-25, REQ-27 (keeping releases), REQ-28.

**Scope.** Build in a separate schema; release by moving the tables across (A1); keep the previous release; repairs as proposals; a manifest and stored design and codes for every release; a release page; row numbers and an excluded-rows table.
**Not in scope.** Comparing two releases, approval per table (S6), a sharing export.
**Dependencies.** S2, and the result of V1. Approval stays for the whole design until S6.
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

**Risk.** Dependent views and permissions break quietly, as the swap test showed. The release step checks both.

---

## S4. Decide codes with the evidence in view. Two parts, size M each

**User problem.** A terminology reviewer sees `TB01` and a proposal, without the column, the unit or the dictionary line that would settle it.
**Dependencies.** S1 (what may be shown), S2 (evidence cleared on change), V3 (the baseline).
**Not in scope.** A second reviewer, Usagi import, live co-editing.
**Compatibility.** Current decisions and review CSVs load unchanged.

### S4a. Context and safe decisions

**Closes.** `MAP-1` (review side), `MAP-3`, `MAP-4`, `MAP-5` (the command that reports accuracy), `MAP-7`, `MAP-8`, `PRIV-4`. **Decision** A5 (first step, only if files are too slow). **Requirements** REQ-15 to REQ-18.
**Scope.** The Codes page of the prototype on real data: column, units, values and co-recorded codes for each term; a queue ordered by risk; keyboard, undo, notes and bulk accept for exact names. Reviewers' decisions survive `--remap`, codes the model never judged are asked again, and remembered concepts are candidates only, with sharing off by default. A dictionary CSV can be attached to a project here, and S5 adds the full import.

**Accept when**
- A reviewer decides 60 codes on a 3,000-code project without the page returning to the top, and each decision is confirmed within 200 ms on the reference machine.
- The queue puts every item of a labelled set of negated, ambiguous and unit-conflict terms ahead of exact names. The miss rate is measured and published.
- After a model outage, the next run asks only about the codes the model never judged.
- No reviewer's decision is lost by `--remap`, and none crosses to another project without its owner's consent.
- Keyboard-only use and axe-core both pass.

### S4b. Harder codes, scale and exchange

**Closes.** `MAP-6`, `MAP-9` to `MAP-12`. **Requirements** REQ-19, REQ-20, REQ-30 (codes).
**Scope.** Several concepts per code and "no suitable concept"; a site abbreviation list; results saved after each batch; kept decisions checked against the current vocabulary; Usagi and `source_to_concept_map` export.
**Accept when** the Usagi file opens in Usagi with statuses and comments intact; a mapping run killed halfway resumes without repeating answered codes; and a concept that a vocabulary update retired returns to the queue.

**Measure.** Time per decision and later reversals, against the V3 baseline.

---

## S5. Start a project in the browser, with its dictionary. Size L. After V2

**User problem.** A data owner cannot begin without a shell on the server. In our test project, a missing vocabulary file was reported only after a reviewer had approved the privacy text.
**Closes.** `UX-1`, `UX-2`, `MAP-1`, `ETL-9`. **Decision** A8. **Requirements** REQ-1, REQ-2, REQ-6 to REQ-8.

**Scope.** Create a project; upload CSV files or connect a database; check vocabulary, model, database and disk before anything runs; import a dictionary and match it; browse the profile; ask the data owner questions and use the answers.
**Not in scope.** Excel source data, FHIR, scheduled refresh.
**Privacy and security.** Uploads are a new way in: size limits, storage outside the web root, no execution, a stated retention. Database passwords are stored apart from the project and never shown again.

**Accept when** a person who has never used the server goes from ten CSV files and a dictionary to "design being drafted" in the browser; each missing prerequisite is reported before any long step; and a dictionary code label appears beside its code in the design and the code list.

---

## S6. Review the design one table at a time. Size L. Completes the MVP

**User problem.** The design is one long read-only page, and any correction means editing YAML on the server.
**Closes.** `UX-3`, `ETL-6` to `ETL-8`, `ETL-11` (keys that nearly match). **Decision** A3. **Requirements** REQ-11 to REQ-14.

**Scope.** A page per CDM table, edits with the same validation as the file, before and after on the data, unused columns, comments on a field or rule, and approval per table. The YAML stays downloadable and editable for what the page does not cover.
**Accept when** a lead corrects a date rule and re-approves only that table; every unused column has a decision before approval; a comment stays with its field through later versions; and an edit in the browser and the same edit in YAML give identical SQL.

---

## S7. Invite people to one project. Size M

**Closes.** `ACC-1`, `ACC-2`, `AUD-1`, `OPS-1`, `PRIV-5`. **Decision** A4. **Requirements** REQ-3 to REQ-5.
**Accept when** the generated route test passes for every role, with and without the source-value switch, on a project the person belongs to and one they do not; a collaborator without the switch receives no source value that is not common, by the S1 rule; removing someone takes effect on their next request; and opening source values is logged with the person's name.

---

## S8. Later, each on a real request

Any slice may pick up the P2 findings it touches (`ETL-12`, `UX-4`, `UX-5`, `PRIV-6`, `PRIV-8`, `OPS-2` to `OPS-4`). `OPS-2`, a tested restore and tagged releases, is due before the first site that is not the owner's.

Closes `ATL-1`; requirements REQ-21 and REQ-29. ATLAS registration for one named version pair (A9), with Achilles results produced for each release. The optional R image already produces them on the demo in CI; try it on a real-sized CDM first. One versioned vocabulary shared by several projects. Usagi import. A second reviewer. Release comparison. CDM v5.5. White Rabbit scan import. Database sources beyond those tested.

---

## What this roadmap leaves out on purpose

More work on unattended repair. Under A2 the repair agent's output becomes a proposal that a person reads, so further hardening buys little. The 105 commits since the last audit's baseline (`ec070d6`, 2026-11-24) added about 27,300 lines, most of them tests. The largest addition to the application was to `quality/repair.py` (1,301 lines), followed by the model client (838), the mapping memory (789) and design validation (599). That work made the engine safer. None of it closed the gaps that S3 to S7 address.
