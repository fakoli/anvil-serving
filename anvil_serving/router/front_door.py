"""The protocol-standard front door (T001 / milestone M0).

ONE HTTP server that accepts BOTH wire dialects and streams responses back in
the caller's native SSE framing:

* ``POST /v1/messages``          -> Anthropic Messages (named-event SSE)
* ``POST /v1/chat/completions``  -> OpenAI Chat Completions (``data:`` / ``[DONE]``)

Plus, when the server is built with a
:class:`~anvil_serving.router.purpose.PurposeRouter` (``[[router.purpose_models]]``
configured — gpu-reservations:T010 / ADR-0017 §7), two non-streaming
purpose-model surfaces routed by MODEL NAME, never through chat routing:

* ``POST /v1/embeddings``        -> OpenAI Embeddings (relayed to the named serve)
* ``POST /v1/rerank``            -> Jina/Cohere-style rerank (relayed likewise)

Each request is parsed into a single :class:`~anvil_serving.router.internal.InternalRequest`
and passed through to ONE injectable :class:`~anvil_serving.router.internal.Backend`.

Design constraints (binding):

* **Stdlib only** — ``http.server`` (``ThreadingHTTPServer`` +
  ``BaseHTTPRequestHandler``). No FastAPI/uvicorn/aiohttp.
* **Bind 127.0.0.1, never localhost** (``localhost`` triggers a ~21s IPv6 stall
  on Windows — a documented project gotcha).
* **Flush after every SSE chunk** so streaming is real, not buffered.

Streaming uses HTTP/1.1 ``Transfer-Encoding: chunked`` (what real OpenAI /
Anthropic servers do): each SSE event is written as one chunk and flushed
immediately, and the stream is terminated by the ``0\\r\\n\\r\\n`` trailer so the
client knows the body ended without relying on connection close. HTTP/1.0
clients (no chunked encoding) get a close-delimited stream instead, mirroring
``multiplexer.relay``.
"""

from __future__ import annotations

import errno
import hmac
import io
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.parse
import uuid
from ..media.assets import ASSET_PATH, MAX_ASSET_BYTES, MEDIA_FORMATS
from ..http_host import request_host_allowed
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Iterable, Optional, Sequence

from .admission import RouterAdmission, RouterAdmissionClosed
from .backends.relay import _ClosingIterator, is_relay_timeout
from .audio import (
    AudioGateway,
    AudioGatewayError,
    SPEECH_PATH,
    TRANSCRIPTIONS_PATH,
    VOICES_PATH,
    audio_purpose_for_path,
    parse_stt_multipart,
)
from .config import (
    AUDIO_STT,
    AUDIO_TTS,
    PURPOSE_EMBEDDING,
    PURPOSE_RERANK,
    load_metrics_scrape_token,
)
from .front_door_runtime import ClientAdmission, DeliveryWorker
from .model_metadata import device_model_capabilities, device_router_status
from .request_control import RequestControl, RequestControlError, RequestDeadlineExceeded
from .decision_log import safe_correlation, summarize_decisions
from .dialects import Dialect
from .dialects.anthropic import AnthropicDialect
from .dialects.embeddings import (
    EMBEDDINGS_PATH,
    RERANK_PATH,
    parse_embeddings_request,
    parse_rerank_request,
)
from .dialects.openai import OpenAIDialect
from .dialects.responses import ResponsesDialect
from .discovery import models_payload
from .internal import (
    Backend,
    BackendClientError,
    DialectError,
    ModelDelta,
    NoAvailableTierError,
    UsageInvocation,
)
from .purpose import PurposeError, PurposeRouter
from .gateway import ARTIFACT_PREFIX, MCP_PATH, ProtocolGateway
from ..media.downloads import ArtifactDownloadLinks
from .keys import KeyStore, KeyStoreError
from .identity import (IdentityError, configured_scope_caller, legacy_caller, load_webui_bindings,
                       select_webui_binding, verify_webui, forwarded_caller)
from .usage_store import UsageError, UsageQuery, AuthorityScope
from ..observability.dashboard.contracts import strict_json
from .memory import MemoryError, MemoryRouter
from .memory_governance import OwnerCheckBusy
from .memory_mcp import MemoryMCP
from .realtime import REALTIME_PATH, RealtimeError, RealtimeGateway, is_websocket_upgrade
from .tailscale import forwarded_device_id
from ..control_plane.authorization import (
    ALLOWED_SCOPES,
    AuthorizationPolicy,
    INFERENCE_USE,
    WORKLOADS_READ,
    check_scope,
)
from ..a2a.http import version_not_supported
from ..a2a.protocol import (
    A2A_LEGACY_DEFAULT_VERSION,
    A2A_PATH,
    A2A_VERSION,
    A2A_VERSION_HEADER,
    AGENT_CARD_PATH,
)
from ..media.errors import MediaError
from ..observability.workloads import (
    NodeResult,
    WorkloadOutcome,
    node_result_to_json,
    parse_workload_query,
)

# Path -> dialect. Stateless, so module-level singletons are fine.
_OPENAI_DIALECT = OpenAIDialect()
_ROUTES = {
    "/v1/chat/completions": _OPENAI_DIALECT,
    "/v1/responses": ResponsesDialect(),
    "/v1/messages": AnthropicDialect(),
}


class RouterPortInUseError(OSError):
    """The requested front-door listener address is already occupied."""


class _RouterHTTPServer(ThreadingHTTPServer):
    """One front door per address, with a kernel-bounded accept backlog."""

    request_queue_size = socket.SOMAXCONN
    # Windows SO_REUSEADDR allows two live listeners to bind the same port.
    # On Unix retain fast restart, but never load-share with another router.
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False

    _serve_ingress = None
    _cleanup_hooks = ()

    def enable_tailscale(self, policy):
        from .tailscale import bind_ingress
        self._serve_ingress, self._close_ingress = bind_ingress(policy, self)

    def serve_forever(self, poll_interval=0.5):
        if self._serve_ingress is None:
            return super().serve_forever(poll_interval)
        listener = self._serve_ingress
        try:
            thread = threading.Thread(target=listener.serve_forever, args=(poll_interval,), daemon=True)
            thread.start()
        except BaseException:
            # No serving thread exists to shut down or join on startup failure.
            self._close_ingress()
            raise
        try:
            super().serve_forever(poll_interval)
        finally:
            listener.shutdown()
            thread.join()

    def server_close(self):
        try:
            for hook in getattr(self, "_cleanup_hooks", ()):
                try:
                    hook()
                except Exception:
                    pass
            if self._serve_ingress is not None:
                self._close_ingress()
        finally:
            super().server_close()

    def __init__(self, server_address, request_handler_class):
        try:
            super().__init__(server_address, request_handler_class)
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            raise RouterPortInUseError(exc.errno, exc.strerror) from exc


DECISION_SUMMARY_ENDPOINT = "/v1/decisions"
#: Per-tier / per-serve live health snapshot (#292). Bearer-authed like every
#: route except GET /healthz; additive — /health and /v1/decisions are unchanged.
TIER_HEALTH_ENDPOINT = "/v1/health/tiers"
MODEL_CAPACITY_ENDPOINT = "/v1/models/capacity"
MODEL_CAPABILITIES_ENDPOINT = "/v1/models/capabilities"
MODEL_FINGERPRINTS_ENDPOINT = "/v1/models/fingerprints"
ROUTER_STATUS_ENDPOINT = "/v1/router/status"
ROUTE_UPDATE_PREFIX = "/v1/router/routes"
ROUTE_UPDATE_PATHS = {
    ROUTE_UPDATE_PREFIX + "/preview",
    ROUTE_UPDATE_PREFIX + "/apply",
    ROUTE_UPDATE_PREFIX + "/status",
    ROUTE_UPDATE_PREFIX + "/rollback",
    ROUTE_UPDATE_PREFIX + "/resume",
}
ROUTER_STATS_ENDPOINT = "/v1/stats"
PROMETHEUS_ENDPOINT = "/metrics"
REQUEST_TRACE_PREFIX = "/v1/requests/"
REQUEST_TRACE_ROUTE = "/v1/requests/{request_id}"
TRANSITION_ENDPOINT = "/v1/admin/transition"
WORKLOADS_ENDPOINT = "/v1/workloads"
# Purpose-model surfaces (gpu-reservations:T010 / ADR-0017 §7). POST-only,
# routed by MODEL NAME via an injected PurposeRouter — active only when the
# server is built with one (purpose_models configured); otherwise both paths
# stay 404 exactly as before. Both speak the OpenAI error envelope.
_PURPOSE_PATHS = {
    EMBEDDINGS_PATH: PURPOSE_EMBEDDING,
    RERANK_PATH: PURPOSE_RERANK,
}
# Request/response voice gateway paths. They are active only when an
# AudioGateway is injected from configured ``[[router.audio_routes]]``.
_AUDIO_PATHS = (TRANSCRIPTIONS_PATH, SPEECH_PATH)
MEMORY_PATH = "/v1/memory"
MEMORY_MCP_PATH = "/v1/memory/mcp"
_MEMORY_PATHS = (MEMORY_PATH, MEMORY_MCP_PATH)
_MEMORY_MAX_BODY_BYTES = 64 * 1024


@dataclass(frozen=True)
class OperatorRoute:
    """An injected, scoped, read-only operator route."""

    method: str
    path: str
    scope: str
    callback: Callable[[str], bytes]
    content_type: str = "application/json"


USAGE_ENDPOINT = "/v1/admin/usage"
USAGE_METRICS_ENDPOINT = USAGE_ENDPOINT + "/metrics"
_USAGE_PATHS = {USAGE_ENDPOINT, USAGE_METRICS_ENDPOINT}

_MAX_OPERATOR_ROUTES = 8
_MAX_OPERATOR_PATH_BYTES = 256
_MAX_OPERATOR_QUERY_BYTES = 8192
_MAX_OPERATOR_RESPONSE_BYTES = 8 * 1024 * 1024
_OPERATOR_PATH_RE = re.compile(r"/[A-Za-z0-9][A-Za-z0-9._~-]*(?:/[A-Za-z0-9][A-Za-z0-9._~-]*)*")
_PERCENT_ESCAPE_RE = re.compile(r"%(?:[0-9A-Fa-f]{2})")


class _InvalidWorkloadQuery(ValueError):
    """Fixed, input-free workload query refusal."""


class _WorkloadSourceUnavailable(RuntimeError):
    """Fixed, input-free workload source failure."""


class _ClientDisconnected(ConnectionError):
    """A socket failure originating specifically in the response writer."""


def _peer_has_reset(connection) -> bool:
    """Non-consumingly detect a downstream RST while generation blocks.

    Heartbeat writes alone can take an OS-dependent amount of time to surface
    a reset.  A clean EOF only means the caller stopped writing: HTTP callers
    may half-close after sending their request and still read the response, so
    it must not cancel generation.  The request body has already been consumed
    before managed delivery starts, making this nonblocking peek safe.
    """
    if connection is None:
        return False
    previous_timeout = connection.gettimeout()
    try:
        connection.settimeout(0.0)
        try:
            connection.recv(1, socket.MSG_PEEK)
        except (BlockingIOError, InterruptedError, socket.timeout, TypeError, ValueError):
            return False
        except OSError:
            return True
        return False
    finally:
        try:
            connection.settimeout(previous_timeout)
        except OSError:
            pass


class _ResponseWriter:
    def __init__(self, wrapped):
        self._wrapped = wrapped

    def write(self, data):
        try:
            return self._wrapped.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
            raise _ClientDisconnected(type(exc).__name__) from None

    def flush(self):
        try:
            return self._wrapped.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
            raise _ClientDisconnected(type(exc).__name__) from None

    def __getattr__(self, name):
        return getattr(self._wrapped, name)


def _validated_operator_routes(
    routes: Sequence[OperatorRoute] | None,
) -> tuple[OperatorRoute, ...]:
    """Return a copied, collision-free, bounded operator route registry."""
    if routes is None:
        return ()
    if isinstance(routes, (str, bytes)) or not isinstance(routes, Sequence):
        raise ValueError("operator routes must be a bounded sequence")
    try:
        declared_length = len(routes)
    except Exception:
        raise ValueError("operator routes must be a bounded sequence") from None
    if declared_length > _MAX_OPERATOR_ROUTES:
        raise ValueError("too many operator routes")

    protected_paths = set(_ROUTES) | {
        _HEALTHZ_PATH,
        "/health",
        "/v1/models",
        DECISION_SUMMARY_ENDPOINT,
        TIER_HEALTH_ENDPOINT,
        MODEL_CAPACITY_ENDPOINT,
        MODEL_CAPABILITIES_ENDPOINT,
        MODEL_FINGERPRINTS_ENDPOINT,
        ROUTER_STATUS_ENDPOINT,
        ROUTER_STATS_ENDPOINT,
        PROMETHEUS_ENDPOINT,
        TRANSITION_ENDPOINT,
        WORKLOADS_ENDPOINT,
        MCP_PATH,
        *_MEMORY_PATHS,
        A2A_PATH,
        AGENT_CARD_PATH,
    } | set(_PURPOSE_PATHS) | set(_AUDIO_PATHS)
    copied: list[OperatorRoute] = []
    seen: set[tuple[str, str]] = set()
    for index in range(_MAX_OPERATOR_ROUTES + 1):
        try:
            route = routes[index]
        except IndexError:
            break
        except Exception:
            raise ValueError("operator routes must be a bounded sequence") from None
        if len(copied) >= _MAX_OPERATOR_ROUTES:
            raise ValueError("too many operator routes")
        if type(route) is not OperatorRoute:
            raise ValueError("operator route is invalid")
        method, path, scope, callback = (
            route.method,
            route.path,
            route.scope,
            route.callback,
        )
        if (
            type(method) is not str
            or method not in {"GET", "POST"}
            or type(scope) is not str
            or scope != WORKLOADS_READ
            or type(path) is not str
            or not path.isascii()
            or len(path) > _MAX_OPERATOR_PATH_BYTES
            or not _OPERATOR_PATH_RE.fullmatch(path)
            or path in protected_paths
            or path in {ARTIFACT_PREFIX.rstrip("/"), REQUEST_TRACE_PREFIX.rstrip("/")}
            or path.startswith(
                (ARTIFACT_PREFIX, REQUEST_TRACE_PREFIX, "/.well-known/", "/v1/audio/")
            )
            or type(route.content_type) is not str
            or route.content_type not in {"application/json", "text/plain; version=0.0.4"}
            or not callable(callback)
        ):
            raise ValueError("operator route is invalid")
        key = (method, path)
        if key in seen:
            raise ValueError("operator route is invalid")
        seen.add(key)
        copied.append(OperatorRoute(method, path, scope, callback, route.content_type))
    try:
        stable_length = len(routes)
    except Exception:
        raise ValueError("operator routes must be a bounded sequence") from None
    if stable_length != declared_length or stable_length != len(copied):
        raise ValueError("operator routes must be a bounded sequence")
    return tuple(copied)

# --------------------------------------------------------------------------- #
# Resource caps (DoS protection)
# --------------------------------------------------------------------------- #

#: Maximum request body size in bytes.  Requests whose Content-Length exceeds
#: this value are rejected with 413 before any body bytes are read.
#: Default: 32 MiB.  Override via the ``ANVIL_MAX_BODY_BYTES`` env var.
MAX_BODY_BYTES: int = int(os.environ.get("ANVIL_MAX_BODY_BYTES", str(32 * 1024 * 1024)))

#: Maximum number of requests being processed concurrently.  When all slots are
#: occupied, the next incoming request receives an immediate 503.
#: Default: 64.  Override via the ``ANVIL_MAX_CONCURRENCY`` env var.
MAX_CONCURRENCY: int = int(os.environ.get("ANVIL_MAX_CONCURRENCY", "64"))
_KEY_STORE_SLOT_BUDGET: int = max(32, MAX_CONCURRENCY)
_KEY_STORE_ACQUIRE_TIMEOUT_S: float = 2.0

#: Shared bounded semaphore across all handler instances/threads.
_CONCURRENCY_LIMIT: threading.BoundedSemaphore = threading.BoundedSemaphore(
    MAX_CONCURRENCY
)

# Operation protocols have their own pool so long-lived A2A observation cannot
# consume direct-inference relay slots.  Jobs themselves remain durable and do
# not run in these request threads.
_PROTOCOL_CONCURRENCY_LIMIT: threading.BoundedSemaphore = threading.BoundedSemaphore(16)
_PROTOCOL_MAX_BODY_BYTES = 64 * 1024
_ASSET_CONCURRENCY_LIMIT = threading.BoundedSemaphore(1)

# Drain waits must not consume a data-plane request slot.  This small separate
# pool bounds administrative waits for the single-operator deployment.
_MANAGEMENT_LIMIT: threading.BoundedSemaphore = threading.BoundedSemaphore(4)
# Mutations are serialized independently of status reads.  In particular, a
# readmit cannot race a long drain and invalidate its zero-active barrier.
_MANAGEMENT_MUTATION_LIMIT: threading.BoundedSemaphore = threading.BoundedSemaphore(1)
# Injected operator callbacks are read-only management work, not data-plane
# relay work; retain a separate bounded capacity before invoking one.
_OPERATOR_READ_LIMIT: threading.BoundedSemaphore = threading.BoundedSemaphore(4)
# A fenced active usage read is tried four times, 10 ms apart: a request ends with two
# ledger writes of a few milliseconds each, and a retry without a pause meets the same write.
_USAGE_READ_ATTEMPTS = 4
_USAGE_READ_PAUSE_S = 0.01

#: Maximum bytes to drain from the socket after sending a 413 (or a response
#: to an oversized GET body) before closing, so the OS can push the response
#: through before the RST that accompanies a close with unread data.
#: Non-blocking: only what is already in the OS receive buffer is consumed.
_CLOSE_DRAIN_CAP: int = 64 * 1024  # 64 KiB

# Pre-compiled pattern: a valid Content-Length is one or more ASCII digits,
# nothing else (no sign, underscores, whitespace, or Unicode digits).
_DIGIT_RE: re.Pattern = re.compile(r"[0-9]+")

# --------------------------------------------------------------------------- #
# Front-door token auth (ADR-0004 / T001)
# --------------------------------------------------------------------------- #
#: Liveness route that stays unauthenticated even when auth is on (container
#: healthchecks must not need a token).
_HEALTHZ_PATH = "/healthz"


def _extract_bearer_token(headers) -> Optional[str]:
    """Pull the caller's token from ``Authorization: Bearer <t>`` or ``x-api-key: <t>``.

    Returns ``None`` when neither header is present or the ``Authorization``
    header isn't the ``Bearer`` scheme -- callers treat ``None`` as "no token
    supplied", which always fails auth (never compared as an empty string).
    """
    auth_header = headers.get("Authorization")
    if auth_header:
        scheme, _, value = auth_header.partition(" ")
        if scheme.strip().lower() == "bearer" and value.strip():
            return value.strip()
        return None
    api_key = headers.get("x-api-key")
    if api_key and api_key.strip():
        return api_key.strip()
    return None


def _extract_operator_token(headers) -> Optional[str]:
    """Return one unambiguous scoped credential, or fail closed."""
    try:
        authorization = headers.get_all("Authorization") or []
        api_keys = headers.get_all("x-api-key") or []
    except Exception:
        return None
    if len(authorization) + len(api_keys) != 1:
        return None
    if authorization:
        header = authorization[0]
        if type(header) is not str:
            return None
        scheme, separator, value = header.partition(" ")
        if separator and scheme.strip().lower() == "bearer" and value.strip():
            return value.strip()
        return None
    header = api_keys[0]
    if type(header) is str and header.strip():
        return header.strip()
    return None


def _correlation_from_headers(headers) -> dict:
    """Read compact, opaque Workbench lineage without forwarding it upstream."""
    values = {
        "workbench_run_id": headers.get("X-Anvil-Workbench-Run-Id"),
        "task_id": headers.get("X-Anvil-Task-Id"),
        "request_id": headers.get("X-Request-Id") or headers.get("Request-Id"),
        "session_id": headers.get("X-Anvil-Session-Id") or headers.get("X-Session-Affinity"),
    }
    return {key: value for key, raw in values.items() if (value := safe_correlation(raw)) is not None}


def _new_request_correlation(headers) -> dict[str, str]:
    """Create trusted gateway lineage while retaining a safe caller id."""
    correlation = _correlation_from_headers(headers)
    gateway_request_id = f"req_{uuid.uuid4().hex}"
    correlation["gateway_request_id"] = gateway_request_id
    correlation.setdefault("request_id", gateway_request_id)
    return correlation


def _output_clamp_headers(request) -> dict[str, str]:
    """Return bounded client-visible metadata for an applied tier clamp."""
    raw = getattr(request, "raw", {})
    marker = raw.get("_anvil_output_clamp") if isinstance(raw, dict) else None
    if not isinstance(marker, dict):
        return {}
    requested = marker.get("requested")
    applied = marker.get("applied")
    if (
        isinstance(requested, bool)
        or not isinstance(requested, int)
        or isinstance(applied, bool)
        or not isinstance(applied, int)
        or requested <= applied
        or applied <= 0
    ):
        return {}
    return {
        "Warning": (
            '299 anvil-serving "max_tokens clamped from '
            f'{requested} to {applied}"'
        ),
        "X-Anvil-Warning": "max_tokens_clamped",
        "X-Anvil-Max-Tokens-Requested": str(requested),
        "X-Anvil-Max-Tokens-Applied": str(applied),
    }


def _redirect_binding(request):
    """The route binding when a configured unavailable redirect was taken."""
    raw = getattr(request, "raw", {})
    binding = raw.get("_anvil_route_binding") if isinstance(raw, dict) else None
    # Caller JSON can occupy this key but can never carry the attribute.
    return binding if getattr(binding, "redirect", None) is not None else None


def _response_model(request) -> str:
    """The alias that serves: the caller's own unless a redirect bound another."""
    binding = _redirect_binding(request)
    return request.model if binding is None else binding.alias


def _response_headers(request) -> dict[str, str]:
    """Client-visible metadata for what the router changed about a served request."""
    headers = _output_clamp_headers(request)
    binding = _redirect_binding(request)
    if binding is not None:
        # Quoted so an operator-chosen alias can never break header framing.
        headers["X-Anvil-Redirected-From"] = urllib.parse.quote(binding.redirect.alias)
    return headers


def _bounded_memory_owner_check(slots, check, owner_identity):
    """Share the admission budget without waiting while holding a slot."""
    if not slots.acquire(blocking=False):
        raise OwnerCheckBusy("Connect account check busy")
    try:
        return check(*owner_identity)
    finally:
        slots.release()


def _make_handler(backend: Backend, timeout: Optional[float],
                  model_routes: Iterable[str], exhaustion_status: int = 503,
                  auth_token: Optional[str] = None,
                  purpose: Optional[PurposeRouter] = None,
                  audio: Optional[AudioGateway] = None,
                  gateway: Optional[ProtocolGateway] = None,
                  memory: Optional[MemoryRouter] = None,
                  authorization_policy: Optional[AuthorizationPolicy] = None,
                  operator_routes: Sequence[OperatorRoute] | None = None,
                  workload_host: Optional[str] = None,
                  workload_registry=None,
                  workload_clock: Optional[Callable[[], datetime]] = None,
                  server_config=None, api_keys=None, connect_keys=None, connect_verifier=None,
                  usage_store=None, usage_run_id=None, usage_authority=None, webui_bindings=(), usage_domain_id=None, usage_metrics=None, router_admission=None,
                  media_signed_downloads: str | None = None, route_manager=None,
                  bind_host: str = "127.0.0.1", realtime: Optional[RealtimeGateway] = None,
                  memory_review_service=None,
                  metrics_scrape_token: Optional[str] = None):
    if gateway is not None:
        signed_downloads = (os.environ.get("ANVIL_MEDIA_SIGNED_DOWNLOADS", "0")
                            if media_signed_downloads is None else media_signed_downloads)
        if signed_downloads not in {"0", "1"}:
            raise ValueError("ANVIL_MEDIA_SIGNED_DOWNLOADS must be 0 or 1")
        if signed_downloads == "1":
            if not auth_token:
                raise ValueError("signed media downloads require a static authentication secret")
            if api_keys is not None:
                raise ValueError("signed media downloads require a dedicated static-auth gateway")
            gateway = replace(gateway, download_links=ArtifactDownloadLinks(
                auth_token, str(gateway.caller.get("principal") or ""), gateway.public_origin))
    router_admission = router_admission or getattr(backend, "_router_admission", None) or RouterAdmission()
    from .keys import KeyStore as NativeKeyStore
    for store in (api_keys, getattr(usage_store, "key_store", None)):
        if isinstance(store, NativeKeyStore):
            existing = getattr(store, "_router_admission", router_admission)
            if existing is not router_admission:
                raise ValueError("credential store ownership differs")
            store._router_admission = router_admission
            store._pool_enabled = True
    client_admission = ClientAdmission(server_config.client_limits if server_config else {})
    # Scale key-store and owner-check concurrency with the router's request
    # ceiling so bursts up to MAX_CONCURRENCY do not fail at a 4-thread wall.
    key_store_slots = threading.BoundedSemaphore(_KEY_STORE_SLOT_BUDGET)
    connect_slots = threading.BoundedSemaphore(2)
    owner_check_slots = threading.BoundedSemaphore(_KEY_STORE_SLOT_BUDGET)
    operator_route_map = {
        (route.method, route.path): route
        for route in _validated_operator_routes(operator_routes)
    }
    # This built-in route is intentionally outside the injected registry: a
    # configuration supplied callback must never replace workload visibility.
    operator_route_map[("GET", WORKLOADS_ENDPOINT)] = OperatorRoute(
        "GET", WORKLOADS_ENDPOINT, WORKLOADS_READ, lambda _query: b""
    )
    # Built-ins use the exact scoped operator boundary, including when unconfigured.
    if any(path in _USAGE_PATHS for _method, path in operator_route_map):
        raise ValueError("usage routes cannot be replaced")
    operator_route_map[("GET", USAGE_ENDPOINT)] = OperatorRoute(
        "GET", USAGE_ENDPOINT, WORKLOADS_READ, lambda _query: b"")
    operator_route_map[("GET", USAGE_METRICS_ENDPOINT)] = OperatorRoute(
        "GET", USAGE_METRICS_ENDPOINT, WORKLOADS_READ, lambda _query: b"",
        "text/plain; version=0.0.4")
    collection_clock = workload_clock or (lambda: datetime.now(timezone.utc))
    def router_entry(operation):
        # Public handler methods can also be invoked by an embedded owner. The
        # stdlib HTTP entry retains ownership through its later final flush.
        def dispatch(self, *args, **kwargs):
            try:
                if auth_token is None and not request_host_allowed(self.headers, bind_host):
                    # No credential to check: refuse names a rebinding page can send.
                    self.close_connection = True
                    self._error(403, "forbidden_host",
                                "Host header is not allowed without front-door authentication")
                    return None
                return operation(self, *args, **kwargs)
            finally:
                if not getattr(self, "_anvil_handler_active", False):
                    self._finish_key_store()
                    self._finish_router()
        return dispatch

    class FrontDoorHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        # Generic server token: no software name or version disclosed.
        server_version = "anvil"
        sys_version = ""
        # Finite idle timeout: with HTTP/1.1 keep-alive on a ThreadingHTTPServer,
        # an abandoned connection would otherwise pin a daemon thread blocked in
        # readline() forever (thread/FD leak). A timed-out read makes
        # handle_one_request set close_connection and the thread exits.
        # (Set to the configured value just below the class.)

        # --- helpers ---------------------------------------------------------
        def handle_one_request(self) -> None:
            self._reset_request_correlation()
            if not isinstance(self.wfile, _ResponseWriter):
                self.wfile = _ResponseWriter(self.wfile)
            self._anvil_handler_active = True
            self._anvil_denial = b""
            try:
                super().handle_one_request()
            except _ClientDisconnected as exc:
                # Expected downstream disconnects have already unwound delivery
                # and upstream cleanup. Do not emit socketserver's traceback.
                self.close_connection = True
                print(
                    f"[anvil] event=client_disconnected error={exc} "
                    f"{self._log_request_context()}",
                    file=sys.stderr,
                    flush=True,
                )
            finally:
                try:
                    self._record_key_audit()
                finally:
                    self._finish_key_store()
                    self._finish_router()
                    self._anvil_handler_active = False
                    denial, self._anvil_denial = self._anvil_denial, b""
                    if denial:
                        # Every slot and the audit are done; only now may the
                        # client see the denial and send its next request.
                        try:
                            self.wfile.write(denial)
                        except _ClientDisconnected:
                            self.close_connection = True
                        else:
                            self._flush_closing_response()

        def _record_key_audit(self):
            if api_keys is not None and self._anvil_http_status is not None and self._anvil_client_id is not None:
                # Stateless control calls do not count themselves while draining.
                # Their optional audit is a new writer and must refuse closure.
                if not self._admit_key_store(quiet=True):
                    print("[anvil] event=key_audit_unavailable", file=sys.stderr, flush=True)
                    return
                with self._anvil_key_permit.bind():
                    acquired = key_store_slots.acquire(blocking=False)
                    try:
                        if not acquired:
                            raise KeyStoreError("credential audit is busy")
                        api_keys.record(
                            self._anvil_client_id,
                            (self._anvil_correlation or {}).get("gateway_request_id"),
                            getattr(self, "command", ""),
                            getattr(self, "path", "").split("?", 1)[0].rstrip("/"),
                            self._anvil_http_status,
                            int((time.monotonic() - self._anvil_request_started) * 1000),
                        )
                    except KeyStoreError:
                        print("[anvil] event=key_audit_unavailable", file=sys.stderr, flush=True)
                    finally:
                        if acquired:
                            key_store_slots.release()

        def send_response(self, code, message=None):
            self._anvil_http_status = code
            super().send_response(code, message)

        def send_error(self, code, message=None, explain=None):
            words = getattr(self, "raw_requestline", b"").split()
            target = urllib.parse.unquote(words[1][:256].decode("latin1")) if len(words) > 1 else ""
            if target.lstrip("/").startswith(USAGE_ENDPOINT.lstrip("/")):
                self._operator_error(code, "invalid_request", "invalid operator request")
            else:
                super().send_error(code, message, explain)

        def parse_request(self):
            if not super().parse_request():
                return False
            # Buffer a device-policy denial; handle_one_request sends it after
            # the key-store slots, audit and permits are released.
            wire, self.wfile = self.wfile, io.BytesIO()
            try:
                allowed = self._device_access()
            finally:
                denial, self.wfile = self.wfile.getvalue(), wire
            if not allowed:
                self._anvil_denial = denial
                return False
            path = self.path.partition("?")[0]
            raw_path = self.requestline.split()[1].partition("?")[0]
            if urllib.parse.unquote(path, errors="replace").startswith(USAGE_ENDPOINT):
                if sum(len(k) + len(v) + 4 for k, v in self.headers.raw_items()) > 16384:
                    self._operator_error(431, "invalid_request", "operator headers too large")
                    return False
                if path not in _USAGE_PATHS or raw_path != path:
                    self._operator_error(404, "not_found", "operator route not found")
                    return False
                if self.command != "GET":
                    self.close_connection = True
                    self._json(405, {"error": {"type": "method_not_allowed", "message": "use GET"}},
                               extra_headers={"Cache-Control": "no-store", "Allow": "GET"})
                    self._flush_closing_response()
                    return False
            return True

        def _tracked_request(self):
            path = self.path.split("?", 1)[0].rstrip("/")
            return (usage_store is not None or bool(webui_bindings)) and self.command == "POST" and (
                path in _ROUTES or path in _PURPOSE_PATHS or path in _MEMORY_PATHS
                or audio_purpose_for_path(path) is not None)

        def _device_access(self):
            """Apply device policy before every dispatch, including operator routes."""
            path = self.path.split("?", 1)[0].rstrip("/")
            bound_ingress = (server_config is not None and server_config.tailscale is not None
                             and self.connection.family == getattr(socket, "AF_UNIX", None))
            if bound_ingress:
                # The auxiliary listener offers no Connect, operator or health exceptions.
                if api_keys is None or path in {_HEALTHZ_PATH, "/v1/connect/keys", "/v1/connect/memory"}:
                    self._device_error(403, "key_access_denied", "bound device key required")
                    return False
            elif api_keys is None or (self.command == "GET" and path == _HEALTHZ_PATH):
                return True
            if self.path == "/v1/connect/keys" and connect_keys is not None:
                if self.command == "POST":
                    return True  # Dedicated assertion validation precedes the bounded body read.
                self._device_error(401, "authentication_error", "invalid service credential")
                return False
            if path == "/v1/connect/memory" and memory_review_service is not None:
                if self.command == "POST":
                    return True
                self._device_error(401, "authentication_error", "invalid service credential")
                return False
            supplied = _extract_operator_token(self.headers)
            if supplied is None:
                self._device_error(401, "authentication_error", "invalid or missing API key")
                return False
            if not bound_ingress and hmac.compare_digest(supplied.encode(), auth_token.encode()):
                if self.command != "GET" and path != TRANSITION_ENDPOINT and not self._admit_key_store():
                    return False
                self._anvil_client_id = "_legacy"
                self._start_request_correlation()
                return True
            # Generated device keys use a reserved namespace. Existing scoped
            # operator credentials do not depend on availability of this store.
            if not bound_ingress and not supplied.startswith("ask_"):
                return True
            if not self._admit_key_store():
                return False
            if not key_store_slots.acquire(timeout=_KEY_STORE_ACQUIRE_TIMEOUT_S):
                self._device_error(503, "key_store_unavailable", "API key policy unavailable")
                return False
            try:
                workflow_snapshot = (self.command == "POST" and path == MEMORY_MCP_PATH
                                     and memory_review_service is not None and memory is not None and memory.governed)
                with self._anvil_key_permit.bind():
                    principal = api_keys.authenticate(supplied, check_owner=False,
                                                      snapshot=workflow_snapshot or self._tracked_request(),
                                                      include_tailscale=True)
                if principal is None:
                    self._device_error(401, "authentication_error", "invalid or missing API key")
                    return False
                if principal.owner is not None and api_keys.owner_check is not None:
                    owner_identity = principal.owner
                    principal = replace(principal, memory_owner_recheck=lambda: _bounded_memory_owner_check(
                        owner_check_slots, api_keys.owner_check, owner_identity))
                self._anvil_device = principal
                self._anvil_client_id = principal.key_id
                self._start_request_correlation()
                if principal.key_id.startswith("key_ts_"):
                    policy = server_config.tailscale if server_config is not None else None
                    if policy is None or not policy.allows(principal.key_id, self.connection, self.headers):
                        self._device_error(403, "key_access_denied", "device identity required")
                        return False
                    requirement = policy.keys[principal.key_id]
                    governed_memory = memory is not None and memory.governed
                    device_id = None
                    if governed_memory and principal.category == "bot":
                        if not requirement.login or not requirement.capability:
                            self._device_error(403, "key_access_denied", "device identity required")
                            return False
                        device_id = forwarded_device_id(self.headers)
                        if device_id is None:
                            self._device_error(403, "key_access_denied", "device identity required")
                            return False
                    principal = replace(principal, verified_tailscale=requirement, verified_device_id=device_id)
                    self._anvil_device = principal
                    if memory is None or (memory.configured_aliases(principal) if governed_memory else
                                          memory.aliases(principal)) != principal.models:
                        self._device_error(403, "key_access_denied", "fixed memory route required")
                        return False
                elif bound_ingress:
                    self._device_error(403, "key_access_denied", "bound device key required")
                    return False
                if not principal.allows_path(self.command, path):
                    self._device_error(403, "key_access_denied", "API key does not grant this endpoint")
                    return False
                if self._tracked_request():
                    return True  # Body/model and forwarded identity precede tracked rate admission.
                with self._anvil_key_permit.bind():
                    retry_after = api_keys.admit(principal.key_id)
            except KeyStoreError:
                self._device_error(503, "key_store_unavailable", "API key policy unavailable")
                return False
            finally:
                key_store_slots.release()
            if retry_after:
                self._device_error(429, "key_rate_limited", "API key request rate exceeded", retry_after)
                return False
            if principal.owner is not None:
                if not owner_check_slots.acquire(blocking=False):
                    self._device_error(503, "account_check_busy", "Connect account check busy")
                    return False
                try:
                    if api_keys.owner_check is None or not api_keys.owner_check(*principal.owner):
                        self._device_error(401, "authentication_error", "Connect account access changed")
                        return False
                except KeyStoreError:
                    self._device_error(503, "account_check_unavailable", "Connect account check unavailable")
                    return False
                finally:
                    owner_check_slots.release()
            return True

        def _device_error(self, status, code, message, retry_after=None):
            # Denied requests may carry unread bodies. Never reuse that connection.
            self.close_connection = True
            dialect = _ROUTES.get(self.path.split("?", 1)[0].rstrip("/"), _OPENAI_DIALECT)
            self._json(status, dialect.render_error(status, code, message), extra_headers={
                "Cache-Control": "no-store",
                **({"Retry-After": str(retry_after)} if retry_after else {}),
            })
            self._flush_closing_response()

        def _device_model_allowed(self, model, *, normalize=True):
            if self._anvil_device is None or self._anvil_device.allows_model(model, normalize=normalize):
                return True
            self._device_error(403, "key_access_denied", "API key does not grant this model")
            return False

        def _memory_device_allowed(self) -> bool:
            if self._anvil_device is not None:
                return True
            self._error(403, "key_access_denied", "memory requires a device API key")
            return False

        def _memory_aliases(self) -> tuple[str, ...]:
            if self._anvil_device is None or memory is None:
                return ()
            return tuple(
                alias for alias in memory.aliases(self._anvil_device)
                if self._anvil_device.allows_model(alias)
            )

        def _catalog_device(self):
            principal = self._anvil_device
            if (principal is not None and principal.category == "bot"
                    and memory is not None and memory.governed):
                return replace(principal, models=self._memory_aliases())
            return principal

        def _memory_header_override(self) -> bool:
            forbidden = {"x-bank-id", "x-consumer-id", "x-memory-bank", "x-memory-principal"}
            return any(name.lower() in forbidden for name in self.headers)

        def _handle_memory(self, path: str, body: dict) -> None:
            invocation = self._anvil_usage
            with memory.track(invocation) if invocation is not None else nullcontext():
                with memory.request_path(path) if isinstance(memory, MemoryRouter) else nullcontext():
                    self._dispatch_memory(path, body)

        def _dispatch_memory(self, path: str, body: dict) -> None:
            if not self._memory_device_allowed():
                return
            if self._memory_header_override():
                self._error(400, "invalid_request", "memory route overrides are not allowed")
                return
            if path == MEMORY_MCP_PATH:
                result = MemoryMCP(memory, self._anvil_device, self._anvil_device.models).handle(
                    body, self.headers
                )
                if result is None:
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    if self._anvil_usage is not None and ("error" in result or result.get("result", {}).get("isError")):
                        self._anvil_usage.capture(None, "rejected" if self._anvil_usage.dispatched is False else "error")
                    self._json(200, result, extra_headers={"Cache-Control": "no-store"})
                return
            try:
                result = memory.dispatch(body, principal=self._anvil_device)
                if self._anvil_usage is not None and result.get("queued") is True:
                    # The HTTP receipt succeeded, but no native retain was dispatched.
                    self._anvil_usage.capture(None, "rejected")
                self._json(200, result, extra_headers={"Cache-Control": "no-store"})
            except MemoryError as exc:
                self._error(exc.status, exc.code, exc.message)

        def _reset_request_correlation(self) -> None:
            """Clear per-request state on a reused HTTP/1.1 handler."""
            self._anvil_correlation = None
            self._anvil_workload_stream = None
            self._anvil_delivery_outcome = None
            self._anvil_request_started = time.monotonic()
            self._anvil_client_id = None
            self._anvil_device = None
            self._anvil_http_status = None
            self._anvil_client_budget_held = False
            self._anvil_worker = None
            self._anvil_caller = None
            self._anvil_usage = None
            self._anvil_router_permit = None
            self._anvil_router_binding = None
            self._anvil_key_permit = None
            self._anvil_redirected_from = None

        def _admit_key_store(self, *, quiet=False):
            if getattr(self, "_anvil_key_permit", None) is not None:
                return True
            try:
                self._anvil_key_permit = router_admission.acquire(
                    "maintenance", parent=getattr(self, "_anvil_router_permit", None), storage_only=True)
                return True
            except RouterAdmissionClosed:
                if not quiet:
                    self._device_error(503, "router_quiesced", "router admission is closed")
                return False

        def _finish_key_store(self):
            permit = getattr(self, "_anvil_key_permit", None)
            self._anvil_key_permit = None
            if permit is not None:
                permit.release()

        def _finish_router(self):
            permit = getattr(self, "_anvil_router_permit", None)
            binding = getattr(self, "_anvil_router_binding", None)
            self._anvil_router_permit = self._anvil_router_binding = None
            if binding is not None:
                binding.__exit__(None, None, None)
            if permit is not None:
                worker = getattr(self, "_anvil_worker", None)
                if worker is not None:
                    worker.when_finished(permit.release)
                else:
                    permit.release()

        def _admit_router(self, family, *, completion=False):
            if self._anvil_router_permit is not None:
                return True
            try:
                permit = router_admission.acquire(family, completion=completion)
                binding = permit.bind()
                binding.__enter__()
                self._anvil_router_permit, self._anvil_router_binding = permit, binding
                return True
            except RouterAdmissionClosed:
                self._device_error(503, "router_quiesced", "router admission is closed")
                return False

        def _admit_usage(self, kind, model, *, normalize=True, route_association=None, redirect_alias=None):
            family = "chat" if kind == "chat" else "audio" if kind in {"stt", "tts"} else "purpose" if kind in {"embedding", "rerank"} else kind
            if not self._admit_router(family):
                return False
            if not self._tracked_request():
                return True
            try:
                principal = self._anvil_device
                caller = principal.caller_snapshot if principal is not None else self._anvil_caller or legacy_caller()
                binding = select_webui_binding(webui_bindings, caller)
                end_user = verify_webui(self.headers, binding, collection_clock()) if binding is not None else None
                if end_user is not None:
                    forwarded_caller(caller, end_user)  # Validate bounded projection before buckets.
                if principal is not None:
                    slots = owner_check_slots if principal.owner is not None else key_store_slots
                    if not slots.acquire(timeout=_KEY_STORE_ACQUIRE_TIMEOUT_S):
                        raise KeyStoreError("admission is busy")
                    try:
                        def local_check(admitted, now):
                            if binding is not None:
                                verified = verify_webui(self.headers, binding, datetime.fromtimestamp(now, timezone.utc))
                                forwarded_caller(admitted, verified)
                        decision = api_keys.admit(principal, self.path.split("?",1)[0].rstrip("/"), model,
                                                  normalize=normalize, local_check=local_check)
                    finally:
                        slots.release()
                    if decision.retry_after:
                        self._device_error(429, "key_rate_limited", "API key request rate exceeded", decision.retry_after)
                        return False
                    caller = decision.caller_snapshot
                    # The admitted grant, not the earlier authentication, is
                    # the authority for the alias a redirect bound.
                    if redirect_alias is not None and redirect_alias not in (
                            granted.lower() for granted in caller.grant.models):
                        raise KeyStoreError("admission_policy_changed")
                if end_user is not None:
                    caller = forwarded_caller(caller, end_user)
                self._anvil_caller = caller
                if usage_store is not None:
                    scope = usage_authority() if callable(usage_authority) else None
                    self._anvil_usage = UsageInvocation(usage_store, usage_run_id, scope, caller, kind, model,
                                                       registry=workload_registry, clock=collection_clock,
                                                       gateway_request_id=(self._anvil_correlation or {}).get("gateway_request_id"),
                                                       route_association=route_association)
                return True
            except IdentityError:
                self._device_error(401, "identity_invalid", "forwarded identity invalid")
            except (KeyStoreError, ValueError, TypeError):
                self._device_error(503, "accounting_unavailable", "request accounting unavailable")
            return False

        def _generate_deltas(self, request):
            """Preserve eager rejection; close/capture on the generating thread."""
            invocation = self._anvil_usage
            if invocation is not None:
                request.raw["_anvil_usage"] = invocation
            def outcome_for(exc):
                return ("cancelled" if isinstance(exc, GeneratorExit) else
                        "timeout" if isinstance(exc, RequestDeadlineExceeded) else
                        "cancelled" if isinstance(exc, RequestControlError) else
                        "rejected" if isinstance(exc, (NoAvailableTierError, BackendClientError)) and
                        (invocation is None or invocation.dispatched is False) else "error")
            def cause_for(exc):
                # A fixed usage error code only where the raised type names the
                # cause. Context, media, tools and caller rejections stay unset.
                if isinstance(exc, NoAvailableTierError):
                    kind = getattr(exc, "kind", None)
                    return kind if kind in ("unavailable", "unknown_model") else None
                if isinstance(exc, (RequestControlError, BackendClientError)) or not isinstance(exc, Exception):
                    return None
                if is_relay_timeout(exc):
                    return "request_timeout"
                return "backend_error" if invocation is not None and invocation.dispatched is True else None
            try:
                tracked = getattr(backend, "generate_tracked", None)
                if callable(tracked):
                    stream = tracked(request, gateway_request_id=(self._anvil_correlation or {}).get("gateway_request_id"))
                    self._anvil_workload_stream = stream
                    deltas = stream.start()
                else:
                    if invocation is not None and not getattr(backend, "usage_transport_boundary", False):
                        invocation.ambiguous_dispatch()
                    deltas = backend.generate(request)
            except BaseException as exc:
                if invocation is not None:
                    invocation.capture(backend, outcome_for(exc), cause_for(exc))
                raise
            outcome = "cancelled"
            cause = None
            closed = False
            def finish():
                nonlocal closed
                if closed:
                    return
                closed = True
                try:
                    close = getattr(deltas, "close_upstream", None) or getattr(deltas, "close", None)
                    if callable(close):
                        close()
                finally:
                    if invocation is not None:
                        invocation.capture(backend, outcome, cause)
            def generate():
                nonlocal outcome, cause
                try:
                    yield from deltas
                    outcome = "success"
                except BaseException as exc:
                    outcome, cause = outcome_for(exc), cause_for(exc)
                    raise
                finally:
                    finish()
            return _ClosingIterator(generate(), finish)

        def _workload_render_error(self) -> None:
            stream = self._anvil_workload_stream
            if stream is not None and not stream.generation_failed:
                self._anvil_delivery_outcome = WorkloadOutcome.ERROR

        def _start_request_correlation(self) -> None:
            """Stamp one authenticated inference request with trusted lineage."""
            if self._anvil_correlation is None:
                self._anvil_correlation = _new_request_correlation(self.headers)
            if self._anvil_client_id:
                self._anvil_correlation["client_id"] = self._anvil_client_id

        def _correlation_headers(self) -> dict[str, str]:
            correlation = getattr(self, "_anvil_correlation", None)
            if not isinstance(correlation, dict):
                return {}
            gateway_request_id = correlation.get("gateway_request_id")
            request_id = correlation.get("request_id") or gateway_request_id
            if not gateway_request_id or not request_id:
                return {}
            return {
                "X-Anvil-Request-Id": gateway_request_id,
                "X-Request-Id": request_id,
            }

        def _log_request_context(self) -> str:
            gateway_request_id = self._correlation_headers().get(
                "X-Anvil-Request-Id", "-"
            )
            elapsed_ms = (time.monotonic() - self._anvil_request_started) * 1000
            return (
                f"gateway_request_id={gateway_request_id} "
                f"elapsed_ms={elapsed_ms:.1f} "
                f"timestamp={datetime.now(timezone.utc).isoformat()}"
            )

        def _log_inference_failure(
            self, status: int, scope: str, error: BaseException
        ) -> None:
            """Log bounded diagnostics without caller or upstream content."""
            print(
                f"[anvil] {status} {scope}: {type(error).__name__} "
                f"{self._log_request_context()}",
                file=sys.stderr,
                flush=True,
            )

        def _json(self, status: int, obj, extra_headers=None) -> None:
            payload = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            # Advertise close whenever we're closing (request asked for it, or we
            # forced it on a framing error) so the client doesn't reuse the socket.
            if self.close_connection:
                self.send_header("Connection", "close")
            for _h_name, _h_val in self._correlation_headers().items():
                self.send_header(_h_name, _h_val)
            # An admitted, redirected request says so on every JSON answer,
            # errors included; the served paths pass the same header.
            redirected_from = getattr(self, "_anvil_redirected_from", None)
            if redirected_from is not None:
                extra_headers = {**(extra_headers or {}), "X-Anvil-Redirected-From": redirected_from}
            if extra_headers:
                for _h_name, _h_val in extra_headers.items():
                    self.send_header(_h_name, _h_val)
            self.end_headers()
            if getattr(self, "command", None) != "HEAD":
                self.wfile.write(payload)

        def _text(
            self, status: int, payload: str, *, content_type: str,
            extra_headers=None,
        ) -> None:
            encoded = payload.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(encoded)))
            if self.close_connection:
                self.send_header("Connection", "close")
            for _h_name, _h_val in self._correlation_headers().items():
                self.send_header(_h_name, _h_val)
            if extra_headers:
                for _h_name, _h_val in extra_headers.items():
                    self.send_header(_h_name, _h_val)
            self.end_headers()
            self.wfile.write(encoded)

        def _authenticated(self) -> bool:
            """True if this request carries a valid token, or auth is off.

            ``auth_token`` is resolved ONCE at server start (threaded in from
            ``serve.py``) — never re-read from ``os.environ`` per request.
            Comparison is constant-time (``hmac.compare_digest``) so response
            timing can't be used to guess the token byte-by-byte. The token
            itself is never logged: on failure only a generic message is sent.
            """
            if self._anvil_device is not None:
                return True
            if auth_token is None:
                return True  # [server].auth_env unset -> auth OFF
            supplied = _extract_bearer_token(self.headers)
            if supplied is None:
                return False
            if hmac.compare_digest(
                supplied.encode("utf-8"), auth_token.encode("utf-8")
            ):
                self._anvil_client_id = "_legacy"
                self._anvil_caller = legacy_caller()
                return True
            path = self.path.split("?", 1)[0].rstrip("/")
            required = None
            if (self.command == "POST" and path in _ROUTES or
                    self.command == "GET" and path in {
                        "/v1/models", "/v1/models/capabilities", "/v1/models/capacity", REALTIME_PATH}):
                required = INFERENCE_USE
            elif self.command == "GET" and (path == "/v1/requests" or path.startswith("/v1/requests/")):
                required = WORKLOADS_READ
            if required is not None:
                decision = check_scope(authorization_policy, supplied, required)
                if decision.allowed:
                    self._anvil_client_id = decision.client_id
                    if self._tracked_request():
                        self._anvil_caller = configured_scope_caller(decision)
                    return True
            return False

        def _management_authenticated(self) -> bool:
            """Route mutations require the configured operator token, never a device grant."""
            if auth_token is None:
                return False
            supplied = _extract_bearer_token(self.headers)
            return supplied is not None and hmac.compare_digest(
                supplied.encode("utf-8"), auth_token.encode("utf-8")
            )

        def _metrics_scrape_authenticated(self) -> bool:
            """Accept only the dedicated read-only scrape token via one Bearer header."""
            if metrics_scrape_token is None:
                return False
            try:
                authorization = self.headers.get_all("Authorization") or []
                api_keys_hdr = self.headers.get_all("x-api-key") or []
            except Exception:
                return False
            if len(authorization) != 1 or api_keys_hdr:
                return False
            header = authorization[0]
            if type(header) is not str:
                return False
            scheme, separator, value = header.partition(" ")
            if not separator or scheme.strip().lower() != "bearer":
                return False
            supplied = value.strip()
            if not supplied:
                return False
            return hmac.compare_digest(
                supplied.encode("utf-8"), metrics_scrape_token.encode("utf-8")
            )

        def _serve_prometheus_metrics(self, target_backend) -> None:
            metrics_fn = getattr(target_backend, "prometheus_metrics", None)
            if metrics_fn is None:
                routing = getattr(self.server, "anvil_routing", None)
                metrics_fn = getattr(routing, "prometheus_metrics", None)
            query = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query,
                keep_blank_values=True,
            )
            if not callable(metrics_fn):
                self._error(404, "not_found", f"no route {PROMETHEUS_ENDPOINT}")
                return
            try:
                metrics = metrics_fn(query)
            except KeyError:
                self._error(
                    404, "model_not_found", "unknown configured model"
                )
                return
            except ValueError as exc:
                self._error(400, "invalid_request", str(exc))
                return
            self._text(
                200,
                metrics,
                content_type="text/plain; version=0.0.4; charset=utf-8",
                extra_headers={"Cache-Control": "no-store"},
            )

        def _operator_route(self, method: str) -> Optional[OperatorRoute]:
            path, _, _query = self.path.partition("?")
            return operator_route_map.get((method, path))

        def _operator_error(self, status: int, etype: str, message: str) -> None:
            """Reply before consuming an operator body and retire the socket."""
            self.close_connection = True
            self._json(
                status,
                {"error": {"type": etype, "message": message}},
                extra_headers={"Cache-Control": "no-store"},
            )
            self._flush_closing_response()

        def _operator_framing_is_bodyless(self) -> bool:
            transfer_encoding = self.headers.get_all("Transfer-Encoding") or []
            content_lengths = self.headers.get_all("Content-Length") or []
            return not transfer_encoding and (
                not content_lengths
                or (len(content_lengths) == 1 and content_lengths[0] == "0")
            )

        @staticmethod
        def _workload_query(query: str):
            try:
                raw = query.encode("ascii", "strict")
            except UnicodeEncodeError:
                raise _InvalidWorkloadQuery() from None
            if len(raw) > _MAX_OPERATOR_QUERY_BYTES:
                raise _InvalidWorkloadQuery()
            for index, character in enumerate(query):
                if character == "%" and _PERCENT_ESCAPE_RE.match(query, index) is None:
                    raise _InvalidWorkloadQuery()
            try:
                pairs = urllib.parse.parse_qsl(
                    query,
                    keep_blank_values=True,
                    strict_parsing=False,
                    encoding="utf-8",
                    errors="strict",
                    max_num_fields=7,
                )
            except (UnicodeDecodeError, ValueError):
                raise _InvalidWorkloadQuery() from None
            if len(pairs) > 7:
                raise _InvalidWorkloadQuery()
            normalized_pairs = []
            for key, value in pairs:
                if key == "active_only" and value not in {"true", "false"}:
                    raise _InvalidWorkloadQuery()
                if key in {"limit", "recent_seconds"} and (
                    not re.fullmatch(r"[0-9]{1,5}", value)
                ):
                    raise _InvalidWorkloadQuery()
                if key == "active_only":
                    value = value == "true"
                elif key in {"limit", "recent_seconds"}:
                    value = int(value)
                normalized_pairs.append((key, value))
            try:
                return parse_workload_query(normalized_pairs)
            except Exception:
                raise _InvalidWorkloadQuery() from None

        def _workload_payload(self, query: str) -> bytes:
            parsed = self._workload_query(query)
            if workload_host is None or workload_registry is None:
                raise _WorkloadSourceUnavailable()
            try:
                collected_at = collection_clock()
                source = workload_registry.source_result(
                    workload_host, parsed, collected_at
                )
                return node_result_to_json(NodeResult(
                    host=workload_host,
                    status=source.status,
                    collection_timestamp=collected_at,
                    sources=(source,),
                )).encode("utf-8")
            except _InvalidWorkloadQuery:
                raise
            except Exception:
                raise _WorkloadSourceUnavailable() from None

        @staticmethod
        def _usage_query(query):
            """Decode closed wire syntax; native types own semantic validation."""
            try:
                if any(c == "%" and _PERCENT_ESCAPE_RE.match(query, i) is None
                       for i, c in enumerate(query)):
                    raise ValueError()
                pairs = urllib.parse.parse_qsl(query, keep_blank_values=True, strict_parsing=True,
                                               encoding="utf-8", errors="strict", max_num_fields=9)
                data = {}
                for key, value in pairs:
                    if key in data or key not in {"view", "granularity", "from_utc", "to_utc", "filters",
                                                  "group_by", "limit", "cursor", "require_complete"}:
                        raise ValueError()
                    if key in {"filters", "group_by"}:
                        value = strict_json(value.encode("utf-8"))
                        if type(value) is not list:
                            raise ValueError()
                        if key == "filters":
                            if any(type(pair) is not list or len(pair) != 2 for pair in value):
                                raise ValueError()
                            value = tuple(tuple(pair) for pair in value)
                        else:
                            value = tuple(value)
                    elif key == "limit":
                        if re.fullmatch(r"[1-9][0-9]{0,2}", value) is None:
                            raise ValueError()
                        value = int(value)
                    elif key == "require_complete":
                        if value not in {"true", "false"}:
                            raise ValueError()
                        value = value == "true"
                    data[key] = value
                if "view" in data:
                    if data.pop("view") != "active" or set(data) - {"limit", "filters"}:
                        raise ValueError()
                    limit = data.get("limit", 50)
                    if limit > 200:
                        raise ValueError()
                    native = UsageQuery(granularity="cumulative", filters=data.get("filters", ()))
                    return "active", limit, native
                return "retained", None, UsageQuery.from_pairs(tuple(data.items()))
            except UsageError:
                raise
            except Exception:
                raise UsageError("accounting_invalid") from None

        def _usage_payload(self, query):
            view, limit, native = self._usage_query(query)
            if usage_store is None:
                raise UsageError("accounting_unavailable")
            scope = usage_authority() if callable(usage_authority) else None
            if scope is not None and type(scope) is not AuthorityScope:
                raise UsageError("accounting_unavailable")
            domain = usage_domain_id or (scope.domain_id if scope is not None else None)
            if domain is None or scope is not None and scope.domain_id != domain:
                raise UsageError("accounting_unavailable")
            if view == "retained":
                result = usage_store.query(native, domain_id=domain, authority_scope=scope)
            else:
                if workload_registry is None:
                    raise UsageError("accounting_unavailable")
                try:
                    for attempt in range(_USAGE_READ_ATTEMPTS):
                        if attempt:
                            time.sleep(_USAGE_READ_PAUSE_S)
                        try:
                            revision, entries, omitted = workload_registry.usage_snapshot()
                        except ValueError:
                            continue  # A ledger write is in progress: the ledger is not read.
                        now = collection_clock()
                        health = usage_store.health(domain)
                        result = workload_registry.active_usage_page(entries, omitted, now,
                                                                     limit=limit, filters=native.filters)
                        try:
                            stable = workload_registry.usage_snapshot()[0] == revision
                        except ValueError:
                            stable = False  # A ledger write began during the read.
                        if stable:
                            break
                    else:
                        raise ValueError()
                except UsageError:
                    raise
                except Exception:
                    raise UsageError("accounting_unavailable") from None
                result["registry_revision"] = revision
                result["accounting_health"] = health
                result["available"] = health["available"]
            return json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")

        def _usage_metrics_payload(self, query):
            if query or "?" in self.path:
                raise UsageError("accounting_invalid")
            if usage_metrics is not None:
                return usage_metrics()
            if usage_store is None or usage_domain_id is None:
                raise UsageError("accounting_unavailable")
            from .router_telemetry import collect_usage_snapshot, render_usage_prometheus
            scope = usage_authority() if callable(usage_authority) else None
            return render_usage_prometheus(collect_usage_snapshot(
                usage_store, workload_registry, collection_clock(), domain_id=usage_domain_id, authority_scope=scope))

        def _usage_error(self, error):
            # Native errors are allowlisted; arbitrary exception strings/results stay private.
            status, code = {"accounting_invalid": (400, "invalid_usage_query"),
                            "usage_cursor_invalid": (422, "usage_cursor_invalid"),
                            "usage_cursor_stale": (422, "usage_cursor_stale"),
                            "usage_query_limited": (422, "usage_query_limited"),
                            "usage_coverage_unavailable": (422, "usage_coverage_unavailable"),
                            "usage_granularity_unsupported": (422, "usage_granularity_unsupported")}.get(
                                error.code, (503, "accounting_unavailable"))
            body = {"error": {"type": code, "message": code.replace("_", " ")}}
            if status == 422:
                body["coverage"] = {"available": False, "limitations": [code],
                    "available_granularities": ["detail", "daily", "cumulative"]}
                # Only native fixed gap reasons; never arbitrary result fields or exception text.
                result = error.result
                reasons = {"coverage_projection_limit", "owner_roster_unknown", "configuration_mismatch",
                           "owner_unknown", "accounting_disabled", "segment_missing", "accounting_unresolved",
                           "accounting_failure_pending", "query_snapshot_unavailable"}
                if (type(result) is dict and type(result.get("coverage_gaps")) is list
                        and len(result["coverage_gaps"]) <= 16):
                    body["coverage"]["gap_reasons"] = sorted({gap["reason"] for gap in result["coverage_gaps"]
                        if type(gap) is dict and type(gap.get("reason")) is str and gap["reason"] in reasons})
                if type(result) is dict:
                    from .usage_store import _utc, _id, _uuid
                    try:
                        coverage = body["coverage"]
                        for name in ("requested_range", "covered_range"):
                            value = result.get(name)
                            if type(value) is dict and set(value) == {"from_utc", "to_utc"}:
                                coverage[name] = {key: _utc(at) if at is not None else None for key, at in value.items()}
                        retained = result.get("retained_scope")
                        if type(retained) is dict:
                            coverage["retained_scope"] = {name: _utc(retained[name]) if retained.get(name) is not None else None
                                for name in ("detail_floor_utc", "daily_floor_utc")}
                            coverage["retained_scope"]["available_granularities"] = ["detail", "daily", "cumulative"]
                        for name in ("snapshot_revision", "unresolved_requests", "accounting_failures"):
                            if type(result.get(name)) is int and 0 <= result[name] < 2**63:
                                coverage[name] = result[name]
                        parts = result.get("coverage_segments")
                        if type(parts) is list and len(parts) <= 4096:
                            segments = []
                            for part in parts:
                                if type(part) is not dict or set(part) != {"segment_id", "domain_id", "run_id",
                                        "configuration_revision", "enabled", "started_at", "ended_at", "closure_reason", "end_uncertain"}:
                                    raise ValueError()
                                for name in ("segment_id", "run_id"):
                                    _uuid(part[name])
                                for name in ("domain_id", "configuration_revision"):
                                    _id(part[name])
                                for name in ("started_at", "ended_at"):
                                    _utc(part[name])
                                if (type(part["enabled"]) is not bool or type(part["end_uncertain"]) is not bool
                                        or part["closure_reason"] not in {None, "mode_change", "owner_dead", "owner_stop"}):
                                    raise ValueError()
                                segments.append(dict(part))
                            coverage["coverage_segments"] = segments
                    except (ValueError, KeyError, TypeError, UsageError, IdentityError):
                        # A malformed trusted projection never exposes its raw values.
                        body["coverage"] = {"available": False, "limitations": [code],
                                            "available_granularities": ["detail", "daily", "cumulative"]}
            self.close_connection = True
            self._json(status, body, extra_headers={"Cache-Control": "no-store"})
            self._flush_closing_response()

        def _handle_operator_route(self, route: OperatorRoute) -> None:
            """Run one already-identified scoped route without body handling."""
            presented = _extract_operator_token(self.headers)
            decision = check_scope(authorization_policy, presented, route.scope)
            if not decision.allowed:
                self._operator_error(
                    403, "authorization_scope_denied", "authorization scope denied"
                )
                return
            if not self._operator_framing_is_bodyless():
                self._operator_error(
                    400, "invalid_request", "operator route must not include a body"
                )
                return
            _path, _separator, query = self.path.partition("?")
            try:
                query_bytes = query.encode("ascii", "strict")
            except UnicodeEncodeError:
                self._operator_error(400, "invalid_request", "invalid query")
                return
            if len(query_bytes) > _MAX_OPERATOR_QUERY_BYTES:
                self._operator_error(400, "invalid_request", "invalid query")
                return
            if route.path in {USAGE_ENDPOINT, USAGE_METRICS_ENDPOINT, WORKLOADS_ENDPOINT} and not self._admit_router("delivery", completion=True):
                return
            if not _OPERATOR_READ_LIMIT.acquire(blocking=False):
                self._operator_error(503, "server_busy", "operator route busy")
                return
            payload = None

            def read() -> None:
                nonlocal payload
                try:
                    produced = (
                        self._workload_payload(query)
                        if route.path == WORKLOADS_ENDPOINT
                        else self._usage_payload(query) if route.path == USAGE_ENDPOINT
                        else self._usage_metrics_payload(query) if route.path == USAGE_METRICS_ENDPOINT
                        else route.callback(query)
                    )
                except UsageError as exc:
                    if route.path in _USAGE_PATHS:
                        self._usage_error(exc)
                    else:
                        self._operator_error(500, "internal_error", "operator route failed")
                    return
                except _InvalidWorkloadQuery:
                    self._operator_error(
                        400, "invalid_workload_query", "invalid workload query"
                    )
                    return
                except _WorkloadSourceUnavailable:
                    self._operator_error(
                        503, "workload_source_unavailable",
                        "workload source unavailable",
                    )
                    return
                except Exception:  # noqa: BLE001 - callback details stay private
                    self._operator_error(500, "internal_error", "operator route failed")
                    return
                response_limit = 2 * 1024 * 1024 if route.path == USAGE_METRICS_ENDPOINT else _MAX_OPERATOR_RESPONSE_BYTES
                if type(produced) is not bytes or len(produced) > response_limit:
                    self._operator_error(500, "internal_error", "operator route failed")
                    return
                payload = produced

            # Small errors are buffered; the payload is written once the slot is
            # free, so neither reply can find this request's slot still held.
            self._respond_after_release(_OPERATOR_READ_LIMIT, read)
            if payload is None:
                return
            self.send_response(200)
            self.send_header("Content-Type", route.content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()

        def _protocol_json_error(self, status: int, code: str, message: str) -> None:
            self._json(status, {"error": {"type": code, "message": message}})

        def _protocol_body(self, *, strict=False) -> dict | None:
            """Read one strictly framed, bounded protocol JSON body."""
            te_all = self.headers.get_all("Transfer-Encoding") or []
            cl_all = self.headers.get_all("Content-Length") or []
            if te_all:
                self.close_connection = True
                self._protocol_json_error(411, "invalid_request", "send Content-Length")
                return None
            if len(cl_all) > 1:
                self.close_connection = True
                self._protocol_json_error(400, "invalid_request", "duplicate Content-Length")
                return None
            raw_length = cl_all[0] if cl_all else "0"
            if not _DIGIT_RE.fullmatch(raw_length):
                self.close_connection = True
                self._protocol_json_error(400, "invalid_request", "invalid Content-Length")
                return None
            length = int(raw_length)
            if length > _PROTOCOL_MAX_BODY_BYTES:
                self.close_connection = True
                self._protocol_json_error(413, "payload_too_large", "protocol request too large")
                self._flush_closing_response()
                return None
            raw = self.rfile.read(length) if length else b""
            try:
                if strict:
                    from ..observability.dashboard.contracts import strict_json, ObservatoryError
                    try:
                        body = strict_json(raw)
                    except ObservatoryError:
                        self._protocol_json_error(400, "invalid_request", "body must be unambiguous JSON")
                        return None
                else:
                    body = json.loads(raw or b"{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._protocol_json_error(400, "invalid_request", "body must be valid JSON")
                return None
            if not isinstance(body, dict):
                self._protocol_json_error(400, "invalid_request", "body must be a JSON object")
                return None
            return body

        def _reject_protocol_auth(self) -> None:
            """Return a uniform 401 while keeping a safe request stream aligned."""
            te_all = self.headers.get_all("Transfer-Encoding") or []
            cl_all = self.headers.get_all("Content-Length") or []
            drainable = not te_all and len(cl_all) <= 1
            length = 0
            if drainable and cl_all:
                if _DIGIT_RE.fullmatch(cl_all[0]):
                    length = int(cl_all[0])
                else:
                    drainable = False
            if drainable and 0 < length <= _PROTOCOL_MAX_BODY_BYTES:
                try:
                    self.rfile.read(length)
                except Exception:
                    self.close_connection = True
            elif not drainable or length > _PROTOCOL_MAX_BODY_BYTES:
                self.close_connection = True
            self._protocol_json_error(
                401, "authentication_error", "invalid or missing API key"
            )
            if self.close_connection:
                self._flush_closing_response()

        def _write_protocol_sse(self, frames: Iterable[bytes]) -> None:
            chunked = self.request_version == "HTTP/1.1"
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                if chunked:
                    self.send_header("Transfer-Encoding", "chunked")
                else:
                    self.close_connection = True
                    self.send_header("Connection", "close")
                self.end_headers()
                for frame in frames:
                    if chunked:
                        self.wfile.write(b"%x\r\n" % len(frame) + frame + b"\r\n")
                    else:
                        self.wfile.write(frame)
                    self.wfile.flush()
                if chunked:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
            except _ClientDisconnected:
                raise
            except Exception as exc:
                self._log_inference_failure(500, "protocol stream error after headers", exc)
                self.close_connection = True
            finally:
                close = getattr(frames, "close", None)
                if callable(close):
                    close()

        def _handle_protocol_post(self, route: str) -> None:
            if not self._authenticated():
                self._reject_protocol_auth()
                return
            body = self._protocol_body()
            if body is None:
                return
            inference = (body.get("method") == "tools/call" and (body.get("params") if isinstance(body.get("params"), dict) else {}).get("name") in {"media_workflow_run", "workflow_run"}) if route == MCP_PATH else body.get("method") in {"SendMessage", "SendStreamingMessage"}
            if inference and not self._admit_router("media"):
                return
            tool_name = (body.get("params") if isinstance(body.get("params"), dict) else {}).get("name")
            completion = body.get("method") in {"SubscribeToTask", "CancelTask"} or (
                route == MCP_PATH and body.get("method") == "tools/call"
                and tool_name in {"media_job_cancel", "media_artifact_inspect", "media_job_status"})
            if completion and not self._admit_router("delivery", completion=True):
                return
            if route == MCP_PATH:
                result = gateway.mcp_request(body)
                if result is None:
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self._json(200, result, extra_headers={"Cache-Control": "no-store"})
                return
            requested_versions = self.headers.get_all(A2A_VERSION_HEADER) or []
            if len(requested_versions) == 1:
                requested_version = requested_versions[0].strip()
            elif not requested_versions:
                requested_version = ""
            else:
                requested_version = ",".join(requested_versions)
            negotiated_version = requested_version or A2A_LEGACY_DEFAULT_VERSION
            if negotiated_version != A2A_VERSION:
                self._json(
                    200,
                    version_not_supported(body.get("id"), negotiated_version),
                    extra_headers={"Cache-Control": "no-store"},
                )
                return
            if body.get("method") in {"SendStreamingMessage", "SubscribeToTask"}:
                if "text/event-stream" not in self.headers.get("Accept", ""):
                    self._json(200, gateway.a2a_request(body))
                    return
                stream = gateway.a2a_stream(body)
                if isinstance(stream, dict):
                    self._json(200, stream)
                else:
                    self._write_protocol_sse(stream)
                return
            self._json(200, gateway.a2a_request(body))

        def _handle_asset_upload(self) -> None:
            # Every failure closes the stream: unread binary bytes cannot become another request.
            self.close_connection = True
            if not self._authenticated():
                self._protocol_json_error(401, "authentication_error", "invalid or missing API key")
                return
            if not self._admit_router("media"):
                return
            lengths = self.headers.get_all("Content-Length") or []
            types = self.headers.get_all("Content-Type") or []
            digests = self.headers.get_all("X-Content-SHA256") or []
            if (self.path != ASSET_PATH or self.headers.get_all("Transfer-Encoding")
                    or self.headers.get_all("Content-Encoding") or len(lengths) != 1
                    or not _DIGIT_RE.fullmatch(lengths[0]) or len(lengths[0]) > 10
                    or len(types) != 1 or len(digests) != 1
                    or not re.fullmatch(r"[0-9a-f]{64}", digests[0])):
                self._protocol_json_error(400, "invalid_request", "upload requires unambiguous length, media type and SHA256")
                return
            length = int(lengths[0])
            if not 0 < length <= MAX_ASSET_BYTES:
                self._protocol_json_error(413, "asset_too_large", "reference exceeds upload bytes")
                return
            if types[0] not in MEDIA_FORMATS:
                self._protocol_json_error(415, "artifact_media_type", "reference media type is unsupported")
                return
            previous_timeout = self.connection.gettimeout()
            try:
                self.connection.settimeout(30)
                result = gateway.asset_upload(self.rfile, length=length, media_type=types[0], sha256=digests[0])
            except MediaError as exc:
                self._protocol_json_error(exc.status, exc.code, exc.message)
                return
            except OSError:
                self._protocol_json_error(400, "asset_incomplete", "upload did not complete")
                return
            finally:
                self.connection.settimeout(previous_timeout)
            self._json(201, result, extra_headers={"Cache-Control": "private, no-store"})

        def _handle_protocol_get(self, route: str, *, head_only: bool = False) -> None:
            if self.headers.get_all("Transfer-Encoding") or self.headers.get_all("Content-Length"):
                self._reject_get_body_framing("protocol GET must not include a body")
                return
            query = urllib.parse.urlsplit(self.path).query
            signed = bool(route.startswith(ARTIFACT_PREFIX) and query and gateway.download_links is not None)
            if signed:
                signed_id = urllib.parse.unquote(route[len(ARTIFACT_PREFIX):])
                if not gateway.download_links.permits(signed_id, query):
                    self._protocol_json_error(401, "authentication_error", "invalid or expired download link")
                    return
            elif not self._authenticated():
                self._protocol_json_error(401, "authentication_error", "invalid or missing API key")
                return
            if route == AGENT_CARD_PATH:
                self._json(200, gateway.agent_card(), extra_headers={"Cache-Control": "no-store"})
                return
            if route in {MCP_PATH, A2A_PATH}:
                self._json(
                    405,
                    {"error": {"type": "method_not_allowed", "message": "this route only accepts POST requests"}},
                    extra_headers={"Allow": "POST"},
                )
                return
            encoded_id = route[len(ARTIFACT_PREFIX):]
            artifact_id = urllib.parse.unquote(encoded_id)
            if not artifact_id or "/" in artifact_id or "?" in artifact_id:
                self._protocol_json_error(404, "artifact_not_found", "artifact was not found")
                return
            if not self._admit_router("delivery", completion=True):
                return
            if signed:
                self._write_signed_artifact(artifact_id, head_only=head_only)
                return
            range_header = self.headers.get("Range")
            try:
                start, end = _parse_artifact_range(range_header)
                payload = gateway.artifact(artifact_id, start=start, end=end)
            except MediaError as exc:
                self._protocol_json_error(exc.status, exc.code, exc.message)
                return
            status = 206 if range_header is not None else 200
            self.send_response(status)
            self.send_header("Content-Type", payload.artifact.media_type)
            self.send_header("Content-Length", str(len(payload.data)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "private, no-store")
            if status == 206:
                self.send_header("Content-Range", f"bytes {payload.start}-{payload.end}/{payload.total}")
            self.end_headers()
            if not head_only:
                self.wfile.write(payload.data)

        def _write_signed_artifact(self, artifact_id: str, *, head_only: bool) -> None:
            ranges = self.headers.get_all("Range") or []
            try:
                if len(ranges) > 1:
                    raise MediaError("artifact_range_invalid", "ambiguous range", status=416)
                artifact, start, end, chunks = gateway.artifact_stream(
                    artifact_id, ranges[0] if ranges else None)
            except MediaError as exc:
                if getattr(exc, "status", None) == 416:
                    try:
                        metadata, *_ = gateway.artifact_stream(artifact_id, None)
                    except MediaError:
                        self._protocol_json_error(404, "artifact_not_found", "artifact was not found")
                        return
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{metadata.byte_length}")
                    self.send_header("Content-Length", "0")
                    self.send_header("Cache-Control", "private, no-store")
                    self.end_headers()
                else:
                    self._protocol_json_error(getattr(exc, "status", 403), exc.code, exc.message)
                return
            status = 206 if ranges else 200
            self.send_response(status)
            self.send_header("Content-Type", artifact.media_type)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            if ranges:
                self.send_header("Content-Range", f"bytes {start}-{end}/{artifact.byte_length}")
            self.end_headers()
            if not head_only:
                try:
                    for chunk in chunks:
                        self.wfile.write(chunk)
                except MediaError:
                    self.close_connection = True

        def _no_tier_response(self, e: NoAvailableTierError,
                              dialect: Optional[Dialect] = None) -> None:
            """Render a :class:`NoAvailableTierError` to the right HTTP status.

            An ``over_context`` error (the request exceeds its configured tier's
            context window) is a CALLER problem -> a clean **413 Payload Too
            Large**, refusing the over-sized request up front instead of
            forwarding it to a too-small tier that would 400 at the model. Every
            other dispatch failure is a server availability
            signal -> the operator-configured ``exhaustion_status`` (default 503,
            the keyless-handoff signal per ADR-0001 §Mechanism). The detailed
            message is logged server-side; the client gets a sanitised generic
            message (tier identities / remediation are internal-operator info).
            """
            if getattr(e, "kind", None) == "unknown_model":
                self._error(
                    404, "model_not_found", "unknown configured model",
                    dialect=dialect,
                )
                return
            if getattr(e, "kind", None) == "over_context":
                self._log_inference_failure(413, "over-context request", e)
                self._error(
                    413, "payload_too_large",
                    "request exceeds the context window of every available "
                    "tier; send a smaller request",
                    dialect=dialect,
                )
                return
            if getattr(e, "kind", None) == "media_limit":
                self._log_inference_failure(413, "over-media-limit request", e)
                self._error(
                    413,
                    "payload_too_large",
                    "request exceeds the configured media limits",
                    dialect=dialect,
                )
                return
            self._log_inference_failure(
                exhaustion_status, "no available tier", e
            )
            self._error(
                exhaustion_status, "service_unavailable",
                "the configured model service is unavailable",
                dialect=dialect,
            )

        def _error(self, status: int, etype: str, message: str,
                   dialect: Optional[Dialect] = None,
                   extra_headers: Optional[dict[str, str]] = None) -> None:
            # Errors raised once a dialect is known speak that dialect's native
            # error envelope; pre-routing/transport errors use a generic shape.
            if dialect is not None:
                self._json(status, dialect.render_error(status, etype, message), extra_headers=extra_headers)
            else:
                self._json(status, {"error": {"type": etype, "message": message}}, extra_headers=extra_headers)

        def _backend_client_error(
            self, error: BackendClientError, dialect: Dialect
        ) -> None:
            """Return a backend-declared, sanitized caller error."""
            self._log_inference_failure(
                error.status, "backend rejected request", error
            )
            self._error(
                error.status,
                error.etype,
                error.message,
                dialect=dialect,
            )

        def _fail_framing(self, status: int, etype: str, message: str,
                          drainable: bool, n: int,
                          dialect: Optional[Dialect] = None,
                          extra_headers: Optional[dict[str, str]] = None) -> None:
            """Respond to a pre-body framing/routing error WITHOUT desyncing a
            pooled keep-alive socket (RFC 7230 3.3.3/6.6).

            If the body length is known (``drainable``) AND within the body-size
            cap, drain it so the socket stays in sync and the connection survives
            — closing instead would, on an unread body, trigger an RST on Windows
            that truncates this very response.  If the body exceeds the cap or the
            length is undeterminable (Transfer-Encoding / unparseable
            Content-Length), we cannot safely realign, so we must close.

            When a dialect is known (request routed to a known path), the error
            envelope is rendered in that dialect's native shape.
            """
            if drainable:
                if 0 < n <= MAX_BODY_BYTES:
                    try:
                        self.rfile.read(n)
                    except Exception:
                        self.close_connection = True  # short read -> can't realign
                elif n > MAX_BODY_BYTES:
                    # Body is too large to drain safely; close instead.
                    self.close_connection = True
            else:
                self.close_connection = True
            self._error(status, etype, message, dialect=dialect, extra_headers=extra_headers)

        def _respond_after_release(self, slot, handle) -> None:
            """Run ``handle`` under an acquired ``slot``; free it before the reply leaves.

            All handler work, including any state change, stays inside the slot.
            Only the socket write waits, so a client that sends its next request
            as soon as it reads this reply never finds its own slot still held.
            """
            # ponytail: buffers the whole reply in memory; only for bounded
            # non-streaming handlers, never SSE relays.
            wire, self.wfile = self.wfile, io.BytesIO()
            try:
                handle()
            finally:
                reply, self.wfile = self.wfile.getvalue(), wire
                slot.release()
                if reply:
                    wire.write(reply)
                    if self.close_connection:
                        self._flush_closing_response()

        def _flush_closing_response(self) -> None:
            """Let a close-after-response error reach the peer before TCP RST.

            A bounded, non-blocking receive after flushing is deliberately not
            a body drain: the declared body may be arbitrarily large.  It just
            absorbs bytes already queued by the peer so Windows does not
            truncate the error response when ``close_connection`` tears down an
            unread request body.
            """
            try:
                self.wfile.flush()
                prior_timeout = self.connection.gettimeout()
                try:
                    self.connection.settimeout(0.0)
                    self.connection.recv(_CLOSE_DRAIN_CAP)
                except OSError:
                    pass
                finally:
                    self.connection.settimeout(prior_timeout)
            except Exception:
                pass

        def _reject_get_body_framing(self, message: str) -> None:
            """Reject a framed GET without resetting its error response.

            A close with unread request bytes can produce TCP RST on Windows,
            truncating the response that explains the rejection.  Drain only
            a single, strictly framed body within the bounded close-drain cap;
            for every ambiguous or larger body, flush the response and absorb
            only bytes already queued by the peer before closing.
            """
            transfer_encoding = self.headers.get_all("Transfer-Encoding") or []
            content_lengths = self.headers.get_all("Content-Length") or []
            length = 0
            safely_framed = not transfer_encoding and len(content_lengths) == 1
            if safely_framed and _DIGIT_RE.fullmatch(content_lengths[0]):
                length = int(content_lengths[0])
            else:
                safely_framed = False
            unread = not safely_framed or length > _CLOSE_DRAIN_CAP
            if safely_framed and 0 < length <= _CLOSE_DRAIN_CAP:
                try:
                    unread = len(self.rfile.read(length)) != length
                except Exception:
                    unread = True
            self.close_connection = True
            self._error(400, "invalid_request", message)
            if unread:
                self._flush_closing_response()

        def _write_sse(self, dialect: Dialect, request) -> None:
            """Stream the backend's deltas as native SSE, flushed per event.

            HTTP/1.1: chunked transfer-encoding. HTTP/1.0 (no chunked support):
            close-delimited — raw frames, then close the socket (mirrors
            ``multiplexer.relay``).
            """
            chunked = self.request_version == "HTTP/1.1"
            response_model = _response_model(request)

            # Resolve the direct backend's delta stream BEFORE committing a 200
            # so an unavailable tier can still produce a real HTTP error instead
            # of a 200 with an empty or truncated body.
            #
            # Any other exception from generate() is also surfaced as a clean 500
            # here, before the 200 is committed, so the client always sees a real
            # HTTP error status for pre-stream failures.
            try:
                deltas = self._generate_deltas(request)
            except NoAvailableTierError as e:
                # The configured exhaustion status lets the caller apply its own
                # transport retry policy.
                self._no_tier_response(e, dialect=dialect)
                return
            except BackendClientError as e:
                self._backend_client_error(e, dialect)
                return
            except Exception as e:
                self._log_inference_failure(500, "backend generate error", e)
                self._error(500, "internal_error", "internal error", dialect=dialect)
                return

            frames = None
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                for _h_name, _h_val in self._correlation_headers().items():
                    self.send_header(_h_name, _h_val)
                for _h_name, _h_val in _response_headers(request).items():
                    self.send_header(_h_name, _h_val)
                if chunked:
                    # Respect the request's Connection intent; BaseHTTPRequestHandler
                    # already populated close_connection from the request headers.
                    self.send_header(
                        "Connection",
                        "close" if self.close_connection else "keep-alive",
                    )
                    self.send_header("Transfer-Encoding", "chunked")
                else:
                    self.close_connection = True
                    self.send_header("Connection", "close")
                self.end_headers()

                # Build the dialect iterator only after headers, but keep it under
                # the same cleanup boundary as the eagerly acquired backend stream.
                _get_structured_fn = getattr(backend, "get_last_structured", None)
                frames = iter(dialect.stream(
                    request,
                    deltas,
                    get_structured=(
                        _get_structured_fn if callable(_get_structured_fn) else None
                    ),
                    response_model=response_model,
                ))
                def _write_frame(frame: bytes) -> None:
                    if chunked:
                        # One write per event (wfile is unbuffered): size + frame + CRLF.
                        self.wfile.write(b"%x\r\n" % len(frame) + frame + b"\r\n")
                    else:
                        self.wfile.write(frame)
                    self.wfile.flush()  # push each SSE event to the client immediately

                while True:
                    try:
                        frame = next(frames)
                    except StopIteration:
                        break
                    except Exception as exc:
                        # ADR-0033: an upstream failure after headers must not
                        # read as success. Send a generic terminal error and
                        # close, without exposing upstream exception text.
                        self._log_inference_failure(
                            500, "stream error after headers", exc
                        )
                        self._workload_render_error()
                        error_frame_fn = getattr(dialect, "stream_error", None)
                        self.close_connection = True
                        if callable(error_frame_fn):
                            _write_frame(error_frame_fn())
                        if chunked:
                            self.wfile.write(b"0\r\n\r\n")
                            self.wfile.flush()
                        return
                    if frame:
                        # Keep downstream writes outside the upstream exception
                        # boundary, including the terminal error frame above.
                        _write_frame(frame)
                if chunked:
                    self.wfile.write(b"0\r\n\r\n")  # chunked terminator
                    self.wfile.flush()
            finally:
                # Deterministically close the generator chain on disconnect/error
                # so backends release resources (real backends hold upstream
                # sockets); generator .close() is idempotent.
                for gen in (frames, deltas):
                    closer = getattr(gen, "close_upstream", None) or getattr(gen, "close", None)
                    if closer is not None:
                        try:
                            closer()
                        except Exception:
                            pass

        # --- purpose-model surfaces (gpu-reservations:T010) -----------------
        def _handle_purpose(self, kind: str, body: dict) -> None:
            """Handle ``POST /v1/embeddings`` / ``POST /v1/rerank``.

            Validates the wire shape (``dialects.embeddings``), then routes BY
            MODEL NAME through the injected :class:`PurposeRouter` — never
            through the chat alias path. An unknown model name is
            a clean 404 naming the configured models (T010 acceptance
            criterion: no fallthrough to chat routing). Responses and errors
            speak the OpenAI envelope, the native shape for both surfaces.
            """
            try:
                if kind == PURPOSE_EMBEDDING:
                    parse_embeddings_request(body)
                else:
                    parse_rerank_request(body)
                if not self._admit_usage(kind, body.get("model"), normalize=False):
                    return
                payload = purpose.dispatch(
                    kind,
                    body,
                    correlation=dict(
                        getattr(self, "_anvil_correlation", None) or {}
                    ),
                    **({"invocation": self._anvil_usage} if self._anvil_usage is not None else {}),
                )
            except DialectError as e:
                self._error(e.status, e.etype, e.message,
                            dialect=_OPENAI_DIALECT)
                return
            except PurposeError as e:
                message = "unknown configured model" if self._anvil_device is not None and e.status == 404 else e.message
                self._error(e.status, e.etype, message,
                            dialect=_OPENAI_DIALECT)
                return
            except Exception as e:  # unexpected fault: bounded metadata only
                self._log_inference_failure(500, f"{kind} error", e)
                self._error(500, "internal_error", "internal error",
                            dialect=_OPENAI_DIALECT)
                return
            finally:
                if self._anvil_usage is not None:
                    self._anvil_usage.capture(purpose, "success" if "payload" in locals() else "rejected" if self._anvil_usage.dispatched is False else "error")
            self._json(200, payload)

        # --- realtime WebSocket relay (ADR-0050) ---------------------------
        def _handle_realtime(self) -> None:
            """Authenticate, resolve one route, then relay the upgraded socket.

            Every refusal is answered before any ``101``. A session holds an
            ``audio`` router-admission permit for its whole life, so quiesce
            refuses new sessions and drain waits for open ones.
            """
            self.close_connection = True  # an upgraded or refused socket is never reused
            if not self._authenticated():
                self._json(401, {"error": {"type": "authentication_error",
                                           "message": "invalid or missing API key"}})
                return
            self._start_request_correlation()
            content_lengths = self.headers.get_all("Content-Length") or []
            if (
                self.headers.get_all("Transfer-Encoding")
                or len(content_lengths) > 1
                or any(value.strip() != "0" for value in content_lengths)
            ):
                self._error(400, "invalid_request", "a realtime upgrade must not carry a body")
                return
            if not is_websocket_upgrade(self.headers):
                self._error(426, "upgrade_required", "use a WebSocket upgrade for /v1/realtime")
                return
            query = urllib.parse.urlsplit(self.path).query
            selected = urllib.parse.parse_qs(query, keep_blank_values=True).get("route")
            if selected is not None and (len(selected) != 1 or not selected[0]):
                self._error(400, "invalid_request", "route must be given once")
                return
            try:
                route = realtime.resolve(selected[0] if selected else None)
            except RealtimeError as exc:
                if self._anvil_device is not None:
                    self._device_error(403, "key_access_denied", "API key does not grant this realtime route")
                    return
                self._error(exc.status, exc.code, exc.message)
                return
            if self._anvil_device is not None and not self._anvil_device.allows_model(route.id, normalize=False):
                self._device_error(403, "key_access_denied", "API key does not grant this realtime route")
                return
            if not self._admit_router("audio"):
                return
            if not realtime.acquire():
                self._error(503, "server_busy", "realtime gateway busy; try again later")
                return
            try:
                if not realtime.healthy(route):
                    self._error(503, "upstream_unavailable", "realtime upstream is not ready")
                    return
                try:
                    upstream = realtime.open_upstream(
                        route, self.headers, query,
                        request_id=(self._anvil_correlation or {}).get("gateway_request_id"))
                except RealtimeError as exc:
                    self._error(exc.status, exc.code, exc.message)
                    return
                started, sent, received = time.monotonic(), 0, 0
                try:
                    self.wfile.flush()
                    self._anvil_http_status = 101  # the key audit records the session afterwards
                    self.connection.sendall(upstream.response)
                    # Take any bytes the caller pipelined after its request out of
                    # the buffered reader once; the relay then uses the raw socket.
                    self.connection.setblocking(False)
                    try:
                        leftover = self.rfile.read1(65536) or b""
                    except OSError:
                        leftover = b""
                    sent, received = realtime.relay(self.connection, leftover, upstream)
                except OSError:
                    pass  # the caller went away; the upstream socket is closed below
                finally:
                    upstream.close()
                print(f"[anvil] event=realtime_session route={route.id} "
                      f"seconds={time.monotonic() - started:.1f} bytes_up={sent} bytes_down={received} "
                      f"{self._log_request_context()}", file=sys.stderr, flush=True)
            finally:
                realtime.release()

        # --- normalized one-shot audio gateway ----------------------------
        def _handle_audio(self, kind: str, body: dict) -> None:
            """Handle an authenticated JSON ``/v1/audio/*`` request.

            The dedicated audio seam keeps raw Dark STT/TTS protocol quirks
            out of callers and out of the generic chat/purpose pipelines.
            AudioGateway errors are sanitized: no raw audio, transcript,
            synthesis text, or upstream host reaches callers or router logs.
            """
            correlation = dict(getattr(self, "_anvil_correlation", None) or {})
            try:
                if kind == "stt":
                    payload = audio.dispatch_transcription(body, correlation=correlation,
                        **({"invocation": self._anvil_usage} if self._anvil_usage is not None else {}))
                else:
                    payload = audio.dispatch_speech(body, correlation=correlation,
                        **({"invocation": self._anvil_usage} if self._anvil_usage is not None else {}))
            except AudioGatewayError as e:
                self._error(e.status, e.etype, e.message, dialect=_OPENAI_DIALECT)
                return
            except Exception as e:  # noqa: BLE001 - never expose content/upstream details
                print(
                    f"[anvil] 500 audio gateway {kind} error: "
                    f"{type(e).__name__} gateway_request_id="
                    f"{correlation.get('gateway_request_id', '-')}",
                    file=sys.stderr, flush=True,
                )
                self._error(500, "internal_error", "internal audio gateway error",
                            dialect=_OPENAI_DIALECT)
                return
            self._json(200, payload)

        def _handle_audio_multipart(self, audio_bytes: bytes, fields: dict) -> None:
            """Handle an authenticated OpenAI ``multipart/form-data`` STT upload."""
            correlation = dict(getattr(self, "_anvil_correlation", None) or {})
            try:
                payload, response_format = audio.dispatch_transcription_multipart(
                    audio_bytes,
                    fields,
                    correlation=correlation,
                    **({"invocation": self._anvil_usage} if self._anvil_usage is not None else {}),
                )
            except AudioGatewayError as e:
                self._error(e.status, e.etype, e.message, dialect=_OPENAI_DIALECT)
                return
            except Exception as e:  # noqa: BLE001 - never expose content/upstream details
                print(
                    f"[anvil] 500 audio gateway stt multipart error: "
                    f"{type(e).__name__} gateway_request_id="
                    f"{correlation.get('gateway_request_id', '-')}",
                    file=sys.stderr, flush=True,
                )
                self._error(500, "internal_error", "internal audio gateway error",
                            dialect=_OPENAI_DIALECT)
                return
            if response_format == "text":
                self._text(200, str(payload.get("text", "")), content_type="text/plain; charset=utf-8")
                return
            self._json(200, payload)

        def _transition_member_kwargs(self, body: dict) -> dict:
            """Validate an explicit member even for previews, without probing."""
            if "member_id" not in body:
                return {}
            tier_id, member_id = body.get("tier_id"), body["member_id"]
            if type(tier_id) is not str or not tier_id or type(member_id) is not str or not member_id:
                raise ValueError("invalid transition scope")
            validate = getattr(backend, "validate_transition_target", None)
            if not callable(validate):
                raise ValueError("member transition unavailable")
            validate(tier_id, member_id)
            return {"member_id": member_id}

        def _transition_status(self, tier_id: Optional[str], **member_kwargs) -> None:
            status_fn = getattr(backend, "transition_status", None)
            if not callable(status_fn):
                self._error(503, "service_unavailable", "transition management unavailable")
                return
            try:
                self._json(200, status_fn(tier_id, **member_kwargs))
            except (KeyError, ValueError):
                self._error(400, "invalid_transition", "invalid transition request")
            except Exception:  # noqa: BLE001 - management errors are content-free
                self._error(503, "transition_failed", "transition operation failed")

        def _handle_transition(self, body: dict) -> None:
            action = body.get("action")
            tier_id = body.get("tier_id")
            if body.get("scope") == "router":
                if set(body) - {"scope", "action", "reason", "barrier_token", "timeout", "confirm", "dry_run"}:
                    self._error(400, "invalid_transition", "invalid router scope")
                    return
                if not _MANAGEMENT_MUTATION_LIMIT.acquire(blocking=False):
                    self._error(503, "server_busy", "transition mutation busy")
                    return
                try:
                    if action == "status":
                        result = router_admission.status()
                    elif action == "quiesce":
                        result = router_admission.quiesce_router(body.get("reason", "operator"), dry_run=body.get("dry_run", True), confirm=body.get("confirm", False))
                    elif action == "drain":
                        result = router_admission.drain_router(body.get("barrier_token"), body.get("timeout", 30))
                    elif action == "readmit":
                        result = router_admission.readmit_router(body.get("barrier_token"), dry_run=body.get("dry_run", True), confirm=body.get("confirm", False))
                    elif action == "consume":
                        if body.get("confirm") is not True or body.get("dry_run", True) is not False:
                            raise ValueError("confirmation_required")
                        result = router_admission.consume(body.get("barrier_token"))
                    elif action == "maintenance-preview":
                        from .maintenance import preview
                        result = preview(router_admission)
                    elif action == "maintenance-readmit":
                        if body.get('confirm') is not True or body.get('dry_run', True) is not False:
                            raise ValueError('confirmation_required')
                        from .maintenance import readmit
                        result = readmit(router_admission)
                    else:
                        raise ValueError("unsupported_action")
                    failure = None
                except ValueError:
                    failure = (400, "invalid_transition", "invalid router transition")
                except Exception:
                    failure = (503, "transition_failed", "router transition failed")
                finally:
                    # Release before responding so the client's next request finds the slot free.
                    _MANAGEMENT_MUTATION_LIMIT.release()
                if failure is None:
                    self._json(200, {"scope":"router", "action":action, "result":result})
                else:
                    self._error(*failure)
                return
            if "scope" in body and body["scope"] != "tier":
                self._error(400, "invalid_transition", "invalid transition scope")
                return
            try:
                member_kwargs = self._transition_member_kwargs(body)
            except (KeyError, ValueError):
                self._error(400, "invalid_transition", "invalid transition request")
                return
            except Exception:
                self._error(503, "transition_failed", "transition operation failed")
                return
            if action == "status":
                self._transition_status(tier_id if isinstance(tier_id, str) else None, **member_kwargs)
                return
            if not isinstance(tier_id, str) or not tier_id:
                self._error(400, "invalid_transition", "tier_id is required")
                return
            if action in ("quiesce", "readmit"):
                if body.get("confirm") is not True or body.get("dry_run", True) is not False:
                    self._json(200, {
                        "applied": False,
                        "dry_run": True,
                        "action": action,
                        "tier_id": tier_id,
                        **member_kwargs,
                    })
                    return
            if not _MANAGEMENT_MUTATION_LIMIT.acquire(blocking=False):
                self._error(503, "server_busy", "transition mutation busy")
                return
            failure = None
            try:
                if action == "quiesce":
                    fn = getattr(backend, "quiesce_tier")
                    result = fn(tier_id, str(body.get("reason") or "promotion"), **member_kwargs)
                elif action == "drain":
                    timeout_value = body.get("timeout")
                    if isinstance(timeout_value, bool) or not isinstance(timeout_value, (int, float)):
                        raise ValueError("bad timeout")
                    result = getattr(backend, "drain_tier")(tier_id, float(timeout_value), **member_kwargs)
                elif action == "readmit":
                    result = getattr(backend, "readmit_tier")(tier_id, **member_kwargs)
                else:
                    failure = (400, "invalid_transition", "unsupported transition action")
            except (AttributeError, KeyError, ValueError):
                failure = (400, "invalid_transition", "invalid transition request")
            except Exception:  # noqa: BLE001 - never expose upstream/container errors
                failure = (503, "transition_failed", "transition operation failed")
            finally:
                # Release before responding so the client's next request finds the slot free.
                _MANAGEMENT_MUTATION_LIMIT.release()
            if failure is not None:
                self._error(*failure)
                return
            self._json(200, {"applied": True, "action": action, "result": result})

        def _handle_route_update(self, route: str, body: dict) -> None:
            """Authenticated, bounded management facade for durable route state."""
            if route_manager is None:
                self._error(404, "not_found", f"no route {route}")
                return
            if not _MANAGEMENT_MUTATION_LIMIT.acquire(blocking=False):
                self._error(503, "server_busy", "route management busy")
                return
            try:
                from .route_updates import RouteUpdateError
                action = route.rsplit("/", 1)[-1]
                if action == "preview":
                    if set(body) - {"config", "mode", "drain_timeout"}:
                        raise RouteUpdateError("route_request_invalid", status=400)
                    text = body.get("config")
                    if not isinstance(text, str):
                        raise RouteUpdateError("route_request_invalid", status=400)
                    result = route_manager.preview(text.encode("utf-8"), mode=body.get("mode"),
                                                   drain_timeout=body.get("drain_timeout", 30))
                elif action == "apply":
                    if set(body) - {"preview_id", "confirm", "prepare_only"}:
                        raise RouteUpdateError("route_request_invalid", status=400)
                    result = route_manager.apply(body.get("preview_id"), confirm=body.get("confirm"),
                                                 prepare_only=body.get("prepare_only", False))
                elif action == "rollback":
                    if set(body) != {"revision"}:
                        raise RouteUpdateError("route_request_invalid", status=400)
                    result = route_manager.rollback(body.get("revision"))
                elif action == "resume":
                    if set(body) - {"transaction_id", "owner_evidence"}:
                        raise RouteUpdateError("route_request_invalid", status=400)
                    result = route_manager.resume(body.get("transaction_id"),
                                                  owner_evidence=body.get("owner_evidence"))
                elif action == "status":
                    if body:
                        raise RouteUpdateError("route_request_invalid", status=400)
                    result = route_manager.status()
                else:
                    raise RouteUpdateError("route_request_invalid", status=400)
                failure = None
            except Exception as exc:
                failure = (getattr(exc, "status", 503), getattr(exc, "code", "route_update_failed"))
            finally:
                # The state change is complete; free the slot before the client
                # can see the response and send its next request.
                _MANAGEMENT_MUTATION_LIMIT.release()
            if failure is None:
                self._json(200, result, extra_headers={"Cache-Control": "no-store"})
            else:
                self._error(failure[0], failure[1], "route update could not be completed")

        # --- routes ----------------------------------------------------------
        @router_entry
        def do_HEAD(self) -> None:
            route = self.path.split("?", 1)[0].rstrip("/")
            if gateway is None or not route.startswith(ARTIFACT_PREFIX):
                self.send_response(405)
                self.send_header("Allow", "GET")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if not _PROTOCOL_CONCURRENCY_LIMIT.acquire(blocking=False):
                self._protocol_json_error(503, "server_busy", "protocol gateway busy")
                return
            try:
                self._handle_protocol_get(route, head_only=True)
            finally:
                _PROTOCOL_CONCURRENCY_LIMIT.release()

        def _management_get(self, route: str) -> None:
            """Management GET, run under a management slot; its reply is buffered."""
            has_body_framing = bool(
                self.headers.get_all("Transfer-Encoding")
                or self.headers.get_all("Content-Length")
            )
            if has_body_framing:
                self._reject_get_body_framing(
                    "management GET must not include a body"
                )
            elif route in ROUTE_UPDATE_PATHS:
                if route_manager is None or auth_token is None:
                    self._error(404, "not_found", f"no route {route}")
                elif self._anvil_device is not None:
                    self._error(403, "key_access_denied", "device API keys cannot manage routes")
                elif not self._management_authenticated():
                    self._error(401, "authentication_error", "invalid or missing API key")
                elif route != ROUTE_UPDATE_PREFIX + "/status":
                    self._json(405, {"error": {"type": "method_not_allowed", "message": "use POST"}},
                               extra_headers={"Allow": "POST"})
                elif urllib.parse.urlparse(self.path).query:
                    self._error(400, "invalid_request", "route status accepts no query")
                else:
                    self._json(200, route_manager.status(), extra_headers={"Cache-Control": "no-store"})
            elif auth_token is None:
                self._error(404, "not_found", f"no route {route}")
            elif not self._authenticated():
                self._error(401, "authentication_error", "invalid or missing API key")
            else:
                query = urllib.parse.parse_qs(
                    urllib.parse.urlparse(self.path).query, keep_blank_values=True,
                )
                if "scope" in query:
                    if query != {"scope":["router"]}:
                        self._error(400, "invalid_transition", "invalid router scope")
                        return
                    self._handle_transition({"scope":"router", "action":"status"})
                elif "member_id" in query:
                    if len(query["member_id"]) != 1 or len(query.get("tier_id", [])) != 1:
                        self._error(400, "invalid_transition", "invalid transition request")
                        return
                    # Use the POST status path's scope validation so
                    # blank/unknown/direct-tier members cannot widen
                    # to an accidental tier-wide status operation.
                    self._handle_transition({
                        "action": "status", "tier_id": query["tier_id"][0],
                        "member_id": query["member_id"][0],
                    })
                else:
                    # Preserve legacy omission/blank handling exactly.
                    raw_tier = next((value for value in query.get("tier_id", []) if value), None)
                    self._transition_status(raw_tier)

        @router_entry
        def do_GET(self) -> None:
            if api_keys is None:
                self._reset_request_correlation()
            route = self.path.split("?", 1)[0].rstrip("/")
            operator_route = self._operator_route("GET")
            if operator_route is not None:
                self._handle_operator_route(operator_route)
                return
            if gateway is not None and (
                route in {AGENT_CARD_PATH, MCP_PATH, A2A_PATH}
                or route.startswith(ARTIFACT_PREFIX)
            ):
                if not _PROTOCOL_CONCURRENCY_LIMIT.acquire(blocking=False):
                    self.close_connection = True
                    self._protocol_json_error(503, "server_busy", "protocol gateway busy")
                    return
                try:
                    self._handle_protocol_get(route)
                finally:
                    _PROTOCOL_CONCURRENCY_LIMIT.release()
                return
            if route == TRANSITION_ENDPOINT or route in ROUTE_UPDATE_PATHS:
                if not _MANAGEMENT_LIMIT.acquire(blocking=False):
                    self._error(503, "server_busy", "management busy; try again later")
                    return
                self._respond_after_release(_MANAGEMENT_LIMIT, lambda: self._management_get(route))
                return
            if route == REALTIME_PATH and realtime:
                self._handle_realtime()
                return
            # Acquire the concurrency semaphore FIRST — before draining any body
            # bytes — so a flood of GETs with large bodies is gated here, not
            # outside the limiter (mirrors do_POST).
            if not _CONCURRENCY_LIMIT.acquire(blocking=False):
                self.close_connection = True
                self._error(503, "server_busy", "server busy; try again later")
                return
            try:
                # Drain any unexpected request body to keep the keep-alive socket
                # in sync.  GETs are conventionally bodyless; a caller that sends
                # one leaves bytes on the wire that would desync the connection for
                # the next pipelined request.  Drain up to MAX_BODY_BYTES before
                # the response; if the claimed length exceeds the cap, close after
                # the response and do a bounded post-response drain (see below) so
                # the response is not RST-truncated.
                # A GET carrying Transfer-Encoding has a body we do not decode
                # (mirrors the POST-side 411 stance): the byte count is
                # unknowable, so the keep-alive socket cannot be realigned —
                # close after the response instead of desyncing the next
                # pipelined request.
                _get_has_te = bool(self.headers.get_all("Transfer-Encoding"))
                if _get_has_te:
                    self.close_connection = True
                # TE takes precedence over Content-Length (RFC 7230 3.3.3): with
                # TE present the body is NOT CL-framed, so skip the CL drain.
                cl_get = None if _get_has_te else self.headers.get("Content-Length")
                _post_drain = False  # True when we must drain after the response
                if cl_get is not None:
                    if _DIGIT_RE.fullmatch(cl_get):
                        get_n = int(cl_get)
                        if 0 < get_n <= MAX_BODY_BYTES:
                            try:
                                self.rfile.read(get_n)
                            except Exception:
                                self.close_connection = True
                        elif get_n > MAX_BODY_BYTES:
                            # Too large to drain up-front: close after the
                            # response + bounded post-response drain so the
                            # 200/404/405 reaches the client before RST.
                            self.close_connection = True
                            _post_drain = True
                    else:
                        self.close_connection = True

                route = self.path.split("?", 1)[0].rstrip("/")
                # When a dedicated read-only scrape token file is configured,
                # GET /metrics accepts ONLY that token (strictly separate from
                # inference keys, device keys, and /v1/admin/usage/metrics).
                if route == PROMETHEUS_ENDPOINT and metrics_scrape_token is not None:
                    if not self._metrics_scrape_authenticated():
                        self._json(401, {"error": {
                            "type": "authentication_error",
                            "message": "invalid or missing scrape token",
                        }}, extra_headers={"Cache-Control": "no-store"})
                    else:
                        self._serve_prometheus_metrics(backend)
                # Every route requires auth EXCEPT GET /healthz -- container
                # healthchecks must not need a token (ADR-0004). The `/health`
                # alias is NOT exempt: only the literal `/healthz` path is.
                elif route != _HEALTHZ_PATH and not self._authenticated():
                    self._json(401, {"error": {
                        "type": "authentication_error",
                        "message": "invalid or missing API key",
                    }})
                elif route in ("/healthz", "/health"):
                    self._json(200, {
                        "status": "ok",
                        "dialects": sorted(d.name for d in _ROUTES.values()),
                        "routes": sorted(
                            list(_ROUTES)
                            + [DECISION_SUMMARY_ENDPOINT,
                               MODEL_CAPABILITIES_ENDPOINT,
                               MODEL_CAPACITY_ENDPOINT,
                               MODEL_FINGERPRINTS_ENDPOINT,
                               PROMETHEUS_ENDPOINT,
                               REQUEST_TRACE_ROUTE,
                               ROUTER_STATS_ENDPOINT,
                               ROUTER_STATUS_ENDPOINT,
                               TIER_HEALTH_ENDPOINT]
                            + (list(_PURPOSE_PATHS) if purpose is not None else [])
                            + (list(audio.paths) if audio is not None else [])
                            + ([VOICES_PATH] if audio is not None and audio.has_purpose(AUDIO_TTS) else [])
                            + ([REALTIME_PATH] if realtime else [])
                        ),
                    })
                elif route == TIER_HEALTH_ENDPOINT:
                    # Live per-tier/per-serve readiness snapshot (#292): surface
                    # the backend's already-tracked availability for EVERY
                    # configured serve. A backend without a routing snapshot
                    # (plain echo/static) has no configured serves -> {"tiers": []}.
                    health_fn = getattr(backend, "tier_health", None)
                    if health_fn is None:
                        routing = getattr(self.server, "anvil_routing", None)
                        health_fn = getattr(routing, "tier_health", None)
                    self._json(200, health_fn() if callable(health_fn) else {"tiers": []})
                elif route == MODEL_CAPACITY_ENDPOINT:
                    capacity_fn = getattr(backend, "model_capacity", None)
                    if capacity_fn is None:
                        routing = getattr(self.server, "anvil_routing", None)
                        capacity_fn = getattr(routing, "model_capacity", None)
                    query = urllib.parse.parse_qs(
                        urllib.parse.urlparse(self.path).query,
                        keep_blank_values=True,
                    )
                    if not callable(capacity_fn):
                        self._json(200, {"object": "list", "data": []})
                        return
                    try:
                        capacity = capacity_fn(query)
                    except KeyError:
                        self._error(
                            404, "model_not_found", "unknown configured model"
                        )
                        return
                    except ValueError as exc:
                        self._error(400, "invalid_request", str(exc))
                        return
                    self._json(
                        200,
                        capacity,
                        extra_headers={"Cache-Control": "no-store"},
                    )
                elif route in (
                    MODEL_CAPABILITIES_ENDPOINT,
                    MODEL_FINGERPRINTS_ENDPOINT,
                ):
                    method_name = (
                        "model_capabilities"
                        if route == MODEL_CAPABILITIES_ENDPOINT
                        else "model_fingerprints"
                    )
                    metadata_fn = getattr(backend, method_name, None)
                    if metadata_fn is None:
                        routing = getattr(self.server, "anvil_routing", None)
                        metadata_fn = getattr(routing, method_name, None)
                    query = urllib.parse.parse_qs(
                        urllib.parse.urlparse(self.path).query,
                        keep_blank_values=True,
                    )
                    if not callable(metadata_fn):
                        self._json(200, {"object": "list", "data": []})
                        return
                    catalog_device = self._catalog_device()
                    if catalog_device is not None and any(
                            not catalog_device.allows_model(alias) for alias in query.get("model", [])):
                        self._error(404, "model_not_found", "unknown configured model")
                        return
                    try:
                        metadata = metadata_fn(query)
                        if catalog_device is not None:
                            metadata = device_model_capabilities(metadata, catalog_device)
                    except KeyError:
                        self._error(
                            404, "model_not_found", "unknown configured model"
                        )
                        return
                    except ValueError as exc:
                        self._error(400, "invalid_request", str(exc))
                        return
                    self._json(
                        200,
                        metadata,
                        extra_headers={"Cache-Control": "no-store"},
                    )
                elif route == ROUTER_STATUS_ENDPOINT:
                    if urllib.parse.urlparse(self.path).query:
                        self._error(
                            400,
                            "invalid_request",
                            "router status does not accept query parameters",
                        )
                        return
                    status_fn = getattr(backend, "router_status", None)
                    if status_fn is None:
                        routing = getattr(self.server, "anvil_routing", None)
                        status_fn = getattr(routing, "router_status", None)
                    if not callable(status_fn):
                        self._error(404, "not_found", f"no route {route}")
                        return
                    status = status_fn()
                    catalog_device = self._catalog_device()
                    if catalog_device is not None:
                        try:
                            status = device_router_status(status, catalog_device)
                        except ValueError:
                            self._error(503, "metadata_unavailable", "router catalog metadata unavailable")
                            return
                    self._json(200, status, extra_headers={"Cache-Control": "no-store"})
                elif route == ROUTER_STATS_ENDPOINT:
                    stats_fn = getattr(backend, "router_stats", None)
                    if stats_fn is None:
                        routing = getattr(self.server, "anvil_routing", None)
                        stats_fn = getattr(routing, "router_stats", None)
                    query = urllib.parse.parse_qs(
                        urllib.parse.urlparse(self.path).query,
                        keep_blank_values=True,
                    )
                    if not callable(stats_fn):
                        self._error(404, "not_found", f"no route {route}")
                        return
                    try:
                        stats = stats_fn(query)
                    except KeyError:
                        self._error(
                            404, "model_not_found", "unknown configured model"
                        )
                        return
                    except ValueError as exc:
                        self._error(400, "invalid_request", str(exc))
                        return
                    self._json(
                        200,
                        stats,
                        extra_headers={"Cache-Control": "no-store"},
                    )
                elif route == "/v1/requests":
                    try:
                        raw_query = urllib.parse.urlparse(self.path).query
                        if len(raw_query) > 1024:
                            raise ValueError("invalid query")
                        pairs = urllib.parse.parse_qsl(raw_query, keep_blank_values=True, max_num_fields=4)
                        query = dict(pairs)
                        if (len(query) != len(pairs) or set(query) - {"session_id", "history", "active", "limit"}
                                or query.get("history", "0") not in {"0", "1"}
                                or query.get("active", "0") not in {"0", "1"}
                                or query.get("history") == query.get("active") == "1"):
                            raise ValueError("invalid query")
                        session = query.get("session_id")
                        if session is not None and (not session or safe_correlation(session) != session):
                            raise ValueError("invalid session identifier")
                        limit = int(query.get("limit", "50"))
                        if not 1 <= limit <= (200 if query.get("active") == "1" else 50):
                            raise ValueError("invalid limit")
                        if query.get("active") == "1":
                            if workload_registry is None:
                                self._error(503, "workload_source_unavailable", "active requests unavailable")
                                return
                            payload = workload_registry.active_requests(session_id=session, limit=limit)
                        else:
                            history_fn = getattr(backend, "request_history", None)
                            if history_fn is None:
                                routing = getattr(self.server, "anvil_routing", None)
                                history_fn = getattr(routing, "request_history", None)
                            if not callable(history_fn):
                                self._error(503, "history_unavailable", "request history unavailable")
                                return
                            payload = history_fn(session, limit)
                            if not payload.get("available"):
                                self._error(503, "history_unavailable", "request history unavailable")
                                return
                    except (ValueError, TypeError):
                        self._error(400, "invalid_request", "invalid request query")
                        return
                    self._json(200, payload, extra_headers={"Cache-Control": "no-store"})
                elif route.startswith(REQUEST_TRACE_PREFIX):
                    request_id = urllib.parse.unquote(
                        route[len(REQUEST_TRACE_PREFIX):]
                    )
                    trace_fn = getattr(backend, "request_trace", None)
                    if trace_fn is None:
                        routing = getattr(self.server, "anvil_routing", None)
                        trace_fn = getattr(routing, "request_trace", None)
                    if (
                        not request_id
                        or "/" in request_id
                        or urllib.parse.urlparse(self.path).query
                        or not callable(trace_fn)
                    ):
                        self._error(404, "not_found", "request record not found")
                        return
                    try:
                        trace = trace_fn(request_id)
                    except OSError:
                        self._error(503, "history_unavailable", "request history unavailable")
                        return
                    except KeyError:
                        self._error(404, "not_found", "request record not found")
                        return
                    self._json(
                        200,
                        trace,
                        extra_headers={"Cache-Control": "no-store"},
                    )
                elif route == PROMETHEUS_ENDPOINT:
                    self._serve_prometheus_metrics(backend)
                elif route == "/v1/models":
                    discovery_fn = getattr(backend, "model_discovery", None)
                    if discovery_fn is None:
                        routing = getattr(self.server, "anvil_routing", None)
                        discovery_fn = getattr(routing, "model_discovery", None)
                    payload = discovery_fn() if callable(discovery_fn) else models_payload(model_routes)
                    catalog_device = self._catalog_device()
                    if catalog_device is not None:
                        payload = {**payload, "data": [entry for entry in payload["data"]
                            if catalog_device.allows_model(entry["id"])]}
                    self._json(200, payload, extra_headers={"Cache-Control": "no-store"})
                elif route == VOICES_PATH and audio is not None and audio.has_purpose(AUDIO_TTS):
                    query = urllib.parse.parse_qs(
                        urllib.parse.urlparse(self.path).query,
                        keep_blank_values=True,
                    )
                    route_values = query.get("route")
                    if route_values is not None and (len(route_values) != 1 or not route_values[0]):
                        self._error(400, "invalid_request_error", "route query parameter must be a single non-empty string", dialect=_OPENAI_DIALECT)
                        return
                    selector = {"route": route_values[0]} if route_values else {"purpose": AUDIO_TTS}
                    target_route = audio.route_id(AUDIO_TTS, selector)
                    if not self._device_model_allowed(target_route, normalize=False):
                        return
                    if not audio.acquire():
                        self._error(503, "server_busy", "audio gateway busy; try again later", dialect=_OPENAI_DIALECT)
                        return
                    try:
                        if not self._admit_router("audio"):
                            return
                        self._start_request_correlation()
                        correlation = dict(getattr(self, "_anvil_correlation", None) or {})
                        payload = audio.dispatch_voices(selector, correlation=correlation)
                        self._json(200, payload, extra_headers={"Cache-Control": "no-store"})
                    except AudioGatewayError as exc:
                        self._error(exc.status, exc.etype, exc.message, dialect=_OPENAI_DIALECT)
                    except Exception as exc:  # noqa: BLE001
                        print(
                            f"[anvil] 500 audio gateway voices error: "
                            f"{type(exc).__name__} gateway_request_id="
                            f"{(getattr(self, '_anvil_correlation', None) or {}).get('gateway_request_id', '-')}",
                            file=sys.stderr, flush=True,
                        )
                        self._error(500, "internal_error", "internal audio gateway error", dialect=_OPENAI_DIALECT)
                    finally:
                        audio.release()
                elif route == DECISION_SUMMARY_ENDPOINT:
                    query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    raw_limit = (query.get("limit") or ["20"])[0]
                    try:
                        limit = int(raw_limit)
                    except (TypeError, ValueError):
                        self._error(400, "invalid_request", "limit must be an integer")
                        return
                    if limit < 1 or limit > 500:
                        self._error(400, "invalid_request", "limit must be between 1 and 500")
                        return
                    decision_log = getattr(backend, "_decision_log", None)
                    if decision_log is None:
                        routing = getattr(self.server, "anvil_routing", None)
                        decision_log = getattr(routing, "_decision_log", None)
                    if decision_log is None:
                        summary = summarize_decisions([], limit=limit)
                    elif hasattr(decision_log, "summary"):
                        summary = decision_log.summary(limit=limit)
                    else:
                        summary = summarize_decisions(getattr(decision_log, "records", ()), limit=limit)
                    self._json(200, summary)
                elif route in _ROUTES or (memory is not None and route in _MEMORY_PATHS) or (
                    purpose is not None and route in _PURPOSE_PATHS
                ) or (audio is not None and route in audio.paths):
                    # Known POST-only route requested with GET → 405 Method Not
                    # Allowed with Allow: POST (RFC 7231 §6.5.5).  Use the
                    # dialect's native error envelope when one is bound to the
                    # path (a purpose path speaks OpenAI).
                    _dial405: Optional[Dialect] = _ROUTES.get(route)
                    if _dial405 is None and route in _PURPOSE_PATHS:
                        _dial405 = _OPENAI_DIALECT
                    if _dial405 is None and audio is not None and route in audio.paths:
                        _dial405 = _OPENAI_DIALECT
                    _msg405 = "this route only accepts POST requests"
                    self._json(
                        405,
                        (_dial405.render_error(405, "method_not_allowed", _msg405)
                         if _dial405 is not None
                         else {"error": {"type": "method_not_allowed",
                                         "message": _msg405}}),
                        extra_headers={"Allow": "POST"},
                    )
                else:
                    self._error(404, "not_found", f"no route {self.path}")

                # Post-response bounded drain for oversized GET bodies: flush the
                # response then take whatever body bytes are already in the OS
                # receive buffer (non-blocking, no waiting for more data) so TCP
                # can deliver the response before the RST from close_connection.
                # Mirrors the 413 drain in _post_inner — same RST-race mitigation.
                if _post_drain:
                    try:
                        self.wfile.flush()
                        _t = self.connection.gettimeout()
                        try:
                            self.connection.settimeout(0.0)
                            self.connection.recv(_CLOSE_DRAIN_CAP)
                        except OSError:
                            pass
                        finally:
                            self.connection.settimeout(_t)
                    except Exception:
                        pass
            finally:
                _CONCURRENCY_LIMIT.release()

        def _connect_keys(self):
            self.close_connection = True
            if not self._admit_key_store():
                return
            if not connect_slots.acquire(blocking=False):
                self._device_error(503, "server_busy", "key management busy")
                return
            self._respond_after_release(connect_slots, self._connect_keys_inner)

        def _connect_keys_inner(self):
            """Connect key operation, run under a Connect slot; its reply is buffered."""
            from ..observability.dashboard.contracts import ObservatoryError
            try:
                with self._anvil_key_permit.bind():
                    assertion = connect_verifier.verify(self.headers, method="POST", target=self.path, consume_replay=True)
            except ObservatoryError:
                self._device_error(401, "authentication_error", "invalid Connect assertion")
                return
            self.connection.settimeout(5)
            body = self._protocol_body(strict=True)
            if body is None:
                return
            from .connect_keys import Denied
            import sqlite3
            try:
                binding = assertion.binding
                with self._anvil_key_permit.bind():
                    result = connect_keys.dispatch({"principal": binding.subject,
                        "generation": str(binding.policy_generation), "epoch": binding.epoch,
                        "administrator": binding.role == "admin", "operation": body})
            except Denied:
                self._device_error(403, "access_denied", "access changed or operation not allowed")
                return
            except (sqlite3.Error, KeyStoreError):
                self._device_error(503, "key_store_unavailable", "key management unavailable")
                return
            except (ValueError, TypeError):
                self._device_error(400, "invalid_request", "key operation could not be completed")
                return
            self._json(200, result, extra_headers={"Cache-Control": "no-store"})

        def _connect_memory(self):
            self.close_connection = True
            if not self._admit_key_store():
                return
            if not connect_slots.acquire(blocking=False):
                self._device_error(503, "server_busy", "review unavailable")
                return
            self._respond_after_release(connect_slots, self._connect_memory_inner)

        def _connect_memory_inner(self):
            from ..observability.dashboard.contracts import ObservatoryError
            from .memory_review import MemoryReviewError, dispatch

            try:
                with self._anvil_key_permit.bind():
                    assertion = connect_verifier.verify(self.headers, method="POST", target=self.path, consume_replay=False)
                if assertion.role != "member" or assertion.binding.role != "member":
                    raise ObservatoryError("denied", "invalid Connect assertion", 401)
            except ObservatoryError:
                self._device_error(401, "authentication_error", "invalid Connect assertion")
                return
            lengths = self.headers.get_all("Content-Length") or []
            types = self.headers.get_all("Content-Type") or []
            if (self.headers.get_all("Transfer-Encoding") or self.headers.get_all("Content-Encoding")
                    or len(lengths) != 1 or len(lengths[0]) > 10 or not _DIGIT_RE.fullmatch(lengths[0])
                    or len(types) != 1 or types[0].lower() != "application/json"):
                self._device_error(400, "invalid_request", "invalid review request")
                return
            length = int(lengths[0])
            if length > 128 * 1024:
                self._device_error(413, "payload_too_large", "review request too large")
                return
            # Consume the signed nonce only after framing is valid, but before
            # waiting for the body. Replays cannot occupy a body-read slot.
            try:
                with self._anvil_key_permit.bind():
                    consumed = connect_verifier.verify(self.headers, method="POST", target=self.path, consume_replay=True)
            except ObservatoryError:
                self._device_error(401, "authentication_error", "invalid Connect assertion")
                return

            class ConsumedAssertion:
                def verify(_self, headers, *, method, target, consume_replay):
                    if (headers is not self.headers or method != "POST" or target != self.path
                            or consume_replay is not True):
                        raise ValueError
                    return consumed

            self.connection.settimeout(5)
            try:
                body = self.rfile.read(length)
                if len(body) != length:
                    raise ValueError
                with self._anvil_key_permit.bind():
                    result = dispatch(ConsumedAssertion(), self.headers, self.path, body, memory_review_service)
                if type(result) is not dict:
                    raise ValueError
                # Ensure serialization cannot fail after beginning the response.
                if len(json.dumps(result, allow_nan=False).encode("utf-8")) > 192 * 1024:
                    raise ValueError
            except (MemoryReviewError, ValueError, TypeError, OSError):
                self._device_error(503, "service_unavailable", "personal review unavailable")
                return
            self._json(200, result, extra_headers={"Cache-Control": "no-store"})

        @router_entry
        def do_POST(self) -> None:
            if self.path == "/v1/connect/keys" and connect_keys is not None:
                self._connect_keys()
                return
            if memory_review_service is not None and self.path.split("?", 1)[0].rstrip("/") == "/v1/connect/memory":
                self._connect_memory()
                return
            if api_keys is None:
                self._reset_request_correlation()
            route = self.path.split("?", 1)[0].rstrip("/")
            operator_route = self._operator_route("POST")
            if operator_route is not None:
                self._handle_operator_route(operator_route)
                return
            if gateway is not None and route == ASSET_PATH:
                if not _ASSET_CONCURRENCY_LIMIT.acquire(blocking=False):
                    self.close_connection = True
                    self._protocol_json_error(503, "server_busy", "reference intake busy")
                    return
                self._respond_after_release(_ASSET_CONCURRENCY_LIMIT, self._handle_asset_upload)
                return
            if gateway is not None and route in {MCP_PATH, A2A_PATH}:
                if not _PROTOCOL_CONCURRENCY_LIMIT.acquire(blocking=False):
                    self.close_connection = True
                    self._protocol_json_error(503, "server_busy", "protocol gateway busy")
                    return
                try:
                    self._handle_protocol_post(route)
                finally:
                    _PROTOCOL_CONCURRENCY_LIMIT.release()
                return
            if route == TRANSITION_ENDPOINT or route in ROUTE_UPDATE_PATHS:
                if not _MANAGEMENT_LIMIT.acquire(blocking=False):
                    self._error(503, "server_busy", "management busy; try again later")
                    return
                self._respond_after_release(_MANAGEMENT_LIMIT, self._post_inner)
                return
            # Acquire the concurrency semaphore before doing any work.  The
            # request line and headers are already parsed by handle_one_request,
            # so we can send a proper 503 if the server is saturated.
            if not _CONCURRENCY_LIMIT.acquire(blocking=False):
                self.close_connection = True
                # self.path is already known here; resolve the dialect so the
                # 503 envelope speaks the caller's native wire format (Anthropic
                # vs OpenAI) rather than always the generic shape.
                _busy_dialect: Optional[Dialect] = _ROUTES.get(
                    self.path.split("?", 1)[0].rstrip("/")
                )
                self._error(503, "server_busy", "server busy; try again later",
                            dialect=_busy_dialect)
                return
            try:
                self._post_inner()
                if self._anvil_workload_stream is not None:
                    # Commit only after buffered bytes and the last SSE trailer
                    # have actually crossed the handler's final flush boundary.
                    self.wfile.flush()
            except (OSError, ConnectionError):
                self._anvil_delivery_outcome = WorkloadOutcome.DISCONNECTED
                raise
            except BaseException:
                # Preserve a typed generation cancellation/timeout proposal;
                # only response rendering failures introduce a new error.
                self._workload_render_error()
                raise
            finally:
                try:
                    stream = self._anvil_workload_stream
                    invocation = self._anvil_usage
                    delivery = self._anvil_delivery_outcome
                    status = self._anvil_http_status
                    def finish_delivery():
                        try:
                            if invocation is not None:
                                if invocation.generation is None:
                                    invocation.capture(None, "success" if status is not None and status < 400 else "rejected" if invocation.dispatched is False else "error", skip_observation=True)
                                invocation.finish(delivery.value if delivery is not None else "success" if status is not None and status < 400 else "error")
                            if stream is not None:
                                stream.finish_delivery(delivery)
                        finally:
                            # Transport capacity is released after delivery.
                            # A committed unresolved accounting start is the
                            # durable drain barrier and survives a failed
                            # terminal write or lost response.
                            getattr(backend, "finish_route_request", lambda _request: None)(
                                getattr(self, "_anvil_request", None)
                            )
                    worker = self._anvil_worker
                    if worker is not None:
                        worker.when_finished(finish_delivery)
                    else:
                        finish_delivery()
                finally:
                    worker = self._anvil_worker
                    if self._anvil_client_budget_held:
                        self._anvil_client_budget_held = False
                        client_id = self._anvil_client_id
                        if worker is not None:
                            worker.when_finished(lambda: client_admission.release(client_id))
                        else:
                            client_admission.release(client_id)
                    if worker is not None:
                        worker.when_finished(_CONCURRENCY_LIMIT.release)
                    else:
                        _CONCURRENCY_LIMIT.release()

        @router_entry
        def do_DELETE(self) -> None:
            if api_keys is None:
                self._reset_request_correlation()
            route = self.path.split("?", 1)[0].rstrip("/")
            if memory is None or route not in _MEMORY_PATHS:
                self._error(404, "not_found", f"no route {route}")
                return
            if not self._authenticated():
                self._error(401, "authentication_error", "invalid or missing API key")
                return
            self._json(405, {"error": {"type": "method_not_allowed", "message": "this route only accepts POST requests"}},
                       extra_headers={"Allow": "POST"})

        def _post_inner(self) -> None:
            """Core POST dispatch, called under the concurrency semaphore."""
            # Normalize exactly like do_GET (query split + trailing-slash strip)
            # so POST /v1/messages/ routes the same as POST /v1/messages instead
            # of 404ing on the slash.
            path = self.path.split("?", 1)[0].rstrip("/")
            is_transition = path == TRANSITION_ENDPOINT
            is_route_update = path in ROUTE_UPDATE_PATHS
            is_memory = memory is not None and path in _MEMORY_PATHS

            # --- Strict framing: gather and validate headers -----------------
            #
            # Transfer-Encoding: we don't decode chunked bodies.  Reject ANY
            # request carrying a TE header, including obfuscated/duplicate ones
            # (get_all to catch request-smuggling vectors).
            te_all = self.headers.get_all("Transfer-Encoding") or []
            has_te = bool(te_all)

            # Content-Length: strict parse.
            # * Duplicate CL headers: reject (request smuggling, RFC 7230 3.3.2).
            # * Non-ASCII-digit CL (underscores, sign, whitespace, Unicode):
            #   reject.  Python's int() is too permissive here.
            cl_all = self.headers.get_all("Content-Length") or []
            dup_cl = len(cl_all) > 1
            # Use the single raw CL string (or None if absent / duplicated).
            cl_raw = cl_all[0] if len(cl_all) == 1 else None

            n = 0
            cl_invalid = False
            if not has_te and not dup_cl and cl_raw is not None:
                if _DIGIT_RE.fullmatch(cl_raw):
                    n = int(cl_raw)
                    # Non-negative guaranteed by the ^[0-9]+$ match.
                else:
                    cl_invalid = True

            # drainable: the body byte count is known, valid, and we can
            # safely read exactly n bytes to realign the keep-alive stream.
            # (Even drainable bodies are capped at MAX_BODY_BYTES inside
            # _fail_framing to bound the drain work.)
            drainable = not has_te and not dup_cl and not cl_invalid

            # --- Auth check (ADR-0004 / T001) ---------------------------------
            #
            # Every POST route requires auth (there is no POST /healthz route
            # at all -- the only unauthenticated route is GET /healthz, handled
            # in do_GET). Checked BEFORE the route/dialect lookup below so an
            # unauthenticated caller gets a uniform 401 regardless of whether
            # the path exists (no route-enumeration oracle). Drains the body
            # via the same drainable/n framing state just computed, exactly
            # like the other pre-body rejections below, so a pooled keep-alive
            # socket stays in sync.
            if is_route_update and self._anvil_device is not None:
                self._fail_framing(403, "key_access_denied", "device API keys cannot manage routes", drainable, n)
                return
            if not (self._management_authenticated() if is_route_update else self._authenticated()):
                self._fail_framing(
                    401, "authentication_error", "invalid or missing API key",
                    drainable, n,
                )
                return
            if (is_transition or is_route_update) and auth_token is None:
                self._fail_framing(404, "not_found", f"no route {path}", drainable, n)
                return

            # --- Route check (establishes dialect for dialect-aware errors) --
            # Purpose-model surfaces (T010): active only when a PurposeRouter
            # was injected — otherwise these paths fall through to the 404
            # below, exactly the pre-T010 behaviour. Errors (including the
            # framing rejections shared below) speak the OpenAI envelope, the
            # native error shape for /v1/embeddings and /v1/rerank.
            purpose_kind: Optional[str] = (
                _PURPOSE_PATHS.get(path) if purpose is not None else None
            )
            audio_kind: Optional[str] = audio_purpose_for_path(path)
            if audio_kind is not None and (audio is None or not audio.has_purpose(audio_kind)):
                audio_kind = None

            dialect: Optional[Dialect] = _ROUTES.get(path)
            if dialect is None and purpose_kind is not None:
                dialect = _OPENAI_DIALECT
            if dialect is None and audio_kind is not None:
                dialect = _OPENAI_DIALECT
            if path == VOICES_PATH and audio is not None and audio.has_purpose(AUDIO_TTS):
                self._fail_framing(405, "method_not_allowed", "this route only accepts GET requests",
                                   drainable, n, dialect=_OPENAI_DIALECT,
                                   extra_headers={"Allow": "GET"})
                return
            if (
                dialect is None and not is_transition and not is_route_update and not is_memory
            ):
                # Unknown route — drain body if well-framed to keep the
                # keep-alive socket in sync, then 404.
                self._fail_framing(404, "not_found", f"no route {path}",
                                   drainable, n)
                return

            if not is_transition and not is_route_update:
                self._start_request_correlation()

            # Audio requests carry a base64 blob, so cap the *encoded* body
            # before rfile.read() or json.loads() materializes it.  The small
            # audio-only pool protects the upstream hop, but is intentionally
            # acquired only after a complete JSON request is parsed: a client
            # that drips an otherwise legal body must not pin scarce TTS/STT
            # capacity while it is still being read.
            if audio_kind is not None:
                if has_te:
                    self._fail_framing(
                        411, "invalid_request",
                        "chunked request bodies are unsupported; send Content-Length",
                        drainable=False, n=0, dialect=dialect,
                    )
                    return
                if dup_cl:
                    self._fail_framing(
                        400, "invalid_request", "duplicate Content-Length headers",
                        drainable=False, n=0, dialect=dialect,
                    )
                    return
                if cl_invalid:
                    self._fail_framing(
                        400, "invalid_request", f"invalid Content-Length: {cl_all[0]!r}",
                        drainable=False, n=0, dialect=dialect,
                    )
                    return
                if n > min(MAX_BODY_BYTES, audio.max_request_body_bytes):
                    self._fail_framing(
                        413, "payload_too_large", "audio request body too large",
                        drainable=False, n=0, dialect=dialect,
                    )
                    self._flush_closing_response()
                    return
                raw = self.rfile.read(n) if n else b""
                if len(raw) != n:
                    self.close_connection = True
                    self._error(400, "invalid_request", "incomplete request body", dialect=dialect)
                    return
                raw_content_type = self.headers.get("Content-Type") or ""
                media_type = raw_content_type.split(";", 1)[0].strip().lower()
                if audio_kind == AUDIO_STT and media_type == "multipart/form-data":
                    try:
                        audio_bytes, fields = parse_stt_multipart(
                            raw, raw_content_type, audio.max_input_bytes
                        )
                    except AudioGatewayError as e:
                        self._error(e.status, e.etype, e.message, dialect=dialect)
                        return
                    if fields.get("purpose") and fields["purpose"] != AUDIO_STT:
                        self._error(
                            400,
                            "invalid_request_error",
                            f"purpose must be {AUDIO_STT!r}",
                            dialect=dialect,
                        )
                        return
                    selector = (
                        {"route": fields["route"]}
                        if fields.get("route")
                        else {"purpose": AUDIO_STT}
                    )
                    route_id = audio.route_id(audio_kind, selector)
                    if not self._device_model_allowed(route_id, normalize=False):
                        return
                    if not audio.acquire():
                        self._error(503, "server_busy", "audio gateway busy; try again later",
                                    dialect=dialect)
                        return
                    try:
                        if not self._admit_usage(audio_kind, route_id, normalize=False):
                            return
                        self._handle_audio_multipart(audio_bytes, fields)
                    finally:
                        audio.release()
                    return
                try:
                    body = json.loads(raw or b"{}")
                except Exception as e:
                    self._error(400, "invalid_request", f"bad JSON body: {e}",
                                dialect=dialect)
                    return
                if not isinstance(body, dict):
                    self._error(400, "invalid_request", "body must be a JSON object",
                                dialect=dialect)
                    return
                # A device key's audio model grant is the selected route id. An unresolvable
                # route (None) is refused for device keys too, so 403-versus-404 never reveals
                # which route ids exist; the operator token still gets the gateway's own error.
                route_id = audio.route_id(audio_kind, body)
                if not self._device_model_allowed(route_id, normalize=False):
                    return
                if not audio.acquire():
                    self._error(503, "server_busy", "audio gateway busy; try again later",
                                dialect=dialect)
                    return
                try:
                    if not self._admit_usage(audio_kind, route_id, normalize=False):
                        return
                    self._handle_audio(audio_kind, body)
                finally:
                    audio.release()
                return

            if is_memory:
                if has_te:
                    self._fail_framing(411, "invalid_request", "chunked request bodies are unsupported; send Content-Length",
                                       drainable=False, n=0)
                    return
                if dup_cl:
                    self._fail_framing(400, "invalid_request", "duplicate Content-Length headers",
                                       drainable=False, n=0)
                    return
                if cl_invalid:
                    self._fail_framing(400, "invalid_request", "invalid Content-Length",
                                       drainable=False, n=0)
                    return
                if n > _MEMORY_MAX_BODY_BYTES:
                    self._fail_framing(413, "payload_too_large", "memory request body too large",
                                       drainable=False, n=0)
                    self._flush_closing_response()
                    return
                raw = self.rfile.read(n) if n else b""
                if len(raw) != n:
                    self.close_connection = True
                    self._error(400, "invalid_request", "incomplete request body")
                    return
                try:
                    body = json.loads(raw or b"{}")
                except Exception:
                    self._error(400, "invalid_request", "body must be valid JSON")
                    return
                if not isinstance(body, dict):
                    self._error(400, "invalid_request", "body must be a JSON object")
                    return
                if not self._admit_usage("memory", body.get("alias")):
                    return
                self._handle_memory(path, body)
                return

            # --- Reject any Transfer-Encoding header (411) -------------------
            if has_te:
                self._fail_framing(
                    411, "invalid_request",
                    "chunked request bodies are unsupported; send Content-Length",
                    drainable=False, n=0, dialect=dialect,
                )
                return

            # --- Reject duplicate Content-Length headers (400) ---------------
            if dup_cl:
                self._fail_framing(
                    400, "invalid_request",
                    "duplicate Content-Length headers",
                    drainable=False, n=0, dialect=dialect,
                )
                return

            # --- Reject non-digit / malformed Content-Length (400) -----------
            if cl_invalid:
                self._fail_framing(
                    400, "invalid_request",
                    f"invalid Content-Length: {cl_all[0]!r}",
                    drainable=False, n=0, dialect=dialect,
                )
                return

            # --- Body size cap: reject before reading (413) ------------------
            if n > MAX_BODY_BYTES:
                self._fail_framing(
                    413, "payload_too_large",
                    "request body too large",
                    drainable=False, n=0, dialect=dialect,
                )
                self._flush_closing_response()
                return

            if path in _ROUTES and server_config is not None:
                if not client_admission.acquire(self._anvil_client_id):
                    self.close_connection = True  # refused body has not been consumed
                    self._json(429, dialect.render_error(429, "client_concurrency_exhausted",
                        "client concurrency budget exhausted"), extra_headers={"Retry-After": "1"})
                    return
                self._anvil_client_budget_held = True

            raw = self.rfile.read(n) if n else b""  # body drained from here on
            if len(raw) != n:
                self.close_connection = True
                self._error(400, "invalid_request", "incomplete request body", dialect=dialect)
                return
            try:
                body = strict_json(raw or b"{}") if is_route_update else json.loads(raw or b"{}")
            except Exception as e:
                self._error(400, "invalid_request", "bad management JSON body" if is_route_update else f"bad JSON body: {e}",
                            dialect=dialect)
                return
            if not isinstance(body, dict):
                self._error(400, "invalid_request", "body must be a JSON object",
                            dialect=dialect)
                return

            if is_transition:
                self._handle_transition(body)
                return
            if is_route_update:
                self._handle_route_update(path, body)
                return

            # /v1/embeddings + /v1/rerank (T010): routed by MODEL NAME through
            # the PurposeRouter — never parsed as a chat dialect and never
            # dispatched to backend.generate() (no fallthrough to chat).
            if purpose_kind is not None:
                if not self._device_model_allowed(body.get("model"), normalize=False):
                    return
                self._handle_purpose(purpose_kind, body)
                return

            try:
                request = dialect.parse_request(body)
            except DialectError as e:  # dialect-specific rejection (e.g. max_tokens)
                self._error(e.status, e.etype, e.message, dialect=dialect)
                return
            except Exception as e:  # other malformed but JSON-parseable body
                self._error(400, "invalid_request", f"bad request: {e}",
                            dialect=dialect)
                return

            if not self._device_model_allowed(request.model):
                return

            bind_route = getattr(backend, "bind_route_request", None)
            route_binding = None
            if callable(bind_route):
                try:
                    # A configured unavailable redirect may bind another alias,
                    # but only one this same credential is already granted. A
                    # non-device credential is not model-scoped and reaches
                    # every configured alias today.
                    device = self._anvil_device
                    route_binding = bind_route(
                        request,
                        redirect_allowed=lambda alias: device is None or device.allows_model(alias),
                    )
                except NoAvailableTierError as exc:
                    if getattr(exc, "kind", None) == "unknown_model":
                        self._error(404, "model_not_found", "unknown model", dialect=dialect)
                    else:
                        self._error(exhaustion_status, "model_unavailable", "selected model is unavailable", dialect=dialect)
                    return
            if route_binding is not None:
                request.raw["_anvil_route_delivery_owned"] = True
            self._anvil_request = request
            redirected = _redirect_binding(request)
            if not self._admit_usage("chat", request.model,
                                     route_association=(route_binding.route_association if route_binding is not None else None),
                                     redirect_alias=(redirected.alias if redirected is not None else None)):
                getattr(backend, "finish_route_request", lambda _request: None)(request)
                return
            self._anvil_redirected_from = _response_headers(request).get("X-Anvil-Redirected-From")
            if self._anvil_usage is not None and route_binding is not None:
                # Redirect planning, readiness probe included, ran before admission.
                self._anvil_usage.started -= getattr(route_binding, "planning_s", 0.0)
            request.raw.pop("_anvil_usage", None)
            request.raw.pop("_anvil_parent", None)

            # Always overwrite caller JSON at this reserved key. Only the trusted
            # front-door lineage may reach routing, audit, or the upstream relay.
            request.raw["_anvil_correlation"] = dict(
                getattr(self, "_anvil_correlation", None) or {}
            )

            # Internal controls are never accepted from caller JSON.
            request.raw.pop("_anvil_control", None)
            if server_config is not None:
                self._write_managed_chat(dialect, request)
                return

            if request.stream:
                self._write_sse(dialect, request)
            else:
                # Symmetric with the streaming close-on-error contract: a real
                # backend can raise here, so surface a clean error in the
                # dialect's native envelope rather than dropping the request with
                # a traceback.
                response_model = _response_model(request)
                try:
                    text_parts = []
                    for delta in self._generate_deltas(request):
                        if isinstance(delta, ModelDelta):
                            if delta.text:
                                text_parts.append(delta.text)
                        elif isinstance(delta, str):
                            text_parts.append(delta)
                        else:
                            raise TypeError("backend must yield text fragments or structured model deltas")
                    text = "".join(text_parts)
                    # Read structured fields AFTER the generator is drained so the
                    # backend's thread-local is fully populated (#42 / #52).
                    # Falls through to dialect defaults (structured=None) when the
                    # backend doesn't expose get_last_structured (text-path safety).
                    _get_fn = getattr(backend, "get_last_structured", None)
                    _structured = _get_fn() if callable(_get_fn) else None
                    payload = dialect.render(
                        request,
                        text,
                        structured=_structured,
                        response_model=response_model,
                    )
                except NoAvailableTierError as e:
                    # Keyless handoff contract — see the streaming path above for
                    # the full rationale (ADR-0001 §Mechanism, advise-and-defer:T004).
                    # over_context -> 413; unbound/exhausted -> exhaustion_status.
                    self._no_tier_response(e, dialect=dialect)
                    return
                except BackendClientError as e:
                    self._backend_client_error(e, dialect)
                    return
                except Exception as e:
                    # Unexpected backend fault: log bounded metadata only; send
                    # a generic message so internal state is not disclosed.
                    self._log_inference_failure(500, "backend error", e)
                    self._workload_render_error()
                    self._error(500, "internal_error", "internal error",
                                dialect=dialect)
                    return
                self._json(
                    200,
                    payload,
                    extra_headers=_response_headers(request),
                )

        def _write_managed_chat(self, dialect, request):
            """Keep transport deadlines independent from SSE keepalive bytes."""
            sender = None
            ready_sent = False
            def activity(phase, _snapshot):
                nonlocal ready_sent
                if phase in {"dispatched", "streaming"} and sender is not None and not ready_sent:
                    ready_sent = True
                    sender("ready")
            control = RequestControl(activity_callback=activity,
                **{key: getattr(server_config, key) for key in (
                    "admission_timeout_s", "startup_timeout_s", "idle_timeout_s", "total_timeout_s")})
            request.raw["_anvil_control"] = control
            requested_model = request.model
            response_model = _response_model(request)
            headers_sent = False
            chunked = self.request_version >= "HTTP/1.1"

            def operation(send):
                nonlocal sender
                sender = send
                deltas = frames = None
                try:
                    deltas = self._generate_deltas(request)
                    get_structured = getattr(backend, "get_last_structured", None)
                    if request.stream:
                        def ready_deltas():
                            for delta in deltas:
                                # Injectable backends need not publish phases.
                                # A real delta proves their admission completed.
                                if not ready_sent:
                                    activity("streaming", {})
                                yield delta
                        send("started")
                        frames = iter(dialect.stream(request, ready_deltas(),
                            get_structured=get_structured if callable(get_structured) else None,
                            response_model=response_model))
                        for frame in frames:
                            if frame:
                                send("frame", frame)
                        # Empty/synthetic backends may never report a phase.
                        if not ready_sent:
                            send("ready")
                    else:
                        parts = []
                        for delta in deltas:
                            if isinstance(delta, ModelDelta):
                                if delta.text:
                                    parts.append(delta.text)
                            elif isinstance(delta, str):
                                parts.append(delta)
                            else:
                                raise TypeError("invalid backend delta")
                        structured = get_structured() if callable(get_structured) else None
                        send("payload", dialect.render(request, "".join(parts),
                            structured=structured, response_model=response_model))
                finally:
                    for generator in (frames, deltas):
                        close = getattr(generator, "close_upstream", None) or getattr(generator, "close", None)
                        if callable(close):
                            close()

            worker = self._anvil_worker = DeliveryWorker(operation, control)
            router_admission.track_thread(worker.thread)
            heartbeat_at = time.monotonic() + server_config.heartbeat_interval_s
            connection = getattr(self, "connection", None)
            previous_timeout = connection.gettimeout() if connection is not None else None
            pending_frames = []

            def write_frame(frame):
                remaining = control.remaining_seconds()
                if connection is not None:
                    connection.settimeout(min(5.0, max(0.01, remaining)))
                self.wfile.write((b"%x\r\n" % len(frame) + frame + b"\r\n") if chunked else frame)
                self.wfile.flush()

            try:
                while True:
                    if _peer_has_reset(connection):
                        raise _ClientDisconnected("peer_reset")
                    control.check_upstream()
                    kind, value = worker.poll(timeout=min(0.05, server_config.heartbeat_interval_s / 2))
                    if workload_registry is not None:
                        workload_registry.observe_request(
                            (self._anvil_correlation or {}).get("gateway_request_id"),
                            self._anvil_correlation or {}, requested_model, control.snapshot())
                    if kind == "error":
                        raise value
                    if kind == "done":
                        if headers_sent and chunked:
                            self.wfile.write(b"0\r\n\r\n")
                            self.wfile.flush()
                        return
                    if kind == "ready" and request.stream and not headers_sent:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-cache")
                        for key, val in {**self._correlation_headers(), **_response_headers(request)}.items():
                            self.send_header(key, val)
                        if chunked:
                            self.send_header("Transfer-Encoding", "chunked")
                        else:
                            self.close_connection = True
                        if self.close_connection:
                            self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.flush()
                        headers_sent = True
                        for frame in pending_frames:
                            write_frame(frame)
                        pending_frames.clear()
                    elif kind == "frame":
                        if headers_sent:
                            write_frame(value)
                        else:
                            # Dialect preludes can precede admission. Their
                            # fixed, local framing must not commit HTTP 200.
                            if len(pending_frames) >= 16:
                                raise RuntimeError("excessive stream prelude")
                            pending_frames.append(value)
                        heartbeat_at = time.monotonic() + server_config.heartbeat_interval_s
                    elif kind == "payload":
                        self._json(200, value, extra_headers=_response_headers(request))
                    elif headers_sent and time.monotonic() >= heartbeat_at:
                        write_frame(b": keepalive\n\n")
                        heartbeat_at = time.monotonic() + server_config.heartbeat_interval_s
            except _ClientDisconnected:
                self._anvil_delivery_outcome = WorkloadOutcome.DISCONNECTED
                control.cancel()
                raise
            except Exception as exc:
                self.close_connection = True
                if isinstance(exc, RequestControlError):
                    self._anvil_delivery_outcome = (
                        WorkloadOutcome.TIMEOUT if isinstance(exc, RequestDeadlineExceeded)
                        else WorkloadOutcome.CANCELLED)
                elif headers_sent and not getattr(self._anvil_workload_stream, "generation_failed", False):
                    if isinstance(exc, TimeoutError):
                        self._anvil_delivery_outcome = WorkloadOutcome.TIMEOUT
                    elif isinstance(exc, OSError):
                        self._anvil_delivery_outcome = WorkloadOutcome.DISCONNECTED
                    else:
                        self._workload_render_error()
                # Pre-header typed rejections are logged by their response helper
                # with the actual HTTP status, not an additional generic 500.
                if headers_sent or not isinstance(exc, (NoAvailableTierError, BackendClientError)):
                    self._log_inference_failure(getattr(exc, "status", 500),
                        exc.code if isinstance(exc, RequestControlError) else "request failed", exc)
                if headers_sent:
                    error_frame = getattr(dialect, "stream_error", None)
                    if callable(error_frame):
                        # A terminal deadline must not prevent writing its error.
                        if connection is not None:
                            connection.settimeout(1)
                        frame = error_frame()
                        self.wfile.write((b"%x\r\n" % len(frame) + frame + b"\r\n") if chunked else frame)
                    if chunked:
                        self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                elif isinstance(exc, NoAvailableTierError):
                    self._no_tier_response(exc, dialect=dialect)
                elif isinstance(exc, BackendClientError):
                    self._backend_client_error(exc, dialect)
                elif isinstance(exc, RequestControlError):
                    self._json(getattr(exc, "status", 499), dialect.render_error(
                        getattr(exc, "status", 499), exc.code, str(exc)),
                        extra_headers={"Retry-After": "1"} if getattr(exc, "status", 0) == 503 else None)
                else:
                    self._workload_render_error()
                    self._error(500, "internal_error", "internal error", dialect=dialect)
            finally:
                worker.close()
                if connection is not None:
                    connection.settimeout(previous_timeout)

        def log_message(self, *args) -> None:  # keep the server quiet
            pass

    FrontDoorHandler.timeout = timeout
    return FrontDoorHandler


def make_server(host: str, port: int,
                backend: Backend,
                timeout: Optional[float] = 120,
                model_routes: Iterable[str] = (),
                exhaustion_status: int = 503,
                auth_token: Optional[str] = None,
                purpose: Optional[PurposeRouter] = None,
                audio: Optional[AudioGateway] = None,
                gateway: Optional[ProtocolGateway] = None,
                authorization_policy: Optional[AuthorizationPolicy] = None,
                operator_routes: Sequence[OperatorRoute] | None = None,
                workload_host: Optional[str] = None,
                workload_registry=None,
                workload_clock: Optional[Callable[[], datetime]] = None,
                server_config=None,
                memory: Optional[MemoryRouter] = None,
                usage_store=None, usage_run_id=None, usage_authority=None, webui_bindings=None,
                usage_domain_id=None, usage_metrics=None, router_admission=None,
                media_signed_downloads: str | None = None,
                route_manager=None,
                realtime: Optional[RealtimeGateway] = None,
) -> ThreadingHTTPServer:
    """Build (but do not start) the front-door server.

    Pass ``port=0`` to bind an ephemeral port (read it back from
    ``server.server_address[1]``).
    ``timeout`` is the per-connection idle read timeout in seconds (finite by
    default so abandoned keep-alive sockets can't leak threads/FDs); pass
    ``None`` to disable. ``model_routes`` are the complete configured aliases
    ``GET /v1/models`` advertises. ``exhaustion_status`` is the HTTP
    status returned when the configured tier is unavailable (default 503 —
    the keyless handoff signal; see :class:`~anvil_serving.router.config.RouterConfig`
    and ADR-0001 §Mechanism). ``auth_token`` is the RESOLVED secret (already read
    from ``os.environ`` once by the caller, e.g. ``serve.build_server`` from
    ``[server].auth_env`` — ADR-0004 / T001); ``None`` (the default) means auth
    is OFF, identical to today's behaviour. Every route requires this token
    (``Authorization: Bearer <t>`` or ``x-api-key: <t>``, constant-time compare)
    except ``GET /healthz``. ``purpose`` is an optional
    :class:`~anvil_serving.router.purpose.PurposeRouter` (gpu-reservations:T010):
    when set, ``POST /v1/embeddings`` and ``POST /v1/rerank`` are routed by
    model name through it (under the same token auth); when ``None`` (the
    default) both paths stay 404 exactly as before. ``audio`` is an optional
    :class:`~anvil_serving.router.audio.AudioGateway`; when set it requires a
    resolved ``auth_token`` and exposes the same-token-authenticated JSON
    ``POST /v1/audio/transcriptions`` and
    ``POST /v1/audio/speech`` routes. When ``None`` (the default), both audio
    routes stay 404. Dialects echo the caller-selected alias in the wire
    response. Call ``server.serve_forever()`` (typically on a background
    thread) to run.
    """
    if audio is not None and auth_token is None:
        raise ValueError("an AudioGateway requires a resolved front-door auth token")
    if realtime is not None and len(realtime) and not auth_token:
        # The relay carries the route's upstream credential; never offer it unauthenticated.
        raise ValueError("realtime routes require front-door authentication")
    set_realtime_gateway = getattr(backend, "set_realtime_gateway", None)
    if realtime is not None and callable(set_realtime_gateway):
        set_realtime_gateway(realtime)
    if gateway is not None and auth_token is None:
        raise ValueError("a ProtocolGateway requires a resolved front-door auth token")
    if memory is not None and (auth_token is None or server_config is None or server_config.api_keys_path is None):
        raise ValueError("a MemoryRouter requires front-door auth and device API keys")
    api_keys = None
    if server_config is not None and server_config.api_keys_path is not None:
        if auth_token is None:
            raise ValueError("device API keys require a resolved front-door auth token")
        bindings = server_config.tailscale.keys if server_config.tailscale is not None else {}
        bot_key_ids = frozenset(key for key, binding in bindings.items() if binding.category == "bot")
        api_keys = KeyStore(server_config.api_keys_path, bot_key_ids=bot_key_ids)
    router_admission = (router_admission or getattr(backend, "_router_admission", None)
                        or getattr(getattr(usage_store, "key_store", None), "_router_admission", None)
                        or getattr(api_keys, "_router_admission", None) or RouterAdmission())
    if api_keys is not None:
        existing = getattr(api_keys, "_router_admission", router_admission)
        if existing is not router_admission:
            raise ValueError("credential store ownership differs")
        # ConnectKeys performs its additive schema migration during construction.
        # Bind the fresh handle before that write so a managed startup inherits
        # the caller's storage-only assembly permit instead of consulting the
        # external-owner marker as an unowned administrator.
        api_keys._router_admission = router_admission
    connect_keys, connect_verifier = None, None
    if server_config is not None and server_config.connect_keys_env is not None:
        from .connect_keys import ConnectKeys, principal_checker
        connect_secret = os.environ.get(server_config.connect_keys_env, "")
        if (api_keys is None or not 32 <= len(connect_secret) <= 256
                or any(ord(c) < 33 or ord(c) > 126 for c in connect_secret)
                or hmac.compare_digest(connect_secret.encode(), (auth_token or "").encode())):
            raise ValueError("Connect keys require a distinct configured service credential")
        from ..observability.dashboard.access import ConnectVerifier
        connect_verifier = ConnectVerifier({"resource": "router-keys", "keys": [
            {"id": "router-keys", "secret_env": server_config.connect_keys_env}], "principals": {}},
            origin=server_config.connect_home_url, environment=os.environ)
        check_secret = os.environ.get(server_config.connect_check_env or "", "")
        if (not 32 <= len(check_secret) <= 256 or any(ord(c) < 33 or ord(c) > 126 for c in check_secret)
                or check_secret in {connect_secret, auth_token}):
            raise ValueError("Connect account checks require a separate service credential")
        api_keys.owner_check = principal_checker(server_config.connect_home_url, check_secret)
        owned_models = list(model_routes)
        if purpose is not None:
            owned_models += list(purpose.model_ids("embedding")) + list(purpose.model_ids("rerank"))
        if memory is not None:
            owned_models += list(memory.connect_aliases())
        connect_keys = ConnectKeys(api_keys, owned_models)
    workflows = getattr(memory, "workflows", None) if memory is not None else None
    memory_review_service = None
    if workflows is not None:
        if connect_verifier is None or api_keys is None or api_keys.owner_check is None:
            raise ValueError("memory review requires configured Connect identity and account checks")
        memory_review_service = workflows.review_service(api_keys, api_keys.owner_check)
        if memory_review_service is None or not callable(getattr(memory_review_service, "dispatch", None)):
            raise ValueError("memory review service unavailable")
    if memory is not None and memory.governed and memory.connect_aliases() and (api_keys is None or api_keys.owner_check is None):
        raise ValueError("governed Connect memory requires a configured account checker")
    if webui_bindings is None:
        webui_bindings = load_webui_bindings(server_config.webui_identity if server_config else ())
    for dispatcher in (backend, purpose, audio, memory):
        if dispatcher is not None:
            dispatcher._router_admission = router_admission
    configure_route_drain_usage = getattr(backend, "set_route_drain_usage", None)
    if callable(configure_route_drain_usage):
        configure_route_drain_usage(usage_store, usage_authority)
    if gateway is not None:
        operations = getattr(getattr(gateway, "tasks", None), "operations", None)
        if operations is not None:
            operations._router_admission = router_admission
        elif router_admission._persist is not None:
            # An opaque injected producer cannot establish complete native scope.
            router_admission.unknown("media")
    validated_operator_routes = _validated_operator_routes(operator_routes)
    metrics_scrape_token: Optional[str] = None
    if server_config is not None and server_config.metrics_scrape_token_file is not None:
        metrics_scrape_token = load_metrics_scrape_token(server_config.metrics_scrape_token_file)
        if metrics_scrape_token.startswith("ask_"):
            raise ValueError("metrics scrape token must not use the reserved device-key prefix")
        if auth_token is not None and hmac.compare_digest(
            metrics_scrape_token.encode("utf-8"), auth_token.encode("utf-8")
        ):
            raise ValueError("metrics scrape token must be distinct from front-door auth token")
        if api_keys is not None and api_keys.authenticate(
            metrics_scrape_token, check_owner=False, include_tailscale=True
        ) is not None:
            raise ValueError("metrics scrape token must be distinct from device API keys")
        if authorization_policy is not None and any(
            check_scope(authorization_policy, metrics_scrape_token, scope).allowed
            for scope in ALLOWED_SCOPES
        ):
            raise ValueError("metrics scrape token must be distinct from scoped authorization credentials")
    httpd = _RouterHTTPServer(
        (host, port),
        _make_handler(
            backend, timeout, model_routes, exhaustion_status, auth_token,
            purpose, audio, gateway, memory, authorization_policy, validated_operator_routes,
            workload_host, workload_registry, workload_clock,
            server_config, api_keys, connect_keys, connect_verifier,
            usage_store, usage_run_id, usage_authority, webui_bindings, usage_domain_id, usage_metrics, router_admission,
                    media_signed_downloads, route_manager, bind_host=host, realtime=realtime,
                    memory_review_service=memory_review_service,
                    metrics_scrape_token=metrics_scrape_token,
        ),
    )
    if server_config is not None and server_config.tailscale is not None:
        try:
            httpd.enable_tailscale(server_config.tailscale)
        except BaseException:
            httpd.server_close()
            raise
    httpd.anvil_router_admission = router_admission
    httpd.anvil_memory_keys = api_keys
    httpd.daemon_threads = True  # don't let connection threads block shutdown

    from .backends.relay import close_upstream_pool
    cleanup_hooks = [close_upstream_pool]
    for store in (api_keys, getattr(usage_store, "key_store", None)):
        if store is not None and hasattr(store, "close_pool"):
            cleanup_hooks.append(store.close_pool)

    httpd._cleanup_hooks = tuple(cleanup_hooks)
    return httpd


def _parse_artifact_range(value: str | None) -> tuple[int | None, int | None]:
    if value is None:
        return None, None
    match = re.fullmatch(r"bytes=([0-9]+)-([0-9]*)", value)
    if match is None:
        raise MediaError("artifact_range_invalid", "artifact range is invalid", status=416)
    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) else None
    if end is not None and end < start:
        raise MediaError("artifact_range_invalid", "artifact range is invalid", status=416)
    return start, end
