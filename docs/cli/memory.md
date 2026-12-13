# Anvil Memory commands

## Rehearse extraction rules offline

Run an owner-installed synthetic fixture without sending data to a model or
backend:

```sh
sudo anvil-serving memory bank create --rehearsal FIXTURE_ID
```

The owner installs `/etc/anvil-serving/memory-rehearsals/FIXTURE_ID.json` as
a root-owned 0600 file under root-owned, non-writable directories. The closed
`anvil-extraction-rehearsal/v1` fixture names its `id`, `revision`,
`data_kind: "synthetic"`, bounded `before` and `after` rule lists and `samples`.
Each rule supplies `contains`, `fact` and `observation`; each sample supplies
`id`, synthetic `text`, `expected_facts`, `expected_observations`, and
`questions` with an `id`, expected `fact` and boolean `expected`. These are
fixed independent expectations, not model grading. Only the built-in substring
rules run: the fixture cannot supply code, endpoints or external-delivery settings.

The report compares missing and unexpected facts and observations, correct
question answers, changed sample counts, measured elapsed and CPU time, and
external calls and model tokens. It does not return sample text. A regression
is detected for each fact, observation and question on each sample, even when
an improvement elsewhere offsets aggregate totals. A regression holds for
quality; otherwise recovery remains unverified and production work
is held. This offline rule test does not benchmark a Hindsight deployment or
inspect production inventory.

## Create a clean role bank

Preview a human-approved role template proposal using the existing bank creation
command:

```sh
sudo anvil-serving memory bank create --template PROPOSAL_ID
```

The reviewed text must be a role template containing only instructions and
saved question definitions. The preview shows those fields, the reviewer,
fresh bank identity and template digest. Confirm the exact receipt with
`sudo anvil-serving memory bank create --confirm --receipt RECEIPT`. A
sensitive or malformed template is held for review. A missing qualified
create and recovery adapter returns a recovery hold; the current metadata-only
owner transport does not create role banks. A verified result means the bank
was independently checked empty of documents, facts, grants, keys, history and
webhooks. The author's original source grant and the reviewer's permissions
must remain current through creation. Starter content is a separate reviewed
publication.

If confirmation returns an uncertain outcome, inspect the original receipt
with `sudo anvil-serving memory bank show --receipt RECEIPT`. A bank may
already exist. An unresolved receipt blocks further use of that template
even after expiry. Require independent recovery of both the backend bank
and policy before settling it. Never repeat creation to resolve uncertainty.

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

## Preview a same-trust transfer

On an installation without isolated recovery evidence, the owner command
returns a recovery hold before export. It issues no preview receipt. Live
fleet imports stay disabled. To check a named plan on an isolated copy, run
`sudo anvil-serving memory notes transfer --plan ID`.

The installer pins the selection under
`/etc/anvil-serving/memory-transfers/ID.json` with separately protected plan,
human authorization, credential and isolation files. Require two independent
recovery attestations covering subset export and merge import for that
instance and exact plan. The attested isolated writer needs exclusive access,
protected backend artifact storage and a destruction deadline within 24 hours.
Use an HTTPS loopback listener with a unique per-instance certificate pinned
by the isolation and recovery attestations. Require separate destination
permissions for detail, retention and export. The last permission covers the
independent readback archive.

The installation needs an enforcement layer at job submission. It must advertise
`anvil-transfer-guard/v1` with the attested instance on the version endpoint,
report the actual bank revision as `anvil_transfer_revision`, and check the
instance, current authority generation, policy and destination revisions,
selection digest and deadline atomically before accepting a guarded request.
It must acknowledge the SHA-256 of the accepted `X-Anvil-Transfer-Guard`
header. Ordinary Hindsight 1.2.1 alone cannot meet these conditions. The
client refuses it and never falls back to unguarded requests.

For an isolated backend, use `TransferGuard.admit` at the queue boundary.
Bind the digest to a trusted selection with the exact banks, document IDs,
download path and screened archive hash. The backend must serialize changes
to that selection, authority, policy and bank revision with the synchronous
enqueue under one lock. The acknowledgment covers admission only. The
included TLS rehearsal uses a synthetic queue. Installing the client alone
leaves native transfer on hold.

Keep each file root-owned at mode 0600. A copied profile alone cannot establish
recovery. The command checks the installed evidence, not the restore itself.

Compare the preview's plan digest and document count to the approved
selection. Confirm only when the source, existing destination and deadline
match. The selection is capped at 32 documents. Conflicts stop the copy.

```sh
sudo anvil-serving memory notes transfer --receipt RECEIPT --confirm
```

Check progress with `sudo anvil-serving memory bank show --receipt RECEIPT`.
When a job awaits verification, repeat confirmation with the **same receipt**
to read back the destination. A consumed receipt can never start another
merge. Unknown outcomes without a verified job reference require independent
reconciliation. Never infer that a timeout means no write occurred.

Verification compares the selected document content, chunks, extracted facts
and relationships. Only bounded ZIP bytes are used locally. The separate
`backend_destroy_by` deadline applies to protected server artifacts. The
service cannot attest their deletion. Verify destruction independently.
A verified copy leaves the source in place.

## Retire a verified source

Keep the original unless a separate human decision authorizes reversible
invalidation. Use `sudo anvil-serving memory notes transfer --retire-copy COPY_RECEIPT`
to check an independently verified copy. Confirm with
`sudo anvil-serving memory notes transfer --receipt RETIREMENT_RECEIPT --confirm`
only after checking the source revisions, dependencies and recovery proof.
The preview lists the selected source IDs, revisions and content digests,
dependency count and digest, destination revision and content digest, policy
revision, recovery proof digest, and the selection digest bound to the
confirmation receipt. Compare these with the approved decision before confirming.
The preview contains no source text; only a dependency-free selection can proceed.

The installed transfer client holds retirement without a qualified
invalidation and recovery adapter. Never delete the original as a substitute.
An interruption can leave the source state unknown. Inspect the retirement
receipt with `sudo anvil-serving memory bank show --receipt RETIREMENT_RECEIPT`.
Reconcile the existing attempt before making another decision.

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

If an interrupted owner confirmation shows an unknown outcome, repeat the
confirmation with its original receipt. This compares the protected recipe
setting with the recorded change and its predecessor. It settles the receipt
without dispatching a batch or rewriting the setting. A different setting
leaves the outcome unresolved. Check current policy and use a new preview
before requesting any further change.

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

A batch that reports `jobs.status: not_dispatched` stopped before the writer
was called for the failed item. Earlier applied receipts stay in
`jobs.receipts` and count toward `content_written`.

A receipt-store interruption can leave an unresolved job receipt before the
writer is called. The receipt stays unresolved until its outcome can be verified.
When receipt custody is unreadable, the batch reports `unresolved` and withholds
the receipt ID.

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
