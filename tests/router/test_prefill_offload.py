"""Unit and loopback integration tests for optional tier prefill_offload."""
from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import threading
import urllib.error

import pytest

from anvil_serving.router import route_updates
from anvil_serving.router.backends.relay import (
    RelayBackend,
    RelayBackendError,
)
from anvil_serving.router.config import (
    ConfigError,
    PrefillOffloadConfig,
    load_bytes,
)
from anvil_serving.router.internal import BackendClientError, InternalRequest, Message
from anvil_serving.router.serve import build_server
from tests.router.helpers import make_tier


def _delta_text(delta) -> str:
    return delta if isinstance(delta, str) else getattr(delta, "text", "") or ""


def _toml(tier_extra: str = "", offload_block: str = "") -> bytes:
    return (
        f"""
[router]
relay_timeout = 30.0

[[router.tiers]]
id = "decode"
base_url = "http://127.0.0.1:39211/v1"
dialect = "openai"
context_limit = 131072
privacy = "local"
tool_support = true
auth_env = "DECODE_KEY"
model = "test-model"
{tier_extra}
{offload_block}

[router.model_routes]
"llm.bench" = "decode"
""".strip()
        .encode("utf-8")
    )


def _make_offload_tier(
    *,
    min_body_bytes: int = 0,
    confirm_header: str | None = "X-Flare-Prefill-Complete",
    on_error: str = "decode_local",
    auth_env: str | None = None,
    enabled: bool = True,
):
    base = make_tier("openai")
    return base.__class__(
        **{
            **base.__dict__,
            "base_url": "http://127.0.0.1:39211/v1",
            "prefill_offload": PrefillOffloadConfig(
                base_url="http://127.0.0.1:39210/v1",
                header="X-Flare-Prefill-Only",
                enabled=enabled,
                header_value="true",
                confirm_header=confirm_header,
                min_body_bytes=min_body_bytes,
                timeout=5.0,
                on_error=on_error,
                auth_env=auth_env,
            ),
        }
    )


def _request(prompt: str = "hello world", stream: bool = False) -> InternalRequest:
    return InternalRequest(
        model="llm.bench",
        messages=[Message("user", prompt)],
        max_tokens=32,
        stream=stream,
        dialect="openai",
    )


class _FakeStreamResponse:
    def __init__(self, chunks: list[dict], content_type: str = "text/event-stream"):
        payload = b"".join(b"data: " + json.dumps(c).encode("utf-8") + b"\n\n" for c in chunks)
        payload += b"data: [DONE]\n\n"
        self._fp = io.BytesIO(payload)
        self.headers = {"Content-Type": content_type}
        self.closed = False

    def __iter__(self):
        return iter(self._fp)

    def read(self, n: int = -1) -> bytes:
        return self._fp.read(n)

    def close(self) -> None:
        self.closed = True


def test_config_parses_prefill_offload_with_defaults():
    cfg = load_bytes(
        _toml(
            offload_block="""
[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:39210/v1"
header = "X-Prefill-Only"
"""
        )
    )
    tier = cfg.tier("decode")
    assert tier.prefill_offload is not None
    assert tier.prefill_offload.base_url == "http://127.0.0.1:39210/v1"
    assert tier.prefill_offload.header == "X-Prefill-Only"
    assert tier.prefill_offload.enabled is True
    assert tier.prefill_offload.header_value == "true"
    assert tier.prefill_offload.confirm_header is None
    assert tier.prefill_offload.min_body_bytes == 8192
    assert tier.prefill_offload.timeout is None
    assert tier.prefill_offload.on_error == "decode_local"
    assert tier.prefill_offload.auth_env is None


def test_config_parses_prefill_offload_disabled():
    cfg = load_bytes(
        _toml(
            offload_block="""
[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:39210/v1"
header = "X-Prefill-Only"
enabled = false
"""
        )
    )
    assert cfg.tier("decode").prefill_offload.enabled is False


@pytest.mark.parametrize(
    "block",
    [
        """
[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:39210/v1"
header = "X-Prefill-Only"
unknown_key = true
""",
        """
[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:39210/v1"
header = "X-Prefill-Only"
enabled = "false"
""",
        """
[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:39210/v1"
header = "X-Prefill-Only"
enabled = 0
""",
        """
[router.tiers.prefill_offload]
base_url = "http://localhost:39210/v1"
header = "X-Prefill-Only"
""",
        """
[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:39211/v1"
header = "X-Prefill-Only"
""",
        """
[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:39210/v1"
header = "Bad Header Name"
""",
        """
[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:39210/v1"
header = "X-Prefill-Only"
header_value = "line1\\nline2"
""",
        """
[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:39210/v1"
header = "X-Prefill-Only"
confirm_header = "Bad Confirm Header"
""",
        """
[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:39210/v1"
header = "X-Prefill-Only"
min_body_bytes = -1
""",
        """
[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:39210/v1"
header = "X-Prefill-Only"
timeout = 0
""",
        """
[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:39210/v1"
header = "X-Prefill-Only"
on_error = "retry_forever"
""",
        """
[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:39210/v1"
header = "X-Prefill-Only"
auth_env = "not_an_env_name"
""",
    ],
)
def test_config_rejects_invalid_prefill_offload(block: str):
    with pytest.raises(ConfigError):
        load_bytes(_toml(offload_block=block.strip()))


def test_config_rejects_prefill_offload_on_replica_tier():
    raw = b"""
[router]

[[router.tiers]]
id = "pool"
dialect = "openai"
context_limit = 131072
privacy = "local"
tool_support = true
auth_env = "DECODE_KEY"
model = "test-model"
model_identity = true
health_path = "/health"

[[router.tiers.replicas]]
id = "r0"
base_url = "http://127.0.0.1:39210/v1"
host_id = "node0"
resource_id = "gpu0"
qualification_ref = "qual-r0"

[[router.tiers.replicas]]
id = "r1"
base_url = "http://127.0.0.1:39211/v1"
host_id = "node0"
resource_id = "gpu1"
qualification_ref = "qual-r1"

[router.tiers.replica_identity]
model_revision = "rev1"
engine_version = "1.0"
image_digest = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
config_fingerprint = "sha256:0000000000000000000000000000000000000000000000000000000000000002"

[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:39212/v1"
header = "X-Prefill-Only"

[router.model_routes]
"llm.bench" = "pool"
"""
    with pytest.raises(ConfigError, match="direct base_url"):
        load_bytes(raw)


def test_route_updates_validates_shared_prefill_offload_owner():
    raw = b"""
[router]

[[router.tiers]]
id = "a"
base_url = "http://127.0.0.1:39211/v1"
dialect = "openai"
context_limit = 131072
privacy = "local"
tool_support = true
auth_env = "DECODE_KEY"
model = "test-model"
model_identity = true
health_path = "/health"

[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:39210/v1"
header = "X-Prefill-Only"

[[router.tiers]]
id = "b"
base_url = "http://127.0.0.1:39210/v1"
dialect = "openai"
context_limit = 131072
privacy = "local"
tool_support = true
auth_env = "DECODE_KEY"
model = "test-model"
model_identity = true
health_path = "/health"

[router.model_routes]
"llm.a" = "a"
"llm.b" = "b"
"""
    cfg = load_bytes(raw)
    doc = route_updates._tier_document(cfg.tier("a"))
    assert "confirm_header" not in doc["prefill_offload"]
    with pytest.raises(route_updates.RouteUpdateError, match="route_shared_owner_release_unsupported"):
        route_updates._validate_release_scope(cfg, ["a"])


def test_relay_skips_prefill_below_min_body_bytes():
    prefill_calls: list[dict] = []
    decode_calls: list[dict] = []

    def prefill_transport(url, *, data, headers, timeout):
        prefill_calls.append({"url": url, "data": data, "headers": headers})
        return 200, {"X-Flare-Prefill-Complete": "true"}, b"{}"

    def decode_transport(url, *, data, headers, timeout):
        decode_calls.append({"url": url, "data": data, "headers": headers})
        return json.dumps({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}).encode()

    backend = RelayBackend(
        _make_offload_tier(min_body_bytes=4096),
        env={"EXAMPLE_KEY": "dec-secret"},
        transport=decode_transport,
        prefill_transport=prefill_transport,
    )
    out = "".join(_delta_text(d) for d in backend.generate(_request("short")))
    assert out == "ok"
    assert prefill_calls == []
    assert len(decode_calls) == 1
    assert backend.get_last_prefill_offload()["status"] == "skipped_min_bytes"


def test_relay_offloads_identical_bytes_buffered_and_streaming_with_separate_auth():
    prefill_calls: list[dict] = []
    decode_calls: list[dict] = []
    stream_calls: list[dict] = []

    def prefill_transport(url, *, data, headers, timeout):
        prefill_calls.append({"url": url, "data": data, "headers": dict(headers), "timeout": timeout})
        return 200, {"x-flare-prefill-complete": "true"}, b'{"prefill":true}'

    def decode_transport(url, *, data, headers, timeout):
        decode_calls.append({"url": url, "data": data, "headers": dict(headers), "timeout": timeout})
        return json.dumps({
            "choices": [{"message": {"content": "buffered"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 1,
                "prompt_tokens_details": {"cached_tokens": 96},
            },
        }).encode()

    def stream_transport(url, *, data, headers, timeout):
        stream_calls.append({"url": url, "data": data, "headers": dict(headers), "timeout": timeout})
        return _FakeStreamResponse([
            {"choices": [{"delta": {"content": "stream"}, "finish_reason": None}]},
            {
                "choices": [{"delta": {}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 1,
                    "prompt_tokens_details": {"cached_tokens": 112},
                },
            },
        ])

    tier = _make_offload_tier(min_body_bytes=16, auth_env="PREFILL_KEY")
    backend = RelayBackend(
        tier,
        env={"EXAMPLE_KEY": "decode-token", "PREFILL_KEY": "prefill-token"},
        transport=decode_transport,
        stream_transport=stream_transport,
        prefill_transport=prefill_transport,
    )

    buffered_out = "".join(_delta_text(d) for d in backend.generate(_request("long prompt " * 10, stream=False)))
    assert buffered_out == "buffered"
    assert len(prefill_calls) == 1
    assert len(decode_calls) == 1
    assert prefill_calls[0]["data"] == decode_calls[0]["data"]
    assert prefill_calls[0]["headers"]["X-Flare-Prefill-Only"] == "true"
    assert prefill_calls[0]["headers"]["Authorization"] == "Bearer prefill-token"
    assert decode_calls[0]["headers"]["Authorization"] == "Bearer decode-token"
    assert "X-Flare-Prefill-Only" not in decode_calls[0]["headers"]
    assert backend.get_last_prefill_offload()["status"] == "offloaded"

    stream_out = "".join(_delta_text(d) for d in backend.generate(_request("stream prompt " * 10, stream=True)))
    assert stream_out == "stream"
    assert len(prefill_calls) == 2
    assert len(stream_calls) == 1
    assert prefill_calls[1]["data"] == stream_calls[0]["data"]
    assert json.loads(prefill_calls[1]["data"])["stream"] is True
    assert backend.get_last_prefill_offload()["status"] == "offloaded"
    assert backend.get_last_structured().usage["cache_read_input_tokens"] == 112


def test_relay_disabled_prefill_bypasses_transport_for_buffered_and_streaming_then_reenables():
    prefill_calls: list[dict] = []
    decode_calls: list[dict] = []
    stream_calls: list[dict] = []

    def prefill_transport(url, *, data, headers, timeout):
        prefill_calls.append({"url": url, "headers": dict(headers)})
        return 200, {"X-Flare-Prefill-Complete": "true"}, b"{}"

    def decode_transport(url, *, data, headers, timeout):
        decode_calls.append({"url": url, "headers": dict(headers)})
        return json.dumps({"choices": [{"message": {"content": "buffered"}}]}).encode()

    def stream_transport(url, *, data, headers, timeout):
        stream_calls.append({"url": url, "headers": dict(headers)})
        return _FakeStreamResponse([{"choices": [{"delta": {"content": "stream"}}]}])

    disabled_tier = _make_offload_tier(
        min_body_bytes=0, auth_env="PREFILL_KEY", enabled=False
    )
    disabled_backend = RelayBackend(
        disabled_tier,
        env={"EXAMPLE_KEY": "decode-token", "PREFILL_KEY": "prefill-token"},
        transport=decode_transport,
        stream_transport=stream_transport,
        prefill_transport=prefill_transport,
    )
    assert "".join(_delta_text(delta) for delta in disabled_backend.generate(_request("long", stream=False))) == "buffered"
    assert "".join(_delta_text(delta) for delta in disabled_backend.generate(_request("long", stream=True))) == "stream"
    assert prefill_calls == []
    assert disabled_backend.get_last_prefill_offload() is None
    assert decode_calls[0]["headers"]["Authorization"] == "Bearer decode-token"
    assert stream_calls[0]["headers"]["Authorization"] == "Bearer decode-token"
    assert "X-Flare-Prefill-Only" not in decode_calls[0]["headers"]
    assert "X-Flare-Prefill-Only" not in stream_calls[0]["headers"]

    enabled_tier = _make_offload_tier(
        min_body_bytes=0, auth_env="PREFILL_KEY", enabled=True
    )
    assert enabled_tier.prefill_offload.base_url == disabled_tier.prefill_offload.base_url
    enabled_backend = RelayBackend(
        enabled_tier,
        env={"EXAMPLE_KEY": "decode-token", "PREFILL_KEY": "prefill-token"},
        transport=decode_transport,
        prefill_transport=prefill_transport,
    )
    assert "".join(_delta_text(delta) for delta in enabled_backend.generate(_request("long"))) == "buffered"
    assert len(prefill_calls) == 1
    assert prefill_calls[0]["headers"]["Authorization"] == "Bearer prefill-token"


def test_relay_propagates_4xx_without_falling_back_to_decode():
    decode_called = False

    def prefill_transport(url, *, data, headers, timeout):
        raise BackendClientError(400, "invalid_request_error", "bad prompt")

    def decode_transport(url, *, data, headers, timeout):
        nonlocal decode_called
        decode_called = True
        return b"{}"

    backend = RelayBackend(
        _make_offload_tier(on_error="decode_local"),
        env={"EXAMPLE_KEY": "secret"},
        transport=decode_transport,
        prefill_transport=prefill_transport,
    )
    with pytest.raises(BackendClientError):
        list(backend.generate(_request("trigger")))
    assert decode_called is False


@pytest.mark.parametrize(
    "prefill_result,expected_status",
    [
        ((200, {}, b"{}"), "fallback_unconfirmed"),
        ((503, {}, b"{}"), "fallback_status"),
        (urllib.error.URLError("down"), "fallback_error"),
    ],
)
def test_relay_error_and_unconfirmed_policies(prefill_result, expected_status):
    decode_calls = 0

    def prefill_transport(url, *, data, headers, timeout):
        if isinstance(prefill_result, BaseException):
            raise prefill_result
        return prefill_result

    def decode_transport(url, *, data, headers, timeout):
        nonlocal decode_calls
        decode_calls += 1
        return json.dumps({"choices": [{"message": {"content": "decoded-local"}, "finish_reason": "stop"}]}).encode()

    # decode_local falls back cleanly to decode endpoint
    fallback_backend = RelayBackend(
        _make_offload_tier(on_error="decode_local"),
        env={"EXAMPLE_KEY": "secret"},
        transport=decode_transport,
        prefill_transport=prefill_transport,
    )
    out = "".join(_delta_text(d) for d in fallback_backend.generate(_request("trigger")))
    assert out == "decoded-local"
    assert decode_calls == 1
    assert fallback_backend.get_last_prefill_offload()["status"] == expected_status

    # fail_closed raises RelayBackendError without touching decode
    decode_calls = 0
    strict_backend = RelayBackend(
        _make_offload_tier(on_error="fail_closed"),
        env={"EXAMPLE_KEY": "secret"},
        transport=decode_transport,
        prefill_transport=prefill_transport,
    )
    with pytest.raises(RelayBackendError):
        list(strict_backend.generate(_request("trigger")))
    assert decode_calls == 0


def test_loopback_http_roundtrip_with_prefill_offload(tmp_path):
    prefill_seen: list[dict] = []
    decode_seen: list[dict] = []

    class PrefillHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            prefill_seen.append({
                "path": self.path,
                "prefill_header": self.headers.get("X-Flare-Prefill-Only"),
                "raw": raw,
            })
            body = json.dumps({"id": "pf-1", "choices": [], "usage": {"prompt_tokens": 42, "completion_tokens": 0}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Flare-Prefill-Complete", "true")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    class DecodeHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            decode_seen.append({
                "path": self.path,
                "prefill_header": self.headers.get("X-Flare-Prefill-Only"),
                "raw": raw,
            })
            payload = (
                b'data: {"choices":[{"delta":{"content":"hello"},"finish_reason":null}]}\n\n'
                b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":42,"completion_tokens":1,'
                b'"prompt_tokens_details":{"cached_tokens":42}}}\n\n'
                b"data: [DONE]\n\n"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    prefill_srv = ThreadingHTTPServer(("127.0.0.1", 0), PrefillHandler)
    decode_srv = ThreadingHTTPServer(("127.0.0.1", 0), DecodeHandler)
    t1 = threading.Thread(target=prefill_srv.serve_forever, daemon=True)
    t2 = threading.Thread(target=decode_srv.serve_forever, daemon=True)
    t1.start()
    t2.start()

    router_srv = None
    router_thread = None
    try:
        cfg_path = tmp_path / "router.toml"
        cfg_path.write_text(
            f"""
[router]
relay_timeout = 10.0

[[router.tiers]]
id = "decode"
base_url = "http://127.0.0.1:{decode_srv.server_address[1]}/v1"
dialect = "openai"
context_limit = 131072
privacy = "local"
tool_support = true
auth_env = "DECODE_KEY"
model = "test-model"

[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:{prefill_srv.server_address[1]}/v1"
header = "X-Flare-Prefill-Only"
header_value = "true"
confirm_header = "X-Flare-Prefill-Complete"
min_body_bytes = 32
on_error = "fail_closed"

[router.model_routes]
"llm.bench" = "decode"
""".strip(),
            encoding="utf-8",
        )
        router_srv = build_server(str(cfg_path), host="127.0.0.1", port=0, env={"DECODE_KEY": "k"})
        router_thread = threading.Thread(target=router_srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        router_thread.start()

        conn = http.client.HTTPConnection("127.0.0.1", router_srv.server_address[1], timeout=10)
        req_body = json.dumps({
            "model": "llm.bench",
            "messages": [{"role": "user", "content": "offload me cleanly"}],
            "stream": True,
            "stream_options": {"include_usage": True},
        })
        conn.request("POST", "/v1/chat/completions", body=req_body, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        wire = resp.read().decode("utf-8")
        conn.close()

        assert resp.status == 200
        assert '"hello"' in wire
        assert '"cached_tokens":42' in wire or '"cached_tokens": 42' in wire
        assert len(prefill_seen) == 1
        assert len(decode_seen) == 1
        assert prefill_seen[0]["prefill_header"] == "true"
        assert decode_seen[0]["prefill_header"] is None
        assert prefill_seen[0]["raw"] == decode_seen[0]["raw"]
    finally:
        if router_srv is not None:
            router_srv.shutdown()
            router_srv.server_close()
        if router_thread is not None:
            router_thread.join(timeout=5)
        prefill_srv.shutdown()
        prefill_srv.server_close()
        decode_srv.shutdown()
        decode_srv.server_close()
        t1.join(timeout=5)
        t2.join(timeout=5)


def test_config_rejects_whitespace_non_ascii_and_reserved_headers():
    for bad_header in (
        "Authorization",
        "authorization",
        "X-Api-Key",
        "x-api-key",
        "Content-Length",
        "Transfer-Encoding",
        "Host",
        "Content-Type",
        "X-Request-Id",
        "Anthropic-Version",
    ):
        with pytest.raises(ConfigError):
            load_bytes(
                _toml(
                    offload_block=(
                        '[router.tiers.prefill_offload]\n'
                        'base_url = "http://127.0.0.1:39210/v1"\n'
                        f'header = "{bad_header}"'
                    )
                )
            )
    for bad_val in ("   ", "\t", "snowman-\u2603", "c1-\u0085"):
        with pytest.raises(ConfigError):
            load_bytes(
                _toml(
                    offload_block=(
                        '[router.tiers.prefill_offload]\n'
                        'base_url = "http://127.0.0.1:39210/v1"\n'
                        'header = "X-Prefill-Only"\n'
                        f'header_value = "{bad_val}"'
                    )
                )
            )


def test_relay_custom_prefill_transport_4xx_propagates_client_error():
    decode_calls: list[dict] = []

    def prefill_400(url, *, data, headers, timeout):
        return 400, {}, b"bad"

    def prefill_413(url, *, data, headers, timeout):
        return 413, {}, b"too big"

    def decode_transport(url, *, data, headers, timeout):
        decode_calls.append({"url": url})
        return json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()

    req = InternalRequest(
        model="llm.bench",
        messages=[Message(role="user", content="hello")],
        stream=False,
        dialect="openai",
        raw={},
    )
    for transport_fn, expected_status, expected_type in (
        (prefill_400, 400, "invalid_request_error"),
        (prefill_413, 413, "payload_too_large"),
    ):
        backend = RelayBackend(
            _make_offload_tier(min_body_bytes=0, on_error="decode_local"),
            env={"EXAMPLE_KEY": "k"},
            transport=decode_transport,
            prefill_transport=transport_fn,
        )
        with pytest.raises(BackendClientError) as exc_info:
            list(backend.generate(req))
        assert exc_info.value.status == expected_status
        assert exc_info.value.etype == expected_type
    assert decode_calls == []


def test_relay_clears_last_prefill_offload_on_early_generate_failure():
    from anvil_serving.router.request_control import RequestCancelledError, RequestControl

    def prefill_ok(url, *, data, headers, timeout):
        return 200, {"X-Flare-Prefill-Complete": "true"}, b"{}"

    def decode_ok(url, *, data, headers, timeout):
        return json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()

    backend = RelayBackend(
        _make_offload_tier(min_body_bytes=0),
        env={"EXAMPLE_KEY": "k"},
        transport=decode_ok,
        prefill_transport=prefill_ok,
    )
    ok_req = InternalRequest(
        model="llm.bench",
        messages=[Message(role="user", content="hello")],
        stream=False,
        dialect="openai",
        raw={},
    )
    list(backend.generate(ok_req))
    assert backend.get_last_prefill_offload()["status"] == "offloaded"

    ctrl = RequestControl()
    ctrl.cancel()
    cancelled_req = InternalRequest(
        model="llm.bench",
        messages=[Message(role="user", content="hello")],
        stream=False,
        dialect="openai",
        raw={"_anvil_control": ctrl},
    )
    with pytest.raises(RequestCancelledError):
        list(backend.generate(cancelled_req))
    assert backend.get_last_prefill_offload() is None


def test_relay_prefill_control_cancel_and_deadline_and_malformed_http():
    import socket
    import time
    from anvil_serving.router.request_control import (
        RequestCancelledError,
        RequestControl,
        RequestDeadlineExceeded,
    )

    def _raw_server(handler_fn):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        port = srv.getsockname()[1]
        stop = threading.Event()
        conns: list[socket.socket] = []

        def loop():
            srv.settimeout(0.05)
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                conns.append(conn)
                threading.Thread(target=handler_fn, args=(conn,), daemon=True).start()

        t = threading.Thread(target=loop, daemon=True)
        t.start()
        return srv, port, stop, t, conns

    accepted = threading.Event()
    release = threading.Event()

    def stalled_headers(conn: socket.socket):
        try:
            conn.recv(4096)
            accepted.set()
            release.wait(5)
        finally:
            conn.close()

    srv, port, stop, t, conns = _raw_server(stalled_headers)
    try:
        base = _make_offload_tier(min_body_bytes=0, on_error="decode_local")
        tier = base.__class__(
            **{
                **base.__dict__,
                "prefill_offload": PrefillOffloadConfig(
                    base_url=f"http://127.0.0.1:{port}/v1",
                    header="X-Prefill-Only",
                    header_value="true",
                    confirm_header=None,
                    min_body_bytes=0,
                    timeout=30.0,
                    on_error="decode_local",
                    auth_env=None,
                ),
            }
        )
        decode_calls: list[bool] = []
        backend = RelayBackend(
            tier,
            env={"EXAMPLE_KEY": "k"},
            transport=lambda *a, **kw: decode_calls.append(True) or json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode(),
        )
        ctrl = RequestControl(startup_timeout_s=30.0, total_timeout_s=30.0)
        req = InternalRequest(
            model="llm.bench",
            messages=[Message(role="user", content="hello")],
            stream=False,
            dialect="openai",
            raw={"_anvil_control": ctrl},
        )
        errs: list[BaseException] = []
        done = threading.Event()

        def worker():
            try:
                list(backend.generate(req))
            except BaseException as exc:  # noqa: BLE001
                errs.append(exc)
            finally:
                done.set()

        wt = threading.Thread(target=worker, daemon=True)
        wt.start()
        assert accepted.wait(2.0)
        t0 = time.monotonic()
        ctrl.cancel()
        assert done.wait(1.0)
        assert time.monotonic() - t0 < 1.0
        assert isinstance(errs[0], RequestCancelledError)
        assert decode_calls == []
        wt.join(timeout=2)

        # Deadline watchdog during body read even when headers succeeded and on_error=decode_local.
        release.set()
        stop.set()
        srv.close()
        t.join(timeout=2)

        body_release = threading.Event()

        def slow_body(conn: socket.socket):
            try:
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\npart")
                body_release.wait(5)
            finally:
                conn.close()

        srv, port, stop, t, conns = _raw_server(slow_body)
        tier = base.__class__(
            **{
                **base.__dict__,
                "prefill_offload": PrefillOffloadConfig(
                    base_url=f"http://127.0.0.1:{port}/v1",
                    header="X-Prefill-Only",
                    header_value="true",
                    confirm_header=None,
                    min_body_bytes=0,
                    timeout=30.0,
                    on_error="decode_local",
                    auth_env=None,
                ),
            }
        )
        backend = RelayBackend(
            tier,
            env={"EXAMPLE_KEY": "k"},
            transport=lambda *a, **kw: decode_calls.append(True) or json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode(),
        )
        ctrl_deadline = RequestControl(startup_timeout_s=0.1, total_timeout_s=0.1)
        req_deadline = InternalRequest(
            model="llm.bench",
            messages=[Message(role="user", content="hello")],
            stream=False,
            dialect="openai",
            raw={"_anvil_control": ctrl_deadline},
        )
        with pytest.raises(RequestDeadlineExceeded):
            list(backend.generate(req_deadline))
        assert decode_calls == []
        body_release.set()
        stop.set()
        srv.close()
        t.join(timeout=2)

        # BadStatusLine and IncompleteRead fall back under decode_local and raise RelayBackendError under fail_closed.
        responses_to_send = [
            b"NOT_HTTP\r\n",
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhi",
        ]

        def malformed_handler(conn: socket.socket):
            try:
                conn.recv(4096)
                conn.sendall(responses_to_send.pop(0))
            finally:
                conn.close()

        srv, port, stop, t, conns = _raw_server(malformed_handler)
        for mode in ("decode_local", "fail_closed"):
            responses_to_send[:] = [
                b"NOT_HTTP\r\n",
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhi",
            ]
            for label in ("bad_status", "incomplete_read"):
                decode_calls.clear()
                t_mode = base.__class__(
                    **{
                        **base.__dict__,
                        "prefill_offload": PrefillOffloadConfig(
                            base_url=f"http://127.0.0.1:{port}/v1",
                            header="X-Prefill-Only",
                            header_value="true",
                            confirm_header=None,
                            min_body_bytes=0,
                            timeout=5.0,
                            on_error=mode,
                            auth_env=None,
                        ),
                    }
                )
                b = RelayBackend(
                    t_mode,
                    env={"EXAMPLE_KEY": "k"},
                    transport=lambda *a, **kw: decode_calls.append(True) or json.dumps({"choices": [{"message": {"content": label}}]}).encode(),
                )
                req_m = InternalRequest(
                    model="llm.bench",
                    messages=[Message(role="user", content="hello")],
                    stream=False,
                    dialect="openai",
                    raw={},
                )
                if mode == "decode_local":
                    out = "".join(_delta_text(d) for d in b.generate(req_m))
                    assert out == label
                    assert decode_calls == [True]
                    assert b.get_last_prefill_offload()["status"] == "fallback_error"
                else:
                    with pytest.raises(RelayBackendError):
                        list(b.generate(req_m))
                    assert decode_calls == []
    finally:
        release.set()
        stop.set()
        try:
            srv.close()
        except OSError:
            pass
        for c in conns:
            try:
                c.close()
            except OSError:
                pass
        t.join(timeout=2)


def test_urlopen_prefill_loopback_400_503_and_usage_dispatch(tmp_path):
    from datetime import datetime
    import time
    import uuid
    from anvil_serving.router import usage_store as ledger
    from anvil_serving.router.config import RouterConfig, ServerConfig
    from anvil_serving.router.decision_log import DecisionLog
    from anvil_serving.router.front_door import make_server
    from anvil_serving.router.keys import KeyStore
    from anvil_serving.router.serve import RoutingBackend
    from anvil_serving.router.usage_store import AuthorityScope, RunOwner, UsageQuery, UsageStore

    next_prefill_status = [503]
    decode_seen: list[bytes] = []

    class PrefillStatusHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            code = next_prefill_status[0]
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, fmt, *args):
            return

    class DecodeOkHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            decode_seen.append(self.rfile.read(length))
            body = json.dumps({"choices": [{"message": {"content": "decoded"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            return

    p_srv = ThreadingHTTPServer(("127.0.0.1", 0), PrefillStatusHandler)
    d_srv = ThreadingHTTPServer(("127.0.0.1", 0), DecodeOkHandler)
    t1 = threading.Thread(target=p_srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    t2 = threading.Thread(target=d_srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    t1.start()
    t2.start()

    httpd = None
    ht = None
    try:
        orig_owner = ledger._linux_owner
        orig_now = ledger._now
        AT = "2026-10-07T12:00:00.000000Z"
        LATER = "2026-10-07T13:00:00.000000Z"
        ks = KeyStore.initialize(tmp_path / "keys.sqlite3")
        usage = UsageStore(ks)
        usage.migrate()
        owner = RunOwner("host_fixture", str(uuid.uuid4()), 1, 2, 1, 2, 1000, 1, 3, 123, 456)
        ledger._linux_owner = lambda *args: (owner, ())
        ledger._now = lambda: AT
        try:
            run = usage.register_run(owner, domain_id="dom", configuration_revision="rev1", enabled=True)
            scope = AuthorityScope("dom", "rev1", (run,), AT, LATER)

            tier_fc = make_tier("openai")
            tier_fc = tier_fc.__class__(
                **{
                    **tier_fc.__dict__,
                    "id": "decode",
                    "base_url": f"http://127.0.0.1:{d_srv.server_address[1]}/v1",
                    "prefill_offload": PrefillOffloadConfig(
                        base_url=f"http://127.0.0.1:{p_srv.server_address[1]}/v1",
                        header="X-Prefill-Only",
                        header_value="true",
                        confirm_header=None,
                        min_body_bytes=0,
                        timeout=5.0,
                        on_error="fail_closed",
                        auth_env=None,
                    ),
                }
            )
            cfg = RouterConfig(tiers=(tier_fc,), model_routes={"llm.bench": "decode"})
            backend = RelayBackend(tier_fc, env={"EXAMPLE_KEY": "k"})
            routing = RoutingBackend(cfg, {"decode": backend}, decision_log=DecisionLog())
            httpd = make_server(
                "127.0.0.1",
                0,
                routing,
                auth_token="tok",
                server_config=ServerConfig(),
                usage_store=usage,
                usage_run_id=run,
                usage_authority=lambda: scope,
                workload_clock=lambda: datetime.fromisoformat(AT.replace("Z", "+00:00")),
            )
            ht = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            ht.start()

            conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            conn.request(
                "POST",
                "/v1/chat/completions",
                json.dumps({"model": "llm.bench", "messages": [{"role": "user", "content": "hi"}], "stream": False}),
                {"Authorization": "Bearer tok", "Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            resp.read()
            conn.close()
            assert resp.status == 500
            assert decode_seen == []

            deadline = time.monotonic() + 2.0
            detail = None
            while time.monotonic() < deadline:
                detail = usage.query(
                    UsageQuery(granularity="detail", from_utc=AT, to_utc=LATER),
                    domain_id="dom",
                    authority_scope=scope,
                )
                if detail["attempts"] == 1 and detail["records"][0]["accounting_status"] == "finalized":
                    break
                time.sleep(0.01)
            assert detail is not None
            assert detail["attempts"] == 1
            rec = detail["records"][0]
            assert rec["dispatched"] is True
            assert rec["error_code"] == "backend_error"

            # Loopback 400 under decode_local must propagate BackendClientError without decode.
            tier_dl = tier_fc.__class__(
                **{
                    **tier_fc.__dict__,
                    "prefill_offload": PrefillOffloadConfig(
                        base_url=f"http://127.0.0.1:{p_srv.server_address[1]}/v1",
                        header="X-Prefill-Only",
                        header_value="true",
                        confirm_header=None,
                        min_body_bytes=0,
                        timeout=5.0,
                        on_error="decode_local",
                        auth_env=None,
                    ),
                }
            )
            b_dl = RelayBackend(tier_dl, env={"EXAMPLE_KEY": "k"})
            next_prefill_status[0] = 400
            with pytest.raises(BackendClientError) as exc_info:
                list(
                    b_dl.generate(
                        InternalRequest(
                            model="llm.bench",
                            messages=[Message(role="user", content="hi")],
                            stream=False,
                            dialect="openai",
                            raw={},
                        )
                    )
                )
            assert exc_info.value.status == 400
            assert decode_seen == []

            # Loopback 503 under decode_local falls back cleanly to decode.
            next_prefill_status[0] = 503
            out = "".join(
                _delta_text(d)
                for d in b_dl.generate(
                    InternalRequest(
                        model="llm.bench",
                        messages=[Message(role="user", content="hi")],
                        stream=False,
                        dialect="openai",
                        raw={},
                    )
                )
            )
            assert out == "decoded"
            assert len(decode_seen) == 1
            assert b_dl.get_last_prefill_offload()["status"] == "fallback_error"
        finally:
            ledger._linux_owner = orig_owner
            ledger._now = orig_now
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if ht is not None:
            ht.join(timeout=5)
        p_srv.shutdown()
        p_srv.server_close()
        d_srv.shutdown()
        d_srv.server_close()
        t1.join(timeout=5)
        t2.join(timeout=5)


def test_serves_validate_promotion_topology_rejects_shared_prefill_offload(tmp_path):
    from anvil_serving.serves import _validate_promotion_topology

    cfg_path = tmp_path / "router.toml"
    rb_path = tmp_path / "rollback.toml"
    base_toml = """
[router]
[[router.tiers]]
id = "a"
base_url = "http://127.0.0.1:30000/v1"
dialect = "openai"
context_limit = 8192
privacy = "local"
tool_support = true
auth_env = "KEY"
model = "{model}"
health_path = "/health"
model_identity = true

[[router.tiers]]
id = "b"
base_url = "http://127.0.0.1:30002/v1"
dialect = "openai"
context_limit = 8192
privacy = "local"
tool_support = true
auth_env = "KEY"
model = "other-model"
health_path = "/health"
model_identity = true

[router.tiers.prefill_offload]
base_url = "http://127.0.0.1:30000/v1"
header = "X-Prefill-Only"

[router.model_routes]
"llm.a" = "a"
"llm.b" = "b"
""".strip()
    cfg_path.write_text(base_toml.format(model="new-model"), encoding="utf-8")
    rb_path.write_text(base_toml.format(model="old-model"), encoding="utf-8")
    serves = [
        {"name": "old", "port": 30000, "served_name": "old-model"},
        {"name": "new", "port": 30000, "served_name": "new-model"},
    ]
    plan = {
        "target": "new",
        "rollback": "old",
        "affected_tiers": ["a"],
        "router_config": str(cfg_path),
        "rollback_router_config": str(rb_path),
    }
    with pytest.raises(ValueError, match="prefill_offload:b"):
        _validate_promotion_topology(serves, plan)
