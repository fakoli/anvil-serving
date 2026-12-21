# Repository context for Anvil Serving

18 December 2026 (updated 20 December 2026) · Accepted for Option 2 (client-only); Option 3 (shared gateway) on HOLD · [ADR-0052](../adr/0052-opt-in-repository-context.md)

**Decision.** Build and evaluate a read-only retrieval library in a trusted harness first. Keep the direct router unchanged in that stage. A second stage can expose one explicit gateway operation if shared policy is useful across clients, the client experiment passes and the owner authorizes implementation. This document specifies both stages. No endpoints or commands below exist by virtue of this proposal.

## User experience

A user asks how to convert milliseconds to ticks. The client knows a permitted collection and full commit. A read-only search locates the definition and its callers. An evidence block quotes the tick unit and rounding rule with source ranges. The final user question stays last. The selected model returns its answer normally. The client can show which revision and evidence count were used. Missing evidence returns an explicit reason. Only a new user or client decision can send an ordinary request.

An unrelated chat client incurs zero file, owner, token-counter or grant lookups for this feature. No routing inference depends on repository content, query, confidence, runtime brand or quantization.

## Deployment and trust boundaries

```mermaid
flowchart TD
  O[Workspace owner] -->|preview and approve exact export| M[Immutable manifest and selected blobs]
  M --> S[Scoped deterministic search]
  C[Trusted evaluation client] -->|phase one| S
  S --> P[Evidence packer]
  P --> E[Isolated approved local evaluation endpoint]
  A[Ordinary client] --> R[Existing direct router]
  G[Opt-in client] -->|conditional phase two| F[Managed context front door]
  F -->|bounded local socket| S
  F --> B[Final body validation and admission]
  B --> R
  R --> T[Bound local inference service]
```

The diagram shares logical components. Phase one runs owner and search in the authorized evaluation process, with no public listener. Phase two moves reads behind an operator-managed local owner. B and R share one binding and one dispatch. The diagram implies no nested HTTP call to the router. A trusted client already able to read and export this material is required in phase one. Restrict egress to a verified test endpoint with pinned identity, no redirects and no arbitrary URLs. Do not substitute an ordinary alias whose destination could change. The router never mounts a working tree. Do not allocate RAM based on historical spare capacity.

### Owner and index

1. A proposed managed context export preview resolves one operator-registered repository by opaque ID. Resolve an exact commit and review the allowed paths, destination class, byte totals, exclusions and digest. Confirmation binds those values. Use Git tree and blob plumbing with sanitized process environment, disabled replacement objects, no network fetch, checkout, filters, hooks, conversion or shell. Reject non-regular entries, invalid UTF-8, unsafe components, path normalization collisions, hidden secrets, binary and generated material. Only explicitly reviewed, safe-to-export files qualify. A denylist alone is insufficient.
2. Initial caps per collection are 2,000 files, 256 KiB each and 32 MiB total. Fail preview when exceeded. Canonical sorted records contain normalized relative label, byte length, SHA-256, Git object ID and line map. Bind repository ID, object format, full commit, schema, source policy epoch and records into a SHA-256 manifest. Build in a private staging directory, verify hashes, sync, then atomically publish the generation. Keep at most the active and one retiring generation. Refuse a third until drain. No watch, background embedding, cross-tenant deduplication or global cache.
3. Index bounded identifiers, file components and definition locations from approved text only. Extract at most 32 distinct terms of at most 64 ASCII bytes from the final question and up to eight identifier hints. Ignore prose commands. Rank all eligible indexed metadata by exact symbol definition, number of distinct matched terms, then reference and test proximity. Break ties by normalized label and start offset. Maintain a bounded top 256 over the complete eligible match set, then fetch text only for those candidates. Record saturation. If the metadata pass exceeds its deadline, fail explicitly without returning a path-biased subset. A late definition must beat 257 earlier incidental mentions. Merge overlapping windows within a file. Never rank from a hidden answer key. A synthetic fixture with two identically named symbols and a decoy tests recall loss under the cap.
4. Limit each window after merging to 4 KiB of source on complete UTF-8 line boundaries. Skip oversized lines. The owner serializes candidates in rank order and admits a whole record only when the complete encoded response including JSON escaping, metadata and nonce fits 32 KiB. Skip any record that cannot fit and try the next. If no matching record fits, return a bounded overflow code (413), distinct from no match. A result includes manifest, generation, expiry and up to six source records with label, half-open byte range, digest and UTF-8 text. Check range boundaries, content and policy against the owner's pinned immutable manifest before release. Sender verifies the owner's authenticated response, expected manifest and excerpt digests. Drop mixed or missing generations as errors. An authorized user can receive verbatim quotations. Ensure all approved sources can be disclosed to that caller and destination.

### Grant and owner protocol

The owner administers a default-empty grant set in protected operator configuration, separately from route and device permissions. A proposed managed preview shows principal, client key ID, permitted operation, collection, exact commit, manifest digest, allowed subset, owner epoch, expiry, alias and one local destination identity (route revision, endpoint identity, served revision, template and tokenizer). Approval publishes a monotonic generation atomically. Revocation advances the epoch. No credentials go in the manifest. Deny on stale reads, unavailable authorizer or untrusted clock. Expiry is checked on access and again before release.

The gateway requires a tracked principal and authenticated device or scoped service credential, plus path, model and explicit context grants. Reject legacy/global credentials and missing scope uniformly before contacting an owner. The authoritative local mapping comes from the credential store. Caller JSON never supplies principal, client, grant, location, endpoint or policy. Use immutable derived grant handles, never forwarded bearer tokens. Enforce two-way local peer identity with protected socket directory and verified OS peer credentials. Unsupported hosts stay disabled. The trusted router represents the verified principal. The owner checks its independent allowlist and current epoch.

Use one length-prefixed strict JSON request and response on a new local socket with a gateway-generated 128-bit random nonce echoed once by the owner. The request carries the bound scope, nonce, remaining timeout and bounded identifiers only. No whole chat, auth header or tool history goes to the owner. Cap request at 8 KiB and response at 32 KiB before allocation. Check peer, nonce, version, scope, expiry and lengths. Reject truncation, surplus members, malformed hashes or unexpected records. Never accept an arbitrary returned path. The owner resolves labels internally. No remote RPC in this version.

## Conditional gateway reference design

The wire examples, limits, code anchors and header names below are candidates for a future implementation review. They create no compatibility promise. Revalidate against the then-current router, threat model, counters and actual client demand at G1. Retain the isolation, budget and single-dispatch invariants even if the transport changes.

```http
POST /v1/anvil/context/chat/completions
Content-Type: application/json

{"version":1,"collection":"sample","revision":"0123456789abcdef0123456789abcdef01234567","hints":["lease_ms"],"chat":{"model":"llm.primary","messages":[{"role":"user","content":"How are partial ticks handled?"}],"max_tokens":1024,"stream":true}}
```

The endpoint is absent by default. Add it explicitly to path grants, tracked usage, request limits and dashboard contracts. Accept only strict UTF-8 JSON objects with no repeated keys at any depth, nonfinite numbers or reserved internal fields. Cap the body at the smaller of the configured limit and 256 KiB with depth 24. Collection is an ASCII slug of 1–64 characters. Revision is a full lowercase object ID of the enrolled format. Reject traversal, control bytes and non-identifiers in hints. Source labels are bounded to 256 UTF-8 bytes. Require OpenAI Chat on both legs, text messages ending in one plain user turn, explicit positive output allowance and a closed allowlist of model, messages, max_tokens, stream, temperature, top_p, stop, tools and tool_choice. Permit only validated function definitions, no external schema references or history with tool, media or reasoning blocks. Reject unsupported inputs. Other dialects and ordinary paths keep existing behavior.

### Router lifecycle and code anchors

1. In router/front_door.py authenticate, bound input, check path, caller, model and source grant, and retain client limits. Check authorization before revealing a collection. Reject legacy access even where normal chat accepts it. No lookup on denial.
2. Add a trusted direct-only binding method in router/serve.py before normal redirect planning. Under the route snapshot lock require a single approved local tier with no redirect table entry, replica, proxy hop or mutable destination. No redirect probe. Pin the route-terminal lease, endpoint, revision and actual wrapper. Apply existing tracked usage admission once. Denied work must release any binding acquired. A route change cannot retarget an in-flight request.
3. Create RequestControl in the managed worker path. Resolve effective metadata and output policy before retrieval. Reject a would-be clamp, admission mismatch or unsupported identity. Prepare inside the managed generation lifecycle before prompt-dependent refusal, tier permits, dispatched activity or SSE readiness. Retain existing workload tracking and delivery ownership. Never use caller-supplied raw fields to carry authority.
4. Require a trusted, bounded count-only adapter tied to exact model, template, tokenizer, counter version and route revision. Neither the current lower-bound estimator nor upstream-only admission is sufficient. A counter may see source only inside the same authorized trust boundary. Verify base fit before lookup. See the wire invariant below.
5. Acquire a lookup slot without holding inference capacity. Use a maximum of two active owner lookups per process, no unbounded queue. Use an absolute monotonic deadline capped by 250 ms and remaining admission and total time for all owner I/O. Reject busy work promptly. Set a retrieving phase. Register the socket close callback before blocking, check cancellation, clear the identical callback, close and release in finally. The owner stops work on disconnect or expiry. Counter work has its own bounded admission under the same total request control.
6. Build the prepared request. In router/keys.py add a read-only revalidation operation that consumes no RPM or quota. Compare credential digest, grant, policy epoch, owner generation and exact destination immediately before acquiring the tier lease and again at the dispatch boundary after any wait. Drift or read failure drops the prepared data, releases leases and sends no inference. Define dispatch as the final authorized handoff to the pinned transport. Cancellation after handoff is best effort and cannot recall prior disclosure.
7. Use one existing admission and one relay send. Only successful preparation may populate receipt fields. Emit X-Anvil-Context-Count and X-Anvil-Context-Tokens once via the managed response header allowlist, including the non-streamed path. Model output alone uses the ordinary chat body. Hold prelude frames until existing dispatched or streaming readiness. A post-header failure uses the dialect's existing terminal error and no replay. Finish usage once on the delivery thread and release client, worker, workload, tier and terminal permits on every path.

### Wire invariant

The relay can use raw messages for tools while admission reads normalized messages. Build both projections from the same copied public chat document. Prefix the last user turn with a bounded escaped data object, followed by the original user text unchanged. Label source as untrusted. No elevated role, automatic tool invocation or claim that escaping neutralizes prompt injection. Preserve trusted lifecycle references outside the public document. Reject role delimiters and unsupported template control tokens. Tools remain subject to independent caller policy.

Freeze final relay bytes after dialect rendering, model mapping, stream flags and all defaults. Reject tier hard or soft overrides on context-enabled requests in the initial implementation. Reject any remaining output, identity or tool-policy change. Use a single prepared-body transport, never rebuild via a second defaults pass. Verify the digest and bound identities before send. Keep the digest internal. The counter must account for the actual chat template, system content, tools, labels, special tokens and extra generation framing. If unavailable, do not approximate.

Let B and F be exact base and final input counts, O the unchanged requested output, and L the effective context limit. Require B + O + 128 ≤ L, F + O + 128 ≤ L, 0 ≤ F − B ≤ 2048 and at most 16 KiB of rendered evidence. Reject negative deltas and quarantine the counter binding. Verify the unchanged original fields and final question independently of the count. For an over-budget pack, drop the lowest-ranked whole snippet and recount until fit, at most six final counts. If none fit, reject. Apply the existing tier safety checks too. Record actual upstream usage separately from the prepared count. Quarantine the capability on unexplained count drift. Never estimate a remaining retry allowance from character counts.

### Failures and operations

| Condition before first byte | Result |
| --- | --- |
| Disabled or unknown operation | 404 |
| Invalid envelope or unsupported request shape | 400 |
| Missing or invalid credential | 401 |
| Legacy, unknown scope, wrong destination or revoked grant | Uniform 403 |
| Authorized revision conflict | 409 |
| Payload or token limit exceeded | 413 |
| No useful evidence | 422 |
| Capacity unavailable | 429 with bounded retry guidance |
| Owner, counter, trust check or selected service unavailable | 503 |
| Deadline exhausted | 504 |

Bound parsing failures before allocations. Use fixed public messages. Never include query, paths, source, model prompts, raw owner errors, digests or identities in general logs, exceptions, traces, dashboards or metric labels. Keep existing protected usage attribution. Record only outcome, count buckets, token deltas, bounded timing and aggregate pressure. No silent retries. Watch for cross-principal cache timing, injection, sensitive output and accidental source capture. Restrict the initial pilot to a single approved trust domain with isolated cache and disabled request-body logging.

## Delivery and rollback

Phase one ships disabled and needs no data migration. Preserve existing keys and routes. Run offline safety fixtures first, then separately approved calibration and held-out evaluations. Require at least two actual clients with a shared policy need before proposing the gateway. Require explicit approval and an independently reviewed gateway implementation before canary. Scope the canary to one eligible collection and one identity. Deny new work first on rollback, advance grant epoch, cancel or drain, remove socket access, reclaim generations and verify ordinary traffic. Restoring a previous export needs a new grant. No automatic fallback, model change or server restart is part of this design.

The [evaluation and rollout gates](repository-context-evaluation.md) define experiments and stop criteria. Repair is a later isolated evaluation branch, never a gateway action.

## Integration lab baseline, 19 December 2026

This is an offline experimental baseline, not a deployment or promotion. The
clean integration worktree starts at `23cb3ecaa531152d8bbfb343c9691c3dc960e04b`;
its then-current main ancestor is `311d07547be2b679950169a729d3c2bba9bdc415`.
The measured v4 revision is `2ee67c0c65f2bae77401c7070c12165db5343f3a`.
The approved predecessor is PRD-context-augmentation revision 4; its managed
rendered record at inspection had SHA-256
`653f950925fb9cb0448cc2f230d478eac2b715bf7d86b12f1df534e70071923f`.
The integration revision contains 22 experimental commits beyond main. Relative
to the measured revision, seven files changed: export and gateway hardening,
the owner-local harness, CLI and its documentation and tests. The worktree was
clean at inspection. These changes do not establish equivalence of live behavior.
The synthetic replay reported 48 matching prefixes; its private evidence remains
separate from this small public-safe fixture. The fixture checks both rankers,
exact source range, serialized body digest and counts, an empty revision, stale grant epoch, destination binding, an altered result
and receipt, and a changed pack policy against a frozen study approval. The
policy mismatch refuses before harness access or evidence creation. Its byte counter is a
fixture, not a tokenizer qualification or evidence of real model identity.

Anvil owns the export, authority, search, packing, local tool and scorer. The
operator owns private configuration, grants, reviewed source and protected run
evidence; none is supplied by this record. The proposed external candidates are
Codebase Memory MCP at `4980b78917b53e13b3f0354950fa764d4fd9f89f` and LLM
Preprocessor at `ecace9410f3a8d0cbf85f5272183dd46146010a7`; both top-level
licenses are MIT. Their transitive component, parser, grammar and redistribution
terms remain unverified for distribution. Neither is included or qualified.
The experimental source and synthetic foreground listener are not deployed
prerequisites. Shared routing remains on hold; use requires its own evidence and
authorization. The fixture does not validate the listener, external providers,
live traffic, independent grading, or any production integration.

## Closure decision, 20 December 2026

The integration lab closed on **Option 2 (client-only)** under
[ADR-0052](../adr/0052-opt-in-repository-context.md). Deterministic AST
code-section retrieval (`v5` and `rrf-v5`) is documented with a step-by-step
visual walkthrough in [context-v5-retrieval.md](../context-v5-retrieval.md) and
shipped across PR #953 (`d9e7707e3`), PR #955 (`7337d17dd`), PR #957
(`9175ac00d`, Pi/OMP/Hermes opt-in client packs), and PR #958 (`d56ba8cef`,
zero-daemon Rust `anvil-context` engine and automatic workspace mode). Phase 2
/ Option 3 (shared router gateway, `G1`–`G6` / `T018`–`T020`) remains unstarted
on **`HOLD`**. Ordinary chat, routing, and admission stay unchanged.
