# Context provider qualification

## Codebase Memory MCP, 2026-12-19

**Reject this build for structural retrieval.** A one-hop call through a
Python re-export was missing in both directions. The graph reported exact
zero results for the caller's outgoing calls even though the same source
executed the call. Rebuilding from scratch reproduced the miss.

CBM remains unregistered. Selecting `cbm` fails explicitly. Native retrieval
requires its own selection and no worker, hook, registration or service is
installed. This decision covers the tested build and query contract only.
Independent sign-off belongs to the T006 review record for this revision.
Reconsider only after replaying the failing pair and repeating isolation,
freshness and resource checks on a newly pinned candidate.

### Reproducer and oracle

Run `python3 -m pytest tests/test_context_cbm_adapter.py -q` for the offline
controls. The fixture at `tests/fixtures/context/cbm/reexport.json`
contains synthetic source and simplified **fake** worker replies. CI checks
the discrepancy and explicit refusals without launching an external binary.
The measurements below come from a separate local sandbox run.

1. Materialize only the four UTF-8 files in the fixture's `files` object.
   A contains 283 bytes. B changes only `facade.py` to
   `from beta import choose` followed by a newline, leaving 282 bytes.
   Both modules define `choose`. The direct import binds to `alpha.choose`.
   The alias `indirect` binds to whichever function the facade exports.
   An independent isolated CPython run on these synthetic files returned
   `("alpha", 123)` from `direct(123)` in both versions. Calling
   `module_from(123)` returned `("alpha", 123)` in A and `("beta", 123)` in B.
2. In separate sandboxes mount each export at `/reviewed/demo/view`. Run
   `cli index_repository --repo-path /reviewed/demo/view` as a preparation
   step with writes confined to disposable state. Build B once from a
   private copy of A's closed scratch and once from empty scratch. Never
   reuse state between permission views. The indexer reported success and
   zero unresolved calls for all three builds.
3. Use MCP stdio (2025-03-26), project `reviewed-demo-view`, and only the
   named read `trace_path` in calls mode. Set depth 1, limit 16, JSON format,
   `include_tests=true` and `max_output_tokens=2048`. Query `direct` and
   `module_from` outbound and the project-qualified `alpha.choose` and
   `beta.choose` inbound. Compare exact edges in both directions. Require both
   calls, with the correct module, before considering a larger replay.

| Export | Expected targets of direct / module_from | Observed targets | Inbound callers of alpha.choose / beta.choose |
| --- | --- | --- | --- |
| A, empty scratch | alpha / alpha | alpha / missing | direct / none |
| B, prior graph | alpha / beta | alpha / missing | direct / none |
| B, empty scratch | alpha / beta | alpha / missing | direct / none |

Every build recovered one of two required edges. The direct control ruled
out an empty graph. The missing edge also reproduced without the direct
control. The changed re-export never became visible in the sampled replies.
No assertion about general Python accuracy follows from this small case.

### Timing, resource use and retirement

Measured on Linux 7.0.0 x86-64, Intel Xeon 654, two configured indexing
workers, CPU only. Times include local protocol overhead. Each build ran
once. A took 963 ms, a B reindex with prior state took 954 ms and a clean B
build took 960 ms. Reuse describes the input state. The interface did not
confirm whether the engine took its incremental branch or rebuilt.

- The edited export through preparation, approval, scratch copy, reindex,
  fresh client and first successful **direct control** took 1,458 ms.
  The corresponding clean build through first control took 1,426 ms.
  A separate simple import change did become visible after 2,243 ms,
  including opening two other clients. These are individual observations.
- Five fresh MCP sessions took 438–487 ms to initialize. Three separate
  one-shot CLI trace diagnostics took 448–455 ms, all too late for a 250 ms
  request. A resident client on clean B alternated the two outgoing reads
  1,000 times. Nearest-rank p50/p95/p99 were 12.82/14.26/16.27 ms, maximum
  29.15 ms. All 500 direct answers were correct. All 500 re-export answers
  were incomplete and remain in the timing sample. This measures a worker,
  without owner ranking or packing.
- Child maximum RSS was 21,836 KiB from Linux child resource accounting,
  a single-process high-water mark across the harness children. Concurrent
  aggregate RSS was unmeasured. Allocated scratch file blocks after indexing
  were 3,301,376 bytes for each clean build and 3,371,008 for the reindex.
  After the warm run the clean B scratch occupied 8,245,248 bytes.
- All five sessions closed on stdin EOF with exit 0 in 114–264 ms. PID
  namespace teardown collected remaining descendants. No persistent host
  daemon or client configuration was needed.

### Isolation controls and limits

Bubblewrap 0.11.1 used fresh user, mount, PID, IPC and network namespaces,
a new session, parent-death cleanup, no capabilities, a read-only root,
private proc and dev mounts, and only the checked executable, loader,
runtime libraries and one read-only export. The cleared environment set
`HOME=/state`, `CBM_CACHE_DIR=/state/cache`, `CBM_RUNTIME_DIR=/tmp`,
`CBM_ALLOWED_ROOT=/reviewed/demo/view`, `CBM_WORKERS=2` and `PATH=/absent`.
Each view had separate private writable state and a 64 MiB temporary
filesystem. Per-process limits were 8 GiB address space, 32 MiB per file,
256 descriptors, 30 CPU seconds and no core dumps. There was no aggregate
state quota. The harness bounded requests to 250 ms and 32 KiB replies
for persistent reads, with setup and teardown timed separately.

- A control executable under the same mount and seccomp rules could read
  the export. Writing source failed with EROFS, sibling and ambient files
  were absent, and an environment sentinel was absent. Only Unix-domain
  sockets were allowed. IPv4 and IPv6 socket creation failed with EPERM.
- The harness issued fixed structural reads only. Ten non-allowlisted inputs,
  including arbitrary patterns and raw tool names, were refused locally.
  The private daemon's watcher could observe only the immutable export.
  No arbitrary queries, live checkouts, ambient home, UI assets or hooks
  were exposed.
- Independent views used identical sandbox paths and project names. Only
  the owning view resolved each exclusive marker. The retired name disappeared
  on edit. All 26 interleaved pinned reads matched their own views.
  In an owner publication race a pending A read stayed pinned to A. A new
  A bind failed with `revision_conflict` after B published, B held the edited
  bytes, and revocation denied both leases. These controls cover the harness
  and owner, with no product adapter or production isolation claim.

### Provenance and independent review

The source was an unmodified tracked archive of
[DeusData/codebase-memory-mcp at 4980b78917b53e13b3f0354950fa764d4fd9f89f](https://github.com/DeusData/codebase-memory-mcp/tree/4980b78917b53e13b3f0354950fa764d4fd9f89f).
The offline Bubblewrap build used Clang 21.1.8 with
`make -f Makefile.cbm CC=clang CXX=clang++ STATIC=0 -j6 cbm`. A first
static attempt lacked zlib headers. The successful build used cached
zlib 1.3.1 headers from the Ghidra 12.1.4 decompiler source and the matching
distribution library. Runtime libraries were glibc 2.43 (loader, libc and
libm), GCC 16 libstdc++ and libgcc, and zlib 1.3.1. The worker identified
itself as `dev`. Its 325,071,392-byte executable was checked by SHA-256
before running.

| Protected evidence | SHA-256 |
| --- | --- |
| Git archive | `6281b3b8aa3c6ab4c7b88662734945b938ae6656b206240df0f321f9f0d53153` |
| Worker | `3c46e8e65f7cdac5438c0b37663a5f3b8d0d90c1ab2238055c31a84bee8b7c1f` |
| Edge, publication and timing records | `dcf64c4f296115ce7b289031a1fa162cfdb754b1e7cf81266d57ea1d09967e76` |
| Isolation and simple-edit records | `bc4fa9e7b11034389a0b2940c2b2527a4927bc50cc25e4fa671d16a473ca0fdd` |

The protected review packet retains the build commands, runtime and notice
hashes, independent oracle, sandbox probes and raw records. Remove scratch
after review. No binary, source dependency or model data is redistributed.
The pin's MIT license (DeusData, 2025), [third-party inventory](https://github.com/DeusData/codebase-memory-mcp/blob/4980b78917b53e13b3f0354950fa764d4fd9f89f/THIRD_PARTY.md),
[grammar provenance](https://github.com/DeusData/codebase-memory-mcp/blob/4980b78917b53e13b3f0354950fa764d4fd9f89f/internal/cbm/vendored/grammars/MANIFEST.md)
and [Nomic notice](https://github.com/DeusData/codebase-memory-mcp/blob/4980b78917b53e13b3f0354950fa764d4fd9f89f/vendored/nomic/NOTICE)
cover the bundled components. These include the MIT Tree-sitter runtime,
grammars with MIT, CC0, Apache-2.0 and ISC terms, SQLite, allocator,
compression, hashing, parser and PDF tables, and static Apache-2.0
nomic-embed-code token vectors. No semantic query or model service ran.
Redistribution would need its own component and notice review.
