<div align="center">

<img src="https://github.com/fakoli/anvil-serving/blob/main/docs/assets/hero-anvil.png" alt="" width="320">

# Anvil Serving

> **Operate, qualify, and expose local AI capabilities through explicit contracts.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Source Version](https://img.shields.io/badge/source-3.7.0-blue.svg)](CHANGELOG.md)
[![Docs](https://img.shields.io/badge/docs-anvilserving.com-blue.svg)](https://anvilserving.com/)

[Get started](https://github.com/fakoli/anvil-serving/blob/main/docs/GETTING-STARTED.md) ·
[Choose a product journey](https://github.com/fakoli/anvil-serving/blob/main/docs/PRODUCT-FAMILIES.md) ·
[Browse benchmark evidence](https://github.com/fakoli/anvil-serving/blob/main/docs/benchmarks/index.md) ·
[Open the documentation](https://anvilserving.com/)

</div>

Anvil Serving combines eleven product families in one package. They share
a CLI, topology, safety contract, evidence policy and release schedule.
Each family has its own responsibility.

The result is a reproducible path from model artifact to qualified capability:
operate a declared serve, collect independent evidence, make a human-gated
exposure decision, and present callers with one exact endpoint. Anvil Serving
does not hide fallback, cloud escalation, model substitution, or automatic
promotion behind that path.

## Product families

| Family | User outcome | Primary commands |
| --- | --- | --- |
| **Model Serving** | Pin and operate reproducible model serves. | `init`, `models`, `serves` |
| **Capability Gateway** | Expose exact authenticated capability aliases. | `router` |
| **Evaluation & Evidence** | Prove compatibility and retain benchmark evidence. | `eval` |
| **Anvil Forge** | Turn local trajectories into qualified LoRA adapters and candidate packages. | `datasets`, `forge` |
| **Anvil Voice** | Operate qualified STT, TTS, and realtime voice paths. | `voice` |
| **Anvil Media** | Run bounded named image/video workflows with durable artifacts. | `media` |
| **Anvil Scribe** | Record dictation first, then rewrite it on demand with saved profiles. | `scribe` |
| **Anvil Agent** | Talk to your own agents from smart glasses, and let them drive the HUD. | `agent` |
| **[Anvil Memory](https://github.com/fakoli/anvil-serving/blob/v3.7.0/docs/HINDSIGHT.md#owner-commands)** | Enroll people and bots, inspect bank health and manage scoped access. | `memory` |
| **Anvil Connect** | Publish local browser surfaces through one self-hosted, authenticated edge. | `connect` |
| **Control Plane & Fleet** | Resolve ownership and operate declared hosts and integrations. | `topology`, `controller`, `mcp`, `fleet`, `host` |

The installed product map is read-only and machine-readable:

```bash
anvil-serving product families
anvil-serving product journey anvil-media
anvil-serving product journey control-plane-fleet --json
```

## Operating model

The Capability Gateway is an explicit **capability meta-router**: callers use a
stable capability alias, operators map that alias to exactly one tier, and the
selected inference service may report bounded facts about the model and context
it currently serves. The request path remains deliberately thin. There is no
request classifier, quality-profile router, semantic fallback, cloud
escalation, or hidden substitute model.

The reference topology has two equivalent RTX PRO 6000 Blackwell Max-Q GPUs.
In split mode, compatible LLM, Omni, voice, purpose-model, and ComfyUI workloads
reserve Compute A or Compute B independently. In `dual-gpu-exclusive` mode,
one explicitly declared TP=2 serve owns both cards and every other GPU
inference workload is offline. Capability aliases remain independent of that
placement. The gateway keeps authentication, dialect translation, streaming,
readiness, admission, and decision evidence consistent across those
capabilities. See [Product families and user journeys](https://github.com/fakoli/anvil-serving/blob/main/docs/PRODUCT-FAMILIES.md)
for each authority boundary and its ordered path.

## Capability meta-router contract

```toml
[router.model_routes]
llm.primary = "primary-local"
llm.voice = "omni-local"
vision.ocr = "omni-local"
vision.general = "omni-local"
```

Send one of those aliases as the chat `model`. Matching is case-insensitive
after trimming; compatibility prefixes are not accepted. `/v1/models` advertises the
configured aliases plus each alias's effective `context_window` and
`max_output_tokens`. A tier may keep its served model and context explicitly
configured, or opt into bounded metadata reported by its inference service.
The alias-to-tier route stays static in both modes. Unknown or missing chat
aliases return 404. An unavailable selected tier returns an exhaustion error,
not an alternate model.
The authenticated `/v1/models/capacity` endpoint joins declared model/GPU
capacity with bounded live engine telemetry; it does not operate a serve or
grant the router GPU-device access.
Related authenticated endpoints expose declared capabilities and fingerprints,
router build/config identity, bounded-buffer statistics, request traces, and
Prometheus gauges. See the
[router observability API](https://github.com/fakoli/anvil-serving/blob/main/docs/THIN-CAPABILITY-GATEWAY.md#router-observability-api).

Purpose models and audio are equally explicit: embeddings and reranking use
their configured model names on dedicated endpoints, while STT/TTS use
operator-configured audio routes. ComfyUI is lifecycle-managed rather than a
chat capability. Its named media workflows may publish bounded, caller-selected
quality profiles such as `draft`, `standard`, and `high`; each profile resolves
to exact parameters inside the same workflow and never selects another model,
host, backend, or provider. Durable media jobs report gateway-observed phase
latency, and image artifacts within the six-MiB binary transport bound can
return as native MCP image content.

The word **meta** describes the separation between a stable caller contract
and the mutable configuration behind it. It does not mean that Anvil Serving
chooses among models. The complete request path is:

1. The caller chooses a declared capability alias such as `llm.primary`.
2. Operator configuration maps that alias to exactly one tier: a direct
   endpoint or an explicit set of 2–16 qualified equivalent replicas on one host.
3. The tier supplies configured metadata. A direct tier may instead opt into
   bounded live metadata from its one inference service; replica tiers may not.
4. The router checks readiness and admission, selects one eligible member
   when replicas are configured, and relays once or fails closed. Round-robin
   and capacity-aware selection never choose a different model, tier, or host.

See [qualified replica configuration](https://github.com/fakoli/anvil-serving/blob/main/docs/CONFIGURATION.md#qualified-same-host-replicas)
and [member lifecycle limits](https://github.com/fakoli/anvil-serving/blob/main/docs/cli/serves.md#replica-lifecycle-limits).
The [workload activity view](https://github.com/fakoli/anvil-serving/blob/main/docs/WORKLOAD-VISIBILITY.md) adds bounded, read-only
node and fleet visibility without acquiring scheduling or lifecycle authority.

See [Capability meta-router](https://github.com/fakoli/anvil-serving/blob/main/docs/META-ROUTER.md) for the authority model and
the product decisions that keep dynamic metadata separate from dynamic route
selection.

## Quick start

Python 3.11+ is the only Anvil runtime prerequisite. Model serves additionally
need their declared engine: Docker and compatible hardware for container
recipes, or an installed MLX service on Apple Silicon macOS. A single-host installation can stay
entirely on loopback; the reference multi-device deployment also installs
Tailscale and follows [Private networking with Tailscale](https://github.com/fakoli/anvil-serving/blob/main/docs/TAILSCALE-NETWORKING.md).

```bash
pip install -e .
anvil-serving product families
anvil-serving init
anvil-serving serves groups
anvil-serving serves up SERVE_NAME --dry-run
anvil-serving serves up SERVE_NAME --confirm
anvil-serving serves mode status
anvil-serving router run
```

`init` writes the packaged operational manifests to `~/.anvil-serving`. It
detects NVIDIA GPU UUIDs with `nvidia-smi`, assigns stable Compute A and Compute
B roles, and resolves the host's Tailscale IPv4 address. Capacity is sorted
largest-first; equal-capacity cards use canonical UUID ordering so runtime-index
changes cannot swap the roles. Use `--compute-a-gpu-uuid` and
`--compute-b-gpu-uuid` to override discovery, `--no-detect-host` to keep
placeholders, `--out-dir` to choose another location, or `--single-model` for a
focused one-model scaffold. `serves up` is the canonical bring-up path for
models and other manifest-owned resources. Rerunning `init` leaves
content-identical files untouched; only changed files receive numbered backups
before replacement. Preview the resolved operation before confirming it.

With the selected serves running, call the gateway:

```bash
curl -s http://127.0.0.1:8000/v1/models
curl -s 'http://127.0.0.1:8000/v1/models/capacity?model=llm.primary&images=1&image_tokens=2048'
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"llm.primary","messages":[{"role":"user","content":"hello"}]}'
```

Use `anvil-serving eval preflight` before mapping a real model to an alias, and
record capacity and quality evidence with `anvil-serving eval benchmark`. A
mapping is an exposure decision, not a model promotion claim.

## Portable host services

Use `anvil-serving host services` to discover supervised services, inspect
process and engine state, read logs, and manage their lifecycle through the CLI
or typed MCP tools. The supervisor and serving engine are separate contracts:

| Platform | Implemented serving path |
| --- | --- |
| Windows | Docker |
| macOS | Native MLX through launchd, or Docker |
| Linux | Docker |
| NeoCloud: Vast.ai, Runpod | Provider lifecycle TBD |
| Cloud: AWS, Azure | Provider lifecycle TBD |

The new lifecycle has passed an isolated live macOS LaunchAgent smoke. Docker
adapters have simulated supervisor tests; live Docker lifecycle qualification
on Windows, macOS, and Linux remains pending.

After declaring the service and its topology owner in the private operator home:

```bash
anvil-serving host services discover
anvil-serving host services status
anvil-serving host services logs SERVICE_NAME --tail 100
anvil-serving host services up SERVICE_NAME
anvil-serving host services up SERVICE_NAME --no-dry-run --confirm
anvil-serving host services down SERVICE_NAME --no-dry-run --confirm
```

Mutations preview by default; applying requires both flags shown above.
`restart`, `enable`, and `disable` use the same contract. Existing macOS
Parakeet.cpp and Kokoro LaunchAgents can be adopted as legacy services without
restarting or migrating them. Native serves, recipes, and voice endpoints can
delegate lifecycle to a declared service binding. See
[Host-supervised services](https://github.com/fakoli/anvil-serving/blob/main/docs/HOST-SERVICES.md) for adoption, installation,
ownership, and the distinction between running, enabled, and ready.

## What it provides

| Surface | Purpose |
|---|---|
| `anvil-serving product` | Read-only family, boundary, and ordered-journey discovery. |
| `anvil-serving router run` | Authenticated Anthropic/OpenAI-compatible capability meta-router. |
| `anvil-serving serves` | Docker Compose and declared native-service lifecycle; Docker GPU reservations and split/exclusive TP=2 mode transactions. |
| `anvil-serving host services` | Supervisor discovery, adoption, state, bounded logs, and portable lifecycle through launchd or Docker. |
| `anvil-serving eval preflight` | Functional qualification of a concrete endpoint. |
| `anvil-serving eval benchmark` | Capacity and quality evidence collection. |
| `anvil-serving models` | Model cache, source, and serve-recipe management. |
| `anvil-serving voice` | Operator-owned STT/TTS, bridge, Realtime, and voice benchmark lifecycle. |
| `anvil-serving media` | Named image/video workflows, qualification, durable jobs, cancellation, and opaque artifacts. |
| `anvil-serving mcp serve` / `controller` | Structured same-host or private control-plane access. |
| `anvil-serving topology` / `fleet` / `host` | Ownership resolution, fleet parity/drift, and supported host utilities. |

The reference split-host control plane runs the controller in a dedicated
Linux `controller` image on the resource-owning inference node and exposes it
through host-owned Tailscale Serve. A separate model-free harness node runs
only the MCP stdio bridge used by OpenClaw.
That bridge bundles the official TypeScript MCP SDK and accepts both the
legacy initialize era through `2025-11-25` and the stateless `2026-07-28`
era. Its authenticated downstream connection to the resource owner is pinned to
`2026-07-28`; the controller itself never exposes a legacy endpoint. Remote
MCP proxy mode therefore requires Node.js 20+, while the Python router,
controller, and ordinary CLI remain stdlib-only.

## Documentation

- [Start here for the next internet model recipe](https://github.com/fakoli/anvil-serving/blob/main/START_HERE.md)
- [Getting started](https://github.com/fakoli/anvil-serving/blob/main/docs/GETTING-STARTED.md)
- [Private networking with Tailscale](https://github.com/fakoli/anvil-serving/blob/main/docs/TAILSCALE-NETWORKING.md)
- [Product families and user journeys](https://github.com/fakoli/anvil-serving/blob/main/docs/PRODUCT-FAMILIES.md)
- [Capability meta-router](https://github.com/fakoli/anvil-serving/blob/main/docs/META-ROUTER.md)
- [Architecture](https://github.com/fakoli/anvil-serving/blob/main/docs/ARCHITECTURE.md)
- [Configuration](https://github.com/fakoli/anvil-serving/blob/main/docs/CONFIGURATION.md)
- [Host-supervised services](https://github.com/fakoli/anvil-serving/blob/main/docs/HOST-SERVICES.md)
- [Public product and private operator state](https://github.com/fakoli/anvil-serving/blob/main/docs/OPERATOR-PRIVACY.md)
- [Meta-router request path](https://github.com/fakoli/anvil-serving/blob/main/docs/THIN-CAPABILITY-GATEWAY.md)
- [CLI reference](https://github.com/fakoli/anvil-serving/blob/main/docs/CLI.md)
- [Operator playbooks](https://github.com/fakoli/anvil-serving/blob/main/docs/OPERATOR-PLAYBOOKS.md)
- [Split-host remote-control example](https://github.com/fakoli/anvil-serving/blob/main/examples/primary-node/REMOTE-CONTROL.md)
- [Voice pipeline](https://github.com/fakoli/anvil-serving/blob/main/docs/VOICE.md)
- [Anvil Media commands](https://github.com/fakoli/anvil-serving/blob/main/docs/cli/media.md)
- [Benchmarks](https://github.com/fakoli/anvil-serving/blob/main/docs/benchmarks/index.md)
  - [Context, agentic, and SWE benchmark jobs](https://github.com/fakoli/anvil-serving/blob/main/docs/benchmarks/context-agentic-swe.md)
  - [RTX PRO 6000](https://github.com/fakoli/anvil-serving/blob/main/docs/benchmarks/hardware/rtx-pro-6000.md)
  - [RTX 5090 historical measurements](https://github.com/fakoli/anvil-serving/blob/main/docs/benchmarks/hardware/rtx-5090.md)
- [Benchmark run catalog](https://github.com/fakoli/anvil-serving/blob/main/docs/benchmarks/runs.md)
- [OpenClaw integration](https://github.com/fakoli/anvil-serving/blob/main/docs/OPENCLAW-INTEGRATION-SPEC.md)
- [ADRs](https://github.com/fakoli/anvil-serving/blob/main/docs/adr/README.md)

## Security and operating boundaries

- Treat every tracked file as public. Keep real topology, active promotions,
  machine paths, and working evidence in a private operator repository selected
  through `ANVIL_SERVING_HOME`.
- Use `127.0.0.1`, never `localhost`, for same-host URLs.
- Prefer Tailscale Serve to project selected loopback services into the
  tailnet. Use least-privilege grants for network reachability and keep router
  or controller authentication enabled on every published path.
- Store credentials only through environment-variable references.
- Treat readiness and preflight as different checks: readiness says a serve can
  receive traffic; preflight and benchmark evidence establish whether it should.
- The dedicated harness node is model-free in the reference topology. A local
  proxy port that forwards to another owner does not make the harness a model
  serving host.

See [SECURITY.md](https://github.com/fakoli/anvil-serving/blob/main/SECURITY.md) for the threat model and reporting policy.
