# Campaign friction log

| Time | Stage | Category | Earliest actionable evidence | Immediate disposition | Durable fix-forward artifact | Independent verification | Status |
|---|---|---|---|---|---|---|---|
| 2026-11-30 | restoration | missing-identity | Historical close left the selected primary quiesced. | Preserve the incident; recovery used exact replay, authenticated retain and separate recall. | Candidate-operations skill requires retain and recall after reopening the selected primary. | Independent restore acceptance receipt. | closed |
| 2026-11-30 | finalist | ambiguous-output | Flare had within-batch cache reuse in several multi-request cells. | Keep those cells, label them non-cold, and retain the zero-reuse one-wave control separately. | `raw/benchmark-results.json` | Raw projection review. | closed |
