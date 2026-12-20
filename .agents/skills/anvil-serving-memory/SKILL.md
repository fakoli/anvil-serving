---
name: anvil-serving-memory
description: Inspect Anvil Memory health, enroll a person or bot, preview scoped access changes, or review a same-trust transfer on a managed serving host. Use when the serving owner needs to govern Hindsight memory across the fleet.
---

# Operate Anvil Memory

Use the [journey catalog](../../../docs/journeys/anvil-memory.md) and the
installed CLI's focused help. The management host must verify the serving
owner's direct sudo login. A Connect admin role alone grants no bank access.

## Inspect first

Run `sudo anvil-serving memory bank show`. For a particular bank, use
`--bank BANK`. Report queue state, failed jobs and recovery evidence separately.
Unavailable metadata leaves status unknown. Check active and residual grants
with `sudo anvil-serving memory access show --principal ID --bank BANK`.
A policy decision alone cannot prove a credential works.
Use `sudo anvil-serving memory bank check --set ID` for an installed,
root-pinned named check set. It uses the separate governed home device
credential, not owner access to memory contents. Treat a hold or unavailable
result as unverified; do not substitute a privileged content read.

## Choose the authorized change

- For enrollment, use `sudo anvil-serving memory bank create --principal ID`.
  Follow [installation prerequisites](../../../docs/cli/memory.md). Verify
  the existing Connect identity or the [bot device and capability](../anvil-serving-bot-memory/SKILL.md#prepare-a-fresh-deployment).
  Compare subject, bank, readers, operations and required protection.
  Keep handoff material in protected storage. Never send keys through chat.
- For two hours of recall, preview
  `sudo anvil-serving memory access grant --principal ID --bank BANK --for 2h`.
  This covers the whole bank. For a subset, choose a separately curated bank.
  Require specific authorization for additional operations or permanent access.
  Check existing grants and the UTC deadline.
- For publication, use `sudo anvil-serving memory notes publish --recipe ID`.
  Check the selected sources, readers, transformation, approval and expiry.
  Use `--disable` to stop new jobs. Owner consent alone cannot publish a note.
- For revocation, preview
  `sudo anvil-serving memory access revoke --grant GRANT_ID`. Check which
  rights remain through other grants. Preserve the bank and its contents.
- To extend an active temporary grant, run
  `sudo anvil-serving memory access extend`. Review its unchanged recipient,
  bank, and operations before choosing a later absolute deadline. The scripted
  form requires both `--grant GRANT_ID` and `--until TIMESTAMP`.
- For a same-trust copy, preview
  `sudo anvil-serving memory notes transfer --plan ID`. Review the installed
  plan, selected documents, collisions and recovery status. The installed
  backend holds before export or archive creation until recovery is qualified.
  Do not interpret a hold as a copy, overwrite existing material, or retire
  the source without a separately authorized, verified operation.

## Confirm and verify

Use existing authorization for the exact reviewed scope. Run the same command
with only `--confirm --receipt RECEIPT` after the action name. A hold or
a changed selection needs investigation and a fresh preview. Inspect
`sudo anvil-serving memory bank show --receipt RECEIPT` after an interruption.
Reconcile the native inventory, creation record, key and journal before a new
attempt. Never force adoption or restore an old policy over newer revocations.

Recheck access from the intended client. Verify REST and MCP agree, disallowed
operations stay denied and the home bank stays unchanged. Check expiry or
revocation with a fresh discovery and a previously valid call. Expiry cannot
retract disclosed information. Verify the unchanged `memory.imported` client
and Connect sign-in before reporting a cutover. Report source, installed,
client and recovery results separately. Keep credentials and memory contents
out of evidence.

## Queued retains

A queued receipt confirms local custody only. Never resubmit a queued request.
For a root-owned queue use `sudo anvil-serving memory outbox show --queue PATH`.
For other ownership, run as the file owner. Preview a proven outcome with
`sudo anvil-serving memory outbox settle --queue PATH --receipt ID --proof FILE`
as appropriate. Read docs/HINDSIGHT.md before confirmation. Preserve uncertain
receipts when native evidence is inconclusive. Recall alone cannot prove absence.
