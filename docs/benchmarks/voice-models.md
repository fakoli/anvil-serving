# Voice model results

Compare speech recognition, speech generation and the answer model as separate
parts of a voice assistant. This page collects the dated local comparisons and
their deployment decisions. Each finding retains exact checkpoints, runtime
settings, failed trials and raw evidence.

## Latest comparison: December 2026 model bakeoff

The [December 9, 2026 bakeoff](../findings/2026-12-09-m4-max-voice-model-bakeoff.md)
ran newer models against the same controls on the same host and the frozen
October corpora. **No model was promoted.**

| Component | Models compared | Result |
|---|---|---|
| Speech recognition | Cohere Transcribe 2.0 and 2.0 Nano, Nemotron Unified ASR 0.6B, Fluid Speech Pro | Cohere 2B had the lowest holdout WER (2.361% vs 3.433%) at about twice the latency. Nemotron Unified reached 2.629% at Parakeet's latency. Fluid was no better. |
| Speech generation | Phonon-31m, ZONOS3-Mini, MagpieTTS 357M | Phonon returned complete clips about 5× faster than Kokoro, with equivalent ASR-proxy fidelity; human listening is still required. ZONOS was rejected: one request ran away and 11 of 59 clips were unintelligible to the ASR. MagpieTTS was slower to first audio than Kokoro and less faithful (10.793% vs 8.118%). |
| Answer model | Gemma 4 12B, Nemotron-3.5-Bolt-E4B, Granite 4.2 3B | Gemma scored 135/144 against Qwen3-4B's 132/144 at twice the latency. Bolt was faster but made more errors. Retain Qwen3-4B. |

## Earlier comparison: English on Apple M4 Max

The [October 6, 2026 campaign](../findings/2026-10-06-m4-max-voice-quality-qualification.md)
tested a quality-first personal, noncommercial assistant on a 48 GiB Apple M4
Max laptop. **No replacement qualified for promotion.** The existing Parakeet
Metal, Kokoro MPS and Qwen3-4B MLX components were retained without claiming a
new full qualification of those controls.

| Component | Models compared | Result |
|---|---|---|
| Speech recognition | Parakeet TDT 0.6B v3, Qwen3-ASR 1.7B 8-bit, Granite Speech TurboCTC FP16 | Qwen's small paired accuracy improvement was inconclusive; Granite had worse accuracy. Critical title fidelity remained unresolved. |
| Speech generation | Kokoro, Breeze TTS 2 BF16 and 8-bit, Fish S2 Pro 8-bit | Breeze had unresolved critical speech-fidelity issues. BF16 Breeze and Fish hit resource guards. Retain Kokoro. |
| Answer model | Qwen3-4B, Qwen3.5-9B and Qwen3.8-27B 4-bit, including separate off/low/medium profiles | The 27B low and medium profiles each passed 144/144 semantic answers, but failed strict format and capacity gates. Retain Qwen3-4B. |

The profiles have different reasoning and output budgets. These are whole
configuration comparisons, not an equal-compute intelligence ranking. ASR
transcripts of generated speech are a fidelity diagnostic, not a substitute
for human listening. First complete PCM-frame latency is an HTTP measurement,
not acoustic playback latency.

[Read the complete finding](../findings/2026-10-06-m4-max-voice-quality-qualification.md) ·
[Inspect the human-only STT chart](../findings/2026-10-06-m4-max-voice-quality-qualification-evidence/benchmark-matrix.svg) ·
[Browse every tested profile](runs.md#2026-10-06-english-voice-campaign) ·
[Open the hardware record](hardware/apple-m4-max.md#2026-10-06-english-voice-qualification)

## What still needs validation

Human listening and blind preference, the user's microphone and accent/noise
coverage, real client deadlines/reconnect/cancellation, and physical playback
interruption remain open. The conditional replacement soak did not run because
no exact replacement passed the component gates. Bounded restoration checks
passed; they do not establish a full end-to-end qualification or continuous
monitoring. The campaign also retains the failed full Mac source-test gate.

## Follow future comparisons

New campaigns belong in the [dated findings](../findings/README.md),
[run catalog](runs.md), [model dossiers](models/index.md) and measured hardware
record. Keep this page as the reader's entry point, and retain older findings
when a later experiment changes the recommendation.

For operation and reproduction, use the [voice guide](../VOICE.md),
[native MLX audio runtime](../MLX-AUDIO-RUNTIME.md) and
[repeatable campaign guide](repeatable-campaigns.md).
