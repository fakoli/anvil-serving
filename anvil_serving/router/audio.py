"""Normalized request/response audio gateway for ``/v1/audio/*``.

The Anvil Voice realtime proxy handles a long-lived speech-to-speech loop.  This
module is its deliberately separate, one-shot sibling: it translates the
heterogeneous topology-owned STT/TTS serve contracts into JSON-only, base64-safe
responses for clients that have only the Capability Gateway base URL and bearer token.

This is not the chat policy pipeline and never falls back to a provider.  A
configured route is the only possible upstream, selected by the caller's
declared purpose or an opaque route id.  The caller never sends an upstream URL
or model name.

Content safety is a primary contract: audio bytes, base64 payloads, transcript
text, and synthesis input never enter :class:`DecisionLog`, stderr, or error
messages.  The decision trail contains only route id, byte counts, outcome,
and elapsed time.
"""

from __future__ import annotations

from .admission import owned_dispatch

import base64
import email.parser
import email.policy
import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import wave
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

from .backends.relay import RelayBackendError, Transport
from .config import AUDIO_STT, AUDIO_TTS, AudioRoute
from .decision_log import (
    AttemptRecord,
    DecisionLog,
    DecisionRecord,
    decision_line,
    safe_correlation,
    safe_gateway_request_id,
)

TRANSCRIPTIONS_PATH = "/v1/audio/transcriptions"
SPEECH_PATH = "/v1/audio/speech"
VOICES_PATH = "/v1/audio/voices"
_AUDIO_PATHS = {
    TRANSCRIPTIONS_PATH: AUDIO_STT,
    SPEECH_PATH: AUDIO_TTS,
}
_SAFE_VOICE_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_][A-Za-z0-9._-]{0,63}\Z")
_VOICE_MODES = frozenset({"default", "cycle", "random"})
_MAX_VOICES_LIST = 512

_STT_FORMATS: Mapping[str, Tuple[str, str]] = {
    "wav": ("audio/wav", "audio.wav"),
    "pcm16": ("audio/L16", "audio.pcm"),
    "webm_opus": ("audio/webm", "audio.webm"),
}
_TTS_CONTENT_TYPES = {
    "pcm16": {"audio/pcm", "audio/l16", "application/octet-stream"},
}


class _AudioDeadlineExceeded(Exception):
    """The total wall-clock deadline expired during an audio upstream hop."""


class _AudioResponseLimitExceeded(Exception):
    """The configured upstream response cap was exceeded."""

    def __init__(self, observed_bytes: int):
        super().__init__("audio upstream response exceeded its configured size limit")
        self.observed_bytes = observed_bytes


class _AudioUpstreamBadRequest(RelayBackendError):
    """The configured audio serve rejected the caller's request with HTTP 400."""

    def __init__(
        self,
        message: str = "audio upstream rejected request parameters",
        *,
        voice_error: bool = True,
    ):
        super().__init__(message)
        self.voice_error = voice_error


def _transport_accepts_method(transport: Callable[..., Any]) -> bool:
    import inspect

    try:
        params = inspect.signature(transport).parameters.values()
    except (TypeError, ValueError):
        return True
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "method"
        for p in params
    )


def _public_route_model(model: str) -> str:
    """Strip absolute local filesystem paths from public voice-catalog model labels."""
    import os
    from pathlib import PurePosixPath, PureWindowsPath

    cleaned = str(model or "").strip()
    if not cleaned:
        return ""
    is_win = "\\" in cleaned or (len(cleaned) >= 2 and cleaned[1] == ":" and cleaned[0].isalpha())
    pure = PureWindowsPath(cleaned) if is_win else PurePosixPath(cleaned)
    for part in pure.parts:
        if part.startswith("models--"):
            segments = part.removeprefix("models--").split("--")
            if len(segments) >= 2:
                return "/".join(segments)
    if is_win or os.path.isabs(cleaned) or cleaned.startswith("/"):
        return pure.name or "local-model"
    return cleaned


@dataclass(frozen=True)
class _AudioResponse:
    """Bounded upstream bytes plus safe response metadata."""

    body: bytes
    content_type: str
    headers: Mapping[str, str] = field(default_factory=dict)


def _deadline_transport(
    url: str,
    *,
    data: Optional[bytes] = None,
    headers: Mapping[str, str],
    timeout: float,
    max_bytes: Optional[int] = None,
    method: str = "POST",
) -> _AudioResponse:
    """Issue a bounded HTTP request with a true monotonic deadline, no proxy discovery or redirects.

    ``urllib`` follows redirects and only applies a socket-inactivity timeout,
    either of which could move private raw audio outside the configured Dark
    route.  ``http.client`` keeps the exact configured origin, ignores ambient
    HTTP(S)_PROXY variables, and reapplies the remaining deadline before each
    bounded response read.
    """
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    connection_cls = (
        http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    )
    deadline = time.monotonic() + timeout
    connection: Optional[http.client.HTTPConnection] = None

    def remaining() -> float:
        value = deadline - time.monotonic()
        if value <= 0:
            raise _AudioDeadlineExceeded()
        return value

    try:
        connection = connection_cls(parsed.hostname, parsed.port, timeout=remaining())
        connection.connect()
        if connection.sock is not None:
            connection.sock.settimeout(remaining())
        connection.putrequest(method, path, skip_accept_encoding=True)
        for name, value in headers.items():
            connection.putheader(name, value)
        if data is not None:
            connection.putheader("Content-Length", str(len(data)))
            connection.endheaders(data)
        else:
            connection.endheaders()
        if connection.sock is not None:
            connection.sock.settimeout(remaining())
        response = connection.getresponse()
        if response.status == 400:
            err_sample = b""
            try:
                if connection.sock is not None:
                    connection.sock.settimeout(remaining())
                err_sample = response.read1(4096)
                remaining()
            except _AudioDeadlineExceeded:
                raise
            except (socket.timeout, TimeoutError):
                raise _AudioDeadlineExceeded() from None
            except Exception:  # noqa: BLE001
                err_sample = b""
            raise _AudioUpstreamBadRequest(
                "audio upstream rejected request parameters",
                voice_error=(b"voice" in err_sample.lower()),
            )
        if not 200 <= response.status < 300:
            raise RelayBackendError("audio upstream returned an unsuccessful HTTP status")
        content_type = response.getheader("Content-Type", "").split(";", 1)[0].lower()
        safe_headers: Dict[str, str] = {}
        voice_header = response.getheader("X-Anvil-Voice-Id")
        if isinstance(voice_header, str) and _SAFE_VOICE_RE.fullmatch(voice_header.strip()):
            safe_headers["x-anvil-voice-id"] = voice_header.strip()
        chunks: list[bytes] = []
        size = 0
        while True:
            if connection.sock is not None:
                connection.sock.settimeout(remaining())
            read_size = min(64 * 1024, (max_bytes - size + 1) if max_bytes is not None else 64 * 1024)
            # read1 performs one buffered/socket read, allowing us to reapply
            # the remaining wall-clock budget between slow-drip chunks.
            chunk = response.read1(max(read_size, 1))
            if not chunk:
                break
            size += len(chunk)
            if max_bytes is not None and size > max_bytes:
                # Never retain the overflowing content, but preserve the safe
                # bounded count read to discover the breach for decision logs.
                raise _AudioResponseLimitExceeded(size)
            chunks.append(chunk)
        remaining()  # fail if EOF arrived just after the deadline
        return _AudioResponse(b"".join(chunks), content_type, safe_headers)
    except _AudioDeadlineExceeded:
        raise
    except _AudioResponseLimitExceeded:
        raise
    except (OSError, http.client.HTTPException) as exc:
        if time.monotonic() >= deadline or isinstance(exc, socket.timeout):
            raise _AudioDeadlineExceeded() from None
        raise RelayBackendError("audio upstream request failed") from None
    finally:
        if connection is not None:
            connection.close()


class AudioGatewayError(Exception):
    """A sanitized caller-facing audio gateway failure."""

    def __init__(self, status: int, etype: str, message: str, *, response_bytes: int = 0):
        super().__init__(message)
        self.status = status
        self.etype = etype
        # A safe, content-free quantity for the decision log.  It is populated
        # when a bounded upstream body was received but then rejected.
        self.response_bytes = response_bytes
        self.message = message


def audio_purpose_for_path(path: str) -> Optional[str]:
    """Return the expected purpose for a normalized audio endpoint."""
    return _AUDIO_PATHS.get(path)


def _multipart_encode(
    fields: Mapping[str, str],
    *,
    filename: str,
    content_type: str,
    audio: bytes,
) -> Tuple[bytes, str]:
    """Build the small multipart envelope expected by the configured STT serve."""
    boundary = uuid.uuid4().hex
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            (
                "--%s\r\n"
                "Content-Disposition: form-data; name=\"%s\"\r\n\r\n"
                "%s\r\n" % (boundary, name, value)
            ).encode("utf-8")
        )
    parts.append(
        (
            "--%s\r\n"
            "Content-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n"
            "Content-Type: %s\r\n\r\n" % (boundary, filename, content_type)
        ).encode("utf-8")
    )
    parts.extend((audio, ("\r\n--%s--\r\n" % boundary).encode("utf-8")))
    return b"".join(parts), boundary


def _decode_audio(value: object, limit: int) -> bytes:
    """Strictly decode an encoded audio field without retaining it in logs."""
    if not isinstance(value, str) or not value:
        raise AudioGatewayError(
            400, "invalid_request_error", "audio_b64 must be a non-empty base64 string"
        )
    # Base64 is at most four characters per three bytes.  Reject before decode
    # so a huge JSON string cannot trigger an oversized temporary allocation.
    max_encoded = ((limit + 2) // 3) * 4 + 4
    if len(value) > max_encoded:
        raise AudioGatewayError(
            413, "payload_too_large", "decoded audio exceeds the configured size limit"
        )
    try:
        decoded = base64.b64decode(value.encode("ascii"), validate=True)
    except (UnicodeEncodeError, ValueError) as exc:
        raise AudioGatewayError(
            400, "invalid_request_error", "audio_b64 must be valid base64"
        ) from exc
    if not decoded:
        raise AudioGatewayError(
            400, "invalid_request_error", "audio_b64 must decode to non-empty audio"
        )
    if len(decoded) > limit:
        raise AudioGatewayError(
            413, "payload_too_large", "decoded audio exceeds the configured size limit"
        )
    return decoded


def _duration_ms(audio: bytes, audio_format: str, sample_rate: Optional[int]) -> Optional[int]:
    """Best-effort duration metadata without inspecting or retaining content."""
    if audio_format == "pcm16" and sample_rate:
        return int(round((len(audio) / 2) * 1000 / sample_rate))
    if audio_format != "wav":
        return None
    try:
        with wave.open(io.BytesIO(audio), "rb") as wav:
            rate = wav.getframerate()
            if rate <= 0:
                return None
            return int(round(wav.getnframes() * 1000 / rate))
    except (EOFError, wave.Error):
        # The STT serve remains the audio-format authority.  A clip it accepts
        # but stdlib wave cannot inspect simply reports an unknown duration.
        return None


_STT_MAX_DURATION_SECONDS = 300
_STT_CANONICAL_SAMPLE_RATE = 16_000
_STT_MAX_PCM_BYTES = _STT_MAX_DURATION_SECONDS * _STT_CANONICAL_SAMPLE_RATE * 2
_STT_MAX_WAV_BYTES = _STT_MAX_PCM_BYTES + 4096
_STT_MULTIPART_ALLOWED_FIELDS = frozenset({"route", "purpose", "model", "language", "prompt", "response_format"})
_STT_RESPONSE_FORMATS = frozenset({"json", "text"})


def _is_canonical_pcm16_wav(raw: bytes) -> bool:
    """Return True only for a bounded, canonical mono 16 kHz 16-bit PCM WAV."""
    if not 44 <= len(raw) <= _STT_MAX_WAV_BYTES:
        return False
    if raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        return False
    if int.from_bytes(raw[4:8], "little") + 8 != len(raw):
        return False
    offset, chunks, data_size, valid_format = 12, 0, None, False
    while offset + 8 <= len(raw):
        chunks += 1
        size = int.from_bytes(raw[offset + 4 : offset + 8], "little")
        start = offset + 8
        if chunks > 32 or size > len(raw) - start:
            return False
        tag = raw[offset : offset + 4]
        if tag == b"fmt ":
            if valid_format or size < 16:
                return False
            fmt = (
                int.from_bytes(raw[start : start + 2], "little"),
                int.from_bytes(raw[start + 2 : start + 4], "little"),
                int.from_bytes(raw[start + 4 : start + 8], "little"),
                int.from_bytes(raw[start + 8 : start + 12], "little"),
                int.from_bytes(raw[start + 12 : start + 14], "little"),
                int.from_bytes(raw[start + 14 : start + 16], "little"),
            )
            if fmt != (1, 1, _STT_CANONICAL_SAMPLE_RATE, _STT_CANONICAL_SAMPLE_RATE * 2, 2, 16):
                return False
            valid_format = True
        elif tag == b"data":
            if not valid_format or data_size is not None or not 0 < size <= _STT_MAX_PCM_BYTES or size % 2:
                return False
            data_size = size
        offset = start + size + (size % 2)
    return (
        offset == len(raw)
        and valid_format
        and data_size is not None
        and len(raw) - data_size <= 4096
    )


def _normalize_stt_wav(
    audio: bytes,
    *,
    ffmpeg_bin: str = "ffmpeg",
    max_duration_seconds: int = _STT_MAX_DURATION_SECONDS,
) -> bytes:
    """Normalize arbitrary browser/OpenAI audio to canonical mono 16 kHz PCM16 WAV.

    Already-canonical WAV input passes through with zero subprocess overhead.
    Other formats decode from stdin pipe only (no network or secondary file
    access) and fail closed on invalid, empty, or >5-minute recordings.
    """
    if not audio:
        raise AudioGatewayError(400, "invalid_request_error", "audio file must be non-empty")
    if _is_canonical_pcm16_wav(audio):
        return audio
    max_pcm_bytes = max_duration_seconds * _STT_CANONICAL_SAMPLE_RATE * 2
    resolved_ffmpeg = shutil.which(ffmpeg_bin) or ffmpeg_bin
    try:
        result = subprocess.run(
            [
                resolved_ffmpeg,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-threads",
                "1",
                "-filter_threads",
                "1",
                "-filter_complex_threads",
                "1",
                "-protocol_whitelist",
                "pipe",
                "-format_whitelist",
                "wav,matroska,webm,ogg,mov,mp3,flac,aac",
                "-i",
                "pipe:0",
                "-map",
                "0:a:0",
                "-vn",
                "-sn",
                "-dn",
                "-map_metadata",
                "-1",
                "-ac",
                "1",
                "-ar",
                str(_STT_CANONICAL_SAMPLE_RATE),
                "-c:a",
                "pcm_s16le",
                "-threads",
                "1",
                "-t",
                str(max_duration_seconds + 1),
                "-f",
                "s16le",
                "pipe:1",
            ],
            input=audio,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
            env={"PATH": "/usr/bin:/bin", "LANG": "C"},
        )
    except subprocess.TimeoutExpired as exc:
        raise AudioGatewayError(
            400, "invalid_request_error", "audio transcoding timed out"
        ) from exc
    except OSError as exc:
        raise AudioGatewayError(
            502, "upstream_error", "audio transcoding is unavailable on this gateway"
        ) from exc
    pcm = result.stdout
    if result.returncode != 0 or not 0 < len(pcm) <= max_pcm_bytes or len(pcm) % 2:
        raise AudioGatewayError(
            400, "invalid_request_error", "recording is invalid or exceeds five minutes"
        )
    normalized = _pcm16_to_wav(pcm, _STT_CANONICAL_SAMPLE_RATE)
    if not _is_canonical_pcm16_wav(normalized):
        raise AudioGatewayError(
            502, "upstream_error", "normalized audio failed validation"
        )
    return normalized


def parse_stt_multipart(
    raw_body: bytes,
    content_type: str,
    max_input_bytes: int,
) -> Tuple[bytes, Dict[str, str]]:
    """Parse an OpenAI-compatible ``multipart/form-data`` STT upload using stdlib."""
    if not content_type or "\r" in content_type or "\n" in content_type:
        raise AudioGatewayError(
            400, "invalid_request_error", "invalid multipart Content-Type header"
        )
    header_block = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", "replace")
    msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(header_block + raw_body)
    if msg.get_content_type() != "multipart/form-data" or not msg.is_multipart():
        raise AudioGatewayError(
            400, "invalid_request_error", "expected multipart/form-data body"
        )
    parts = msg.get_payload()
    if not isinstance(parts, list) or len(parts) > 32:
        raise AudioGatewayError(
            400, "invalid_request_error", "invalid multipart form payload"
        )
    audio: Optional[bytes] = None
    fields: Dict[str, str] = {}
    for part in parts:
        name = part.get_param("name", header="content-disposition")
        if not isinstance(name, str) or not name:
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            payload = b""
        if not isinstance(payload, bytes):
            raise AudioGatewayError(
                400, "invalid_request_error", "nested multipart parts are not supported"
            )
        if name == "file":
            if audio is not None:
                raise AudioGatewayError(
                    400, "invalid_request_error", "multipart upload must contain a single file part"
                )
            if len(payload) > max_input_bytes:
                raise AudioGatewayError(
                    413, "payload_too_large", "uploaded audio exceeds the configured size limit"
                )
            audio = payload
        elif name in _STT_MULTIPART_ALLOWED_FIELDS:
            if len(payload) > 4096:
                raise AudioGatewayError(
                    400, "invalid_request_error", f"form field {name!r} is too large"
                )
            try:
                fields[name] = payload.decode("utf-8").strip()
            except UnicodeDecodeError as exc:
                raise AudioGatewayError(
                    400, "invalid_request_error", f"form field {name!r} must be UTF-8"
                ) from exc
    if not audio:
        raise AudioGatewayError(
            400, "invalid_request_error", "multipart upload must include a non-empty file part"
        )
    return audio, fields


def _pcm16_to_wav(pcm: bytes, sample_rate: int) -> bytes:
    """Wrap mono PCM16 in WAV so Parakeet receives its required rate metadata."""
    if len(pcm) % 2:
        raise AudioGatewayError(
            400, "invalid_request_error", "pcm16 audio must contain whole 16-bit samples"
        )
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return output.getvalue()


class AudioGateway:
    """Resolve configured audio routes and normalize their wire contracts."""

    def __init__(
        self,
        routes: Sequence[AudioRoute],
        *,
        max_input_bytes: int,
        max_output_bytes: int,
        max_text_chars: int,
        max_concurrency: int,
        default_timeout: float = 20.0,
        env: Optional[Mapping[str, str]] = None,
        transport: Optional[Transport] = None,
        decision_log: Optional[DecisionLog] = None,
        monotonic: Callable[[], float] = time.monotonic,
        transcoder: Optional[Callable[[bytes], bytes]] = None,
    ) -> None:
        self._transport: Transport = transport or _deadline_transport
        self._transcoder: Callable[[bytes], bytes] = transcoder or _normalize_stt_wav
        self._max_input_bytes = max_input_bytes
        self._max_output_bytes = max_output_bytes
        self._max_text_chars = max_text_chars
        self._default_timeout = default_timeout
        self._log = decision_log
        self._monotonic = monotonic
        self._limit = threading.BoundedSemaphore(max_concurrency)
        environ: Mapping[str, str] = os.environ if env is None else env
        self._routes: Dict[str, AudioRoute] = {}
        self._tokens: Dict[str, Optional[str]] = {}
        declared_by_purpose: Dict[str, list[AudioRoute]] = {}
        for route in routes:
            declared_by_purpose.setdefault(route.purpose, []).append(route)
            token: Optional[str] = None
            if route.auth_env:
                token = (environ.get(route.auth_env) or "").strip() or None
                if token is None:
                    print(
                        f"[anvil-serving] audio route {route.id!r} not bound: "
                        f"auth_env {route.auth_env!r} is unset/empty in the environment",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue
            self._routes[route.id] = route
            self._tokens[route.id] = token
        self._defaults: Dict[str, AudioRoute] = {}
        for purpose, declared in declared_by_purpose.items():
            selected = declared[0] if len(declared) == 1 else next(
                route for route in declared if route.default
            )
            # A route with an unresolved upstream credential is unavailable;
            # never silently select a different same-purpose route as fallback.
            if selected.id in self._routes:
                self._defaults[purpose] = selected

    def __len__(self) -> int:
        return len(self._routes)

    def has_purpose(self, purpose: str) -> bool:
        """Whether an authenticated request can select a bound route for purpose."""
        return any(route.purpose == purpose for route in self._routes.values())

    @property
    def paths(self) -> Tuple[str, ...]:
        """Configured and bound HTTP paths, for discovery and method handling."""
        return tuple(
            path for path, purpose in _AUDIO_PATHS.items() if self.has_purpose(purpose)
        )

    @property
    def max_input_bytes(self) -> int:
        return self._max_input_bytes

    @property
    def max_request_body_bytes(self) -> int:
        """Maximum JSON body accepted before base64/text materialization.

        The larger of a canonical base64 STT body and a worst-case UTF-8 TTS
        text body is used. A small structural allowance covers JSON keys,
        route/purpose metadata, and quotes without reopening the global 32 MiB
        front-door cap to audio callers.
        """
        encoded_audio = ((self._max_input_bytes + 2) // 3) * 4
        # ``json.dumps`` defaults to ensure_ascii=True.  A non-BMP code point
        # can therefore become a 12-byte surrogate-pair escape on the wire.
        encoded_text = self._max_text_chars * 12
        return max(encoded_audio, encoded_text) + 4096

    def acquire(self) -> bool:
        """Acquire the small audio-only admission pool without blocking."""
        return self._limit.acquire(blocking=False)

    def release(self) -> None:
        self._limit.release()

    @owned_dispatch("audio")
    def dispatch_transcription(
        self, body: Mapping[str, Any], *, correlation: Optional[Mapping[str, str]] = None, invocation=None
    ) -> Dict[str, Any]:
        """Normalize a JSON/base64 STT request through the configured route."""
        route = self._resolve(AUDIO_STT, body)
        audio = _decode_audio(body.get("audio_b64"), self._max_input_bytes)
        audio_format = body.get("format")
        if not isinstance(audio_format, str) or audio_format not in _STT_FORMATS:
            raise AudioGatewayError(
                400,
                "invalid_request_error",
                "format must be wav, pcm16, or webm_opus",
            )
        is_final = body.get("is_final")
        if not isinstance(is_final, bool):
            raise AudioGatewayError(
                400, "invalid_request_error", "is_final must be a boolean"
            )
        if not is_final:
            raise AudioGatewayError(
                422,
                "unsupported_audio_mode",
                "one-shot transcription accepts final audio only",
            )
        sample_rate = body.get("sample_rate")
        if audio_format == "pcm16":
            if (
                isinstance(sample_rate, bool)
                or not isinstance(sample_rate, int)
                or not (8_000 <= sample_rate <= 192_000)
            ):
                raise AudioGatewayError(
                    400,
                    "invalid_request_error",
                    "sample_rate must be an integer from 8000 through 192000 when format is pcm16",
                )
        elif sample_rate is not None:
            raise AudioGatewayError(
                400,
                "invalid_request_error",
                "sample_rate is valid only when format is pcm16",
            )

        content_type, filename = _STT_FORMATS[audio_format]
        started = self._monotonic()
        request_id = self._request_id(correlation)
        audit_correlation = dict(correlation or {})
        audit_correlation["request_id"] = request_id
        raw = b""
        try:
            upstream_audio = audio
            if audio_format == "pcm16":
                # Parakeet's probed multipart contract consumes a file and has no
                # separate sample-rate field. Wrap PCM16 in WAV rather than hoping
                # it infers a rate from a generic content type.
                upstream_audio = _pcm16_to_wav(audio, sample_rate)
                content_type, filename = _STT_FORMATS["wav"]
            elif audio_format == "webm_opus":
                # Normalize browser WebM/Opus to canonical 16 kHz mono PCM16 WAV
                # so WAV-only STT backends like Parakeet accept it directly.
                upstream_audio = self._transcoder(audio)
                content_type, filename = _STT_FORMATS["wav"]
            data, boundary = _multipart_encode(
                {"model": route.model}, filename=filename, content_type=content_type, audio=upstream_audio
            )
            raw = self._request(
                route,
                "/audio/transcriptions",
                data,
                {"Content-Type": "multipart/form-data; boundary=%s" % boundary},
                started,
                correlation=audit_correlation, invocation=invocation,
                expected_content_types=("application/json",),
            )
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                raise AudioGatewayError(
                    502, "upstream_error", "configured STT serve returned malformed JSON"
                ) from exc
            if not isinstance(payload, Mapping) or not isinstance(payload.get("text"), str):
                raise AudioGatewayError(
                    502, "upstream_error", "configured STT serve returned an invalid transcript"
                )
        except AudioGatewayError as exc:
            self._record(
                AUDIO_STT, route, outcome="error", request_bytes=len(audio),
                response_bytes=max(len(raw), exc.response_bytes),
                started=started, correlation=audit_correlation,
            )
            self._stderr_error(AUDIO_STT, route, exc)
            raise

        elapsed = self._elapsed_ms(started)
        self._record(
            AUDIO_STT, route, outcome="served", request_bytes=len(audio),
            response_bytes=len(raw), started=started, correlation=audit_correlation,
        )
        return {
            "text": payload["text"],
            "is_final": True,
            "duration_ms": _duration_ms(audio, audio_format, sample_rate),
            "model": route.model,
            "request_id": request_id,
            "latency_ms": elapsed,
        }

    @owned_dispatch("audio")
    def dispatch_transcription_multipart(
        self,
        audio: bytes,
        fields: Mapping[str, str],
        *,
        correlation: Optional[Mapping[str, str]] = None,
        invocation=None,
    ) -> Tuple[Dict[str, Any], str]:
        """Accept OpenAI-compatible ``multipart/form-data`` STT uploads and normalize to WAV."""
        if fields.get("purpose") and fields["purpose"] != AUDIO_STT:
            raise AudioGatewayError(
                400, "invalid_request_error", f"purpose must be {AUDIO_STT!r}"
            )
        selector: Dict[str, Any] = {"route": fields["route"]} if fields.get("route") else {"purpose": AUDIO_STT}
        route = self._resolve(AUDIO_STT, selector)
        response_format = fields.get("response_format") or "json"
        if response_format not in _STT_RESPONSE_FORMATS:
            raise AudioGatewayError(
                400,
                "invalid_request_error",
                "response_format must be json or text",
            )
        if not audio:
            raise AudioGatewayError(
                400, "invalid_request_error", "audio file must be non-empty"
            )
        if len(audio) > self._max_input_bytes:
            raise AudioGatewayError(
                413, "payload_too_large", "uploaded audio exceeds the configured size limit"
            )
        content_type, filename = _STT_FORMATS["wav"]
        upstream_fields: Dict[str, str] = {"model": route.model}
        if fields.get("language"):
            upstream_fields["language"] = fields["language"]
        if fields.get("prompt"):
            upstream_fields["prompt"] = fields["prompt"]
        started = self._monotonic()
        request_id = self._request_id(correlation)
        audit_correlation = dict(correlation or {})
        audit_correlation["request_id"] = request_id
        raw = b""
        try:
            upstream_audio = self._transcoder(audio)
            data, boundary = _multipart_encode(
                upstream_fields, filename=filename, content_type=content_type, audio=upstream_audio
            )
            raw = self._request(
                route,
                "/audio/transcriptions",
                data,
                {"Content-Type": "multipart/form-data; boundary=%s" % boundary},
                started,
                correlation=audit_correlation,
                invocation=invocation,
                expected_content_types=("application/json",),
            )
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                raise AudioGatewayError(
                    502, "upstream_error", "configured STT serve returned malformed JSON"
                ) from exc
            if not isinstance(payload, Mapping) or not isinstance(payload.get("text"), str):
                raise AudioGatewayError(
                    502, "upstream_error", "configured STT serve returned an invalid transcript"
                )
        except AudioGatewayError as exc:
            self._record(
                AUDIO_STT,
                route,
                outcome="error",
                request_bytes=len(audio),
                response_bytes=max(len(raw), exc.response_bytes),
                started=started,
                correlation=audit_correlation,
            )
            self._stderr_error(AUDIO_STT, route, exc)
            raise

        elapsed = self._elapsed_ms(started)
        self._record(
            AUDIO_STT,
            route,
            outcome="served",
            request_bytes=len(audio),
            response_bytes=len(raw),
            started=started,
            correlation=audit_correlation,
        )
        return (
            {
                "text": payload["text"],
                "is_final": True,
                "duration_ms": _duration_ms(upstream_audio, "wav", _STT_CANONICAL_SAMPLE_RATE),
                "model": route.model,
                "request_id": request_id,
                "latency_ms": elapsed,
            },
            response_format,
        )

    @owned_dispatch("audio")
    def dispatch_speech(
        self, body: Mapping[str, Any], *, correlation: Optional[Mapping[str, str]] = None, invocation=None
    ) -> Dict[str, Any]:
        """Normalize the raw PCM output from the configured TTS route."""
        route = self._resolve(AUDIO_TTS, body)
        text = body.get("input")
        if not isinstance(text, str) or not text:
            raise AudioGatewayError(
                400, "invalid_request_error", "input must be a non-empty string"
            )
        if len(text) > self._max_text_chars:
            raise AudioGatewayError(
                413, "payload_too_large", "input exceeds the configured text limit"
            )
        requested_format = body.get("response_format")
        if requested_format != "pcm16":
            raise AudioGatewayError(
                400,
                "invalid_request_error",
                "response_format must be pcm16",
            )
        requested_voice = body.get("voice")
        if requested_voice is not None:
            if not isinstance(requested_voice, str) or not _SAFE_VOICE_RE.fullmatch(requested_voice):
                raise AudioGatewayError(
                    400,
                    "invalid_request_error",
                    "voice must be a valid voice id, 'cycle', or 'random'",
                )

        upstream_payload: Dict[str, Any] = {
            "model": route.model,
            "input": text,
            # Kokoro's own "pcm16" spelling: "pcm".
            "response_format": "pcm",
        }
        if requested_voice is not None:
            upstream_payload["voice"] = requested_voice
        data = json.dumps(upstream_payload).encode("utf-8")
        started = self._monotonic()
        request_id = self._request_id(correlation)
        audit_correlation = dict(correlation or {})
        audit_correlation["request_id"] = request_id
        raw = b""
        response_headers: Mapping[str, str] = {}
        try:
            raw, response_headers = self._request_with_headers(
                route,
                "/audio/speech",
                data,
                {"Content-Type": "application/json"},
                started,
                correlation=audit_correlation, invocation=invocation,
                expected_audio_format=requested_format,
                bad_request_message=(
                    "requested voice is unavailable on this TTS route; call GET /v1/audio/voices"
                    if requested_voice is not None
                    else None
                ),
            )
        except AudioGatewayError as exc:
            self._record(
                AUDIO_TTS, route, outcome="error", request_bytes=len(data),
                response_bytes=max(len(raw), exc.response_bytes),
                started=started, correlation=audit_correlation,
            )
            self._stderr_error(AUDIO_TTS, route, exc)
            raise

        if not _valid_tts_audio(raw, requested_format):
            error = AudioGatewayError(
                502,
                "upstream_error",
                "configured TTS serve returned invalid audio for the requested format",
            )
            self._record(
                AUDIO_TTS, route, outcome="error", request_bytes=len(data),
                response_bytes=len(raw), started=started, correlation=audit_correlation,
            )
            self._stderr_error(AUDIO_TTS, route, error)
            raise error
        output = raw
        if len(output) > self._max_output_bytes:
            error = AudioGatewayError(
                413, "payload_too_large", "synthesized audio exceeds the configured size limit"
            )
            self._record(
                AUDIO_TTS, route, outcome="error", request_bytes=len(data),
                response_bytes=len(raw), started=started, correlation=audit_correlation,
            )
            self._stderr_error(AUDIO_TTS, route, error)
            raise error
        self._record(
            AUDIO_TTS, route, outcome="served", request_bytes=len(data),
            response_bytes=len(output), started=started, correlation=audit_correlation,
        )
        encoded_output = base64.b64encode(output).decode("ascii")
        response_body: Dict[str, Any] = {
            "audio_b64": encoded_output,
            "format": requested_format,
            "sample_rate": route.source_sample_rate,
            "model": route.model,
            "request_id": request_id,
            "latency_ms": self._elapsed_ms(started),
        }
        resolved_voice = response_headers.get("x-anvil-voice-id")
        if resolved_voice and _SAFE_VOICE_RE.fullmatch(resolved_voice):
            response_body["voice"] = resolved_voice
        elif requested_voice is not None and requested_voice.lower() not in _VOICE_MODES:
            response_body["voice"] = requested_voice
        return response_body

    @owned_dispatch("audio")
    def dispatch_voices(
        self,
        body: Optional[Mapping[str, Any]] = None,
        *,
        correlation: Optional[Mapping[str, str]] = None,
        invocation=None,
    ) -> Dict[str, Any]:
        """List available voice IDs from the configured TTS route."""
        selector = dict(body or {})
        if "route" not in selector and "purpose" not in selector:
            selector["purpose"] = AUDIO_TTS
        route = self._resolve(AUDIO_TTS, selector)
        started = self._monotonic()
        request_id = self._request_id(correlation)
        audit_correlation = dict(correlation or {})
        audit_correlation["request_id"] = request_id
        raw = b""
        try:
            raw, _headers = self._request_with_headers(
                route,
                "/audio/voices",
                None,
                {"Accept": "application/json"},
                started,
                correlation=audit_correlation,
                invocation=invocation,
                expected_content_types=("application/json",),
                method="GET",
            )
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                raise AudioGatewayError(
                    502, "upstream_error", "configured TTS serve returned malformed voice catalog JSON"
                ) from exc
            normalized = _normalize_voices_payload(payload)
        except AudioGatewayError as exc:
            self._record(
                AUDIO_TTS, route, outcome="error", request_bytes=0,
                response_bytes=max(len(raw), exc.response_bytes),
                started=started, correlation=audit_correlation,
            )
            self._stderr_error(AUDIO_TTS, route, exc)
            raise
        elapsed = self._elapsed_ms(started)
        self._record(
            AUDIO_TTS, route, outcome="served", request_bytes=0,
            response_bytes=len(raw), started=started, correlation=audit_correlation,
        )
        result: Dict[str, Any] = {
            "object": "list",
            "route": route.id,
            "model": _public_route_model(route.model),
            "data": normalized["data"],
            "request_id": request_id,
            "latency_ms": elapsed,
        }
        if normalized.get("default_voice") is not None:
            result["default_voice"] = normalized["default_voice"]
        if normalized.get("modes") is not None:
            result["modes"] = normalized["modes"]
        return result

    def route_id(self, purpose: str, body: Mapping[str, Any]) -> Optional[str]:
        """The route id this body selects, or None when dispatch would reject it.

        Device-key admission uses it as the audio model grant (ADR-0048). None is
        safe: the dispatch path resolves identically and fails before any upstream.
        """
        try:
            return self._resolve(purpose, body).id
        except AudioGatewayError:
            return None

    def _resolve(self, expected_purpose: str, body: Mapping[str, Any]) -> AudioRoute:
        route_id = body.get("route")
        requested_purpose = body.get("purpose")
        if route_id is not None:
            if not isinstance(route_id, str) or not route_id:
                raise AudioGatewayError(
                    400, "invalid_request_error", "route must be a non-empty string"
                )
            route = self._routes.get(route_id)
            if route is None or route.purpose != expected_purpose:
                raise AudioGatewayError(404, "route_not_found", "audio route is not configured")
            if requested_purpose is not None and requested_purpose != expected_purpose:
                raise AudioGatewayError(
                    400, "invalid_request_error", "purpose does not match this audio endpoint"
                )
            return route
        if requested_purpose != expected_purpose:
            raise AudioGatewayError(
                400,
                "invalid_request_error",
                "purpose is required and must match this audio endpoint",
            )
        route = self._defaults.get(expected_purpose)
        if route is None:
            raise AudioGatewayError(404, "route_not_found", "audio route is not configured")
        return route

    def _request(
        self,
        route: AudioRoute,
        suffix: str,
        data: bytes,
        headers: Mapping[str, str],
        started: float,
        correlation: Optional[Mapping[str, str]] = None,
        invocation=None,
        expected_audio_format: Optional[str] = None,
        expected_content_types: Optional[Sequence[str]] = None,
    ) -> bytes:
        raw, _headers = self._request_with_headers(
            route,
            suffix,
            data,
            headers,
            started,
            correlation=correlation,
            invocation=invocation,
            expected_audio_format=expected_audio_format,
            expected_content_types=expected_content_types,
        )
        return raw

    def _request_with_headers(
        self,
        route: AudioRoute,
        suffix: str,
        data: Optional[bytes],
        headers: Mapping[str, str],
        started: float,
        correlation: Optional[Mapping[str, str]] = None,
        invocation=None,
        expected_audio_format: Optional[str] = None,
        expected_content_types: Optional[Sequence[str]] = None,
        method: str = "POST",
        bad_request_message: Optional[str] = None,
    ) -> Tuple[bytes, Mapping[str, str]]:
        timeout = route.timeout if route.timeout is not None else self._default_timeout
        outbound_headers = dict(headers)
        if expected_audio_format is not None:
            outbound_headers["Accept"] = {
                "pcm16": "audio/pcm",
            }[expected_audio_format]
        token = self._tokens.get(route.id)
        if token:
            outbound_headers["Authorization"] = "Bearer " + token
        gateway_request_id = safe_gateway_request_id(
            (correlation or {}).get("gateway_request_id")
        )
        if gateway_request_id is not None:
            outbound_headers["X-Request-Id"] = gateway_request_id
        if invocation is not None:
            from .internal import UsageInvocation
            from .usage_store import RouteAssociation
            if type(invocation) is not UsageInvocation:
                raise ValueError("invalid accounting invocation")
            invocation.route = RouteAssociation(route_id=route.id, backend_id=route.id)
            invocation.dispatch()
        transport_kwargs: Dict[str, Any] = {
            "data": data,
            "headers": outbound_headers,
            "timeout": timeout,
            "max_bytes": self._max_output_bytes,
        }
        if method != "POST" and _transport_accepts_method(self._transport):
            transport_kwargs["method"] = method
        try:
            result = self._transport(
                route.base_url.rstrip("/") + suffix,
                **transport_kwargs,
            )
        except _AudioDeadlineExceeded:
            raise AudioGatewayError(
                504, "upstream_timeout", "configured audio serve exceeded its deadline"
            ) from None
        except _AudioResponseLimitExceeded as exc:
            raise AudioGatewayError(
                413,
                "payload_too_large",
                "audio upstream exceeded the configured size limit",
                response_bytes=exc.observed_bytes,
            ) from None
        except _AudioUpstreamBadRequest as exc:
            if bad_request_message is not None and exc.voice_error:
                raise AudioGatewayError(400, "invalid_request_error", bad_request_message) from exc
            if bad_request_message is not None:
                raise AudioGatewayError(
                    400, "invalid_request_error", "audio upstream rejected request parameters"
                ) from exc
            raise AudioGatewayError(
                502, "upstream_error", "configured audio serve failed; see router logs"
            ) from exc
        except RelayBackendError as exc:
            raise AudioGatewayError(
                502, "upstream_error", "configured audio serve failed; see router logs"
            ) from exc
        except Exception:  # noqa: BLE001 - transport details are never caller-safe
            raise AudioGatewayError(
                502, "upstream_error", "configured audio serve failed; see router logs"
            ) from None
        has_response_metadata = isinstance(result, _AudioResponse)
        response_headers: Mapping[str, str] = {}
        if has_response_metadata:
            raw = result.body
            content_type = result.content_type
            response_headers = result.headers or {}
            if not isinstance(raw, bytes) or not isinstance(content_type, str):
                raise AudioGatewayError(
                    502,
                    "upstream_error",
                    "configured audio serve returned an invalid response",
                )
        elif isinstance(result, bytes):
            # Hermetic injected transports predate the audio-specific transport
            # metadata. Their byte-only result is allowed in tests; production
            # uses _deadline_transport and validates Content-Type below.
            raw = result
            content_type = ""
        else:
            raise AudioGatewayError(
                502, "upstream_error", "configured audio serve returned an invalid response"
            )
        if self._monotonic() - started > timeout:
            raise AudioGatewayError(
                504,
                "upstream_timeout",
                "configured audio serve exceeded its deadline",
                response_bytes=len(raw),
            )
        if expected_audio_format is not None:
            expected_content_types = _TTS_CONTENT_TYPES[expected_audio_format]
        if (
            expected_content_types is not None
            and has_response_metadata
            and content_type not in expected_content_types
        ):
            raise AudioGatewayError(
                502,
                "upstream_error",
                "configured audio serve returned an unexpected media type",
                response_bytes=len(raw),
            )
        if len(raw) > self._max_output_bytes:
            # Custom/injected transports must obey the same cap as the default
            # urllib transport; never base64-encode an oversized response.
            raise AudioGatewayError(
                413,
                "payload_too_large",
                "synthesized audio exceeds the configured size limit",
                response_bytes=len(raw),
            )
        return raw, response_headers

    @staticmethod
    def _request_id(correlation: Optional[Mapping[str, str]]) -> str:
        requested = (correlation or {}).get("request_id")
        return requested or "aud_" + uuid.uuid4().hex

    def _elapsed_ms(self, started: float) -> int:
        return max(0, int(round((self._monotonic() - started) * 1000)))

    def _record(
        self,
        purpose: str,
        route: AudioRoute,
        *,
        outcome: str,
        request_bytes: int,
        response_bytes: int,
        started: float,
        correlation: Optional[Mapping[str, str]],
    ) -> None:
        served = outcome == "served"
        meta = correlation or {}
        record = DecisionRecord(
            kind="audio-" + purpose,
            requested_tier=route.id,
            attempts=(
                AttemptRecord(
                    tier_id=route.id,
                    succeeded=served,
                    reason="audio gateway" if served else "audio upstream error",
                    prompt_tokens=0,
                    completion_tokens=0,
                    outcome=outcome,
                ),
            ),
            served_tier=route.id if served else None,
            total_prompt_tokens=0,
            total_completion_tokens=0,
            route=purpose,
            request_id=safe_correlation(meta.get("request_id")),
            gateway_request_id=safe_gateway_request_id(
                meta.get("gateway_request_id")
            ),
            workbench_run_id=safe_correlation(meta.get("workbench_run_id")),
            task_id=safe_correlation(meta.get("task_id")),
            request_bytes=request_bytes,
            response_bytes=response_bytes,
            latency_ms=self._elapsed_ms(started),
        )
        if self._log is not None:
            self._log.record(record)
        print("[anvil] decision " + decision_line(record), file=sys.stderr, flush=True)

    @staticmethod
    def _stderr_error(purpose: str, route: AudioRoute, error: AudioGatewayError) -> None:
        # Content-free operator signal.  In particular, never render text,
        # audio_b64, decoded bytes, or the raw upstream URL.
        print(
            "[anvil] %d audio-%s route %r failed: %s"
            % (error.status, purpose, route.id, error.etype),
            file=sys.stderr,
            flush=True,
        )


def _normalize_voices_payload(payload: Any) -> Dict[str, Any]:
    """Normalize OpenAI/MLX-Audio and Kokoro-FastAPI voice list payloads without leaking paths."""
    if not isinstance(payload, Mapping):
        raise AudioGatewayError(
            502, "upstream_error", "configured TTS serve returned an invalid voice catalog"
        )
    raw_items = payload.get("data")
    if raw_items is None:
        raw_items = payload.get("voices")
    if not isinstance(raw_items, list):
        raise AudioGatewayError(
            502, "upstream_error", "configured TTS serve returned an invalid voice catalog"
        )
    normalized: list[Dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_items[:_MAX_VOICES_LIST]:
        if isinstance(item, str):
            vid = item.strip()
            if not _SAFE_VOICE_RE.fullmatch(vid) or vid in seen:
                continue
            seen.add(vid)
            normalized.append({"id": vid, "name": vid})
        elif isinstance(item, Mapping):
            vid = item.get("id")
            if not isinstance(vid, str):
                continue
            vid = vid.strip()
            if not _SAFE_VOICE_RE.fullmatch(vid) or vid in seen:
                continue
            seen.add(vid)
            name = item.get("name")
            entry: Dict[str, str] = {
                "id": vid,
                "name": name.strip() if isinstance(name, str) and name.strip() and len(name) <= 128 else vid,
            }
            for field_name in ("locale", "gender", "source_id"):
                val = item.get(field_name)
                if isinstance(val, str) and val.strip() and len(val) <= 64:
                    entry[field_name] = val.strip()
            normalized.append(entry)
    out: Dict[str, Any] = {"data": normalized}
    default_voice = payload.get("default_voice")
    if isinstance(default_voice, str) and _SAFE_VOICE_RE.fullmatch(default_voice.strip()):
        out["default_voice"] = default_voice.strip()
    raw_modes = payload.get("modes")
    if isinstance(raw_modes, list):
        modes = [m for m in raw_modes if isinstance(m, str) and m in {"fixed", "cycle", "random"}]
        if modes:
            out["modes"] = modes
    return out


def _valid_tts_audio(audio: bytes, requested_format: str) -> bool:
    """Validate the only live-qualified TTS output: raw little-endian PCM16."""
    return requested_format == "pcm16" and bool(audio) and len(audio) % 2 == 0
