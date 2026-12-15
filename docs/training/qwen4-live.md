# How we built Qwen4-live with a frozen language model

*Public training guide · December 2026*

Qwen4-live began with a practical question. Could a language model receive a
recording, preserve who did what to whom, and give an answer that can be spoken
back? The project used a frozen language model, a frozen speech encoder, a
small trainable input projector, and a text-to-speech component. This page
turns the process into a reproducible study plan using public data.

You can [try the first audio swap](https://sekoudoumbouya.com/learning-guides/hearing-lab/)
in a browser. To repeat the wider experiment, use the public sources below
and create your own train and test splits. The original recordings, model
artifacts and deployment settings stay private.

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
output. The interface between Qwen4 and Kokoro was text. Training changed how
Qwen4 received speech. Kokoro kept its own voice model.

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

### 3. Check the weights and run a single backward pass

Inspect the actual embedding width, speech feature width, special token IDs
and chat template. Check these against tensor shapes before building the bridge.
Count one bias per output channel. With 1,024 inputs and 2,048 outputs, the
affine layer has 2,099,200 trainable values.

Freeze the encoder and language model. For one short public clip, compute the
transcript loss, call backward once and skip the optimizer step. The projector
needs finite, nonzero gradients. The frozen weights should have none. Let
gradients flow through the language model to the projector even though its
weights stay fixed. Record the peak allocated and reserved memory during the
forward and backward passes separately from whole-device samples. Repeat with
the optimizer and your longest intended sequence before picking a batch size.

### 4. Prove that the audio changes the result

Before scaling training, choose a small set of clips, predict their transcripts,
and exchange two recordings with different transcripts. Keep the prompts and
slot order fixed. Score each prediction against the clip now occupying that
slot. If you swap “two” and “six”, expect “six” and “two”. A file lookup can
also pass, so repeat on unheard recordings, then new speakers and new phrasing.

Word error rate should report substitutions, deletions, and insertions, together
with the reference-word count. It can exceed 100 percent when a system both
replaces words and adds extra ones. Report exact clips and blanks beside pooled
word error.

### 5. Build teacher pairs

For every public recording, retain the original audio digest and extract the
student encoder's frames. A pretrained speech adapter can produce teacher
vectors in the language model's input space. Pair the two sequences by time,
record the pooling and interpolation rule, and save the feature dimensions.

For the original alignment, feed the same mono 16 kHz waveform to both
encoders. Keep valid Parakeet v3 frames at roughly 80 ms spacing. Average
adjacent pairs and keep an odd final frame intact. For one channel,
`[2, 4, 8, 10, 14]` becomes `[3, 9, 14]`. Trim the Whisper and Ultravox
teacher output to its valid length and interpolate along time with
`align_corners=False` to match the pooled row count. Reject empty sequences
or mismatched audio digests. The [projector lab](https://sekoudoumbouya.com/learning-guides/projector-lab/)
demonstrates pooling and fitting with one acoustic feature at 8 kHz.

The first fit can be a regularized affine mapping. Let *X* be normalized speech
features and *Y* teacher vectors. Fit normalization on training rows only. With *N* aligned rows, the ridge solution is

```text
W = (XᵀX + NλI)⁻¹Xᵀ(Y - mean(Y))
```

Solve the linear system in FP32 and use the mean teacher vector as the bias.
Save the input mean, input scale, weight matrix, bias, encoder revision,
cadence, and teacher identity. The normalization values are part of the model.

NVIDIA's [Nemotron 3 Nano Omni report](https://research.nvidia.com/labs/nemotron/files/NVIDIA-Nemotron-3-Omni-report.pdf)
describes a related staged audio-projector approach. [BLSP](https://arxiv.org/abs/2309.00916)
and [BLSP-KD](https://arxiv.org/abs/2405.19041) provide complementary ways to
align speech-conditioned and text-conditioned language-model behavior.

### 6. Train for words and behavior

Split the chat template around one audio marker. Insert one projected vector
per pooled time step, keeping text on both sides. Preserve matching media IDs
for model layers that also consume token IDs. During teacher forcing, append
the gold transcript except its final token. Predict the full transcript through
the end token. Mask the instruction and audio positions from target loss.

Start with next-token cross-entropy plus mean squared distance from the aligned
teacher vectors, each with weight one. Inspect a decoded result after a bounded
pass. Compare the first wrong token against the correct continuation under the
same prefix. Check a clean written prompt before blaming the audio.

Use a literal repeat task to retain lexical detail. Add answer supervision for
the behavior that matters, such as role assignment and balances. Train only on
training-set misses. Include a rehearsal set so a later role repair does not
erase the original repeat behavior.

For a two-answer contrast, compare the first answer token where the correct
balance and the alternative diverge. One way to reward a score gap is

```text
loss = answer_cross_entropy + 0.25 × max(0, 1 + alternative_logit - correct_logit)
```

Treat the margin weight as a starting point. Save its weight, token
position rule, generation cap, random seed, actual updates, and every trainable
parameter name. Use a separate fresh set after model selection.

Use the [paired story lab](https://sekoudoumbouya.com/learning-guides/transfer-lab/)
to see how memorizing one answer can leave the reversed story broken.

### 7. Package the model and evaluate the system people use

We kept the speech worker in PyTorch and used vLLM for decoding. Preserve the
tokenizer configuration, marker IDs, projected vectors, and text instructions
across the handoff. Compare greedy output on the same prompts before and after
the switch. Budget context for the system instruction, existing draft, audio
positions and reply together. Test the longest input with all components resident.

Keep literal transcription, prompted editing, spoken questions and optional
voice rendering separate. Try a request to change a deadline while preserving
a second date. The [latency lab](https://sekoudoumbouya.com/learning-guides/latency-lab/)
lets you move the delay between stages and race a late reply against a correction.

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

For the two example records, use `--confirm` to create the manifest. The manifest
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

Save the following as `train.toml` and replace the digest with the recorded hex value.
See the [Qwen4 LoRA example](../cli/forge.md#train-validate) for additional options.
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

Forge checks that the base model directory exists. For this offline preview
only, create an empty placeholder in the clean project directory. No weights
are needed for the preview. Never launch a training job against this placeholder.

```bash
mkdir -p ./models/your-base-model
```

Validation checks the declarative configuration and verifies the manifest plus
the underlying JSONL digests. It performs no training.

```bash
anvil-serving forge train validate \
  --config ./train.toml \
  --json
```

Use the `expected_manifest_sha256` value only after recording it in the
experiment plan. A changed manifest or exported JSONL file should make validation fail.

### 4. Preview the managed workload

```bash
anvil-serving forge train run --config ./train.toml --dry-run --json
```

The preview verifies the configuration and dataset contract, then prints the
planned trainer work without GPU mutation or artifact writes. Stop here for the offline exercise.

A real run requires a compatible local base model, a prepared trainer environment,
a suitable training dataset and a fresh output directory. Pin the new manifest
and repeat validation and preview before running the following command.

```bash
anvil-serving forge train run --config ./train.toml --confirm --json
```

If the configuration declares a maintenance window, Forge runs the training
inside that declared lifecycle and restores the managed serves afterwards. Read
the preview before confirming. Do not use an ad hoc process stop for a managed
serve.

### 5. Treat the adapter as a candidate

After a real run, the training receipt points to the `adapter/` subdirectory.
Preview registration with the receipt. Replace `--dry-run` with `--confirm`
only after verifying the candidate and its lineage.

```bash
anvil-serving forge adapters register \
  --id your-adapter \
  --training-receipt ./artifacts/your-adapter/training-receipt.json \
  --dry-run --json
```

Prepare `ab-eval.toml` and a task pack following the [evaluation example](../cli/forge.md#eval).
Compare the existing service, the base model and the adapter on identical
prompts with a grader independent of the model. Preview that separate job with

```bash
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
