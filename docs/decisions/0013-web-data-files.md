# 0013. The web app refuses data files it cannot trust and never replaces them

Status: accepted, 2026-12-10. Extended 2026-12-14 (file modes, weak keys,
`users.json`).

## Context

The web app's data directory holds the session key, the accounts and the sign-in log. A damaged or
hand-edited file has two easy wrong answers: replace it, or fill the gaps with defaults. A new
session key signs everyone out. A default for `active` or `epoch` would enable a disabled account
again, or revive sessions that were ended.

## Decision

* **2026-12-10.** The app does not start on a session key it cannot use: fewer than 32 characters,
  not printable ASCII, not a regular file, or unreadable. It never replaces the file. A missing file
  is generated.
* **2026-12-14, weak keys.** A key with fewer than 8 different characters is refused as well.
* **2026-12-14, modes.** A data file that gives its group or others any permission is narrowed to
  0600, with a warning. When that fails, the app still starts, and the warning says what to run. A
  link's target is warned about, not changed.
* **2026-12-14, accounts.** `users.json` is read only in the shape the program writes. Anything else
  is refused, never completed. A link is refused for writing. While the file cannot be read, every
  page answers 503, and sessions are kept.
* **2026-12-14, audit.** A successful sign-in is refused when its record cannot be written, so no
  session exists without one. No other sign-in outcome depends on the log.

## Consequences

* A script that writes `users.json` has to write every field.
* A restore made as root leaves files the app cannot narrow. The warning advises `chown` to the
  app's account, never a bare `chmod`, which would leave the app unable to read the file.
* A `users.json` that goes missing while the app runs is an outage, not a first run.
