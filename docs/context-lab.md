# Context lab

The lab and comparison commands require a POSIX host with protected file access (Linux or macOS). The context lab is an experimental local foreground gateway for comparing context strategies alongside the existing router. Give it a protected JSON configuration file:

```sh
anvil-serving router context-lab --config /path/to/lab.json
anvil-serving router context-lab --config /path/to/lab.json --confirm
```

The first command previews the configuration; the second runs the gateway in the foreground. Stop it with Ctrl-C. Use the lab's configured bearer access token for requests. Keep the configuration and token in protected local storage.

The gateway exposes `GET /healthz`, ordinary `POST /v1/chat/completions`, and `POST /v1/context/chat/completions`. The context endpoint accepts a collection, revision, strategy (`v1`, `v3` or `v4`), and chat request. For example, using a synthetic collection and model alias:

```json
{
  "collection": "example",
  "revision": "0123456789abcdef0123456789abcdef01234567",
  "strategy": "v1",
  "chat": {
    "model": "example-alias",
    "messages": [{"role": "user", "content": "Summarize the relevant notes."}],
    "max_tokens": 128,
    "temperature": 0
  }
}
```

The experiment accepts plain text messages only, uses the pinned alias and requires temperature zero. Streaming and tools are unsupported. Do not supply paid provider credentials.

The protected JSON configuration contains:

- `listen_port`, `router_port`, `counter_port`: local listener, router, and token counter ports.
- `alias`, `served_model`, `model_revision`, `route_revision`: the pinned route and model identity. `route_revision` is a string.
- `limit`: the integer context limit.
- `access_file`: path to a private file containing the single lab bearer token. Removing this file disarms the listener.
- `router_env_file`: path to a protected file containing `ANVIL_ROUTER_TOKEN`.
- `expires`: expiration as Unix seconds, no more than 24 hours ahead.
- `collections`: an object mapping each collection slug to its declaration. Each declaration contains `root` (absolute Git worktree path), `revision` (full pinned commit SHA), `epoch` (positive integer), `reviewed` (object mapping paths to SHA-256 content hashes), and `manifest` (the exact SHA-256 of the preview Snapshot with destination `context-lab`).

For example, a synthetic full revision has the form `0123456789abcdef0123456789abcdef01234567`. Replace all example identities and hashes with values from the actual reviewed snapshot. Requests must use the configured alias and `max_tokens` from 1 to 32768.

Use synthetic collections only. A single lab credential can access every collection in that configuration. The route pin combines the current complete route revision number and effective route SHA-256 separated by a colon. The gateway verifies the counter's reported served name and context size. The operator separately attests the managed model revision. A route check and subsequent chat admission are separate operations. An intervening route publication or configured unavailable redirect cannot be ruled out by the gateway alone. Do not use this listener for confidential material or as a shared authorization boundary.

The lab records all approved epochs together once every index is built, the upstream checks pass and the listener binds. A failure before this point leaves the previous approvals intact. After activation, prepare a higher epoch and matching manifest for each collection before restarting. Keep a separate protected directory for each experiment. The ordinary path still uses the existing router's authentication, readiness and admission controls. No automatic retrieval is performed on ordinary chat. An error from an explicit context request does not cause a second request.

## Replay the synthetic recorder

Run from the source checkout with the test dependencies on Linux. This command
needs Git, Unix peer credentials, pidfds and procfs. It creates a temporary
repository, owner worker, private sockets and a loopback fixture. It requires
no operator files, gateway process, model or provider credentials.

```sh
python3 -m pytest tests/test_context_lab_recorder.py -q -s
```

The optional Pi case runs only when `CONTEXT_TEST_PI` points to an isolated
Pi 1.10.0 executable. It uses a temporary offline profile with only the lab
extension. Without that executable, the controlled Chat Completions client and
a second broker client still exercise the same owner. Check the skip count
before claiming Pi coverage.

The comparison uses [the synthetic request](../tests/router/fixtures/context_contract.json)
and separate approvals for client packing and offline gateway packing. Both
select the same native ranges. The harness alone runs search and read tools.
Only this parity case fixes the synthetic evidence handle to keep tool history
byte-identical. Session identities and transport nonces remain fresh.

The relay's in-memory transport checks the actual bytes against each counted
turn. The test compares all three bodies, the served model `context-recorder`,
tool IDs, usage and ordered stream events. Only generated response IDs and
timestamps are excluded. The printed JSON includes full SHA-256 receipts.
The expected synthetic counts use one unit per request byte and one per
argument or answer byte plus two reasoning units per completion.

| Turn | Prompt | Completion | Request SHA-256 prefix |
| --- | ---: | ---: | --- |
| Initial pack | 1297 | 23 | `bed4ad618f9a` |
| After `search` | 2111 | 70 | `eb3953d14e24` |
| After `read` | 2950 | 4 | `43ad997b925c` |

An open failure releases no stream prelude. A later upstream failure ends
with one native error and no success marker. A simulated downstream
disconnect closes the stream without replay. Revocation, cancellation and
route drift before dispatch allow no send. Ordinary chat returns the same
response with owner access disabled, and the foreground listener still
rejects tools and streaming.

The shared owner test pins one reader on A while an approved B deletes a
file. A fresh B session cannot read that file or reuse the first handle.
A separate worker test repeats the change on Git commits, restarts with
no active grant and restores A only with a fresh epoch and manifest.

This is an offline placement check. Scripted responses and byte counts cannot
establish model quality, tokenizer accuracy, throughput, admission safety or
a reason to share a gateway. A pass permits further study only. It adds no
route and authorizes no live traffic.

## Compare context strategies

With the lab already running, preview a comparison and then explicitly run it:

```sh
anvil-serving router context-compare --config /path/to/lab.json --collection example --question 'What do the notes say?'
anvil-serving router context-compare --config /path/to/lab.json --collection example --question 'What do the notes say?' --confirm
```

The confirmed command sends the same text question to the configured router, then to the lab's `v1` and `v3` strategies. It shows bounded visible answers, token usage, and elapsed time. Quality is not graded. The preview sends no requests. Credentials remain in the protected files named by the lab configuration.

Pass `--candidate v4` to compare the incumbent and v1 with section-aware retrieval.
V4 shares the v3 field index. It prefers distinct sources, includes short files
whole and looks for complete INI, TOML, top-level YAML and Markdown sections
that fit the excerpt limit. Larger blocks use a line window. It gives example
and historical paths less weight unless requested, and can spend up to two
of six slots following explicit file references within the grant. This is
lexical evidence selection. Source labels cannot establish deployment status.

## Managed context owner

The experimental owner is independent of ordinary routing. It requires Linux
with Unix peer credentials and pidfds, a private owner-controlled directory,
and a protected JSON declaration in a private directory. Prepare and review an
exact committed view before activation:

```sh
anvil-serving router context-owner preview --config /path/to/owner.json --directory /path/to/private-state
anvil-serving router context-owner start --config /path/to/owner.json --directory /path/to/private-state --confirm
anvil-serving router context-owner refresh --config /path/to/owner.json --directory /path/to/private-state --confirm
anvil-serving router context-owner inspect --config /path/to/owner.json --directory /path/to/private-state
```

The declaration has `version: 1`, absolute Git `root`, `ref` (`HEAD` or a
full `refs/...` name), `collection`, full commit `revision`, positive `epoch`,
`reviewed` mapping paths to SHA-256 values, exact approved `manifest`, and
Unix-seconds `expires`. `caller` contains `principal` and `client`;
`destination` contains `alias`, `route_revision`, `endpoint`, `model_revision`,
`template` and `tokenizer`. `peer_uid` and `peer_pid` identify the authorized
local client process; the owner pins its lifetime with a pidfd. The caller
cannot provide these authority values in a query. Preview reports the manifest,
revision, file count and byte count; it does not approve or start a service.
Both the configuration and its containing directory must be owned by the
operator and inaccessible to other users. The state directory must already
exist with the same private permissions. The private socket directory also
means access is limited to processes running as the owning OS user. Treat that
user account as the control-plane trust boundary.

A confirmed refresh is an explicit approval of the exact protected declaration.
The service starts with no active view. Revocation discards the active grant;
restart requires another explicit approval with a higher epoch and matching
manifest. Changing the registered root or ref requires a restart. Ref and
policy changes are reconciled at least once a minute while the owner runs.
Queries use a separate bounded v1 Unix socket; ordinary chat never contacts it.
The two slots do not queue retrieval work, and the local query deadline is
250 ms. Results are never written to general service logs.

Use the same `--config` and `--directory` arguments with `revoke`, `suspend`,
or `cleanup`, followed by `--confirm`, for mutations. Suspend and cleanup wait
for the owner to stop. The epoch receipt remains to prevent replay. A crash
with a complete custody record permits recovery of matching socket inodes;
unidentified files or an incomplete custody record cause a fail-closed start
and require operator investigation. This lab interface does not authorize a
live gateway, private corpus, client rollout or model promotion.

Policy checks compare the protected file's contents and file identity at each
boundary. As with any polling observer, they cannot prove detection of an
unobserved change and restoration with indistinguishable filesystem metadata;
a monotonic external policy version or reliable change journal is needed for
that stronger guarantee. A stopped owner's cleanup retains its epoch receipt.

The data socket keeps a bounded nonce history and fails closed if that history
is exhausted; restart and a new approval are then required for data access.
Control commands use a separate fresh per-connection challenge, so data traffic
cannot exhaust lifecycle control. If a response would exceed the frame limit,
the owner drops trailing verified excerpts to keep the response within the bound.

To create a scoped candidate, put the absolute `root`, `collection`, pinned
`revision`, `epoch`, list of `paths`, and `package` prefix in a protected JSON
file, then run:

```sh
anvil-serving router context-local --spec /path/to/candidate.json
```

Review the returned candidate before copying its `reviewed`, `manifest`, and
`package` values into the owner declaration. The package is included in the
manifest and is enforced again during refresh. Candidate generation does not
approve or activate the view.
