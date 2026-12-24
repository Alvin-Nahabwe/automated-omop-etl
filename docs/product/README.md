# Auto-OMOP product review: decision gate

2026-12-23, at commit `51dfa98`. **Waiting for the owner's decisions in [section 7](#7-decisions-for-the-owner).** No application code has changed.

| Document | What it holds |
|---|---|
| This page | Assessment, direction, decisions, current state |
| [findings.md](findings.md) | Findings by priority, coverage register, OMOP rules, measurements |
| [prd.md](prd.md) | Users, requirements, approval rules, measures, validation plan, MVP and exclusions |
| [target-experience.md](target-experience.md) | Pages, journeys, states, roles, wording |
| [prototype.html](prototype.html) | Clickable version with invented data. Download and open it |
| [architecture.md](architecture.md) | Thirteen proposed decisions with alternatives and migration |
| [roadmap.md](roadmap.md) | Slices with acceptance criteria |

## 1. Assessment

**The engine is worth building on. The product around it does not exist yet, and its verdict cannot be trusted.**

The conversion engine did well against answers worked out by hand. All 2,195 tests that ran passed. A reviewed design compiles to the SQL that runs, dates and identities are handled strictly, and invented concepts cannot load.

Three things stand between that and a tool an institution can use:

1. **"PASSED" can be wrong.** One mistyped word in a filter dropped all 4,183 diagnoses from the demo, and the build still passed (`ETL-1`). Nineteen builds with planted errors all passed. A design that the AI changed after approval is shown as passed (`APP-1`), and so are codes that only the AI approved (`APP-2`).
2. **The privacy rule counts rows where it should count people.** Synthetic patients' names and birth dates got into the text prepared for the model, because each of those patients had several visits (`PRIV-1`).
3. **People cannot do the work in the application.** Creating a project, adding data, supplying a dictionary, correcting the design and inviting someone to one project all need the server or cannot be done at all.

The recent work went elsewhere. Since the last audit's baseline, the largest addition to the application was to the automatic repair agent. This review recommends turning its fixes into proposals that a person accepts.

## 2. What Auto-OMOP should be

**A workspace where one institution turns its own data into an OMOP CDM, with the evidence behind each decision, a named person who made it, and an account of every source row.**

The first version was written from the owner's brief before this repository's README, documents or source were read. The reasoning:

- **The core problem is deciding meaning.** Published evidence agrees on where the time goes. Among 21 EHDEN partners, a conversion took a median of 358 days. The longest steps were vocabulary mapping (median 115 days) and quality assessment (98), ahead of designing the ETL (65) and writing it (64). Eleven of the 21 named vocabulary mapping among the hardest steps, more than any other. Many of the slowest partners at each step were held up by the availability of the right people and by access to data ([Voss et al., JAMIA 2023](https://doi.org/10.1093/jamia/ocad214), read through PubMed).
- **Some of the difficulty belongs to the data.** Local codes, missing dictionaries and contradictory records need someone who knows the source. Software can show them the right evidence and remember the answer.
- **The rest comes from the tools.** Evidence, decision, code and check sit in different programs, so nobody can see what a decision did to the data.
- **AI helps with drafts.** In published studies its accuracy on code mapping ran from about 5% to over 90%, depending on the domain and language. Lettuce, which uses local models, mapped 87% of one hospital's drug list and 5% of Finnish-derived measurements ([JMIR Med Inform 2026](https://doi.org/10.2196/94801), read through PubMed). Experienced people disagree with each other as well. So a person decides, and the product records who.

**First users.** Data managers and clinical reviewers at an institution with its own server, few OMOP specialists and mostly local codes. The JCRC in Uganda reported such a case: 168 tables, all terms local, and over 100 person-hours of joint mapping ([Frontiers in Digital Health 2026](https://doi.org/10.3389/fdgth.2026.1907568), read through PubMed).

## 3. Alternatives, and why this one

| Option | For | Against |
|---|---|---|
| Usual OHDSI tools (White Rabbit, Rabbit-in-a-Hat, Usagi, hand-written SQL) | Known, documented, free | Hand-offs, and nothing links a decision to its effect |
| [Data2Evidence](https://github.com/OHDSI/Data2Evidence) (OHDSI, beta) | Already joins scanning, field and concept mapping, checks and ATLAS 3; has a team | Its mapping step links columns of one table at a time. IDs, visits and joins need written steps. No dictionary or row account found. We read its source and did not run it |
| Perseus | Similar idea | No commits since November 2023 |
| Carrot, Lettuce, Hecate, Ariadne | Good at parts, reusable | Mapping only |
| Paid conversion service | Skills included | Cost, data access, knowledge leaves with the contractor |
| **Auto-OMOP, redirected** | The reviewed design runs; local model; small install; checks before loading | One maintainer, no known users |

**Being integrated is no longer a difference.** What could be one: a dictionary used from the start, a design and codes reviewed with context, a full row account, and an installation small enough for a site without a data team. None of this has been tested with users.

**The strongest case against building it** is that Data2Evidence has the platform and could add these things, and that staff and data access, which no tool supplies, held up many of the slowest conversions. So a one-week side-by-side comparison is read before the first large slice (S3), and six to eight interviews before the browser work (S5).

## 4. Now and target

| | Now | Target |
|---|---|---|
| Starting | Shell and a 77-line file | Browser, with prerequisites checked first |
| Dictionary | None | Imported, linked to columns, shown with each decision |
| Design | One long read-only page; edits in YAML | One table at a time, editable, approved separately |
| Codes | AI answers of 0.9 or more count as approved; no context | Proposed until a person decides; risk first; evidence beside each code |
| AI repair | Applied, then loaded | Proposed, tried in a candidate |
| Building | Overwrites the CDM in use | Separate candidate, then release, with a way back |
| Verdict | "PASSED" | What was checked, who approved, and where every row went |
| Access | Three roles across all projects | A role per project, and a switch for source values |
| Small cells | Counted in rows | Counted in people |
| ATLAS | Written advice | One named version, later |

**Keep:** the executable design, strict parsing, stable identities, domain routing, approvals bound to content, limits on the model, the offline demo and the locked-down deployment ([findings.md, section 5](findings.md#5-worth-keeping)).
**Missing:** dictionary, browser setup and editing, members, versions, row account, mapping benchmark.
**Incorrect:** the pass verdict, small-cell counting, approval by model confidence, evidence kept after a concept changes.
**Unnecessary:** more unattended repair, cohort building, public projects that hold data.

## 5. Recommended direction, MVP and order

Keep the engine, the single application and server-rendered pages. Change four things underneath: a build makes a candidate, approval is per table, access is per project, and decisions move into the database when speed or membership needs it. No rewrite.

**MVP.** One institution takes one source from upload to a released CDM v5.4 on PostgreSQL in the browser, with a data owner, an OMOP lead and a terminology reviewer. Members per project come right after it; until then each group needs its own installation.

**The MVP does not reach ATLAS.** Achilles results stay available through the optional R image, as today, but the MVP does not make them part of a release. You asked for the whole path, so this is a real reduction. It ends at a CDM that is ready to hand over, because a mapping mistake is cheaper to find before that point than inside ATLAS. [prd.md, section 14](prd.md#14-the-owners-requirements-one-by-one) goes through every requirement and says which ones we decline.

Also excluded: hosted patient data, cohort building, other target databases, free text, FHIR and OpenMRS intake, live co-editing, unattended AI approval, and sharing data between institutions.

**Order.** People counted (S1) → a result page you can believe (S2) → candidate and release (S3) → codes in context (S4) → start in the browser (S5) → design by table (S6, MVP) → members (S7) → ATLAS and others (S8). The Data2Evidence comparison runs beside S1 and S2 and is read before S3. The mapping benchmark comes before S4, and the interviews before S5.

## 6. First slice

**S1: what the model and viewers see is counted in people.** It is small and contained, stays useful whatever validation shows, and must come before any real patient data. A data owner confirms who the person column identifies. From then on, no source value held by fewer than five people reaches a prompt, a viewer or a shareable report, and an approval lapses if the model server changes. Full scope and tests are in [roadmap.md](roadmap.md#s1-what-the-model-and-viewers-see-is-counted-in-people-size-s-to-m).

**S2 should follow at once.** It has nearly as good a claim to be first: `ETL-1` harms every user, while `PRIV-1` is less urgent on a closed site with a local model. S1 goes first because it is smaller and because real data must wait for it. We recommend approving both now, built and reviewed one after the other.

## 7. Decisions for the owner

### Needed now

**1. Is this the right direction?**
Everything after S2 depends on it.
- (a) **Recommended.** Build the reviewed workspace for one institution, and compare it with Data2Evidence before S3 starts.
- (b) Stop adding features and offer the engine to Data2Evidence. Less to maintain, and you give up control of the product. It becomes the better choice if their tool handles your source well.
- (c) Keep a command-line tool for specialists. Cheapest, and it leaves out the people you described.

**2. May S1 and S2 be built?**
- (a) **Recommended.** Both, S1 first. Existing projects approve the privacy text once more, and some builds that pass today will fail with a reason.
- (b) S2 only. Then no real patient data goes in until S1 is done.
- (c) Start with visible features (S4 or S5). Quicker to show, but on results that can be wrong.

**3. Should AI repairs become proposals?**
- (a) **Recommended.** Yes, for every project with real data. Only the demo keeps automatic repair with immediate release. `run --yes` stops at a candidate, unless an option names the person who accepts it unreviewed.
- (b) Keep automatic repair with clearer labels. Fewer stops, but an unapproved design is loaded.
- (c) Remove the agent. This saves the most maintenance, and you lose its diagnosis.

### Needed before later slices

**4. Who are the first real users, and what is their data? (before S5)** Interviews need people and consent that only you can arrange. Without them, S5 to S7 rest on published accounts and our judgement. Recommended: name one dataset and two or three people while S1 and S2 are built.

**5. Will people from other institutions sign in to the same server? (before S7)** Recommended: not until S7 is done, and then without source values by default. If they need access sooner, move S7 forward or give each group its own installation.

**6. May designs or mappings be public? (before S7)** You asked for public projects. We recommend against any public project that holds patient data, and for exporting a design and its mappings as files that anyone can publish. Hosting public projects would mean running a service open to the internet beside patient data.

**7. May the ETL schema keep links from CDM records to source rows? (before S3)** Recommended: yes, behind the source-value permission and deleted with the project. Without them, nobody can find an excluded row without writing SQL.

**8. How far does "up to ATLAS" go? (before S8)** Recommended: hand over to one named ATLAS and WebAPI version that an institution already runs. Shipping ATLAS ourselves means maintaining two more services. An ATLAS account also opens single patients' timelines, so it does not suit restricted viewers.

**9. What licence applies? (before anyone else uses it)** The repository is public without a licence, though its Docker images are labelled Apache-2.0. Recommended: Apache-2.0, as OHDSI tools commonly use, if you own all of it. Until then, others have no clear right to use it.

## 8. What is least certain

- **Whether anyone needs this rather than Data2Evidence.** We compared source code, not use.
- **Whether tooling is what holds sites back.** The best published evidence names staff availability and data access behind many of the slowest conversions.
- **How good the AI proposals are.** No real model answered a mapping or design request in this review; a small one was too slow on this machine. The demo replays written answers.
- **Behaviour at real scale with a full Athena vocabulary.** Not tested, and neither was ATLAS. The official DataQualityDashboard and Achilles do run on the demo in CI, through the optional R image.
- **Whether the new design works for people.** Only its author has used the prototype.

[prd.md, section 12](prd.md#12-success-measures-and-validation) gives the test for each.

## 9. Current state

| | |
|---|---|
| Done | Phases A to D of the review. A separate AI reviewer then attacked the package, which changed the release design (A1), the scope of S1 and S2, the MVP boundary and the order of validation. A second one checked the facts and found 19 errors, now corrected. Both are AI agents, so this is not outside validation |
| Not started | Any implementation |
| Next action | The owner answers decisions 1 to 3. Then: run `what-if-oracle` on the privacy digest change and write the S1 implementation plan |
| Where work is recorded | Slice status in roadmap.md; finished decisions move to [docs/decisions/](../decisions/README.md); deferrals in [docs/known-issues.md](../known-issues.md) |
| To rerun the checks | The commands in [CONTRIBUTING.md](../../CONTRIBUTING.md#checking-a-change), "Checking a change" |
