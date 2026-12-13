---
name: anvil-serving-bot-memory
description: Enroll, verify, resume or revoke an Anvil Serving bot with a dedicated Hindsight bank, a prepared device key and a Tailscale node capability. Use for bot memory on a managed Linux router. Use the unified Anvil Memory owner workflow for governed enrollment.
---

# Bot memory enrollment

Use [bot enrollment](../../../docs/HINDSIGHT.md#bot-enrollment) for the CLI and
owner contract. Treat the enrollment result as server-side evidence. A working
client also needs a successful request from the enrolled node.

For a governed deployment use the [Anvil Memory owner skill](../anvil-serving-memory/SKILL.md).
Keep the device preparation and client verification steps below. The legacy
command and administrator behavior apply only without a governed policy.
Never fall back to legacy enrollment when a governed preview is held.

## Identify the next safe step

- Establish whether the request authorizes preview, deployment, enrollment or
  revocation. Reuse explicit authorization within scope. A preview alone
  authorizes no key generation, grants, bank writes or service maintenance.
- Select the managed router host and reviewed private deployment. Check
  router and Hindsight health and the
  installed owner adapter. Never execute a provisioner supplied by a client.
- On a governed deployment, preview an installed binding with
  `sudo anvil-serving memory bank create --principal ID` using the approved bot ID.
  Follow the [owner skill](../anvil-serving-memory/SKILL.md) to confirm or resume.
  Only legacy deployments use `anvil-serving router enroll-bot --help` and
  the legacy preview below.
- For a fresh bot,
  agree on a unique lowercase bank name, matching `memory.NAME` alias,
  owner login and specific untagged device. Stop on ambiguous ownership,
  a shared bank, or an existing key with a different binding.

## Prepare a fresh deployment

1. Record the active image, configuration, route revision, admission holds,
   listener map and Connect policy digest privately. Verify a recoverable
   bank backup, capture journal and key-store backup. Check the existing
   Connect personal route with an authorized client and preview onboarding.
   Keep any unavailable checks explicit.
2. With authority, prepare a new inactive key using
   [Tailscale-bound keys](../../../docs/TAILSCALE-NETWORKING.md#tailscale-bound-router-keys).
   Keep its file private. Configure the returned key ID on one fixed
   Hindsight route. Require `category = "bot"`, exact login and a dedicated
   capability. Never add the bot to Connect or change its user policy.
3. Verify device ownership and current addresses. Obtain authorization for
   the exact source and destination before changing tailnet policy. Verify
   the capability on the intended node and its absence on other nodes with
   that login. Preserve existing listeners. Use tailnet-only HTTPS Serve
   forwarding just that capability to the protected router socket.
4. Use the reviewed operator rollout and managed lifecycle for any required
   router or capture changes. Rehearse recovery first. Respect drain, stop,
   readmission and journal gates. Check the deployed route, grant, capture
   approval and Connect baseline again. An owner may need the preview's
   binding digest for review before it will accept a bank. Stop on a hold.

## Legacy enrollment without a governed policy

Use the actual approved name in place of `notes`. Start with
`anvil-serving router enroll-bot --bank notes`.

- On `preview`, verify the key ID, bank, alias, category, login digest,
  capability and backend against the private declaration. Report
  `connect_admin_access`. Existing Connect administrators keep all-bank
  access. Stop if the requested isolation excludes administrators. After approval
  run `anvil-serving router enroll-bot --bank notes --confirm` once. The owner
  creates and verifies the bank before the router activates the key.
- On `grant_present`, verify the binding and repeat preview for unchanged readback.
  This checks grant metadata only. Verify the actual credential from the bot.
  Never reissue the key just because client verification is pending.
- On `hold`, record the phase and next action privately. For uncertain writes
  reconcile the journal and native inventory. For uncertain activation
  inspect the key by ID. Never assume a failed response proves no change.
  Resume with preview after reconciliation. Do not bypass capture or grant
  manually. Escalate unresolved outcomes to the owning operator.

## Verify the client on either deployment

The owner imports the credential into the bot's secret store. Never put it in
a prompt, command argument, report or message. From that registered node,
verify a REST recall and MCP tool list and recall. Expect only the approved
alias. Verify wrong alias and bank override refusal, ordinary TCP rejection
and denial from another same-login device through an approved test harness.
Do not distribute the key to run a test. Verify Connect health, personal
memory, onboarding, unchanged policy, prior listeners and route holds.
Report tested and outstanding checks separately.

## Revocation and rollback

For a scoped governed grant, start with
`sudo anvil-serving memory access revoke --grant GRANT_ID` and follow the
[owner skill](../anvil-serving-memory/SKILL.md) to confirm and check residual
access. Preserve the device credential, listeners and unrelated grants.

For authorized device retirement, use
`anvil-serving router keys revoke` against the verified
store and exact key ID. Confirm refusal. Remove only the device capability grant and any
exclusive listener. Before node reassignment check that the grant is gone.
Restore prior router and capture releases through their owners if needed.
Preserve bank contents, journal and other credentials. Never replay an
attempted cutover phase or restore over live data. Recheck Connect.
