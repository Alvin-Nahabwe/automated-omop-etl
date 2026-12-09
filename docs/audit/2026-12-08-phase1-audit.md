# Phase 1 audit: omop-agent against the one-platform vision

Date: 2026-12-08. Code audited: `main` at `ec070d6`. Scope: product, UX/UI, architecture,
engine correctness, security posture and release readiness. No code was changed.

## How this was checked

| Evidence | Scope | Result |
|---|---|---|
| Full test suite, PostgreSQL 16 with `pg_trgm` reachable | all 651 collected tests | 650 passed, 1 skipped (the documented slow scale test), 4 min 2 s |
| Offline demo (recorded AI answers, synthetic HDSS + clinic data) | one end-to-end run | PASSED; 20 build steps, 0 errors (the build log reports "23569 rows loaded, 11568 derived") |
| Built CDM queried directly | schema list | no results schema exists |
| Web app driven in a browser | viewer, reviewer and operator accounts; empty and populated instances; 1440x900 and 390x844 | see the design findings |
| Conversation recording | 25 min 16 s, transcribed twice (a small model for all of it, a larger model for 20:30 to the end) | the supplied text transcript starts at about 2:49 and misses the opening |
| Independent reviews (fresh agents that did not write the code) | security posture; engine and architecture; design (heuristic review) | each finding re-checked here before it was used; see each section |
| Prior art and law | web search | Perseus, Broadsea; Kenya DPA and Uganda DPPA cross-border rules. Not legal advice. |
| An independent attack on this document's structure | requirements regenerated from the transcripts, capabilities regenerated from the CLI and config, 12 claims re-checked | 8 of 12 claims held as stated, 2 held with a correction, 2 did not (a row count and what the mapper sees); all corrections and omissions folded in |
| **Not checked** | | No run against Claude live (the demo uses recorded answers) and no real Athena vocabulary (the demo's has 78 concepts). So "the engine works" is shown on synthetic inputs; how well it designs and maps real data is unmeasured (F-11, B-10). ATLAS was not run. |

Findings marked **[ran]** were reproduced by running something; **[read]** come from reading code
at the cited line. The repository is public, so this document paraphrases the conversation, quotes
no one, and leaves out the details of security findings that could be exploited before they are
fixed.

## 1. Bottom line

1. **The engine is the asset; keep it.** The automation the practitioner says matters most is real
   and well tested: AI-drafted design checked by code, vocabulary mapping restricted to real
   concepts, records moved to the table of their domain, DQD checks, and a repair loop. Full suite:
   650 passed, 1 skipped (the documented slow test), with PostgreSQL. The offline demo passes in
   7 seconds.
2. **The product the owner described does not exist yet.** Today's web app is a review console
   bolted onto a command-line tool. Everything that makes it "one platform" is missing: create a
   project, bring the data, configure, edit the design, see each run's outputs, invite people per
   project, reach ATLAS. A browser-only user cannot start.
3. **The practitioner's two asks are the cheapest high-value work:** a data dictionary as input to
   design and mapping (missing: today the mapper sees a code's text, frequency, units and target
   domain, but never its column, the AI's own reading of that column, or what the code means), and
   convention errors raised before data quality (records are moved to the right table, but a
   misplaced record does not block the gate; a default in configuration changes that, F-16). One machine-trust defect sits right in their area: mappings
   the AI was at least 90% sure of are labelled "approved", the same label a human approval gets.
4. **"Up to ATLAS" stops one step short, and the last instruction is wrong.** No results schema and
   no Achilles in a default run; the report tells the user to register a results schema that no
   run creates.
5. **Security is sound for one trusted team, not yet for anyone else.** Authentication, CSRF,
   escaping and the LLM privacy boundary held up under independent probing. One high finding
   (model-written SQL can read outside its project) and two medium ones must be fixed before a
   pilot, and per-project access needs per-project database roles first (section 6).
6. **One decision gates the rest: where patient data lives, and what leaves the server.** The
   vision's "upload", "public projects" and "invitees see the source data" collide with
   identifiable HIV/HDSS data. Even self-hosted, the defaults send source values seen 5 or more
   times to Claude, a service outside the country. Recommendation: keep the engine on each
   institution's own server and build the full browser experience there (option A); add a hub for
   sharing *aggregates* later (C). Do not host other institutions' patient data (B).

## 2. What the conversation asks for

Two speakers, recorded on 2026-12-08 (25 min): the **owner** (who is designing the product) and an
**OMOP practitioner** (who runs this ETL by hand today). The recording has no speaker labels, so
attribution comes from context. Requirements are paraphrased, not quoted. "Confidence" is how
clearly the recording supports the reading.

| # | Who | What they asked for or said | Confidence |
|---|---|---|---|
| R1 | Owner | One web application in which the whole process happens, from source data up to ATLAS. Today the work is split across tools, and you still have to keep your own record of what came out of each one. | High |
| R2 | Owner | Upload source data in the browser and run the ETL on it. | High |
| R3 | Owner | Where a step can't be automated (a custom name, a configuration choice), the app asks for it at that point, then carries on. | High |
| R4 | Owner | Every stage's output is shown to the user to verify or approve, ideally with a click; the rest runs by itself. | High |
| R5 | Owner | Projects ("HIV", "TB"), as many as a user wants. Each keeps a history: the source, what every stage produced, and the ability to go back and change something. | High |
| R6 | Owner | Invite people to a project, like a GitHub repository, to view and also to contribute. Invitees could see the source data, what each stage did to it and the ATLAS result; restricted invites could show only the ATLAS part, or only the files (mappings, schemas). | High |
| R7 | Owner | Projects can be private or public; invite a team or the wider community. | High |
| R8 | Practitioner | The heaviest, slowest and most error-prone work is vocabulary mapping (Usagi), then the source-to-CDM design in Rabbit-in-a-Hat and documenting it. If those are wrong, everything after them is wrong, however automated. Reviewing the mapped vocabulary is named as its own step. | High |
| R9 | Practitioner | For mapping, the user must be able to upload their data dictionary, because it is what says what each variable and code means. | High |
| R10 | Practitioner | A check of the OHDSI ETL conventions that runs *before* the data-quality step and raises an error, e.g. when an observation-domain concept has been loaded into `measurement`. Data that breaks the conventions does not display in ATLAS. | High (confirmed by a second, larger-model transcription of 20:30-25:16) |
| R11 | Practitioner | Collaboration happens in ATLAS. Achilles summarises the CDM into a results schema. In the practice described, each site uploads its CDM and results schemas to a joint ATLAS (for example one deployed in the cloud), which then shows every site's data; a cohort defined once runs against all of them. ATLAS can also be self-hosted. | Medium (fragmentary audio, 12:10-14:30) |
| R12 | Practitioner | Schemas are kept apart: CDM, results and vocabulary. One vocabulary schema serves several datasets, because it is large. | Medium |
| R13 | Practitioner | Why OMOP at all: to collaborate with partners and run network studies on standardised data. | High |
| R14 | Practitioner | The CDM is mostly kept in PostgreSQL, but a site chooses its own database. | High |
| — | Owner | Explicitly out of scope: sharing CDM backups between institutions under a data agreement. | High |
| ? | Practitioner | A remark near the end (about 24:40) about a newer ATLAS version visualising all tables, which they then seem to withdraw as a limitation. Not treated as a requirement; worth asking about. | Unclear |

Read together, the owner's vision is about the **shell**: one place, projects, history, sharing.
The practitioner's answer to "what's hardest" is about the **core**: mapping and design quality,
and correctness against the conventions. That is one practitioner's view, not a survey, but it is
the only user evidence available, and it points somewhere different from the shell.

A second tension: the vision imagines a user who wants everything in one
browser tab; the practitioner describes a user who already lives in pgAdmin and the OHDSI tools.
Who the first user is decides which of the two the product serves first (section 11).

## 3. Problem, audience and value, re-verified

**The problem.** Research institutions in the region need their data in the OMOP CDM to take part in
partner collaborations and network studies (R13). Getting there today means six tools in a row:
WhiteRabbit, Rabbit-in-a-Hat, Usagi, hand-edited SQL from skeleton files, PostgreSQL/pgAdmin, then
Achilles and ATLAS. The tools don't share state, so the team keeps its own record of what each one
produced (R1). The time goes into mapping and design (R8), and mistakes there surface late, as
data-quality failures or as an ATLAS that won't show the data (R10).

**Who the users are.**
These are hypotheses to test with the first pilot. Only the first rests on the conversation.
- *Primary: the data analyst or data manager doing the ETL.* The practitioner works this way:
  PostgreSQL and pgAdmin, the OHDSI desktop tools, ATLAS. Their goal is a CDM that meets the
  conventions and shows up in ATLAS, with less time spent on mapping and design.
- *Secondary (assumed): the person who signs off mappings*, possibly a clinician, who needs to see
  why a code was mapped the way it was. The app already has a reviewer role for this; whether a
  separate person fills it at a given site is unknown.
- *Tertiary (assumed): collaborators at partner institutions*, who want definitions, data quality
  and characterisation they can trust. What they may see of another site is section 8's question.

**Why the existing alternatives fall short.**
- *The OHDSI desktop tools* are free, standard and trusted, but disconnected: the scan report, the
  mapping document, the Usagi CSV and the SQL are separate files, with no shared history and no
  automation.
- *Perseus* (an OHDSI web tool bundling WhiteRabbit, Rabbit-in-a-Hat and Usagi) is the closest prior art to "one web app". Its current
  maintenance status was not confirmed by this audit. It documents and maps but does not automate
  the design or the build, and it does not end in ATLAS. Anyone pitching this product will be
  asked "why not Perseus?", so that answer needs checking first.
- *Broadsea* (OHDSI's Docker bundle of ATLAS, WebAPI, HADES and Achilles) solves the ATLAS end,
  not the ETL. It is something to integrate, not compete with.

**What it costs a site to adopt.** A server with PostgreSQL and Docker (already required), an
Athena account and licence acceptance for the vocabulary, an Anthropic API key and outbound
internet access for the AI steps, and the per-run AI cost, which this audit did not measure (no
live run). With `llm.provider: none`, mapping falls back to lexical matches left for review, and
the design stage stops and asks for a hand-written `etl_spec.yaml` (`design/designer.py:505-510`).

**Value proposition (proposed).** *From a source export to a CDM that passes the OHDSI checks and
appears in ATLAS, on your own server. An AI drafts the design and the mappings from your data and
your data dictionary, every decision is reviewed and recorded, and what you share with partners
is definitions and summaries, never rows.*

## 4. What exists today, in one paragraph

`omop-agent` is a command-line pipeline (about 22,600 lines of Python) with a review web app on
top. Given a CSV folder or a database and an Athena vocabulary download, it stages and profiles the
source, has Claude interpret the profile and draft an ETL specification that code validates, maps
local codes to standard concepts (candidate search, then Claude chooses among real concepts),
compiles the spec to plain SQL, loads the CDM with the OHDSI conventions (one row per person and
visit, merged observation periods, records moved to their domain's table, eras), runs 20 of DQD's
27 check types plus its own convention checks, lets a repair agent patch the spec until the
fatal checks pass, and writes an inspection report. People review at three gates: what is sent to
Claude, the design and the mappings. The web app shows those gates, starts and watches runs, and
shows the report and the audit trail. Everything else (creating a project, the data, the
configuration, the vocabulary, editing the design) happens on the server's command line. That is
the central broken assumption for the owner's vision: **the user has a shell on the server.**

**Data model, and where it lives.** There is no application database. State is files and
PostgreSQL schemas:

| Entity | Where | Notes |
|---|---|---|
| User and global role | `data/users.json` (one file, rewritten on each change) | Expensive to reverse: every install holds it. |
| Session key, sign-in log | `data/secret_key`, `data/access.jsonl` | A new key signs everyone out. |
| Project | a folder with `omop_agent.yaml`; discovered by scanning the projects directory | No owner, no members, no description. |
| Stage state, artifacts | `work/state.json`, `profile.json`, `annotations.json`, `etl_spec.yaml`, `mappings/*.csv`, `decisions.json`, `dq_results.json`, `report.*` | Latest only, apart from one pre-repair spec backup. |
| Approval | `work/approvals.json` and `work/approvals/<stage>` | Latest snapshot per gate, with a digest of what was approved. |
| Run (from the web app) | `work/jobs/<id>.json` and `.log` | Runs started from the command line are not listed. |
| Audit event | `work/audit.jsonl` (append-only) | Every stage, LLM call, approval and repair. |
| Staged source, CDM, vocabulary, ETL tables and id maps | PostgreSQL schemas named per project | Id maps persist across builds; one database role owns every project's schemas. |

Every Build item that adds members, runs or projects changes one of these formats, and each of them
is on `CLAUDE.md`'s list of expensive-to-reverse choices: they need a migration plan, not just
code.

**Architecture in three lines.** One Python process serves the web app; each run is a subprocess
holding a per-project file lock, with no cap on runs across projects (`web/jobs.py:145-169`). The
stages hand over through the files above, so they can be run and re-run one at a time. Everything
runs on one host next to one PostgreSQL.

## 5. Requirement by requirement: what exists today

| # | Requirement | Today | Evidence | Verdict |
|---|---|---|---|---|
| R1 | One web app, source to ATLAS | The browser covers reviews, runs, logs, the report and the audit trail. Project creation, source data, vocabulary loading, configuration and design edits happen on the server's command line. The pipeline stops before ATLAS. | Routes in `omop_agent/web/app.py`: no create, upload, configure or edit route. Empty state at `web/templates/projects.html.j2:7-10` tells the user to run `omop-agent init` on the server. | **Partial** |
| R2 | Upload source data in the browser | Not possible. Sources are files in a read-only mount or a database URL in `omop_agent.yaml`. | `deploy/compose.yaml`: `./source:/srv/source:ro`. | **Missing** |
| R3 | Ask for configuration at the step that needs it | Configuration is one YAML file edited on the server before the run. The pipeline's only in-flow stops are the three review gates. | `omop_agent.yaml`, `config.py`; gates in `approvals.py`. | **Missing** (as an in-flow experience) |
| R4 | Every stage's output shown for verification | The privacy review, the ETL design and the code mappings each have a review page with a digest-checked approval. The design is read-only in the browser. The profile and the vocabulary evaluation have no page of their own. | `web/app.py` routes `/privacy`, `/spec`, `/mappings`; `README.md` "Limitations": "The ETL design is reviewed in the browser but edited on the server". | **Strong core, partial coverage** |
| R5 | Projects with history; go back and change | One folder per project, an audit log of every event, each run's log and job record (`work/jobs/`), the latest approval snapshot per gate, and one backup of the spec from before the last repair (`etl_spec.before_repair.yaml`). The spec, mappings, data-quality results and report are overwritten by each run. Mappings have no history: "Map every code again" overwrites every decision and CSV, and reviewer edits survive only if they were approved. | `work/` after the demo; `pipeline.py:318`, `vocab/review.py:125-137`. The test named `test_remap_keeps_review_edits` never passes `remap=True` (grep of `tests/`: no hits). | **Partial** |
| R6 | Invite per project, view or contribute, restricted access | Roles are global: a viewer sees every project on the server, including rare terms with exact counts on the mappings page. Accounts are created on the server's command line. | `web/users.py:31` `ROLES = ("viewer", "reviewer", "operator")`; `need()` in `web/app.py:191` checks the role only. | **Missing** |
| R7 | Private and public projects | Not present. Everything on the server is visible to every account. | As R6. | **Missing**, and unsafe in its literal form (section 8) |
| R8 | Mapping and design quality are the core | This is where the engine is strongest: an AI drafts the spec and code validates it; mapping uses lexical and trigram candidates, then AI reranking, restricted to concepts that exist. Machine approvals are shown as human approvals (finding P-3). | `vocab/mapper.py:992-1002`; demo: 25 of 30 mappings "approved" before any human looked. | **Strong, with a trust defect** |
| R9 | Upload a data dictionary | No input of this kind under any name. The mapper receives each code's text, frequency, units, target and accepted domains and its source-vocabulary name, but not its column, not the AI's own reading of that column (`annotations.json` is never used by the mapper), and no label. The prompt has a description slot, but its only writer fills it with the code itself. | Enumeration of every field in `config.py` and `models.py`, plus a repo-wide grep for codebook, data dictionary, value label, variable label: no input field. `vocab/mapper.py:316` `source_name=r["code"]` is the only writer; `annotation` appears in `mapper.py` only in `from __future__ import annotations`. | **Missing** |
| R10 | Convention checks before data quality, as an error | During the build, records whose concept belongs to another domain are moved to that domain's table, and the `etl*` checks report what was defaulted, merged and moved. A record that stays misplaced is reported by `fkDomain`, which has convention severity and does not block the default gate. A setting already exists that makes any named check block (`quality.blocking_checks`), but `fkDomain` is not in its default. | `etl/routing.py`; 39 test functions in `tests/test_routing.py`; `config.py:157-164`. The demo itself moved nothing (all four route steps report `moved: []`), so it is not evidence either way. | **Present as moves; missing as an error** (one default) |
| R11 | Achilles results, ATLAS, shared cohorts | A default run creates no results schema and runs no Achilles. An optional R route (`quality.use_r_dqd`, off by default, needs the R image) runs Achilles and the official DQD once, on the final CDM, and creates the results schema. WebAPI registration is a manual instruction, and the default report's instruction names a results schema that does not exist. Sharing a CDM with a joint ATLAS is not supported. | Demo database: schemas `demo_etl`, `demo_vocab`, `demo_cdm`, `demo_src`; no `*results*` schema. `report.md` "Next steps" names `demo_results`. `config.py:172`; `quality/r/run_achilles_dqd.R:70,75`. | **Missing by default; partial with the R image** |
| R12 | Separate CDM, results and vocabulary schemas; one shared vocabulary | Each project names its own CDM, vocabulary, ETL and results schemas. Several projects may share one vocabulary schema that none of them writes to, but `omop-agent init` gives each project its own copy by default. | `web/projects.py:47-53`, `:66-67`; `cli.py:153`. | **Present, not the default** |
| R13 | Network studies | Out of scope for the tool, correctly; it ends at a CDM. | | n/a |
| R14 | A site chooses its database | PostgreSQL only, for the CDM. Sources can be any database SQLAlchemy reads. | `config.py:80-82` ("PostgreSQL URL"); README "Limitations". | **Missing** (a decision, section 11) |

## 6. Security posture

An independent review covered every surface listed under "Access-gating surfaces" in `CLAUDE.md`,
running probes against the demo project and a real database. The findings it depends on were
re-checked here by reading the cited lines. Because this repository is public, the three most
serious findings are described by kind only; their locations, probes and fixes went to the owner
directly.

| Severity | Count | Kind |
|---|---|---|
| High (needs adversarial or prompt-injected model output) | 1 | Model-written SQL can read outside the project's own schemas, and a repaired spec runs without a fresh design approval. The database role that should contain it is off by default (F-7). |
| Medium | 2 | Row-level values from database error details can reach the viewer role through logs, the audit page and the full report. A sign-in protection can be turned against legitimate users. |
| Low | 5 | Redaction in the shareable report goes by key name, not by where a string came from; a forwarded-address setting that lets clients choose their own address unless the proxy overwrites it (the documented nginx config does); text extremes not re-checked when the small-cell threshold rises; the vocabulary download accepts any URL scheme with no size limit; cookies not `Secure` by default. |
| Info | 4 | Defence-in-depth notes (the design-revision prompt, the worker's access to the web key file, small-cell bounds, the custom-SQL path). |

**Checked and sound** (with scope): all 15 routes that are not public by design refuse an
anonymous request (the 4 public ones are `/healthz`, `/favicon.ico` and the two `/login` routes),
and every mutating route checks its role before writing; all 8 POST routes refuse a missing or
foreign CSRF token, signed in as an operator, while a valid token passes; a replayed cookie after sign-out is refused; 7 open-redirect candidates stayed on-site; no
`|safe` in any template; project and job ids cannot escape their folders; zip-slip refused (3
shapes); `redact_error` leaked nothing over 30 real PostgreSQL errors; across all 19 recorded LLM
calls of the demo (320,874 characters), 0 of 1,518 identifier values and 0 of 19,808 rare text
values appear. Pattern scan of all 50 commits up to `ec070d6`: no real secrets; the only hits are fake values in test fixtures (`tests/test_core.py`, `tests/test_quality.py`, `tests/test_web.py`).

**For the vision, the access model is the hard part.** Global roles, one database role for every
project and a server-assigned config are acceptable for one trusted team. Per-project invitations,
browser-created projects, uploads and anything "public" each need the same foundation first:
per-project database roles, a capability model checked on every project route, and a
server-owned config (a browser-written `omop_agent.yaml` can today expand any server environment
variable and point at any path or database). Upload in particular puts the values that reach the
prompts in the uploader's hands, which turns the high finding from "needs a misbehaving model" into
"reachable by any uploader". **Order: the high and medium findings, then per-project database
roles, then the capability model, before upload or sharing ships.**

## 7. UX and UI

An independent design review (heuristics, personas, the live app at three roles, two viewports, a
2 s network delay, keyboard and dark mode on sample pages) scored the app **22/40** on Nielsen's
heuristics, 31 findings (4 P1, 18 P2, 9 P3, no P0). A mechanical detector then scanned 6 rendered
pages and the stylesheet: 2 warnings, both a decorative side-stripe on callouts (`app.css:66,68`).
P1s and the findings below were re-checked against the code.

**What works.** The words and the structure belong to this product: tabs follow the OHDSI steps,
the mapping row puts Claude's reasoning beside the real candidate concepts with an in-place
vocabulary search, copy is plain and honest about roles ("A reviewer approves this step"), stale
edits are caught, and every page works without JavaScript and under a slow network.

**What doesn't.**
- **The approval moment, the highest-stakes action, gets the least care.** "Approve the code
  mappings" is a primary button above the list, first in tab order, and approves with unchecked
  items after one sentence of small print and no explicit choice (`mappings.html.j2:33-38`,
  `_macros.html.j2:8-16`). There is no way to withdraw an approval.
- **Status contradicts itself.** Green means "running" and "passed" alike (`app.py:111`). A run
  that loaded unreviewed mappings shows a green "passed". The overview shows stages "done" and
  quality "passed" beside gates "awaiting review" (F-2).
- **Nothing says what happens next or who must act.** "Continue the pipeline" stays primary when
  the run will stop at once at an unapproved gate; four such no-op runs were created in testing.
- **Review is slow for the person who matters most.** One mapping at a time, a reload to the top
  after each, no "approve and next", no shortcuts; the design page is 5,685 px with its approve
  button at the top and no table of contents.
- **Small things that add up.** One state has five names ("awaiting review", "waiting review",
  "unchecked", "Needs review", "need review"); the mapping tiles look like a partition but add to
  32 of 30; the run page refreshes the whole document every 4 s and long log lines are cut off;
  the Report tab leaves the app with no way back; the audit trail is raw JSON cut mid-token; input
  borders have 1.28:1 contrast (computed from the CSS); at 390 px the projects table hides its two
  status columns.

**The look.** Competent and generic: a stock admin scaffold. The product's core idea, a pipeline
that pauses for people, appears as a plain table. A stage rail that shows where the project is,
which gate it waits on and who must act would do more for this product than any restyle.

## 8. The decision that gates Phase 2: where patient data lives, and what "sharing" shares

**Sharpened question.** Over the first 12 months of real use, what happens if omop-agent accepts
patient-level source data uploaded into a service we host for many institutions (option B), instead
of keeping patient-level data on each institution's own server (options A and C)?

| Option | What it is | What it costs |
|---|---|---|
| **A. Self-hosted, full front door** | Today's per-institution install, extended so everything happens in the browser: create projects, connect or upload source files *to that server*, upload a data dictionary, per-project members and roles, artifact history, Achilles and ATLAS. | Each site runs a server (already true today). Cross-institution sharing is limited to what a site exports. |
| **B. Hosted multi-tenant service** | We run one platform; institutions upload identifiable source data to it. | We become a processor of identifiable HIV/HDSS data for several institutions: data processing agreements, in-country hosting questions, breach exposure across all tenants, security work that today's design never needed. |
| **C. A, plus a hosted hub for aggregates** | A at every site, plus an optional shared hub that only ever receives non-identifying artifacts: ETL spec, mappings, data-quality results, Achilles summaries, cohort definitions. | A second, smaller service. "Public" becomes safe because nothing row-level ever reaches it. |

**Branches** (weights are planning attention across overlapping lenses, not probabilities):

- **α Likely (40%)**: under B, the first pilot stalls in governance review. The institution's data
  protection officer asks for a data processing agreement, a DPIA and the server's location before
  any identifiable HIV data leaves the site. Health data is "special" or "sensitive" personal data
  in both Kenya and Uganda, and transfers out of the country carry conditions (Uganda DPPA s.19;
  Kenya DPA ss.48-50). *Signal:* the first pilot's DPO asks where the server is.
- **Ω Best (10%)**: B gets hosted in-country with signed agreements, and onboarding is fast.
  Even then we hold several institutions' identifiable data in one place, so one breach hits all of
  them.
- **Δ Worst (15%)**: a "public" or wrongly shared project exposes a CDM. CDM rows are
  pseudonymous, but HDSS data (village, exact dates, household links) re-identifies easily.
  The programme does not survive that. *Signal:* any feature request to share "the data" rather
  than definitions or summaries.
- **Ψ Wild card (10%)**: Kenya's localisation rule (DPA s.50, General Regulations 2021 reg. 26)
  is read to cover health research data, which bars any foreign-hosted B outright. *Not settled by
  this audit:* the search confirmed the rule exists but not whether it names health data. Needs
  counsel.
- **Φ Contrarian (15%)**: hosting is not what limits adoption at all. The practitioner placed the
  hard part in mapping and design quality. A perfectly hosted platform with mediocre mappings still
  fails, and a self-hosted one with excellent mappings wins.
- **∞ Second order (10%)**: choosing A or C keeps OHDSI's own federated norm (the data stays put;
  definitions and aggregate results travel). The shareable artifacts are exactly what a
  collaborator needs, and "public project" becomes a feature instead of a liability.

**The second egress: the LLM.** Option A keeps the database on site, but the default
configuration still sends data off site to Claude, a service hosted outside Kenya and Uganda. With
`privacy.send_values_to_llm: true` and `min_cell_count: 5` (`config.py:131-132`), any source value
seen five or more times can go into a design or mapping prompt: free-text diagnoses, drug names,
village names if they sit in a coded column. The privacy review shows what will be sent and the
small cells are withheld, so this is controlled, but it is still a transfer abroad under the same
laws as option B, at a smaller scale. B-1 adds codebooks to what is sent. Each site has to choose
one of three settings, and the install should ask rather than default: values sent (today's
default), structure only (`send_values_to_llm: false`: names, types and counts, no values), or no
LLM (`llm.provider: none`: a hand-written design and lexical mapping, `designer.py:505-510`).
Structure only has a cost the name hides: a local code's text is a source value, so with
`send_values_to_llm: false` the mapper never calls Claude (`vocab/mapper.py:936`). Exact matches are still
approved by the machine (F-1); every other code gets the best lexical candidate marked unchecked,
or no concept and a note to map it by hand when no candidate scores high enough
(`vocab/mapper.py:833-843`). Because `use_unchecked_in_etl` defaults to true, those unchecked
guesses load into the CDM once the mapping gate is approved, unless a person has reviewed them.
The design step still runs. The repair agent still runs but can group only by concept-id columns
(`quality/repair.py:643-647`). In short, structure only switches off the AI mapping that bottom
line 1 counts as the main asset. B-1a does nothing while it is off. B-1 still helps, because
the lexical search runs on every term first (`vocab/mapper.py:1014`) and a value's label is a
better search term than its code; B-10 can still score the lexical output.

**No-regret moves (good under A, B and C):** per-project membership and roles; project creation
and source connection in the browser; data-dictionary input to design and mapping; per-run
artifact history; Achilles, a results schema and ATLAS registration; an export of a project's
non-identifying artifacts.

**Recommendation: A now, built so that C's hub can be added later. Do not build B** unless a
specific institution with a signed data processing agreement asks for it.

**What most analyses would miss.** ATLAS/WebAPI reads each source's row-level CDM over a
database connection, so a shared ATLAS that shows three institutions' data holds three
patient-level CDMs in one place. The practitioner described exactly that as how collaboration
works today: sites upload their CDM and results schemas to one joint ATLAS. That is a real
practice with real agreements behind it, so this audit does not rule it out; it is question 2 in
section 11. The alternative is OHDSI's network-study pattern: share cohort definitions (JSON), run
them at each site, and pool only aggregate results. If omop-agent supports the joint-ATLAS
practice, it should do so as an explicit export to a named server under a recorded agreement,
never as a side effect of inviting someone to a project.

## 9. Keep, fix, cut, build

**Keep (proven, and the reason to build on this codebase rather than start again)**
- The pipeline engine and its stage boundaries (profile → design → map → build → check → repair →
  report). Evidence: demo PASSED; 650 tests.
- "AI drafts, code verifies": spec validation, `EXPLAIN` before run, concepts only from the loaded
  vocabulary.
- The privacy boundary to the LLM: aggregates only, small-cell suppression, a privacy review before
  the first call, and every prompt stored for audit. Independent probe: 0 of 1,518 identifier values and 0 of 19,808
  rare values in 19 recorded calls (section 6).
- Digest-checked approvals (an approval covers exactly what the reviewer saw) and the audit trail.
- Domain routing and the `etl*` convention checks (R10).
- The inspection report and its shareable variant. It is honest: it says "not fully reviewed" when
  the gates are open.
- The self-hosted Docker bundle as the deployment unit.
- `etl_spec.md`, the readable rendering of the design (`design/render.py`): it already does the
  documenting the practitioner counts as part of the Rabbit-in-a-Hat workload (R8).

**Fix (defects in what exists)**
- **F-1 Machine approvals look like human approvals.** `vocab/mapper.py:992-1002` sets `APPROVED`
  when model confidence ≥ 0.9 (`config.py:148`). List badges and counts merge the two
  (`mappings.html.j2`; "Reviewed" appears only inside an expanded row, line 85). Show "accepted
  by AI (0.93)" apart from "approved by Jane", count them separately, and say on the gate how
  many no human has seen.
- **F-2 Green "passed" before review.** The project overview shows a green "passed" quality badge
  beside two "awaiting review" gates. The report words this correctly ("not fully reviewed"); the
  overview should say the same.
- **F-3 The report's ATLAS step is wrong.** `report.md` "Next steps" names `<prefix>_results`,
  which no default run creates. Either create it (Build B-5) or say plainly that Achilles has not
  run and what that means for ATLAS.
- **F-4 The browser has dead ends.** The empty project list sends a browser user to a server
  command; the viewer's "Pipeline" card says only "An operator starts pipeline runs".
- **F-5 Operations:** no restore procedure or restore test, no release tags, no rollback (section 10). Built as B-9.
- **F-6 (latent) A lost table can pass the gate if a count query fails.** When the source-row count fails, `etl/runner.py:241-246`
  swallows the error and leaves the count unset, and `quality/checks.py:950` then emits neither
  `etlRecordRetention` nor the fatal `etlRecordLoss`. There is no "not evaluated" result.
  Re-checked by reading both sites. No practical trigger for the failed count was found, so this is a
  fail-open waiting for one. Emit "not evaluated" and treat it as blocking.
- **F-7 A gap in the guard on model-written SQL** (an Access-gating surface). Re-checked with 3
  probes. The database-role containment that would bound it (`target.etl_role`) is off by default
  (`config.py:88`). Details go to the owner privately because this repository is public. Fix: make a
  restricted ETL role the default, and tighten the guard (details to the owner).
- **F-8 The repair agent's guard against invented values can time out and pass**
  (`quality/repair.py:1017`, `:1059-1070`, 30 s timeout at `:79`). From the engine audit's reading.
  On large data, an edit that fills missing birth years with a constant could get through.
- **F-9 "Map every code again" discards review work** (`pipeline.py:318`, `vocab/review.py:125-137`).
  The test meant to protect review edits never takes that path. Keep reviewed decisions across a
  remap unless the reviewer chooses otherwise.
- **F-10 Seven DQD checks are labelled "not applicable" when they were not evaluated**
  (`quality/checks.py:66-69`): plausible gender, plausible units, the three schema checks and
  temporal order. Say "not evaluated: needs the R image".
- **F-11 Prompt changes cannot fail CI.** Recorded answers are keyed by stage and key, not by the
  prompt (`llm/replay.py:24-25`), and no test measures mapping accuracy. A change that makes
  mapping worse passes every test. (Build B-10.)
- **F-12 Defaults that waste or contend:** each project loads its own copy of the vocabulary unless
  configured otherwise (`cli.py:153`); nothing caps concurrent runs across projects (`web/jobs.py:150`).
- **F-13 Security, medium (section 6):** row values in database error details reach viewers;
  a sign-in protection can be turned against legitimate users. Both before the first pilot.
- **F-14 The approval moment** (section 7): move the gate approval below the list, make "use the N
  unchecked mappings as proposed" an explicit named choice, add "approve and next", and allow an
  audited withdrawal of an approval.
- **F-15 Status language:** one name per state, amber (not green) for "passed but not fully
  reviewed", neutral for "running", and a role-aware "waiting for: ... → act now" line on the
  overview.
- **F-16 Gate defaults that let wrong data through.** `fkDomain` (a record in the wrong domain's
  table) and `standardConceptRecordCompleteness` (events without a standard concept) do not block
  the default gate, so a CDM full of unmapped events can pass. `quality.blocking_checks` already
  exists (`config.py:159-164`) and accepts a check key prefix as well as a check name. Add
  the keys of the main event concept fields (for example
  `standardConceptRecordCompleteness.condition_occurrence.condition_concept_id`, and the same for
  drug, measurement, procedure and observation, plus the `fkDomain` keys of those fields that have
  one; observation has none), not the bare
  check names: a bare name would also block on `measurement.unit_concept_id`,
  `condition_status_concept_id` and the visit's admitted-from and discharged-to fields, all at a
  5% threshold, and unmapped units are common in clinic data. The checks catch a missing or
  misplaced concept; they cannot catch a wrong concept that is standard and in the right domain. Separately, `use_unchecked_in_etl`
  defaults to true (`config.py:151`), so mappings no person has seen load into the CDM. Whether to keep
  that default is the owner's choice; this audit's view is that it is safe only once F-1 makes the
  count of unseen mappings impossible to miss. This is the
  practitioner's R10 ask, and it is a default plus tests, not a UI build. The demo passes both
  checks today (22 `fkDomain` and 21 `standardConceptRecordCompleteness` results, none failing,
  in its `dq_results.json`), so the demo would still pass. It changes the outcome of the gate at
  existing installs whose data fails either check, so it needs an upgrade note.
- **F-17 Debt to pay down when the code is next touched** (engine audit): SQL is read two ways, a
  lexer in `etl/tolerant.py` and regular expressions in several other modules, which can
  disagree; 21 broad
  `except` sites, of which F-6 and F-8 fail open; the Pydantic models are both the on-disk
  `etl_spec.yaml` schema and the LLM's instructions (`models.py:7`), so rewording a field
  description changes the model's behaviour and the file format together.

**Cut**
- **A home-made ATLAS or cohort viewer.** Integrate ATLAS (OHDSI Broadsea) instead of rebuilding it.
- **A big-bang refactor.** `etl/compiler.py` (2,234 lines) is long but well bounded: 8 internal
  imports, against 16 for `quality/repair.py`. Split out eras, observation periods and the
  repair-guard SQL when a change touches them, not as a project of its own.

**Recommended against, but the decision is yours (section 11).** Each of these is something a
speaker asked for:
- **Hosting other institutions' patient-level data** (option B in section 8).
- **"Public" for anything beyond non-identifying artifacts.** Definitions, mappings and data-quality
  summaries can be public; source data, logs and the CDM cannot be made safe that way.
- **Invitees seeing another site's source data, or a joint ATLAS holding every site's CDM.** The
  owner asked for the first and the practitioner described the second as how collaboration works
  today. Both move row-level data between institutions; they need a data-sharing agreement, and
  they turn this tool into the thing that moves it. The alternative is to share cohort
  definitions and aggregate results (section 8).

**Build (missing and needed).** Ordered by dependency and safety. Sizes are unscoped relative
guesses (S under a week, M one to three weeks, L more), not estimates. "Format change" marks an
item that alters something every install keeps (`CLAUDE.md`, "Expensive-to-reverse choices") and
so needs a migration and an upgrade note.

*First, the practitioner's asks. No change to the access model; they make the current product
better for the user who exists today.*
- **B-1a Give the mapper the context it already has (R9), S.** Pass each code's columns (one
  code can occur in several, `vocab/mapper.py:307-313`), each column's annotation and the designer's rationale into the mapping prompt; the description slot
  exists and is never filled.
- **B-10 A mapping-quality harness, M.** A gold set of local codes with agreed concepts (the
  demo's, plus one real de-identified codebook), scored whenever the mapper or its prompts change.
  It comes before B-1, because without it B-1 cannot show that it helped (F-11).
- **B-1 Data dictionary input (R9), M, format change (a new config key and input file).** A
  codebook (variable, description, value codes and labels) feeds the profile interpretation, the
  design prompt and the mapper's search (a coded value's label is a far better search term than
  the code). The privacy review must show it, because it adds to what is sent to Claude.
- **B-11 Bring and take existing mappings, S to M, format change (mapping decisions gain an origin).** Import and export Usagi CSVs and
  `source_to_concept_map`, so a site that has already mapped codes keeps that work. Nothing
  imports them today.
- **B-5 Results and ATLAS (R11), M, format change (results and WebAPI tables in each site's database).** The R route already runs Achilles and creates the results
  schema (`quality.use_r_dqd`). Remaining: make it the bundle's default or provide a non-R path,
  create the WebAPI results tables, register the source in an existing ATLAS or a bundled
  Broadsea one, and correct the report's instruction (F-3).
- **B-7 Show the convention step (R10), S.** After F-16, show what the build moved, defaulted and
  dropped as its own review step before data quality.

*Then the platform, after F-7 and F-13 are fixed. These are no-regret under every option in section 8; the answer to question 1 decides which source options B-2 offers.*
- **B-3 Per-project membership (R6), L, format change (`users.json`, the role model).** Owner,
  editor, reviewer and viewer per project, and capabilities checked on every project route, backed
  by a test that lists the routes from disk and fails when one has no project check. Per-project
  database roles come with it. This comes before B-2. No route serves source files, but with
  global roles every viewer already sees what is derived from every project's data: exact counts
  for every term, including those below the small-cell threshold (`mappings.html.j2:72-73`), and
  row values in error details (F-13). Uploads would add every new project's data to that, and they
  put prompt content in the uploader's hands (section 6).
- **B-2 Projects in the browser (R1, R2, R3), L, format change (`omop_agent.yaml` becomes
  server-owned).** Create a project from a short form; choose a source: upload files to this
  server, or a database connection. Get or point to the vocabulary, including Athena's licence and
  e-mailed link. Ask each setting at the step that needs it. This audit proposes that the server,
  not the user, choose paths, schemas and the database role (section 6). That makes
  `omop_agent.yaml` server-owned, which every install keeps, so Phase 2 should settle it as its
  own design decision with the owner.
- **B-4 Run history (R5), M, format change (`work/` layout).** Keep each run's spec, mappings,
  data-quality results and report under a run id; a timeline per project; compare two runs;
  restore an earlier spec or set of mapping decisions (also fixes F-9).
- **B-6 See and edit every stage in the browser (R4), M to L.** A page for the profile and one
  for the vocabulary evaluation, which have none today; field-level overrides of the design, with
  validation; the YAML stays for power users.
- **B-8 Share non-identifying artifacts (R6, R7, R11), M, format change (invitations and share links in the web data directory).** A read-only view, by invitation or
  public, of definitions, mappings, data-quality and Achilles summaries; the shareable report
  already does part of this.

*Throughout.*
- **B-9 Operations floor, M.** Scheduled backups with a tested restore, release tags and a rollback
  step, error capture, an uptime check on `/healthz` (this closes F-5).

## 10. Pre-launch readiness gate

Status for **real users at one institution, on the current self-hosted model**. "Verified" means
it was run or read during this audit; anything else says what it rests on.

| Area | Item | Status | Evidence |
|---|---|---|---|
| UX & content | Core flows end to end | **Partial** | The pipeline runs end to end in the browser once a project exists (demo driven live at three roles). Creating a project, providing source data and loading the vocabulary need a shell on the server. |
| | Empty / loading / error states | **Partial** | 404 and wrong-password states are clear. The empty project list tells a browser user to run a command on the server; the run page shows no pending state on submit and refreshes the whole page every 4 s (section 7). |
| | Responsive layout | **Partial** | Checked at 1440x900 and 390x844 on 8 pages: usable, but at 390 px the projects table hides its two status columns and log lines are cut (section 7). |
| | No placeholder text, broken links or slop | **Fails one** | The report's last step names a results schema (`demo_results`) that no run creates. Otherwise the copy is plain and honest: the web app states what each role may do, and README "Limitations and roadmap" (about 970 words) lists real limits, including a residual privacy risk in the repair agent. That list is written for engineers, so an owner cannot tell which items matter to them. |
| Infrastructure & ops | Production vs staging separation | **Missing** | One compose file, one environment; nothing describes staging. |
| | Secrets handled safely | **Present** | `.env` holds secrets; compose refuses to start without the passwords (`${POSTGRES_PASSWORD:?...}` in `deploy/compose.yaml`). |
| | Automated backups, tested restore | **Missing** | `docs/deploy.md` "Backups" gives two manual commands; no schedule, no restore procedure, no restore test. |
| | HTTPS / domain routing | **Documented, not verified** | `docs/deploy.md` "HTTPS": the app binds to 127.0.0.1 and a reverse proxy terminates TLS. Not exercised in this audit. |
| | Rollback plan | **Missing** | Updating is `git pull` plus rebuild; no tags (`git tag` is empty; version is fixed at `0.1.0`), so there is nothing to pin or roll back to. |
| Security & compliance | No secrets in repo or client bundle | **Present** | Pattern scan of all 50 commits up to `ec070d6`: no real secrets; the only hits are fake values in test fixtures (`tests/test_core.py`, `tests/test_quality.py`, `tests/test_web.py`). No `.env`, key or certificate files tracked. Pattern-based, so not exhaustive. |
| | Rate limiting on auth | **Present, with a defect** | Per-pair, per-account and per-IP limits (`web/security.py:68`). One of these limits can be turned against legitimate users (F-13); the per-IP limit depends on the proxy overwriting the forwarded address (section 6). |
| | Privacy notice / legal pages | **Missing** | No privacy notice or terms page in the app; needed once people outside the data team sign in. |
| Observability & support | Error / crash tracking | **Missing** | No error-tracking or metrics library in the code or `pyproject.toml` (grep for sentry, prometheus, opentelemetry, metrics: no hits). Errors live in each run's log and `audit.jsonl`. |
| | Uptime monitoring | **Partial** | `/healthz` exists; nothing watches it. |
| | Product analytics | **Missing; recommended to stay out for now** | On a self-hosted health-data server, the audit trail already records who approved what. Usage analytics would need its own privacy review first. |
| | Transactional e-mail | **Not applicable yet** | No invites or password resets exist. They become required the moment per-project invitations do (R6). |
| | Feedback / support path | **Missing** | No in-app way to report a problem. |

**Verdict: not ready for users outside the team that installed it.** It is usable today by a
technical team that can run commands on the server.

## 11. Questions that gate Phase 2

Each has a default, so "use your defaults" is a complete answer.

1. **Where does patient data live, and what may leave the server?** Two parts. (a) The database:
   on each institution's own server (option A), with a hub for aggregates later (C), or hosted by
   us (B). (b) The LLM: values seen five or more times sent to Claude (today's default), structure
   only, or no LLM (section 8). *Default if unanswered:* A, and structure only until a site's data
   protection officer approves sending values. That default has a real cost: it switches off AI
   mapping, the part of the engine this audit rates most valuable. Every code that is not an exact
   match becomes an unchecked lexical guess, and those load into the CDM unless a person reviews
   them. If sending values is likely to be approved, choose values sent from the start.
2. **What may an invited collaborator see?** The owner asked that invitees see the source data;
   the practitioner described a joint ATLAS that holds every site's CDM. Options: (a) definitions,
   mappings and aggregate results only; (b) also the CDM, through an explicit, recorded export to a
   named joint ATLAS; (c) also the source data. Each step down that list needs a data-sharing
   agreement and makes the tool responsible for moving row-level data. *Default:* (a), with (b)
   designed later if a pilot has the agreement in hand.
3. **Who is the first real user, on what data, and on which database?** B-1 (codebook) and B-2
   (projects in the browser) depend on whether the first pilot is an HDSS register, an HIV
   programme's clinic data, or both; and only PostgreSQL is supported today (`config.py:80-82`),
   against R14's "the site chooses". *Default:* the HDSS + clinic shape the demo models, on
   PostgreSQL; a second database only when a pilot needs one.
4. **How far does "up to ATLAS" go?** (a) results schema and Achilles, so an existing ATLAS can be
   pointed at it; (b) also bundle ATLAS/WebAPI (Broadsea) and register the source automatically.
   *Default:* (a) first, then (b).
