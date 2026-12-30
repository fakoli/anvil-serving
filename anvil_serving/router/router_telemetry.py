"""Safe, bounded operational views over the router decision-log snapshot.

Public decision-buffer views are independent of retained accounting. A
``DecisionLog`` is an in-memory ring buffer. Its optional record timestamps do
not make this retained snapshot a historical time window, so these functions
must not be presented as time-window statistics or monotonic counters.
"""
from __future__ import annotations

import math
import re
import threading
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Optional
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from .usage_store import (UsageError, UsageStore, AuthorityScope, _COUNTER_NAMES,
                          _USAGE_LABELS, _usage_labels, _utc)
from .decision_log import TokenDirection, TokenUsage

from .decision_log import safe_correlation, safe_gateway_request_id, summarize_decisions

DEFAULT_STATS_LIMIT = 100
MAX_STATS_LIMIT = 10_000
_SCOPE = "current_decision_log_buffer"
_MAX_MEASUREMENT = 1_000_000_000_000_000
_FINISH_REASONS = ("stop", "length", "tool_calls", "content_filter", "unknown")
_REPLICA_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_PRESSURE_FRESHNESS = ("fresh", "stale", "failed", "unknown")
_PRESSURE_SIGNAL = {"valid", "missing", "invalid"}
_MAX_REPLICA_PRESSURE_PPM = 2_000_000_000_000_000
_MAX_REPLICA_MEMBERS = 256


def _query_values(query: Mapping[str, Sequence[str]], name: str) -> list[str]:
    values = query[name]
    if isinstance(values, str):
        return [values]
    return [str(value) for value in values]


def _parse_query(query: Optional[Mapping[str, Sequence[str]]]) -> tuple[Optional[str], int]:
    if query is None:
        return None, DEFAULT_STATS_LIMIT
    supported = {"model", "limit"}
    if set(query) - supported:
        raise ValueError("unsupported query parameter")

    model: Optional[str] = None
    if "model" in query:
        values = _query_values(query, "model")
        if len(values) != 1:
            raise ValueError("model must be specified once")
        candidate = values[0].strip().lower()
        if safe_correlation(candidate) is None:
            raise ValueError("invalid model")
        model = candidate

    limit = DEFAULT_STATS_LIMIT
    if "limit" in query:
        values = _query_values(query, "limit")
        if len(values) != 1:
            raise ValueError("limit must be specified once")
        try:
            limit = int(values[0])
        except (TypeError, ValueError) as exc:
            raise ValueError("limit must be an integer") from exc
        if not 0 < limit <= MAX_STATS_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_STATS_LIMIT}")
    return model, limit


def _record_value(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        return record.get(name, default)
    return getattr(record, name, default)


def _route_matches(record: Any, model: Optional[str]) -> bool:
    if model is None:
        return True
    route = _record_value(record, "route")
    return isinstance(route, str) and route.strip().lower() == model


def _int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


def _percentile(values: Iterable[int], percentile: float) -> Optional[int]:
    """Return an exact observed nearest-rank percentile, or ``None`` without samples."""
    ordered = sorted(value for value in values if value > 0)
    if not ordered:
        return None
    index = max(math.ceil(percentile * len(ordered)) - 1, 0)
    return ordered[index]


def _nullable_duration(value: Any) -> Optional[int]:
    """Keep unknown phase measurements absent instead of converting them to zero."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= _MAX_MEASUREMENT else None


def _duration_summary(values: list[int]) -> dict[str, Any]:
    """Summarize observed nonnegative durations; zero is a real observation."""
    if not values:
        return {"samples": 0, "average": None, "p50": None, "p95": None}
    ordered = sorted(values)
    def percentile(percent: float) -> int:
        return ordered[max(math.ceil(percent * len(ordered)) - 1, 0)]
    return {
        "samples": len(ordered),
        "average": sum(ordered) / len(ordered),
        "p50": percentile(0.50),
        "p95": percentile(0.95),
    }


def _empty_aggregate() -> dict[str, Any]:
    return {
        "requests": {"total": 0, "succeeded": 0, "failed": 0},
        "tokens": {"prompt": 0, "completion": 0, "total": 0},
        "usage_sources": {
            field: {source: 0 for source in ("upstream", "estimated", "unknown")}
            for field in ("prompt", "completion")
        },
        "bytes": {"request": 0, "response": 0, "total": 0},
        "latency_ms": {"samples": 0, "average": None, "p50": None, "p95": None},
        "finish_reason_counts": {reason: 0 for reason in _FINISH_REASONS},
        "_latencies": [],
        "_readiness_checks": [],
        "_upstream_durations": [],
        "_first_content": [],
    }


def _add_record(aggregate: dict[str, Any], record: Mapping[str, Any]) -> None:
    requests = aggregate["requests"]
    requests["total"] += 1
    if record["served_tier"] != "-":
        requests["succeeded"] += 1
    else:
        requests["failed"] += 1

    prompt = _int(record["total_prompt_tokens"])
    completion = _int(record["total_completion_tokens"])
    aggregate["tokens"]["prompt"] += prompt
    aggregate["tokens"]["completion"] += completion
    aggregate["tokens"]["total"] += prompt + completion
    usage = record.get("usage")
    for field in ("prompt", "completion"):
        source = usage.get(f"{field}_source") if isinstance(usage, Mapping) else None
        if source not in ("upstream", "estimated"):
            source = "unknown"
        aggregate["usage_sources"][field][source] += 1

    request_bytes = _int(record["request_bytes"])
    response_bytes = _int(record["response_bytes"])
    aggregate["bytes"]["request"] += request_bytes
    aggregate["bytes"]["response"] += response_bytes
    aggregate["bytes"]["total"] += request_bytes + response_bytes

    latency = _int(record["latency_ms"])
    if latency:
        aggregate["_latencies"].append(latency)
    measurements = record.get("measurements", {})
    if not isinstance(measurements, Mapping):
        measurements = {}
    finish_reason = measurements.get("finish_reason")
    if not isinstance(finish_reason, str) or finish_reason not in _FINISH_REASONS:
        finish_reason = "unknown"
    aggregate["finish_reason_counts"][finish_reason] += 1
    for field, bucket in (
        ("readiness_check_ms", "_readiness_checks"),
        ("upstream_duration_ms", "_upstream_durations"),
        ("time_to_first_content_ms", "_first_content"),
    ):
        observed = _nullable_duration(measurements.get(field))
        if observed is not None:
            aggregate[bucket].append(observed)


def _finish_aggregate(aggregate: dict[str, Any]) -> dict[str, Any]:
    latencies = aggregate.pop("_latencies")
    latency = aggregate["latency_ms"]
    latency["samples"] = len(latencies)
    if latencies:
        latency["average"] = sum(latencies) / len(latencies)
        latency["p50"] = _percentile(latencies, 0.50)
        latency["p95"] = _percentile(latencies, 0.95)
    aggregate["readiness_check_ms"] = _duration_summary(
        aggregate.pop("_readiness_checks")
    )
    aggregate["upstream_duration_ms"] = _duration_summary(
        aggregate.pop("_upstream_durations")
    )
    aggregate["time_to_first_content_ms"] = _duration_summary(
        aggregate.pop("_first_content")
    )
    return aggregate


def aggregate_stats(
    records: Iterable[Any], query: Optional[Mapping[str, Sequence[str]]] = None,
) -> dict[str, Any]:
    """Build safe aggregate statistics for a bounded decision-log snapshot.

    ``model`` filters the public route alias and ``limit`` retains the most
    recent matching records. The returned ``scope`` is the current buffer, not a
    requested time range even when retained records carry creation timestamps.
    """
    model, limit = _parse_query(query)
    all_records = list(records)
    matching = [record for record in all_records if _route_matches(record, model)]
    selected = matching[-limit:]
    projection = summarize_decisions(selected, limit=max(len(selected), 1))["records"]

    totals = _empty_aggregate()
    routes: dict[str, dict[str, Any]] = {}
    for record in projection:
        _add_record(totals, record)
        route = record["route"]
        route_stats = routes.setdefault(route, _empty_aggregate())
        _add_record(route_stats, record)

    return {
        "object": "router_stats",
        "scope": _SCOPE,
        "available": len(all_records),
        "matching": len(matching),
        "count": len(projection),
        "limit": limit,
        "model": model,
        **_finish_aggregate(totals),
        "routes": {
            route: _finish_aggregate(route_stats)
            for route, route_stats in sorted(routes.items())
        },
    }


def find_request(records: Iterable[Any], request_id: str) -> dict[str, Any]:
    """Return the newest safe metadata projection for one correlation identifier.

    ``KeyError`` deliberately represents an invalid or absent identifier so a
    front door can return its normal not-found response without reflecting an
    unsafe caller-supplied value.
    """
    candidate = safe_correlation(request_id)
    if candidate is None:
        raise KeyError(request_id)
    snapshot = list(records)
    # The gateway-generated id is authoritative. Search it before accepting a
    # legacy caller id so an inbound correlation value cannot shadow a record.
    gateway_id = safe_gateway_request_id(candidate)
    if gateway_id is not None:
        for record in reversed(snapshot):
            if safe_gateway_request_id(_record_value(record, "gateway_request_id")) == gateway_id:
                return {
                    "object": "router_request",
                    "scope": _SCOPE,
                    "record": summarize_decisions((record,), limit=1)["records"][0],
                }
        # Reserve the generated namespace: a caller cannot impersonate an
        # absent/evicted gateway record by supplying its id as legacy lineage.
        raise KeyError(candidate)
    for record in reversed(snapshot):
        if safe_correlation(_record_value(record, "request_id")) == candidate:
            return {
                "object": "router_request",
                "scope": _SCOPE,
                "record": summarize_decisions((record,), limit=1)["records"][0],
            }
    raise KeyError(candidate)


def _prometheus_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _metric_lines(name: str, help_text: str, rows: list[tuple[str, Any]]) -> list[str]:
    lines = [f"# HELP {name} {help_text}", f"# TYPE {name} gauge"]
    for model, value in rows:
        rendered = 0 if value is None else value
        lines.append(f'{name}{{model="{_prometheus_label(model)}"}} {rendered}')
    return lines


def _request_metric_lines(rows: list[tuple[str, dict[str, Any]]]) -> list[str]:
    name = "anvil_router_decision_buffer_requests"
    lines = [
        f"# HELP {name} Current buffer request count by outcome",
        f"# TYPE {name} gauge",
    ]
    for model, aggregate in rows:
        for outcome, value in aggregate["requests"].items():
            lines.append(
                f'{name}{{model="{_prometheus_label(model)}",outcome="{outcome}"}} {value}'
            )
    return lines


def render_prometheus(
    records: Iterable[Any], query: Optional[Mapping[str, Sequence[str]]] = None,
) -> str:
    """Render current decision-buffer aggregates in Prometheus text format.

    Every metric is a gauge: ring-buffer eviction and router restarts can reduce
    the values, so monotonic counter semantics would be false.
    """
    stats = aggregate_stats(records, query)
    rows = [("", stats)] + list(stats["routes"].items())
    metrics = (
        ("anvil_router_decision_buffer_prompt_tokens", "Current buffer prompt tokens", "tokens.prompt"),
        ("anvil_router_decision_buffer_completion_tokens", "Current buffer completion tokens", "tokens.completion"),
        ("anvil_router_decision_buffer_request_bytes", "Current buffer request bytes", "bytes.request"),
        ("anvil_router_decision_buffer_response_bytes", "Current buffer response bytes", "bytes.response"),
        ("anvil_router_decision_buffer_latency_ms_average", "Current buffer average positive latency milliseconds", "latency_ms.average"),
        ("anvil_router_decision_buffer_latency_ms_p50", "Current buffer exact p50 positive latency milliseconds", "latency_ms.p50"),
        ("anvil_router_decision_buffer_latency_ms_p95", "Current buffer exact p95 positive latency milliseconds", "latency_ms.p95"),
        ("anvil_router_decision_buffer_latency_samples", "Current buffer positive latency sample count", "latency_ms.samples"),
        ("anvil_router_decision_buffer_readiness_check_ms_average", "Current buffer average readiness check milliseconds", "readiness_check_ms.average"),
        ("anvil_router_decision_buffer_readiness_check_ms_p50", "Current buffer exact p50 readiness check milliseconds", "readiness_check_ms.p50"),
        ("anvil_router_decision_buffer_readiness_check_ms_p95", "Current buffer exact p95 readiness check milliseconds", "readiness_check_ms.p95"),
        ("anvil_router_decision_buffer_readiness_check_samples", "Current buffer readiness check sample count", "readiness_check_ms.samples"),
        ("anvil_router_decision_buffer_upstream_duration_ms_average", "Current buffer average upstream duration milliseconds", "upstream_duration_ms.average"),
        ("anvil_router_decision_buffer_upstream_duration_ms_p50", "Current buffer exact p50 upstream duration milliseconds", "upstream_duration_ms.p50"),
        ("anvil_router_decision_buffer_upstream_duration_ms_p95", "Current buffer exact p95 upstream duration milliseconds", "upstream_duration_ms.p95"),
        ("anvil_router_decision_buffer_upstream_duration_samples", "Current buffer upstream duration sample count", "upstream_duration_ms.samples"),
        ("anvil_router_decision_buffer_time_to_first_content_ms_average", "Current buffer average first content delta milliseconds", "time_to_first_content_ms.average"),
        ("anvil_router_decision_buffer_time_to_first_content_ms_p50", "Current buffer exact p50 first content delta milliseconds", "time_to_first_content_ms.p50"),
        ("anvil_router_decision_buffer_time_to_first_content_ms_p95", "Current buffer exact p95 first content delta milliseconds", "time_to_first_content_ms.p95"),
        ("anvil_router_decision_buffer_time_to_first_content_samples", "Current buffer first content delta sample count", "time_to_first_content_ms.samples"),
    )
    lines = _request_metric_lines(rows)
    for name, help_text, path in metrics:
        keys = path.split(".")
        values = []
        for model, aggregate in rows:
            value: Any = aggregate
            for key in keys:
                value = value[key]
            values.append((model, value))
        lines.extend(_metric_lines(name, help_text, values))
    return "\n".join(lines) + "\n"


def render_process_prometheus(started_at: float, buffer_capacity: Optional[int]) -> str:
    """Render restart-detectability gauges (ADR-0033).

    ``anvil_router_process_start_time_seconds`` lets scrapers mask or annotate
    the resets every buffer gauge legitimately undergoes on restart, and the
    buffer capacity exposes when eviction saturation makes the snapshot a
    trailing window rather than a session total.
    """
    lines = [
        "# HELP anvil_router_process_start_time_seconds Unix time the router process started.",
        "# TYPE anvil_router_process_start_time_seconds gauge",
        "anvil_router_process_start_time_seconds %.3f" % float(started_at),
    ]
    if buffer_capacity is not None:
        lines += [
            "# HELP anvil_router_decision_buffer_capacity Maximum records the decision ring buffer retains.",
            "# TYPE anvil_router_decision_buffer_capacity gauge",
            "anvil_router_decision_buffer_capacity %d" % buffer_capacity,
        ]
    return "\n".join(lines) + "\n"


def _bounded_int(value: object, lower: int, upper: int) -> bool:
    return type(value) is int and lower <= value <= upper


def _capacity_replica_group(row: object):
    """Return one strict capacity group or None; never coerce hostile values."""
    if type(row) is not dict:
        return None
    tier_id = row.get("id")
    admission = row.get("admission")
    metadata_members = row.get("members")
    if (
        type(tier_id) is not str
        or _REPLICA_ID.fullmatch(tier_id) is None
        or type(admission) is not dict
        or set(admission) != {
            "status", "state", "active_requests", "draining",
            "member_active_requests", "max_concurrency", "members",
        }
        or type(admission.get("status")) is not str
        or admission.get("status") != "available"
        or type(admission.get("state")) is not str
        or admission.get("state") not in {"admitting", "quiesced"}
        or type(admission.get("draining")) is not bool
        or type(admission.get("members")) is not list
        or type(metadata_members) is not list
        or not 2 <= len(admission["members"]) <= 16
        or len(metadata_members) != len(admission["members"])
        or not _bounded_int(admission.get("max_concurrency"), 1, (1 << 53) - 1)
        or not _bounded_int(admission.get("active_requests"), 0, (1 << 53) - 1)
        or admission["active_requests"] > admission["max_concurrency"]
        or admission["draining"]
        and (admission["state"] != "quiesced" or admission["active_requests"] == 0)
    ):
        return None
    active_map = admission.get("member_active_requests")
    if type(active_map) is not dict or len(active_map) != len(admission["members"]):
        return None
    projected = {}
    for member in admission["members"]:
        if type(member) is not dict or set(member) != {
            "id", "state", "active_requests", "max_concurrency", "draining",
        }:
            return None
        member_id = member.get("id")
        active = member.get("active_requests")
        ceiling = member.get("max_concurrency")
        draining = member.get("draining")
        if (
            type(member_id) is not str
            or _REPLICA_ID.fullmatch(member_id) is None
            or member_id in projected
            or type(member.get("state")) is not str
            or member.get("state") not in {"admitting", "quiesced"}
            or not _bounded_int(active, 0, 100_000)
            or not _bounded_int(ceiling, 1, 100_000)
            or active > ceiling
            or type(draining) is not bool
            or draining and (member["state"] != "quiesced" or active == 0)
            or type(active_map.get(member_id)) is not int
            or active_map[member_id] != active
        ):
            return None
        projected[member_id] = [active, ceiling]
    if set(active_map) != set(projected) or sum(row[0] for row in projected.values()) != admission["active_requests"]:
        return None
    telemetry = {}
    for member in metadata_members:
        if type(member) is not dict:
            return None
        member_id = member.get("id")
        freshness = member.get("freshness")
        pressure = member.get("pressure_ppm")
        if (
            type(member_id) is not str
            or member_id not in projected
            or member_id in telemetry
            or type(freshness) is not str
            or freshness not in _PRESSURE_FRESHNESS
            or type(member.get("requests_state")) is not str
            or member["requests_state"] not in _PRESSURE_SIGNAL
            or type(member.get("kv_state")) is not str
            or member["kv_state"] not in _PRESSURE_SIGNAL
            or freshness == "fresh"
            and not _bounded_int(pressure, 0, _MAX_REPLICA_PRESSURE_PPM)
            or freshness == "fresh"
            and (
                "invalid" in (member["requests_state"], member["kv_state"])
                or "valid" not in (member["requests_state"], member["kv_state"])
            )
            or freshness != "fresh" and pressure is not None
        ):
            return None
        telemetry[member_id] = (freshness, pressure)
    if set(telemetry) != set(projected):
        return None
    return tier_id, admission["active_requests"], admission["max_concurrency"], tuple(
        (member_id, *projected[member_id], *telemetry[member_id])
        for member_id in sorted(projected)
    )


def _replica_capacity_metric_lines(rows: object) -> list[str]:
    if type(rows) is not list:
        return []
    groups = []
    member_count = 0
    tier_ids = set()
    for row in rows:
        group = _capacity_replica_group(row)
        if group is None:
            continue
        if group[0] in tier_ids or member_count + len(group[3]) > _MAX_REPLICA_MEMBERS:
            continue
        groups.append(group)
        tier_ids.add(group[0])
        member_count += len(group[3])
    if not groups:
        return []
    specs = (
        ("anvil_router_replica_tier_active_requests", "Current active requests for a capacity replica tier"),
        ("anvil_router_replica_tier_max_concurrency", "Configured maximum concurrency for a capacity replica tier"),
        ("anvil_router_replica_member_active_requests", "Current active requests for a capacity replica member"),
        ("anvil_router_replica_member_max_concurrency", "Configured maximum concurrency for a capacity replica member"),
        ("anvil_router_replica_member_pressure_ppm", "Current fresh normalized pressure for a capacity replica member"),
        ("anvil_router_replica_member_pressure_freshness", "Current pressure freshness class for a capacity replica member"),
    )
    lines = []
    for name, help_text in specs:
        lines.extend((f"# HELP {name} {help_text}", f"# TYPE {name} gauge"))
        for tier_id, tier_active, tier_ceiling, members in groups:
            tier_label = _prometheus_label(tier_id)
            if name == specs[0][0]:
                lines.append(f'{name}{{tier="{tier_label}"}} {tier_active}')
            elif name == specs[1][0]:
                lines.append(f'{name}{{tier="{tier_label}"}} {tier_ceiling}')
            else:
                for member_id, active, ceiling, freshness, pressure in members:
                    labels = f'tier="{tier_label}",member="{_prometheus_label(member_id)}"'
                    if name == specs[2][0]:
                        lines.append(f"{name}{{{labels}}} {active}")
                    elif name == specs[3][0]:
                        lines.append(f"{name}{{{labels}}} {ceiling}")
                    elif name == specs[4][0] and pressure is not None:
                        lines.append(f"{name}{{{labels}}} {pressure}")
                    elif name == specs[5][0]:
                        for state in _PRESSURE_FRESHNESS:
                            lines.append(
                                f'{name}{{{labels},freshness="{state}"}} '
                                f'{1 if freshness == state else 0}'
                            )
    return lines


def render_capacity_prometheus(snapshot: Mapping[str, Any]) -> str:
    """Render safe per-alias model-capacity gauges from a capacity snapshot."""
    specs = (
        ("anvil_router_model_loaded", "Whether the configured model tier is ready", "loaded"),
        ("anvil_router_model_context_limit_tokens", "Configured model context limit", "capacity.context_limit_tokens"),
        ("anvil_router_model_kv_cache_capacity_tokens", "Measured model KV cache token capacity", "capacity.kv_cache_capacity_tokens"),
        ("anvil_router_model_image_limit", "Configured images per request", "multimodal.image_limit"),
        ("anvil_router_model_requests_running", "Live engine running requests", "live.requests_running"),
        ("anvil_router_model_requests_waiting", "Live engine waiting requests", "live.requests_waiting"),
        ("anvil_router_model_kv_cache_usage_fraction", "Live engine KV cache usage fraction", "live.kv_cache_usage_fraction"),
    )
    rows = snapshot.get("data", ())
    lines: list[str] = []
    for name, help_text, _path in specs:
        lines.extend((f"# HELP {name} {help_text}", f"# TYPE {name} gauge"))
        for row in rows if isinstance(rows, list) else ():
            if not isinstance(row, Mapping):
                continue
            tier_id = str(row.get("id") or "")
            aliases = row.get("aliases")
            if not isinstance(aliases, list):
                continue
            value: Any = row
            for key in _path.split("."):
                value = value.get(key) if isinstance(value, Mapping) else None
            if isinstance(value, bool):
                value = int(value)
            if not isinstance(value, (int, float)):
                continue
            for alias in aliases:
                if not isinstance(alias, str):
                    continue
                lines.append(
                    f'{name}{{model="{_prometheus_label(alias)}",'
                    f'tier="{_prometheus_label(tier_id)}"}} {value}'
                )
    lines.extend(_replica_capacity_metric_lines(rows))
    return "\n".join(lines) + ("\n" if lines else "")


__all__ = [
    "ADMISSION_REJECTION_REASONS",
    "DEFAULT_STATS_LIMIT",
    "E2E_LATENCY_BUCKETS",
    "MAX_STATS_LIMIT",
    "REDIRECT_REASONS",
    "REQUEST_OUTCOMES",
    "RouterMetrics",
    "TTFT_LATENCY_BUCKETS",
    "UNKNOWN_LABEL",
    "aggregate_stats",
    "classify_request_outcome",
    "find_request",
    "normalize_admission_rejection_reason",
    "normalize_outcome",
    "normalize_redirect_reason",
    "render_capacity_prometheus",
    "render_prometheus",
    "collect_usage_snapshot",
    "render_usage_prometheus",
    "UsageSnapshot",
]


# In-process monotonic front-door counters and histograms.
# Unlike DecisionLog buffer gauges, these survive ring-buffer eviction and
# reset only on process restart (paired with anvil_router_process_start_time_seconds).

UNKNOWN_LABEL = "unknown"
_SAFE_METRIC_LABEL_RE = re.compile(r"^[A-Za-z0-9._:/+@-]{1,128}$")
_MAX_METRIC_GROUPS = 256
_US_PER_SECOND = Decimal(1_000_000)
_MAX_DURATION_US = 86_400_000_000  # 24h ceiling per observation
_MAX_TOKEN_INCREMENT = _MAX_MEASUREMENT

REQUEST_OUTCOMES: tuple[str, ...] = (
    "served",
    "error",
    "rejected",
    "cancelled",
    "timeout",
    "unknown",
)
_REQUEST_OUTCOMES_SET = frozenset(REQUEST_OUTCOMES)

ADMISSION_REJECTION_REASONS: tuple[str, ...] = (
    "over_context",
    "media_admission_invalid_policy",
    "media_admission_image_limit",
    "media_admission_video_limit",
    "tools_unsupported",
    "quiesced",
    "unavailable",
    "upstream_metadata_unavailable",
    "unknown_model",
    "route_held",
    "unknown",
)
_ADMISSION_REJECTION_REASONS_SET = frozenset(ADMISSION_REJECTION_REASONS)

REDIRECT_REASONS: tuple[str, ...] = (
    "health_http",
    "health_transport",
    "identity_http",
    "identity_transport",
    "identity_malformed",
    "identity_mismatch",
    "identity_oversized",
    "upstream_metadata_context_missing",
    "upstream_metadata_identity_mismatch",
    "upstream_metadata_model_count",
    "upstream_metadata_model_invalid",
    "upstream_metadata_output_limit_conflict",
    "unavailable",
    "unknown",
)
_REDIRECT_REASONS_SET = frozenset(REDIRECT_REASONS)
_REDIRECT_REASON_FAMILIES: tuple[tuple[str, str], ...] = (
    ("health_http_", "health_http"),
    ("health_transport_", "health_transport"),
    ("identity_http_", "identity_http"),
    ("identity_transport_", "identity_transport"),
)

# Fixed Prometheus histogram buckets (seconds); +Inf is always appended on render.
TTFT_LATENCY_BUCKETS: tuple[float, ...] = (
    0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 120.0,
)
E2E_LATENCY_BUCKETS: tuple[float, ...] = (
    0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0,
)


def normalize_outcome(value: Any) -> str:
    """Return a bounded outcome label or ``UNKNOWN_LABEL``."""
    if isinstance(value, str):
        candidate = value.strip().lower()
        if candidate in _REQUEST_OUTCOMES_SET:
            return candidate
    return UNKNOWN_LABEL


def normalize_admission_rejection_reason(value: Any) -> str:
    """Return a bounded admission-rejection reason label or ``UNKNOWN_LABEL``."""
    if isinstance(value, str):
        candidate = value.strip().lower()
        if candidate in _ADMISSION_REJECTION_REASONS_SET:
            return candidate
    return UNKNOWN_LABEL


def normalize_redirect_reason(value: Any) -> str:
    """Return a bounded redirect reason label or ``UNKNOWN_LABEL``."""
    if isinstance(value, str):
        candidate = value.strip().lower()
        for prefix, normalized in _REDIRECT_REASON_FAMILIES:
            if candidate.startswith(prefix):
                return normalized
        if candidate in _REDIRECT_REASONS_SET:
            return candidate
    return UNKNOWN_LABEL


def classify_request_outcome(
    *, served: bool, reason: Any, workload_outcome: Any = None,
) -> str:
    """Map one terminal router lifecycle outcome to a bounded ``REQUEST_OUTCOMES`` enum."""
    if served:
        return "served"
    outcome_text = (
        str(workload_outcome.value if hasattr(workload_outcome, "value") else workload_outcome)
        .strip()
        .lower()
        if workload_outcome is not None
        else ""
    )
    reason_text = reason.strip().lower() if isinstance(reason, str) else ""
    if reason_text == "client_disconnected" or outcome_text in {"disconnected", "cancelled"}:
        return "cancelled"
    if outcome_text == "timeout":
        return "timeout"
    if reason_text in _ADMISSION_REJECTION_REASONS_SET or reason_text.startswith("media_admission_"):
        return "rejected"
    return "error"


def _sanitize_allowlist(values: Iterable[Any], *, lowercase: bool = False) -> frozenset[str]:
    result: set[str] = set()
    for item in values:
        if not isinstance(item, str):
            continue
        candidate = item.strip()
        if lowercase:
            candidate = candidate.lower()
        if _SAFE_METRIC_LABEL_RE.fullmatch(candidate):
            result.add(candidate)
    return frozenset(result)


def _extract_config_allowlists(config: Any) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    model_routes = getattr(config, "model_routes", None)
    tiers = getattr(config, "tiers", ())
    aliases: list[Any] = []
    if isinstance(model_routes, Mapping):
        aliases.extend(model_routes.keys())
    unavailable_redirects = getattr(config, "unavailable_redirects", None)
    if isinstance(unavailable_redirects, Mapping):
        aliases.extend(unavailable_redirects.keys())
        aliases.extend(unavailable_redirects.values())
    tier_ids: list[Any] = []
    models: list[Any] = []
    if isinstance(tiers, Iterable):
        for tier in tiers:
            tier_ids.append(getattr(tier, "id", None))
            models.append(getattr(tier, "model", None))
    return (
        _sanitize_allowlist(aliases, lowercase=True),
        _sanitize_allowlist(tier_ids, lowercase=False),
        _sanitize_allowlist(models, lowercase=False),
    )


def _to_nonnegative_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    if value <= 0:
        return 0
    return min(value, _MAX_TOKEN_INCREMENT)


def _to_nonnegative_us(seconds: Any) -> Optional[int]:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    micros = int(round(seconds * 1_000_000))
    return min(max(micros, 0), _MAX_DURATION_US)


def _format_bucket_bound(value: float) -> str:
    if value.is_integer():
        return str(int(value))
    return f"{value:g}"


def _format_seconds_us(value_us: int) -> str:
    if value_us <= 0:
        return "0"
    rendered = format(Decimal(value_us) / _US_PER_SECOND, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered or "0"


def _format_labels(pairs: Sequence[tuple[str, str]]) -> str:
    return ",".join(f'{name}="{_prometheus_label(value)}"' for name, value in pairs)


def _bucket_index(value_us: int, bounds_us: tuple[int, ...]) -> int:
    for index, bound_us in enumerate(bounds_us):
        if value_us <= bound_us:
            return index
    return len(bounds_us)


class RouterMetrics:
    """Thread-safe, in-process monotonic front-door Prometheus counters and histograms.

    Label cardinality is strictly bounded to configured ``alias``, ``tier``,
    and ``model`` allowlists plus fixed ``outcome`` and ``reason`` enums. Any
    unrecognized, empty, or unsafe value collapses to ``UNKNOWN_LABEL``.
    Caller subjects, credential identifiers, forwarded user headers, prompts,
    and completions are never accepted or emitted.
    """

    def __init__(
        self,
        *,
        allowed_aliases: Iterable[str] = (),
        allowed_tiers: Iterable[str] = (),
        allowed_models: Iterable[str] = (),
        max_groups: int = _MAX_METRIC_GROUPS,
    ) -> None:
        if isinstance(max_groups, bool) or not isinstance(max_groups, int) or max_groups < 1:
            raise ValueError("max_groups must be a positive integer")
        self._lock = threading.Lock()
        self._max_groups = max_groups
        self._allowed_aliases = _sanitize_allowlist(allowed_aliases, lowercase=True)
        self._allowed_tiers = _sanitize_allowlist(allowed_tiers, lowercase=False)
        self._allowed_models = _sanitize_allowlist(allowed_models, lowercase=False)
        self._ttft_bounds_us = tuple(int(round(bound * 1_000_000)) for bound in TTFT_LATENCY_BUCKETS)
        self._e2e_bounds_us = tuple(int(round(bound * 1_000_000)) for bound in E2E_LATENCY_BUCKETS)
        self._requests: dict[tuple[str, str, str, str], int] = {}
        self._redirects: dict[tuple[str, str, str, str], int] = {}
        self._admission_rejections: dict[tuple[str, str, str, str], int] = {}
        self._prompt_tokens: dict[tuple[str, str, str], int] = {}
        self._completion_tokens: dict[tuple[str, str, str], int] = {}
        # Each histogram stores [bin_0, ..., bin_n (+Inf), count, sum_us].
        self._ttft_hist: dict[tuple[str, str, str], list[int]] = {}
        self._e2e_hist: dict[tuple[str, str, str, str], list[int]] = {}

    @classmethod
    def from_config(cls, config: Any, *, max_groups: int = _MAX_METRIC_GROUPS) -> "RouterMetrics":
        """Create a ``RouterMetrics`` registry bounded to a ``RouterConfig``."""
        aliases, tiers, models = _extract_config_allowlists(config)
        return cls(
            allowed_aliases=aliases,
            allowed_tiers=tiers,
            allowed_models=models,
            max_groups=max_groups,
        )

    def update_allowed_labels(
        self,
        *,
        allowed_aliases: Iterable[str] = (),
        allowed_tiers: Iterable[str] = (),
        allowed_models: Iterable[str] = (),
    ) -> None:
        """Replace allowsets used for bounding subsequent observations."""
        aliases = _sanitize_allowlist(allowed_aliases, lowercase=True)
        tiers = _sanitize_allowlist(allowed_tiers, lowercase=False)
        models = _sanitize_allowlist(allowed_models, lowercase=False)
        with self._lock:
            self._allowed_aliases = aliases
            self._allowed_tiers = tiers
            self._allowed_models = models

    def update_allowed_labels_from_config(self, config: Any) -> None:
        """Replace allowsets from an updated ``RouterConfig`` snapshot."""
        aliases, tiers, models = _extract_config_allowlists(config)
        with self._lock:
            self._allowed_aliases = aliases
            self._allowed_tiers = tiers
            self._allowed_models = models

    @staticmethod
    def _bound_label(value: Any, allowed: frozenset[str], *, lowercase: bool = False) -> str:
        if not isinstance(value, str):
            return UNKNOWN_LABEL
        candidate = value.strip()
        if lowercase:
            candidate = candidate.lower()
        if candidate in allowed:
            return candidate
        return UNKNOWN_LABEL

    def _bounded_key(
        self,
        table: Mapping[tuple[str, ...], Any],
        key: tuple[str, ...],
        fallback: tuple[str, ...],
    ) -> tuple[str, ...]:
        if key in table or len(table) < self._max_groups:
            return key
        return fallback

    def _observe_histogram(
        self,
        table: dict[tuple[str, ...], list[int]],
        key: tuple[str, ...],
        fallback: tuple[str, ...],
        value_us: int,
        bounds_us: tuple[int, ...],
    ) -> None:
        target = self._bounded_key(table, key, fallback)
        entry = table.get(target)
        if entry is None:
            entry = [0] * (len(bounds_us) + 3)
            table[target] = entry
        entry[_bucket_index(value_us, bounds_us)] += 1
        entry[-2] += 1
        entry[-1] += value_us

    def record_request(
        self,
        *,
        alias: Any,
        tier: Any,
        model: Any,
        outcome: Any,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        e2e_seconds: Optional[float] = None,
        ttft_seconds: Optional[float] = None,
    ) -> None:
        """Record one completed or terminated request monotonically."""
        safe_outcome = normalize_outcome(outcome)
        prompt_inc = _to_nonnegative_int(prompt_tokens)
        completion_inc = _to_nonnegative_int(completion_tokens)
        e2e_us = _to_nonnegative_us(e2e_seconds)
        ttft_us = _to_nonnegative_us(ttft_seconds)
        with self._lock:
            safe_alias = self._bound_label(alias, self._allowed_aliases, lowercase=True)
            safe_tier = self._bound_label(tier, self._allowed_tiers)
            safe_model = self._bound_label(model, self._allowed_models)

            base_key = (safe_alias, safe_tier, safe_model)
            base_fallback = (UNKNOWN_LABEL, UNKNOWN_LABEL, UNKNOWN_LABEL)
            req_key = self._bounded_key(
                self._requests,
                (safe_alias, safe_tier, safe_model, safe_outcome),
                (UNKNOWN_LABEL, UNKNOWN_LABEL, UNKNOWN_LABEL, safe_outcome),
            )
            self._requests[req_key] = self._requests.get(req_key, 0) + 1

            if prompt_inc > 0:
                tok_key = self._bounded_key(self._prompt_tokens, base_key, base_fallback)
                self._prompt_tokens[tok_key] = self._prompt_tokens.get(tok_key, 0) + prompt_inc
            if completion_inc > 0:
                tok_key = self._bounded_key(self._completion_tokens, base_key, base_fallback)
                self._completion_tokens[tok_key] = self._completion_tokens.get(tok_key, 0) + completion_inc
            if e2e_us is not None:
                self._observe_histogram(
                    self._e2e_hist,
                    (safe_alias, safe_tier, safe_model, safe_outcome),
                    (UNKNOWN_LABEL, UNKNOWN_LABEL, UNKNOWN_LABEL, safe_outcome),
                    e2e_us,
                    self._e2e_bounds_us,
                )
            if ttft_us is not None:
                self._observe_histogram(
                    self._ttft_hist,
                    base_key,
                    base_fallback,
                    ttft_us,
                    self._ttft_bounds_us,
                )

    def record_redirect(
        self,
        *,
        alias: Any,
        tier: Any,
        model: Any,
        reason: Any,
    ) -> None:
        """Record one configured unavailable redirect monotonically."""
        safe_reason = normalize_redirect_reason(reason)
        with self._lock:
            safe_alias = self._bound_label(alias, self._allowed_aliases, lowercase=True)
            safe_tier = self._bound_label(tier, self._allowed_tiers)
            safe_model = self._bound_label(model, self._allowed_models)
            key = self._bounded_key(
                self._redirects,
                (safe_alias, safe_tier, safe_model, safe_reason),
                (UNKNOWN_LABEL, UNKNOWN_LABEL, UNKNOWN_LABEL, safe_reason),
            )
            self._redirects[key] = self._redirects.get(key, 0) + 1

    def record_admission_rejection(
        self,
        *,
        alias: Any,
        tier: Any,
        model: Any,
        reason: Any,
    ) -> None:
        """Record one admission/policy rejection monotonically."""
        safe_reason = normalize_admission_rejection_reason(reason)
        with self._lock:
            safe_alias = self._bound_label(alias, self._allowed_aliases, lowercase=True)
            safe_tier = self._bound_label(tier, self._allowed_tiers)
            safe_model = self._bound_label(model, self._allowed_models)
            key = self._bounded_key(
                self._admission_rejections,
                (safe_alias, safe_tier, safe_model, safe_reason),
                (UNKNOWN_LABEL, UNKNOWN_LABEL, UNKNOWN_LABEL, safe_reason),
            )
            self._admission_rejections[key] = self._admission_rejections.get(key, 0) + 1

    def snapshot(self) -> dict[str, Any]:
        """Return a detached plain-dict snapshot of all monotonic counters and histograms."""
        with self._lock:
            def copy_hist(
                table: Mapping[tuple[str, ...], list[int]],
                bounds: tuple[float, ...],
            ) -> dict[tuple[str, ...], dict[str, Any]]:
                out: dict[tuple[str, ...], dict[str, Any]] = {}
                for key, entry in sorted(table.items()):
                    cumulative = 0
                    buckets: dict[str, int] = {}
                    for index, bound in enumerate(bounds):
                        cumulative += entry[index]
                        buckets[_format_bucket_bound(bound)] = cumulative
                    cumulative += entry[len(bounds)]
                    buckets["+Inf"] = cumulative
                    out[key] = {
                        "buckets": buckets,
                        "count": entry[-2],
                        "sum_seconds": float(Decimal(entry[-1]) / _US_PER_SECOND),
                    }
                return out

            return {
                "requests_total": dict(sorted(self._requests.items())),
                "redirects_total": dict(sorted(self._redirects.items())),
                "admission_rejections_total": dict(sorted(self._admission_rejections.items())),
                "prompt_tokens_total": dict(sorted(self._prompt_tokens.items())),
                "completion_tokens_total": dict(sorted(self._completion_tokens.items())),
                "ttft_seconds": copy_hist(self._ttft_hist, TTFT_LATENCY_BUCKETS),
                "e2e_seconds": copy_hist(self._e2e_hist, E2E_LATENCY_BUCKETS),
            }

    @staticmethod
    def _render_histogram(
        lines: list[str],
        name: str,
        help_text: str,
        label_names: Sequence[str],
        table: Sequence[tuple[tuple[str, ...], tuple[int, ...]]],
        bounds: tuple[float, ...],
    ) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} histogram")
        le_labels = tuple(_format_bucket_bound(bound) for bound in bounds) + ("+Inf",)
        for key, entry in table:
            base_pairs = tuple(zip(label_names, key))
            cumulative = 0
            for index, le_value in enumerate(le_labels):
                cumulative += entry[index]
                labels = _format_labels((*base_pairs, ("le", le_value)))
                lines.append(f"{name}_bucket{{{labels}}} {cumulative}")
            base_labels = _format_labels(base_pairs)
            lines.append(f"{name}_sum{{{base_labels}}} {_format_seconds_us(entry[-1])}")
            lines.append(f"{name}_count{{{base_labels}}} {entry[-2]}")

    def render_prometheus(self, *, alias: Optional[str] = None) -> str:
        """Render all monotonic front-door counters and histograms in Prometheus text format."""
        alias_filter = alias.strip().lower() if isinstance(alias, str) else None
        with self._lock:
            def matches(key: tuple[str, ...]) -> bool:
                return alias_filter is None or key[0] == alias_filter

            requests = sorted((k, v) for k, v in self._requests.items() if matches(k))
            redirects = sorted((k, v) for k, v in self._redirects.items() if matches(k))
            rejections = sorted((k, v) for k, v in self._admission_rejections.items() if matches(k))
            prompt_tokens = sorted((k, v) for k, v in self._prompt_tokens.items() if matches(k))
            completion_tokens = sorted((k, v) for k, v in self._completion_tokens.items() if matches(k))
            ttft = sorted((k, tuple(v)) for k, v in self._ttft_hist.items() if matches(k))
            e2e = sorted((k, tuple(v)) for k, v in self._e2e_hist.items() if matches(k))

        lines: list[str] = []
        counter_specs = (
            (
                "anvil_router_requests_total",
                "Total routed requests handled by the front door by outcome.",
                ("alias", "tier", "model", "outcome"),
                requests,
            ),
            (
                "anvil_router_redirects_total",
                "Total configured unavailable redirects executed by the front door.",
                ("alias", "tier", "model", "reason"),
                redirects,
            ),
            (
                "anvil_router_admission_rejections_total",
                "Total requests rejected before dispatch by admission or policy checks.",
                ("alias", "tier", "model", "reason"),
                rejections,
            ),
            (
                "anvil_router_prompt_tokens_total",
                "Total prompt tokens accounted for served or upstream-reported requests.",
                ("alias", "tier", "model"),
                prompt_tokens,
            ),
            (
                "anvil_router_completion_tokens_total",
                "Total completion tokens accounted for served or streamed requests.",
                ("alias", "tier", "model"),
                completion_tokens,
            ),
        )
        for name, help_text, label_names, rows in counter_specs:
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} counter")
            for key, value in rows:
                labels = _format_labels(tuple(zip(label_names, key)))
                lines.append(f"{name}{{{labels}}} {value}")

        self._render_histogram(
            lines,
            "anvil_router_ttft_seconds",
            "Time to first content or stream event in seconds.",
            ("alias", "tier", "model"),
            ttft,
            TTFT_LATENCY_BUCKETS,
        )
        self._render_histogram(
            lines,
            "anvil_router_e2e_seconds",
            "End-to-end front-door request duration in seconds.",
            ("alias", "tier", "model", "outcome"),
            e2e,
            E2E_LATENCY_BUCKETS,
        )
        return "\n".join(lines) + "\n"


# Protected usage uses committed accounting, never the public decision buffer.

_USAGE_PREFIX = "anvil_router_usage_"
_USAGE_BYTES = 2 * 1024 * 1024
_USAGE_GLOBALS = (
    "snapshot_timestamp_seconds", "snapshot_revision", "available", "coverage_epoch_timestamp_seconds",
    "coverage_complete", "coverage_gap_intervals", "coverage_start_timestamp_seconds", "coverage_end_timestamp_seconds",
    "represented_groups", "omitted_groups", "series_budget", "groups_budget", "unresolved_requests",
    "accounting_failures", "owner_unknown_runs", "export_complete", "export_bytes", "float_precision_safe",
    "freshness_limit_seconds", "retained_detail_start_timestamp_seconds",
)


@dataclass(frozen=True, slots=True)
class UsageSnapshot:
    # Only bounded immutable fixed projections cross into the renderer.
    groups: tuple
    globals: tuple

    def __post_init__(self):
        if type(self.groups) is not tuple or len(self.groups) > 256 or type(self.globals) is not tuple or len(self.globals) != 20:
            raise UsageError("accounting_invalid")
        seen = set()
        for group in self.groups:
            if type(group) is not tuple or len(group) != 4:
                raise UsageError("accounting_invalid")
            labels, counts, active, at = group
            if (type(labels) is not tuple or len(labels) != 16 or any(type(v) is not str or len(v.encode("utf-8")) > 2048 for v in labels)
                    or labels in seen or type(counts) is not tuple or len(counts) != len(_COUNTER_NAMES)
                    or any(type(v) is not int or v < 0 for v in counts) or type(active) is not int or active < 0
                    or type(at) not in (int, float) or not math.isfinite(at)):
                raise UsageError("accounting_invalid")
            seen.add(labels)
        if any(v is not None and (type(v) not in (int, float) or not math.isfinite(v) or v < 0) for v in self.globals):
            raise UsageError("accounting_invalid")
        budget = self.globals[_USAGE_GLOBALS.index("series_budget")]
        if type(budget) is not int or not 41 <= budget <= 8192:
            raise UsageError("accounting_invalid")


def _usage_timestamp(value):
    if value is None:
        return None
    return datetime.fromisoformat(_utc(value).replace("Z", "+00:00")).timestamp()


def collect_usage_snapshot(store, active_registry, now, series_budget=8192, *, domain_id=None, authority_scope=None):
    """Authorized coherent ledger/owned-registry read; no cache or owner inference."""
    if type(series_budget) is not int or not 41 <= series_budget <= 8192:
        raise UsageError("accounting_invalid")
    if type(store) is not UsageStore or active_registry is None or domain_id is None:
        raise UsageError("accounting_unavailable")
    if type(now) is not datetime or now.tzinfo is None or now.utcoffset() is None:
        raise UsageError("accounting_invalid")
    timestamp = now.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    if authority_scope is not None and (type(authority_scope) is not AuthorityScope or authority_scope.domain_id != domain_id):
        raise UsageError("accounting_unavailable")
    try:
        revision, entries, omitted_active = active_registry.usage_snapshot()
        metadata, retained = store._usage_metrics_snapshot(domain_id=domain_id, authority_scope=authority_scope, collected_at=timestamp)
        groups = {labels: [counts, 0, at] for labels, counts, at in retained}
        for entry in entries:
            start = entry.usage_start
            usage = TokenUsage(input=TokenDirection(applicability=start.input_applicability),
                               output=TokenDirection(applicability=start.output_applicability))
            labels = _usage_labels(store._dimensions(start, usage, domain_id, "active"))
            at = entry.updated_at.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
            if at > timestamp:
                raise UsageError("accounting_unavailable")
            group = groups.setdefault(labels, [tuple(0 for _ in _COUNTER_NAMES), 0, at])
            group[1] += 1
            group[2] = max(group[2], at)
        if active_registry.usage_snapshot()[0] != revision:
            raise UsageError("accounting_unavailable")
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError):
        raise UsageError("accounting_unavailable") from None
    budget = min(256, (series_budget - 20) // 21)
    total = len(groups)
    selected = tuple((labels, counts, active, _usage_timestamp(at))
                     for labels, (counts, active, at) in sorted(groups.items())[:budget])
    known = omitted_active == 0
    values = {
        "snapshot_timestamp_seconds": _usage_timestamp(timestamp), "snapshot_revision": metadata["snapshot_revision"],
        "available": int(metadata["available"]), "coverage_epoch_timestamp_seconds": metadata["coverage_epoch_timestamp_seconds"],
        "coverage_complete": int(metadata["coverage_complete"]), "coverage_gap_intervals": len(metadata["coverage_gaps"]),
        "coverage_start_timestamp_seconds": _usage_timestamp(metadata["covered_range"]["from_utc"]),
        "coverage_end_timestamp_seconds": _usage_timestamp(metadata["covered_range"]["to_utc"]),
        "represented_groups": len(selected), "omitted_groups": total - len(selected) if known else None,
        "series_budget": series_budget, "groups_budget": budget, "unresolved_requests": metadata["unresolved_requests"],
        "accounting_failures": metadata["accounting_failures"], "owner_unknown_runs": metadata["owner_unknown_runs"],
        "export_complete": int(known and total == len(selected)), "export_bytes": 0,
        "float_precision_safe": 1, "freshness_limit_seconds": 30,
        "retained_detail_start_timestamp_seconds": _usage_timestamp(metadata["retained_scope"]["detail_floor_utc"]),
    }
    return UsageSnapshot(selected, tuple(values[n] for n in _USAGE_GLOBALS))


def _usage_group_block(group):
    labels, counts, active, at = group
    label_text = ",".join(f'{name}="{_prometheus_label(value)}"' for name, value in zip(_USAGE_LABELS, labels))
    counters = dict(zip(_COUNTER_NAMES, counts))
    lines = []
    def sample(name, value, extra=""):
        lines.append(f'{_USAGE_PREFIX}{name}{{{label_text}{extra}}} {value}')
    sample("requests_total", counters["requests"])
    sample("attempts_total", counters["attempts"])
    for direction in ("input", "output"):
        extra = f',direction="{direction}"'
        source = labels[_USAGE_LABELS.index(direction + "_source")]
        applicable = labels[_USAGE_LABELS.index(direction + "_applicability")] == "applicable"
        if applicable and source in {"measured", "estimated"}:
            sample("tokens_total", counters[source + "_" + direction], extra)
        for name, counter in (("unknown_requests_total", "unknown_"), ("partial_requests_total", "partial_"),
                              ("not_applicable_requests_total", "not_applicable_")):
            sample(name, counters[counter + direction + "_requests"], extra)
    sample("active_requests", active)
    sample("last_activity_timestamp_seconds", at)
    for bound, le in ((100, "0.1"), (1000, "1"), (5000, "5"), (30000, "30"),
                      (120000, "120"), (900000, "900"), (None, "+Inf")):
        sample("latency_seconds_bucket", counters["latency_le_inf" if bound is None else f"latency_le_{bound}_ms"], f',le="{le}"')
    sample("latency_seconds_sum", Decimal(counters["latency_sum_ms"]) / 1000)
    sample("latency_seconds_count", counters["latency_count"])
    return ("\n".join(lines) + "\n").encode("utf-8")


def render_usage_prometheus(snapshot):
    """Complete deterministic group blocks; exact decimal integers stay intact."""
    if type(snapshot) is not UsageSnapshot or len(snapshot.globals) != 20:
        raise UsageError("accounting_invalid")
    values = dict(zip(_USAGE_GLOBALS, snapshot.globals))
    specs = (("requests_total", "counter"), ("attempts_total", "counter"), ("tokens_total", "counter"),
             ("unknown_requests_total", "counter"), ("partial_requests_total", "counter"),
             ("not_applicable_requests_total", "counter"), ("active_requests", "gauge"),
             ("last_activity_timestamp_seconds", "gauge"), ("latency_seconds", "histogram"))
    header = "".join(f"# HELP {_USAGE_PREFIX}{name} Protected observed usage.\n# TYPE {_USAGE_PREFIX}{name} {kind}\n" for name, kind in specs).encode()
    blocks = [_usage_group_block(group) for group in snapshot.groups]
    def body():
        gauges = "".join(f"# TYPE {_USAGE_PREFIX}{name} gauge\n{_USAGE_PREFIX}{name} {'NaN' if values[name] is None else values[name]}\n" for name in _USAGE_GLOBALS).encode()
        return header + b"".join(blocks) + gauges
    while True:
        values["represented_groups"] = len(blocks)
        removed = len(snapshot.groups) - len(blocks)
        original_omitted = snapshot.globals[_USAGE_GLOBALS.index("omitted_groups")]
        values["omitted_groups"] = None if original_omitted is None else original_omitted + removed
        if removed:
            values["export_complete"] = 0
        exported = snapshot.groups[:len(blocks)]
        values["float_precision_safe"] = int(all(v <= 2**53 for _, counts, active, _ in exported for v in (*counts, active))
                                              and all(type(v) is not int or v <= 2**53 for v in values.values()))
        values["export_bytes"] = 0
        for _ in range(8):  # Decimal width settles within a few iterations below 2 MiB.
            raw = body()
            if len(raw) == values["export_bytes"]:
                break
            values["export_bytes"] = len(raw)
        else:
            raise UsageError("accounting_unavailable")
        if len(raw) <= _USAGE_BYTES:
            samples = sum(not line.startswith(b"#") for line in raw.splitlines())
            if samples > values["series_budget"]:
                raise UsageError("accounting_unavailable")
            return raw
        if not blocks:
            raise UsageError("accounting_unavailable")
        blocks.pop()
