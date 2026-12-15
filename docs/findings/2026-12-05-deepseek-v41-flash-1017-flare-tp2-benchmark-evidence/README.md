# Evidence Index — 2026-12-05 DeepSeek V4.1 Flash 1017 FLARE TP2

Companion dated finding: [`2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark.md`](../2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark.md) · Model dossier: [`deepseek-v41-flash.md`](../../benchmarks/models/deepseek-v41-flash.md)

| Role | Retained file(s) | Purpose |
| --- | --- | --- |
| `evidence-index` | [`README.md`](README.md) | Human-readable index of retained roles and artifacts |
| `source-registry` | [`source-registry.json`](source-registry.json) | Pinned FLARE image, checkpoint commit/LFS SHA-256, publisher key, and `Anvil Serving` `3.4.0` |
| `workload-manifest` | [`graph-manifest.json`](graph-manifest.json), [`graphs/dsv41-tp2-capacity-matrix.svg`](graphs/dsv41-tp2-capacity-matrix.svg), [`graphs/dsv41-tp2-capacity-matrix-data.json`](graphs/dsv41-tp2-capacity-matrix-data.json) | Declarative chart manifest and deterministic SVG + JSON data pack |
| `run-plan` | [`frozen-plan.json`](frozen-plan.json), [`coverage-and-gaps.md`](coverage-and-gaps.md) | Phase 1 (128 GB validation), Phase 2 (pre-promotion qualification), Phase 3 (promotion), and explicit gaps |
| `configuration-and-identity` | [`configuration-reconstruction.json`](configuration-reconstruction.json) | Sanitized TP2 serving recipes (`C=1`/`1G` and `C=16`/`32G`) and promoted router contract |
| `raw-run-evidence` | [`raw/benchmark-results.json`](raw/benchmark-results.json), 9 native capacity JSONs + companion journals (`raw/cap4096-*.json`), `raw/preflight-*.json`, `raw/context-ladder-64k-to-1m.json`, `raw/concurrent-4x208k.json`, `raw/c1-32g-decode.json`, `raw/contract-probes.json` | Complete sanitized measurement dataset across `Primary Node` (`2x RTX PRO 6000 Blackwell Max-Q`, `128 GB` RAM) |
| `failures-and-friction` | [`friction-log.md`](friction-log.md) | PCIe preflight bypass, Selene `/dev/shm` cleanup, `long-tools` tokenizer sizing, `4K C1` 4096-cap truncation, `reasoning_effort` compat, monitoring contract, dormant `prefill_offload` |
| `restoration` | [`restoration.json`](restoration.json) | Phase 1/2 rollbacks, user-authorized promotion (`route_revision = 4`, `RestartCount = 0`), client convergence, and Qwen4 rollback retention |
| `decision-summary` | [`summary.json`](summary.json) | Authoritative `benchmark-decision-summary/v1` feeding site index and record cards |
| `publication-summary` | [`publication-summary.md`](publication-summary.md) | Copy-ready short-post/Reddit variants, alt text, and traceable claim ledger |

Canonical cryptographic inventory: [`artifact-manifest.json`](artifact-manifest.json) (generated deterministically from [`artifact-manifest-source.json`](artifact-manifest-source.json)).
