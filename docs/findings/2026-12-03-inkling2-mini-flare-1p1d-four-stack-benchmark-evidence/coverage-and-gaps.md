# Coverage and Gaps

1. **Small sample counts & percentile method:**
   - 4K capacity cells ran `n=6` (`C1`), `n=8` (`C2`), `n=12` (`C4`), `n=16` (`C8`), and `n=32` (`C16`).
   - Mixed-context cells ran `n=8` (`C2`), `n=12` (`C4`), and `n=16` (`C8`).
   - Max-context `C1` rungs ran `n=3` at `32K` and `n=2` at `131K–960K`.
   - All `p50` and `p95` metrics use the harness's one-based nearest-rank estimator `ceil(p*n/100)`. Any `p99` fields present inside raw JSON artifacts with `< 100` samples are descriptive maxima only.
2. **Thinking-budget & `max_tokens` differences:**
   - T1 (GLM-5.3) and T2 (`nothink` capacity mode) used `--max-tokens 1024`. Under default thinking on T2 at `--max-tokens 1024`, reasoning tokens consumed the full budget (`0/6..0/12`, `1/16`), so T2 4K/Mixed/ladder capacity sweeps ran in `nothink` mode.
   - T3 and T4 (Inkling 2 Mini) consumed ~300–1,300+ reasoning tokens before emitting visible output (`completion_tokens p50 = 1,021–1,829` on `4K` and `Mixed` runs; `131K–960K` `C1` runs span `500–1,499`), so T3/T4 capacity runs used `--max-tokens 4096`.
3. **Canary misses at `C8/C16` on T3/T4:**
   - T3 `C8` completed `14/16`, T4 `C1` completed `5/6`, T4 `C8` completed `15/16`, T4 `C16` completed `30/32`, and T4 `Mixed C8` completed `15/16`. Every miss was a canary truncation (`finish_reasons=["length"]` at `4,096` tokens) or `> 8,192`-character capture overflow rather than an engine crash or KV exhaustion. The capacity harness leaves aggregate output throughput uncomputed (`null`) when `completed != requests`.
4. **SWE-bench 5-task scout cap:**
   - The 5-task offline `SWE-bench_Verified` scout used a `60`-step agent cap (`LimitsExceeded`). Four T3 tasks and two each on T2/T4 hit the 60-step cap before final submission; resolve rates are reported explicitly both as `resolved / graded` and `resolved / attempted` (`5`).
5. **Hardware non-extrapolation:**
   - T2 ran on `Secondary Node` (`1x RTX 5090` 32 GiB), whereas T1, T3, and T4 ran on `Primary Node` (`2x RTX PRO 6000` 96 GiB each). Do not extrapolate RTX 5090 numbers onto RTX PRO 6000 or vice versa.
6. **Host RAM accounting & post-promotion hardening:**
   - Phase 2 `1P1D` consumed `46.90 GiB` combined host RAM vs `6.74 GiB` for `2x TP1`. After promotion, commit `736ed84` (`pool_only()`) reduced live combined host RSS from `46.02 GiB` (`28 GiB` host available) to `41.77 GiB` (`37 GiB` host available) and added duplicate `X-Flare-Prefill-Only` HTTP `400` validation.
7. **Individual software-run traces:**
   - Raw 51-file capacity JSONs are retained in full; aggregated software suite metrics (`context`, `context-524k`, `aider`, `swe`) and Selene counter totals are summarized in `raw/benchmark-results.json`, while large multi-megabyte raw agent transcripts remain in private operator records.
