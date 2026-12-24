# 0002. "On premises" is declared by the operator, not inferred from the address

Status: accepted, 2026-12-08

## Context

Two things depend on whether prompts leave the site: whether the privacy review applies, and
whether source text remembered from other projects may go into prompts. An unset
`llm.on_premises` used to count as true for loopback, private-network, link-local,
`.local`/`.internal` and dotless addresses. That was wrong whenever a local address fronts a remote
model: an SSH tunnel, a gateway or VPN, or an Ollama `:cloud` model served through the local API.

## Decision

`sends_to_llm` (`omop_agent/privacy_review.py`) is false only for `replay`, `none`, and
`openai_compatible` with `llm.on_premises: true`. The address feeds only `on_premises_warnings`,
which flags a declared server whose host is public or whose model name ends in `:cloud` or
`-cloud`. The warnings are advisory and never change the gate.

`omop-agent init` writes the setting commented out, so a new project stops for the privacy review
until someone declares its server. `map_terms` and `_VocabMapper` default to `memory_text=False`,
so a caller that does not decide sends no remembered text.

## Consequences

* A project that used to skip the review because of its address stops at it until the operator
  adds the declaration or a reviewer approves the review.
* A declaration is not a review, so it is recorded where reviews are: the
  `privacy_review_not_needed` and `pipeline_start` audit events, the report, `omop-agent status`
  and the web app.
* The review's digest did not change, so approvals recorded earlier still count.
* The declaration is per project, while the mapping memory is shared by the projects on a server.
  See [../known-issues.md](../known-issues.md#mapping-memory).

## Alternatives

Overriding a declaration that looks doubtful was rejected: a public host name or a model name is
only a hint, and the operator knows the network.
