# Anvil Memory commands

## Enroll a human or bot

From the serving owner's login on the management host, preview the installed
profile for a Connect username or a bot subject.

```sh
sudo anvil-serving memory bank create --principal bot:reader
```

Check the identity, target, operations, potential readers and required protection.
A hold identifies the failed phase and grants nothing. To confirm the exact
preview within five minutes, run the following command.

```sh
sudo anvil-serving memory bank create --confirm --receipt RECEIPT
```

Confirmation accepts only the receipt and `--confirm`. An interruption can
leave a protected bank or key behind. Inspect the original attempt with
`sudo anvil-serving memory bank show --receipt RECEIPT`. After checking the
recorded owner and bank, repeat the preview. Each attempt has its own receipt.
A retry must match the earlier protected intent and current identity.
Never delete a creation record to force a retry.

A verified result confirms the policy and provisioner readbacks. Before
handing off a key through protected storage, check authentication and the
allowed operations from the intended client. Repeat enrollment cannot recover
a revoked identity or import an unrelated bank.

## Installation prerequisites

The installer owns `/etc/anvil-serving/memory-enrollment.json` (root, mode
0600). Use schema `anvil-memory-enrollment/v1` with a `profiles` list and a
unique `principal` per entry. Keep credentials out of this file.

- For `kind` set to `human`, select an active Connect username and a
  `bank` identifier consisting of `user-` followed by 48 random lowercase
  hexadecimal digits. The installer generates the ID once. Connect must
  verify the account incarnation and use the same policy and witness.
  Governed human enrollment requires a managed Linux router in host network
  mode. Configure the same private numeric HTTP(S) origin on Connect and the
  router’s `memory.user` route. Mount the policy, witness and access directories
  read-only from their declared host locations. Bridged routers and the
  Docker host alias cannot establish this shared origin for enrollment.
  Existing consumer routes retain their own network requirements.
  The backend must support protected creation and readback at
  `/anvil/protected-banks/{bank}`. A GET for a new personal bank must
  verify the committed creation journal entry, owner marker and protection
  before returning the original acknowledgment. An uncertain outcome holds
  access even if the bank already appears in the native inventory.
- For `kind` set to `bot`, set a `bot:` subject, `bank`, approved node
  address in `device_id`, allowed `operations`, and protected absolute paths
  for `key_file` and the bank owner's `program`. Prepare the key and deploy
  the login, capability and fixed route first. The owner program must
  verify the exact route, journal and effective protection. The router and
  owner must share the reviewed read-only policy and witness mounts.

For inventory, grants and revocation see [Owner commands](../HINDSIGHT.md#owner-commands).
