# DeepSeek V4.1 Flash 1214 QAD vs pre-QAD on two RTX PRO 6000s

**Follow-up, December 20** · [Patched Flare v0.7.7 runtime upgrade](2026-12-20-deepseek-v41-flash-1214-qad-flare-v077.md). The results below retain the December 17 `0.7.5-lil-dcp` baseline and rollback configuration.

<!-- benchmark-result-card/v1 -->

We selected the QAD checkpoint after bounded functional checks and kept the
existing balanced scheduler. The clearest capacity change was a **60.9%
larger GPU KV pool**. In the same-day local tests, sustained decode changed between −1.6% and +9.1% across
nine workloads. A separate 486-request tuning screen found no reliable
single-user gain with concurrency preserved.

[Evidence index](2026-12-17-deepseek-v41-flash-1214-qad-evidence/README.md)
· [Artifact manifest](2026-12-17-deepseek-v41-flash-1214-qad-evidence/artifact-manifest.json)
· [Exact configuration](2026-12-17-deepseek-v41-flash-1214-qad-evidence/configuration.json)
· [Derived measurements](2026-12-17-deepseek-v41-flash-1214-qad-evidence/measurements.json)

These December 17, 2026 measurements used two 96 GB RTX PRO 6000 Blackwell
Max-Q GPUs at 300 W each and 256 GB host RAM. Both profiles used non-DCP
tensor parallelism, TrellisMX 2.35 bpw, FP8 KV, 16 slots, disk-backed Engram,
a 64 GiB row cache and a separate 64 GiB host prefix budget. Tests addressed
the direct online endpoint. Routed checks followed acceptance and restoration.
This is a dated deployment decision and a bounded comparison. The generated
card labels its request-shaped context counts as Anvil measurements. The
separate LIL timed-stream matrix below includes empty, 64K and 128K decode
contexts and is not indexed by the Anvil capacity picker.

## What changed

The [December 15 finding](2026-12-15-deepseek-v41-flash-1214.md) covers the
earlier 1214 selection, RAM versus disk Engram, slot limits, power and PCIe
experiments. This follow-up compares two builds of 1214 measured on the same
day with the same benchmark client.

| Component | Pre-QAD | QAD |
| --- | --- | --- |
| Checkpoint revision | `434250a58613881b610df760cc76e141bfb7fb9e` | `41a528b85c6770efbc7ac4ad46d53ba7a280fc6c` |
| Flare runtime | 0.7.4 · `1204b6d1` | 0.7.5-lil-dcp · `8fee68f4` |
| Deployment | `gb202-tp2` | `gb202-tp2` |
| Allocated GPU KV pool | 6,924,928 tokens | 11,141,120 tokens |
| Configured context per request | 1,048,576 tokens | 1,048,576 tokens |

The publisher's [pinned model card](https://huggingface.co/local-inference-lab/DeepSeek-V4.1-Flash-1214-TrellisMX-2.35bpw-FLARE/blob/41a528b85c6770efbc7ac4ad46d53ba7a280fc6c/README.md)
describes quantization-aware distillation and runtime changes. Our upgrade
changed weights, package and runtime together, so these measurements cannot
isolate the effect of distillation. The KV figure is a shared allocation
across slots. It does not establish sixteen simultaneous million-token requests.
DCP2 was benchmarked by the publisher and was not run locally in this campaign.

## Public Local Inference Lab comparison

[Pre-QAD](https://docker.local-inference-lab.ai/bench/runs/3cNUXRz8Lh_p) · [QAD](https://docker.local-inference-lab.ai/bench/runs/qPg-Mlm-bgnK) · [Compare both on LIL](https://docker.local-inference-lab.ai/bench/compare?ids=3cNUXRz8Lh_p,qPg-Mlm-bgnK)

**Single-stream decode rose 4.6–6.1%** across all three contexts. At eight
streams, aggregate throughput fell 0.2–2.2%. At 16 streams, it stayed within
0.8% of pre-QAD. Each result comes from one run, and the Flare build
changed with the checkpoint. We cannot isolate the effect of QAD or
distinguish small differences from run-to-run variation.

The table uses the [pre-QAD JSON](https://docker.local-inference-lab.ai/bench/runs/3cNUXRz8Lh_p.json) from December 15 UTC and
[QAD JSON](https://docker.local-inference-lab.ai/bench/runs/qPg-Mlm-bgnK.json) from December 18 UTC (December 17 Pacific).
The QAD rerun retains the configuration note and adds PCIe diagnostics.
Both runs used the hardware and respective checkpoint revisions above.
The package file hashes begin with `f379a06512128c57` and `9313f9315a7bcb6f`,
respectively. The Flare image digests were
`sha256:4a43375c7258f30a1c641ca9c19c5e15cc1811b78efdae05a0657ef5b4d7d3fe` and
`sha256:ee4857382a787d81b6e8e21f258553b0a5de4b5c2bd52552bfaf0aac5bda21eb`. LIL did not list the QAD digest as a published
release. The client reported an unmodified binary in that image.

Both used LIL `standard/1` with client `13ffdf58`, balanced scheduling,
adaptive MTP-7, alpha 1.0 and a verification budget of 64. Decode used
30 seconds per cell, 2,048 output tokens, ignored EOS and warmed nonempty
prefixes. Rates are aggregate decode or client-side cold prefill tokens
per second. Changes use unrounded values relative to pre-QAD.

| Workload | Pre-QAD tok/s | QAD tok/s | Change |
| --- | ---: | ---: | ---: |
| Cold prefill, 32K | 22,321.0 | 21,943.0 | -1.69% |
| Cold prefill, 128K | 22,450.0 | 22,191.0 | -1.15% |
| Decode, 1 stream, empty | 186.7 | 197.0 | +5.52% |
| Decode, 1 stream, 64K | 191.3 | 202.9 | +6.06% |
| Decode, 1 stream, 128K | 188.3 | 197.0 | +4.61% |
| Decode, 8 streams, empty | 566.8 | 565.4 | -0.24% |
| Decode, 16 streams, empty | 791.8 | 787.7 | -0.52% |
| Decode, 8 streams, 64K | 566.2 | 559.4 | -1.19% |
| Decode, 16 streams, 64K | 789.3 | 783.5 | -0.73% |
| Decode, 8 streams, 128K | 563.7 | 551.5 | -2.17% |
| Decode, 16 streams, 128K | 789.3 | 792.3 | +0.37% |

- **Concurrency.** All nine QAD decode tests reached their requested peak
  with no request errors or preemptions. LIL flagged the eight-stream tests
  at empty context and 64K as capacity limited. Both averaged 7.8 active
  requests. The server recorded pending work in 3 of 30 samples at empty
  context and 2 of 30 at 64K. The other seven tests had no sampled queues.
- **Repeatability.** The previous QAD submission lacked readable PCIe data.
  It measured 199.8, 191.1 and 192.9 tok/s at one stream in order of increasing
  context, with no sampled queues at eight streams. The 64K result in
  particular varied substantially between QAD runs.
- **Prefill and power.** The 32K and 128K tests collected 11 and 4 samples
  before QAD, then 10 and 4 with QAD. LIL flagged power limits in every
  phase of the rerun.
- **PCIe.** Only the PCIe inspection command ran with elevated privileges.
  Both GPU root ports had Access Control Services (ACS) request and
  completion redirection enabled. LIL flagged this as a potential limit on
  peer transfers. The pre-QAD run could not read ACS. Neither run had enough
  free VRAM for the optional peer bandwidth test, so the throughput cost
  remains unknown. We made no changes to ACS or container privileges.
- **Isolation.** Six unrelated chats overlapped an earlier QAD single-stream
  128K test. We excluded that attempt, paused primary admissions for the
  entire rerun and restored them afterwards. Router accounting was incomplete
  during maintenance. Routed smoke and JSON checks passed after reopening.

## Sustained decode and cold prefill

The following same-day local measurements are separate from the two public
submissions above. Local Inference Lab `standard/1`, client revision `13ffdf58`, ran once per
deployment without upload. Each decode cell lasted 30 seconds, with a
2,048-token generation budget and end-of-sequence stopping disabled.
Nonempty decode prefixes were warmed. Separate cold prefill used ten pre-QAD
and eleven QAD 32K samples, plus four 128K samples per deployment.

| Workload | Pre-QAD tok/s | QAD tok/s | Change |
| --- | ---: | ---: | ---: |
| Cold prefill, 32K | 22,086 | 22,337 | +1.1% |
| Cold prefill, 128K | 22,264 | 22,446 | +0.8% |
| Decode, 1 stream, empty context | 193.8 | 191.9 | −1.0% |
| Decode, 1 stream, 64K | 191.1 | 191.9 | +0.4% |
| Decode, 1 stream, 128K | 178.3 | 194.5 | +9.1% |
| Decode, 8 streams, empty context | 536.2 | 563.0 | +5.0% |
| Decode, 16 streams, empty context | 765.5 | 795.2 | +3.9% |
| Decode, 8 streams, 64K | 571.7 | 562.8 | −1.6% |
| Decode, 16 streams, 64K | 767.7 | 773.3 | +0.7% |
| Decode, 8 streams, 128K | 563.4 | 558.0 | −1.0% |
| Decode, 16 streams, 128K | 771.9 | 783.7 | +1.5% |

Decode numbers are aggregate output tokens per second. Prefill numbers are
client-observed input tokens per second. Both runs completed all eleven cells.
The optional peer bandwidth test was skipped for insufficient free VRAM.
The host also performed storage verification during the upgrade, and these
single runs do not estimate repeatability. See the sanitized native
[pre-QAD](2026-12-17-deepseek-v41-flash-1214-qad-evidence/raw/old-standard.json) and
[QAD](2026-12-17-deepseek-v41-flash-1214-qad-evidence/raw/qad-standard.json) records.

## More answers finished, but latency did not uniformly improve

Both profiles passed code smoke, JSON, retrieval at a 128K target, twenty
tool calls, image understanding and OCR. Two repetitions of small diff,
timeout-triage and tool-validation tasks passed. That is below the quality
harness's three-repetition comparison minimum and does not establish broad
coding quality or an intelligence gain. The
[coverage record](2026-12-17-deepseek-v41-flash-1214-qad-evidence/coverage-and-gaps.md) links every lane.

A separate 25-request diagnostic per build requested 256 repeated words
with low reasoning and an 8,192-token cap. Word-count adherence was observed,
with no exact-output requirement.

| Outcome | Pre-QAD | QAD |
| --- | ---: | ---: |
| Responses with visible text | 23/25 | 25/25 |
| Normal stops | 13/25 | 19/25 |
| Responses reaching the output cap | 12/25 | 6/25 |
| Median completion time, six 4K single-stream requests | 8.05 s | 10.98 s |

QAD generated more completion tokens in that single-stream group, averaging
4,565 versus 2,166. Two QAD requests there reached the cap, versus zero in
the predecessor. More completed answers did not imply lower latency.
The six QAD truncations remain limitations. These workloads are excluded
from controlled-decode rankings.

## QAD output budgets

**Raising the output limit from 8K to 32K recovered all five missed answers.
64K produced the same score as 32K.** This December 17 follow-up tested only
the QAD deployment. It cannot tell us how pre-QAD would score with more room.

| Task | 8,192 tokens | 32,768 tokens | 65,536 tokens |
| --- | ---: | ---: | ---: |
| Edit a timeout in a diff | 3/3 | 3/3 | 3/3 |
| Diagnose parallel timeouts | 3/3 | 3/3 | 3/3 |
| Count matching subsequences | 3/3 | 3/3 | 3/3 |
| Maximize reward across two workers | 1/3 | 3/3 | 3/3 |
| Count thread interleavings | 0/3 | 3/3 | 3/3 |
| **Attempts passed** | **10/15** | **15/15** | **15/15** |
| Attempts cut off | 5 | 0 | 0 |

All five misses used the full 8,192 tokens for reasoning and returned no
visible answer. The longest successful attempt used **21,786 tokens** to
compute a two-digit answer. Even a short final answer can need substantial
reasoning space.

We ran each of five prompts three times per budget on the same two GPUs,
one request at a time, with temperature zero and low reasoning requested.
Reasoning and visible text shared one output limit. The first two tasks
used the built-in intelligence suite’s text checks. The other three required
an exact integer, verified independently by enumeration and dynamic programming.
This 8K baseline used the same five prompts as the larger budgets. The
repeated-word diagnostic above and the Local Inference Lab speed tests used
different workloads.

For these tasks, 32K was sufficient. Five prompts with repeated attempts
give limited evidence about harder tasks or the value of 64K in general.
Other clients were active, so we draw no speed conclusions. The serving
configuration stayed unchanged.

[Per-attempt results](2026-12-17-deepseek-v41-flash-1214-qad-evidence/raw/budget-attempts.json)
· [Numeric prompts and answer checks](2026-12-17-deepseek-v41-flash-1214-qad-evidence/raw/budget-suite.json)

## The apparent 48 GiB RAM saving was an accounting change

| Observation during the switch | Pre-QAD | QAD |
| --- | ---: | ---: |
| Container-reported RAM | 125.83 GiB | 77.47 GiB |
| Host available RAM | 93.07 GiB | 89.04 GiB |
| Estimated host footprint relative to unloaded interval | 131.21 GiB | 135.24 GiB |

Both configurations reserved 56 GiB of pinned host prefix storage within the
64 GiB prefix budget. During unload and reload, non-slab reclaimable memory
went from zero to 56.45 GiB and back to zero. The later parent-cgroup
accounting contained 56.62 GiB of mapped pages outside its immediate child
groups. This supports NVIDIA memory-pool reuse as the explanation for
the container change. We did not trace individual physical pages.

The [memory snapshots](2026-12-17-deepseek-v41-flash-1214-qad-evidence/raw/ram-attribution.json)
show that the host had about 4 GiB less available after loading QAD.
That estimate includes other host activity. Container totals, mapped memory
and host counters overlap and should not be added together. We kept both
cache budgets at 64 GiB.

## Speculation and scheduler experiments

The [pretrial forecast](2026-12-17-deepseek-v41-flash-1214-qad-evidence/forecast.md) modeled speed as
emitted tokens divided by time per round. A candidate emitting `E1` tokens
beats a baseline `E0 / T0` only when `T1 < T0 × E1 / E0`.
Forecasts from mixed cumulative counters were hypotheses for the later
short-summary workload.

We kept seven drafts as the maximum and tested confidence exponents 0.75 and
1.30 for batch one, preserving exponent 1.0 above batch one. Separate arms
changed only the scheduler to interactive or throughput. Each successful
profile ran three rotated blocks at concurrency 1, 8 and 16, totaling
81 requests. Reloading the original recipe supplied a final control.

| Profile | Single-user decode median, tok/s | C8 aggregate median, tok/s | C16 aggregate median, tok/s |
| --- | ---: | ---: | ---: |
| Balanced baseline | 226.3 | 323.7 | 442.0 |
| Alpha 0.75 at batch one | 206.6 | 321.2 | 423.6 |
| Alpha 1.30 at batch one | 217.0 | 312.2 | 417.4 |
| Interactive | 220.3 | 338.8 | 493.0 |
| Throughput | 231.1 | 360.0 | 427.4 |
| Balanced baseline after reload | 217.3 | 321.8 | 493.0 |

All 486 requests completed with visible text and normal stops. Every
successful profile passed coding, JSON and a two-request tool preflight.
The short summary prompts targeted 4K tokens, with roughly 3K actual
input tokens. Output caps were 2,048 at C1 and 512 at C8/C16. Aggregate
rates include prompt processing and request tails. These rates belong to
a different workload from the sustained-decode table above.

![Three blocks of short-summary decode and latency under the balanced and throughput schedulers, plus the reloaded balanced baseline.](2026-12-17-deepseek-v41-flash-1214-qad-evidence/graphs/schedulers.svg)

The native requests were marked unique within each cell, but repeated
seeds reused prefixes across cells. Later C1 blocks were warm. The
[raw reports and telemetry](2026-12-17-deepseek-v41-flash-1214-qad-evidence/README.md) retain that
distinction. The chart uses native nearest-rank per-block p50 values,
while the table uses ordinary medians across all requests or three block
rates. Neither is a long-run tail-latency estimate.

The more aggressive setting emitted 2.99 tokens per round versus 2.82,
but cost 13.70 ms versus 12.40 ms. Its break-even time was 13.16 ms.
Throughput mode's 2.1% single-user lead over the first baseline was smaller
than the baseline's 4.0% shift on reload. It lost every matched C16 block
to both baseline runs. No candidate met the declared single-user improvement
target with concurrent performance preserved.

The zero-draft control failed before allocation with
`rank 0 lacks init graph within selected generation geometry`.
The [failure log](2026-12-17-deepseek-v41-flash-1214-qad-evidence/raw/scout/no-draft-failure.txt)
remains part of the result. A supported flag alone did not make the exported
checkpoint capable of that control. We did not establish a speedup over
no speculation. Investigation continues in
[HyperFlare issue #3](https://github.com/fakoli/hyperflare-inference/issues/3).

## Selected state and remaining work

The owner selected QAD for the primary model. The former checkpoint was
retired after replacement backup verification. The original QAD recipe was
restored after tuning, with balanced scheduling, adaptive MTP-7, alpha 1.0,
verification budget 64 and sixteen slots. Supervisor and router acceptance,
plus routed coding, JSON and tools, passed after restoration. See the
[receipt](2026-12-17-deepseek-v41-flash-1214-qad-evidence/restoration.json).

This update preserves the earlier experiments and documents the selected
checkpoint. A complete quality comparison, controlled-output tuning
finalists, long-context scheduler tests and marginal GPU-cost profiling
remain open. The staged feasibility-skill proposal was not installed or
claimed as independently evaluated.
