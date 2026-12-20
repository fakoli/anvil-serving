# Supplemental memory

The Capability Gateway exposes Hindsight through `POST /v1/memory` and
`POST /v1/memory/mcp`. Existing harness memories remain authoritative. The
gateway does not ingest transcripts automatically or change model providers.

## Configure a principal-bound route

Create a device key granting the memory alias and both endpoint paths. Keep
the secret in the protected output file; the returned key ID is the principal.

```sh
anvil-serving router keys create --name memory-client --model memory.supplemental --path /v1/memory --path /v1/memory/mcp --out /protected/memory-key
```

In private router configuration, alongside the existing authenticated server
and device-key database:

```toml
[[router.memory_routes]]
alias = "memory.supplemental"
principal = "key-id-from-key-creation"
backend = "hindsight"
bank = "client-bank"
base_url = "http://127.0.0.1:8888"
auth_env = "HINDSIGHT_GATEWAY_TOKEN"
timeout = 120
```

The upstream credential belongs only to the router and the operator. Provide
it through a protected environment file. Consumers receive their scoped router
key, never the upstream administrative credential. Loopback is relative to the
router process. The upstream origin must be a declared private address, with
no path, query, userinfo, or redirect. The deployment owns verified TLS when
the upstream crosses hosts.

Each `(alias, principal)` has one bank and one backend. Repeating an alias for
different principals is supported. An explicitly shared bank requires an
operator binding for every allowed principal. Unknown aliases return 404;
another principal's alias returns 403. Missing credentials or unavailable
upstreams return 503. Selecting the reserved `hermes` backend returns 501;
no adapter reads or writes existing Hermes/Pi stores.

For a bot that also requires a tailnet login or a device-specific grant,
use a [Tailscale-bound key](TAILSCALE-NETWORKING.md#tailscale-bound-router-keys)
with its own fixed bank. This leaves Connect account provisioning, shared
bank grants and the per-user policy unchanged.

## Operations

The following limits also apply to per-user routes described below.

A fixed-route REST body contains exactly `alias`, `operation`, and `arguments`.

```json
{"alias":"memory.supplemental","operation":"recall","arguments":{"query":"What is the release checklist?"}}
```

| Operation | Arguments | Limits |
| --- | --- | --- |
| `retain` | `content`, optional `context`, `tags` | 32,768 characters; synchronous |
| `recall` | `query`, optional `budget`, `max_tokens`, `tags` | 4,096 query characters; 8,192 output tokens |
| `reflect` | `query`, optional `budget`, `max_tokens`, `tags` | 4,096 query characters; 4,096 output tokens |

Budgets are `low`, `mid`, or `high`. Tags allow at most 16 identifiers of
128 characters. Fixed principal-bound routes reject caller-selected banks. Endpoints, models, defense policies,
metadata, asynchronous retention, document administration, and extra arguments
are rejected. The response names the selected alias, backend, operation, and
upstream result. A content rejection stays a rejection without echoing the
rejected material in the error.

Recall defaults to 1,024 fact-text tokens. It excludes entity summaries, raw
chunks and source-fact expansion, and returns a ranked prefix of whole facts
within 32 KiB of serialized JSON, preserving each fact's source references.
`truncated` and `omitted_results` report facts excluded by this byte cap; an
oversized first fact produces an empty, explicitly truncated result. Narrow
the query when results are truncated. The cap also applies with an explicit
token override because upstream token budgets exclude metadata. MCP returns
one text representation of the result instead of duplicating memory content.

The gateway bounds request bodies to 64 KiB, upstream responses to 2 MiB,
concurrent memory requests to four, and total upstream duration to the route
timeout (1–300 seconds). Deadline expiration returns 504 and releases the
permit, including when an upstream drips bytes. This is separate from model
admission and the device key's request budget. No automatic retry or fallback
occurs; an interrupted retain has an uncertain outcome.

## Time-limited access to another bank

Use a grant when another person or a bot needs to consult an entire bank.
For a subset, publish the selected facts to a separate curated bank. Expiry
stops future access. It cannot retract an answer already returned.

The serving owner enables this on a router with a provisioned policy. Mount
both root-owned directories read-only and use the actual reader group ID.
Use separate non-nested paths for both mounts. Keep the witness outside
the policy restore set. The router verifies both
at startup and reopens them for authorization. A missing or stale witness
prevents borrowed access. Omitting the section disables grant references.

```toml
[router.memory_policy]
directory = "/run/anvil-memory/policy"
witness_directory = "/run/anvil-memory/witness"
reader_gid = 2000
```

Send an authorized grant ID **instead of** an alias or bank. A borrowed
request uses the authenticated key's existing Hindsight connection. The
server must resolve exactly one permitted connection. Governed routes must
use one Hindsight origin and credential reference. Missing credentials never
select a different route. For example, a client
with permission to recall facts can send this body to `POST /v1/memory`.

```json
{"grant_id":"example-grant","operation":"recall","arguments":{"query":"Which maintenance window was approved?"}}
```

A grant ID is a reference, never a credential. Connect verifies the current
account and generation. The account binding survives sign-out and changes
on recreation or recovery. A bound bot still needs its key, verified
Tailscale login, unique app capability and the enrolled node's tailnet address.
Use the address that [Tailscale Serve](https://github.com/tailscale/tailscale/blob/main/ipn/ipnlocal/serve.go)
sets in `X-Forwarded-For` on the trusted Unix socket. A second node fails the
address check even when it shares the login and capability. Never accept this
header from a direct TCP client. Review the binding if the node address changes.
The home alias and borrowed reference are independent. Losing one permission
does not remove the other. Use the home alias for the bot's own bank.

Borrowed recall returns bounded fact text without source references.
Synthesis and retention each need their own permission. MCP advertises
active references per operation in the existing tools. A stale catalog
cannot authorize a call after revocation or the UTC deadline. To verify,
repeat discovery and the original call after revocation. The reference
must disappear and the call must fail. The fixed `memory.imported` route
continues to select only `fleet-imported` and never accepts a bank override.
On governed routers, a bot key assigned this fixed alias must still match its
enrolled node. Existing device-classified fleet clients need no new header.

## MCP clients

The stateless JSON MCP endpoint exposes only `memory_retain`, `memory_recall`,
and `memory_reflect`. Their schemas contain the aliases authorized for the
authenticated device key. MCP supports protocol versions `2025-11-25` and
`2026-07-28`; tool notifications never execute writes.

Clients supporting Streamable HTTP can connect directly to the authenticated
router endpoint. Stdio clients can reuse the packaged bridge:

```sh
anvil-serving mcp serve --controller-url https://router.example.test/v1/memory/mcp --auth-file /protected/memory-key
```

By default (`--server-version-policy same-major`), the bridge requires matching
`anvil-serving` identity, pinned `2026-07-28` protocol negotiation, and the same
major version (or major.minor for `0.x`), emitting a bounded stderr notice when
patch/minor versions drift; pass `--server-version-policy strict` to pin exact
package versions or `any` for name-only checks (older client installs still
require a one-time upgrade onto a release with this policy). Register this as an
additional server; retain existing memory plugins and settings. Provisioning
owns protected files and client setup. Neither a browser login nor tailnet
membership grants access to the router memory endpoint.

## Deployment and recovery

### Governed Connect accounts

On the Connect management host, provision the same policy store that the
router reads. The optional `memory.policy` object in the protected Connect
declaration contains these fields.

```json
{
  "directory": "/var/lib/anvil-memory/policy",
  "witness_directory": "/var/lib/anvil-memory-witness",
  "receipt_directory": "/var/lib/anvil-memory-receipts",
  "owner": "serving-owner"
}
```

Map the first two directories to the read-only router paths above. Set
`memory.reader_gid` consistently and keep the receipt directory owner-only.
Include `memory.router`. Preserve the protected personal-bank creation
receipts. Clear shared defaults and migrate shared grants separately.
Only native operation opt-ins for a verified personal bank can remain in
`shared_banks`. Compare effective permissions before activating the change.

Connect verifies an enabled account and its current native identity before
publishing personal access. The governed router reads the witnessed policy
on each request. A stale `access.json` cannot add rights. The file is a
compatibility view for provisioning. Suspension and deletion withdraw access
without deleting bank data. Approved re-enrollment cannot restore borrowed
access. A new identity or restored account cannot claim an older binding.
If Connect reports that withdrawal may have changed policy or that the
compatibility view could not be cleared, inspect the witnessed revision and
operation receipts before retrying. Verify the current account and its access
separately.

Creating a Connect account or changing its application grants can proceed
without a personal bank. Until enrollment succeeds, the account receives no
memory key. Use [bank create](cli/memory.md) to enroll the account. A confirmed
account resume or explicit `users memory` repair may restore the previous
home access after identity checks. Editing ordinary resource grants cannot
restore a withdrawn binding. For interrupted pre-upgrade provisioning, check
the identity and current permissions and preview the repair again.

A partial Connect access change can leave a personal entry removed from
`access.json` even if account updates or policy publication failed. Inspect
the native account, compatibility view, witnessed policy and receipts before
retrying. Reconcile any unknown write first. Never restore an older access
file to grant rights. REST returns 403 for denied access and 503 when it
cannot verify current authority. Treat unavailable MCP discovery as a
temporary failure and repeat discovery after recovery.

Verify the browser deployment separately. Keep any legacy UI that grants
administrator-wide access or contacts storage directly off the Connect path
until its requests are bound to the same account policy.

### Explain a memory and propose a change

A Connect member can ask an assistant to explain a selected memory through
Anvil's MCP adapter. With explicit personal `detail` permission,
`memory_explain` can return readable contributing facts. A current source
excerpt, revision and SHA-256 digest require separate `source` permission.
Missing evidence stays visible. The current document can differ from the
version used when Hindsight extracted the fact.

With `source` and the corresponding `retain` or `publish` permission,
`memory_propose` stages a correction or a lesson for that same personal bank.
Supply the exact document ID, revision and digest and the proposed text. A
member reviews the pending proposal in Connect Home. A decision records
approval or rejection. Applying a correction or sharing a lesson still
requires a separately authorized workflow. A revoked author key, changed
document or expired permission can make a pending item unavailable. Neither
the imported catalog nor a borrowed grant supplies these tools.

The installation must mount a separate writable owner-only directory with
initialized receipt and proposal stores for the router service account.
Set `workflow_directory` in `[router.memory_policy]` only after provisioning
that state, signed Connect requests and the native account checker. Keep the
policy and witness mounts read-only. Omitting this setting leaves both tools
and the signed review endpoint disabled. The adapter verifies the configured
Hindsight 1.2.1 service before reading evidence.

#### Change the workflow configuration

A separately reviewed [stopped route-authority rebase](cli/router.md#stopped-route-authority-rebase) may add or remove the configured workflow directory, or add, remove or update explicit bot-workflow bindings when that directory is already configured. It preserves the policy and witness directories, reader group, all other router settings and the image. Roll out an image containing the matching rebase helper first. The workflow directory must already be a private service-owned mode-0700 bind source. The writable workflow mount must explicitly set `bind: {create_host_path: false}`. Existing policy and witness binds remain read-only and protected. The rebase checks path ancestry, mount boundaries and other active container mounts, and holds on unknown or overlapping workflow custody.

A host monitor can keep a read-only bind of the filesystem root only when
the router can verify that it cannot read or change the private directory.
The monitor must run as a different unprivileged user with all capabilities
dropped and privilege escalation disabled. The check uses live Linux process
and mount data. A read-only flag alone is insufficient. The router also
checks unrelated mounts for aliases of workflow storage. If it cannot
establish isolation, leave the workflow disabled and investigate the mount
or process that prevented verification. Keep the directory private.

Use the current-owner STOP receipt and existing rebase preview, exact plan digest and confirm flow. The helper changes only the route authority's boot-configuration binding. It does not initialize a workflow store, add bot grants, approve a relationship or start the listener. Before successor startup, reverse the same receipt-bound rebase with a fresh state digest and reviewed plan if needed. Once startup or a write is uncertain, reconcile the protected state instead of replaying a stop or reverting policy.

### Per-user banks

The administrator-wide behavior below describes legacy deployments without
`[router.memory_policy]`. With the policy enabled, dynamic routes use the
account’s explicit home permissions. Connect administrator roles confer no
additional router content access. Borrowed access uses a grant reference.

A dynamic route resolves the authenticated Connect owner through a protected
bank policy. API keys must still grant the alias and both endpoint paths.
Connect Home lists these dynamic aliases for operator approval. Approve
`memory.user`, `/v1/memory`, and `/v1/memory/mcp` before the user creates a key.
Fixed device-bound memory routes are excluded from that approval catalog.
Unowned device keys cannot use this route; attribution headers and caller-supplied
user IDs do not grant access. Existing fixed principal routes keep their bindings.

```toml
[[router.memory_routes]]
alias = "memory.user"
backend = "hindsight"
base_url = "http://127.0.0.1:8888"
auth_env = "HINDSIGHT_GATEWAY_TOKEN"
access_file = "/run/anvil-memory/access.json"
timeout = 120
```

Mount the root-owned policy **directory** read-only so atomic replacements become
visible. On legacy deployments the router and browser read the host policy
that Connect writes. Governed routers use the witnessed policy instead.
The dedicated directory uses mode `0750` and the configured reader
group; `access.json` uses mode `0640`. Keep bank creation receipts root-only.
Policy subjects are verified Connect `human:` principal hashes. Each entry has
`default_bank`, an `admin` boolean, and explicit `banks` operation grants. Members
can access only their granted banks. Only legacy administrators can select
and list all banks.

REST accepts optional top-level `bank`; omission selects the user's default.
`operation: "banks"` returns the authorized inventory and default bank. It accepts
`limit` (1–100) and `offset` (0–1,000,000) for administrator inventory. MCP exposes
`memory_banks` alongside the existing tools and accepts optional `bank` on memory
operations. These options are exclusive to Connect-owned dynamic routes.
For administrator-managed key enrollment, REST `banks` also accepts an optional
`arguments.expected_principal` with the target Connect `human:` hash. A key owned
by another account is rejected even when both accounts can access the same banks.
This assertion can only restrict the authenticated key; it never selects a user
or grants access. Resolve the target from the trusted identity provider binding,
never from model input or a display name.

Declare optional `memory` settings in the private Connect deployment:
`base_url`, protected root-only `auth_file`, absolute `access_file`, numeric
`reader_gid`, `default_banks` and `shared_banks`. On legacy deployments the last two
map local usernames to shared defaults and explicit grants. Each shared
default needs a matching grant. Governed deployments require an empty
`default_banks` and restrict `shared_banks` to the personal opt-ins below.

Personal banks keep the legacy `retain`, `recall` and `reflect` grant. To opt an
existing personal bank into native browsing or mutation, include its exact bank
ID under that user's `shared_banks` entry with the desired additional operations:
`list`, `detail`, `invalidate` and/or `restore`. Despite the historical field
name, an entry matching the user's protected creation receipt is a personal
operation opt-in, not a shared bank. Provisioning requires that receipt and a
matching live ownership marker; it will not create or adopt a bank for this
opt-in. Only legacy deployments permit other shared entries. Removing the personal
entry and running `users memory USER --confirm` restores only the legacy grant.
This uses the existing declaration format, so older account-deletion managers
can still withdraw every mapping for the deleted username.

#### Legacy shared defaults and automatic provisioning

The following setup applies only to deployments without `memory.policy`.
Use `users configure-memory` with protected outside-Git installation JSON containing
`memory` and `user_defaults`. Optional defaults use
`{"email":"owner@example.test","bank":"shared-bank","operations":["recall"]}`;
the command resolves each email to exactly one enabled account before writing.
Then use `users memory USER --confirm` for existing accounts. It preserves current
browser grants and rotates existing Connect credentials without restarting sign-in.
Once installed, `users create` automatically provisions a personal bank, including
accounts created without browser grants. Administrators come from the account's
admin group or its `hindsight-ui:admin` grant. A configured shared default still
retains the account's personal bank.

Provisioning verifies the bank ownership marker and sensitive-data defense before
publishing access. Interrupted creation retries from its protected receipt.
Provisioning failures leave access closed and preserve created banks. Suspension
and deletion remove the policy entry before native account revocation, retaining
bank contents and receipts. Permanent deletion also withdraws shared/default grants
from the private declaration before removing identity records, so a reused username
receives a fresh personal bank. Resume through `users access`; retry incomplete memory
setup with `users memory`. Package installation and managed router/browser
activation are separate steps and require their own authenticated readback.

#### Infrastructure ownership

Infrastructure provisions the digest-pinned upstream service, storage, bank
defense, extraction credentials and backups. Adopt that external Compose
container with the existing `host services adopt --external-compose` contract;
the Control Plane can then status, log and manage it through the declared
resource owner. This does not introduce a model engine or a new product family.

Keep native Hindsight MCP/admin endpoints private. The upstream UI remains
disabled until its authenticated exposure is independently verified. Anvil
Connect exposure must retain both its resource authorization and the router
device-key check; do not expose the upstream admin origin as a client shortcut.

Connect edge publication preserves the existing tunnel configuration and verifies
DNS, ingress and a healthy connected tunnel after applying changes. HTTPS origins
use the resource hostname for TLS SNI unless an explicit override is declared.

Managed gateway startup waits for the declared identity provider through the local
Caddy listener before starting the gateway. This bounded check uses verified TLS,
exact issuer discovery and the declared edge identity. Provided certificates are
pinned to the declared leaf; ACME uses system trust. Rollback checks the restored
generation before restarting its gateway. The resolved Python interpreter must
be executable by the edge service account; private development environments may
not meet that requirement. Existing healthy services remain running on a no-op.

Use upstream-consistent backups and verify recovery in a fresh isolated volume.
Retain exact image, configuration and archive hashes. Do not restore a snapshot
over active memory storage to test recovery. A package rollback also needs the
appropriate router key-database backup when crossing schema versions.

## Import existing curated memories

Preview an explicit import, then apply the same configuration:

```sh
anvil-serving harness memory-import --config /protected/memory-import.toml --json
anvil-serving harness memory-import --config /protected/memory-import.toml --confirm --json
```

The operator configuration lists only the Markdown files to copy:

```toml
schema_version = 1
base_url = "http://127.0.0.1:8888"
bank = "imported-memories"
auth_file = "/protected/hindsight-api-key"

[[sources]]
id = "codex-primary"
harness = "codex"
root = "/protected/curated-memory-copy"
files = ["MEMORY.md", "memory_summary.md"]
```

Supported source labels are `codex`, `pi`, `hermes`, `openclaw`, and `claude`.
Select curated memory files explicitly; exclude credentials, session databases,
transcripts, and recovery archives. A configuration permits 32 sources, 128
files, 4 MiB per file and 16 MiB total. Larger migrations use separate configs.
Preview reads no credentials and makes no network requests.

The importer requires the target bank's `block_sensitive_data` defense, then
retains deterministic chunks with source identity and SHA-256 provenance.
A completion tag is written only after synchronous extraction succeeds.
Identical reruns verify provenance, content hash and that tag before skipping;
unmarked matches resume retention with the same document ID. Changed files create new
versions; neither old Hindsight documents nor original harness files are
deleted or rewritten. A rejected chunk produces a nonzero result with its
document ID, without printing memory content. Investigate failures before
retrying; do not disable the bank defense to force an import.

Import uses an operator credential directly against the private upstream.
Bulk retain calls have an 1,800-second deadline because a chunk can require
several serialized extraction calls; lookups and completion updates allow
30 seconds. This does not extend the gateway's 300-second interactive limit.
Consumers receive only principal-bound router access to the imported bank.
Back up and verify recovery after migration before treating it as complete.

#### Personal API keys during onboarding

The optional `memory.router` object connects bank provisioning to a locally
managed router and protected credential directory:

```json
{"container": "anvil-router", "store_path": "/var/lib/anvil-serving/router-keys/keys.sqlite3", "key_directory": "/etc/anvil-connect/memory/user-keys"}
```

Install it with the other `memory` fields through `users configure-memory`.
The directory must be dedicated, root-owned, mode `0700`, and outside Git;
provisioning creates it when absent. Credentials use only `memory.user` and the
REST/MCP memory paths. The principal's current policy selects the default
bank. Only legacy deployments provide an administrator all-bank view.
The router and native Connect package must both support `users memory-key`.
Open WebUI enrollment belongs to the infrastructure provisioner, using its
native encrypted personal settings after the person's first sign-in.

## Bot enrollment

On a governed router, use [bank create](cli/memory.md) with the installed bot
profile. An ordinary Connect administrator has no automatic rights to this
bank. Check the mounted policy, the node-specific grant and the independently
verified protection before handing a key to its owner. Governed routers hold
the legacy command below.

### Legacy enrollment without a governed policy

On the Linux router host, preview the reviewed binding for a bot named
`notes`. The second command provisions its dedicated bank and grants access
in one operation.

```sh
anvil-serving router enroll-bot --bank notes
anvil-serving router enroll-bot --bank notes --confirm
```

First [prepare the key and deploy the fixed route](TAILSCALE-NETWORKING.md#tailscale-bound-router-keys).
The default key file is `~/.config/anvil-serving/device-secrets/notes.key`.
Use `--prepared-tailscale PATH` for a different protected location. The
managed router must already support bound keys. For key inventories larger
than the 1 MiB transport limit, use a router worker with the enrollment
filter. Older workers return the full inventory and can cause a binding hold.
Use the exact alias
`memory.notes`, bank `notes`, category `bot`, a login and a unique capability.
The command reads the mounted configuration and rejects conflicting fixed
routes, explicit Connect grants, incompatible live grants and reuse of a
revoked key. Replacing a revoked key requires a fresh key, a new reviewed
route and owner approval of the replacement binding for the existing bank.
If the owner does not support rotation, stop for an owner review. The CLI
cannot change the approved binding or reactivate the retired key.
A dedicated bank limits the bot to its own memories. Existing Connect
administrators retain their all-bank retain, recall and reflect permissions.
The receipt reports this as `connect_admin_access` for policies on the same
Hindsight origin. Verify any alternate origins independently. If the bot needs isolation
from administrators, stop here. This workflow preserves Connect's policy.

The command leaves route deployment, node grants, backups and the client's secret
store under operator control. Verify actual node eligibility separately.

The host owner installs its **trusted Python provisioner** at
`~/.config/anvil-serving/bot-bank/bot-bank.py`. An explicit `--provisioner`
overrides that path. This runs local code even during preview. Use a reviewed
absolute path with operator or root ownership and no group or other write
access along the entire path. The owner handles backend credentials privately.

The provisioner receives `preview` or `provision --confirm` and one
JSON binding on stdin. The binding contains `bank`, `alias`, `category`,
`key_id`, `login_sha256` (SHA-256 of the exact ASCII login), `capability`
and `origin`. Require independent approval of the complete binding. The
receipt's `binding_sha256` hashes Python's UTF-8 `json.dumps(binding, sort_keys=True)`.
Keep receipts private. They contain no key material.

- Preview is read-only. For an approved fresh bank return the exact binding
  under `binding` with `state` set to `absent`. Refuse an unowned existing bank.
- Provision through the backend's serialized, recoverable creation path.
  Verify ownership, journal outcome, bank identity and both stored and
  effective sensitive-data blocking. On either operation, a verified result
  contains the exact `binding`, `state` set to `verified`, and boolean
  `journaled` and `defense_verified` both true. Emit only that JSON on stdout.
  The request and reply are each limited to 4,096 bytes. Exit nonzero on
  ambiguity, a blocked write or any mismatch.
- After creation the CLI requests independent readback and rechecks the
  router before enabling the REST and MCP grants and scoped catalog at
  60 requests per minute. Confirmations lock the prepared key. If a
  newly acknowledged key fails the final readback, the command attempts
  to revoke that key and reports whether revocation was confirmed.
  A matching grant is a no-op. The `grant_present` status verifies public
  grant metadata only. The router never returns the stored verifier, so
  `credential_verified` remains false. Confirm authentication separately
  from the intended node, especially after a restore. A hold leaves
  existing banks intact. If activation was attempted and the result is
  uncertain, check the key inventory and repeat preview before any retry.

See the repository skill `anvil-serving-bot-memory`
for client acceptance, revocation and rollback.

## Uncertain router receipts

On the POSIX router host, as the queue file owner, use the actual persistent
volume path for `QUEUE` (ending in `.retains/outbox.sqlite3`). Keep the
directory mode 0700, the database and evidence files mode 0600.

```bash
anvil-serving memory outbox show --queue "$QUEUE"
anvil-serving memory outbox settle --queue "$QUEUE" --receipt "$ID" --proof "$PROOF"
anvil-serving memory outbox settle --queue "$QUEUE" --receipt "$ID" --proof "$PROOF" --proof-sha256 "$DIGEST" --confirm
```

Show lists unconfirmed sends by receipt, bank and intent digest without memory
content. Check the native outcome independently. Missing recall alone proves
nothing. Preserve the native evidence file (up to 1 MiB) outside the outbox.
If the result is conclusive, copy the three fields from that row into a private
JSON attestation and add `schema` set to `memory-outbox-outcome/v1`, `outcome`
set to `saved` or `no_effect`, the absolute `native_evidence` file path and
its `native_evidence_sha256`. Use the absolute attestation path for `PROOF`.

The operator is responsible for the interpretation of native evidence. The
command verifies the file digest and receipt binding. Review the preview before
using its `proof_sha256` to confirm. Active delivery excludes settlement.
A confirmed saved receipt is removed and a proven no-effect receipt is
rejected. Neither action submits or retries a write, nor does it release a native
bank hold. Keep unresolved receipts in custody when evidence is inconclusive.

## Owner commands

Start with the [owner journey catalog](journeys/anvil-memory.md) or the
repository skill `anvil-serving-memory`. To enroll an active person or
a prepared bot, use [bank create](cli/memory.md). Installation must supply
the protected profiles, policy, custody and recovery controls first.

On the Linux management host, run the installed CLI directly through
`sudo` from the serving owner’s login. Run `sudo anvil-serving memory bank show` to find a bank ID.
Use `sudo anvil-serving memory bank show --bank project` to check one bank.
Unavailable metadata does not establish an empty queue or a successful
recovery. Routine checks return no memory text.

Use `sudo anvil-serving memory bank check --set ID` to run an installed,
root-pinned named check set through its separate governed home device
credential. This does not grant owner access to bank contents. Treat a hold
or unavailable result as unverified.

Without qualified recovery, transfer returns a hold with no receipt.
To review a same-trust plan on an isolated installation, use
`sudo anvil-serving memory notes transfer --plan ID`. Review the selection,
collisions and recovery status before confirming with only the receipt and
`--confirm`. The installed backend holds before export or archive creation
until recovery is qualified. See [transfer guidance](cli/memory.md#preview-a-same-trust-transfer).

To give an enrolled bot two hours of recall, first inspect existing rights.
Replace the sample IDs with exact identifiers from this installation.

```sh
sudo anvil-serving memory access show --bank project --principal bot:reader
sudo anvil-serving memory access grant --bank project --principal bot:reader --for 2h
```

Check the absolute UTC deadline and remaining rights after expiry. Recall
covers facts from the entire bank. For a smaller scope, use a curated bank.
Add each operation explicitly with `--operation` when more permissions are
needed. Choose `--permanent` only for deliberately ongoing access.

For `fleet-imported`, only an enrolled bot with a separate home bank can
receive borrowed access, limited to `recall` and `retain`. New temporary
grants allow at most 24 hours. For ongoing access, explicitly select
`--permanent` instead of `--for`; the grant has no expiry but remains
revocable. This does not change the fixed fleet service grant or the bot's
home access. An expired grant remains in history; create and confirm a new
permanent grant, then refresh the client's catalog to use its new grant ID.

```sh
sudo anvil-serving memory access grant --bank fleet-imported --principal bot:reader --permanent --operation recall --operation retain
```

Confirm the preview within five minutes using its receipt. Hand the grantee
the grant ID, keeping the management receipt private. Revocation uses a
separate preview and receipt.

```sh
sudo anvil-serving memory access grant --receipt RECEIPT --confirm
sudo anvil-serving memory access revoke --grant GRANT_ID
sudo anvil-serving memory access revoke --receipt REVOCATION_RECEIPT --confirm
```

For an active temporary grant, the serving owner can run
`sudo anvil-serving memory access extend` to select that grant and review a
new absolute deadline. It preserves the grant ID and its existing operations.
The same journey can be scripted with an exact active grant ID and an ISO 8601
deadline, then confirmed with its receipt. Fleet extensions are limited to
seven days from preview and other extensions to 365 days. Update any earlier
client-side cutoff separately and refresh cached tool catalogs if needed.

```sh
sudo anvil-serving memory access extend --grant GRANT_ID --until 2032-01-15T23:59:00-08:00
sudo anvil-serving memory access extend --receipt EXTENSION_RECEIPT --confirm
```

Inspect `sudo anvil-serving memory bank show --receipt RECEIPT` after interruption.
Resolve an unknown outcome against current access before trying again.
Removing a grant preserves bank contents and other explicit grants. Expiry
cannot retract earlier responses. These commands leave the fixed fleet import
route unchanged. Append `--json` for machine-readable output.

Installation pins the local login UID, host identity digest, protected policy,
witness and receipt directories, reader group, private backend origin and
authentication file in root-owned, mode 0600 `/etc/anvil-serving/memory.json`.
Grant only the serving owner permission to run the installed command through
`/usr/bin/sudo`. Require a clean environment and forbid caller overrides.
The direct sudo invoker UID and kernel login UID must both match the
installed owner. Root shells and unattended processes cannot substitute for
that login. The service key stays in its existing owner-only file.
A focused access check reports withdrawn principals even when the active
catalog omits them. A withdrawn principal cannot receive a new grant. An unconfigured
installation refuses management commands. Neither a Connect administrator
role nor a client key authorizes these operations.

## Reviewed memory changes

The proposal service stages corrections, invalidations, restorations and
publication requests in protected storage. Staging grants no destination
access and changes no source. Each request names one versioned source, an
action, a target and an audience. The author must retain source access.

Only an interactive human reviewer with current authority can decide a
proposal. A client key associated with a human account cannot serve as the
interactive approval. The reviewer must be able to inspect the source and
authorize the target operation. Publishing also requires explicit publication
rights at the source. A borrowed read alone is insufficient.

Approval binds the reviewed text, proposal digest, reviewer and policy revision
to a single-use receipt. A change to the source or policy blocks reuse. A
rejected proposal leaves the source unchanged. If a decision was interrupted,
check the receipt and the stored decision before taking further action.
Keep the proposal database and its independent witness in owner-only storage.
A missing or mismatched witness blocks access pending recovery.

This internal contract does not itself expose new tools or perform a write to
Hindsight. A client integration must recheck authorization before showing
evidence or applying a reviewed change.

### Reviewed living handbooks

A living handbook can combine approved recurring questions with their current
refresh evidence and visible, reviewed history. The handbook preview identifies
stale and failed refreshes separately and shows a bounded Markdown diff. It
checks that every intended reader may see each cited revision; inaccessible
current evidence holds the preview, and hidden history is omitted. The entire
rendered bundle and diff are screened before review. The bundle must fit the
16 KiB recipe preview limit. A candidate can proceed
only when the approved publication recipe produces that exact bundle and the
human reviews the recipe selection.

The handbook library uses the existing recipe publication receipt, destination
readback and reconciliation flow. It does not add an owner command or grant an
assistant publishing authority. Serving a published bundle requires a current
receipt, audience membership and independent authorization for every included
revision and history entry. Access expiry or a changed source holds the result.
An uncertain write must be reconciled rather than repeated.

The reviewed handbook selection includes the handbook identity and revision,
question and refresh revisions, visible history and prior page evidence. Even
when the rendered page is unchanged, a different reviewed context needs a new
approval. The adapter rechecks the receipt and evidence around destination
readback. Withdrawal during readback leaves the outcome unresolved.

This source-level workflow requires an installed trusted handbook adapter for
approved questions, refreshes, history, screening and reader authorization.
The bundled synthetic tests exercise that contract; they do not establish that
an adapter or a user-facing handbook view is installed in a deployment.

### Cited reference material

A qualified reference adapter can return a bounded manual passage with its
source revision and page or media location. Search authorization, each passage,
the original file and any local fleet decision have separate access checks.
When a reviewed conflict relationship exists, the result labels the manual and
fleet decision separately; it does not invent a conflict from a model answer.
Permissions, source revisions and the session are rechecked before returning
material.

Reference search is held when the selected deployment has not verified the
required Knowledge Bank operations and recovery facts. A hold makes no backend
request and does not trigger an upgrade or cloud call. The core capability
catalog currently treats these surveyed operations as owner-only; an application
grant or a schema entry alone cannot override that restriction.

When search is unavailable, an interactive human may stage a linked note against
an independently authorized existing source revision. The note is a protected
correction proposal, not an indexed document or an approval. A different human
with the required source and target rights must review and approve it through the
existing proposal flow. The note does not itself publish, index or modify the
source.

This source-level integration requires a trusted deployment adapter to supply
verified capabilities, per-object authorization, current revisions, reviewed
conflict relationships and bounded backend reads. Synthetic tests exercise the
contract; they do not establish that Knowledge Banks or this adapter are enabled
in a deployment.

The linked-note proposal checks its source, session and capability state again
under the protected proposal write lock before creating a pending record.

### Opting a bot into reviewed contributions

A governed bot has no proposal workflow by default. An operator may explicitly
bind its enrolled bot subject and home bank to one human reviewer and that
reviewer's personal target bank in the protected router memory-policy settings:

```toml
[router.memory_policy]
# Set the policy, witness and workflow directories and reader_gid as usual.
bot_workflows = [{ bot_subject = "bot:example", source_bank = "bot-notes", reviewer_subject = "human:0000000000000000000000000000000000000000000000000000000000000000", target_bank = "personal-notes" }]
```

The binding is not a grant. The bot needs explicit governed access to its own
bank; the reviewer needs explicit borrowed source and publish access to that
bank and the required rights in the target bank. The reviewer identity is the
fenced policy subject, not a login or an administrator role. A missing,
ambiguous, withdrawn or expired binding, key, node or grant holds the workflow.
A changed binding holds pending proposals from its prior incarnation; restoring
the exact binding and key restores their eligibility, subject to current authorization.

An admitted bot can explain its own authorized evidence and propose a correction
or lesson through the existing memory MCP. The caller cannot select another
bank, enumerate reviewers, approve its own proposal or write a lesson to the
reviewer's bank. Connect review requires the designated human's current session
and explicit source rights. A correction stays in the bot source bank; a lesson
can reach the target only after human review, redaction and the protected
publication receipt and readback. Backend writer installation and recovery
qualification remain separate prerequisites; otherwise publication stays held.
