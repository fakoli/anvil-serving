# Apple M4 Max voice model bakeoff — 2026-12-09

**Decision:** no-promotion. Recent speech recognition (STT), speech generation (TTS) and small answer models (LLM) were compared with the existing controls on the frozen October corpora. The results support follow-up tests. No service changed.

## Outcome

- **STT:** three candidates had lower observed WER than Parakeet TDT 0.6B v3 on the 120-utterance human holdout.
  - Cohere Transcribe 2.0 (2B) is the most accurate: 2.361% vs 3.433% word error rate (WER), and the paired interval excludes zero. It costs about twice the latency and almost three times the memory.
  - Cohere Transcribe 2.0 Nano and Nemotron Unified ASR 0.6B both reached 2.629%. Both paired intervals touch zero in the reproducible analysis below. Holdout p50 was 42 ms for Nano, 46 ms for Nemotron and 47 ms for Parakeet.
- **TTS:** Gradium Phonon-31m returned complete clips about 5× faster than Kokoro (p50 211 ms vs 1140 ms). It used a small fraction of the memory, with similar observed ASR-proxy WER (8.210% vs 8.118% WER). Nobody has listened to it yet, and listening decides this.
  - NVIDIA MagpieTTS 357M was slower to first audio than Kokoro (p50 1337 ms vs 1139 ms) and less faithful (10.793% vs 8.118%; the paired interval excludes zero). It is not a candidate.
- **LLM:** Qwen3-4B remains the best balance.
  - Gemma 4 12B scored higher (135/144 vs 132/144) at twice the latency.
  - Nemotron-3.5-Bolt-E4B was faster but made more arithmetic errors.
  - Granite 4.2 3B scored lowest.

<!-- benchmark-result-card/v1 -->

!!! info "Bounded result"

    - **STT:** 24 canonical human utterances (C1 ×3, C4 ×1) plus the 120-utterance holdout. Normalized micro-WER, no number-word equivalence. Paired utterance-cluster bootstrap, 20,000 draws, seed 20261006.
    - **TTS:** 60 prompts, C1, PCM over HTTP (streamed where the server streams). Fidelity is a Parakeet transcription of each clip, not human listening. Paired case-cluster bootstrap for fidelity, 20,000 draws, seed 20261006.
    - **LLM:** 48-case semantic suite ×3, temperature 0.2, thinking off, no cross-request prompt cache.
    - **Scope:** direct same-host component endpoints. Not an end-to-end voice turn, microphone, playback or stability result.

    [Evidence index](2026-12-09-m4-max-voice-model-bakeoff-evidence/README.md) · [results](2026-12-09-m4-max-voice-model-bakeoff-evidence/results.json) · [decision summary](2026-12-09-m4-max-voice-model-bakeoff-evidence/summary.json) · [October corpora and recipe](2026-10-06-m4-max-voice-quality-qualification-evidence/reproduction.md)

## Configuration

All runs used one Apple M4 Max (40-core GPU, 48 GiB unified memory) on the same day. The controls were the production services on the test date. Their exact loaded checkpoint revisions were not independently attested. Their October numbers reproduced exactly for STT and TTS fidelity, and for LLM pass counts.

- **Controls:**
  - STT: Parakeet TDT 0.6B v3 on parakeet.cpp Metal.
  - TTS: Kokoro 82M on Kokoro-FastAPI 0.8.2 (MPS), streaming 24 kHz PCM.
  - LLM: Qwen3-4B-Instruct-2507 4-bit on mlx-lm with no prompt cache. Without the cache its p50 latency is 223 ms, against 128 ms in October.
- **MLX Audio candidates:** MLX Audio 0.6.10 (`602f00a469c025b8f48d6d95565f593aa49e12b6`) on MLX 0.32.5, through the pinned loopback [audio runtime launcher](../MLX-AUDIO-RUNTIME.md). TTS candidates used [`voice.tts.streaming_interval`](../cli/voice.md#tts-corpus) = 0.32 s so that first-audio latency is not hidden by the 2 s default chunk.
- **MagpieTTS:** NVIDIA NeMo-Speech.cpp 0.3.1, the macOS arm64 Metal release (checksum verified), serving the v2607 f16 GGUF with the NanoCodec 22 kHz f16 decoder on loopback. Fixed seed 20261006, default speaker 0. Its OpenAI-compatible speech route returns the whole clip in one response, so first audio and complete clip are the same.
- **LLM candidates:** mlx-lm 0.32.2 (`93e6d4a`), with C1 decode and prompt cache size 0.
- **Weights:** all candidates except MagpieTTS came through `anvil-serving models pull` at the exact revision listed below, with hash verification. MagpieTTS came through `nemo-speech pull`, which checks the size and SHA-256 of each file at the revision pinned in that release.

| Role | Model | Revision | Runtime |
|---|---|---|---|
| STT | `CohereLabs/cohere-transcribe-2.0` | `48365bd7` | MLX Audio 0.6.10 |
| STT | `CohereLabs/cohere-transcribe-2.0-nano` | `5c711e69` | MLX Audio 0.6.10 |
| STT | `mlx-community/nemotron-labs-unified-asr-0.6b-bf16` | `bd8075b8` | MLX Audio 0.6.10 |
| STT | `FluidVoice-Labs/fluid-speech-pro-gguf` (f32) | `fee970d9` | parakeet.cpp v0.5.0 |
| TTS | `gradium/phonon-31m-en` | `0a160415` | MLX Audio 0.6.10 |
| TTS | `mlx-community/ZONOS3-Mini` | `c3b13200` | MLX Audio 0.6.10 |
| TTS | `nvidia/magpie_tts_multilingual_357m` (v2607 f16 GGUF) | `19806879` | NeMo-Speech.cpp 0.3.1 Metal |
| LLM | `mlx-community/gemma-4-12B-it-4bit` | `73bcf090` | mlx-lm 0.32.2 |
| LLM | `nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-BF16`, converted locally to 4-bit (group size 64) | `45cdd367` | mlx-lm 0.32.2 |
| LLM | `ibm-granite/granite-4.2-3b-q4-mlx` | `0c6f39b1` | mlx-lm 0.32.2 |

## Speech recognition

| Model | Canonical WER | Δ vs control [95% CI] | Holdout WER | Δ vs control [95% CI] | C1 p50 / p95 ms | C4 p50 ms | Synthetic WER | Memory |
|---|---|---|---|---|---|---|---|---|
| Parakeet TDT 0.6B v3 (control) | 3.064% | — | 3.433% | — | 46 / 80 | — | 0.00% | 1.6 GB |
| Cohere Transcribe 2.0 | **2.228%** | −0.84 [−2.40, +0.41] | **2.361%** | **−1.07 [−2.07, −0.22]** | 101 / 170 | 366 | 3.45% | 4.5 GB |
| Nemotron Unified ASR 0.6B | 2.507% | −0.56 [−1.73, +0.52] | 2.629% | −0.81 [−1.73, 0.00] | 47 / 79 | 179 | 3.45% | 1.6 GB |
| Cohere Transcribe 2.0 Nano | 3.064% | 0.00 [−1.06, +1.20] | 2.629% | −0.81 [−1.80, 0.00] | 43 / 79 | 156 | 6.90% | 1.0 GB |
| Fluid Speech Pro (f32 GGUF) | 3.343% | +0.28 [0.00, +0.95] | not run | — | 50 / 86 | 181 | 27.59% | 2.7 GB |

Δ is in percentage points. The C1 and C4 latency columns use only canonical human utterances, with linearly interpolated percentiles. The control has no C4 run. The separate holdout medians above use all 120 human utterances. Memory is the macOS physical footprint at the end of the run. Every request succeeded.

Synthetic WER covers six agent-style utterances. Most of the candidate "errors" there are digits written where the reference spells the number out (`$20` for "twenty dollars"). The frozen scorer counts these as errors. An answer model reads digits without trouble, so this matters less than the human WER.

## Speech generation

| Model | OK | First PCM p50 / p95 ms | Complete clip p50 / p95 ms | Generation s per audio s | ASR-proxy WER | Memory |
|---|---|---|---|---|---|---|
| Kokoro 82M (control) | 60/60 | 1139 / 1814 | 1140 / 3440 | 0.220 | 8.118% | 10 GB (live process) |
| Phonon-31m-en | 60/60 | **24 / 25** | **211 / 652** | **0.040** | 8.210% | **283 MB** |
| ZONOS3-Mini | 59/60 | 94 / 100 | 922 / 2963 | 0.138 | 7.642% (48 of 59 clips) | 1.6 GB |
| MagpieTTS Multilingual 357M v2607 | 60/60 | 1337 / 5797 | 1337 / 5798 | 0.275 | 10.793% | 813 MB |

First PCM is the first complete PCM frame over HTTP, not acoustic playback. Phonon's first response carries 0.32 s of audio. Phonon's repeated-block screening flags were near-silence, not repeated speech.

MagpieTTS is not a candidate:

- It returns each clip whole, so a listener waits for the full sentence. The median wait was 1337 ms, against 1139 ms for Kokoro's first audio, and long answers waited up to 6.4 s.
- Fidelity was 2.68 points worse than Kokoro, with a paired interval of [+0.32, +5.20].
- The gap comes from the six long-form prompts: 31 word errors against Kokoro's 1, while the other nine categories were level (86 errors against 87). In those prompts Magpie dropped a clause ("Close the window,"), and inserted filler at sentence joins ("A. A.", "Though.").
- These numbers come from one seed and the default speaker.

ZONOS3-Mini is rejected:

- One request ran away and did not finish.
- Parakeet returned an empty transcript for 11 of the 59 completed clips.

The Kokoro control process had a 10 GB physical footprint when measured.

## Answer model

| Model | Pass | p50 / p95 ms | Memory | Failing cases (three failures per case unless noted) |
|---|---|---|---|---|
| Qwen3-4B-Instruct-2507 4-bit (control) | 132/144 | 223 / 453 | 2.8 GB | 1 arithmetic error; 3 correct answers in the wrong format |
| Gemma 4 12B it 4-bit | **135/144** | 439 / 1081 | 6.9 GB | 2 arithmetic errors; 1 timestamp format |
| Nemotron-3.5-Bolt-E4B, local 4-bit | 126/144 | **127** / 407 | 4.5 GB | 3 arithmetic errors; 1 incomplete answer; 1 timestamp format; 1 spelled number |
| Granite 4.2 3B q4 | 115/144 | 142 / 359 | 2.1 GB | 6 arithmetic errors; 1 digit order; 1 template leak (2/3 failures); 2 rewordings |

Latency is the full response. Answers are short: median 3–5 completion tokens.

## Not tested

- **Integration stops.** The reviewed launcher refused the Fluid Speech Pro MLX build and Kokoro-82M MLX because neither config declares its real `model_type`. Fluid Speech Pro was tested from its GGUF instead.
- **Nemotron 3.5 Transcribe 30B-A4B:** about 19 GB at 4-bit, too large to share this laptop with the other stages.
- **MagpieTTS streaming and Q8_0:** NeMo-Speech.cpp's OpenAI-compatible route only returns whole clips; no streaming path was tested. The smaller Q8_0 GGUF was not tested either.
- **Moondream Parakeet Ultra:** needs parakeet.cpp 0.6 or later. Its fine-tune, Fluid Speech Pro, was tested instead.
- **KittenTTS 2 mini:** MLX and streaming support are unverified.
- **LiquidAI LFM3-1.7B:** runs only on mlx-vlm, and the vendor says turning reasoning off is unreliable.

## What remains open

- Human listening and blind preference for Phonon-31m against Kokoro.
- The user's own microphone, accent and noise for any STT candidate.
- An end-to-end voice turn and a stability soak with a combined stack.
- October's strict-format and 8K capacity gates for any answer-model change.
- A reviewed runtime cutover for MLX Audio 0.6.10 before any service uses it.
