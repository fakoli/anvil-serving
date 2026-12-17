# Failures and lessons

| Observation | Immediate disposition | Durable follow-up and verification | State |
| --- | --- | --- | --- |
| Two pre-QAD streams ended at the cap without visible text | Counted as failures in 25 attempts | Raw failure metadata retained, derived totals include them | Closed accounting, quality limitation remains |
| Six QAD responses reached the 8K cap | Preserved in completion table | A complete quality comparison with sufficient output headroom is deferred | Open |
| Quality ran two repetitions | No intelligence claim | Harness requires at least three for comparability | Open |
| Container RAM fell while host available RAM also fell | Compared unload/reload host and parent-cgroup snapshots | Publish accounting correction. Physical-page tracing not done | Explanation bounded |
| Unique within-cell prompts reused prefixes across cells | Retained cache counters and baseline reload | Future finalists need independently cold/warm namespaces and canaries | Open methodology |
| Zero-draft startup lacks init graph | Stopped that arm before allocation | [HyperFlare issue 3](https://github.com/fakoli/hyperflare-inference/issues/3) tracks export-aware control and verifier-cost investigation. No patch applied | Deferred |
| Optional LIL peer bandwidth check lacked free VRAM | Skipped optional test | Decode and prefill results retained, no peer-bandwidth claim | Closed bounded run |
| Baselines shifted after reload | Kept original scheduler and alpha | No equivalence or small-gain claim from this screen | Closed decision |
| Feasibility skill proposal requires evaluation | Kept staged proposal separate | No claim of installed or independently verified skill improvement | Deferred |

No runtime or serving patch is part of this documentation change.
