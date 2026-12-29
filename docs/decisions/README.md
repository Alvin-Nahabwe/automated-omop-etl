# Decision records

Each record covers one consequential decision: what was decided, why, what it costs, and what was
rejected. [../architecture.md](../architecture.md) describes the design as it is now; these records
say why it is that way.

| # | Decision | Date | Status |
|---|---|---|---|
| [0001](0001-model-runs-where-the-data-is.md) | The model runs where the data is; the hosted provider is removed | 2026-12-09 | Accepted |
| [0002](0002-on-premises-is-declared.md) | "On premises" is declared by the operator, not inferred from the address | 2026-12-08 | Accepted |
| [0003](0003-design-errors-block-the-gate.md) | A design with errors does not pass its review gate | 2026-12-08 | Accepted |
| [0004](0004-resume-an-unfinished-design.md) | An unfinished design resumes from its kept answers | 2026-12-08 | Accepted |
| [0005](0005-mapping-memory-reuse.md) | Remembered mappings are reused within one source vocabulary and stay unchecked | 2026-12-08 | Accepted |
| [0006](0006-database-decides-what-spec-sql-reads.md) | PostgreSQL decides what spec SQL reads and calls | 2026-12-09 | Accepted, extended 2026-12-10 and 2026-12-14 |
| [0007](0007-key-grammar.md) | Person and visit keys are written in a small grammar | 2026-12-10 | Accepted |
| [0008](0008-database-error-redaction.md) | Database errors sent to a model are withheld when in doubt | 2026-12-10 | Accepted |
| [0009](0009-sharing-remembered-descriptions.md) | A remembered description is shared only under its own project's privacy rules | 2026-12-09 | Accepted, extended 2026-12-14 and by 0016 |
| [0010](0010-repair-edits-are-counted-after-the-run.md) | The repair agent's edits are counted once, after its run | 2026-12-14 | Accepted |
| [0011](0011-model-server-credentials.md) | A model server's credentials are sent only over https or to this machine | 2026-12-09 | Accepted |
| [0012](0012-sign-in-limit-and-device-cookie.md) | A sign-in lockout spares the browser the account last used | 2026-12-09 | Accepted |
| [0013](0013-web-data-files.md) | The web app refuses data files it cannot trust and never replaces them | 2026-12-10 | Accepted, extended 2026-12-14 |
| [0014](0014-what-viewers-and-shared-reports-show.md) | Viewers and shared reports see no text that can quote a record | 2026-12-10 | Accepted, extended 2026-12-15 and by 0016 |
| [0015](0015-direction-and-first-slices.md) | A reviewed workspace for one institution, built in slices | 2026-12-29 | Accepted |
| [0016](0016-the-privacy-limit-counts-people.md) | The privacy limit counts people, by links that a person confirms | 2026-12-29 | Accepted |

## Adding a record

Write one when a choice is expensive to reverse, decides who may see or change something, or
rejects an alternative that someone will reasonably propose again. Take the next number and use
the headings of the existing records: Context, Decision, Consequences, and Alternatives when some were
considered.

Do not rewrite a record when the decision changes. Add a new one, and set the old one's status to
"Superseded by NNNN". A later decision that only widens a record is added to it under its own date.
