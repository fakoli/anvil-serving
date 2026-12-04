# Friction Log

1. **Thinking token starvation at `--max-tokens 1024`:**
   - Secondary Node (`T2` default thinking) exhausted all `1,024` output tokens in reasoning on `4K C1..C8` (`0/6..0/12`, `1/16`), requiring `--thinking-mode disabled` (`nothink`) for bounded fixed-word capacity sweeps (`0.30s` TTFO at `C1`).
   - Inkling 2 Mini (`T3` and `T4`) consumed `~300–1,300+` reasoning tokens before visible text (`completion_tokens p50 = 1,021–1,829` across the `14` `4K` and `Mixed` runs; `131K–960K` `C1` runs span `500–1,499`), truncating `33–75%` of `--max-tokens 1024` probes before visible answers. Raising capacity `--max-tokens 4096` resolved this across `C1..C16` and `32K–960K`.
2. **Occasional canary length / capture misses at `4,096` tokens (`C8/C16`):**
   - Five cells (`T3 4K C8` `14/16`, `T4 4K C1` `5/6`, `T4 C8` `15/16`, `T4 C16` `30/32`, and `T4 Mixed C8` `15/16`) stopped 1–2 samples due to `finish_reasons=["length"]` at `4,096` tokens (`stream completed without visible content` with `0` visible chars on `T4 4K C1`) or `> 8,192`-character capture truncation (`visible_content_truncated: true` on `T3 C8`), leaving harness aggregate throughput `null` for those five cells without engine faults.
3. **Secondary Node `282,112`-token KV exhaustion under `Mixed C4/C8`:**
   - While fixed `4K` sweeps on Secondary Node scaled cleanly to `C16` (`32/32`), concurrent long mixed prompts caused `Mixed C4` (`6/12`) and `Mixed C8` (`12/16`) to fail with `upstream sent an SSE error` (`Mixed C2` passed `8/8` at `13.1 tok/s` decode p50). Router `max_concurrency` on `llm.secondary` was capped at `2` alongside promotion.
4. **Pi `chatTemplateKwargs` rejection (`HTTP 400`) on FLARE:**
   - Incumbent GLM-5.3 client config passed `preserve_thinking` in `chatTemplateKwargs`, which Flare rejected with `HTTP 400` (`unsupported TMLv0 prompt option`). Promotion updated Pi `models.json` to OpenAI `supportedReasoningEfforts` (`["low", "medium", "high", "xhigh"]`) on `llm.primary`, `vision.general`, and `vision.ocr`.
5. **Post-promotion `pool_only()` memory hardening & duplicate header validation:**
   - Initial `1P1D` promotion held `46.02 GiB` combined RSS (`selene 22.06 + p0 13.73 + d1 10.23 GiB`, `28 GiB` host RAM free). Implementing `pool_only()` capture bounding and duplicate `X-Flare-Prefill-Only` HTTP `400` validation in fork commit `736ed84` lowered combined RSS to `41.77 GiB` (`selene 22.06 + p0 12.14 + d1 7.569 GiB`, `37 GiB` free).
6. **60-step agent budget on 5-task `SWE-bench_Verified` scout:**
   - Verbose reasoning steps pushed 4/5 T3 tasks and 2/5 each on T2/T4 to the 60-step `LimitsExceeded` cap (`T3` `1/1` graded, `T4` `3/3` graded, `T2` `2/3` graded, `T1` `3/5` graded).
