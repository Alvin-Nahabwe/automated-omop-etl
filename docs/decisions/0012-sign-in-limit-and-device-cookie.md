# 0012. A sign-in lockout spares the browser the account last used

Status: accepted, 2026-12-09

## Context

Repeated failed sign-ins lock an account for a while. Without an exception, anyone who knows a user
name can keep its owner out.

## Decision

A successful sign-in sets a signed device cookie, sent only to `/login`. The browser an account last
signed in from has a limit of its own, and a lockout caused from elsewhere does not apply to it
(`LoginThrottle`, `omop_agent/web/security.py`). The cookie names the account by a keyed hash of its
name and password hash.

## Consequences

* The cookie grants no access, only its own limit of failed sign-ins.
* A password change ends every device cookie issued before it, and so does a new session key.
* Signing out does not, because the exemption has to survive the owner signing out. Ending the
  cookies separately would need a new field in `users.json`.
