# Auto-OMOP product review: decision gate

First pass 2026-12-23 at commit `51dfa98`. Second pass, done from scratch and then compared, 2026-12-29 at `eefd6de`. **The owner approved decisions 1 to 3 as recommended on 2026-12-29** ([decision 0015](../decisions/0015-direction-and-first-slices.md)); decision 4 and those after it are open. Slice S1 is built. The assessment below describes the program before it.

| Document | What it holds |
|---|---|
| This page | Assessment, direction, decisions, current state |
| [findings.md](findings.md) | Findings by priority, coverage register, OMOP rules, measurements, what is worth keeping |
| [prd.md](prd.md) | Users, requirements, approval rules, measures, riskiest assumptions, MVP and exclusions |
| [target-experience.md](target-experience.md) | Pages, journeys, states, roles, wording |
| [prototype.html](prototype.html) | Clickable version with invented data. Download and open it |
| [architecture.md](architecture.md) | Fourteen proposed decisions with alternatives and migration |
| [roadmap.md](roadmap.md) | Slices with acceptance criteria |

## 1. Assessment

**The engine is worth building on. The product around it does not exist yet, and its verdict cannot be trusted.** The second pass agrees with the first on this and adds one point: **the tool handles a first load far better than a second one.**

The conversion engine did well against answers worked out by hand, in two separate test sources. All 2,232 tests passed, one of them only when run again on a quieter machine. A reviewed design compiles to the SQL that runs, dates and identities are handled strictly, and invented concepts cannot load. For the first time its output was opened in ATLAS: a malaria cohort counted 740 people, the same as the source files.

Four things stand between that and a tool an institution can use:

1. **"PASSED" can be wrong.** One mistyped word in a filter dropped all 4,183 diagnoses from the demo, and the build still passed (`ETL-1`). A design that the AI changed after approval is shown as passed (`APP-1`), and so are codes that only the AI approved (`APP-2`).
2. **The next extract goes wrong without a word.** With one file missing, the old rows were loaded and passed (`ETL-13`). With one file cut to its header, every drug record went and it passed; with a third of the people, two thirds left (`ETL-14`). A reviewer's decision was replaced by the AI's because its code was absent once (`MAP-13`).
3. **The privacy rule counts rows where it should count people.** Synthetic patients' names and birth dates got into the text prepared for the model, because each of those patients had several visits (`PRIV-1`).
4. **People cannot do the work in the application.** Creating a project, adding data, supplying a dictionary, correcting the design and inviting someone to one project all need the server or cannot be done at all. Without a working model, a design cannot even be started (`AI-1`).

## 2. What Auto-OMOP should be

**A workspace where one institution turns its own data into an OMOP CDM, and does it again with each new extract, keeping the evidence behind each decision, the person who made it, and an account of every source row.**

Both passes wrote their first version from the owner's brief before reading this repository's own product documents. The reasoning:

- **The core problem is deciding meaning.** Among 21 EHDEN partners, a conversion took a median of 358 days. Vocabulary mapping (median 115 days) and quality assessment (98) took longest, and 11 of the 21 named vocabulary mapping the hardest step, more than any other. Slow starts came almost always from missing staff or data access ([Voss et al., JAMIA 2023](https://doi.org/10.1093/jamia/ocad214), read through PubMed).
- **Some of the difficulty belongs to the data.** Local codes, missing dictionaries and contradictory records need someone who knows the source. Software can show them the right evidence and remember the answer.
- **The rest comes from the tools.** Evidence, decision, code and check sit in different programs, so nobody can see what a decision did to the data.
- **AI helps with drafts.** In published studies its accuracy on code mapping ran from about 5% to over 90%, depending on the domain and language. Lettuce, which uses local models, matched up to 90% of 218 trial drug names and 5% of Finnish-derived measurements ([JMIR Med Inform 2026](https://doi.org/10.2196/94801), read through PubMed). So a person decides, and the product records who.

**First users.** Data managers and clinical reviewers at an institution with its own server, few OMOP specialists and mostly local codes. The JCRC in Uganda reported such a case: 168 tables, all terms local, over 100 person-hours of joint mapping, and a data dictionary that had to be rebuilt ([Frontiers in Digital Health 2026](https://doi.org/10.3389/fdgth.2026.1907568), read through PubMed).

## 3. Alternatives, and why this one

| Option | For | Against |
|---|---|---|
| Usual OHDSI tools (White Rabbit, Rabbit-in-a-Hat, Usagi, hand-written SQL) | Known, documented, free | Hand-offs, and nothing links a decision to its effect |
| [Data2Evidence](https://github.com/OHDSI/Data2Evidence) (OHDSI, beta) | Joins scanning, mapping, checks and ATLAS 3; has a team and about 1,000 commits a year | Its mapping step is marked experimental. In our run one birth date of `1990` failed a whole table, and a text patient ID stopped it. IDs, visits and joins need hand-written steps. No dictionary or row account found |
| [Carrot](https://github.com/Health-Informatics-UoN/carrot-mapper) with Lettuce | Projects, roles, reused mappings, local AI; writes OMOP tables | In our run it dropped rows whose code had no rule, and left visit links empty and type concepts at 0. One date per table. We ran its transform step only |
| Perseus | Had most of this without AI | No commits since November 2023 |
| Portiere, ready42, autoETL4LuxPARK and a SAS prototype | New tools of the same shape, with AI | Very young or proprietary. We read their pages and ran none of them |
| Paid conversion service | Skills included | Cost, data access, knowledge leaves with the contractor |
| **Auto-OMOP, redirected** | The reviewed design runs on dirty data; local model; small install; checks before loading | One maintainer, no known users. Its verdict and its handling of a second extract are wrong today (section 1) |

We ran Data2Evidence's scanner, mapping pages and mapping code on four invented patients. We could not run the installed product: this environment blocks the host of its images.

**Being integrated is no longer a difference, and neither is AI mapping.** OHDSI's own code-mapping agent (trexsql, November 2026) takes five votes and sends a code to a person when three or fewer agree, which is more careful than ours. What could still differ: a conversion that survives dirty data and the next extract, a dictionary used from the start, a full row account, and an installation small enough for a site without a data team. None of this has been tested with users.

**The strongest case against building it** is that Data2Evidence has the platform and could add these things, and that staff and data access, which no tool supplies, held up many of the slowest conversions. So a one-week side-by-side comparison is read before the first large slice (S3), and six to eight interviews before the browser work (S5). [roadmap.md, part V](roadmap.md#v-test-the-assumptions-that-could-stop-the-work) says which results would change the direction, written down before the comparison starts.

## 4. Now and target

| | Now | Target |
|---|---|---|
| Starting | Shell and a 77-line file | Browser, with prerequisites checked first |
| Dictionary | None | Imported, linked to columns, shown with each decision |
| Design | Drafted only by a model; one long read-only page; edits in YAML | Begun by a model or a person, one table at a time, approved separately |
| Codes | AI answers of 0.9 or more count as approved; no context | Proposed until a person decides; risk first; evidence beside each code |
| AI repair | Applied, then loaded | Proposed, tried in a candidate |
| Building | Overwrites the CDM in use | Separate candidate, then release, with a way back |
| Next extract | Missing files, lost people and lost decisions pass unnoticed | Compared with the last release; decisions kept |
| Verdict | "PASSED" | What was checked, who approved, and where every row went |
| Access | Three roles across all projects | A role per project, and a switch for source values |
| Small cells | Counted in rows | Counted in people |
| ATLAS | Written advice that leaves 7 of 13 reports failing | Tested commands for one named version |

**Keep:** the executable design, strict parsing, stable person and visit identities, domain routing, approvals bound to content, limits on the model, the offline demo and the locked-down deployment ([findings.md, section 5](findings.md#5-worth-keeping)).
**Missing:** dictionary, browser setup and editing, a start without a model, members, versions, comparison between extracts, row account, mapping benchmark.
**Incorrect:** the pass verdict, small-cell counting, approval by model confidence, old rows standing in for a missing file, evidence kept after a concept changes, the ATLAS steps.
**Unnecessary:** more unattended repair, cohort building, public projects that hold data, our own code-mapping AI if an OHDSI one does as well.

## 5. Recommended direction, MVP and order

Keep the engine, the single application and server-rendered pages. Change four things underneath: a build makes a *candidate* (a second copy of the CDM that nobody uses until it is released), approval is per table, access is per project, and decisions move into the database when speed or membership needs it. No rewrite.

**MVP.** One institution takes one source from upload to a released CDM v5.4 on PostgreSQL in the browser, with a data owner, an OMOP lead and a terminology reviewer, and then does it again with the next extract. It opens the result in the ATLAS it already runs by following tested commands. Members per project come right after; until then each group needs its own installation.

**This changes the first version's answer on ATLAS**, which left it out. The test showed that two steps were missing, so it now belongs to S3. [prd.md, section 14](prd.md#14-the-owners-requirements-one-by-one) goes through every requirement and says which ones we decline.

Excluded: hosted patient data, cohort building, running ATLAS, other target databases, free text, FHIR and OpenMRS intake, live co-editing, unattended AI approval, and sharing data between institutions.

**Order.** People counted (S1) → a result page you can believe (S2) → candidate, release and ATLAS (S3) → codes in context (S4) → start in the browser (S5) → design by table (S6, MVP) → members (S7) → others (S8). The comparison runs beside S1 and S2 and is read before S3. The model benchmark comes before S4, and the interviews before S5.

## 6. First slice

**S1: what the model and viewers see is counted in people.** It is contained, stays useful whatever validation shows, and must come before any real patient data. A data owner confirms who the person column identifies. From then on, no source value held by fewer than five people reaches a prompt, a viewer or a shareable report, and an approval lapses if the model server changes. Full scope and tests are in [roadmap.md](roadmap.md#s1-what-the-model-and-viewers-see-is-counted-in-people-size-s-to-m).

**The strongest argument for S2 first** is that `ETL-1` and `ETL-13` put wrong data in front of everyone, while `PRIV-1` matters less on a closed site with a local model. We still put S1 first. A wrong CDM can be rebuilt and a disclosure cannot be taken back, and S1 is smaller. No real data should be loaded before both are done, so we recommend approving both now, built and reviewed one after the other. That is one pull request for you to read for S1 and two for S2. [roadmap.md](roadmap.md#order-and-reasons) lists what else is needed before the first real patient row, and three known problems you would be accepting.

## 7. Decisions for the owner

### Needed now

Decisions 1, 2 and 3: **(a), approved on 2026-12-29.** Decision 4 is open.

**1. Is this the right direction?**
Everything after S2 depends on it.
- (a) **Recommended.** Build the reviewed workspace for one institution, and compare it with an installed Data2Evidence before S3 starts.
- (b) Stop adding features and offer the engine to Data2Evidence. Less to maintain, and you give up control of the product. It becomes the better choice if their tool handles your source well. Our partial run suggests their mapping step does not yet.
- (c) Keep a command-line tool for specialists. Cheapest, and it leaves out the people you described.

**2. May S1 and S2 be built?**
- (a) **Recommended.** Both, S1 first. Existing projects approve the privacy text once more, and some builds that pass today will fail with a reason.
- (b) S2 only. Then no real patient data goes in until S1 is done.
- (c) Start with visible features (S4 or S5). Quicker to show, but on results that can be wrong.

**3. Should AI repairs become proposals?**
S2 already labels them. The full change comes with S3. Your answer now decides how much of the agent S1 and S2 need to cover.
- (a) **Recommended.** Yes, for every project with real data. You accept or refuse each one in the browser, with its effect on the row counts. Only the demo keeps automatic repair. The unattended command (`run --yes`) stops at a candidate, unless an option names the person who accepts it unreviewed.
- (b) Keep automatic repair with clearer labels. Fewer stops, but an unapproved design is loaded.
- (c) Remove the agent. This saves the most maintenance, and you lose its diagnosis. S1 also gets smaller.

**4. Who are the first users, what is their data, and who runs the comparison?**
Only you can supply these, and the next steps wait for them.
- *One dataset, and how often a new extract comes.* If the site converts its data only once, the work on second extracts shrinks to a warning.
- *Someone for about a week, with a Docker machine that can reach GitHub's image store,* to run the comparison with Data2Evidence before S3.
- *A real code list, two reviewers and an OMOP lead,* for the model benchmark before S4.
- *Six to eight people to interview,* with consent, before S5.

Recommended: name the dataset and the person for the comparison now, and the rest while S1 and S2 are built. Without them, S3 onwards rests on published accounts and our judgement, and we would stop after S2.

### Needed before later slices

**5. Will people from other institutions sign in to the same server? (before S7)**
- (a) **Recommended.** Not until S7 is done, and then without source values by default.
- (b) Sooner, with a separate installation for each group. More servers to run.
- (c) Sooner, on one server. Then S7 moves ahead of S4, because every account sees every project today.

**6. May designs or mappings be public? (before S7)**
- (a) **Recommended.** Export a design and its mappings as files that anyone can publish. No public project holds patient data.
- (b) Public projects on the server, as you asked. That means a service open to the internet beside patient data.
- (c) Neither. Nothing can leak this way, and other sites cannot learn from the work.

**7. May the database keep links from CDM records to source rows? (before S3)**
- (a) **Recommended.** Yes, in the tool's own working schema, behind the source-value permission and deleted with the project. These links identify patients.
- (b) No. The page gives counts and reasons, and finding an excluded row takes someone who writes SQL.

**8. How far does "up to ATLAS" go? (before S3)**
- (a) **Recommended.** Tested commands and a check for ATLAS 2.15 with its server, WebAPI 2.15, both run by the institution. An ATLAS account also opens single patients' timelines, so it does not suit restricted viewers.
- (b) Ship ATLAS with this product. One installation, and two more services to maintain and secure.
- (c) Leave it out until later, as the first version proposed. S3 gets smaller, and you cannot show a result in ATLAS.

**9. What licence applies? (before anyone else uses it)** The repository is public without a licence, though its Docker images are labelled Apache-2.0. First question: do you own all of the code, or does an employer or funder have a claim?
- (a) **Recommended if you own it.** Apache-2.0, as OHDSI tools commonly use.
- (b) A licence that asks others to publish their changes, such as AGPL-3.0. Some institutions refuse those.
- (c) None. Others then have no clear right to use it.

**10. Is hand-written SQL allowed in a design? (before S7; please read the private details first)**
- (a) **Recommended.** Yes, under conditions that we give you privately (`KI-139` in [known-issues.md](../known-issues.md#entries-with-withheld-details)).
- (b) No. Simpler to secure, and some unusual sources cannot be converted.
- (c) As today, once you have read the private details.

## 8. What is least certain

- **Whether anyone needs this rather than Data2Evidence.** We compared code and parts of it running, not use.
- **Whether tooling is what holds sites back.** The best published evidence names staff availability and data access behind many of the slowest conversions.
- **How good the AI proposals are.** One small local model (Qwen3-4B, on a CPU) agreed with the demo's recorded answers on 23 of 28 codes. The five it got wrong or left open included local names such as `MRDT` and `TLD`. Twenty-eight mostly easy codes say little about a real list, so V3 measures one. On four CPU cores a larger one, gpt-oss-20b, chose the recorded source file for all seven recorded tables but produced no valid design in 90 minutes, partly because of a fault in the product (`AI-2`).
- **Behaviour at real scale with a full Athena vocabulary.** Not tested, and neither were DataQualityDashboard, Achilles or ATLAS on anything larger than the demo.
- **Whether the new design works for people.** Only its author has used the prototype.

[prd.md, section 12](prd.md#12-success-measures-and-validation) gives the test for each.

## 9. Current state

| | |
|---|---|
| Done | Phases A to D of the review, twice. In the second pass three AI agents audited the OMOP output, the security and the alternatives, each writing its conclusions before reading these documents. Two more then attacked the finished package. All of them are AI agents, so none of this is outside validation |
| Not started | Any implementation |
| Next action | The owner answers decisions 1 to 4. Then: run `what-if-oracle` on the privacy digest change and write the S1 implementation plan |
| Where work is recorded | Slice status in roadmap.md; finished decisions move to [docs/decisions/](../decisions/README.md); deferrals in [docs/known-issues.md](../known-issues.md) |
| To rerun the checks | The commands in [CONTRIBUTING.md](../../CONTRIBUTING.md#checking-a-change), "Checking a change" |
