# Coverage and Gaps

1. **Small sample counts & percentile method:**
   - 4K capacity cells ran `n=6` (`C1`), `n=8` (`C2`), `n=12` (`C4`), `n=16` (`C8`), and `n=32` (`C16`).
   - Mixed-context cells ran `n=12` (`Mixed C4`) and `n=16` (`Mixed C8`).
   - Max-context `C1` rungs ran `n=3` at `32K` and `n=2` at `64K–960K`.
   - All `p50` and `p95` metrics use the harness's one-based nearest-rank estimator `ceil(p*n/100)`. Any `p99` fields present inside raw JSON artifacts with `< 100` samples are descriptive maxima only.
2. **Pre- vs post-optimization `524K–960K` staging measurements:**
   - The full 15-run capacity sweep and `context-524k` suite ran with Selene at `--memory 16G --staging 6G`, where `>=524K` exports exceeded the `6G` staging limit and triggered `NoWindows` (`8` refusals, causing `D1` local re-prefill at `6,959–8,015 tok/s`).
   - Post-promotion optimization rebalanced Selene to `--memory 6G --staging 16G` (providing a contiguous `16 GiB` binary-buddy staging block) and added `--embedding-table-workers 4`. Single-stream routed `:8000` verification probes (`n=1` per rung) confirmed `100%` 1P1D KV transfer (`NoWindows = 0`) and `2.04x` / `2.02x` faster TTFT at `524K` (`32.412s`) and `960K` (`69.236s`), without repeating all 15 multi-concurrency cells.
3. **Sampling & reasoning-effort parity:**
   - The capacity sweeps used `--temperature 0.6 --top-p 0.95` and `--max-tokens 4096` for controlled comparison with Inkling 2 Mini. Following promotion and upstream model-card alignment, live `anvil-router` defaults were set to `temperature = 1.0`, `top_p = 0.95` with `supportedReasoningEfforts = ["off", "low", "high", "xhigh"]`.
4. **SWE-bench 5-task scout cap and Aider Go budget exhaustion:**
   - The 5-task offline `SWE-bench_Verified` scout (`high` reasoning) used a `60`-step agent cap (`sphinx-doc__sphinx-9658` hit `LimitsExceeded`; `2/4` graded = `50%`, `2/5` overall).
   - `aider` Go (`alphametics`) scored `0/1` under both `low/0.6` and follow-up `high/1.0` (`16K` response cap), with both follow-up attempts spending all `16,384` completion tokens inside reasoning before emitting visible code.
5. **Engram and GPU compression choices:**
   - `--embedding-table-cache-size 8G` and `--embedding-table-storage ram` were intentionally skipped after live Prometheus telemetry showed the default `4096 MiB` row cache at `<1.5%` occupancy (`~72 µs/gather` readiness wait on `D1`) and `RowCache::new` eagerly zero-touching pages pre-pool.
   - `--lossless-kv-compression gpu` (`GKV1`) was tested in a bounded A/B and reverted after `Prepare model.` reported that this core was exported without embedded GPU codec kernels.
