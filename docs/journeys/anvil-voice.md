# Anvil Voice

Anvil Voice runs speech-to-text, text-to-speech, and realtime voice as one
operated domain. A voice profile declares which host owns each audio model and
which host runs the realtime proxy, so a split-host setup stays explicit
instead of hidden behind fallback.

## Find out why a spoken reply feels slow

You ask a question, see the answer on screen and wait several seconds
before you hear it. Being able to inspect transcription, model response
and speech synthesis separately helps you decide what to change. If the
text arrived quickly, start by measuring the time to first audio.

For a one-way task such as dictating a memo, [Anvil Scribe](anvil-scribe.md)
uses transcription and keeps the text. For a conversation, the realtime
proxy coordinates both directions. [Control Plane & Fleet](control-plane-fleet.md)
helps you locate the responsible service when the microphone and the
audio models are on different machines.

[Explore all journeys](index.md)

<!-- product-journey:anvil-voice -->

## When to use it

- You want local STT and TTS behind the same gateway as your language models.
- Your realtime proxy and your audio models live on different hosts.
- You need latency and quality evidence before changing a voice model.

## Go deeper

- [Voice pipeline](../VOICE.md) — profiles, routes, and the realtime path
- [Managed native MLX Audio runtime](../MLX-AUDIO-RUNTIME.md)
- [Voice model results](../benchmarks/voice-models.md)
- Command reference: [voice](../cli/voice.md)
