"""Hermetic contract tests for the router's normalized one-shot audio gateway.

The Dark STT/TTS engines are intentionally not started here.  These tests use
the real authenticated front door with an injected transport, so they prove the
router boundary without requiring a GPU, audio models, or a tailnet host.
"""

from __future__ import annotations

import base64
import http.client
import json
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple

import pytest

from anvil_serving.router.audio import (
    AudioGateway,
    AudioGatewayError,
    _AudioDeadlineExceeded,
    _AudioResponse,
    _deadline_transport,
)
from tests.router.helpers import StaticBackend
from anvil_serving.router.backends.relay import RelayBackendError
from anvil_serving.router.config import AudioRoute, ConfigError
from anvil_serving.router.decision_log import DecisionLog
from anvil_serving.router.front_door import make_server
from anvil_serving.router.serve import build_server


STT = AudioRoute(
    id="dark-stt",
    purpose="stt",
    model="tdt-0.6b-v3",
    base_url="http://127.0.0.1:30010/v1",
    timeout=3.0,
)
TTS = AudioRoute(
    id="dark-tts",
    purpose="tts",
    model="kokoro",
    base_url="http://127.0.0.1:30011/v1",
    source_sample_rate=24_000,
    timeout=3.0,
)


class FakeAudioTransport:
    """Canned private-engine responses, recording only the router's outbound call."""

    def __init__(self, *, error: Optional[Exception] = None, tts_body: bytes = b"\x01\x00\x02\x00"):
        self.error = error
        self.tts_body = tts_body
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url, *, data, headers, timeout, max_bytes=None):
        self.calls.append({
            "url": url,
            "data": data,
            "headers": dict(headers),
            "timeout": timeout,
            "max_bytes": max_bytes,
        })
        if self.error is not None:
            raise self.error
        if url.endswith("/audio/transcriptions"):
            return _AudioResponse(
                b'{"text":"sensitive transcript must not be logged"}',
                "application/json",
            )
        return _AudioResponse(self.tts_body, "audio/pcm")


def gateway(
    transport: Optional[FakeAudioTransport] = None,
    *,
    log: Optional[DecisionLog] = None,
    max_input_bytes: int = 1024,
    max_output_bytes: int = 4096,
    max_concurrency: int = 2,
) -> AudioGateway:
    return AudioGateway(
        (STT, TTS),
        max_input_bytes=max_input_bytes,
        max_output_bytes=max_output_bytes,
        max_text_chars=256,
        max_concurrency=max_concurrency,
        transport=transport or FakeAudioTransport(),
        decision_log=log,
    )


@contextmanager
def audio_server(audio: Optional[AudioGateway], *, token: Optional[str] = "router-token"):
    httpd = make_server(
        "127.0.0.1", 0, StaticBackend("chat must never receive audio"),
        auth_token=token, audio=audio,
    )
    host, port = httpd.server_address[:2]
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield host, port
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def post(
    host: str, port: int, path: str, body: Dict[str, Any], *, token: Optional[str] = "router-token",
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
    connection = http.client.HTTPConnection(host, port, timeout=5)
    try:
        request_headers = {"Content-Type": "application/json"}
        if token is not None:
            request_headers["Authorization"] = "Bearer " + token
        request_headers.update(headers or {})
        connection.request("POST", path, json.dumps(body), request_headers)
        response = connection.getresponse()
        raw = response.read()
        return response.status, {key.lower(): value for key, value in response.getheaders()}, json.loads(raw)
    finally:
        connection.close()


def get(host: str, port: int, path: str, *, token: Optional[str] = "router-token"):
    connection = http.client.HTTPConnection(host, port, timeout=5)
    try:
        headers = {} if token is None else {"Authorization": "Bearer " + token}
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def test_audio_upstream_auth_uses_its_env_var_without_recording_the_secret(capsys):
    transport = FakeAudioTransport()
    protected = replace(STT, auth_env="ANVIL_DARK_STT_TOKEN")
    log = DecisionLog()
    secured = AudioGateway(
        (protected, TTS),
        max_input_bytes=1024,
        max_output_bytes=4096,
        max_text_chars=256,
        max_concurrency=1,
        env={"ANVIL_DARK_STT_TOKEN": "secret-upstream-token"},
        transport=transport,
        decision_log=log,
    )
    secured.dispatch_transcription({
        "purpose": "stt", "audio_b64": base64.b64encode(b"x").decode(),
        "format": "wav", "is_final": True,
    })
    assert transport.calls[0]["headers"]["Authorization"] == "Bearer secret-upstream-token"
    assert "secret-upstream-token" not in repr(log.summary()) + capsys.readouterr().err


def test_front_door_audio_routes_are_same_token_authenticated_and_health_advertises_them():
    transport = FakeAudioTransport()
    with audio_server(gateway(transport)) as (host, port):
        denied, _, error = post(host, port, "/v1/audio/transcriptions", {
            "purpose": "stt", "audio_b64": base64.b64encode(b"x").decode(), "format": "wav", "is_final": True,
        }, token=None)
        assert denied == 401 and error["error"]["type"] == "authentication_error"

        status, _, answer = post(host, port, "/v1/audio/transcriptions", {
            "purpose": "stt", "audio_b64": base64.b64encode(b"x").decode(), "format": "wav", "is_final": True,
        }, headers={"X-Request-Id": "audio-request-1"})
        assert status == 200 and answer["request_id"] == "audio-request-1"
        health_status, health = get(host, port, "/healthz", token=None)
        assert health_status == 200
        assert "/v1/audio/transcriptions" in health["routes"]
        assert "/v1/audio/speech" in health["routes"]


def test_audio_routes_are_absent_without_configured_gateway_and_never_fall_through_to_chat():
    with audio_server(None) as (host, port):
        status, _, response = post(host, port, "/v1/audio/speech", {
            "purpose": "tts", "input": "x", "response_format": "pcm16",
        })
    assert status == 404
    assert response["error"]["type"] == "not_found"


def test_audio_error_is_typed_sanitized_and_has_no_provider_fallback():
    transport = FakeAudioTransport(error=RelayBackendError("http://10.1.2.3:30010 failed"))
    with audio_server(gateway(transport)) as (host, port):
        status, _, response = post(host, port, "/v1/audio/transcriptions", {
            "purpose": "stt", "audio_b64": base64.b64encode(b"x").decode(), "format": "wav", "is_final": True,
        })
    assert status == 502
    assert response["error"]["type"] == "upstream_error"
    assert "10.1.2.3" not in json.dumps(response)
    assert len(transport.calls) == 1


def test_purpose_default_route_is_selected_once_and_never_falls_through_to_another_route():
    first = replace(STT, id="stt-primary", default=True)
    second = replace(STT, id="stt-secondary", model="other-stt")
    transport = FakeAudioTransport(error=RelayBackendError("first route failed"))
    no_fallback = AudioGateway(
        (first, second, TTS),
        max_input_bytes=1024,
        max_output_bytes=4096,
        max_text_chars=256,
        max_concurrency=1,
        transport=transport,
    )
    with pytest.raises(AudioGatewayError) as error:
        no_fallback.dispatch_transcription({
            "purpose": "stt", "audio_b64": base64.b64encode(b"x").decode(),
            "format": "wav", "is_final": True,
        })
    assert error.value.status == 502
    assert len(transport.calls) == 1
    assert b"tdt-0.6b-v3" in transport.calls[0]["data"]


def test_tts_output_cap_is_enforced_before_the_router_base64_encodes_audio():
    with pytest.raises(AudioGatewayError) as too_large:
        gateway(FakeAudioTransport(tts_body=b"\x00" * 16), max_output_bytes=8).dispatch_speech({
            "purpose": "tts", "input": "x", "response_format": "pcm16",
        })
    assert too_large.value.status == 413
    assert too_large.value.etype == "payload_too_large"


def test_audio_front_door_rejects_oversized_encoded_body_before_transport():
    transport = FakeAudioTransport()
    small_gateway = gateway(transport, max_input_bytes=16)
    with audio_server(small_gateway) as (host, port):
        status, _, response = post(host, port, "/v1/audio/transcriptions", {
            "purpose": "stt", "audio_b64": "A" * 5000, "format": "wav", "is_final": True,
        })
    assert status == 413
    assert response["error"]["type"] == "payload_too_large"
    assert transport.calls == []


def test_gateway_rejects_interim_transcripts_bad_content_type_and_deadline():
    with pytest.raises(AudioGatewayError, match="final audio") as interim:
        gateway().dispatch_transcription({
            "purpose": "stt", "audio_b64": base64.b64encode(b"x").decode(), "format": "wav", "is_final": False,
        })
    assert interim.value.status == 422

    class BadTypeTransport(FakeAudioTransport):
        def __call__(self, *args, **kwargs):
            super().__call__(*args, **kwargs)
            return _AudioResponse(b"not audio", "application/json")

    with pytest.raises(AudioGatewayError) as bad_type:
        gateway(BadTypeTransport()).dispatch_speech({
            "purpose": "tts", "input": "x", "response_format": "pcm16",
        })
    assert bad_type.value.status == 502

    with pytest.raises(AudioGatewayError) as timeout:
        gateway(FakeAudioTransport(error=_AudioDeadlineExceeded())).dispatch_speech({
            "purpose": "tts", "input": "x", "response_format": "pcm16",
        })
    assert timeout.value.status == 504


def test_default_audio_transport_enforces_a_total_deadline_and_never_follows_redirects():
    class RawAudioHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/pcm")
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"\x00")
            self.wfile.flush()
            time.sleep(0.08)
            try:
                self.wfile.write(b"\x00\x00\x00")
            except OSError:
                pass

        def log_message(self, format, *args):
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), RawAudioHandler)
    host, port = httpd.server_address[:2]
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        with pytest.raises(_AudioDeadlineExceeded):
            _deadline_transport(
                f"http://{host}:{port}/slow", data=b"{}", headers={}, timeout=0.02, max_bytes=16,
            )
        with pytest.raises(RelayBackendError):
            _deadline_transport(
                f"http://{host}:{port}/redirect", data=b"{}", headers={}, timeout=1.0, max_bytes=16,
            )
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


BASE_TOML = """
[router]

[[router.tiers]]
id = "chat"
base_url = "http://127.0.0.1:30000/v1"
model = "chat"
dialect = "openai"
context_limit = 4096
privacy = "local"
tool_support = true
auth_env = "ANVIL_CHAT_KEY"

[router.model_routes]
llm.primary = "chat"
"""


def write_config(tmp_path, suffix: str) -> str:
    path = tmp_path / "audio.toml"
    path.write_text(
        BASE_TOML.replace("\n[[router.tiers]]", suffix + "\n[[router.tiers]]"),
        encoding="utf-8",
    )
    return str(path)


def test_build_server_rejects_audio_routes_without_resolved_front_door_auth(tmp_path):
    config_path = write_config(tmp_path, """
[[router.audio_routes]]
id = "dark-stt"
purpose = "stt"
model = "tdt"
base_url = "http://127.0.0.1:30010/v1"
""")
    with pytest.raises(ConfigError, match="audio_routes.*auth_env"):
        build_server(
            config_path,
            port=0,
            backends={"chat": StaticBackend("chat")},
        )


def test_front_door_audio_sends_only_the_route_credential_upstream():
    # End to end: the caller authenticates with the router token, and the
    # upstream sees only the route's own auth_env token.
    transport = FakeAudioTransport()
    secured = AudioGateway(
        (replace(STT, auth_env="ANVIL_STT_TOKEN"), TTS),
        max_input_bytes=1024, max_output_bytes=4096, max_text_chars=256, max_concurrency=1,
        env={"ANVIL_STT_TOKEN": "stt-upstream-token"}, transport=transport,
    )
    with audio_server(secured) as (host, port):
        status, _, _ = post(host, port, "/v1/audio/transcriptions", {
            "purpose": "stt", "audio_b64": base64.b64encode(b"x").decode(), "format": "wav", "is_final": True,
        }, headers={"Origin": "https://evil.example"})
    assert status == 200
    sent = transport.calls[0]["headers"]
    assert sent["Authorization"] == "Bearer stt-upstream-token"
    assert "router-token" not in repr(sent) and "Origin" not in sent


def test_front_door_audio_route_with_unset_credential_is_404_not_a_fallback(capsys):
    transport = FakeAudioTransport()
    unbound = AudioGateway(
        (replace(STT, auth_env="ANVIL_MISSING_TOKEN"), TTS),
        max_input_bytes=1024, max_output_bytes=4096, max_text_chars=256, max_concurrency=1,
        env={}, transport=transport,
    )
    with audio_server(unbound) as (host, port):
        status, _, body = post(host, port, "/v1/audio/transcriptions", {
            "purpose": "stt", "audio_b64": base64.b64encode(b"x").decode(), "format": "wav", "is_final": True,
        })
    assert status == 404 and transport.calls == []
    assert "ANVIL_MISSING_TOKEN" in capsys.readouterr().err


def test_front_door_tts_forwards_voice_returns_resolved_voice_and_lists_voices():
    voices_json = json.dumps({
        "object": "list",
        "default_voice": "cycle",
        "modes": ["fixed", "cycle", "random"],
        "data": [
            {"id": "voice_a", "name": "Voice A", "locale": "en-US", "gender": "female", "file": "/secret/path"},
            {"id": "voice_b", "name": "Voice B", "locale": "en-US", "gender": "male"},
        ],
    }).encode("utf-8")

    class VoiceAwareTransport:
        def __init__(self):
            self.calls = []
            self.reply_voice = "voice_a"

        def __call__(self, url, *, data=None, headers=None, timeout=3.0, max_bytes=None, method="POST"):
            self.calls.append({"method": method, "url": url, "data": data, "headers": dict(headers or {})})
            if url.endswith("/audio/voices"):
                return _AudioResponse(voices_json, "application/json")
            return _AudioResponse(b"\x01\x00\x02\x00", "audio/pcm", {"x-anvil-voice-id": self.reply_voice})

    transport = VoiceAwareTransport()
    gw = gateway(transport)
    with audio_server(gw) as (host, port):
        # GET /v1/audio/voices requires auth
        unauth_status, _ = get(host, port, "/v1/audio/voices", token=None)
        assert unauth_status == 401

        # GET /v1/audio/voices returns sanitized voice catalog (no local file path)
        v_status, v_body = get(host, port, "/v1/audio/voices")
        assert v_status == 200
        assert v_body["route"] == "dark-tts"
        assert v_body["default_voice"] == "cycle"
        assert v_body["modes"] == ["fixed", "cycle", "random"]
        assert [v["id"] for v in v_body["data"]] == ["voice_a", "voice_b"]
        assert "/secret/path" not in json.dumps(v_body)
        assert transport.calls[-1]["method"] == "GET"

        # POST /v1/audio/voices is 405
        m_status, _, _ = post(host, port, "/v1/audio/voices", {})
        assert m_status == 405

        # POST /v1/audio/speech forwards explicit voice / cycle / random and surfaces resolved voice
        transport.reply_voice = "miles"
        s_status, _, s_body = post(host, port, "/v1/audio/speech", {
            "purpose": "tts", "input": "hello", "response_format": "pcm16", "voice": "random",
        })
        assert s_status == 200
        assert s_body["voice"] == "miles"
        outbound = json.loads(transport.calls[-1]["data"].decode("utf-8"))
        assert outbound["voice"] == "random"

        # Malformed voice (path traversal, bare dot segments) rejected with 400 before upstream
        before = len(transport.calls)
        for bad_voice in ("../etc/passwd", ".", "..", "a..b"):
            bad_status, _, _ = post(host, port, "/v1/audio/speech", {
                "purpose": "tts", "input": "hello", "response_format": "pcm16", "voice": bad_voice,
            })
            assert bad_status == 400 and len(transport.calls) == before

        # POST /v1/audio/voices returns 405 with Allow: GET
        st_405, hdrs_405, _ = post(host, port, "/v1/audio/voices", {})
        assert st_405 == 405
        assert hdrs_405.get("allow") == "GET"

        # /healthz advertises /v1/audio/voices when TTS is configured
        st_hz, hz_body = get(host, port, "/healthz")
        assert st_hz == 200 and "/v1/audio/voices" in hz_body["routes"]


def test_public_route_model_strips_windows_and_posix_paths():
    from anvil_serving.router.audio import _public_route_model

    assert _public_route_model(r"D:\models\hub\models--org--demo-tts\snapshots\abc") == "org/demo-tts"
    assert _public_route_model(r"D:\models\custom\my-tts") == "my-tts"
    assert _public_route_model("/operator/models/hub/models--org--demo-tts/snapshots/abc") == "org/demo-tts"
    assert _public_route_model("demo-tts") == "demo-tts"


def test_deadline_transport_400_enforces_deadline_and_voice_attribution():
    from anvil_serving.router.audio import _AudioDeadlineExceeded, _AudioUpstreamBadRequest, _deadline_transport
    import http.server

    class SlowOrVoice400(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            if self.path == "/voice400":
                body = b'{"error": {"message": "unknown voice"}}'
                self.send_response(400)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/other400":
                body = b'{"error": {"message": "input too long"}}'
                self.send_response(400)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(400)
                self.send_header("Content-Length", "100")
                self.end_headers()
                time.sleep(0.3)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowOrVoice400)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    host, port = srv.server_address
    try:
        with pytest.raises(_AudioUpstreamBadRequest) as e1:
            _deadline_transport(f"http://{host}:{port}/voice400", data=b"{}", headers={}, timeout=2.0)
        assert e1.value.voice_error is True

        with pytest.raises(_AudioUpstreamBadRequest) as e2:
            _deadline_transport(f"http://{host}:{port}/other400", data=b"{}", headers={}, timeout=2.0)
        assert e2.value.voice_error is False

        with pytest.raises(_AudioDeadlineExceeded):
            _deadline_transport(f"http://{host}:{port}/slow400", data=b"{}", headers={}, timeout=0.08)
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


def test_front_door_audio_voices_normalizes_kokoro_shape_and_enforces_device_grant(tmp_path):
    from anvil_serving.router.config import ServerConfig
    from anvil_serving.router.keys import KeyStore

    kokoro_json = json.dumps({"voices": [{"id": "af_heart", "name": "af_heart"}, {"id": "am_fenrir"}]}).encode()

    class KokoroVoicesTransport:
        def __call__(self, url, *, data=None, headers=None, timeout=3.0, max_bytes=None, method="POST"):
            return _AudioResponse(kokoro_json, "application/json")

    key_dir = tmp_path / "keys"
    key_dir.mkdir(mode=0o700)
    db_path = str(key_dir / "keys.sqlite3")
    ks = KeyStore.initialize(db_path)
    _, allowed_key = ks.create("tts-client", ["dark-tts"], ["/v1/audio/speech"])
    _, denied_key = ks.create("chat-only", ["chat"], ["/v1/chat/completions"])
    _, wrong_route_key = ks.create("stt-only", ["dark-stt"], ["/v1/audio/speech"])

    gw = gateway(KokoroVoicesTransport())
    srv_cfg = ServerConfig(api_keys_path=db_path)
    httpd = make_server(
        "127.0.0.1", 0, StaticBackend("chat"),
        auth_token="router-token", audio=gw, server_config=srv_cfg,
    )
    host, port = httpd.server_address[:2]
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        st_ok, body_ok = get(host, port, "/v1/audio/voices", token=allowed_key)
        assert st_ok == 200 and [v["id"] for v in body_ok["data"]] == ["af_heart", "am_fenrir"]
        st_denied, _ = get(host, port, "/v1/audio/voices", token=denied_key)
        assert st_denied == 403
        st_wrong, _ = get(host, port, "/v1/audio/voices", token=wrong_route_key)
        assert st_wrong == 403
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _canonical_wav_16k(num_samples: int = 160) -> bytes:
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16_000)
        wav.writeframes(b"\x01\x00" * num_samples)
    return buf.getvalue()


def test_canonical_pcm16_wav_passes_through_without_invoking_ffmpeg():
    from anvil_serving.router.audio import _is_canonical_pcm16_wav, _normalize_stt_wav

    wav_bytes = _canonical_wav_16k(320)
    assert _is_canonical_pcm16_wav(wav_bytes)
    assert not _is_canonical_pcm16_wav(b"not a wav")
    # Non-existent ffmpeg binary proves the canonical fast path skips subprocess completely.
    assert _normalize_stt_wav(wav_bytes, ffmpeg_bin="/nonexistent/ffmpeg") == wav_bytes


def test_normalize_stt_wav_transcodes_non_canonical_audio_and_rejects_oversized(monkeypatch):
    import subprocess
    from anvil_serving.router.audio import _is_canonical_pcm16_wav, _normalize_stt_wav

    seen_cmd = []

    def fake_run(cmd, **kwargs):
        seen_cmd.extend(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"\x02\x00" * 800, stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    out = _normalize_stt_wav(b"fake-webm-opus-bytes")
    assert _is_canonical_pcm16_wav(out)
    assert "-protocol_whitelist" in seen_cmd and "pipe" in seen_cmd

    def fake_oversized(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=b"\x00\x00" * (301 * 16_000), stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_oversized)
    with pytest.raises(AudioGatewayError) as exc:
        _normalize_stt_wav(b"fake-long-audio")
    assert exc.value.status == 400


def test_front_door_stt_multipart_transcodes_and_returns_openai_json_and_text():
    from anvil_serving.router.audio import _multipart_encode

    transport = FakeAudioTransport()
    canonical = _canonical_wav_16k(160)
    transcoded_inputs: list[bytes] = []

    def fake_transcoder(raw: bytes) -> bytes:
        transcoded_inputs.append(raw)
        return canonical

    gw = AudioGateway(
        (STT, TTS),
        max_input_bytes=4096,
        max_output_bytes=4096,
        max_text_chars=256,
        max_concurrency=2,
        transport=transport,
        transcoder=fake_transcoder,
    )
    with audio_server(gw) as (host, port):
        body, boundary = _multipart_encode(
            {"model": "whisper-1", "language": "en"},
            filename="dictation.webm",
            content_type="audio/webm",
            audio=b"OggS-fake-browser-audio",
        )
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request(
                "POST",
                "/v1/audio/transcriptions",
                body,
                {
                    "Authorization": "Bearer router-token",
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                },
            )
            resp = conn.getresponse()
            data = json.loads(resp.read())
            assert resp.status == 200
            assert data["text"] == "sensitive transcript must not be logged"
            assert data["model"] == "tdt-0.6b-v3"
            assert data["duration_ms"] == 10
        finally:
            conn.close()

        assert transcoded_inputs == [b"OggS-fake-browser-audio"]
        assert b"audio/wav" in transport.calls[0]["data"]
        assert canonical in transport.calls[0]["data"]

        # response_format=text returns plain text
        body_txt, boundary_txt = _multipart_encode(
            {"model": "tdt-0.6b-v3", "response_format": "text"},
            filename="dictation.webm",
            content_type="audio/webm",
            audio=b"OggS-fake-2",
        )
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request(
                "POST",
                "/v1/audio/transcriptions",
                body_txt,
                {
                    "Authorization": "Bearer router-token",
                    "Content-Type": f"multipart/form-data; boundary={boundary_txt}",
                },
            )
            resp = conn.getresponse()
            raw_txt = resp.read().decode("utf-8")
            assert resp.status == 200
            assert resp.getheader("Content-Type", "").startswith("text/plain")
            assert raw_txt == "sensitive transcript must not be logged"
        finally:
            conn.close()


def test_json_webm_opus_transcription_normalizes_to_wav_for_parakeet():
    transport = FakeAudioTransport()
    canonical = _canonical_wav_16k(160)
    gw = AudioGateway(
        (STT, TTS),
        max_input_bytes=4096,
        max_output_bytes=4096,
        max_text_chars=256,
        max_concurrency=2,
        transport=transport,
        transcoder=lambda _: canonical,
    )
    out = gw.dispatch_transcription({
        "purpose": "stt",
        "audio_b64": base64.b64encode(b"fake-webm").decode(),
        "format": "webm_opus",
        "is_final": True,
    })
    assert out["text"] == "sensitive transcript must not be logged"
    assert b"audio/wav" in transport.calls[0]["data"]
    assert canonical in transport.calls[0]["data"]


def test_multipart_rejects_nested_parts_bad_purpose_and_records_transcoder_errors():
    from anvil_serving.router.audio import parse_stt_multipart

    nested = (
        b"--outer\r\n"
        b'Content-Disposition: form-data; name="file"\r\n'
        b"Content-Type: multipart/mixed; boundary=inner\r\n\r\n"
        b"--inner\r\nContent-Type: text/plain\r\n\r\nhi\r\n--inner--\r\n"
        b"--outer--\r\n"
    )
    with pytest.raises(AudioGatewayError) as nested_err:
        parse_stt_multipart(nested, "multipart/form-data; boundary=outer", 4096)
    assert nested_err.value.status == 400

    log = DecisionLog()

    def failing_transcoder(_raw: bytes) -> bytes:
        raise AudioGatewayError(502, "upstream_error", "transcode unavailable")

    gw = AudioGateway(
        (STT, TTS),
        max_input_bytes=4096,
        max_output_bytes=4096,
        max_text_chars=256,
        max_concurrency=2,
        transport=FakeAudioTransport(),
        decision_log=log,
        transcoder=failing_transcoder,
    )
    with pytest.raises(AudioGatewayError) as bad_purpose:
        gw.dispatch_transcription_multipart(b"abc", {"purpose": "tts"})
    assert bad_purpose.value.status == 400

    with pytest.raises(AudioGatewayError) as bad_fmt:
        gw.dispatch_transcription_multipart(b"abc", {"response_format": "verbose_json"})
    assert bad_fmt.value.status == 400

    with pytest.raises(AudioGatewayError) as trans_err:
        gw.dispatch_transcription_multipart(b"abc", {})
    assert trans_err.value.status == 502
    assert log.summary()["count"] == 1
