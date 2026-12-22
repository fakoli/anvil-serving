# Comparison publication and visual review

## Account for every new model

Start from the campaign's expected configurations and raw reports, independently
of the picker. At publication, reconcile each against the website section in
`coverage-and-gaps.md`. For a historical update use the existing delivery
record. Never edit a finalized evidence manifest to record a later deployment.

1. Add each eligible configuration to
   [comparison-sources.json](../../../docs/benchmarks/comparison-sources.json)
   in the same change as its finding. Include the completed, performance-eligible
   fixed-context cells for each reviewed workload. Use the published Qwen4
   entry as a format example. Keep the stable profile key, public display
   name, exact served model, setup, measured GPU group, evidence folder and
   filenames. The build reads values from the reports.
2. Confirm GPU count and type for each arm against its native report and
   finding. For new public labels, review the measurements and extend
   [the loader](../../../scripts/benchmark_compare.py) and its regression tests
   explicitly. Keep distinct revisions, controls, recipes and slot settings
   separate. Describe material limitations in the profile note. The key,
   context target, requested concurrency and cache mode identify a shared run.
   Retain old links. Separate differing conditions and use the planned
   representative repeat for identical cells. Never select a peak.
3. Exclude failed, incomplete, withdrawn, mixed-context or incompatible runs.
   Keep quality-only, speech, media and timed-stream evidence on the appropriate
   surfaces. Document why the picker cannot show them. A rejected challenger
   may still have valid capacity data. Missing eligible coverage is a publication
   gap to fix, not a reason to rerun a model or modify raw evidence.

## Check the rendered site

From the product root, use the existing Node 20+ browser-owner development
dependencies. In a fresh checkout install the locked dependencies and browser
once if missing.

```sh
npm ci --prefix browser_owner
npm exec --prefix browser_owner -- playwright install chromium
```

After the strict MkDocs build, serve its output in a separate terminal.
Use an isolated preview and stop it after testing. If port 8765 is busy,
choose a free port for the server and pass the same number to the local
check with `--port`. Leave existing services running.

```sh
python -m http.server 8765 --bind 127.0.0.1 --directory site
```

Run the check below with **the actual expected report paths from the campaign**.
Pass multiple paths together to cover all new cells. The example exercises an
existing report. Checking only this example cannot verify a new campaign.

```sh
node skills/anvil-serving-benchmark-docs/scripts/check_comparison.cjs docs/findings/2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark-evidence/raw/qwen4-1p1d-c16-4k.json
```

For a finding with no eligible capacity run, replace the paths with
`--finding-only YYYY-MM-DD-finding-slug` after recording the exclusion.
After authorized deployment repeat with `--live` against the ordinary
public URLs. Verify the release revision separately. A stale public file,
unavailable browser or failed check leaves that verification open.

The script exercises the comparison controls at 320, 390, 430, 768, 1024,
1280 and 1440 CSS pixels across light and dark themes. It checks the selected
runs, numbers, source links, shared URL, clipboard denial, five-column limit,
reset and layout. It also opens the findings and results explorer. Console
errors fail the check except for HTTP 403 or 429 on the two optional GitHub
repository badges. These generate warnings under anonymous rate limits.
Review warnings and inspect the screenshots in the printed temporary
directory. Preserve a private receipt before temporary cleanup.

## Inspect before signing off

- Read the actual screenshots. Check font size, contrast, units, long model
  names, remove buttons, dropdowns, clipping and overlap. On phones swipe
  through all five columns and confirm the row labels remain readable.
- Check each new configuration beside a same-GPU peer when available. Verify
  the context, concurrency, cache mode, output target, reasoning and caveats.
  Confirm that switching to different workload targets hides the bars.
- Inspect the finding, model dossier and measured hardware links. Check the
  results filter, chart labels and export menu. Inspect the delivered CSS and
  JavaScript if the public layout differs from the build. A cache-bypassing
  test alone is insufficient.
- Fix and retest failures. Record the revision, URLs or run IDs, expected and
  excluded configurations, browser, widths, themes, screenshots inspected,
  anomalies, fixes and remaining gaps. Report local and public results
  separately. No benchmark publication step authorizes a serve or route change.
