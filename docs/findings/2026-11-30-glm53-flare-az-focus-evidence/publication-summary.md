# Publication summary: Flare versus AZ-Focus

<!-- benchmark-publication-summary/v1 -->

Derivative copy only; no social post was sent. Publication URL below is the intended canonical docs location; repository publication does not prove a website deploy.

## Canonical facts

- **Models/runtime:** GLM-5.3 Flare (2.375-bpw TensorFold) versus AZ-Focus. Exact private asset/runtime revisions are deliberately withheld; this limits independent reproduction.
- **Setup:** two RTX PRO 6000 Blackwell Max-Q GPUs, TP2; direct managed endpoints; planned 2K/C1 through 32K/C4.
- **Recipe/reproduction:** [sanitized configuration](configuration-reconstruction.json), [plan projection](frozen-plan.json); operator recipe and native journals remain private. No executable public recipe or validated paired serving-comparison envelope is claimed. Cross-arm values are descriptive.
- **Measurement:** all ten capacity arms and cold-three requests used fresh managed processes. The 2K/C1 and one-wave 32K/C4 batches reported zero reuse on both arms. Capacity cells and the three-request cold check are fresh. AZ controls for full60, SWE and the original C4 screen are retained; the reported AZ raw-agentic 3/3 control is also retained, but its run date and native artifact are absent from the supplied source packet.
- **Headline:** cold-three was 3/3 each, 5.64 seconds Flare versus 3.39 AZ, excluding load. Fresh-batch, zero-reuse 32K/C4 nearest-rank p50 E2E was 11.84 versus 13.33 seconds at four requests per arm; natural output lengths differ.
- **Quality:** 50/60 questions each; five-issue SWE scout 2/5 versus 4/5 and raw agentic 2/3 versus reported retained 3/3 (AZ run undated and native artifact absent).
- **Decision:** no promotion. Subsequent normal-service recovery passed authenticated retain and separate recall; this does not upgrade qualification.
- **Evidence:** [finding](../2026-11-30-glm53-flare-az-focus.md), [manifest](artifact-manifest.json), [index](README.md). Four capacity records retain unchanged native metrics/timings with declared redactions; remaining suites are source-hashed projections.
- **Canonical docs URL:** https://anvilserving.com/findings/2026-11-30-glm53-flare-az-focus/

## X / short post

```text
Flare vs AZ-Focus on dual RTX PRO 6000 Max-Q: 50/60 each; SWE scout 2/5 vs 4/5. Small local samples, no promotion. https://anvilserving.com/findings/2026-11-30-glm53-flare-az-focus/
```

## Reddit

```text
Flare versus AZ-Focus on dual RTX PRO 6000 Max-Q: tied questions, lower SWE scout result
```

```markdown
I compared Flare and AZ-Focus on two RTX PRO 6000 Blackwell Max-Q GPUs (TP2, direct managed endpoints). The retained matched question set tied 50/60; the five-issue SWE scout was 2/5 versus 4/5. Those AZ quality controls are historical.

Fresh cold three-request runs passed 3/3 per arm and totaled 5.64 versus 3.39 seconds, excluding load. The fresh-batch, zero-reuse 32K/C4 single-wave nearest-rank p50 was 11.84 versus 13.33 seconds with four requests per arm. Different natural output lengths and small samples prevent a general speed ranking. Several other Flare batches reused cache and are labeled separately.

No promotion. Exact private recipes remain withheld, so this is a bounded local report with partial public reproducibility.

Method, native capacity metrics, negative results and gaps: https://anvilserving.com/findings/2026-11-30-glm53-flare-az-focus/
```

## Screenshot alt text

Two charts compare nearest-rank p50 and p95 end-to-end milliseconds for Flare and AZ-Focus on dual RTX PRO 6000 Max-Q GPUs at TP2. Each fresh-batch, zero-reuse 2K/C1 or single-wave 32K/C4 arm has four requests and zero reported cache reuse. AZ is faster on short C1; Flare is faster on the longer C4 wave. Output lengths differ; p95 is descriptive for this small sample.

## Claim ledger

| Claim | Conditions | Evidence |
|---|---|---|
| 50/60 tie; SWE 2/5 vs 4/5; raw agentic 2/3 vs 3/3 | retained AZ controls; AZ agentic undated, native artifact absent | [source-hashed projection](raw/benchmark-results.json) |
| Cold-three 5.64 s vs 3.39 s, 3/3 each | new process per request; load excluded | [projection](raw/benchmark-results.json) |
| Fresh-batch, zero-reuse latency comparison | native E2E; four samples per arm and cell; natural output lengths | [graph data with native artifact hashes](graphs/cold-latency-data.json) |
| Service recovered; no promotion | separate operational acceptance, not model qualification | [restoration](restoration.json), [decision](summary.json) |
