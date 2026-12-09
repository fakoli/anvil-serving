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
