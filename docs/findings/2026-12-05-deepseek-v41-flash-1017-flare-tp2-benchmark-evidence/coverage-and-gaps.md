# Coverage and Gaps — 2026-12-05 DeepSeek V4.1 Flash 1017 FLARE TP2

## Covered in retained evidence

1. **128 GB host-RAM feasibility & 12-minute soak (Phase 1, `C=1`, `1 GiB` row cache):** `139/139` requests (`1,500,312` prefill tokens, `11,554` generated tokens), `9.51 GiB` peak cgroup, `78.12 GiB` min `MemAvailable` (`+66.12 GiB` above 12 GiB reserve), `0` swap-outs, `0.0%` memory PSI, `0` OOMs, `89.9%` Engram row-cache hit rate, verified rollback.
2. **Pre-promotion qualification (Phase 2, `C=16`, `32 GiB` row cache, `4` workers):**
   - `anvil-serving eval preflight`: `10/10` (`smoke`, `json`, `needle`, `tools` `20/20`, `streaming-tools`, `tool-result`, `responses`, `long-tools` at `108,112` measured tokens, `image`, `ocr`).
   - Client contract matrix: `reasoning_effort` (`none/minimal/low/medium/high/xhigh/max` HTTP `200`, `off` HTTP `400`), temperatures (`0.0/0.6/1.0`), Hindsight `json_object` + `json_schema` (`2/2`), synthetic PNG vision (`2/2`).
   - Unique-prefix cold needle ladder: `8/8` (`100%`) from `54,616` to `1,035,640` actual prompt tokens (`14,024–18,109 tok/s` cold prefill, `99.9%` Engram hit rate at `1.04M`).
   - Simultaneous concurrent long-context stress: `4×208K` (`832,840` active unique tokens in flight), `4/4` in `48.33 s` wall (`17,232 tok/s` aggregate cold prefill).
   - Native capacity sweeps (`prompt_cache_mode=shared`, `max_tokens=4096`, `response_words=80`, `temp=0.6`): `4K C2..C16` (`8/8`, `12/12`, `16/16`, `32/32`) and `Mixed C4/C8/C16` (`12/12`, `16/16`, `32/32`) all `performance_eligible=true`, plus honest retention of `4K C1` (`4/6` default / `5/6` `low`, `performance_eligible=false` due to reasoning exhausting `max_tokens=4096`).
   - Separate `C=1` non-thinking (`reasoning_effort="none"`) prose decode probes (`185.2–200.5 tok/s`, median `192.0 tok/s`).
3. **Human-authorized primary promotion:** Hot router cutover (`route_revision=4`, `RestartCount=0`), active Prometheus monitoring (`metrics_contract=flare`), routed `:8000` text/>8KB/vision/tools/404 and Hindsight health smokes, `Primary Node` and `Companion Node` Pi/Hermes/OpenClaw convergence, and verified `Qwen4-35B-A3B-FLARE` `1P1D` rollback retention.

## Explicit gaps and limits

- **No `aider` Polyglot or `SWE-bench_Verified` run in this campaign:** Coding quality beyond `eval preflight` (`smoke`, `json`, `tools` `20/20`, `long-tools` `108K`, `tool-result`) and Hindsight structured extraction was not run on DeepSeek V4.1 Flash in this window and is not claimed.
- **Shared-cache capacity cells vs unique-cache sweeps:** The Phase 2 `eval benchmark capacity` sweeps (`4K C2..C16`, `Mixed C4/C8/C16`) ran with `prompt_cache_mode=shared`; cold unique-prefix prefill speed is established separately by the `64K–1.04M` needle ladder (`14,024–18,109 tok/s`) and `4×208K` concurrent test (`17,232 tok/s` aggregate).
- **Small sample counts (`n=6..32`):** Nearest-rank `p50`/`p95` values are descriptive for `n<100`, not stable SLA `p99` tails.
- **Candidate B (`diffbot` EXL3 3 bpw vLLM SSD Engram):** Explicitly not fetched or benchmarked because Candidate A passed all 128 GB and pre-promotion gates cleanly.
- **Secondary Node (`llm.secondary`):** Offline during promotion (user workstation in use); untouched and not re-tested here.
- **PCIe host tuning (`--bypass-performance-check`):** Host driver/BIOS settings (`EnablePCIERelaxedOrderingMode`, Resizable BAR, P2P `RegistryDwords`) were intentionally left unmodified; enabling them remains an optional future optimization.
