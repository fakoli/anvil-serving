# DeepSeek V4.1 Flash 1214 BVT v3.1 (2.42 bpw) — Stock HyperFlare v0.8.0 upgrade on two RTX PRO 6000s

<!-- benchmark-result-card/v1 -->

We upgraded `Primary Node` (`2× RTX PRO 6000 Blackwell Max-Q`, 325 W enforced each, 256 GB DDR5) on unchanged `eidonix/DeepSeek-V4.1-Flash-1214-BVT3-2.42bpw-TP2-FLARE@0964e5b4` (`DCP=2`, `C=32`, `64G` disk Engram) from patched Flare `v0.7.10` (`anvil-flare-lab@sha256:449388c6...`) to **stock official HyperFlare `v0.8.0`** (`anvil-flare@sha256:c76729b2...`), retiring the out-of-tree `cache_gpu_n`/`cache_host_n` timing patch. At matched `325 W/GPU`, stock `v0.8.0` lifted **`C8` decode `+9.6%` to `+14.8%` (`0K`/`64K`)**, **`C16` `+5.7%` to `+9.1%`**, and **`C32` `+3.4%` to `+4.3%` (`64K`/`128K`)** while holding `19,048,960` pure-VRAM KV tokens flat. Post-promotion hardening switched `--prefix-cache-memory` from `16G` to `0` to eliminate upstream `#1594` under multi-agent load until `v0.8.1`, expanding GPU KV to `19,107,328` tokens and freeing `+14.88 GiB` host RAM.

[Evidence index](2026-12-29-deepseek-v41-flash-1214-bvt3-flare-v080-evidence/README.md)
· [Artifact manifest](2026-12-29-deepseek-v41-flash-1214-bvt3-flare-v080-evidence/artifact-manifest.json)
· [Exact configuration](2026-12-29-deepseek-v41-flash-1214-bvt3-flare-v080-evidence/configuration.json)
· [Derived measurements](2026-12-29-deepseek-v41-flash-1214-bvt3-flare-v080-evidence/measurements.json)

## Matched 325 W LIL `standard/1` and `C=32` comparison

| Workload | Patched `v0.7.10` (`325 W`) | **Stock `v0.8.0` (`325 W`)** | Delta |
| --- | ---: | ---: | ---: |
| Cold boot time | `23.5 s` | **`21.8 s`** (`21.2 s` at `prefix=0`) | `−1.7 s` |
| Pure-VRAM KV tokens | `19,048,960` | `19,048,960` (`19,107,328` at `prefix=0`) | `0` (`+58,368`) |
| Cold prefill, 32K | 23,497 | **23,542** | +0.2% |
| Cold prefill, 128K | 23,876 | 23,729 | −0.6% |
| Decode, C1 @ 0K | 228.7 | **234.1** | +2.4% |
| Decode, C1 @ 64K | 226.9 | **230.8** | +1.7% |
| Decode, C1 @ 128K | 232.2 | 227.2 | −2.2% |
| Decode, C8 @ 0K | 722.1 | **829.1** | **+14.8%** |
| Decode, C8 @ 64K | 743.8 | **814.9** | **+9.6%** |
| Decode, C8 @ 128K | 818.5 | 803.6 | −1.8% |
| Decode, C16 @ 0K | 1,063.3 | **1,160.0** | **+9.1%** |
| Decode, C16 @ 64K | 1,094.6 | **1,157.5** | **+5.7%** |
| Decode, C16 @ 128K | 1,074.9 | **1,148.7** | **+6.9%** |
| Decode, C32 @ 0K | 1,622.3 | 1,616.5 | −0.4% |
| Decode, C32 @ 64K | 1,560.5 | **1,613.5** | **+3.4%** |
| Decode, C32 @ 128K | 1,534.2 | **1,600.1** | **+4.3%** |

## Verification gates & `#1594` hardening

- **Direct core / Vision / Quality:** `smoke 1.1 s`, JSON, `128K` needle `4.8 s`, `20/20` tools `1.4 s`; Vision/OCR `2.2 s / 0.8 s`; `9/9` `32K` quality (`effort=low`, `0` truncations, `0` loops).
- **Feature probes (`v0.8.0`):** Stock `cache_salt` isolation (`cold 0/6254 → warm 6254/0 0.016 s → isolated 0/6254`), Codex Remote Compaction V2 (`#1518`), and DeepSeek DSML `tool_choice` (`#1164`) all passed.
- **Post-promotion `--prefix-cache-memory 0` hardening:** Eliminated upstream `#1594` `deferred_stores` trigger (`flare_host_cache_slots_total = 0`), lifted GPU KV to `19,107,328` tokens, freed `+14.88 GiB` host RAM, and re-passed GPU `cache_salt`, routed `llm.primary` (`20/20` tools), routed `vision.general`, and unknown-alias HTTP `404`.
- **Decision:** **`promoted` (later superseded by HyperFlare `v0.8.1` on 2026-12-30; retained as `rollback`)**.

## Redactions and provenance

`raw/lil-v080-bvt3-standard.json` replaces the publisher signing key fingerprint with `<redacted-publisher-key>`, replaces physical GPU UUIDs with `<redacted-gpu-0>` and `<redacted-gpu-1>`, removes `server.container.user`, and normalizes local host/path strings. Exact byte counts and SHA-256 digests are sealed in [artifact-manifest.json](2026-12-29-deepseek-v41-flash-1214-bvt3-flare-v080-evidence/artifact-manifest.json).
