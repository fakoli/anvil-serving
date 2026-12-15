---
hide:
  - navigation
  - toc
---

# Compare models

Pick up to five configurations tested on the same GPUs. Each column shows one measured run.

<link rel="stylesheet" href="../../stylesheets/benchmark-compare.css">
<div id="compare" class="av-compare" markdown="0">
  <div class="compare-tools">
    <label>Hardware<select id="compare-hardware"></select></label>
    <label>Add a model<select id="compare-add"></select></label>
    <button id="compare-share" type="button">Copy link</button>
    <button id="compare-reset" type="button">Reset</button>
  </div>
  <div id="compare-feedback" role="status"></div>
  <div id="compare-state" role="status">Loading comparison…</div>
  <div id="compare-scroll" tabindex="0" role="region" aria-label="Side-by-side benchmark results">
    <table class="compare-matrix" aria-label="Selected runs"></table>
  </div>
  <noscript>Enable JavaScript for the picker or use the comparison guide below.</noscript>
</div>

<!-- comparison-data -->

<script src="../../javascripts/benchmark-compare.js"></script>

## Reading the numbers

- **Decode per stream** measures generation speed for one request. **Aggregate output** counts tokens across all requests over the full run.
- **Effective prefill** includes time spent waiting for the first visible text. Queueing and reasoning can affect it.
- **First visible text** and **end to end** are latencies. Shorter times mean less waiting. All figures except aggregate output and workload settings are medians.
- **Bars** show magnitude relative to the largest value in each row. They appear only for runs with the same target context, requested concurrency, prompt sharing and output target. Different runs can still vary in actual token counts, reasoning, runtime and host memory. A word target is a request, not a guarantee.

The picker includes reviewed, complete capacity runs. Open each finding for quality checks, failures, and setup details. The separate [DeepSeek 1214 standard benchmark](../findings/2026-12-15-deepseek-v41-flash-1214.md) uses timed streams and a different prefill test.

[Comparison guide](comparison.md) · [All benchmark results](results.md) · [Methodology](methodology.md)
