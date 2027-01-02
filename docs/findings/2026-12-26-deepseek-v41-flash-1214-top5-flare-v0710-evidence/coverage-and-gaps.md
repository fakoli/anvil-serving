# Coverage and gaps

- Covered: matched `325 W` `lil-bench standard/1 --no-upload` (`11/11` across all 5 bootable arms), direct core/vision/OCR, repeated `32K` quality (`effort=low`), `cache_salt` isolation, C1 fixed-vs-adaptive MTP-7 A/B, C2/C3 DUO & MTP-7 ablation, Gate 6 coding/reasoning mini-suite, and mandatory incumbent restoration.
- C4 (`NemoChonk LocalSpark`) failed to boot on both patched `v0.7.10` and `v0.7.7` with `missing protobuf image profile`.
- C2, C3, and C5 capped at `C=16` (no `C=32` matrix).
- Also records the same-day temporary TP1 single-GPU `NemoChonk-Nano-95B` cutover (`raw/nemochonk-tp1-cutover-summary.json`), restored to TP2 on `2026-12-27`.
