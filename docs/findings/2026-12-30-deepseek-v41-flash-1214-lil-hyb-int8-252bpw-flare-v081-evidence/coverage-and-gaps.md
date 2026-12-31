# Coverage and gaps

- **Covered:** LIL `standard/1` (`11/11`), `C=32` (`0K/64K/128K`), `unique 4K C16` + `shared 32K C12` cold/warm capacity (`observe`), `128K` needle, `112,802`-token long-tools, streaming tools, tool-result continuation, Responses API, vision/OCR, `9/9` `32K` quality, `cache_salt` + `24G` host prefix cache, Codex Remote Compaction V2, DSML `tool_choice`, `thinking_token_budget` enforcement matrix, 4-task coding/agentic eval, and 7-hour production Engram NVMe churn observation.
- **Gaps:**
  - Single `standard/1` run per arm; no multi-run confidence intervals.
  - `--controlled-output-policy strict` rejected 129–139 completion tokens vs exact 128 words; `observe` runs retain complete latency/throughput metrics.
  - Full external Aider Polyglot / SWE-bench jobs were not prepared locally; bounded 4-task coding/review/diff/agentic eval was run directly against `127.0.0.1:39362`.
  - Cosmetic router metadata refresh and automated fleet harness convergence remain pending recovery of an unrelated router custody restart loop observed at `2026-12-31T11:58:43Z`.
