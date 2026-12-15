# Product families and user journeys

Anvil Serving is one umbrella product for operating, qualifying, and exposing
local AI capabilities through explicit, reviewable contracts. It is broader
than the request router and narrower than a general orchestration platform.

The eleven families share a package and release cycle. Run `anvil-serving product families` for the
same map from installed code, or `anvil-serving product journey FAMILY` for an
ordered CLI journey.

## The boundary in one table

| Product family | Promise | Primary commands | Does not own |
| --- | --- | --- | --- |
| [Model Serving](#model-serving) | Discover, pin, start, inspect, switch, and stop local model serves. | `init`, `models`, `serves` | Caller capability choice or automatic promotion. |
| [Capability Gateway](#capability-gateway) | Expose exact aliases through one authenticated protocol boundary. | `router` | Intent classification, semantic model selection, or any fallback beyond one operator-declared unavailable redirect. |
| [Evaluation & Evidence](#evaluation-evidence) | Prove compatibility and retain comparison-safe evidence. | `eval` | Serve, route, or promotion mutation from a result alone. |
| [Anvil Forge](#anvil-forge) | Curate ToS-clean local trajectories into qualified, lineage-tracked LoRA adapters and candidate packages. | `datasets`, `forge` | Direct caller routing or bypassing human promotion gates. |
| [Anvil Voice](#anvil-voice) | Operate qualified STT, TTS, and realtime voice paths. | `voice` | Undeclared placement or hidden split-host fallback. |
| [Anvil Media](#anvil-media) | Run bounded named image/video workflows with durable jobs and artifacts. | `media` | Raw backend graphs, paths, installs, placement, or fallback. |
| [Anvil Scribe](#anvil-scribe) | Record dictation first, then rewrite it on demand with saved profiles and a private history. | `scribe` | Direct model-serve calls, unscoped credentials, or feeding memos to training or evaluation. |
| [Anvil Agent](#anvil-agent) | Talk to your own agents from smart glasses, and let them drive the HUD through one MCP tool. | `agent` | Client-held agent credentials, stored turns, or a microphone opened without the wearer's press. |
| [Anvil Memory](#anvil-memory) | Enroll people and bots, inspect banks and manage scoped permissions. | `memory` | General administration through consumer credentials or unrestricted access to content. |
| [Anvil Connect](#anvil-connect) | Publish local browser surfaces through one self-hosted, authenticated edge. | `connect` | Origin rewrites, loopback bypass, vendor-hosted identity, or exposure outside a rendered declaration. |
| [Control Plane & Fleet](#control-plane-fleet) | Resolve ownership, dispatch bounded operations, and expose fleet state. | `topology`, `controller`, `mcp`, `fleet`, `host`, and integration utilities | Resource-owner bypass, embedded secrets, or SSH-first operations. |

Every visible operational root command belongs to exactly one family in the
machine-readable command manifest. A journey may call a supporting command
from another family—qualification follows serving, for example—but that does
not transfer authority between the families.

## Model Serving

Model Serving owns model artifacts, reusable recipes, manifest-backed serve
lifecycle, GPU reservations, switching, and guarded promotion. A recipe can be
loaded and qualified without becoming caller-visible. A serve can be ready
without being routed.

1. Create a private operator scaffold with
   `anvil-serving init --out-dir <OPERATOR_HOME>`, then
   `export ANVIL_SERVING_HOME=<OPERATOR_HOME>` so every later command reads it.
2. Inspect pinned candidates with `anvil-serving models recipes list`.
3. Review lifecycle and reservation changes with
   `anvil-serving serves up --group <GROUP> --dry-run`.
4. Start only the reviewed group with the same command plus `--confirm`.
5. Inspect declared ownership and readiness with `anvil-serving serves status`.

Start with [Models & recipes](cli/models.md) and
[Serve lifecycle commands](cli/serves.md). Qualification and promotion remain
separate gates.

## Capability Gateway

The Capability Gateway owns authentication, exact alias resolution, dialect
translation, readiness, admission, streaming, and relay. Each accepted chat
alias selects one configured tier. Unknown aliases return 404; an unavailable
selected tier returns an error. It does not try another model.

1. Preview the declared router lifecycle with
   `anvil-serving router up --dry-run`.
2. Start the reviewed router with `anvil-serving router up --confirm`.
3. Inspect the installed service with `anvil-serving router status`.
4. Use `anvil-serving eval routed --help` to select the real-client acceptance
   contract for a caller-visible alias.

Read [Capability meta-router](META-ROUTER.md) for the authority model and
[Router commands](cli/router.md) for lifecycle and transition operations.

## Evaluation & Evidence

Evaluation & Evidence owns endpoint preflight, routed acceptance, capacity and
quality benchmarks, external evidence normalization, and durable run records.
Passing evidence supports a human decision; it never changes serving state on
its own.

1. Resolve the endpoint and checks with
   `anvil-serving eval preflight --tier <SERVE> --dry-run`. `<SERVE>` is a
   serve name from `anvil-serving serves status`, not a router tier id. For an
   endpoint you already run, replace `--tier <SERVE>` with
   `--base-url URL --model NAME`.
2. Execute the reviewed gate with the same command plus `--confirm`.
3. Choose the benchmark matching the claim through
   `anvil-serving eval benchmark --help`.
4. Review retained runs with
   `anvil-serving eval benchmark evidence list` before promotion.

See [Evaluation & benchmark commands](cli/eval.md) and the
[evidence methodology](benchmarks/methodology.md).

## Anvil Forge

Anvil Forge owns deterministic local trajectory curation, managed GPU
maintenance windows, isolated PEFT/Unsloth LoRA training, adapter lineage
registries, 3-arm A/B evaluation, and candidate FLARE/BF16 packaging. It emits
isolated `status = "candidate"` recipes (`anvil-serving.serve-recipes/v1`) and
never promotes a candidate to live routes automatically.

1. Preview dataset extraction, filtering, and FLARE SFT export with
   `anvil-serving datasets run --config <FILE> --dry-run`.
2. Inspect local GPU memory and managed recipe custody with
   `anvil-serving forge maintenance snapshot --json`.
3. Preview isolated LoRA fine-tuning inside a maintenance window with
   `anvil-serving forge train run --config <FILE> --dry-run`.
4. Audit registered adapter checksums and lineage with
   `anvil-serving forge adapters list`.
5. Preview 3-arm A/B comparison (live serve vs base BF16 vs LoRA) with
   `anvil-serving forge eval run --config <FILE> --dry-run`.
6. Preview offline weight merge, Ignition NVFP4/CSF export, and candidate
   recipe creation with `anvil-serving forge package run --config <FILE> --dry-run`.

See [Anvil Forge architecture and standalone design](forge/DESIGN.md),
[Datasets commands](cli/datasets.md), and [Forge commands](cli/forge.md).

## Anvil Voice

Anvil Voice is the STT, TTS, realtime proxy, voice-profile, sidecar, corpus,
and voice-benchmark domain. The aggregate lifecycle is only for co-located
ownership; split-host deployments operate audio and proxy owners explicitly.

1. Validate an explicit profile with
   `anvil-serving voice profiles validate --profile <PROFILE>`.
2. Review STT/TTS startup with
   `anvil-serving voice audio up --profile <PROFILE> --dry-run`.
3. Review realtime proxy startup separately with
   `anvil-serving voice proxy up --profile <PROFILE> --dry-run`.
4. Inspect the managed audio path with
   `anvil-serving voice audio status --profile <PROFILE>`.
5. Select an independent voice gate through
   `anvil-serving voice benchmark --help`.

See the [Voice pipeline](VOICE.md) and [Voice commands](cli/voice.md).

## Anvil Media

Anvil Media owns named workflow validation, exact bundle inventory and staging,
durable jobs, idempotency, cancellation, restart reconciliation, qualification,
opaque artifact metadata, recipe discovery and structured shot preparation.
Its compiler, workflow renderer and durable executor share the Media domain;
MCP/CLI adapters translate those operations. A caller selects one stable workflow id, version,
and declared quality profile. The family never accepts a raw ComfyUI graph,
model filename, filesystem path, installation request, host, or fallback list.

1. Discover qualification-gated workflows with
   `anvil-serving media capabilities`.
2. Verify exact assets with
   `anvil-serving media bundle inventory <WORKFLOW> --version <VERSION> --models-volume <VOLUME>`.
3. Check worker compatibility with
   `anvil-serving media workflow validate <WORKFLOW> --version <VERSION> --backend-url <URL>`.
4. Review a bounded submission by adding `--dry-run` to
   `anvil-serving media workflow run` with explicit workflow, version,
   parameters, principal, and backend URL.
5. Follow the durable record with
   `anvil-serving media job status <JOB_ID> --principal <ID>`, then inspect any
   opaque result through `media artifact inspect`.

Read [Media commands](cli/media.md) for the complete worker-to-artifact journey
and [ADR-0040](adr/0040-media-gateway-and-controller-authority.md) for the
gateway/controller authority split. [ADR-0045](adr/0045-media-recipe-planning.md)
records the recipe/planning boundary and its qualification requirements.

## Anvil Scribe

Anvil Scribe is record-first dictation. It saves the raw transcript of every
recording, rewrites it only on request with a saved profile on an allowlisted
target, and keeps the raw text and every rewrite in a private,
evaluation-excluded history. It is a client of Anvil Voice speech-to-text and
the Capability Gateway's chat aliases through one route-bound device key.

1. Check the config and its references with `anvil-serving scribe validate`.
2. Review the key it needs with `anvil-serving router keys create --help`.
3. Review the managed start with
   `anvil-serving serves up scribe --manifest <OPERATOR_HOME>/serves.scribe.toml --dry-run`.
4. Inspect the running container with
   `anvil-serving serves status --manifest <OPERATOR_HOME>/serves.scribe.toml`.

See [Scribe commands](cli/scribe.md) and
[ADR-0048](adr/0048-anvil-scribe-record-first-dictation.md). It serves both the
MemoMind glasses/phone plugin (see [MemoMind glasses](MEMOMIND-GLASSES.md),
coming soon) and the standalone cross-platform Anvil Scribe desktop app
(Rust + GPUI).

## Anvil Agent

Anvil Agent bridges a smart-glasses client to the operator's own agents. The
wearer talks or types to an agent and reads its reply on the HUD, and the agents
drive the glasses through one MCP tool, `memomind_glasses`, which shows cards,
runs a teleprompter or asks the wearer a question. Speech is transcribed
through the gateway with a route-bound key. Agent credentials stay server-side,
nothing is stored, and no microphone opens until the wearer presses.

1. Check the config and its references with `anvil-serving agent validate`.
2. Review the key it needs with `anvil-serving router keys create --help`.
3. Review the managed start with
   `anvil-serving serves up agent --manifest <OPERATOR_HOME>/serves.agent.toml --dry-run`.
4. Inspect the running container with
   `anvil-serving serves status --manifest <OPERATOR_HOME>/serves.agent.toml`.

See [Agent commands](cli/agent.md) and
[ADR-0049](adr/0049-anvil-agent-glasses-bridge.md). Its first client is a MemoMind glasses plugin; see
[MemoMind glasses](MEMOMIND-GLASSES.md) (coming soon).

## Anvil Memory

The serving owner enrolls people and bots, inspects bank health and
confirms grants or revocations on the management host. Anvil Connect supplies
human identity. The router checks each request against the current policy.
See [Memory owner commands](HINDSIGHT.md#owner-commands).

## Anvil Connect

Anvil Connect owns the browser edge for local surfaces: edge TLS under an
operator-issued PKI, OIDC login through the local identity provider, session
admission, signed identity handoff, reverse-tunnel transport, and per-resource
exposure contracts. Applications stay bound to loopback and unchanged; a
resource exists at the edge only when it is declared, rendered, activated, and
enrolled. The family never rewrites an origin, binds an origin wider than
loopback, or places identity under a hosted vendor.

1. Validate the closed deployment declaration offline with
   `anvil-serving connect validate --manifest <PATH>`.
2. Render and review the exact configuration plan with
   `anvil-serving connect render --manifest <PATH> --confirm`.
3. Activate selected managed targets with
   `anvil-serving connect up --manifest <PATH> --service gateway --confirm`.
4. Enroll a connector and approve its fingerprint independently with
   `anvil-serving connect init`, `connect identity`, and the admin approval.
5. Operate invitations, approvals, and principal resources through
   `anvil-serving connect admin`.

Read [Why Anvil Connect](CONNECT-OVERVIEW.md) for the product story,
[Anvil Connect](ANVIL-CONNECT.md) for the architecture, and
[Connect commands](cli/connect.md) for the complete journey.

## Control Plane & Fleet

Control Plane & Fleet owns topology and target resolution, bounded MCP and
controller dispatch, host readiness and repair, fleet parity/drift reports,
client reconciliation, observability, tailnet edge management, upgrades,
and the optional Workbench stack. Browser application access belongs to
[Anvil Connect](#anvil-connect). Normal operations flow through typed Anvil
surfaces. Verified SSH exists only as bounded recovery for commands that
declare it.

1. Check the install, its dependencies, and configured endpoint health with
   `anvil-serving doctor`.
2. Validate ownership offline with `anvil-serving topology validate`.
3. Inspect the command host with `anvil-serving host status`.
4. Probe the typed remote boundary with `anvil-serving controller status`.
5. Check package parity with `anvil-serving fleet version`.
6. Inspect the agent-facing catalog with `anvil-serving mcp tools` before
   reconciling a client.

Continue with [Control Plane & Fleet commands](cli/control-plane.md),
[Private networking with Tailscale](TAILSCALE-NETWORKING.md),
[Fleet commands](cli/fleet.md), [Host & setup](cli/host.md), and the
[Agent workbench](WORKBENCH.md).

## Cross-family handoffs

The normal promotion path deliberately crosses boundaries:

```text
Anvil Forge candidate package
  -> Evaluation & Evidence preflight / A/B gate
  -> human review
  -> guarded Model Serving candidate/promotion
  -> Capability Gateway acceptance
  -> Control Plane & Fleet parity and client checks
```

Voice and Media use the same pattern with domain-specific qualification. Scribe
and Anvil Agent consume Voice and Gateway capabilities through a scoped key; they never own them. No
arrow is an implicit fallback, auto-promotion, or transfer of authority.
