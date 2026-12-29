"""Local OpenAI/Anthropic-compatible HTTP relay.

The relay forwards a capability alias to one configured local model
serve. Authentication is optional and resolved from the tier's ``auth_env``
name when present. The stdlib HTTP transports are injectable so tests remain
hermetic.
"""

from __future__ import annotations

from ..admission import owned_dispatch

from collections import deque
import json
import http.client
import os
import select
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional

from ...model_controls import validate_thinking_budget_tokens
from ..config import (
    DIALECT_ANTHROPIC,
    DIALECT_OPENAI,
    PREFILL_ON_ERROR_FAIL_CLOSED,
    PRIVACY_LOCAL,
    ConfigError,
    PrefillOffloadConfig,
    Tier,
    validate_budget_layer,
)
from ..dialects.translate import (
    anthropic_messages_to_openai,
    anthropic_tool_choice_to_openai,
    anthropic_tools_to_openai,
    has_image_artifacts,
    has_tool_artifacts,
    has_video_artifacts,
    openai_messages_to_anthropic,
    openai_tool_choice_to_anthropic,
    openai_tools_to_anthropic,
)
from ..decision_log import TokenUsage, normalize_usage, request_correlation, safe_gateway_request_id
from ..internal import (
    BackendClientError,
    BackendDelta,
    InternalRequest,
    ModelDelta,
    StructuredResult,
)
from ..reasoning import REASONING_TEXT_FIELDS, extract_reasoning_text
from ..request_control import (
    RequestControl,
    RequestDeadlineExceeded,
    request_control,
)
from .sse import (
    AnthropicStreamAssembler,
    OpenAIStreamAssembler,
    UpstreamStreamError,
    iter_sse_events,
)

#: transport(url, *, data, headers, timeout) -> response body bytes.
Transport = Callable[..., bytes]

#: stream_transport(url, *, data, headers, timeout) -> an OPEN response object:
#: line-iterable (SSE framing), with ``.headers`` (mapping-like ``get``) and
#: ``.close()``.  The default wraps ``urllib.request.urlopen``; tests inject a
#: canned-bytes fake.  Distinct from ``Transport`` (which buffers the body).
StreamTransport = Callable[..., Any]

#: prefill_transport(url, *, data, headers, timeout) -> (status, headers, body).
PrefillTransport = Callable[..., tuple[int, Mapping[str, str], bytes]]

#: Hard upper bound on prefill acknowledgement response bodies (decode receives the real reply).
_MAX_PREFILL_ACK_BYTES = 1024 * 1024

# Dialects this backend can speak to a model upstream.
_SUPPORTED_DIALECTS = (DIALECT_OPENAI, DIALECT_ANTHROPIC)

# Anthropic's provider-relative endpoint path (base_url is the bare host).
_ANTHROPIC_PATH = "/v1/messages"
# OpenAI-compatible servers expose the Chat Completions API under /v1.
_OPENAI_VERSION_SEGMENT = "/v1"
_OPENAI_PATH = "/chat/completions"

# Anthropic requires this header; pin the stable Messages API version.
_ANTHROPIC_VERSION = "2023-06-01"

# Anthropic requires max_tokens; supply a floor when the inbound request (e.g. an
# OpenAI caller, where it's optional) didn't set one.
_DEFAULT_MAX_TOKENS = 1024


def _validate_relay_thinking_budget(body: Mapping[str, Any], max_output_tokens: Any) -> int:
    template_controls = body.get("chat_template_kwargs")
    try:
        return validate_thinking_budget_tokens(body.get("thinking_budget"), max_output_tokens=max_output_tokens,
            reasoning_effort=body.get("reasoning_effort"),
            thinking_enabled=template_controls.get("enable_thinking")
                if isinstance(template_controls, Mapping) else None)
    except ValueError as exc:
        raise BackendClientError(400, "invalid_request_error", str(exc)) from exc


def _require_enabled_thinking(body: Mapping[str, Any]) -> None:
    # Inspect protocol controls only. Tool arguments and message contents are data.
    for field in ("chat_template_kwargs", "reasoning", "thinking"):
        if field in body and not isinstance(body[field], Mapping):
            raise BackendClientError(400, "invalid_request_error", "expected an object for thinking controls")
    template = body.get("chat_template_kwargs", {})
    thinking = body.get("thinking", {})
    reasoning = body.get("reasoning", {})
    efforts = (body.get("reasoning_effort"), template.get("reasoning_effort"), reasoning.get("effort"))
    if (body.get("enable_thinking", True) is not True or template.get("enable_thinking", True) is not True
            or thinking.get("type") == "disabled" or thinking.get("enabled", True) is not True
            or reasoning.get("enabled", True) is not True
            or any(isinstance(value, str) and value.strip().lower() == "none" for value in efforts)):
        raise BackendClientError(400, "invalid_request_error", "thinking budget requires enabled thinking")


class _ClosingIterator:
    """Close an eagerly opened upstream response even before first iteration."""

    def __init__(self, inner: Iterator[BackendDelta], close: Callable[[], None]) -> None:
        self._inner = inner
        self._close = close
        self._closed = False

    def __iter__(self) -> "_ClosingIterator":
        return self

    def __next__(self) -> BackendDelta:
        if self._closed:
            raise StopIteration
        try:
            return next(self._inner)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._closed:
            return
        try:
            closer = getattr(self._inner, "close", None)
            if callable(closer):
                closer()
            # A concurrent generator.close refusal is not completion. Its
            # owning worker must still be able to perform final cleanup.
            self._closed = True
        finally:
            try:
                self._close()
            except Exception:  # noqa: BLE001 - best-effort close
                pass


def _interrupt_response(response: Any) -> None:
    """Interrupt a blocked stdlib response read without closing its iterator.

    The worker that owns the generator performs the ordinary ``close()``.
    A disconnect monitor may call this from another thread, so it only shuts
    down the socket and never calls generator ``close`` concurrently.
    """
    try:
        response._anvil_interrupted = True
    except (AttributeError, TypeError):
        pass
    sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    _interrupt_socket(sock)


def _interrupt_socket(sock: Any) -> None:
    shutdown = getattr(sock, "shutdown", None)
    if callable(shutdown):
        try:
            shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    # Winsock shutdown does not wake an already blocked read. A makefile keeps
    # socket.close() deferred; detach transfers the handle so its final close
    # interrupts I/O without a later reader cleanup closing a reused handle.
    if os.name == "nt" and isinstance(sock, socket.socket):
        handle = sock.detach()
        if handle != -1:
            socket.close(handle)


def _set_response_timeout(response: Any, timeout: float) -> None:
    sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    setter = getattr(sock, "settimeout", None)
    if callable(setter):
        setter(max(0.001, timeout))


def _control_timeout(timeout: float, control: Optional[RequestControl]) -> float:
    """Keep a tier's configured transport timeout when control is attached."""
    if control is None:
        return timeout
    return min(timeout, control.upstream_wait_seconds())


_POOL_MAX_IDLE_PER_ORIGIN = 64
_POOL_MAX_TOTAL_IDLE = 256
_POOL_IDLE_TTL_SECONDS = 60.0
_STALE_POOL_ERRORS = (
    http.client.RemoteDisconnected,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


def _interrupt_connection(connection: http.client.HTTPConnection) -> None:
    sock = getattr(connection, "sock", None)
    _interrupt_socket(sock)
    closer = getattr(connection, "close", None)
    if callable(closer):
        closer()


def _close_connection_quietly(connection: http.client.HTTPConnection) -> None:
    closer = getattr(connection, "close", None)
    if callable(closer):
        try:
            closer()
        except OSError:
            pass


def _mark_response_discard(response: Any) -> None:
    try:
        response._anvil_discard = True
    except (AttributeError, TypeError):
        pass


def _connection_is_idle(connection: http.client.HTTPConnection) -> bool:
    if getattr(connection, "sock", None) is None:
        return False
    state = getattr(connection, "_HTTPConnection__state", None)
    if state is not None and state != http.client._CS_IDLE:
        return False
    prev_resp = getattr(connection, "_HTTPConnection__response", None)
    if prev_resp is not None and not prev_resp.isclosed():
        return False
    return True


def _socket_is_idle_healthy(sock: Any) -> bool:
    """Return False when an idle socket is closed, errored, or has unread bytes."""
    if sock is None:
        return False
    pending = getattr(sock, "pending", None)
    if callable(pending):
        try:
            if pending() > 0:
                return False
        except OSError:
            return False
    fileno_fn = getattr(sock, "fileno", None)
    if not callable(fileno_fn):
        return True
    try:
        fd = fileno_fn()
    except OSError:
        return False
    if not isinstance(fd, int) or fd < 0:
        return False
    poll_ctor = getattr(select, "poll", None)
    if callable(poll_ctor):
        try:
            poller = poll_ctor()
            poller.register(
                fd,
                select.POLLIN | select.POLLHUP | select.POLLERR | select.POLLNVAL,
            )
            return not poller.poll(0)
        except (OSError, ValueError):
            return False
    try:
        readable, _, errored = select.select([fd], [], [fd], 0)
        return not readable and not errored
    except (OSError, ValueError):
        return False


def _request_wants_close(headers: Mapping[str, str]) -> bool:
    for key, value in headers.items():
        if str(key).lower() == "connection":
            tokens = {part.strip().lower() for part in str(value).split(",")}
            if "close" in tokens:
                return True
    return False


class _UpstreamConnectionPool:
    """Thread-safe bounded HTTP/1.1 keep-alive pool keyed by (scheme, host, port)."""

    def __init__(
        self,
        *,
        max_idle_per_origin: int = _POOL_MAX_IDLE_PER_ORIGIN,
        max_total_idle: int = _POOL_MAX_TOTAL_IDLE,
        idle_ttl_seconds: float = _POOL_IDLE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_idle_per_origin = max(1, int(max_idle_per_origin))
        self._max_total_idle = max(self._max_idle_per_origin, int(max_total_idle))
        self._idle_ttl_seconds = float(idle_ttl_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._idle: Dict[
            tuple[str, str, int],
            deque[tuple[float, http.client.HTTPConnection]],
        ] = {}
        self._total_idle = 0

    def _new_connection(
        self, scheme: str, host: str, port: int, timeout: float
    ) -> http.client.HTTPConnection:
        connection_type = (
            http.client.HTTPSConnection if scheme == "https"
            else http.client.HTTPConnection
        )
        return connection_type(host, port, timeout=timeout)

    def acquire(
        self, scheme: str, host: str, port: int, timeout: float
    ) -> tuple[http.client.HTTPConnection, bool]:
        key = (scheme, host, port)
        now = self._clock()
        stale: List[http.client.HTTPConnection] = []
        chosen: Optional[http.client.HTTPConnection] = None

        with self._lock:
            bucket = self._idle.get(key)
            while bucket:
                idle_since, conn = bucket.pop()
                self._total_idle -= 1
                if (
                    now - idle_since >= self._idle_ttl_seconds
                    or not _connection_is_idle(conn)
                    or not _socket_is_idle_healthy(conn.sock)
                ):
                    stale.append(conn)
                    continue
                chosen = conn
                break
            if bucket is not None and not bucket:
                del self._idle[key]

        for conn in stale:
            _close_connection_quietly(conn)

        if chosen is not None:
            try:
                chosen.timeout = timeout
                if chosen.sock is not None:
                    chosen.sock.settimeout(timeout)
                return chosen, True
            except OSError:
                _close_connection_quietly(chosen)

        return self._new_connection(scheme, host, port, timeout), False

    def release(
        self, key: tuple[str, str, int], connection: http.client.HTTPConnection
    ) -> None:
        if not _connection_is_idle(connection) or not _socket_is_idle_healthy(connection.sock):
            _interrupt_connection(connection)
            return
        now = self._clock()
        evicted: List[http.client.HTTPConnection] = []

        with self._lock:
            bucket = self._idle.get(key)
            if bucket is None:
                bucket = deque()
                self._idle[key] = bucket
            while bucket and (now - bucket[0][0] >= self._idle_ttl_seconds):
                _, old_conn = bucket.popleft()
                self._total_idle -= 1
                evicted.append(old_conn)
            while len(bucket) >= self._max_idle_per_origin:
                _, old_conn = bucket.popleft()
                self._total_idle -= 1
                evicted.append(old_conn)
            bucket.append((now, connection))
            self._total_idle += 1
            while self._total_idle > self._max_total_idle:
                oldest_key = None
                oldest_ts = None
                for candidate_key, candidate_bucket in self._idle.items():
                    if candidate_bucket and (
                        oldest_ts is None or candidate_bucket[0][0] < oldest_ts
                    ):
                        oldest_ts = candidate_bucket[0][0]
                        oldest_key = candidate_key
                if oldest_key is None:
                    break
                oldest_bucket = self._idle[oldest_key]
                _, old_conn = oldest_bucket.popleft()
                self._total_idle -= 1
                if not oldest_bucket:
                    del self._idle[oldest_key]
                evicted.append(old_conn)

        for conn in evicted:
            _close_connection_quietly(conn)

    def idle_count(self, key: Optional[tuple[str, str, int]] = None) -> int:
        with self._lock:
            if key is None:
                return self._total_idle
            bucket = self._idle.get(key)
            return len(bucket) if bucket is not None else 0

    def clear(self) -> None:
        to_close: List[http.client.HTTPConnection] = []
        with self._lock:
            for bucket in self._idle.values():
                for _, conn in bucket:
                    to_close.append(conn)
            self._idle.clear()
            self._total_idle = 0
        for conn in to_close:
            _close_connection_quietly(conn)


_UPSTREAM_POOL = _UpstreamConnectionPool()


def close_upstream_pool() -> None:
    """Close all idle upstream keep-alive connections (e.g. on router shutdown)."""
    _UPSTREAM_POOL.clear()


def _response_can_reuse_connection(
    response: Any, connection: http.client.HTTPConnection
) -> bool:
    if getattr(response, "_anvil_interrupted", False):
        return False
    if getattr(response, "_anvil_discard", False):
        return False
    if getattr(response, "_anvil_pool", None) is None:
        return False
    if getattr(response, "_anvil_pool_key", None) is None:
        return False
    control = getattr(response, "_anvil_control", None)
    if control is not None:
        if control.cancelled() or control.remaining_seconds() <= 0:
            return False
    isclosed = getattr(response, "isclosed", None)
    if not callable(isclosed) or not isclosed():
        return False
    if getattr(response, "will_close", True):
        return False
    return _connection_is_idle(connection)


def _close_controlled_response(response: Any) -> None:
    connection = getattr(response, "_anvil_connection", None)
    pool = getattr(response, "_anvil_pool", None)
    pool_key = getattr(response, "_anvil_pool_key", None)
    can_reuse = (
        isinstance(connection, http.client.HTTPConnection)
        and _response_can_reuse_connection(response, connection)
    )
    if connection is not None:
        try:
            response._anvil_connection = None
        except (AttributeError, TypeError):
            pass
    try:
        response.close()
    finally:
        if isinstance(connection, http.client.HTTPConnection):
            if (
                can_reuse
                and pool is not None
                and pool_key is not None
                and _connection_is_idle(connection)
            ):
                pool.release(pool_key, connection)
            else:
                _interrupt_connection(connection)


def _controlled_stream_open(
    url: str, *, data: bytes | None, headers: Mapping[str, str], timeout: float,
    control: RequestControl, method: str = "POST",
) -> Any:
    """Open a direct HTTP response with a hard deadline during header parsing.

    ``urllib`` creates its connection inside ``open()`` and does not expose it
    until all headers are parsed.  A peer that drips a header byte inside the
    socket idle timeout can otherwise retain router admission indefinitely.
    Register the stdlib connection before sending and interrupt that socket at
    the control's startup/total deadline or downstream cancellation.
    """
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RelayBackendError("model upstream request failed")
    target = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
    port = (
        parsed.port
        if parsed.port is not None
        else (443 if parsed.scheme == "https" else 80)
    )
    pool_key = (parsed.scheme, parsed.hostname, port)
    headers_dict = dict(headers)
    allow_pool_reuse = not _request_wants_close(headers_dict)

    allow_pooled_checkout = True
    while True:
        deadline_seconds, deadline_kind = control.upstream_deadline()
        effective_timeout = max(0.001, min(timeout, deadline_seconds))
        if allow_pooled_checkout:
            connection, from_pool = _UPSTREAM_POOL.acquire(
                parsed.scheme, parsed.hostname, port, effective_timeout
            )
        else:
            connection = _UPSTREAM_POOL._new_connection(
                parsed.scheme, parsed.hostname, port, effective_timeout
            )
            from_pool = False

        interrupted = threading.Event()
        deadline_interrupted = threading.Event()
        handoff_lock = threading.Lock()
        response_handed_off = False

        def close(conn: http.client.HTTPConnection = connection) -> None:
            interrupted.set()
            _interrupt_connection(conn)

        control.set_upstream_close(close)

        def expire() -> None:
            # Timer.cancel() cannot stop a callback that already started.  Once
            # getresponse() succeeds, the caller owns the response and installs a
            # response-specific cancellation hook, so a late watchdog must not
            # tear down that handed-off socket.
            with handoff_lock:
                if response_handed_off:
                    return
                deadline_interrupted.set()
            close()

        timer = threading.Timer(deadline_seconds, expire)
        timer.daemon = True
        timer.start()
        response = None
        retry_fresh = False
        try:
            control.check_upstream()
            connection.request(method, target, body=data, headers=headers_dict)
            if interrupted.is_set():
                control.check_upstream()
                if deadline_interrupted.is_set():
                    raise RequestDeadlineExceeded(deadline_kind)
            response = connection.getresponse()
            with handoff_lock:
                if deadline_interrupted.is_set():
                    control.check_upstream()
                    raise RequestDeadlineExceeded(deadline_kind)
                response_handed_off = True
        except (OSError, TimeoutError, http.client.HTTPException) as exc:
            if response is not None:
                try:
                    response.close()
                except Exception:  # noqa: BLE001 - best-effort close
                    pass
            _interrupt_connection(connection)
            try:
                control.check_upstream()
            except Exception:
                raise
            if deadline_interrupted.is_set():
                # Timer resolution can beat the monotonic clock by a few
                # milliseconds on Windows.  This socket interruption still came
                # from the selected control deadline, never from the upstream.
                raise RequestDeadlineExceeded(deadline_kind) from None
            if (
                from_pool
                and method in {"GET", "HEAD"}
                and not interrupted.is_set()
                and isinstance(exc, _STALE_POOL_ERRORS)
            ):
                retry_fresh = True
            else:
                if is_relay_timeout(exc):
                    raise RelayTimeoutError("model upstream request timed out") from None
                raise RelayBackendError("model upstream request failed") from None
        except BaseException:
            if response is not None:
                try:
                    response.close()
                except Exception:  # noqa: BLE001 - best-effort close
                    pass
            _interrupt_connection(connection)
            raise
        finally:
            timer.cancel()
            control.clear_upstream_close(close)

        if retry_fresh:
            allow_pooled_checkout = False
            continue
        break

    if not 200 <= response.status < 300:
        status = response.status
        _close_controlled_response(response)
        _interrupt_connection(connection)
        if status in _CALLER_REJECTION_STATUSES:
            raise _client_rejection_error(status)
        raise RelayBackendError(f"model upstream returned HTTP {status}")
    response._anvil_connection = connection
    response._anvil_control = control
    if allow_pool_reuse:
        response._anvil_pool = _UPSTREAM_POOL
        response._anvil_pool_key = pool_key
    return response


def _client_rejection_error(status: int) -> BackendClientError:
    if status == 413:
        return BackendClientError(
            413,
            "payload_too_large",
            "model upstream rejected the request as too large",
        )
    return BackendClientError(
        status,
        "invalid_request_error",
        "model upstream rejected the request",
    )


def _extract_response_headers(raw_headers: Any) -> Dict[str, str]:
    resp_headers: Dict[str, str] = {}
    if raw_headers is not None:
        for key, value in raw_headers.items():
            resp_headers[str(key).lower()] = str(value)
    return resp_headers


def _note_usage(control: Optional[RequestControl], result: StructuredResult) -> None:
    if control is None or not isinstance(result.usage, Mapping):
        return
    counts = {
        key: result.usage[key]
        for key in ("input_tokens", "output_tokens", "cache_read_input_tokens")
        if isinstance(result.usage.get(key), int) and not isinstance(result.usage.get(key), bool)
    }
    if counts:
        control.note_activity(**counts)


class _BoundedLineReader:
    """Iterate raw response lines without reading beyond a byte budget.

    SSE parsers accumulate non-text fields such as tool arguments and usage,
    so the cap must apply before a line reaches JSON parsing. ``readline`` is
    bounded to the remaining budget plus one byte, preventing a single giant
    event from being materialized by the relay before overflow is detected.
    """

    def __init__(
        self, response: Any, max_bytes: int, tier_id: str,
        control: Optional[RequestControl] = None, timeout: Optional[float] = None,
    ) -> None:
        self._response = response
        self._iterator = iter(response)
        self._readline = getattr(response, "readline", None)
        self._max_bytes = max_bytes
        self._tier_id = tier_id
        self._total = 0
        self._control = control
        self._timeout = timeout

    def __iter__(self) -> "_BoundedLineReader":
        return self

    def __next__(self) -> bytes:
        control = self._control
        if control is not None:
            control.check_upstream()
            _set_response_timeout(
                self._response, _control_timeout(self._timeout or control.upstream_wait_seconds(), control),
            )
        try:
            if callable(self._readline):
                line = self._readline(self._max_bytes - self._total + 1)
            else:
                line = next(self._iterator)
        except (OSError, TimeoutError, ValueError):
            if control is not None:
                control.check_upstream()
            raise
        if not line:
            if control is not None:
                control.check_upstream()
            raise StopIteration
        if not isinstance(line, bytes):
            raise RelayBackendError(
                f"model upstream returned an invalid streaming body "
                f"(tier={self._tier_id!r})"
            )
        self._total += len(line)
        if self._total > self._max_bytes:
            raise RelayBackendError(
                f"cloud response body exceeded max_response_bytes="
                f"{self._max_bytes} (tier={self._tier_id!r})"
            )
        if control is not None:
            control.note_activity("streaming")
        return line


class _ControlledLineReader:
    """Attach deadline checks to an otherwise unbounded upstream SSE body."""

    def __init__(self, response: Any, control: RequestControl, timeout: float) -> None:
        self._response = response
        self._iterator = iter(response)
        self._readline = getattr(response, "readline", None)
        self._control = control
        self._timeout = timeout

    def __iter__(self) -> "_ControlledLineReader":
        return self

    def __next__(self) -> bytes:
        self._control.check_upstream()
        _set_response_timeout(
            self._response, _control_timeout(self._timeout, self._control),
        )
        try:
            line = self._readline() if callable(self._readline) else next(self._iterator)
        except (OSError, TimeoutError, ValueError):
            self._control.check_upstream()
            raise
        if not line:
            self._control.check_upstream()
            raise StopIteration
        if not isinstance(line, bytes):
            raise RelayBackendError("model upstream returned an invalid streaming body")
        self._control.note_activity("streaming")
        return line


def split_into_deltas(text: str) -> List[str]:
    """Split text into lossless word-sized streaming deltas."""
    if not text:
        return []
    return [word if index == 0 else " " + word
            for index, word in enumerate(text.split(" "))
            if index > 0 or word]


class RelayBackendError(RuntimeError):
    """A sanitized upstream transport or response failure.

    Carries a sanitized message only — never the request headers or the key.
    """


class RelayTimeoutError(RelayBackendError):
    """A fixed timeout classification with no retained transport exception."""


def is_relay_timeout(error: BaseException) -> bool:
    """Classify from exception types only, never provider prose or errno text."""
    return isinstance(error, (TimeoutError, RelayTimeoutError)) or (
        isinstance(error, urllib.error.URLError)
        and isinstance(error.reason, TimeoutError)
    )


def _transport_failure(error: BaseException) -> RelayBackendError:
    if is_relay_timeout(error):
        return RelayTimeoutError("model upstream request timed out")
    return RelayBackendError("model upstream request failed")


_CALLER_REJECTION_STATUSES = frozenset((400, 413, 415, 422))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Reject redirects so configured-tier credentials stay on one origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _direct_open(request: urllib.request.Request, timeout: float):
    """Open without environment proxies or redirect credential forwarding."""
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect()
    )
    return opener.open(request, timeout=timeout)


def _gateway_id_from_headers(headers: Mapping[str, str]) -> str:
    return safe_gateway_request_id(headers.get("X-Request-Id")) or "-"


def _log_transport_error(
    error: BaseException, headers: Mapping[str, str]
) -> None:
    reason = getattr(error, "reason", None)
    print(
        f"[anvil-serving] model upstream transport error: "
        f"{type(reason if reason is not None else error).__name__} "
        f"gateway_request_id={_gateway_id_from_headers(headers)}",
        file=sys.stderr,
        flush=True,
    )


def _raise_http_error(
    e: urllib.error.HTTPError, headers: Mapping[str, str]
) -> None:
    """Map caller-correctable upstream rejections without leaking details."""
    try:
        print(
            f"[anvil-serving] model upstream returned HTTP {e.code} "
            f"gateway_request_id={_gateway_id_from_headers(headers)}",
            file=sys.stderr,
            flush=True,
        )
        if e.code in _CALLER_REJECTION_STATUSES:
            raise _client_rejection_error(e.code) from None
        raise RelayBackendError(
            f"model upstream returned HTTP {e.code}"
        ) from None
    finally:
        try:
            e.close()
        except Exception:  # noqa: BLE001 - preserve the mapped error
            pass


def _urlopen_transport(url: str, *, data: bytes, headers: Mapping[str, str],
                       timeout: float, max_bytes: Optional[int] = None) -> bytes:
    """Default stdlib transport: POST ``data`` to ``url`` and return the body.

    Uses a direct no-proxy, no-redirect stdlib opener. Errors are re-raised as
    :class:`RelayBackendError` with a message that cannot contain the key (the
    request object — which holds the auth header — is never stringified).

    ``max_bytes`` caps the response body: reads at most ``max_bytes`` bytes from
    the wire and raises :class:`RelayBackendError` if the body is larger. This
    prevents a runaway model upstream from OOM-ing the router via an unexpectedly
    huge response body. ``None`` means unlimited (the previous behaviour).
    """
    req = urllib.request.Request(url, data=data, headers=dict(headers), method="POST")
    try:
        with _direct_open(req, timeout) as resp:
            if max_bytes is not None:
                # Read one byte more than the cap to detect overflow without
                # buffering the entire body. A legitimate body of exactly
                # max_bytes bytes reads max_bytes+1 chars and len == max_bytes,
                # so it is allowed; only len > max_bytes is an overflow.
                chunk = resp.read(max_bytes + 1)
                if len(chunk) > max_bytes:
                    raise RelayBackendError(
                        f"cloud response body exceeded {max_bytes} bytes"
                    )
                return chunk
            return resp.read()
    except RelayBackendError:
        raise
    except urllib.error.HTTPError as e:  # status carries no secret
        _raise_http_error(e, headers)
    except urllib.error.URLError as e:
        _log_transport_error(e, headers)
        raise _transport_failure(e) from None


def _urlopen_stream_transport(url: str, *, data: bytes,
                              headers: Mapping[str, str],
                              timeout: float):
    """Default streaming transport: POST and return the OPEN response.

    The caller iterates the response line-by-line (SSE events arrive as they
    are generated upstream) and closes it. Errors are sanitized exactly like
    :func:`_urlopen_transport` — the request object (which holds the auth
    header) is never stringified.
    """
    req = urllib.request.Request(url, data=data, headers=dict(headers), method="POST")
    try:
        return _direct_open(req, timeout)
    except urllib.error.HTTPError as e:  # status carries no secret
        _raise_http_error(e, headers)
    except urllib.error.URLError as e:
        _log_transport_error(e, headers)
        raise _transport_failure(e) from None


def _urlopen_prefill_transport(
    url: str,
    *,
    data: bytes,
    headers: Mapping[str, str],
    timeout: float,
) -> tuple[int, Mapping[str, str], bytes]:
    """Default prefill-offload transport returning ``(status, headers, body)``."""
    req = urllib.request.Request(url, data=data, headers=dict(headers), method="POST")
    try:
        with _direct_open(req, timeout) as resp:
            resp_headers = _extract_response_headers(getattr(resp, "headers", None))
            body = resp.read(_MAX_PREFILL_ACK_BYTES)
            status = int(getattr(resp, "status", 200))
            return status, resp_headers, body
    except RelayBackendError:
        raise
    except urllib.error.HTTPError as e:  # status carries no secret
        _raise_http_error(e, headers)
    except urllib.error.URLError as e:
        _log_transport_error(e, headers)
        raise _transport_failure(e) from None
    except http.client.HTTPException as e:
        _log_transport_error(e, headers)
        raise _transport_failure(e) from None


def _controlled_prefill_request(
    url: str,
    *,
    data: bytes,
    headers: Mapping[str, str],
    timeout: float,
    base_timeout: float,
    control: RequestControl,
) -> tuple[int, Dict[str, str], bytes]:
    """Run default prefill offload under ``RequestControl`` cancellation and deadlines."""
    response = _controlled_stream_open(
        url, data=data, headers=headers, timeout=timeout, control=control,
    )
    read_lock = threading.Lock()
    read_done = False
    deadline_interrupted = threading.Event()

    def close_response() -> None:
        _interrupt_response(response)

    timer: Optional[threading.Timer] = None

    def expire_read() -> None:
        with read_lock:
            if read_done:
                return
            deadline_interrupted.set()
        close_response()

    completed_cleanly = False
    try:
        control.set_upstream_close(close_response)
        deadline_seconds, deadline_kind = control.upstream_deadline()
        timer = threading.Timer(deadline_seconds, expire_read)
        timer.daemon = True
        timer.start()
        control.check_upstream()
        _set_response_timeout(response, _control_timeout(base_timeout, control))
        body = response.read(_MAX_PREFILL_ACK_BYTES)
        control.check_upstream()
        with read_lock:
            if deadline_interrupted.is_set():
                control.check_upstream()
                raise RequestDeadlineExceeded(deadline_kind)
            read_done = True
            completed_cleanly = True
        resp_headers = _extract_response_headers(getattr(response, "headers", None))
        status = int(getattr(response, "status", 200))
        return status, resp_headers, body
    except (OSError, TimeoutError, http.client.HTTPException) as exc:
        _interrupt_response(response)
        control.check_upstream()
        if deadline_interrupted.is_set():
            raise RequestDeadlineExceeded(deadline_kind) from None
        if is_relay_timeout(exc):
            raise RelayTimeoutError("model upstream request timed out") from None
        raise RelayBackendError("model upstream request failed") from None
    finally:
        with read_lock:
            read_done = True
            if not completed_cleanly or deadline_interrupted.is_set():
                _mark_response_discard(response)
        if timer is not None:
            timer.cancel()
        control.clear_upstream_close(close_response)
        _close_controlled_response(response)


# --------------------------------------------------------------------------- #
# genericity:T002 — optional GET /v1/models auto-derive for a local tier
# --------------------------------------------------------------------------- #
#: GET transport(url, *, headers, timeout) -> response body bytes. Distinct from
#: the POST-shaped `Transport` above (no request body).
DiscoveryTransport = Callable[..., bytes]

#: Default probe timeout — short and independent of the (possibly much longer)
#: relay/cloud request timeout, since this is a cheap startup discovery call.
_DEFAULT_DISCOVERY_TIMEOUT = 5.0


def _urlopen_get_transport(
    url: str, *, headers: Mapping[str, str], timeout: float
) -> bytes:
    """Default stdlib GET transport for ``/v1/models`` discovery."""
    req = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with _direct_open(req, timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        _raise_http_error(e, headers)
    except urllib.error.URLError as e:
        _log_transport_error(e, headers)
        raise _transport_failure(e) from None


def _models_endpoint(base_url: str) -> str:
    """``{base_url}/v1/models``, normalizing a base_url that may or may not
    already carry the ``/v1`` segment (mirrors :meth:`RelayBackend._endpoint`)."""
    base = base_url.rstrip("/")
    if not base.endswith(_OPENAI_VERSION_SEGMENT):
        base += _OPENAI_VERSION_SEGMENT
    return base + "/models"


def discover_single_model(
    tier: Tier,
    *,
    transport: Optional[DiscoveryTransport] = None,
    timeout: float = _DEFAULT_DISCOVERY_TIMEOUT,
) -> Tier:
    """Resolve ``tier.model`` from ``GET {base_url}/v1/models`` when it is unset.

    * ``tier.model`` already set, or a non-``local`` tier -> returned unchanged,
      no probe issued. **Explicit config always wins**; this is purely a local-
      serve convenience for a tier that never got a ``model =`` line.
    * Upstream reachable and advertises exactly ONE model -> the tier is
      returned with that id adopted as ``model`` (so the router forwards the
      served-model-name upstream instead of the capability alias — genericity:R001).
    * Upstream reachable but advertises ZERO or MORE THAN ONE model -> raises
      :class:`ConfigError` naming the tier, the URL, and the candidate ids: an
      ambiguous/empty catalog is a real misconfiguration the operator must
      resolve by setting ``model =`` explicitly — it must fail loudly at
      startup, not silently 404 (or route to the wrong model) on every request.
    * A NETWORK or parse failure (connection refused, timeout, DNS, non-JSON
      body, unexpected shape) -> **non-fatal**: the tier is returned unchanged
      (``model`` stays ``None``, a warning is printed to stderr) so a cold or
      still-booting local serve does not prevent the router from starting; the
      existing ``request.model`` fallback (the capability alias forwarded as-is)
      still applies for that tier until it is reachable.
    """
    if tier.model is not None or tier.privacy != PRIVACY_LOCAL:
        return tier

    url = _models_endpoint(tier.base_url)
    _transport = transport or _urlopen_get_transport
    try:
        raw = _transport(url, headers={}, timeout=timeout)
        data = json.loads(raw or b"{}")
    except Exception as exc:  # noqa: BLE001 - any transport/parse fault is non-fatal here
        print(
            f"[anvil-serving] tier {tier.id!r}: /v1/models auto-derive skipped "
            f"({type(exc).__name__}: {exc}); model stays unset for now (falls "
            f"back to forwarding the request's capability alias)",
            file=sys.stderr,
            flush=True,
        )
        return tier

    entries = data.get("data") if isinstance(data, Mapping) else None
    ids: List[str] = []
    if isinstance(entries, list):
        for e in entries:
            if isinstance(e, Mapping) and isinstance(e.get("id"), str) and e["id"]:
                ids.append(e["id"])

    if len(ids) != 1:
        raise ConfigError(
            f"tier {tier.id!r}: /v1/models at {url!r} advertised {len(ids)} "
            f"model(s) {ids!r}; auto-derive requires exactly one candidate. "
            f"Set model = \"<served-model-name>\" explicitly on this tier."
        )
    return replace(tier, model=ids[0])


class RelayBackend:
    """Relay an :class:`InternalRequest` to one configured local tier.

    Implements the :class:`~anvil_serving.router.internal.Backend` protocol:
    :meth:`generate` yields the completion as plain text deltas. A STREAMING
    request (``request.stream``) issues a real ``stream: true`` upstream call
    and yields the model's own deltas as they arrive (TTFT is genuinely
    upstream-bound); a non-streaming request keeps the buffered call, whose
    reply is split into deltas so the front door's streaming path stays
    multi-chunk. Custom buffered transports (hermetic tests) never engage the
    streaming path unless a ``stream_transport`` companion is injected.
    """

    def __init__(
        self,
        tier: Tier,
        *,
        env: Optional[Mapping[str, str]] = None,
        transport: Optional[Transport] = None,
        timeout: float = 120.0,
        max_response_bytes: Optional[int] = None,
        stream_transport: Optional[StreamTransport] = None,
        prefill_transport: Optional[PrefillTransport] = None,
    ):
        if tier.privacy != PRIVACY_LOCAL:
            raise ConfigError(
                f"RelayBackend requires a local tier; tier {tier.id!r} is "
                f"privacy={tier.privacy!r}"
            )
        if tier.dialect not in _SUPPORTED_DIALECTS:
            raise ConfigError(
                f"tier {tier.id!r}: RelayBackend cannot speak dialect {tier.dialect!r}"
            )

        environ: Mapping[str, str] = os.environ if env is None else env
        key = environ.get(tier.auth_env)

        self._tier = tier
        self._key = (key or "").strip()  # private; never logged, never in __repr__
        prefill_cfg = tier.prefill_offload
        if prefill_cfg is not None and prefill_cfg.enabled and prefill_cfg.auth_env:
            self._prefill_key = (environ.get(prefill_cfg.auth_env) or "").strip()
        else:
            self._prefill_key = self._key
        self._timeout = timeout
        self._max_response_bytes = max_response_bytes
        self._transport: Transport = transport or _urlopen_transport
        # Streaming seam. A caller-injected stream_transport always enables the
        # streaming path (hermetic tests); otherwise streaming engages only on
        # the DEFAULT buffered transport — a custom buffered transport implies
        # a hermetic/test setup that must stay off the network.
        self._stream_transport: Optional[StreamTransport] = stream_transport
        self._prefill_transport: PrefillTransport = (
            prefill_transport or _urlopen_prefill_transport
        )
        # Per-thread structured-result store: populated during generate() so the
        # response_view_factory (T012) and the dialect layer (#42) can read
        # finish_reason, tool calls, usage, and reasoning after the stream is drained.
        self._thread_local: threading.local = threading.local()

    # ------------------------------------------------------------------ #
    # Structured-result side channel (#42 / #52)
    # ------------------------------------------------------------------ #
    def get_last_structured(self) -> Optional[StructuredResult]:
        """Return the structured fields from the most recent ``generate()`` on this thread.

        Thread-safe: ``threading.local`` isolates per-request state so concurrent
        connections to the same backend never observe each other's result.
        Returns ``None`` before the first call or when the generate() stream was
        interrupted before reaching the structured-extraction point.
        """
        return getattr(self._thread_local, "last_result", None)

    def get_last_normalized_usage(self) -> Optional[TokenUsage]:
        """Observed metadata on this generator's thread, including interruption.

        The completion owner must copy this immutable snapshot before handing
        finalization to another thread. It never reconstructs wire usage.
        """
        return getattr(self._thread_local, "last_normalized_usage", None)

    def get_last_prefill_offload(self) -> Optional[Dict[str, Any]]:
        """Return metadata about the most recent prefill offload on this thread."""
        return getattr(self._thread_local, "last_prefill_offload", None)

    def _extract_structured(self, raw: bytes) -> StructuredResult:
        """Extract structured fields from the upstream response.

        Called inside ``generate()`` after the raw body is received, before text
        extraction. Never raises — parse failures return an empty
        :class:`~anvil_serving.router.internal.StructuredResult`.
        """
        try:
            data = json.loads(raw or b"{}")
        except (ValueError, TypeError):
            return StructuredResult()
        if not isinstance(data, Mapping):
            return StructuredResult()
        normalized = normalize_usage(data.get("usage"), self._tier.dialect)

        # Real token accounting, normalized to Anthropic wire names. None when
        # the upstream reported none (the dialects then keep their estimates).
        def _count(v: Any) -> Optional[int]:
            return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None

        def _usage_from(
            raw_usage: Any,
            in_key: str,
            out_key: str,
            *,
            cached: Any = None,
            reasoning: Any = None,
        ) -> Optional[Dict[str, int]]:
            if not isinstance(raw_usage, Mapping):
                return None
            i, o = _count(raw_usage.get(in_key)), _count(raw_usage.get(out_key))
            usage: Dict[str, int] = {}
            if i is not None:
                usage["input_tokens"] = i
            if o is not None:
                usage["output_tokens"] = o
            r = _count(reasoning)
            if r is not None:
                usage["reasoning_tokens"] = r
            c = _count(cached)
            if c is not None:
                usage["cache_read_input_tokens"] = c
            return usage or None

        if self._tier.dialect == DIALECT_ANTHROPIC:
            raw_usage = data.get("usage")
            cached = (raw_usage.get("cache_read_input_tokens")
                      if isinstance(raw_usage, Mapping) else None)
            usage = _usage_from(
                raw_usage, "input_tokens", "output_tokens", cached=cached
            )
            finish_reason = data.get("stop_reason")
            blocks = data.get("content") or []
            tool_calls: Optional[List[Dict[str, Any]]] = None
            if isinstance(blocks, list):
                tc_list = []
                for b in blocks:
                    if isinstance(b, Mapping) and b.get("type") == "tool_use":
                        tc_list.append({
                            "name": str(b.get("name") or ""),
                            "id": str(b.get("id") or ""),
                            "arguments": b.get("input"),  # already-parsed dict
                        })
                if tc_list:
                    tool_calls = tc_list
            return StructuredResult(
                finish_reason=finish_reason, tool_calls=tool_calls, usage=usage,
                normalized_usage=normalized,
            )

        # openai-compatible. vLLM (--enable-prompt-tokens-details) and other
        # engines report prefix-cache hits under prompt_tokens_details.
        raw_usage = data.get("usage")
        prompt_details = (
            raw_usage.get("prompt_tokens_details")
            if isinstance(raw_usage, Mapping)
            else None
        )
        completion_details = (
            raw_usage.get("completion_tokens_details")
            if isinstance(raw_usage, Mapping)
            else None
        )
        cached = (
            prompt_details.get("cached_tokens")
            if isinstance(prompt_details, Mapping)
            else None
        )
        reasoning_tokens = (
            completion_details.get("reasoning_tokens")
            if isinstance(completion_details, Mapping)
            else None
        )
        if reasoning_tokens is None and isinstance(raw_usage, Mapping):
            # SGLang reports this extension at usage.reasoning_tokens rather
            # than in OpenAI's completion_tokens_details object.
            reasoning_tokens = raw_usage.get("reasoning_tokens")
        usage = _usage_from(
            raw_usage,
            "prompt_tokens",
            "completion_tokens",
            cached=cached,
            reasoning=reasoning_tokens,
        )
        choices = data.get("choices") or []
        if not choices or not isinstance(choices[0], Mapping):
            return StructuredResult(usage=usage, normalized_usage=normalized)
        first = choices[0]
        finish_reason = first.get("finish_reason")
        message = first.get("message") or {}
        raw_tc = message.get("tool_calls") if isinstance(message, Mapping) else None
        reasoning = extract_reasoning_text(message)
        tool_calls = None
        if isinstance(raw_tc, list):
            tc_list = []
            for tc in raw_tc:
                if not isinstance(tc, Mapping):
                    continue
                fn = tc.get("function") or {}
                tc_list.append({
                    "name": str(fn.get("name") or ""),
                    "id": str(tc.get("id") or ""),
                    "arguments": fn.get("arguments") or "",  # JSON string
                })
            if tc_list:
                tool_calls = tc_list
        return StructuredResult(
            finish_reason=finish_reason,
            tool_calls=tool_calls,
            usage=usage,
            reasoning=reasoning,
            normalized_usage=normalized,
        )

    # ------------------------------------------------------------------ #
    # Backend protocol
    # ------------------------------------------------------------------ #
    usage_transport_boundary = True

    @owned_dispatch("internal")
    def generate(self, request: InternalRequest) -> Iterator[BackendDelta]:
        """Dispatch: true streaming upstream for a streaming request, else buffered.

        Streaming engages when the caller asked to stream (``request.stream``)
        AND either a ``stream_transport`` was injected (hermetic tests) or this
        backend is on the default urllib transport (production). A custom
        BUFFERED transport with no stream companion keeps the old buffered
        path so existing hermetic setups never touch the network.
        """
        # Reset before validation/eager transport and before a lazy buffered
        # generator is returned. A failed next request cannot reuse old usage
        # or stale prefill offload telemetry.
        self._thread_local.last_normalized_usage = normalize_usage(None, self._tier.dialect)
        self._thread_local.last_prefill_offload = None
        self._validate_request(request)
        control = request_control(request)
        if control is not None:
            control.check_upstream()
        if request.stream and (
            self._stream_transport is not None
            or self._transport is _urlopen_transport
        ):
            return self._generate_streaming(request)
        return self._generate_buffered(request)

    def _generate_buffered(self, request: InternalRequest) -> Iterator[BackendDelta]:
        url = self._endpoint()
        headers = self._headers(request)
        data = json.dumps(self._build_body(request)).encode("utf-8")
        control = request_control(request)
        if control is not None:
            control.start_upstream()
        self._maybe_run_prefill_offload(request, data, control)
        timeout = _control_timeout(self._timeout, control)
        from ..internal import usage_invocation
        invocation = usage_invocation(request)
        if invocation is not None:
            invocation.dispatch()
        response = None
        response_completed_cleanly = False
        try:
            # Pass max_bytes to the default _urlopen_transport (keyword-only).
            # Custom transports that do not accept max_bytes are called without it
            # so they remain backward-compatible; the post-read size guard below
            # still applies to their output.
            if self._transport is _urlopen_transport and control is not None:
                response = _controlled_stream_open(
                    url, data=data, headers=headers, timeout=timeout, control=control,
                )

                def close_response() -> None:
                    _interrupt_response(response)

                control.set_upstream_close(close_response)
                _set_response_timeout(response, _control_timeout(self._timeout, control))
                raw = (
                    response.read(self._max_response_bytes + 1)
                    if self._max_response_bytes is not None
                    else response.read()
                )
                if self._max_response_bytes is None or len(raw) <= self._max_response_bytes:
                    response_completed_cleanly = True
            elif self._transport is _urlopen_transport and self._max_response_bytes is not None:
                raw = self._transport(
                    url, data=data, headers=headers, timeout=timeout,
                    max_bytes=self._max_response_bytes,
                )
            else:
                raw = self._transport(url, data=data, headers=headers, timeout=timeout)
        except (OSError, TimeoutError) as exc:
            if control is not None:
                control.check_upstream()
            if isinstance(exc, urllib.error.URLError):
                # A custom transport may raise URLError directly (the default
                # _urlopen_transport already converts it, but this is the safety net).
                _log_transport_error(exc, headers)
            raise _transport_failure(exc) from None
        finally:
            if response is not None:
                if not response_completed_cleanly:
                    _mark_response_discard(response)
                if control is not None:
                    control.clear_upstream_close()
                _close_controlled_response(response)
        # Post-read cap for custom transports (or the default when they have
        # already returned the full body). Guards against a runaway response that
        # slipped past the read-cap in the transport layer.
        if self._max_response_bytes is not None and len(raw) > self._max_response_bytes:
            raise RelayBackendError(
                f"cloud response body exceeded max_response_bytes="
                f"{self._max_response_bytes} (tier={self._tier.id!r})"
            )
        if control is not None:
            control.check_upstream()
            control.note_activity("streaming")
        # Populate structured side channel BEFORE text extraction so the
        # thread-local is always set (even if _extract_text() raises). The
        # response_view_factory and dialect layer read this after the stream
        # is drained to build a live ResponseView (#42 / #52).
        self._thread_local.last_result = self._extract_structured(raw)
        self._thread_local.last_normalized_usage = self._thread_local.last_result.normalized_usage
        _note_usage(control, self._thread_local.last_result)
        text = self._extract_text(raw)
        for delta in split_into_deltas(text):
            yield delta

    def _generate_streaming(self, request: InternalRequest) -> Iterator[BackendDelta]:
        """True streaming relay: ``stream: true`` upstream, SSE parsed
        incrementally, REAL model deltas yielded as they arrive.

        The per-dialect assembler (:mod:`.sse`) accumulates ``finish_reason``,
        tool calls, usage, and reasoning alongside answer text; the thread-local structured
        result is populated once the stream ends, exactly like the buffered
        path, so the dialect renderers and the verify chain see identical
        shapes. If the upstream ignores ``stream: true`` (or a proxy buffered
        it away) and answers plain JSON, the body is parsed via the buffered
        extractors instead — behaviourally a non-streaming reply, never an
        error. The response is always closed, including on client disconnect
        (``GeneratorExit``).
        """
        url = self._endpoint()
        headers = self._headers(request)
        body = self._build_body(request)
        # Ask the upstream to stream. extra_body always wins (documented
        # precedence): an operator who explicitly pinned `stream`/`stream_options`
        # keeps their override.
        extra = self._tier.extra_body or {}
        if "stream" not in extra:
            body["stream"] = True
        if (
            self._tier.dialect == DIALECT_OPENAI
            and body.get("stream") is True
            and "stream_options" not in extra
        ):
            # Standard since 2024 on OpenAI-compatible servers (incl. vLLM /
            # SGLang): the final chunk carries the REAL usage block.
            body["stream_options"] = {"include_usage": True}
        data = json.dumps(body).encode("utf-8")
        control = request_control(request)
        if control is not None:
            control.start_upstream()
        self._maybe_run_prefill_offload(request, data, control)

        # Cleared up-front so a mid-stream interruption can never leave a STALE
        # result from a previous request on this thread.
        self._thread_local.last_result = None

        transport = self._stream_transport or _urlopen_stream_transport
        from ..internal import usage_invocation
        invocation = usage_invocation(request)
        if invocation is not None:
            invocation.dispatch()
        try:
            timeout = _control_timeout(self._timeout, control)
            resp = (
                _controlled_stream_open(
                    url, data=data, headers=headers, timeout=timeout, control=control,
                )
                if transport is _urlopen_stream_transport and control is not None
                else transport(url, data=data, headers=headers, timeout=timeout)
            )
        except RelayBackendError:
            raise
        except urllib.error.URLError as exc:
            # Safety net for injected transports (the default already converts).
            _log_transport_error(exc, headers)
            raise _transport_failure(exc) from None

        if control is not None:
            control.set_upstream_close(lambda: _interrupt_response(resp))

        def relay_response() -> Iterator[BackendDelta]:
            completed_cleanly = False
            try:
                resp_headers = getattr(resp, "headers", None)
                ctype = ""
                if resp_headers is not None:
                    ctype = str(resp_headers.get("Content-Type") or "").lower()
                if "text/event-stream" not in ctype:
                    # Upstream ignored stream:true — parse the plain JSON body
                    # with the buffered extractors (same result, no streaming).
                    if control is not None:
                        control.check_upstream()
                        _set_response_timeout(resp, _control_timeout(self._timeout, control))
                    raw = (
                        resp.read(self._max_response_bytes + 1)
                        if self._max_response_bytes is not None
                        else resp.read()
                    )
                    if (
                        self._max_response_bytes is not None
                        and len(raw) > self._max_response_bytes
                    ):
                        raise RelayBackendError(
                            f"cloud response body exceeded max_response_bytes="
                            f"{self._max_response_bytes} (tier={self._tier.id!r})"
                        )
                    if control is not None:
                        control.note_activity("streaming")
                    structured = self._extract_structured(raw)
                    self._thread_local.last_result = structured
                    self._thread_local.last_normalized_usage = structured.normalized_usage
                    _note_usage(control, structured)
                    if structured.reasoning:
                        yield ModelDelta(reasoning=structured.reasoning)
                    text = self._extract_text(raw)
                    yield from split_into_deltas(text)
                    completed_cleanly = True
                    return

                assembler = (
                    AnthropicStreamAssembler()
                    if self._tier.dialect == DIALECT_ANTHROPIC
                    else OpenAIStreamAssembler()
                )
                raw_stream = (
                    _BoundedLineReader(
                        resp, self._max_response_bytes, self._tier.id, control, self._timeout
                    )
                    if self._max_response_bytes is not None
                    else (_ControlledLineReader(resp, control, self._timeout) if control is not None else resp)
                )
                try:
                    for event, payload in iter_sse_events(raw_stream):
                        try:
                            delta = assembler.feed(event, payload)
                        except UpstreamStreamError:
                            raise RelayBackendError(
                                "model upstream stream reported an error"
                            ) from None
                        self._thread_local.last_normalized_usage = assembler.get_normalized_usage()
                        if delta:
                            yield delta
                    if not assembler.done:
                        raise RelayBackendError(
                            "model upstream stream ended before completion"
                        )
                    self._thread_local.last_result = assembler.result()
                    _note_usage(control, self._thread_local.last_result)
                    completed_cleanly = True
                finally:
                    # Generator close/error preserves already observed counts without
                    # publishing incomplete tool/reasoning data as a wire result.
                    self._thread_local.last_normalized_usage = assembler.get_normalized_usage()
            finally:
                if not completed_cleanly:
                    _mark_response_discard(resp)

        def close_response() -> None:
            if control is not None:
                control.clear_upstream_close()
            _close_controlled_response(resp)

        return _ClosingIterator(relay_response(), close_response)

    # ------------------------------------------------------------------ #
    # request construction (the auth-bearing seam the tests inspect)
    # ------------------------------------------------------------------ #
    def _endpoint_for_base(self, base_url: str) -> str:
        base = base_url.rstrip("/")
        if self._tier.dialect == DIALECT_ANTHROPIC:
            return base + _ANTHROPIC_PATH
        # openai-compatible: the Chat Completions API lives under /v1. The config
        # only checks for a scheme, so base_url may or may not already carry the
        # /v1 segment; normalize both forms (``https://api.openai.com`` and
        # ``https://api.openai.com/v1``) to ``…/v1/chat/completions`` so a bare
        # host doesn't 404 every request.
        if not base.endswith(_OPENAI_VERSION_SEGMENT):
            base += _OPENAI_VERSION_SEGMENT
        return base + _OPENAI_PATH

    def _endpoint(self) -> str:
        return self._endpoint_for_base(self._tier.base_url)

    def _build_headers(self, request: InternalRequest, key: str) -> Dict[str, str]:
        """Outbound auth plus the gateway-generated upstream request id."""
        headers = {"Content-Type": "application/json"}
        if self._tier.dialect == DIALECT_ANTHROPIC:
            headers["anthropic-version"] = _ANTHROPIC_VERSION
            if key:
                headers["x-api-key"] = key
        else:  # openai-compatible
            if key:
                headers["Authorization"] = f"Bearer {key}"
        gateway_request_id = safe_gateway_request_id(
            request_correlation(request).get("gateway_request_id")
        )
        if gateway_request_id is not None:
            headers["X-Request-Id"] = gateway_request_id
        return headers

    def _headers(self, request: InternalRequest) -> Dict[str, str]:
        """Outbound auth plus the gateway-generated upstream request id."""
        return self._build_headers(request, self._key)

    def _prefill_headers(
        self, request: InternalRequest, cfg: PrefillOffloadConfig
    ) -> Dict[str, str]:
        headers = self._build_headers(request, self._prefill_key)
        headers[cfg.header] = cfg.header_value
        return headers

    def _maybe_run_prefill_offload(
        self,
        request: InternalRequest,
        data: bytes,
        control: Optional[RequestControl],
    ) -> None:
        self._thread_local.last_prefill_offload = None
        cfg = self._tier.prefill_offload
        if cfg is None or not cfg.enabled:
            return
        body_bytes = len(data)
        if body_bytes < cfg.min_body_bytes:
            self._thread_local.last_prefill_offload = {
                "status": "skipped_min_bytes",
                "body_bytes": body_bytes,
            }
            return

        url = self._endpoint_for_base(cfg.base_url)
        headers = self._prefill_headers(request, cfg)
        base_timeout = cfg.timeout if cfg.timeout is not None else self._timeout
        timeout = _control_timeout(base_timeout, control)
        from ..internal import usage_invocation
        invocation = usage_invocation(request)
        if invocation is not None:
            invocation.dispatch()
        try:
            if self._prefill_transport is _urlopen_prefill_transport and control is not None:
                status, resp_headers, _resp_body = _controlled_prefill_request(
                    url,
                    data=data,
                    headers=headers,
                    timeout=timeout,
                    base_timeout=base_timeout,
                    control=control,
                )
            else:
                status, resp_headers, _resp_body = self._prefill_transport(
                    url,
                    data=data,
                    headers=headers,
                    timeout=timeout,
                )
        except BackendClientError:
            raise
        except (RelayBackendError, OSError, TimeoutError, http.client.HTTPException) as exc:
            if control is not None:
                control.check_upstream()
            if cfg.on_error == PREFILL_ON_ERROR_FAIL_CLOSED:
                if isinstance(exc, RelayBackendError):
                    raise
                if isinstance(exc, (urllib.error.URLError, http.client.HTTPException)):
                    _log_transport_error(exc, headers)
                raise _transport_failure(exc) from None
            self._thread_local.last_prefill_offload = {
                "status": "fallback_error",
                "body_bytes": body_bytes,
                "error": type(exc).__name__,
            }
            return

        if not 200 <= status < 300:
            if status in _CALLER_REJECTION_STATUSES:
                raise _client_rejection_error(status)
            if control is not None:
                control.check_upstream()
            if cfg.on_error == PREFILL_ON_ERROR_FAIL_CLOSED:
                raise RelayBackendError(
                    f"prefill upstream returned HTTP {status} (tier={self._tier.id!r})"
                )
            self._thread_local.last_prefill_offload = {
                "status": "fallback_status",
                "body_bytes": body_bytes,
                "http_status": status,
            }
            return

        if cfg.confirm_header is not None:
            normalized = {str(k).lower(): str(v) for k, v in resp_headers.items()}
            confirm_raw = normalized.get(cfg.confirm_header.lower())
            confirm_val = confirm_raw.strip().lower() if isinstance(confirm_raw, str) else ""
            if (
                confirm_raw is None
                or not confirm_val
                or confirm_val not in {"true", "1", "yes", cfg.header_value.strip().lower()}
            ):
                if control is not None:
                    control.check_upstream()
                if cfg.on_error == PREFILL_ON_ERROR_FAIL_CLOSED:
                    raise RelayBackendError(
                        f"prefill upstream did not confirm offload completion "
                        f"(tier={self._tier.id!r})"
                    )
                self._thread_local.last_prefill_offload = {
                    "status": "fallback_unconfirmed",
                    "body_bytes": body_bytes,
                }
                return

        if control is not None:
            control.check_upstream()
        self._thread_local.last_prefill_offload = {
            "status": "offloaded",
            "body_bytes": body_bytes,
        }

    def _build_body(self, request: InternalRequest) -> Dict[str, Any]:
        self._validate_request(request)
        # Prefer the tier's configured concrete provider model id over the capability
        # alias in request.model. A capability alias (e.g. "planning", "quick-edit")
        # forwarded verbatim to the upstream provider causes a 4xx rejection; the
        # tier's model field holds the real provider model name (close #43).
        upstream_model = self._tier.model or request.model

        # Wire fidelity for tool-carrying requests: the flattened
        # request.messages drop tools/tool_choice and the tool_use/tool_result
        # history an agent loop rides on. When the raw wire body carries tool
        # structure, forward it — verbatim when the caller's dialect matches
        # this tier's, translated otherwise. Tool-free requests keep the
        # original flattened body byte-identical (regression safety).
        raw: Mapping[str, Any] = (
            request.raw if isinstance(request.raw, Mapping) else {}
        )
        preserve_tools = (
            request.dialect in _SUPPORTED_DIALECTS and has_tool_artifacts(raw)
        )
        raw_messages = raw.get("messages")
        preserve_reasoning = (
            request.dialect == DIALECT_OPENAI
            and self._tier.dialect == DIALECT_OPENAI
            and isinstance(raw_messages, list)
            and any(
                isinstance(message, Mapping)
                and message.get("role") == "assistant"
                and any(isinstance(message.get(field), str) for field in REASONING_TEXT_FIELDS)
                for message in raw_messages
            )
        )
        # Wire fidelity for image/video requests:
        # the flattened request.messages keep only text, so an OCR/vision
        # request relayed from the flattened form silently loses the image the
        # caller sent — the tier then answers a text-only prompt and the
        # failure is invisible. SAME-DIALECT only: the raw messages are
        # forwarded verbatim (like the same-dialect tool path). Cross-dialect
        # image translation retains the historical flattened behavior. Video
        # translation fails closed because silently dropping temporal evidence
        # would turn a multimodal request into a misleading text-only answer.
        has_images = has_image_artifacts(raw)
        has_video = has_video_artifacts(raw)
        preserve_media = (
            request.dialect in _SUPPORTED_DIALECTS
            and request.dialect == self._tier.dialect
            and (has_images or has_video)
        )

        if self._tier.dialect == DIALECT_ANTHROPIC:
            # Anthropic's messages array is user/assistant only; the system
            # prompt rides the top-level `system` field.
            # preserve_media implies request.dialect == tier dialect, so it
            # always selects this verbatim branch, never the translated one.
            if preserve_media or (
                preserve_tools and request.dialect == DIALECT_ANTHROPIC
            ):
                raw_msgs = raw.get("messages")
                if isinstance(raw_msgs, list) and all(
                    isinstance(m, dict) and m.get("role") != "system"
                    for m in raw_msgs
                ):
                    msgs: List[Dict[str, Any]] = raw_msgs
                else:
                    msgs = [
                        m if isinstance(m, dict) else dict(m)
                        for m in raw_msgs or ()
                        if isinstance(m, Mapping) and m.get("role") != "system"
                    ]
            elif preserve_tools:
                msgs = openai_messages_to_anthropic(raw.get("messages"))
            else:
                msgs = [
                    {"role": m.role, "content": m.content}
                    for m in request.messages
                    if m.role != "system"
                ]
            body: Dict[str, Any] = {
                "model": upstream_model,
                "messages": msgs,
                "max_tokens": request.max_tokens or _DEFAULT_MAX_TOKENS,
                "stream": False,
            }
            if request.system:
                body["system"] = request.system
            if request.temperature is not None:
                body["temperature"] = request.temperature
            # Sampling fields (fx-sampling): only set when the caller actually sent
            # them, so a tool-free / sampling-field-free request still builds the
            # exact byte-identical body as before this change (regression pin —
            # test_tool_free_request_body_is_unchanged / test_extra_body_absent_body_unchanged).
            if request.top_p is not None:
                body["top_p"] = request.top_p
            if request.stop:
                body["stop_sequences"] = request.stop
            # top_k is Anthropic-only (no OpenAI equivalent); forward it same-dialect
            # only — never invented for a translated OpenAI-origin request.
            if request.dialect == DIALECT_ANTHROPIC and raw.get("top_k") is not None:
                body["top_k"] = raw["top_k"]
            if preserve_tools:
                if request.dialect == DIALECT_ANTHROPIC:
                    tools = raw.get("tools")
                    choice = raw.get("tool_choice")
                else:
                    tools = openai_tools_to_anthropic(raw.get("tools"))
                    choice = openai_tool_choice_to_anthropic(raw.get("tool_choice"))
                if tools:
                    body["tools"] = tools
                if choice is not None:
                    body["tool_choice"] = choice
            # genericity:T003 -- per-tier extra_body merged verbatim (e.g. a local
            # server's thinking-disable knob). Applied LAST so an operator who
            # explicitly configures a colliding key gets the override they asked
            # for; absent extra_body this is a no-op (no regression). This is also
            # the documented precedence for the sampling fields above: a tier's
            # extra_body_defaults are SOFT (the request wins); extra_body is the HARD override.
            self._apply_tier_extra_body(body)
            return body

        # openai-compatible: the system prompt rides as a role=system message.
        # preserve_media implies same-dialect (see above), so it always takes
        # this verbatim branch.
        if preserve_media or preserve_reasoning or (
            preserve_tools and request.dialect == DIALECT_OPENAI
        ):
            raw_msgs = raw.get("messages")
            if isinstance(raw_msgs, list) and all(isinstance(m, dict) for m in raw_msgs):
                msgs = raw_msgs
            else:
                msgs = [
                    m if isinstance(m, dict) else dict(m)
                    for m in raw_msgs or ()
                    if isinstance(m, Mapping)
                ]
        elif preserve_tools:
            msgs = anthropic_messages_to_openai(raw.get("messages"))
        else:
            msgs = [{"role": m.role, "content": m.content} for m in request.messages]
        # Forward request.system faithfully. The OpenAI dialect leaves the system
        # message IN messages (so it's already present); an Anthropic-origin
        # request carries the system prompt ONLY on `.system` (no system message),
        # and dropping it here would silently lose the instruction. Prepend it
        # unless a system message is already present (avoids duplication).
        if request.system and not any(
            (m.get("role") if isinstance(m, Mapping) else None) == "system"
            for m in msgs
        ):
            msgs = [{"role": "system", "content": request.system}, *msgs]
        body = {
            "model": upstream_model,
            "messages": msgs,
            "stream": False,
        }
        if request.max_tokens is not None:
            body["max_tokens"] = request.max_tokens
        if request.temperature is not None:
            body["temperature"] = request.temperature
        # Sampling fields (fx-sampling): only set when present -- see the
        # Anthropic branch above for the byte-identical-body rationale.
        if request.top_p is not None:
            body["top_p"] = request.top_p
        if request.stop:
            # OpenAI's wire form for a single stop string is the bare string, but
            # a list is always accepted, and InternalRequest.stop is already the
            # normalized list -- forward the list form, valid for 1..4 entries.
            body["stop"] = request.stop
        # presence_penalty / frequency_penalty are OpenAI-only (no Anthropic
        # equivalent); forward same-dialect only -- never invented for a
        # translated Anthropic-origin request.
        if request.dialect == DIALECT_OPENAI:
            if raw.get("presence_penalty") is not None:
                body["presence_penalty"] = raw["presence_penalty"]
            if raw.get("frequency_penalty") is not None:
                body["frequency_penalty"] = raw["frequency_penalty"]
            # vLLM and SGLang use this OpenAI-compatible extension for model
            # family controls such as Qwen's enable_thinking switch.  It must
            # survive a same-dialect relay just like response_format; dropping
            # it silently changes the model's generation policy behind the
            # router.  Keep the extension same-dialect-only and mapping-shaped
            # so cross-dialect requests cannot invent provider-specific fields.
            if isinstance(raw.get("chat_template_kwargs"), Mapping):
                body["chat_template_kwargs"] = dict(raw["chat_template_kwargs"])
            # reasoning_effort (gpt-oss / harmony): forward the CALLER's value verbatim, so it lands
            # in the body BEFORE _apply_tier_extra_body and thus OVERRIDES a tier's soft
            # extra_body_defaults reasoning_effort — this is what makes OpenClaw's per-message
            # reasoning selector actually take effect (a tier `extra_body` hard-override still wins).
            if raw.get("reasoning_effort") is not None:
                body["reasoning_effort"] = raw["reasoning_effort"]
            if "thinking_budget" in raw:
                body["thinking_budget"] = raw["thinking_budget"]
        if preserve_tools:
            if request.dialect == DIALECT_OPENAI:
                tools = raw.get("tools")
                choice = raw.get("tool_choice")
            else:
                tools = anthropic_tools_to_openai(raw.get("tools"))
                choice = anthropic_tool_choice_to_openai(raw.get("tool_choice"))
            if tools:
                body["tools"] = tools
            if choice is not None:
                body["tool_choice"] = choice
        # The stateless /v1/responses adapter normalizes its supported
        # ``text.format=json_schema`` surface to OpenAI's ``response_format``.
        # Preserve that wire field on an OpenAI-compatible tier; otherwise the
        # router silently degrades a requested structured response to prose.
        # Cross-dialect schema translation is intentionally out of scope.
        if request.dialect == DIALECT_OPENAI and isinstance(
            raw.get("response_format"), Mapping
        ):
            body["response_format"] = dict(raw["response_format"])
        # genericity:T003 -- see the Anthropic branch above for the rationale.
        # extra_body_defaults are SOFT (the request wins); extra_body is the HARD override.
        self._apply_tier_extra_body(body)
        if self._tier.thinking_budget_field is not None:
            self._translate_budget(request, body)
        elif "thinking_budget" in raw:
            # Operator overrides keep precedence, but cannot erase output headroom.
            _validate_relay_thinking_budget(body, body.get("max_tokens"))
        if self._tier.strip_reasoning_history and isinstance(body.get("messages"), list):
            messages = []
            changed = False
            for message in body["messages"]:
                if isinstance(message, Mapping) and message.get("role") == "assistant":
                    had_reasoning = any(key in message for key in REASONING_TEXT_FIELDS)
                    if had_reasoning:
                        changed = True
                        stripped = {
                            key: value for key, value in message.items()
                            if key not in REASONING_TEXT_FIELDS
                        }
                        if (
                            not stripped.get("content")
                            and not stripped.get("tool_calls")
                            and not stripped.get("function_call")
                            and not stripped.get("reasoning_details")
                        ):
                            continue
                        messages.append(stripped)
                        continue
                messages.append(message)
            if changed:
                body["messages"] = messages
        return body

    def _translate_budget(self, request: InternalRequest, body: Dict[str, Any]) -> None:
        """Normalize each total before applying precedence across aliases."""
        try:
            soft = validate_budget_layer(self._tier.extra_body_defaults or {})
            hard = validate_budget_layer(self._tier.extra_body or {})
        except ValueError as exc:
            raise BackendClientError(400, "invalid_request_error", str(exc)) from exc
        # Admission can supply a ceiling without the caller specifying an allowance.
        explicit = "max_tokens" in request.raw or "max_completion_tokens" in request.raw
        total = hard or (request.max_tokens if explicit else soft)
        if total is not None and self._tier.max_output_tokens is not None:
            total = min(total, self._tier.max_output_tokens)
        body.pop("max_completion_tokens", None)
        if total is not None:
            body["max_tokens"] = total
        if "thinking_budget" in body:
            _require_enabled_thinking(body)
            _validate_relay_thinking_budget(body, total)
            body[self._tier.thinking_budget_field] = body.pop("thinking_budget")

    def _validate_request(self, request: InternalRequest) -> None:
        """Reject unsupported translations and invalid controls before tier overrides."""
        raw: Mapping[str, Any] = (
            request.raw if isinstance(request.raw, Mapping) else {}
        )
        if self._tier.thinking_budget_field is not None:
            if (request.dialect != DIALECT_OPENAI or self._tier.dialect != DIALECT_OPENAI
                    or "_anvil_responses" in raw):
                raise BackendClientError(400, "invalid_request_error",
                                         "thinking budget translation requires an OpenAI chat request")
            try:
                caller_total = validate_budget_layer(raw)
            except ValueError as exc:
                raise BackendClientError(400, "invalid_request_error", str(exc)) from exc
            if any("thinking_budget" in layer for layer in
                   (raw, self._tier.extra_body_defaults or {}, self._tier.extra_body or {})):
                _require_enabled_thinking(raw)
            if "thinking_budget" in raw:
                _validate_relay_thinking_budget(raw, caller_total)
        elif "thinking_budget" in raw:
            if request.dialect != DIALECT_OPENAI or self._tier.dialect != DIALECT_OPENAI:
                raise BackendClientError(
                    400, "invalid_request_error", "cross-dialect thinking budgets are unsupported",
                )
            _validate_relay_thinking_budget(raw, request.max_tokens)
        if has_video_artifacts(raw) and request.dialect != self._tier.dialect:
            raise BackendClientError(
                400,
                "invalid_request_error",
                "cross-dialect video translation is unsupported",
            )

    def _apply_tier_extra_body(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """Apply the tier's SOFT defaults (request wins, via ``setdefault``) then the HARD
        ``extra_body`` (tier wins, via ``update``). A key present in both -> ``extra_body`` wins.
        This is what lets a tier set e.g. ``reasoning_effort`` as a DEFAULT that a caller (OpenClaw's
        reasoning selector) can override per request, without loosening the hard-override contract."""
        def thaw(value):
            if isinstance(value, Mapping):
                return {key: thaw(item) for key, item in value.items()}
            if isinstance(value, (list, tuple)):
                return [thaw(item) for item in value]
            return value

        for k, v in (self._tier.extra_body_defaults or {}).items():
            body.setdefault(k, thaw(v))
        body.update({k: thaw(v) for k, v in (self._tier.extra_body or {}).items()})
        return body

    def _extract_text(self, raw: bytes) -> str:
        """Extract the completion text from the provider's response bytes.

        Distinguishes two kinds of absent text:

        * **Structurally malformed** — a required field is absent or has the wrong
          type (e.g. ``"choices"`` key missing, ``choices[0]`` is not an object,
          ``"message"`` absent).  These raise :class:`RelayBackendError` rather
          than silently returning ``""`` so the verify gate sees an error/fallback
          instead of a spurious empty answer.  The structural detail is printed to
          stderr; the exception carries a sanitised, client-safe message.
        * **Legitimately empty** — the provider returned a well-formed response
          with no text content (e.g. ``"choices": []``, or ``"content": ""``).
          These return ``""`` — a valid completion with zero tokens.
        """
        try:
            data = json.loads(raw or b"{}")
        except (ValueError, TypeError) as e:
            raise RelayBackendError(f"model upstream returned non-JSON body: {e}") from None
        if not isinstance(data, Mapping):
            raise RelayBackendError("model upstream returned a non-object body")

        def _malformed(detail: str) -> RelayBackendError:
            print(
                f"[anvil-serving] local tier {self._tier.id!r}: malformed response: {detail}",
                file=sys.stderr,
                flush=True,
            )
            return RelayBackendError(
                f"model upstream returned a malformed response "
                f"(tier={self._tier.id!r}; see stderr for detail)"
            )

        if self._tier.dialect == DIALECT_ANTHROPIC:
            if "content" not in data:
                raise _malformed("'content' field absent") from None
            blocks = data["content"]
            if not isinstance(blocks, list):
                raise _malformed(
                    f"'content' is not a list (got {type(blocks).__name__!r})"
                ) from None
            # blocks == [] is a valid empty completion; filter for text blocks only.
            parts: List[str] = [
                str(b.get("text") or "")
                for b in blocks
                if isinstance(b, Mapping) and b.get("type") == "text"
            ]
            return "".join(parts)

        # openai-compatible
        if "choices" not in data:
            raise _malformed("'choices' field absent") from None
        choices = data["choices"]
        if not isinstance(choices, list):
            raise _malformed(f"'choices' is not a list (got {type(choices).__name__!r})") from None
        if not choices:
            return ""  # valid: server returned an empty candidate set (legitimately empty)
        first = choices[0]
        if not isinstance(first, Mapping):
            raise _malformed(f"choices[0] is not an object (got {type(first).__name__!r})") from None
        if "message" not in first:
            raise _malformed("choices[0] missing 'message' field") from None
        message = first["message"]
        if not isinstance(message, Mapping):
            raise _malformed(
                f"choices[0].message is not an object (got {type(message).__name__!r})"
            ) from None
        return str(message.get("content") or "")

    def __repr__(self) -> str:  # never leak the key
        return (
            f"RelayBackend(tier={self._tier.id!r}, dialect={self._tier.dialect!r}, "
            f"auth_env={self._tier.auth_env!r})"
        )
