# Product requirements

Status: **proposed**, 2026-12-23, revised 2026-12-29, for the owner's decision. Slices S1 and S2 of the [roadmap](roadmap.md) are approved and S1 (`REQ-9`) is built. Nothing else here is approved or built unless it says so. Finding IDs (`PRIV-1`, `MAP-1`) are defined in [findings.md](findings.md); slices (`S1`) in [roadmap.md](roadmap.md).

## 1. Purpose

Auto-OMOP helps one institution turn its own patient-level data into an OMOP CDM that researchers can rely on. It drafts the conversion, shows people the evidence behind each choice, runs what they approve, and accounts for every source row.

The hard part of an OMOP conversion is a few hundred to a few thousand decisions about meaning. Is `visit_date` the visit or the data entry? Does `PTB` mean pulmonary tuberculosis or preterm birth? What happens to 2,119 lab results whose patient is not in the register? Each decision needs evidence, someone entitled to make it, and a visible effect on the data. In the usual OHDSI toolchain the evidence, the decision, the code and the check sit in separate files.

## 2. Who uses it, and what they come to do

| Person | Knows | Comes to | Must not be asked to |
|---|---|---|---|
| **Data owner** (programme data manager) | The source, its history, its odd codes | Provide data and dictionary, answer questions about it, decide who sees what, release | Know OMOP, read SQL or YAML |
| **OMOP lead** (ETL designer) | The CDM and its conventions | Check and correct the design, decide what happens to rows that do not fit, run builds | Write the ETL by hand |
| **Terminology reviewer** (clinician, pharmacist, lab scientist) | What local terms mean | Decide codes quickly, with context, and say when none fits | Administer anything, or decide about table structure |
| **Collaborator at another institution** | Similar data elsewhere | Read or comment on the design and mappings they were invited to | See source values or other projects |
| **Researcher** | The study question | Find out whether the CDM suits a study, then use it in ATLAS, R or SQL | Trust a green badge |
| **Server administrator** | The institution's servers | Install, back up, restore, upgrade | Take part in conversion work |

One person often holds several of these roles, especially at small sites. The product must work for two people and must not pretend that they are five.

Nobody in this table has been interviewed for this document. They come from the owner's brief and from published accounts of conversions. Section 12 says how to check them.

## 3. Value proposition

> For an institution with its own data, one server and few OMOP specialists, Auto-OMOP is the place where a conversion is drafted, decided and explained. The approved design is what runs, and every source row ends as loaded, merged or excluded for a reason someone accepted.

What it should not claim: to be the first integrated OMOP tool, the first with AI mapping, automatic, or faster. OHDSI's Data2Evidence already integrates scanning, field mapping, concept mapping, quality checks and ATLAS 3. No study found compares any integrated tool with the manual route.

What is left to be good at, from reading Data2Evidence's source at commit `384217e` and, on 2026-12-29, running its scan, its mapping pages and its mapping code on invented files (its images could not be downloaded here, so the installed product was not run):

| Job | Data2Evidence today | Auto-OMOP today |
|---|---|---|
| Run a field mapping | Yes: column links from one source table at a time, with a function per column, type casts and constants, combined with `UNION ALL`. We found no joins, generated IDs or visit linking in the mapping step; those need hand-written SQL, Python or R steps. In our run a text patient ID, a birth date of `1990` or a date as `02/04/2024` stopped the whole table. The mapping step is marked experimental | Yes: joins, stable person and visit IDs, visits, eras, date repair and routing by domain, from one reviewed specification |
| AI proposals for codes | A separate OHDSI agent (trexsql, November 2026): five model votes, human review when they disagree, a local model option | One model answer with a confidence score |
| AI draft of the structure | One request with table and column names only | Uses profile, frequencies and conventions, and validates the answer |
| Concept suggestions with approval and flags | Yes, several people | Yes, one shared list |
| Checks before load | None found in the mapping step | Many (see findings.md, section 4) |
| Use of a data dictionary | None found | None (`MAP-1`) |
| Cohorts and analysis | ATLAS 3, notebooks, network studies | None. Hand over to ATLAS |

## 4. Principles

1. **A decision has evidence, an owner and an effect.** The product shows all three together.
2. **Released means approved.** Nothing that a person has not approved is presented as ready for research.
3. **Every row is accounted for.** Loaded, merged, split or excluded, with counts that add up and a reason for each difference.
4. **The model proposes. Code checks. People decide what the code cannot know.**
5. **Patient data stays at the institution.** What the model sees is limited by rules in code, counted in people and not in rows.
6. **Leave with everything.** Design, mappings, SQL and reasons export in formats other tools read.

## 5. Main workflow

| Step | Who | What they do | What the product does | Done when |
|---|---|---|---|---|
| 1. Start | Data owner | Creates a project, uploads files or connects a database, adds a dictionary | Checks vocabulary, model, database and files before any long work starts | Every check passes, or says what to do |
| 2. Understand | Data owner | Confirms identifiers; answers questions such as "is 999 missing or real?" | Profiles the source, reads the dictionary, lists what it cannot infer | No question that blocks design is open |
| 3. Design | OMOP lead | Reviews one CDM table at a time, edits rules, decides on unused columns and rejected rows | Drafts the design, tests it on the data, shows the row effect of each rule | Every table approved |
| 4. Codes | Terminology reviewer | Decides codes in order of risk, then volume | Shows dictionary text, units, values and alternatives for each code | No code that needs a person is undecided, or the rest is accepted as concept 0 |
| 5. Candidate | OMOP lead | Builds and reads the row account and checks | Loads into a separate candidate. Fixes it proposes come back to step 3 or 4 | No blocking failure and no unexplained row |
| 6. Release | Data owner | Releases the candidate with its known limits | Makes that exact version the one researchers use, and keeps the previous one | Released, with who, when and what |
| 7. Change | Anyone | New data, new vocabulary or a corrected mapping | Shows what is new, gone or different since the last release, keeps earlier decisions, and asks again only about what changed | A new release |

## 6. Functional requirements

"MVP" marks what the first usable product needs. "Kept" means it works today and must keep working.

### Projects and access

| ID | Requirement | MVP |
|---|---|---|
| REQ-1 | Create a project, add source files or a database connection, and change settings from the browser | Yes |
| REQ-2 | Check vocabulary, database, model server and disk before the first run, and name the fix for each problem | Yes |
| REQ-3 | Each project has an owner and members. A person who is not a member cannot learn that it exists | After MVP (S7); one installation per group until then |
| REQ-4 | A role per project (run and release, approve, or read), plus one switch for seeing source values | After MVP (S7); today's three roles stand in |
| REQ-5 | Delete a project completely: files, schemas and shared memory, with a record that it was done | After MVP |

### Source and dictionary

| ID | Requirement | MVP |
|---|---|---|
| REQ-6 | Import a data dictionary (CSV, Excel, REDCap) and match it to tables and columns, showing what did not match | Yes |
| REQ-7 | Show the profile in the browser: tables, grain, keys, values, identifiers withheld | Yes |
| REQ-8 | Ask the data owner specific questions, and carry the answers into design and code proposals | Yes |
| REQ-9 | Count people, not rows, when deciding whether a value may be shown to the model or a restricted viewer | Yes, first |

### Design

| ID | Requirement | MVP |
|---|---|---|
| REQ-10 | Draft a design that validates against the source and the CDM before anyone reviews it | Kept |
| REQ-11 | Review and approve one CDM table at a time. A change asks again only for the tables it affects | Yes |
| REQ-12 | Edit rules in the browser, with the same validation as the file | Yes for field source, constants, filters and value maps; the YAML stays available for the rest |
| REQ-13 | List source columns that nothing reads, and record why. Comment on a field, rule or table | Yes |
| REQ-14 | Show how many rows each rule excludes, defaults or moves before the design is approved | Yes |
| REQ-31 | Start and finish a design without a model, in the same form the model fills | Yes |

### Codes

| ID | Requirement | MVP |
|---|---|---|
| REQ-15 | Show, with each code: column, dictionary text, units, value range, co-recorded codes and record count | Yes |
| REQ-16 | Order the queue by risk, then by records. Risk covers negation, ambiguity, unit conflict, granularity loss and near ties | Yes |
| REQ-17 | Changing the concept replaces the evidence. The old proposal and its score stay in the history only | Yes |
| REQ-18 | Accept exact names in bulk, use the keyboard, undo, and move on without losing the place | Yes |
| REQ-19 | One code to several concepts, "Maps to value" and unit mappings | Yes for several concepts and values |
| REQ-20 | Import and export the Usagi save file and `source_to_concept_map` | Export yes; import after MVP |
| REQ-21 | Optional second reviewer and a list of disagreements | After MVP |

### Build, checks and release

| ID | Requirement | MVP |
|---|---|---|
| REQ-22 | Build a candidate apart from the released CDM | Yes |
| REQ-23 | A repair the model makes is a proposal. It may be tried in a candidate; it cannot be released until a person approves it | Yes |
| REQ-24 | Release only a version whose design and codes a person approved, or whose unreviewed part a person accepted by name | Yes |
| REQ-25 | A row account for every mapping: rows read = used + merged + excluded, by reason, with the row keys for each excluded group. Rows that nothing uses are listed per table | Yes |
| REQ-26 | OMOP convention checks before load where possible (findings.md, section 4) | Kept, extended |
| REQ-27 | Keep earlier releases and compare two of them | Compare after MVP |
| REQ-32 | Compare each extract with the last accepted build before the CDM changes: missing or empty tables, people gone (by key), rows gone, unknown codes, changed inputs. A large loss needs a person's acceptance | Yes |

### Use

| ID | Requirement | MVP |
|---|---|---|
| REQ-28 | A release page a researcher can read: what is in it, what was excluded, which codes nobody reviewed, known limits | Yes |
| REQ-29 | Tested commands that make a release readable in a named ATLAS and WebAPI version, with a check that they worked | Yes, for 2.15; registration from the application after MVP |
| REQ-30 | Export design, codes, SQL and documentation | Kept, extended |

## 7. Rules the product enforces

These come from the CDM documentation, THEMIS and DataQualityDashboard. findings.md, section 4 says which ones hold today.

- The domain of the standard concept decides the table. A condition, drug, procedure or measurement concept does not go to `observation`.
- Standard concept fields hold a valid standard concept or 0. An unmapped record is kept with its source value.
- A negative finding is never loaded as the positive condition.
- One code with several "Maps to" targets makes several rows.
- One row per person. No events outside a known person.
- An extract is the whole population unless the project says otherwise, and a record ID once released never names another record.
- Eras are derived, never loaded from source.
- Observation periods do not overlap, and the release page says how they were inferred.
- Units are not converted silently. If a rule converts, the source value and unit remain.
- `cdm_source` names the design version and the vocabulary version of the release.

## 8. Approval rules

| Object | Approved by | An approval covers | What cancels it |
|---|---|---|---|
| What the model sees | Data owner | The exact text, the server it goes to and the privacy settings | A change to any of the three |
| Design | OMOP lead | One CDM table at a version, with settings that change its result | A change to that table's rules, its inputs or those settings |
| Codes | Terminology reviewer | One decision, or a named batch such as "exact names" | A different concept, a changed source meaning, or a vocabulary update that changes the concept |
| Release | Data owner | One candidate, with its exclusions and unreviewed codes | Nothing. A release is a record; a newer one replaces it. One found to be wrong is marked "withdrawn", with the reason |

A concept the model proposed is "proposed", whatever its confidence. Only a person's decision is "approved". One person may hold every role, and the release then says that one person did so. A site can require a second person for release.

## 9. Errors and recovery

- Every failure says what happened, whether anything changed, and what to do next. Tracebacks go to the log.
- A failed or stopped build never changes the released CDM.
- A stage that used a fallback says so where its result is used. "Done" means the work was done.
- A damaged project does not break the pages of others.
- Work already paid for (model answers, decisions) survives a restart.

## 10. Non-functional requirements

| Area | Requirement |
|---|---|
| Location | Runs on one Linux server at the institution. No patient data, small cell or identifier leaves it. Works without internet once installed and given a vocabulary |
| Scale | Measured, not assumed. Current measurements are in findings.md, section 6 |
| Response | A reviewer's decision takes effect in the list within 200 ms on a project with 5,000 codes. Today a decision reloads the page in 2.2 to 2.9 s at 3,019 codes |
| Accessibility | WCAG 2.2 AA for the workflows in section 5, checked automatically and by keyboard. No page today is worse than two rule types; keep it that way |
| Security | Current controls kept (findings.md, section 5). Every new route is covered by a generated role and project test |
| Compatibility | Existing projects open unchanged. Any format change has a migration and a way back |
| Compliance | None claimed. What needs legal or institutional confirmation is listed in findings.md |

## 11. Data ownership and lifecycle

The institution owns everything. The project owner decides on sharing, release and deletion. Raw copies, prompts, candidates and releases each have a stated retention, set per project. When a patient withdraws, the page lists which kept releases and backups still hold them. Mapping decisions are shared with other projects only if the owner agrees; the default is not to share. A CDM backup still holds source patient IDs and full birth dates, so the product must not offer it as an anonymised export.

Dependencies: PostgreSQL 16; an Athena download that each institution obtains under its own licences; a model server at the site; optionally R and Java for DataQualityDashboard and Achilles; optionally ATLAS and WebAPI.

## 12. Success measures and validation

### Measures

No target is set until a baseline exists. The second column says how to get one.

| Measure | Baseline | Why it matters |
|---|---|---|
| Expert hours from first upload to release, by role | Time the first two real conversions; ask partners for the hours of their last one | The cost users feel. Published figures are elapsed days (EHDEN: median 358 overall; the step medians were 115 for vocabulary mapping and 98 for quality assessment) |
| Share of records whose concept is wrong, on a double-reviewed sample | Two reviewers decide 200 codes blind, weighted by records | The harm the product must avoid |
| Reviewer decisions per hour, and share of accepted proposals later reversed | Log both from the first use of the new code list | Speed without accuracy is over-acceptance |
| Source rows unexplained in the row account | Count today on the demo and the first real source | Must reach 0; it is a property, not an ambition |
| People and code decisions lost between two extracts without a word | Up to all 1,500 people, and one decision of one, in our tests | Must reach 0. It is a property of the second extract, which is where a kept record of decisions pays off |
| Times a user had to use the server or ask for help | Observe the first three projects | Whether the browser product is complete |
| Blocking quality failures found after release | From the first release on | Whether checks run early enough |

### The assumptions most likely to be wrong

| # | Assumption | If wrong | Cheapest test |
|---|---|---|---|
| H1 | A small team cannot already do this with Data2Evidence | The product competes with a larger, funded one | Take one source to a checked CDM in both, twice. Log hours, manual steps and wrong rows. About a week for one person. The rule for reading the result is in [roadmap.md](roadmap.md#v-test-the-assumptions-that-could-stop-the-work), part V |
| H2 | Tooling is a real constraint, beside staff time, data access and governance | Better software changes little | Six to eight interviews with people who finished or abandoned a conversion |
| H3 | Reviewers with context decide faster and as correctly | The code list redesign is cosmetic | Same 60 codes, half with context and half without, blind re-review. On paper, with V3, before the page is built |
| H4 | A model small enough for the site's server gives useful proposals | The AI layer costs more than it saves | Run the mapping benchmark on the site's model and terms; compare with string search alone |
| H5 | Sites have a usable dictionary | Dictionary-first intake helps few | Ask for it in the first interview; count columns covered |
| H6 | Sites accept a release decision by a named person | Governance needs differ | Show the release page to two data owners |
| H7 | Sites refresh their CDM from new extracts | Work on the second extract can shrink to a warning | Ask in the interviews how often, and whether they send everything or only what is new |

### Validation plan

**Interviews** (six to eight people: two data owners, two OMOP leads, two terminology reviewers, one or two researchers; at least two from sites outside the owner's own).

1. Tell me about the last dataset you converted, or tried to. Where did the time go?
2. Show me what you use to decide what a local code means. Who do you ask?
3. Tell me about a mapping that turned out to be wrong. How was it found?
4. When did you decide that a CDM was ready to use? Who agreed? What happened when the next extract came?
5. What may leave your institution: column names, codes, counts, nothing?
6. What would you have to see before you trusted a proposal you did not make?

**Tasks on the prototype** (45 minutes, think aloud, no help):

1. Say what this project is waiting for and who must act.
2. Decide the first five codes. *Observe: do they open the dictionary line, and do they refuse the reversed tuberculosis code?*
3. The household number is not used. Is that all right? Record your answer.
4. The AI wants to change a date rule. What would change? Accept or refuse.
5. You are a researcher. Can you use release 3 for a haemoglobin study?
6. A new extract was refused. Say why, and what you would do.

Record completion, wrong decisions, time to first correct decision, and what they expected to see. The direction is supported if at least five of six people complete tasks 1, 2 and 4 without help and nobody accepts the reversed code. It is weakened if people accept proposals without reading the evidence.

The prototype has been checked by its author in a browser. **It has not been tested with users.**

## 13. Minimum product and exclusions

**MVP:** one institution, one server, one source per project, CSV files or a PostgreSQL connection, CDM v5.4 on PostgreSQL. A data owner, an OMOP lead and a terminology reviewer take a source from upload to a released CDM in the browser, then do it again with the next extract. A researcher can read what each release contains and open it in the institution's ATLAS.

**Not in the MVP, and why:**

| Excluded | Reason |
|---|---|
| Hosting patient data for other institutions | Contradicts keeping data on site; adds legal and operational duties that nobody has agreed to |
| Running ATLAS, or registering a CDM in it from the application | The institution runs ATLAS. The MVP gives it tested commands (REQ-29). Achilles results, which the reports need, come from the optional R image |
| Members per project | One installation per group until S7 |
| Building cohorts or rebuilding ATLAS | OHDSI maintains it. Hand over instead |
| CDM v5.5 as target | OHDSI advises new conversions to use it. We tested v5.4 with DataQualityDashboard, Achilles and ATLAS 2.15, and 5.5 only adds to it. Decide again when S4 starts, because 5.5 has fields for who mapped a code and how |
| Databases other than PostgreSQL as target | No user asked, and it multiplies testing |
| Local custom concepts (IDs above 2 billion) | A code with no standard concept keeps its source value and the reviewer's reason. Add them if the V3 list has many such codes |
| Free-text extraction with a model | Different privacy and accuracy risks |
| FHIR and OpenMRS intake | HL7 and OpenMRS projects already exist |
| Live co-editing | Decisions are made one at a time. Clear ownership and history are enough |
| Unattended AI approval | Published accuracy ranges from about 5% to over 90% by domain and language |
| Sharing data between institutions | Out of scope by the owner's earlier decision |

## 14. The owner's requirements, one by one

Numbers are those of the [audit of 2026-12-08](https://github.com/Alvin-Nahabwe/automated-omop-etl/blob/51dfa98fc257b484e87668405ec910ad8e7347ee/docs/audit/2026-12-08-phase1-audit.md), which took them from the owner's recording. They are unrelated to the `REQ` numbers above.

| Asked for | Answer | Where |
|---|---|---|
| R1 One application from source to ATLAS | **Yes, in two applications.** From source to a released CDM here, then tested commands to open it in the institution's ATLAS | S3, S5, S6 |
| R2 Upload data in the browser | Yes | S5 |
| R3 Ask for configuration at the step that needs it | Yes | S5 |
| R4 Show each stage's output for approval | Yes, with approval per table and per code | S3, S4, S6 |
| R5 Projects with history and a way back | Yes | S3 |
| R6 Invite people to view or contribute | Yes. **Declined:** an invitation to see only ATLAS, because an ATLAS account also opens single patients' timelines. A release page without source values does that job | S7 |
| R7 Private and public projects | Private yes. **Declined:** public projects that hold patient data. A design and mappings can be exported and published as files | S7; decision 6 in README.md |
| R8 Mapping and design quality come first; comment on them | Yes | S4, S6 |
| R9 Upload a data dictionary | Yes. A CSV in S4, the full import in S5 | S4, S5 |
| R10 Convention check before the quality step, as an error | **Differently.** A record whose concept belongs to another event table is moved there, which fixes the example given. Records already in `observation` are not moved out, and no check reports them (`ETL-16`). The built-in checks report the other mismatches after loading. S3 shows both before release | Today; S3 |
| R11 Achilles and shared cohorts in ATLAS | Achilles runs today through the optional R image, and its results opened in ATLAS 2.15 in our test. Cohorts are built and kept in ATLAS | Today; S3 |
| R12 Separate schemas, one shared vocabulary | Separate schemas are possible today. A shared, versioned vocabulary comes later | S8 |
| R13 Network studies | Served by producing a standard CDM | n/a |
| R14 Site chooses its database | **Declined for the target**, which stays PostgreSQL. Sources can be other databases | Section 13 |
