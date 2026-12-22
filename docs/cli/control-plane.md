# Control Plane & Fleet

[Product families](../PRODUCT-FAMILIES.md#control-plane-fleet) ·
[CLI overview](../CLI.md) · [Fleet](fleet.md) · [Host & setup](host.md)

This family declares where operations belong, exposes bounded typed dispatch,
connects operator harnesses, inspects hosts and fleet state, and publishes
reviewed tailnet routes. None of it sits in the gateway request path: routing
remains a Capability Gateway operation, and resource owners retain lifecycle
authority.

## Choose a workflow

| Goal | Start here | Then |
| --- | --- | --- |
| Check deployment ownership | `topology validate` | Use `topology show` for the declaration or `topology resolve` for one command. |
| Check package parity | `fleet version` | Resolve skew or missing installations before a coordinated release. |
| Check operator-state drift | `fleet drift --repo PATH` | Review exact per-host file differences; do not copy one host's home onto another. |
| Update OpenClaw integration | `harness sync openclaw --dry-run` | Apply with `--confirm`, then check `harness status openclaw`. |
| Refresh Mini model limits | `harness sync clients --dry-run` | Review the exact router hash and per-alias limits, then apply with `--confirm`. |
| Give Hermes bounded media generation | `harness sync hermes-media --dry-run` | Review the profiles, skill digest, and eight-tool allowlist; apply with `--confirm`, then require an empty second preview. |
| Connect an MCP client locally | `mcp tools` | Configure the client to run `mcp serve` over stdio. |
| Operate a split host | `controller serve` | Probe it with `controller status`, then point `mcp serve` at it. |
| Diagnose a declared Docker controller | `controller inspect` | Compare configured and observed bindings, then use `controller logs` for bounded metadata-only request evidence. |
| Add optional telemetry | `collectors configure` | Validate offline, then use `collectors inspect` for one bounded read. |
| Publish tailnet routes | `edge render` | Compare `edge status`, preview `edge up`, then apply with `--confirm`. |

## Command map

### Describe deployment ownership

| Command | Purpose |
| --- | --- |
| `topology validate` | Validate the base topology and optional overlay offline. |
| `topology validate-router-config` | Validate an exact router config snapshot against declared topology offline. |
| `topology show` | Render hosts, runtimes, resources, and transports. |
| `topology resolve` | Explain the owner and transport for one canonical command. |

### Connect the operator harness

| Command | Purpose |
| --- | --- |
| `harness sync openclaw` | Render, merge, or apply the OpenClaw provider integration. |
| `harness sync clients` | Reconcile local OpenClaw, isolated Hermes profiles, and Pi limits from authenticated router metadata. |
| `harness sync hermes-media` | Reconcile the packaged Anvil media skill and media-only MCP server for selected Hermes profiles. |
| `harness context-pack` | Prepare commit-pinned specs, manage the shared repo registry, and install/toggle opt-in turn-1 `v5` context packs for Pi, OMP, and Hermes (`spec`, `install`, `enable`, `disable`, `repo-add`, `repo-remove`, `repo-list`, `auto-root-add`, `auto-root-remove`, `status`). |
| `harness restart openclaw` | Restart one local or remote OpenClaw gateway. |
| `harness status openclaw` | Read bounded OpenClaw gateway status. |

### Expose the management plane

| Command | Purpose |
| --- | --- |
| `mcp tools` | List the bounded tool catalog and schemas. |
| `mcp serve` | Run local stdio MCP or proxy calls to a controller. |
| `controller serve` | Run the authenticated private HTTP controller. |
| `controller status` | Validate controller health and required capabilities. |
| `controller inspect` | Inspect bounded metadata for one explicitly selected controller container. |
| `controller logs` | Read bounded allowlisted audit events for that verified controller identity. |

The installer may opt in to propagation owner operations by passing both
`--propagation-profile` and `--propagation-profile-sha256` to `controller serve`.
The first names a mode-0600 private owner profile; the second pins its exact
reviewed bytes. A valid scoped authorization policy, protected ledger, approved
contract, fixed execution/readback profiles and Workflows control binding are
also required before those operations are advertised. The default controller
remains unchanged. The current source does not include the fixed native fleet
adapter or an admitted private installation profile.

### Workflows

The `workflows` commands use the authenticated controller and the approved
propagation contract. They do not select or activate a model. Place this
nonsecret routing configuration in the invoking user's protected
`$XDG_CONFIG_HOME/anvil-serving/workflows.toml` (or the usual user config
directory when `XDG_CONFIG_HOME` is unset):

```toml
schema = "anvil-serving.workflows-operator/v1"
controller_url = "https://127.0.0.1:8765"
auth_file = "/path/to/protected/operator-token"
recovery_auth_file = "/path/to/protected/recovery-token"
release_dir = "/path/to/pinned-release"
release_digest = "0000000000000000000000000000000000000000000000000000000000000000"
native_storage_root = "/path/to/owner-storage"
```

The file and token reference must pass the existing private-file checks. The
zero digest above is a placeholder for the reviewed manifest's SHA-256.
The operator credential needs admission/status scopes. Recovery verification
uses its separate recovery credential; the worker retains a separate activity
identity. Loopback in this example means the machine running
the command. No credential is accepted on the command line.

```bash
anvil-serving workflows capabilities --json
anvil-serving workflows start --approval-ref approved-revision --request-id stable-request --confirm
anvil-serving workflows status --intent-id accepted-intent --json
anvil-serving workflows resume --intent-id accepted-intent --expected-digest SHA256 --confirm
anvil-serving workflows cancel --intent-id accepted-intent --expected-digest SHA256 --confirm
anvil-serving workflows deployment preview --profile propagation-v1 --json
anvil-serving workflows deployment verify --profile propagation-v1 --json
anvil-serving workflows recovery verify --profile propagation-v1 --json
anvil-serving workflows recovery cancel --intent-id original-intent --job-id original-job --expected-digest SHA256 --confirm --json
anvil-serving workflows recovery snapshot-journal --profile propagation-v1 --output /path/to/new/private-export --confirm --json
```

The journal snapshot command is a local, read-only owner export into a new
protected directory. It shares the native writer lock, so an active mutation
causes a refusal. The backup installer encrypts the export; this command does
not authorize a restore or a new propagation effect.

After a restore, the native owner's `advance_recovery_epoch` boundary requires
the original jobs to be quiescent, every indexed effect to be verified, exact
current bytes, and protected recovery approval bound to the complete target
set. It preserves the generation high-water mark and old journal files while
rejecting old-epoch grants. Unknown target custody must make the protected
approval callback refuse; matching local bytes alone cannot establish fleet
custody. No CLI or controller operation currently exposes this transition, so
the recovery check above remains read-only until an approved operator binding
is installed and verified.

Start accepts owner intent; dispatch remains a separate recoverable service.
Status reads every required target and preserves age, partial and recovery
outcomes. If Temporal progress cannot be observed, it says `unavailable` while
owner identity and target custody remain visible. Resume and cancel require a
configured workflow service binding and fail closed when it is absent. Neither
command changes the approved revision or grants a new effect identity.
Target age and freshness describe the reader's reported snapshot time; transport
delay does not make a consistent snapshot malformed. Verification separately
checks observation and receipt timestamps against the current owner clock and
the original job completion time, so stale evidence cannot pass acceptance.
Deployment preview hashes the protected local release manifest and each declared
component without contacting the controller or installing anything. The manifest
uses `anvil-workflows.release/v1`, names the `propagation-v1` execution profile,
its digest, the complete pinned owner-profile digest and expected `preview` or
`effects` owner mode, and lists one to eight
`{name, file, sha256}` components; each file is a single local basename.
Deployment verify additionally compares both pins with the installed owner
profile. The deployment result includes a digest of the canonical release directory
so an installer can bind the verified manifest to its selected source checkout
without publishing the private path.
Recovery verify reads retained isolated-restore evidence
under the separate recovery scope; it never launches a restore. T015/T016 own
the actual isolated test and evidence writer. Missing evidence refuses the command.

Recovery cancel uses the separate recovery credential to settle one original
`recovery_required` job with proven empty native custody. The pinned reader must
inspect every declared target under its native resource lock and obtain explicit
authenticated job revocation. Held locks, journals, reservations, offline targets,
changed process identities or incomplete evidence refuse settlement. The owner
retains a separate immutable cancellation receipt and releases only that job's
resources; an identical repeat returns the same receipt. The original child result
and failed Temporal history remain preserved. This operation cannot relaunch work
or authorize a successor. Native session profiles whose original execution could
prepare sessions before reserving custody remain unsupported; absence of observed
processes or journals does not prove those sessions cannot start later.

### Integrate read-only telemetry

| Command | Purpose |
| --- | --- |
| `collectors configure` | Normalize an adapter declaration and optionally write it. |
| `collectors validate` | Validate saved or inline configuration without network access. |
| `collectors capabilities` | Report declared capabilities offline. |
| `collectors inspect` | Perform one bounded, authenticated read. |

### Publish tailnet surfaces

| Command | Purpose |
| --- | --- |
| `edge render` | Render exact `tailscale serve` commands without applying them. |
| `edge status` | Compare live mappings with the resolved managed map. |
| `edge up` | Add or update only the resolved managed mounts. |
| `edge down` | Remove only live mounts still matching the managed targets. |
| `edge bundle validate` | Validate an offline remote inference manifest. |
| `edge bundle render` | Render Compose, Tailscale Serve, and router configuration payloads. |

## Topology

Validate before using a topology for resolution:

```bash
anvil-serving topology validate --topology operator-topology.toml
anvil-serving topology validate --topology operator-topology.toml --topology-overlay deployments/dark.toml
```

Validation is offline. It does not contact a controller, SSH host, router, or
model serve. `show` returns the merged declaration:

```bash
anvil-serving topology show --topology operator-topology.toml
```

Use `resolve` when the important question is where one operation would run:

```bash
anvil-serving topology resolve --topology operator-topology.toml --command "host status"
anvil-serving topology resolve --topology operator-topology.toml --command "host status" --target host:dark --transport controller
```

`--command` must name a visible canonical leaf. The result records the resource
owner, runtime, transport, endpoint, capacity decision, and any override
warning, but never imports or executes the command handler. Loopback remains
host-relative; a topology never treats `127.0.0.1` on Mini as Dark.

### Validate a router config against topology

```bash
anvil-serving topology validate-router-config --config ./router.toml \
  --topology ./operator-topology.toml --json
```

This offline command checks one bounded, exact-byte router config snapshot
against the declared topology, including replica member ownership and endpoint
consistency. Its inputs are required `--config`, optional `--topology` and
`--topology-overlay`, and optional `--json`. When topology is omitted, it uses
the selected operator home's default topology. It does not resolve DNS, probe
hosts or models, change routes, or install anything.

The metadata-only `replica-topology-validation/v1` result contains
`schema_version`, `valid`, `error_code`, `config_sha256`, `tier_count`,
`replica_tier_count`, `replica_member_count`, `deployment_identity_source` and
`runtime_deployment_identity_verified`. Success reports the config digest and
counts, source `declared`, and runtime verification `false`. Refusal reports a
fixed error code, null digest/counts/source, and runtime verification `false`;
paths, URLs, raw parser errors and private identity values are absent. JSON
uses the normal command envelope with this result under `data`. Exit status is
0 for valid and 2 for refusal, including malformed arguments.

A successful check is not a reusable activation token or evidence of live
readiness. Managed router config installation recaptures and validates its own
snapshot before a transition and installs the same captured bytes. Qualification,
promotion approval, and post-deploy client acceptance remain separate gates.

## Harness

OpenClaw sync is a render-first workflow:

```bash
anvil-serving harness sync openclaw --config configs/example.toml --dry-run
anvil-serving harness sync openclaw --config configs/example.toml --out openclaw.json --base-url http://100.64.0.10:8000/v1 --confirm
```

The gateway configuration supplies capability aliases and their tier context limits. `--base-url`
defaults to `http://127.0.0.1:8000/v1`; when OpenClaw runs on another host, set
the router address that gateway can reach. Credential flags name environment
variables—secret values are never written into an operator command.

A local sync reads the existing output configuration, merges only Anvil-owned
provider/agent/voice keys, backs up the target, and writes it back.
`--overwrite` deliberately replaces instead. Run the command on the client
host that owns the file. Add `--voice` for the Anvil Voice Talk provider and
restart the gateway separately only after the applied target is its real
configuration.

Lifecycle and status remain separate:

```bash
anvil-serving harness restart openclaw --dry-run
anvil-serving harness restart openclaw --gateway-host mini-host.example --confirm
anvil-serving harness status openclaw
anvil-serving harness status openclaw --topology operator-topology.toml --target host:mini --json
```

Restart resolves the OpenClaw executable before invoking it. On macOS, when
the CLI is absent from the caller's non-interactive PATH, it verifies the exact
`ai.openclaw.gateway` LaunchAgent definition, fingerprints its program
arguments, restarts that label through `launchctl`, and requires loopback HTTP
health to return before success. A missing or mismatched definition fails
closed. Status is read-only, defaults to a 120-second process deadline, caps
stdout and stderr at 64 KiB each, and marks truncation explicitly.

For a model-swapping Mini, use the catalog reconciler on Mini itself:

```bash
anvil-serving harness sync clients \
  --base-url https://router.example.ts.net/v1 \
  --clients openclaw,hermes,pi \
  --hermes-profiles all \
  --restart-openclaw-on-change \
  --restart-hermes-on-change \
  --dry-run
anvil-serving harness sync clients \
  --base-url https://router.example.ts.net/v1 \
  --clients openclaw,hermes,pi \
  --hermes-profiles all \
  --restart-openclaw-on-change \
  --restart-hermes-on-change \
  --confirm
```

It authenticates using the environment variable named by `--api-key-env`,
cross-checks `/v1/router/status` against `/v1/models/capabilities`, and refuses
to write unless every routed tier declares both context and maximum output.
For promotion provisioning, pass `--expected-config-sha256` from the approved
runtime router receipt. This is the effective `/router/status` hash, not the
raw router file SHA-256. A malformed or mismatched binding fails before client
writes; the hash is checked again after planning and immediately before apply.
Retain a post-apply dry-run for every declared host. Server batch size is not a
client output limit.

The command preserves provider credentials, unrelated client configuration,
and existing compaction policies; it verifies that compaction reserves fit the
smallest selected model context. With `--hermes-profiles all`, every discovered
Hermes profile is read through the Hermes CLI. Anvil-backed profiles receive
their independently routed context, maximum output, `vision.general`, and
compression-helper context. Their existing compaction threshold and target
ratio must remain enabled and safe; profiles backed by other providers are
reported but not modified. The command preserves provider credential
references, aligns the legacy Anvil provider's selected text aliases, and
removes stale alias metadata only inside the Anvil provider. It also removes
the legacy `chat_template_kwargs` request override when present because the
router contract does not accept that provider-specific field.
Changed files are atomically replaced only after a complete private backup
bundle is created. State is keyed by the
router's secret-free config hash plus full client-file hashes, so repeated runs
are no-ops while local drift is repaired. `--restart-openclaw-on-change`
restarts the gateway at most once per router config hash and retries a failed
restart on the next run. `--restart-hermes-on-change` restarts only the default
Hermes gateway and only when that active profile changed.

Install the separate bounded media capability without changing Hermes model
selection:

```bash
anvil-serving harness sync hermes-media \
  --hermes-profiles default,anvil-primary \
  --dry-run
anvil-serving harness sync hermes-media \
  --hermes-profiles default,anvil-primary \
  --confirm
anvil-serving harness sync hermes-media \
  --hermes-profiles default,anvil-primary \
  --dry-run
```

This operation installs the packaged `anvil-media` skill and one MCP server
whose catalog is restricted to the eight ordinary media tools. It stores only
the environment references named by `--mcp-url-env` and `--token-env`, backs
up every changed profile, validates through the Hermes CLI, and verifies the
installed skill digest. It never grants worker lifecycle or operator tools.
The default token reference is `ANVIL_ROUTER_TOKEN` because the media MCP URL
is the router gateway; the separate controller credential is not valid for
this caller-facing connection.
The last preview must report no changes.

Hermes profiles have independent environment files. The catalog reconciler
never copies credential values between them. Before acceptance, authenticate a
metadata-only router probe from each profile's own environment and require the
expected success status; a fallback-produced answer is not proof that the
profile reached Anvil.

## MCP

Propagation v1 currently exposes only a scoped capability declaration. Its
twelve typed admission, dispatch, activity, and status operations are marked
unavailable; it does not accept approvals, dispatch work, or apply changes.
Later owner tasks add those effects behind their separate authorization and
durable-intent gates.

Inspect the exact management surface before connecting a client:

```bash
anvil-serving mcp tools
anvil-serving mcp tools --json
```

The catalog comes from the same declarations used by the HTTP controller. Tool
listing does not invoke a tool, read a credential, or contact a remote service.

The HTTP controller supports MCP `2026-07-28` only. Every controller request
includes protocol version, client capabilities, and optional client identity
metadata. Controller clients begin with `server/discover`; `initialize` and
`initialized` are not accepted at `/mcp`. HTTP clients send matching
`MCP-Protocol-Version` and `Mcp-Method` headers, plus `Mcp-Name` for a tool
call.

For a local operator process, run stdio MCP directly:

```bash
anvil-serving mcp serve
```

It reads newline-delimited JSON-RPC from stdin and writes protocol responses to
stdout until EOF. To keep the MCP client on one host while executing management
operations on another, proxy the tool protocol to the private controller:

```bash
anvil-serving mcp serve --controller-url http://100.64.0.10:8765 --auth-env ANVIL_CONTROLLER_TOKEN
```

The URL requires exactly one credential reference: `--auth-env ENV` or
`--auth-file PATH`. The file option reads one bounded UTF-8 token line from
protected storage and passes it only in the bridge's child environment. Keep
the file readable only by its owner and trusted system administrators. Neither
option puts a literal token in command arguments or client settings. See the
[Codex media connection](media.md#connect-codex-to-the-media-mcp) for a dedicated
caller-facing setup.

Proxy mode requires Node.js 20+ and launches the packaged official TypeScript SDK
bridge. Its stdio side serves initialize-based clients through `2025-11-25`
and stateless `2026-07-28` clients from the same tool registrations. Its
downstream client accepts only `2026-07-28`, bearer-authenticates every
request, verifies the `anvil-serving` controller identity against
`--server-version-policy` (`same-major` by default, requiring matching major.minor
for `0.x` releases and emitting a bounded stderr notice on drift; `strict` for
exact installed-version pinning; `any` for name-only verification under
`2026-07-28`), and fetches the controller's restricted catalog before serving a
client. A controller base URL with no path is resolved to `/mcp`.

OpenClaw stores this stdio declaration under its native `mcp.servers`
configuration. OpenClaw `2026.7.1-2` bundles MCP TypeScript SDK `1.29.0`,
advertises `2025-11-25`, and sends `initialize`; that exact client generation
is covered by the bridge regression tests. Keep the controller token in the
OpenClaw service environment. Pass `--auth-env ANVIL_CONTROLLER_TOKEN` in the
server arguments and set the server environment entry to the literal
`${ANVIL_CONTROLLER_TOKEN}` reference. OpenClaw filters ambient stdio child
environments, then resolves that explicit reference during activation. Do not
save the token value in OpenClaw's MCP JSON.

## Controller

Set the token environment variable, then start the private controller:

```bash
anvil-serving controller serve --host 127.0.0.1 --port 8765 --auth-token-env ANVIL_CONTROLLER_TOKEN
anvil-serving controller serve --host 100.64.0.10 --allow-operation host_summary --auth-token-env ANVIL_CONTROLLER_TOKEN
```

The default bind is `127.0.0.1:8765`, and all public CLI binds require the token
named by `--auth-token-env`. Private and tailnet addresses are allowed with
authentication. A public or wildcard address also requires
`--allow-public-bind`. `--allow-operation` is repeatable and reduces the served
catalog to the declared operations. `--state-db` places the durable idempotency
store at an explicit path, which the controller image maps to its named state
volume.

Probe identity and capabilities without calling a management tool:

```bash
anvil-serving controller status --url http://127.0.0.1:8765
anvil-serving controller status --url http://100.64.0.10:8765 --require-operation host_summary
```

Status performs authenticated reads of `/health` and `/tools/list`. Its request
timeout must be greater than zero and no more than 60 seconds; response capture
defaults to 64 KiB. Every repeatable `--require-operation` must be present.

When status cannot establish which service owns an endpoint, inspect one
explicitly selected Docker controller without retrieving its environment,
command, mounts, image configuration, health-check output, or raw logs:

```bash
anvil-serving controller inspect --container controller_1
anvil-serving controller logs --container controller_1 --tail 20
anvil-serving --json controller inspect --container controller_1
```

Local diagnostics pin Docker to the platform-local daemon: the Windows named
pipe or the Linux Unix socket. Docker contexts and environment overrides cannot
redirect the read. macOS and non-Docker native service diagnostics are
unsupported in this version. Remote execution requires the declared controller
resource and its controller transport; it never falls back to SSH. If that
controller transport is unreachable, run the local command on the resource
owner instead—remote MCP cannot diagnose its own unavailable transport.

Inspection returns `controller-diagnostics/v1` metadata with the immutable
container ID, running/exit/health fields, and separate configured and observed
TCP bindings. Each binding contains only container port, host port, and one of
`loopback`, `wildcard`, `private`, `public`, or `unknown`; literal addresses are
not returned. Each binding collection is capped at 64 rows. A configured row
with no observed row is not proof that Docker published the port.

Logs first require the exact Compose service label `controller`, then address
the container by its validated 64-character ID. `--tail` is an integer from 1
through 200 and defaults to 100. The result contains at most 200 allowlisted
JSON audit events; input lines are capped at 16 KiB and the combined child
capture at 256 KiB. Unknown fields and codes are counted, not copied. This is
not an arbitrary container or free-form log reader.

With root `--json`, both commands use the operand-free command name, literal
`null` context, empty warnings, and either a fully validated result or `null`
data. Argument, response, and transport failures use the fixed codes
`invalid_diagnostic_arguments`, `controller_diagnostic_response_invalid`, and
`controller_diagnostic_transport_failed`; supplied names, paths, addresses,
transport details, and exception text are excluded.

`state = ok` means only that the bounded inspection or projection completed.
It does not attest the external listener, node/build identity, package version,
deployment readiness, or request routing. A healthy container and configured
binding likewise do not prove an observed published endpoint.

## Collectors

Collectors are optional observability adapters. Start by normalizing an inline
declaration without writing it:

```bash
anvil-serving collectors configure --name local-gap --endpoint http://127.0.0.1:9100/capabilities --capability gpu-gap
```

Write only after reviewing the normalized JSON:

```bash
anvil-serving collectors configure --name local-gap --endpoint http://127.0.0.1:9100/capabilities --capability gpu-gap --output collector.json --confirm
```

Use either `--config` or inline fields, never both. Endpoints must contain an
explicit loopback, private, or tailnet IP. A non-loopback endpoint requires an
`--auth-env` name. Saved files and response bodies are each capped at 256 KiB.

The offline verbs distinguish declaration from live evidence:

```bash
anvil-serving collectors validate --config collector.json
anvil-serving collectors capabilities --config collector.json
anvil-serving collectors capabilities
```

Bare `capabilities` reports the explicit `not-configured` state. It does not
claim the external service is reachable. `inspect` is the only network read:

```bash
anvil-serving collectors inspect --config collector.json --timeout 5
```

Inspection performs one GET, disables redirects and proxies, caps the request
deadline at 60 seconds, and redacts bearer-token values. Missing capabilities
or invalid responses produce a degraded result; collectors never mutate the
services they observe.

The `tensorfold-prometheus-v1` adapter reads stream completeness, logical decode
KV pages and engine admission histograms. Its conservative concurrency estimate
requires explicit policy inputs; see the [versioned telemetry contract](../TENSORFOLD-TELEMETRY.md).

## Edge

The edge owns only the Tailscale Serve mounts declared by Anvil. Resolve the
plan and compare live state first:

```bash
anvil-serving edge render
anvil-serving edge render --config edge.toml --map /dashboard=8766
anvil-serving edge status --config edge.toml --json
```

Configuration precedence is built-in defaults, optional `[edge]` TOML, then
repeatable `--map` overrides. `MOUNT=off` removes one resolved route. Port-only
targets use `--host`, which defaults to `127.0.0.1`; the HTTPS listener defaults
to 443. The built-in map publishes `/v1` to the router and `/comfyui` to
ComfyUI.

The built-in and numeric `/v1` targets include `/v1` in the upstream URL because
Tailscale strips the public mount. Other numeric mounts target the service root;
full URLs are used exactly as declared. An older `/v1` mapping without that
suffix appears as drift. Review the dry run and verify `/v1/models` after any
separately authorized apply.

Preview and apply use the same resolved plan:

```bash
anvil-serving edge up --dry-run
anvil-serving edge up --config edge.toml --confirm
anvil-serving edge down --dry-run
anvil-serving edge down --config edge.toml --confirm
```

`up` is additive and idempotent. `down` removes a path only when its live target
still exactly matches the configured Anvil-owned target. It never runs
`tailscale serve reset`, so absent, changed, and operator-owned mappings remain
untouched. Each planned subprocess is attempted once with a 15-second timeout.

## Related references

- [Remote tailnet endpoint bundles](../REMOTE-TAILNET-ENDPOINTS.md)
- [Tailnet endpoint runbook](../TAILNET-ENDPOINT-RUNBOOK.md)
- [OpenClaw integration specification](../OPENCLAW-INTEGRATION-SPEC.md)
- [Operator playbooks](../OPERATOR-PLAYBOOKS.md)
- [Device topologies](../DEVICE-TOPOLOGIES.md)

Promotion reconciliation can add `--align-compaction-reserve` to raise declared Pi/OpenClaw reserves to the largest routed output budget. It preserves enabled/mode and recent-token policies, never lowers a reserve, and still rejects a budget that cannot fit the context. Without this flag, incompatible reserves remain an error.

When a smaller-context alias cannot share a client's global compaction reserve,
declare an explicit omission with `--pi-exclude-aliases llm.secondary` or
`--openclaw-exclude-aliases llm.secondary`. These comma-separated policies
remove only the named client's catalog entries and enabled-model entries.
They leave router aliases, model limits, credentials, and compaction unchanged.
Unknown or duplicate aliases, exclusion of `llm.primary`, and exclusion of
a configured model selection fail before writing. Preview and apply with the
same policy, then require an empty repeat preview. Keep the policy in the
deployment configuration used by scheduled reconciliation; receipts record it.
Exact excluded references are also removed from OpenClaw override allowlists,
including per-agent policies. This controls the managed catalog, not manual
override authorization: existing wildcard and unrestricted policies remain
unchanged. A removal that would empty a restricted allowlist fails closed.

## Withdraw Pi direct media MCP

When exclusive-GPU policy retires Pi's direct media-worker connection, preview
then remove only its owned `anvil-media-mcp` entry:

```bash
anvil-serving harness sync pi-media --withdraw --dry-run
anvil-serving harness sync pi-media --withdraw --confirm
```

The command preserves all other Pi MCP entries, backs up the file before an
atomic mode-0600 write, and is idempotent when the owned entry is absent.
