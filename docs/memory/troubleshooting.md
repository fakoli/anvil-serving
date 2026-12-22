# Troubleshoot a memory connection

Start at the first hop that failed. Use a fabricated practice note, its
timestamp and the operation name. Keep raw responses, device addresses,
screen recordings, request headers and receipts in protected storage.
Never paste a memory dump into a support ticket.

## An owner command failed

If a create, grant, extension or revocation was interrupted, find the
receipt in the original private preview. Check that attempt before retrying.

```sh
sudo anvil-serving memory bank show --receipt RECEIPT
sudo anvil-serving memory access show --principal bot:assistant --bank reader
```

| Observation | What to check next |
| --- | --- |
| Owner verification fails | Use the installed command through direct sudo from the original serving-owner login on the enrolled Linux host. Check the UID and host binding with the installer. |
| Subject unavailable | Verify the exact subject in inventory. A bot name in ChatGPT does not enroll it. Check withdrawal and account recovery history. |
| Preview expired | Check current access, then obtain a fresh preview. Never combine confirmation with new scope flags. |
| Bank exists but enrollment is on hold | Ask the backend owner to verify the creation journal, ownership, effective protection and key state. Preserve the original receipt. |
| Grant denied for fleet | Verify a separate bot home, only recall or retain, and either an initial term of 24 hours or less or explicitly selected `--permanent` access. Check the active ID before extending a temporary grant. |
| Many grants fail together | Compare policy generation, witness, read-only mounts and reader group. Keep access closed while recovering a missing or stale witness. |

## A device cannot use its home bank

1. On the client, check `tailscale status`. On the router, compare
   `tailscale serve status` with the [intended listener](tailscale.md#4-forward-only-the-verified-identity).
   Confirm the HTTPS hostname, port and socket. Check a refused TCP
   connection before changing application permissions.
2. Check the effective network rule and the application capability
   independently. Compare the signed-in login and source address observed
   by Serve with the installed profile. A new node can keep a familiar name
   while receiving a different address.
3. Check that the configured key ID matches the route and that its home
   alias is spelled correctly. Keep the raw key private. Inspect the
   router's bounded decision records for the failed request. A direct TCP
   call cannot supply a trusted Serve identity.

## ChatGPT cannot reach the bank

Test the same harmless query at each layer. Stop at the first different
result. Avoid extending or replacing a grant just to refresh a tool list.

| Last successful check | Symptom | Next action |
| --- | --- | --- |
| Owner shows effective access | Relay recall fails | Verify the relay's own home call, then its borrowed reference, operation and earlier local expiry if present. |
| Relay REST works | Bank missing from local MCP | Inspect `tools/list` for the same operation. Check the adapter's approved mapping or the packaged bridge's grant choices. |
| Local MCP works | Tunnel rejects credentials | Run `tunnel-client doctor --profile assistant --explain`. Check the project's organization, restricted key permissions and tunnel ID at the client. Never substitute the Anvil key. |
| Tunnel is ready | Missing from ChatGPT | Verify the selected ChatGPT workspace association and the plugin creator's Tunnels Read + Use permission. |
| Local tool lists the bank | ChatGPT rejects the name before the relay sees a call | Refresh tool discovery for the selected plugin, reconnect if required and try a new chat. Compare the offered choices. Avoid creating another tunnel. |
| Chat shows a tool response | Wrong or missing fact | Check the exact tool, bank selector, processing state and query. A successful recall may legitimately be empty. |

## A request returned an error

Identify the component that emitted the error before acting. For MCP,
inspect tool errors even when the transport returned HTTP 200.

| Signal | First check |
| --- | --- |
| 401 or 403 | Distinguish Platform authentication, the bot's key and node binding, and the bank's active operations. |
| 404 or validation error | Compare the request path, alias and advertised schema. Use one selector. A relay-specific `bank` field is invalid on the direct router API. |
| 429 | Look for the first service that rejected the call. If the relay saw no request, check tunnel and workspace limits first. Respect retry guidance. |
| 503 or 504 | Check the private API, authorized service credential, workload and deadline. Investigate an interrupted write before resubmitting it. |

## A write is missing or appears twice

1. Check whether the caller received acceptance or lost the connection.
   Inspect `sudo anvil-serving memory bank show --bank reader` for queue,
   failure and protection status. Use the actual target bank.
2. Ask an authorized reader in a new session to recall the unique marker.
   Inspect its writer tag where available. A rejected sensitive item should
   stay rejected. Never weaken the defense to force it through.
3. If the write ledger is stalled or the result is unknown, pause new
   writes to that bank. Preserve the operation ID and ask the backend
   owner to reconcile the journal against committed writes. Verify recovery
   before retrying. A timeout alone cannot tell you whether the write landed.

## Connect cannot open Hindsight

If Connect says memory is temporarily unavailable, first verify your
administrator group membership and refresh the session. Have the Connect
operator check the [governed account configuration](../HINDSIGHT.md#governed-connect-accounts),
control-plane proxy, upstream health and the matching request log. Check a
known bot home call independently. Changing a bot grant cannot repair a
Connect session.

## Clean up the exercise

Revoke only the practice grants and [verify denial](access.md#5-revoke-and-prove-access-has-ended).
If retiring a test device, have the owner withdraw its credential and remove
only the associated listener and policy entries after checking dependencies.
Retire any dedicated plugin and tunnel. Confirm existing Connect and fleet
access still works. Apply your retention policy to practice notes separately.
