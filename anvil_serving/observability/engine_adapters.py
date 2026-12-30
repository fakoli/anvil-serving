"""Unified stdlib-only engine telemetry adapter registry.

Translates raw Prometheus exposition text from supported serving engine
families (``vllm``, ``sglang``, ``flare``, ``llamacpp``, ``tensorfold``,
``ignis``, and readiness-only ``none``) into canonical ``anvil_engine_*``
records and explicit ``anvil_engine_metric_capability`` coverage maps.

Design invariants:
- Pure Python standard library; no network I/O or print side effects.
- Absent metrics are never coerced to zero.
- Conflicting engine namespaces, unexpected model labels, and ambiguous
  multi-model payloads fail closed to ``unknown`` with no emitted values.
- Single logical scheduler aggregation retains TP/PP rank-zero samples only;
  divergent duplicate samples for one scheduler fail that metric to ``unknown``.
- Ratios are bounded to ``[0.0, 1.0]``; derived ratios require strictly
  positive denominators and ``numerator <= denominator``.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

MAX_METRICS_BYTES = 1024 * 1024
MAX_LINE_LENGTH = 16 * 1024
MAX_SCHEDULER_COUNT = 256
MAX_HISTOGRAM_BUCKETS = 128

ENGINE_FAMILIES: tuple[str, ...] = (
    "vllm",
    "sglang",
    "flare",
    "llamacpp",
    "tensorfold",
    "ignis",
    "none",
)

CAPABILITY_METRIC_NAME = "anvil_engine_metric_capability"

_ENGINE_PREFIXES: tuple[tuple[str, str], ...] = (
    ("vllm:", "vllm"),
    ("sglang:", "sglang"),
    ("flare_", "flare"),
    ("llamacpp:", "llamacpp"),
    ("tensorfold:", "tensorfold"),
    ("ignis:", "ignis"),
    ("ignis_", "ignis"),
)

_IGNORED_EXACT_NAMES: frozenset[str] = frozenset({"up", "target_info"})
_IGNORED_PREFIXES: tuple[str, ...] = (
    "process_",
    "python_",
    "promhttp_",
    "go_",
    "http_",
    "runtime_",
    "jvm_",
    "node_",
    "scrape_",
)

_FAMILY_NORMALIZE_RE = re.compile(
    r"^(vllm|sglang|llamacpp|llama\.cpp|llama-cpp|flare|hyperflare|tensorfold|ignis|none)"
    r"(?:$|[-+@:/_])"
)
_METRIC_LINE_RE = re.compile(
    r"^(?P<name>[A-Za-z_:][A-Za-z0-9_:]*)"
    r"(?:\{(?P<labels>[^}]*)\})?\s+"
    r"(?P<value>[-+]?(?:(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?|[Ii][Nn][Ff])|[Nn][Aa][Nn])"
    r"(?:\s+[-+]?[0-9]+)?$"
)
_LABEL_PAIR_RE = re.compile(
    r'\s*(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*"(?P<value>(?:[^"\\]|\\.)*)"\s*(?:,|$)'
)


class MetricCapabilityState(str, Enum):
    """Normalized availability state for one canonical engine metric."""

    EXPOSED = "exposed"
    NOT_EXPOSED = "not_exposed"
    UNSUPPORTED = "unsupported"
    NOT_YET_OBSERVED = "not_yet_observed"
    UNKNOWN = "unknown"


CAPABILITY_STATES: tuple[str, ...] = tuple(state.value for state in MetricCapabilityState)


@dataclass(frozen=True, slots=True)
class CanonicalMetricSpec:
    """Definition of one canonical ``anvil_engine_*`` metric."""

    name: str
    kind: str  # "gauge" | "counter" | "histogram"
    aggregation: str  # "sum" | "avg" | "histogram"
    unit: str
    is_ratio: bool = False
    description: str = ""


CANONICAL_METRIC_SPECS: tuple[CanonicalMetricSpec, ...] = (
    # Request lifecycle & scheduler queues
    CanonicalMetricSpec(
        "anvil_engine_requests_running",
        "gauge",
        "sum",
        "requests",
        description="Active or inflight requests on the serving engine.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_requests_waiting",
        "gauge",
        "sum",
        "requests",
        description="Queued or waiting requests on the serving engine.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_requests_completed_total",
        "counter",
        "sum",
        "requests",
        description="Completed requests counter.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_requests_cancelled_total",
        "counter",
        "sum",
        "requests",
        description="Cancelled requests counter.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_requests_failed_total",
        "counter",
        "sum",
        "requests",
        description="Failed requests counter.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_preemptions_total",
        "counter",
        "sum",
        "events",
        description="Scheduler request preemptions counter.",
    ),
    # Token counts & throughput
    CanonicalMetricSpec(
        "anvil_engine_input_tokens_total",
        "counter",
        "sum",
        "tokens",
        description="Total input/prompt tokens processed.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_output_tokens_total",
        "counter",
        "sum",
        "tokens",
        description="Total output/generated tokens emitted.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_decode_tokens_total",
        "counter",
        "sum",
        "tokens",
        description="Total decode-phase tokens generated.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_generation_throughput_tokens_per_second",
        "gauge",
        "sum",
        "tokens_per_second",
        description="Estimated generation throughput in tokens per second.",
    ),
    # KV cache utilization and token splits
    CanonicalMetricSpec(
        "anvil_engine_kv_cache_usage_ratio",
        "gauge",
        "avg",
        "ratio",
        is_ratio=True,
        description="Fraction of KV cache currently in use (0.0 to 1.0).",
    ),
    CanonicalMetricSpec(
        "anvil_engine_kv_cache_total_tokens",
        "gauge",
        "sum",
        "tokens",
        description="Total KV cache capacity in tokens.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_kv_cache_free_tokens",
        "gauge",
        "sum",
        "tokens",
        description="Free KV cache capacity in tokens.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_kv_cache_cached_tokens",
        "gauge",
        "sum",
        "tokens",
        description="Cached reusable KV tokens.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_kv_cache_request_tokens",
        "gauge",
        "sum",
        "tokens",
        description="KV tokens actively held by in-flight requests.",
    ),
    # Prefix cache & multimodal cache
    CanonicalMetricSpec(
        "anvil_engine_prefix_cache_queries_total",
        "counter",
        "sum",
        "queries",
        description="Prefix cache lookup count.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_prefix_cache_hits_total",
        "counter",
        "sum",
        "hits",
        description="Prefix cache hit count.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_prefix_cache_hit_ratio",
        "gauge",
        "avg",
        "ratio",
        is_ratio=True,
        description="Prefix cache hit ratio (0.0 to 1.0).",
    ),
    CanonicalMetricSpec(
        "anvil_engine_prefix_cache_lookup_tokens_total",
        "counter",
        "sum",
        "tokens",
        description="Total tokens queried in the prefix cache.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_prefix_cache_reused_tokens_total",
        "counter",
        "sum",
        "tokens",
        description="Total tokens reused from the prefix cache.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_prefix_cache_reuse_ratio",
        "gauge",
        "avg",
        "ratio",
        is_ratio=True,
        description="Ratio of reused tokens to looked-up prefix cache tokens.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_multimodal_cache_queries_total",
        "counter",
        "sum",
        "queries",
        description="Multimodal cache lookup count.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_multimodal_cache_hits_total",
        "counter",
        "sum",
        "hits",
        description="Multimodal cache hit count.",
    ),
    # Latency histograms
    CanonicalMetricSpec(
        "anvil_engine_ttft_seconds",
        "histogram",
        "histogram",
        "seconds",
        description="Time to first token latency histogram.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_e2e_seconds",
        "histogram",
        "histogram",
        "seconds",
        description="End-to-end request latency histogram.",
    ),
    CanonicalMetricSpec(
        "anvil_engine_itl_seconds",
        "histogram",
        "histogram",
        "seconds",
        description="Inter-token latency histogram.",
    ),
)

CANONICAL_SPECS_BY_NAME: Mapping[str, CanonicalMetricSpec] = {
    spec.name: spec for spec in CANONICAL_METRIC_SPECS
}
CANONICAL_METRICS: tuple[str, ...] = tuple(spec.name for spec in CANONICAL_METRIC_SPECS)

# Reverse mapping for legacy router/model_capacity.py consumers.
_LEGACY_CAPACITY_KEYS: Mapping[str, str] = {
    "anvil_engine_requests_running": "requests_running",
    "anvil_engine_requests_waiting": "requests_waiting",
    "anvil_engine_kv_cache_usage_ratio": "kv_cache_usage_fraction",
    "anvil_engine_preemptions_total": "preemptions_total",
    "anvil_engine_multimodal_cache_queries_total": "multimodal_cache_queries_total",
    "anvil_engine_multimodal_cache_hits_total": "multimodal_cache_hits_total",
    "anvil_engine_output_tokens_total": "generation_tokens_total",
    "anvil_engine_generation_throughput_tokens_per_second": "generation_throughput_tokens_per_second",
    "anvil_engine_prefix_cache_queries_total": "prefix_cache_queries_total",
    "anvil_engine_prefix_cache_hits_total": "prefix_cache_hits_total",
    "anvil_engine_prefix_cache_hit_ratio": "prefix_cache_hit_rate",
}


@dataclass(frozen=True, slots=True)
class EngineAdapter:
    """Declarative mapping from one engine family's Prometheus surface."""

    family: str
    prefixes: tuple[str, ...]
    metric_sources: Mapping[str, tuple[str, ...]]
    histogram_sources: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    derived_metrics: frozenset[str] = field(default_factory=frozenset)
    scales: Mapping[str, float] = field(default_factory=dict)
    sum_labels: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    query_model_param: bool = False
    readiness_only: bool = False

    def supported_metrics(self) -> frozenset[str]:
        return frozenset(self.metric_sources) | frozenset(self.histogram_sources) | self.derived_metrics


ENGINE_ADAPTERS: dict[str, EngineAdapter] = {
    "vllm": EngineAdapter(
        family="vllm",
        prefixes=("vllm:",),
        metric_sources={
            "anvil_engine_requests_running": ("vllm:num_requests_running",),
            "anvil_engine_requests_waiting": ("vllm:num_requests_waiting",),
            "anvil_engine_requests_completed_total": ("vllm:request_success_total",),
            "anvil_engine_preemptions_total": ("vllm:num_preemptions_total",),
            "anvil_engine_input_tokens_total": ("vllm:prompt_tokens_total",),
            "anvil_engine_output_tokens_total": ("vllm:generation_tokens_total",),
            "anvil_engine_kv_cache_usage_ratio": ("vllm:kv_cache_usage_perc",),
            "anvil_engine_prefix_cache_queries_total": ("vllm:prefix_cache_queries_total",),
            "anvil_engine_prefix_cache_hits_total": ("vllm:prefix_cache_hits_total",),
            "anvil_engine_multimodal_cache_queries_total": ("vllm:mm_cache_queries_total",),
            "anvil_engine_multimodal_cache_hits_total": ("vllm:mm_cache_hits_total",),
        },
        histogram_sources={
            "anvil_engine_ttft_seconds": ("vllm:time_to_first_token_seconds",),
            "anvil_engine_e2e_seconds": ("vllm:e2e_request_latency_seconds",),
            "anvil_engine_itl_seconds": (
                "vllm:inter_token_latency_seconds",
                "vllm:time_per_output_token_seconds",
            ),
        },
        derived_metrics=frozenset({"anvil_engine_prefix_cache_hit_ratio"}),
        sum_labels={"vllm:request_success_total": ("finished_reason",)},
    ),
    "sglang": EngineAdapter(
        family="sglang",
        prefixes=("sglang:",),
        metric_sources={
            "anvil_engine_requests_running": ("sglang:num_running_reqs",),
            "anvil_engine_requests_waiting": ("sglang:num_queue_reqs",),
            "anvil_engine_input_tokens_total": ("sglang:prompt_tokens_total",),
            "anvil_engine_output_tokens_total": ("sglang:generation_tokens_total",),
            "anvil_engine_generation_throughput_tokens_per_second": ("sglang:gen_throughput",),
            "anvil_engine_kv_cache_usage_ratio": ("sglang:token_usage",),
            "anvil_engine_prefix_cache_hit_ratio": ("sglang:cache_hit_rate",),
        },
        histogram_sources={
            "anvil_engine_ttft_seconds": ("sglang:time_to_first_token_seconds",),
            "anvil_engine_e2e_seconds": ("sglang:e2e_request_latency_seconds",),
            "anvil_engine_itl_seconds": ("sglang:inter_token_latency_seconds",),
        },
    ),
    "flare": EngineAdapter(
        family="flare",
        prefixes=("flare_",),
        metric_sources={
            "anvil_engine_requests_running": (
                "flare_active_requests",
                "flare_http_inflight_requests",
            ),
            "anvil_engine_requests_waiting": ("flare_pending_requests",),
            "anvil_engine_requests_completed_total": ("flare_requests_completed_total",),
            "anvil_engine_requests_cancelled_total": ("flare_requests_cancelled_total",),
            "anvil_engine_requests_failed_total": ("flare_requests_failed_total",),
            "anvil_engine_preemptions_total": ("flare_preemptions_total",),
            "anvil_engine_input_tokens_total": (
                "flare_input_tokens_total",
                "flare_prefill_tokens_total",
            ),
            "anvil_engine_output_tokens_total": (
                "flare_output_tokens_total",
                "flare_generated_tokens_total",
            ),
            "anvil_engine_decode_tokens_total": ("flare_decode_tokens_total",),
            "anvil_engine_generation_throughput_tokens_per_second": (
                "flare_generated_tokens_last_minute",
            ),
            "anvil_engine_kv_cache_usage_ratio": ("flare_kv_cache_usage_ratio",),
            "anvil_engine_kv_cache_total_tokens": ("flare_total_kv_tokens",),
            "anvil_engine_kv_cache_free_tokens": ("flare_free_kv_tokens",),
            "anvil_engine_kv_cache_cached_tokens": ("flare_cached_kv_tokens",),
            "anvil_engine_kv_cache_request_tokens": ("flare_request_kv_tokens",),
            "anvil_engine_prefix_cache_queries_total": ("flare_cache_lookups_total",),
            "anvil_engine_prefix_cache_hits_total": ("flare_cache_hits_total",),
            "anvil_engine_prefix_cache_lookup_tokens_total": ("flare_cache_lookup_tokens_total",),
            "anvil_engine_prefix_cache_reused_tokens_total": ("flare_cache_reused_tokens_total",),
        },
        histogram_sources={
            "anvil_engine_ttft_seconds": ("flare_time_to_first_token_seconds",),
            "anvil_engine_e2e_seconds": ("flare_request_e2e_seconds",),
            "anvil_engine_itl_seconds": ("flare_inter_token_latency_seconds",),
        },
        derived_metrics=frozenset(
            {
                "anvil_engine_prefix_cache_hit_ratio",
                "anvil_engine_prefix_cache_reuse_ratio",
            }
        ),
        scales={"flare_generated_tokens_last_minute": 1.0 / 60.0},
    ),
    "llamacpp": EngineAdapter(
        family="llamacpp",
        prefixes=("llamacpp:",),
        metric_sources={
            "anvil_engine_requests_running": ("llamacpp:requests_processing",),
            "anvil_engine_requests_waiting": ("llamacpp:requests_deferred",),
            "anvil_engine_input_tokens_total": ("llamacpp:prompt_tokens_total",),
            "anvil_engine_output_tokens_total": ("llamacpp:tokens_predicted_total",),
            "anvil_engine_generation_throughput_tokens_per_second": (
                "llamacpp:predicted_tokens_seconds",
            ),
            "anvil_engine_kv_cache_usage_ratio": ("llamacpp:kv_cache_usage_ratio",),
        },
        query_model_param=True,
    ),
    "tensorfold": EngineAdapter(
        family="tensorfold",
        prefixes=("tensorfold:",),
        metric_sources={
            "anvil_engine_requests_running": ("tensorfold:requests_running",),
            "anvil_engine_requests_waiting": ("tensorfold:requests_waiting",),
        },
        histogram_sources={
            "anvil_engine_ttft_seconds": ("tensorfold:anvil_prefill_to_first_token_seconds",),
        },
        derived_metrics=frozenset(
            {
                "anvil_engine_kv_cache_usage_ratio",
                "anvil_engine_kv_cache_total_tokens",
                "anvil_engine_kv_cache_free_tokens",
                "anvil_engine_kv_cache_request_tokens",
            }
        ),
    ),
    "ignis": EngineAdapter(
        family="ignis",
        prefixes=("ignis:", "ignis_"),
        metric_sources={
            "anvil_engine_requests_running": (
                "ignis:requests_running",
                "ignis_requests_running",
                "ignis:inflight_requests",
                "ignis_inflight_requests",
            ),
            "anvil_engine_requests_waiting": (
                "ignis:requests_waiting",
                "ignis_requests_waiting",
                "ignis:queued_requests",
                "ignis_queued_requests",
            ),
            "anvil_engine_requests_completed_total": (
                "ignis:requests_completed_total",
                "ignis_requests_completed_total",
            ),
            "anvil_engine_requests_cancelled_total": (
                "ignis:requests_cancelled_total",
                "ignis_requests_cancelled_total",
            ),
            "anvil_engine_requests_failed_total": (
                "ignis:requests_failed_total",
                "ignis_requests_failed_total",
            ),
            "anvil_engine_input_tokens_total": (
                "ignis:input_tokens_total",
                "ignis_input_tokens_total",
            ),
            "anvil_engine_output_tokens_total": (
                "ignis:output_tokens_total",
                "ignis_output_tokens_total",
            ),
            "anvil_engine_kv_cache_usage_ratio": (
                "ignis:kv_cache_usage_ratio",
                "ignis_kv_cache_usage_ratio",
            ),
        },
        histogram_sources={
            "anvil_engine_ttft_seconds": (
                "ignis:time_to_first_token_seconds",
                "ignis_time_to_first_token_seconds",
            ),
            "anvil_engine_e2e_seconds": (
                "ignis:request_e2e_seconds",
                "ignis_request_e2e_seconds",
            ),
            "anvil_engine_itl_seconds": (
                "ignis:inter_token_latency_seconds",
                "ignis_inter_token_latency_seconds",
            ),
        },
    ),
    "none": EngineAdapter(
        family="none",
        prefixes=(),
        metric_sources={},
        readiness_only=True,
    ),
}


@dataclass(frozen=True, slots=True)
class HistogramValue:
    """Validated Prometheus histogram snapshot in canonical form."""

    buckets: dict[str, float]
    count: float
    sum: float
    unit: str = "seconds"

    def to_dict(self) -> dict[str, Any]:
        return {
            "unit": self.unit,
            "count": self.count,
            "sum": self.sum,
            "buckets": dict(self.buckets),
        }


@dataclass(frozen=True, slots=True)
class EngineParseResult:
    """Canonical result of parsing one engine ``/metrics`` payload."""

    engine: str
    status: str  # "available" | "readiness_only" | "unavailable"
    reason: str | None
    values: dict[str, float]
    histograms: dict[str, HistogramValue]
    capabilities: dict[str, str]
    sources: dict[str, str] = field(default_factory=dict)
    observed_model: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "engine": self.engine,
            "status": self.status,
            "reason": self.reason,
            "observed_model": self.observed_model,
            "values": dict(self.values),
            "histograms": {name: hist.to_dict() for name, hist in self.histograms.items()},
            "capabilities": dict(self.capabilities),
            "sources": dict(self.sources),
        }

    def to_records(self) -> list[dict[str, Any]]:
        """Emit canonical ``anvil_engine_*`` and capability coverage records."""
        records: list[dict[str, Any]] = []
        base_labels: dict[str, str] = {"engine": self.engine}
        if self.observed_model is not None:
            base_labels["model"] = self.observed_model

        for name in sorted(self.values):
            spec = CANONICAL_SPECS_BY_NAME[name]
            records.append(
                {
                    "name": name,
                    "kind": spec.kind,
                    "unit": spec.unit,
                    "labels": dict(base_labels),
                    "value": self.values[name],
                }
            )
        for name in sorted(self.histograms):
            hist = self.histograms[name]
            records.append(
                {
                    "name": name,
                    "kind": "histogram",
                    "unit": hist.unit,
                    "labels": dict(base_labels),
                    "value": hist.to_dict(),
                }
            )
        for metric_name in sorted(self.capabilities):
            state = self.capabilities[metric_name]
            records.append(
                {
                    "name": CAPABILITY_METRIC_NAME,
                    "kind": "gauge",
                    "unit": "boolean",
                    "labels": {
                        "engine": self.engine,
                        "metric": metric_name,
                        "state": state,
                    },
                    "value": 1,
                }
            )
        return records


@dataclass(frozen=True, slots=True)
class _ParsedLine:
    name: str
    labels: Mapping[str, str]
    value: float


def normalize_engine_family(engine: str | None) -> str:
    """Normalize an engine label (with optional version/build suffix) to a family key."""
    if engine is None:
        return "none"
    if not isinstance(engine, str):
        raise TypeError("engine must be a string or None")
    cleaned = engine.strip().casefold()
    if not cleaned:
        return "none"
    match = _FAMILY_NORMALIZE_RE.match(cleaned)
    if match is None:
        return "unknown"
    token = match.group(1)
    if token in {"llama.cpp", "llama-cpp", "llamacpp"}:
        return "llamacpp"
    if token in {"flare", "hyperflare"}:
        return "flare"
    return token


def get_engine_adapter(engine: str | None) -> EngineAdapter | None:
    """Look up the registered adapter for ``engine``, or ``None`` if unsupported."""
    family = normalize_engine_family(engine)
    return ENGINE_ADAPTERS.get(family)


def _decode_payload(raw_metrics: str | bytes | None, *, max_bytes: int) -> tuple[str | None, str | None]:
    """Validate and decode raw Prometheus text; returns ``(text, error_reason)``."""
    if raw_metrics is None:
        return None, None
    if isinstance(raw_metrics, bytes):
        if len(raw_metrics) > max_bytes:
            return None, "metrics_oversized"
        try:
            text = raw_metrics.decode("utf-8")
        except UnicodeDecodeError:
            return None, "metrics_malformed"
    elif isinstance(raw_metrics, str):
        if len(raw_metrics) > max_bytes:
            return None, "metrics_oversized"
        try:
            encoded = raw_metrics.encode("utf-8")
        except UnicodeEncodeError:
            return None, "metrics_malformed"
        if len(encoded) > max_bytes:
            return None, "metrics_oversized"
        text = raw_metrics
    else:
        raise TypeError("raw_metrics must be str, bytes, or None")
    return text, None


def _unescape_label_value(raw_val: str) -> str | None:
    """Decode Prometheus label escapes (``\\\\``, ``\\\"``, ``\\n``) in one pass."""
    if "\\" not in raw_val:
        return raw_val
    out: list[str] = []
    i = 0
    length = len(raw_val)
    while i < length:
        ch = raw_val[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= length:
            return None
        esc = raw_val[i]
        if esc == "n":
            out.append("\n")
        elif esc == '"':
            out.append('"')
        elif esc == "\\":
            out.append("\\")
        else:
            return None
        i += 1
    return "".join(out)


def _parse_labels(label_text: str) -> dict[str, str] | None:
    """Parse Prometheus label assignments without backtracking; ``None`` on syntax error."""
    if not label_text or not label_text.strip():
        return {}
    if label_text.rstrip().endswith(","):
        return None
    labels: dict[str, str] = {}
    offset = 0
    length = len(label_text)
    while offset < length:
        if label_text[offset:].strip() == "":
            break
        match = _LABEL_PAIR_RE.match(label_text, offset)
        if match is None:
            return None
        key = match.group("name")
        if key in labels:
            return None
        unescaped = _unescape_label_value(match.group("value"))
        if unescaped is None:
            return None
        labels[key] = unescaped
        offset = match.end()
    return labels


def _parse_exposition_lines(text: str) -> tuple[list[_ParsedLine], bool]:
    """Parse Prometheus lines; returns ``(lines, had_syntax_error)``."""
    parsed: list[_ParsedLine] = []
    had_error = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if len(line) > MAX_LINE_LENGTH:
            return [], True
        match = _METRIC_LINE_RE.fullmatch(line)
        if match is None:
            had_error = True
            continue
        label_text = match.group("labels") or ""
        labels = _parse_labels(label_text)
        if labels is None:
            had_error = True
            continue
        try:
            value = float(match.group("value"))
        except ValueError:
            had_error = True
            continue
        parsed.append(_ParsedLine(name=match.group("name"), labels=labels, value=value))
    return parsed, had_error


def _family_for_metric_name(name: str) -> str | None:
    for prefix, family in _ENGINE_PREFIXES:
        if name.startswith(prefix):
            return family
    return None


def _is_ignored_metric_name(name: str) -> bool:
    return name in _IGNORED_EXACT_NAMES or name.startswith(_IGNORED_PREFIXES)


def _detected_families(lines: list[_ParsedLine]) -> set[str]:
    families: set[str] = set()
    for line in lines:
        family = _family_for_metric_name(line.name)
        if family is not None:
            families.add(family)
    return families


def detect_engine_family(
    raw_metrics: str | bytes | None,
    *,
    max_bytes: int = MAX_METRICS_BYTES,
) -> str:
    """Detect engine family from Prometheus metric-name prefixes.

    Returns:
        - ``"none"`` when ``raw_metrics`` is absent, empty, or comments-only
          (readiness-only fallback per D009).
        - One of ``("vllm", "sglang", "flare", "llamacpp", "tensorfold", "ignis")``
          when a single unambiguous engine prefix is observed.
        - ``"unknown"`` when payloads are oversized, malformed, contain only
          unrecognized prefixes, or mix conflicting engine prefixes.
    """
    text, err = _decode_payload(raw_metrics, max_bytes=max_bytes)
    if err is not None:
        return "unknown"
    if text is None or not text.strip():
        return "none"
    lines, had_error = _parse_exposition_lines(text)
    if had_error:
        return "unknown"
    if not lines:
        return "none"
    families = _detected_families(lines)
    if len(families) == 1:
        return next(iter(families))
    if len(families) > 1:
        return "unknown"
    # Only generic runtime metrics or unknown prefixes.
    if all(_is_ignored_metric_name(line.name) for line in lines):
        return "none"
    return "unknown"


def _fail_closed_result(engine: str, reason: str) -> EngineParseResult:
    return EngineParseResult(
        engine=engine,
        status="unavailable",
        reason=reason,
        values={},
        histograms={},
        capabilities={name: MetricCapabilityState.UNKNOWN.value for name in CANONICAL_METRICS},
    )


def _readiness_only_result(reason: str = "metrics_not_exposed") -> EngineParseResult:
    return EngineParseResult(
        engine="none",
        status="readiness_only",
        reason=reason,
        values={},
        histograms={},
        capabilities={name: MetricCapabilityState.NOT_EXPOSED.value for name in CANONICAL_METRICS},
    )


def _initial_capabilities(adapter: EngineAdapter) -> dict[str, str]:
    supported = adapter.supported_metrics()
    return {
        name: (
            MetricCapabilityState.NOT_EXPOSED.value
            if name in supported
            else MetricCapabilityState.UNSUPPORTED.value
        )
        for name in CANONICAL_METRICS
    }


def _model_labels(labels: Mapping[str, str]) -> tuple[str, ...]:
    values: list[str] = []
    for key in ("model_name", "model"):
        val = labels.get(key)
        if val is not None:
            values.append(val)
    return tuple(values)


def _is_rank_zero(labels: Mapping[str, str]) -> bool:
    for key in ("tp_rank", "pp_rank"):
        val = labels.get(key)
        if val is not None and val != "0":
            return False
    return True


def _scheduler_key(labels: Mapping[str, str]) -> tuple[str | None, str | None, str | None]:
    return (labels.get("engine"), labels.get("dp_rank"), labels.get("engine_type"))


def _validate_sample_value(spec: CanonicalMetricSpec, value: float) -> bool:
    if not math.isfinite(value) or value < 0.0:
        return False
    if spec.is_ratio and value > 1.0:
        return False
    return True


def _parse_le_edge(raw_le: str) -> float | None:
    try:
        edge = float(raw_le)
    except ValueError:
        return None
    if math.isnan(edge) or edge < 0.0:
        return None
    return edge


def _format_le_edge(edge: float) -> str:
    if math.isinf(edge):
        return "+Inf"
    if edge == int(edge) and abs(edge) < 1e15:
        return str(int(edge))
    return str(edge)


def _extract_histogram(
    lines: list[_ParsedLine],
    base_name: str,
    *,
    unit: str,
) -> tuple[HistogramValue | None, str]:
    """Validate and aggregate one histogram family across DP schedulers.

    Returns ``(histogram_or_none, capability_state)``.
    """
    bucket_name = f"{base_name}_bucket"
    count_name = f"{base_name}_count"
    sum_name = f"{base_name}_sum"

    buckets_by_sched: dict[tuple[str | None, str | None, str | None], dict[float, float]] = {}
    counts_by_sched: dict[tuple[str | None, str | None, str | None], float] = {}
    sums_by_sched: dict[tuple[str | None, str | None, str | None], float] = {}
    saw_any = False

    for line in lines:
        if line.name not in (bucket_name, count_name, sum_name):
            continue
        saw_any = True
        if not _is_rank_zero(line.labels):
            continue
        if not math.isfinite(line.value) or line.value < 0.0:
            return None, MetricCapabilityState.UNKNOWN.value
        sched = _scheduler_key(line.labels)

        if line.name == bucket_name:
            if sched not in buckets_by_sched and len(buckets_by_sched) >= MAX_SCHEDULER_COUNT:
                return None, MetricCapabilityState.UNKNOWN.value
            raw_le = line.labels.get("le")
            if raw_le is None:
                return None, MetricCapabilityState.UNKNOWN.value
            edge = _parse_le_edge(raw_le)
            if edge is None:
                return None, MetricCapabilityState.UNKNOWN.value
            sched_buckets = buckets_by_sched.setdefault(sched, {})
            prior = sched_buckets.get(edge)
            if prior is None:
                if len(sched_buckets) >= MAX_HISTOGRAM_BUCKETS:
                    return None, MetricCapabilityState.UNKNOWN.value
                sched_buckets[edge] = line.value
            elif prior != line.value:
                return None, MetricCapabilityState.UNKNOWN.value
        elif line.name == count_name:
            if sched not in counts_by_sched and len(counts_by_sched) >= MAX_SCHEDULER_COUNT:
                return None, MetricCapabilityState.UNKNOWN.value
            prior = counts_by_sched.get(sched)
            if prior is None:
                counts_by_sched[sched] = line.value
            elif prior != line.value:
                return None, MetricCapabilityState.UNKNOWN.value
        elif line.name == sum_name:
            if sched not in sums_by_sched and len(sums_by_sched) >= MAX_SCHEDULER_COUNT:
                return None, MetricCapabilityState.UNKNOWN.value
            prior = sums_by_sched.get(sched)
            if prior is None:
                sums_by_sched[sched] = line.value
            elif prior != line.value:
                return None, MetricCapabilityState.UNKNOWN.value

    if not saw_any:
        return None, MetricCapabilityState.NOT_EXPOSED.value
    if not buckets_by_sched or not counts_by_sched or not sums_by_sched:
        return None, MetricCapabilityState.UNKNOWN.value

    sched_keys = set(buckets_by_sched)
    if sched_keys != set(counts_by_sched) or sched_keys != set(sums_by_sched):
        return None, MetricCapabilityState.UNKNOWN.value

    ref_edges: tuple[float, ...] | None = None
    agg_buckets: dict[float, float] = {}
    agg_count = 0.0
    agg_sum = 0.0

    for sched in sorted(sched_keys, key=lambda k: tuple("" if x is None else x for x in k)):
        sched_buckets = buckets_by_sched[sched]
        edges = tuple(sorted(sched_buckets))
        if not edges or not math.isinf(edges[-1]):
            return None, MetricCapabilityState.UNKNOWN.value
        if ref_edges is None:
            ref_edges = edges
        elif edges != ref_edges:
            return None, MetricCapabilityState.UNKNOWN.value

        prev = -1.0
        for edge in edges:
            bval = sched_buckets[edge]
            if bval < prev:
                return None, MetricCapabilityState.UNKNOWN.value
            prev = bval
            agg_buckets[edge] = agg_buckets.get(edge, 0.0) + bval

        scount = counts_by_sched[sched]
        ssum = sums_by_sched[sched]
        if sched_buckets[edges[-1]] != scount:
            return None, MetricCapabilityState.UNKNOWN.value
        if scount == 0.0 and ssum != 0.0:
            return None, MetricCapabilityState.UNKNOWN.value
        agg_count += scount
        agg_sum += ssum

    if not math.isfinite(agg_count) or not math.isfinite(agg_sum):
        return None, MetricCapabilityState.UNKNOWN.value

    formatted_buckets = {
        _format_le_edge(edge): agg_buckets[edge] for edge in (ref_edges or ())
    }
    hist = HistogramValue(
        buckets=formatted_buckets,
        count=agg_count,
        sum=agg_sum,
        unit=unit,
    )
    state = (
        MetricCapabilityState.NOT_YET_OBSERVED.value
        if agg_count == 0.0
        else MetricCapabilityState.EXPOSED.value
    )
    return hist, state


def _extract_scalar(
    lines: list[_ParsedLine],
    spec: CanonicalMetricSpec,
    source_name: str,
    *,
    scale: float = 1.0,
    sum_labels: tuple[str, ...] = (),
) -> tuple[bool, float | None, str]:
    """Extract and aggregate one raw scalar source.

    Returns ``(present, value_or_none, capability_state)``.
    """
    by_sched: dict[tuple[str | None, str | None, str | None], float] = {}
    by_sched_sub: dict[tuple[tuple[str | None, str | None, str | None], tuple[str, ...]], float] = {}
    seen_scheds: set[tuple[str | None, str | None, str | None]] = set()
    saw_any = False
    invalid = False

    for line in lines:
        if line.name != source_name:
            continue
        saw_any = True
        if not _is_rank_zero(line.labels):
            continue
        scaled_value = line.value * scale
        if not _validate_sample_value(spec, scaled_value):
            invalid = True
            continue
        sched = _scheduler_key(line.labels)
        if sum_labels:
            if sched not in seen_scheds and len(seen_scheds) >= MAX_SCHEDULER_COUNT:
                invalid = True
                continue
            sub_key = (sched, tuple(line.labels.get(label, "") for label in sum_labels))
            if sub_key not in by_sched_sub and len(by_sched_sub) >= MAX_SCHEDULER_COUNT * 16:
                invalid = True
                continue
            seen_scheds.add(sched)
            prior = by_sched_sub.get(sub_key)
            if prior is None:
                by_sched_sub[sub_key] = scaled_value
            elif prior != scaled_value:
                invalid = True
        else:
            if sched not in by_sched and len(by_sched) >= MAX_SCHEDULER_COUNT:
                invalid = True
                continue
            prior = by_sched.get(sched)
            if prior is None:
                by_sched[sched] = scaled_value
            elif prior != scaled_value:
                invalid = True

    if not saw_any:
        return False, None, MetricCapabilityState.NOT_EXPOSED.value
    if invalid:
        return True, None, MetricCapabilityState.UNKNOWN.value

    if sum_labels:
        for (sched, _), sub_val in by_sched_sub.items():
            by_sched[sched] = by_sched.get(sched, 0.0) + sub_val

    if not by_sched:
        return True, None, MetricCapabilityState.NOT_EXPOSED.value

    values = tuple(by_sched.values())
    if spec.aggregation == "sum":
        aggregated = sum(values)
    elif spec.aggregation == "avg":
        aggregated = sum(values) / len(values)
    else:
        return True, None, MetricCapabilityState.UNKNOWN.value

    if not _validate_sample_value(spec, aggregated):
        return True, None, MetricCapabilityState.UNKNOWN.value
    return True, aggregated, MetricCapabilityState.EXPOSED.value


def _derive_ratio(
    values: dict[str, float],
    capabilities: dict[str, str],
    sources: dict[str, str],
    *,
    target: str,
    numerator: str,
    denominator: str,
) -> None:
    if target in values:
        return
    num = values.get(numerator)
    den = values.get(denominator)
    if num is None or den is None:
        if (
            capabilities.get(numerator) == MetricCapabilityState.UNKNOWN.value
            or capabilities.get(denominator) == MetricCapabilityState.UNKNOWN.value
        ):
            capabilities[target] = MetricCapabilityState.UNKNOWN.value
        return
    if den == 0.0:
        capabilities[target] = MetricCapabilityState.NOT_YET_OBSERVED.value
        return
    if den < 0.0 or num < 0.0 or num > den:
        capabilities[target] = MetricCapabilityState.UNKNOWN.value
        return
    ratio = num / den
    if math.isfinite(ratio) and 0.0 <= ratio <= 1.0:
        values[target] = ratio
        capabilities[target] = MetricCapabilityState.EXPOSED.value
        sources[target] = "derived"
    else:
        capabilities[target] = MetricCapabilityState.UNKNOWN.value


def _extract_tensorfold_kv(
    lines: list[_ParsedLine],
    values: dict[str, float],
    capabilities: dict[str, str],
    sources: dict[str, str],
) -> None:
    """Derive global KV token splits and ratio from TensorFold v1 page gauges."""
    kv_metrics = (
        "anvil_engine_kv_cache_usage_ratio",
        "anvil_engine_kv_cache_total_tokens",
        "anvil_engine_kv_cache_free_tokens",
        "anvil_engine_kv_cache_request_tokens",
    )
    by_name: dict[str, dict[tuple[tuple[str, str], ...], float]] = {}
    for line in lines:
        if not line.name.startswith("tensorfold:anvil_kv_"):
            continue
        key = tuple(sorted(line.labels.items()))
        short = line.name.removeprefix("tensorfold:")
        entries = by_name.setdefault(short, {})
        if key in entries and entries[key] != line.value:
            for metric in kv_metrics:
                capabilities[metric] = MetricCapabilityState.UNKNOWN.value
            return
        entries[key] = line.value

    if not by_name:
        return

    def _single(short: str, labels: dict[str, str] | None = None) -> float | None:
        entries = by_name.get(short)
        if not entries:
            return None
        expected = tuple(sorted((labels or {}).items()))
        if set(entries) != {expected}:
            return math.nan
        return entries[expected]

    available = _single("anvil_kv_allocation_available")
    if available is None or available == 0.0:
        return
    if math.isnan(available) or available != 1.0:
        for metric in kv_metrics:
            capabilities[metric] = MetricCapabilityState.UNKNOWN.value
        return

    scope = _single("anvil_kv_pool_info", {"scope": "global_logical_decode_kv_pool"})
    partitions = _single("anvil_kv_pool_partitions")
    allocated = _single("anvil_kv_allocated_pages")
    free = _single("anvil_kv_free_pages")
    total = _single("anvil_kv_total_pages")
    reserved = _single("anvil_kv_reserved_pages")
    page_tokens = _single("anvil_kv_page_size_tokens")
    twins = _single("anvil_kv_temporary_twin_pages")

    fields = (scope, partitions, allocated, free, total, reserved, page_tokens)
    if any(f is None for f in fields) or (partitions == 2.0 and twins is None):
        for metric in kv_metrics:
            capabilities[metric] = MetricCapabilityState.NOT_EXPOSED.value
        return

    checked = fields if twins is None else (*fields, twins)
    if (
        any(
            not math.isfinite(f) or f < 0.0 or f != int(f) or f > (1 << 53)
            for f in checked
            if f is not None
        )
        or scope != 1.0
        or partitions not in (1.0, 2.0)
        or page_tokens <= 0.0
        or total <= 0.0
        or allocated + free != total
        or reserved > free
        or (twins is not None and twins > allocated)
    ):
        for metric in kv_metrics:
            capabilities[metric] = MetricCapabilityState.UNKNOWN.value
        return

    assert allocated is not None and free is not None and total is not None and page_tokens is not None
    total_tokens = total * page_tokens
    free_tokens = free * page_tokens
    req_tokens = allocated * page_tokens
    ratio = allocated / total

    values["anvil_engine_kv_cache_total_tokens"] = total_tokens
    values["anvil_engine_kv_cache_free_tokens"] = free_tokens
    values["anvil_engine_kv_cache_request_tokens"] = req_tokens
    values["anvil_engine_kv_cache_usage_ratio"] = ratio
    for metric in kv_metrics:
        capabilities[metric] = MetricCapabilityState.EXPOSED.value
        sources[metric] = "derived"


def parse_engine_metrics(
    raw_metrics: str | bytes | None,
    *,
    engine: str | None = None,
    expected_model: str | None = None,
    strict_model_scope: bool = True,
    allow_foreign_prefixes: bool = False,
    max_bytes: int = MAX_METRICS_BYTES,
) -> EngineParseResult:
    """Parse raw Prometheus metrics into canonical ``anvil_engine_*`` records.

    Args:
        raw_metrics: Raw Prometheus text/bytes, or ``None`` when no ``/metrics``
            endpoint is exposed (readiness-only fallback).
        engine: Declared engine family or ``"auto"`` / ``None`` to auto-detect
            via :func:`detect_engine_family`.
        expected_model: Optional served model identity. When set with
            ``strict_model_scope=True`` (default), any mismatching model label
            fails the scrape closed to ``unknown``.
        strict_model_scope: When ``True`` (default), fail closed on unexpected
            or multi-model labels; when ``False``, filter to ``expected_model``.
        allow_foreign_prefixes: When ``False`` (default), mixing multiple engine
            namespaces fails closed to ``unknown``.
        max_bytes: Maximum accepted payload size in bytes.
    """
    text, err = _decode_payload(raw_metrics, max_bytes=max_bytes)
    if err is not None:
        family = normalize_engine_family(engine) if engine and engine.strip().casefold() != "auto" else "unknown"
        return _fail_closed_result(family, err)

    explicit_auto = engine is None or (isinstance(engine, str) and engine.strip().casefold() == "auto")
    if not explicit_auto:
        family = normalize_engine_family(engine)
        if family == "none":
            return _readiness_only_result("metrics_not_exposed")
        if family not in ENGINE_ADAPTERS:
            return _fail_closed_result("unknown", "unsupported_engine")
    else:
        family = None

    if raw_metrics is None:
        return EngineParseResult(
            engine=family or "none",
            status="readiness_only",
            reason="metrics_not_exposed",
            values={},
            histograms={},
            capabilities={name: MetricCapabilityState.NOT_EXPOSED.value for name in CANONICAL_METRICS},
        )
    if text is None or not text.strip():
        if family is None or family == "none":
            return _readiness_only_result("metrics_not_exposed")
        adapter = ENGINE_ADAPTERS[family]
        return EngineParseResult(
            engine=family,
            status="unavailable",
            reason="metrics_missing",
            values={},
            histograms={},
            capabilities=_initial_capabilities(adapter),
        )

    lines, had_error = _parse_exposition_lines(text)
    if had_error:
        return _fail_closed_result(family or "unknown", "metrics_malformed")
    if not lines:
        if family is None:
            return _readiness_only_result("metrics_not_exposed")
        adapter = ENGINE_ADAPTERS[family]
        return EngineParseResult(
            engine=family,
            status="unavailable",
            reason="metrics_missing",
            values={},
            histograms={},
            capabilities=_initial_capabilities(adapter),
        )

    detected = _detected_families(lines)
    if family is None:
        if not detected:
            if all(_is_ignored_metric_name(line.name) for line in lines):
                return _readiness_only_result("metrics_not_exposed")
            return _fail_closed_result("unknown", "unknown_engine_prefix")
        if len(detected) > 1:
            return _fail_closed_result("unknown", "conflicting_engine_prefixes")
        family = next(iter(detected))
    else:
        if not allow_foreign_prefixes:
            if len(detected) > 1:
                return _fail_closed_result(family, "conflicting_engine_prefixes")
            if detected and detected != {family}:
                return _fail_closed_result(family, "engine_prefix_mismatch")

    adapter = ENGINE_ADAPTERS[family]
    if adapter.readiness_only:
        return _readiness_only_result("metrics_not_exposed")

    # Filter to this adapter's namespace only.
    scoped_lines = [
        line for line in lines if any(line.name.startswith(prefix) for prefix in adapter.prefixes)
    ]

    # Single-model scope validation across matched engine lines.
    seen_models: set[str] = set()
    filtered_lines: list[_ParsedLine] = []
    for line in scoped_lines:
        m_vals = _model_labels(line.labels)
        if expected_model is not None:
            if any(val != expected_model for val in m_vals):
                if strict_model_scope:
                    return _fail_closed_result(family, "unexpected_model_label")
                continue
        else:
            seen_models.update(m_vals)
        filtered_lines.append(line)

    if expected_model is None and len(seen_models) > 1:
        return _fail_closed_result(family, "ambiguous_multi_model_scope")

    observed_model: str | None = expected_model if expected_model is not None else (
        next(iter(seen_models)) if len(seen_models) == 1 else None
    )

    values: dict[str, float] = {}
    histograms: dict[str, HistogramValue] = {}
    capabilities = _initial_capabilities(adapter)
    sources: dict[str, str] = {}

    for canonical_name, candidate_names in adapter.metric_sources.items():
        spec = CANONICAL_SPECS_BY_NAME[canonical_name]
        matched_any = False
        for raw_name in candidate_names:
            scale = adapter.scales.get(raw_name, 1.0)
            s_labels = adapter.sum_labels.get(raw_name, ())
            present, val, state = _extract_scalar(
                filtered_lines,
                spec,
                raw_name,
                scale=scale,
                sum_labels=s_labels,
            )
            if present:
                matched_any = True
                capabilities[canonical_name] = state
                sources[canonical_name] = raw_name
                if val is not None:
                    values[canonical_name] = val
                break
        if not matched_any:
            capabilities[canonical_name] = MetricCapabilityState.NOT_EXPOSED.value

    for canonical_name, candidate_names in adapter.histogram_sources.items():
        spec = CANONICAL_SPECS_BY_NAME[canonical_name]
        matched_any = False
        for raw_name in candidate_names:
            hist, state = _extract_histogram(filtered_lines, raw_name, unit=spec.unit)
            if state != MetricCapabilityState.NOT_EXPOSED.value:
                matched_any = True
                capabilities[canonical_name] = state
                sources[canonical_name] = raw_name
                if hist is not None:
                    histograms[canonical_name] = hist
                break
        if not matched_any:
            capabilities[canonical_name] = MetricCapabilityState.NOT_EXPOSED.value

    # Derived ratios and engine-specific derived KV views.
    if family == "flare":
        _derive_ratio(
            values,
            capabilities,
            sources,
            target="anvil_engine_prefix_cache_hit_ratio",
            numerator="anvil_engine_prefix_cache_hits_total",
            denominator="anvil_engine_prefix_cache_queries_total",
        )
        _derive_ratio(
            values,
            capabilities,
            sources,
            target="anvil_engine_prefix_cache_reuse_ratio",
            numerator="anvil_engine_prefix_cache_reused_tokens_total",
            denominator="anvil_engine_prefix_cache_lookup_tokens_total",
        )
    elif family == "vllm":
        _derive_ratio(
            values,
            capabilities,
            sources,
            target="anvil_engine_prefix_cache_hit_ratio",
            numerator="anvil_engine_prefix_cache_hits_total",
            denominator="anvil_engine_prefix_cache_queries_total",
        )
    elif family == "tensorfold":
        _extract_tensorfold_kv(filtered_lines, values, capabilities, sources)

    if not values and not histograms:
        return EngineParseResult(
            engine=family,
            status="unavailable",
            reason="metrics_missing",
            values={},
            histograms={},
            capabilities=capabilities,
            sources=sources,
            observed_model=observed_model,
        )

    return EngineParseResult(
        engine=family,
        status="available",
        reason=None,
        values=values,
        histograms=histograms,
        capabilities=capabilities,
        sources=sources,
        observed_model=observed_model,
    )


def to_capacity_values(result: EngineParseResult) -> dict[str, float]:
    """Project canonical ``anvil_engine_*`` values into legacy capacity keys."""
    projected: dict[str, float] = {}
    for canonical, legacy in _LEGACY_CAPACITY_KEYS.items():
        if canonical in result.values:
            projected[legacy] = result.values[canonical]
    return projected
