# Request-to-evidence coverage

| Requested outcome | Retained evidence | Status | Bounded claim / gap |
| --- | --- | --- | --- |
| FP8 direct functional path | [functional summary](raw/functional-summary.json) | covered | Seven direct preflight gates passed. |
| Long-context boundary | [context boundary](raw/context-boundary.json) | covered | One `1,048,448`-input marker request passed with 128-token reserve. |
| Concurrent capacity | [capacity summary](raw/capacity-summary.json) | partial | Four warm shared-cache requests at C4; not a sustained or comparative result. |
| Serial 4K capacity | [C1 shared summary](raw/capacity-c1-shared-summary.json) | partial | Four serial warm shared-cache requests; descriptive only. |
| Historical-shape 8K C1 reference | [C1 historical-shape summary](raw/historical-shape-c1-8192-summary.json) | partial | Similar prompt shape and request count only; model, engine, tokenizer, output cap, reasoning protocol, and date differ. |
| Vision | [functional summary](raw/functional-summary.json) | covered | Four synthetic eight-image cases passed. |
| FP8 quality regression control | [MCQ summary](raw/fp8-mcq-summary.json) | partial | Both arms scored 107/128, but the BF16 arm identity and subset seed were not retained publicly; this is not an auditable comparison. |
| Fleet/client convergence | none | missing | Deployment-specific and not established by direct endpoint checks. |

This is a limited benchmark record, not a serving comparison or qualification. No matched arm, controlled-output
performance population, or sustained-load memory window was retained.
