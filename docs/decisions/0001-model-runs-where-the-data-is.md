# 0001. The model runs where the data is; the hosted provider is removed

Status: accepted, 2026-12-09

## Context

`omop-agent` had two live providers: a hosted API (`llm.provider: anthropic`) and
`openai_compatible`, a model server the site runs itself. The product is meant for institutions
that keep health data on their own servers. For them the hosted provider meant a second code path,
a second set of privacy rules and an outbound host in every install.

## Decision

The only live provider is `openai_compatible` (llama.cpp, Ollama, vLLM and similar servers).
`replay` and `none` run without a model. The hosted provider, its SDK dependency, its
`llm.effort` and `llm.use_fallbacks` settings and its API-key variable are gone.

A configuration that still names the provider or one of its settings is refused when it is loaded
(`LLMConfig._removed_provider`, `omop_agent/config.py`), with a message that says what to change.

## Consequences

* A site that used the hosted provider must choose and declare its own server. Its project is then
  gated like any self-hosted project: a privacy review until `llm.on_premises: true` is set.
* An `openai_compatible` server can still be remote (a tunnel, a gateway, a hosted API with the same
  interface). The privacy gate therefore stays, and the declaration is the operator's
  ([0002](0002-on-premises-is-declared.md)).

## Alternatives

Reading an old configuration as the default provider was rejected: the site's prompts would have
gone to a different server without anyone choosing it.
