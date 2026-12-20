"""Offline command and in-process driver for a separately commissioned local harness."""

from __future__ import annotations

import argparse
import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from ..context.authority import Destination
from ..context.export import ContextError, canonical, digest
from ..context.packing import PACK_POLICY, prepare
from ..context.search import Result, excerpt, search
from ..operator_output import CommandResult, OperatorError
from .context_study import (
    ORACLE_ENVELOPE_BYTES,
    EvidenceRange,
    StudyCase,
    _ARMS,
    _ATTEMPTS,
    _LIMITS,
    _STAGES,
    freeze_study,
    oracle_ranges,
    score_attempt,
)
from .jobs import BenchmarkJobError

ORACLE_POLICY = "coalesce-adjacent-split-full-lines-4096-continuous-recall-v3"


def calibration_preview(experiment):
    """Offline envelopes for two separately commissioned windows. Slots index frozen tasks."""
    if experiment == "calibration":
        count, clients, arms = _STAGES["calibration"], ["chat-harness"], list(_ARMS)
    elif experiment == "development":
        count, clients, arms = 9, ["chat-harness", "pi-lab"], ["A", "I"]
    else:
        raise ContextError("unknown_experiment")

    def limits(attempts):
        return {"attempts": attempts, **{k: v * attempts for k, v in _LIMITS.items()}}

    schedule = []
    for slot in range(count):
        for attempt in range(_ATTEMPTS):
            offset = slot + attempt
            for client in reversed(clients) if slot % 2 else clients:
                warm_first = (slot // 2 + attempt + clients.index(client)) % 2
                for cache in ("warm", "cold") if warm_first else ("cold", "warm"):
                    for index in range(len(arms)):
                        schedule.append(
                            dict(
                                slot=slot,
                                attempt=attempt,
                                client=client,
                                cache=cache,
                                arm=arms[(offset + index) % len(arms)],
                            )
                        )
    plan = dict(
        schema="context-calibration/v1",
        experiment=experiment,
        proposed=experiment == "development",
        clients=clients,
        tasks=count,
        arms=arms,
        attempts_per_arm=_ATTEMPTS,
        cache_states=["cold", "warm"],
        per_attempt=dict(_LIMITS),
        per_cache=limits(len(schedule) // 2),
        total=limits(len(schedule)),
        max_tool_reads=sum(_LIMITS["reads"] for cell in schedule if cell["arm"] != "U"),
        ordinary_tools=[a for a in arms if a != "U"],
        indexed_tools=[a for a in arms if a == "I"],
        initial_pack={"B": "native-v1", "O": "owner"} if experiment == "calibration" else {},
        paid_api_allowed=False,
        schedule=schedule,
    )
    if experiment == "calibration":
        plan["later_stages"] = {
            stage: limits(size * len(arms) * _ATTEMPTS * 2)
            for stage, size in _STAGES.items()
            if stage != experiment
        }
    return {**plan, "protocol_sha256": digest(canonical(plan))}


def preview(cases, endpoint, stage="calibration"):
    plan = freeze_study(cases, controls_sha256=endpoint.controls_sha256)
    selection = plan["stages"][stage]
    binding = dict(
        endpoint=asdict(endpoint),
        study=plan["study_sha256"],
        policy=PACK_POLICY,
        retrieval="symbol-priority-v2",
        input_accounting="per-turn-v1",
        oracle_envelope_bytes=ORACLE_ENVELOPE_BYTES,
        oracle_policy=ORACLE_POLICY,
        read_budget={"limit": READ_LIMIT, "display": "tool-description-v1"},
        stage=stage,
        order=[c.task_id for c in cases if c.split == stage],
    )
    return {
        **plan,
        "stage": stage,
        "selection": selection,
        "packing": dict(PACK_POLICY),
        "approval_sha256": digest(canonical(binding)),
    }


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ContextError("duplicate_key")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="anvil-serving eval benchmark context-study", allow_abbrev=False
    )
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument(
        "--stage", choices=("calibration", "decision", "replication"), default="calibration"
    )
    args = parser.parse_args(argv)
    try:
        with args.manifest.open("rb") as stream:
            raw = stream.read(64 * 1024 * 1024 + 1)
        if len(raw) > 64 * 1024 * 1024:
            raise ContextError("manifest_size")
        spec = json.loads(raw, object_pairs_hook=_unique)
        if set(spec) != {"cases", "binding"}:
            raise ContextError("invalid_manifest")
        cases = []
        for item in spec["cases"]:
            item["source_files"] = {k: v.encode() for k, v in item["source_files"].items()}
            item["evidence"] = tuple(EvidenceRange(**label) for label in item["evidence"])
            cases.append(StudyCase(**item))
        config = spec["binding"]
        config["destination"] = Destination(**config["destination"])
        result = preview(cases, LocalBinding(**config), args.stage)
    except (
        BenchmarkJobError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
    ):
        return CommandResult(
            error=OperatorError("Invalid private study manifest.", code="invalid_context_study")
        )
    return CommandResult(data=result, human_stdout=json.dumps(result, indent=2) + "\n")


@dataclass(frozen=True)
class LocalBinding:
    destination: Destination
    controls_sha256: str
    counter_version: str
    cache: str
    isolated_local: bool
    redirects: bool


def _oracle(permit, case):
    def labelled(files):
        records = [
            excerpt(permit, path, files[path], start, end)
            for path, start, end in oracle_ranges(case)
        ]
        return Result(permit, tuple(records), len(records), False)

    return permit.evaluate(labelled)


READ_LIMIT = 6


def with_read_budget(chat, used_reads):
    """Render a fresh turn from the original tool definitions and actual completed reads."""
    if type(used_reads) is not int or not 0 <= used_reads <= READ_LIMIT:
        raise ContextError("invalid_usage")
    if "tools" not in chat:
        return chat
    remaining = READ_LIMIT - used_reads
    notice = f"Repository reads remaining: {remaining} of {READ_LIMIT} shared across searches and file reads. "
    notice += (
        "Each call costs one, including parallel calls. Stay within the remaining total. "
        "Answer as soon as you have enough evidence."
        if remaining
        else "Do not call repository tools again. Complete the task now."
    )
    tools = []
    for tool in chat["tools"]:
        function = tool["function"]
        if function["name"] in ("search", "search_repo", "read_file"):
            description = (function.get("description", "") + " " + notice).strip()
            tool = {**tool, "function": {**function, "description": description}}
        tools.append(tool)
    return {**chat, "tools": tools}


def _validate_usage(usage, pack, counter, elapsed, arm):
    if not isinstance(usage, dict) or any(
        type(usage.get(k)) is not int or not 0 <= usage[k] <= v
        for k, v in [
            ("input", 16384),
            ("output", 32768),
            ("reads", 0 if arm == "U" else READ_LIMIT),
        ]
    ):
        raise ContextError("invalid_usage")
    # The trusted adapter reports native prompt usage for every model call.
    # Only the first prompt has an independently packed body here.
    turns = usage.get("input_by_turn")
    if (
        not isinstance(turns, list)
        or not turns
        or len(turns) > usage["input"]
        or any(type(count) is not int or count <= 0 for count in turns)
        or (usage["reads"] and len(turns) == 1)
    ):
        raise ContextError("invalid_usage")
    if turns[0] != pack.final or sum(turns) != usage["input"]:
        counter.quarantined = True
        raise ContextError("count_drift")
    if elapsed > 600:
        raise ContextError("deadline")


def _evidence_coverage(records, labels):
    """Recall needs gap-free coverage. Count each overlapping final snippet once."""
    ordered = sorted(records, key=lambda record: record.start)

    def covered(label):
        cursor = label.start
        for record in ordered:
            if record.label == label.path and record.start <= cursor < record.end:
                cursor = record.end
                if cursor >= label.end:
                    return True
        return False

    relevant = sum(
        any(
            record.label == label.path and record.start < label.end and label.start < record.end
            for label in labels
        )
        for record in ordered
    )
    return bool(labels) and all(covered(label) for label in labels), relevant


def _attempt(case, arm, harness, binding, grade, row):
    start = time.monotonic()
    permit, counter, chat = harness.prepare(case.task_id, repository_access=arm != "U")
    if (
        len(Result(permit, (), 0, False).wire()) - len(b"[]") > ORACLE_ENVELOPE_BYTES
        or permit.grant.revision != case.revision
        or permit.grant.collection != case.repository
        or permit.grant.destination != binding.destination
        or counter.version != binding.counter_version
        or chat["max_tokens"] != 32768
        or digest(chat["messages"][-1]["content"].encode()) != case.prompt_sha256
        or not permit.evaluate(lambda files: files == case.source_files)
    ):
        raise ContextError("fixture_drift")
    lookup = None
    if arm == "B":

        def lookup(question):
            return search(permit, question)
    elif arm == "O":

        def lookup(question):
            return _oracle(permit, case)

    if arm != "U":
        chat = with_read_budget(chat, 0)
    pack = prepare(chat, permit, counter, lookup)
    if pack.final > 16384:
        raise ContextError("input_limit")

    recalled, relevant = _evidence_coverage(pack.records, case.evidence)
    row.update(
        recalled=recalled,
        relevant=relevant,
        snippets=len(pack.records),
        body_sha256=pack.sha256,
    )
    if harness.identity() != binding:
        raise ContextError("identity_changed")
    remaining = 600 - (time.monotonic() - start)
    if remaining <= 0:
        raise ContextError("deadline")
    reply = pack.dispatch(binding.destination, lambda body: harness.send(body, timeout=remaining))
    if reply.get("binding") != binding or harness.identity() != binding:
        raise ContextError("identity_changed")
    usage = reply.get("usage")
    _validate_usage(usage, pack, counter, time.monotonic() - start, arm)
    row.update({k: usage[k] for k in ("input", "output", "reads")})
    visible, hidden = grade(case, reply["answer"])
    row.update(
        visible=visible is True,
        hidden=hidden.keys() == set(case.hidden_checks) and all(v is True for v in hidden.values()),
    )
    row.update(
        score_attempt(
            case=case,
            arm=arm,
            retrieval="applied" if lookup else "not_requested",
            visible_passed=visible,
            hidden_results=hidden,
        )
    )


def run_stage(cases, stage, binding, harness, grade, evidence, *, approval_sha256, confirm=False):
    """Use only a trusted, externally provisioned direct adapter. Never resolve a URL from input."""
    plan = preview(cases, binding, stage)
    if (
        confirm is not True
        or approval_sha256 != plan["approval_sha256"]
        or binding.isolated_local is not True
        or binding.redirects is not False
        or binding.cache not in ("cold", "warm")
        or harness.identity() != binding
        or harness.preflight(approval_sha256, stage) != binding
    ):
        raise ContextError("preflight_required")
    selected = [c for c in cases if c.split == stage]
    rows = []
    with os.fdopen(os.open(evidence, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as log:
        for index, case in enumerate(selected):
            for attempt in range(3):
                arms = plan["arms"]
                offset = (index + attempt) % 4
                for arm in arms[offset:] + arms[:offset]:
                    row = dict(
                        task=case.task_id,
                        repository=case.repository,
                        family=case.family,
                        answerable=case.answerable,
                        stage=stage,
                        attempt=attempt,
                        arm=arm,
                        cache=binding.cache,
                        approval_sha256=approval_sha256,
                        counted=True,
                        solved=False,
                        reason="interrupted",
                        snippets=0,
                        relevant=0,
                        recalled=False,
                    )
                    stop = False
                    try:
                        _attempt(case, arm, harness, binding, grade, row)
                    except ContextError as exc:
                        code = str(exc)
                        row["reason"] = (
                            code
                            if code
                            in {
                                "missing",
                                "deadline",
                                "invalid_usage",
                                "input_limit",
                                "identity_changed",
                                "count_drift",
                                "denied",
                                "no_fit",
                            }
                            else "invalid_attempt"
                        )
                        stop = code not in {"missing", "no_fit", "input_limit"}
                    except Exception:
                        row["reason"] = "harness_failure"
                        stop = True
                    finally:
                        log.write(canonical(row) + b"\n")
                        log.flush()
                        os.fsync(log.fileno())
                        rows.append(row)
                    if stop:
                        raise ContextError(row["reason"])
    return rows


def correction_budget(
    *,
    enabled=False,
    visible_passed,
    side_effect_free,
    used_output,
    used_input,
    seconds_left,
    corrections=0,
):
    """Offline branch eligibility only. Hidden scores are never inputs."""
    if (
        enabled is True
        and visible_passed is False
        and side_effect_free is True
        and corrections == 0
        and type(used_output) is int
        and 0 <= used_output < 32768
        and type(used_input) is int
        and 0 <= used_input < 16384
        and 0 < seconds_left <= 600
    ):
        return 32768 - used_output
    return 0
