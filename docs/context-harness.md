# Owner-local context retrieval

`anvil-serving router context-local` prepares and tests a local, explicitly scoped Git snapshot without contacting a router or model. It does not enable the experimental HTTP gateway for real repositories. This CLI requires POSIX file protections. Use a private directory and a regular file owned by the current user with mode `0600` or stricter. Limit the allowlist to 2,000 files, 256 KiB per file and 8 MiB total. Start with a small set since export reads each Git blob separately.

For a candidate preview, supply `--spec` with an object containing `root` (absolute Git worktree path), `collection` (slug), `revision` (full commit hash), `epoch` (positive integer), and `paths` (explicit list of tracked file paths). The command prints a candidate mapping of content hashes and a manifest digest. These hashes are **not approval**: review the exact pinned contents for secrets, generated material, and disclosure before use. Git's working tree changes are not included.

For an owner-local test, create a separate protected spec with `root`, `collection`, `revision`, `epoch`, `reviewed` (the reviewed path-to-SHA-256 mapping), and `approved_manifest` (the reviewed manifest digest). Run `anvil-serving router context-local --spec /path/to/approved.json --question 'symbol or question'`. Use `--question -` to read a bounded UTF-8 question from standard input when it should stay out of process arguments. Add `--strategy v3` or `--strategy v4` for the field index, or opt into `--strategy v5` for stdlib code-aware section expansion (Python `ast` enclosing functions/classes and brace-block fallback within the 4,096-byte snippet cap); the default remains `v1` for contract compatibility. Local manifests are bound to `context-local` and cannot be used for the HTTP lab. The command prints source excerpts and their path and digest, so protect the terminal and any redirected output. It does not write a persistent grant.

Harnesses can instantiate `anvil_serving.context_harness.LocalContextTool` with that approved declaration and call `invoke(tool_call_id=..., question=...)`. It returns a correlated tool message containing untrusted source excerpts; the harness must present them as data, not instructions, and control where they are sent. It does not inspect, rewrite, or forward existing tool messages. Close the tool or use it as a context manager. Its in-process grant expires after five minutes. This API is owner-local, not an authentication boundary for untrusted code in the same process. Approval is specific to the exact commit, path set, content hashes, manifest and epoch. A changed input requires a new review.

For the Rust `anvil-context` automatic workspace walkthrough across Pi, OMP, and Hermes, how `--strategy v5` expands Python AST and brace-block code sections, measured offline and live results, and why turn-1-only packing preserves GPU KV caching, see [AST code-section retrieval (`v5`)](context-v5-retrieval.md).

## Explicit search and read lab

Run the synthetic Chat Completions test on Linux with
`python3 -m pytest tests/test_context_two_clients.py -q`. To exercise the second
client too, point `CONTEXT_TEST_PI` at a trusted Pi 1.10.0 executable for this run.

```bash
CONTEXT_TEST_PI=/path/to/pi python3 -m pytest tests/test_context_two_clients.py -q
```

When Node.js is available, an offline hook test exercises the generated
extension with simulated events. The opt-in test starts Pi in a fresh temporary
RPC profile, disables discovery, MCP, session persistence and built-in tools,
and explicitly enables only the two
repository functions. A separate Python Chat Completions client and Pi each talk
to a loopback recorder. The recorder returns a split search call, then a read of
the missing section using the returned handle. A final request shows the complete
tool history. The fixed answer checks protocol delivery only. No model runs and
no normal profile or provider settings change.

### What the owner controls

A trusted operator supplies a `ContextOwner` with an already approved
`context-local` generation and the exact grant. One `ToolBroker` serves both
clients in the test. Their trusted host holds the same service grant and opens
two independent sessions against the same index. Different permission sets
require separately published owner views before search. The model cannot choose
the session, grant, path, worktree, revision, model or destination.

The broker is an in-process lab adapter. The managed owner's existing data
socket continues to accept queries only. To embed the adapter in an isolated
test, open one `ToolBroker.session` per trusted peer with its expected Linux UID
and PID, a counting function, budgets, and an optional `strategy` (defaults to
`"v1"` and forwards to `providers.native_search`; pass `"v5"` to opt into
code-aware section expansion for client-side packing or local tools). Use the returned handler on a dedicated
private Unix socket. Pass its session ID privately to `ChatTools` alongside
the socket path and expected owner UID and PID. The two lookup slots, peer
checks, single-use nonces, 8 KiB requests, 32 KiB replies and 250 ms exchange
deadline apply across the broker. Close each session and its listener at the
end of the attempt. Revocation prevents further releases, including queued
continuations. Bytes already delivered to a trusted peer cannot be recalled.

### What the clients control

* Register `repository_tools()`. First select one batch of `search_repository`
  calls, each with a question. Use `read_repository` for follow-ups. Supply a
  returned handle and either a zero-based section or complete-line byte offsets
  in the half-open interval `[start, end)`. Search and follow-ups share six
  operations by default. Each result distinguishes file and section coverage.
  Search trims lower-ranked excerpts when needed to fit the enriched response
  and reports `truncated`. It refuses the batch if one record per matched
  search cannot fit. Reads always return the full requested range or fail.
* For Chat Completions, pass `streamed_selection` a list containing the single
  choice from each chunk through the terminal tool finish. Collect the list
  within the 64 KiB limit before calling the adapter. Optional `logprobs` and
  `reasoning_content` are bounded and excluded from tool arguments and
  continuation history. A null `refusal` is allowed. Any actual refusal stops
  selection. Pass the complete assistant message to `ChatTools.apply`.
  It validates the batch before lookup and returns
  ordered tool messages to the trusted harness. Immediately before sending,
  call `continuation()` once to verify the complete history with the owner.
  Append that history to the original prefix. It already includes earlier rounds.
  For a terminal answer, call `client.finish(choices, text=visible_text)` to
  validate the raw stream and match its text to the displayed answer.
* Pi needs the explicit RPC extension from `pi_rpc_extension()` and a trusted
  parent running `pi_rpc_reply` over private pipes. Before the first provider
  request, the parent checks the configured model and pins a digest of the
  complete initial message list once. The extension submits raw choice
  fragments together at message end. Before consuming each owner receipt,
  the parent verifies the pinned model, the entire original message prefix and
  the exact assistant and tool history using canonical JSON. A changed prefix,
  a missing initial request or a repeated request fails closed. Start a fresh
  session for a retry. The first turn requires search. Later turns allow an
  answer or another scoped read within budget.
  Pass `require_selection=True` to `pi_rpc_reply` for a continuation when the
  caller explicitly requires a read next. Coverage flags describe the returned
  source range and cannot decide whether the task needs more evidence.
  Wait for the parent to validate `context-answer` before accepting completion.
  Thinking blocks may accompany visible text. Empty answers, malformed streams,
  tool calls in the final answer, non-null refusals and missing or repeated
  terminal chunks fail. Stop the disposable child on refusal without sending
  a reply. Keep RPC prompts and results out of logs.

A bare answer during selection fails with `answer_during_selection`. Invalid
batches, missing results, wrong IDs, exhausted budgets and template controls end
the attempt. Treat excerpts as untrusted data. The adapter has no shell, edit or
model-selection operation. The synthetic counter charges repeated tool history
in characters. Full rendered-prompt accounting and authorization to send real
sources to an inference destination remain separate work.

### Reading a session's coverage

Run `python3 -m pytest tests/test_context_session_views.py -q` for synthetic
views. The same `CONTEXT_TEST_PI` opt-in exercises Pi alongside Chat Completions.
Inspect the **tool results** in the recorder. The simulated final answer is
constant even when the fixture changes.

Every search and read result, including a miss, gives the exact base commit
in `revision` and its grant `epoch`. The broker pins this generation for the
attempt. An already authorized session can keep reading it while a successor
awaits approval or after publication. This says nothing about the latest ref.
Expiry, a policy change or revocation invalidates access, including the check
before a continuation.

* By default `coverage` is `committed-only` and `edit_revision` is null. The
  broker never inspects the working tree. Leave unsaved work to the harness.
* In a synthetic session `coverage` is `synthetic-overlay` and `edit_revision`
  identifies the exact approved edits in that session. Each record reports
  `origin` as `committed` or `synthetic-overlay`. The existing `complete`,
  `section_complete`, offsets and extent refer to the visible file.

### Enabling synthetic edits in a disposable fixture

Only the trusted owner may attest that the supplied bytes are reviewed
synthetic fixtures. Real edits remain outside the lab. There is no edit input
on the CLI, the managed listener or either model-facing tool. Use an opaque
worktree ID from the fixture's trusted registration and the same expected
peer as the private session socket.

```python
from anvil_serving.context.session import SyntheticOverlay

scope = dict(worktree="fixture-a", peer_uid=uid, peer_pid=pid)
overlay = SyntheticOverlay(owner, **scope)
revision = overlay.approve_synthetic({"guide.md": b"needle limit=73\n", "old.md": None})
with broker.session(owner, owner.grant, overlay=overlay, count=len, **scope) as session:
    session_id, serve = session  # Use the dedicated private socket described above.
```

Both labels must already be in the grant. Replacements supply the whole file.
`None` removes it. The combined view retains the export limits. The broker
builds private in-memory postings and reference candidates from the resulting
files. A surviving source can still mention a deleted filename, but following
that reference cannot recover the deleted source. Keep these views inside the
trusted process and the approved synthetic exchange. Never pass them to shared
graphs, persistent caches, logs or external providers.

The first approved edit set seals the session. A competing approval fails
with `edit_conflict`. Only one binding can consume it, against the same owner,
grant, worktree and peer. A new edit requires a new approval, session and
empty history. Close the old session and discard its handles and results.
The owner releases the private index on close. The trusted harness remains
responsible for discarding any bytes it has already received.
