# DeepSeek V4.1 Flash 1017 FLARE TP2 128 GB Validation, 1M Context Qualification, and Primary Promotion

> **December 15 update** — [Flash 1214 replaced 1017](2026-12-15-deepseek-v41-flash-1214.md) on the 256 GB configuration. This report preserves the original 128 GB results.

- **Date:** 2026-12-05
- **Promoted primary target:** `local-inference-lab/DeepSeek-V4.1-Flash-1017-TrellisMX-2.35bpw-FLARE` (`revision 441d66d52659eba55714d981988161af0327adb8`, `gb202`, `TP=2`, `1,048,576` tokens context, `65,536` max output tokens, `C16` native concurrency, NVMe `O_DIRECT+io_uring` Engram `32 GiB` row cache + `4` workers)
- **Measured hardware:** `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition`, `96 GiB` / `97,887 MiB` each, `300 W` TDP; `128 GB` / `122.70 GiB` OS-usable system RAM; PCIe Gen5 NVMe)
- **Evidence bundle:** [`2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/README.md`](2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/README.md) ([`artifact-manifest.json`](2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/artifact-manifest.json), [`summary.json`](2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/summary.json))

<!-- benchmark-result-card/v1 -->
## Result card

> On dual RTX PRO 6000 Blackwell Max-Q GPUs with **128 GB system RAM** (`Primary Node`), `local-inference-lab/DeepSeek-V4.1-Flash-1017-TrellisMX-2.35bpw-FLARE` (`TP=2`, NVMe disk+`io_uring` Engram) proved **`keep 128 GB`** (`139/139` Phase 1 soak at `9.51 GiB` peak cgroup / `78.12 GiB` min `MemAvailable`; `200/200` Phase 2 `C=16` `32 GiB` row cache at `42.56 GiB` peak cgroup / `47.36 GiB` min `MemAvailable` — `+9 GiB` more free RAM than `Qwen4` `1P1D` + Selene). It passed `10/10` `eval preflight`, `8/8` unique-prefix needle retrieval through **`1,035,640` actual prompt tokens** (`73.85s` cold TTFT, `14,024 tok/s` prefill, `99.9%` Engram hit), `4/4` concurrent **`4×208K`** (`832,840` tokens in `48.33s`), `328.3 tok/s` `C=1` decode p50, **`991.6 tok/s`** `4K C16` agg, and **`607.0 tok/s`** `Mixed C16` agg. Promoted to `current` primary on `llm.primary`, `llm.auxiliary`, `vision.general`, and `vision.ocr`.

| Setup | Qualified value |
|---|---|
| Model | `local-inference-lab/DeepSeek-V4.1-Flash-1017-TrellisMX-2.35bpw-FLARE` (`revision 441d66d5`, `gb202`, signed & verified; `TrellisMX 2.35 bpw` + `MXFP8` dense, `FP8` KV, DSpark `MTP-7`, NVMe disk+`io_uring` Engram) |
| Hardware | `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition`, `96 GiB` each; `128 GB` / `122.7 GiB` host RAM; PCIe Gen5 NVMe) |
| Runtime | `ghcr.io/local-inference-lab/flare@sha256:562819fe86fbd1db4c3c753b754a6e94ff257ed6f81904b3bed542f3a3aeb6d5` (`release-6de4d16-main-20261205`) managed by `Anvil Serving` `3.4.0` (`9d186e420`) |
| Recipe | [`configuration-reconstruction.json`](2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/configuration-reconstruction.json) (`--gpus 0,1`, `--max-concurrency 16`, `--embedding-table-storage disk`, `--embedding-table-cache-size 32G`, `--embedding-table-resident-scales`, `--embedding-table-workers 4`, `--prefix-cache-memory 0`, `56 GiB` cgroup cap / `0` swap, `seccomp=unconfined`) |
| Measurement path | Direct loopback `http://127.0.0.1:39390/v1` (Phase 1 `C=1`/`1G` + Phase 2 `C=16`/`32G`), followed by live routed `http://127.0.0.1:8000/v1` smokes and `Primary Node` / `Companion Node` Pi, Hermes, and OpenClaw acceptance |
| Contract | Promoted `llm.primary` (`llm.auxiliary`, `vision.general`, `vision.ocr`): `1,048,576` context, `65,536` max out, `6,626,304` KV tokens, `["text", "image"]` (`images_per_request=8`), `["minimal", "low", "medium", "high", "xhigh", "max"]` (direct API also accepts `"none"`), `temp=0.6`, `top_p=0.95`, `C16` |
| Evidence | `functional`, `capacity`, `quality`, `routed-client-acceptance`; Phase 1 `139/139` soak, `10/10` preflight, `8/8` `64K–1.04M` ladder, `4/4` `4×208K`, 9 capacity JSONs (`n=6..32`), contract/vision/Hindsight probes, live smokes |
| Decision | User-authorized `current`, `promoted` (`DeepSeek-V4.1-Flash-1017` `TP=2`); [`Qwen4-35B-A3B-FLARE`](../benchmarks/models/qwen4-35b-a3b.md) `1P1D` retained as rollback |

| Headline measurement | Local result | Conditions |
|---|---|---|
| 128 GB RAM feasibility (`keep 128 GB`) | Phase 1: `9.51 GiB` cgroup / `78.12 GiB` min avail; Phase 2: `42.56 GiB` cgroup / `47.36 GiB` min avail | `0` swap-outs, `0.0%` memory PSI, `0` OOMs across `339` server requests (`12 GiB` reserve) |
| Max context & `4×208K` concurrent | `1,035,640` actual tok `8/8` (`73.85s` TTFT, `14,024 tok/s`, `99.9%` hit); `4×208K` (`832,840` tok) `4/4` in `48.33s` (`17,232 tok/s` agg) | Unique unseen prefixes (`cached_tokens=1`), `enable_thinking=false`, `temp=0.6`, `32 GiB` row cache + `4` disk workers |
| `4K` & `Mixed` concurrency (`C1..C16`) | `328.3 tok/s` `C1` dec p50 (`192.0 tok/s` non-thinking prose); `991.6 tok/s` `4K C16` agg (`32/32`); `607.0 tok/s` `Mixed C16` agg (`32/32`) | Shared-cache sweeps (`max_tokens=4096`, `response_words=80`, `low`, `temp=0.6`, `n=8..32`); `C1` had `1/6` (`low`) & `2/6` (`default`) 4096-cap truncations |
| Preflight, vision, & Hindsight | `10/10` `eval preflight` (`20/20` tools, `108K` `long-tools`, `image`, `ocr`), `2/2` Hindsight JSON/schema, `4/4` vision | Upstream rejects `reasoning_effort="off"` (HTTP `400`); accepts `none/minimal/low/medium/high/xhigh/max` |

**Why it matters:** NVMe-backed `O_DIRECT+io_uring` Engram with resident RAM scales (`5.72 GiB`) and a `32 GiB` row cache lets a full `1M`-context frontier-class DeepSeek MoE run natively at `C=16` on a **128 GB RAM** workstation with `47.4 GiB` host RAM to spare (`+9 GiB` more free RAM than `Qwen4` `1P1D` + Selene), eliminating Selene shared-memory staging while hitting `991.6 tok/s` at `4K C16`, `607.0 tok/s` at `Mixed C16`, and `14,024 tok/s` cold prefill at `1.04M` tokens.

**Important caveat:** Phase 2 `eval benchmark capacity` sweeps (`4K C2..C16`, `Mixed C4/C8/C16`) ran in `prompt_cache_mode=shared` with small samples (`n=8..32`); `4K C1` under `max_tokens=4096` truncated `2/6` (`default`) and `1/6` (`low`) requests inside `<think>` (`performance_eligible=false`; production uses `max_output_tokens=65,536`); no `aider` Polyglot or `SWE-bench_Verified` coding suite was run in this window; and `--bypass-performance-check` was required on unmodified host PCIe settings (`EnablePCIERelaxedOrderingMode=0`, Resizable BAR off).

Artifact manifest: [`artifact-manifest.json`](2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/artifact-manifest.json) · Evidence index: [`README.md`](2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/README.md) · Publication summary: [`publication-summary.md`](2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/publication-summary.md)

![DeepSeek V4.1 Flash 1017 FLARE TP2 Capacity and Saturation Matrix](2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/graphs/dsv41-tp2-capacity-matrix.svg)

## Executive summary

This campaign answered two operator questions on `Primary Node` (`2x RTX PRO 6000 Blackwell Max-Q`, `128 GB` system RAM): (1) whether `local-inference-lab/DeepSeek-V4.1-Flash-1017-TrellisMX-2.35bpw-FLARE` (`TP=2`, NVMe Engram) fits comfortably without a RAM upgrade, and (2) what maximum context window, concurrency, and throughput it sustains prior to human-gated promotion.

- **Phase 1 (`128 GB` validation, `C=1`, `1 GiB` row cache, `1` worker):** Delivered verdict **`keep 128 GB`**. Across `139/139` requests (`1,500,312` prefill tokens, `11,554` generated tokens, including a 12-minute alternating soak of `8.2K`, `32.8K`, tool calling, and sustained decode), container cgroup peaked at **`9.51 GiB`**, host `MemAvailable` never dropped below **`78.12 GiB`** (`+66.12 GiB` above the `12 GiB` reserve), swap-outs stayed `0`, memory PSI stayed `0.0%`, and rollback to `Qwen4` `1P1D` passed with routed provenance proof.
- **Phase 2 (Pre-promotion qualification, `C=16`, `32 GiB` row cache, `4` workers):** Delivered verdict **`GO`**. Across `200/200` server requests (`0` server failures, `0` OOMs, `0` swap-outs, peak cgroup `42.56 GiB`, min host `MemAvailable` `47.36 GiB`), the `32 GiB` row cache + `4` `io_uring` workers pushed cumulative Engram hit rate to **`97.9%`** (`0.29 ms/gather` GPU wait, `33.6%` cache fill), verified **`1,035,640` actual prompt tokens (`8/8`)** and **`4×208K` concurrent (`4/4`)**, passed **`10/10` `eval preflight`**, and hit **`991.6 tok/s`** at `4K C16` and **`607.0 tok/s`** at `Mixed C16`.
- **Phase 3 (Human-authorized promotion):** Promoted cleanly onto `127.0.0.1:39362` via zero-restart `anvil-router` hot cutover (`route_revision = 4`, `RestartCount = 0`), active Prometheus registration (`metrics_contract = "flare"`), live `:8000` smokes, and verified `Primary Node` / `Companion Node` Pi, Hermes, and OpenClaw convergence while retaining `Qwen4-35B-A3B-FLARE` `1P1D` for rollback.

## Phase 1: 128 GB host-RAM validation & 12-minute soak (`C=1`, `1 GiB` row cache)

| Phase / Workload (`C=1`, `1 GiB` cache) | Correctness | Cold TTFT (p50) | Decode (post-TTFT) | Min Host `MemAvailable` | Peak Cgroup / Swap-out / PSI |
| --- | :---: | ---: | ---: | ---: | --- |
| Post-unload 60s baseline (`n=32`) | — | — | — | `88.39 GiB` | `/dev/shm` Selene `22 GiB` freed |
| Startup v2 (`--bypass-performance-check`, `27s`) | **PASS** | — | — | `78.50 GiB` | `174.3 GiB` VRAM, `6.93M` KV tok |
| Ladder: `8.2K` / `17.6K` / `32.8K` / `70.2K` retrieval | **`12/12`** | `0.55s` / `1.06s` / `1.85s` / `3.83s` | `216–376 tok/s` | `78.75 GiB` | `so=0`, PSI `0.0%`, OOM `0` |
| Ladder: Sanity, Tool (`lookup_metric`), Vision (`64×64`), Thinking | **`6/6`** | `0.06s` / `0.26s` / `0.09s` / `0.07s` | `216.3–377.6 tok/s` | `78.69 GiB` | `so=0`, PSI `0.0%`, OOM `0` |
| 12-min Soak: `8.2K` / `32.8K` / Tool / `275`-tok Decode (`30` each) | **`120/120`** | `0.539s` / `1.833s` / `0.231s` / `0.043s` | **`186.7 tok/s` p50** (`275` tok) | **`78.12 GiB`** | **`9.51 GiB` peak**, `so=0`, PSI `0.0%` |

Cumulative Phase 1 Engram telemetry: `89.9%` row-cache hit rate (`15.28M` hits / `1.71M` misses), `6.49M` direct-I/O NVMe reads (`24.76 GiB`), `0.49 ms/gather` GPU readiness wait, `0` prefetch errors. Candidate B (`diffbot` EXL3 3 bpw vLLM SSD Engram) was not fetched or run because Candidate A passed with `+66.12 GiB` of host-RAM headroom above the `12 GiB` reserve.

## Phase 2: Preflight, client contracts, & 1M context ladder (`C=16`, `32 GiB` row cache, `4` workers)

### `anvil-serving eval preflight` (`10/10`) & client contract probes
- **Core + extended preflight (`10/10` PASS):** `smoke` (`0.7s`, `finish=stop`), `json` (`['language', 'ok']`), `needle` (`~131K`, `5.9s`, `ZEBRA-42917-QUARTZ`), `tools` (`20/20 clean`, `5.1s`), `streaming-tools` (`0.3s`, `13` SSE events), `tool-result` (`0.4s`), `responses` (`0.1s`, `READY`), `long-tools` (`5.5s`, `measured_prompt=108,112` at `--long-tool-ctx 115000`; initial `102.4K` run produced a valid tool call in `4.9s` at `96,302` tokens due to DeepSeek's tighter tokenizer), `image` (`5.0s`), and `ocr` (`1.3s`).
- **`reasoning_effort` & API contracts:** Upstream accepts `none` (`0` reasoning tokens), `minimal`, `low`, `medium`, `high`, `xhigh`, `max` (and integers `1..100`) and rejects `"off"` with HTTP `400` (`invalid_request_error`). Temperatures `0.0 / 0.6 / 1.0` (`3/3`), Hindsight `json_object` + strict `json_schema` (`2/2`), and synthetic `64×64` Blue / `256×256` Green PNGs (`2/2`) all passed HTTP `200`.

### Unique-prefix cold needle ladder (`54.6K` to `1,035.6K`) & simultaneous `4×208K`

All prompts used unique unseen prefixes (`cached_tokens = 1`, `enable_thinking = false`, `temperature = 0.6`, `top_p = 0.95`, `seed = 42`):

| Target | Actual Prompt Tokens | Pass | Cold TTFT | Cold Prefill Speed | Decode Speed | Engram Row-Cache Hit |
| --- | ---: | :---: | ---: | ---: | ---: | ---: |
| `64K` | `54,616` | **PASS** | `3.06 s` | `17,820 tok/s` | `228.0 tok/s` | `90.8%` |
| `128K` | `109,170` | **PASS** | `6.03 s` | `18,109 tok/s` | `232.0 tok/s` | `98.0%` |
| `256K` | `218,250` | **PASS** | `12.53 s` | `17,425 tok/s` | `289.2 tok/s` | `99.1%` |
| `512K` | `436,375` | **PASS** | `26.86 s` | `16,245 tok/s` | `275.9 tok/s` | `99.6%` |
| `768K` | `654,247` | **PASS** | `42.97 s` | `15,227 tok/s` | `329.5 tok/s` | `99.8%` |
| `960K` | `798,570` | **PASS** | `54.61 s` | `14,622 tok/s` | `210.7 tok/s` | `99.8%` |
| `1.0M` | `861,448` | **PASS** | `59.77 s` | `14,413 tok/s` | `214.4 tok/s` | `99.9%` |
| **`1.04M` (Ceiling)** | **`1,035,640`** | **PASS** | **`73.85 s`** | **`14,024 tok/s`** | **`293.1 tok/s`** | **`99.9%`** |
| **Concurrent `4 × 208K`** | **`832,840` total** (`208K × 4`) | **`4/4`** | `47.2–48.2 s` (`48.33 s` wall) | **`17,232 tok/s` agg** | `153.7–353.0 tok/s` | — |

## Phase 2: Fixed `4K` and `Mixed` concurrency (`shared` cache mode, `max_tokens=4096`, `response_words=80`, `temp=0.6`)

| Sweep (`reqs/conc`, effort) | Completed | Perf Eligible | Wall (s) | TTFO p50 (ms) | TTFT p50 / p95 (s) | Decode p50 (tok/s) | ITL p50 / p95 (ms) | Agg Output (tok/s) | Qwen4 1P1D Agg / Dec p50 |
| --- | :---: | :---: | ---: | ---: | --- | ---: | --- | ---: | --- |
| `4K C1` (`6/1`, default high) | `4/6` *(2 cap-4096)* | `false` | `61.45` | `225.9` | `7.29 / 11.95` | `291.6` | `3.39 / 3.43` | *withheld* | `270.4 / 326.1` |
| `4K C1` (`6/1`, `low`) | `5/6` *(1 cap-4096)* | `false` | `36.12` | `225.2` | `4.13 / 6.27` | **`328.3`** | `3.05 / 3.40` | *withheld* | `270.4 / 326.1` |
| `4K C2` (`8/2`, `low`) | **`8/8`** | `true` | `29.71` | `32.1` | `5.35 / 12.96` | `209.7` | `4.76 / 5.45` | `377.5` | `444.5 / 297.2` |
| `4K C4` (`12/4`, `low`) | **`12/12`** | `true` | `31.45` | `44.2` | `8.54 / 14.85` | `137.7` | `6.94 / 7.91` | `527.3` | `588.2 / 263.7` |
| `4K C8` (`16/8`, `low`) | **`16/16`** | `true` | `29.73` | `19.5` | `11.45 / 27.82` | `109.0` | `9.14 / 10.44` | **`789.7`** | `786.9 / 249.7` |
| `4K C16` (`32/16`, `low`) | **`32/32`** | `true` | `59.39` | `25.1` | `21.35 / 42.64` | `77.0` | `12.78 / 16.18` | **`991.6`** | `867.1 / 246.9` |
| `Mixed C4` (`12/4`, `low`) | **`12/12`** | `true` | `71.65` | `4,137.5` | `19.10 / 35.37` | `135.3` | `7.32 / 9.21` | **`379.4`** | `157.0 / 303.5` |
| `Mixed C8` (`16/8`, `low`) | **`16/16`** | `true` | `39.49` | `68.5` | `15.02 / 32.31` | `105.7` | `9.37 / 12.09` | **`599.3`** | `131.5 / 303.0` |
| `Mixed C16` (`32/16`, `low`) | **`32/32`** | `true` | `81.65` | `68.6` | `30.63 / 60.52` | `61.4` | `16.20 / 22.75` | **`607.0`** | *N/A* |

Separate `C=1` non-thinking (`reasoning_effort="none"`, `32 GiB` cache) prose decode probes (`n=3`, `260–297` tokens, `45–49 ms` TTFT) measured **`185.2–200.5 tok/s`** (median **`192.0 tok/s`**; [`raw/c1-32g-decode.json`](2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/raw/c1-32g-decode.json)). Note that the Phase 2 `eval benchmark capacity` runs used `prompt_cache_mode=shared` (explaining `19.5–68.6 ms` TTFO on cached turns), whereas `Qwen4` `1P1D`'s 2026-12-04 sweep used `unique` prompts over Selene; cold unique-prefix prefill speed for DeepSeek TP2 is independently established on the `54.6K–1.04M` ladder (`14,024–18,109 tok/s`).

## Promotion, client convergence, and rollback retention

Following explicit user authorization (`2026-12-05`), `dsv41-flash-1017-tp2-primary` (`--restart unless-stopped`, `56 GiB` cgroup cap / `0` swap) replaced `Qwen4-35B-A3B-FLARE` `1P1D` on `127.0.0.1:39362`, `anvil-router` hot-applied `route_revision = 4` (`RestartCount = 0`, `supportedReasoningEfforts = ["minimal", "low", "medium", "high", "xhigh", "max"]`, `extra_body_defaults = { temperature = 0.6, top_p = 0.95 }`), Prometheus monitoring registered `active` (`metrics_contract = "flare"`), and routed `:8000` smokes passed (`llm.primary` short `0.23s` `READY`, `>8 KB` body `0.44s` `READY`, `vision.general` `0.69s` `Red`, `llm.primary` tool call `0.48s` `get_weather`, unknown alias HTTP `404`, Hindsight `healthy`). `Primary Node` (`anvil-serving harness sync clients`, repeat dry-run `changed = []`) and `Companion Node` Pi, Hermes, and OpenClaw configs were backed up, converged, and verified with live one-shot smokes (`READY`), and the voice host was verified voice-only. [`Qwen4-35B-A3B-FLARE`](../benchmarks/models/qwen4-35b-a3b.md) `1P1D` weights, P0/D1 recipes, stopped Selene container, and cutover config remain retained for rollback.
