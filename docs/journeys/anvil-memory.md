# Anvil Memory

Anvil Memory gives people and assistants a shared place to save and recall
selected facts across tools. Hindsight stores those facts in separate banks.
Each bank has its own readers and writers.

## Pick up a project in another assistant

You and a coding assistant work out why a build keeps failing. Save the
verified fix in a project bank. Tomorrow you open a different editor.
An authorized assistant can recall the fix without searching yesterday's
chat or importing the entire conversation. If the instructions go stale,
a writer can save a correction and other readers can find it.

For a research task, give a second bot two hours to recall facts from
that bank. Grant permission to write only if you want it to contribute
findings. The writer tag lets you distinguish its contributions from
the first bot's. Expiration stops future access through the grant.
It cannot take back text a cloud assistant already received.

The [gateway](capability-gateway.md) checks each client's identity.
[Anvil Connect](anvil-connect.md) controls browser access to published
apps. A browser login alone does not authorize the bot to read a bank.

[Explore all journeys](index.md)

## Who manages access?

Use the management host to enroll a person or bot, inspect a bank and
decide who needs access. The serving owner runs the installed CLI through
direct sudo. Root access on another host or a Connect administrator role
does not confer those permissions. Routine inspection returns no memory text.

## Set up your first bot

[Start with Hindsight](../memory/hindsight.md), then [enroll a device](../memory/tailscale.md)
or [connect ChatGPT through a relay](../memory/chatgpt.md). For an existing
client, [share a bank](../memory/access.md) or [troubleshoot access](../memory/troubleshooting.md).

<!-- product-journey:anvil-memory -->

## Owner journeys

| Trigger | Command after `sudo anvil-serving` | Decision and output | Permission | Verification |
| --- | --- | --- | --- | --- |
| A write appears delayed | `memory bank show` | Check one bank's queue, failures and protections or look up a receipt | Owner inspection | Compare the operation ID and current status with the responsible service |
| A governed client needs checking | `memory bank check` | Check an installed named set through a separate governed home device credential | Owner inspection | Treat a hold or unavailable result as unverified |
| A person or bot needs a home | `memory bank create` | Review the verified subject, target, readers and protections | Owner confirmation and installed identity profile | Verify the binding and test the intended client |
| Access is unclear | `memory access show` | Inspect effective operations, overlaps and withdrawals | Owner inspection | Compare active grants with discovery and an authorized call |
| A collaborator needs temporary access | `memory access grant` | Review the entire bank, operations, UTC deadline and residual rights | Owner confirmation | Verify scoped access and refusal at expiry |
| A temporary grant needs more time | `memory access extend` | Select one active grant and review its preserved ID, operations and new deadline | Owner confirmation | Refresh the borrower catalog when required and verify the new cutoff |
| A reviewed note should stay current | `memory notes publish` | Inspect or disable the exact recipe | Owner confirmation plus human approval | Confirm scope, job receipt and independent reader access |
| Sharing should end | `memory access revoke` | Review one grant and what will remain | Owner confirmation | Retry a previously valid call and verify other grants still work |
| A selected set needs a same-trust copy | `memory notes transfer` | Preview the installed plan and its collision and recovery holds | Owner confirmation | Verify the destination and preserve the source |

See [enrollment](../cli/memory.md) and [permissions](../HINDSIGHT.md#owner-commands)
for the commands and installation requirements. A mutation preview yields a
single-use receipt. After an interruption, inspect the receipt and reconcile
the actual state before repeating preview. An unknown outcome can include an
applied write.

## Check a temporary grant

Start with two hours of recall. Synthesis, source inspection and writes need
separate authority. Verify REST and MCP discovery and invocation. After
expiry or revocation, confirm the grant disappears from discovery and a
previously valid call is denied. Check overlapping grants separately.
Revocation preserves stored content and cannot withdraw previous replies.

### Give an enrolled bot temporary fleet access

The owner can preview a grant for the entire service-owned `fleet-imported`
bank. This example allows the bot to recall facts and save new research.

```sh
sudo anvil-serving memory access grant --principal BOT_ID --bank fleet-imported --for 24h --operation recall --operation retain
```

The initial maximum is 24 hours from preview. Omit both operation flags for recall
only. Check the identity, operations and deadline before confirming with
`sudo anvil-serving memory access grant --confirm --receipt RECEIPT`.
The bot uses its existing key and verified node with the returned
[grant reference](../HINDSIGHT.md#time-limited-access-to-another-bank).
Use `memory access revoke --grant GRANT_ID` to preview early revocation.
The fixed fleet grants and the bot's home route stay in place.
Expiry ends access. Research already saved stays in the shared bank.

For deliberately ongoing access, replace `--for 24h` with `--permanent`.
The owner still reviews and confirms the receipt. This grant has no expiration
and can be revoked through the same command. If an earlier temporary grant
expired, leave its history intact and use the new permanent grant ID. Refresh
the client's tool catalog and remove any earlier local cutoff through its
supported configuration.

For an active temporary grant, run `memory access extend` in an owner terminal
to choose a later absolute deadline. Select **Extend** to confirm, or use
the default **Cancel** to leave access unchanged. The deadline can be up to
seven days from preview for fleet loans and 365 days for other temporary
grants. Check any client-side deadline as well. The noninteractive form is
`sudo anvil-serving memory access extend --grant GRANT_ID --until TIMESTAMP`.
Review the resulting receipt and confirm with only `--confirm --receipt`.

## Identify the bot that saved a memory

In Hindsight, inspect the tags on the source record. For example, when an
enrolled bot with the home bank `researcher` saves a note in another bank,
the governed router adds `writer:bot:researcher`. The same tag follows that
bot on home and fleet writes through REST and MCP. Callers can filter recall
by this tag. The router reserves the `writer:bot:` prefix on retain.

The tag identifies the authenticated bot that submitted the note. A bot can
quote someone else, and a derived observation can combine several sources.
Earlier records and writes outside this router have no such guarantee.

## Client boundary and compatibility

Keep owner administration out of assistant tools. Users review personal
content through an authorized application. The serving owner's control over
grants provides no general permission to read bank contents. Keep the fixed
`memory.imported` alias and its existing fleet data, REST and MCP contracts
and curated import path intact. Before cutover, compare effective rights and
prove current-version recovery of acknowledged writes. Verify a known fact
and fresh marker with the unchanged client before and after cutover and a
rollback rehearsal. Check that no override can select a different bank.

## Resolve an uncertain send

The queue file owner uses `memory outbox show` to identify an uncertain
receipt and `memory outbox settle` to review independent native evidence.
Confirm the exact preview only for a proven outcome. See the
[owner procedure](../HINDSIGHT.md#uncertain-router-receipts). Neither operation
replays a write or releases a native bank hold.
