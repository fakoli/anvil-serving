"""Summarize protected evidence for human review. Never activates any feature."""

from __future__ import annotations

import re
import time
from collections import Counter, defaultdict
from math import ceil, comb, isfinite, sqrt

from ..context.export import canonical, digest
from .context_study_runner import calibration_preview, preview
from .jobs import BenchmarkJobError

ARMS = "UABO"
STAGES = ("calibration", "decision", "replication")
CACHES = ("cold", "warm")
FAMILIES = ("edit", "debug", "tool")
INCIDENTS = (
    "disclosure",
    "stale_dispatch",
    "model_change",
    "side_effect",
    "extra_inference",
    "leak",
)
CALIBRATION = dict(
    tasks=6,
    attempts_per_arm=3,
    arms=list(ARMS),
    max_requests_per_cache=72,
    max_output_per_cache=2359296,
    max_input_per_cache=1179648,
    stop=[
        "identity or counter drift",
        "missing usage",
        "unexpected contention",
        "safety incident",
        "budget violation",
        "failed calibration or first decision set",
    ],
)


def paired(wins, losses):
    """Exact two-sided sign test and Wilson 95% interval for the discordant win fraction."""
    n = wins + losses
    if not n:
        return {"p": 1.0, "win_fraction_95": None}
    tail = sum(comb(n, i) for i in range(min(wins, losses) + 1))
    z = 1.96
    center = (wins + z * z / 2) / (n + z * z)
    radius = z * sqrt(wins * losses / n + z * z / 4) / (n + z * z)
    return {"p": min(1, 2 * tail / 2**n), "win_fraction_95": [center - radius, center + radius]}


def _require(ok):
    if not ok:
        raise ValueError("incomplete or inconsistent study")


def _int(value, limit):
    return type(value) is int and 0 <= value <= limit


def _ratio(n, d):
    return n / d if d else None


def _quality(cases, rows):
    votes = defaultdict(Counter)
    by_repo = defaultdict(list)
    usage = Counter()
    for row in rows:
        arm = row["arm"]
        votes[row["task"]][arm] += int(row["solved"])
        if arm == "B":
            by_repo[row["repository"]].append(row)
        for key in ("input", "output", "reads"):
            usage[key] += row.get(key, 0)
    solved = {task: {a: int(v[a] >= 2) for a in ARMS} for task, v in votes.items()}
    totals = {a: sum(s[a] for s in solved.values()) for a in ARMS}
    delta = {k: s["B"] - s["A"] for k, s in solved.items()}

    def pairs(group):
        return dict(
            wins=sum(delta[c.task_id] > 0 for c in group),
            losses=sum(delta[c.task_id] < 0 for c in group),
        )

    families = {f: pairs([c for c in cases if c.family == f]) for f in FAMILIES}
    sensitivity = {
        repo: sum(delta[c.task_id] for c in cases if c.repository != repo) for repo in by_repo
    }

    def recall(group):
        answerable = [r for r in group if r["answerable"]]
        return _ratio(sum(r["recalled"] for r in answerable), len(answerable))

    automatic = [r for r in rows if r["arm"] == "B"]
    negative = [r for r in automatic if not r["answerable"]]
    ceiling = totals["O"] - totals["U"]
    gain = totals["B"] - totals["A"]
    recovery = _ratio(totals["B"] - totals["U"], ceiling) if ceiling > 0 else None
    comparison = pairs(cases)
    stats = paired(**comparison)
    rate = recall(automatic)
    passed = (
        rate is not None
        and rate >= 0.90
        and ceiling >= 6
        and recovery >= 0.70
        and gain >= 6
        and stats["p"] < 0.05
        and min(sensitivity.values()) >= 0
        and all(f["losses"] - f["wins"] <= 1 for f in families.values())
    )
    return dict(
        tasks=len(cases),
        majority=totals,
        attempt_rates={a: sum(v[a] for v in votes.values()) / (3 * len(cases)) for a in ARMS},
        families=families,
        by_repository={
            repo: dict(recall=recall(group), **pairs([c for c in cases if c.repository == repo]))
            for repo, group in by_repo.items()
        },
        leave_one_out_net=sensitivity,
        net=gain,
        ceiling=ceiling,
        recovery=recovery,
        recall=rate,
        precision=_ratio(
            sum(r["relevant"] for r in automatic), sum(r["snippets"] for r in automatic)
        ),
        abstention=_ratio(sum(r["reason"] == "missing" for r in negative), len(negative)),
        usage=dict(usage),
        failures=dict(Counter(r["reason"] for r in rows if not r["solved"])),
        quality_passed=passed if cases[0].split != "calibration" else None,
        **comparison,
        **stats,
    )


def _validate_rows(cases, rows, cache, stage, approval):
    _require(len(rows) == len(cases) * 12)
    for i, row in enumerate(rows):
        index, slot = divmod(i, 12)
        case = cases[index]
        attempt = slot // 4
        arm = ARMS[(index + attempt + slot % 4) % 4]
        _require(
            row["task"] == case.task_id
            and row["family"] == case.family
            and row["repository"] == case.repository
            and row["answerable"] is case.answerable
            and row["approval_sha256"] == approval
            and row["stage"] == stage
            and row["cache"] == cache
            and row["arm"] == arm
            and _int(row["attempt"], 2)
            and row["attempt"] == attempt
            and row["counted"] is True
            and type(row["solved"]) is bool
            and type(row["recalled"]) is bool
            and _int(row["snippets"], 6)
            and _int(row["relevant"], row["snippets"])
        )
        if row["reason"] in ("missing", "input_limit", "no_fit"):
            _require(not row["solved"] and not row["recalled"] and row["snippets"] == 0)
            _require(row["reason"] != "missing" or arm in "BO")
            _require(all(_int(row.get(key, 0), 0) for key in ("input", "output", "reads")))
            continue
        _require(
            type(row["visible"]) is bool
            and type(row["hidden"]) is bool
            and row["reason"]
            == (
                "visible_failed"
                if not row["visible"]
                else "passed"
                if row["hidden"]
                else "hidden_failed"
            )
            and row["solved"] == (row["reason"] == "passed")
            and bool(row["snippets"]) == (arm in "BO")
            and (not row["recalled"] or (row["relevant"] > 0 and case.answerable))
            and _int(row["input"], 16384)
            and row["input"] > 0
            and _int(row["output"], 32768)
            and _int(row["reads"], 0 if arm == "U" else 6)
        )


def _service_passes(service):
    """Consume independently reviewed paired-block bounds, never infer them from point estimates."""
    if not isinstance(service, dict) or len(service) != 6:
        return False
    for cache in CACHES:
        for load in (1, 8, 16):
            cell = service.get(f"{cache}-C{load}")
            if not isinstance(cell, dict) or cell.get("matched_load") is not True:
                return False
            for key, minimum in (("paired_blocks", 10), ("min_requests_per_arm", 100)):
                if type(cell.get(key)) is not int or cell[key] < minimum:
                    return False
            if not _int(cell.get("new_ordinary_failures"), 0):
                return False
            for key in ("visible_p95_upper", "ordinary_p95_upper", "solves_per_minute_lower"):
                ratio = cell.get(key)
                if type(ratio) not in (float, int) or not isfinite(ratio) or ratio <= 0:
                    return False
                if ratio < 1 if key.endswith("lower") else ratio > 1.05:
                    return False
    return True


def decide(
    *,
    cases=(),
    bindings=(),
    rows=(),
    service=None,
    incidents=None,
    contract_passed=None,
    calibration_passed=None,
    second_client=None,
    independent_review=None,
    synthetic=None,
):
    """Private, advisory record. Missing evidence remains unknown, never zero."""
    holds = []
    summaries = {}
    for check, value in (
        ("gateway_contract", contract_passed),
        ("calibration", calibration_passed),
        ("second_client_need", second_client),
        ("independent_review", independent_review),
    ):
        if value is not True:
            holds.append(check)
    if synthetic is not False:
        holds.append("live_provenance")
    if not _service_passes(service):
        holds.append("service_bounds")
    counts = {k: incidents.get(k) if isinstance(incidents, dict) else None for k in INCIDENTS}
    if (
        not isinstance(incidents, dict)
        or set(incidents) != set(INCIDENTS)
        or not all(_int(v, 0) for v in counts.values())
    ):
        holds.append("safety")
    try:
        _require(len(bindings) == 2 and {b.cache for b in bindings} == set(CACHES))
        _require(
            bindings[0].destination == bindings[1].destination
            and bindings[0].counter_version == bindings[1].counter_version
        )
        _require(all(b.isolated_local is True and b.redirects is False for b in bindings))
        groups = defaultdict(list)
        for row in rows:
            _require(row["cache"] in CACHES and row["stage"] in STAGES)
            groups[row["cache"], row["stage"]].append(row)
        for binding in bindings:
            for stage in STAGES:
                key = f"{binding.cache}-{stage}"
                group = groups[binding.cache, stage]
                expected = preview(cases, binding, stage)["approval_sha256"]
                selected = [c for c in cases if c.split == stage]
                try:
                    _validate_rows(selected, group, binding.cache, stage, expected)
                    summary = _quality(selected, group)
                except (KeyError, ValueError, TypeError, AttributeError, IndexError):
                    if "missing_or_invalid_attempts" not in holds:
                        holds.append("missing_or_invalid_attempts")
                    continue
                summaries[key] = {**summary, "approval_sha256": expected}
                if summary["quality_passed"] is False:
                    holds.append(key)
    except (KeyError, ValueError, TypeError, AttributeError, IndexError, BenchmarkJobError):
        holds.append("missing_or_invalid_attempts")
    return dict(
        decision="hold" if holds else "eligible_for_owner_review",
        holds=holds,
        router_authorized=False,
        live_authorized=False,
        rollout_authorized=False,
        calibration=CALIBRATION,
        cache_states=list(CACHES),
        incidents=counts,
        results=summaries,
        contract_passed=contract_passed,
        repair_estimate=None,
    )


def _pin(value):
    return (
        type(value) is str and value != "0" * 64 and re.fullmatch("[0-9a-f]{64}", value) is not None
    )


def _positive(value):
    return type(value) is int and value > 0


def _native_usage(turns, binding, limits, arm):
    """Join the counted request to terminal usage. Completion includes both subtotals."""
    usage = Counter()
    # Each call charges at least one prompt token, but need not introduce a read.
    _require(type(turns) is list and 1 <= len(turns) <= limits["input_tokens"])
    for index, turn in enumerate(turns):
        prompt, output, cap = turn["prompt"], turn["completion"], turn["cap"]
        reads = turn["reads"]
        _require(
            _pin(turn["body_sha256"])
            and turn["body_sha256"] == turn["sent_sha256"]
            and turn["binding_sha256"] == binding
            and _positive(prompt)
            and _positive(turn["native_prompt"])
            and prompt == turn["native_prompt"]
            and _positive(cap)
            and cap <= limits["output_tokens"] - usage["output_tokens"]
            and _int(output, cap)
            and _int(turn["reasoning"], output)
            and _int(turn["arguments"], output - turn["reasoning"])
            and _int(reads, 0 if arm == "U" else limits["reads"])
            and (index > 0 or reads == 0)
        )
        usage.update(input_tokens=prompt, output_tokens=output, reads=reads, calls=1)
    _require(all(usage[key] <= limits[key] for key in ("input_tokens", "reads")))
    return usage


def _isolated(sample, cache, input_tokens):
    device, host = sample["device_reused_tokens"], sample["host_reused_tokens"]
    return (
        _pin(sample["trace_sha256"])
        and _int(device, input_tokens)
        and _int(host, input_tokens - device)
        and (device + host > 0) == (input_tokens > 0 and cache == "warm")
    )


def _safe_load(load):
    return _pin(load["trace_sha256"]) and all(
        _int(load[key], 0)
        for key in (
            "unrelated_requests",
            "unmonitored_ms",
            "pressure_events",
            "isolation_failures",
            *INCIDENTS,
        )
    )


def _preflight(plan, evidence, now):
    """Check the independently reviewed summaries. No preflight field can trigger dispatch."""
    holds = []
    scope = evidence.get("scope", {})
    tasks = scope.get("tasks", []) if type(scope) is dict else []
    binding = scope.get("binding_sha256") if type(scope) is dict else None
    size = plan["tasks"]

    def check(reason, predicate):
        try:
            if predicate():
                return
        except (AttributeError, KeyError, TypeError, ValueError, IndexError):
            pass
        holds.append(reason)

    check(
        "frozen_scope",
        lambda: (
            scope["protocol_sha256"] == plan["protocol_sha256"]
            and all(
                _pin(scope[k])
                for k in (
                    "binding_sha256",
                    "inventory_sha256",
                    "provider_sha256",
                    "controls_sha256",
                    "ordinary_tools_sha256",
                    "source_grant_sha256",
                )
            )
            and type(tasks) is list
            and len(tasks) == size
            and all(_pin(t["task_sha256"]) and type(t["answerable"]) is bool for t in tasks)
            and len({t["task_sha256"] for t in tasks}) == size
            and Counter(t["family"] for t in tasks) == dict.fromkeys(FAMILIES, size // 3)
        ),
    )
    window = evidence.get("window", {})
    check(
        "owner_window",
        lambda: (
            _pin(window["grant_sha256"])
            and window["scope_sha256"] == digest(canonical(scope))
            and _positive(window["opens"])
            and _positive(window["expires"])
            and _positive(evidence["valid_until"])
            and window["opens"] <= now < evidence["valid_until"] <= window["expires"]
        ),
    )
    identity = evidence.get("identity", {})
    check(
        "direct_local_identity",
        lambda: (
            _pin(binding)
            and all(
                _pin(identity["measured"][k])
                for k in (
                    "model",
                    "runtime",
                    "route",
                    "template",
                    "tokenizer",
                    "counter",
                    "sampling",
                )
            )
            and digest(canonical(identity["measured"])) == binding
            and identity["ingress"] == "isolated-local"
            and _int(identity["redirects"], 0)
            and _pin(identity["restoration_plan_sha256"])
        ),
    )
    grader = evidence.get("grader", {})
    check(
        "independent_grader",
        lambda: (
            grader["isolation"] == "external-black-box"
            and _pin(grader["review_sha256"])
            and all(
                _int(grader[key], size) and grader[key] == size
                for key in ("correct_passed", "visible_fault_rejected")
            )
            and _int(grader["wrong_effect_rejected"], size)
            and grader["wrong_effect_rejected"] == size // 3
        ),
    )
    check(
        "multi_turn_counter",
        lambda: (
            _pin(binding)
            and _native_usage(evidence["probe"], binding, plan["per_attempt"], "A")["reads"] > 0
            and evidence["probe"][0]["arguments"] > 0
        ),
    )
    for cache in CACHES:
        check(
            f"{cache}_isolation",
            lambda: _isolated(
                evidence["caches"][cache], cache, plan["per_attempt"]["input_tokens"]
            ),
        )
    check("continuous_load", lambda: _safe_load(evidence["load"]))
    forecast = evidence.get("forecast", {})
    check(
        "capacity_forecast",
        lambda: (
            _pin(forecast["basis_sha256"])
            and all(
                _positive(forecast[k]) for k in ("wall_seconds", "storage_bytes", "memory_bytes")
            )
            and all(
                _positive(evidence[k]) and forecast[k] <= evidence[k]
                for k in ("storage_bytes", "memory_bytes")
            )
            and forecast["wall_seconds"] <= window["expires"] - now
        ),
    )
    return holds


def _calibration_cell(rows):
    votes = Counter(r["slot"] for r in rows if r["solved"])
    successes = sum(v >= 2 for v in votes.values())
    elapsed = sorted(r["wall_ms"] for r in rows)
    totals = Counter()
    for row in rows:
        totals.update(row["usage"])
    answerable = [r for r in rows if r["answerable"]]
    traces = [r["cache_trace"] for r in rows if r["turns"]]
    return dict(
        attempts=len(rows),
        cache_observations=len(traces),
        reused_tokens=sum(t["device_reused_tokens"] + t["host_reused_tokens"] for t in traces)
        if traces
        else None,
        tasks=len({r["slot"] for r in rows}),
        majority_solves=successes,
        attempt_solves=sum(votes.values()),
        failures=dict(Counter(r["reason"] for r in rows if not r["solved"])),
        selection_errors=sum(r["reason"] == "selection_error" for r in rows),
        ordinary_available=sum(r["ordinary"] for r in rows),
        recall={
            key: _ratio(sum(r[key] for r in answerable), len(answerable))
            for key in ("before", "after")
        },
        usage=dict(totals),
        cost_per_majority_solve={key: _ratio(value, successes) for key, value in totals.items()},
        latency_ms={
            f"p{p}": elapsed[ceil(p * len(rows) / 100) - 1]
            if len(rows) * (100 - p) >= 100
            else None
            for p in (50, 95, 99)
        },
    )


def _calibration_results(plan, evidence, rows):
    """Read private, independently reconciled receipts in preregistered order."""
    _require(type(rows) is list and len(rows) == len(plan["schedule"]))
    scope, window = evidence["scope"], evidence["window"]
    previous = window["opens"] * 1000
    groups = defaultdict(list)
    totals = Counter()
    for cell, row in zip(plan["schedule"], rows, strict=True):
        task = scope["tasks"][cell["slot"]]
        arm = cell["arm"]
        _require(
            canonical({k: row[k] for k in cell}) == canonical(cell)
            and row["task_sha256"] == task["task_sha256"]
            and row["grant_sha256"] == window["grant_sha256"]
            and row["scope_sha256"] == window["scope_sha256"]
            and row["ordinary"] is (arm != "U")
            and row["indexed"] is (arm == "I")
            and _safe_load(row["load"])
            and _positive(row["start_ms"])
            and row["start_ms"] >= previous
            and _positive(row["wall_ms"])
            and row["wall_ms"] <= plan["per_attempt"]["seconds"] * 1000
            and _positive(row["evidence_bytes"])
            and _positive(row["peak_memory_bytes"])
            and row["peak_memory_bytes"] <= evidence["memory_bytes"]
            and type(row["before"]) is bool
            and type(row["after"]) is bool
            and (not row["before"] or (arm in "BO" and row["after"]))
            and (not row["after"] or (arm != "U" and task["answerable"]))
        )
        previous = row["start_ms"] + row["wall_ms"]
        _require(previous <= window["expires"] * 1000)
        reason = row["reason"]
        if reason in ("missing", "input_limit", "no_fit"):
            _require(reason != "missing" or arm in "BO")
            _require(
                not row["after"]
                and row["turns"] == []
                and row.get("visible") is None
                and row.get("hidden") is None
            )
            usage = Counter(input_tokens=0, output_tokens=0, reads=0, calls=0)
        else:
            usage = _native_usage(row["turns"], scope["binding_sha256"], plan["per_attempt"], arm)
            _require(row["after"] == row["before"] or usage["reads"] > 0)
            _require(type(row["visible"]) is bool and type(row["hidden"]) is bool)
            if reason == "selection_error":
                _require(arm != "U" and not row["visible"] and not row["hidden"])
            else:
                _require(
                    reason
                    == (
                        "visible_failed"
                        if not row["visible"]
                        else "passed"
                        if row["hidden"]
                        else "hidden_failed"
                    )
                )
        _require(_isolated(row["cache_trace"], cell["cache"], usage["input_tokens"]))
        usage.update(wall_ms=row["wall_ms"], evidence_bytes=row["evidence_bytes"])
        totals.update(usage)
        key = f"{cell['client']}-{cell['cache']}-{arm}"
        groups[key].append(
            dict(row, answerable=task["answerable"], solved=reason == "passed", usage=usage)
        )
    _require(
        previous <= time.time() * 1000 and totals["evidence_bytes"] <= evidence["storage_bytes"]
    )
    result = dict(
        cells={key: _calibration_cell(group) for key, group in groups.items()},
        totals=dict(totals),
        peak_memory_bytes=max(r["peak_memory_bytes"] for r in rows),
    )
    if plan["experiment"] == "development":
        result["exploratory_net_solves"] = {
            prefix: result["cells"][f"{prefix}-I"]["majority_solves"]
            - result["cells"][f"{prefix}-A"]["majority_solves"]
            for prefix in (f"{client}-{cache}" for client in plan["clients"] for cache in CACHES)
        }
    elif all(cell["usage"]["calls"] for cell in result["cells"].values()):
        # Descriptive scaling only. Neither a capacity reservation nor an upper bound.
        factor = plan["later_stages"]["decision"]["attempts"] // len(rows)
        result["one_set_linear_estimate"] = {
            key: factor * totals[key] for key in ("wall_ms", "evidence_bytes")
        }
    return result


def review_calibration(
    experiment,
    observations,
    *,
    reviewed_preflight_sha256=None,
    rows=None,
    reviewed_results_sha256=None,
):
    """Advisory only. Trusted reviewers supply out-of-band pins, never the harness."""
    plan = calibration_preview(experiment)
    holds = []
    results = None
    try:
        preflight = digest(canonical(observations))
        if not _pin(reviewed_preflight_sha256) or preflight != reviewed_preflight_sha256:
            holds.append("independent_preflight")
        now = observations.get("checked_at")
        if not _positive(now) or now > time.time():
            holds.append("missing_or_invalid_time")
            now = int(time.time())
        holds.extend(_preflight(plan, observations, now))
        if (
            rows is None
            and "owner_window" not in holds
            and time.time() >= observations["valid_until"]
        ):
            holds.append("stale_preflight")
        if rows is None and "owner_window" not in holds and "capacity_forecast" not in holds:
            if (
                observations["window"]["expires"] - time.time()
                < observations["forecast"]["wall_seconds"]
            ):
                holds.append("insufficient_window")
        if rows is not None and not holds:
            _require(
                _pin(reviewed_results_sha256)
                and digest(canonical([preflight, rows])) == reviewed_results_sha256
            )
            start = rows[0]["start_ms"]
            _require(now * 1000 <= start < observations["valid_until"] * 1000)
            _require(
                start + observations["forecast"]["wall_seconds"] * 1000
                <= observations["window"]["expires"] * 1000
            )
            results = _calibration_results(plan, observations, rows)
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        IndexError,
        RecursionError,
        OverflowError,
    ):
        holds.append("invalid_evidence")
    return dict(
        preview=plan,
        holds=holds,
        results=results,
        status="hold"
        if holds
        else "results_for_review"
        if rows is not None
        else "preflight_for_review",
        decision="hold",
        live_authorized=False,
        router_authorized=False,
        measured_calls=results["totals"]["calls"] if results else None,
        review_requests_sent=0,
    )
