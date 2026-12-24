# 0009. A remembered description is shared only under its own project's privacy rules

Status: accepted, 2026-12-09. Extended 2026-12-14 (when sharing ends).

## Context

The mapping memory is one file shared by the projects on a server. A remembered description is
source text from another project, and it can be put into a prompt as an example.

## Decision

* **2026-12-09.** Each entry records how often its project saw the term, and whether that project
  lets values reach a model. That flag is set only while the project's privacy review is approved
  for what it sends now, or is not needed. Another project's prompt gets the text only when the flag
  is set, the term was seen at least the receiving project's `privacy.min_cell_count` times, and the
  receiving project's prompts stay on the site. Otherwise it gets the concept without the text.
* **2026-12-14.** Sharing ends when the recording project's privacy settings change, not at its
  next recording. Each entry carries a fingerprint of the settings that decide sharing. Every
  command that loads the project's configuration compares it, and withholds the project's entries
  when it differs or is missing.

## Consequences

* Only the project's own processes see its configuration, so "when they change" means the next time
  any `omop-agent` command or the web app loads it.
* Any difference counts, including one that would not alter the decision, such as a reordered list.
  Withholding is the safe side, and the next recording shares again.
* Adding a setting to `_SHARING_SETTINGS` (`omop_agent/vocab/memory.py`) changes every project's
  fingerprint, and so withholds every shared description until each project records again.
* Loading a configuration must not fail because another process holds a shared file. A withhold that
  fails is a warning and an audit event, and the next load tries again.
