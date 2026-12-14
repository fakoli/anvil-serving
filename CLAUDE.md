# CLAUDE.md — anvil-serving product context

## Product

Anvil Serving is one umbrella product with eleven explicit families: Model
Serving, Capability Gateway, Evaluation & Evidence, Anvil Forge, Anvil Voice, Anvil Media,
Anvil Scribe, Anvil Agent, Anvil Memory, Anvil Connect, and Control Plane & Fleet. The families share one package, CLI,
topology, safety/evidence contract, and release line. Anvil Forge, Anvil Voice, Anvil
Media, Anvil Scribe and Anvil Agent are first-class branded domains inside the umbrella, not
separate products.

The Capability Gateway family is an explicit capability meta-router,
implemented as a thin authenticated gateway. Repeatable local serving,
preflight and benchmark evidence, voice/media operations, and fleet control
remain separate authority domains. The gateway is not an intent-driven model
router.

Every routing surface is serving-engine agnostic. Chat, purpose-model, and
audio routes select declared aliases or model names, endpoints, dialects,
capabilities, readiness, and admission state. They never select on a runtime
brand, container image, quantization, weight format, or launch mechanism. Any
serving engine may back a route when its bounded adapter satisfies the declared
protocol and capability contract.

The gateway accepts Anthropic Messages, OpenAI Chat Completions, and the
supported stateless Responses subset. `[router.model_routes]` is the complete
chat vocabulary: one normalized caller alias maps to exactly one local tier.
Unknown or missing aliases return 404. A selected tier that cannot serve returns
an error; it is not replaced by another tier. The one exception is an explicit
`[router.unavailable_redirects]` entry, described under the routing contract.

A tier is either direct or an explicit set of 2–16 qualified equivalent
replicas on one host. Replica tiers require configured metadata. Round-robin
or capacity-aware selection chooses one ready, admitted member inside that
tier; it does not retry, substitute a model, or schedule across hosts. See
[replica configuration](docs/CONFIGURATION.md#qualified-same-host-replicas)
and [lifecycle limits](docs/cli/serves.md#replica-lifecycle-limits).

"Meta-router" names the authority split, not a model-selection algorithm. The
caller owns the requested capability alias; operator configuration owns the
single alias-to-tier mapping, endpoint or closed member set, and policy; and an opted-in inference
service owns only its mutable served-model metadata. The router validates and
projects those facts without changing the selected tier.

The gateway retains token authentication, protocol/tool translation, true
upstream SSE relay, readiness, admission control, and metadata-only
`DecisionLog` records. It also hosts deterministic purpose-model and audio
routes. It has no classifier, presets, policy/profile routing, residency
selection, fallback chain, cloud tier, response verifier, commit window, or
routing calibration loop. Its only fallback is the one-hop unavailable redirect
an operator declares per alias. Named media workflows may separately expose
explicit caller-selected quality profiles whose exact parameters remain locked
by that one workflow; those profiles never choose a route or substitute a
model.

Two dashboard surfaces exist and must not be conflated. **Anvil Workbench** is
this repository's built-in dashboard (`anvil-serving dashboard serve`,
`anvil_serving/observability/dashboard/`, loopback port 8768, UI titled "Anvil
System View"). **Grafana Fleet** is the separate private Grafana/Prometheus
stack in the operator's observability repository (Grafana loopback port 3001),
whose dashboards are titled "Fakoli · …". Documentation, tickets, and evidence
use these names; "the dashboard" alone is ambiguous.

## Reference topology

- **Primary Node / two equivalent RTX PRO 6000 Max-Q GPUs:** split mode admits
  compatible workloads independently on UUID-backed `dark-compute-a` and
  `dark-compute-b`. `dual-gpu-exclusive` mode admits exactly one declared TP=2
  serve on both cards and blocks every other GPU inference start.
- **Capability placement:** `llm.primary`, `llm.voice`, and `vision.*` remain
  capability aliases, not physical GPU classes. An unavailable backing serve
  never falls back to the exclusive model, and reaches another tier only
  through an explicitly configured unavailable redirect.
- **Companion Node:** OpenClaw Gateway and voice Realtime/proxy only. It is
  model-free in the reference topology. Mini loopback audio proxy ports forward
  to Dark; they do not host models.

`127.0.0.1` is host-relative. Never substitute `localhost` in URLs, examples,
or tests. Use private/tailnet addresses for cross-host traffic.

## Module map

```text
anvil_serving/
  cli.py                  CLI dispatch
  product_families.py     canonical product boundary and ordered journeys
  product.py              read-only product discovery CLI projection
  commands/               modular command families and deterministic registry
    registry.py           explicit decorated family assembly
    spec.py               command, option, policy, and manifest contracts
  serves.py               Docker/native-bound model lifecycle and GPU reservations
  service_runtime/        owner-checked launchd/Docker lifecycle and engine state
  models.py               model cache/source/recipe management
  preflight.py            endpoint functional qualification
  eval.py                 benchmark and evaluation commands
  benchmark.py            public benchmark compatibility facade
  benchmarking/           artifacts, specs, requests, evaluation, and runners
  controller.py           public authenticated-controller compatibility facade
  mcp.py                  public MCP compatibility and composition facade
  control_plane/
    authorization.py      explicit scoped node/fleet read authority
    controller/           persistence, security, HTTP, server, and CLI internals
    mcp/                  validation, security, protocol, runtime, and catalog
      tools/              explicit ordered tool-family implementations
  router/
    config.py             direct/replica topology, aliases, purpose/audio routes
    serve.py              deterministic chat relay backend
    front_door.py         auth, protocol endpoints, streaming
    availability.py       readiness cache/probes
    admission.py          concurrency controls
    replica_scheduler.py  bounded member scores; admission owns atomic reservation
    workloads.py          metadata-only in-flight request snapshots
    decision_log.py       metadata-only audit records
    discovery.py          configured alias advertisement
    dialects/             Anthropic/OpenAI translation
  observability/          bounded workload projections, fleet reads, dashboard
  voice/                  owned STT/TTS, bridge, Realtime operations
  media/                  named workflows, durable jobs, qualification, artifacts
  scribe/                 record-first dictation, rewrite profiles, memo history
  agent/                  glasses turns to declared agents, glasses events, MCP tool
```

The three compatibility facades remain supported import and entrypoint
surfaces. Their internal packages point toward shared foundations and domain
modules; internal modules do not import a facade to discover implementations.
MCP tool registration is an explicit ordered composition with direct
dictionary dispatch, not filesystem scanning or plugin discovery.

## Routing contract

```toml
[router.model_routes]
llm.primary = "primary-local"
llm.voice = "omni-local"
vision.ocr = "omni-local"
vision.general = "omni-local"
vision.video = "primary-local"
```

Aliases are lowercase after trimming; compatibility prefixes are not accepted.
They map only to local tiers. The tier's `model` is the concrete
upstream served model name and must not be confused with the public alias.

```toml
[router.unavailable_redirects]
llm.secondary = "llm.primary"
```

This optional table is the gateway's only fallback, and it is absent by
default. It maps a source alias to one other configured alias on a different
tier; a target is never itself a source. When a completed readiness probe
finds the source's direct tier not serving its model, the gateway binds the
request to the target once, before dispatch. It does so only if the caller's
credential already grants the target alias and the request fits the target's
own context, media, tool, and output limits. An operator quiesce or route hold,
a context, media, or tool refusal, rate limiting, replica capacity, a pending
probe, and any failure after dispatch never redirect. A redirected response
names the target alias as `model` and carries `X-Anvil-Redirected-From`. The
rule and what stays forbidden are in the
[ADR-0039 amendment](docs/adr/0039-capability-meta-router.md) and
[unavailable redirects](docs/CONFIGURATION.md#unavailable-redirects).

`engine`, `quantization`, runtime image, and engine-specific parameters are
deployment or observability metadata, not route-selection inputs. Engine-specific
launch flags, lifecycle operations, health/metrics parsing, and kernel tuning
belong in manifests, recipes, or bounded adapters behind the tier contract.
They may enrich readiness and evidence, but must not introduce implicit engine
preference, fallback, or model substitution. This applies equally when a tier
is backed by llama.cpp, NInfer, SGLang, vLLM, TensorRT-LLM, or another compatible
local engine. It also includes running Unsloth or an Unsloth-provided serving
stack: whether Unsloth supplies quantized artifacts, launch tooling, or the
upstream server, the router sees only the declared endpoint contract.

Embeddings and reranking route by exact configured model on their dedicated
endpoints. STT/TTS routes are operator-selected under `/v1/audio/*`. ComfyUI is
lifecycle-managed rather than a chat alias.

## Evidence boundaries

Readiness only establishes that a configured endpoint can receive traffic.
`eval preflight` and benchmark artifacts establish whether the endpoint is a
qualified capability. A configuration mapping never promotes a model. Publish
user-relevant benchmark results as dated findings with raw-artifact links and
the engine, hardware, quantization, context, concurrency, metrics, failures,
and caveats.

Every tracked file is public by default. Real topology, active/promoted route
assignments, GPU UUIDs, personal paths, and unsanitized working evidence belong
in the private operator repository selected through `ANVIL_SERVING_HOME`.
Credentials remain outside Git through environment or file-backed references.
Public examples and the packaged scaffold contain generic placeholders only.

## Working rules

User-facing operational workflows should be short, supported commands. If a
routine needs more than a couple of lines, build a command for it. Move repeated
options and non-secret environment settings into automatically loaded config;
load credentials from protected storage. Do not make users execute heredocs or
write shell wrappers for normal use. Review documentation against this rule.

1. Use only the Python standard library in `anvil_serving/` unless explicitly
   approved. The Mini-side remote MCP bridge is the approved exception: its
   source and lockfile live in `mcp_bridge/`, the official TypeScript MCP SDK is
   bundled into package data, and it requires Node.js 20+ only when remote MCP
   proxy mode is launched.
2. Secrets use declared environment references or protected, untracked secret
   files; configuration contains references, never literal credentials.
   Treat the private operator repository the same way: it tracks configuration,
   not credential values.
3. Return dictionaries from library code; CLI wrappers print.
4. Durable lifecycle, host, routing, voice, and benchmark operations belong in
   the `anvil-serving` CLI and, where useful, MCP/controller surfaces.
5. New Claude calls use the Claude Agent SDK, never the raw Anthropic SDK or a
   direct `api.anthropic.com` request. An explicitly configured local model route
   may use the harness's supported registered model client and credential resolver;
   it preserves the selected alias with no substitution, fallback, promotion,
   provider, or configuration change.
6. Do not claim a local qualification without recorded test evidence.

## Agent model strategy

This section describes the maintainers' development workflow, not a product requirement for users.

Use model depth at decision boundaries, then reduce it for bounded execution:

- Use **GPT-6 Astra with high reasoning** as the lead development agent for
  behavior-first PRDs, architecture, difficult debugging, and cross-cutting changes.
- Use **GPT-5.6 Terra with medium reasoning** for focused implementation with
  explicit acceptance criteria. Raise Terra to high for parser, router, migration,
  or edge-case-heavy work; use low or medium for mechanical changes and inventory.
- Review Terra work with Astra in a separate review session. Review Astra work
  with **GPT-5.6 Sol with high reasoning** or a human. A reviewer must also be
  independent from the model being evaluated and the author of its evidence.
- The trusted project defaults live in `.codex/config.toml`; named Codex roles
  live in `.codex/agents/*.toml`. Explicit task-level model selections take
  precedence. Keep Claude Code's provider configuration separate.
- Complete authorized work within the assigned scope. Reuse established user
  authorization; ask only when a missing decision materially changes the result
  or the requested action needs additional authorization. Preserve operational
  preview, confirmation, and human promotion gates.
- Delegate only concrete independent tasks when requested or when applicable
  instructions call for delegation. Keep concurrency bounded and do not create
  competing writers. Prefer PR-sized tasks and the lowest reasoning effort that
  passes independent verification; reserve higher efforts for demonstrated need.
- Report outcomes, relevant evidence, and remaining limitations in concise prose.
  Run the checks required by the affected surfaces once; broaden or repeat them
  only after changes, failures, or unresolved concerns justify it. Never use the
  model's own assessment as the acceptance gate.

See `docs/OPERATOR-SKILLS-AND-SUBAGENTS.md` for role discovery, overrides,
validation, and rollback.

## Documentation

- `README.md` — product framing and quick start
- `docs/PRODUCT-FAMILIES.md` — umbrella boundary and all eleven user journeys
- `docs/forge/DESIGN.md` — Anvil Forge architecture, CLI, schemas, and standalone-repo boundary
- `docs/META-ROUTER.md` — product category, authority model, and invariants
- `docs/ARCHITECTURE.md` — current request path and topology
- `docs/CONFIGURATION.md` — capability and metadata-authority configuration
- `docs/HOST-SERVICES.md` — supervisor/engine matrix, adoption, and portable lifecycle
- `docs/OPERATOR-PRIVACY.md` — public/private repository and evidence boundary
- `docs/THIN-CAPABILITY-GATEWAY.md` — meta-router request path and omissions
- `docs/OPENCLAW-INTEGRATION-SPEC.md` — harness ownership and capability aliases
- `docs/adr/0028-serving-benchmarks-and-thin-capability-gateway.md` — rationale
- `docs/adr/0039-capability-meta-router.md` — meta-router product decision
- `docs/adr/0042-anvil-serving-product-family-boundary.md` — umbrella/family decision
