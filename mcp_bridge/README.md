# Anvil Serving MCP bridge

This package builds the bundled, model-free stdio bridge used by
`anvil-serving mcp serve --controller-url ...`.

The bridge uses the official Model Context Protocol TypeScript SDK `2.3.0`.
Its stdio side accepts initialize-based clients through protocol
`2025-11-25` and stateless clients pinned to `2026-07-28`. Its HTTP client side
is pinned to `2026-07-28` and connects only to the authenticated Anvil
gateway/controller endpoint. Controller identity checks always require
`serverInfo.name === "anvil-serving"` and honor `--server-version-policy`
(`same-major` by default, `strict` for an exact installed-version pin, or
`any` for name-only verification); accepted drift emits one bounded notice on
stderr, and bridge-generated identity/error diagnostics are token-redacted,
control-escaped, and length-bounded. Tool discovery is mirrored dynamically, including
the caller-scoped `media_*` family, so legacy Hermes-era and modern clients see
the same normalized schemas and results authorized for the bridge token. The
bridge never contains a ComfyUI endpoint, workflow graph, or controller token.

## Requirements

- Node.js 20 or newer
- npm

End users do not install this package. The generated
`anvil_serving/_node/mcp_proxy.mjs` asset ships inside the Python wheel.

## Rebuild and test

From this directory:

```bash
npm ci
npm test
npm audit
```

`npm test` type-checks and rebuilds the packaged asset, then runs the same
bridge against the exact legacy SDK generation observed in OpenClaw and the
modern SDK. The test controller also verifies bearer authentication, modern
downstream protocol metadata, schema validation before dispatch, and tool
calls, including named media workflow parity.

Confirmed calls (`confirm=true`, except `dry_run=true`) receive one HTTP
operation idempotency key per bridge invocation. The SDK keeps that key with
that request; concurrent calls have separate keys. A new invocation is a new
operation: retain job IDs and lifecycle transaction receipts for recovery after
a disconnect, and do not blindly repeat an ambiguous mutation.

Operator connections also set the non-secret `ANVIL_MCP_EXECUTION_CONTEXT`
environment value to a JSON object containing exactly `topology`,
`execution_host`, and `execution_runtime`, each a bounded deployment identifier.
Installation supplies the actual resource owner's values. The bridge forwards
this configured context only for confirmed operations; it never invents a host
identity or adds lifecycle authority to an ordinary media connection. Missing
context is still refused by the controller's mutation gate.

## Resilience and tool-catalog caching

- `ANVIL_MCP_STARTUP_RETRY_MS`: bounded startup retry budget for transient
  transport or HTTP `502`/`503`/`504` failures (default `10000`, clamped to
  `[0, 25000]`). Discovery and `tools/list` share each attempt's remaining
  deadline. Auth, TLS/certificate, protocol, identity, and HTTP `4xx` errors
  always fail closed immediately without retrying or consulting a cache.
- `ANVIL_MCP_TOOL_CACHE_DIR`: directory for the owner-only (`0600`) cached tool
  catalog (`schemaVersion`, `controllerUrl`, `protocolVersion`, and `tools`
  only — never bearer tokens or memory content). Enabled by default only for
  `/v1/memory/mcp` under `${XDG_CACHE_HOME:-~/.cache}/anvil-serving/mcp-tool-cache`;
  set to `""` to disable caching.
- After a cached startup during an outage, the bridge runs full live
  `checkServerIdentity` and `listTools()` before dispatching any tool call,
  refreshes registered tool definitions (`notifications/tools/list_changed`),
  and retries mid-session transient drops at most once strictly for
  unconfirmed read-only tools (`readOnlyHint === true`, `memory_recall`,
  `memory_banks`). Mutating calls (`memory_retain`, `confirm=true`) are never
  auto-replayed; a failing shared session is retired for new calls without
  aborting unrelated in-flight requests.

The packaged Hermes example at
[`examples/hermes/`](../examples/hermes/README.md) uses this bridge with an
explicit caller-only media tool allowlist. Its skill consumes only named
workflow, durable job, and authenticated artifact contracts; it does not gain
media-worker lifecycle authority.

Commit changes to the TypeScript source, lockfile, and generated asset
together. Do not put controller token values in npm configuration, source
files, arguments, or fixtures. An OpenClaw `mcp.servers` entry may contain the
literal `${ANVIL_CONTROLLER_TOKEN}` reference; OpenClaw resolves it from the
owner-only gateway service environment.
