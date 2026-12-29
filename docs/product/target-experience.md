# Target experience

Status: **proposed**, 2026-12-23, revised 2026-12-29. It covers the workflow in [prd.md](prd.md), section 5. [prototype.html](prototype.html) is a clickable version of the screens marked P: one file, no server, invented data. Download it and open it in a browser.

What the prototype has been through: its author drove it in Chromium by mouse and keyboard, and axe-core found no violations in 27 combinations of page, role and situation, each at 1280 and 390 px, light and dark. "Situation" at the top also shows a refused second extract and a project without a model. **No user has tried it.** It shows structure and wording for discussion. It is not production code.

## 1. What changes for the user

| Today (seen in the browser at commit `51dfa98`) | Target |
|---|---|
| The first page of an empty install says to run `omop-agent init` on the server | "New project" in the browser |
| The overview lists pipeline stages | The overview says what is waiting, who has to act, and what happens after |
| The whole design is one read-only page, 5,100 px tall, with "Approve" at the top. Changes are made in YAML on the server | One CDM table per page, editable, approved separately |
| Columns nobody maps are not listed | They are listed and need a decision |
| A code shows its name, count and one proposal | A code shows its column, dictionary text, units, values, alternatives and why it needs a person |
| 25 of 30 demo codes say "approved" although nobody looked | "Proposed", "exact name" and "decided by" are different states |
| Choosing another concept keeps the old reason and a confidence of 1.00 | The old proposal goes to the history |
| One decision reloads the page and returns to the top (2.2 to 2.9 s at 3,019 codes) | The list stays where it is and moves to the next code |
| Without a model, a run stops with a traceback | The same table form opens empty, with column suggestions |
| A new extract with a file missing, or with a third of the people, says "passed" | "Prescriptions is not in this extract" stops the run; "1,000 of 1,500 people gone" needs an answer |
| A CDM built from a design the model changed after approval says "passed" on the overview | It is a candidate. It cannot be released until someone accepts the change |

## 2. Pages

```
Projects
└─ Project
   ├─ Status                 what is waiting, for whom                        P
   ├─ Source and dictionary  files, columns, identifiers, questions           P
   ├─ Design                 one CDM table at a time; unused columns          P
   ├─ Codes                  queue, evidence, decision                        P
   ├─ Results                row account, checks, known limits, releases      P
   └─ People                 members and what each may see and do              P
Settings (administrator)     vocabulary, model server, accounts, storage
```

History is not a page of its own. Each object (table, code, release) shows its own history where it is used, and an export of the full log serves an auditor.

| Screen | Question it answers | Main action | Built from |
|---|---|---|---|
| Projects | Which project needs me? | Open the waiting one | Projects page, extended |
| New project | Can this server do the job with my data? | Create | New |
| Status | What happens next? | The one next step | Project page, replaced |
| Source and dictionary | What is in the data, and what can only I explain? | Answer | New; the profile exists only as `profile.md` |
| Privacy (a step in Source) | What will the model see? | Approve what is sent | Privacy page, kept |
| Design | How is this table filled, and what is lost? | Approve this table | Design page, split and made editable |
| Codes | What does this local code mean? | Save and next | Mappings page, rebuilt |
| Results | Can I use this data for my study? | Release, or read the limits | Report, restructured. The full report remains as a download |
| People | Who can see or do what? | Add a person | New |
| Settings | Is the server ready? | Fix the failing check | New |

## 3. Journeys

**Data owner, first day.** Creates "HIV programme 2026" → uploads ten CSV files and a dictionary → sees that the vocabulary is missing LOINC *before* anything runs, with the Athena steps → fixes it → confirms that `card_no` is an identifier → answers "is weight 999 missing?" → sees "The design is being drafted. You will be needed again to approve what the model sees."

**Terminology reviewer, one hour.** Opens the link → the first code is "No TB signs", proposed as tuberculosis, with the warning that 9,874 visits would be recorded as tuberculosis → chooses "Leave unmapped" → moves on with the keyboard → sends `PTB` to discussion with a note → accepts 40 exact names at once after reading the list.

**OMOP lead, after a build.** The candidate has 32 excluded visits and 2,119 excluded lab results → opens the second group → sees that those patients are not in the register → asks the data owner → the answer changes a rule → only `measurement` needs approval again → a new candidate → release.

**Data owner, second extract.** Uploads the December files → "`prescriptions.csv` was in the last extract and is not in this one. The design uses it" → adds it → the candidate shows 1,532 people, 1,500 before; 3 people gone; 4 new codes to decide and 214 decisions kept → opens the three, who were duplicate registrations → accepts → release.

**OMOP lead, no model.** The server has 16 GB and no model → Design lists the CDM tables, each "not started" → opens `person` → `individuals` is suggested as the source and `dob` as the birth date → accepts both, chooses the sex values → sees 1,500 rows used, none excluded → approves.

**Researcher.** Opens release 3 → reads that haemoglobin is in two units and that 2,119 lab results are missing for unregistered patients → decides that the study needs a unit filter.

**When it goes wrong.** The model server stops half-way through 800 codes. The page says "412 of 800 have a proposal. The model server at 127.0.0.1:8080 does not answer. Nothing is lost. Try again, or review what is there."

## 4. States

```
Code:      proposed ──person decides──▶ decided ──concept changed by vocabulary update──▶ needs review
              │                            ▲
              ├──person asks──▶ in discussion
              └──exact name──▶ exact name ──batch accepted──▶ decided

Table:     draft ─▶ ready for review ─▶ approved ──rule, input or setting changed──▶ changed since approval ─▶ …

Build:     candidate building ─▶ candidate failed      (released CDM untouched)
                              └▶ candidate ready ──all approved, no blocking failure, a person releases──▶ released ─▶ replaced
```

Words are fixed: *proposed* (by the model or a rule), *decided* or *approved* (by a named person), *candidate*, *released*. "Passed" is used only for checks and never for a CDM.

## 5. What each role sees

| | Data owner | OMOP lead | Terminology reviewer | Collaborator | Researcher |
|---|---|---|---|---|---|
| Status | Yes | Yes | Yes | No | No |
| Source values and frequencies | Yes | Yes | Yes | No | No |
| Dictionary and column names | Yes | Yes | Yes | If invited | No |
| Design | Read, comment | Edit, approve | Read, comment | Read, comment if invited | Read |
| Codes | Read | Edit | Edit | Read, comment if invited; local terms seen in fewer than *k* people are hidden | Read |
| Results | Release | Read, build | Read | No | Read |
| People and settings | Yes | No | No | No | No |

Three project roles produce this table (run and release, approve, read), with one switch for source values. Members per project arrive in S7. Until then, today's server-wide roles stand in and each group needs its own installation. A page or action that someone lacks is not shown; a direct link to it answers "not found".

## 6. Behaviour by task

**Codes.** The list is ordered by risk, then by records, and each row says why it is there. Opening a code shows evidence first, then alternatives, then the model's reason. The proposed concept is marked but **not selected**, so accepting takes a deliberate choice. Saving moves to the next code and keeps the list in place. A decision can be undone. "Exact names" can be accepted together, but only when the name and the domain both match and no other concept has the same name.

Risk is computed by rules, not by the model's own confidence. The rules look at negation words, abbreviations with several expansions, several units under one code, non-numeric results, a target narrower than the source, and near ties. Each needs a test set before it can be trusted (roadmap.md, S4).

**Design.** A page per CDM table: the grain in one sentence, the row effect, the open proposal if any, then the fields. A change shows before and after on the data. "Approve" stays disabled until open proposals and unused columns have a decision, and the page says which one is missing.

**Results.** Leads with the row account. A number that is not zero under "Unexplained" is a defect and says so. Known limits come before downloads.

## 7. Wording

- Name the object and the effect: "32 rows have no visit date and would be excluded", not "NOT NULL violation in visit_start_date".
- Say who acts: "Dr Otieno has 7 codes to decide."
- Buttons say what happens: "Accept the change", "Release", "Build a candidate".
- Do not use *gate*, *digest*, *stage*, *UNCHECKED* or *equivalence* in the interface. Use *approval*, *version*, *step*, *proposed* and *broader / narrower / same*.
- Table and column names stay in code font, as in the source.
- Never write "validated" or "correct" for something only automatic checks have looked at.

## 8. Components and visual language

Keep `omop_agent/web/static/app.css`: its colours, system font, 8 to 10 px corners and dark theme work, and most pages pass axe-core. The prototype reuses its tokens, darkening the grey, green, amber and red text so that it reaches the 4.5:1 contrast that the design and report pages miss today.

New components: queue list with detail, evidence list, proposal with before and after, step list with owner, row account table. No front-end framework is needed. The code list and table editor need a small amount of plain JavaScript over server-rendered pages, and the pages keep working without it, as today.

## 9. Accessibility and small screens

- Everything in section 6 works by keyboard. Single-letter shortcuts can be switched off (WCAG 2.1.4) and never fire while typing.
- State is written in words, not carried by colour alone.
- Saves are announced to screen readers, and focus moves to the next code.
- Wide tables scroll inside their own region, which can take focus. Row and column headers are marked up.
- On a phone a person can read status, answer a question and decide a code. Editing a design is for a laptop.
- Still to test with people: a screen reader, 200% zoom, and slow connections.
