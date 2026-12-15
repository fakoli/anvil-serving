# Publication summary: DeepSeek V4.1 Flash 1017 FLARE TP2 128 GB Validation, 1M Qualification, and Primary Promotion

<!-- benchmark-publication-summary/v1 -->

This file is derivative publishing copy. The linked dated finding and raw artifacts are authoritative.

## Canonical facts

- **Model identity:** `local-inference-lab/DeepSeek-V4.1-Flash-1017-TrellisMX-2.35bpw-FLARE` (`revision 441d66d52659eba55714d981988161af0327adb8`, `gb202`, signed & verified; `TrellisMX 2.35 bpw`, `MXFP8` dense, `FP8` KV, DSpark `MTP-7`, NVMe disk+`io_uring` Engram)
- **Runtime identity:** `ghcr.io/local-inference-lab/flare@sha256:562819fe86fbd1db4c3c753b754a6e94ff257ed6f81904b3bed542f3a3aeb6d5` (`release-6de4d16-main-20261205`) managed by `Anvil Serving` `3.4.0` (`9d186e420`)
- **Local setup:** `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition`, `96 GiB` each, `300 W` TDP; `128 GB` / `122.7 GiB` host RAM; PCIe Gen5 NVMe)
- **Recipe:** Sanitized configuration in [`configuration-reconstruction.json`](configuration-reconstruction.json); real host paths, container IDs, GPU UUIDs, and credentials remain in private operator storage
- **Measurement path:** Direct loopback validation (`http://127.0.0.1:39390/v1`) across Phase 1 (`C=1`, `1 GiB` row cache) and Phase 2 (`C=16`, `32 GiB` row cache, `4` workers), followed by live routed `http://127.0.0.1:8000/v1` smokes and `Primary Node` / `Companion Node` Pi, Hermes, and OpenClaw acceptance
- **Headline result:** **`keep 128 GB`** (`9.51 GiB` peak cgroup in Phase 1 `139/139` soak; `42.56 GiB` peak cgroup / `47.36 GiB` min `MemAvailable` in Phase 2 `200/200` `C=16` `32 GiB` cache — `+9 GiB` more free host RAM than `Qwen4` `1P1D` + Selene), **`1,035,640` actual tokens verified `8/8`** (`73.85s` cold TTFT, `14,024 tok/s` prefill, `99.9%` Engram hit), **`4×208K` (`832,840` tokens) concurrent `4/4`** in `48.33s` (`17,232 tok/s` agg prefill), **`328.3 tok/s`** `C=1` decode p50 (`192.0 tok/s` non-thinking prose), **`991.6 tok/s`** `4K C16` agg (`32/32`), **`607.0 tok/s`** `Mixed C16` agg (`32/32`), and **`10/10` `eval preflight`**
- **Important caveat:** Capacity sweeps (`4K C2..C16`, `Mixed C4/C8/C16`) ran in `prompt_cache_mode=shared` with small samples (`n=8..32`); `4K C1` under `max_tokens=4096` had `1/6` (`low`) and `2/6` (`default`) reasoning truncations (`performance_eligible=false`); no `aider` or `SWE-bench` suite was run in this window; `--bypass-performance-check` was used on unmodified host PCIe settings
- **Decision:** User-authorized `current`, `promoted` primary (`llm.primary`, `llm.auxiliary`, `vision.general`, `vision.ocr`) on `Primary Node` (`route_revision = 4`, `RestartCount = 0`); [`Qwen4-35B-A3B-FLARE`](../../benchmarks/models/qwen4-35b-a3b.md) `1P1D` retained as rollback
- **Canonical evidence:** `https://anvilserving.com/findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark/`
- **Artifact set:** [`artifact-manifest.json`](artifact-manifest.json) and [`README.md`](README.md)

## X / short post

```text
DeepSeek V4.1 Flash 1017 FLARE TP2 on 2x RTX PRO 6000 + 128 GB RAM: 1.04M ctx 8/8 (14K tok/s prefill), 4x208K concurrent, 991.6 tok/s C16, 47.4 GiB free: https://anvilserving.com/findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark/
```

## Reddit

- **Title:** `DeepSeek V4.1 Flash 1017 (TrellisMX 2.35bpw FLARE TP2) on 128 GB RAM + 2x RTX PRO 6000: 1.04M context, 991 tok/s C16`
- **Post:**

```markdown
We validated, qualified, and promoted `local-inference-lab/DeepSeek-V4.1-Flash-1017-TrellisMX-2.35bpw-FLARE` (`TP=2`, NVMe `O_DIRECT+io_uring` Engram) on `Primary Node` (`2x RTX PRO 6000 Blackwell Max-Q`, **128 GB** host RAM — no RAM upgrade required).

Headline measurements (`C=16`, `32 GiB` Engram row cache, `5.72 GiB` resident scales, `4` disk workers, `prefix_cache_memory=0`, `6.63M` GPU KV tokens):
- **128 GB RAM margin:** Peak cgroup `42.56 GiB` (`56 GiB` cap, `0` swap), min host `MemAvailable` `47.36 GiB` (`+35.36 GiB` above 12 GiB reserve, `0` swap-outs, `0.0%` memory PSI, `0` OOMs) — freeing `+9 GiB` more host RAM than our previous Qwen4 1P1D + Selene stack.
- **Full 1M context & concurrency:** `8/8` unique-prefix cold needle retrieval from `54.6K` to **`1,035,640` actual tokens** (`73.85 s` TTFT, `14,024 tok/s` cold prefill, `99.9%` Engram row-cache hit), plus **`4×208K` (`832,840` tokens)** simultaneous concurrent retrieval (`4/4` in `48.33 s`, `17,232 tok/s` agg cold prefill).
- **Throughput & preflight:** `10/10` `eval preflight` (`20/20` tools, `108K` long-tools, image, OCR), `328.3 tok/s` `C=1` decode p50 (`192.0 tok/s` non-thinking prose), `991.6 tok/s` `4K C16` agg (`32/32`), and `607.0 tok/s` `Mixed C16` agg (`32/32`, shared-cache sweeps).
- **Honest caveats:** `4K C1..C16`/`Mixed` capacity sweeps ran in `shared` cache mode (`n=8..32`); `4K C1` under `max_tokens=4096` truncated `1/6` (`low`) and `2/6` (`default`) inside `<think>` (production uses `65,536` max output); no `aider`/`SWE-bench` run in this window; `--bypass-performance-check` used on unmodified host PCIe settings.

Full dossier, charts, friction log, and sanitized artifacts: https://anvilserving.com/findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark/
```

## Screenshot alt text

Four-panel SVG benchmark chart for DeepSeek V4.1 Flash 1017 FLARE TP2 on dual RTX PRO 6000 Blackwell Max-Q GPUs showing 4K C2–C16 decode tok/s p50 (`209.7` to `77.0 tok/s`), 4K C2–C16 aggregate output throughput (`377.5` to `991.6 tok/s`), 4K and Mixed C4/C8/C16 p95 ITL (`5.45` to `22.75 ms`), and Mixed C4/C8/C16 aggregate output throughput (`379.4` to `607.0 tok/s`) under shared-cache sweeps (`max_tokens=4096`, `reasoning_effort=low`).

## Claim ledger

| Public claim | Conditions | Evidence |
|---|---|---|
| `keep 128 GB`: Phase 1 `139/139` (`9.51 GiB` peak cgroup, `78.12 GiB` min `MemAvailable`); Phase 2 `200/200` (`42.56 GiB` peak cgroup, `47.36 GiB` min `MemAvailable`) | `0` swap-outs, `0.0%` memory PSI, `0` OOMs, `12 GiB` host reserve | [`2026-12-05 finding`](../2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark.md); [`raw/benchmark-results.json`](raw/benchmark-results.json) |
| `1,035,640` actual prompt tokens verified `8/8` (`73.85 s` cold TTFT, `14,024 tok/s` prefill, `99.9%` Engram hit) and `4×208K` (`832,840` tok) `4/4` in `48.33 s` | Unique unseen prefixes (`cached_tokens=1`), `enable_thinking=false`, `temp=0.6`, `32 GiB` row cache, `4` disk workers | [`raw/context-ladder-64k-to-1m.json`](raw/context-ladder-64k-to-1m.json); [`raw/concurrent-4x208k.json`](raw/concurrent-4x208k.json) |
| `4K C16` reached `991.6 tok/s` agg (`32/32`) and `Mixed C16` reached `607.0 tok/s` agg (`32/32`); `C1` `low` decode p50 `328.3 tok/s` (`5/6`, `performance_eligible=false`) and non-thinking prose median `192.0 tok/s` | `prompt_cache_mode=shared`, `max_tokens=4096`, `response_words=80`, `temp=0.6`, `n=6..32`; prose `n=3` | [`raw/cap4096-low-rw80-c16-4k.json`](raw/cap4096-low-rw80-c16-4k.json); [`raw/cap4096-low-rw80-mixed-c16.json`](raw/cap4096-low-rw80-mixed-c16.json); [`raw/cap4096-low-rw80-c1-4k.json`](raw/cap4096-low-rw80-c1-4k.json); [`raw/c1-32g-decode.json`](raw/c1-32g-decode.json) |
| `10/10` `eval preflight` passed including `20/20` tools, `108K` `long-tools`, `image`, and `ocr`; `2/2` Hindsight JSON/schema and `2/2` synthetic PNG vision passed | Direct loopback `:39390` preflight + contract probes (`--long-tool-ctx 115000` for `long-tools`) | [`raw/preflight-core.json`](raw/preflight-core.json); [`raw/preflight-longtools-115k.json`](raw/preflight-longtools-115k.json); [`raw/preflight-longtools-vision.json`](raw/preflight-longtools-vision.json); [`raw/contract-probes.json`](raw/contract-probes.json) |
