# Request-to-evidence coverage

| Requested outcome | Retained evidence | Status | Claim allowed | Gap |
|---|---|---|---|---|
| Matched full quality | [raw result](raw/benchmark-results.json) | partial | 50/60 tie under the retained controls | AZ-Focus run is historical; no general quality lead |
| Fresh cold comparison | [raw result](raw/benchmark-results.json) | covered | three requests per arm were 3/3; Flare 5.64 s and AZ-Focus 3.39 s summed request time | small population |
| C1/C4 capacity envelope | [raw result](raw/benchmark-results.json) | partial | freshly measured nearest-rank p50 values and reuse only | Flare cache reuse makes most cells non-cold; public identity/residency fields withheld |
| SWE and agentic comparison | [raw result](raw/benchmark-results.json) | partial | Flare 2/5 SWE, 2/3 agentic; AZ-Focus 4/5, 3/3 | five-issue scout; no full SWE suite; AZ agentic control source-reported, undated and lacking its native artifact |
| Normal-service restoration | [restoration](restoration.json) | covered | exact replay, primary readmission and all configured capability responses, authenticated retain and separate recall | native memory remains unconfirmed |

This is a partial serving comparison. Configured limits, health, and historical
AZ-Focus artifacts are not substitutes for a fresh matched finalist population.

Campaign execution revision and working-tree state are not bound in the supplied native capacity artifacts; the manifest records structured gaps and keeps the publication base revision separate. Capacity processes reset per batch, not per request. Reported percentiles use nearest rank, not the conventional even-population median.
