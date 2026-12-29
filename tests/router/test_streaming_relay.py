"""True upstream streaming in RelayBackend/RelayBackend.

Hermetic: a fake stream_transport returns canned SSE bytes; no sockets. Pins:

* real per-chunk deltas come out AS THEY ARRIVE (not one buffered blob);
* the assembled StructuredResult (finish_reason / tool_calls / usage) matches
  the buffered path's shapes for both dialects;
* non-SSE responses (upstream ignored stream:true) fall back to the buffered
  parse; buffered custom transports never engage streaming;
* the request body carries stream:true (+ include_usage on OpenAI), with
  extra_body precedence preserved.
"""
from __future__ import annotations

import io
import json
import socket
import threading
from dataclasses import replace
from functools import partial

import pytest

from anvil_serving.router.backends.relay import (
    _UPSTREAM_POOL,
    _UpstreamConnectionPool,
    RelayBackend,
    RelayBackendError,
    RelayTimeoutError,
)
from anvil_serving.router.dialects.openai import OpenAIDialect
from anvil_serving.router.availability import AvailabilityResult
from anvil_serving.router.config import ReplicaIdentity, ReplicaMember, RouterConfig, Tier
from anvil_serving.router.front_door import make_server
from anvil_serving.router.serve import ReplicaRuntime, RoutingBackend
from anvil_serving.router.internal import BackendClientError, InternalRequest, Message
from anvil_serving.router.request_control import RequestControl
from tests.router.helpers import make_tier as _tier
from tests.router.test_backends import _CompletedPressure


def _request(stream: bool = True) -> InternalRequest:
    return InternalRequest(
        model="chat", messages=[Message("user", "hi")], max_tokens=64,
        stream=stream, dialect="openai",
    )


class FakeStreamResponse:
    """Line-iterable fake of an open urllib response."""

    def __init__(self, payload: bytes, ctype: str = "text/event-stream"):
        self._fp = io.BytesIO(payload)
        self.headers = {"Content-Type": ctype}
        self.closed = False

    def __iter__(self):
        return iter(self._fp)

    def read(self, n: int = -1) -> bytes:
        return self._fp.read(n)

    def close(self) -> None:
        self.closed = True


class FakeStreamTransport:
    def __init__(self, payload: bytes, ctype: str = "text/event-stream"):
        self.payload = payload
        self.ctype = ctype
        self.bodies = []
        self.response = None

    def __call__(self, url, *, data, headers, timeout):
        self.bodies.append(json.loads(data))
        self.response = FakeStreamResponse(self.payload, self.ctype)
        return self.response


def _openai_sse(*chunks: dict, done: bool = True) -> bytes:
    out = b"".join(
        b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks
    )
    if done:
        out += b"data: [DONE]\n\n"
    return out


# --------------------------------------------------------------------------- #
# SSE parser
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# OpenAI streaming
# --------------------------------------------------------------------------- #


def test_streaming_cancel_interrupts_the_open_socket_without_closing_generator():
    class Socket:
        def __init__(self):
            self.shutdowns = []

        def shutdown(self, how):
            self.shutdowns.append(how)

    class Response(FakeStreamResponse):
        def __init__(self):
            super().__init__(b"")
            self.socket = Socket()
            self.fp = type("FP", (), {"raw": type("Raw", (), {"_sock": self.socket})()})()

    response = Response()
    backend = RelayBackend(
        _tier("openai"), env={"EXAMPLE_KEY": "k"},
        stream_transport=lambda *args, **kwargs: response,
    )
    request = _request()
    control = RequestControl()
    request.raw["_anvil_control"] = control
    stream = backend.generate(request)
    control.cancel()
    assert response.socket.shutdowns == [socket.SHUT_RDWR]
    assert not response.closed
    stream.close()
    assert response.closed


# --------------------------------------------------------------------------- #
# Anthropic streaming
# --------------------------------------------------------------------------- #
def test_anthropic_streaming_deltas_tools_and_usage():
    events = [
        ("message_start", {"type": "message_start", "message": {
            "usage": {"input_tokens": 7, "output_tokens": 0}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": "Hi"}}),
        ("content_block_start", {"type": "content_block_start", "index": 1,
                                 "content_block": {"type": "tool_use",
                                                   "id": "toolu_1",
                                                   "name": "get_weather",
                                                   "input": {}}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 1,
                                 "delta": {"type": "input_json_delta",
                                           "partial_json": "{\"city\": \"Oa"}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 1,
                                 "delta": {"type": "input_json_delta",
                                           "partial_json": "kland\"}"}}),
        ("message_delta", {"type": "message_delta",
                           "delta": {"stop_reason": "tool_use"},
                           "usage": {"output_tokens": 9}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    payload = b"".join(
        b"event: " + name.encode() + b"\ndata: " + json.dumps(data).encode() + b"\n\n"
        for name, data in events
    )
    request = InternalRequest(
        model="chat", messages=[Message("user", "hi")], max_tokens=64,
        stream=True, dialect="anthropic",
    )
    backend = RelayBackend(_tier("anthropic"), env={"EXAMPLE_KEY": "k"},
                           stream_transport=FakeStreamTransport(payload))
    assert list(backend.generate(request)) == ["Hi"]
    s = backend.get_last_structured()
    assert s.finish_reason == "tool_use"
    (tc,) = s.tool_calls
    assert tc["arguments"] == {"city": "Oakland"}  # parsed dict, like buffered
    assert s.usage == {"input_tokens": 7, "output_tokens": 9}


# --------------------------------------------------------------------------- #
# gating / fallbacks / caps
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["buffered", "json-stream-fallback"])
def test_buffered_and_json_fallback_preserve_code_indentation(mode):
    text = (
        "def encode(plaintext, a, b):\n"
        " if not isinstance(plaintext, str):\n"
        "  raise TypeError('plaintext must be a string')\n"
        " return plaintext\n"
    )
    body = json.dumps({
        "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }).encode()
    if mode == "buffered":
        backend = RelayBackend(
            _tier("openai"), env={"EXAMPLE_KEY": "k"},
            transport=lambda url, **kwargs: body,
        )
        request = _request(stream=False)
    else:
        backend = RelayBackend(
            _tier("openai"), env={"EXAMPLE_KEY": "k"},
            stream_transport=FakeStreamTransport(body, ctype="application/json"),
        )
        request = _request(stream=True)

    assert "".join(backend.generate(request)) == text


@pytest.mark.parametrize(
    ("failure", "expected"),
    ((ConnectionResetError, RelayBackendError), (TimeoutError, RelayTimeoutError)),
)
def test_buffered_transport_classifies_reset_separately_from_timeout(failure, expected):
    def buffered(url, *, data, headers, timeout):
        raise failure("private-transport-detail")

    backend = RelayBackend(
        _tier("openai"), env={"EXAMPLE_KEY": "k"}, transport=buffered,
    )
    with pytest.raises(expected) as caught:
        list(backend.generate(_request(stream=False)))
    assert type(caught.value) is expected
    assert str(caught.value) in {
        "model upstream request failed", "model upstream request timed out",
    }
    assert "private-" not in str(caught.value)


# --------------------------------------------------------------------------- #
# End-to-end: relay backend -> get_last_structured -> OpenAI dialect.stream
# --------------------------------------------------------------------------- #
def test_openai_streaming_usage_flows_to_dialect_usage_chunk():
    """A live streaming request with include_usage yields a real-usage chunk.

    Proves the full path the #345 fix relies on: ``relay._generate_streaming``
    sets ``stream_options.include_usage`` upstream, the SSE assembler turns the
    upstream's trailing usage into ``StructuredResult.usage``, and
    ``OpenAIDialect.stream`` (via ``get_last_structured``) renders it as a final
    ``chat.completion.chunk`` carrying the REAL counts.
    """
    from anvil_serving.router.dialects.openai import OpenAIDialect

    payload = _openai_sse(
        {"choices": [{"index": 0, "delta": {"content": "ok"}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 2}},
    )
    backend = RelayBackend(_tier("openai"), env={"EXAMPLE_KEY": "k"},
                           stream_transport=FakeStreamTransport(payload))
    request = _request(stream=True)
    request.raw = {"stream": True, "stream_options": {"include_usage": True}}
    deltas = list(backend.generate(request))
    assert deltas == ["ok"]

    d = OpenAIDialect()
    chunks = b"".join(d.stream(request, deltas, get_structured=backend.get_last_structured)).decode()
    # Parse into chunk dicts.
    parsed = []
    for line in chunks.split("data: "):
        line = line.strip()
        if not line or line == "[DONE]":
            continue
        parsed.append(json.loads(line))
    # The final content chunk before [DONE] must carry the real usage.
    usage_chunks = [c for c in parsed if c.get("usage") is not None]
    assert len(usage_chunks) == 1
    # padding chunk
    assert parsed[-1]["choices"] == []
    assert usage_chunks[0]["usage"] == {
        "prompt_tokens": 12,
        "completion_tokens": 2,
        "total_tokens": 14,
    }


# --------------------------------------------------------------------------- #
# Qualified replica sets T009 — actual relay SSE terminal ownership
# --------------------------------------------------------------------------- #
class _ReplicaReadiness:
    def __init__(self, results: dict[str, AvailabilityResult]) -> None:
        self.results = results
        self.calls: list[str] = []

    def check_member(self, _tier, member_id: str) -> AvailabilityResult:
        self.calls.append(member_id)
        return self.results[member_id]


def _replica_stream_tier(strategy="round_robin"):
    return Tier(
        id="replica-stream",
        base_url="",
        dialect="openai",
        context_limit=200_000,
        privacy="local",
        tool_support=True,
        auth_env="EXAMPLE_KEY",
        model="concrete-model",
        health_path="/health",
        model_identity=True,
        replica_strategy=strategy,
        replicas=(
            ReplicaMember(
                "member-a", "http://127.0.0.1:32001/v1", "node-a",
                "resource-a", "qualification:a", max_concurrency=2,
            ),
            ReplicaMember(
                "member-b", "http://127.0.0.1:32002/v1", "node-a",
                "resource-b", "qualification:b", max_concurrency=2,
            ),
        ),
        replica_identity=ReplicaIdentity(
            model_revision="revision-1",
            engine_version="engine-1",
            image_digest="sha256:" + "1" * 64,
            config_fingerprint="sha256:" + "2" * 64,
        ),
    )


class _ReplicaStreamTransport:
    def __init__(self, responses: dict[str, object]) -> None:
        self.responses = responses
        self.calls: list[str] = []
        self.opened: list[object] = []

    def __call__(self, url, *, data, headers, timeout):
        member_id = "member-a" if ":32001/" in url else "member-b"
        self.calls.append(member_id)
        result = self.responses[member_id]
        if callable(result):
            result = result()
        if isinstance(result, BaseException):
            raise result
        self.opened.append(result)
        return result


class _BlockedSSEResponse(FakeStreamResponse):
    def __init__(self, first: tuple[bytes, ...], final: tuple[bytes, ...]) -> None:
        super().__init__(b"")
        self.first = first
        self.final = final
        self.first_sent = threading.Event()
        self.release = threading.Event()

    def __iter__(self):
        self.first_sent.set()
        yield from self.first
        assert self.release.wait(timeout=5)
        yield from self.final


class _TerminalSSEResponse(FakeStreamResponse):
    """Yield one complete SSE delta, then model an in-flight terminal error."""

    def __init__(self, error: BaseException) -> None:
        super().__init__(b"")
        self.error = error

    def __iter__(self):
        yield b'data: {"choices":[{"index":0,"delta":{"content":"one"}}]}\n'
        yield b"\n"
        raise self.error


def _ready(model: str = "concrete-model") -> AvailabilityResult:
    return AvailabilityResult(True, "ready", "identity_passed", model, model)


def _unready() -> AvailabilityResult:
    return AvailabilityResult(False, "unavailable", "member_unavailable")


def _replica_stream_routing(
    transport, readiness: _ReplicaReadiness, *, strategy="round_robin", buffered=False,
):
    tier = _replica_stream_tier(strategy)
    members = {
        member.id: RelayBackend(
            replace(tier, base_url=member.base_url, replicas=()),
            env={},
            **({"transport": transport} if buffered else {"stream_transport": transport}),
        )
        for member in tier.replicas
    }
    return tier, RoutingBackend(
        RouterConfig(tiers=(tier,), model_routes={"replica.stream": tier.id}),
        {tier.id: ReplicaRuntime(members)},
        availability=readiness,
    )


@pytest.fixture(params=("round_robin", "capacity"))
def replica_routing(request, monkeypatch):
    """Run the real terminal owner against both strategies, without metrics I/O."""
    from anvil_serving.router import serve as serve_module

    monkeypatch.setattr(serve_module, "ReplicaPressureCache", _CompletedPressure)
    return partial(_replica_stream_routing, strategy=request.param)


def _assert_replica_idle(routing, tier):
    snapshot = routing._admission.snapshot(tier.id)
    assert snapshot.active_requests == 0
    assert snapshot.member_active_requests == (("member-a", 0), ("member-b", 0))
    assert snapshot.active_requests == sum(count for _, count in snapshot.member_active_requests)


def _replica_stream_request() -> InternalRequest:
    request = _request(stream=True)
    request.model = "replica.stream"
    return request


def _count_real_member_releases(monkeypatch, routing: RoutingBackend) -> list[str]:
    """Count owner calls while retaining TierAdmission's real counters."""
    calls: list[str] = []
    acquire_member = routing._admission.acquire_member

    def counted_acquire(tier_id, readiness, pressure=None):
        lease = acquire_member(tier_id, readiness, pressure)
        if lease is None:
            return None
        release = lease.release

        def counted_release() -> None:
            calls.append(lease.member_id)
            release()

        lease.release = counted_release
        return lease

    monkeypatch.setattr(routing._admission, "acquire_member", counted_acquire)
    return calls


@pytest.mark.parametrize("path", ("/v1/chat/completions", "/v1/responses"))
def test_replica_front_door_disconnect_closes_selected_stream_once(
    monkeypatch, replica_routing, path,
):
    transport = _ReplicaStreamTransport({
        "member-a": lambda: FakeStreamResponse(_openai_sse(
            {"choices": [{"index": 0, "delta": {"content": "one"}}]},
        )),
        "member-b": lambda: FakeStreamResponse(_openai_sse()),
    })
    readiness = _ReplicaReadiness({"member-a": _ready(), "member-b": _ready()})
    tier, routing = replica_routing(transport, readiness)
    releases = _count_real_member_releases(monkeypatch, routing)
    server = make_server(
        "127.0.0.1", 0, routing, model_routes=("replica.stream",)
    )
    handler = server.RequestHandlerClass
    original_end_headers = handler.end_headers

    class _DisconnectedWFile:
        def __init__(self, wrapped) -> None:
            self._wrapped = wrapped

        def write(self, _payload) -> None:
            raise BrokenPipeError("synthetic client disconnect")

        def __getattr__(self, name):
            return getattr(self._wrapped, name)

    def arm_disconnect(self) -> None:
        original_end_headers(self)
        self.wfile = _DisconnectedWFile(self.wfile)

    handler.end_headers = arm_disconnect
    server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    server_thread.start()
    try:
        host, port = server.server_address[:2]
        with socket.create_connection((host, port), timeout=5) as raw_socket:
            request_body = {
                "model": "replica.stream",
                "stream": True,
            }
            if path == "/v1/responses":
                request_body["input"] = "hi"
            else:
                request_body["messages"] = [{"role": "user", "content": "hi"}]
            body = json.dumps(request_body).encode("utf-8")
            raw_socket.sendall(
                f"POST {path} HTTP/1.1\r\n".encode("ascii")
                + b"Host: 127.0.0.1\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                + body
            )
            while raw_socket.recv(4096):
                pass
    finally:
        handler.end_headers = original_end_headers
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)

    assert not server_thread.is_alive()
    assert transport.calls == ["member-a"]
    assert routing._admission.snapshot(tier.id).active_requests == 0
    assert releases == ["member-a"]
    _assert_replica_idle(routing, tier)


# --------------------------------------------------------------------------- #
# Upstream HTTP/1.1 keep-alive connection pool & large-message pass-through
# --------------------------------------------------------------------------- #


class _LoopbackKeepAliveUpstream:
    """Deterministic HTTP/1.1 loopback server for keep-alive pool tests."""

    def __init__(
        self,
        *,
        mode: str = "sse",
        drop_second_on_same_conn: bool = False,
        drop_all: bool = False,
        hold_after_first_chunk: bool = False,
    ) -> None:
        self.mode = mode
        self.drop_second_on_same_conn = drop_second_on_same_conn
        self.drop_all = drop_all
        self.hold_after_first_chunk = hold_after_first_chunk
        self.accepted_peers: list[tuple[str, int]] = []
        self.request_peers: list[tuple[str, int]] = []
        self.received_bodies: list[bytes] = []
        self.release_hold = threading.Event()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._active_sockets: list[socket.socket] = []
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(16)
        self._listener.settimeout(0.05)
        self.host, self.port = self._listener.getsockname()
        self._threads: list[threading.Thread] = []
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/v1"

    @property
    def pool_key(self) -> tuple[str, str, int]:
        return ("http", self.host, self.port)

    def __enter__(self) -> "_LoopbackKeepAliveUpstream":
        _UPSTREAM_POOL.clear()
        self._accept_thread.start()
        return self

    def __exit__(self, *_args) -> None:
        self._stop.set()
        self.release_hold.set()
        _UPSTREAM_POOL.clear()
        self.close_active_peers()
        try:
            self._listener.close()
        except OSError:
            pass
        self._accept_thread.join(timeout=3)
        for thread in self._threads:
            thread.join(timeout=3)

    def close_active_peers(self) -> None:
        with self._lock:
            sockets = list(self._active_sockets)
        for conn in sockets:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, peer = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with self._lock:
                self.accepted_peers.append(peer)
                self._active_sockets.append(conn)
            worker = threading.Thread(
                target=self._serve_connection, args=(conn, peer), daemon=True,
            )
            self._threads.append(worker)
            worker.start()

    @staticmethod
    def _read_http_request(conn: socket.socket) -> bytes | None:
        buf = bytearray()
        conn.settimeout(0.5)
        while b"\r\n\r\n" not in buf:
            try:
                chunk = conn.recv(65536)
            except TimeoutError:
                if not buf:
                    continue
                return None
            except OSError:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        header_end = buf.index(b"\r\n\r\n")
        header_text = buf[:header_end].decode("iso-8859-1")
        content_length = 0
        for line in header_text.split("\r\n")[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                if name.strip().lower() == "content-length":
                    content_length = int(value.strip())
        body_start = header_end + 4
        while len(buf) - body_start < content_length:
            try:
                chunk = conn.recv(65536)
            except OSError:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf[body_start:body_start + content_length])

    @staticmethod
    def _encode_chunk(payload: bytes) -> bytes:
        return f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n"

    def _serve_connection(self, conn: socket.socket, peer: tuple[str, int]) -> None:
        requests_on_conn = 0
        try:
            while not self._stop.is_set():
                body = self._read_http_request(conn)
                if body is None:
                    break
                requests_on_conn += 1
                with self._lock:
                    self.request_peers.append(peer)
                    self.received_bodies.append(body)
                if self.drop_all or (
                    self.drop_second_on_same_conn and requests_on_conn == 2
                ):
                    break
                if self.mode == "buffered":
                    payload = json.dumps({
                        "choices": [{
                            "message": {"content": f"reply-{len(self.request_peers)}"},
                            "finish_reason": "stop",
                        }],
                        "usage": {"prompt_tokens": 4, "completion_tokens": 1},
                    }).encode("utf-8")
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        b"Connection: keep-alive\r\n"
                        + f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii")
                        + payload
                    )
                else:
                    first_chunk = _openai_sse(
                        {"choices": [{"index": 0, "delta": {"content": "hello"}}]},
                        done=False,
                    )
                    tail_chunk = _openai_sse(
                        {"choices": [{"index": 0, "delta": {"content": " world"}}]},
                        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                        {"choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 2}},
                        done=True,
                    )
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: text/event-stream\r\n"
                        b"Transfer-Encoding: chunked\r\n"
                        b"Connection: keep-alive\r\n\r\n"
                        + self._encode_chunk(first_chunk)
                    )
                    if self.hold_after_first_chunk:
                        if not self.release_hold.wait(timeout=2.0):
                            break
                        if self._stop.is_set():
                            break
                    conn.sendall(self._encode_chunk(tail_chunk) + b"0\r\n\r\n")
        except OSError:
            pass
        finally:
            with self._lock:
                if conn in self._active_sockets:
                    self._active_sockets.remove(conn)
            try:
                conn.close()
            except OSError:
                pass


def _controlled_request(*, stream: bool) -> InternalRequest:
    req = _request(stream=stream)
    req.raw["_anvil_control"] = RequestControl()
    return req


@pytest.mark.parametrize("mode", ["buffered", "sse"])
def test_keepalive_pool_reuses_single_tcp_connection_across_sequential_requests(mode):
    stream = mode == "sse"
    with _LoopbackKeepAliveUpstream(mode=mode) as upstream:
        tier = replace(_tier("openai"), base_url=upstream.base_url)
        backend = RelayBackend(tier, env={"EXAMPLE_KEY": "k"})

        first = "".join(backend.generate(_controlled_request(stream=stream)))
        assert _UPSTREAM_POOL.idle_count(upstream.pool_key) == 1
        second = "".join(backend.generate(_controlled_request(stream=stream)))
        assert _UPSTREAM_POOL.idle_count(upstream.pool_key) == 1

        if stream:
            assert first == "hello world"
            assert second == "hello world"
        else:
            assert first == "reply-1"
            assert second == "reply-2"

        assert len(upstream.accepted_peers) == 1
        assert len(upstream.request_peers) == 2
        assert upstream.request_peers[0] == upstream.request_peers[1]

        # close_upstream_pool() must drain and close idle sockets cleanly.
        from anvil_serving.router.backends.relay import close_upstream_pool
        close_upstream_pool()
        assert _UPSTREAM_POOL.idle_count(upstream.pool_key) == 0


def test_keepalive_pool_reconnects_when_peer_closes_idle_connection():
    with _LoopbackKeepAliveUpstream(mode="buffered") as upstream:
        tier = replace(_tier("openai"), base_url=upstream.base_url)
        backend = RelayBackend(tier, env={"EXAMPLE_KEY": "k"})

        assert "".join(backend.generate(_controlled_request(stream=False))) == "reply-1"
        assert _UPSTREAM_POOL.idle_count(upstream.pool_key) == 1

        # Peer closes the idle keep-alive socket before the next request.
        upstream.close_active_peers()
        assert "".join(backend.generate(_controlled_request(stream=False))) == "reply-2"
        assert len(upstream.accepted_peers) == 2
        assert upstream.request_peers[0] != upstream.request_peers[1]


def test_keepalive_pool_never_replays_post_on_midflight_remote_disconnect():
    with _LoopbackKeepAliveUpstream(
        mode="buffered", drop_second_on_same_conn=True,
    ) as upstream:
        tier = replace(_tier("openai"), base_url=upstream.base_url)
        backend = RelayBackend(tier, env={"EXAMPLE_KEY": "k"})

        # First request establishes and pools a healthy keep-alive connection.
        assert "".join(backend.generate(_controlled_request(stream=False))) == "reply-1"
        assert _UPSTREAM_POOL.idle_count(upstream.pool_key) == 1

        # Second POST checks out the pooled socket; server drops it after receiving
        # the request. Because POST is non-idempotent, _controlled_stream_open must
        # fail closed rather than replaying the POST body, and discard the socket.
        with pytest.raises(RelayBackendError, match="model upstream request failed"):
            list(backend.generate(_controlled_request(stream=False)))
        assert _UPSTREAM_POOL.idle_count(upstream.pool_key) == 0
        assert len(upstream.accepted_peers) == 1
        assert len(upstream.request_peers) == 2
        assert upstream.request_peers[0] == upstream.request_peers[1]

        # Next request opens a fresh TCP connection and succeeds cleanly.
        assert "".join(backend.generate(_controlled_request(stream=False))) == "reply-3"
        assert len(upstream.accepted_peers) == 2
        assert upstream.request_peers[2] != upstream.request_peers[0]

    # A fresh connection that drops before headers must NOT be retried.
    with _LoopbackKeepAliveUpstream(mode="buffered", drop_all=True) as failing:
        tier = replace(_tier("openai"), base_url=failing.base_url)
        backend = RelayBackend(tier, env={"EXAMPLE_KEY": "k"})
        with pytest.raises(RelayBackendError, match="model upstream request failed"):
            list(backend.generate(_controlled_request(stream=False)))
        assert len(failing.accepted_peers) == 1
        assert len(failing.request_peers) == 1


@pytest.mark.parametrize("cancel_before_close", [False, True])
def test_unconsumed_or_cancelled_stream_discards_socket_instead_of_pooling(
    cancel_before_close,
):
    with _LoopbackKeepAliveUpstream(
        mode="sse", hold_after_first_chunk=True,
    ) as upstream:
        tier = replace(_tier("openai"), base_url=upstream.base_url)
        backend = RelayBackend(tier, env={"EXAMPLE_KEY": "k"})

        req = _controlled_request(stream=True)
        control = req.raw["_anvil_control"]
        stream = backend.generate(req)
        assert next(stream) == "hello"
        if cancel_before_close:
            control.cancel()
        stream.close()

        assert _UPSTREAM_POOL.idle_count(upstream.pool_key) == 0

        # Next request must open a fresh TCP connection rather than reusing the aborted one.
        upstream.hold_after_first_chunk = False
        upstream.release_hold.set()
        assert "".join(backend.generate(_controlled_request(stream=True))) == "hello world"
        assert len(upstream.accepted_peers) == 2
        assert upstream.request_peers[0] != upstream.request_peers[1]


def test_upstream_connection_pool_enforces_ttl_and_per_origin_bound():
    now = [100.0]
    pool = _UpstreamConnectionPool(
        max_idle_per_origin=2, max_total_idle=4, idle_ttl_seconds=10.0,
        clock=lambda: now[0],
    )

    class _FakeConn:
        def __init__(self, name: str) -> None:
            self.name = name
            self.sock = object()
            self._HTTPConnection__state = "Idle"
            self._HTTPConnection__response = None
            self.timeout = 5.0
            self.closed = False

        def close(self) -> None:
            self.closed = True
            self.sock = None

    c1, c2, c3 = _FakeConn("c1"), _FakeConn("c2"), _FakeConn("c3")
    key = ("http", "127.0.0.1", 39999)
    pool.release(key, c1)
    pool.release(key, c2)
    pool.release(key, c3)
    # c1 evicted (oldest) when cap=2 exceeded.
    assert c1.closed
    assert not c2.closed and not c3.closed
    assert pool.idle_count(key) == 2

    # Advance past TTL: both remaining idle connections must be evicted on acquire.
    now[0] += 11.0
    fresh, from_pool = pool.acquire("http", "127.0.0.1", 39999, 5.0)
    assert not from_pool
    assert c2.closed and c3.closed
    assert pool.idle_count(key) == 0
    fresh.close()


def test_large_openai_passthrough_avoids_copying_and_uses_compact_json():
    large_chunk = "A" * 200_000
    raw_messages = [
        {"role": "system", "content": "You are a large-context assistant."},
        *[
            {"role": "user", "content": f"segment-{idx}:{large_chunk}"}
            for idx in range(8)
        ],
        {
            "role": "assistant",
            "content": "Checking tool output.",
            "reasoning_content": "step-by-step analysis",
            "tool_calls": [{
                "id": "call_large_1",
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path":"a.py"}'},
            }],
        },
        {"role": "tool", "tool_call_id": "call_large_1", "content": "ok"},
    ]
    raw_payload = {
        "model": "chat",
        "messages": raw_messages,
        "tools": [{
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object"}},
        }],
        "stream": False,
    }
    request = OpenAIDialect().parse_request(raw_payload)
    tier = _tier("openai")
    captured: list[bytes] = []

    def capture_transport(url, *, data, headers, timeout):
        captured.append(data)
        return json.dumps({
            "choices": [{"message": {"content": "done"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 400_000, "completion_tokens": 1},
        }).encode("utf-8")

    backend = RelayBackend(tier, env={"EXAMPLE_KEY": "k"}, transport=capture_transport)
    built = backend._build_body(request)

    # Zero-copy pass-through for OpenAI-to-OpenAI when strip_reasoning_history is False.
    assert built["messages"] is raw_messages
    for idx, msg in enumerate(raw_messages):
        assert built["messages"][idx] is msg

    assert "".join(backend.generate(request)) == "done"
    assert len(captured) == 1
    assert len(captured[0]) > 1_600_000
    assert captured[0] == json.dumps(built).encode("utf-8")

    # When strip_reasoning_history=True, only mutated assistant messages are copied;
    # raw_messages and its dicts remain untouched.
    stripping_backend = RelayBackend(
        replace(tier, strip_reasoning_history=True),
        env={"EXAMPLE_KEY": "k"},
        transport=capture_transport,
    )
    stripped_body = stripping_backend._build_body(request)
    assert stripped_body["messages"] is not raw_messages
    assert stripped_body["messages"][0] is raw_messages[0]
    assert stripped_body["messages"][1] is raw_messages[1]
    assert "reasoning_content" not in stripped_body["messages"][9]
    assert "reasoning_content" in raw_messages[9]

    # Prepending request.system when no system message exists must not mutate raw_messages.
    no_sys_messages = raw_messages[1:]
    req_no_sys = InternalRequest(
        model="chat",
        messages=[Message("user", "hi")],
        system="Injected system prompt",
        dialect="openai",
        raw={
            "model": "chat",
            "messages": no_sys_messages,
            "tools": raw_payload["tools"],
        },
    )
    with_sys = backend._build_body(req_no_sys)
    assert with_sys["messages"] is not no_sys_messages
    assert with_sys["messages"][0] == {"role": "system", "content": "Injected system prompt"}
    assert with_sys["messages"][1] is no_sys_messages[0]
    assert len(no_sys_messages) == len(raw_messages) - 1


@pytest.mark.parametrize("stream", (True, False))
@pytest.mark.parametrize("with_tools", (False, True))
def test_opt_in_thinking_budget_stream_and_buffered_wire(stream, with_tools):
    request_body = {
        "model": "llm.primary",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": stream, "thinking_budget": 4, "max_tokens": 16,
        "reasoning_effort": "high",
        "chat_template_kwargs": {"enable_thinking": True},
    }
    if with_tools:
        request_body["tools"] = [{"type": "function", "function": {
            "name": "budget_probe", "parameters": {
                "type": "object",
                "properties": {"thinking_budget": {"type": "integer"}}}}}]
        request_body["tool_choice"] = {
            "type": "function", "function": {"name": "budget_probe"}}
        request_body["response_format"] = {
            "type": "json_schema", "json_schema": {
                "name": "budget_probe", "schema": {
                    "type": "object",
                    "properties": {"thinking_budget": {"type": "integer"}}}}}
    tier = replace(_tier("openai"), thinking_budget_field="thinking_token_budget")
    if stream:
        transport = FakeStreamTransport(_openai_sse(
            {"choices": [{"index": 0, "delta": {"content": "ok"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ))
        backend = RelayBackend(tier, env={"EXAMPLE_KEY": "k"},
                               stream_transport=transport)
    else:
        captured = []

        def transport(url, *, data, headers, timeout):
            captured.append(json.loads(data))
            return json.dumps({
                "choices": [{"message": {"content": "ok"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }).encode()

        backend = RelayBackend(tier, env={"EXAMPLE_KEY": "k"},
                               transport=transport)
    request = OpenAIDialect().parse_request(request_body)
    assert "".join(backend.generate(request)) == "ok"
    upstream = transport.bodies[0] if stream else captured[0]
    assert upstream["model"] == "concrete-model"
    assert upstream["thinking_token_budget"] == 4
    assert upstream["max_tokens"] == 16
    assert "thinking_budget" not in upstream and "max_completion_tokens" not in upstream
    assert upstream["stream"] is stream
    assert upstream["reasoning_effort"] == "high"
    assert upstream["chat_template_kwargs"] == {"enable_thinking": True}
    if with_tools:
        assert upstream["tools"] == request_body["tools"]
        assert upstream["tool_choice"] == request_body["tool_choice"]
        assert upstream["response_format"] == request_body["response_format"]


def test_opt_in_streaming_operator_only_budget_normalizes_total_alias():
    transport = FakeStreamTransport(_openai_sse(
        {"choices": [{"index": 0, "delta": {"content": "ok"}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ))
    tier = replace(_tier("openai"), thinking_budget_field="thinking_token_budget",
                   extra_body_defaults={"thinking_budget": 8})
    backend = RelayBackend(tier, env={"EXAMPLE_KEY": "k"},
                           stream_transport=transport)
    request = OpenAIDialect().parse_request({
        "model": "llm.primary",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True, "max_completion_tokens": 32,
    })
    assert list(backend.generate(request)) == ["ok"]
    upstream = transport.bodies[0]
    assert upstream["thinking_token_budget"] == 8
    assert upstream["max_tokens"] == 32
    assert "thinking_budget" not in upstream and "max_completion_tokens" not in upstream


def test_opt_in_streaming_rejects_invalid_caller_before_transport():
    transport = FakeStreamTransport(_openai_sse(
        {"choices": [{"index": 0, "delta": {"content": "ok"}}]}))
    tier = replace(_tier("openai"), thinking_budget_field="thinking_token_budget",
                   extra_body={"thinking_budget": 8, "max_tokens": 32})
    backend = RelayBackend(tier, env={"EXAMPLE_KEY": "k"},
                           stream_transport=transport)
    request = OpenAIDialect().parse_request({
        "model": "llm.primary",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True, "max_tokens": 32, "thinking_budget": 0,
    })
    with pytest.raises(BackendClientError) as error:
        list(backend.generate(request))
    assert error.value.status == 400
    assert not transport.bodies and transport.response is None
