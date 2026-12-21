# `anvil-context` (`context_engine/`)

Standalone, zero-daemon Rust engine for commit-pinned AST code-section retrieval (`v5`) and automatic workspace spec preparation across **Pi**, **OMP (Oh My Pi)**, and **Hermes**.

It lives beside `anvil_serving/` (mirroring `dataset_engine/`) so the Python package remains stdlib-only with zero new runtime dependencies.

## Safety and limits

- `#![forbid(unsafe_code)]` across the entire crate (`src/main.rs`).
- Reads committed Git objects only via sanitized `git ls-tree -r -z -l` and single-subprocess `git cat-file --batch`. Unsaved working-tree edits are never read.
- Skips symlinks, submodules, dot-paths, secret-like names, binary/NUL content, non-UTF-8 files, and files larger than `256 KiB`.
- Hard bounds: `<= 2,000` files and `<= 8 MiB` total per spec (`4 MiB` default auto-workspace cap), `4,096 B` per snippet (complete-line UTF-8 bounds), and `32 KiB` wire output (`<= 6` records).
- Writes specs and registry-derived cache entries atomically with per-PID temp files, `fsync`, and POSIX mode `0600`.
- Guards cold-cache `prepare` refreshes with a mode-`0600` kernel advisory lockfile (`File::try_lock()` on `.<cache_key>.lock`, `1.2 s` wait deadline): waiters either reuse the finished cache entry or fail open with `reason: "lock_timeout"` rather than running duplicate builds, filesystem errors return explicit error reasons (`cache_dir_error` / `lock_io_error`), locks release automatically on exit or crash, and warm cache hits stay lock-free.
- Emits exact Python-compatible canonical manifest SHA-256 digests (`anvil-serving.context-export/v1`).

## Supported languages

| Language | Extensions | Parser |
| --- | --- | --- |
| Python | `.py`, `.pyi` | `tree-sitter-python` |
| Rust | `.rs` | `tree-sitter-rust` |
| JavaScript / JSX | `.js`, `.mjs`, `.cjs`, `.jsx` | `tree-sitter-javascript` |
| TypeScript / TSX | `.ts`, `.tsx` | `tree-sitter-typescript` |
| Go | `.go` | `tree-sitter-go` |
| Other text / config | `.md`, `.toml`, `.yaml`, `.yml`, `.ini`, `.cfg`, `.json`, `.sql`, etc. | Heading / INI / blank-line fallback |

## Build and install

```bash
cd context_engine
cargo fmt --all -- --check
cargo clippy --all-targets -- -D warnings
cargo test --locked
cargo build --release --locked
install -m 0755 target/release/anvil-context ~/.local/bin/anvil-context
anvil-context --version
```

## Subcommands

| Command | Role |
| --- | --- |
| `anvil-context --version` | Print binary name and version (`anvil-context 0.1.0`). |
| `anvil-context spec --repo <dir> --out <file> [--prefix <p>...] [--max-files N] [--confirm]` | Preview or write a mode-`0600` commit-pinned spec JSON. |
| `anvil-context prepare --cwd <dir> --registry <repos.json> --cache-dir <dir>` | Match `<dir>` against `repos` or `autoWorkspaces`, reuse or atomically refresh the cached `HEAD` spec, and return JSON (`matched: false` for unregistered or non-Git folders). |
| `anvil-context query --spec <file> --strategy <v5> --question <text \| ->` | Run `rayon`-parallel `v5` scoring + AST section expansion + bounded 1-hop callee boost and emit JSON records (`untrusted_repository_data: true`). |

## Benchmarks (release binary vs. Python cold path)

Measured on the same local machine before wiring automatic workspace mode:

| Repository slice | Files | Size | Rust `spec` | Rust `query_p50` | Python cold | Manifest parity |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `anvil_serving/context` | 17 | 232 KB | 31.5 ms | 15.5 ms | 356 ms | `EXACT_MATCH` (6/6) |
| `anvil_serving/router` | 61 | 1.72 MB | 22.3 ms | 60.9 ms | 800 ms (deadline) | `EXACT_MATCH` (6/6) |
| `anvil_serving` | 200 | 3.28 MB | 44.5 ms | 85.9 ms | `export_too_large` | 6/6 |
| Rust crate (`18` `.rs` files) | 18 | 762 KB | 10.5 ms | 34.4 ms | N/A | 6/6 AST + 1-hop |

See [AST code-section retrieval (`v5`)](../docs/context-v5-retrieval.md) for the end-to-end walkthrough across Pi, OMP, and Hermes.
