# Flash 1214 trial log

December 14–15, 2026. Times below use Pacific time. The startup and traffic
notes summarize operator observations. We omitted private service logs.

| Stage | Observation | Disposition |
| --- | --- | --- |
| 20:09 startup | The older Flare 0.7.4 image (`562819fe`) failed with “engram partitions must match the deployment rank count”. | Restored 1017, then used [build 1204b6d1](configuration.json). Pin by digest and verify package compatibility before a hold. |
| 20:12 second start | A recipe quoting error delayed startup. Eight client requests failed during this interval. | Corrected TOML. Parse the recipe before draining traffic. [Core gates](raw/preflight-core.json) passed. |
| Qualification | [Seven short-budget misses](raw/compare-1017.txt) made the low-reasoning speed cells ineligible. | Keep these as diagnostics. The higher-budget coding trials used different prompts. |
| PCIe | [One eight-stream trial](raw/pcie-windows.json) averaged 8.9 active requests. | Excluded it. A repeat averaged eight and delivered 597.79 tok/s. The performance check bypass remained configured. |
| RAM | The 188.8 GiB table required a smaller prefix cache. The [repeat](raw/ram16-repeat.json) allowed other traffic. | Reverted to [disk and 16 slots](restoration.json). No isolated storage gain established. |
| Public standard run | The router pause began after launch. Twenty requests were refused. The 76 cancellations are consistent with timed streams, with no proof of their individual cause. | [All nine cells](raw/lil-standard.json) filled. Power capped, peak 86 °C, no thermal slowdown observed. Optional peer test skipped with 66 MiB free against 864 MiB required. PCIe ACS details unavailable. |
| Readmission | The model name stayed constant while descriptive router fields retained older values. | Used engine measurements. [Routed checks](raw/routed-primary.json) passed. Metadata reconciliation remains separate. |
