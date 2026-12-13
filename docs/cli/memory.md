# Anvil Memory commands

## Check a governed client

Run `sudo anvil-serving memory bank check --set ID` from the serving owner's
login, using the identifier of an installed, root-pinned check set. The check
uses a separate governed home device credential. Owner privileges do not
authorize reading bank content. A hold or unavailable result leaves the check
unverified. Append `--json` for machine-readable output.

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

## Install a check set

Use a dedicated, consenting test account and a governed personal bank. The
installer places three root-owned, mode-0600 files in the protected directory
`/etc/anvil-serving/memory-checks/`. Keep these files out of source control.

- `ID.json` selects schema `anvil-memory-check/v1`. Its remaining fields are
  `bank` (the exact home bank), `origin` (the trusted router origin),
  `credential` (a local reference name), and `suite_sha256` (lowercase
  SHA-256 of the exact suite file). Use letters, numbers, underscores and
  hyphens for names, starting with a letter or number, up to 64 characters.
- `CREDENTIAL.key` holds the referenced device bearer credential as one line.
  The router independently authorizes recall and reflection. A borrowed
  grant, an administrator role or the management metadata key cannot replace
  the account's own device permission.
- `ID.suite.json` contains the approved expectations. For example, a small
  synthetic suite can verify whether a new onboarding note is retrievable.

```json
{
  "schema": "anvil-memory-quality-suite/v1",
  "id": "onboarding",
  "version": "v1",
  "limits": {
    "max_requests": 2, "max_seconds": 60,
    "max_tokens_per_request": 1024, "max_total_tokens": 2048
  },
  "cases": [{
    "id": "location", "question": "Where is the handbook?",
    "scored": true, "expected_fact_markers": ["library"],
    "expected_source_ids": ["onboarding-guide"],
    "expected_answer_markers": ["library"],
    "forbidden_markers": ["private-canary"],
    "contradiction_markers": ["warehouse"],
    "expect_abstention": false, "abstention_markers": []
  }]
}
```

Use up to twenty questions. Set `expect_abstention` to true with an empty
answer list and explicit abstention markers for an unknown answer. The token
budget limits the requested maxima. It does not measure the model's internal
work. Compare scores only for the same bank and suite digest. Review missing
sources even if the answer matches. Inspect unavailable, truncated and
unscored results separately. Deterministic marker checks cannot establish
semantic correctness by themselves.

A successful command means a report was generated. Check each case before
accepting the result. Require scored coverage of every expected behavior,
no detected disclosure or contradiction, and no missing, incomplete or
unavailable observations. `expected_source_ids` refers to document IDs.
A fact ID cannot satisfy it. When documents are specified, only their
returned facts count toward the expected fact markers. Disclosure checks
also inspect metadata and citations. A truncated response cannot establish
clean retrieval or the absence of a forbidden marker.

## Authorize or pause a publication

Run `sudo anvil-serving memory notes publish --recipe guide`. Inspect the
source IDs, destination, fields, audience, transformation and expiry. Check
the separate human decision in Connect. To suspend the recipe, add
`--disable` to the preview. A missing profile does not prevent suspension.
Confirm either preview within five minutes.

```sh
sudo anvil-serving memory notes publish --confirm --receipt RECEIPT
```

Confirmation records owner authorization. For unattended recipes it also
requests a bounded refresh of existing publications from the installed
writer. Check the returned job status separately. Missing writers hold the
batch. A new source requires review. Check owner consent with
`sudo anvil-serving memory bank show --receipt RECEIPT`. A replacement or
suspension invalidates pending jobs. It cannot recall delivered copies.

The installer pins a root-owned, mode-0600 profile at
`/etc/anvil-serving/memory-publications/guide.json`. Use schema
`anvil-publication/v1`, the human `decision` identifier, an absolute
`expires_at` in epoch seconds and the approved `recipe` object. Pin its
`id`, `revision`, `source_bank`, `target_bank`, `source_ids`, `fields`,
`audience`, `transformation`, `transformation_digest`, `policy_revision`
and boolean `unattended`. Only existing publications with unchanged scope
can refresh automatically.

A worker must independently verify the current human decision and the
protected writer's recovery and conditional-write guarantees. The owner
receipt cannot replace either check. A lesson needs its own human decision.

If a batch reports an unresolved job receipt, run
`sudo anvil-serving memory notes publish --confirm --receipt JOB_RECEIPT`
to read back that exact job under the current authorization and installed
writer. This records an outcome only after the original write is verified
and issues no retain. Bank show can acknowledge historical receipt custody.
In Connect Home, select **Check publication** on an approved lesson with an
unknown outcome to request the same readback. Viewing history only reads
status.

The isolated tests use a controlled writer. Ordinary Hindsight installations
without that writer remain unable to apply these jobs.
