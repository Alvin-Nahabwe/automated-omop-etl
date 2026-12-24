# 0011. A model server's credentials are sent only over https or to this machine

Status: accepted, 2026-12-09

## Context

A model server can require a key (`OMOP_AGENT_LLM_API_KEY`), or credentials can be written into
`llm.base_url`. Over plain http to another machine they cross the network readable.

## Decision

A credential is sent only over https, or over http to this machine's loopback address
(`_in_clear`, `omop_agent/llm/openai_compatible.py`). A user, password or query string in
`llm.base_url` counts as a credential. A site whose network between the two machines is its own can
set `llm.allow_http_key: true` in the project.

## Consequences

* In the Docker bundle the model server is another container, reached over http, so each project
  that uses it with a key needs `llm.allow_http_key: true`.
* A server whose certificate comes from a private authority needs `llm.ca_file`. For a private
  address the client ignores the environment's certificate settings, so the project has to name the
  authority.
