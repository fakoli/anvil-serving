# Coverage and gaps

- Covered: direct core, vision/OCR, `9/9` `32K` quality (`effort=low`), matched `325 W` `lil-bench standard/1 --no-upload` (`11/11`) + `C=32` decode, `v0.8.0` feature probes (`cache_salt`, Compaction V2, DSML `tool_choice`), and post-promotion `--prefix-cache-memory 0` smoke + routed acceptance.
- `lil-bench standard/1` ran with `--prefix-cache-memory 16G` on the same `v0.8.0` image before hardening to `--prefix-cache-memory 0`.
- Single `standard/1` run per runtime arm.
