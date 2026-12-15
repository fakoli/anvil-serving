# DeepSeek V4.1 Flash 1214 evidence

[Campaign finding](../2026-12-15-deepseek-v41-flash-1214.md) ·
[Public Local Inference Lab run](https://docker.local-inference-lab.ai/bench/runs/3cNUXRz8Lh_p#performance) ·
[Public JSON](https://docker.local-inference-lab.ai/bench/runs/3cNUXRz8Lh_p.json) ·
[File inventory and checksums](artifact-manifest.json)

## Scope

The [source registry](source-registry.json), [configuration](configuration.json)
and [workloads](workloads.json) describe separate December 14–15 runs.
We reconstructed the sequence after testing. There was no single frozen
comparison plan. The [summary](summary.json) records that gap despite the
completed standard run and authorized promotion.

We generalized addresses, machine identifiers and paths, removed private
prompts, response excerpts and system details, and regenerated journal
references for the public copies. Checksums identify the published files.
The [trial log](friction-log.md) records failures and operational observations.

## Measurements

* [Standard run extract](raw/lil-standard.json) and [decode chart](graphs/decode.svg).
  The two public links above point to the same submitted run.
  Match its Flare package file SHA-256 to the verified pull entry in
  [configuration.json](configuration.json). That entry ties the package index
  to the full 1214 repository revision. The run also records the image digest,
  engine revision, selected server options and startup allocation. The package
  index hash identifies one file. It does not reverify every shard at run time.
* [Core](raw/preflight-core.json), [vision](raw/preflight-vision.json),
  [long retrieval](raw/preflight-needle-1m.json) and [reasoning levels](raw/effort-levels.txt).
* [Short-budget comparison](raw/compare-1017.txt) with ineligible 1214 reports at
  [C1](raw/qual/c1-4k.json), [C8](raw/qual/c8-4k.json) and [C16](raw/qual/c16-4k.json).
* [PCIe and power](raw/pcie-windows.json), [disk](raw/disk16.json),
  [RAM](raw/ram16.json) and [RAM repeat](raw/ram16-repeat.json).
* [Paired prefill](raw/prefill-pairs.json) from [RAM](raw/ram8-prefill.json)
  and [disk](raw/disk16-prefill.json), plus [memory snapshots](raw/memory.json).
* [Interactive medians](raw/slot-medians.json), [chart definition](graph-manifest.json),
  [chart data](graphs/slots.json) and [slot chart](graphs/slots.svg).
  The manifest includes the companion journals for all 13 capacity reports.

| RAM slots | 32K target, one stream | Two | Four | Eight | 128K target, one stream |
| --- | --- | --- | --- | --- | --- |
| 16 | [C1](raw/c16/32768-1.json) | [C2](raw/c16/32768-2.json) | [C4](raw/c16/32768-4.json) | [C8](raw/c16/32768-8.json) | [C1](raw/c16/131072-1.json) |
| 8 | [C1](raw/c8/32768-1.json) | [C2](raw/c8/32768-2.json) | [C4](raw/c8/32768-4.json) | [C8](raw/c8/32768-8.json) | [C1](raw/c8/131072-1.json) |

## Return to service

[Restoration](restoration.json) covers [direct](raw/direct.json),
[primary](raw/llm.primary.json), [auxiliary](raw/llm.auxiliary.json),
[vision](raw/vision.general.json), [OCR](raw/vision.ocr.json),
[post-benchmark checks](raw/routed-primary.json) and the
[sanitized memory write and recall receipt](raw/post-run-memory.txt).
