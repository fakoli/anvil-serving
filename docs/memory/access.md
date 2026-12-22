# Share a bank, extend access and revoke it

Suppose the device bot has a useful note in `reader`. You want the ChatGPT
bot to find it, perhaps add a correction, then lose access without losing
its own bank. Use one grant per borrower and bank. Leave each home route
and the existing `memory.imported` fleet route in place.

## 1. Inspect the exact borrower and bank

Run owner commands from the serving owner's direct login on the management
host. Check that [both bots work](chatgpt.md#5-verify-a-real-tool-call)
before starting a timed grant.

```sh
sudo anvil-serving memory bank show --bank reader
sudo anvil-serving memory access show --principal bot:assistant --bank reader
```

Verify the bank owner and effective rights. Use the exact enrolled subject,
which can differ from a display name. Record existing access so you can
identify what a later revocation should leave in place.

!!! warning "Decide whether the whole bank is appropriate"
    Recall can return facts from anywhere in the bank. If you only want
    to share a few notes, [publish a reviewed selection](../HINDSIGHT.md#reviewed-memory-changes)
    into a separate bank. A tag or a prompt is insufficient isolation.

## 2. Choose one grant

Each command below creates a **preview**. Pick only the example you need.
Showing facts (`recall`), adding information (`retain`) and asking Hindsight
to synthesize an answer (`reflect`) are separate permissions.

### Let the assistant read for two hours

The default is recall only. This is a good first test.

```sh
sudo anvil-serving memory access grant --principal bot:assistant --bank reader --for 2h
```

### Share a working bank indefinitely

Choose this when the bot should be able to add new material until you revoke
access. A retain can introduce information other readers will see.

```sh
sudo anvil-serving memory access grant --principal bot:assistant --bank reader \
  --permanent --operation recall --operation retain
```

For a human collaborator, run a **separate** preview using that person's
enrolled Connect principal in place of `bot:assistant`. Verify the human
account binding and confirm separately. Never sign in as the bot.

### Give one bot a day of fleet research

Use this only after checking the intended client's home recall. A new
`fleet-imported` grant requires an enrolled bot with its own home bank.
The initial term is at most 24 hours. Only recall and retain are allowed.
Omit `--operation retain` for read-only research.

```sh
sudo anvil-serving memory access grant --principal bot:assistant --bank fleet-imported \
  --for 24h --operation recall --operation retain
```

For the device bot repeat the process with `bot:reader`. The two grants
have separate IDs, deadlines and revocation controls. Keep a record of
which client uses which reference.

## 3. Confirm the reviewed preview

1. Check the borrower, bank, operations, absolute UTC expiry or permanent
   status, and remaining rights after expiry. If anything differs, discard
   the preview and start again.
2. Within five minutes replace `RECEIPT` with the private preview receipt.

    ```sh
    sudo anvil-serving memory access grant --confirm --receipt RECEIPT
    ```

3. Repeat `memory access show` for the exact borrower and target bank.
   Check the effective operations and expiry. Give the client operator the
   **grant ID** through protected configuration. Keep the management
   receipt with the serving owner.

| Value | Who uses it | Purpose |
| --- | --- | --- |
| Device key | Bot service | Authenticate the request alongside the verified device |
| Preview receipt | Serving owner | Confirm one inspected change or investigate an interruption |
| Grant ID | Borrower or relay | Select a specific authorized bank on a request |

## Use a grant

Choose the format your actual client speaks. Replace `example-grant` with
the ID for **this** borrower. A grant reference cannot authenticate a call.
Never put it in a special HTTP header. Keep the usual device authorization.

### Direct REST

On the enrolled device, send the following JSON to `POST /v1/memory` using
the [same protected header](tailscale.md#6-test-from-the-intended-device)
and its own HTTPS listener. Use `grant_id` in place of `alias`. Omit `bank`.

```json
{"grant_id":"example-grant","operation":"recall","arguments":{"query":"What code does the practice project use?"}}
```

For an authorized write use a fresh harmless note on a practice bank.

```json
{"grant_id":"example-grant","operation":"retain","arguments":{"content":"The practice project's review day is Tuesday."}}
```

Borrowed recall returns bounded fact text. A borrowed write reports
`accepted: true` on success. Keep tags and custom metadata out of borrowed
calls. Verify a new note from another authorized session after processing.

### Direct MCP or packaged bridge

Initialize the MCP client and refresh `tools/list`. On `/v1/memory/mcp`,
select a reference advertised for the specific tool. The ID goes **inside**
the tool arguments. Here is a complete call after initialization.

```json
{
  "jsonrpc": "2.0",
  "id": 2,
  "method": "tools/call",
  "params": {
    "name": "memory_recall",
    "arguments": {
      "grant_id": "example-grant",
      "query": "What code does the practice project use?"
    }
  }
}
```

For a permitted write use `memory_retain` with `grant_id` and `content`.
A home call uses `alias` instead. A recall-only reference should be absent
from the write tool's choices.

### ChatGPT with a restricted adapter

Have the relay operator add the approved name, reference, operations and
deadline to its protected mapping. Check local discovery and recall first.
Refresh the ChatGPT plugin's tool list and open a fresh conversation.
For a grant to `reader` try this prompt.

> Use the memory tool to look up the practice project’s code in the reader
> bank. Tell me which bank the tool used. Do not save anything.

Compare the invocation with the relay’s advertised choices. The chat
selects `reader`. The adapter supplies the reference. Never paste a
credential or owner receipt into chat.

### Identify the writer

On routers with bot attribution, inspect the newly retained item from an
authorized owner view. A write by the assistant to `reader` carries
`writer:bot:assistant`. A write by the device bot carries `writer:bot:reader`.
The router derives this from the verified bot's home binding. Callers cannot
set the reserved writer tag. Earlier records are unchanged. The tag
identifies the service, not the person who used a shared connection.

## 4. Extend a running grant

1. Run `sudo anvil-serving memory access extend`. Select the active
   temporary grant. Check the borrower, bank, ID and old deadline.
2. Set the new cutoff. For “through Friday” include the date, time and
   time zone. Review the UTC result. Choose **Extend** to accept, or
   **Cancel** to leave it alone.
3. Check the same grant ID in `memory access show`. Operations must match.
   Update any earlier deadline stored on the relay separately. Refresh
   discovery and verify recall through the real client.

For an explicit deadline, replace `GRANT_ID` and `DEADLINE` before running.
Use ISO 8601 with `Z` or a numeric offset such as `2032-01-16T23:59:00-08:00`.
The example illustrates syntax only. Pick a later deadline within seven days
of preview for fleet grants or 365 days for other grants.

```sh
sudo anvil-serving memory access extend --grant GRANT_ID --until DEADLINE
sudo anvil-serving memory access extend --confirm --receipt EXTENSION_RECEIPT
```

Inspect the first result before using its receipt in the second command.
An expired grant needs a new preview and a new reference.

## 5. Revoke and prove access has ended

Preview the removal by ID. Verify all remaining rights before confirming.

```sh
sudo anvil-serving memory access revoke --grant GRANT_ID
```

```sh
sudo anvil-serving memory access revoke --confirm --receipt REVOCATION_RECEIPT
```

Refresh discovery. Confirm the old reference disappears and the previously
successful recall with that ID now fails. Remove the stale relay mapping.
Repeat home recall and check any separately authorized bank still works.
Use the same checks after expiry. Revocation leaves retained notes and
previously returned answers intact.

If the command stopped mid-change, [inspect its receipt](troubleshooting.md#an-owner-command-failed)
before making a second attempt.
