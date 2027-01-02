# DeepSeek V4.1 Flash 1214 LIL BVT4.1 HYB-E4M3 (2.54 bpw, `7101e1599a`) — Kernel/graph refresh on stock Flare v0.8.1

<!-- benchmark-result-card/v1 -->

We upgraded `Primary Node` (`2× RTX PRO 6000 Blackwell Max-Q`, 325 W enforced each, 256 GB DDR5) on **stock official HyperFlare `v0.8.1`** from `local-inference-lab/DeepSeek-V4.1-Flash-1214-BVT4.1-HYB-E4M3-2.54bpw-QAD-FLARE@6b8ee21736` to the upstream kernel/graph stability refresh **`7101e1599a`** (`gb202-tp1+tp2-202701020447`, `17` changed files, `355.84 MB`, **`0` weight shard changes**). All `8` Engram shards (`188.83 GiB`) passed SHA-256 verification and were hardlinked from `6b8ee21736` at zero extra NVMe cost; the refresh incorporates coherent global scratch loads (`flashinfer#1006`), `H24 MLA` masked-row LSE NaN-safe epilogue + zero-block scale handling (`flashinfer#1014`), and single-scale indexer projection (`hyperflare-blackwell-recipes#959`). All direct gates, HyperFlare `v0.8.1` feature probes, prefix-cache capacity (`100.0%` warm `32K C12`, `0.03 s` TTFT p50), matched `325 W` throughput (`−3.2%` to `+1.2%` vs `6b8ee21736`, `+43,776` KV tokens), and routed acceptance passed with zero router restarts.

[Evidence index](2027-01-02-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-7101e159-flare-v081-evidence/README.md)
· [Artifact manifest](2027-01-02-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-7101e159-flare-v081-evidence/artifact-manifest.json)
· [Exact configuration](2027-01-02-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-7101e159-flare-v081-evidence/configuration.json)
· [Derived measurements](2027-01-02-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-7101e159-flare-v081-evidence/measurements.json)

## What changed (`6b8ee21736` to `7101e1599a`)

| Component | Baseline (`6b8ee21736`) | Promoted (`7101e1599a`) | Delta |
| --- | --- | --- | --- |
| Core build ID | `gb202-tp1+tp2-202701010314` | `gb202-tp1+tp2-202701020447` | Kernel/graph refresh (`0` weight changes) |
| Decode kernel | `Bvt33DecodeLayerKernel` (`48 B` stack) | `Bvt33DecodeLayerKernel` (`48 B` stack, `11,698` kernels) | Refreshed kernels/graphs |
| Cold boot time | `31.0 s` | `31.2 s` | Parity |
| Pure-VRAM KV pool | `8,432,128` (`7.2 GiB`, `998` slots) | **`8,475,904`** (`7.2 GiB`, `1,002` slots) | **`+43,776` (`+0.5%`)** |
| Host prefix cache | `14.0 GiB` (`55,606` slots) | `14.0 GiB` (`55,606` slots) | Parity |
| Engram placement | `112G` hybrid (`2/4` RAM + `20,936 MiB` cache) | `112G` hybrid (`2/4` RAM + `20,936 MiB` cache, `83.8%` hit, `0` evictions) | Parity |
| Cgroup cap / steady / host avail | `156 GiB` / `126.3 GiB` / `51 GiB` | `156 GiB` / `126.4 GiB` / **`75.2 GiB`** (`0` swap, `0` OOM) | Clean |

## Matched 325 W LIL `standard/1`, `C=32`, and prefix-cache comparison

Both revisions ran on `Primary Node` (`2× RTX PRO 6000 Blackwell Max-Q`, 325 W enforced each, 256 GB DDR5) with `--no-upload`, `CUDA_DEVICE_MAX_CONNECTIONS=32` omitted, and `--mtp-adaptive-verification` omitted. Single run per revision.

| Workload | `6b8ee21736` (`v0.8.1`) | **`7101e1599a` (`v0.8.1`)** | Delta |
| --- | ---: | ---: | ---: |
| Cold prefill, 32K | 24,342 | 24,318 (`1.347 s`) | −0.1% |
| Cold prefill, 128K | 24,474 | 24,465 (`5.358 s`) | −0.04% |
| Decode, C1 @ 0K | 229.8 | **232.1** | +1.0% |
| Decode, C1 @ 64K | 236.0 | **238.9** | +1.2% |
| Decode, C1 @ 128K | 236.8 | 229.3 | −3.2% |
| Decode, C8 @ 0K | 784.0 | **790.4** | +0.8% |
| Decode, C8 @ 64K | 782.5 | **792.1** | +1.2% |
| Decode, C8 @ 128K | 791.2 | 776.8 | −1.8% |
| Decode, C16 @ 0K | 1,097.4 | **1,099.7** | +0.2% |
| Decode, C16 @ 64K | 1,109.2 | 1,096.7 | −1.1% |
| Decode, C16 @ 128K | 1,092.9 | 1,072.4 | −1.9% |
| Decode, C32 @ 0K | 1,535.2 | **1,541.0** | +0.4% |
| Decode, C32 @ 64K | 1,552.7 | 1,547.7 | −0.3% |
| Decode, C32 @ 128K | 1,534.6 | **1,543.4** | +0.6% |
| Shared 32K C12 cold → warm | `129` → `2,942` tok/s (`0.03 s` p50) | `132` → **`2,452` tok/s (`0.03 s` p50, `100.0%` hit)** | Warm TTFT parity |

## Verification gates & decision

- **Gate 1A & 1B (direct core preflight × 2):** `ALL PASS` (`smoke` `0.9 s` / `0.8 s`, JSON, `128K` needle `4.5 s` / `0.2 s`, **`20/20` clean tools** on both runs).
- **Gate 2 (long-tools, streaming, tool-result, Responses API):** `ALL PASS` (`112,802`-tok tool call `4.5 s`, streaming `0.3 s`, continuation `0.4 s`, Responses API `0.1 s`).
- **Gate 3 (direct Vision/OCR):** `ALL PASS` (`image 2.6 s`, `ocr 0.4 s`).
- **Gate 4 (HyperFlare `v0.8.1` feature probes):** `all_ok: true` (`cache_salt` cold `0/6254 0.314 s` → warm `6254/0 0.022 s` → isolated `0/6254 0.309 s`, `0` clamps/dropped/held; Compaction V2; DSML `tool_choice` required + named `get_time`; `thinking_token_budget: 256` → exact `256` reasoning tokens, `cuts_delta` of `1.0`).
- **Gate 6 hardware checks:** `0` PCIe replays/errors/retraining, `0` Engram row-cache evictions, `0` prefetch errors, `0` OOM/swap.
- **Routed acceptance:** `llm.primary` `ALL PASS` (`smoke 0.9 s`, JSON, `20/20` clean tools), `vision.general` `ALL PASS` (`image 2.4 s`, `ocr 0.4 s`), unknown alias HTTP `404`, router `RestartCount = 0`.
- **Decision:** **`current`, `promoted`**. Superseded `6b8ee21736` staging files and `17` unreferenced blobs (`354.1 MB`) were removed after promotion while keeping `LIL 2.52 bpw@9d915a3a` and `eidonix 2.42 bpw@0964e5b4` retained for rollback.

## Redactions and provenance

`raw/lil-bvt41-254bpw-7101e159-standard.json` replaces the publisher signing key fingerprint with `<redacted-publisher-key>`, replaces physical GPU UUIDs with `<redacted-gpu-0>` and `<redacted-gpu-1>`, removes `server.container.user`, and normalizes local host/path strings. Exact byte counts and SHA-256 digests are sealed in [artifact-manifest.json](2027-01-02-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-7101e159-flare-v081-evidence/artifact-manifest.json).
