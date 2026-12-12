"""Anvil Scribe: record first, rewrite later, history (ADR-0048)."""
import base64
import io
import json
import os
import re
import shutil
import struct
import subprocess
import threading
import urllib.error
import urllib.request
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from anvil_serving.scribe import cli as scribe_cli
from anvil_serving.scribe import service as memo
from anvil_serving.voice import corpus

LOGIN = "owner@example.test"
STUDIO = "http://127.0.0.1:51358"
AUTH = {"Tailscale-User-Login": LOGIN, "Origin": STUDIO}
TARGETS = {"voice": memo.Target("Voice LLM", "llm.voice", "small", True),
           "primary": memo.Target("Primary", "llm.primary", "large", False)}


def multipart(fields):
    boundary = "testboundary123"
    parts = []
    for name, (filename, data) in fields.items():
        disposition = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
        parts.append(f"--{boundary}\r\nContent-Disposition: {disposition}\r\n\r\n".encode() + data + b"\r\n")
    return f"multipart/form-data; boundary={boundary}", b"".join(parts) + f"--{boundary}--\r\n".encode()


def config(tmp_path, **overrides):
    values = dict(router_url="http://127.0.0.1:9", router_key="ask_synthetic",
                  allowed_logins=frozenset({LOGIN}), data_dir=tmp_path / "memos", listen_port=0)
    values.update(overrides)
    return memo.ScribeConfig(**values)


def write_manifest(tmp_path, table, extra=""):
    table = {"data_dir": str(tmp_path / "memos"), **table}  # absolute on every platform
    lines = ["[scribe]"] + [f"{k} = {json.dumps(v)}" for k, v in table.items()]
    path = tmp_path / "voice.toml"
    path.write_text("\n".join(lines) + "\n" + extra, encoding="utf-8")
    return str(path)


BASE = {"router_url": "http://127.0.0.1:8000/v1", "router_key_env": "MEMO_KEY",
        "allowed_logins_env": "MEMO_LOGINS"}
ENV = {"MEMO_KEY": "ask_synthetic", "MEMO_LOGINS": f"{LOGIN}, second@example.test"}


# --- configuration --------------------------------------------------------

def test_config_resolves_references_targets_and_strips_v1(tmp_path):
    extra = ('[scribe.targets.voice]\nlabel = "Voice"\nmodel = "llm.voice"\ndefault = true\n'
             '[scribe.targets.primary]\nmodel = "llm.primary"\ndetail = "big"\n')
    loaded = memo.load_config(write_manifest(tmp_path, {**BASE, "route": "dark-stt"}, extra), env=ENV)
    assert loaded.router_url == "http://127.0.0.1:8000"
    assert loaded.allowed_logins == {LOGIN, "second@example.test"}
    assert loaded.route == "dark-stt" and loaded.listen_host == "127.0.0.1"
    assert loaded.targets == {"voice": memo.Target("Voice", "llm.voice", "", True),
                              "primary": memo.Target("primary", "llm.primary", "big", False)}
    assert "ask_synthetic" not in repr(loaded) and LOGIN not in repr(loaded) and "llm.voice" not in repr(loaded)


def test_single_target_becomes_the_default(tmp_path):
    loaded = memo.load_config(write_manifest(tmp_path, BASE, '[scribe.targets.voice]\nmodel = "llm.voice"\n'),
                                   env=ENV)
    assert loaded.targets["voice"].default is True


@pytest.mark.parametrize("table,env,message", [
    (BASE, {"MEMO_KEY": "ask_synthetic"}, "MEMO_LOGINS"),
    (BASE, {"MEMO_KEY": "ask_synthetic", "MEMO_LOGINS": " , "}, "no logins"),
    (BASE, {"MEMO_LOGINS": LOGIN}, "MEMO_KEY"),
    ({**BASE, "listen_host": "0.0.0.0"}, ENV, "loopback"),
    ({**BASE, "data_dir": "relative/memos"}, ENV, "absolute"),
    ({**BASE, "segment_seconds": 600}, ENV, "segment_seconds"),
    ({**BASE, "router_url": "ftp://127.0.0.1"}, ENV, "router_url"),
    ({**BASE, "router_url": "http://127.0.0.1:notaport"}, ENV, "router_url"),
    ({**BASE, "router_url": "http://127.0.0.1:70000"}, ENV, "router_url"),
    ({**BASE, "listen_host": "::1"}, ENV, "IPv4 loopback"),
    ({**BASE, "upstream_url": "http://127.0.0.1:30010"}, ENV, "unknown"),
    ({**BASE, "router_key_file": "/run/secrets/scribe.key"}, ENV, "exactly one"),
    ({k: v for k, v in BASE.items() if k != "router_key_env"}, ENV, "exactly one"),
    ({**{k: v for k, v in BASE.items() if k != "router_key_env"}, "router_key_file": "relative.key"}, ENV,
     "router_key_file"),
])
def test_config_fails_closed(tmp_path, table, env, message):
    with pytest.raises(memo.ConfigError, match=message):
        memo.load_config(write_manifest(tmp_path, table), env=env)


@pytest.mark.parametrize("extra", [
    '[scribe.targets.Voice]\nmodel = "llm.voice"\n',
    '[scribe.targets.voice]\nlabel = "no model"\n',
    '[scribe.targets.voice]\nmodel = "llm.voice"\nurl = "http://127.0.0.1:1"\n',
    '[scribe.targets.a]\nmodel = "llm.voice"\n[scribe.targets.b]\nmodel = "llm.primary"\n',
])
def test_bad_targets_are_refused(tmp_path, extra):
    with pytest.raises(memo.ConfigError, match="targets"):
        memo.load_config(write_manifest(tmp_path, BASE, extra), env=ENV)


def test_reference_example_targets_are_valid():
    import tomllib
    example = Path(__file__).resolve().parents[2] / "examples" / "primary-node" / "scribe.toml"
    targets = memo._targets(tomllib.loads(example.read_text(encoding="utf-8"))["scribe"])
    assert [t for t, v in targets.items() if v.default] == ["voice"]


@pytest.mark.skipif(os.name != "posix", reason="owner-only file mode is the POSIX privacy contract")
def test_config_reads_protected_key_file(tmp_path):
    key = tmp_path / "scribe.key"
    key.write_text("ask_from_file\n", encoding="utf-8")
    key.chmod(0o600)
    table = {k: v for k, v in BASE.items() if k != "router_key_env"}
    loaded = memo.load_config(write_manifest(tmp_path, {**table, "router_key_file": str(key)}), env=ENV)
    assert loaded.router_key == "ask_from_file"
    key.chmod(0o644)
    with pytest.raises(memo.ConfigError, match="private"):
        memo.load_config(write_manifest(tmp_path, {**table, "router_key_file": str(key)}), env=ENV)


# --- audio and gateway ----------------------------------------------------

def test_parse_multipart():
    ctype, body = multipart({"audio": ("m.ogg", b"OggS\x00\x01binary"), "durationMs": (None, b"1234")})
    fields = memo.parse_multipart(ctype, body)
    assert fields["audio"] == ("m.ogg", b"OggS\x00\x01binary") and fields["durationMs"][1] == b"1234"
    with pytest.raises(ValueError):
        memo.parse_multipart("application/json", b"{}")


def test_split_wav_preserves_samples_within_gateway_limit():
    pcm = struct.pack("<h", 7) * (16000 * 250)  # 250 s
    segments = memo.split_wav(memo.wav_header(len(pcm)) + pcm, seconds=110)
    assert len(segments) == 3
    for segment in segments:
        assert segment[:4] == b"RIFF" and struct.unpack("<I", segment[40:44])[0] == len(segment) - 44
    assert sum(len(s) - 44 for s in segments) == len(pcm)
    assert memo.MAX_SEGMENT_SECONDS * memo.BYTES_PER_SECOND + 44 <= 4 * 1024 * 1024  # gateway default


def test_native_wav_is_canonicalized_and_other_wav_shapes_are_refused():
    wav = memo.wav_header(8) + b"\x01\x00" * 4
    kind, canonical = memo.audio_to_wav(wav)
    assert kind == "wav" and canonical == wav
    stereo = io.BytesIO()
    with wave.open(stereo, "wb") as out:
        out.setparams((2, 2, 16000, 1, "NONE", "not compressed"))
        out.writeframes(b"\0" * 4)
    with pytest.raises(ValueError, match="16 kHz mono PCM16"):
        memo.audio_to_wav(stereo.getvalue())
    with pytest.raises(ValueError, match="RIFF size"):
        memo.audio_to_wav(memo.wav_header(8) + b"\x00" * 4)
    odd_pcm = (b"RIFF" + struct.pack("<I", 40) + b"WAVEfmt "
               + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
               + b"data" + struct.pack("<I", 3) + b"\0" * 4)
    with pytest.raises(ValueError, match="odd byte count"):
        memo.audio_to_wav(odd_pcm)
    with pytest.raises(ValueError, match="WAV"):
        memo.audio_to_wav(b"RIFF")


def test_memo_transcription_skips_only_all_zero_fixed_segments(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(memo, "transcribe_segment", lambda cfg, segment: calls.append(segment) or "spoken")
    pcm = (b"\x01\0" * 16000) + (b"\0" * memo.BYTES_PER_SECOND) + (b"\x02\0" * 16000)
    cfg = config(tmp_path, segment_seconds=1)
    assert memo.transcribe_memo(cfg, memo.wav_header(len(pcm)) + pcm) == "spoken spoken"
    assert len(calls) == 2


def test_memo_transcription_balances_a_short_voiced_tail_before_digital_silence(tmp_path, monkeypatch):
    calls = []

    def transcribe(cfg, segment):
        calls.append(segment)
        assert len(segment) - 44 >= memo.BYTES_PER_SECOND
        return "spoken"

    monkeypatch.setattr(memo, "transcribe_segment", transcribe)
    voiced = b"\x01\0" * (60 * memo.SAMPLE_RATE + 272)  # 60.017 s
    original = memo.wav_header(len(voiced) + 12 * memo.BYTES_PER_SECOND) + voiced + b"\0" * (12 * memo.BYTES_PER_SECOND)
    cfg = config(tmp_path, segment_seconds=30)
    assert memo.transcribe_memo(cfg, original) == "spoken spoken spoken"
    assert len(calls) == 3
    assert all(len(segment) - 44 <= 30 * memo.BYTES_PER_SECOND for segment in calls)
    assert b"".join(segment[44:] for segment in calls) == voiced


def test_multipart_part_floods_are_refused_before_parsing():
    many = b"".join(b"--b\r\nContent-Disposition: form-data; name=\"f%d\"\r\n\r\nx\r\n" % i for i in range(17))
    # Every spelling the parser accepts is counted, including ones a regex would misread.
    for ctype in ("multipart/form-data; boundary=b", 'multipart/form-data; boundary="b"',
                  "multipart/form-data; xboundary=zz; boundary=b", "multipart/form-data; boundary*=utf-8''b"):
        with pytest.raises(ValueError, match="too many"):
            memo.parse_multipart(ctype, many + b"--b--\r\n")
    ctype, body = multipart({"audio": ("m.ogg", b"x" * 8), "durationMs": (None, b"1000")})
    assert memo.parse_multipart(ctype, body) == {"audio": ("m.ogg", b"x" * 8), "durationMs": (None, b"1000")}
    with pytest.raises(ValueError, match="boundary"):
        memo.parse_multipart("multipart/form-data", body)
    with pytest.raises(ValueError, match="closing delimiter"):
        memo.parse_multipart(ctype, body[:-len(b"--testboundary123--\r\n")])


def test_nested_parts_stay_raw_bytes_and_parse_fast():
    import time as _time
    nested = b"--c\r\n\r\nx\r\n" * 150000 + b"--c--\r\n"  # a recursive parser would build 150k parts
    for eol, header in ((b"\r\n", b"Content-Type: multipart/mixed; boundary=c"),
                        (b"\r\n", b"Content-Type:\r\n message/rfc822"),
                        (b"\r", b"Content-Type: multipart/mixed; boundary=c"),  # bare-CR line endings
                        (b"\r\n", b"Content-Type: =?utf-8?q?multipart/mixed?=; boundary=c"),  # RFC 2047
                        (b"\r\n", b"X-Pad: --bz\r\nContent-Type: multipart/mixed; boundary=c")):  # mid-line decoy
        payload = nested.replace(b"\r\n", eol)
        body = (b"--b" + eol + b"Content-Disposition: form-data; name=\"audio\"" + eol + header + eol + eol
                + payload + eol + b"--b--" + eol)
        started = _time.monotonic()
        fields = memo.parse_multipart("multipart/form-data; boundary=b", body)
        assert _time.monotonic() - started < 2
        assert fields["audio"][1] == payload


def test_oversized_part_headers_and_transfer_encodings_are_refused_cheaply():
    import time as _time
    huge = b"Content-Disposition: form-data; name=\"text\"" + b"; a=b" * 100000  # ~0.5 MiB of parameters
    body = b"--b\r\n" + huge + b"\r\n\r\nx\r\n--b--\r\n"
    started = _time.monotonic()
    with pytest.raises(ValueError, match="too long"):
        memo.parse_multipart("multipart/form-data; boundary=b", body)
    assert _time.monotonic() - started < 1
    with pytest.raises(ValueError, match="too long"):
        memo.parse_multipart("multipart/form-data; boundary=b" + "; a=b" * 5000, b"--b--\r\n")
    for cte in (b"base64", b"quoted-printable"):
        encoded = (b"--b\r\nContent-Disposition: form-data; name=\"audio\"\r\nContent-Transfer-Encoding: " + cte
                   + b"\r\n\r\neA==\r\n--b--\r\n")
        with pytest.raises(ValueError, match="transfer encoding"):
            memo.parse_multipart("multipart/form-data; boundary=b", encoded)
    plain = b"--b\r\nContent-Disposition: form-data; name=\"n\"\r\nContent-Transfer-Encoding: 8bit\r\n\r\nv\r\n--b--\r\n"
    assert memo.parse_multipart("multipart/form-data; boundary=b", plain) == {"n": (None, b"v")}


def test_part_edges_match_the_email_parser():
    ctype = "multipart/form-data; boundary=b"
    for head_end in (b"\r\r\n", b"\n\r\n", b"\r\n\r", b"\n\r", b"\r\n\r\n", b"\n\n", b"\r\r"):  # mixed endings
        body = b"--b\r\nContent-Disposition: form-data; name=\"a\"" + head_end + b"DATA\r\n--b--\r\n"
        assert memo.parse_multipart(ctype, body) == {"a": (None, b"DATA")}, head_end
    empty_first = b"--b\r\n--b\r\nContent-Disposition: form-data; name=\"a\"\r\n\r\nv\r\n--b--\r\n"
    assert memo.parse_multipart(ctype, empty_first) == {"a": (None, b"v")}
    with pytest.raises(ValueError, match="boundary"):
        memo.parse_multipart("multipart/form-data; boundary=" + "-" * 71, b"")
    nested_comment = b"(" * 8000
    with pytest.raises(ValueError, match="malformed"):
        memo.parse_multipart(ctype, b"--b\r\nContent-Disposition: form-data; name=\"a\" " + nested_comment
                             + b"\r\n\r\nv\r\n--b--\r\n")
    with pytest.raises(ValueError):
        memo.parse_multipart(ctype + " " + "(" * 4000, b"--b--\r\n")


def test_flat_parts_keep_binary_payloads_exactly():
    data = bytes(range(256)) * 8 + b"\r\n--testboundary1234\r\nnot-a-delimiter --testboundary123 mid-line"
    ctype, body = multipart({"audio": ("m.ogg", data), "durationMs": (None, b"7")})
    assert memo.parse_multipart(ctype, body) == {"audio": ("m.ogg", data), "durationMs": (None, b"7")}
    assert memo.parse_multipart(ctype, body.replace(b"\r\n", b"\r"))["durationMs"] == (None, b"7")


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_ogg_decode_pins_the_demuxer():
    wav = memo.wav_header(32000) + b"\x00" * 32000  # valid WAV, but not Ogg
    with pytest.raises(ValueError):
        memo.ogg_to_wav(wav)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_ogg_to_wav_rejects_garbage():
    with pytest.raises(ValueError):
        memo.ogg_to_wav(b"not audio")


class FakeGateway(BaseHTTPRequestHandler):
    seen = []
    status = 200

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append((self.path, self.headers["Authorization"], body))
        if self.path == "/v1/chat/completions":
            reply = {"model": "served-4b", "choices": [{"message": {"content": "<think>plan</think>\n Polished. "}}]}
        else:
            reply = {"text": " hello memo ", "is_final": True}
        data = json.dumps(reply).encode()
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def fake_gateway():
    FakeGateway.seen, FakeGateway.status = [], 200
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGateway)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_segment_goes_to_gateway_with_device_key_and_route(tmp_path, fake_gateway):
    wav = memo.wav_header(4) + b"\x00\x01\x02\x03"
    cfg = config(tmp_path, router_url=fake_gateway, route="dark-stt")
    assert memo.transcribe_segment(cfg, wav) == "hello memo"
    [(path, auth, body)] = FakeGateway.seen
    assert path == "/v1/audio/transcriptions" and auth == "Bearer ask_synthetic"
    assert body == {"purpose": "stt", "route": "dark-stt", "format": "wav", "is_final": True,
                    "audio_b64": base64.b64encode(wav).decode()}


def test_rewrite_goes_through_gateway_chat_with_target_alias(tmp_path, fake_gateway):
    cfg = config(tmp_path, router_url=fake_gateway)
    assert memo.rewrite_transcript(cfg, "Rewrite.", "llm.voice", "um buy milk") == ("Polished.", "served-4b")
    [(path, auth, body)] = FakeGateway.seen
    assert path == "/v1/chat/completions" and auth == "Bearer ask_synthetic"
    assert body == {"model": "llm.voice", "stream": False, "messages": [
        {"role": "system", "content": "Rewrite."}, {"role": "user", "content": "um buy milk"}]}


def test_rewrite_refuses_a_gateway_length_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(memo, "_post_json", lambda *args: (200, json.dumps({
        "choices": [{"finish_reason": "length", "message": {"content": "partial"}}],
    }).encode()))
    with pytest.raises(memo.TranscriptionError, match="truncated"):
        memo.rewrite_transcript(config(tmp_path), "Rewrite.", "llm.voice", "text")


def test_gateway_denial_is_a_transcription_error(tmp_path, fake_gateway):
    FakeGateway.status = 403
    with pytest.raises(memo.TranscriptionError, match="403"):
        memo.transcribe_segment(config(tmp_path, router_url=fake_gateway), memo.wav_header(2) + b"\x00\x00")


@pytest.mark.parametrize("raw", [b"[]", b"null", b"\"text\"", b"[" * 100000])
def test_non_object_gateway_json_is_a_transcription_error(tmp_path, monkeypatch, raw):
    monkeypatch.setattr(memo, "_post_json", lambda *args: (200, raw))
    with pytest.raises(memo.TranscriptionError):
        memo.transcribe_segment(config(tmp_path), memo.wav_header(2) + b"\x00\x00")
    with pytest.raises(memo.TranscriptionError):
        memo.rewrite_transcript(config(tmp_path), "Rewrite.", "llm.voice", "text")


def test_cli_help_lists_the_config_option(capsys):
    from anvil_serving import cli as root
    for action in ("run", "validate"):
        try:
            code = root.main(["scribe", action, "--help"])
        except SystemExit as exc:
            code = exc.code
        assert code in (0, None)
        out = capsys.readouterr().out
        assert "--config PATH" in out
        assert "anvil-serving scribe " + action in out


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_real_opus_memo_is_segmented_into_16k_mono_wav(tmp_path, fake_gateway):
    ogg = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
         "-ac", "1", "-ar", "16000", "-c:a", "libopus", "-f", "ogg", "pipe:1"],
        capture_output=True, check=True, timeout=60).stdout
    cfg = config(tmp_path, router_url=fake_gateway, segment_seconds=2)
    assert memo.transcribe_memo(cfg, ogg) == "hello memo hello memo hello memo"
    for _, _, body in FakeGateway.seen:
        with wave.open(io.BytesIO(base64.b64decode(body["audio_b64"]))) as segment:
            assert (segment.getframerate(), segment.getnchannels(), segment.getsampwidth()) == (16000, 1, 2)
            assert segment.getnframes() <= 2 * 16000


# --- HTTP service -----------------------------------------------------------

class Rewriter:
    def __init__(self):
        self.calls, self.error = [], None

    def __call__(self, prompt, alias, text):
        self.calls.append((prompt, alias, text))
        if self.error is not None:
            raise self.error
        return f"[{alias}] {text}", alias + "-served"


def start(cfg, **kwargs):
    kwargs.setdefault("transcribe", lambda ogg: f"heard {len(ogg)} bytes")
    server = memo.make_server(cfg, **kwargs)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


@pytest.fixture
def service(tmp_path):
    rewriter = Rewriter()
    server, base = start(config(tmp_path, targets=TARGETS), rewrite=rewriter)
    yield base, tmp_path / "memos", rewriter
    server.shutdown()
    server.server_close()


def settle(timeout=5):
    """Wait for the server's handler threads to exit.

    A handler writes its access line after the reply is on the wire, so a test that
    reads captured output the instant it has the reply races that line.
    """
    for thread in threading.enumerate():
        if "process_request_thread" in thread.name:
            thread.join(timeout)


def request(base, method, path, body=None, headers=None):
    headers = dict(headers or {})
    if isinstance(body, (dict, list)):
        body, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    req = urllib.request.Request(base + path, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req) as response:
            raw = response.read()
            return response.status, dict(response.headers), json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        raw = error.read()
        return error.code, dict(error.headers), json.loads(raw) if raw else None


def record(base, size=100, **extra):
    ctype, body = multipart({"audio": ("m.ogg", b"x" * size), "durationMs": (None, b"2000"), **extra})
    return request(base, "POST", "/v1/memos", body, {"Content-Type": ctype, **AUTH})


def test_upload_stores_raw_memo_and_allows_studio_origin(service):
    base, store, rewriter = service
    status, headers, stored = record(base)
    assert status == 200 and stored["transcript"] == "heard 100 bytes" and stored["outputs"] == []
    assert stored["durationMs"] == 2000 and re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{6}", stored["id"])
    assert headers["Access-Control-Allow-Origin"] == STUDIO
    assert (store / (stored["id"] + ".ogg")).exists() and rewriter.calls == []
    assert json.loads((store / (stored["id"] + ".json")).read_text(encoding="utf-8")) == stored


def test_preview_transcribes_without_storing(service):
    base, store, _ = service
    before = set(store.iterdir())
    ctype, body = multipart({"audio": ("p.ogg", b"y" * 42)})
    status, _, data = request(base, "POST", "/v1/memos/preview", body, {"Content-Type": ctype, **AUTH})
    assert status == 200 and data == {"transcript": "heard 42 bytes"}
    assert set(store.iterdir()) == before


def test_live_preview_revises_a_disjoint_wav_segment_and_saves_explicit_client_draft(service):
    base, store, rewriter = service
    wav = memo.wav_header(32) + b"\x00" * 32
    ctype, body = multipart({
        "audio": ("preview.wav", wav), "profile": (None, b"tasks"),
        "target": (None, b"primary"),
        "steering": (None, b"Keep dates."),
        "priorDraft": (None, b"- [ ] Buy milk"), "clientRevision": (None, b"7"),
    })
    before = set(store.iterdir())
    status, _, preview = request(base, "POST", "/v1/memos/preview", body, {"Content-Type": ctype, **AUTH})
    assert status == 200 and preview["clientRevision"] == 7 and preview["profile"] == "tasks"
    assert preview["draft"].startswith("[llm.primary]") and preview["transcript"] == "heard 76 bytes"
    prompt, _, supplied = rewriter.calls[-1]
    assert "Current draft" not in prompt and "heard 76 bytes" not in prompt
    assert "- [ ] Buy milk" not in prompt
    assert prompt.startswith(memo._TASK_LIST_PROMPT)
    assert "Additional user steering" in prompt and "Keep dates." in prompt
    assert supplied == "Current document:\n- [ ] Buy milk\n\nNew dictation:\nheard 76 bytes"
    assert set(store.iterdir()) == before

    final = request(base, "POST", "/v1/memos", body, {"Content-Type": ctype, **AUTH})[2]
    assert (store / (final["id"] + ".wav")).is_file()
    saved = request(base, "POST", f"/v1/memos/{final['id']}/live-draft", {
        "profile": "tasks", "target": preview["target"], "draft": preview["draft"],
        "expectedRevision": final["transcriptRevision"],
        "clientRevision": 7,
    }, {**AUTH, "Idempotency-Key": "live-draft-7"})
    assert saved[0] == 200 and saved[2]["output"]["source"] == "client_submitted_live_draft"
    assert saved[2]["output"]["target"] == preview["target"]
    assert request(base, "POST", f"/v1/memos/{final['id']}/live-draft", {
        "profile": "tasks", "draft": preview["draft"], "expectedRevision": final["transcriptRevision"],
        "clientRevision": 8,
    }, {**AUTH, "Idempotency-Key": "live-draft-missing-target"})[0] == 400
    assert request(base, "POST", f"/v1/memos/{final['id']}/live-draft", {
        "profile": "tasks", "target": preview["target"], "draft": "different",
        "expectedRevision": final["transcriptRevision"],
        "clientRevision": 7,
    }, {**AUTH, "Idempotency-Key": "live-draft-7"})[0] == 409
    assert request(base, "POST", f"/v1/memos/{final['id']}/process", {"profile": "tasks"},
                   {**AUTH, "Idempotency-Key": "live-draft-7"})[0] == 409


def test_first_live_preview_uses_the_normal_profile_rewrite(service, tmp_path):
    base, _, rewriter = service
    ctype, body = multipart({"audio": ("preview.wav", memo.wav_header(4) + b"\0" * 4),
                             "profile": (None, b"tasks"), "steering": (None, b"Keep dates."),
                             "clientRevision": (None, b"1")})
    status, _, preview = request(base, "POST", "/v1/memos/preview", body, {"Content-Type": ctype, **AUTH})
    assert status == 200 and preview["draft"].startswith("[llm.voice]")
    prompt, _, rewrite_input = rewriter.calls[-1]
    assert "Current draft" not in prompt and rewrite_input == "heard 48 bytes"
    assert prompt.startswith(memo._TASK_LIST_PROMPT)
    assert "Additional user steering" in prompt and "Keep dates." in prompt

    observed_prompts = []

    def rewrite_undated_task(prompt, alias, transcript):
        observed_prompts.append((prompt, alias, transcript))
        return "- [ ] Send the invoice", alias

    server, undated_base = start(
        config(tmp_path / "undated", targets=TARGETS),
        transcribe=lambda _audio: "Send the invoice.",
        rewrite=rewrite_undated_task,
    )
    try:
        ctype, undated_body = multipart({
            "audio": ("preview.wav", memo.wav_header(4) + b"\0" * 4),
            "profile": (None, b"tasks"),
            "clientRevision": (None, b"1"),
        })
        status, _, undated_preview = request(
            undated_base, "POST", "/v1/memos/preview", undated_body, {"Content-Type": ctype, **AUTH})
        assert status == 200 and undated_preview["draft"] == "- [ ] Send the invoice"
        assert observed_prompts == [(memo._TASK_LIST_PROMPT, "llm.voice", "Send the invoice.")]
    finally:
        server.shutdown()
        server.server_close()


def test_invalid_formatted_preview_fields_are_refused_before_transcription(tmp_path):
    calls = []
    server = memo.make_server(config(tmp_path, targets=TARGETS),
                              transcribe=lambda audio: calls.append(audio) or "never")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        for fields in (
            {"profile": (None, b"tasks"), "clientRevision": (None, b"not-an-int")},
            {"profile": (None, b"tasks")},
            {"profile": (None, b"unknown")},
            {"profile": (None, b"tasks"), "target": (None, b"unknown")},
            {"priorDraft": (None, b"requires a profile")},
        ):
            ctype, body = multipart({"audio": ("p.wav", memo.wav_header(4) + b"\0" * 4), **fields})
            assert request(base, "POST", "/v1/memos/preview", body, {"Content-Type": ctype, **AUTH})[0] == 400
        assert calls == []
    finally:
        server.shutdown()
        server.server_close()


def test_live_draft_replay_survives_later_memo_and_profile_changes(service):
    base, _, _ = service
    profile = request(base, "POST", "/v1/memos/profiles", {
        "label": "Temporary", "prompt": "Rewrite briefly.",
    }, AUTH)[2]["profile"]
    ctype, preview_body = multipart({
        "audio": ("preview.wav", memo.wav_header(4) + b"\0" * 4),
        "profile": (None, profile["id"].encode()), "clientRevision": (None, b"1"),
    })
    preview = request(base, "POST", "/v1/memos/preview", preview_body, {"Content-Type": ctype, **AUTH})[2]
    assert request(base, "PUT", f"/v1/memos/profiles/{profile['id']}", {
        "label": "Changed", "prompt": "Changed prompt.",
    }, AUTH)[0] == 200
    assert request(base, "DELETE", f"/v1/memos/profiles/{profile['id']}", headers=AUTH)[0] == 204
    created = request(base, "POST", "/v1/memos", preview_body, {"Content-Type": ctype, **AUTH})[2]
    body = {"profile": profile["id"], "target": preview["target"], "draft": preview["draft"],
            "expectedRevision": 1, "clientRevision": 1}
    headers = {**AUTH, "Idempotency-Key": "live-replay-1"}
    first = request(base, "POST", f"/v1/memos/{created['id']}/live-draft", body, headers)
    assert first[0] == 200
    assert first[2]["output"]["profileLabel"] == profile["id"]
    assert request(base, "PATCH", f"/v1/memos/{created['id']}/transcript", {
        "transcript": "Edited later.", "expectedRevision": 1,
    }, AUTH)[0] == 200
    replay = request(base, "POST", f"/v1/memos/{created['id']}/live-draft", body, headers)
    assert replay[0] == 200 and replay[2]["output"] == first[2]["output"]


def test_live_draft_replay_survives_a_restart_without_its_previous_target(tmp_path):
    server, base = start(config(tmp_path, targets={"voice": TARGETS["voice"]}))
    try:
        created = record(base, size=10)[2]
        body = {"profile": "tasks", "target": "voice", "draft": "- [ ] First task",
                "expectedRevision": 1, "clientRevision": 1}
        headers = {**AUTH, "Idempotency-Key": "live-replay-removed-target"}
        first = request(base, "POST", f"/v1/memos/{created['id']}/live-draft", body, headers)
        assert first[0] == 200
        assert request(base, "PATCH", f"/v1/memos/{created['id']}/transcript", {
            "transcript": "Edited later.", "expectedRevision": 1,
        }, AUTH)[0] == 200
    finally:
        server.shutdown()
        server.server_close()

    replacement_target = memo.Target("Replacement", "llm.primary", "", True)
    server, base = start(config(tmp_path, targets={"primary": replacement_target}))
    try:
        replay = request(base, "POST", f"/v1/memos/{created['id']}/live-draft", body, headers)
        assert replay[0] == 200 and replay[2]["output"] == first[2]["output"]
        changed = {**body, "draft": "- [ ] Changed task"}
        assert request(base, "POST", f"/v1/memos/{created['id']}/live-draft", changed, headers)[0] == 409
        assert request(base, "POST", f"/v1/memos/{created['id']}/live-draft", body,
                       {**AUTH, "Idempotency-Key": "live-new-removed-target"})[0] == 400
    finally:
        server.shutdown()
        server.server_close()


def test_live_preview_rejects_oversized_draft_and_legacy_transcription_errors(tmp_path):
    def oversized_rewrite(prompt, alias, text):
        return "x" * (memo.MAX_LIVE_DRAFT_BYTES + 1), alias

    server = memo.make_server(config(tmp_path, targets=TARGETS), transcribe=lambda audio: "new item",
                              rewrite=oversized_rewrite)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        ctype, body = multipart({"audio": ("p.wav", memo.wav_header(4) + b"\0" * 4),
                                 "profile": (None, b"tasks"), "clientRevision": (None, b"1")})
        assert request(base, "POST", "/v1/memos/preview", body, {"Content-Type": ctype, **AUTH})[0] == 502
    finally:
        server.shutdown()
        server.server_close()

    def failed_transcription(audio):
        raise memo.TranscriptionError("gateway unavailable")

    server = memo.make_server(config(tmp_path / "legacy"), transcribe=failed_transcription)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        ctype, body = multipart({"audio": ("p.ogg", b"OggSfixture")})
        assert request(base, "POST", "/v1/memos/preview", body, {"Content-Type": ctype, **AUTH})[0] == 502
    finally:
        server.shutdown()
        server.server_close()


def test_refuses_unknown_login_origin_and_oversize(service):
    base, _, _ = service
    ctype, body = multipart({"audio": ("m.ogg", b"x")})
    assert request(base, "POST", "/v1/memos", body, {"Content-Type": ctype,
                                                     "Tailscale-User-Login": "stranger@example.test"})[0] == 403
    assert request(base, "GET", "/v1/memos")[0] == 403
    assert request(base, "GET", "/v1/memos/profiles", headers={**AUTH, "Origin": "https://evil.example"})[0] == 403
    assert request(base, "POST", "/v1/memos/preview", b"", {"Content-Type": ctype, **AUTH})[0] == 413
    # An announced oversize body is refused before any byte of it is read.
    assert raw_response(base, "/v1/memos", memo.ScribeConfig.max_upload_bytes + 1).startswith(b"HTTP/1.0 413")


def raw_response(base, path, length, ctype="multipart/form-data; boundary=b"):
    """Send only a request head announcing ``length`` body bytes; return the first response bytes."""
    import socket
    conn = socket.create_connection(("127.0.0.1", int(base.rsplit(":", 1)[1])), timeout=5)
    try:
        conn.sendall(("POST %s HTTP/1.1\r\nHost: x\r\nTailscale-User-Login: %s\r\nContent-Type: %s\r\n"
                      "Content-Length: %d\r\n\r\n" % (path, LOGIN, ctype, length)).encode())
        return conn.recv(64)
    finally:
        conn.close()


@pytest.mark.parametrize("target", [["voice"], {"id": "voice"}, 7])
def test_non_string_targets_are_refused_not_crashed(service, target):
    base, _, _ = service
    ctype, body = multipart({"audio": ("m.ogg", b"x" * 8)})
    _, _, stored = request(base, "POST", "/v1/memos", body, {"Content-Type": ctype, **AUTH})
    assert request(base, "POST", "/v1/memos/%s/process" % stored["id"],
                   {"profile": "note", "target": target}, AUTH)[0] == 400
    assert request(base, "POST", "/v1/memos/profiles",
                   {"label": "X", "prompt": "Y", "target": target}, AUTH)[0] == 400


@pytest.mark.parametrize("broken", ["_write_json", "_write_private"])
def test_a_failed_write_leaves_no_orphaned_audio(tmp_path, monkeypatch, broken):
    store = memo.MemoStore(tmp_path / "memos")
    real = memo._write_private

    def partial_then_fail(path, data):  # a disk-full audio write leaves a partial file behind
        real(path, data[:2])
        raise OSError("disk full")

    monkeypatch.setattr(memo, broken, partial_then_fail if broken == "_write_private"
                        else lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        store.create(b"audio", 1000)
    assert not list((tmp_path / "memos").glob("*.ogg"))


def test_an_unreadable_record_stays_listed_and_deletable(tmp_path):
    store = memo.MemoStore(tmp_path / "memos")
    good = store.create(b"audio", 1000)
    (tmp_path / "memos" / "20000101T000000Z-abcdef.json").write_text("{", encoding="utf-8")
    (tmp_path / "memos" / "20000101T000000Z-aaaaaa.json").write_text("[]", encoding="utf-8")
    (tmp_path / "memos" / "20000101T000000Z-bbbbbb.json").mkdir()
    (tmp_path / "memos" / "99999999T999999Z-cccccc.json").write_text("{", encoding="utf-8")  # impossible date
    memos, _ = store.page(10, None)
    # A directory with a record's name is not a memo: it is neither listed nor deletable.
    assert [m["id"] for m in memos] == ["99999999T999999Z-cccccc", good["id"], "20000101T000000Z-abcdef",
                                        "20000101T000000Z-aaaaaa"]
    assert memos[0]["createdAt"] is None and all(m.get("unreadable") for m in memos[2:])
    with pytest.raises(memo._Refusal):
        store.delete("20000101T000000Z-bbbbbb")
    memos = memos[1:]
    memos = [m for m in memos if m["id"] in (good["id"], "20000101T000000Z-abcdef")]
    assert memos[1]["unreadable"] is True and memos[1]["createdAt"] == "2000-01-01T00:00:00+00:00"
    store.delete("20000101T000000Z-abcdef")
    assert "20000101T000000Z-abcdef" not in [m["id"] for m in store.page(10, None)[0]]


def test_a_config_path_that_is_a_directory_fails_closed(tmp_path):
    (tmp_path / "scribe.toml").mkdir()  # what Docker leaves for a missing short-syntax bind
    with pytest.raises(memo.ConfigError, match="cannot read"):
        memo.load_config(str(tmp_path / "scribe.toml"), env=ENV)


def test_failed_transcription_keeps_audio_and_a_visible_record(tmp_path):
    def broken(ogg):
        raise memo.TranscriptionError("gateway returned HTTP 503")
    cfg = config(tmp_path, targets=TARGETS)
    server = memo.make_server(cfg, transcribe=broken)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        ctype, body = multipart({"audio": ("m.ogg", b"z" * 10)})
        status, _, data = request(base, "POST", "/v1/memos", body, {"Content-Type": ctype, **AUTH})
        assert status == 502
        assert (cfg.data_dir / (data["id"] + ".ogg")).read_bytes() == b"z" * 10
        failed_memo = request(base, "GET", "/v1/memos/" + data["id"], headers=AUTH)[2]
        assert failed_memo["rawTranscript"] is None and failed_memo["transcript"] is None
        live_draft = {"profile": "tasks", "target": "voice", "draft": "- [ ] Saved from preview",
                      "expectedRevision": 1, "clientRevision": 1}
        saved = request(base, "POST", f"/v1/memos/{data['id']}/live-draft", live_draft,
                        {**AUTH, "Idempotency-Key": "saved-after-stt-failure"})
        assert saved[0] == 200 and saved[2]["output"]["source"] == "client_submitted_live_draft"
        stale = {**live_draft, "expectedRevision": 2}
        assert request(base, "POST", f"/v1/memos/{data['id']}/live-draft", stale,
                       {**AUTH, "Idempotency-Key": "stale-after-stt-failure"})[0] == 409
        text_memo = request(base, "POST", "/v1/memos", {"transcript": "Not an audio recording."}, AUTH)[2]
        assert request(base, "POST", f"/v1/memos/{text_memo['id']}/live-draft", live_draft,
                       {**AUTH, "Idempotency-Key": "non-audio-live-draft"})[0] == 409
        assert request(base, "POST", f"/v1/memos/{data['id']}/process", {"profile": "note"}, AUTH)[0] == 409
    finally:
        server.shutdown()
        server.server_close()


def test_preflight_and_health(service):
    base, _, _ = service
    status, headers, _ = request(base, "OPTIONS", "/v1/memos/profiles/custom-abc123",
                                 headers={"Origin": "http://127.0.0.1:4000"})
    assert status == 204 and headers["Access-Control-Allow-Methods"] == "GET, POST, PUT, PATCH, DELETE"
    assert headers["Access-Control-Allow-Headers"] == "Content-Type, Idempotency-Key"
    assert request(base, "OPTIONS", "/v1/memos", headers={"Origin": "https://evil.example"})[0] == 403
    assert request(base, "GET", "/healthz")[0] == 200


def test_targets_list_ids_labels_and_default_without_aliases(service):
    base, _, _ = service
    status, _, data = request(base, "GET", "/v1/memos/targets", headers=AUTH)
    assert status == 200 and data == {"targets": [
        {"id": "voice", "label": "Voice LLM", "detail": "small", "default": True},
        {"id": "primary", "label": "Primary", "detail": "large", "default": False}]}


def test_builtin_profiles_are_listed_and_read_only(service):
    base, _, _ = service
    status, _, data = request(base, "GET", "/v1/memos/profiles", headers=AUTH)
    builtin = [p for p in data["profiles"] if p["builtin"]]
    assert status == 200 and len(builtin) >= 6
    assert {"email", "technical-doc", "note", "message", "minutes", "tasks", "clarify", "summary"} <= {
        p["id"] for p in builtin}
    assert all(p["prompt"] and p["label"] and p["target"] is None for p in builtin)
    task_prompt = next(profile["prompt"] for profile in builtin if profile["id"] == "tasks")
    assert "- [ ] Action | Deadline" in task_prompt
    assert 'Without a deadline use "- [ ] Action"' in task_prompt
    assert "Preserve facts, names, numbers and essential qualifiers exactly" in task_prompt
    assert "Do not invent details" in task_prompt
    assert "Keep dates identifying a document or event in the action" in task_prompt
    assert "Move only the requested day and time for the task itself" in task_prompt
    assert "Copy every other checklist line exactly and in order" in task_prompt
    assert "Keep existing checkboxes as they are, even if already checked" in task_prompt
    assert "Output the updated checklist exactly once" in task_prompt
    assert "Never include the input labels or the spoken instructions" in task_prompt
    assert request(base, "PUT", "/v1/memos/profiles/email", {"label": "Mine"}, AUTH)[0] == 403
    assert request(base, "DELETE", "/v1/memos/profiles/email", headers=AUTH)[0] == 403


def test_email_prompt_pins_one_sign_off_and_no_invented_names():
    prompt = next(p for pid, _, _, p in memo.BUILTIN_PROFILES if pid == "email")
    assert "Subject: <short subject>\n\n<greeting>\n\n<body in short paragraphs>\n\n<sign-off>" in prompt
    assert "otherwise it is exactly 'Hi,'" in prompt
    assert "'Thanks,' if the speaker thanked the recipient, otherwise 'Best,'" in prompt
    assert "Nothing comes after the sign-off" in prompt and "[Your Name]" in prompt
    assert "for example" not in prompt  # a small model copies example greetings into every email


def test_custom_profile_lifecycle_persists_in_the_store(service, tmp_path):
    base, store, _ = service
    status, _, created = request(base, "POST", "/v1/memos/profiles",
                                 {"label": "Standup", "prompt": "Write a standup update.", "target": "primary"}, AUTH)
    profile = created["profile"]
    assert status == 200 and re.fullmatch(r"custom-[0-9a-f]{6}", profile["id"])
    assert profile == {"id": profile["id"], "label": "Standup", "prompt": "Write a standup update.",
                       "description": "", "target": "primary", "builtin": False}
    status, _, edited = request(base, "PUT", "/v1/memos/profiles/" + profile["id"],
                                {"description": "Daily", "target": None}, AUTH)
    assert status == 200 and edited["profile"]["description"] == "Daily" and edited["profile"]["target"] is None
    # A fresh service over the same store sees it: custom profiles are server-side state.
    other, other_base = start(config(tmp_path, targets=TARGETS))
    try:
        listed = request(other_base, "GET", "/v1/memos/profiles", headers=AUTH)[2]["profiles"]
        assert [p["label"] for p in listed if not p["builtin"]] == ["Standup"]
    finally:
        other.shutdown()
        other.server_close()
    assert request(base, "DELETE", "/v1/memos/profiles/" + profile["id"], headers=AUTH)[:1] == (204,)
    assert request(base, "DELETE", "/v1/memos/profiles/" + profile["id"], headers=AUTH)[0] == 404
    assert json.loads((store / "profiles.json").read_text(encoding="utf-8")) == {"profiles": []}


@pytest.mark.parametrize("body", [
    {"prompt": "no label"},
    {"label": "no prompt"},
    {"label": "x", "prompt": "y", "target": "nowhere"},
    {"label": "x", "prompt": "y", "builtin": True},
    {"label": "x" * 81, "prompt": "y"},
])
def test_invalid_custom_profiles_are_refused(service, body):
    base, _, _ = service
    assert request(base, "POST", "/v1/memos/profiles", body, AUTH)[0] == 400


def test_process_appends_outputs_and_keeps_raw(service):
    base, store, rewriter = service
    memo_id = record(base, size=7)[2]["id"]
    status, _, first = request(base, "POST", f"/v1/memos/{memo_id}/process", {"profile": "note"}, AUTH)
    output = first["output"]
    assert status == 200 and output["profile"] == "note" and output["profileLabel"] == "Clean note"
    assert output["target"] == "voice" and output["model"] == "llm.voice-served"
    assert output["text"] == "[llm.voice] heard 7 bytes" and isinstance(output["ms"], int)
    assert re.fullmatch(r"out-[0-9a-f]{8}", output["id"]) and output["createdAt"]
    second = request(base, "POST", f"/v1/memos/{memo_id}/process", {"profile": "summary", "target": "primary"},
                     AUTH)[2]["output"]
    assert second["target"] == "primary" and second["text"] == "[llm.primary] heard 7 bytes"
    stored = request(base, "GET", "/v1/memos/" + memo_id, headers=AUTH)[2]
    assert stored["transcript"] == "heard 7 bytes" and stored["outputs"] == [output, second]
    assert [call[1] for call in rewriter.calls] == ["llm.voice", "llm.primary"]


def test_profile_target_is_used_when_the_request_names_none(service):
    base, _, rewriter = service
    profile = request(base, "POST", "/v1/memos/profiles",
                      {"label": "Big", "prompt": "Use the big model.", "target": "primary"}, AUTH)[2]["profile"]
    memo_id = record(base)[2]["id"]
    output = request(base, "POST", f"/v1/memos/{memo_id}/process", {"profile": profile["id"]}, AUTH)[2]["output"]
    assert output["target"] == "primary" and rewriter.calls[-1][:2] == ("Use the big model.", "llm.primary")


@pytest.mark.parametrize("error,status", [
    (memo.TranscriptionError("gateway returned HTTP 503"), 502),
    (TimeoutError("timed out"), 504),
])
def test_failed_rewrite_appends_nothing(service, error, status):
    base, _, rewriter = service
    memo_id = record(base)[2]["id"]
    rewriter.error = error
    assert request(base, "POST", f"/v1/memos/{memo_id}/process", {"profile": "note"}, AUTH)[0] == status
    assert request(base, "GET", "/v1/memos/" + memo_id, headers=AUTH)[2]["outputs"] == []


@pytest.mark.parametrize("body,status", [
    ({"profile": "sonnet"}, 400), ({"profile": "note", "target": "cloud"}, 400), ({"model": "x"}, 400)])
def test_process_refuses_unknown_profile_target_and_fields(service, body, status):
    base, _, rewriter = service
    memo_id = record(base)[2]["id"]
    assert request(base, "POST", f"/v1/memos/{memo_id}/process", body, AUTH)[0] == status
    assert rewriter.calls == []
    assert request(base, "POST", "/v1/memos/20200101T000000Z-abcdef/process", {"profile": "note"}, AUTH)[0] == 404


def test_history_pages_newest_first_and_delete_removes_everything(service):
    base, store, _ = service
    ids = {record(base, size=n)[2]["id"] for n in (1, 2, 3)}
    seen, cursor = [], None
    while True:
        query = "?limit=2" + (f"&before={cursor}" if cursor else "")
        page = request(base, "GET", "/v1/memos" + query, headers=AUTH)[2]
        seen += [m["id"] for m in page["memos"]]
        cursor = page["next"]
        if cursor is None:
            break
    assert set(seen) == ids and seen == sorted(seen, reverse=True) and len(seen) == 3
    victim = seen[0]
    assert request(base, "DELETE", "/v1/memos/" + victim, headers=AUTH)[0] == 204
    assert not (store / (victim + ".json")).exists() and not (store / (victim + ".ogg")).exists()
    assert request(base, "GET", "/v1/memos/" + victim, headers=AUTH)[0] == 404
    assert request(base, "GET", "/v1/memos/..%2Fprofiles", headers=AUTH)[0] == 404


def test_prototype_records_without_outputs_still_list(service):
    base, store, _ = service
    (store / "20251231T235959Z-0a0b0c.json").write_text(json.dumps(
        {"id": "20251231T235959Z-0a0b0c", "createdAt": "2025-12-31T23:59:59+00:00", "durationMs": 1,
         "transcript": "old"}), encoding="utf-8")
    listed = request(base, "GET", "/v1/memos", headers=AUTH)[2]["memos"]
    assert listed[-1] == {
        "id": "20251231T235959Z-0a0b0c",
        "origin": "glasses",
        "trainingPolicy": "excluded_device_terms",
        "createdAt": "2025-12-31T23:59:59+00:00",
        "durationMs": 1,
        "rawTranscript": "old",
        "transcript": "old",
        "transcriptRevision": 1,
        "outputs": [],
    }


def test_legacy_upload_mode_runs_one_profile(service):
    base, _, _ = service
    status, _, stored = record(base, size=4, mode=(None, b"tasks"))
    assert status == 200 and stored["transcript"] == "heard 4 bytes"
    assert [o["profile"] for o in stored["outputs"]] == ["tasks"]
    assert record(base, mode=(None, b"sonnet"))[0] == 400


def test_store_is_marked_and_refused_by_corpus_validation(service):
    _, store, _ = service
    assert (store / corpus.EVALUATION_EXCLUDED_MARKER).is_file()
    with pytest.raises(corpus.CorpusError, match="evaluation-excluded"):
        corpus._safe_audio_path(store / "cases.jsonl", "memo.wav")


def test_validate_reports_presence_without_secrets(tmp_path, capsys):
    path = write_manifest(tmp_path, BASE, '[scribe.targets.voice]\nmodel = "llm.voice"\n')
    import os as _os
    old = {k: _os.environ.get(k) for k in ENV}
    _os.environ.update(ENV)
    try:
        assert scribe_cli.main(["validate", "--config", path]) == 0
    finally:
        for k, v in old.items():
            _os.environ.pop(k, None) if v is None else _os.environ.__setitem__(k, v)
    out = capsys.readouterr().out
    report = json.loads(out.split("scribe validate: ", 1)[1])
    assert report["ok"] is True and report["logins"] == 2 and report["targets"] == ["voice"]
    assert report["builtin_profiles"] == 8
    for secret in ("ask_synthetic", LOGIN, "llm.voice"):
        assert secret not in out
    assert scribe_cli.main(["validate", "--config", str(tmp_path / "missing.toml")]) == 2


def test_malformed_content_length_is_refused_and_logged_safely(service, capfd):
    import http.client
    base, _, _ = service
    host, port = base.split("//", 1)[1].split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=5)
    conn.putrequest("POST", "/v1/memos")
    for name, value in {**AUTH, "Content-Type": "multipart/form-data; boundary=x", "Content-Length": "abc"}.items():
        conn.putheader(name, value)
    conn.endheaders()
    assert conn.getresponse().status == 413
    conn.close()
    assert request(base, "GET", "/healthz")[0] == 200  # the server keeps serving
    settle()
    err = capfd.readouterr().err
    assert '"bytes_in": -1' in err and "Traceback" not in err


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_recordings_longer_than_the_bound_are_refused():
    ogg = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
         "-ac", "1", "-ar", "16000", "-c:a", "libopus", "-f", "ogg", "pipe:1"],
        capture_output=True, check=True, timeout=60).stdout
    with pytest.raises(ValueError, match="longer than 2 seconds"):
        memo.ogg_to_wav(ogg, max_seconds=2)
    assert len(memo.ogg_to_wav(ogg, max_seconds=10)) > 44 + 4 * memo.BYTES_PER_SECOND


def test_recording_bound_is_configurable_and_bounded(tmp_path):
    assert memo.load_config(write_manifest(tmp_path, {**BASE, "max_recording_seconds": 300}), env=ENV
                            ).max_recording_seconds == 300
    with pytest.raises(memo.ConfigError, match="max_recording_seconds"):
        memo.load_config(write_manifest(tmp_path, {**BASE, "max_recording_seconds": 7200}), env=ENV)


def test_decodes_are_bounded_and_busy_uploads_keep_audio(tmp_path, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def slow(ogg):
        started.set()
        release.wait(5)
        return "slow"
    monkeypatch.setattr(memo, "_UPLOAD_SLOT_WAIT_SECONDS", 0.2)
    cfg = config(tmp_path, max_concurrent_transcriptions=1)
    server = memo.make_server(cfg, transcribe=slow)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    ctype, body = multipart({"audio": ("p.ogg", b"y" * 8)})
    headers = {"Content-Type": ctype, **AUTH}
    first = threading.Thread(target=request, args=(base, "POST", "/v1/memos/preview", body, headers))
    try:
        first.start()
        assert started.wait(5)
        assert request(base, "POST", "/v1/memos/preview", body, headers)[0] == 503  # preview never waits
        status, _, data = request(base, "POST", "/v1/memos", body, headers)
        assert status == 503 and (cfg.data_dir / (data["id"] + ".ogg")).exists()  # audio kept
        assert request(base, "GET", "/v1/memos/" + data["id"], headers=AUTH)[2]["transcript"] is None
    finally:
        release.set()
        first.join(5)
        server.shutdown()
        server.server_close()
    assert memo.load_config(write_manifest(tmp_path, {**BASE, "max_concurrent_transcriptions": 4}), env=ENV
                            ).max_concurrent_transcriptions == 4


# --- review fixes: admission, store privacy, scaffold credentials ------------

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX ownership and modes")


@posix_only
def test_store_is_private_and_files_are_owner_only(tmp_path):
    store_dir = tmp_path / "memos"
    store_dir.mkdir(mode=0o755)
    os.chmod(store_dir, 0o755)
    server, base = start(config(tmp_path))
    try:
        memo_id = record(base)[2]["id"]
    finally:
        server.shutdown()
        server.server_close()
    assert (os.stat(store_dir).st_mode & 0o777) == 0o700
    for name in (memo_id + ".ogg", memo_id + ".json", corpus.EVALUATION_EXCLUDED_MARKER):
        assert (os.stat(store_dir / name).st_mode & 0o777) == 0o600, name


@posix_only
def test_store_owned_by_another_user_is_refused(tmp_path, monkeypatch):
    (tmp_path / "memos").mkdir()
    real = os.geteuid()
    monkeypatch.setattr(memo.os, "geteuid", lambda: real + 1)
    with pytest.raises(OSError, match="owned by the service user"):
        memo.make_server(config(tmp_path))


@posix_only
def test_reference_scaffold_loads_with_a_key_beside_it_and_logins_from_operator_env(tmp_path, monkeypatch):
    example = Path(__file__).resolve().parents[2] / "examples" / "primary-node" / "scribe.toml"
    home = tmp_path / "home"
    home.mkdir()
    (home / "scribe.toml").write_bytes(example.read_bytes())
    key = home / "scribe.key"
    key.write_text("ask_scaffold\n", encoding="utf-8")
    key.chmod(0o600)
    (home / ".env").write_text("ANVIL_SCRIBE_LOGINS=owner@example.test\n", encoding="utf-8")
    monkeypatch.setenv("ANVIL_SERVING_HOME", str(home))
    monkeypatch.setenv("ANVIL_SERVING_NO_HOME_ENV", "1")
    monkeypatch.delenv("ANVIL_SCRIBE_LOGINS", raising=False)
    loaded = memo.load_config(str(home / "scribe.toml"))
    assert loaded.router_key == "ask_scaffold" and loaded.allowed_logins == {"owner@example.test"}
    key.unlink()
    with pytest.raises(memo.ConfigError, match="router_key_file"):
        memo.load_config(str(home / "scribe.toml"))


def test_connections_beyond_the_ceiling_are_dropped(tmp_path, monkeypatch):
    import socket
    monkeypatch.setattr(memo, "_MAX_CONNECTIONS", 1)
    monkeypatch.setattr(memo, "_SOCKET_TIMEOUT_SECONDS", 5)
    server, base = start(config(tmp_path))
    port = int(base.rsplit(":", 1)[1])
    idle = socket.create_connection(("127.0.0.1", port))
    try:
        import time as _time
        _time.sleep(0.2)  # the idle connection holds the only slot
        extra = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:  # dropped without a response: EOF, or a reset/abort depending on the OS
            extra.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
            assert extra.recv(64) == b""
        except ConnectionError:
            pass
        extra.close()
    finally:
        idle.close()
    _time.sleep(0.2)
    try:
        assert request(base, "GET", "/healthz")[0] == 200  # the slot is free again
    finally:
        server.shutdown()
        server.server_close()


def test_buffered_uploads_are_admitted_before_any_body_is_read(tmp_path, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def slow(ogg):
        started.set()
        release.wait(5)
        return "slow"
    monkeypatch.setattr(memo, "_MAX_BUFFERED_UPLOADS", 1)
    server = memo.make_server(config(tmp_path, max_concurrent_transcriptions=4), transcribe=slow)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    ctype, body = multipart({"audio": ("p.ogg", b"y" * 8)})
    first = threading.Thread(target=request, args=(base, "POST", "/v1/memos/preview", body,
                                                    {"Content-Type": ctype, **AUTH}))
    try:
        first.start()
        assert started.wait(5)
        assert request(base, "POST", "/v1/memos/preview", body, {"Content-Type": ctype, **AUTH})[0] == 503
        # Refused before reading: a head announcing a body that never comes still gets 503 at once.
        assert raw_response(base, "/v1/memos/preview", 1000).startswith(b"HTTP/1.0 503")
    finally:
        release.set()
        first.join(5)
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("path,ctype", [("/v1/memos/preview", "multipart/form-data; boundary=b"),
                                        ("/v1/memos/profiles", "application/json")])
def test_a_slowly_dripped_body_is_refused(tmp_path, monkeypatch, path, ctype):
    import socket
    import time as _time
    monkeypatch.setattr(memo, "_BODY_DEADLINE_SECONDS", 0.3)
    server, base = start(config(tmp_path))
    port = int(base.rsplit(":", 1)[1])
    conn = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        head = ("POST %s HTTP/1.1\r\nHost: x\r\nTailscale-User-Login: %s\r\n"
                "Content-Type: %s\r\nContent-Length: 100\r\n\r\n" % (path, LOGIN, ctype))
        conn.sendall(head.encode() + b"x" * 10)
        _time.sleep(0.5)
        conn.sendall(b"x" * 10)
        assert conn.recv(64).startswith(b"HTTP/1.0 408")
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


# --- Scribe v3 additive desktop API ----------------------------------------

def test_audio_upload_provenance_defaults_fail_closed_and_accepts_desktop_origins(service):
    base, store, _ = service
    status, _, default_memo = record(base, size=12)
    assert status == 200
    assert default_memo["origin"] == "glasses"
    assert default_memo["trainingPolicy"] == "excluded_device_terms"
    assert default_memo["rawTranscript"] == "heard 12 bytes"
    assert default_memo["transcript"] == "heard 12 bytes"
    assert default_memo["transcriptRevision"] == 1

    for origin, expected_policy in (
        ("glasses", "excluded_device_terms"),
        ("desktop_mic", "non_training_default"),
        ("desktop_import", "non_training_default"),
        ("web", "non_training_default"),
    ):
        st, _, stored = record(base, size=9, origin=(None, origin.encode()))
        assert st == 200 and stored["origin"] == origin and stored["trainingPolicy"] == expected_policy
        assert stored["rawTranscript"] == stored["transcript"] == "heard 9 bytes"
        assert stored["transcriptRevision"] == 1

    for bad_origin in (b"", b"desktop_typed", b"unknown", b"\xff"):
        assert record(base, size=4, origin=(None, bad_origin))[0] == 400
    assert record(base, size=4, trainingPolicy=(None, b"non_training_default"))[0] == 403
    assert (store / corpus.EVALUATION_EXCLUDED_MARKER).is_file()


def test_typed_json_memo_creation_persists_without_audio_and_validates(service):
    base, store, _ = service
    status, _, created = request(base, "POST", "/v1/memos", {"transcript": "Draft notes for Friday."}, AUTH)
    assert status == 201
    assert created["origin"] == "desktop_typed"
    assert created["trainingPolicy"] == "non_training_default"
    assert created["durationMs"] == 0
    assert created["rawTranscript"] == "Draft notes for Friday."
    assert created["transcript"] == "Draft notes for Friday."
    assert created["transcriptRevision"] == 1
    assert created["outputs"] == []
    assert (store / (created["id"] + ".json")).is_file()
    assert not (store / (created["id"] + ".ogg")).exists()
    if os.name == "posix":
        assert (os.stat(store / (created["id"] + ".json")).st_mode & 0o777) == 0o600

    # Content-Type with charset parameter and explicit "web" origin
    raw_body = json.dumps({"transcript": "Web note", "origin": "web"}).encode("utf-8")
    st, _, web_memo = request(base, "POST", "/v1/memos", raw_body,
                              {**AUTH, "Content-Type": "application/json; charset=utf-8"})
    assert st == 201 and web_memo["origin"] == "web" and web_memo["trainingPolicy"] == "non_training_default"

    # Validation failures
    for bad_body in (
        {"transcript": ""},
        {"transcript": "   \n\t  "},
        {"transcript": 123},
        {"transcript": "a" * (memo.MAX_TRANSCRIPT_BYTES + 1)},
        {"transcript": "ok", "origin": "glasses"},
        {"transcript": "ok", "origin": "desktop_mic"},
        {"transcript": "ok", "origin": ""},
        {"transcript": "ok", "origin": 7},
        {"transcript": "ok", "extra": "nope"},
        ["not-an-object"],
    ):
        assert request(base, "POST", "/v1/memos", bad_body, AUTH)[0] == 400
    # Multi-byte UTF-8 overflow (under _MAX_JSON_BODY on the wire, over MAX_TRANSCRIPT_BYTES UTF-8)
    utf8_overflow = json.dumps(
        {"transcript": "\u00e9" * (memo.MAX_TRANSCRIPT_BYTES // 2 + 1)}, ensure_ascii=False
    ).encode("utf-8")
    assert request(base, "POST", "/v1/memos", utf8_overflow, {**AUTH, "Content-Type": "application/json"})[0] == 400
    # Announce the oversize body without sending it: the server refuses before reading, so a client
    # still writing 512 KiB can hit a broken pipe instead of reading the 413.
    assert raw_response(base, "/v1/memos", memo._MAX_JSON_BODY + 1, "application/json").startswith(b"HTTP/1.0 413")
    assert request(base, "POST", "/v1/memos",
                   {"transcript": "ok", "trainingPolicy": "non_training_default"}, AUTH)[0] == 403


def test_patch_transcript_optimistic_concurrency_and_immutable_provenance(service):
    base, store, rewriter = service
    created = request(base, "POST", "/v1/memos", {"transcript": "Initial draft."}, AUTH)[2]
    memo_id = created["id"]

    # First edit succeeds and preserves rawTranscript, origin, trainingPolicy
    st, _, updated = request(base, "PATCH", f"/v1/memos/{memo_id}/transcript",
                             {"transcript": "Edited draft v2.", "expectedRevision": 1}, AUTH)
    assert st == 200
    assert updated["transcript"] == "Edited draft v2."
    assert updated["rawTranscript"] == "Initial draft."
    assert updated["transcriptRevision"] == 2
    assert updated["origin"] == "desktop_typed"
    assert updated["trainingPolicy"] == "non_training_default"

    # Stale expectedRevision returns 409 without mutating
    assert request(base, "PATCH", f"/v1/memos/{memo_id}/transcript",
                   {"transcript": "Stale edit", "expectedRevision": 1}, AUTH)[0] == 409
    assert request(base, "GET", f"/v1/memos/{memo_id}", headers=AUTH)[2]["transcript"] == "Edited draft v2."

    # Process uses updated working transcript and records transcriptRevision=2
    out = request(base, "POST", f"/v1/memos/{memo_id}/process",
                  {"profile": "note", "expectedRevision": 2}, AUTH)[2]["output"]
    assert out["transcriptRevision"] == 2
    assert out["mode"] == "base"
    assert out["steering"] is None
    assert "idempotencyKey" not in out
    assert rewriter.calls[-1][2] == "Edited draft v2."

    # Edit again to rev 3: old output keeps transcriptRevision=2 while memo moves to rev 3
    st, _, rev3 = request(base, "PATCH", f"/v1/memos/{memo_id}/transcript",
                          {"transcript": "Edited draft v3.", "expectedRevision": 2}, AUTH)
    assert st == 200 and rev3["transcriptRevision"] == 3 and rev3["rawTranscript"] == "Initial draft."
    assert rev3["outputs"][0]["transcriptRevision"] == 2

    # Invalid transcript or expectedRevision returns 400
    for bad in (
        {"transcript": "   ", "expectedRevision": 3},
        {"transcript": "a" * (memo.MAX_TRANSCRIPT_BYTES + 1), "expectedRevision": 3},
        {"transcript": "ok"},
        {"transcript": "ok", "expectedRevision": True},
        {"transcript": "ok", "expectedRevision": 0},
        {"transcript": "ok", "expectedRevision": "3"},
        {"transcript": "ok", "expectedRevision": 3, "unknown": 1},
    ):
        assert request(base, "PATCH", f"/v1/memos/{memo_id}/transcript", bad, AUTH)[0] == 400
    assert request(base, "PATCH", "/v1/memos/20200101T000000Z-abcdef/transcript",
                   {"transcript": "ok", "expectedRevision": 1}, AUTH)[0] == 404

    # Glasses provenance and trainingPolicy are permanently immutable via every mutation surface
    glasses = record(base, size=5)[2]
    gid = glasses["id"]
    assert glasses["origin"] == "glasses" and glasses["trainingPolicy"] == "excluded_device_terms"
    for method, path, payload in (
        ("PATCH", f"/v1/memos/{gid}/transcript", {"transcript": "edit", "expectedRevision": 1, "origin": "desktop_mic"}),
        ("PATCH", f"/v1/memos/{gid}/transcript", {"transcript": "edit", "expectedRevision": 1,
                                                  "trainingPolicy": "non_training_default"}),
        ("PATCH", f"/v1/memos/{gid}/transcript", {"transcript": "edit", "expectedRevision": 1,
                                                  "rawTranscript": "rewritten"}),
        ("PATCH", f"/v1/memos/{gid}", {"origin": "desktop_mic"}),
        ("PATCH", f"/v1/memos/{gid}", {"trainingPolicy": "non_training_default"}),
        ("PUT", f"/v1/memos/{gid}", {"origin": "desktop_mic"}),
        ("PUT", f"/v1/memos/{gid}", {"trainingPolicy": "non_training_default"}),
    ):
        assert request(base, method, path, payload, AUTH)[0] == 403
    after = request(base, "GET", f"/v1/memos/{gid}", headers=AUTH)[2]
    assert after["origin"] == "glasses" and after["trainingPolicy"] == "excluded_device_terms"
    assert after["rawTranscript"] == "heard 5 bytes" and after["transcriptRevision"] == 1

    # Direct store.update also enforces immutability and legacy glasses corruption fails closed
    direct = memo.MemoStore(store)
    with pytest.raises(memo._Refusal) as exc:
        direct.update(gid, lambda m: m.update(trainingPolicy="non_training_default"))
    assert exc.value.status == 403
    with pytest.raises(memo._Refusal) as exc:
        direct.update(gid, lambda m: m.update(origin="desktop_mic"))
    assert exc.value.status == 403
    with pytest.raises(memo._Refusal) as exc:
        direct.update(gid, lambda m: m.update(rawTranscript="tampered"))
    assert exc.value.status == 403
    # Even if a legacy file on disk had glasses paired with non_training_default, read fails closed
    (store / "20251230T000000Z-112233.json").write_text(json.dumps({
        "id": "20251230T000000Z-112233", "origin": "glasses", "trainingPolicy": "non_training_default",
        "createdAt": "2025-12-30T00:00:00+00:00", "durationMs": 5, "transcript": "legacy",
    }), encoding="utf-8")
    loaded = request(base, "GET", "/v1/memos/20251230T000000Z-112233", headers=AUTH)[2]
    assert loaded["origin"] == "glasses" and loaded["trainingPolicy"] == "excluded_device_terms"
    assert loaded["rawTranscript"] == "legacy" and loaded["transcriptRevision"] == 1


def test_process_steering_freeform_and_expected_revision(service):
    base, _, rewriter = service
    created = request(base, "POST", "/v1/memos", {"transcript": "Ship Friday at 3pm with Priya."}, AUTH)[2]
    memo_id = created["id"]

    # Built-in profile + steering appends steering after profile instructions with meaning rules intact
    st, _, res = request(base, "POST", f"/v1/memos/{memo_id}/process",
                         {"profile": "email", "steering": "Keep under four sentences."}, AUTH)
    assert st == 200
    out = res["output"]
    assert out["profile"] == "email" and out["profileLabel"] == "Email"
    assert out["steering"] == "Keep under four sentences."
    assert out["mode"] == "base" and out["transcriptRevision"] == 1
    sent_prompt = rewriter.calls[-1][0]
    assert "Subject: <short subject>" in sent_prompt
    assert sent_prompt.endswith("Keep under four sentences.")
    assert "preserving all meaning, facts, names, numbers" in sent_prompt

    # Freeform profile requires non-empty steering and retains meaning-preservation rules
    assert request(base, "POST", f"/v1/memos/{memo_id}/process", {"profile": "freeform"}, AUTH)[0] == 400
    assert request(base, "POST", f"/v1/memos/{memo_id}/process",
                   {"profile": "freeform", "steering": "   "}, AUTH)[0] == 400
    st, _, free_res = request(base, "POST", f"/v1/memos/{memo_id}/process",
                              {"profile": "freeform", "target": "primary",
                               "steering": "Rewrite as two crisp bullets."}, AUTH)
    assert st == 200
    free_out = free_res["output"]
    assert free_out["profile"] == "freeform" and free_out["profileLabel"] == "Freeform"
    assert free_out["steering"] == "Rewrite as two crisp bullets."
    assert free_out["target"] == "primary" and free_out["mode"] == "base"
    assert memo._RULES in rewriter.calls[-1][0] and "Rewrite as two crisp bullets." in rewriter.calls[-1][0]

    # Steering bounds and expectedRevision checks
    assert request(base, "POST", f"/v1/memos/{memo_id}/process",
                   {"profile": "note", "steering": "x" * (memo.MAX_STEERING_BYTES + 1)}, AUTH)[0] == 400
    assert request(base, "POST", f"/v1/memos/{memo_id}/process",
                   {"profile": "note", "steering": "\u00e9" * (memo.MAX_STEERING_BYTES // 2 + 1)}, AUTH)[0] == 400
    assert request(base, "POST", f"/v1/memos/{memo_id}/process",
                   {"profile": "note", "steering": 42}, AUTH)[0] == 400
    calls_before = len(rewriter.calls)
    assert request(base, "POST", f"/v1/memos/{memo_id}/process",
                   {"profile": "note", "expectedRevision": 99}, AUTH)[0] == 409
    assert request(base, "POST", f"/v1/memos/{memo_id}/process",
                   {"profile": "note", "expectedRevision": True}, AUTH)[0] == 400
    assert len(rewriter.calls) == calls_before


def test_process_idempotency_replay_conflict_receipts_and_delete(service, tmp_path):
    base, store, rewriter = service
    created = request(base, "POST", "/v1/memos", {"transcript": "Quarterly review points."}, AUTH)[2]
    memo_id = created["id"]

    # Unknown key reports not_found
    st, _, receipt = request(base, "GET", f"/v1/memos/{memo_id}/jobs/req-missing", headers=AUTH)
    assert st == 200 and receipt == {"memoId": memo_id, "idempotencyKey": "req-missing", "status": "not_found"}
    assert request(base, "GET", "/v1/memos/20200101T000000Z-abcdef/jobs/req-missing", headers=AUTH)[0] == 404
    assert request(base, "GET", f"/v1/memos/{memo_id}/jobs/" + "a" * 129, headers=AUTH)[0] == 400

    # Invalid Idempotency-Key headers are refused with 400
    for bad_key in ("", "a" * 129, "bad key", "a/b", "..", "key?x=1"):
        assert request(base, "POST", f"/v1/memos/{memo_id}/process", {"profile": "note"},
                       {**AUTH, "Idempotency-Key": bad_key})[0] == 400

    # First call commits output and succeeded receipt
    body = {"profile": "note", "steering": "Keep it tight.", "expectedRevision": 1}
    st1, _, first = request(base, "POST", f"/v1/memos/{memo_id}/process", body,
                            {**AUTH, "Idempotency-Key": "job:2026-01_a.1"})
    assert st1 == 200 and first["output"]["idempotencyKey"] == "job:2026-01_a.1"
    assert len(rewriter.calls) == 1
    if os.name == "posix":
        assert (os.stat(store / (memo_id + ".jobs.json")).st_mode & 0o777) == 0o600

    # Receipt is metadata-only (never leaks transcript, steering, or output text)
    st, _, ok_receipt = request(base, "GET", f"/v1/memos/{memo_id}/jobs/job:2026-01_a.1", headers=AUTH)
    assert st == 200 and ok_receipt["status"] == "succeeded" and ok_receipt["outputId"] == first["output"]["id"]
    assert ok_receipt["profile"] == "note" and ok_receipt["target"] == "voice" and ok_receipt["transcriptRevision"] == 1
    receipt_json = json.dumps(ok_receipt)
    jobs_disk = (store / (memo_id + ".jobs.json")).read_text(encoding="utf-8")
    for secret in ("Quarterly review points.", "Keep it tight.", first["output"]["text"]):
        assert secret not in receipt_json and secret not in jobs_disk

    # Edit transcript to rev 2; identical retry of the old key still returns the committed output without re-calling
    assert request(base, "PATCH", f"/v1/memos/{memo_id}/transcript",
                   {"transcript": "Quarterly review points v2.", "expectedRevision": 1}, AUTH)[0] == 200
    st2, _, replay = request(base, "POST", f"/v1/memos/{memo_id}/process", body,
                             {**AUTH, "Idempotency-Key": "job:2026-01_a.1"})
    assert st2 == 200 and replay["output"] == first["output"] and len(rewriter.calls) == 1
    assert len(request(base, "GET", f"/v1/memos/{memo_id}", headers=AUTH)[2]["outputs"]) == 1

    # Conflicting bodies with the same Idempotency-Key return 409 without calling gateway
    for conflicting in (
        {"profile": "summary", "steering": "Keep it tight.", "expectedRevision": 1},
        {"profile": "note", "target": "primary", "steering": "Keep it tight.", "expectedRevision": 1},
        {"profile": "note", "steering": "Different steering.", "expectedRevision": 1},
        {"profile": "note", "steering": "Keep it tight.", "expectedRevision": 2},
    ):
        assert request(base, "POST", f"/v1/memos/{memo_id}/process", conflicting,
                       {**AUTH, "Idempotency-Key": "job:2026-01_a.1"})[0] == 409
    assert len(rewriter.calls) == 1

    # Receipts persist across server restart
    other_rewriter = Rewriter()
    other, other_base = start(config(tmp_path, targets=TARGETS), rewrite=other_rewriter)
    try:
        st3, _, restarted_replay = request(other_base, "POST", f"/v1/memos/{memo_id}/process", body,
                                           {**AUTH, "Idempotency-Key": "job:2026-01_a.1"})
        assert st3 == 200 and restarted_replay["output"] == first["output"] and other_rewriter.calls == []
    finally:
        other.shutdown()
        other.server_close()

    # Failed rewrite records failed receipt with errorStatus and appends nothing
    rewriter.error = TimeoutError("slow")
    assert request(base, "POST", f"/v1/memos/{memo_id}/process", {"profile": "note"},
                   {**AUTH, "Idempotency-Key": "job-fail-1"})[0] == 504
    st, _, fail_receipt = request(base, "GET", f"/v1/memos/{memo_id}/jobs/job-fail-1", headers=AUTH)
    assert st == 200 and fail_receipt["status"] == "failed" and fail_receipt["errorStatus"] == 504
    assert "outputId" not in fail_receipt
    calls_after_fail = len(rewriter.calls)
    # Retrying the failed key returns the recorded error status without re-calling
    assert request(base, "POST", f"/v1/memos/{memo_id}/process", {"profile": "note"},
                   {**AUTH, "Idempotency-Key": "job-fail-1"})[0] == 504
    assert len(rewriter.calls) == calls_after_fail

    # Deleting the memo removes its job receipts ledger too
    assert request(base, "DELETE", f"/v1/memos/{memo_id}", headers=AUTH)[0] == 204
    assert not (store / (memo_id + ".jobs.json")).exists()


def test_pending_idempotency_receipt_visible_and_blocks_duplicate_in_flight(tmp_path):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def blocking_rewrite(prompt, alias, text):
        calls.append((prompt, alias, text))
        entered.set()
        release.wait(5)
        return "done", alias + "-served"

    server, base = start(config(tmp_path, targets=TARGETS), rewrite=blocking_rewrite)
    try:
        memo_id = request(base, "POST", "/v1/memos", {"transcript": "In flight test."}, AUTH)[2]["id"]
        result = {}

        def run_first():
            result["first"] = request(base, "POST", f"/v1/memos/{memo_id}/process",
                                      {"profile": "note"}, {**AUTH, "Idempotency-Key": "in-flight-1"})

        worker = threading.Thread(target=run_first)
        worker.start()
        assert entered.wait(5)

        # Receipt reports pending while rewrite is running
        st, _, pending = request(base, "GET", f"/v1/memos/{memo_id}/jobs/in-flight-1", headers=AUTH)
        assert st == 200 and pending["status"] == "pending" and "outputId" not in pending

        # Concurrent duplicate request with same Idempotency-Key gets 409 without double-calling
        assert request(base, "POST", f"/v1/memos/{memo_id}/process",
                       {"profile": "note"}, {**AUTH, "Idempotency-Key": "in-flight-1"})[0] == 409
        assert len(calls) == 1

        release.set()
        worker.join(5)
        assert result["first"][0] == 200
        st, _, done = request(base, "GET", f"/v1/memos/{memo_id}/jobs/in-flight-1", headers=AUTH)
        assert st == 200 and done["status"] == "succeeded" and done["outputId"] == result["first"][2]["output"]["id"]
    finally:
        release.set()
        server.shutdown()
        server.server_close()


def test_v3_logs_never_expose_transcript_steering_prompt_output_or_login(service, capfd):
    base, _, _ = service
    sentinels = [
        "SECRET_RAW_TRANSCRIPT_9911",
        "SECRET_EDITED_TRANSCRIPT_9922",
        "SECRET_STEERING_DIRECTIVE_9933",
        "SECRET_CUSTOM_PROMPT_9944",
        LOGIN,
    ]
    prof = request(base, "POST", "/v1/memos/profiles",
                   {"label": "Custom", "prompt": "SECRET_CUSTOM_PROMPT_9944"}, AUTH)[2]["profile"]
    created = request(base, "POST", "/v1/memos", {"transcript": "SECRET_RAW_TRANSCRIPT_9911"}, AUTH)[2]
    memo_id = created["id"]
    request(base, "PATCH", f"/v1/memos/{memo_id}/transcript",
            {"transcript": "SECRET_EDITED_TRANSCRIPT_9922", "expectedRevision": 1}, AUTH)
    request(base, "POST", f"/v1/memos/{memo_id}/process",
            {"profile": prof["id"], "steering": "SECRET_STEERING_DIRECTIVE_9933"},
            {**AUTH, "Idempotency-Key": "log-check-1"})
    request(base, "POST", f"/v1/memos/{memo_id}/process",
            {"profile": "freeform", "steering": "SECRET_STEERING_DIRECTIVE_9933"},
            {**AUTH, "Idempotency-Key": "log-check-1"})  # conflict 409
    request(base, "GET", f"/v1/memos/{memo_id}/jobs/log-check-1", headers=AUTH)
    settle()
    err = capfd.readouterr().err
    assert err.strip()
    for secret in sentinels:
        assert secret not in err


def test_delete_single_memo_output_preserves_memo_audio_provenance_and_cleans_job_receipt(service):
    base, store, rewriter = service
    stored = record(base, size=14)[2]
    memo_id = stored["id"]
    first = request(base, "POST", f"/v1/memos/{memo_id}/process",
                    {"profile": "note"}, {**AUTH, "Idempotency-Key": "del-key-1"})[2]["output"]
    second = request(base, "POST", f"/v1/memos/{memo_id}/process",
                     {"profile": "summary", "target": "primary"},
                     {**AUTH, "Idempotency-Key": "del-key-2"})[2]["output"]

    # Delete first output only
    st, _, updated = request(base, "DELETE", f"/v1/memos/{memo_id}/outputs/{first['id']}", headers=AUTH)
    assert st == 200
    assert [o["id"] for o in updated["outputs"]] == [second["id"]]
    assert updated["origin"] == "glasses" and updated["trainingPolicy"] == "excluded_device_terms"
    assert updated["rawTranscript"] == "heard 14 bytes" and updated["transcript"] == "heard 14 bytes"
    assert (store / (memo_id + ".ogg")).is_file()
    assert (store / (memo_id + ".json")).is_file()

    # Unknown memo or unknown/already-deleted output returns 404
    assert request(base, "DELETE", f"/v1/memos/{memo_id}/outputs/{first['id']}", headers=AUTH)[0] == 404
    assert request(base, "DELETE", f"/v1/memos/{memo_id}/outputs/out-deadbeef", headers=AUTH)[0] == 404
    assert request(base, "DELETE", f"/v1/memos/20200101T000000Z-abcdef/outputs/{second['id']}", headers=AUTH)[0] == 404

    # Deleted output's idempotency receipt is removed cleanly while sibling receipt stays intact
    st1, _, r1 = request(base, "GET", f"/v1/memos/{memo_id}/jobs/del-key-1", headers=AUTH)
    st2, _, r2 = request(base, "GET", f"/v1/memos/{memo_id}/jobs/del-key-2", headers=AUTH)
    assert st1 == 200 and r1["status"] == "not_found"
    assert st2 == 200 and r2["status"] == "succeeded" and r2["outputId"] == second["id"]

    # Re-running with del-key-1 now succeeds cleanly without dangling-output corruption
    calls_before = len(rewriter.calls)
    st3, _, retried = request(base, "POST", f"/v1/memos/{memo_id}/process",
                              {"profile": "note"}, {**AUTH, "Idempotency-Key": "del-key-1"})
    assert st3 == 200 and retried["output"]["id"] != first["id"] and len(rewriter.calls) == calls_before + 1


def test_builtin_and_custom_profile_target_override_and_precedence(service, tmp_path):
    base, store, rewriter = service
    memo_id = request(base, "POST", "/v1/memos", {"transcript": "Quarterly targets note."}, AUTH)[2]["id"]

    # Built-in prompt/label/description remain strictly read-only
    assert request(base, "PUT", "/v1/memos/profiles/email", {"label": "Mine"}, AUTH)[0] == 403
    assert request(base, "PUT", "/v1/memos/profiles/email", {"prompt": "Changed."}, AUTH)[0] == 403
    assert request(base, "PUT", "/v1/memos/profiles/email", {"description": "Changed."}, AUTH)[0] == 403
    assert request(base, "DELETE", "/v1/memos/profiles/email", headers=AUTH)[0] == 403
    assert request(base, "PATCH", "/v1/memos/profiles/email/target",
                   {"target": "primary", "prompt": "Changed."}, AUTH)[0] == 403

    # Set preferred target on built-in profile "email"
    st, _, patched = request(base, "PATCH", "/v1/memos/profiles/email/target", {"target": "primary"}, AUTH)
    assert st == 200 and patched["profile"]["id"] == "email" and patched["profile"]["builtin"] is True
    assert patched["profile"]["target"] == "primary"
    email_listed = next(p for p in request(base, "GET", "/v1/memos/profiles", headers=AUTH)[2]["profiles"]
                        if p["id"] == "email")
    assert email_listed["target"] == "primary"
    assert json.loads((store / "profiles.json").read_text(encoding="utf-8"))["builtinTargets"] == {"email": "primary"}

    # Custom profile CRUD preserves builtinTargets; PATCH /target also works on custom profiles
    custom = request(base, "POST", "/v1/memos/profiles",
                     {"label": "Brief", "prompt": "Write a brief."}, AUTH)[2]["profile"]
    assert json.loads((store / "profiles.json").read_text(encoding="utf-8"))["builtinTargets"] == {"email": "primary"}
    st, _, custom_patched = request(base, "PATCH", f"/v1/memos/profiles/{custom['id']}/target",
                                    {"target": "primary"}, AUTH)
    assert st == 200 and custom_patched["profile"]["target"] == "primary" and custom_patched["profile"]["builtin"] is False

    # Target precedence in /process: explicit body target -> profile target -> server default
    out_profile = request(base, "POST", f"/v1/memos/{memo_id}/process", {"profile": "email"}, AUTH)[2]["output"]
    assert out_profile["target"] == "primary" and rewriter.calls[-1][1] == "llm.primary"
    out_explicit = request(base, "POST", f"/v1/memos/{memo_id}/process",
                           {"profile": "email", "target": "voice"}, AUTH)[2]["output"]
    assert out_explicit["target"] == "voice" and rewriter.calls[-1][1] == "llm.voice"

    # Validation failures on PATCH /profiles/{id}/target
    for bad in ({"target": "nonexistent"}, {"target": 7}, {"target": ""}, {}, {"target": "voice", "extra": 1}):
        assert request(base, "PATCH", "/v1/memos/profiles/email/target", bad, AUTH)[0] == 400
    assert request(base, "PATCH", "/v1/memos/profiles/no-such-profile/target", {"target": "voice"}, AUTH)[0] == 404

    # Persists across restart AND falls back to server default if stored profile target is removed from config.targets
    voice_only = {"voice": memo.Target("Voice LLM", "llm.voice", "small", True)}
    restarted_rewriter = Rewriter()
    other, other_base = start(config(tmp_path, targets=voice_only), rewrite=restarted_rewriter)
    try:
        # Built-in override ("primary") is no longer in voice_only -> falls back to default ("voice")
        fallback_builtin = request(other_base, "POST", f"/v1/memos/{memo_id}/process",
                                   {"profile": "email"}, AUTH)[2]["output"]
        assert fallback_builtin["target"] == "voice" and restarted_rewriter.calls[-1][1] == "llm.voice"
        # Custom profile target ("primary") is no longer in voice_only -> falls back to default ("voice")
        fallback_custom = request(other_base, "POST", f"/v1/memos/{memo_id}/process",
                                  {"profile": custom["id"]}, AUTH)[2]["output"]
        assert fallback_custom["target"] == "voice" and restarted_rewriter.calls[-1][1] == "llm.voice"
    finally:
        other.shutdown()
        other.server_close()

    # Clearing built-in target restores server default ("voice") and omits empty builtinTargets from profiles.json
    st, _, cleared = request(base, "PATCH", "/v1/memos/profiles/email/target", {"target": None}, AUTH)
    assert st == 200 and cleared["profile"]["target"] is None
    assert "builtinTargets" not in json.loads((store / "profiles.json").read_text(encoding="utf-8"))
    out_default = request(base, "POST", f"/v1/memos/{memo_id}/process", {"profile": "email"}, AUTH)[2]["output"]
    assert out_default["target"] == "voice" and rewriter.calls[-1][1] == "llm.voice"


def test_idempotency_replay_survives_profile_target_change_and_custom_profile_deletion(service):
    base, _, rewriter = service
    memo_id = request(base, "POST", "/v1/memos", {"transcript": "Replay resilience test."}, AUTH)[2]["id"]

    # 1. Process built-in profile with omitted target (resolves to default "voice")
    st1, _, first = request(base, "POST", f"/v1/memos/{memo_id}/process",
                            {"profile": "email"}, {**AUTH, "Idempotency-Key": "k-target-drift"})
    assert st1 == 200 and first["output"]["target"] == "voice" and len(rewriter.calls) == 1

    # Change built-in "email" default target to "primary"
    assert request(base, "PATCH", "/v1/memos/profiles/email/target", {"target": "primary"}, AUTH)[0] == 200

    # Identical retry still replays 200 with the committed output without re-calling gateway
    st2, _, replay = request(base, "POST", f"/v1/memos/{memo_id}/process",
                             {"profile": "email"}, {**AUTH, "Idempotency-Key": "k-target-drift"})
    assert st2 == 200 and replay["output"] == first["output"] and len(rewriter.calls) == 1

    # Explicit {"profile": "email", "target": "voice"} differs from omitted target -> 409 (no false collision)
    assert request(base, "POST", f"/v1/memos/{memo_id}/process",
                   {"profile": "email", "target": "voice"},
                   {**AUTH, "Idempotency-Key": "k-target-drift"})[0] == 409
    assert len(rewriter.calls) == 1

    # 2. Custom profile deleted after commit -> identical retry still replays 200
    custom = request(base, "POST", "/v1/memos/profiles",
                     {"label": "Temp", "prompt": "Rewrite briefly."}, AUTH)[2]["profile"]
    st3, _, custom_out = request(base, "POST", f"/v1/memos/{memo_id}/process",
                                 {"profile": custom["id"]}, {**AUTH, "Idempotency-Key": "k-custom-del"})
    assert st3 == 200 and len(rewriter.calls) == 2
    assert request(base, "DELETE", f"/v1/memos/profiles/{custom['id']}", headers=AUTH)[0] == 204
    st4, _, custom_replay = request(base, "POST", f"/v1/memos/{memo_id}/process",
                                    {"profile": custom["id"]}, {**AUTH, "Idempotency-Key": "k-custom-del"})
    assert st4 == 200 and custom_replay["output"] == custom_out["output"] and len(rewriter.calls) == 2


def test_max_memo_jobs_evicts_oldest_completed_while_preserving_in_flight_pending(tmp_path, monkeypatch):
    monkeypatch.setattr(memo, "MAX_MEMO_JOBS", 3)
    entered, release = threading.Event(), threading.Event()

    def selective_rewrite(prompt, alias, text):
        if "HOLD_THIS_CALL" in prompt:
            entered.set()
            release.wait(5)
        return "rewritten", alias + "-served"

    server, base = start(config(tmp_path, targets=TARGETS), rewrite=selective_rewrite)
    try:
        memo_id = request(base, "POST", "/v1/memos", {"transcript": "Eviction test."}, AUTH)[2]["id"]
        result = {}

        def run_pending():
            result["pending"] = request(
                base, "POST", f"/v1/memos/{memo_id}/process",
                {"profile": "freeform", "steering": "HOLD_THIS_CALL"},
                {**AUTH, "Idempotency-Key": "pending-keep"},
            )

        worker = threading.Thread(target=run_pending)
        worker.start()
        assert entered.wait(5)

        # Complete 3 more requests -> 4 total exceeds MAX_MEMO_JOBS=3 -> oldest completed evicted, pending kept
        for key in ("done-1", "done-2", "done-3"):
            assert request(base, "POST", f"/v1/memos/{memo_id}/process",
                           {"profile": "note"}, {**AUTH, "Idempotency-Key": key})[0] == 200

        assert request(base, "GET", f"/v1/memos/{memo_id}/jobs/done-1", headers=AUTH)[2]["status"] == "not_found"
        assert request(base, "GET", f"/v1/memos/{memo_id}/jobs/pending-keep", headers=AUTH)[2]["status"] == "pending"
        assert request(base, "GET", f"/v1/memos/{memo_id}/jobs/done-2", headers=AUTH)[2]["status"] == "succeeded"
        assert request(base, "GET", f"/v1/memos/{memo_id}/jobs/done-3", headers=AUTH)[2]["status"] == "succeeded"

        release.set()
        worker.join(5)
        assert result["pending"][0] == 200
        assert request(base, "GET", f"/v1/memos/{memo_id}/jobs/pending-keep", headers=AUTH)[2]["status"] == "succeeded"
    finally:
        release.set()
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("fail_rewrite,expected_status", [(False, 404), (True, 502)])
def test_deleting_memo_while_process_in_flight_does_not_resurrect_jobs_file(tmp_path, fail_rewrite, expected_status):
    entered, release = threading.Event(), threading.Event()

    def slow_rewrite(prompt, alias, text):
        entered.set()
        release.wait(5)
        if fail_rewrite:
            raise memo.TranscriptionError("gateway returned HTTP 503")
        return "done", alias + "-served"

    server, base = start(config(tmp_path, targets=TARGETS), rewrite=slow_rewrite)
    store = tmp_path / "memos"
    try:
        memo_id = request(base, "POST", "/v1/memos", {"transcript": "Delete mid-flight."}, AUTH)[2]["id"]
        result = {}

        def run_process():
            result["res"] = request(base, "POST", f"/v1/memos/{memo_id}/process",
                                    {"profile": "note"}, {**AUTH, "Idempotency-Key": "mid-delete-1"})

        worker = threading.Thread(target=run_process)
        worker.start()
        assert entered.wait(5)
        assert (store / (memo_id + ".jobs.json")).is_file()

        assert request(base, "DELETE", f"/v1/memos/{memo_id}", headers=AUTH)[0] == 204
        assert not (store / (memo_id + ".json")).exists()
        assert not (store / (memo_id + ".jobs.json")).exists()

        release.set()
        worker.join(5)
        assert result["res"][0] == expected_status
        assert not (store / (memo_id + ".json")).exists()
        assert not (store / (memo_id + ".jobs.json")).exists()
    finally:
        release.set()
        server.shutdown()
        server.server_close()


def test_orphaned_pending_receipt_reconciles_to_failed_after_restart(tmp_path):
    store_dir = tmp_path / "memos"
    store = memo.MemoStore(store_dir)
    created = store.create_text("Crash recovery memo.")
    memo_id = created["id"]
    fp = memo._process_fingerprint("note", None, None, None)
    (store_dir / (memo_id + ".jobs.json")).write_text(json.dumps({
        "jobs": {
            "orphan-get": {
                "fingerprint": fp, "status": "pending", "profile": "note", "target": "voice",
                "transcriptRevision": 1, "createdAt": "2026-11-28T00:00:00+00:00",
                "updatedAt": "2026-11-28T00:00:00+00:00",
            },
            "orphan-post": {
                "fingerprint": fp, "status": "pending", "profile": "note", "target": "voice",
                "transcriptRevision": 1, "createdAt": "2026-11-28T00:00:00+00:00",
                "updatedAt": "2026-11-28T00:00:00+00:00",
            },
        }
    }), encoding="utf-8")

    rewriter = Rewriter()
    server, base = start(config(tmp_path, targets=TARGETS), rewrite=rewriter)
    try:
        # GET /jobs/{key} transitions orphaned pending -> failed (500) and persists it
        st, _, receipt = request(base, "GET", f"/v1/memos/{memo_id}/jobs/orphan-get", headers=AUTH)
        assert st == 200 and receipt["status"] == "failed" and receipt["errorStatus"] == 500
        on_disk = json.loads((store_dir / (memo_id + ".jobs.json")).read_text(encoding="utf-8"))["jobs"]
        assert on_disk["orphan-get"]["status"] == "failed" and on_disk["orphan-get"]["errorStatus"] == 500

        # POST /process with matching orphaned pending key also transitions to failed (500) without re-calling
        st2, _, _ = request(base, "POST", f"/v1/memos/{memo_id}/process",
                            {"profile": "note"}, {**AUTH, "Idempotency-Key": "orphan-post"})
        assert st2 == 500 and rewriter.calls == []
        on_disk = json.loads((store_dir / (memo_id + ".jobs.json")).read_text(encoding="utf-8"))["jobs"]
        assert on_disk["orphan-post"]["status"] == "failed" and on_disk["orphan-post"]["errorStatus"] == 500
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("corrupt_body", ["{", "[]", '{"jobs": []}'])
def test_corrupt_jobs_ledger_fails_closed_with_500(service, corrupt_body):
    base, store, rewriter = service
    memo_id = request(base, "POST", "/v1/memos", {"transcript": "Corrupt ledger test."}, AUTH)[2]["id"]
    jobs_path = store / (memo_id + ".jobs.json")
    jobs_path.write_text(corrupt_body, encoding="utf-8")

    assert request(base, "GET", f"/v1/memos/{memo_id}/jobs/any-key", headers=AUTH)[0] == 500
    assert request(base, "POST", f"/v1/memos/{memo_id}/process",
                   {"profile": "note"}, {**AUTH, "Idempotency-Key": "any-key"})[0] == 500
    assert rewriter.calls == []
    assert jobs_path.read_text(encoding="utf-8") == corrupt_body  # never silently overwritten


def test_duplicate_idempotency_key_header_and_missing_memo_404_precedence(service):
    import http.client
    base, _, rewriter = service
    memo_id = request(base, "POST", "/v1/memos", {"transcript": "Header hygiene test."}, AUTH)[2]["id"]

    # Duplicate Idempotency-Key headers are refused with 400
    host, port = base.split("//", 1)[1].split(":")
    payload = json.dumps({"profile": "note"}).encode("utf-8")
    conn = http.client.HTTPConnection(host, int(port), timeout=5)
    try:
        conn.putrequest("POST", f"/v1/memos/{memo_id}/process")
        conn.putheader("Tailscale-User-Login", LOGIN)
        conn.putheader("Origin", STUDIO)
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(len(payload)))
        conn.putheader("Idempotency-Key", "dup-1")
        conn.putheader("Idempotency-Key", "dup-2")
        conn.endheaders(payload)
        assert conn.getresponse().status == 400
    finally:
        conn.close()
    assert rewriter.calls == []

    # Nonexistent memo returns 404 BEFORE provenance/field validation on PUT and PATCH
    missing = "20200101T000000Z-abcdef"
    for method, path in (
        ("PUT", f"/v1/memos/{missing}"),
        ("PATCH", f"/v1/memos/{missing}"),
        ("PATCH", f"/v1/memos/{missing}/transcript"),
    ):
        assert request(base, method, path, {"origin": "desktop_mic", "trainingPolicy": "non_training_default"},
                       AUTH)[0] == 404


def test_patch_transcript_rejects_untranscribed_memo_and_stt_preserves_existing_transcript(tmp_path):
    entered, release = threading.Event(), threading.Event()
    store_dir = tmp_path / "memos"

    def slow_stt(ogg):
        entered.set()
        release.wait(5)
        return "late stt transcript"

    server = memo.make_server(config(tmp_path, targets=TARGETS), transcribe=slow_stt)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    result = {}
    try:
        worker = threading.Thread(target=lambda: result.setdefault("upload", record(base, size=10)))
        worker.start()
        assert entered.wait(5)

        listed = request(base, "GET", "/v1/memos", headers=AUTH)[2]["memos"]
        memo_id = listed[0]["id"]
        assert listed[0]["transcript"] is None

        # PATCH /transcript rejects editing while memo has no transcript yet (409)
        st, _, err = request(base, "PATCH", f"/v1/memos/{memo_id}/transcript",
                             {"transcript": "premature edit", "expectedRevision": 1}, AUTH)
        assert st == 409 and "no transcript" in err["error"]

        # Simulate a concurrent direct transcript edit before STT finishes; STT completion must not overwrite it
        memo.MemoStore(store_dir).update(memo_id, lambda m: m.update(transcript="user saved edit", transcriptRevision=2))
        release.set()
        worker.join(5)
        assert result["upload"][0] == 200
        after = request(base, "GET", f"/v1/memos/{memo_id}", headers=AUTH)[2]
        assert after["transcript"] == "user saved edit"
        assert after["rawTranscript"] == "late stt transcript"
        assert after["transcriptRevision"] == 2
    finally:
        release.set()
        server.shutdown()
        server.server_close()


def test_crashed_pending_receipt_heals_from_committed_output_and_delete_output_orders_jobs_first(tmp_path, monkeypatch):
    store_dir = tmp_path / "memos"
    store = memo.MemoStore(store_dir)
    created = store.create_text("Crash between memo and jobs write.")
    memo_id = created["id"]
    fp = memo._process_fingerprint("note", None, None, None)

    committed_get = {
        "id": "out-aaaabbbb", "profile": "note", "profileLabel": "Clean note",
        "steering": None, "target": "voice", "mode": "base", "model": "llm.voice-served",
        "transcriptRevision": 1, "text": "healed get output", "createdAt": "2026-11-28T00:00:01+00:00",
        "ms": 5, "idempotencyKey": "crashed-get",
    }
    committed_post = {
        "id": "out-ccccdddd", "profile": "note", "profileLabel": "Clean note",
        "steering": None, "target": "voice", "mode": "base", "model": "llm.voice-served",
        "transcriptRevision": 1, "text": "healed post output", "createdAt": "2026-11-28T00:00:02+00:00",
        "ms": 5, "idempotencyKey": "crashed-post",
    }
    store.update(memo_id, lambda m: m["outputs"].extend([committed_get, committed_post]))
    (store_dir / (memo_id + ".jobs.json")).write_text(json.dumps({
        "jobs": {
            "crashed-get": {
                "fingerprint": fp, "status": "pending", "profile": "note", "target": "voice",
                "transcriptRevision": 1, "createdAt": "2026-11-28T00:00:00+00:00",
                "updatedAt": "2026-11-28T00:00:00+00:00",
            },
            "crashed-post": {
                "fingerprint": fp, "status": "pending", "profile": "note", "target": "voice",
                "transcriptRevision": 1, "createdAt": "2026-11-28T00:00:00+00:00",
                "updatedAt": "2026-11-28T00:00:00+00:00",
            },
        }
    }), encoding="utf-8")

    rewriter = Rewriter()
    server, base = start(config(tmp_path, targets=TARGETS), rewrite=rewriter)
    try:
        # GET /jobs/{key} heals pending -> succeeded with committed outputId
        st, _, receipt = request(base, "GET", f"/v1/memos/{memo_id}/jobs/crashed-get", headers=AUTH)
        assert st == 200 and receipt["status"] == "succeeded" and receipt["outputId"] == "out-aaaabbbb"
        on_disk = json.loads((store_dir / (memo_id + ".jobs.json")).read_text(encoding="utf-8"))["jobs"]
        assert on_disk["crashed-get"]["status"] == "succeeded" and on_disk["crashed-get"]["outputId"] == "out-aaaabbbb"

        # POST /process heals pending -> succeeded and replays committed output without re-calling gateway
        st2, _, replayed = request(base, "POST", f"/v1/memos/{memo_id}/process",
                                   {"profile": "note"}, {**AUTH, "Idempotency-Key": "crashed-post"})
        assert st2 == 200 and replayed["output"] == committed_post and rewriter.calls == []
        on_disk = json.loads((store_dir / (memo_id + ".jobs.json")).read_text(encoding="utf-8"))["jobs"]
        assert on_disk["crashed-post"]["status"] == "succeeded" and on_disk["crashed-post"]["outputId"] == "out-ccccdddd"

        # delete_output writes <id>.jobs.json BEFORE <id>.json so no crash leaves a dangling succeeded receipt
        write_order = []
        real_write_json = memo._write_json

        def tracked_write_json(path, value):
            write_order.append(path.name)
            return real_write_json(path, value)

        monkeypatch.setattr(memo, "_write_json", tracked_write_json)
        assert request(base, "DELETE", f"/v1/memos/{memo_id}/outputs/out-aaaabbbb", headers=AUTH)[0] == 200
        assert write_order == [memo_id + ".jobs.json", memo_id + ".json"]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("damaged_doc", [
    {"jobs": {"k1": "not-a-dict"}},
    {"jobs": {"": {"status": "pending", "fingerprint": "abc"}}},
    {"jobs": {"k1": {"status": "unknown", "fingerprint": "abc"}}},
    {"jobs": {"k1": {"status": "pending"}}},
    {"jobs": {"k1": {"status": "succeeded", "fingerprint": "abc"}}},
    {"jobs": {"k1": {"status": "succeeded", "fingerprint": "abc", "outputId": "out-1", "errorStatus": 500}}},
    {"jobs": {"k1": {"status": "failed", "fingerprint": "abc", "errorStatus": True}}},
    {"jobs": {"k1": {"status": "failed", "fingerprint": "abc", "errorStatus": 502, "outputId": "out-1"}}},
    {"jobs": {"k1": {"status": "pending", "fingerprint": "abc", "outputId": "out-1"}}},
])
def test_damaged_job_ledger_entries_fail_closed_with_500(service, damaged_doc):
    base, store, rewriter = service
    memo_id = request(base, "POST", "/v1/memos", {"transcript": "Damaged entry test."}, AUTH)[2]["id"]
    jobs_path = store / (memo_id + ".jobs.json")
    raw = json.dumps(damaged_doc)
    jobs_path.write_text(raw, encoding="utf-8")

    assert request(base, "GET", f"/v1/memos/{memo_id}/jobs/k1", headers=AUTH)[0] == 500
    assert request(base, "POST", f"/v1/memos/{memo_id}/process",
                   {"profile": "note"}, {**AUTH, "Idempotency-Key": "k1"})[0] == 500
    assert rewriter.calls == []
    assert jobs_path.read_text(encoding="utf-8") == raw


def test_ascii_escaped_64k_utf8_transcript_fits_json_body_limit(service):
    base, _, _ = service
    # Exactly 64 KiB UTF-8 of 2-byte chars serialized with \uXXXX escaping (~196 KiB JSON wire bytes) -> 201
    max_text = "\u00e9" * (memo.MAX_TRANSCRIPT_BYTES // 2)
    assert len(max_text.encode("utf-8")) == memo.MAX_TRANSCRIPT_BYTES
    st, _, created = request(base, "POST", "/v1/memos", {"transcript": max_text}, AUTH)
    assert st == 201 and created["transcript"] == max_text

    # 64 KiB + 2 UTF-8 bytes serialized with \uXXXX escaping -> 400 (decoded UTF-8 limit, not 413)
    over_text = "\u00e9" * (memo.MAX_TRANSCRIPT_BYTES // 2 + 1)
    assert request(base, "POST", "/v1/memos", {"transcript": over_text}, AUTH)[0] == 400

    # Body larger than _MAX_JSON_BODY (512 KiB) -> 413 before reading, so send only the request head.
    assert raw_response(base, "/v1/memos", memo._MAX_JSON_BODY + 1, "application/json").startswith(b"HTTP/1.0 413")


@pytest.mark.parametrize("corrupt_profiles", ["{", "[]", '{"profiles": "bad"}', '{"profiles": [], "builtinTargets": []}'])
def test_corrupt_profiles_store_fails_closed_without_overwriting(service, corrupt_profiles):
    base, store, _ = service
    profiles_path = store / "profiles.json"
    profiles_path.write_text(corrupt_profiles, encoding="utf-8")

    assert request(base, "GET", "/v1/memos/profiles", headers=AUTH)[0] == 500
    assert request(base, "POST", "/v1/memos/profiles", {"label": "New", "prompt": "Test."}, AUTH)[0] == 500
    assert request(base, "PATCH", "/v1/memos/profiles/email/target", {"target": "primary"}, AUTH)[0] == 500
    assert profiles_path.read_text(encoding="utf-8") == corrupt_profiles


@pytest.mark.parametrize("path,ctype", [("/v1/memos/preview", "multipart/form-data; boundary=b"),
                                        ("/v1/memos/profiles", "application/json")])
def test_a_stalled_body_returns_408_and_logs_json(tmp_path, monkeypatch, capfd, path, ctype):
    import socket
    import time as _time
    monkeypatch.setattr(memo, "_SOCKET_TIMEOUT_SECONDS", 0.15)
    monkeypatch.setattr(memo, "_BODY_DEADLINE_SECONDS", 5.0)
    server, base = start(config(tmp_path))
    port = int(base.rsplit(":", 1)[1])
    conn = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        head = ("POST %s HTTP/1.1\r\nHost: x\r\nTailscale-User-Login: %s\r\n"
                "Content-Type: %s\r\nContent-Length: 100\r\n\r\n" % (path, LOGIN, ctype))
        started = _time.monotonic()
        conn.sendall(head.encode() + b"x" * 10)
        chunks = []
        while chunk := conn.recv(1024):
            chunks.append(chunk)
        reply = b"".join(chunks)
        elapsed = _time.monotonic() - started
        assert reply.startswith(b"HTTP/1.0 408")
        assert b"upload too slow" in reply
        assert elapsed < 2.0
    finally:
        conn.close()
        settle()
        server.shutdown()
        server.server_close()
    lines = [json.loads(line) for line in capfd.readouterr().err.splitlines() if line.startswith("{")]
    assert any(entry["path"] == path and entry["status"] == 408 for entry in lines)


def test_body_deadline_clamps_socket_timeout(tmp_path, monkeypatch):
    import socket
    import time as _time
    monkeypatch.setattr(memo, "_SOCKET_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(memo, "_BODY_DEADLINE_SECONDS", 0.2)
    server, base = start(config(tmp_path))
    port = int(base.rsplit(":", 1)[1])
    conn = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        head = ("POST /v1/memos/preview HTTP/1.1\r\nHost: x\r\nTailscale-User-Login: %s\r\n"
                "Content-Type: multipart/form-data; boundary=b\r\nContent-Length: 100\r\n\r\n" % LOGIN)
        started = _time.monotonic()
        conn.sendall(head.encode() + b"x" * 10)
        reply = conn.recv(1024)
        elapsed = _time.monotonic() - started
        assert reply.startswith(b"HTTP/1.0 408")
        assert elapsed < 1.5
    finally:
        conn.close()
        settle()
        server.shutdown()
        server.server_close()
