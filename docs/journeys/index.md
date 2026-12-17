# Journeys

You can run a model on one machine, use it from several apps and share
selected project notes between them. Each journey covers one part of that
work. Start with the question closest to yours. You can follow a single
journey without setting up every other service.

## How the pieces fit together

Imagine you ask a coding assistant to pick up a project you started in
another editor. Three different things have to happen.

1. **Find the right context.** The assistant can use [Anvil Memory](anvil-memory.md)
   to recall a decision you saved in a bank it can read.
2. **Reach the right model.** For local inference, the assistant sends the
   question and selected context to the [Capability Gateway](capability-gateway.md).
   The gateway checks the caller and looks up the requested model alias.
3. **Generate the answer.** [Model Serving](model-serving.md) keeps the
   selected model running. Its response streams back through the gateway.

You can change editors without rebuilding the bank. You can also use a
cloud assistant with the same bank if you authorize it. In that case,
the text the assistant retrieves leaves your local system.

## Choose a journey

### Run and improve a model

| I want to… | Start here |
| --- | --- |
| Start a model on my own hardware and reproduce the setup later | [Model Serving](model-serving.md) turns a saved recipe into a running endpoint. |
| Compare a candidate with the model I use today | [Evaluation & Evidence](evaluation-evidence.md) checks compatibility and measures the same workload on both. |
| Teach a model a recurring task with examples | [Anvil Forge](anvil-forge.md) prepares training data and produces a candidate you can evaluate separately. |

### Connect people, apps and machines

| I want to… | Start here |
| --- | --- |
| Let several clients request a model by the same name | [Capability Gateway](capability-gateway.md) authenticates requests and routes them to the configured model. |
| Give someone access to a browser app | [Anvil Connect](anvil-connect.md) manages sign-in and access to each published app. |
| Keep project knowledge available across assistants | [Anvil Memory](anvil-memory.md) controls who can recall or save facts in each bank. |
| Find which machine owns a busy resource | [Control Plane & Fleet](control-plane-fleet.md) shows where workloads run and directs operations to the responsible host. |

### Work with speech, text and images

| I want to… | Start here |
| --- | --- |
| Add transcription or spoken replies to an app | [Anvil Voice](anvil-voice.md) provides speech recognition, synthesis and realtime voice. |
| Keep my original words and turn them into a draft | [Anvil Scribe](anvil-scribe.md) saves a transcript and lets you request different rewrites. |
| Ask an assistant a question and see a short reply on glasses | [Anvil Agent](anvil-agent.md) connects an existing agent to a wearable display. |
| Start a render and come back for the result | [Anvil Media](anvil-media.md) tracks image and video jobs across disconnects. |

The [MemoMind glasses overview](../MEMOMIND-GLASSES.md) compares Scribe and
Agent on the same display and explains how to try the unpublished plugins.

## Follow a task across journeys

**Try a faster coding model.** Start an isolated candidate with
[Model Serving](model-serving.md). Compare time to first response and
tool use in [Evaluation & Evidence](evaluation-evidence.md). If you decide
to [promote it](../MODEL-PROMOTION.md), check the alias your editor uses
in the [Capability Gateway](capability-gateway.md). A benchmark alone
leaves that alias unchanged.

**Share a notebook for an afternoon.** Give a collaborator access to a
browser app with [Anvil Connect](anvil-connect.md). Separately, give an
enrolled assistant [two hours of recall](../memory/access.md#let-the-assistant-read-for-two-hours)
in the project bank. When that grant ends, the app login still works.
Review each permission independently.

**Turn a spoken update into meeting notes.** [Voice](anvil-voice.md)
transcribes the recording. [Scribe](anvil-scribe.md) keeps the original
and can ask a model through the [gateway](capability-gateway.md) to draft
minutes. If a decision belongs in a shared bank, review the wording before
saving it through [Memory](anvil-memory.md).
