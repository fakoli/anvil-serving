# AST code-section retrieval (`v5`)

Strategy `v5` (and its section-level reciprocal-rank-fusion variant `rrf-v5`) upgrades Anvil Serving's owner-local repository retrieval from fixed 5-line match windows to complete, AST-parsed code sections. It ships with two execution paths:

- **Native Rust engine (`anvil-context`, `context_engine/`):** Zero-daemon multi-language AST retrieval (`Python`, `Rust`, `TypeScript`, `TSX`, `JavaScript`, `Go`) with automatic workspace-open preparation across **Pi**, **OMP (Oh My Pi)**, and **Hermes**.
- **Stdlib Python fallback (`anvil_serving/context/`):** Frozen `v1`, `v4`, `rrf`, `rrf-hop`, and opt-in `v5` / `rrf-v5` with zero new Python runtime dependencies.

Ordinary chat traffic stays untouched: nothing runs in the background, non-repository folders skip cleanly, and injection happens at most once on turn 1 to preserve GPU KV prefix caching.

<figure markdown="1">
  ![Architecture block diagram showing the three stages of automatic turn-1 repository context packing: session start runs anvil-context prepare against repos.json and the HEAD spec cache (while casual folders like /tmp skip at 0 ms); turn 1 runs the Rust v5 engine (tree-sitter AST, rayon, 1-hop call boost, 15 to 86 ms) and wraps excerpts inside untrusted_repo_context within 16 KiB for Pi/OMP or 9,500 chars for Hermes with a 1,500 ms fail-open timeout; turn 2 and later send tool calls without re-injection to preserve a byte-stable prefix and GPU KV cache reuse.](assets/context/architecture-pipeline.png)
  <figcaption>Architecture block diagram of automatic turn-1 repository context packing across Pi, OMP, and Hermes.</figcaption>
</figure>

## Quick start (walkthrough)

This walkthrough sets up the Rust `anvil-context` binary and automatic workspace mode so opening any Git repository under a chosen parent folder prepares a cached `HEAD` spec and attaches a turn-1 `v5` pack automatically. Casual folders (such as `/tmp`) stay unaffected.

### Prerequisites

- **Rust toolchain** (`cargo`, `rustc`) to build `context_engine/` (or a prebuilt `anvil-context` binary).
- **`anvil-serving` CLI** on `PATH` and **Git** installed.
- At least one supported client installed: **Pi**, **OMP (Oh My Pi)**, or **Hermes**.
- *Optional:* A local serving endpoint (`llm.primary`) for live chat verification; Steps 1–4 require no GPU or model call.

### 1. Build and install `anvil-context`

From the repository root, build the locked release binary and install it onto your `PATH`:

```bash
cd context_engine
cargo fmt --all -- --check
cargo clippy --all-targets -- -D warnings
cargo test --locked
cargo build --release --locked
install -m 0755 target/release/anvil-context ~/.local/bin/anvil-context
anvil-context --version
```

**Success looks like:** `anvil-context 0.1.0` prints with exit code `0`. The crate enforces `#![forbid(unsafe_code)]` and needs no background daemon or GPU embeddings.

### 2. Register workspaces and install across Pi, OMP, and Hermes

Register a parent directory for automatic matching (`auto-root-add`), optionally pin source prefixes for larger repositories (`repo-add`), and install the opt-in extension/plugin in automatic mode (`--auto --enable`). Every mutating verb defaults to preview (dry-run); add `--confirm` to write mode-`0600` files:

```bash
# Match any Git repo under /path/to/workspaces automatically
anvil-serving harness context-pack auto-root-add \
  --dir /path/to/workspaces \
  --confirm

# Optional: pin source prefixes for large monorepos
anvil-serving harness context-pack repo-add \
  --repo /path/to/workspaces/demo-service \
  --prefix src \
  --max-files 200 \
  --confirm

# Install and enable across Pi, OMP, and Hermes (backs up existing config.json)
anvil-serving harness context-pack install \
  --harness all \
  --binary ~/.local/bin/anvil-context \
  --auto \
  --enable \
  --confirm

# Verify installed state across all three harnesses
anvil-serving harness context-pack status --harness all
```

For **Hermes**, also register and reload the plugin once inside Hermes (if running a gateway, `enable` hot-reloads hooks and commands cleanly):

```bash
hermes plugins enable anvil-context-pack
```

<figure markdown="1">
  ![Terminal capture showing anvil-context --version printing 0.1.0, auto-root-add registering /tmp/example-workspaces, repo-add registering demo-service with prefix src and maxFiles 200, install enabling pi, omp, and hermes in auto v5 mode, and status confirming enabled=true, auto=true, and binary_exists=true for all three harnesses.](assets/context/walkthrough-setup.png)
  <figcaption>Captured terminal output from Steps 1 and 2 in a clean synthetic workspace (<code>HOME=/tmp/example-home</code>).</figcaption>
</figure>

**Success looks like:** All selected harnesses report `enabled=true`, `auto=true`, `strategy=v5`, and `binary_exists=true`. Prior `config.json` files are preserved next to the install as `config.json.bak` (`0600`).

### 3. Verify spec caching, `v5` AST queries, and casual-folder skipping

Before opening a live agent session, exercise `anvil-context prepare` and `anvil-context query` directly against a registered repository and a non-Git folder:

```bash
REG=~/.config/anvil-serving/context-pack/repos.json
CACHE=~/.cache/anvil-serving/context-pack

# Cold open: resolves HEAD and writes a mode-0600 cached spec (refreshed: true)
anvil-context prepare --cwd /path/to/workspaces/demo-service --registry "$REG" --cache-dir "$CACHE"

# Repeat open at the same HEAD commit: instant cache hit (refreshed: false)
anvil-context prepare --cwd /path/to/workspaces/demo-service --registry "$REG" --cache-dir "$CACHE"

# Query using the returned spec path
anvil-context query \
  --spec "$SPEC" \
  --strategy v5 \
  --question "How does authorize_request validate tokens?"

# Casual folder: returns matched: false and touches nothing
anvil-context prepare --cwd /tmp --registry "$REG" --cache-dir "$CACHE"
```

<figure markdown="1">
  ![Terminal capture showing cold anvil-context prepare returning matched true and refreshed true in 16 ms, repeat prepare returning refreshed false in 3 ms, query returning 6 v5 AST records topped by authorize_request and its 1-hop callee verify_signature, and prepare on /tmp returning matched false with reason not_a_git_repo in 2 ms.](assets/context/walkthrough-query-and-skip.png)
  <figcaption>Captured terminal output for cold spec creation, warm cache reuse, <code>v5</code> AST + 1-hop retrieval, and <code>/tmp</code> skipping.</figcaption>
</figure>

**Success looks like:** Cold `prepare` returns `"matched": true, "refreshed": true`, repeat `prepare` on the same commit returns `"refreshed": false` in a few milliseconds, `query` returns `"untrusted_repository_data": true` with complete-line function bodies (including 1-hop callees), and `/tmp` returns `"matched": false, "reason": "not_a_git_repo"`.

### 4. Observe turn-1 injection, turn-2 KV reuse, and session commands

Open a registered repository in **Pi**, **OMP**, or **Hermes** and ask a question about the codebase. Inside any session, these slash commands control the integration immediately:

| Command | Effect |
| --- | --- |
| `/context-pack status` | Show active mode (`auto`, `on`, `off`), engine (`rust` or `python`), spec path, registry path, and last injection timing. |
| `/context-pack auto` | Switch back to automatic workspace-open matching using `repos.json`. |
| `/context-pack on /abs/spec.json` | Pin one explicit mode-`0600` spec file for the current session. |
| `/context-pack off` | Disable context packing for the remainder of the current session. |

<figure markdown="1">
  ![Terminal capture exercising the installed Pi/OMP index.js extension via Node and the installed Hermes __init__.py plugin via Python: turn 1 injects 6 records (2,824 B in 8 ms for Pi/OMP; 2,883 chars in 9 ms for Hermes) inside the untrusted_repo_context v5 fence, turn 2 returns undefined/None so the KV prefix stays unchanged, /context-pack status/off/auto toggle state cleanly, and /tmp reports skipped (not_a_git_repo) in 0 ms.](assets/context/walkthrough-harness-session.png)
  <figcaption>Captured hook output invoking the installed Pi/OMP extension (<code>index.js</code>) and Hermes plugin (<code>__init__.py</code>) against the synthetic sample repository and <code>/tmp</code>.</figcaption>
</figure>

**Success looks like:** Turn 1 injects once with `engine: rust`, `strategy: v5`, and `hasFence: true` (under `16 KiB` for Pi/OMP, under `9,500` chars for Hermes). Turn 2 returns `undefined` / `None`, leaving the prompt prefix byte-stable. Casual directories report `skipped (not_a_git_repo) in 0 ms`.

### 5. Recover or roll back safely

Use the smallest discriminating check before changing configuration:

| Symptom | Check | Recovery |
| --- | --- | --- |
| Repository skips with `unregistered_repo` | `anvil-serving harness context-pack repo-list` | Add its parent with `auto-root-add --dir ... --confirm` or register the repo explicitly with `repo-add`. |
| First cold open skips under simultaneous launches | `/context-pack status` (look for `timeout`) | Retry turn 1 once the `HEAD` spec finishes caching in `~/.cache/anvil-serving/context-pack/`, or run `anvil-context prepare` manually once. |
| Large repo omits files or exceeds cap | `anvil-serving harness context-pack repo-list` | Scope the repo to its source directory with `repo-add --repo /path --prefix src --max-files 200 --confirm`. |
| Need an immediate shell kill switch | `env \| grep ANVIL_CONTEXT_PACK` | Export `ANVIL_CONTEXT_PACK_OFF=1` (note: wrappers that sanitize environment variables should use `/context-pack off` or `disable`). |
| Context skips with `non_anvil_provider`, `non_anvil_model`, `no_active_provider`, or `no_active_model` | `/context-pack status` | Expected fail-open behavior when using a non-Anvil provider (Claude, Gemini, Codex, OpenRouter, custom non-Anvil endpoints) or when no active provider/model is set. Switch to an Anvil Serving router provider (`anvil`), or pass repeatable `--allowed-provider` flags on `install` if your router uses a custom provider name. |
| Disable persistently across harnesses | `anvil-serving harness context-pack status --harness all` | Run `anvil-serving harness context-pack disable --harness <pi\|omp\|hermes\|all> --confirm` (and optionally `hermes plugins disable anvil-context-pack`). Prior settings remain in `config.json.bak`. |

## Manual commit-pinned specs and Python `LocalContextTool`

For offline scripts, CI experiments, or environments without the Rust binary, create an explicit commit-pinned spec and invoke the stdlib Python path directly:

```bash
# Preview and write a mode-0600 commit-pinned spec
anvil-serving harness context-pack spec \
  --repo /path/to/repo \
  --prefix src \
  --out /path/to/approved.json \
  --confirm

# Query via the router CLI with zero model calls
anvil-serving router context-local \
  --spec /path/to/approved.json \
  --strategy v5 \
  --question "Where is expand_code_section implemented?"
```

In Python, pass `strategy="v5"` to `LocalContextTool` or `ToolBroker.session`:

```python
from anvil_serving.context_harness import LocalContextTool

with LocalContextTool(
    root="/abs/path/to/repo",
    collection="example-repo",
    revision="0123456789abcdef0123456789abcdef01234567",
    epoch=1,
    reviewed=reviewed_hashes,
    approved_manifest=manifest_sha256,
    strategy="v5",
) as tool:
    message = tool.invoke(tool_call_id="ctx-1", question="How does packing enforce limits?")
```

For declaration fields, POSIX file-mode rules, and `ToolBroker` setup, see [Local context harness](context-harness.md). If `binary` is omitted or missing in `config.json`, Pi, OMP, and Hermes fall back automatically to this Python `v5` path.

## Why `v1` and `v4` missed code ranges

Earlier section expansion in `anvil_serving/context/sections.py` defined markers only for Markdown headings, YAML keys, and INI/TOML tables. When a search hit landed inside a Python, Rust, TypeScript, or Go source file, retrieval fell back to `search.py::_windows()`, keeping roughly 1 line above and 3 lines below the match (about `152` bytes per snippet). Under `rrf`, excerpts shrank further to single matched lines (about `43` bytes).

In offline replay over nine development tasks (`17` required files, `31` required byte ranges), `v4` found `15/17` files yet captured only **`1/31` required byte ranges** (`0/9` complete tasks). It pointed to the right file, then sliced away the surrounding function body, decorator, or return value that explained the behavior.

## How `v5` and `rrf-v5` work

```mermaid
flowchart TD
    Q["User question (bounded UTF-8)"] --> T["Dotted-path query terms (_v5_query_terms)"]
    T --> I["Pinned Git snapshot & field index"]
    I --> S["Code-section expander (AST / brace / indent)"]
    S --> G{"Line > 4,096 B?"}
    G -- Yes --> SKIP["Return None (preserve newline & UTF-8 bounds)"]
    G -- No --> R["Pass 3 ranking: docstring/re-export penalty + 1-hop AST call boost"]
    R --> D["Overlap dedup (ratio 0.60) & 32 KiB wire cap"]
    D --> P["Top <= 6 complete-line excerpts inside untrusted-data fence"]
```

Key components (Python remains stdlib-only; `context_engine/` mirrors the same contract in Rust with `tree-sitter` and `rayon`):

| Symbol | Role |
| --- | --- |
| `_v5_query_terms` (`anvil_serving/context/search.py`) | Prioritizes dotted identifiers (for example `pkg.filters.include`) before capping at `32` query terms so long boilerplate tails do not crowd out exact symbols. |
| `_python_ast_info_for` (`anvil_serving/context/sections.py`) | Parses `.py`/`.pyi` files with stdlib `ast` into content-addressed scope, decorator, docstring, `if`-guarded definition, and outgoing call metadata, cached in a bounded `OrderedDict` (`128` entries) guarded by `_scope_cache_lock`. |
| `expand_code_section` (`anvil_serving/context/sections.py`) | Selects the enclosing `def`/`async def`/`class` (including decorators) for Python files, or falls back to a comment-, string-, Rust-lifetime-, and Unicode-escape-aware (`\u{10FFFF}'`) brace or indent block for other languages. |
| `_complete_line_window` (`anvil_serving/context/sections.py`) | Centers a complete-line window around a match inside the `4,096`-byte limit (`_CODE_LIMIT`) and returns `None` when a single line overflows, preventing mid-line or split UTF-8 slices. |
| Pass 3 section ranker (`anvil_serving/context/sections.py`) | Down-weights leading docstrings and `__init__.py` re-exports, reinforces up to `6` 1-hop called definitions across at most `64` files (`1 MiB` scan cap), and drops heavily overlapping candidates (`_OVERLAP_DEDUP_RATIO = 0.60`). |
| `rrf-v5` (`anvil_serving/benchmarking/context_replay.py`) | Hydrates fused reciprocal-rank hits into expanded code sections before deduplication, recording a chosen span only after the `32 KiB` wire-size check passes. |
| `pack_4b_proxy` (`anvil_serving/benchmarking/context_replay.py`) | Simulates real-tokenizer-scale packing (`ceil(len(utf8) / 4)` tokens per byte) alongside the frozen legacy `1 B/tok` replay proxy, enforcing `PACK_POLICY["max_added_tokens"] == 2048`. |
| `anvil-context` (`context_engine/`) | Native Rust crate (`tree-sitter` for Python, Rust, JS/JSX, TS/TSX, Go + `rayon` parallel scoring + single-subprocess `git cat-file --batch`) matching Python canonical manifest SHA-256 hashes identically. |

## Measured results

### Offline nine-task replay

Every contender ran against the same frozen development replay plan (`9` tasks, `17` required files, `31` required byte ranges). Frozen `v1`, `v4`, `rrf`, and `rrf-hop` stayed byte-identical:

| Contender | Range hits (before packing) | Complete tasks (before) | Duplicate bytes | Range hits (`1 B/tok` proxy) | Range hits (`4 B/tok` sim) | Warm p50 / p95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `v1` (frozen) | `1/31` | `0/9` | `0` | `1/31` | `1/31` | `1.33 / 1.55` |
| `v4` (frozen) | `1/31` | `0/9` | `0` | `1/31` | `1/31` | `2.30 / 2.49` |
| `rrf` (frozen) | `0/31` | `0/9` | `0` | `0/31` | `0/31` | `7.24 / 8.28` |
| `rrf-hop` (frozen) | `0/31` | `0/9` | `0` | `0/31` | `0/31` | `8.94 / 9.85` |
| **`v5`** | **`23/31` (74.2%)** | **`4/9`** | **`0`** | **`5/31`** | **`17/31`** | **`5.24 / 6.57`** |
| `rrf-v5` | `17/31` (54.8%) | `1/9` | `0` | `3/31` | `13/31` | `7.96 / 8.47` |

Why the legacy `1 B/tok` column drops sharply: the offline harness originally passed UTF-8 byte length as a `1`-byte-per-token proxy into `packing.py`'s `2,048`-token added cap, clipping an entire JSON-wrapped 6-record pack to `2,048` bytes (~`512` real tokens). Live inference uses the serving engine's real tokenizer; `pack_4b_proxy` models that scale without altering the frozen replay contract.

### Rust `anvil-context` vs. Python cold path

Cold subprocess invocations (no background daemon) measured on the same local machine:

| Repository slice | Files | Size | Rust `spec` | Rust `query_p50` | Python cold | Manifest parity |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `anvil_serving/context` | 17 | 232 KB | 31.5 ms | 15.5 ms | 356 ms | `EXACT_MATCH` (6/6) |
| `anvil_serving/router` | 61 | 1.72 MB | 22.3 ms | 60.9 ms | 800 ms (deadline) | `EXACT_MATCH` (6/6) |
| `anvil_serving` | 200 | 3.28 MB | 44.5 ms | 85.9 ms | `export_too_large` | 6/6 |
| Rust crate (`18` `.rs` files) | 18 | 762 KB | 10.5 ms | 34.4 ms | N/A | 6/6 AST + 1-hop |

Why the gap matters: cold Python startup (`~236 ms` interpreter + imports) plus single-threaded `ast.parse` pushed `router/` past its per-lookup deadline. Rust eliminates interpreter startup and runs `tree-sitter` parsing and TF/IDF scoring in parallel via `rayon`, keeping real turn-1 harness lookups around `72–95 ms`.

### Live screen on `Primary Node` (`DeepSeek-V4.1-Flash`, patched Flare `v0.7.7`)

Across six private calibration tasks with independent executable grading (`C=4`, per-attempt `cache_salt` isolation, local inference only):

- **1-rep 3-arm screen (`18` attempts):** `I` (strict opaque-handle `search_repository`/`read_repository` tools only) scored `1/6` because `4/6` attempts hit `tool_error:invalid_range` or `tool_error:invalid_selection` on turn 2. `B` (`v5` turn-1 pack plus ordinary grep/read tools) scored `3/6` vs `2/6` for `A` (ordinary tools only).
- **3-rep confirmation (`A` vs `B`, `36` attempts):**

| Arm | Solved | Majority (`>=2/3`) | Visible / Hidden | Input tok | Output tok | Tok / solved | Out tok / solved | Mean turns | Mean reads |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `A` (ordinary tools) | `7/18` | `2/6` | `9 / 7` | `143,717` | `166,531` | `44,321` | `23,790` | `3.89` | `5.33` |
| **`B` (`v5` pack + ordinary tools)** | **`9/18`** | **`3/6`** | **`9 / 9`** | `223,122` | **`163,155`** | **`42,920`** | **`18,128`** | **`3.39`** | **`4.33`** |

`B` gained `+2` solves overall (`+1` majority solve with zero regressions), reduced output tokens per solve by **`23.8%`**, reduced turns (`3.39` vs `3.89`) and reads (`4.33` vs `5.33`), and achieved **`63.3%`** device prefix-cache reuse (`141,297 / 223,122` input tokens).

*Caveat:* Six calibration tasks are directional engineering evidence for opt-in client-side packing, not a statistically powered decision-set benchmark. See [Repository context evaluation](design/repository-context-evaluation.md) for the full proposed gate criteria.

## Opt-in client integration and KV-cache preservation

The winning `B` pattern attaches the `v5` pack **once on turn 1** (leaving the prompt, system prompt, and ordinary coding tools untouched):

- **Turn-1-only hook:** Injecting once at session start (Pi/OMP `before_agent_start`, Hermes `pre_llm_call` on `is_first_turn`) keeps the prompt prefix byte-stable across tool continuations so the serving engine reuses GPU KV cache across turns. Reinjecting on every turn mutates the prefix and forces repeated prefill.
- **Spill-safe Hermes sizing:** The Hermes plugin caps its formatted payload at `9,500` characters (under Hermes's `10,000`-character hook output spill cap) so the pack replays verbatim across tool continuations instead of spilling to disk.
- **Disabled by default and fail-open:** Clients ship with `"enabled": false`, require either an explicit mode-`0600` spec file or explicit `--auto` opt-in against `repos.json`, and cap lookup latency at `1,500 ms`. Timeout, missing spec, or invalid JSON skips injection cleanly and continues as ordinary chat.
- **Anvil-provider-only gate:** Extensions gate strictly on **provider** (`allowedProviders: ["anvil"]` by default, configurable via repeatable `--allowed-provider` on `install`): **any** model served by Anvil injects regardless of model name, while non-Anvil providers (`anthropic`, `google`, `openai-codex`, OpenRouter, custom non-Anvil endpoints, or unset providers/models) skip silently (`0 ms`, zero subprocess calls) and fail open so ordinary chat keeps working. Pi and OMP check `ctx.model.provider` (and re-check on `model_select`); Hermes (plugin `v1.4.0`, zero private `agent.*` imports so `hermes plugins validate` passes cleanly) resolves the active provider and per-session workspace `cwd` from hook arguments, `$HERMES_HOME/state.db` (`sessions.cwd`, `sessions.model_config`, `sessions.billing_provider`, `sessions.billing_base_url`), `HERMES_INFERENCE_PROVIDER` / `TERMINAL_CWD`, and `config.yaml`, normalizing `custom:<provider>` values (such as `custom:anvil`).
- **Untrusted-data fencing:** Excerpts are JSON-serialized inside `<untrusted_repo_context>` with `<` escaped as `\u003c` so repository text cannot close the fence tag or masquerade as instructions.

## Security boundaries and parked gateway scope

- **Pinned commits only:** Declarations bind exact Git commit SHA, path allowlist, content SHA-256 hashes, manifest digest, and epoch. Unsaved working-tree edits are never read.
- **Hard size and wire bounds:** Excerpts stay within `4,096` bytes each and `32 KiB` on the wire (`<= 6` records per response).
- **No implicit router interception:** Ordinary chat requests never trigger automatic retrieval. The shared router gateway experiment (`T018` to `T020`) remains parked (`HOLD`) under [ADR-0052](adr/0052-opt-in-repository-context.md) until a multi-client gateway need and full decision-set evidence exist.

## Related pages

- [Local context harness](context-harness.md)
- [Experimental context lab](context-lab.md)
- [Repository context evaluation](design/repository-context-evaluation.md)
- [ADR-0052 — Explicit repository evidence for local chat](adr/0052-opt-in-repository-context.md)
- [Control plane CLI reference (`harness context-pack`)](cli/control-plane.md#harness)
- [Rust engine crate README (`context_engine/README.md`)](https://github.com/fakoli/anvil-serving/blob/main/context_engine/README.md)
