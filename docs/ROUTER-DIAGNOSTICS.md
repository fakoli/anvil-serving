# Diagnose router requests and sessions

The gateway observes a request's route, admission, upstream relay, completion,
and usage without retaining its prompt or response. Use that evidence to
separate a slow response startup, a long completion, a context rejection, or a
client cancellation before inspecting the selected inference service.

## Follow a request

Save the response's `X-Anvil-Request-Id`. The gateway generates this unique
`req_` identifier; callers cannot choose it. It is present on authenticated
inference responses, including errors after authentication. Requests rejected
before routing may have an identifier without a terminal decision record.

```bash
anvil-serving router diagnose --request-id req_0123456789abcdef0123456789abcdef --json
```

Save connection defaults in `$ANVIL_SERVING_HOME/router-diagnostics.toml`
(default `~/.anvil-serving/router-diagnostics.toml`):

```toml
router_url = "http://127.0.0.1:8000"
auth_env = "ANVIL_ROUTER_TOKEN"
credential_env_file = "/etc/anvil-serving/router.env"
timeout = 5
```

The credential file is optional and must be explicitly declared; it is never
searched for in the shared home environment file. Keep it protected and outside
Git. `--config` selects another settings file. Explicit CLI options and process
environment values take precedence over saved defaults.

Without saved settings, the command uses `ANVIL_ROUTER_URL` (default
`http://127.0.0.1:8000`) and reads
the credential from `ANVIL_ROUTER_TOKEN`. `--router-url` selects an explicit
origin; `--auth-env` selects a different credential environment variable.
Credentials are never command-line values. HTTP origins must use a private or
loopback IP; DNS origins require HTTPS. Redirects and proxy environment
settings are ignored to keep the credential on the chosen origin.

This command performs only two bounded metadata GETs: request lookup and current
router status. It never sends a model request, reads payloads, or changes state.
Each response is capped at 128 KiB. `--timeout` sets the socket timeout for
each read, from greater than zero through 30 seconds (default 5); it is not a
total command deadline. Router status can be unavailable while the request
diagnosis remains useful.

The same record is available through authenticated
`GET /v1/requests/{request_id}`. Search bounded router logs for
`gateway_request_id=<id>`. The relay forwards the generated identifier as
`X-Request-Id` to its selected inference upstream, so a supporting engine can use
the same identifier in its logs. Upstream support is engine-specific and must
be verified; sending the header alone does not prove the engine logged it.

`X-Request-Id` remains a legacy caller correlation header. A valid supplied
value is preserved in `request_id`; absent or invalid values use the generated
identifier. `X-Anvil-Workbench-Run-Id` and `X-Anvil-Task-Id` remain bounded
optional lineage fields and are never forwarded upstream. Repeated legacy
caller IDs retain newest-match lookup semantics; use `X-Anvil-Request-Id` for
unambiguous diagnosis. The `req_` plus 32 lowercase hexadecimal characters
namespace is reserved for generated IDs: lookup never falls back to a caller
ID with that shape, including after the generated record is evicted.

## Read the measurements

Chat requests provide the phase, finish, usage-provenance, and output-limit
measurements below. Embeddings, reranking, and audio share the generated
correlation ID and terminal outcome; their phase measurements remain unknown.
Audio retains its measured total latency. Embedding/reranking records have an
unmeasured legacy `latency_ms: 0`; diagnosis reports that value as null.

| Field | What it proves | Limit |
| --- | --- | --- |
| `latency_ms` | Time from router backend entry to terminal relay outcome. | Excludes client upload, network transit to the router, and final client delivery. |
| `readiness_check_ms` | Time this request spent checking readiness, including a cached result. | Does not claim a fresh probe or engine queue duration. |
| `upstream_duration_ms` | Time in the selected upstream invocation and its consumed stream. | Includes transport and client backpressure; it is not pure GPU time. |
| `time_to_first_content_ms` | Time from backend entry to its first nonempty emitted content fragment. | Not universal TTFT: tool-only output can be null; buffered requests observe content only after the response arrives. |
| `finish_reason` | A normalized supported completion reason. | Unknown provider strings never become free text in evidence. |
| `usage` | Prompt/completion counts with independent `prompt_source` and `completion_source`. | `upstream` means reported by the selected service; `estimated` is a local approximation. Neither is a billing guarantee. |
| `output_limit` | Requested and effective limits and whether the router clamped them. | An upstream may impose additional limits. |

An absent measurement is null; a measured sub-millisecond duration may be zero.
Legacy records have unknown provenance. Current-buffer stats aggregate measured
phase samples and normalized finish counts; Prometheus gauges use model aliases,
never request IDs as labels. Eviction and process restart can reduce gauges.
`usage_sources` counts upstream, estimated, and unknown records separately for
prompt and completion totals. Interrupted text output is estimated from the
fragments observed before termination; an unknown count is not proof of zero
engine work. Buffer token totals mix known and estimated values and exclude
unobserved work.

`startup_dominated` means the first content observation occupied more than half
the recorded duration. `completion_dominated` means it did not. These are timing
descriptions, not engine root causes. A `length` finish suggests examining the
output ceiling and reasoning budget; it does not prove the visible answer was
complete. A tool-call finish identifies a protocol transition, not successful
tool execution or model quality.

A chat request refused because its direct tier failed the readiness check has
attempt reason `unavailable` (or `upstream_metadata_unavailable` for an
upstream-metadata tier). Its decision record, from
`GET /v1/requests/{request_id}`, `GET /v1/decisions`, or the persisted JSONL,
also carries `readiness_reason`, one of a closed set:

| `readiness_reason` | What the readiness check found |
| --- | --- |
| `health_http` | The health endpoint answered with a failing status. |
| `health_transport` | The health request failed in transport, for example a refused connection or a timeout. |
| `identity_http`, `identity_transport` | The model-identity request failed in the same two ways. |
| `identity_malformed`, `identity_oversized` | The identity response could not be used. |
| `identity_mismatch` | The service reported a different model than the tier declares. |
| `probe_pending` | Another request was probing the tier and no earlier result existed. |
| `probe_invalidated` | Readiness was invalidated while the probe ran, so its result was discarded. |
| `availability_check` | The readiness checker itself failed. |
| `upstream_metadata_model_count` | An upstream-metadata tier did not advertise exactly one model. |
| `upstream_metadata_model_invalid` | An upstream-metadata tier advertised an invalid model identifier. |
| `upstream_metadata_identity_mismatch` | Upstream `/props` reported a different model alias than `/v1/models`. |
| `upstream_metadata_context_missing` | An upstream-metadata tier did not report a usable context limit. |
| `upstream_metadata_output_limit_conflict` | The tier's configured output limit exceeded the upstream context limit. |

The status code or exception name behind a category is not recorded;
`GET /v1/health/tiers` reports the current one. The field is null on every
other record, including a replica-tier refusal and a quiesced tier (attempt
reason `quiesced`). The diagnostic envelope does not include it.

## Evidence boundaries

The diagnostic envelope is `anvil-router-diagnosis/v1`. `request` contains
allowlisted terminal evidence; `current_router` identifies the process observed
by a separate GET. The latter does not establish which configuration served an
earlier request. A not-found record may still be active, have been evicted,
fall outside retained history, or come from a router without request lookup.

The gateway stores no prompt, response text, tool arguments/results, audio,
transcripts, raw upstream errors, or arbitrary headers in these measurements.
It does not infer intent, replay requests, inspect an engine's logs, or choose
a replacement model. Continue a failure investigation with the owning managed
serve's bounded logs; a router symptom alone is not a root cause.

For persisted metadata, `server.decision_log_path` writes rotated JSONL. Request
lookup falls back to those retained files after buffer eviction or restart.
Those files are private runtime data and belong in neither repository. Reads
are bounded and report truncation; this is not an unbounded historical database.

## Follow a session or inspect a pause

```bash
anvil-serving router diagnose --active --json
anvil-serving router diagnose --session-id SESSION_ID --active --json
anvil-serving router diagnose --session-id SESSION_ID --json
```

The active view reads the existing workload registry and reports the phase,
elapsed time, time since upstream activity, admission wait and available token
counts. Estimates and engine-reported counts remain distinct. A session query
without `--active` searches retained terminal JSONL metadata. Each returns at
most 50 records. The HTTP API is `GET /v1/requests?active=1` or
`GET /v1/requests?session_id=SESSION_ID&history=1`.

Clients can supply a bounded opaque `X-Anvil-Session-Id`, or `X-Session-Affinity`
when the first header is absent. Managed Pi catalog sync enables Pi's session
affinity headers; the managed Pi egress proxy supplies its trusted session ID
automatically. Session IDs correlate
requests; they do not grant access or identify an authenticated client. Tool
execution happens in Pi between inference requests, so absence from the active
router view alone cannot diagnose a client-side pause.

New terminal records include the request-time routing configuration hash and
router package version. The hash covers routing configuration, not all server
settings. Older records can lack this identity and new measurements.

See [router reliability controls](ROUTER-RELIABILITY.md) for deadlines,
client budgets, engine metrics and optional trace export.

See [router commands](cli/router.md#diagnose), the
[observability API](THIN-CAPABILITY-GATEWAY.md#router-observability-api), and
[private networking](TAILSCALE-NETWORKING.md).
