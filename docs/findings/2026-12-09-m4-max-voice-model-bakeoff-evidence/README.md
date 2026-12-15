# Evidence: 2026-12-09 M4 Max voice model bakeoff

- [`results.json`](results.json): sanitized per-model metrics and per-case
  scores for every STT, TTS and LLM run, including human STT transcripts, TTS
  timings and ASR-fidelity edits, and LLM per-case pass counts with failing
  answer excerpts. Paired bootstrap intervals in the finding are reproducible
  from the STT `cases` arrays (utterance clusters, 20,000 draws, seed 20261006).
  The TTS fidelity interval for MagpieTTS against Kokoro uses each model's
  `asr_fidelity.cases` the same way, with each prompt as one cluster.
- [`summary.json`](summary.json): decision summary (`no-promotion`).

Omitted from public evidence: endpoint URLs and ports, local paths, host names
and addresses, audio files and hashes, per-chunk timing, raw request/response
bodies and process logs. The complete raw artifacts and command transcripts are
retained in the private operator repository.

The STT and TTS corpora are the frozen October corpora; see the
[October recipe](../2026-10-06-m4-max-voice-quality-qualification-evidence/reproduction.md).

## Reproducing the paired intervals

For each model and control, group cases by case ID, summing word edits and reference words across repetitions. For STT use the human cases only (exclude categories starting with `synthetic`), separately for `c1` and `supplemental`. For TTS use paired complete ASR fidelity cases. Check that both sides have identical IDs and reference word counts. Sort IDs lexicographically.

For each comparison initialize Python's `random.Random(20261006)`. Make 20,000 draws with `rng.choices(sorted_ids, k=len(sorted_ids))`. For each draw divide 100 times the sum of candidate minus control word edits by the sum of reference words, counting repeated IDs with multiplicity. Use the first and last cuts from `statistics.quantiles(deltas, n=40, method="inclusive")`.

The intervals were recomputed from the retained cases during publication review. Nano's upper holdout bound moved from −0.05 percentage points to zero. Treat this borderline result as inconclusive. No model was rerun.
