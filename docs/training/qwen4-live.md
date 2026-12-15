# Building a speech-capable Qwen with a frozen language model

*Public training guide · December 2026*

Qwen4-live began with a practical question. Could a language model receive a
recording, preserve who did what to whom, and give an answer that can be spoken
back? The project used a frozen language model, a frozen speech encoder, a
small trainable input projector, and a text-to-speech component. This page
turns the process into a reproducible study plan using public data.

It is a guide to the method, not a model release. The personal recordings,
derived checkpoints, private evaluation material, and deployment configuration
are not part of this guide. The public training project should make its own
splits, checkpoints, receipts, and conclusions.

## The architecture

```mermaid
flowchart LR
    A[Public recording] --> B[Frozen speech encoder]
    B --> C[Trainable projector]
    C --> D[Frozen language model]
    D --> E[Written answer]
    E --> F[Optional text to speech]
    A --> G[Native ASR control]
    G --> D
```

The projector is a small mapping from the encoder's acoustic frames to the
language model's input width. It is the only trainable component in the direct
audio path. The text control sends the recognizer's words to the same language
model. That control answers an important question. Did the error arise because
the model reasoned poorly, or because the audio path failed to preserve the
words and relationships?

The Qwen4-live study used **Qwen4** as the frozen language model. It compared
two ways to supply speech features. **Ultravox** supplied a pre-aligned speech
adapter and was a useful teacher of language-space vectors. **Parakeet**
supplied the speech-encoder frames for the custom input projector. In both
cases, the bridge inserted projected vectors at explicit audio positions while
the normal system instruction and any prior checklist stayed as ordinary Qwen4
text tokens. **Kokoro** received the resulting answer text for optional spoken
output. It was not a decoder of Qwen4 hidden states, so the package was a
speech-input experiment plus text-to-speech, not a newly trained end-to-end
audio-output model.

The earlier [speech-adapter transfer study](speech-projector.md) documents the
paired-direction balance test and the separate role diagnostics. The
[interactive learning labs](https://sekoudoumbouya.com/learning-guides/) let
readers work through hearing, projection, transfer roles, and visible latency
with public or illustrative examples.

## A step-by-step study

### 1. State the behavior and its counterexample

Start with a behavior that can fail in a diagnostic way. A transfer is useful
because a correct total can conceal a wrong assignment of people to amounts.
Write two recordings with the direction reversed. Score the ending balance of
each named person in each direction. That is four scored answers: person A
after A gives to B, person B after A gives to B, person A after B gives to A,
and person B after B gives to A. Ask who gave and who received as separate
role-binding diagnostics. A total alone is insufficient: it can be correct
when the model has assigned the amount to the wrong person. A complete paired
story passes only when all four balance answers are correct.

Reserve the test stories, all variants of a story, and whole speakers before
training. Do not select a checkpoint on the final test set. The
[four-answer worksheet](transfer-exercise.md) gives a public-safe starting
protocol.

### 2. Establish three controls

Run all controls on the same recordings and with the same answer rules.

| Control | It isolates |
| --- | --- |
| Written story to the language model | Reasoning when the words are already correct |
| Native speech recognition followed by the language model | A conventional, inspectable speech path |
| Direct acoustic projector | What the learned audio interface adds or loses |

Keep the generated written answer before rendering any voice. A text-to-speech
readback can introduce a separate pronunciation or timing error.

### 3. Prove that the audio changes the result

Before scaling training, choose a small set of clips, predict their transcripts,
and then exchange the recordings while retaining the expected answers. A
projector that emits the same answer after an audio swap has not demonstrated
that it is using the recording. Then test new speakers and new phrasing.

Word error rate should report substitutions, deletions, and insertions, together
with the reference-word count. It can exceed 100 percent when a system both
replaces words and adds extra ones. Report exact clips and blanks beside pooled
word error.

### 4. Build teacher pairs

For every public recording, retain the original audio digest and extract the
student encoder's frames. A pretrained speech adapter can produce teacher
vectors in the language model's input space. Pair the two sequences by time,
record the pooling and interpolation rule, and save the feature dimensions.

The first fit can be a regularized affine mapping. Let *X* be normalized speech
features and *Y* teacher vectors. Ridge initialization solves:

```text
W = (XᵀX + NλI)⁻¹Xᵀ(Y - mean(Y))
```

Save the input mean, input scale, weight matrix, bias, encoder revision,
cadence, and teacher identity. The normalization values are part of the model.

NVIDIA's [Nemotron 3 Nano Omni report](https://research.nvidia.com/labs/nemotron/files/NVIDIA-Nemotron-3-Omni-report.pdf)
describes a related staged audio-projector approach. [BLSP](https://arxiv.org/abs/2309.00916)
and [BLSP-KD](https://arxiv.org/abs/2405.19041) provide complementary ways to
align speech-conditioned and text-conditioned language-model behavior.

### 5. Train for words and behavior

Use a literal repeat task to retain lexical detail. Add answer supervision for
the behavior that matters, such as role assignment and balances. Train only on
training-set misses. Include a rehearsal set so a later role repair does not
erase the original repeat behavior.

For a two-answer contrast, compare the first answer token where the correct
balance and the alternative diverge. A margin term can reward a score gap:

```text
loss = answer_cross_entropy + 0.25 × max(0, 1 + alternative_logit - correct_logit)
```

This is an example objective, not a universal setting. Save its weight, token
position rule, generation cap, random seed, actual updates, and every trainable
parameter name. Use a separate fresh set after model selection.

### 6. Evaluate the system people use

Score direct audio, recognized-text, and written controls on the same held-out
clips. Count correct individual answers and complete four-answer stories. For
spoken replies, add an independent listening or transcription assessment and
state its limitations. Time each endpoint separately.

| Clock | What it answers |
| --- | --- |
| End of speech to request sent | Capture, pause detection, and client buffering |
| Request sent to text update | Recognition, inference, transport, and rendering |
| Completed input to playable audio | Full reply path, excluding the user speaking |

Do not turn a short replay into a microphone claim. A synthetic replay checks
software latency. A close-spoken acoustic trial is a separate result.

## Public data for a fresh reproduction

The [Free Spoken Digit Dataset](https://github.com/Jakobovski/free-spoken-digit-dataset)
has English digit WAV files from multiple speakers. It is useful for a small
audio-swap and held-out-speaker exercise. Its repository describes the split
and its CC BY-SA 4.0 terms. [Mini LibriSpeech](https://www.openslr.org/31/)
is a larger CC BY 4.0 ASR corpus for a public-data projector study.

Download or prepare those sources in your own controlled workspace. This page
does not redistribute audio, models, checkpoints, or data bundles. Review each
upstream card and license before training or redistributing a derivative.

## Where Anvil Forge fits

Anvil Forge is the managed path for declarative **LoRA** fine-tuning of a text
model. The Qwen4-live speech projector was custom research code because it
accepts acoustic frames and learns a modality bridge. Forge did not train that
projector. Forge can still provide the repeatable workflow around a related
text-model adaptation.

```mermaid
flowchart TD
    A[Curated public text examples] --> B[datasets run]
    B --> C[Manifest and SHA-256 digests]
    C --> D[forge train validate]
    D --> E[forge train run --dry-run]
    E --> F[forge train run --confirm]
    F --> G[Register candidate adapter]
    G --> H[Independent three-arm evaluation]
    H --> I[Candidate package]
    I --> J[Human promotion decision]
```

The managed workflow deliberately separates successful optimization from
promotion. A candidate adapter can reduce validation loss and still fail the
behavioral evaluation. The documented [Qwen4 LoRA campaign](../findings/2026-12-05-anvil-forge-qwen4-lora-v2.md)
is one example. Its three evaluation arms tied on the target task, so it
remained a candidate.

## CLI walkthrough

These commands are designed to be run from a clean project directory after
you have curated your own permitted public text examples. They do not download
data or select a model for you.

### 1. Prepare an auditable dataset

For an offline smoke exercise, make a tiny text-only JSONL file. It proves the
manifest and LoRA command contracts. It is **not** speech-projector training
data and it cannot validate a behavior claim.

```jsonl
{"id":"checklist-001","messages":[{"role":"user","content":"Turn this into one task: buy tea."},{"role":"assistant","content":"- [ ] Buy tea"}]}
{"id":"checklist-002","messages":[{"role":"user","content":"Turn this into one task: call the dentist."},{"role":"assistant","content":"- [ ] Call the dentist"}]}
```

Save it as `examples.jsonl`, then make a minimal `dataset.toml` beside it:

```toml
out_dir = "./dataset-out"

[target]
exporter = "flare_qwen4_sft"
val_percent = 50

[[sources]]
kind = "jsonl"
path = "./examples.jsonl"

[sources.config]
default_model = "anvil.first_party"
```

Run the preview first. It reads the local illustrative records but makes no
output files:

```bash
anvil-serving datasets run --config ./dataset.toml --dry-run --json
```

When the dataset is real, use `--confirm` to create the manifest. The manifest
records the training and validation JSONL paths, their SHA-256 digests, the
exporter, and record counts. Review the source rights and held-out split before
using it.

```bash
anvil-serving datasets run --config ./dataset.toml --confirm --json
```

The resulting `manifest.json` is the input contract for Forge. Copy its digest
once into the training configuration and commit or archive that configuration
with the experiment record. Do not calculate a new digest inline at each
training command.

```bash
sha256sum ./dataset-out/manifest.json
```

### 2. Declare the LoRA job

Start from the supplied [Qwen4 LoRA example](../cli/forge.md#train-validate).
Keep real model paths, output locations, and any maintenance-window settings in
private operator configuration.

```toml
base_model_path = "./models/your-base-model"
dataset_manifest_path = "./dataset-out/manifest.json"
output_dir = "./artifacts/your-adapter"
expected_manifest_sha256 = "replace-with-the-recorded-manifest-sha256"

family_preset = "qwen4_moe"
max_seq_len = 4096
lora_r = 16
lora_alpha = 32
epochs = 1
grad_accum = 4
learning_rate = 0.0001
seed = 42
```

### 3. Validate before allocating a GPU

Validation checks the declarative configuration and verifies the manifest plus
the underlying JSONL digests. It performs no training.

```bash
anvil-serving forge train validate \
  --config ./train.toml \
  --json
```

Use the `expected_manifest_sha256` value only after recording it in the
experiment plan. A changed source file should make this command refuse the
run.

### 4. Preview the managed workload

```bash
anvil-serving forge train run --config ./train.toml --dry-run --json
```

The preview verifies the configuration and dataset contract, then prints the
planned trainer work without GPU mutation or artifact writes. A real execution
is explicitly guarded:

```bash
anvil-serving forge train run --config ./train.toml --confirm --json
```

If the configuration declares a maintenance window, Forge runs the training
inside that declared lifecycle and restores the managed serves afterwards. Read
the preview before confirming. Do not use an ad hoc process stop for a managed
serve.

### 5. Treat the adapter as a candidate

Use the adapter registry and an independent three-arm evaluation before
considering packaging:

```bash
anvil-serving forge adapters register \
  --id your-adapter \
  --adapter-dir ./artifacts/your-adapter \
  --training-receipt ./artifacts/your-adapter/training-receipt.json \
  --dataset-manifest ./dataset-out/manifest.json \
  --confirm --json

anvil-serving forge eval run --config ./ab-eval.toml --dry-run --json
```

See the [Forge CLI reference](../cli/forge.md) for the full set of contracts,
including packaging. Packaging writes a candidate recipe and does not promote a
route. Promotion remains a human decision backed by the evaluation and
restoration evidence.

## What to keep in the record

For every candidate, retain the dataset-manifest digest, training-config digest,
base-model identity, random seed, trainable parameter scope, output artifact
digests, metrics path, answer rubric, held-out split, and rejection reason. The
Forge training receipt captures several of these automatically. The direct
speech-projector study needs additional records for encoder frames,
normalization, teacher vectors, frame cadence, and audio-swap controls.

## Limits and the next experiment

The public Qwen4-live study shows a useful research direction. It does not
establish that a direct audio projector replaces native speech recognition on
unseen speech. A sound output package can include text-to-speech while its
language model still generates text first. A native audio-output head requires
its own representation, supervision, speech-quality evaluation, and listening
study.

The next reliable experiment is small. Hold the task fixed, add unfamiliar
speakers and unfamiliar story templates, train only on the training partition,
and compare the old checkpoint, updated checkpoint, recognized-text control,
and written control on the same fresh examples.

## Further reading

- [Speech-adapter transfer study](speech-projector.md)
- [Four-answer listening test](transfer-exercise.md)
- [Anvil Forge design](../forge/DESIGN.md)
- [Forge CLI reference](../cli/forge.md)
- [SALM](https://arxiv.org/abs/2310.09424)
- [NVIDIA Nemotron 3 Nano Omni](https://research.nvidia.com/labs/nemotron/files/NVIDIA-Nemotron-3-Omni-report.pdf)
- [BLSP](https://arxiv.org/abs/2309.00916)
- [BLSP-KD](https://arxiv.org/abs/2405.19041)
