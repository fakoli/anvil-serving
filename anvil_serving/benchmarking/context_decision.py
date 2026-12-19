"""Summarize protected evidence for human review. Never activates any feature."""

from __future__ import annotations

from collections import Counter, defaultdict
from math import comb, isfinite, sqrt

from .context_study_runner import preview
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
