"""Anvil Scribe: record-first dictation over the Capability Gateway (ADR-0048).

Anvil Scribe is its own product family. It consumes Anvil Voice speech-to-text
and the gateway's chat aliases, and never talks to a model serve directly.
Record first, rewrite later. A browser or WebView client posts an Ogg Opus memo.
The service converts it to 16 kHz mono PCM16 WAV with ffmpeg, transcribes it in
gateway-sized segments through ``POST /v1/audio/transcriptions`` with a
route-bound device key, and stores the audio and raw transcript. Live preview
transcribes a trailing window and stores nothing.

Afterwards the client may rewrite a stored memo with a profile (a saved prompt)
on an allowlisted target (a gateway chat alias). Each result is appended to the
memo's ``outputs``; the raw transcript is never replaced. Built-in profiles are
read-only; custom profiles live in the memo store so every device sees them.
History lists, reads and deletes memos.

Trust model: the listener binds loopback only, and the ``Tailscale-User-Login``
header is trusted because ``tailscale serve`` is the only remote path to it.
Logs carry method, path, status, sizes, timing and allow decisions only; never
audio, transcripts, prompts, outputs or identity values. Memo stores are
evaluation-excluded.
"""
from __future__ import annotations

import base64
import email.parser
import email.policy
import hashlib
import http.client
import ipaddress
import json
import os
import re
import secrets
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Mapping, Optional

from ..control_plane.mcp.auth_file import AuthFileError, read_private_auth_file
from ..envfile import resolve_env_value
from ..paths import config_path
from ..voice.corpus import EVALUATION_EXCLUDED_MARKER

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - requires-python >= 3.11
    tomllib = None

CONFIG_NAME = "scribe.toml"
_MAX_CONFIG_BYTES = 256 * 1024


class ConfigError(ValueError):
    """A fail-closed, secret-free Scribe configuration error."""

MEMOS_PATH = "/v1/memos"
PREVIEW_PATH = "/v1/memos/preview"
PROFILES_PATH = "/v1/memos/profiles"
TARGETS_PATH = "/v1/memos/targets"
CHAT_PATH = "/v1/chat/completions"
HEALTH_PATH = "/healthz"
TRANSCRIPTIONS_PATH = "/v1/audio/transcriptions"
IDENTITY_HEADER = "Tailscale-User-Login"
# Default: a local Studio/browser origin such as http://127.0.0.1:51358.
DEFAULT_ORIGIN_PATTERN = r"http://127\.0\.0\.1:\d{2,5}"
SAMPLE_RATE = 16_000
BYTES_PER_SECOND = SAMPLE_RATE * 2
# 130 s of PCM16 plus a header stays under the gateway's default 4 MiB decoded-input limit.
MAX_SEGMENT_SECONDS = 130
MAX_CUSTOM_PROFILES = 64
MAX_TRANSCRIPT_BYTES = 64 * 1024
MAX_STEERING_BYTES = 2048
MAX_LIVE_DRAFT_BYTES = 4096
MAX_IDEMPOTENCY_KEY_CHARS = 128
MAX_MEMO_JOBS = 256
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_JSON_BODY = 512 * 1024  # accommodates 6x \uXXXX JSON escaping of MAX_TRANSCRIPT_BYTES plus margin
_MAX_MULTIPART_PARTS = 16  # uploads send audio, durationMs, optional origin and legacy mode
_MAX_PART_HEADER_BYTES = 8192  # a browser part header is about 150 bytes
# One line ending of any style (CRLF, bare CR, bare LF), and two in a row (a blank line).
_LINE_END = re.compile(rb"\r\n|\r(?!\n)|\n")
_BLANK_LINE = re.compile(rb"(?:\r\n|\r(?!\n)|\n)(?:\r\n|\r(?!\n)|\n)")
_MEMO_ID = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{6}\Z")
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}\Z")
_IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
_PROFILES_FILE = "profiles.json"
MEMO_ORIGINS = frozenset({"glasses", "desktop_mic", "desktop_import", "desktop_typed", "web"})
AUDIO_MEMO_ORIGINS = frozenset({"glasses", "desktop_mic", "desktop_import", "web"})
TEXT_MEMO_ORIGINS = frozenset({"desktop_typed", "web"})
TRAINING_POLICY_EXCLUDED = "excluded_device_terms"
TRAINING_POLICY_NON_TRAINING = "non_training_default"
FREEFORM_PROFILE_ID = "freeform"
_KEYS = frozenset({
    "router_url", "router_key_env", "router_key_file", "route", "allowed_logins_env", "allowed_origin_pattern",
    "data_dir", "listen_host", "listen_port", "segment_seconds", "max_upload_bytes",
    "timeout_seconds", "conversion_timeout_seconds", "targets", "max_recording_seconds",
    "max_concurrent_transcriptions",
})
# A final upload waits this long for a decode slot; preview never waits.
_UPLOAD_SLOT_WAIT_SECONDS = 30
# Request admission before any body is read. Each buffered upload holds at most
# max_upload_bytes, so these bound memory and threads, not just decode work.
_MAX_CONNECTIONS = 16
_MAX_BUFFERED_UPLOADS = 4
_SOCKET_TIMEOUT_SECONDS = 30  # an idle or stalled socket is dropped
_BODY_DEADLINE_SECONDS = 60  # a body that drips in slower than this is refused
_TARGET_KEYS = frozenset({"label", "detail", "model", "default"})
_MARKER_TEXT = (
    "Anvil Scribe memos: user content, not evidence.\n"
    "Never use this audio, these transcripts, outputs or saved prompts to train,\n"
    "fine-tune, or evaluate a model.\n"
    "anvil-serving STT corpus validation refuses audio under this directory (ADR-0048).\n"
)

# Verified against a small non-thinking instruct model: it invents names unless told
# not to, and follows an exact line prefix only when the prompt spells it out.
_RULES = ("Output only the rewritten text, with no preamble or commentary. Keep the speaker's meaning, "
          "facts, names and numbers exactly. Do not invent details. The input is a speech-to-text "
          "transcript, so fix obvious recognition errors from context.")
_FREEFORM_PROMPT = (
    "Rewrite the transcript according to the additional user steering instructions below. "
    + _RULES
)
_TASK_LIST_PROMPT = (
    "Maintain a checklist of requests. Ignore explanations, background, completion status and comments. Never "
    "turn a statement about existing plans into a new task. Return only checklist lines, starting immediately "
    "with a checkbox. No heading or remarks. For new tasks use this format:\n"
    "- [ ] Action | Deadline\n"
    "Without a deadline use \"- [ ] Action\". Write concise actions in sentence case. Preserve facts, names, "
    "numbers and essential qualifiers exactly. Do not invent details. Keep dates identifying a document or "
    "event in the action. Move only the requested day and time for the task itself to the deadline field. "
    "Never repeat a deadline in the action. Ignore non-checklist lines in the current draft. Correct only the "
    "requested items. Copy every other checklist line exactly and in order. Keep existing checkboxes as they "
    "are, even if already checked. If nothing changed, return the checklist lines verbatim. Use only "
    "explicitly requested actions and deadlines. When replacing a deadline, discard its old time unless the "
    "new request includes one. Use neutral wording instead of first person. Capitalize the first word in each "
    "field. Output the updated checklist exactly once. Never include the input labels or the spoken instructions."
)
BUILTIN_PROFILES = (
    ("email", "Email", "A polished email in your voice.",
     # ponytail: an exact layout and one derived sign-off; a 4B instruct model otherwise adds
     # "[Your Name]", a second "Thanks" line, or copies example greetings. Live-checked 12/12.
     "Rewrite the transcript as a clear, friendly professional email. Use exactly this layout:\n"
     "Subject: <short subject>\n\n<greeting>\n\n<body in short paragraphs>\n\n<sign-off>\n\n"
     "The greeting is 'Hi <name>,' only when the speaker names the recipient; otherwise it is exactly 'Hi,'. "
     "The sign-off is one line: 'Thanks,' if the speaker thanked the recipient, otherwise 'Best,'. "
     "Nothing comes after the sign-off: no name, team, signature or placeholder such as [Your Name]. "
     + _RULES),
    ("technical-doc", "Technical doc", "A structured technical write-up.",
     "Rewrite the transcript as a structured technical document in Markdown: a title, a short overview, then "
     "sections with headings, numbered steps where there is a procedure, and code identifiers in backticks "
     "exactly as said. " + _RULES),
    ("note", "Clean note", "Filler removed, punctuation fixed, meaning unchanged.",
     "Clean up the transcript into a readable note: remove filler words and false starts, fix punctuation "
     "and casing, and break it into paragraphs. Do not change wording beyond that. " + _RULES),
    ("message", "Message", "A short chat or Slack message.",
     "Rewrite the transcript as a short, casual chat message suitable for Slack or iMessage: one to three "
     "sentences. " + _RULES),
    ("minutes", "Meeting minutes", "Summary, decisions and action items.",
     "Turn the transcript into meeting minutes in Markdown with sections: Summary, Decisions, Action items "
     "(each as '- [ ] owner: task' when an owner is mentioned). " + _RULES),
    ("tasks", "Task list", "Checkbox tasks, one per line.", _TASK_LIST_PROMPT),
    ("clarify", "Say it better", "A clearer, tighter version of what you meant.",
     "Rewrite the transcript to say the same thing more clearly and concisely, in the first person, keeping "
     "the tone. " + _RULES),
    ("summary", "Summary", "A two- or three-sentence TL;DR.",
     "Summarise the transcript in two or three sentences. " + _RULES),
)
_BUILTIN_PROFILE_IDS = frozenset(pid for pid, _, _, _ in BUILTIN_PROFILES)


class TranscriptionError(RuntimeError):
    """A content-free gateway transcription or rewrite failure."""


class _Refusal(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


@dataclass(frozen=True)
class Target:
    label: str
    model: str = field(repr=False)
    detail: str = ""
    default: bool = False


@dataclass(frozen=True)
class ScribeConfig:
    router_url: str
    router_key: str = field(repr=False)
    allowed_logins: frozenset = field(repr=False)
    data_dir: Path
    route: Optional[str] = None
    listen_host: str = "127.0.0.1"
    listen_port: int = 8790
    origin_pattern: re.Pattern = re.compile(DEFAULT_ORIGIN_PATTERN)
    segment_seconds: int = 110
    max_upload_bytes: int = 8 * 1024 * 1024
    # Bounds decoded PCM in memory (32 000 B/s): 900 s is about 29 MB per request.
    max_recording_seconds: int = 900
    # Each decode holds one recording's PCM in memory; this caps how many run at once.
    max_concurrent_transcriptions: int = 2
    timeout_seconds: float = 60.0
    # The client waits about 90 s; a rewrite past this bound fails with 504.
    conversion_timeout_seconds: float = 45.0
    targets: Mapping = field(default_factory=dict)


def _int(table, key, default, low, high):
    value = table.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise ConfigError("scribe.%s must be an integer from %d through %d" % (key, low, high))
    return value


def _str(table, key, default=None):
    value = table.get(key, default)
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ConfigError("scribe.%s must be a non-empty string" % key)
    return value.strip() if value is not None else None


def _seconds(table, key, default):
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= 600:
        raise ConfigError("scribe.%s must be from 1 through 600" % key)
    return float(value)


def _targets(table):
    raw = table.get("targets", {})
    if not isinstance(raw, dict) or len(raw) > 16:
        raise ConfigError("scribe.targets must be a table of at most 16 targets")
    targets = {}
    for target_id, spec in raw.items():
        if (_SLUG.fullmatch(target_id) is None or not isinstance(spec, dict)
                or set(spec) - _TARGET_KEYS or not isinstance(spec.get("model"), str)
                or not spec["model"].strip() or not isinstance(spec.get("default", False), bool)):
            raise ConfigError("scribe.targets.%s needs a lowercase id and a model alias" % target_id)
        detail = spec.get("detail", "")
        if not isinstance(detail, str):
            raise ConfigError("scribe.targets.%s.detail must be a string" % target_id)
        targets[target_id] = Target(label=_str(spec, "label", target_id), model=spec["model"].strip(),
                                    detail=detail.strip(), default=spec.get("default", False))
    defaults = [t for t in targets.values() if t.default]
    if len(targets) > 1 and len(defaults) != 1:
        raise ConfigError("scribe.targets needs exactly one default = true")
    if len(targets) == 1 and not defaults:
        (only,) = targets
        targets[only] = Target(targets[only].label, targets[only].model, targets[only].detail, True)
    return targets


def default_config_path() -> str:
    return config_path(CONFIG_NAME)


def load_config(path: Optional[str] = None, *, env: Optional[Mapping[str, str]] = None) -> ScribeConfig:
    """Load ``[scribe]`` and resolve its environment references, failing closed."""
    path = path or default_config_path()
    try:
        with open(path, "rb") as handle:
            payload = handle.read(_MAX_CONFIG_BYTES + 1)
        if len(payload) > _MAX_CONFIG_BYTES:
            raise ConfigError("Scribe config exceeds %d bytes: %s" % (_MAX_CONFIG_BYTES, path))
        data = tomllib.loads(payload.decode("utf-8"))
    except FileNotFoundError:
        raise ConfigError("Scribe config not found: %s" % path) from None
    except OSError as exc:  # a directory left by a missing bind mount, or no permission
        raise ConfigError("cannot read Scribe config %s: %s" % (path, type(exc).__name__)) from None
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError("cannot parse Scribe config %s: %s" % (path, exc)) from None
    table = data.get("scribe")
    if not isinstance(table, dict):
        raise ConfigError("Scribe config has no [scribe] table: %s" % path)
    unknown = sorted(set(table) - _KEYS)
    if unknown:
        raise ConfigError("unknown scribe keys: %s" % ", ".join(unknown))

    router_url = _str(table, "router_url")
    parsed = urllib.parse.urlsplit(router_url or "")
    try:
        port_ok = parsed.port != 0  # .port raises for a non-numeric or out-of-range port
    except ValueError:
        port_ok = False
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.query or parsed.fragment
            or not port_ok):
        raise ConfigError("scribe.router_url must be an http(s) gateway base URL")
    router_url = router_url.rstrip("/")
    if router_url.endswith("/v1"):
        router_url = router_url[:-3]

    def secret_reference(key):
        name = _str(table, key)
        if name is None:
            raise ConfigError("scribe.%s is required" % key)
        # Shell environment, then $ANVIL_SERVING_HOME/.env, then ~/.env (ADR-0033);
        # an explicit env mapping stays hermetic.
        value, _source = resolve_env_value(name, env=env)
        if not value:
            raise ConfigError("scribe.%s names %s, which is unset or empty" % (key, name))
        return value

    key_file = _str(table, "router_key_file")
    if (key_file is None) == (table.get("router_key_env") is None):
        raise ConfigError("scribe needs exactly one of router_key_env or router_key_file")
    if key_file is None:
        router_key = secret_reference("router_key_env")
    else:
        # A relative path sits beside the config, so the same file works on the host and
        # when both are mounted into /etc/anvil.
        key_path = os.path.join(os.path.dirname(os.path.abspath(path)), key_file)
        try:  # the protected file written by `router keys create --out`
            router_key = read_private_auth_file(key_path, max_bytes=4096).decode("utf-8").strip()
        except (AuthFileError, UnicodeDecodeError):
            raise ConfigError("scribe.router_key_file must be a private, non-empty key file") from None
        if not router_key:
            raise ConfigError("scribe.router_key_file must be a private, non-empty key file")
    logins = frozenset(s.strip() for s in secret_reference("allowed_logins_env").split(",") if s.strip())
    if not logins:
        raise ConfigError("scribe.allowed_logins_env resolves to no logins")

    data_dir = _str(table, "data_dir")
    if data_dir is None or not os.path.isabs(os.path.expanduser(data_dir)):
        raise ConfigError("scribe.data_dir must be an absolute path")

    listen_host = _str(table, "listen_host", "127.0.0.1")
    try:
        address = ipaddress.ip_address(listen_host)
        loopback = address.version == 4 and address.is_loopback  # the server binds AF_INET
    except ValueError:
        loopback = False
    if not loopback:
        # The identity header is only trustworthy when tailscale serve is the sole path in.
        raise ConfigError("scribe.listen_host must be an IPv4 loopback address")

    pattern = _str(table, "allowed_origin_pattern", DEFAULT_ORIGIN_PATTERN)
    try:
        origin_pattern = re.compile(pattern)
    except re.error as exc:
        raise ConfigError("scribe.allowed_origin_pattern is not a valid regex") from exc

    return ScribeConfig(
        router_url=router_url,
        router_key=router_key,
        allowed_logins=logins,
        data_dir=Path(os.path.expanduser(data_dir)),
        route=_str(table, "route"),
        listen_host=listen_host,
        listen_port=_int(table, "listen_port", 8790, 1, 65535),
        origin_pattern=origin_pattern,
        segment_seconds=_int(table, "segment_seconds", 110, 1, MAX_SEGMENT_SECONDS),
        max_upload_bytes=_int(table, "max_upload_bytes", 8 * 1024 * 1024, 1024, 32 * 1024 * 1024),
        max_recording_seconds=_int(table, "max_recording_seconds", 900, 1, 3600),
        max_concurrent_transcriptions=_int(table, "max_concurrent_transcriptions", 2, 1, 16),
        timeout_seconds=_seconds(table, "timeout_seconds", 60),
        conversion_timeout_seconds=_seconds(table, "conversion_timeout_seconds", 45),
        targets=_targets(table),
    )


def _form_parts(body: bytes, delimiter: bytes) -> list:
    """The parts between RFC 2046 delimiter lines, as raw bytes; nothing is parsed recursively.

    A delimiter starts a line and is followed only by optional ``--`` (the close), optional
    spaces or tabs, and a line ending. The line ending before a delimiter belongs to it.
    The preamble and epilogue are ignored.
    """
    parts, start, pos = [], None, 0
    while True:
        at = body.find(delimiter, pos)
        if at < 0:
            raise ValueError("multipart body has no closing delimiter")
        pos = at + 1
        if at and body[at - 1:at] not in (b"\n", b"\r"):
            continue  # mid-line occurrence: payload or header text, not a delimiter
        after = at + len(delimiter)
        close = body.startswith(b"--", after)
        end = after + 2 if close else after
        while body[end:end + 1] in (b" ", b"\t"):
            end += 1
        eol = 2 if body.startswith(b"\r\n", end) else 1 if body[end:end + 1] in (b"\r", b"\n") else 0
        if not eol and not (close and end == len(body)):
            continue  # text after the boundary on the same line: not a delimiter
        if start is not None:
            stop = at - (2 if body[at - 2:at] == b"\r\n" else 1)
            parts.append(body[start:max(start, stop)])
        if close:
            return parts
        start = pos = end + eol


def parse_multipart(content_type: Optional[str], body: bytes) -> dict:
    """Return ``{field: (filename, bytes)}`` for a flat multipart/form-data body.

    Only each part's headers are parsed. A part that declares multipart/* or message/* is
    kept as raw bytes, never expanded, so no body shape can make parsing explode.
    """
    if not content_type or not content_type.lower().startswith("multipart/form-data"):
        raise ValueError("expected multipart/form-data")
    if len(content_type) > _MAX_PART_HEADER_BYTES:  # header parsing cost grows with the value
        raise ValueError("multipart content type is too long")
    parser = email.parser.BytesParser(policy=email.policy.HTTP)
    # The boundary as an email parser reads it, however the header spells it (quoted,
    # RFC 2231 `boundary*=`, or after a look-alike parameter).
    head = b"Content-Type: " + content_type.encode("latin-1") + b"\r\n\r\n"
    try:
        boundary = parser.parsebytes(head, headersonly=True).get_boundary()
    except RecursionError:  # deeply nested comments in the header value
        raise ValueError("multipart content type is malformed") from None
    # RFC 2046 caps a boundary at 70 characters; a long periodic one would make the
    # delimiter scan below quadratic.
    if not boundary or not boundary.isascii() or len(boundary) > 70:
        raise ValueError("multipart body has no usable boundary")
    delimiter = b"--" + boundary.encode("ascii")
    # Uploads carry a handful of fields; this also bounds the delimiter scan below.
    if body.count(delimiter) > _MAX_MULTIPART_PARTS + 1:
        raise ValueError("too many multipart parts")
    fields = {}
    for chunk in _form_parts(body, delimiter):
        if not chunk:
            continue  # an empty part between two delimiters, as the email parser skips it
        # Parse only a small header block: the header parser builds a token tree for the
        # whole value, so a megabyte of parameters would cost a gigabyte of memory.
        split = _part_header_end(chunk)
        try:
            part = parser.parsebytes(chunk[:split], headersonly=True)
            encoding = (part.get("Content-Transfer-Encoding") or "binary").strip().lower()
            name, filename = part.get_param("name", header="content-disposition"), part.get_filename()
        except RecursionError:  # deeply nested comments in a header value
            raise ValueError("multipart part headers are malformed") from None
        if encoding not in ("7bit", "8bit", "binary"):
            raise ValueError("multipart transfer encodings are not accepted")
        if name:
            fields[name] = (filename, chunk[split:])  # the exact payload bytes
    return fields


def _part_header_end(chunk: bytes) -> int:
    """Offset just past the blank line that ends a part's headers, within the header limit."""
    window = chunk[:_MAX_PART_HEADER_BYTES + 4]
    leading = _LINE_END.match(window)  # a part with no headers starts with its blank line
    if leading:
        return leading.end()
    blank = _BLANK_LINE.search(window)  # the first line end followed by an empty line
    if blank is None:
        raise ValueError("multipart part headers are missing or too long")
    return blank.end()


def ogg_to_wav(ogg: bytes, max_seconds: int = 900) -> bytes:
    """Ogg Opus to 16 kHz mono PCM16 WAV through ffmpeg pipes, with no temporary files.

    Compressed Opus is tiny, so the upload limit alone does not bound decoded size.
    ffmpeg stops one second past ``max_seconds``; a longer recording is refused.
    """
    result = subprocess.run(
        # The input is untrusted: pin the Ogg demuxer and allow only the pipe protocol,
        # so a crafted body can never make ffmpeg probe another format or open a URL.
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "pipe", "-f", "ogg",
         "-i", "pipe:0", "-t", str(max_seconds + 1),
         "-ac", "1", "-ar", str(SAMPLE_RATE), "-sample_fmt", "s16", "-f", "wav", "pipe:1"],
        input=ogg, capture_output=True, timeout=60, check=False)
    if result.returncode != 0 or len(result.stdout) <= 44:
        raise ValueError("audio could not be decoded")
    if len(result.stdout) > 44 + max_seconds * BYTES_PER_SECOND + BYTES_PER_SECOND // 10:
        raise ValueError("recording is longer than %d seconds" % max_seconds)
    return result.stdout


def wav_to_wav(wav: bytes, max_seconds: int = 900) -> bytes:
    """Accept one complete regular native WAV recording and rebuild its canonical header."""
    if len(wav) < 12 or wav[:4] != b"RIFF" or wav[8:12] != b"WAVE":
        raise ValueError("audio could not be decoded")
    if struct.unpack("<I", wav[4:8])[0] != len(wav) - 8:
        raise ValueError("WAV RIFF size is invalid")
    offset, fmt, pcm = 12, None, None
    while offset < len(wav):
        if offset + 8 > len(wav):
            raise ValueError("WAV chunk header is incomplete")
        name, size = wav[offset:offset + 4], struct.unpack("<I", wav[offset + 4:offset + 8])[0]
        start, end = offset + 8, offset + 8 + size
        if end > len(wav):
            raise ValueError("WAV chunk is incomplete")
        if name == b"fmt ":
            if fmt is not None or size != 16:
                raise ValueError("WAV format is invalid")
            fmt = struct.unpack("<HHIIHH", wav[start:end])
        elif name == b"data":
            if pcm is not None:
                raise ValueError("WAV has multiple data chunks")
            pcm = wav[start:end]
        offset = end + (size & 1)
        if offset > len(wav):
            raise ValueError("WAV padding is incomplete")
    if offset != len(wav) or fmt != (1, 1, SAMPLE_RATE, BYTES_PER_SECOND, 2, 16):
        raise ValueError("WAV must be 16 kHz mono PCM16")
    if not pcm:
        raise ValueError("audio could not be decoded")
    if len(pcm) % 2:
        raise ValueError("WAV PCM16 data has an odd byte count")
    if len(pcm) > max_seconds * BYTES_PER_SECOND:
        raise ValueError("recording is longer than %d seconds" % max_seconds)
    return wav_header(len(pcm)) + pcm


def audio_to_wav(audio: bytes, max_seconds: int = 900) -> tuple[str, bytes]:
    """Normalize accepted Ogg Opus or native capture WAV, without format guessing."""
    if audio.startswith(b"OggS"):
        return "ogg", ogg_to_wav(audio, max_seconds)
    if audio.startswith(b"RIFF") and audio[8:12] == b"WAVE":
        return "wav", wav_to_wav(audio, max_seconds)
    raise ValueError("audio must be Ogg Opus or 16 kHz mono PCM16 WAV")


def wav_header(pcm_len: int) -> bytes:
    return (b"RIFF" + struct.pack("<I", 36 + pcm_len) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, SAMPLE_RATE, BYTES_PER_SECOND, 2, 16)
            + b"data" + struct.pack("<I", pcm_len))


def split_wav(wav: bytes, seconds: int) -> list:
    """Split voiced 16 kHz mono PCM16 WAV into balanced standalone segments.

    Exact digital silence at the tail is retained in the original memo, but does
    not make a tiny final STT request containing the end of a word.
    """
    index = wav.find(b"data", 12)
    if wav[:4] != b"RIFF" or index < 0:
        raise ValueError("not a WAV file")
    pcm = wav[index + 8:]  # piped ffmpeg output may carry a placeholder size; trust the bytes
    pcm = pcm[: len(pcm) - (len(pcm) % 2)]
    step = seconds * BYTES_PER_SECOND
    last_nonzero_byte = len(pcm.rstrip(b"\0"))
    voiced_end = ((last_nonzero_byte + 1) // 2) * 2
    if not voiced_end:
        return []
    # Balance the required number of requests so a final word fragment is not
    # isolated behind a long exact-silence tail. All voiced samples remain.
    segment_count = (voiced_end + step - 1) // step
    segment_size = (voiced_end + segment_count - 1) // segment_count
    segment_size += segment_size % 2
    return [wav_header(len(piece)) + piece
            for piece in (pcm[i:min(i + segment_size, voiced_end)]
                          for i in range(0, voiced_end, segment_size))]


def _post_json(url: str, payload: dict, token: str, timeout: float):
    """POST without proxy discovery or redirects, so content reaches only the configured gateway."""
    parts = urllib.parse.urlsplit(url)
    connection_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    # ponytail: per-socket-operation timeout, not a wall-clock deadline; the gateway bounds upstream time.
    connection = connection_cls(parts.hostname, parts.port, timeout=timeout)
    try:
        connection.request("POST", parts.path, body=json.dumps(payload).encode("ascii"), headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + token})
        response = connection.getresponse()
        return response.status, response.read(_MAX_RESPONSE_BYTES + 1)
    finally:
        connection.close()


def _gateway_json(config, path, payload, timeout):
    status, raw = _post_json(config.router_url + path, payload, config.router_key, timeout)
    if status != 200:
        raise TranscriptionError("gateway returned HTTP %d" % status)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise TranscriptionError("gateway response too large")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise TranscriptionError("gateway returned invalid JSON") from None
    if not isinstance(value, dict):
        raise TranscriptionError("gateway returned a non-object JSON body")
    return value


def transcribe_segment(config: ScribeConfig, wav: bytes) -> str:
    """Transcribe one WAV segment through the gateway's normalized STT endpoint."""
    payload = {"purpose": "stt", "format": "wav", "is_final": True,
               "audio_b64": base64.b64encode(wav).decode("ascii")}
    if config.route:
        payload["route"] = config.route
    text = _gateway_json(config, TRANSCRIPTIONS_PATH, payload, config.timeout_seconds).get("text")
    if not isinstance(text, str):
        raise TranscriptionError("gateway returned an invalid transcript")
    return text.strip()


def transcribe_memo(config: ScribeConfig, audio: bytes) -> str:
    _, wav = audio_to_wav(audio, config.max_recording_seconds)
    segments = split_wav(wav, config.segment_seconds)
    # An automatic fixed cut can be entirely quiet during a long pause. Keep the
    # original recording, but do not ask an STT route to transcribe known silence.
    return " ".join(t for t in (transcribe_segment(config, s) for s in segments if any(s[44:])) if t)


def rewrite_transcript(config: ScribeConfig, prompt: str, alias: str, transcript: str):
    """Rewrite a raw transcript through the gateway's chat path; returns ``(text, model)``."""
    reply = _gateway_json(config, CHAT_PATH, {"model": alias, "stream": False, "messages": [
        {"role": "system", "content": prompt}, {"role": "user", "content": transcript}]},
        config.conversion_timeout_seconds)
    try:
        choice = reply["choices"][0]
        text = choice["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise TranscriptionError("gateway returned an invalid completion") from None
    if not isinstance(text, str):
        raise TranscriptionError("gateway returned an invalid completion")
    if choice.get("finish_reason") == "length":
        raise TranscriptionError("gateway returned a truncated completion")
    model = reply.get("model") if isinstance(reply.get("model"), str) else alias
    # ponytail: drops inline reasoning a model may emit; the gateway normally separates it.
    return text.rsplit("</think>", 1)[-1].strip(), model


_FAILURES = (TranscriptionError, ValueError, OSError, http.client.HTTPException, subprocess.TimeoutExpired)


def _declared_length(headers) -> int:
    """Content-Length for logs only; a malformed value logs as -1 instead of raising."""
    try:
        return int(headers.get("Content-Length") or 0)
    except ValueError:
        return -1


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_private(path: Path, data: bytes) -> None:
    """Write one owner-only (0600) file, whatever the process umask."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    # A buffered writer retries short writes and raises on failure (a bare os.write may not).
    with os.fdopen(fd, "wb") as out:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)  # a pre-existing file keeps its old mode otherwise
        out.write(data)
        out.flush()
        os.fsync(fd)  # durable before `_write_json` renames it over a good record


def _write_json(path: Path, value) -> None:
    """Replace one JSON record atomically; callers hold the store lock."""
    staged = path.with_name(path.name + ".tmp")
    _write_private(staged, json.dumps(value, ensure_ascii=False).encode("utf-8"))
    os.replace(staged, path)


def prepare_store(data_dir: Path) -> None:
    """Create or adopt the store as a private (0700) directory owned by this process."""
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        info = os.stat(data_dir, follow_symlinks=False)
        if not os.path.isdir(data_dir) or os.path.islink(data_dir) or info.st_uid != os.geteuid():
            raise OSError("the store must be a directory owned by the service user: %s" % data_dir)
        os.chmod(data_dir, 0o700)  # an existing bind-mounted 0755 directory becomes private
    marker = data_dir / EVALUATION_EXCLUDED_MARKER
    if not marker.exists():
        _write_private(marker, _MARKER_TEXT.encode("utf-8"))


def training_policy_for_origin(origin: str) -> str:
    """Derive immutable trainingPolicy from memo origin, failing closed to excluded."""
    if origin in ("desktop_mic", "desktop_import", "desktop_typed", "web"):
        return TRAINING_POLICY_NON_TRAINING
    return TRAINING_POLICY_EXCLUDED


def _media_type(content_type: Optional[str]) -> str:
    return content_type.split(";", 1)[0].strip().lower() if content_type else ""


def _validate_transcript(value) -> str:
    if not isinstance(value, str):
        raise _Refusal(400, "transcript must be a string")
    if not value.strip():
        raise _Refusal(400, "transcript must not be blank")
    if len(value.encode("utf-8")) > MAX_TRANSCRIPT_BYTES:
        raise _Refusal(400, "transcript exceeds %d UTF-8 bytes" % MAX_TRANSCRIPT_BYTES)
    return value


def _validate_live_draft(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _Refusal(400, "draft must be a non-empty string")
    if len(value.encode("utf-8")) > MAX_LIVE_DRAFT_BYTES:
        raise _Refusal(400, "draft exceeds %d UTF-8 bytes" % MAX_LIVE_DRAFT_BYTES)
    return value


def _validate_steering(value, *, required: bool = False) -> Optional[str]:
    if value is None:
        if required:
            raise _Refusal(400, "freeform profile requires non-empty steering")
        return None
    if not isinstance(value, str):
        raise _Refusal(400, "steering must be a string")
    stripped = value.strip()
    if not stripped:
        if required:
            raise _Refusal(400, "freeform profile requires non-empty steering")
        return None
    if len(stripped.encode("utf-8")) > MAX_STEERING_BYTES:
        raise _Refusal(400, "steering exceeds %d UTF-8 bytes" % MAX_STEERING_BYTES)
    return stripped


def _validate_revision(value, *, required: bool = False) -> Optional[int]:
    if value is None:
        if required:
            raise _Refusal(400, "expectedRevision must be a positive integer")
        return None
    if type(value) is not int or value < 1:
        raise _Refusal(400, "expectedRevision must be a positive integer")
    return value


def _validate_idempotency_key(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    if not value or value in (".", "..") or _IDEMPOTENCY_KEY.fullmatch(value) is None:
        raise _Refusal(400, "invalid Idempotency-Key")
    return value


def _compose_prompt(base_prompt: str, steering: Optional[str]) -> str:
    if not steering:
        return base_prompt
    return (
        base_prompt
        + "\n\nAdditional user steering (apply while preserving all meaning, facts, names, "
        + "numbers, and the non-invention rules above):\n"
        + steering
    )


def _process_fingerprint(profile_id: str, target_id: Optional[str], steering: Optional[str],
                         expected_revision: Optional[int]) -> str:
    canonical = json.dumps(
        {"profile": profile_id, "target": target_id, "steering": steering,
         "expectedRevision": expected_revision},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _live_draft_fingerprint(profile_id: str, target_id: str, steering: Optional[str],
                            expected_revision: int, client_revision: int, draft: str) -> str:
    canonical = json.dumps(
        {"profile": profile_id, "target": target_id, "steering": steering,
         "expectedRevision": expected_revision, "clientRevision": client_revision, "draft": draft},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _reconcile_pending_entry(memo: dict, key: str, entry: dict) -> dict:
    """Reconcile an orphaned pending receipt against committed outputs before failing it."""
    for out in memo.get("outputs", []):
        if isinstance(out, dict) and out.get("idempotencyKey") == key and isinstance(out.get("id"), str):
            healed = {**entry, "status": "succeeded", "outputId": out["id"], "updatedAt": _now()}
            healed.pop("errorStatus", None)
            return healed
    failed = {**entry, "status": "failed", "errorStatus": 500, "updatedAt": _now()}
    failed.pop("outputId", None)
    return failed


def _public_job_receipt(memo_id: str, key: str, entry: Optional[dict]) -> dict:
    """Metadata-only receipt for unknown-outcome reconciliation (never echoes content)."""
    if entry is None:
        return {"memoId": memo_id, "idempotencyKey": key, "status": "not_found"}
    receipt = {
        "memoId": memo_id,
        "idempotencyKey": key,
        "status": entry.get("status", "failed"),
        "profile": entry.get("profile"),
        "target": entry.get("target"),
        "transcriptRevision": entry.get("transcriptRevision"),
        "createdAt": entry.get("createdAt"),
        "updatedAt": entry.get("updatedAt"),
    }
    if entry.get("outputId") is not None:
        receipt["outputId"] = entry["outputId"]
    if entry.get("errorStatus") is not None:
        receipt["errorStatus"] = entry["errorStatus"]
    return receipt


class MemoStore:
    """Memo records, outputs, idempotency receipts and custom profiles in one evaluation-excluded directory."""

    # ponytail: one process-wide lock; single-owner stores never contend enough to need more.
    def __init__(self, data_dir: Path):
        self.root = data_dir
        self.lock = threading.Lock()
        prepare_store(data_dir)

    def _memo_path(self, memo_id):
        if not isinstance(memo_id, str) or _MEMO_ID.fullmatch(memo_id) is None:
            raise _Refusal(404, "memo not found")
        return self.root / (memo_id + ".json")

    def _jobs_path(self, memo_id):
        self._memo_path(memo_id)
        return self.root / (memo_id + ".jobs.json")

    @staticmethod
    def _complete(memo):
        memo.setdefault("outputs", [])
        origin = memo.get("origin")
        if not isinstance(origin, str) or origin not in MEMO_ORIGINS:
            origin = "glasses"
        memo["origin"] = origin
        if origin == "glasses":
            memo["trainingPolicy"] = TRAINING_POLICY_EXCLUDED
        elif memo.get("trainingPolicy") not in (TRAINING_POLICY_EXCLUDED, TRAINING_POLICY_NON_TRAINING):
            memo["trainingPolicy"] = training_policy_for_origin(origin)
        if "rawTranscript" not in memo:
            memo["rawTranscript"] = memo.get("transcript")
        rev = memo.get("transcriptRevision")
        if type(rev) is not int or rev < 1:
            memo["transcriptRevision"] = 1
        return memo

    def get(self, memo_id):
        try:
            memo = json.loads(self._memo_path(memo_id).read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise _Refusal(404, "memo not found") from None
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            raise _Refusal(500, "memo record is unreadable") from None
        if not isinstance(memo, dict):
            raise _Refusal(500, "memo record is unreadable")
        return self._complete(memo)

    def create(self, audio, duration_ms, origin="glasses", audio_suffix="ogg"):
        if origin not in AUDIO_MEMO_ORIGINS:
            raise _Refusal(400, "invalid origin")
        if audio_suffix not in ("ogg", "wav"):
            raise _Refusal(400, "invalid audio format")
        memo_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
        audio_path = self.root / (memo_id + "." + audio_suffix)
        memo = {
            "id": memo_id,
            "origin": origin,
            "trainingPolicy": training_policy_for_origin(origin),
            "createdAt": _now(),
            "durationMs": duration_ms,
            "rawTranscript": None,
            "transcript": None,
            "transcriptRevision": 1,
            "outputs": [],
        }
        try:
            _write_private(audio_path, audio)  # keep audio even if STT fails
            with self.lock:
                _write_json(self.root / (memo_id + ".json"), memo)
        except BaseException:
            audio_path.unlink(missing_ok=True)  # no record means nothing could ever list or delete it
            raise
        return memo

    def create_text(self, transcript, origin="desktop_typed"):
        if origin not in TEXT_MEMO_ORIGINS:
            raise _Refusal(400, "origin must be desktop_typed or web")
        memo_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
        memo = {
            "id": memo_id,
            "origin": origin,
            "trainingPolicy": training_policy_for_origin(origin),
            "createdAt": _now(),
            "durationMs": 0,
            "rawTranscript": transcript,
            "transcript": transcript,
            "transcriptRevision": 1,
            "outputs": [],
        }
        with self.lock:
            _write_json(self.root / (memo_id + ".json"), memo)
        return memo

    def update(self, memo_id, change):
        with self.lock:
            memo = self.get(memo_id)
            orig_origin = memo["origin"]
            orig_policy = memo["trainingPolicy"]
            orig_raw = memo.get("rawTranscript")
            change(memo)
            if memo.get("origin") != orig_origin or memo.get("trainingPolicy") != orig_policy:
                raise _Refusal(403, "origin and trainingPolicy are immutable")
            if orig_raw is not None and memo.get("rawTranscript") != orig_raw:
                raise _Refusal(403, "rawTranscript is immutable")
            _write_json(self._memo_path(memo_id), memo)
            return memo

    def update_transcript(self, memo_id, transcript, expected_revision):
        def _apply(memo):
            if memo.get("transcript") is None:
                raise _Refusal(409, "memo has no transcript yet")
            if memo["transcriptRevision"] != expected_revision:
                raise _Refusal(409, "transcript revision conflict")
            memo["transcript"] = transcript
            memo["transcriptRevision"] = expected_revision + 1
        return self.update(memo_id, _apply)

    def _read_jobs_locked(self, memo_id) -> dict:
        path = self._jobs_path(memo_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            raise _Refusal(500, "job ledger is unreadable") from None
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), dict):
            raise _Refusal(500, "job ledger is unreadable")
        validated = {}
        for key, entry in data["jobs"].items():
            if not isinstance(key, str) or not key or not isinstance(entry, dict):
                raise _Refusal(500, "job ledger is unreadable")
            status = entry.get("status")
            fingerprint = entry.get("fingerprint")
            if status not in ("pending", "succeeded", "failed"):
                raise _Refusal(500, "job ledger is unreadable")
            if not isinstance(fingerprint, str) or not fingerprint:
                raise _Refusal(500, "job ledger is unreadable")
            output_id = entry.get("outputId")
            error_status = entry.get("errorStatus")
            if status == "succeeded":
                if not isinstance(output_id, str) or not output_id or error_status is not None:
                    raise _Refusal(500, "job ledger is unreadable")
            elif status == "failed":
                if type(error_status) is not int or output_id is not None:
                    raise _Refusal(500, "job ledger is unreadable")
            else:
                if output_id is not None or error_status is not None:
                    raise _Refusal(500, "job ledger is unreadable")
            validated[key] = entry
        return validated

    def _write_jobs_locked(self, memo_id, jobs: dict, *, in_flight: Optional[set] = None,
                           memo: Optional[dict] = None) -> None:
        if len(jobs) > MAX_MEMO_JOBS:
            if in_flight is not None:
                memo_obj = memo
                for k, v in list(jobs.items()):
                    if isinstance(v, dict) and v.get("status") == "pending" and (memo_id, k) not in in_flight:
                        if memo_obj is None:
                            memo_obj = self.get(memo_id)
                        jobs[k] = _reconcile_pending_entry(memo_obj, k, v)
            completed = [k for k, v in jobs.items() if isinstance(v, dict) and v.get("status") != "pending"]
            for key in completed[:max(0, len(jobs) - MAX_MEMO_JOBS)]:
                jobs.pop(key, None)
        _write_json(self._jobs_path(memo_id), {"jobs": jobs})

    def get_job(self, memo_id, key: str, *, in_flight: Optional[set] = None) -> dict:
        with self.lock:
            memo = self.get(memo_id)
            jobs = self._read_jobs_locked(memo_id)
            entry = jobs.get(key)
            if (isinstance(entry, dict) and entry.get("status") == "pending"
                    and in_flight is not None and (memo_id, key) not in in_flight):
                entry = _reconcile_pending_entry(memo, key, entry)
                jobs[key] = entry
                self._write_jobs_locked(memo_id, jobs, in_flight=in_flight, memo=memo)
        return _public_job_receipt(memo_id, key, entry if isinstance(entry, dict) else None)

    def delete_output(self, memo_id, output_id):
        if not isinstance(output_id, str) or not output_id:
            raise _Refusal(404, "output not found")
        with self.lock:
            memo = self.get(memo_id)
            orig_origin = memo["origin"]
            orig_policy = memo["trainingPolicy"]
            orig_raw = memo.get("rawTranscript")
            removed = None
            kept = []
            for out in memo.get("outputs", []):
                if removed is None and isinstance(out, dict) and out.get("id") == output_id:
                    removed = out
                else:
                    kept.append(out)
            if removed is None:
                raise _Refusal(404, "output not found")
            memo["outputs"] = kept
            if memo.get("origin") != orig_origin or memo.get("trainingPolicy") != orig_policy:
                raise _Refusal(403, "origin and trainingPolicy are immutable")
            if orig_raw is not None and memo.get("rawTranscript") != orig_raw:
                raise _Refusal(403, "rawTranscript is immutable")
            jobs = self._read_jobs_locked(memo_id)
            stale_keys = [
                k for k, v in jobs.items()
                if isinstance(v, dict) and v.get("outputId") == output_id
            ]
            # Remove receipt before removing output so a crash never leaves a dangling succeeded receipt.
            if stale_keys:
                for k in stale_keys:
                    jobs.pop(k, None)
                self._write_jobs_locked(memo_id, jobs)
            _write_json(self._memo_path(memo_id), memo)
            return memo

    def delete(self, memo_id):
        path = self._memo_path(memo_id)
        with self.lock:
            if not path.is_file():  # a directory with a record's name is not a memo
                raise _Refusal(404, "memo not found")
            # Audio and job receipts first: if this stops halfway, the record still lists and can be deleted again.
            (self.root / (memo_id + ".ogg")).unlink(missing_ok=True)
            (self.root / (memo_id + ".wav")).unlink(missing_ok=True)
            (self.root / (memo_id + ".jobs.json")).unlink(missing_ok=True)
            path.unlink()

    def page(self, limit, before):
        ids = sorted((p.stem for p in self.root.glob("*.json") if _MEMO_ID.fullmatch(p.stem) and p.is_file()),
                     reverse=True)
        if before:
            ids = [memo_id for memo_id in ids if memo_id < before]
        memos = []
        for memo_id in ids[:limit]:
            try:
                memos.append(self.get(memo_id))
            except _Refusal as refusal:
                if refusal.status == 404:  # deleted between listing and reading
                    continue
                # Keep an unreadable record visible so its audio can still be found and deleted.
                # The id starts with its UTC creation time, so clients still sort and label it.
                try:
                    created = datetime.strptime(memo_id[:16], "%Y%m%dT%H%M%SZ").replace(
                        tzinfo=timezone.utc).isoformat(timespec="seconds")
                except ValueError:  # a hand-placed id with an impossible date
                    created = None
                memos.append({
                    "id": memo_id, "origin": "glasses", "trainingPolicy": TRAINING_POLICY_EXCLUDED,
                    "createdAt": created, "durationMs": 0, "rawTranscript": None,
                    "transcript": None, "transcriptRevision": 1, "outputs": [], "unreadable": True,
                })
        return memos, (ids[limit - 1] if len(ids) > limit else None)

    def _read_profiles_doc(self) -> dict:
        try:
            value = json.loads((self.root / _PROFILES_FILE).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"profiles": [], "builtinTargets": {}}
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            raise _Refusal(500, "profiles store is unreadable") from None
        if not isinstance(value, dict):
            raise _Refusal(500, "profiles store is unreadable")
        profiles = value.get("profiles", [])
        builtin_targets = value.get("builtinTargets", {})
        if not isinstance(profiles, list) or not isinstance(builtin_targets, dict):
            raise _Refusal(500, "profiles store is unreadable")
        return {"profiles": profiles, "builtinTargets": builtin_targets}

    def _write_profiles_doc(self, profiles: list, builtin_targets: dict) -> None:
        doc = {"profiles": profiles}
        if builtin_targets:
            doc["builtinTargets"] = builtin_targets
        _write_json(self.root / _PROFILES_FILE, doc)

    def _profiles_snapshot_locked(self) -> tuple:
        doc = self._read_profiles_doc()
        raw_profiles = doc.get("profiles", [])
        profiles = raw_profiles if isinstance(raw_profiles, list) else []
        raw_targets = doc.get("builtinTargets", {})
        targets = (
            {k: v for k, v in raw_targets.items()
             if k in _BUILTIN_PROFILE_IDS and isinstance(v, str) and v}
            if isinstance(raw_targets, dict) else {}
        )
        return profiles, targets

    def profiles_snapshot(self) -> tuple:
        with self.lock:
            return self._profiles_snapshot_locked()

    def custom_profiles(self):
        return self._profiles_snapshot_locked()[0]

    def builtin_targets(self) -> dict:
        return self._profiles_snapshot_locked()[1]

    def save_custom_profiles(self, profiles):
        self._write_profiles_doc(profiles, self.builtin_targets())

    def save_builtin_targets(self, builtin_targets: dict):
        cleaned = {k: v for k, v in builtin_targets.items()
                   if k in _BUILTIN_PROFILE_IDS and isinstance(v, str) and v}
        self._write_profiles_doc(self.custom_profiles(), cleaned)


def _builtin_profiles(builtin_targets: Optional[Mapping[str, str]] = None):
    overrides = builtin_targets or {}
    return [{"id": pid, "label": label, "description": description, "builtin": True,
             "prompt": prompt, "target": overrides.get(pid)} for pid, label, description, prompt in BUILTIN_PROFILES]


def _profile_fields(body, targets, *, partial):
    """Validate the editable custom-profile fields from a JSON body."""
    if not isinstance(body, dict) or set(body) - {"label", "prompt", "description", "target"}:
        raise _Refusal(400, "profile fields are label, prompt, description and target")
    limits = {"label": 80, "prompt": 8000, "description": 280}
    fields = {}
    for name, limit in limits.items():
        if name in body:
            value = body[name]
            if not isinstance(value, str) or len(value) > limit or (name != "description" and not value.strip()):
                raise _Refusal(400, "%s must be text of at most %d characters" % (name, limit))
            fields[name] = value.strip()
        elif not partial and name != "description":
            raise _Refusal(400, "%s is required" % name)
    if "target" in body:
        if body["target"] is not None and (not isinstance(body["target"], str) or body["target"] not in targets):
            raise _Refusal(400, "unknown target")
        fields["target"] = body["target"]
    return fields


def make_server(config: ScribeConfig, *,
                     transcribe: Optional[Callable[[bytes], str]] = None,
                     rewrite: Optional[Callable[[str, str, str], tuple]] = None) -> ThreadingHTTPServer:
    """Bind the memo listener; ``transcribe`` and ``rewrite`` are injectable for hermetic tests."""
    store = MemoStore(config.data_dir)
    in_flight = set()  # live (memo_id, idempotency_key) pairs; guarded by store.lock
    decode_slots = threading.BoundedSemaphore(config.max_concurrent_transcriptions)
    upload_slots = threading.BoundedSemaphore(_MAX_BUFFERED_UPLOADS)
    transcriber = transcribe or (lambda ogg: transcribe_memo(config, ogg))
    rewriter = rewrite or (lambda prompt, alias, text: rewrite_transcript(config, prompt, alias, text))
    targets_view = {"targets": [{"id": tid, "label": t.label, "detail": t.detail, "default": t.default}
                                for tid, t in config.targets.items()]}

    def origin_allowed(origin):
        return bool(origin) and config.origin_pattern.fullmatch(origin) is not None

    def all_profiles():
        custom, overrides = store.profiles_snapshot()
        return _builtin_profiles(overrides) + [{**p, "builtin": False} for p in custom]

    def find_profile(profile_id):
        for profile in all_profiles():
            if profile["id"] == profile_id:
                return profile
        return None

    def find_profile_locked(profile_id):
        custom, overrides = store._profiles_snapshot_locked()
        for profile in _builtin_profiles(overrides) + [{**p, "builtin": False} for p in custom]:
            if profile["id"] == profile_id:
                return profile
        return None

    def selected_profile(profile_id, target_id, steering):
        """Resolve one profile and target while the profile store is stable."""
        if not isinstance(profile_id, str) or not profile_id.strip():
            raise _Refusal(400, "unknown profile")
        if target_id is not None and (not isinstance(target_id, str) or not target_id.strip()):
            raise _Refusal(400, "unknown target")
        clean_steering = _validate_steering(steering, required=(profile_id == FREEFORM_PROFILE_ID))
        if profile_id == FREEFORM_PROFILE_ID:
            profile = {"id": FREEFORM_PROFILE_ID, "label": "Freeform",
                       "prompt": _FREEFORM_PROMPT, "target": None}
        else:
            profile = find_profile_locked(profile_id)
            if profile is None:
                raise _Refusal(400, "unknown profile")
        if not config.targets:
            raise _Refusal(400, "no rewrite targets are configured")
        if target_id is not None:
            if target_id not in config.targets:
                raise _Refusal(400, "unknown target")
            resolved_target_id = target_id
        else:
            profile_target = profile.get("target")
            resolved_target_id = (profile_target if isinstance(profile_target, str) and profile_target in config.targets
                                  else next(t for t, v in config.targets.items() if v.default))
        return profile, config.targets[resolved_target_id], resolved_target_id, clean_steering

    def live_preview_fields(profile_id, target_id, steering, prior_draft, client_revision):
        """Validate fields that must fail before an audio segment reaches STT."""
        if not isinstance(prior_draft, str):
            raise _Refusal(400, "priorDraft must be a string")
        if len(prior_draft.encode("utf-8")) > MAX_LIVE_DRAFT_BYTES:
            raise _Refusal(400, "priorDraft exceeds %d UTF-8 bytes" % MAX_LIVE_DRAFT_BYTES)
        if type(client_revision) is not int or client_revision < 1:
            raise _Refusal(400, "clientRevision must be a positive integer")
        with store.lock:
            profile, target, resolved_target_id, clean_steering = selected_profile(
                profile_id, target_id, steering)
        return profile, target, resolved_target_id, clean_steering, prior_draft, client_revision

    def live_preview(transcript, profile, target, resolved_target_id, clean_steering, prior_draft, client_revision):
        """Return an ephemeral formatted revision for one disjoint transcribed segment."""
        if not transcript.strip():
            result = {"transcript": "", "draft": prior_draft, "model": target.model,
                      "profile": profile["id"], "target": resolved_target_id}
        else:
            prompt = _compose_prompt(profile["prompt"], clean_steering)
            if prior_draft:
                prompt += ("\nKeep the current document up to date as the speaker dictates. Apply corrections "
                           "to the earlier entry. Return the complete document without commentary.")
                rewrite_input = "Current document:\n%s\n\nNew dictation:\n%s" % (prior_draft, transcript)
            else:
                rewrite_input = transcript
            try:
                draft, model = rewriter(prompt, target.model, rewrite_input)
            except TimeoutError:
                raise _Refusal(504, "live rewrite timed out") from None
            except _FAILURES:
                raise _Refusal(502, "live rewrite failed") from None
            if not draft.strip():
                raise _Refusal(502, "live rewrite returned an empty draft")
            if len(draft.encode("utf-8")) > MAX_LIVE_DRAFT_BYTES:
                raise _Refusal(502, "live rewrite result exceeds %d UTF-8 bytes" % MAX_LIVE_DRAFT_BYTES)
            result = {"transcript": transcript, "draft": draft, "model": model,
                      "profile": profile["id"], "target": resolved_target_id}
        result["clientRevision"] = client_revision
        return result

    def process(memo_id, profile_id, target_id=None, *, steering=None, expected_revision=None,
                idempotency_key=None):
        """Rewrite one stored memo; appends one output or raises without appending."""
        job_created_at = _now()
        with store.lock:
            memo = store.get(memo_id)
            if memo.get("transcript") is None:
                raise _Refusal(409, "memo has no transcript")
            if idempotency_key is not None and any(
                    isinstance(output, dict) and output.get("idempotencyKey") == idempotency_key
                    and output.get("source") == "client_submitted_live_draft"
                    for output in memo["outputs"]):
                raise _Refusal(409, "Idempotency-Key is already used by a live draft")
            if not isinstance(profile_id, str) or not profile_id.strip():
                raise _Refusal(400, "unknown profile")
            if target_id is not None and (not isinstance(target_id, str) or not target_id.strip()):
                raise _Refusal(400, "unknown target")
            clean_steering = _validate_steering(steering, required=(profile_id == FREEFORM_PROFILE_ID))
            expected_rev = _validate_revision(expected_revision, required=False)
            fingerprint = (_process_fingerprint(profile_id, target_id, clean_steering, expected_rev)
                           if idempotency_key is not None else None)
            if idempotency_key is not None:
                jobs = store._read_jobs_locked(memo_id)
                existing = jobs.get(idempotency_key)
                if isinstance(existing, dict):
                    if existing.get("fingerprint") != fingerprint:
                        raise _Refusal(409, "Idempotency-Key already used with a different request")
                    if existing.get("status") == "pending" and (memo_id, idempotency_key) not in in_flight:
                        existing = _reconcile_pending_entry(memo, idempotency_key, existing)
                        jobs[idempotency_key] = existing
                        store._write_jobs_locked(memo_id, jobs, in_flight=in_flight, memo=memo)
                    status = existing.get("status")
                    if status == "succeeded":
                        output_id = existing.get("outputId")
                        for existing_out in memo.get("outputs", []):
                            if isinstance(existing_out, dict) and existing_out.get("id") == output_id:
                                return existing_out
                        raise _Refusal(409, "committed output for Idempotency-Key is no longer present")
                    if status == "pending":
                        raise _Refusal(409, "request with this Idempotency-Key is already in progress")
                    raise _Refusal(existing.get("errorStatus") or 502,
                                   "previous request with this Idempotency-Key failed")
            profile, target, resolved_target_id, clean_steering = selected_profile(profile_id, target_id, steering)
            if expected_rev is not None and memo["transcriptRevision"] != expected_rev:
                raise _Refusal(409, "transcript revision conflict")
            transcript_text = memo["transcript"]
            transcript_rev = memo["transcriptRevision"]
            if idempotency_key is not None:
                jobs[idempotency_key] = {
                    "fingerprint": fingerprint,
                    "status": "pending",
                    "profile": profile["id"],
                    "target": resolved_target_id,
                    "transcriptRevision": transcript_rev,
                    "createdAt": job_created_at,
                    "updatedAt": job_created_at,
                }
                in_flight.add((memo_id, idempotency_key))
                try:
                    store._write_jobs_locked(memo_id, jobs, in_flight=in_flight, memo=memo)
                except BaseException:
                    in_flight.discard((memo_id, idempotency_key))
                    raise

        def _mark_failed(error_status):
            if idempotency_key is None:
                return
            with store.lock:
                in_flight.discard((memo_id, idempotency_key))
                if not store._memo_path(memo_id).is_file():
                    return
                jobs = store._read_jobs_locked(memo_id)
                jobs[idempotency_key] = {
                    "fingerprint": fingerprint,
                    "status": "failed",
                    "errorStatus": error_status,
                    "profile": profile["id"],
                    "target": resolved_target_id,
                    "transcriptRevision": transcript_rev,
                    "createdAt": job_created_at,
                    "updatedAt": _now(),
                }
                store._write_jobs_locked(memo_id, jobs, in_flight=in_flight)

        composed_prompt = _compose_prompt(profile["prompt"], clean_steering)
        started = time.monotonic()
        try:
            if transcript_text:
                try:
                    text, model = rewriter(composed_prompt, target.model, transcript_text)
                except TimeoutError:
                    _mark_failed(504)
                    raise _Refusal(504, "rewrite timed out") from None
                except _FAILURES:
                    _mark_failed(502)
                    raise _Refusal(502, "rewrite failed") from None
                except BaseException:
                    _mark_failed(500)
                    raise
            else:
                text, model = "", target.model  # silence: nothing to rewrite

            output = {
                "id": "out-" + secrets.token_hex(4),
                "profile": profile["id"],
                "profileLabel": profile["label"],
                "steering": clean_steering,
                "target": resolved_target_id,
                "mode": "base",
                "model": model,
                "transcriptRevision": transcript_rev,
                "text": text,
                "createdAt": _now(),
                "ms": round((time.monotonic() - started) * 1000),
            }
            if idempotency_key is not None:
                output["idempotencyKey"] = idempotency_key

            with store.lock:
                memo = store.get(memo_id)  # 404 if deleted meanwhile
                jobs = store._read_jobs_locked(memo_id) if idempotency_key is not None else None
                memo["outputs"].append(output)
                _write_json(store._memo_path(memo_id), memo)
                if idempotency_key is not None:
                    jobs[idempotency_key] = {
                        "fingerprint": fingerprint,
                        "status": "succeeded",
                        "outputId": output["id"],
                        "profile": profile["id"],
                        "target": resolved_target_id,
                        "transcriptRevision": transcript_rev,
                        "createdAt": job_created_at,
                        "updatedAt": _now(),
                    }
                    in_flight.discard((memo_id, idempotency_key))
                    store._write_jobs_locked(memo_id, jobs, in_flight=in_flight, memo=memo)
            return output
        finally:
            if idempotency_key is not None:
                with store.lock:
                    in_flight.discard((memo_id, idempotency_key))

    def save_live_draft(memo_id, profile_id, target_id, steering, draft, expected_revision, client_revision,
                        idempotency_key):
        """Persist a client-supplied live preview after final audio is safely stored.

        The provenance is deliberately explicit. A client draft is never presented as
        a fresh server rewrite of the final transcript.
        """
        if not isinstance(profile_id, str) or not profile_id.strip():
            raise _Refusal(400, "unknown profile")
        if not isinstance(target_id, str) or not target_id.strip():
            raise _Refusal(400, "unknown target")
        clean_draft = _validate_live_draft(draft)
        clean_steering = _validate_steering(steering, required=(profile_id == FREEFORM_PROFILE_ID))
        expected_rev = _validate_revision(expected_revision, required=True)
        if type(client_revision) is not int or client_revision < 1:
            raise _Refusal(400, "clientRevision must be a positive integer")
        fingerprint = _live_draft_fingerprint(profile_id, target_id, clean_steering, expected_rev,
                                              client_revision, clean_draft)
        with store.lock:
            memo = store.get(memo_id)
            for output in memo["outputs"]:
                if isinstance(output, dict) and output.get("idempotencyKey") == idempotency_key:
                    if output.get("source") != "client_submitted_live_draft":
                        raise _Refusal(409, "Idempotency-Key is already used by a server rewrite")
                    if output.get("liveDraftFingerprint") != fingerprint:
                        raise _Refusal(409, "Idempotency-Key already used with a different request")
                    return output
            if not any((store.root / (memo_id + suffix)).is_file() for suffix in (".ogg", ".wav")):
                raise _Refusal(409, "memo has no recorded audio")
            if target_id not in config.targets:
                raise _Refusal(400, "unknown target")
            if memo["transcriptRevision"] != expected_rev:
                raise _Refusal(409, "transcript revision conflict")
            if idempotency_key in store._read_jobs_locked(memo_id):
                raise _Refusal(409, "Idempotency-Key is already used by a server rewrite")
            profile_label = ("Freeform" if profile_id == FREEFORM_PROFILE_ID else next(
                (label for known_id, label, _, _ in BUILTIN_PROFILES if known_id == profile_id), profile_id))
            output = {
                "id": "out-" + secrets.token_hex(4), "profile": profile_id,
                "profileLabel": profile_label, "steering": clean_steering, "target": target_id,
                "mode": "client_submitted_live_draft", "source": "client_submitted_live_draft",
                "transcriptRevision": expected_rev, "text": clean_draft, "createdAt": _now(),
                "idempotencyKey": idempotency_key, "clientRevision": client_revision,
                "liveDraftFingerprint": fingerprint,
            }
            memo["outputs"].append(output)
            _write_json(store._memo_path(memo_id), memo)
            return output

    class Handler(BaseHTTPRequestHandler):
        server_version = "anvil-scribe/3"
        timeout = _SOCKET_TIMEOUT_SECONDS  # applied to every connection's socket

        def _read_body(self, length):
            """Read exactly ``length`` bytes within one wall-clock deadline."""
            deadline = time.monotonic() + _BODY_DEADLINE_SECONDS
            previous_timeout = self.connection.gettimeout()
            chunks, received = [], 0
            try:
                while received < length:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self.close_connection = True
                        raise _Refusal(408, "upload too slow")
                    self.connection.settimeout(min(_SOCKET_TIMEOUT_SECONDS, max(0.001, remaining)))
                    try:
                        chunk = self.rfile.read1(min(65536, length - received))
                    except TimeoutError:
                        self.close_connection = True
                        raise _Refusal(408, "upload too slow") from None
                    if not chunk:
                        self.close_connection = True
                        raise _Refusal(400, "incomplete upload")
                    chunks.append(chunk)
                    received += len(chunk)
            finally:
                try:
                    self.connection.settimeout(previous_timeout)
                except OSError:
                    pass
            return b"".join(chunks)

        def log_message(self, fmt, *args):  # default request lines can carry query strings
            pass

        def _log(self, status, started, note=""):
            print(json.dumps({
                "ts": _now(), "method": self.command, "path": self.path.split("?", 1)[0], "status": status,
                "bytes_in": _declared_length(self.headers),
                "ms": round((time.monotonic() - started) * 1000),
                "login_ok": self.headers.get(IDENTITY_HEADER) in config.allowed_logins,
                "origin_ok": origin_allowed(self.headers.get("Origin")), "note": note,
            }), file=sys.stderr, flush=True)

        def _send(self, status, payload, started, note=""):
            data = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            origin = self.headers.get("Origin")
            if origin_allowed(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            if payload is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            self._log(status, started, note)

        def _route(self):
            path, _, query = self.path.partition("?")
            parts = path.rstrip("/").split("/")
            return path.rstrip("/") or "/", parts, urllib.parse.parse_qs(query)

        def _allowed(self, started):
            if self.headers.get(IDENTITY_HEADER) not in config.allowed_logins:
                self.close_connection = True
                self._send(403, {"error": "tailnet identity not allowed"}, started, "login refused")
                return False
            origin = self.headers.get("Origin")
            if origin and not origin_allowed(origin):
                self.close_connection = True
                self._send(403, {"error": "origin not allowed"}, started, "origin refused")
                return False
            return True

        def _json_body(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 < length <= _MAX_JSON_BODY:
                self.close_connection = True
                raise _Refusal(413 if length > _MAX_JSON_BODY else 400, "a JSON body is required")
            body = self._read_body(length)  # the same wall-clock deadline as uploads
            try:
                return json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                raise _Refusal(400, "body must be JSON") from None

        def _dispatch(self, handler):
            started = time.monotonic()
            path, parts, query = self._route()
            if self.command == "GET" and path == HEALTH_PATH:
                return self._send(200, {"ok": True}, started)
            if path != MEMOS_PATH and not path.startswith(MEMOS_PATH + "/"):
                return self._send(404, {"error": "not found"}, started)
            if not self._allowed(started):
                return
            try:
                status, payload, note = handler(path, parts, query)
            except _Refusal as refusal:
                self.close_connection = True  # a refused request may leave an unread body
                status, payload, note = refusal.status, {"error": refusal.message}, ""
            except Exception as error:  # noqa: BLE001 - never echo content into logs or replies
                self.close_connection = True
                status, payload, note = 500, {"error": "internal error"}, type(error).__name__
            self._send(status, payload, started, note)

        def do_GET(self):
            def handle(path, parts, query):
                if path == MEMOS_PATH:
                    try:
                        limit = max(1, min(100, int((query.get("limit") or ["50"])[0])))
                    except ValueError:
                        raise _Refusal(400, "limit must be an integer") from None
                    before = (query.get("before") or [None])[0]
                    memos, cursor = store.page(limit, before)
                    return 200, {"memos": memos, "next": cursor}, ""
                if path == PROFILES_PATH:
                    return 200, {"profiles": all_profiles()}, ""
                if path == TARGETS_PATH:
                    return 200, targets_view, ""
                if len(parts) == 6 and parts[4] == "jobs":
                    key = _validate_idempotency_key(urllib.parse.unquote(parts[5]))
                    return 200, store.get_job(parts[3], key, in_flight=in_flight), ""
                if len(parts) == 4:
                    return 200, store.get(parts[3]), ""
                raise _Refusal(404, "not found")
            self._dispatch(handle)

        def do_DELETE(self):
            def handle(path, parts, query):
                if len(parts) == 6 and parts[4] == "outputs":
                    return 200, store.delete_output(parts[3], parts[5]), ""
                if len(parts) == 5 and path.startswith(PROFILES_PATH + "/"):
                    if find_profile(parts[4]) and find_profile(parts[4])["builtin"]:
                        raise _Refusal(403, "built-in profiles are read-only")
                    with store.lock:
                        custom = store.custom_profiles()
                        kept = [p for p in custom if p.get("id") != parts[4]]
                        if len(kept) == len(custom):
                            raise _Refusal(404, "profile not found")
                        store.save_custom_profiles(kept)
                    return 204, None, ""
                if len(parts) == 4 and path not in (PROFILES_PATH, TARGETS_PATH, PREVIEW_PATH):
                    store.delete(parts[3])
                    return 204, None, ""
                raise _Refusal(404, "not found")
            self._dispatch(handle)

        def do_PUT(self):
            def handle(path, parts, query):
                if len(parts) == 4 and path not in (PROFILES_PATH, TARGETS_PATH, PREVIEW_PATH):
                    store.get(parts[3])
                    body = self._json_body()
                    if isinstance(body, dict) and ({"origin", "trainingPolicy", "rawTranscript"} & set(body)):
                        raise _Refusal(403, "origin, trainingPolicy and rawTranscript are immutable")
                    raise _Refusal(404, "not found")
                if not (len(parts) == 5 and path.startswith(PROFILES_PATH + "/")):
                    raise _Refusal(404, "not found")
                existing = find_profile(parts[4])
                if existing is None:
                    raise _Refusal(404, "profile not found")
                if existing["builtin"]:
                    raise _Refusal(403, "built-in profiles are read-only")
                fields = _profile_fields(self._json_body(), config.targets, partial=True)
                with store.lock:
                    custom = store.custom_profiles()
                    for profile in custom:
                        if profile.get("id") == parts[4]:
                            profile.update(fields)
                            store.save_custom_profiles(custom)
                            return 200, {"profile": {**profile, "builtin": False}}, ""
                raise _Refusal(404, "profile not found")
            self._dispatch(handle)

        def do_PATCH(self):
            def handle(path, parts, query):
                if len(parts) == 6 and path.startswith(PROFILES_PATH + "/") and parts[5] == "target":
                    profile_id = parts[4]
                    existing = find_profile(profile_id)
                    if existing is None:
                        raise _Refusal(404, "profile not found")
                    body = self._json_body()
                    if not isinstance(body, dict):
                        raise _Refusal(400, "target update takes target")
                    if existing["builtin"] and ({"label", "prompt", "description"} & set(body)):
                        raise _Refusal(403, "built-in profiles are read-only")
                    if set(body) != {"target"}:
                        raise _Refusal(400, "target update takes target")
                    target_val = body["target"]
                    if target_val is not None and (not isinstance(target_val, str) or target_val not in config.targets):
                        raise _Refusal(400, "unknown target")
                    with store.lock:
                        if existing["builtin"]:
                            overrides = store.builtin_targets()
                            if target_val is None:
                                overrides.pop(profile_id, None)
                            else:
                                overrides[profile_id] = target_val
                            store.save_builtin_targets(overrides)
                            updated = next(p for p in _builtin_profiles(overrides) if p["id"] == profile_id)
                            return 200, {"profile": updated}, ""
                        custom = store.custom_profiles()
                        for profile in custom:
                            if profile.get("id") == profile_id:
                                profile["target"] = target_val
                                store.save_custom_profiles(custom)
                                return 200, {"profile": {**profile, "builtin": False}}, ""
                    raise _Refusal(404, "profile not found")
                if len(parts) == 5 and parts[4] == "transcript":
                    store.get(parts[3])
                    body = self._json_body()
                    if not isinstance(body, dict):
                        raise _Refusal(400, "transcript update takes transcript and expectedRevision")
                    if {"origin", "trainingPolicy", "rawTranscript"} & set(body):
                        raise _Refusal(403, "origin, trainingPolicy and rawTranscript are immutable")
                    if set(body) - {"transcript", "expectedRevision"}:
                        raise _Refusal(400, "transcript update takes transcript and expectedRevision")
                    transcript = _validate_transcript(body.get("transcript"))
                    expected_revision = _validate_revision(body.get("expectedRevision"), required=True)
                    return 200, store.update_transcript(parts[3], transcript, expected_revision), ""
                if len(parts) == 4 and path not in (PROFILES_PATH, TARGETS_PATH, PREVIEW_PATH):
                    store.get(parts[3])
                    body = self._json_body()
                    if isinstance(body, dict) and ({"origin", "trainingPolicy", "rawTranscript"} & set(body)):
                        raise _Refusal(403, "origin, trainingPolicy and rawTranscript are immutable")
                raise _Refusal(404, "not found")
            self._dispatch(handle)

        def do_OPTIONS(self):
            started = time.monotonic()
            path = self.path.split("?", 1)[0].rstrip("/")
            if not (path == MEMOS_PATH or path.startswith(MEMOS_PATH + "/")) or not origin_allowed(
                    self.headers.get("Origin")):
                return self._send(403, {"error": "origin not allowed"}, started, "preflight refused")
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Idempotency-Key")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Vary", "Origin")
            self.end_headers()
            self._log(204, started)

        def do_POST(self):
            def handle(path, parts, query):
                if path == PROFILES_PATH:
                    fields = _profile_fields(self._json_body(), config.targets, partial=False)
                    profile = {"id": "custom-" + secrets.token_hex(3), "description": "", "target": None, **fields}
                    with store.lock:
                        custom = store.custom_profiles()
                        if len(custom) >= MAX_CUSTOM_PROFILES:
                            raise _Refusal(409, "custom profile limit reached")
                        store.save_custom_profiles(custom + [profile])
                    return 200, {"profile": {**profile, "builtin": False}}, ""
                if len(parts) == 5 and parts[4] == "process":
                    body = self._json_body()
                    if not isinstance(body, dict) or set(body) - {"profile", "target", "steering", "expectedRevision"}:
                        raise _Refusal(400, "process takes profile and optional target, steering, expectedRevision")
                    raw_keys = self.headers.get_all("Idempotency-Key") or []
                    if len(raw_keys) > 1:
                        raise _Refusal(400, "duplicate Idempotency-Key header")
                    idempotency_key = _validate_idempotency_key(raw_keys[0] if raw_keys else None)
                    return 200, {"output": process(
                        parts[3], body.get("profile"), body.get("target"),
                        steering=body.get("steering"),
                        expected_revision=body.get("expectedRevision"),
                        idempotency_key=idempotency_key,
                    )}, ""
                if len(parts) == 5 and parts[4] == "live-draft":
                    body = self._json_body()
                    if not isinstance(body, dict) or set(body) - {
                            "profile", "target", "steering", "draft", "expectedRevision", "clientRevision"}:
                        raise _Refusal(400, "live-draft takes profile, draft, expectedRevision and clientRevision")
                    if "target" not in body:
                        raise _Refusal(400, "live-draft requires the concrete preview target")
                    raw_keys = self.headers.get_all("Idempotency-Key") or []
                    if len(raw_keys) != 1:
                        raise _Refusal(400, "live-draft requires one Idempotency-Key header")
                    return 200, {"output": save_live_draft(
                        parts[3], body.get("profile"), body.get("target"), body.get("steering"),
                        body.get("draft"), body.get("expectedRevision"), body.get("clientRevision"),
                        _validate_idempotency_key(raw_keys[0]),
                    )}, ""
                if path == MEMOS_PATH and _media_type(self.headers.get("Content-Type")) == "application/json":
                    body = self._json_body()
                    if not isinstance(body, dict):
                        raise _Refusal(400, "text memo takes transcript and an optional origin")
                    if "trainingPolicy" in body:
                        raise _Refusal(403, "trainingPolicy is server-assigned and immutable")
                    if set(body) - {"transcript", "origin"}:
                        raise _Refusal(400, "text memo takes transcript and an optional origin")
                    transcript = _validate_transcript(body.get("transcript"))
                    origin = body.get("origin", "desktop_typed")
                    if not isinstance(origin, str) or origin not in TEXT_MEMO_ORIGINS:
                        raise _Refusal(400, "origin must be desktop_typed or web")
                    return 201, store.create_text(transcript, origin=origin), ""
                if path not in (MEMOS_PATH, PREVIEW_PATH):
                    raise _Refusal(404, "not found")
                return self._capture(path)
            self._dispatch(handle)

        def _capture(self, path):
            if not upload_slots.acquire(blocking=False):  # before any body byte is read
                self.close_connection = True
                raise _Refusal(503, "busy")
            try:
                return self._capture_admitted(path)
            finally:
                upload_slots.release()

        def _capture_admitted(self, path):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if not 0 < length <= config.max_upload_bytes:
                self.close_connection = True  # never read an unbounded or unannounced body
                raise _Refusal(413, "upload missing or too large")
            try:
                fields = parse_multipart(self.headers.get("Content-Type"), self._read_body(length))
                audio = fields.get("audio", (None, b""))[1]
                if not audio:
                    raise ValueError("missing audio field")
                duration_ms = int((fields.get("durationMs") or (None, b"0"))[1] or 0)
                mode = (fields.get("mode") or (None, b""))[1].decode("utf-8").strip() or None
            except ValueError as error:
                raise _Refusal(400, str(error)) from None
            if "trainingPolicy" in fields:
                raise _Refusal(403, "trainingPolicy is server-assigned and immutable")
            if "origin" in fields:
                try:
                    origin = fields["origin"][1].decode("utf-8").strip()
                except UnicodeDecodeError:
                    raise _Refusal(400, "invalid origin") from None
                if origin not in AUDIO_MEMO_ORIGINS:
                    raise _Refusal(400, "invalid origin")
            else:
                origin = "glasses"
            if path == PREVIEW_PATH:  # live text while recording: transcribe, store nothing
                if not decode_slots.acquire(blocking=False):  # the next tick retries
                    return 503, {"error": "busy"}, "preview busy"
                try:
                    allowed = {"audio", "profile", "target", "steering", "priorDraft", "clientRevision",
                               "origin", "durationMs", "mode"}
                    if set(fields) - allowed:
                        raise _Refusal(400, "preview has unknown fields")
                    def text_field(name, default=None):
                        value = fields.get(name)
                        if value is None:
                            return default
                        try:
                            return value[1].decode("utf-8")
                        except UnicodeDecodeError:
                            raise _Refusal(400, "%s must be UTF-8" % name) from None
                    profile_id = text_field("profile")
                    preview_fields = None
                    if profile_id is None:
                        if {"target", "steering", "priorDraft", "clientRevision"} & set(fields):
                            raise _Refusal(400, "formatted preview fields require profile")
                    else:
                        target_id = text_field("target")
                        steering = text_field("steering")
                        prior_draft = text_field("priorDraft", "")
                        raw_revision = text_field("clientRevision")
                        try:
                            client_revision = int(raw_revision) if raw_revision is not None else None
                        except ValueError:
                            raise _Refusal(400, "clientRevision must be a positive integer") from None
                        preview_fields = live_preview_fields(
                            profile_id.strip(), target_id, steering, prior_draft, client_revision)
                    started = time.monotonic()
                    try:
                        transcript = transcriber(audio)
                    except _FAILURES:
                        raise _Refusal(502, "transcription failed") from None
                finally:
                    # A rewrite can take much longer than STT. Do not occupy an
                    # admission slot once this request no longer decodes audio.
                    decode_slots.release()
                if profile_id is None:
                    return 200, {"transcript": transcript}, "preview"
                result = live_preview(transcript, *preview_fields)
                result["elapsedMs"] = round((time.monotonic() - started) * 1000)
                return 200, result, "live preview"
            if mode is not None and find_profile(mode) is None:  # legacy upload-time profile
                raise _Refusal(400, "unknown mode")
            audio_suffix = "wav" if audio.startswith(b"RIFF") and audio[8:12] == b"WAVE" else "ogg"
            memo = store.create(audio, duration_ms, origin=origin, audio_suffix=audio_suffix)
            if not decode_slots.acquire(timeout=_UPLOAD_SLOT_WAIT_SECONDS):
                return 503, {"error": "busy; recording saved without a transcript", "id": memo["id"]}, "upload busy"
            try:
                transcript = transcriber(audio)
            except _FAILURES as error:
                return 502, {"error": "transcription failed", "id": memo["id"]}, type(error).__name__
            finally:
                decode_slots.release()
            def _set_initial_transcript(m):
                if m.get("rawTranscript") is None:
                    m["rawTranscript"] = transcript
                if m.get("transcript") is None:
                    m["transcript"] = transcript

            memo = store.update(memo["id"], _set_initial_transcript)
            if mode is not None:
                try:
                    process(memo["id"], mode)
                except _Refusal as refusal:  # the raw memo is saved either way
                    return 200, store.get(memo["id"]), "legacy mode %d" % refusal.status
                memo = store.get(memo["id"])
            return 200, memo, ""

    return _BoundedServer((config.listen_host, config.listen_port), Handler)


class _BoundedServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a fixed ceiling on concurrent connection threads."""

    daemon_threads = True

    def __init__(self, *args, **kwargs):
        self._connections = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        # ponytail: a full server drops the connection instead of queueing it; the
        # client retries. Raise _MAX_CONNECTIONS if real clients ever hit it.
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()
