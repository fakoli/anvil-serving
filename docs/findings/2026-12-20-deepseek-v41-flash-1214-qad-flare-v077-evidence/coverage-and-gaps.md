# Coverage and gaps

## Covered

- Direct core preflight (`smoke`, `json`, `128K` needle, `20`-tool batch).
- Vision and OCR checks (`image`, `ocr`).
- Repeated quality gate (`intelligence`, `tool` × 3 at `32,768` token cap: `9/9`, `0` truncations).
- `cache_salt` isolation and `cache_gpu_n`/`cache_host_n` timing-key smoke (`raw/v077-cache-patch-smoke.json`).
- Matched LIL `standard/1` `--no-upload` run (`raw/v077-standard.json`, `11/11` cells complete, `0` errors, `0` preemptions, `integrity=unmodified`).
- Routed `llm.primary` acceptance and unknown-alias HTTP `404` fail-closed check.

## Gaps and exclusions

- **Comparison picker exclusion:** Single LIL `standard/1` timed-stream run per build; not indexed by the Anvil native-artifact capacity picker.
- **Repeatability:** One `standard/1` run per runtime build; deltas of `±1–3%` may reflect run-to-run variation.
- **KV pool:** Upstream `v0.7.7` lacks out-of-tree `#1166` SharedPhysicalPool VMM (`10,252,672` vs `11,141,120` tokens, `-8.0%`).
- **HTTP write/idle timeout (`#1277`):** Both `v0.7.5` and `v0.7.7` lack response-stream write/idle timeouts; mitigated on `Primary Node` by loopback-only exposure behind the router.
- **Fleet provisioning:** Router aliases, context, output, reasoning, and vision metadata did not change. Full `harness-fleet` provisioning remains `harness_convergence_pending` pending an upstream tooling alignment.
- **Broad coding/intelligence suites:** Not re-run in this runtime-only upgrade window.
