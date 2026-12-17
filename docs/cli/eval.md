# Eval

Use `anvil-serving eval` to validate and benchmark one explicit served model.

## Preflight

Run `eval preflight` before benchmarking a new serve or changed engine recipe.
It checks the explicit endpoint and served-model identifier without changing
the gateway's alias map.

Use `--temperature 1` when the endpoint requires nonzero sampling. The default
is 0; finite values from 0 through 2 are accepted. Every probe uses the selected
value, and both the dry-run plan and result record it under `sampling`.
The control-plane `preflight_probe` MCP tool accepts the same `temperature`
range and forwards it to this command.

With `--output`, failed request attempts remain in the `preflight/v2`
`observations` list with `status: request_failed`, `passed: false`, elapsed
`seconds`, `error_type`, and `error_message`. The shared operator redactor
removes recognized secret forms and the supplied API credential before the
message is capped at 2,048 characters; `error_message_truncated` records that
cap. These records contain no invented finish reason or response token counts.
`request_index` is the zero-based index within the tools batch, not a global
request ordinal. Other checks use their test/stage name, including separate
initial and continuation stages for tool results. Observation order can follow
concurrent completion order. An exception type describes the caller's failure;
inspect the owning serve logs before assigning a cause.

For a tool-call gate after a genuinely long prompt, include `long-tools` and
set the nominal calibration target. The gate succeeds only when the endpoint
reports at least 100,000 actual prompt tokens and returns the expected
schema-valid call:

```powershell
anvil-serving eval preflight `
  --base-url http://127.0.0.1:30000/v1 `
  --model MODEL `
  --checks smoke,json,tools,long-tools `
  --long-tool-ctx 131072 `
  --confirm
```

For models whose native template requires it during reasoning-plus-tool calls,
`--force-nonempty-content` requires `--thinking-mode enabled` and sends the
typed `chat_template_kwargs` pair. The preflight artifact and dry-run plan
retain that requested pair; a successful request remains endpoint evidence,
not proof that a different model family honors the same control.

For a bounded tool-protocol diagnosis, `--tool-choice-mode required` applies
only to requests expected to emit `get_weather`; the tool-result continuation
is deliberately unforced so it must produce its final text normally. `auto` is
the default. `--seed` accepts a signed 64-bit value and applies to tool-protocol
requests only; the artifact records that scope. `--capture-tool-transport` is
an explicit opt-in that saves up to 1 MiB of each nonstreaming tool response,
its exact request JSON, HTTP status, hashes, and whitelisted request-ID headers.
It never records authorization headers. Raw SSE transport capture is unsupported
and is labeled as such in streaming-tool evidence. Client-side capture cannot
correlate a terminal engine event; it records that limitation rather than
inventing one. Captured bodies can contain prompts or echoed content: retain
them as protected operator evidence and complete a privacy review before any
publication. Tool-call results use the recorded `tool-call/v2-exact-weather`
oracle; older artifacts retain their historical oracle and are not rescored.

## Routed client evaluation

Use `eval routed` after direct preflight when a candidate must be exercised
through an existing router alias and the real OpenClaw or Hermes harness. The
command does not install a router profile, change a client default, or promote
the candidate. Before invoking either client, it reconciles the local OpenClaw
and Pi catalogs from the router's authenticated capability contract and
restarts OpenClaw once for a newly observed router configuration hash. Hermes
receives the same context and output limits through the router's standard
`GET /v1/models` discovery response. The agent calls still use
invocation-scoped model overrides and write one fail-closed evidence artifact.

The router identity, readiness, tier configuration fingerprint, router
configuration hash, capacity context, and `/v1/models` discovery context are
checked before reconciliation. Eval then requires the sanitized reconciliation
receipt to name that exact router hash and alias context, re-reads the router,
and refuses client calls if the hash changed during the transaction. OpenClaw
must additionally report that exact context and the requested winner with
`fallbackUsed=false`. Hermes must record the expected provider and model in its
usage artifact. Each client must use its real shell tool to read a temporary
random nonce that is absent from the prompt, then continue with that exact tool
result. A matching answer from a fallback model or an answer that was merely
copied from the prompt is therefore a failure.

```powershell
anvil-serving eval routed `
  --base-url http://127.0.0.1:8000/v1 `
  --model llm.primary `
  --api-key-env ANVIL_ROUTER_TOKEN `
  --expected-served-model SERVED_MODEL `
  --expected-config-fingerprint CONFIG_ID `
  --expected-router-config-sha256 ROUTER_CONFIG_SHA256 `
  --min-context-tokens 250000 `
  --clients openclaw,hermes `
  --output artifacts/routed-client-eval.json `
  --confirm
```

Use `--dry-run` to inspect the client overrides and credential-variable name
without sending a router request, starting a client turn, or writing evidence.
Run this command on the host that owns the selected client harnesses. The
default Hermes selector is `anvil`; its normalized usage-provider identity is
`custom` and can be changed explicitly with `--hermes-expected-provider`.
`--no-harness-sync` is an explicit diagnostic escape hatch: the router and
real-client gates still run, but eval does not repair a stale OpenClaw/Pi
catalog. A normal qualification should leave reconciliation enabled because
the resulting catalog change makes local client limits truthful to the active
router; it is an exposure synchronization, not a model promotion.

When the operator shell is on another host, dispatch the same command to the
declared gateway owner through its controller:

```bash
anvil-serving eval routed \
  --target host:client-gateway \
  --transport controller \
  --base-url http://100.64.0.10:8000/v1 \
  --model llm.primary \
  --api-key-env ANVIL_ROUTER_TOKEN \
  --expected-served-model SERVED_MODEL \
  --expected-config-fingerprint CONFIG_ID \
  --expected-router-config-sha256 ROUTER_CONFIG_SHA256 \
  --min-context-tokens 250000 \
  --clients openclaw,hermes \
  --confirm
```

Controller dispatch sends only the credential environment-variable name. The
owning controller must expose the typed `routed_eval` operation and its
topology transport must allow `eval-routed`. Live evidence defaults to the
owning host's private `~/.anvil-serving/evidence/routed-eval/` directory;
remote `--output` values are confined to that tree. This transport performs
the same router-hash, catalog, real-client, and no-fallback gates as a local
run; it is not a reduced remote smoke.

## Benchmark

| Command | Purpose |
| --- | --- |
| `eval preflight` | Run functional compatibility checks against an endpoint. |
| `eval routed` | Reconcile router-derived client limits, then verify one alias through real OpenClaw and Hermes turns. |
| `eval benchmark context` | Run durable context-degradation jobs on a registered worker. |
| `eval benchmark agentic` | Run deterministic agentic and recovery jobs. |
| `eval benchmark swe` | Run pinned mini-SWE-agent plus the official SWE-bench grader. |
| `eval benchmark capacity` | Measure throughput and latency. |
| `eval benchmark stability` | Replay bounded mixed-load scenarios with separate runtime, coverage and retrieval evidence. |
| `eval benchmark multimodal` | Run a hash-pinned image/video/mixed-media corpus. |
| `eval benchmark quality` | Run a repeatable quality suite with retained evidence. |
| `eval benchmark external` | Import and compare advisory external benchmark priors. |
| `eval usage` | Summarize local evaluation usage. |

The multimodal runner admits at most four images and one video per corpus case
by default. When qualifying a recipe with higher engine-side media limits,
raise only the recorded corpus ceilings with `--max-images-per-request N`
(maximum 64) and `--max-videos-per-request N` (maximum 16). Both selected
ceilings are retained in the evidence artifact; they do not change the serving
recipe or router policy.

For crash reproduction and controlled configuration investigation, see
[Runtime stability](../benchmarks/runtime-stability.md). Its scenario-file
workflow previews offline and requires `--confirm` before generating traffic.
Native stability artifacts are diagnostic and never enter throughput rankings.

Capacity runs use a deterministic context plan by default. Keep the seed,
request count, concurrency, context policy, completion cap, and endpoint recipe
identical when comparing candidates:

```powershell
anvil-serving eval benchmark capacity `
  --base-url http://127.0.0.1:30002/v1 `
  --model MODEL `
  --engine vllm `
  --gpu <gpu-label> `
  --requests 100 `
  --concurrency 8 `
  --ctx-tokens 4096 `
  --max-tokens 512 `
  --temperature 1.0 `
  --top-p 0.95 `
  --response-words 256 `
  --controlled-output-policy strict `
  --prompt-cache-mode unique `
  --request-canaries `
  --seed 0 `
  --output artifacts/capacity.json `
  --confirm
```

`--temperature` accepts a finite value from 0 through 2; `--top-p` accepts a
finite value greater than 0 through 1. Both are optional for capacity and
quality. Without `--temperature`, the existing 0.0 request behavior remains;
without `--top-p`, no `top_p` field is sent. Artifacts retain requested,
effective, and sent sampler values. Comparison and recipe reporting bind those
values, so runs with different or unrecorded sampling are not comparable.

The capacity artifact records the requested context distribution, the sampling
seed, engine/hardware target, completed and failed requests, sanitized failure
classes, and how output tokens were counted. Measurement protocol `capacity-v3`
uses exact `usage.prompt_tokens` and `usage.completion_tokens` to retain
per-request and aggregate TTFT, effective prefill rate, generation duration,
decode rate, TPOT, the backward-compatible mean-inter-token-latency proxy, E2E
latency, and token counts. TPOT and `mean_inter_token_latency_ms` are the same
request-level mean (`generation / (completion tokens - 1)`), not raw
token-arrival ITL.
Effective prefill includes queueing, scheduling, prompt processing, and
first-token work; it is not a kernel-only measurement. When exact usage is
unavailable, token-derived rates are null and content-chunk rate is retained
only as a diagnostic.

`--controlled-output-policy observe` is the backward-compatible default. It
records requested/observed word counts, extra words, capture completeness, and
exact adherence but does not fail a non-exact response. Use `strict` for
finalist comparisons; it requires nonzero `--response-words` and excludes a
non-exact or capture-truncated response from performance metrics. The visible
validation capture is capped at 8,192 characters. With
`--request-canaries`, the response must begin with its own marker and contain
no other `ANVIL_REQ` marker. Failed and contract-invalid responses retain
sanitized timing and token/finish metadata, never prompts or full response
bodies. An incomplete population is marked `performance_eligible: false` and
does not publish aggregate `throughput_tok_s`.

When two independent replicas share one physical host clock, give both runs
the same public-safe `--clock-domain-id` and the same
`--configuration-fingerprint sha256:<64-lowercase-hex>` for the normalized
configuration. The artifacts retain nanosecond Unix timestamps, but the
combiner treats them as aligned only when the clock-domain identifiers match;
never reuse one across hosts. The fingerprint is a declared identity binding,
not independent attestation.

Legacy replica artifacts without these fields remain usable as bounded
evidence when they share the same whole-second UTC start and finish buckets.
Their aggregate reports wall-time and throughput ranges, uses the conservative
lower bound in `metrics.throughput_tok_s`, and labels missing identity or modern
output-validation proof. See [Repeatable campaigns](../benchmarks/repeatable-campaigns.md).

Quality runs require an explicit built-in suite or an externally authored suite
file plus stable candidate and configuration identities:

Unbudgeted quality checks default to **32,768 output tokens per attempt**.
The endpoint shares that limit between reasoning and visible output
(256 + 32,512). Omit both flags to preserve suite allocations. A check with
only a visible allocation or legacy `max_tokens` keeps that cap. With only
reasoning headroom, the visible allocation defaults to 256. CLI flags override
the corresponding suite fields, including explicit zero headroom.

Use `--dry-run` to inspect the default split and `quality.item_max_tokens`
for external checks. On a smaller endpoint, choose a cap that leaves space
for input and the context margin. For example, use
`--visible-answer-tokens 256 --reasoning-headroom-tokens 7936` for 8K.
Quality context probes share the same allocations. Capacity tests use
`--max-tokens` independently.

```powershell
anvil-serving eval benchmark quality `
  --base-url http://127.0.0.1:30002/v1 `
  --model MODEL `
  --candidate-id MODEL `
  --config-id vllm-primary-v1 `
  --suite-file suites/quality.json `
  --temperature 1.0 `
  --top-p 0.95 `
  --output artifacts/quality.json `
  --confirm
```

Use `--dry-run` to resolve and validate either workload without probing the
endpoint or writing an artifact. Flags take precedence over a referenced serves
manifest, which takes precedence over the bundled reference manifest. A direct
target requires both `--base-url` and `--model`.

The context, agentic, and SWE family root is the plan/dry-run surface; each
family also provides explicit `prepare`, `preflight`, `submit`, `status`,
`logs`, `cancel`, and `artifact` operations. Submission is
durable and launches an isolated worker process; `--detach` returns after that
launch. Use the controller transport for a registered remote worker rather
than SSH. The complete specification, profile costs, evidence semantics, and
examples are in [Context, agentic, and SWE benchmark jobs](../benchmarks/context-agentic-swe.md).

## Benchmark evidence

For durable benchmark jobs, put `"budget_mode": "deployment"` in the saved
specification's `parameters` when qualifying the deployed output allowance,
then run the usual `eval benchmark aider preflight --spec job.json` (or the
selected suite's preflight). The worker repeats this shared gate before
inference. Deployment mode rejects an unknown endpoint output cap, a profile
completion cap that differs from it, or unknown context headroom. It never
raises or clamps the pinned profile's budget automatically.

The default `"budget_mode": "fixed"` preserves historical profiles and labels
them `fixed_budget_diagnostic`; a 16K diagnostic against a 32K endpoint does not
qualify the endpoint's full output allowance. Both modes reject output budgets
that leave no prompt context and unsupported reasoning efforts when the
selected model advertises its supported efforts. Missing reasoning metadata is
not proof that the server honors the requested effort.

Preflight records reasoning effort separately from the total output cap,
remaining prompt capacity, and effective job deadline. `max` reasoning effort
is not a numeric reasoning reservation: output tokens include reasoning and
visible output. Actual prompt fit still requires per-request token counts;
completion within the deadline requires workload-specific timing evidence.
Record `finish_reason=length` as generation-limit exhaustion alongside the independent
task grade, not as proof of a coding-quality regression. A changed budget needs
a separately identified run; do not rewrite historical results or retry until
a desired grade appears.

For a known input bound, save `"prompt_tokens": N` in `parameters`. Preflight
rejects a declared prompt plus output cap that exceeds the configured context;
this declaration does not measure later prompts. It reports the profile and
effective deadlines, transport-call/retry limits and Aider's two permitted
coding attempts separately. Transport calls include retries and other model
calls, so their limit is not an attempt count. Unknown prompt fit and deadline
adequacy remain explicit warnings; no reasoning-token or answer reserve is
implied.

Aider results retain `output_budget` independently of the task grades and
global budget. A `length` finish is classified as `budget_exhausted` with
`scope="response_generation_limit"`; it does not uniquely identify the output
cap as the cause. `output_cap_reached` compares reported completion tokens with
the configured cap when both are known. `visible_tokens` remains null because
completion minus reasoning tokens is not a measured visible-answer count;
that subtraction is separately named `non_reasoning_tokens`. Responses are
not attributed to a task or coding attempt without a trustworthy binding.

To reuse an exact qualified Aider oracle, put its prior preparation receipt
and SHA-256 in the saved job specification:

```json
{
  "parameters": {
    "aider_oracle": {
      "receipt_path": "/srv/benchmarks/prior/aider/preparation/receipt.json",
      "sha256": "<SHA-256 of the exact prior receipt>"
    }
  }
}
```

Submit the complete saved specification with
`anvil-serving eval benchmark aider submit --spec job.json --confirm`.
The worker and campaign preparation use the same selection. Standalone
`eval benchmark aider prepare` also accepts `--aider-oracle-receipt` and
`--aider-oracle-receipt-sha256`. Selection verifies the immutable image, full
package inventory, source/tasks and build inputs, then runs a fresh six-language
starter/reference oracle with the current adapter. It does not pull, retag or
rebuild the selected image. The original receipt remains unchanged; a new
receipt binds the current adapter and qualification separately, including on
later reuse after an adapter update. Different historical package inventories
remain different environments.

Managed isolated Python probes use `-I -B`; isolated mode ignores an inherited
bytecode environment setting. Prepared-environment validation still hashes all
files, including bytecode and interpreter bytes. Added bytecode or changed
source fails validation instead of being excluded from custody.

Run preflight before a benchmark and retain artifact identity, endpoint, served model, hardware,
engine, quantization, context, concurrency, failures, and caveats. Evaluation never changes a
capability alias or serve automatically.

A nonzero exit means the requested workload did not complete or satisfy its
gate. A stream without visible content is a failed request; it is not rewritten
as a successful zero-TTFT completion.

## Benchmark recipe report

Render the [measured recipe finder](../benchmarks/recipe-results.md) from a
reviewed catalog and native capacity artifacts. The command is offline and
does not call a model. Numeric values, request counts, workload conditions,
and source SHA-256 values come from artifacts; strengths, limitations, and
recipe selection are reviewed catalog annotations.

```powershell
python -m anvil_serving.cli eval benchmark report docs/benchmarks/recipe-catalog.json --root . --output docs/benchmarks/recipe-results.md --confirm
python -m anvil_serving.cli eval benchmark report docs/benchmarks/recipe-catalog.json --root . --output docs/benchmarks/recipe-results.md --check
```

Without `--output`, Markdown is written to stdout. Use `--format json` for
the compact resolved report without prompts or full responses. `--check`
fails when the generated file differs, including after a source artifact or
catalog edit. Files must stay within `--root`; outputs cannot overwrite an
input. Publication workflow: [Repeatable campaigns](../benchmarks/repeatable-campaigns.md).

## Benchmark records

List every dated finding as one `anvil-serving.benchmark-record/v1` record:
model, engine, quantization, hardware, context, concurrency, decision, and
the core fields the retained evidence does not record. Records are read-only
projections of the finding and its artifact set; the
[benchmark results page](../benchmarks/results.md) renders the same index.

```bash
anvil-serving eval benchmark records
anvil-serving eval benchmark records --record 2026-11-03-rtx5090-campaign
anvil-serving eval benchmark records --format json > records.json
```

`--root` defaults to `docs/findings`. The command is offline and does not
call a model.

## External benchmarks

External benchmark records are advisory priors. Keep their source and snapshot
provenance separate from locally recorded preflight and benchmark evidence.
