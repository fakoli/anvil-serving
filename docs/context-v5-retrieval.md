# AST code-section retrieval (`v5`)

Strategy `v5` (and its section-level reciprocal-rank-fusion variant `rrf-v5`) upgrades Anvil Serving's owner-local repository retrieval from fixed 5-line match windows to complete, stdlib-parsed code sections. It is **opt-in**: `v1` remains the default, frozen `v1`/`v4`/`rrf`/`rrf-hop` behavior stays byte-identical, and ordinary chat traffic is unchanged.

## Quick start

Prepare a candidate snapshot hash map, review it, pin it in a mode-`0600` JSON declaration, and pass `--strategy v5`:

```bash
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

For declaration fields, POSIX file-mode rules, and `ToolBroker` setup, see [Local context harness](context-harness.md).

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

Key components (stdlib-only, zero new runtime dependencies):

| Symbol | Role |
| --- | --- |
| `_v5_query_terms` (`anvil_serving/context/search.py`) | Prioritizes dotted identifiers (for example `pkg.filters.include`) before capping at `32` query terms so long boilerplate tails do not crowd out exact symbols. |
| `_python_ast_info_for` (`anvil_serving/context/sections.py`) | Parses `.py`/`.pyi` files with stdlib `ast` into content-addressed scope, decorator, docstring, `if`-guarded definition, and outgoing call metadata, cached in a bounded `OrderedDict` (`128` entries) guarded by `_scope_cache_lock`. |
| `expand_code_section` (`anvil_serving/context/sections.py`) | Selects the enclosing `def`/`async def`/`class` (including decorators) for Python files, or falls back to a comment-, string-, Rust-lifetime-, and Unicode-escape-aware (`\u{10FFFF}'`) brace or indent block for other languages. |
| `_complete_line_window` (`anvil_serving/context/sections.py`) | Centers a complete-line window around a match inside the `4,096`-byte limit (`_CODE_LIMIT`) and returns `None` when a single line overflows, preventing mid-line or split UTF-8 slices. |
| Pass 3 section ranker (`anvil_serving/context/sections.py`) | Down-weights leading docstrings and `__init__.py` re-exports, reinforces up to `6` 1-hop called definitions across at most `64` files (`1 MiB` scan cap), and drops heavily overlapping candidates (`_OVERLAP_DEDUP_RATIO = 0.60`). |
| `rrf-v5` (`anvil_serving/benchmarking/context_replay.py`) | Hydrates fused reciprocal-rank hits into expanded code sections before deduplication, recording a chosen span only after the `32 KiB` wire-size check passes. |
| `pack_4b_proxy` (`anvil_serving/benchmarking/context_replay.py`) | Simulates real-tokenizer-scale packing (`ceil(len(utf8) / 4)` tokens per byte) alongside the frozen legacy `1 B/tok` replay proxy, enforcing `PACK_POLICY["max_added_tokens"] == 2048`. |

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

- **Turn-1-only hook:** Injecting once at session start (Pi/OMP `before_agent_start` event, Hermes `pre_llm_call` on `is_first_turn`) keeps the prompt prefix byte-stable across tool continuations so the serving engine reuses GPU KV cache across turns. Reinjecting on every turn mutates the prefix and forces repeated prefill.
- **Spill-safe Hermes sizing:** The Hermes plugin caps its formatted payload at `9,500` characters (under Hermes's `10,000`-character hook output spill cap) so the pack replays verbatim across tool continuations instead of spilling to disk.
- **Disabled by default and fail-open:** Clients ship with `"enabled": false`, require an explicit mode-`0600` approved spec file, and cap lookup latency at `1,500 ms`. Timeout, missing spec, or invalid JSON skips injection cleanly and continues as ordinary chat.
- **Untrusted-data fencing:** Excerpts are JSON-serialized inside `<untrusted_repo_context>` with `<` escaped as `\u003c` so repository text cannot close the fence tag or masquerade as instructions.

### Install for Pi, OMP, and Hermes

Use `anvil-serving harness context-pack` to prepare a commit-pinned spec and install the default-off extension/plugin (dry-run by default; add `--confirm` to write):

```bash
# 1. Create a mode-0600 commit-pinned spec for a repository
anvil-serving harness context-pack spec \
  --repo /path/to/repo \
  --prefix src \
  --out /path/to/approved-spec.json \
  --confirm

# 2. Install (default-off) for Pi, OMP (Oh My Pi), and Hermes
anvil-serving harness context-pack install --harness pi --confirm
anvil-serving harness context-pack install --harness omp --confirm
anvil-serving harness context-pack install --harness hermes --confirm

# For Hermes, also register the plugin entry once (config.json stays enabled: false)
hermes plugins enable anvil-context-pack

# 3. Inspect or toggle persistently
anvil-serving harness context-pack status --harness all
anvil-serving harness context-pack enable --harness hermes --spec /path/to/approved-spec.json --confirm
anvil-serving harness context-pack disable --harness hermes --confirm
```

Inside any of the three harnesses, `/context-pack status`, `/context-pack on /path/to/approved-spec.json`, `/context-pack auto`, and `/context-pack off` toggle context packing for the current session. Set `ANVIL_CONTEXT_PACK_OFF=1` as an immediate shell kill switch or `ANVIL_CONTEXT_PACK_SPEC=/path/to/approved-spec.json` for a single-run opt-in.

### Native Rust engine (`anvil-context`) and automatic workspace mode

For low-latency multi-language AST retrieval (`Python`, `Rust`, `TypeScript`, `TSX`, `JavaScript`, `Go`) with zero background daemon, build `context_engine/` (`cargo build --release`) and pass `--binary /path/to/anvil-context --auto --enable`:

```bash
# Opt in to automatic Git repo matching under a workspace parent
anvil-serving harness context-pack auto-root-add --dir /path/to/workspaces --confirm

# Optionally pin source prefixes for large monorepos
anvil-serving harness context-pack repo-add --repo /path/to/repo --prefix src --max-files 200 --confirm

# Install with the Rust binary and workspace-open auto-preparation
anvil-serving harness context-pack install \
  --harness all \
  --binary /path/to/anvil-context \
  --auto \
  --enable \
  --confirm
```

On session open (`session_start` in Pi/OMP, `on_session_start` in Hermes), `anvil-context prepare` resolves the Git root, reuses the cached mode-`0600` spec when `HEAD` matches, or refreshes it atomically when `HEAD` advances. Non-repository folders and casual chats skip silently. If `binary` is absent, all three harnesses fall back cleanly to Python `v5`.

## Security boundaries and parked gateway scope

- **Pinned commits only:** Declarations bind exact Git commit SHA, path allowlist, content SHA-256 hashes, manifest digest, and epoch. Unsaved working-tree edits are never read.
- **Hard size and wire bounds:** Excerpts stay within `4,096` bytes each and `32 KiB` on the wire (`<= 6` records per response).
- **No implicit router interception:** Ordinary chat requests never trigger automatic retrieval. The shared router gateway experiment (`T018` to `T020`) remains parked (`HOLD`) under [ADR-0052](adr/0052-opt-in-repository-context.md) until a multi-client gateway need and full decision-set evidence exist.

## Related pages

- [Local context harness](context-harness.md)
- [Experimental context lab](context-lab.md)
- [Repository context evaluation](design/repository-context-evaluation.md)
- [ADR-0052 — Explicit repository evidence for local chat](adr/0052-opt-in-repository-context.md)
