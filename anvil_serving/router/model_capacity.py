"""Secret-free loaded-model capacity for ``GET /v1/models/capacity``.

The router owns model aliases and readiness, while the serving engine owns
live scheduler/cache telemetry.  This module joins those two read-only views
without giving the router Docker-socket or GPU-device access.

Static capacity facts are opt-in metadata under ``tier.params.capacity``.
Only the allowlisted fields below are emitted; arbitrary tier params are never
returned.  Live values come from the selected tier's bounded ``/metrics``
surface and degrade to an unavailable status on any transport or parse fault.
"""
from __future__ import annotations

import math
import os
import re
import json
import http.client
import socket
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, replace
import threading
import time
from typing import Callable, Mapping, Optional
from urllib.parse import urlencode, urlsplit, urlunsplit

from .admission import AdmissionSnapshot, MemberAdmissionSnapshot, TierAdmission, _reason_code
from .availability import (
    AvailabilityResult,
    replica_identity_passed,
    resolve_runtime_tier,
    safe_check,
    safe_check_member,
)
from .config import (
    MAX_CONCURRENCY_AUTO,
    METADATA_UPSTREAM,
    RouterConfig,
    Tier,
    normalize_model_alias,
)
from .replica_scheduler import (
    ReplicaPressure,
    PressureFreshness,
    copy_replica_pressure,
    normalize_replica_pressure,
)

CAPACITY_PARAMS_KEY = "capacity"
_MAX_METRICS_BYTES = 1024 * 1024
_METRIC_RE = re.compile(
    r"^(?P<name>[A-Za-z_:][A-Za-z0-9_:]*)"
    r"(?:\{(?P<labels>[^}]*)\})?\s+"
    r"(?P<value>[-+]?(?:(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?|[Ii][Nn][Ff])|[Nn][Aa][Nn])"
    r"(?:\s+[-+]?[0-9]+)?$"
)
_LABEL_RE = re.compile(
    r'(?:^|,)(?P<name>[A-Za-z_][A-Za-z0-9_]*)="(?P<value>(?:[^"\\]|\\.)*)"'
)
_ROLE_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_MEMBER_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_QUALIFICATION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_IDENTITY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}")
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
# JSON consumers must retain exact counters; reject beyond IEEE-754's safe
# integer range instead of publishing rounded or unbounded owner state.
_MAX_ADMISSION_COUNT = (1 << 53) - 1
_MEMBER_REASONS = frozenset({
    "identity_passed", "identity_mismatch", "identity_missing", "identity_malformed",
    "identity_oversized", "health_transport", "identity_transport", "probe_pending",
    "replica_probe_not_configured", "replica_member_unknown",
    "member_readiness_not_configured", "availability_member_check_failed",
})

# Each adapter only accepts its own documented namespace.  A metrics endpoint
# may expose the same scheduler from every tensor/pipeline rank, as well as
# independent vLLM engines or SGLang data-parallel schedulers.  The parser
# below keeps the TP/PP rank-zero copy for each scheduler, then sums load,
# counters, and generation rates across schedulers.  Cache utilization and
# cache-hit rates are unweighted scheduler averages, matching vLLM's own
# aggregate scheduler logging for KV utilization.
_VLLM_METRICS = {
    "vllm:num_requests_running": "requests_running",
    "vllm:num_requests_waiting": "requests_waiting",
    "vllm:kv_cache_usage_perc": "kv_cache_usage_fraction",
    "vllm:num_preemptions_total": "preemptions_total",
    "vllm:mm_cache_queries_total": "multimodal_cache_queries_total",
    "vllm:mm_cache_hits_total": "multimodal_cache_hits_total",
    "vllm:generation_tokens_total": "generation_tokens_total",
    "vllm:prefix_cache_queries_total": "prefix_cache_queries_total",
    "vllm:prefix_cache_hits_total": "prefix_cache_hits_total",
}
_SGLANG_METRICS = {
    "sglang:num_running_reqs": "requests_running",
    "sglang:num_queue_reqs": "requests_waiting",
    "sglang:token_usage": "kv_cache_usage_fraction",
    "sglang:generation_tokens_total": "generation_tokens_total",
    "sglang:gen_throughput": "generation_throughput_tokens_per_second",
    "sglang:cache_hit_rate": "prefix_cache_hit_rate",
}
_LLAMACPP_METRICS = {
    "llamacpp:requests_processing": "requests_running",
    "llamacpp:requests_deferred": "requests_waiting",
    "llamacpp:tokens_predicted_total": "generation_tokens_total",
    "llamacpp:predicted_tokens_seconds": "generation_throughput_tokens_per_second",
}
_FLARE_METRICS = {
    "flare_http_inflight_requests": "requests_running",
    "flare_kv_cache_usage_ratio": "kv_cache_usage_fraction",
    "flare_preemptions_total": "preemptions_total",
    "flare_generated_tokens_total": "generation_tokens_total",
    "flare_generated_tokens_last_minute": "generation_throughput_tokens_per_second",
    "flare_cache_lookups_total": "prefix_cache_queries_total",
    "flare_cache_hits_total": "prefix_cache_hits_total",
}
_SUMMED_SCHEDULER_METRICS = frozenset({
    "requests_running",
    "requests_waiting",
    "preemptions_total",
    "multimodal_cache_queries_total",
    "multimodal_cache_hits_total",
    "generation_tokens_total",
    "generation_throughput_tokens_per_second",
    "prefix_cache_queries_total",
    "prefix_cache_hits_total",
})
_AVERAGED_SCHEDULER_METRICS = frozenset({
    "kv_cache_usage_fraction",
    "prefix_cache_hit_rate",
})


@dataclass(frozen=True)
class MetricsSnapshot:
    """Bounded, content-free result from one engine metrics read."""

    status: str
    values: Mapping[str, float]
    reason: Optional[str] = None


MetricsProvider = Callable[[Tier], MetricsSnapshot]


@dataclass
class _PressureEntry:
    tier: Tier
    member_capacity: int
    pressure: ReplicaPressure | None = None
    completed_at: float | None = None
    running_at: float | None = None
    running: bool = False
    queued: bool = False


class ReplicaPressureCache:
    """Bounded non-blocking engine-pressure refresh cache for capacity replicas."""

    def __init__(self, tiers: tuple[Tier, ...], *, metrics_provider=None,
                 monotonic=time.monotonic) -> None:
        if metrics_provider is None:
            metrics_provider = fetch_engine_metrics
        if type(tiers) is not tuple or not callable(metrics_provider) or not callable(monotonic):
            raise ValueError("invalid replica pressure cache")
        entries: dict[tuple[str, str], _PressureEntry] = {}
        ids: set[str] = set()
        total = 0
        for tier in tiers:
            if type(tier) is not Tier or tier.id in ids or type(tier.id) is not str or not tier.id:
                raise ValueError("invalid replica pressure cache")
            ids.add(tier.id)
            if tier.replica_strategy != "capacity" or not 2 <= len(tier.replicas) <= 16:
                raise ValueError("invalid replica pressure cache")
            members: set[str] = set()
            for member in tier.replicas:
                if (
                    member.id in members or _MEMBER_RE.fullmatch(member.id) is None
                    or type(member.max_concurrency) is not int
                    or not 1 <= member.max_concurrency <= 100_000
                ):
                    raise ValueError("invalid replica pressure cache")
                members.add(member.id)
                total += 1
                if total > 256:
                    raise ValueError("invalid replica pressure cache")
                entries[(tier.id, member.id)] = _PressureEntry(
                    replace(tier, base_url=member.base_url, replicas=()), member.max_concurrency
                )
        self._entries = entries
        self._provider = metrics_provider
        self._monotonic = monotonic
        self._condition = threading.Condition()
        self._queue: deque[tuple[str, str]] = deque()
        self._workers: list[threading.Thread] = []
        self._closed = False

    def _now(self) -> float | None:
        try:
            value = self._monotonic()
        except Exception:
            return None
        return value if type(value) in (int, float) and not isinstance(value, bool) and math.isfinite(value) and value >= 0 else None

    def _start_workers_locked(self) -> None:
        while len(self._workers) < 2 and len(self._workers) < len(self._queue):
            worker = threading.Thread(target=self._worker, daemon=True)
            self._workers.append(worker)
            worker.start()

    def _schedule_locked(self, key: tuple[str, str], entry: _PressureEntry, now: float | None) -> None:
        if self._closed or entry.queued or entry.running or now is None:
            return
        if entry.completed_at is None or now - entry.completed_at >= 1:
            entry.queued = True
            self._queue.append(key)
            self._start_workers_locked()
            self._condition.notify()

    def _snapshot(self, tier_id: str, *, schedule: bool) -> dict[str, ReplicaPressure]:
        if type(tier_id) is not str:
            raise ValueError("invalid replica pressure cache query")
        now = self._now()
        with self._condition:
            keys = [key for key in self._entries if key[0] == tier_id]
            if not keys:
                raise ValueError("invalid replica pressure cache query")
            result = {}
            for key in keys:
                entry = self._entries[key]
                if self._closed or now is None or (
                    entry.completed_at is not None and now < entry.completed_at
                ):
                    result[key[1]] = ReplicaPressure()
                    continue
                if schedule:
                    self._schedule_locked(key, entry, now)
                pressure = entry.pressure or ReplicaPressure()
                if (
                    pressure.freshness is PressureFreshness.FRESH
                    and entry.completed_at is not None
                    and now is not None
                    and now - entry.completed_at > 5
                ):
                    pressure = ReplicaPressure(
                        PressureFreshness.STALE,
                        None,
                        pressure.requests_state,
                        pressure.kv_state,
                    )
                if entry.running_at is not None and now - entry.running_at > 1:
                    pressure = ReplicaPressure(PressureFreshness.FAILED)
                result[key[1]] = copy_replica_pressure(pressure)
            return dict(result)

    def snapshot(self, tier_id: str) -> dict[str, ReplicaPressure]:
        """Return detached pressure and schedule any refresh that is due."""
        return self._snapshot(tier_id, schedule=True)

    def peek(self, tier_id: str) -> dict[str, ReplicaPressure]:
        """Return detached current pressure without scheduling or notifying."""
        return self._snapshot(tier_id, schedule=False)

    def _worker(self) -> None:
        while True:
            with self._condition:
                while not self._closed and not self._queue:
                    self._condition.wait()
                if self._closed:
                    return
                key = self._queue.popleft()
                entry = self._entries.get(key)
                if entry is None or not entry.queued:
                    continue
                entry.queued = False
                entry.running = True
                tier = entry.tier
                member_capacity = entry.member_capacity
            started = self._now()
            with self._condition:
                entry = self._entries.get(key)
                if entry is None or self._closed or not entry.running:
                    continue
                entry.running_at = started
            pressure = self._refresh(tier, member_capacity, started)
            ended = self._now()
            with self._condition:
                entry = self._entries.get(key)
                if entry is None or self._closed:
                    continue
                entry.running = False
                entry.running_at = None
                entry.completed_at = ended
                entry.pressure = pressure

    def _refresh(self, tier: Tier, member_capacity: int, started: float | None) -> ReplicaPressure:
        try:
            snapshot = self._provider(tier)
        except Exception:
            return ReplicaPressure(PressureFreshness.FAILED)
        ended = self._now()
        if started is None or ended is None or ended < started:
            return ReplicaPressure()
        if ended - started > 1:
            return ReplicaPressure(PressureFreshness.FAILED)
        if type(snapshot) is not MetricsSnapshot:
            return ReplicaPressure()
        if snapshot.status == "available":
            if not isinstance(snapshot.values, Mapping):
                return ReplicaPressure()
            try:
                running = snapshot.values.get("requests_running")
                waiting = snapshot.values.get("requests_waiting")
                kv_usage = snapshot.values.get("kv_cache_usage_fraction")
            except Exception:
                return ReplicaPressure()
            try:
                return normalize_replica_pressure(
                    observed_at=ended, now_monotonic=ended, successful=True,
                    requests_running=running,
                    requests_waiting=waiting,
                    scheduler_capacity=member_capacity,
                    kv_cache_usage_fraction=kv_usage,
                )
            except Exception:
                return ReplicaPressure()
        if snapshot.reason in {"metrics_transport", "metrics_http"}:
            return ReplicaPressure(PressureFreshness.FAILED)
        return ReplicaPressure()

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._queue.clear()
            self._condition.notify_all()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Keep an upstream bearer token on the configured authority."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _metrics_url(tier: Tier, *, llama_router: bool = False) -> str:
    parsed = urlsplit(tier.base_url)
    query = urlencode({"model": tier.model}) if llama_router else ""
    return urlunsplit((parsed.scheme, parsed.netloc, "/metrics", query, ""))


def _label_value(labels: str, name: str) -> Optional[str]:
    for match in _LABEL_RE.finditer(labels):
        if match.group("name") == name:
            return (
                match.group("value")
                .replace(r"\\", "\\")
                .replace(r'\"', '"')
                .replace(r"\n", "\n")
            )
    return None


def _metric_matches_tier(labels: str, model: Optional[str]) -> bool:
    model_labels = tuple(
        value
        for name in ("model_name", "model")
        if (value := _label_value(labels, name)) is not None
    )
    if model and any(value != model for value in model_labels):
        return False
    return all(
        (value := _label_value(labels, name)) is None or value == "0"
        for name in ("tp_rank", "pp_rank")
    )


def _scheduler_key(labels: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Return the documented scheduler identity after TP/PP canonicalization."""
    return (
        _label_value(labels, "engine"),
        _label_value(labels, "dp_rank"),
        _label_value(labels, "engine_type"),
    )


def _interrupt_metrics_connection(
    connection: http.client.HTTPConnection, owned_socket: socket.socket | None = None
) -> None:
    """Break a default metrics read that is blocked in headers or body."""
    sockets = (owned_socket, getattr(connection, "sock", None))
    seen: set[int] = set()
    for sock in sockets:
        if sock is None or id(sock) in seen:
            continue
        seen.add(id(sock))
        shutdown = getattr(sock, "shutdown", None)
        if callable(shutdown):
            try:
                shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
    connection.close()


def _default_metrics_read(
    url: str, headers: Mapping[str, str], *, timeout: float, max_bytes: int
) -> tuple[int, bytes]:
    """Read direct HTTP metrics within one interruptible wall-clock deadline.

    Hostname resolution may outlive this deadline; callers needing a hard bound
    must validate a literal address before calling this helper.
    """
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("invalid metrics URL")
    target = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
    connection_type = (
        http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    )
    connection = connection_type(parsed.hostname, parsed.port, timeout=timeout)
    interrupted = threading.Event()
    # getresponse() may transfer the socket from HTTPConnection to
    # HTTPResponse (notably HTTP/1.0 and Connection: close).  Keep the socket
    # that this request owns so the deadline can still interrupt body reads.
    owned_socket: list[socket.socket | None] = [None]

    def interrupt() -> None:
        interrupted.set()
        _interrupt_metrics_connection(connection, owned_socket[0])

    timer = threading.Timer(timeout, interrupt)
    timer.daemon = True
    timer.start()
    response = None
    try:
        connection.request("GET", target, headers=dict(headers))
        owned_socket[0] = connection.sock
        if interrupted.is_set():
            raise TimeoutError()
        response = connection.getresponse()
        if interrupted.is_set():
            raise TimeoutError()
        payload = bytearray()
        while len(payload) <= max_bytes:
            chunk = response.read(max_bytes + 1 - len(payload))
            if not chunk:
                break
            payload.extend(chunk)
            if interrupted.is_set():
                raise TimeoutError()
        if interrupted.is_set():
            raise TimeoutError()
        return response.status, bytes(payload)
    except (OSError, http.client.HTTPException) as exc:
        if interrupted.is_set():
            raise TimeoutError() from exc
        raise
    finally:
        timer.cancel()
        if response is not None:
            response.close()
        _interrupt_metrics_connection(connection, owned_socket[0])


def _flare_sample_valid(metric: str, value: float) -> bool:
    if metric == "kv_cache_usage_fraction":
        return 0.0 <= value <= 1.0
    return value >= 0.0


def _postprocess_flare_metrics(selected: dict[str, float]) -> None:
    tokens_last_minute = selected.pop("generation_throughput_tokens_per_second", None)
    if (
        tokens_last_minute is not None
        and math.isfinite(tokens_last_minute)
        and tokens_last_minute >= 0.0
    ):
        throughput = tokens_last_minute / 60.0
        if math.isfinite(throughput):
            selected["generation_throughput_tokens_per_second"] = throughput
    queries = selected.get("prefix_cache_queries_total")
    hits = selected.get("prefix_cache_hits_total")
    if (
        queries is not None
        and hits is not None
        and queries > 0.0
        and 0.0 <= hits <= queries
    ):
        hit_rate = hits / queries
        if math.isfinite(hit_rate):
            selected["prefix_cache_hit_rate"] = hit_rate


def _parse_metrics(
    payload: bytes,
    model: Optional[str],
    metrics: Mapping[str, str],
    *,
    sample_valid: Optional[Callable[[str, float], bool]] = None,
    postprocess: Optional[Callable[[dict[str, float]], None]] = None,
) -> Mapping[str, float]:
    text = payload.decode("utf-8")
    samples: dict[str, dict[tuple[Optional[str], Optional[str], Optional[str]], float]] = {}
    conflicted: set[str] = set()
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        match = _METRIC_RE.fullmatch(line.strip())
        if match is None or match.group("name") not in metrics:
            continue
        labels = match.group("labels") or ""
        if not _metric_matches_tier(labels, model):
            continue
        metric = metrics[match.group("name")]
        value = float(match.group("value"))
        if not math.isfinite(value) or (
            sample_valid is not None and not sample_valid(metric, value)
        ):
            conflicted.add(metric)
            continue
        scheduler = _scheduler_key(labels)
        current = samples.setdefault(metric, {})
        prior = current.get(scheduler)
        if prior is None:
            current[scheduler] = value
        elif prior != value:
            # A single logical scheduler must not produce two divergent
            # values for one signal.  Leave it unknown rather than choose
            # one arbitrary sample or double-count it.
            conflicted.add(metric)

    selected: dict[str, float] = {}
    for metric, by_scheduler in samples.items():
        if metric in conflicted:
            continue
        values = tuple(by_scheduler.values())
        if metric in _SUMMED_SCHEDULER_METRICS:
            aggregated = sum(values)
        elif metric in _AVERAGED_SCHEDULER_METRICS:
            aggregated = sum(values) / len(values)
        else:
            continue
        if math.isfinite(aggregated):
            selected[metric] = aggregated
    if postprocess is not None:
        postprocess(selected)
    return selected


def _fetch_metrics(
    tier: Tier,
    *,
    metrics: Mapping[str, str],
    llama_router: bool = False,
    sample_valid: Optional[Callable[[str, float], bool]] = None,
    postprocess: Optional[Callable[[dict[str, float]], None]] = None,
    env: Optional[Mapping[str, str]] = None,
    opener: Optional[Callable[..., object]] = None,
    timeout: float = 1.0,
    max_bytes: int = _MAX_METRICS_BYTES,
) -> MetricsSnapshot:
    """Read one tier's Prometheus metrics with bounded, direct HTTP transport."""
    environ = os.environ if env is None else env
    headers = {"Accept": "text/plain"}
    token = environ.get(tier.auth_env, "")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        if opener is None:
            status, payload = _default_metrics_read(
                _metrics_url(tier, llama_router=llama_router), headers,
                timeout=timeout, max_bytes=max_bytes,
            )
        else:
            request = urllib.request.Request(
                _metrics_url(tier, llama_router=llama_router), headers=headers, method="GET"
            )
            with opener(request, timeout=timeout) as response:
                status = getattr(response, "status", None) or response.getcode()
                payload = response.read(max_bytes + 1)
    except urllib.error.HTTPError:
        return MetricsSnapshot("unavailable", {}, "metrics_http")
    except Exception:  # noqa: BLE001 - raw endpoint/transport details stay private
        return MetricsSnapshot("unavailable", {}, "metrics_transport")
    if not isinstance(status, int) or not 200 <= status < 300:
        return MetricsSnapshot("unavailable", {}, "metrics_http")
    if len(payload) > max_bytes:
        return MetricsSnapshot("unavailable", {}, "metrics_oversized")
    try:
        values = _parse_metrics(
            payload,
            tier.model,
            metrics,
            sample_valid=sample_valid,
            postprocess=postprocess,
        )
    except (UnicodeDecodeError, ValueError):
        return MetricsSnapshot("unavailable", {}, "metrics_malformed")
    if not values:
        return MetricsSnapshot("unavailable", {}, "metrics_missing")
    return MetricsSnapshot("available", values)


def fetch_vllm_metrics(
    tier: Tier,
    *,
    env: Optional[Mapping[str, str]] = None,
    opener: Optional[Callable[..., object]] = None,
    timeout: float = 1.0,
    max_bytes: int = _MAX_METRICS_BYTES,
) -> MetricsSnapshot:
    """Read vLLM metrics; retained for callers using the original API."""
    return _fetch_metrics(
        tier, metrics=_VLLM_METRICS, env=env, opener=opener,
        timeout=timeout, max_bytes=max_bytes,
    )


def fetch_engine_metrics(
    tier: Tier,
    *,
    env: Optional[Mapping[str, str]] = None,
    opener: Optional[Callable[..., object]] = None,
    timeout: float = 1.0,
    max_bytes: int = _MAX_METRICS_BYTES,
) -> MetricsSnapshot:
    """Read documented metrics for the tier's declared engine, bounded once."""
    engine = tier.engine.casefold() if isinstance(tier.engine, str) else ""
    # Build/version suffixes are descriptive metadata, not a different adapter.
    family = re.match(
        r"^(vllm|sglang|llamacpp|llama\.cpp|llama-cpp|flare|hyperflare)(?:$|[-+@:/_])",
        engine,
    )
    engine = family.group(1) if family is not None else ""
    sample_valid = None
    postprocess = None
    if engine == "vllm":
        metrics, llama_router = _VLLM_METRICS, False
    elif engine == "sglang":
        metrics, llama_router = _SGLANG_METRICS, False
    elif engine in {"llamacpp", "llama.cpp", "llama-cpp"}:
        metrics, llama_router = _LLAMACPP_METRICS, True
    elif engine in {"flare", "hyperflare"}:
        metrics, llama_router = _FLARE_METRICS, False
        sample_valid = _flare_sample_valid
        postprocess = _postprocess_flare_metrics
    else:
        return MetricsSnapshot("unavailable", {}, "metrics_unsupported_engine")
    return _fetch_metrics(
        tier, metrics=metrics, llama_router=llama_router,
        sample_valid=sample_valid, postprocess=postprocess,
        env=env, opener=opener, timeout=timeout, max_bytes=max_bytes,
    )


def _positive_int(value) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _nonnegative_int(value) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _positive_number(value) -> Optional[float]:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or value <= 0
        or not math.isfinite(value)
    ):
        return None
    return float(value)


def _safe_text(value, *, role: bool = False) -> Optional[str]:
    if not isinstance(value, str) or not value or len(value) > 128:
        return None
    if role and _ROLE_RE.fullmatch(value) is None:
        return None
    return value


def _capacity_params(tier: Tier) -> Mapping[str, object]:
    params = tier.params
    if not isinstance(params, Mapping):
        return {}
    capacity = params.get(CAPACITY_PARAMS_KEY)
    return capacity if isinstance(capacity, Mapping) else {}


def _readiness(availability, tier: Tier) -> AvailabilityResult:
    return safe_check(availability, tier, include_exception_name=False)


def replica_metadata(tier: Tier, availability: object) -> tuple[dict, AvailabilityResult]:
    """Project configured members, not endpoints or an attestation of deployment.

    This sibling of the direct projection deliberately never adopts arbitrary
    upstream metadata. A member's observed model is visible only on exact match.
    The returned readiness is the logical OR of verified member readiness; it
    says nothing about admission or qualified aggregate throughput.
    """
    if type(tier.replicas) is not tuple or not 2 <= len(tier.replicas) <= 16:
        raise ValueError("invalid replica projection configuration")
    members = []
    seen = set()
    for member in tier.replicas:
        if (
            type(member.id) is not str or _MEMBER_RE.fullmatch(member.id) is None
            or member.id in seen or type(member.qualification_ref) is not str
            or _QUALIFICATION_RE.fullmatch(member.qualification_ref) is None
        ):
            raise ValueError("invalid replica projection configuration")
        seen.add(member.id)
    identity = tier.replica_identity
    identity_values = {}
    for key, pattern in (
        ("model_revision", _IDENTITY_RE), ("engine_version", _IDENTITY_RE),
        ("image_digest", _DIGEST_RE), ("config_fingerprint", _DIGEST_RE),
    ):
        value = getattr(identity, key, None)
        if type(value) is not str or pattern.fullmatch(value) is None:
            raise ValueError("invalid replica projection configuration")
        identity_values[key] = value
    for member in sorted(tier.replicas, key=lambda item: item.id):
        result = safe_check_member(availability, tier, member.id, include_exception_name=False)
        matched = (
            type(result.expected_model) is str and type(result.observed_model) is str
            and result.expected_model == tier.model and result.observed_model == tier.model
        )
        reason = result.reason
        if type(reason) is not str or (
            reason not in _MEMBER_REASONS
            and re.fullmatch(r"(?:health|identity)_http_(?:[1-5][0-9]{2}|unknown)", reason) is None
        ):
            reason = "unavailable"
        loaded = replica_identity_passed(tier, result)
        if result.available is True and not matched:
            reason = "identity_mismatch"
        elif not loaded and reason == "identity_passed":
            reason = "unavailable"
        members.append({
            "id": member.id,
            "qualification_ref": member.qualification_ref,
            "readiness": {"loaded": loaded, "state": "ready" if loaded else "unavailable", "reason": reason},
            "served_identity": {"expected": tier.model, "observed": tier.model if matched else None},
        })
    count = sum(row["readiness"]["loaded"] for row in members)
    readiness = AvailabilityResult(
        count > 0, "ready" if count else "unavailable",
        "replicas_ready" if count == len(members) else "replicas_partial" if count else "replicas_unavailable",
        expected_model=tier.model, observed_model=tier.model if count else None,
    )
    return {
        "deployment_identity_source": "declared",
        "runtime_deployment_identity_verified": False,
        "replica_identity": identity_values,
        "members": members,
    }, readiness


def _replica_admission(tier: Tier, admission: Optional[TierAdmission]) -> dict:
    """Read one atomic owner snapshot; an absent/broken owner is not zero load."""
    unavailable = {"status": "unavailable", "state": None, "active_requests": None,
                   "draining": None, "member_active_requests": None}
    if admission is None:
        return unavailable
    try:
        snapshot = admission.snapshot(tier.id)
        if (
            type(snapshot) is not AdmissionSnapshot or snapshot.tier_id != tier.id
            or type(snapshot.state) is not str or snapshot.state not in {"admitting", "quiesced"}
            or type(snapshot.draining) is not bool or type(snapshot.active_requests) is not int
            or (snapshot.draining and snapshot.state != "quiesced")
            or not 0 <= snapshot.active_requests <= _MAX_ADMISSION_COUNT
            or type(snapshot.member_active_requests) is not tuple
            or len(snapshot.member_active_requests) != len(tier.replicas)
        ):
            return unavailable
        counts = {}
        for pair in snapshot.member_active_requests:
            if type(pair) is not tuple or len(pair) != 2:
                return unavailable
            member, count = pair
            if (
                type(member) is not str or member in counts or type(count) is not int
                or not 0 <= count <= _MAX_ADMISSION_COUNT
            ):
                return unavailable
            counts[member] = count
        if set(counts) != {member.id for member in tier.replicas} or sum(counts.values()) != snapshot.active_requests:
            return unavailable
        return {"status": "available", "state": snapshot.state, "active_requests": snapshot.active_requests,
                "draining": snapshot.draining, "member_active_requests": dict(sorted(counts.items()))}
    except Exception:  # noqa: BLE001 - never serialize owner errors or its free-text reason
        return unavailable


def _capacity_replica_admission(tier: Tier, admission: Optional[TierAdmission]) -> dict:
    """Project one fully reconciled capacity-owner snapshot without reasons."""
    unavailable = {
        "status": "unavailable",
        "state": None,
        "active_requests": None,
        "draining": None,
        "member_active_requests": None,
        "max_concurrency": None,
        "members": None,
    }
    if admission is None:
        return unavailable
    try:
        snapshot = admission.snapshot(tier.id)
        configured = {member.id: member for member in tier.replicas}
        if (
            type(snapshot) is not AdmissionSnapshot
            or type(snapshot.tier_id) is not str
            or snapshot.tier_id != tier.id
            or type(snapshot.state) is not str
            or snapshot.state not in {"admitting", "quiesced"}
            or type(snapshot.draining) is not bool
            or type(snapshot.active_requests) is not int
            or not 0 <= snapshot.active_requests <= _MAX_ADMISSION_COUNT
            or snapshot.draining
            and (snapshot.state != "quiesced" or snapshot.active_requests == 0)
            or type(snapshot.max_concurrency) is not int
            or not 1 <= snapshot.max_concurrency <= _MAX_ADMISSION_COUNT
            or type(snapshot.member_active_requests) is not tuple
            or type(snapshot.members) is not tuple
            or len(snapshot.member_active_requests) != len(configured)
            or len(snapshot.members) != len(configured)
        ):
            return unavailable
        if type(snapshot.reason) is not str:
            return unavailable
        _reason_code(snapshot.reason)
        declared_caps = {}
        for member_id, member in configured.items():
            if type(member.max_concurrency) is not int or not 1 <= member.max_concurrency <= 100_000:
                return unavailable
            declared_caps[member_id] = member.max_concurrency
        effective_ceiling = tier.max_concurrency
        if effective_ceiling is None:
            effective_ceiling = sum(declared_caps.values())
        if (
            type(effective_ceiling) is not int
            or not 1 <= effective_ceiling <= _MAX_ADMISSION_COUNT
            or snapshot.max_concurrency != effective_ceiling
            or snapshot.active_requests > effective_ceiling
        ):
            return unavailable
        counts = {}
        for pair in snapshot.member_active_requests:
            if type(pair) is not tuple or len(pair) != 2:
                return unavailable
            member_id, count = pair
            if (
                type(member_id) is not str
                or member_id not in configured
                or member_id in counts
                or type(count) is not int
                or not 0 <= count <= declared_caps[member_id]
            ):
                return unavailable
            counts[member_id] = count
        if set(counts) != set(configured) or sum(counts.values()) != snapshot.active_requests:
            return unavailable
        members = {}
        for member in snapshot.members:
            if (
                type(member) is not MemberAdmissionSnapshot
                or type(member.tier_id) is not str
                or member.tier_id != tier.id
                or type(member.member_id) is not str
                or member.member_id not in configured
                or member.member_id in members
                or type(member.state) is not str
                or member.state not in {"admitting", "quiesced"}
                or type(member.active_requests) is not int
                or member.active_requests != counts[member.member_id]
                or type(member.max_concurrency) is not int
                or member.max_concurrency != declared_caps[member.member_id]
                or type(member.draining) is not bool
                or member.draining
                and (member.state != "quiesced" or member.active_requests == 0)
            ):
                return unavailable
            if type(member.reason) is not str:
                return unavailable
            _reason_code(member.reason)
            members[member.member_id] = {
                "id": member.member_id,
                "state": member.state,
                "active_requests": member.active_requests,
                "max_concurrency": member.max_concurrency,
                "draining": member.draining,
            }
        if set(members) != set(configured):
            return unavailable
        return {
            "status": "available",
            "state": snapshot.state,
            "active_requests": snapshot.active_requests,
            "draining": snapshot.draining,
            "member_active_requests": dict(sorted(counts.items())),
            "max_concurrency": effective_ceiling,
            "members": [members[member_id] for member_id in sorted(members)],
        }
    except Exception:  # noqa: BLE001 - never expose owner values or exceptions
        return unavailable


def _capacity_replica_pressure(tier: Tier, source: object) -> dict[str, ReplicaPressure]:
    """Copy one exact current cache envelope, quarantining malformed members."""
    member_ids = tuple(sorted(member.id for member in tier.replicas))
    unknown = {member_id: ReplicaPressure() for member_id in member_ids}
    if source is None:
        return unknown
    try:
        raw = source.peek(tier.id)
        if (
            type(raw) is not dict
            or len(raw) != len(member_ids)
            or any(type(member_id) is not str for member_id in raw)
            or set(raw) != set(member_ids)
        ):
            return unknown
    except Exception:
        return unknown
    result = {}
    for member_id in member_ids:
        try:
            result[member_id] = copy_replica_pressure(raw[member_id])
        except Exception:
            result[member_id] = ReplicaPressure()
    return result


def _with_pressure(members: list[dict], pressure: dict[str, ReplicaPressure]) -> None:
    for member in members:
        current = pressure[member["id"]]
        member.update({
            "freshness": current.freshness.value,
            "pressure_ppm": (
                current.pressure_ppm
                if current.freshness is PressureFreshness.FRESH
                else None
            ),
            "requests_state": current.requests_state.value,
            "kv_state": current.kv_state.value,
        })


def _metrics(provider: MetricsProvider, tier: Tier) -> MetricsSnapshot:
    try:
        result = provider(tier)
        if (
            isinstance(result, MetricsSnapshot)
            and result.status in {"available", "unavailable"}
        ):
            return result
    except Exception:  # noqa: BLE001 - one metrics fault must not fail the snapshot
        pass
    return MetricsSnapshot("unavailable", {}, "metrics_provider")


def _integer_arg(query: Mapping[str, list[str]], name: str) -> Optional[int]:
    values = query.get(name)
    if values is None:
        return None
    if len(values) != 1 or not values[0].isdigit():
        raise ValueError(f"{name} must be a non-negative integer")
    value = int(values[0])
    if value > 10_000_000:
        raise ValueError(f"{name} is too large")
    return value


def _scenario(
    query: Mapping[str, list[str]],
    *,
    context_limit: Optional[int],
    image_limit: Optional[int],
    video_limit: Optional[int],
    image_tokens_estimate: Optional[int],
    video_tokens_estimate: Optional[int],
) -> Optional[dict]:
    names = (
        "images", "videos", "input_tokens", "image_tokens", "video_tokens",
        "output_tokens",
    )
    if not any(name in query for name in names):
        return None
    images = _integer_arg(query, "images") or 0
    videos = _integer_arg(query, "videos") or 0
    input_tokens = _integer_arg(query, "input_tokens") or 0
    requested_image_tokens = _integer_arg(query, "image_tokens")
    requested_video_tokens = _integer_arg(query, "video_tokens")
    image_tokens = (
        requested_image_tokens
        if requested_image_tokens is not None
        else images * image_tokens_estimate
        if image_tokens_estimate is not None
        else None
    )
    video_tokens = (
        requested_video_tokens
        if requested_video_tokens is not None
        else videos * video_tokens_estimate
        if video_tokens_estimate is not None
        else None
    )
    output_tokens = _integer_arg(query, "output_tokens") or 0

    within_image_limit = None if image_limit is None else images <= image_limit
    within_video_limit = None if video_limit is None else videos <= video_limit
    context_tokens = None
    within_context = None
    if (
        (images == 0 or image_tokens is not None)
        and (videos == 0 or video_tokens is not None)
    ):
        context_tokens = (
            input_tokens + (image_tokens or 0) + (video_tokens or 0)
            + output_tokens
        )
        within_context = (
            context_tokens <= context_limit
            if context_limit is not None
            else None
        )
    if (
        within_image_limit is False
        or within_video_limit is False
        or within_context is False
    ):
        allowed = False
    elif (
        within_image_limit is True
        and within_video_limit is True
        and within_context is True
    ):
        allowed = True
    else:
        allowed = None
    notes = []
    if images > 0 and image_tokens is None:
        notes.append(
            "image_tokens or a configured image_tokens_estimate is required "
            "when images are present"
        )
    if videos > 0 and video_tokens is None:
        notes.append(
            "video_tokens or a configured video_tokens_estimate is required "
            "when videos are present"
        )
    return {
        "images": images,
        "videos": videos,
        "input_tokens": input_tokens,
        "image_tokens": image_tokens,
        "video_tokens": video_tokens,
        "image_tokens_source": (
            "request"
            if requested_image_tokens is not None
            else "configured_estimate"
            if images > 0 and image_tokens_estimate is not None
            else None
        ),
        "video_tokens_source": (
            "request"
            if requested_video_tokens is not None
            else "configured_estimate"
            if videos > 0 and video_tokens_estimate is not None
            else None
        ),
        "output_tokens": output_tokens,
        "context_tokens": context_tokens,
        "within_image_limit": within_image_limit,
        "within_video_limit": within_video_limit,
        "within_context_limit": within_context,
        "allowed": allowed,
        "note": "; ".join(notes) or None,
    }


def build_model_capacity(
    config: RouterConfig,
    availability,
    metrics_provider: MetricsProvider,
    query: Mapping[str, list[str]],
    *,
    admission: Optional[TierAdmission] = None,
    replica_pressure: object = None,
) -> dict:
    """Build a capacity snapshot for configured chat tiers."""
    supported = {
        "model", "gpu_role", "images", "videos", "input_tokens",
        "image_tokens", "video_tokens", "output_tokens",
    }
    if set(query) - supported:
        raise ValueError("unsupported query parameter")

    selected_alias: Optional[str] = None
    if "model" in query:
        values = query["model"]
        if len(values) != 1:
            raise ValueError("model must be specified once")
        selected_alias = normalize_model_alias(values[0])
        if selected_alias not in config.model_routes:
            raise KeyError(selected_alias)

    selected_role: Optional[str] = None
    if "gpu_role" in query:
        values = query["gpu_role"]
        if len(values) != 1 or _ROLE_RE.fullmatch(values[0]) is None:
            raise ValueError("invalid gpu_role")
        selected_role = values[0]

    aliases_by_tier: dict[str, list[str]] = {}
    for alias, tier_id in config.model_routes.items():
        aliases_by_tier.setdefault(tier_id, []).append(alias)

    rows = []
    for tier in config.tiers:
        aliases = sorted(aliases_by_tier.get(tier.id, ()))
        if selected_alias is not None and selected_alias not in aliases:
            continue
        capacity = _capacity_params(tier)
        gpu_role = _safe_text(capacity.get("gpu_role"), role=True)
        if selected_role is not None and gpu_role != selected_role:
            continue

        image_limit = _nonnegative_int(capacity.get("image_limit"))
        video_limit = _nonnegative_int(capacity.get("video_limit"))
        image_tokens_estimate = _nonnegative_int(
            capacity.get("image_tokens_estimate")
        )
        video_tokens_estimate = _nonnegative_int(
            capacity.get("video_tokens_estimate")
        )
        kv_capacity = _positive_int(capacity.get("kv_cache_capacity_tokens"))
        replica, ready = (
            replica_metadata(tier, availability) if tier.replicas else ({}, _readiness(availability, tier))
        )
        if replica:
            # Shared declared per-request policy is not aggregate KV capacity.
            kv_capacity = None
        effective = resolve_runtime_tier(tier, ready)
        reported = effective or tier
        context_limit = (
            reported.context_limit if reported.context_limit > 0 else None
        )
        live = (
            MetricsSnapshot("unavailable", {}, "replica_metrics_not_aggregated")
            if replica else _metrics(metrics_provider, reported)
        )
        values = dict(live.values) if live.status == "available" else {}
        usage = values.get("kv_cache_usage_fraction")
        used_tokens = None
        remaining_tokens = None
        if (
            kv_capacity is not None
            and isinstance(usage, (int, float))
            and 0.0 <= usage <= 1.0
        ):
            used_tokens = round(kv_capacity * usage)
            remaining_tokens = kv_capacity - used_tokens

        row = {
            "object": "model_capacity",
            "id": tier.id,
            "aliases": aliases,
            "model": (
                reported.model
                if tier.metadata_source != METADATA_UPSTREAM or effective is not None
                else None
            ),
            "loaded": ready.available,
            "readiness": {
                "state": ready.state,
                "reason": ready.reason
                if re.fullmatch(r"[A-Za-z0-9_]{1,64}", ready.reason or "")
                else "unavailable",
            },
            "engine": {
                "name": reported.engine,
                "quantization": reported.quantization,
            },
            "gpu": {
                "role": gpu_role,
                "name": _safe_text(capacity.get("gpu_name")),
                "memory_total_mib": _positive_int(
                    capacity.get("gpu_memory_total_mib")
                ),
            },
            "capacity": {
                "context_limit_tokens": context_limit,
                "kv_cache_capacity_tokens": kv_capacity,
                "full_context_concurrency": (
                    round(kv_capacity / context_limit, 3)
                    if kv_capacity is not None and context_limit is not None
                    else None
                ),
                "configured_max_concurrency": (
                    None if tier.max_concurrency == MAX_CONCURRENCY_AUTO
                    else tier.max_concurrency
                ),
                "scheduler_max_num_seqs": _positive_int(
                    capacity.get("scheduler_max_num_seqs")
                ),
                "model_memory_gib": _positive_number(
                    capacity.get("model_memory_gib")
                ),
            },
            "multimodal": {
                "admission_enabled": capacity.get("media_admission_enabled") is True,
                "image_limit": image_limit,
                "video_limit": video_limit,
                "image_tokens_estimate": image_tokens_estimate,
                "video_tokens_estimate": video_tokens_estimate,
            },
            "live": {
                "status": live.status,
                "reason": live.reason,
                "requests_running": values.get("requests_running"),
                "requests_waiting": values.get("requests_waiting"),
                "kv_cache_usage_fraction": usage,
                "kv_cache_used_tokens_estimate": used_tokens,
                "kv_cache_remaining_tokens_estimate": remaining_tokens,
                "preemptions_total": values.get("preemptions_total"),
                "multimodal_cache_queries_total": values.get(
                    "multimodal_cache_queries_total"
                ),
                "multimodal_cache_hits_total": values.get(
                    "multimodal_cache_hits_total"
                ),
                "generation_tokens_total": values.get("generation_tokens_total"),
                "generation_throughput_tokens_per_second": values.get(
                    "generation_throughput_tokens_per_second"
                ),
                "prefix_cache_queries_total": values.get(
                    "prefix_cache_queries_total"
                ),
                "prefix_cache_hits_total": values.get("prefix_cache_hits_total"),
                "prefix_cache_hit_rate": values.get("prefix_cache_hit_rate"),
            },
            "scenario": _scenario(
                query,
                context_limit=context_limit,
                image_limit=image_limit,
                video_limit=video_limit,
                image_tokens_estimate=image_tokens_estimate,
                video_tokens_estimate=video_tokens_estimate,
            ),
        }
        if replica:
            row.update(replica)
            if tier.replica_strategy == "capacity":
                row["admission"] = _capacity_replica_admission(tier, admission)
                pressure = _capacity_replica_pressure(tier, replica_pressure)
                _with_pressure(row["members"], pressure)
            else:
                row["admission"] = _replica_admission(tier, admission)
            row["capacity"]["scheduler_max_num_seqs"] = None
            row["capacity"]["model_memory_gib"] = None
            row["gpu"]["name"] = None
            row["gpu"]["memory_total_mib"] = None
        rows.append(row)
    return {"object": "list", "data": rows}


def engine_declared_concurrency(
    base_url: str,
    *,
    timeout: float = 1.0,
    max_bytes: int = _MAX_METRICS_BYTES,
    opener: Optional[Callable[..., object]] = None,
) -> Optional[int]:
    """Read one engine's declared scheduler concurrency, bounded and read-only.

    Serves ``max_concurrency = "auto"`` (flexibility:T023): the tier ceiling
    tracks what the engine itself declares instead of a hand-maintained
    router integer. Engine-agnostic by allowlist, not by branching: try the
    two common OpenAI-compatible runtime-info endpoints on the engine ROOT
    (the tier ``base_url`` with a trailing ``/v1`` stripped) and accept a
    positive integer from the allowlisted scheduler-capacity keys only:

    - SGLang: ``GET /server_info`` → ``max_running_requests``
    - vLLM:   ``GET /server_info``       → ``max_running_requests`` or
      ``max_num_seqs``

    Any transport, status, size, parse, or shape fault returns ``None``; the
    caller keeps its last known ceiling. No secrets are sent beyond the
    router's own authority, and responses are never echoed into errors.
    """
    parsed = urlsplit(base_url)
    path = (parsed.path or "").rstrip("/")
    root = path[: -len("/v1")] if path.endswith("/v1") else path
    # Prefer the supported endpoint; retain the alias for older engines.
    paths = [f"{root}/server_info", f"{root}/get_server_info"]
    transport = opener if opener is not None else urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect()
    ).open
    for candidate in paths:
        url = urlunsplit((parsed.scheme, parsed.netloc, candidate, "", ""))
        request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
        try:
            with transport(request, timeout=timeout) as response:
                status = getattr(response, "status", None) or response.getcode()
                if not isinstance(status, int) or not 200 <= status < 300:
                    continue
                payload = response.read(max_bytes + 1)
        except Exception:  # noqa: BLE001 - transport details stay private
            continue
        if len(payload) > max_bytes:
            continue
        try:
            body = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(body, dict):
            continue
        for key in ("max_running_requests", "max_num_seqs"):
            value = body.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                continue
            # Clamp to the router's own admission ceiling bound: an engine
            # reporting an absurd limit is treated as "at the router maximum",
            # never as an unbounded gate.
            return min(value, 100_000)
    return None


__all__ = [
    "MetricsSnapshot",
    "ReplicaPressureCache",
    "build_model_capacity",
    "engine_declared_concurrency",
    "fetch_engine_metrics",
    "fetch_vllm_metrics",
    "replica_metadata",
]
