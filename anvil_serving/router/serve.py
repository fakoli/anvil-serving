"""Thin capability gateway assembly and ``router run`` CLI.

Chat routing is intentionally small: a caller-selected alias in
``[router.model_routes]`` resolves to one local tier.  The gateway retains the
transport boundaries that matter in operation (authentication, dialect
translation, readiness, admission, SSE, transition control, and metadata-only
decision records) but has no classifier, profile, fallback chain, or cloud
path.  Its one fallback is the explicit ``[router.unavailable_redirects]``
table: an alias whose direct tier is verifiably not serving may be answered by
one other configured alias the caller already holds, decided once before
dispatch (ADR-0039 amendment of 2026-11-26).
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from .admission import AdmissionLease, TierAdmission, RouterAdmission, owned_dispatch, managed_router_admission, _member_id, _reason_code
from .audio import AudioGateway
from .realtime import RealtimeGateway
from .availability import (
    AlwaysAvailable,
    AvailabilityResult,
    HttpHealthAvailability,
    probe_found_unavailable,
    replica_identity_passed,
    resolve_runtime_tier,
    safe_check,
    safe_check_member,
)
from .backends import RelayBackend
from .backends.relay import _ClosingIterator, DiscoveryTransport, Transport, discover_single_model, is_relay_timeout
from .config import (
    ConfigError,
    CONTEXT_ADMISSION_UPSTREAM,
    MAX_CONCURRENCY_AUTO,
    METADATA_UPSTREAM,
    PRIVACY_LOCAL,
    RouterConfig,
    Tier,
    _REPLICA_ID_RE,
    has_reasoning_budget,
    load_snapshot,
    load_server_config,
    normalize_model_alias,
    validate_budget_layer,
)
from .decision_log import (
    AttemptRecord,
    DecisionLog,
    DecisionLogWriter,
    DecisionRecord,
    request_correlation,
    validated_replica_scheduler,
)
from .discovery import models_payload
from .dialects.translate import has_tool_artifacts
from .front_door import OperatorRoute, RouterPortInUseError, make_server
from .gateway import ProtocolGateway
from .internal import (
    Backend,
    BackendDelta,
    BackendClientError,
    InternalRequest,
    ModelDelta,
    NoAvailableTierError,
    StructuredResult,
    estimate_tokens,
)
from .media_admission import evaluate_media_admission
from .model_capacity import (
    MetricsProvider,
    ReplicaPressureCache,
    build_model_capacity,
    engine_declared_concurrency,
    fetch_engine_metrics,
)
from .model_metadata import (
    build_model_capabilities,
    build_model_fingerprints,
    build_router_status,
)
from .identity import load_webui_bindings
from .purpose import PurposeRouter
from .memory import MemoryRouter
from .request_control import (
    RequestCancelledError,
    RequestControl,
    RequestDeadlineExceeded,
    request_control,
)
from .router_telemetry import (
    RouterMetrics,
    UNKNOWN_LABEL,
    aggregate_stats,
    classify_request_outcome,
    find_request,
    render_capacity_prometheus,
    render_process_prometheus,
    render_prometheus,
)
from .tier_health import build_tier_health
from .trace_export import TraceExporter
from .workloads import RouterWorkloadRegistry, RouterWorkloadToken
from ..observability.workloads import WorkloadOutcome, WorkloadState
from .. import envfile
from .. import mcp as mcp_facade
from ..a2a.tasks import A2AMediaTasks
from ..control_plane.authorization import (
    AuthorizationError,
    load_authorization_policy,
)
from ..control_plane.mcp.controller_client import remote_controller_request
from ..control_plane.mcp.errors import ToolError
from ..control_plane.mcp.protocol import (
    CLIENT_CAPABILITIES_META_KEY,
    CLIENT_INFO_META_KEY,
    PROTOCOL_VERSION_META_KEY,
)
from ..graceful import serve_until_signal
from ..media.artifacts import ArtifactStore
from ..media.cli import DEFAULT_REGISTRY
from ..media.comfyui import ComfyUIClient
from ..media.errors import MediaError
from ..media.jobs import MediaJobStore
from ..media.operations import MediaOperations
from ..media.worker import MediaArtifactCapture, MediaJobReconciler, MediaReconciliationLoop
from ..media.workflows import WorkflowRegistry
from ..paths import config_path as operator_config_path
from ..paths import first_existing


class _AdmissionIterator:
    """Release a per-tier admission lease when a stream ends or is closed."""

    def __init__(
        self,
        factory: Callable[[], Iterator[BackendDelta]],
        lease: AdmissionLease,
        on_complete: Callable[[], None],
        *,
        on_cancel: Optional[Callable[[], None]] = None,
        on_close: Optional[Callable[[], None]] = None,
        resources: Tuple[object, ...] = (),
    ) -> None:
        self._factory = factory
        self._lease = lease
        self._on_complete = on_complete
        self._on_cancel = on_cancel
        self._on_close = on_close
        self._resources = resources
        self._inner: Optional[Iterator[BackendDelta]] = None
        self._closed = False
        self._completed = False

    def __iter__(self) -> "_AdmissionIterator":
        return self

    def __next__(self) -> BackendDelta:
        if self._closed:
            raise StopIteration
        try:
            if self._inner is None:
                self._inner = iter(self._factory())
            return next(self._inner)
        except StopIteration:
            try:
                self._completed = True
                self._on_complete()
            finally:
                self.close()
            raise
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            # A front door can close a returned iterator before its first
            # ``next``. Previously that released admission but lost the one
            # terminal decision record for the accepted request.
            if self._inner is None and not self._completed and self._on_cancel is not None:
                self._on_cancel()
            closer = getattr(self._inner, "close", None)
            if callable(closer):
                closer()
        finally:
            try:
                for resource in self._resources:
                    closer = getattr(resource, "close", None)
                    if callable(closer):
                        closer()
            finally:
                try:
                    self._lease.release()
                finally:
                    if self._on_close is not None:
                        self._on_close()


class RouterWorkloadStream:
    """Separate backend cleanup from delivery-aware observational finalization.

    The front door retains this object before start() so eager failures can
    still be finalized after their error response is delivered. Ordinary
    iterator callers may use it directly; close() is the fallback disconnect.
    """

    def __init__(self, factory, token: Optional[RouterWorkloadToken], router_permit=None) -> None:
        self._router_permit = router_permit
        self._factory = factory
        self._token = token
        self._inner = None
        self._started = False
        self._closed = False
        self._finished = False
        self.generation_failed = False

    def start(self) -> "RouterWorkloadStream":
        if not self._started and not self._closed:
            self._started = True
            try:
                if self._router_permit is None:
                    self._inner = self._factory()
                else:
                    with self._router_permit.bind():
                        self._inner = self._factory()
            except BaseException:
                self.generation_failed = True
                raise
            finally:
                self._factory = None
        return self

    def __iter__(self):
        return self.start()

    def __next__(self):
        if self._closed:
            raise StopIteration
        self.start()
        if self._inner is None:
            raise StopIteration
        try:
            return next(self._inner)
        except StopIteration:
            raise
        except BaseException:
            self.generation_failed = True
            raise

    def close_upstream(self) -> None:
        if self._closed:
            return
        closer = getattr(self._inner, "close", None)
        if callable(closer):
            closer()
        self._closed = True
        self._factory = None

    def finish_delivery(self, outcome: Optional[WorkloadOutcome] = None) -> None:
        if self._finished:
            return
        self.close_upstream()  # A refused concurrent close is still owned work.
        self._finished = True
        try:
            if self._token is not None:
                try:
                    self._token.finish(outcome)
                except Exception:
                    pass  # observation never owns response or admission success
        finally:
            if self._router_permit is not None:
                self._router_permit.release()

    def close(self) -> None:
        self.finish_delivery(None if self.generation_failed else WorkloadOutcome.DISCONNECTED)


_WILDCARD_HOSTS = {"", "0.0.0.0", "::"}


def _warn_if_public_bind(host: str, *, authed: bool = False,
                         allow_unauthenticated: bool = False) -> None:
    """Warn when the front door is exposed beyond loopback.

    An unauthenticated non-loopback bind is refused with :class:`ConfigError`
    unless ``allow_unauthenticated`` records an explicit operator choice.
    """
    public = host in _WILDCARD_HOSTS
    if not public:
        try:
            public = not ipaddress.ip_address(host).is_loopback
        except ValueError:
            public = True
    if not public:
        return
    if not authed and not allow_unauthenticated:
        raise ConfigError(
            f"refusing to bind {host!r} without authentication: use 127.0.0.1 "
            "(not localhost) or configure [server].auth_env, or pass "
            "--allow-unauthenticated-public-bind to accept an open front door"
        )
    if authed:
        message = (
            f"\n[anvil-serving] NOTE: binding to {host!r} exposes the front door "
            "on the network; bearer authentication is configured. Prefer TLS or "
            "a private network in front of the gateway.\n"
        )
    else:
        message = (
            f"\n[anvil-serving] WARNING: binding to {host!r} exposes the front "
            "door on the network with no authentication. Use 127.0.0.1 or "
            "configure [server].auth_env.\n"
        )
    print(message, file=sys.stderr, flush=True)


def build_backend_for_tier(
    tier: Tier,
    *,
    env: Optional[Mapping[str, str]] = None,
    transport: Optional[Transport] = None,
    timeout: float = 120.0,
    model_discovery_transport: Optional[DiscoveryTransport] = None,
) -> Backend:
    """Build the relay for one configured local chat tier."""
    if tier.privacy != PRIVACY_LOCAL:
        raise ConfigError(
            f"capability-alias tier {tier.id!r} must have privacy='local'"
        )
    if tier.model is None and tier.metadata_source != METADATA_UPSTREAM:
        tier = discover_single_model(tier, transport=model_discovery_transport)
    return RelayBackend(tier, env=env, transport=transport, timeout=timeout)


class ReplicaRuntime:
    """Existing relay adapters for one explicitly selected replica tier."""

    def __init__(self, members: Mapping[str, Backend]) -> None:
        copied = dict(members)
        self._members: Mapping[str, Backend] = MappingProxyType(copied)
        self._member_ids = tuple(copied)
        self._thread_local = threading.local()

    @property
    def member_ids(self) -> tuple[str, ...]:
        """Return the exact declared member IDs in configuration order."""
        return self._member_ids

    def member_backend(self, member_id: str) -> Backend:
        """Return one declared adapter without exposing the rejected operand."""
        if type(member_id) is not str or member_id not in self._members:
            raise ValueError("replica member is not declared")
        return self._members[member_id]

    def generate(self, request: InternalRequest) -> Iterator[BackendDelta]:
        """Refuse implicit member selection; T008 owns that decision."""
        self._thread_local.selected_backend = None
        raise RuntimeError("replica member selection is required")

    def generate_member(
        self, member_id: str, request: InternalRequest
    ) -> Iterator[BackendDelta]:
        """Invoke exactly one declared member and retain its side-channel owner."""
        self._thread_local.selected_backend = None
        backend = self.member_backend(member_id)
        self._thread_local.selected_backend = backend
        from .internal import usage_invocation
        invocation = usage_invocation(request)
        if invocation is not None and not getattr(backend, "usage_transport_boundary", False):
            invocation.ambiguous_dispatch()
        iterator = iter(backend.generate(request))
        return iterator

    def get_last_structured(self) -> Optional[StructuredResult]:
        """Delegate to the member successfully invoked by this thread."""
        backend = getattr(self._thread_local, "selected_backend", None)
        fn = getattr(backend, "get_last_structured", None)
        return fn() if callable(fn) else None

    def get_last_normalized_usage(self):
        backend = getattr(self._thread_local, "selected_backend", None)
        fn = getattr(backend, "get_last_normalized_usage", None)
        return fn() if callable(fn) else None


def build_backends(
    config: RouterConfig,
    *,
    env: Optional[Mapping[str, str]] = None,
    transport: Optional[Transport] = None,
    model_discovery_transport: Optional[DiscoveryTransport] = None,
) -> Tuple[Dict[str, Backend], List[Tuple[str, str]]]:
    """Build every configured chat-tier relay.

    The second tuple member is retained for the CLI's stable introspection
    shape; a local-only configuration has no credential-skipped cloud tier.
    """
    backends: Dict[str, Backend] = {}
    for tier in config.tiers:
        timeout = tier.timeout if tier.timeout is not None else config.relay_timeout
        if tier.replicas:
            members = {
                member.id: build_backend_for_tier(
                    replace(tier, base_url=member.base_url, replicas=()),
                    env=env,
                    transport=transport,
                    timeout=timeout,
                    model_discovery_transport=model_discovery_transport,
                )
                for member in tier.replicas
            }
            backends[tier.id] = ReplicaRuntime(members)
        else:
            backends[tier.id] = build_backend_for_tier(
                tier,
                env=env,
                transport=transport,
                timeout=timeout,
                model_discovery_transport=model_discovery_transport,
            )
    return backends, []


def _auto_concurrency_log(message: str) -> None:
    print(f"[anvil-serving] {message}", file=sys.stderr, flush=True)


class _ConcurrencyLimitedBackend:
    """Apply an optional configured in-flight cap to one configured tier."""

    def __init__(self, inner: Backend, max_concurrency: int, *, semaphore=None) -> None:
        self._inner = inner
        self._sem = semaphore if semaphore is not None else threading.BoundedSemaphore(max_concurrency)
        self._usage_local = threading.local()

    @property
    def usage_transport_boundary(self):
        return getattr(self._inner, "usage_transport_boundary", False)

    def generate(self, request: InternalRequest) -> Iterator[BackendDelta]:
        return self._generate(self._inner.generate, request)

    def generate_member(
        self, member_id: str, request: InternalRequest
    ) -> Iterator[BackendDelta]:
        """Apply this logical tier's one ceiling to any selected member."""
        generate_member = getattr(self._inner, "generate_member", None)
        if not callable(generate_member):
            raise RuntimeError("replica member selection is required")
        return self._generate(generate_member, member_id, request)

    def _generate(
        self,
        generate: Callable[..., Iterator[BackendDelta]],
        *args: object,
    ) -> Iterator[BackendDelta]:
        self._usage_local.backend = None
        control = request_control(args[-1])
        if control is None:
            control = RequestControl()
        control.begin_admission_wait()
        while not self._sem.acquire(timeout=control.admission_wait_seconds()):
            control.check_admission()
        try:
            control.check_admission()
            control.end_admission_wait()
            control.check()
            self._usage_local.backend = self._inner
            inner = iter(generate(*args))
        except BaseException:
            self._sem.release()
            raise

        # A generator's finally block never runs when it is closed before its
        # first next(). The explicit owner also closes eager upstream resources.
        return _ClosingIterator(inner, self._sem.release)

    def get_last_structured(self) -> Optional[StructuredResult]:
        fn = getattr(self._inner, "get_last_structured", None)
        return fn() if callable(fn) else None

    def get_last_normalized_usage(self):
        backend = getattr(self._usage_local, "backend", None)
        fn = getattr(backend, "get_last_normalized_usage", None)
        return fn() if callable(fn) else None


class _AutoConcurrencyGate:
    """Dynamic in-flight cap whose ceiling tracks the engine's declared concurrency.

    flexibility:T023: backs ``max_concurrency = "auto"``. Until the first
    engine report arrives the gate is unlimited (the engine still enforces
    its own scheduler limit); ``set_ceiling`` then bounds dispatch. Lowering
    the ceiling never revokes in-flight requests — new dispatches wait until
    in-flight drops to the new ceiling, exactly like a semaphore swap would.
    """

    def __init__(self, inner: Backend, tier_id: str) -> None:
        self._inner = inner
        self._tier_id = tier_id
        self._usage_local = threading.local()
        self._cond = threading.Condition()
        self._in_flight = 0
        self._ceiling: Optional[int] = None

    def ceiling(self) -> Optional[int]:
        with self._cond:
            return self._ceiling

    def set_ceiling(self, value: Optional[int]) -> None:
        with self._cond:
            if value == self._ceiling:
                return
            self._ceiling = value
            self._cond.notify_all()

    @property
    def usage_transport_boundary(self):
        return getattr(self._inner, "usage_transport_boundary", False)

    def generate(self, request: InternalRequest) -> Iterator[BackendDelta]:
        return self._generate(self._inner.generate, request)

    def generate_member(
        self, member_id: str, request: InternalRequest
    ) -> Iterator[BackendDelta]:
        generate_member = getattr(self._inner, "generate_member", None)
        if not callable(generate_member):
            raise RuntimeError("replica member selection is required")
        return self._generate(generate_member, member_id, request)

    def _generate(
        self,
        generate: Callable[..., Iterator[BackendDelta]],
        *args: object,
    ) -> Iterator[BackendDelta]:
        self._usage_local.backend = None
        request = args[-1]
        control = request_control(request)
        if control is None:
            control = RequestControl()
        control.begin_admission_wait()
        with self._cond:
            while self._ceiling is not None and self._in_flight >= self._ceiling:
                self._cond.wait(timeout=control.admission_wait_seconds())
                control.check_admission()
            self._in_flight += 1
        try:
            control.check_admission()
            control.end_admission_wait()
            control.check()
            self._usage_local.backend = self._inner
            inner = iter(generate(*args))
        except BaseException:
            with self._cond:
                self._in_flight -= 1
                self._cond.notify_all()
            raise
        return _ClosingIterator(inner, self._release)

    def _release(self) -> None:
        with self._cond:
            self._in_flight -= 1
            self._cond.notify_all()

    def get_last_structured(self) -> Optional[StructuredResult]:
        fn = getattr(self._inner, "get_last_structured", None)
        return fn() if callable(fn) else None

    def get_last_normalized_usage(self):
        backend = getattr(self._usage_local, "backend", None)
        fn = getattr(backend, "get_last_normalized_usage", None)
        return fn() if callable(fn) else None


class _AutoConcurrencyRefresher:
    """Poll auto tiers' engine info and push declared ceilings into their gates.

    Bounded, read-only, stdlib-only. A transport or shape fault keeps the
    gate's last known ceiling; the tier is never hidden and routing never
    falls back. Effective-value changes are logged once each.
    """

    def __init__(
        self,
        gates: Mapping[str, Tuple[_AutoConcurrencyGate, str]],
        *,
        interval: float,
        timeout: float,
        max_bytes: int,
        opener: Optional[Callable[..., object]] = None,
        log: Optional[Callable[[str], None]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._gates = dict(gates)
        self._interval = max(1.0, interval)
        self._timeout = timeout
        self._max_bytes = max_bytes
        self._opener = opener
        self._log = log
        self._clock = clock
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._wake = threading.Event()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="auto-concurrency", daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=self._interval + self._timeout + 2.0)

    def refresh_once(self) -> None:
        """One bounded poll across all auto tiers; also the unit-test seam."""
        for tier_id, (gate, base_url) in self._gates.items():
            value = engine_declared_concurrency(
                base_url, timeout=self._timeout, max_bytes=self._max_bytes,
                opener=self._opener,
            )
            if value is None:
                # Unresolved (transport/shape fault or no declared limit):
                # keep the last known ceiling. The engine still enforces its
                # own scheduler limit; a stale router ceiling is the
                # conservative direction.
                continue
            previous = gate.ceiling()
            if value != previous:
                gate.set_ceiling(value)
                if self._log is not None:
                    self._log(
                        f"tier {tier_id!r}: auto max_concurrency resolved to {value}"
                    )

    def _run(self) -> None:
        while not self._stop.is_set():
            self.refresh_once()
            # Fixed-delay, not fixed-rate: a probe that overruns the interval
            # must never collapse the sleep to zero (busy-loop protection).
            if self._wake.wait(timeout=self._interval):
                self._wake.clear()
                return


def _configured_replica_members(config: RouterConfig) -> dict[str, tuple[str, ...]]:
    """Use the same declared membership for volatile and durable admission."""
    return {
        tier.id: tuple(member.id for member in tier.replicas)
        for tier in config.tiers if tier.replicas
    }


def _configured_admission(
    config: RouterConfig, *, on_state_change: Optional[Callable[[str], None]] = None,
) -> TierAdmission:
    """Share the exact replica reservation contract across both startup paths."""
    replicas = tuple(tier for tier in config.tiers if tier.replicas)
    return TierAdmission(
        (tier.id for tier in config.tiers),
        replica_members=_configured_replica_members(config),
        tier_max_concurrency={
            tier.id: tier.max_concurrency for tier in replicas
            if tier.max_concurrency is not None
        },
        member_max_concurrency={
            tier.id: {
                member.id: member.max_concurrency for member in tier.replicas
                if member.max_concurrency is not None
            }
            for tier in replicas
        },
        replica_strategies={tier.id: tier.replica_strategy for tier in replicas},
        on_state_change=on_state_change,
    )


@dataclass(frozen=True)
class RouteRuntimeSnapshot:
    """The immutable routing view captured by one admitted chat request."""

    route_revision: int
    effective_route_sha256: str
    config: RouterConfig
    backends: Mapping[str, Backend]


@dataclass(frozen=True)
class RouteUpdateHold:
    """An in-memory gate which prevents new bindings in one update scope."""

    update_id: str
    expected_revision: int
    tier_ids: tuple[str, ...]
    aliases: tuple[str, ...]


class _RouteTerminalLease:
    def __init__(self, owner: "RoutingBackend", revision: int, tier_id: str) -> None:
        self._owner, self._revision, self._tier_id = owner, revision, tier_id
        self._closed = False

    def close(self) -> None:
        with self._owner._route_lock:
            if self._closed:
                return
            key = (self._revision, self._tier_id)
            count = self._owner._route_terminals.get(key)
            if type(count) is not int or count <= 0:
                raise RuntimeError("route terminal accounting underflow")
            self._closed = True
            if count == 1:
                del self._owner._route_terminals[key]
            else:
                self._owner._route_terminals[key] = count - 1
            self._owner._route_condition.notify_all()


@dataclass(frozen=True)
class UnavailableRedirect:
    """The skipped source of one configured unavailable redirect."""

    alias: str
    tier: Tier
    readiness_reason: str


@dataclass(frozen=True)
class RouteBinding:
    """Request-local immutable tier/backend selection and terminal lease."""

    snapshot: RouteRuntimeSnapshot
    alias: str
    tier: Tier
    backend: Backend | None
    route_association: object
    terminal_lease: _RouteTerminalLease
    # Set only when a configured unavailable redirect bound ``alias`` and
    # ``tier`` in place of the caller's own; it names that skipped source.
    redirect: Optional[UnavailableRedirect] = None
    # Seconds the redirect decision took, readiness probe included.  It runs
    # before admission, so request latency adds it back.
    planning_s: float = 0.0


class RoutingBackend:
    """Resolve one configured capability alias and relay to its one tier."""

    def __init__(
        self,
        config: RouterConfig,
        backends: Mapping[str, Backend],
        *,
        availability: Optional[object] = None,
        admission: Optional[TierAdmission] = None,
        capacity_metrics: Optional[MetricsProvider] = None,
        decision_log: Optional[DecisionLog] = None,
        start_background: bool = True,
    ) -> None:
        self._config = config
        self._backends: Dict[str, Backend] = {}
        auto_gates: Dict[str, Tuple[_AutoConcurrencyGate, str]] = {}
        for tier_id, backend in backends.items():
            tier = config.tier(tier_id)
            if tier.replicas or tier.max_concurrency is None:
                self._backends[tier_id] = backend
            elif tier.max_concurrency == MAX_CONCURRENCY_AUTO:
                gate = _AutoConcurrencyGate(backend, tier_id)
                self._backends[tier_id] = gate
                auto_gates[tier_id] = (gate, tier.base_url)
            else:
                self._backends[tier_id] = _ConcurrencyLimitedBackend(
                    backend, tier.max_concurrency
                )
        self._auto_refresher = (
            _AutoConcurrencyRefresher(
                auto_gates,
                interval=config.availability_probe_interval,
                timeout=max(1.0, config.availability_probe_timeout * 2),
                max_bytes=config.availability_probe_max_bytes,
                log=_auto_concurrency_log,
            )
            if auto_gates
            else None
        )
        if self._auto_refresher is not None and start_background:
            self._auto_refresher.start()
        self._availability = availability if availability is not None else AlwaysAvailable()
        # A valid media-only gateway has no chat tiers to admit. Its chat
        # surface fails closed during route resolution before admission is
        # consulted, so do not invent a placeholder tier merely to initialize
        # tier admission state.
        self._admission = (
            admission
            if admission is not None
            else _configured_admission(config) if config.tiers else None
        )
        self._capacity_metrics = fetch_engine_metrics if capacity_metrics is None else capacity_metrics
        self._replica_pressure = ReplicaPressureCache(
            tuple(tier for tier in config.tiers if tier.replicas and tier.replica_strategy == "capacity"),
            metrics_provider=self._capacity_metrics,
        )
        self._started_at = time.time()
        # Capture immutable build/config identity once for terminal records;
        # a later status read is not evidence of what served this request.
        request_identity = build_router_status(config, started_at=self._started_at)
        self._request_config_sha256 = request_identity["config_sha256"]
        self._router_version = request_identity["package_version"]
        # The boot configuration hash above is an owner identity and never
        # changes.  Route revisions are a separate, request-pinned identity.
        self._route_lock = threading.RLock()
        self._route_condition = threading.Condition(self._route_lock)
        self._route_holds: dict[str, RouteUpdateHold] = {}
        self._route_terminals: dict[tuple[int, str], int] = {}
        self._route_drain_usage_store = None
        self._route_drain_usage_authority = None
        self._route_backend_factory: Optional[Callable[[RouterConfig], Mapping[str, Backend]]] = None
        from .route_updates import freeze_config, route_digest
        frozen_config = freeze_config(config)
        self._config = frozen_config
        self._active_route_runtime = RouteRuntimeSnapshot(
            0, route_digest(frozen_config), frozen_config, MappingProxyType(dict(self._backends)),
        )
        # `is None`, not truthiness: DecisionLog defines __len__, so an empty
        # (sink-enabled) log is falsy and `or` would silently replace it.
        self._decision_log = DecisionLog() if decision_log is None else decision_log
        self._metrics = RouterMetrics.from_config(frozen_config)
        self._thread_local: threading.local = threading.local()
        self._realtime_gateway: Optional[RealtimeGateway] = None
        self._workload_registry: Optional[RouterWorkloadRegistry] = None
        self._trace_exporter: Optional[TraceExporter] = None
        self._router_admission = RouterAdmission(self._request_config_sha256)

    def set_route_backend_factory(self, factory: Callable[[RouterConfig], Mapping[str, Backend]]) -> None:
        """Install the startup-owned backend constructor for candidate routes."""
        self._route_backend_factory = factory

    def set_route_drain_usage(self, usage_store, usage_authority) -> None:
        """Install the managed accounting reader used for destructive drains."""
        self._route_drain_usage_store = usage_store
        self._route_drain_usage_authority = usage_authority

    def set_realtime_gateway(self, realtime: Optional[RealtimeGateway]) -> None:
        """Install the front-door-owned realtime gateway for health reporting."""
        self._realtime_gateway = realtime

    def route_drain_accounting_ready(self) -> bool:
        """Whether a destructive route drain has its durable authority."""
        return self._route_drain_usage_store is not None and callable(self._route_drain_usage_authority)

    def _durable_route_drain_pending(self, tier_ids: tuple[str, ...]) -> int:
        store = self._route_drain_usage_store
        authority = self._route_drain_usage_authority
        if store is None or not callable(authority):
            # An in-process counter cannot prove a crash-durable start was
            # finalized. Never let an absent accounting reader authorize a
            # selected tier's destructive drain.
            return 1
        try:
            scope = authority()
            return store.unresolved_route_starts(tier_ids, authority_scope=scope)
        except Exception:
            # A destructive drain must not turn an unavailable/ambiguous ledger
            # read into permission to unload its selected tier.
            return 1

    def active_route_snapshot(self) -> RouteRuntimeSnapshot:
        with self._route_lock:
            return self._active_route_runtime

    def _held_route(self, alias: str, tier_id: str) -> bool:
        return any(alias in hold.aliases or tier_id in hold.tier_ids for hold in self._route_holds.values())

    def _plan_unavailable_redirect(
        self, request: InternalRequest, alias: str, allowed: Optional[Callable[[str], bool]],
    ) -> Optional[tuple[RouteRuntimeSnapshot, str, Tier, str]]:
        """Decide the one configured redirect for ``alias``, or ``None``.

        The single fallback decision in the gateway (ADR-0039 amendment of
        2026-11-26).  It runs before the route lock because readiness may
        probe, and before usage accounting names a route.  Every doubt answers
        ``None``: the caller stays on its own alias and gets today's response.
        """
        try:
            return self._decide_unavailable_redirect(request, alias, allowed)
        except Exception:  # noqa: BLE001 - an optional decision never costs the request its own alias
            return None

    def _source_admitting(self, tier_id: str) -> bool:
        """Whether a redirect source is admitting; any fault reads as not."""
        try:
            return self._admission is not None and self._admission.snapshot(tier_id).state == "admitting"
        except Exception:  # noqa: BLE001 - a redirect needs positive evidence
            return False

    def _decide_unavailable_redirect(
        self, request: InternalRequest, alias: str, allowed: Optional[Callable[[str], bool]],
    ) -> Optional[tuple[RouteRuntimeSnapshot, str, Tier, str]]:
        snapshot = self.active_route_snapshot()
        config = snapshot.config
        target_alias = config.unavailable_redirects.get(alias)
        if target_alias is None or not callable(allowed):
            return None
        source, target = config.route_tier(alias), config.route_tier(target_alias)
        if source is None or target is None or source.id == target.id or source.replicas:
            # Load-time validation holds for the boot config; a live alias move
            # can still point both names at one tier.
            return None
        # A redirect never widens a credential, and an unauthorized caller
        # never causes a probe.
        if allowed(target_alias) is not True:
            return None
        # Advisory: a source that is already quiesced costs no readiness call.
        # The bind re-reads admission under the route lock, authoritatively.
        if not self._source_admitting(source.id):
            return None
        # Only a current, completed observation counts.  An availability
        # provider that cannot attest one never triggers a redirect, and an
        # expired result served while another probe is in flight is not one.
        completed = getattr(self._availability, "check_completed", None)
        readiness = completed(source) if callable(completed) else None
        if not probe_found_unavailable(readiness):
            return None
        # Today's answer must be the unavailable one: a request the source
        # would refuse for context, media or tools keeps that refusal.  An
        # upstream-metadata source is refused as unavailable before any of them.
        if source.metadata_source != METADATA_UPSTREAM and not self._fits(request, source):
            return None
        effective = target
        if target.metadata_source == METADATA_UPSTREAM:
            effective = resolve_runtime_tier(target, self._availability_for(target))
        if effective is None or not self._fits(request, effective):
            return None
        if target.thinking_budget_field is not None and any(
            has_reasoning_budget(layer)
            for layer in (
                request.raw,
                source.extra_body_defaults or {},
                source.extra_body or {},
                target.extra_body_defaults or {},
                target.extra_body or {},
            )
        ):
            return None
        return snapshot, target_alias, target, readiness.reason

    def bind_route_request(
        self, request: InternalRequest, *, redirect_allowed: Optional[Callable[[str], bool]] = None,
    ) -> RouteBinding:
        """Capture a complete route before usage accounting or admission begins.

        ``redirect_allowed`` is the authenticated caller's own grant check for
        another alias.  Without it no configured redirect is ever taken.
        """
        existing = request.raw.get("_anvil_route_binding")
        if isinstance(existing, RouteBinding):
            return existing
        from .usage_store import RouteAssociation
        alias = normalize_model_alias(request.model)
        planned, planning_s = None, 0.0
        # An alias with no redirect entry is neither planned nor timed, so its
        # requests are measured exactly as they were before the table existed.
        if alias in self.active_route_snapshot().config.unavailable_redirects:
            plan_started = time.monotonic()
            planned = self._plan_unavailable_redirect(request, alias, redirect_allowed)
            planning_s = time.monotonic() - plan_started
        with self._route_lock:
            snapshot = self._active_route_runtime
            tier = snapshot.config.route_tier(alias)
            if tier is None:
                self._metrics.record_request(
                    alias=alias,
                    tier=UNKNOWN_LABEL,
                    model=UNKNOWN_LABEL,
                    outcome="rejected",
                    e2e_seconds=planning_s,
                )
                self._metrics.record_admission_rejection(
                    alias=alias,
                    tier=UNKNOWN_LABEL,
                    model=UNKNOWN_LABEL,
                    reason="unknown_model",
                )
                raise NoAvailableTierError(request.model, (), kind="unknown_model")
            if self._held_route(alias, tier.id):
                self._metrics.record_request(
                    alias=alias,
                    tier=tier.id,
                    model=tier.model,
                    outcome="rejected",
                    e2e_seconds=planning_s,
                )
                self._metrics.record_admission_rejection(
                    alias=alias,
                    tier=tier.id,
                    model=tier.model,
                    reason="route_held",
                )
                raise NoAvailableTierError(request.model, (tier.id,), kind="unavailable")
            redirect = None
            # The plan is honored only for the exact snapshot it was made
            # against and never into a route an operator is holding.  An
            # operator quiesce of the source is a decision, not an outage, and
            # it is read here, after the probe, so one that landed meanwhile wins.
            if (
                planned is not None
                and planned[0] is snapshot
                and not self._held_route(planned[1], planned[2].id)
                and self._source_admitting(tier.id)
            ):
                redirect = UnavailableRedirect(alias, tier, planned[3])
                alias, tier = planned[1], planned[2]
            fingerprint_fields = (tier.params or {}).get("fingerprint")
            fingerprint = (
                hashlib.sha256(json.dumps(dict(fingerprint_fields), sort_keys=True,
                                          separators=(",", ":")).encode()).hexdigest()
                if isinstance(fingerprint_fields, Mapping) else None
            )
            association = RouteAssociation(route_id=tier.id, backend_id=tier.id,
                                           route_revision=snapshot.route_revision,
                                           effective_route_sha256=snapshot.effective_route_sha256,
                                           configured_model=tier.model, observed_model=None,
                                           configured_fingerprint_sha256=fingerprint)
            lease = _RouteTerminalLease(self, snapshot.route_revision, tier.id)
            key = (snapshot.route_revision, tier.id)
            self._route_terminals[key] = self._route_terminals.get(key, 0) + 1
            binding = RouteBinding(snapshot, alias, tier, snapshot.backends.get(tier.id), association, lease,
                                   redirect, planning_s)
            request.raw["_anvil_route_binding"] = binding
            return binding

    def finish_route_request(self, request: InternalRequest) -> None:
        if not isinstance(request, InternalRequest):
            return
        binding = request.raw.get("_anvil_route_binding")
        if isinstance(binding, RouteBinding):
            binding.terminal_lease.close()

    def _memory_transition(self, tier_ids=(), aliases=()):
        guard = self._router_admission.memory_maintenance
        if guard is not None:
            primary = self.active_route_snapshot().config.route_tier("llm.primary")
            if "llm.primary" in aliases or (primary and primary.id in tier_ids):
                return guard.transition()
        return nullcontext()

    def memory_inference_ready(self) -> bool:
        """Check the declared extraction route, without redirect or substitution."""
        with self._route_lock:
            snapshot = self._active_route_runtime
            tier = snapshot.config.route_tier("llm.primary")
            if tier is None or self._held_route("llm.primary", tier.id):
                return False
        if not self._source_admitting(tier.id):
            return False
        if tier.replicas:
            return any(
                member.state == "admitting" and replica_identity_passed(
                    tier, self._availability.probe_member_now(tier, member.member_id))
                for member in self._admission.snapshot(tier.id).members
            )
        result = self._availability.probe_now(tier)
        if not result.available:
            return False
        if tier.metadata_source == METADATA_UPSTREAM:
            return resolve_runtime_tier(tier, result) is not None
        return bool(tier.model_identity and tier.model and result.expected_model == tier.model
                    and result.observed_model == tier.model)

    def begin_route_update_hold(self, *, update_id: str, expected_revision: int,
                                tier_ids: Sequence[str] = (), aliases: Sequence[str] = ()) -> RouteUpdateHold:
        if type(update_id) is not str or not update_id:
            raise ValueError("route update id is required")
        with self._memory_transition(tier_ids, aliases), self._route_lock:
            if expected_revision != self._active_route_runtime.route_revision:
                raise ValueError("stale route revision")
            hold = RouteUpdateHold(update_id, expected_revision, tuple(sorted(set(tier_ids))), tuple(sorted(set(aliases))))
            if not hold.tier_ids and not hold.aliases:
                raise ValueError("route update scope is required")
            self._route_holds[update_id] = hold
            return hold

    def wait_route_update_drain(self, hold: RouteUpdateHold, timeout: float) -> dict:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            with self._route_condition:
                pending = sum(count for (_revision, tier_id), count in self._route_terminals.items()
                              if tier_id in hold.tier_ids)
            # SQLite reads must never run under the route lock/condition: a
            # terminal writer may need the latter to release its transport
            # lease, while durable starts are authoritative after process loss.
            durable_pending = self._durable_route_drain_pending(hold.tier_ids)
            pending = max(pending, durable_pending)
            if pending == 0:
                return {"drained": True, "pending": 0}
            with self._route_condition:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"drained": False, "pending": pending}
                # Durable terminal commits do not hold a route condition.  Poll
                # their bounded read state rather than making a successful retry
                # wait for an unrelated request to notify this condition.
                self._route_condition.wait(min(remaining, 0.25))

    def open_route_update_hold(self, hold: RouteUpdateHold) -> None:
        with self._route_lock:
            self._route_holds.pop(hold.update_id, None)
            self._route_condition.notify_all()

    def route_update_status(self) -> dict:
        with self._route_lock:
            runtime = self._active_route_runtime
            status = {"route_revision": runtime.route_revision, "effective_route_sha256": runtime.effective_route_sha256,
                      "holds": [{"update_id": h.update_id, "tier_ids": list(h.tier_ids), "aliases": list(h.aliases)}
                                for h in self._route_holds.values()]}
            switches = {t.id: t.prefill_offload.enabled for t in runtime.config.tiers if t.prefill_offload is not None}
            if switches:
                status["prefill_offload_enabled"] = switches
            return status

    def route_admission_fingerprint(self) -> str:
        import hashlib
        snapshots = self._admission.snapshots() if self._admission is not None else ()
        policy = [(s.tier_id, s.state, s.reason, [(m.member_id, m.state, m.reason) for m in s.members]) for s in snapshots]
        with self._route_lock:
            owner = self._router_admission
            owner_state = (bool(getattr(owner, "_closed", False)),
                           str(getattr(owner, "_barrier_token", "")),
                           int(getattr(owner, "_generation", 0)),
                           bool(getattr(owner, "_consumed", False)),
                           bool(getattr(owner, "_failed", False)))
            payload = {"policy": policy,
                       "policy_revision": self._admission.policy_revision() if self._admission is not None else 0,
                       "owner": owner_state, "route_revision": self._active_route_runtime.route_revision,
                       "digest": self._active_route_runtime.effective_route_sha256,
                       "holds": sorted(self._route_holds)}
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def prepare_route_runtime(self, candidate_config: RouterConfig, *, revision: int,
                              digest: str) -> RouteRuntimeSnapshot:
        """Build only changed backend objects; unchanged wrappers keep identity."""
        if type(revision) is not int or revision < 0 or len(digest) != 64:
            raise ValueError("invalid route runtime identity")
        active = self.active_route_snapshot()
        old_tiers = {tier.id: tier for tier in active.config.tiers}
        changed = [tier for tier in candidate_config.tiers if old_tiers.get(tier.id) != tier]
        candidate_backends: Mapping[str, Backend] = {}
        if changed:
            if self._route_backend_factory is None:
                raise ValueError("route backend factory is unavailable")
            candidate_backends = self._route_backend_factory(candidate_config)
        prepared: dict[str, Backend] = {}
        for tier in candidate_config.tiers:
            candidate_backend = candidate_backends.get(tier.id)
            if candidate_backend is not None and not tier.replicas and tier.max_concurrency not in (None, MAX_CONCURRENCY_AUTO):
                # Old and new request snapshots can overlap during a prefill toggle.
                # Preserve that logical tier's budget whenever its cap is unchanged.
                previous = active.backends.get(tier.id)
                semaphore = (previous._sem if isinstance(previous, _ConcurrencyLimitedBackend)
                             and old_tiers[tier.id].max_concurrency == tier.max_concurrency else None)
                candidate_backend = _ConcurrencyLimitedBackend(
                    candidate_backend, tier.max_concurrency, semaphore=semaphore)
            if candidate_backend is not None:
                try:
                    candidate_backend._router_admission = self._router_admission
                except Exception:
                    pass
            prepared[tier.id] = (
                active.backends[tier.id]
                if old_tiers.get(tier.id) == tier and tier.id in active.backends
                else candidate_backend
            )
            if prepared[tier.id] is None:
                raise ValueError("candidate backend is unbound")
        return RouteRuntimeSnapshot(revision, digest, candidate_config, MappingProxyType(prepared))

    def probe_route_update_targets(self, candidate_runtime: RouteRuntimeSnapshot,
                                   tier_ids: Sequence[str], *, require_admitting: bool = False) -> None:
        """Require an exact readiness/identity observation before publishing."""
        if bool(getattr(self._router_admission, "_closed", False)):
            raise ValueError("router owner is closed")
        for tier_id in tier_ids:
            tier = candidate_runtime.config.tier(tier_id)
            invalidate = getattr(self._availability, "invalidate", None)
            if callable(invalidate):
                invalidate(tier.id)
            # Probe the availability provider directly: ordinary admission
            # intent is evaluated separately below and must not poison the
            # identity evidence for a replacement held by an operator.
            readiness = safe_check(self._availability, tier)
            if not readiness.available or readiness.expected_model != tier.model or readiness.observed_model != tier.model:
                raise ValueError("candidate route target is not ready with the configured model")
            if require_admitting and (
                self._admission is None or self._admission.snapshot(tier.id).state != "admitting"
            ):
                raise ValueError("candidate route target is not admitting")

    def publish_route_runtime(self, prepared: RouteRuntimeSnapshot, *, expected_revision: int,
                              hold: RouteUpdateHold | None = None, alias_only: bool = False) -> RouteRuntimeSnapshot:
        with self._route_lock:
            if self._active_route_runtime.route_revision != expected_revision:
                raise ValueError("stale route revision")
            if hold is not None and self._route_holds.get(hold.update_id) != hold:
                raise ValueError("route update hold is not active")
            if not alias_only and hold is not None:
                pending = sum(count for (_revision, tier_id), count in self._route_terminals.items()
                              if tier_id in hold.tier_ids)
                if pending:
                    raise ValueError("route update scope is not drained")
            self._config = prepared.config
            self._backends = dict(prepared.backends)
            self._active_route_runtime = prepared
            self._metrics.update_allowed_labels_from_config(prepared.config)
            return prepared

    def close(self) -> None:
        """Stop this owner's bounded telemetry refreshes without waiting on I/O."""
        if self._auto_refresher is not None:
            self._auto_refresher.close()
        self._replica_pressure.close()
        if self._trace_exporter is not None:
            self._trace_exporter.close()

    def get_last_structured(self) -> Optional[StructuredResult]:
        return getattr(self._thread_local, "last_result", None)

    def _availability_for(self, tier: Tier) -> AvailabilityResult:
        return safe_check(self._availability, tier)

    @staticmethod
    def _prompt_tokens(request: InternalRequest) -> int:
        texts = [message.content for message in request.messages]
        if request.system and not any(message.role == "system" for message in request.messages):
            texts.append(request.system)
        return estimate_tokens(texts)

    def _record(
        self,
        request: InternalRequest,
        tier: Tier,
        *,
        served: bool,
        reason: str,
        completion_tokens: int = 0,
        outcome: str = "error",
        latency_ms: int = 0,
        readiness_check_ms: Optional[int] = None,
        upstream_duration_ms: Optional[int] = None,
        time_to_first_content_ms: Optional[int] = None,
        finish_reason: Optional[str] = None,
        prompt_tokens: Optional[int] = None,
        prompt_tokens_source: str = "estimated",
        completion_tokens_source: str = "unknown",
        cache_read_input_tokens: Optional[int] = None,
        replica_member_id: Optional[str] = None,
        replica_selection: Optional[str] = None,
        replica_scheduler: object = None,
        workload_token: Optional[RouterWorkloadToken] = None,
        workload_outcome: WorkloadOutcome = WorkloadOutcome.REJECTED,
        admission_wait_ms: Optional[int] = None,
        readiness_reason: Optional[str] = None,
    ) -> None:
        if prompt_tokens is None:
            prompt_tokens = self._prompt_tokens(request)
        output_limit = self._output_limit(request, tier)
        control = request_control(request)
        if admission_wait_ms is None and control is not None:
            admission_wait_ms = control.admission_wait_ms
        from .internal import usage_invocation
        invocation = usage_invocation(request)
        if invocation is not None:
            # The usage terminal gets exactly the timings this record measured.
            invocation.measured(admission_wait_ms, upstream_duration_ms, time_to_first_content_ms)
        attempts = (AttemptRecord(
            tier.id, served, reason, prompt_tokens, completion_tokens, outcome,
        ),)
        if tier.replicas:
            # The configured tier, not caller metadata, owns member identity.
            if (
                replica_selection == "identity_passed"
                and type(replica_member_id) is str
                and any(
                    member.id == replica_member_id for member in tier.replicas
                )
            ):
                if reason not in {
                    "served", "served_output_clamped", "client_disconnected",
                    "backend_error", "completion_error",
                }:
                    reason = "backend_error"
                attempts = (AttemptRecord(
                    tier.id, served, reason, prompt_tokens, completion_tokens, outcome,
                ),)
            else:
                replica_member_id = None
                replica_selection = (
                    "not_admitted" if replica_selection == "not_admitted"
                    else "request_rejected"
                )
                attempts = ()
        else:
            replica_member_id = replica_selection = None
        scheduler = validated_replica_scheduler(
            replica_scheduler,
            selected_member_id=replica_member_id,
            member_capacities={
                member.id: member.max_concurrency
                for member in tier.replicas
                if type(member.max_concurrency) is int
            } if tier.replica_strategy == "capacity" else {},
        )
        binding = request.raw.get("_anvil_route_binding")
        redirect = binding.redirect if isinstance(binding, RouteBinding) else None
        if redirect is not None:
            if not attempts:
                # A replica target that admitted no member has no member
                # attempt, but the record still names the tier that was tried.
                attempts = (AttemptRecord(
                    tier.id, served, reason, prompt_tokens, completion_tokens, outcome,
                ),)
            # The caller's own tier was skipped as unavailable before this one
            # was tried; keep both attempts, source first.
            attempts = (AttemptRecord(
                redirect.tier.id, False, "unavailable", prompt_tokens, 0, "skipped",
            ), *attempts)
            if readiness_reason is None:
                readiness_reason = redirect.readiness_reason
        metric_alias = normalize_model_alias(request.model)
        metric_outcome = classify_request_outcome(
            served=served, reason=reason, workload_outcome=workload_outcome,
        )
        metric_prompt_tokens = (
            prompt_tokens if (served or prompt_tokens_source == "upstream") else 0
        )
        metric_completion_tokens = (
            completion_tokens
            if (served or (metric_outcome != "rejected" and completion_tokens > 0))
            else 0
        )
        metric_e2e_s = max(0, int(latency_ms)) / 1000.0
        metric_ttft_s = (
            time_to_first_content_ms / 1000.0
            if isinstance(time_to_first_content_ms, int)
            and not isinstance(time_to_first_content_ms, bool)
            and time_to_first_content_ms >= 0
            else None
        )
        try:
            self._metrics.record_request(
                alias=metric_alias,
                tier=tier.id,
                model=tier.model,
                outcome=metric_outcome,
                prompt_tokens=metric_prompt_tokens,
                completion_tokens=metric_completion_tokens,
                e2e_seconds=metric_e2e_s,
                ttft_seconds=metric_ttft_s,
            )
            if metric_outcome == "rejected":
                self._metrics.record_admission_rejection(
                    alias=metric_alias,
                    tier=tier.id,
                    model=tier.model,
                    reason=reason,
                )
            if redirect is not None:
                self._metrics.record_redirect(
                    alias=redirect.alias,
                    tier=tier.id,
                    model=tier.model,
                    reason=redirect.readiness_reason,
                )
        except Exception:
            pass
        decision = DecisionRecord(
            kind="chat",
            requested_tier=redirect.tier.id if redirect is not None else tier.id,
            attempts=attempts,
            served_tier=tier.id if served else None,
            total_prompt_tokens=prompt_tokens,
            total_completion_tokens=completion_tokens,
            route=normalize_model_alias(request.model),
            latency_ms=max(0, int(latency_ms)),
            readiness_check_ms=readiness_check_ms,
            upstream_duration_ms=upstream_duration_ms,
            time_to_first_content_ms=time_to_first_content_ms,
            finish_reason=finish_reason,
            prompt_tokens_source=prompt_tokens_source,
            completion_tokens_source=completion_tokens_source,
            cache_read_input_tokens=cache_read_input_tokens,
            output_limit_requested=output_limit["requested"],
            output_limit_applied=output_limit["applied"],
            output_limit_clamped=output_limit["clamped"],
            replica_member_id=replica_member_id,
            replica_selection=replica_selection,
            replica_scheduler=scheduler,
            admission_wait_ms=admission_wait_ms,
            readiness_reason=readiness_reason,
            config_sha256=self._request_config_sha256,
            router_version=self._router_version,
            route_revision=(binding.snapshot.route_revision if isinstance(binding, RouteBinding) else None),
            effective_route_sha256=(binding.snapshot.effective_route_sha256 if isinstance(binding, RouteBinding) else None),
            **request_correlation(request),
        )
        if workload_token is not None:
            try:
                if workload_token.propose_terminal(decision, workload_outcome):
                    return
            except Exception:
                pass
        # Disabled observation retains the ordinary legacy decision path.
        self._decision_log.record(decision)

    @staticmethod
    def _token_count(value: Any) -> Optional[int]:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= 1_000_000_000_000_000
        ):
            return None
        return value

    @classmethod
    def _output_limit(cls, request: InternalRequest, tier: Tier) -> dict[str, Optional[int] | Optional[bool]]:
        """Return the observable requested/effective output ceiling, if known."""
        clamp = request.raw.get("_anvil_output_clamp")
        if isinstance(clamp, Mapping):
            requested = cls._token_count(clamp.get("requested"))
            applied = cls._token_count(clamp.get("applied"))
            if requested is not None and applied is not None:
                return {"requested": requested, "applied": applied, "clamped": True}
        applied = cls._token_count(request.max_tokens)
        if applied is None:
            return {"requested": None, "applied": None, "clamped": None}
        # A tier cap can supply a default even when the caller omitted its
        # request budget. That is an applied limit, not a client clamp.
        requested = None if tier.max_output_tokens == applied and request.raw.get("_anvil_output_clamp") is None and not any(
            key in request.raw for key in ("max_tokens", "max_completion_tokens", "max_output_tokens")
        ) else applied
        return {"requested": requested, "applied": applied, "clamped": False}

    @staticmethod
    def _normalize_finish_reason(value: Any) -> Optional[str]:
        if not isinstance(value, str):
            return None
        normalized = value.strip().lower()
        if normalized in {"stop", "end_turn", "stop_sequence"}:
            return "stop"
        if normalized in {"length", "max_tokens"}:
            return "length"
        if normalized in {"tool_calls", "tool_use"}:
            return "tool_calls"
        if normalized == "content_filter":
            return "content_filter"
        return None

    def _request_refusal(self, request: InternalRequest, tier: Tier) -> Optional[tuple[str, str]]:
        """Why ``tier`` cannot admit ``request``: (decision reason, error kind).

        The tier's output cap must already be applied, because media admission
        counts the requested completion budget.
        """
        if (
            tier.context_admission != CONTEXT_ADMISSION_UPSTREAM
            and self._prompt_tokens(request) > tier.context_limit
        ):
            return "over_context", "over_context"
        media = evaluate_media_admission(
            tier.params,
            request.raw,
            prompt_tokens=self._prompt_tokens(request),
            context_limit=tier.context_limit,
        )
        if not media.allowed:
            if media.reason == "context_limit":
                return "over_context", "over_context"
            return "media_admission_%s" % media.reason, "media_limit"
        if has_tool_artifacts(request.raw) and not tier.tool_support:
            return "tools_unsupported", "unsupported_tools"
        return None

    def _fits(self, request: InternalRequest, tier: Tier) -> bool:
        """Whether ``tier`` would admit ``request`` under its own cap and limits."""
        probe = replace(request, raw=dict(request.raw))
        self._apply_output_cap(probe, tier, warn=False)
        return self._request_refusal(probe, tier) is None

    @staticmethod
    def _apply_output_cap(request: InternalRequest, tier: Tier, *, warn: bool = True) -> None:
        """Apply an opt-in tier completion ceiling before any relay work."""
        cap = tier.max_output_tokens
        if cap is None:
            return
        requested = request.max_tokens
        if requested is None:
            request.max_tokens = cap
            return
        if isinstance(requested, bool) or not isinstance(requested, int):
            return
        if requested <= cap:
            return

        if tier.thinking_budget_field is not None:
            try:
                validate_budget_layer(request.raw)
            except ValueError as exc:
                raise BackendClientError(
                    400, "invalid_request_error", str(exc)
                ) from exc
        request.raw["_anvil_output_clamp"] = {
            "requested": requested,
            "applied": cap,
        }
        request.max_tokens = cap
        for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
            if key in request.raw:
                request.raw[key] = cap
        if not warn:
            return
        print(
            "[anvil] warning output limit clamped "
            f"route={normalize_model_alias(request.model)} tier={tier.id} "
            f"requested={requested} applied={cap}",
            file=sys.stderr,
            flush=True,
        )

    def generate(self, request: InternalRequest) -> Iterator[BackendDelta]:
        try:
            return self._generate(request)
        except BaseException:
            if not request.raw.get("_anvil_route_delivery_owned"):
                self.finish_route_request(request)
            raise

    def generate_tracked(self, request: InternalRequest, *, gateway_request_id: str) -> RouterWorkloadStream:
        permit = self._router_admission.acquire("chat")
        from .internal import usage_invocation
        invocation = usage_invocation(request)
        token = invocation.token if invocation is not None else None
        if token is None and self._workload_registry is not None:
            try:
                token = self._workload_registry.begin(gateway_request_id)
            except Exception:
                pass
        def generate_bound():
            try:
                return self._generate(request, workload_token=token)
            except BaseException:
                if not request.raw.get("_anvil_route_delivery_owned"):
                    self.finish_route_request(request)
                raise
        return RouterWorkloadStream(generate_bound, token, permit)

    @owned_dispatch("chat")
    def _generate(
        self, request: InternalRequest, *, workload_token=None
    ) -> Iterator[BackendDelta]:
        """Resolve once, check local constraints, then relay with no fallback."""
        # JSON/raw is caller input. Only this invocation may create this marker.
        request.raw.pop("_anvil_output_clamp", None)
        control = request_control(request)
        if control is None:
            control = RequestControl()
            request.raw["_anvil_control"] = control
        control.note_activity("checking", estimated_input_tokens=self._prompt_tokens(request))
        control.check_admission()
        self._thread_local.last_result = None
        self._thread_local.usage_backend = None
        self._thread_local.last_served_tier = None
        started = time.monotonic()
        readiness_check_ms: Optional[int] = None
        upstream_call_started: Optional[float] = None
        upstream_dispatched = False
        first_content_at: Optional[float] = None
        replica_scheduler = None
        replica_identity_verified = False

        def record(*args, **kwargs):
            if (
                replica_identity_verified
                and kwargs.get("replica_member_id") is not None
            ):
                kwargs.setdefault("replica_selection", "identity_passed")
            return self._record(
                *args,
                workload_token=workload_token,
                replica_scheduler=replica_scheduler,
                **kwargs,
            )

        def advance(state: WorkloadState) -> None:
            if workload_token is not None:
                try:
                    workload_token.advance(state)
                except Exception:
                    pass

        def failure_outcome(error: BaseException) -> WorkloadOutcome:
            if is_relay_timeout(error) or isinstance(error, RequestDeadlineExceeded):
                return WorkloadOutcome.TIMEOUT
            if isinstance(error, (GeneratorExit, KeyboardInterrupt, RequestCancelledError)):
                return WorkloadOutcome.CANCELLED
            return WorkloadOutcome.ERROR

        def _elapsed_ms() -> int:
            return max(0, int((time.monotonic() - started) * 1000))

        def _upstream_elapsed_ms() -> Optional[int]:
            if upstream_call_started is None or not upstream_dispatched:
                return None
            return max(0, int((time.monotonic() - upstream_call_started) * 1000))

        def _readiness_for(candidate: Tier) -> AvailabilityResult:
            nonlocal readiness_check_ms
            check_started = time.monotonic()
            result = self._availability_for(candidate)
            readiness_check_ms = max(
                0, int((time.monotonic() - check_started) * 1000)
            )
            return result

        prebound = isinstance(request.raw.get("_anvil_route_binding"), RouteBinding)
        binding = self.bind_route_request(request)
        if prebound:
            # The front door bound this route, and any redirect planning with
            # its readiness probe, before this call started its clock.
            started -= binding.planning_s
        configured_tier = binding.tier

        if workload_token is not None:
            try:
                workload_token.activate()
            except Exception:
                pass

        tier = configured_tier
        readiness: Optional[AvailabilityResult] = None
        if tier.metadata_source == METADATA_UPSTREAM:
            readiness = _readiness_for(tier)
            effective_tier = resolve_runtime_tier(tier, readiness)
            if effective_tier is None:
                record(
                    request,
                    tier,
                    served=False,
                    reason="upstream_metadata_unavailable",
                    outcome="skipped",
                    latency_ms=_elapsed_ms(),
                    readiness_check_ms=readiness_check_ms,
                    readiness_reason=readiness.reason,
                )
                raise NoAvailableTierError(
                    request.model, (tier.id,), kind="unavailable"
                )
            tier = effective_tier

        self._apply_output_cap(request, tier)

        refusal = self._request_refusal(request, tier)
        if refusal is not None:
            record(
                request, tier, served=False, reason=refusal[0], outcome="skipped",
                latency_ms=_elapsed_ms(), readiness_check_ms=readiness_check_ms,
            )
            raise NoAvailableTierError(request.model, (tier.id,), kind=refusal[1])
        # A request must never follow a later publication.  The binding owns
        # both the declared tier and the exact relay wrapper for its lifetime.
        backend = binding.backend
        if backend is None:
            record(
                request, tier, served=False, reason="backend_unbound",
                latency_ms=_elapsed_ms(), readiness_check_ms=readiness_check_ms,
            )
            raise NoAvailableTierError(request.model, (tier.id,))
        selected_member: Optional[str] = None
        if tier.replicas:
            # Check every declared member before the one compound admission.  The
            # admission cursor then makes the selection atomically without a
            # second provider read or an implicit retry/fallback path.
            check_started = time.monotonic()
            bound_members = backend.member_ids if isinstance(backend, ReplicaRuntime) else ()
            member_readiness = {}
            for member in tier.replicas:
                result = (
                    safe_check_member(self._availability, tier, member.id)
                    if member.id in bound_members
                    else AvailabilityResult(
                        False, "unavailable", "replica_member_unbound"
                    )
                )
                member_readiness[member.id] = (
                    result
                    if replica_identity_passed(tier, result)
                    else AvailabilityResult(
                        False, "unavailable", "identity_not_verified"
                    )
                )
            readiness_check_ms = max(
                0, int((time.monotonic() - check_started) * 1000)
            )
            # The cache returns only completed immutable observations and never
            # waits for metrics. Admission then ranks and reserves under its one
            # condition, with no callbacks or I/O inside that critical section.
            if tier.replica_strategy == "capacity":
                pressure = self._replica_pressure.snapshot(tier.id)
                lease = self._admission.acquire_member(tier.id, member_readiness, pressure)
            else:
                lease = self._admission.acquire_member(tier.id, member_readiness)
            if lease is None:
                record(
                    request, tier, served=False, reason="unavailable", outcome="skipped",
                    replica_selection="not_admitted",
                    latency_ms=_elapsed_ms(), readiness_check_ms=readiness_check_ms,
                )
                raise NoAvailableTierError(request.model, (tier.id,), kind="unavailable")
            selected_member = lease.member_id
            replica_identity_verified = replica_identity_passed(
                tier, member_readiness.get(selected_member)
            )
            if not replica_identity_verified:
                lease.release()
                selected_member = None
                record(
                    request, tier, served=False, reason="unavailable", outcome="skipped",
                    replica_selection="not_admitted",
                    latency_ms=_elapsed_ms(), readiness_check_ms=readiness_check_ms,
                )
                raise NoAvailableTierError(
                    request.model, (tier.id,), kind="unavailable"
                )
            # This immutable ordering was made before the lease increments its
            # selected member counter.  Preserve it verbatim for every later
            # terminal record without a second admission or cache observation.
            replica_scheduler = lease.selection
        else:
            if readiness is None:
                readiness = _readiness_for(tier)
            if not readiness.available:
                record(
                    request, tier, served=False, reason="unavailable", outcome="skipped",
                    latency_ms=_elapsed_ms(), readiness_check_ms=readiness_check_ms,
                    readiness_reason=readiness.reason,
                )
                raise NoAvailableTierError(request.model, (tier.id,), kind="unavailable")
            lease = self._admission.acquire(tier.id)
            if lease is None:
                record(
                    request, tier, served=False, reason="quiesced", outcome="skipped",
                    latency_ms=_elapsed_ms(), readiness_check_ms=readiness_check_ms,
                )
                raise NoAvailableTierError(request.model, (tier.id,), kind="unavailable")

        relay_request = request
        if configured_tier.metadata_source == METADATA_UPSTREAM:
            # Preserve the stable public alias on the original request and in
            # decision/response metadata. Only the private relay copy carries
            # the inference service's currently observed model id.
            relay_request = replace(request, model=tier.model)
        elif binding.redirect is not None:
            # A relay with no configured model forwards the alias; it must be
            # the serving alias, exactly as a direct call to it would send.
            relay_request = replace(request, model=binding.alias)
        upstream = None
        try:
            control.check_admission()
            control.note_activity("admitted", context_limit_tokens=tier.context_limit)
            advance(WorkloadState.ADMITTED)
            from .internal import usage_invocation
            invocation = usage_invocation(request)
            if invocation is not None:
                if selected_member is not None:
                    invocation.route = invocation.route.with_dispatch_member(
                        replace(invocation.route, member_id=selected_member)
                    )
            self._thread_local.usage_backend = backend
            if invocation is not None and not isinstance(backend, ReplicaRuntime) and not getattr(backend, "usage_transport_boundary", False):
                invocation.ambiguous_dispatch()
            upstream_call_started = time.monotonic()
            upstream = (
                backend.generate_member(selected_member, relay_request)
                if selected_member is not None
                else backend.generate(relay_request)
            )
            # A bounded backend can wait before it invokes its relay.  Do not
            # publish dispatch (or start a startup deadline) until that gate
            # has actually admitted this upstream call.
            control.start_upstream()
            control.note_activity("dispatched")
            advance(WorkloadState.DISPATCHED)
        except BaseException as exc:
            try:
                record(
                    request,
                    tier,
                    served=False,
                    reason="backend_error" if selected_member is not None else f"backend_error_{type(exc).__name__}",
                    replica_member_id=selected_member,
                    workload_outcome=failure_outcome(exc),
                    latency_ms=_elapsed_ms(),
                    readiness_check_ms=readiness_check_ms,
                    upstream_duration_ms=(
                        max(0, int((time.monotonic() - upstream_call_started) * 1000))
                        if upstream_call_started is not None else None
                    ),
                )
            finally:
                # Failure reporting is not an admission owner.  Preserve the
                # original eager-error handling while releasing even when a
                # clock, metadata, or sink failure interrupts its projection.
                try:
                    close = getattr(upstream, "close", None)
                    if callable(close):
                        close()
                finally:
                    lease.release()
            raise

        fragments: List[str] = []

        def complete_metadata() -> None:
            structured_fn = getattr(backend, "get_last_structured", None)
            structured = structured_fn() if callable(structured_fn) else None
            self._thread_local.last_result = structured
            self._thread_local.last_served_tier = tier.id
            text = "".join(fragments)
            usage = getattr(structured, "usage", None) if structured is not None else None
            upstream_prompt = (
                self._token_count(usage.get("input_tokens"))
                if isinstance(usage, Mapping) else None
            )
            upstream_completion = (
                self._token_count(usage.get("output_tokens"))
                if isinstance(usage, Mapping) else None
            )
            cache_read_input_tokens = (
                self._token_count(usage.get("cache_read_input_tokens"))
                if isinstance(usage, Mapping) else None
            )
            prompt_tokens = (
                upstream_prompt if upstream_prompt is not None else self._prompt_tokens(request)
            )
            completion_tokens = (
                upstream_completion if upstream_completion is not None else estimate_tokens([text])
            )
            record(
                request,
                tier,
                served=True,
                workload_outcome=WorkloadOutcome.SUCCESS,
                replica_member_id=selected_member,
                reason=(
                    "served_output_clamped"
                    if "_anvil_output_clamp" in request.raw
                    else "served"
                ),
                completion_tokens=completion_tokens, outcome="served",
                latency_ms=_elapsed_ms(),
                readiness_check_ms=readiness_check_ms,
                upstream_duration_ms=_upstream_elapsed_ms(),
                time_to_first_content_ms=(
                    max(0, int((first_content_at - started) * 1000))
                    if first_content_at is not None else None
                ),
                finish_reason=self._normalize_finish_reason(
                    getattr(structured, "finish_reason", None)
                ),
                prompt_tokens=prompt_tokens,
                prompt_tokens_source=(
                    "upstream" if upstream_prompt is not None else "estimated"
                ),
                completion_tokens_source=(
                    "upstream" if upstream_completion is not None else "estimated"
                ),
                cache_read_input_tokens=cache_read_input_tokens,
            )

        def on_complete() -> None:
            try:
                complete_metadata()
            except BaseException as exc:
                self._thread_local.last_result = None
                self._thread_local.last_served_tier = None
                record(
                    request, tier, served=False,
                    reason="completion_error" if selected_member is not None else f"completion_error_{type(exc).__name__}",
                    workload_outcome=failure_outcome(exc),
                    replica_member_id=selected_member,
                    completion_tokens=estimate_tokens(fragments),
                    completion_tokens_source="estimated" if any(fragments) else "unknown",
                    latency_ms=_elapsed_ms(), readiness_check_ms=readiness_check_ms,
                    upstream_duration_ms=_upstream_elapsed_ms(),
                    time_to_first_content_ms=(
                        max(0, int((first_content_at - started) * 1000))
                        if first_content_at is not None else None
                    ),
                )
                raise

        def on_cancel() -> None:
            record(
                request, tier, served=False, reason="client_disconnected",
                workload_outcome=WorkloadOutcome.DISCONNECTED,
                replica_member_id=selected_member,
                latency_ms=_elapsed_ms(), readiness_check_ms=readiness_check_ms,
                upstream_duration_ms=_upstream_elapsed_ms(),
            )

        def relay() -> Iterator[BackendDelta]:
            nonlocal first_content_at, upstream_dispatched
            try:
                # Backend ``generate`` commonly returns a lazy iterator; only
                # this first iteration can establish that the upstream stream
                # began. Its duration starts before ``generate`` so eager setup
                # is included; a close before first iteration stays unknown.
                upstream_dispatched = True
                control.check_upstream()
                advance(WorkloadState.STREAMING)
                for delta in upstream:
                    if isinstance(delta, ModelDelta):
                        if delta.text is not None and not isinstance(delta.text, str):
                            raise TypeError("backend model delta text must be a string")
                        if delta.reasoning is not None and not isinstance(delta.reasoning, str):
                            raise TypeError("backend model delta reasoning must be a string")
                        visible = delta.text
                    elif isinstance(delta, str):
                        visible = delta
                    else:
                        raise TypeError("backend must yield text fragments or structured model deltas")
                    if visible:
                        fragments.append(visible)
                        if first_content_at is None:
                            first_content_at = time.monotonic()
                    yield delta
            except GeneratorExit:
                record(
                    request, tier, served=False, reason="client_disconnected",
                    workload_outcome=WorkloadOutcome.DISCONNECTED,
                    replica_member_id=selected_member,
                    completion_tokens=estimate_tokens(fragments),
                    completion_tokens_source="estimated" if any(fragments) else "unknown",
                    latency_ms=_elapsed_ms(), readiness_check_ms=readiness_check_ms,
                    upstream_duration_ms=_upstream_elapsed_ms(),
                    time_to_first_content_ms=(
                        max(0, int((first_content_at - started) * 1000))
                        if first_content_at is not None else None
                    ),
                )
                raise
            except BaseException as exc:
                record(
                    request, tier, served=False,
                    reason=(
                        "client_disconnected"
                        if isinstance(exc, RequestCancelledError)
                        else ("backend_error" if selected_member is not None else f"backend_error_{type(exc).__name__}")
                    ),
                    workload_outcome=(
                        WorkloadOutcome.DISCONNECTED
                        if isinstance(exc, RequestCancelledError) else failure_outcome(exc)
                    ),
                    replica_member_id=selected_member,
                    completion_tokens=estimate_tokens(fragments),
                    completion_tokens_source="estimated" if any(fragments) else "unknown",
                    latency_ms=_elapsed_ms(), readiness_check_ms=readiness_check_ms,
                    upstream_duration_ms=_upstream_elapsed_ms(),
                    time_to_first_content_ms=(
                        max(0, int((first_content_at - started) * 1000))
                        if first_content_at is not None else None
                    ),
                )
                raise

        return _AdmissionIterator(
            relay, lease, on_complete, on_cancel=on_cancel,
            on_close=(None if request.raw.get("_anvil_route_delivery_owned") else binding.terminal_lease.close),
            resources=(upstream,)
        )

    def get_last_normalized_usage(self):
        backend = getattr(self._thread_local, "usage_backend", None)
        fn = getattr(backend, "get_last_normalized_usage", None)
        return fn() if callable(fn) else None

    def tier_health(self) -> dict:
        snapshot = self.active_route_snapshot()
        result = build_tier_health(snapshot.config, self._availability, realtime=self._realtime_gateway)
        result.update(route_revision=snapshot.route_revision, effective_route_sha256=snapshot.effective_route_sha256)
        return result

    def model_capacity(self, query: Mapping[str, list[str]]) -> dict:
        snapshot = self.active_route_snapshot()
        result = build_model_capacity(
            snapshot.config,
            self._availability,
            self._capacity_metrics,
            query,
            admission=self._admission,
            replica_pressure=self._replica_pressure,
        )
        result.update(route_revision=snapshot.route_revision,
                      effective_route_sha256=snapshot.effective_route_sha256)
        return result

    def model_discovery(self) -> dict:
        snapshot = self.active_route_snapshot()
        result = models_payload(snapshot.config, self._availability)
        result["route_revision"] = snapshot.route_revision
        result["effective_route_sha256"] = snapshot.effective_route_sha256
        return result

    def model_capabilities(self, query: Mapping[str, list[str]]) -> dict:
        snapshot = self.active_route_snapshot()
        result = build_model_capabilities(snapshot.config, self._availability, query)
        result.update(route_revision=snapshot.route_revision, effective_route_sha256=snapshot.effective_route_sha256)
        return result

    def model_fingerprints(self, query: Mapping[str, list[str]]) -> dict:
        snapshot = self.active_route_snapshot()
        result = build_model_fingerprints(snapshot.config, self._availability, query)
        result.update(route_revision=snapshot.route_revision, effective_route_sha256=snapshot.effective_route_sha256)
        return result

    def router_status(self) -> dict:
        snapshot = self.active_route_snapshot()
        result = build_router_status(snapshot.config, started_at=self._started_at)
        # This remains the immutable boot/owner identity; the live route
        # generation is intentionally reported as separate additive fields.
        result.update(config_sha256=self._request_config_sha256,
                      route_revision=snapshot.route_revision,
                      effective_route_sha256=snapshot.effective_route_sha256)
        return result

    def _validate_stats_model(self, query: Mapping[str, list[str]]) -> None:
        values = query.get("model")
        if values is not None and len(values) == 1:
            if self.active_route_snapshot().config.route_tier(values[0]) is None:
                raise KeyError(values[0])

    def router_stats(self, query: Mapping[str, list[str]]) -> dict:
        self._validate_stats_model(query)
        return aggregate_stats(self._decision_log.records, query)

    def request_history(self, session_id: Optional[str], limit: int) -> dict:
        """Project retained terminal records in the session-diagnostic envelope."""
        history = self._decision_log.lookup_history(session_id=session_id, limit=limit)
        return {
            "object": "router_request_history",
            "session_id": session_id,
            **history,
        }

    def request_trace(self, request_id: str) -> dict:
        try:
            return find_request(self._decision_log.records, request_id)
        except KeyError:
            history = self._decision_log.lookup_history(request_id=request_id, limit=1)
            # A configured durable source that has become unreadable is an
            # operational failure, distinct from an ordinary missing record.
            # Keep the latter as KeyError so pre-history deployments retain
            # their established 404 response.
            if not history["available"] and self._decision_log.file_path is not None:
                raise OSError("request history unavailable")
            records = history["records"]
            if not records:
                raise
            return {
                "object": "router_request", "scope": history["scope"],
                "record": records[0],
            }

    def prometheus_metrics(self, query: Mapping[str, list[str]]) -> str:
        self._validate_stats_model(query)
        capacity_query = (
            {"model": query["model"]} if "model" in query else {}
        )
        alias_filter: Optional[str] = None
        if "model" in query and len(query["model"]) == 1:
            alias_filter = normalize_model_alias(query["model"][0])
        capacity = self.model_capacity(capacity_query)
        return (
            render_prometheus(self._decision_log.records, query)
            + self._metrics.render_prometheus(alias=alias_filter)
            + render_capacity_prometheus(capacity)
            + render_process_prometheus(self._started_at, self._decision_log.capacity)
        )

    def validate_transition_target(self, tier_id: str, member_id: Optional[str] = None) -> Tier:
        """Validate the declared scope without readiness probes or mutation."""
        if type(tier_id) is not str or not tier_id:
            raise ValueError("transition tier is required")
        tier = self._config.tier(tier_id)
        if member_id is not None and (
            type(member_id) is not str
            or not _REPLICA_ID_RE.fullmatch(member_id)
            or not any(member.id == member_id for member in tier.replicas)
        ):
            raise ValueError("transition member is not declared")
        return tier

    @staticmethod
    def _transition_row(tier: Tier, admission: dict, readiness: AvailabilityResult) -> dict:
        return {
            **admission,
            "ready": readiness.available,
            "readiness_state": readiness.state,
            "readiness_reason": readiness.reason,
            "expected_model": readiness.expected_model,
            "observed_model": readiness.observed_model,
            "observed_context_limit": (
                readiness.runtime_metadata.context_limit
                if readiness.runtime_metadata is not None
                else None
            ),
            "metadata_source": tier.metadata_source,
        }

    def transition_status(
        self, tier_id: Optional[str] = None, *, member_id: Optional[str] = None,
    ) -> dict:
        if member_id is not None:
            tier = self.validate_transition_target(tier_id, member_id)
            readiness = safe_check_member(
                self._availability, tier, member_id, include_exception_name=False,
            )
            return {"tiers": [self._transition_row(
                tier, self._admission.member_snapshot(tier.id, member_id).as_dict(), readiness,
            )]}
        tier_ids = (tier_id,) if tier_id is not None else tuple(tier.id for tier in self._config.tiers)
        rows = []
        for tid in tier_ids:
            tier = self._config.tier(tid)
            admission = self._admission.snapshot(tid).as_dict()
            readiness = self._availability_for(tier)
            rows.append(self._transition_row(tier, admission, readiness))
        result = {"tiers": rows}
        if self._router_admission.memory_maintenance is not None:
            result["memory_writes"] = self._router_admission.memory_maintenance.status()
        return result

    def quiesce_tier(
        self, tier_id: str, reason: str = "promotion", *, member_id: Optional[str] = None,
    ) -> dict:
        self.validate_transition_target(tier_id, member_id)
        with self._memory_transition((tier_id,)):
            snapshot = (
                self._admission.quiesce_member(tier_id, member_id, reason)
                if member_id is not None else self._admission.quiesce(tier_id, reason)
            )
        invalidate = getattr(self._availability, "invalidate", None)
        if callable(invalidate):
            invalidate(tier_id)
        return snapshot.as_dict()

    def drain_tier(
        self, tier_id: str, timeout: float, *, member_id: Optional[str] = None,
    ) -> dict:
        self.validate_transition_target(tier_id, member_id)
        if member_id is not None:
            return self._admission.wait_for_member_drain(tier_id, member_id, timeout)
        return self._admission.wait_for_drain(tier_id, timeout)

    def _readmit_member(self, tier: Tier, member_id: str) -> dict:
        """A fresh member identity check cannot clear a separate tier intent."""
        if not tier.model_identity or not tier.health_path or not tier.model:
            readiness = AvailabilityResult(False, "unavailable", "identity_not_configured")
            verified = False
            reason = "identity_not_configured"
        else:
            invalidate = getattr(self._availability, "invalidate", None)
            if callable(invalidate):
                # The existing cache invalidates by tier, but the only probe
                # below is for this member. Peer caches never imply readmission.
                invalidate(tier.id)
            readiness = safe_check_member(
                self._availability, tier, member_id, include_exception_name=False,
            )
            verified = replica_identity_passed(tier, readiness)
            reason = (
                "readiness_passed" if verified else
                readiness.reason if not readiness.available else "identity_not_verified"
            )
        snapshot = (
            self._admission.readmit_member(tier.id, member_id) if verified
            else self._admission.member_snapshot(tier.id, member_id)
        )
        # Reuse that exact readiness result, including on failure: status must
        # not trigger a second probe (or aggregate peer check) during readmit.
        return {
            "readmitted": verified,
            "reason": reason,
            "status": {"tiers": [self._transition_row(tier, snapshot.as_dict(), readiness)]},
        }

    def readmit_tier(self, tier_id: str, *, member_id: Optional[str] = None) -> dict:
        tier = self.validate_transition_target(tier_id, member_id)
        if member_id is not None:
            return self._readmit_member(tier, member_id)
        dynamic_metadata = tier.metadata_source == METADATA_UPSTREAM
        if not dynamic_metadata and (
            not tier.model_identity or not tier.health_path or not tier.model
        ):
            return {"readmitted": False, "reason": "identity_not_configured", "status": self.transition_status(tier_id)}
        invalidate = getattr(self._availability, "invalidate", None)
        if callable(invalidate):
            invalidate(tier_id)
        readiness = self._availability_for(tier)
        identity_verified = (
            readiness.available
            and (
                resolve_runtime_tier(tier, readiness) is not None
                if dynamic_metadata
                else (
                    readiness.expected_model == tier.model
                    and readiness.observed_model == tier.model
                )
            )
        )
        if not identity_verified:
            return {
                "readmitted": False,
                "reason": readiness.reason if not readiness.available else "identity_not_verified",
                "status": self.transition_status(tier_id),
            }
        snapshot = self._admission.readmit(tier_id)
        return {
            "readmitted": True,
            "reason": "readiness_passed",
            "status": {"tiers": [{
                **snapshot.as_dict(),
                "ready": readiness.available,
                "readiness_state": readiness.state,
                "readiness_reason": readiness.reason,
                "expected_model": readiness.expected_model,
                "observed_model": readiness.observed_model,
                "observed_context_limit": (
                    readiness.runtime_metadata.context_limit
                    if readiness.runtime_metadata is not None
                    else None
                ),
                "metadata_source": tier.metadata_source,
            }]},
        }


_MAX_ADMISSION_INTENT_BYTES = 1024 * 1024


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate admission intent field")
        value[key] = item
    return value


def _load_admission_intent(
    path: str, tier_ids: tuple[str, ...]
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Read persisted quiesce intent: ``{tier_id: reason_code}`` (ADR-0033).

    A missing file means no intent. A corrupt file refuses to serve — silently
    dropping operator intent is the failure this feature exists to prevent.
    Tiers no longer in the config are skipped with a warning: quiesce state for
    a removed tier is meaningless after a topology change.
    """
    try:
        with open(path, "rb") as handle:
            encoded = handle.read(_MAX_ADMISSION_INTENT_BYTES + 1)
    except FileNotFoundError:
        return {}, {}
    except OSError as exc:
        raise ConfigError(
            f"admission intent file {path!r} is unreadable or corrupt; "
            f"fix or delete it before starting the router"
        ) from exc
    if len(encoded) > _MAX_ADMISSION_INTENT_BYTES:
        raise ConfigError(
            f"admission intent file {path!r} is unreadable or corrupt; "
            f"fix or delete it before starting the router"
        )
    try:
        raw = json.loads(
            encoded.decode("utf-8"), object_pairs_hook=_unique_json_object
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ConfigError(
            f"admission intent file {path!r} is unreadable or corrupt; "
            f"fix or delete it before starting the router"
        ) from exc
    tiers = raw.get("tiers") if isinstance(raw, dict) else None
    if not isinstance(tiers, dict):
        raise ConfigError(
            f"admission intent file {path!r} must contain a 'tiers' object; "
            f"fix or delete it before starting the router"
        )
    intent: dict[str, str] = {}
    for tier_id, entry in tiers.items():
        state = entry.get("state") if isinstance(entry, dict) else None
        reason = entry.get("reason") if isinstance(entry, dict) else None
        if state != "quiesced":
            continue
        if tier_id not in tier_ids:
            print(
                f"[anvil] warning admission intent for unknown tier {tier_id!r} ignored",
                file=sys.stderr,
                flush=True,
            )
            continue
        # "promotion" quiescence belongs to the promotion transaction, whose
        # own router restart is the expected end of that quiescence and whose
        # crash recovery (`--resume`, ADR-0018) re-asserts it. Restoring it
        # here would leave every successful promotion's tier refusing traffic.
        if reason == "promotion":
            print(
                f"[anvil] admission intent for {tier_id!r} (promotion) not restored: "
                f"the promotion transaction owns that quiescence",
                file=sys.stderr,
                flush=True,
            )
            continue
        # Keep the legacy tier fallback: older writers did not constrain the
        # reason, and admission itself safely converts it to ``restored``.
        intent[tier_id] = reason if isinstance(reason, str) and reason else "restored"
    members_raw = raw.get("members", {})
    if type(members_raw) is not dict:
        raise ConfigError("admission intent contains an invalid members object")
    members: dict[str, dict[str, str]] = {}
    for tier_id, entries in members_raw.items():
        if type(tier_id) is not str or not tier_id or type(entries) is not dict:
            raise ConfigError("admission intent contains invalid members")
        parsed: dict[str, str] = {}
        for member_id, reason in entries.items():
            try:
                validated_member = _member_id(member_id)
                validated_reason = _reason_code(reason)
            except ValueError:
                raise ConfigError("admission intent contains invalid members")
            parsed[validated_member] = validated_reason
        if tier_id in tier_ids:
            members[tier_id] = parsed
    return intent, members


def _write_admission_intent(
    path: str, admission: TierAdmission, *, write_lock: Optional[threading.Lock] = None
) -> None:
    """Atomically persist the quiesced side of the admission state (ADR-0033).

    Only quiesced tiers are recorded; reasons are the bounded content-free
    codes admission already enforces. The file never records "admit" — after a
    restart, readmission always re-passes the health+identity gate.
    """
    lock = write_lock if write_lock is not None else threading.Lock()
    with lock:
        snapshots = admission.snapshots()
        members = {
            snapshot.tier_id: {
                member.member_id: member.reason
                for member in snapshot.members
                if member.quiesced
            }
            for snapshot in snapshots
            if any(member.quiesced for member in snapshot.members)
        }
        payload = {
            "version": 1,
            "tiers": {
                snapshot.tier_id: {"state": "quiesced", "reason": snapshot.reason}
                for snapshot in snapshots
                if snapshot.quiesced
            },
        }
        if members:
            payload["members"] = members

        target = Path(path)
        descriptor, tmp_path = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                descriptor = -1
                json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass


def _durable_admission(path: str, config: RouterConfig) -> TierAdmission:
    """Build a TierAdmission that restores and persists quiesce intent."""
    tier_ids = tuple(tier.id for tier in config.tiers)
    intent, member_intent = _load_admission_intent(path, tier_ids)
    holder: dict[str, TierAdmission] = {}
    write_lock = threading.Lock()

    def _persist(_tier_id: str) -> None:
        admission = holder.get("admission")
        if admission is None:
            return
        try:
            _write_admission_intent(path, admission, write_lock=write_lock)
        except OSError as exc:
            print(
                "[anvil] warning admission intent write failed: %s" % type(exc).__name__,
                file=sys.stderr,
                flush=True,
            )

    admission = _configured_admission(config, on_state_change=_persist)
    for tier_id, reason in intent.items():
        try:
            admission.quiesce(tier_id, reason)
        except ValueError:
            admission.quiesce(tier_id, "restored")
    for tier_id, entries in member_intent.items():
        for member_id, reason in entries.items():
            try:
                admission.quiesce_member(tier_id, member_id, reason)
            except (KeyError, ValueError):
                continue
    holder["admission"] = admission
    # Probe writability now: a configured intent path that cannot be written
    # is a boot error, not a silent downgrade.
    try:
        _write_admission_intent(path, admission, write_lock=write_lock)
    except OSError as exc:
        raise ConfigError(
            f"admission intent path {path!r} is not writable: {exc}"
        ) from exc
    return admission


_MEDIA_WORKER_START_TIMEOUT_SECONDS = 1800
_MEDIA_WORKER_START_TIMEOUT_MARGIN_SECONDS = 35


def _media_lifecycle_controller_call(
    controller_url: str,
    token: str,
    arguments: Mapping[str, Any],
    *,
    request_id: str,
    failure_code: str,
    timeout: int | None = None,
    idempotency_key: str | None = None,
) -> Mapping[str, Any]:
    request = {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {
            "name": "media_worker_prepare",
            "arguments": dict(arguments),
            "_meta": {
                PROTOCOL_VERSION_META_KEY: mcp_facade.PROTOCOL_VERSION,
                CLIENT_CAPABILITIES_META_KEY: {},
                CLIENT_INFO_META_KEY: {
                    "name": "anvil-media-gateway",
                    "version": mcp_facade.SERVER_INFO["version"],
                },
            },
        },
    }
    if idempotency_key is not None:
        request["params"]["context"] = {
            "topology": "media-gateway",
            "execution_host": "gateway",
            "execution_runtime": "mcp",
        }
    try:
        response = (
            remote_controller_request(controller_url, request, token)
            if timeout is None
            else remote_controller_request(
                controller_url,
                request,
                token,
                timeout=timeout,
                idempotency_key=idempotency_key,
            )
        )
    except ToolError as exc:
        raise MediaError(exc.code, exc.message, status=503, details=exc.details) from exc
    rpc_error = response.get("error")
    if isinstance(rpc_error, Mapping):
        data = rpc_error.get("data")
        code = data.get("code") if isinstance(data, Mapping) else None
        raise MediaError(
            code if isinstance(code, str) else failure_code,
            "the controller rejected the managed media worker operation",
            status=503,
        )
    result = response.get("result")
    envelope = result.get("structuredContent") if isinstance(result, Mapping) else None
    data = envelope.get("data") if isinstance(envelope, Mapping) else None
    if not isinstance(envelope, Mapping) or envelope.get("ok") is not True or not isinstance(data, Mapping):
        raise MediaError(
            failure_code + "_invalid",
            "controller returned an invalid media worker operation response",
            status=502,
        )
    return data


def _media_lifecycle_preview(
    controller_url: str,
    token: str,
) -> Callable[[str, str, str], Mapping[str, Any]]:
    """Build a bounded operator-controller preview used only for cold workers."""

    def preview(job_id: str, principal: str, service: str) -> Mapping[str, Any]:
        return _media_lifecycle_controller_call(
            controller_url,
            token,
            {
                "job_id": job_id,
                "principal": principal,
                "service": service,
                "dry_run": True,
                "confirm": False,
                "human_approved": False,
            },
            request_id="media-lifecycle-preview",
            failure_code="media_lifecycle_preview",
        )

    return preview


def _media_lifecycle_approval(
    controller_url: str,
    token: str,
) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
    """Build the bounded, confirmed lifecycle delegation for one persisted approval."""

    def approve(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        request_key = "media-approve-" + hashlib.sha256(
            json.dumps(dict(arguments), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return _media_lifecycle_controller_call(
            controller_url,
            token,
            arguments,
            request_id="media-job-approve-start",
            failure_code="media_lifecycle_approval",
            timeout=(
                _MEDIA_WORKER_START_TIMEOUT_SECONDS
                + _MEDIA_WORKER_START_TIMEOUT_MARGIN_SECONDS
            ),
            idempotency_key=request_key,
        )

    return approve


def build_server(
    config_path: str,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    backends: Optional[Mapping[str, Backend]] = None,
    env: Optional[Mapping[str, str]] = None,
    transport: Optional[Transport] = None,
    audio_transport: Optional[Callable[..., Any]] = None,
    timeout: Optional[float] = 120,
    availability: Optional[object] = None,
    admission: Optional[TierAdmission] = None,
    capacity_metrics: Optional[MetricsProvider] = None,
    authorization_policy: Optional[str] = None,
    operator_routes: Sequence[OperatorRoute] | None = None,
    workload_clock: Optional[Callable[[], datetime]] = None,
    observe_workloads: bool = True,
) -> ThreadingHTTPServer:
    """Load configured capability routes and build an un-started authenticated front door."""
    config, server_config, config_bytes = load_snapshot(config_path)
    outbox_path = None
    if server_config.admission_state_path:
        from .memory_outbox import private_outbox_path

        if config.memory_routes and server_config.router_owner_id and config.route_tier("llm.primary"):
            outbox_path = private_outbox_path(server_config, config_path)
        else:
            # Even removal of the last route cannot silently orphan receipts.
            try:
                Path(server_config.admission_state_path + ".retains").lstat()
            except FileNotFoundError:
                pass
            else:
                raise ConfigError("preserved memory outbox requires memory routes, a managed owner and llm.primary")
    if server_config.route_state_path:
        with open(os.path.expanduser(config_path), "rb") as config_file:
            if config_file.read(len(config_bytes) + 1) != config_bytes:
                raise ConfigError("router configuration changed during startup")
    environ: Mapping[str, str] = os.environ if env is None else env
    auth_token: Optional[str] = None
    if server_config.auth_env:
        # ADR-0033: the process environment wins; the real environment (no
        # injected mapping) falls back to the operator dotenv chain so a
        # rebooted host can authenticate without a live shell export.
        auth_token, _source = envfile.resolve_env_value(
            server_config.auth_env, env=env
        )
        if not auth_token:
            raise ConfigError(
                f"[server].auth_env names {server_config.auth_env!r} but it is not set "
                f"(or empty); checked "
                + ", ".join(envfile.env_sources(server_config.auth_env))
            )
    if config.audio_routes and auth_token is None:
        raise ConfigError(
            "[[router.audio_routes]] require a resolved [server].auth_env"
        )
    if config.realtime_routes and auth_token is None:
        raise ConfigError(
            "[[router.realtime_routes]] require a resolved [server].auth_env"
        )
    scoped_policy = None
    policy_path = authorization_policy or server_config.authorization_policy_path
    if policy_path is not None:
        try:
            scoped_policy = load_authorization_policy(
                policy_path,
                env=environ,
                legacy_token=auth_token,
            )
        except AuthorizationError:
            if authorization_policy is None:
                raise ConfigError("[server].authorization_policy_path is invalid") from None
            # A malformed optional scoped policy disables only future scoped
            # surfaces.  Existing legacy router authentication remains intact.
            scoped_policy = None

    policy_reader = None
    if config.memory_policy is not None:
        from ..memory.store import PolicyReader, StoreError

        policy = config.memory_policy
        try:
            policy_reader = PolicyReader(policy.directory, policy.witness_directory, reader_gid=policy.reader_gid)
            policy_reader.snapshot()
        except (StoreError, RecursionError):
            raise ConfigError("[router.memory_policy] is unavailable or invalid") from None

    injected = backends is not None
    if backends is None:
        backends, _skipped = build_backends(config, env=env, transport=transport)
    media_gateway_enabled = server_config.media_principal is not None
    if not backends and not media_gateway_enabled:
        raise ConfigError("no serviceable configured capability tiers")
    if availability is None:
        availability = AlwaysAvailable() if injected else HttpHealthAvailability(config, env=env)
    if capacity_metrics is None:
        def capacity_metrics(tier: Tier):
            return fetch_engine_metrics(tier, env=environ)
    if (
        admission is None
        and server_config.admission_state_path
        and config.tiers
    ):
        admission = _durable_admission(server_config.admission_state_path, config)
    with ExitStack() as cleanup:
        import hashlib
        configuration_revision = (hashlib.sha256(config_bytes).hexdigest()
                                  if server_config.router_owner_id else "unmanaged")
        if server_config.tailscale is not None:
            # A managed owner that registers its run and then cannot bind is
            # stranded. Refuse an unusable Serve socket before taking custody.
            from .tailscale import ingress_path
            ingress_path(server_config.tailscale)
        router_owner, owner_usage, owner_run = managed_router_admission(server_config, configuration_revision)
        def release_unassembled_owner():
            descriptor = getattr(router_owner, '_owner_descriptor', None)
            if descriptor is not None:
                os.close(descriptor)
                router_owner._owner_descriptor = None
        cleanup.callback(release_unassembled_owner)
        decision_log: Optional[DecisionLog] = None
        trace_exporter: Optional[TraceExporter] = None
        if server_config.decision_log_path:
            try:
                sink = DecisionLogWriter(server_config.decision_log_path)
            except (OSError, ValueError) as exc:
                raise ConfigError(
                    f"[server].decision_log_path {server_config.decision_log_path!r} "
                    f"is not writable: {exc}"
                ) from exc
            if server_config.trace_export_url:
                trace_exporter = TraceExporter(server_config.trace_export_url)
                cleanup.callback(trace_exporter.close)
            decision_log = DecisionLog(sink=sink, exporter=trace_exporter)
        elif server_config.trace_export_url:
            trace_exporter = TraceExporter(server_config.trace_export_url)
            cleanup.callback(trace_exporter.close)
            decision_log = DecisionLog(exporter=trace_exporter)
        routing = RoutingBackend(
            config,
            backends,
            availability=availability,
            admission=admission,
            capacity_metrics=capacity_metrics,
            decision_log=decision_log,
            start_background=server_config.router_owner_backend != "managed-container",
        )
        cleanup.callback(routing.close)
        routing._trace_exporter = trace_exporter
        routing._router_admission = router_owner
        # Route-state recovery can recreate a destructive replacement hold
        # before the front door exists. Give that recovery path the same
        # managed durable ledger that make_server will later pass through.
        if server_config.usage_enabled:
            routing.set_route_drain_usage(owner_usage, getattr(router_owner, "usage_scope", None))
        if not injected:
            routing.set_route_backend_factory(
                lambda candidate: build_backends(candidate, env=env, transport=transport)[0]
            )
        def admission_policy_revision():
            snapshots = routing._admission.snapshots() if routing._admission is not None else ()
            policy = [(s.tier_id,s.state,s.reason,[(m.member_id,m.state,m.reason) for m in s.members]) for s in snapshots]
            snapshot = routing.active_route_snapshot()
            return hashlib.sha256(json.dumps({"tiers": policy,
                                              "policy_revision": routing._admission.policy_revision() if routing._admission is not None else 0,
                                              "route_revision": snapshot.route_revision,
                                              "route_digest": snapshot.effective_route_sha256,
                                              "holds": sorted(routing.route_update_status()["holds"], key=lambda item: item["update_id"])},
                                             sort_keys=True,separators=(",", ":")).encode()).hexdigest()
        router_owner._policy_revision = admission_policy_revision
        route_manager = None
        if server_config.route_state_path:
            from .route_updates import RouteUpdateManager
            route_manager = RouteUpdateManager(routing, config_bytes, server_config.route_state_path)
            cleanup.callback(route_manager.close)
            route_manager.restore()
        for owned_backend in backends.values():
            owned_backend._router_admission = router_owner
        effective_workload_clock = workload_clock or (lambda: datetime.now(timezone.utc))
        if observe_workloads:
            routing._workload_registry = RouterWorkloadRegistry(
                routing._decision_log,
                clock=effective_workload_clock,
            )

        purpose: Optional[PurposeRouter] = None
        if config.purpose_models:
            purpose = PurposeRouter(
                config.purpose_models,
                env=env,
                transport=transport,
                default_timeout=config.relay_timeout,
                decision_log=routing._decision_log,
            )
        audio: Optional[AudioGateway] = None
        if config.audio_routes:
            audio = AudioGateway(
                config.audio_routes,
                max_input_bytes=config.audio_max_input_bytes,
                max_output_bytes=config.audio_max_output_bytes,
                max_text_chars=config.audio_max_text_chars,
                max_concurrency=config.audio_max_concurrency,
                default_timeout=config.relay_timeout,
                env=env,
                transport=audio_transport,
                decision_log=routing._decision_log,
            )
        realtime: Optional[RealtimeGateway] = None
        if config.realtime_routes:
            realtime = RealtimeGateway(config.realtime_routes,
                                       max_concurrency=config.realtime_max_concurrency, env=env)
        memory: Optional[MemoryRouter] = None
        if config.memory_routes:
            if policy_reader is None:
                memory = MemoryRouter(config.memory_routes, env=environ)
            else:
                memory = MemoryRouter(config.memory_routes, env=environ, policy_reader=policy_reader)
            if config.memory_policy is not None and config.memory_policy.workflow_directory is not None:
                try:
                    from .memory_workflows import AssistantWorkflows
                    memory.workflows = AssistantWorkflows(memory, config.memory_policy.workflow_directory,
                        bot_bindings=config.memory_policy.bot_workflows)
                except Exception:
                    raise ConfigError("[router.memory_policy].workflow_directory is unavailable or invalid") from None
        gateway: Optional[ProtocolGateway] = None
        media_worker: Optional[MediaReconciliationLoop] = None
        if server_config.media_principal is not None:
            backend_url = environ.get("ANVIL_MEDIA_BACKEND_URL")
            if not backend_url:
                raise ConfigError(
                    "media gateway is enabled but ANVIL_MEDIA_BACKEND_URL is not set"
                )
            state_path = environ.get(
                "ANVIL_MEDIA_STATE_DB",
                str(Path.home() / ".anvil-serving" / "media-jobs.sqlite3"),
            )
            artifact_root = environ.get(
                "ANVIL_MEDIA_ARTIFACT_ROOT",
                str(Path.home() / ".anvil-serving" / "media-artifacts"),
            )
            registry_path = environ.get(
                "ANVIL_MEDIA_WORKFLOW_REGISTRY", str(DEFAULT_REGISTRY)
            )
            controller_url = (environ.get("ANVIL_MEDIA_CONTROLLER_URL") or "").strip()
            controller_token = (environ.get("ANVIL_MEDIA_CONTROLLER_TOKEN") or "").strip()
            if bool(controller_url) != bool(controller_token):
                raise ConfigError(
                    "ANVIL_MEDIA_CONTROLLER_URL and ANVIL_MEDIA_CONTROLLER_TOKEN must be configured together"
                )
            operations = MediaOperations(
                WorkflowRegistry(registry_path),
                MediaJobStore(state_path),
                ArtifactStore(artifact_root),
                background_dispatch=True,
                lifecycle_preview=(
                    _media_lifecycle_preview(controller_url, controller_token)
                    if controller_url
                    else None
                ),
                lifecycle_approval=(
                    _media_lifecycle_approval(controller_url, controller_token)
                    if controller_url
                    else None
                ),
            )
            operations._router_admission = router_owner
            media_backend = ComfyUIClient(backend_url)
            gateway = ProtocolGateway(
                caller={
                    "principal": server_config.media_principal,
                    "scopes": server_config.media_scopes,
                },
                tasks=A2AMediaTasks(operations, media_backend),
                registry=operations.registry,
                artifacts=operations.artifacts,
                public_origin=server_config.media_public_origin or "",
            )
            media_worker = MediaReconciliationLoop(
                MediaJobReconciler(
                    operations.jobs,
                    media_backend.history,
                    MediaArtifactCapture(
                        operations.registry,
                        operations.artifacts,
                        media_backend,
                    ),
                    getattr(media_backend, "find_prompt", None),
                    backend_endpoint=media_backend.base_url,
                ),
                maintenance=operations.artifacts.prune,
                router_admission=router_owner,
                dispatch=lambda: operations.dispatch_queue(backend=media_backend),
            )
        def metadata_drain_readback():
            # Stop scheduling metadata work, then observe actual completion.
            if router_owner._closed and not any(router_owner._counts.values()):
                if routing._auto_refresher is not None:
                    routing._auto_refresher._stop.set()
                    routing._auto_refresher._wake.set()
                routing._replica_pressure.close()
                if trace_exporter is not None:
                    with trace_exporter._lock:
                        trace_exporter._closed = True
            threads = list(routing._replica_pressure._workers)
            if trace_exporter is not None:
                threads.append(trace_exporter._worker)
            if routing._auto_refresher is not None and routing._auto_refresher._thread is not None:
                threads.append(routing._auto_refresher._thread)
            return sum(thread.is_alive() for thread in threads), False

        def resume_background():
            pressure = routing._replica_pressure
            with pressure._condition:
                if any(thread.is_alive() for thread in pressure._workers):
                    raise ValueError("router_metadata_not_drained")
                pressure._closed = False
                pressure._workers.clear()
                for entry in pressure._entries.values():
                    entry.queued = False
            refresher = routing._auto_refresher
            if refresher is not None:
                if refresher._thread is not None and refresher._thread.is_alive():
                    raise ValueError("router_metadata_not_drained")
                refresher._thread = None
                refresher._stop.clear()
                refresher._wake.clear()
                refresher.start()
            if trace_exporter is not None:
                with trace_exporter._lock:
                    if trace_exporter._worker.is_alive():
                        raise ValueError("router_metadata_not_drained")
                    trace_exporter._closed = False
                    trace_exporter._worker = threading.Thread(target=trace_exporter._run, name="anvil-router-traces", daemon=True)
                    trace_exporter._worker.start()
            if media_worker is not None:
                media_worker.start()

        router_owner.observe("maintenance", metadata_drain_readback)
        router_owner._on_readmit.append(resume_background)
        if memory is not None:
            # Remote memory may retain inference beyond the outer HTTP result.
            # No native owner readback is declared by this transport contract.
            from .maintenance import REMOTE_MEMORY_TERMINAL_UNKNOWN
            router_owner.observe("memory", lambda:(0, REMOTE_MEMORY_TERMINAL_UNKNOWN))
        if media_worker is not None:
            router_owner.observe("media", media_worker.drain_readback)
        router_owner._assembling = False
        if getattr(router_owner, '_successor_pending', False):
            # Bind the new closed generation to the actual assembled policy.
            # Existing readmit checks every observer; remote UNKNOWN stays HOLD.
            router_owner._barrier_policy = admission_policy_revision()
            router_owner._save()
            router_owner._successor_pending = False
        def usage_metrics():
            from .router_telemetry import collect_usage_snapshot, render_usage_prometheus
            return render_usage_prometheus(collect_usage_snapshot(owner_usage, routing._workload_registry,
                effective_workload_clock(), domain_id=server_config.usage_domain_id,
                authority_scope=router_owner.usage_scope()))
        # A managed successor is deliberately CLOSED while it assembles.  The
        # Connect broker's additive migration is startup completion work: give
        # it the existing completion-scoped storage permit, which cannot be
        # inherited as request/inference admission.  The fresh KeyStore is
        # bound to this owner by make_server before ConnectKeys is constructed.
        broker_permit = (router_owner.acquire("maintenance", completion=True, storage_only=True)
                         if server_config.connect_keys_env is not None else None)
        try:
            with broker_permit.bind() if broker_permit is not None else nullcontext():
                httpd = make_server(
                    host, port, routing, timeout=timeout, model_routes=config.model_routes,
                    exhaustion_status=config.exhaustion_status, auth_token=auth_token,
                    purpose=purpose, audio=audio, gateway=gateway, memory=memory, realtime=realtime,
                    media_signed_downloads=environ.get("ANVIL_MEDIA_SIGNED_DOWNLOADS", "0"),
                    authorization_policy=scoped_policy,
                    operator_routes=operator_routes,
                    workload_host=server_config.workload_host,
                    workload_registry=routing._workload_registry,
                    workload_clock=effective_workload_clock,
                    server_config=server_config, router_admission=router_owner,
                    usage_store=owner_usage if server_config.usage_enabled else None, usage_run_id=owner_run,
                    usage_authority=getattr(router_owner, "usage_scope", None), usage_domain_id=server_config.usage_domain_id,
                    usage_metrics=usage_metrics if server_config.usage_metrics_enabled else None,
                    webui_bindings=load_webui_bindings(server_config.webui_identity, env=environ),
                    route_manager=route_manager,
                )
        finally:
            if broker_permit is not None:
                broker_permit.release()
        cleanup.callback(httpd.server_close)
        httpd.anvil_tiers = tuple(backends.keys())  # type: ignore[attr-defined]
        httpd.anvil_routing = routing  # type: ignore[attr-defined]
        httpd.anvil_route_manager = route_manager  # type: ignore[attr-defined]
        httpd.anvil_workloads = routing._workload_registry  # type: ignore[attr-defined]
        httpd.anvil_availability = availability  # type: ignore[attr-defined]
        httpd.anvil_admission = routing._admission  # type: ignore[attr-defined]
        httpd.anvil_purpose = purpose  # type: ignore[attr-defined]
        httpd.anvil_audio = audio  # type: ignore[attr-defined]
        httpd.anvil_memory = memory  # type: ignore[attr-defined]
        if memory is not None and outbox_path is not None:
            from .memory_maintenance import MemoryMaintenance, current_writer

            # The exclusive managed owner holds the admission directory lock.
            # This private queue never enters the metadata-only decision log.
            writes = MemoryMaintenance(
                outbox_path,
                ready=routing.memory_inference_ready,
                owner=router_owner,
                writer=lambda intent: current_writer(httpd.anvil_memory_keys, server_config.tailscale,
                                                     intent, policy_reader),
                deliver=memory.redeliver_deferred,
            )
            cleanup.callback(writes.close)
            memory.retain_guard = writes.guard
            router_owner.memory_maintenance = writes
            writes.start()
        httpd.anvil_gateway = gateway  # type: ignore[attr-defined]
        httpd.anvil_media_worker = media_worker  # type: ignore[attr-defined]
        original_server_close = httpd.server_close
        close_lock = threading.Lock()
        closed = False

        def close_router_server() -> None:
            nonlocal closed
            with close_lock:
                if getattr(router_owner, "_owner_descriptor", None) is not None:
                    counts, unknown = router_owner._drain_counts()
                    if not router_owner._closed or any(counts.values()) or unknown:
                        raise ValueError("router_owned_work_not_drained")
                if closed:
                    return
                closed = True
            try:
                if router_owner.memory_maintenance is not None:
                    router_owner.memory_maintenance.close()
                if media_worker is not None:
                    media_worker.stop()
            finally:
                try:
                    routing.close()
                finally:
                    try:
                        if route_manager is not None:
                            route_manager.close()
                    finally:
                        original_server_close()
                        descriptor = getattr(router_owner, "_owner_descriptor", None)
                        if descriptor is not None:
                            os.close(descriptor)
                            router_owner._owner_descriptor = None

        httpd.server_close = close_router_server  # type: ignore[method-assign]
        if media_worker is not None and server_config.router_owner_backend != "managed-container":
            try:
                media_worker.start()
            except BaseException:
                httpd.server_close()
                raise
        cleanup.pop_all()  # Successful construction transfers ownership to server_close.
        return httpd


def serve(
    config_path: str,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    authorization_policy: Optional[str] = None,
    allow_unauthenticated_public_bind: bool = False,
) -> None:
    """Run a configured thin capability gateway until interrupted."""
    # A config error surfaces here, before any bind decision (fail closed).
    authed = bool(load_server_config(config_path).auth_env)
    _warn_if_public_bind(host, authed=authed,
                         allow_unauthenticated=allow_unauthenticated_public_bind)
    httpd = build_server(
        config_path, host=host, port=port,
        authorization_policy=authorization_policy,
    )
    actual_host, actual_port = httpd.server_address[:2]
    routes = (
        "POST /v1/chat/completions, POST /v1/messages, GET /v1/models, "
        "GET /v1/models/capacity, GET /v1/models/capabilities, "
        "GET /v1/models/fingerprints, GET /v1/router/status, GET /v1/stats, "
        "GET /v1/requests/{request_id}, GET /metrics"
    )
    if getattr(httpd, "anvil_purpose", None) is not None:
        routes += ", POST /v1/embeddings, POST /v1/rerank"
    audio = getattr(httpd, "anvil_audio", None)
    if audio is not None:
        routes += "".join(", POST " + path for path in audio.paths)
    if getattr(httpd, "anvil_gateway", None) is not None:
        routes += (
            ", POST /mcp, POST /a2a, GET /.well-known/agent-card.json, "
            "GET /artifacts/{opaque-id}"
        )
    print(
        f"anvil-serving front door on http://{actual_host}:{actual_port}\n"
        f"  tiers bound: {', '.join(httpd.anvil_tiers) or '(none)'}\n"  # type: ignore[attr-defined]
        f"  routes: {routes}",
        flush=True,
    )
    serve_until_signal(httpd)


def default_config_candidates() -> list[str]:
    """Machine-wide router config, then the legacy current-directory file."""
    return [operator_config_path("router.toml"), "./router.toml"]


def resolve_config_path(path: str | None = None) -> str:
    """Resolve an explicit router config or the first configured default."""
    if path:
        return os.path.expanduser(path)
    resolved = first_existing(default_config_candidates())
    if resolved:
        return resolved
    raise ConfigError(
        "no router config found in $ANVIL_SERVING_HOME/router.toml, ./router.toml, or "
        "~/.anvil-serving/router.toml; run `anvil-serving init` or pass --config PATH"
    )


def main(argv: Optional[List[str]] = None) -> int:
    """Run ``anvil-serving router run`` with an explicit or discovered config."""
    ap = argparse.ArgumentParser(prog="anvil-serving router run")
    ap.add_argument(
        "--config", metavar="PATH",
        help="capability meta-router TOML config (default: config home, then ./router.toml)",
    )
    ap.add_argument("--host", default="127.0.0.1", help="bind host (default 127.0.0.1; never localhost)")
    ap.add_argument("--port", type=int, default=8000, help="bind port (default 8000)")
    ap.add_argument(
        "--authorization-policy", metavar="PATH",
        help="optional scoped operator authorization policy",
    )
    ap.add_argument(
        "--allow-unauthenticated-public-bind", action="store_true",
        help="start on a non-loopback host without [server].auth_env (not recommended)",
    )
    args = ap.parse_args(argv)
    try:
        serve(
            resolve_config_path(args.config), host=args.host, port=args.port,
            authorization_policy=args.authorization_policy,
            allow_unauthenticated_public_bind=args.allow_unauthenticated_public_bind,
        )
    except RouterPortInUseError:
        print(f"anvil-serving router run: {args.host}:{args.port} is already in use; "
              "choose another port with --port", file=sys.stderr)
        return 1
    except ConfigError as exc:
        print(f"anvil-serving router run: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
