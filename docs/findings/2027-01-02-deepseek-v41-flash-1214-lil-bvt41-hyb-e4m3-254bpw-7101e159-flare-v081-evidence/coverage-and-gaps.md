# Coverage and gaps

- Covered: `2×` core preflight (`smoke`, `json`, `128K` needle, `20/20` tools), `120K` long-tools/streaming/tool-result/Responses API, Vision/OCR, HyperFlare `v0.8.1` feature probes (`cache_salt`, Compaction V2, DSML `tool_choice`, `thinking_token_budget`), `shared 32K C12` cold/warm capacity, matched `325 W` `lil-bench standard/1 --no-upload` (`11/11`), `C=32` sustained decode (`0/64K/128K`), and routed acceptance.
- Not re-run: full multi-repetition `32K` quality matrix and `coding-agentic-eval` (0 weight shard changes vs `6b8ee21736`).
- Single `standard/1` run per revision; deltas within ±3.2% reflect run-to-run variance on `325 W` power-capped clocks.
- `p2pmark` skipped inside `lil-bench` because only `64 MiB` VRAM remained free after KV allocation.
