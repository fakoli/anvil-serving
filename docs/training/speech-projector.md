# Teaching a speech adapter to track a transfer

*December 10, 2026*

A model can hear two names, repeat both numbers, and still subtract from the wrong person's balance. We tested whether a small speech adapter could learn to keep each quantity with its owner. To score it, play the same story twice and ask about a different person each time. Then reverse the transfer and ask again. [Try the four-answer exercise](transfer-exercise.md)

## What we trained

A frozen Parakeet speech encoder turned the recording into a sequence of acoustic features. We averaged each pair of neighboring frames, normalized the resulting 1,024 values per frame, and learned a linear projection into the 2,048 values expected by the language model. These projected frames occupied the audio slot alongside the question. Only the projector’s 2,099,200 weights and biases changed. BF16 Qwen4-35B-A3B generated a text answer. Kokoro could then read that answer aloud. A native recognizer checked for empty input.

The comparison pipeline transcribed the same audio with Parakeet before sending text to FP8 Qwen4 and rendering the answer with Kokoro. We also gave the written story to the same BF16 Qwen4 used by the adapter. That control tests whether the language model can solve the problem when the words are supplied directly.

## Three changes to the training

1. **Teach the answer as well as the transcript.** Starting from the same speech adapter, we compared training it to repeat what it heard with training it on both repetition and correct answers. Each arm received 240 updates. On 48 fresh synthetic questions about time, subtraction and transfer roles, repetition alone gave 2 correct answers. Adding answer supervision gave 35. The pipeline gave 43. This prompted a closer look at which facts the adapter lost.
2. **Train on both people and both directions.** If a balance was wrong on a training story, we included its entire four-answer group. We also rehearsed role labels, subtraction and time questions. At test time we asked who gave and who received, copied the model’s own answers into two independent conversations, and asked about one person's final balance in each. The first fresh set is below.
3. **Repair one persistent miss.** A further update used the specific story the general adapter still missed. It subsequently answered all four of that story’s questions correctly. We had set aside another collection in advance to see how much of the repair carried over.

| Checkpoint or control | First fresh set · correct answers / 48 | First set · complete stories / 12 | Second fresh set · correct answers / 48 | Second set · complete stories / 12 |
| --- | ---: | ---: | ---: | ---: |
| Before balance training | 42 | 8 | 41 | 6 |
| After training on groups of misses | 45 | 10 | 45 | 9 |
| After also training on the persistent miss | — | — | 44 | 8 |
| Speech-to-text pipeline | 43 | 8 | 42 | 8 |

Each cell scores generated answer text. A complete story requires both balances in both directions. The dash marks an unmeasured comparison. On the first set, supplying the written story to BF16 Qwen4 gave 48/48. The broader training helped on both sets. Repairing one specific miss cost one complete story on the second. That is why we kept the generally trained adapter for the next experiment.

The two sets used synthetic narration and only 12 stories each. The second used two distinct pairs of starting holdings. Forty-eight related answers are weaker evidence than 48 independent stories. Conversational accuracy on human-recorded transfers and time to the first *audible* reply remain open questions. The published counts describe these runs. Recreating the test design with a different starting adapter can produce different counts.

## What readers can verify

These are observations from a private training run. The speech adapter used one RTX PRO 6000 Blackwell Max-Q with BF16 Qwen4. The pipeline used FP8 Qwen4, so a difference between those systems can reflect both the input path and the language-model configuration. The written BF16 control helps narrow that question. No model was promoted from this experiment.

The counts below come from the final per-answer judgments grouped by synthetic story. Read each sequence from **zero through four correct answers**. For instance, the first row of the first set has two stories with two correct, two with three, and eight with four. That gives 42 correct answers and eight complete stories. This lets readers check why a one-answer change can cost a whole story.

| System | First set · stories at 0 / 1 / 2 / 3 / 4 correct | Second set · stories at 0 / 1 / 2 / 3 / 4 correct |
| --- | --- | --- |
| Before balance training | 0 / 0 / 2 / 2 / 8 | 0 / 0 / 1 / 5 / 6 |
| After training on groups of misses | 0 / 0 / 1 / 1 / 10 | 0 / 0 / 0 / 3 / 9 |
| After also training on the persistent miss | — | 0 / 0 / 0 / 4 / 8 |
| Speech-to-text pipeline | 0 / 0 / 1 / 3 / 8 | 0 / 1 / 0 / 3 / 8 |

**Public evidence is incomplete.** The released evidence consists of aggregate scores and the protocol. The underlying recordings, model outputs, checkpoint identities and runtime snapshots remain private. The totals can be checked arithmetically. Independently regrading an answer or exactly reproducing a run with those weights would require the withheld material. The exercise below lets a reader test the hypothesis with different data and weights.

## Repeat the intervention

- Reserve whole stories for training or evaluation before listening to model outputs. Keep both directions, voices and every question derived from a story on the same side. Vary the amounts and mention order so the larger number or first-mentioned person does not predict who gives.
- Start with a speech adapter that already responds to audio. Save its answers and the pipeline's answers on the same recordings. Also try the correct written story with the same language model. Record direct answers separately from answers given after the role questions.
- Use only training-set misses to choose material. In our general pass, five misses across 16 training stories selected 20 balance targets. We used two epochs of AdamW at a learning rate of 0.00005 and clipped the gradient norm to 1. Alongside answer-token cross-entropy, a margin loss favored the correct balance over the other person's balance and the reversed transfer's balance at the first differing token (margin 1, weight 0.25).
- Save and reload the projector. Replay both checkpoints and the pipeline on the sealed recordings with the same decoding settings. We used greedy decoding with a 32-token answer cap. Score answers and complete stories separately. To evaluate spoken output, render the answers and score what an independent listener hears. Report that independently of the text score.

The worksheet gives you a first case and an empty score sheet. Use new stories for claims about generalization. [Four-answer listening test](transfer-exercise.md)

## Papers behind the experiment

- Chen and colleagues studied how an audio encoder and a modality adapter can condition a frozen language model. Their SALM architecture also uses LoRA. It supplies a design precedent for passing continuous speech features into a text model. [SALM, 2023](https://arxiv.org/abs/2310.09424)
- Wei and colleagues compare models on spoken mathematical reasoning. Their distinction between recovering spoken information and using it to reason helps explain the value of a written-story control. [Towards Spoken Mathematical Reasoning, 2025](https://arxiv.org/abs/2505.15000)
