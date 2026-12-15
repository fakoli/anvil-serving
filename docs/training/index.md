# Training experiments

What can a small set of trainable weights teach a frozen model? These studies follow a change from its first missed example through training and a fresh test. Use the exercise to try the same comparison with a model you already run.

## Experiments

| Study | What changed | What we learned |
| --- | --- | --- |
| [Building a speech-capable Qwen with a frozen language model](qwen4-live.md) · December 2026 | A public-safe reconstruction of the Qwen4-live method: frozen speech encoder and language model, trainable projector, controls, and the managed Forge lifecycle for related LoRA work. | Audio use, reasoning, speech output, and visible latency need separate controls. A successful direct-audio exercise does not by itself replace a recognition pipeline. |
| [Teaching a speech adapter to track a transfer](speech-projector.md) · December 10, 2026 | A speech projector learned to answer questions about a recording. Later examples varied the giver, recipient and person being asked about. | Teaching a missed story fixed that story. On fresh synthetic stories, training across several kinds of mistakes preserved more complete answers. |
| [Teaching Qwen4 project workflows with LoRA](../findings/2026-12-05-anvil-forge-qwen4-lora-v2.md) · December 5, 2026 | Forge trained a rank-16 adapter on curated workflow examples and compared it with two reference configurations. | All three passed one of eight tasks. A successful training run supplied a checkpoint and a reason to revisit the examples. |

## Try a study

You need two short recordings and a way to ask a model questions about them. The worksheet includes the script, questions, answer key and a place to score a second system on the same audio. [Run the four-answer listening test](transfer-exercise.md)

For a LoRA experiment of your own, the Forge guide covers curating a dataset, training, registering the adapter and comparing it with the base model. The [Qwen4-live training guide](qwen4-live.md) connects that managed text-training workflow to a speech-projector research study without treating them as the same training method. [Anvil Forge guide](../journeys/anvil-forge.md)

## Record your own experiment

Write down the behavior you expect to change and one result that would make you reconsider. Describe which weights you updated, what stayed fixed, and which examples were reserved before training. Show one miss, the intervention it motivated, and how the old and new checkpoints answered the same fresh examples. Include the source papers and the smallest exercise a reader can repeat with data they can share. The dated history keeps each study in context. [Findings index](../findings/README.md)
