# GLM-5.3 Flare versus AZ-Focus: bounded local comparison

**Date:** 2026-11-30

**Scope:** Direct managed endpoints on two NVIDIA RTX PRO 6000 Blackwell Max-Q GPUs, TP2.

**Decision:** `no-promotion`. AZ-Focus is the comparison control; this evidence does not authorize a route, service, or weight change.

<!-- benchmark-result-card/v1 -->
## Result card

> GLM-5.3 Flare tied AZ-Focus at 50/60 on the retained matched quality set, but trailed in the five-issue SWE scout and raw agentic check; no promotion.

| Setup | Recorded value |
|---|---|
| Models | GLM-5.3 Flare versus AZ-Focus; exact private identities withheld |
| Hardware | Two NVIDIA RTX PRO 6000 Blackwell Max-Q GPUs, TP2 |
| Contract | 60 fixed text/reasoning cases; matched sampler, seed, effort, and output allowance |
| Measurement path | Direct managed endpoints; fresh process per batch |
| Evidence | `functional`, `quality`, partial `capacity` |
| Decision | `no-promotion`; no route or weight change |

| Headline measurement | Local result | Conditions |
|---|---:|---|
| Full quality set | 50/60 each | AZ-Focus evidence is historical |
| SWE scout | Flare 2/5; AZ-Focus 4/5 | five issues with fixed grader images, not full SWE |
| Fresh cold three-request time | Flare 5.64 s; AZ-Focus 3.39 s | both 3/3 correct; load time excluded |
| Fresh-batch, zero-reuse 32K/C4 one wave | Flare 11.84 s; AZ-Focus 13.33 s nearest-rank p50 E2E | four simultaneous requests each; zero reuse both arms |

**Why it matters:** the quality tie does not offset the retained coding and agentic deficits, and the small cold check does not establish a broad speed ranking.

**Important caveat:** the AZ-Focus full set, five-issue SWE scout, original C4 screen and undated source-reported raw-agentic control are retained. All capacity cells are fresh; Flare reused a small within-batch cache in several multi-request cells, while 2K/C1 and one-wave 32K/C4 are fresh-batch, zero-reuse comparisons.

[Artifact manifest](2026-11-30-glm53-flare-az-focus-evidence/artifact-manifest.json) · [Evidence index](2026-11-30-glm53-flare-az-focus-evidence/README.md) · [Publication summary](2026-11-30-glm53-flare-az-focus-evidence/publication-summary.md)

## Outcome and decision

The matched full 60-question text/reasoning set ended 50/60 for each arm. The control is historical, but retained prompt, sampler, seed, effort, and output allowance settings match; only the model changed. Flare resolved 2/5 in the five-issue SWE scout versus 4/5 for AZ-Focus and passed 2/3 raw agentic tasks versus a source-reported retained AZ 3/3; the supplied packet does not date or include that AZ native artifact. These bounded failures keep the decision at `no-promotion`.

Neither model's weights were edited. The result does not change a route, provider, alias, or deployment.

## Exact configuration

Both arms used TP2 on the same dual RTX PRO 6000 Blackwell Max-Q hardware via direct managed endpoints. Exact model repositories, image digests, engine revisions, KV format, endpoints, and private recipe locations are intentionally not public. The public reconstruction records those limits rather than inventing identity: [configuration reconstruction](2026-11-30-glm53-flare-az-focus-evidence/configuration-reconstruction.json).

## Method

Each capacity batch began on a fresh process with an empty cache. The results retain response and native cache reuse observations separately. The fresh three-request check is a two-arm cold comparison: each request ran on a newly loaded managed process, and its timing excludes load-to-readiness. Both the 2K/C1 and one-wave 32K/C4 cells reported zero reuse for both arms. See the [source-hashed plan projection](2026-11-30-glm53-flare-az-focus-evidence/frozen-plan.json) and [sanitized native-result projection](2026-11-30-glm53-flare-az-focus-evidence/raw/benchmark-results.json).

Capacity processes reset per batch, not per request. The four 2K/C1 requests are sequential: zero KV/prefix reuse does not reset runtime warm state between requests. The 32K/C4 single wave begins in one fresh process with four concurrent requests. These are fresh-batch observations, not four independent process-cold measurements.

Capacity p50 and p95 use the runner's nearest-rank method: sort the n request latencies and select rank ceil(p × n / 100), counting from one. At n=4, p50 is the second observation and p95 the maximum; p50 is not the average of the two middle observations. Native metric values are unchanged.

The public packet does not contain a validated `serving-comparison/v1` envelope: private source bindings and identities are withheld. The numbers below are descriptive per-arm observations, not a passed comparative qualification gate. The four retained native capacity records remain independently inspectable.

## Results

| Workload | Flare nearest-rank p50 E2E | AZ-Focus nearest-rank p50 E2E | Reuse (Flare / AZ-Focus) | Interpretation |
|---|---:|---:|---:|---|
| 2K/C1, 4 requests | 1.01 s | 0.56 s | 0 / 0 | fresh batch, four sequential requests; zero reuse |
| 8K/C4, 8 requests | 5.31 s | 6.38 s | 36 / 0 | not cold-only |
| 32K/C1, 4 requests | 3.31 s | 5.34 s | 18 / 0 | not cold-only |
| 32K/C4, 8 requests | 11.34 s | 20.30 s | 36 / 0 | not cold-only |
| 32K/C4 one wave, 4 requests | 11.84 s | 13.33 s | 0 / 0 | fresh-batch, zero-reuse; descriptive small sample |

Two known browser-game failures were repaired after executable feedback (2/2), but original unaided game generation was 1/3 and no held-out repair set ran. The SDK check was one no-tools smoke, not a desktop or editing qualification.

![Flare and AZ-Focus nearest-rank p50 and p95 latency on two fresh-batch, zero-reuse cells, four requests each; lower latency winner varies by workload.](2026-11-30-glm53-flare-az-focus-evidence/graphs/cold-latency.svg)

[Chart data](2026-11-30-glm53-flare-az-focus-evidence/graphs/cold-latency-data.json). Values come from four redacted native capacity records; natural output lengths differ and p95 is descriptive at four samples.

## Failures and caveats

- **Comparability:** Capacity cells and the three-request cold check are fresh. AZ controls for full60, SWE and the original C4 screen are retained; the reported AZ raw-agentic 3/3 control is also retained, but its run date and native artifact are absent from the supplied source packet.
- **Cache:** Flare's tiny within-batch reuse makes the affected capacity rows unsuitable for a cold performance comparison.
- **Coverage:** no full SWE suite, held-out game repair, desktop SDK tool-edit round trip, extended soak, simultaneous C32-by-1M service, or promotion readiness result exists.
- **Residency:** exact KV bytes and per-component weight residency were not measured.
- **Restoration:** the exact original replay returned HTTP 200 and applied its native durable outcome. The selected primary is admitted; all configured capabilities responded; a new authenticated retain and separate recall matched seven facts. Restoration replaced the isolated candidate serve with the selected-primary recipe; router image/configuration and provider selection were unchanged, and no weight assets were edited. No model was promoted. Native-memory confirmation remains unconfirmed.

## What to test next

A future finalist needs freshly matched AZ-Focus and Flare capacity populations with an explicit cache policy, complete public-safe identity, independent SWE coverage and held-out repairs. Keep the now-verified retain-and-recall restoration check for future maintenance.

## Evidence boundary

This dated finding publishes retained local observations only. It is not a full qualification, a deployment status report, or promotion authority.
