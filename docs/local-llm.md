# Running omop-agent on a self-hosted open-weight model (CPU)

omop-agent needs an LLM for four things: interpreting the source profile, drafting the ETL design,
choosing standard concepts for source codes, and the repair agent's tool loop. Since this version
the default is a **self-hosted open-weight model** served on your own machine through an
OpenAI-compatible API (`llm.provider: openai_compatible`). Prompts need never leave your
infrastructure. Once you declare that with `llm.on_premises: true`, no data goes to a third
party and the privacy review gate is not required (see "Privacy" below).

## Choosing a model for a CPU-only server

On a CPU, generation speed is set by memory bandwidth divided by the bytes read per generated
token. Mixture-of-experts (MoE) models read only their active experts per token, so a large MoE
model with few active parameters is both better and faster than a dense model of similar size.
Prompt processing (prefill) on a CPU runs at roughly 100 to 250 tokens per second, so long prompts
cost real time; see "Speed" below.

| Server RAM | Model | Licence | Weights (4-bit) | Notes |
|---|---|---|---|---|
| 96 GB or more | **gpt-oss-120b** (117B total, 5.1B active) | Apache 2.0 | ~63 GB (MXFP4) | **The default.** Mature support in llama.cpp, Ollama and vLLM; reliable JSON-schema output; reasoning level settable (low/medium/high). |
| 64 GB | Qwen3.6-35B-A3B (35B, 3B active) | Apache 2.0 | ~21 GB | Fast on CPU; weaker on long design answers. |
| 24-32 GB | gpt-oss-20b (21B, 3.6B active) | Apache 2.0 | ~12 GB | Same chat format as the 120b. Good for testing the set-up; check quality with `llm-check` and the demo before real use. |
| 160 GB or more | Qwen3.8-Flash-Next (125B, 6B active) | Qwen Community License | ~120 GB | Stronger on tool use than gpt-oss-120b in published benchmarks, but llama.cpp support was recent and unstable in November 2026. Re-evaluate once it is stable. |

These are the options as of November 2026. Open-weight models improve quickly: rather than trusting
this table, run `omop-agent llm-check` and the demo (below) on any candidate, and compare the
mappings and the design against the recorded reference answers.

Use a 4-bit quantisation (MXFP4 for gpt-oss; Q4_K_M or IQ4_XS for others). 8-bit is barely
better on these tasks and about twice as slow on a CPU.

## Serving the model

### llama.cpp (recommended for CPU)

Build `llama-server` from https://github.com/ggml-org/llama.cpp (or use the
`ghcr.io/ggml-org/llama.cpp:server-b13043` image, which `deploy/compose.yaml` pins by digest),
download the GGUF weights from Hugging Face, and run:

```bash
llama-server -m /models/gpt-oss-120b-MXFP4.gguf \
  --jinja -c 32768 -np 1 -t 32 --cache-ram 0 --host 127.0.0.1 --port 8080
```

Run on 2026-12-08 with gpt-oss-20b (`-t 4`) on a 4-core, 15 GB machine: `/health` answered
`{"status":"ok"}` and `omop-agent llm-check` passed 6 of 6 checks. Not run with the 120b.
Run again the same day on `llama-server` built from tag b13043 (commit 6606b17, the source
revision of the pinned image), on amd64, with gpt-oss-20b, `--jinja -c 32768 -np 1 -t 4`,
`LLAMA_ARG_CACHE_RAM=0` and `reasoning_effort: medium`: `llm-check` passed 6 of 6. The image
itself was not pulled or run here.

* `--jinja` uses the model's own chat template. It is required: without it llama-server does not
  return tool calls, and the repair agent cannot work.
* `-c 32768` is the context length. The design prompts are the longest the pipeline sends.
* `-np 1` serves one request at a time: omop-agent calls the model sequentially, and one slot
  gets the whole context.
* `-t` is the number of threads: the number of physical cores (not hyper-threads).
* `--cache-ram 0` turns off llama-server's extra prompt cache in RAM, which defaults to 8 GB on
  top of the model. On a machine sized for the model it can run the server out of memory: in a
  2026-12-08 run, gpt-oss-20b (12 GB) on a 15 GB machine was killed by the kernel during the design
  stage with the default, and stayed at 13.6 GB for four hours with `--cache-ram 0`. The prefix
  cache in the next point still works without it. Raise it only if RAM is well beyond the model's
  size.
* Keep the server on `127.0.0.1` (or a private address) and do not expose it to the internet. To
  require a key, give llama-server the key in its environment (`LLAMA_API_KEY`) or in a file only
  its user can read (`--api-key-file`), not with `--api-key` on the command line, where any user of
  the machine can read it in the process list; set `OMOP_AGENT_LLM_API_KEY` for omop-agent.
  omop-agent sends the key, or a user, password or query string written in `llm.base_url`, only
  over https, or over http to the same machine (`127.0.0.1`, `localhost`); with any other address
  it refuses to call the server unless the project sets `llm.allow_http_key: true`. For https to a
  server whose certificate your own certificate authority signed, set `llm.ca_file` to that CA's
  PEM file (a CA certificate with the usual extensions: Python checks them strictly); only that CA
  is then trusted. The bundle's `llm` service is reached over http inside the compose network, so
  its key (which the service requires) needs `llm.allow_http_key: true`.
* On a two-socket server, `numactl --interleave=all llama-server ...` (or llama.cpp's `--numa`
  options) is usually 20-30 % faster. [ik_llama.cpp](https://github.com/ikawrakow/ik_llama.cpp), a
  CPU-optimised fork with the same command line, is often faster still.
* llama-server caches the prompt prefix. omop-agent keeps each stage's system prompt identical
  across calls, so after the first call of a stage only the new part of each prompt is processed.

### Ollama

```bash
ollama pull gpt-oss:120b
ollama serve   # http://127.0.0.1:11434
```

Then set `base_url: http://127.0.0.1:11434/v1` and `model: gpt-oss:120b`. Ollama's default
context is small: set `OLLAMA_CONTEXT_LENGTH=32768` (or a `num_ctx` in a Modelfile).

### vLLM (if a GPU becomes available)

```bash
vllm serve openai/gpt-oss-120b --enable-auto-tool-choice --tool-call-parser openai
```

## Configuring omop-agent

```yaml
llm:
  provider: openai_compatible
  base_url: http://127.0.0.1:8080/v1   # llama-server; Ollama: http://127.0.0.1:11434/v1
  model: gpt-oss-120b                  # the name the server knows the model by
  reasoning_effort: medium             # gpt-oss: low | medium | high (unset: the server's default)
  # temperature: 0.2
  # max_tokens: 16384                  # longest answer
  # timeout_seconds: 3600              # one request; CPU answers can take many minutes
  # structured_output: json_schema     # json_schema | json_object | prompt
  # http_retries: 3                    # short blips (refused, quick drop, 429/502/503/504) are retried
  # structured_retries: 2              # invalid answers are sent back with the errors
  # extra_body: {chat_template_kwargs: {reasoning_effort: medium}} # anything else the server reads
  # record_dir: ./recordings           # keep the answers for replay and audit
```

How answers are kept to the pipeline's schemas:

* **Constrained decoding.** Every structured call sends its JSON Schema as `response_format`. The
  server compiles it to a grammar, so the model can only produce JSON of that shape.
* **Validate and retry.** An answer that still fails validation (a value out of range, a rule the
  grammar cannot express) goes back to the model with the validation errors, up to
  `structured_retries` times. Every attempt is in the call's record under `work/llm_calls/`.
* **Mechanical fixes.** Mistakes whose right answer follows from the CDM specification alone
  are fixed in code before validation, so a slow CPU model does not spend a revision call on
  them: a missing surrogate primary key gets `auto_id`, helper functions written `etl.try_...`
  get the `{etl}` schema placeholder, and a foreign key to another CDM table set to `0` (provider,
  care site, location) is left NULL. Each fix is listed under the spec's assumptions
  (`omop_agent/design/tidy.py`).
* **Code checks everything anyway**, as with any model: concept ids must exist in your
  vocabulary, spec expressions are parsed and `EXPLAIN`ed, and the repair agent's tools validate
  their input.

## Checking a model: `omop-agent llm-check`

```bash
omop-agent llm-check -c omop_agent.yaml
```

This uses synthetic prompts only, so it is safe before any review. It checks that the server
accepts every answer schema the pipeline uses, that the model maps three test codes correctly (one
of which has no right candidate), and that a tool call round trip works. It prints the time each
check took. Then run the demo end to end against the model:

```bash
omop-agent demo ./demo-local --db-url "$OMOP_AGENT_DB_URL" --provider openai_compatible \
  --llm-url http://127.0.0.1:8080/v1 --llm-model gpt-oss-120b
```

The demo's report shows whether the CDM passes the gate and how many repair iterations it
needed. Compare `demo-local/work/mappings/*.csv` and `etl_spec.yaml` with a replay run
(`--provider replay`) to see where the model differs from the reference answers.

## Speed

A rough guide for gpt-oss-120b on a recent two-socket Xeon or EPYC server (llama.cpp, 4-bit): about
15-20 generated tokens per second, and 100-250 prompt tokens per second. A project of the size of
the Nairobi HDSS needs on the order of 30-80 model calls (one annotation, one plan, one design
call per CDM table, one mapping call per 20-30 codes, and a few repair turns), so expect the
LLM-driven stages to take one to several hours on a CPU. That is fine for an ETL that is designed
once and reviewed by people, and the build, the checks and re-runs do not call the model.

The calls are independent of each other's timing, so a slow server only makes the stages slower.
Raise `timeout_seconds` if a single call (a large design table) times out.

When the server fails during a call:

* **Short blips are retried.** The same request is sent again after a refused connection, or a
  connection that dropped or an HTTP 429, 502, 503 (llama-server answers 503 "Loading model" while
  it loads) or 504 within 30 s of sending it: up to `http_retries` times (default 3), after 5, 10
  and 20 seconds (about 35 s in all), or the server's `Retry-After` (at most 60 s; llama-server
  sends none). A model restart that takes longer than that ends the call; the rerun resumes the
  design (below). Not retried: 400 (e.g. the prompt is longer than the context), 401/403, 500, a
  read timeout, or a drop after 30 s or more (the server had started on the answer and may fail
  the same way again, as a server killed for lack of memory on a large table does). The longest a
  call can take is about `timeout_seconds` plus `http_retries` × 90 s. Each retry is logged as
  `llm_http_retry` in `work/audit.jsonl`. Once a call found the server unreachable through its
  retries (`llm_server_down`), later calls on that run try once each, without waiting, until the
  server answers again, so the stages that carry on without the model are not slowed down.
* **A design that fails part-way resumes.** Each validated design answer is kept in
  `work/llm_answers/design/` (readable by its owner only) until the design is saved. The next
  `omop-agent run` or `omop-agent design` answers the requests it has already answered from
  there, logged as `llm_answer_reused`, and asks the model only for the rest. A failed
  `omop-agent design` is recorded as a pending redesign, so a plain `omop-agent run` continues it
  rather than building the old spec, unless `etl_spec.yaml` was written or edited since (e.g. by
  hand, after a draft failed for want of a model): then that spec is used. A request is reused
  only if it is identical: the same provider, configured model, `base_url`, request settings (temperature, reasoning effort,
  `extra_body`, `max_tokens`, `structured_output`), stage, key, system prompt, prompt and schema,
  and the same model the server reports serving (`GET /v1/models`, and llama-server's `/props`
  model file). If the server does not say which model it serves, nothing is kept. A changed privacy
  setting or note changes the prompts, so they are asked again. Server settings outside the request
  are not covered: the chat template, context size, and sampling defaults when `temperature` is
  unset. After changing those, start over with `omop-agent run --redesign` (or `--fresh`), which
  discards the kept answers.

## Privacy

With `provider: openai_compatible`, whether the privacy review gate applies depends on what the
operator declares, not on the server's address:

* `llm.on_premises: true`: the model runs on infrastructure you control, so prompts stay there.
  No review is required, and the mapping memory's remembered descriptions from other projects
  may go into prompts.
* unset or `false`: the review is required, and the remembered descriptions are
  left out of prompts. This holds whatever `base_url` is.

A local address does not prove the model is local. `127.0.0.1` can be an SSH tunnel to a rented
GPU; a private or dotless name can be a gateway or VPN to a hosted API. An Ollama cloud model
(a model name ending in `:cloud` or `-cloud`) runs in Ollama's cloud while being served through
the local Ollama API. Set `on_premises: true` only when the model itself runs on your machines.
`omop-agent status`, `llm-check` and the pipeline log print a warning (and never change the gate)
when a declared server has a public host or a cloud model name. They also say how to declare
it when the setting is missing.

The data-minimisation rules apply whatever the model: no patient rows, small-cell suppression,
identifier columns withheld, and the repair agent can only count.

## Improving quality: retrieval (RAG)

A smaller open model knows less than a frontier model, but much of what these tasks need is
looked up, not reasoned. omop-agent retrieves where it matters most:

* **Concept mapping is retrieval-first**: candidates come from your Athena vocabulary (exact,
  lexical and trigram search), and the model only picks among real candidates or asks for a
  re-search with better terms. It cannot invent a concept id.
* **The CDM conventions** for each target table (the field-level ETL conventions of the OMOP CDM
  v5.4 specification) are put into each design prompt.
* **The mapping memory** (`mapping.memory_path`) keeps every mapping a person approved, across
  projects. `omop-agent init` sets it to `~/.omop-agent/mapping_memory.sqlite` (in the Docker
  deployment `/srv/data/mapping_memory.sqlite`, shared by all projects), or to
  `$OMOP_AGENT_MAPPING_MEMORY`.
  * A term whose description reviewers already mapped (the same text after normalising case,
    spacing and punctuation; in the same source vocabulary; every reviewer chose the same
    concept; the concept is still a valid standard concept of a domain the field accepts) takes
    that concept with no model call. The decision says who approved it in which project, and it
    is UNCHECKED (method `memory`, confidence = the similarity of the term to the concept's name) for a reviewer to
    confirm; it is loaded into the ETL meanwhile when `mapping.use_unchecked_in_etl` is true.
    Set `mapping.memory_auto_approve: true` to approve such decisions without a reviewer.
  * For the other terms, the concepts reviewers chose for the three most similar remembered terms
    (in any source vocabulary) join the candidates, and the prompt lists them as reviewed
    examples; a line from another source vocabulary says so. They are a hint the model weighs. If
    it picks a concept that the memory offered and the term's own search does not score strongly,
    the mapping is UNCHECKED unless
    `mapping.memory_auto_approve` is true.
  * Local codes without a word of three or more letters ("1", "M") are never matched: they mean
    different things in different sources.
  * Only decisions a person approved are kept (a reviewer's own concept, or a suggestion approved
    in the web app), only for terms seen at least `privacy.min_cell_count` times, and each
    project's entries are replaced whenever its mappings are written, so a corrected mapping
    replaces the old one. With a model not declared on premises (no
    `llm.on_premises: true`), the remembered concepts are still offered but other projects'
    term descriptions are not put into prompts.
  * The memory is written by `map`, `apply-mappings` and `run`; `omop-agent mapping-memory` records
    the current project's reviewed mappings and shows the memory's size.
* **Planned**: semantic concept search (a small local embedding model and `pgvector`) so that
  candidates are found by meaning as well as spelling; approved designs from earlier projects
  retrieved as examples for the design stage; and the data-quality check descriptions and known
  fixes retrieved for the repair agent.

Retrieved text lengthens prompts, and on a CPU prompt processing is the slow part, so each
addition is measured against the demo and the HDSS test set before it is enabled by default.
