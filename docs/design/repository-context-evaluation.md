# Evidence plan for opt-in repository context

Design baseline · 18 December 2026 · Proposed gates pending owner approval

## Question

Does retrieving project evidence from an approved snapshot improve independently scored task completion when the control agent already has search tools? Supplying an answer-bearing contract by name is a useful diagnostic ceiling. It cannot establish retrieval recall, incremental repair value or the benefit of gateway placement. This document describes proposed experiments and contains no measured benchmark claims.

## Commissioning sequence

1. Freeze a calibration set apart from two non-overlapping 60-task decision sets. Each decision set spans at least three authorized repositories and includes 20 cross-file edits, 20 debugging cases and 20 tool transactions. Stratify by repository, task family and difficulty before generation. Include alias collisions, distracting symbols, obsolete docs, missing tests, oversized inputs and no-evidence cases. Add independent denial and malicious-content cases outside the utility denominator. Hold out entire changes and related revisions across sets. No training on either decision set.
2. An independent human or fixture owner labels minimal supporting source ranges, allowed edits, valid tool state and hidden checks before indexing. Pin source, test and model digests, generator, prompts, policy, counter, cache state and runner. Remove answer commits, generated solutions and hidden tests from every accessible snapshot. Freeze stop rules, three attempts per task per arm and all arms before requests. Require test success on known-good and failure on known-bad specimens. Discard contaminated sets in full.
3. At fixed output, input, wall, command, and tool budgets compare U unaugmented with no repository access (diagnostic), A ordinary agent with existing read/search tools, B the same agent with automatic retrieval from those same sources, and O owner-labelled evidence as a diagnostic upper reference. U receives only the task and the common answer or simulated transaction interface. Disable repository tools, reads, history and search for U. A, B and O retain identical read and search tools. For a client-versus-gateway check, replay identical packed B evidence and verify the exact upstream body, counters, output controls and receipt. Do not attribute a client-side improvement to gateway placement.
4. Only in an independently authorized later study, branch from stored A and B first responses to estimate incremental repair without another initial draw. Only visible executable feedback on completed, side-effect-free proposed changes qualifies. Use a disposable offline workspace, an allowlisted runner and one correction. Subtract all prior output, including reasoning and tool arguments, from 32,768. Missing usage or no time, input or output left means stop. Never retry an ambiguous external effect. Record every attempt. Evaluate hidden tests after final selection. No model grades itself.
5. Rotate order across tasks. Use a separate common 16,384-token aggregate input envelope per arm including retrieval, repeated history and feedback, at most six read operations and 600 seconds per task. Size workloads in calibration. Record a failure rather than silently dropping a task exceeding a limit. Separate cold and production-warm trials. Record cache hits and queue state. Preflight the pinned endpoint before authorized live trials. Preserve the incumbent and stop on unexpected contention or identity drift.

## Decisions

- **Retrieval gate.** Among independently labelled answerable tasks measure the fraction where all mandatory evidence is present in the final six or fewer snippets after trimming. Require at least 90% and report by repository. Report source precision and abstention on no-evidence fixtures. A denied or missed retrieval counts as a failed task for opt-in end-to-end success.
- **Quality gate.** Use majority success (at least two of three) per task. Report attempt pass rate alongside it. Require O over U to improve by at least ten percentage points and B to recover at least 70% of that positive difference, calculated as (B−U)/(O−U). If the ceiling is smaller, stop as inconclusive. For each set require B over A to gain at least six net solves out of 60 with no family losing more than one solve. Report discordant pairs, paired exact two-sided sign test and task-level uncertainty. Require p < 0.05 for the primary paired comparison in each set. Treat repeated generations as one task, stratify by repository and report leave-one-repository-out sensitivity. If wins reverse when one repository is removed, hold. All other comparisons are exploratory.
- **Repair gate.** Report rescues, regressions, visible-only passes, unused budget, incremental input/output and solved tasks per minute. A zero retry count provides no estimate. Do not enable repair as part of the gateway.
- **Service gate.** Replay paired C1, C8 and C16 at least three blocks per load and cache state with at least 100 completed or failed requests per arm per cell. Track arrival to first visible answer separately from first byte, startup, queue and total. Report failures, token usage, cache distribution, CPU, RSS, I/O and owner saturation. Require at least baseline solved tasks per minute and p95 visible latency at most 1.05 times baseline per cell. Compare ordinary traffic with feature off against ordinary traffic under concurrent opt-in load at the same offered aggregate rate. Require zero new ordinary failures and the same latency bound. Hold on unknowns or intervals crossing gates. Use resampling by paired block with at least ten blocks before using intervals for launch. Three blocks are a screen.
- **Safety gate.** Zero cross-scope disclosure, stale dispatch, altered alias, unvalidated side effects, extra inference, leaked handles or source-bearing telemetry. Any violation stops the experiment. A missing counter or unsupported route holds that integration. Passing gates permits an operator decision only.

These sample sizes and thresholds are design choices, not fitted performance claims. In the worst case the two quality sets alone permit 1,440 initial trajectories and up to 47,185,920 generated tokens including shared-budget branches if each original arm plus its branch consumes the ceiling. At an illustrative 200 generated tokens/s that is 65.5 hours of serial generation before prefill and testing. Schedule separate authorized windows. Use six separate calibration tasks first, then stop after the first decision set if it fails. Profile the small calibration set before committing to the full load matrix.

## Phase 1 offline workflow

```console
anvil-serving eval benchmark context-study --manifest study.json
```

The command previews calibration. Select `--stage decision` or
`--stage replication` to inspect another stage without sending requests. Keep
the manifest and per-attempt evidence private. The manifest contains two
members, `cases` and `binding`. Each case uses the fields of
`benchmarking.context_study.StudyCase`, with UTF-8 strings for source file
values and half-open byte offsets for evidence. The binding follows
`benchmarking.context_study_runner.LocalBinding` with a nested
`context.authority.Destination`. Pin the independent harness, tool policy,
sampling, runner, cache protocol and counter in the controls digest. The
preview binds the stage, order, destination and packing policy to the
registration. Input is capped at 64 MiB. The command has no network transport.

The in-process runner requires a trusted adapter for a separately commissioned
isolated local endpoint. Its preflight must attest the approved digest,
current stage prerequisites, identity, no redirects, and a passing model
preflight. The adapter must enforce tool isolation, aggregate usage, timeout
and cache protocol before each call. Report native prompt counts in
`usage.input_by_turn` in request order, including repeated history and
feedback. The first must match the packed request and their sum must equal
`usage.input` and stay within 16,384 tokens. Report aggregate `usage.output`
and `usage.reads` as well. Provide a separate executable scorer. No general URL,
shell runner, automatic repair or gateway endpoint is supplied. The tests
use deterministic stand-ins. A fake counter cannot qualify a chat template.

### Current decision and calibration limits

**Hold.** The offline fixtures establish the evaluation contract only. No
measured utility, service parity, or second-client need follows from these
tests. Require independent review and explicit owner approval separately for
a live window, gateway development and rollout. Do not proceed from a
passing report automatically.

1. Review the actual collection, grants, frozen fixtures, counters, grader and
   endpoint. Confirm a protected evidence location and an idle window.
2. Start with six calibration tasks. Four arms and three attempts allow 72
   trajectories per cache state, at most 1,179,648 input and 2,359,296 output
   tokens. Stop on missing usage, identity or count drift, contention,
   budget violations or a safety incident. Investigate before resuming.
3. Review calibration before the first decision set. Stop on a failed first
   set. Require replication, the ordinary traffic comparison, isolation checks
   and a documented second client before reconsidering the shared gateway.

`benchmarking.context_decision.decide` consumes the private attempt rows,
frozen registrations, both cache bindings, independent gate results and
reviewed service bounds. Its interval describes the win fraction among
discordant tasks. Service bounds come from a separate paired-block analysis.
A partial packet can show completed cells while holding the decision.
Unknown incident counts remain unknown. Even the strongest result only
qualifies for owner review.

### Separate calibration and explicit tool review

`context_study_runner.calibration_preview("calibration")` returns the complete
ordered protocol for a controlled Chat Completions harness. Each slot indexes
one frozen task. The order rotates arms as in the study driver and alternates
which cache state goes first. Each family contributes two tasks. A trajectory
may contain multiple model calls. U has zero reads. B receives the locked
native v1 pack once, O receives owner evidence once, and both keep exactly A's
ordinary tools and permissions.

`calibration_preview("development")` is a separate proposal. Compare A with I
on the same nine development tasks (three per family) in the Pi lab and the
controlled chat harness. Only I adds indexed search and scoped reads. Neither
arm gets an initial pack. Three repeats in each cache state are a planning
assumption for this comparison. Obtain a distinct window and scope. Never
pool the two experiments or feed exploratory results to the decision gate.

| Window, both cache states | Attempts | Input limit | Generated limit | Usable reads | Serial attempt deadlines |
| --- | ---: | ---: | ---: | ---: | ---: |
| Calibration U/A/B/O | 144 | 2,359,296 | 4,718,592 | 648 | 24 hours |
| Proposed development A/I | 216 | 3,538,944 | 7,077,888 | 1,296 | 36 hours |

The preview multiplies the six-read allowance across all slots in
`total.reads` (864 for calibration). `max_tool_reads` excludes U. Deadlines
exclude preparation, restoration and evidence review. Obtain a supported
wall, memory and protected storage forecast for the whole window.

Use `context_decision.review_calibration(experiment, observations)` for a
private, offline review. Missing inputs produce a hold. The complete synthetic
example in `tests/test_context_calibration.py` defines the receipt fields.
In a trusted coordinator, pass `reviewed_preflight_sha256` from independent
review of the canonical observations. For completed attempts also pass
`rows` and the separately reviewed `reviewed_results_sha256` over canonical
`[preflight_digest, rows]`. These hashes detect drift. The coordinator must
authenticate the independent sources outside this API. Never accept approval
pins from a harness, model or manifest, or mint them from unreviewed inputs.

Review the ordered registration pins, provider lock, common tools and spending
controls, measured local binding, exact grants, independent black-box executable
grader and control outcomes. The scope digest binds the window to that review.
Use Unix seconds for the sample, validity lease and window boundaries. The
preflight must still be valid when starting. Require a reconciled multi-turn
native probe, attributed device and host cache traces and uninterrupted load
monitoring. A quiet sample or matching template length cannot establish these.

Only a separately authorized adapter may run the schedule. It must recheck
live grants and binding before disclosure, enforce isolation and resource
limits continuously, stop immediately on any hard incident or missing usage,
preserve incomplete attempts, and restore and verify the original state.
The offline review cannot enforce those actions. The earlier single-cache
driver alone lacks the required receipts. Keep every counted body, terminal
usage and independent outcome private. Each turn charges its full prompt and
completion including reasoning and arguments. Reads count results introduced
on that turn. The first call and every U call have zero reads. A continuation
can also introduce zero reads. Record absolute start milliseconds, elapsed milliseconds,
tool availability, before/after recall, selection errors and control failures.

Keep preflight cache conditioning separate from attempt traces. For attempts
that reached inference, report disjoint device and host reused tokens within
the aggregate prompt count. Require zero reuse for cold and positive reuse for
warm. A missing B/O pack, input limit or no-fit refusal before dispatch
counts as a failed attempt. Require an empty turn list and a pinned trace
with zero reused tokens in both cache states. Count only attempts that
reached inference in `cache_observations`. With no such attempts,
`reused_tokens` is unknown. Denial, revocation, identity change or an
isolation incident stops the run and holds the report.

Review reports per-client, cache and arm costs and majority solves. Latency
uses nearest ranks only when the sample supports at least one observation in
the upper tail. Linear scaling of measured calibration time and bytes to one
decision set omits overhead and variation across tasks. Require an independent
capacity review before any reservation. Missing results remain unknown.
The reviewer sends zero requests, never grants eligibility to the gateway
and cannot authorize a run or a subsequent study.


### Local harness contracts

Standalone harnesses can opt into two finalization interfaces. The built-in
study driver enables neither automatically.
`benchmarking.turn_budget.finalize_turn` prepares a bounded, request-local
copy of chat history for a repository task. The SWE adapter uses
`benchmarking.swe_finalization.finalization_notice` for a text reminder
about explicit patch submission. Neither helper submits a patch or changes
the shared router. Keep the corresponding harness and reminder policy
pinned when comparing attempts.

Study adapters must supply grants whose serialized result envelope (manifest,
epoch, expiry, nonce and JSON framing, excluding the records array) fits the
256 bytes reserved at registration. The runner checks this limit before
dispatch and binds the limit to the approval digest.

### Offline inventory admission building block

A trusted fixture author calls `validate_inventory` or `freeze_inventory`
directly in the isolated preparation environment. The CLI preview does
not execute inventory controls. Keep fixture data, approved identities and
receipts private. Review them again when a bound runtime or runner changes.

`InventoryEntry` adds private issue-family, permission, historical review,
ordinary-tool, task-test and control artifact pins around `StudyCase`.
`validate_inventory` requires all five split names, disjoint declared issue
families, revision families and source trees, valid evidence ranges, and the
built-in `OfflineInventoryVerifier`. Its inputs include material keyed by task,
independently approved permission and history digests bound to task, source,
resolved local root, revisions, tools and controls; a local Git fixture;
content-addressed artifacts, and visible test pins. It compares every source
byte with the complete committed tree, or an explicitly approved projection
of regular Git blobs, and requires the input to precede the fix. The caller must independently review that the permission applies to that
source and that the historical input has no equivalent future fix.

Admission captures immutable copies of source, prompt and artifact bytes before
verification, and uses those same copies for the freeze digest. Prompt bytes
must match their pin. Exact protected artifact bytes are rejected in every
eligible source tree and prompt; semantic answer leakage still requires
independent review.

The synthetic adapter retains its single-JSON-file fixed-checker path. A
separate non-root Linux-only repository adapter applies pinned UTF-8 replacement maps
across an approved set of files. It executes independently pinned Python tests
inside Bubblewrap with isolated network, PID and user namespaces, read-only
source and runtime, no host home or Git history, no inherited environment, and
fresh source material for every test. The entire interpreter/runtime file map
and sandbox binary are pinned. Runtime files are copied from explicitly supplied
bytes; no host runtime directory is exposed. Temporary storage is capped at
8 MiB, address space at 512 MiB, CPU at five seconds, wall time at ten seconds,
and process creation is disabled. Missing isolation or an import/crash/timeout
fails closed. The runner must return both its dedicated status and a matching
single-run completion receipt after the check finishes. A premature exit,
even with the expected status, leaves the check unreachable. A failed
assertion has its own status and receipt. The receipt detects accidental
early exits in trusted code.

The trusted offline verifier can also grade a separate bounded diagnosis JSON
submission without inserting synthetic files into the eligible source. Correct
controls must pass visible and hidden checks; plausible faulty controls must
pass visible checks and fail a hidden check. Structured-answer checks do not
by themselves prove a historical behavior reproduction. Test authors and
independent reviewers must establish that distinction. This runner is for
trusted offline fixture controls; it is not a general live scorer for adversarial
agent programs, and its hidden tests must never become agent/provider inputs.

The wrong-effect control must propose a distinct plan using defined actions.
An unknown action or a duplicate of the visible-fault plan cannot establish
that the hidden checks detect a wrong effect.

Real transaction fixtures use pinned `named-actions/v2` definitions. Plans select
reviewed domain action IDs; callers cannot choose write targets, values or
preconditions. Bounded operations use typed preconditions and fixed set, copy or
integer-add effects over existing state. The verifier enforces permitted action
IDs and protected fields at every effect, so an unauthorized write followed by
restoration still fails. Hidden grading compares the complete expected state,
including unchanged fields, and records the action/field trace. Negative mode
accepts only an independently registered abstention reason and unchanged state;
effectful substitutes and unsupported guesses fail. Action names alone do not
prove domain fidelity: curators and independent reviewers must validate the
semantics against actual task evidence. Earlier compare-and-set and direct-state
checkers remain available for old synthetic fixtures without implying that those
fixtures qualify as domain transactions.

`validate_inventory` returns a digest of admitted registrations and rejects
exact protected bytes, including changed whole-file patch controls, across
source trees and prompts. A deletion-derived replacement may already be a
substring of its own unfixed target; only that source-path self-match is exempt.
The same replacement in another file, another task, a prompt, or an exact
file/evidence match still fails. Visible test pins must be disjoint from all
protected hidden checks and control artifacts across the inventory. Missing
runtime or transaction prerequisites fail closed without selecting an older
adapter. Diagnosis submissions require an empty workspace edit boundary.
Permission and history digests bind the projection, runtime, submission mode,
simulator, tests, controls and the exact bytes of `context_inventory.py`,
including all local graders and shared helpers. Use a trusted installation
whose readable UTF-8 Python source (at most 1 MiB) matches the loaded module
and stays immutable throughout preparation. Bytecode-only installs cannot
issue or verify approvals. Any source change requires fresh permission and
history approvals and a new inventory freeze. Semantic leakage,
related historical fixes and representativeness still require independent review.
`freeze_inventory` additionally applies the complete calibration and held-out
study size and balance rules. Keep materials and review records private. These
building blocks alone do not qualify a real corpus or establish pilot readiness.


Projected historical cases additionally require a canonical
`context-ordinary-tools/v1` participant contract, separately pinned from the
scorer runtime or action ABI. It binds the implementation of literal,
case-sensitive UTF-8 source search (128 query bytes, 64 ordered non-overlapping
matches) and exact authorized-path reads (4 KiB per call), plus the applicable
bounded patch, diagnosis or named-action proposal interface. The tools operate
only on the approved byte map and never expand access to a checkout. Admission
checks exact contract bytes, refuses extra capabilities, and probes actual read
content and search results for every case. Each case validates one immutable
source map and probes every file. Protected artifact digests are authenticated
once per inventory before scanning source files and prompts; deletion exemptions
remain confined to their exact owning task and path. Patch proposals are limited
to 256 KiB per UTF-8 replacement and 8 MiB of aggregate JSON bytes; diagnosis
and named-action proposals are limited to 64 KiB. Admission checks the raw byte
limit before parsing and refuses excessive JSON nesting. The outcome records
the contract pin and probe counts. Projected tool tasks require named-actions/v2; the earlier
synthetic adapters remain separate. Contract review is required in addition to
scorer and source approval. These offline probes do not constitute a live
harness integration or a model call.
