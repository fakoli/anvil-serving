"""Managed, single-snapshot MLX Audio runtime entrypoint.

This file is also runnable by an external audio environment's Python directly.
Importing it from the ordinary Anvil operator process imports only stdlib. MLX,
FastAPI and uvicorn belong to the reviewed external runtime, loaded only by run.
"""
from __future__ import annotations

import argparse
import asyncio
from collections.abc import Iterator
from contextlib import asynccontextmanager
from functools import wraps
import importlib
import importlib.metadata
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import secrets
import stat
import sys
import threading
import time


MLX_AUDIO_VERSION = "0.5.8"
MLX_AUDIO_COMMIT = "70f4add32911bab6f869b824864ad9f1e24dcb97"
LAUNCHER_POLICY_VERSION = "mlx-audio-launcher/v2"
MLX_MEMORY_VERSION = "0.32.3"
# Each reviewed MLX Audio (version, Git commit) pair maps to the MLX release its
# memory controls were reviewed against. The first pair stays the default.
REVIEWED_PINS = {
    (MLX_AUDIO_VERSION, MLX_AUDIO_COMMIT): MLX_MEMORY_VERSION,
    ("0.6.10", "602f00a469c025b8f48d6d95565f593aa49e12b6"): "0.32.5",
    ("0.6.13", "5dbdf617b5d130fc4187f0267d46ad18fd6096b7"): "0.33.0",
}
_MAX_CACHE_LIMIT_MIB = 1024 * 1024
_SOURCE_URL = "https://github.com/Blaizzy/mlx-audio"
_REVISION = re.compile(r"[0-9a-f]{40}\Z")
_BLOB = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_MAX_ENTRIES = 20_000
_MAX_CONFIG_BYTES = 8 * 1024**2
_MAX_VOICE_ENTRIES = 256
_MAX_SPEECH_REQUEST_BYTES = 2 * 1024**2
_VOICE_CATALOG_SCHEMA = "voice-catalog/v1"
_VOICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
_VOICE_ALIAS_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_][A-Za-z0-9._-]{0,63}\Z")
_RESERVED_VOICE_MODES = frozenset({"default", "cycle", "random"})
_SUPPORTED_VOICE_MODES = ("fixed", "cycle", "random")
_ALLOWED_VOICE_FILE_SUFFIXES = (".safetensors", ".wav")
_LOGGER = logging.getLogger("anvil-serving.mlx-audio")


class AudioRuntimeError(ValueError):
    """The declared native audio runtime or immutable model cannot be accepted."""


class UnknownVoiceError(ValueError):
    """The caller requested a voice identifier outside the configured catalog."""

    def __init__(self, message: str, *, available_voices: tuple[str, ...] = ()):
        super().__init__(message)
        self.available_voices = available_voices


class VoiceEntry:
    """One validated, operator-approved voice in a local voice catalog."""

    __slots__ = ("id", "backend_value", "name", "locale", "gender", "source_id", "aliases", "generation_options")

    def __init__(
        self,
        *,
        id: str,
        backend_value: str,
        name: str,
        locale: str | None = None,
        gender: str | None = None,
        source_id: str | None = None,
        aliases: tuple[str, ...] = (),
        generation_options: dict[str, str] | None = None,
    ):
        self.id = id
        self.backend_value = backend_value
        self.name = name
        self.locale = locale
        self.gender = gender
        self.source_id = source_id
        self.aliases = aliases
        self.generation_options = dict(generation_options or {})

    def public_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"id": self.id, "name": self.name}
        if self.locale:
            payload["locale"] = self.locale
        if self.gender:
            payload["gender"] = self.gender
        if self.source_id:
            payload["source_id"] = self.source_id
        return payload


class VoiceCatalog:
    """Thread-safe catalog of approved local voices with fixed/cycle/random selection."""

    def __init__(
        self,
        voices: tuple[VoiceEntry, ...],
        *,
        default_voice: str,
        chooser=None,
    ):
        if not voices:
            raise AudioRuntimeError("voice catalog requires at least one declared voice")
        self.voices = voices
        self._chooser = chooser or secrets.choice
        self._lock = threading.Lock()
        self._cursor = 0
        self._lookup: dict[str, VoiceEntry] = {}
        self._backend_values: dict[str, VoiceEntry] = {}
        targets = set()
        for entry in voices:
            keys = [entry.id.lower()]
            if entry.source_id:
                keys.append(entry.source_id.lower())
            keys.extend(alias.lower() for alias in entry.aliases)
            for key in keys:
                if key in _RESERVED_VOICE_MODES:
                    raise AudioRuntimeError(f"voice catalog identifier {key!r} conflicts with a reserved selection mode")
                existing = self._lookup.get(key)
                if existing is not None and existing is not entry:
                    raise AudioRuntimeError(f"voice catalog contains duplicate voice identifier or alias {key!r}")
                self._lookup[key] = entry
            target = (entry.backend_value, tuple(sorted(entry.generation_options.items())))
            if target in targets:
                raise AudioRuntimeError(
                    f"voice catalog contains duplicate voice target for {entry.id!r}"
                )
            targets.add(target)
            # Profiles can share a backend speaker. Keep their public id through
            # the broker so their private conditioning cannot be confused.
            if not entry.generation_options:
                self._backend_values[entry.backend_value] = entry
        for backend, entry in self._backend_values.items():
            named = self._lookup.get(backend.lower())
            if named is not None and named is not entry:
                raise AudioRuntimeError("voice backend target conflicts with another catalog identifier or alias")
        default_key = default_voice.strip().lower()
        if default_key not in {"cycle", "random"} and default_key not in self._lookup:
            raise AudioRuntimeError(
                f"voice catalog default_voice {default_voice!r} must be a declared voice id, 'cycle', or 'random'"
            )
        self.default_voice = (
            default_key if default_key in {"cycle", "random"} else self._lookup[default_key].id
        )

    @property
    def voice_ids(self) -> tuple[str, ...]:
        return tuple(entry.id for entry in self.voices)

    def resolve(self, requested: str | None) -> VoiceEntry:
        """Resolve an explicit voice id/alias, 'cycle', 'random', or catalog default."""
        if requested is None:
            key = self.default_voice
        elif not isinstance(requested, str):
            raise UnknownVoiceError("voice must be a string", available_voices=self.voice_ids)
        else:
            cleaned = requested.strip()
            if not cleaned or cleaned.lower() == "default":
                key = self.default_voice
            else:
                key = cleaned.lower()
        if key == "cycle":
            with self._lock:
                entry = self.voices[self._cursor % len(self.voices)]
                self._cursor += 1
            return entry
        if key == "random":
            return self._chooser(self.voices)
        entry = self._lookup.get(key)
        if entry is None:
            raise UnknownVoiceError(
                "unknown voice id; call GET /v1/audio/voices to list available voices, "
                "or pass 'cycle' or 'random'",
                available_voices=self.voice_ids,
            )
        return entry

    def resolve_for_generate(self, requested: str | None) -> VoiceEntry:
        """Resolve a voice for ``model.generate`` without double-cycling pre-resolved paths."""
        if isinstance(requested, str) and requested in self._backend_values:
            return self._backend_values[requested]
        return self.resolve(requested)

    def public_payload(self, model: str) -> dict[str, object]:
        voices = [entry.public_dict() for entry in self.voices]
        return {
            "object": "list",
            "model": _public_model_label(model),
            "default_voice": self.default_voice,
            "modes": list(_SUPPORTED_VOICE_MODES),
            "data": voices,
            "voices": voices,
        }


def _public_model_label(model: str) -> str:
    """Return a caller-safe model identifier without exposing absolute local paths."""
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


def _regular_file(path: Path, *, label: str):
    _directories(path.parent)
    try:
        info = path.lstat()
    except OSError:
        raise AudioRuntimeError(f"{label} does not exist or is unreadable") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise AudioRuntimeError(f"{label} must be a regular local file without symlinks")
    return path, info


def load_voice_catalog(catalog_path: str, *, chooser=None) -> VoiceCatalog:
    """Validate and load a local ``voice-catalog/v1`` JSON file."""
    if not isinstance(catalog_path, str) or not os.path.isabs(catalog_path) or any(
        character in catalog_path for character in "\x00\r\n"
    ):
        raise AudioRuntimeError("--voice-catalog must be an absolute path to a JSON file")
    path, info = _regular_file(Path(os.path.abspath(catalog_path)), label="voice catalog")
    if info.st_size > _MAX_CONFIG_BYTES:
        raise AudioRuntimeError("voice catalog exceeds the runtime metadata limit")
    descriptor: int | None = None
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        handle = os.fdopen(descriptor, "rb")
        descriptor = None
        with handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise AudioRuntimeError("voice catalog changed during validation")
            payload = json.loads(handle.read(_MAX_CONFIG_BYTES + 1))
    except AudioRuntimeError:
        raise
    except (ValueError, OSError, RecursionError):
        raise AudioRuntimeError("voice catalog is not readable JSON") from None
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
    if not isinstance(payload, dict):
        raise AudioRuntimeError("voice catalog must be a JSON object")
    if payload.get("schema_version") != _VOICE_CATALOG_SCHEMA:
        raise AudioRuntimeError(f"voice catalog schema_version must be {_VOICE_CATALOG_SCHEMA!r}")
    raw_voices = payload.get("voices")
    if not isinstance(raw_voices, list) or not raw_voices or len(raw_voices) > _MAX_VOICE_ENTRIES:
        raise AudioRuntimeError("voice catalog requires 1 through %d voices" % _MAX_VOICE_ENTRIES)

    entries: list[VoiceEntry] = []
    for item in raw_voices:
        if not isinstance(item, dict):
            raise AudioRuntimeError("each voice catalog entry must be a JSON object")
        vid = item.get("id")
        if not isinstance(vid, str) or not _VOICE_ID_RE.fullmatch(vid) or vid in _RESERVED_VOICE_MODES:
            raise AudioRuntimeError(f"invalid voice id {vid!r} in voice catalog")
        raw_file = item.get("file")
        raw_backend = item.get("backend_voice")
        if (raw_file is None) == (raw_backend is None):
            raise AudioRuntimeError(f"voice {vid!r} must declare exactly one of 'file' or 'backend_voice'")
        if raw_file is not None:
            if not isinstance(raw_file, str) or not os.path.isabs(raw_file) or any(
                character in raw_file for character in "\x00\r\n"
            ):
                raise AudioRuntimeError(f"voice {vid!r} file must be an absolute path")
            voice_file = Path(os.path.abspath(raw_file))
            if voice_file.suffix.lower() not in _ALLOWED_VOICE_FILE_SUFFIXES:
                raise AudioRuntimeError(f"voice {vid!r} file must end with .safetensors or .wav")
            _, vinfo = _regular_file(voice_file, label=f"voice {vid!r} file")
            if vinfo.st_size <= 0:
                raise AudioRuntimeError(f"voice {vid!r} file must be nonempty")
            backend_value = str(voice_file)
        else:
            if not isinstance(raw_backend, str) or not raw_backend.strip() or any(
                character in raw_backend for character in "\x00\r\n"
            ):
                raise AudioRuntimeError(f"voice {vid!r} backend_voice must be a non-empty string")
            backend_value = raw_backend.strip()

        name = item.get("name")
        if name is None:
            name = vid
        elif not isinstance(name, str) or not name.strip() or len(name) > 128:
            raise AudioRuntimeError(f"voice {vid!r} name must be a non-empty string")
        else:
            name = name.strip()

        def _optional_meta(field_name: str) -> str | None:
            val = item.get(field_name)
            if val is None:
                return None
            if not isinstance(val, str) or not val.strip() or len(val) > 64:
                raise AudioRuntimeError(f"voice {vid!r} {field_name} must be a bounded string")
            return val.strip()

        source_id = _optional_meta("source_id")
        if source_id is not None and not _VOICE_ALIAS_RE.fullmatch(source_id):
            raise AudioRuntimeError(f"voice {vid!r} source_id contains invalid characters")
        raw_aliases = item.get("aliases", [])
        if not isinstance(raw_aliases, list) or len(raw_aliases) > 16:
            raise AudioRuntimeError(f"voice {vid!r} aliases must be a list of at most 16 strings")
        aliases: list[str] = []
        for alias in raw_aliases:
            if not isinstance(alias, str) or not _VOICE_ALIAS_RE.fullmatch(alias):
                raise AudioRuntimeError(f"voice {vid!r} alias {alias!r} is invalid")
            aliases.append(alias)

        options: dict[str, str] = {}
        for field in ("instruct", "ref_text"):
            value = item.get(field)
            if value is not None:
                if not isinstance(value, str) or not value.strip() or len(value) > 8192 or "\x00" in value:
                    raise AudioRuntimeError(f"voice {vid!r} {field} must be a nonempty bounded string")
                options[field] = value.strip()
        reference = item.get("ref_audio")
        if (reference is None) != ("ref_text" not in options):
            raise AudioRuntimeError(f"voice {vid!r} requires ref_audio and ref_text together")
        if reference is not None:
            if not isinstance(reference, str) or not os.path.isabs(reference) or any(
                character in reference for character in "\x00\r\n"
            ):
                raise AudioRuntimeError(f"voice {vid!r} ref_audio must be an absolute path")
            reference_path = Path(os.path.abspath(reference))
            _, reference_info = _regular_file(reference_path, label=f"voice {vid!r} ref_audio")
            if reference_path.suffix.lower() != ".wav" or reference_info.st_size <= 0:
                raise AudioRuntimeError(f"voice {vid!r} ref_audio must be a nonempty .wav file")
            options["ref_audio"] = str(reference_path)

        entries.append(VoiceEntry(
            id=vid,
            backend_value=backend_value,
            name=name,
            locale=_optional_meta("locale"),
            gender=_optional_meta("gender"),
            source_id=source_id,
            aliases=tuple(aliases),
            generation_options=options,
        ))

    default_voice = payload.get("default_voice", entries[0].id)
    if not isinstance(default_voice, str) or not default_voice.strip():
        raise AudioRuntimeError("voice catalog default_voice must be a non-empty string")
    return VoiceCatalog(tuple(entries), default_voice=default_voice, chooser=chooser)


def verify_runtime_pin(version=MLX_AUDIO_VERSION, commit=MLX_AUDIO_COMMIT,
                       *, _distribution=None):
    """Accept only the reviewed distribution version and recorded Git source."""
    if (version, commit) not in REVIEWED_PINS:
        raise AudioRuntimeError("MLX Audio runtime pin is not a reviewed version/source pair")
    try:
        distribution = (_distribution or importlib.metadata.distribution)("mlx-audio")
        direct = json.loads(distribution.read_text("direct_url.json") or "null")
    except (importlib.metadata.PackageNotFoundError, ValueError, TypeError, OSError):
        raise AudioRuntimeError("MLX Audio requires installed distribution metadata with its exact Git source pin") from None
    if distribution.version != version:
        raise AudioRuntimeError("installed MLX Audio version does not match the reviewed runtime pin")
    if not isinstance(direct, dict):
        raise AudioRuntimeError("installed MLX Audio has no exact Git source provenance")
    source = direct.get("url")
    vcs = direct.get("vcs_info")
    if (
        not isinstance(source, str) or source.removesuffix(".git") != _SOURCE_URL
        or not isinstance(vcs, dict) or vcs.get("vcs") != "git"
        or vcs.get("commit_id") != commit
    ):
        raise AudioRuntimeError("installed MLX Audio Git source does not match the reviewed commit")
    return {"version": version, "commit": commit, "source": _SOURCE_URL}


def _directories(path: Path):
    current = path
    while True:
        try:
            info = current.lstat()
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise AudioRuntimeError("runtime directory ancestry must contain only directories, without symlinks")
        if current.parent == current:
            return
        current = current.parent


def _snapshot_file(path: Path, repo: Path):
    _directories(path.parent)
    try:
        info = path.lstat()
    except OSError:
        raise AudioRuntimeError("immutable snapshot contains a missing or unreadable file") from None
    if stat.S_ISLNK(info.st_mode):
        target = os.readlink(path)
        if os.path.isabs(target):
            raise AudioRuntimeError("immutable snapshot contains an absolute file link")
        candidate = Path(os.path.abspath(os.path.join(path.parent, target)))
        if candidate.parent != repo / "blobs" or not _BLOB.fullmatch(candidate.name):
            raise AudioRuntimeError("immutable snapshot file link does not point to its repository blob")
        _directories(candidate.parent)
        try:
            info = candidate.lstat()
        except OSError:
            raise AudioRuntimeError("immutable snapshot has a broken blob link") from None
        path = candidate
    if not stat.S_ISREG(info.st_mode):
        raise AudioRuntimeError("immutable snapshot entry must resolve to a regular local file")
    return path, info


def _json_file(path: Path, repo: Path):
    actual, info = _snapshot_file(path, repo)
    if info.st_size > _MAX_CONFIG_BYTES:
        raise AudioRuntimeError("model configuration exceeds the runtime metadata limit")
    descriptor = os.open(actual, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        with os.fdopen(descriptor, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise AudioRuntimeError("model configuration changed during validation")
            payload = json.loads(handle.read(_MAX_CONFIG_BYTES + 1))
    except (ValueError, OSError):
        raise AudioRuntimeError("model configuration is not readable JSON") from None
    if not isinstance(payload, dict):
        raise AudioRuntimeError("model configuration must be a JSON object")
    return payload


def validate_snapshot(model: str):
    """Validate an exact HF cache snapshot and its local config/weight links.

    Artifact hash/completeness evidence belongs to ``models pull``. Startup
    additionally refuses mutable paths, unsafe links and absent weight shards;
    real engine preload proves the selected local files can initialize.
    """
    if not isinstance(model, str) or not os.path.isabs(model) or any(
        character in model for character in "\x00\r\n"
    ):
        raise AudioRuntimeError("--model must be an absolute immutable HF snapshot path")
    snapshot = Path(os.path.abspath(model))
    repo = snapshot.parent.parent
    if (
        not _REVISION.fullmatch(snapshot.name) or snapshot.parent.name != "snapshots"
        or not repo.name.startswith("models--") or "--" not in repo.name[len("models--"):]
    ):
        raise AudioRuntimeError("--model must select models--OWNER--REPO/snapshots/40_HEX_COMMIT")
    _directories(snapshot)
    if not snapshot.is_dir():
        raise AudioRuntimeError("immutable model snapshot does not exist")
    files = set()
    pending = [(snapshot, 0)]
    entries = 0
    while pending:
        directory, depth = pending.pop()
        if depth > 32:
            raise AudioRuntimeError("immutable snapshot exceeds the directory depth limit")
        with os.scandir(directory) as children:
            for child in children:
                entries += 1
                if entries > _MAX_ENTRIES:
                    raise AudioRuntimeError("immutable snapshot exceeds the file inventory limit")
                path = Path(child.path)
                if child.is_dir(follow_symlinks=False):
                    pending.append((path, depth + 1))
                else:
                    if path.name.endswith(".incomplete"):
                        raise AudioRuntimeError("immutable snapshot contains an incomplete file")
                    _snapshot_file(path, repo)
                    files.add(path.relative_to(snapshot).as_posix())
    config = _json_file(snapshot / "config.json", repo)
    if not isinstance(config.get("model_type"), str) or not config["model_type"]:
        raise AudioRuntimeError("model config requires its real model_type")
    weights = {name for name in files if "/" not in name and name.endswith((".safetensors", ".npz"))}
    if not weights or any(_snapshot_file(snapshot / name, repo)[1].st_size == 0 for name in weights):
        raise AudioRuntimeError("immutable snapshot has no nonempty model weight files")
    for index in ("model.safetensors.index.json", "weights.safetensors.index.json"):
        if index not in files:
            continue
        mapping = _json_file(snapshot / index, repo).get("weight_map")
        if not isinstance(mapping, dict) or not mapping:
            raise AudioRuntimeError("weight index requires a nonempty shard map")
        if any(not isinstance(name, str) or name not in weights for name in mapping.values()):
            raise AudioRuntimeError("immutable snapshot is missing a declared weight shard")
    return str(snapshot)


async def _preload(upstream, model, timeout, stop_requested):
    """Submit real model-load work on the broker's inference-owned MLX streams."""
    handle = upstream.get_inference_broker().submit(
        endpoint_kind="model-load", model_name=model, payload=None,
    )
    deadline = asyncio.get_running_loop().time() + timeout
    try:
        while True:
            if stop_requested():
                raise AudioRuntimeError("runtime shutdown requested during model preload")
            if asyncio.get_running_loop().time() >= deadline:
                raise AudioRuntimeError("model preload exceeded the startup deadline")
            try:
                chunk = handle.result_queue.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.05)
                continue
            if chunk.kind == "error":
                raise chunk.error or AudioRuntimeError("MLX Audio model preload failed")
            if chunk.kind == "done":
                break
        advertised = await upstream.model_provider.get_available_models()
        if advertised != [model]:
            raise AudioRuntimeError("preload did not produce the exact real cached model metadata")
    finally:
        handle.cancel()


def _validate_cache_limit(value):
    if value is not None and (
        type(value) is not int or not 0 <= value <= _MAX_CACHE_LIMIT_MIB
    ):
        raise AudioRuntimeError("MLX cache limit must be an integer from 0 through 1048576 MiB")
    return value


def _verify_memory_runtime(expected=MLX_MEMORY_VERSION):
    try:
        version = importlib.metadata.version("mlx")
    except importlib.metadata.PackageNotFoundError:
        version = None
    if version != expected:
        raise AudioRuntimeError("MLX memory controls require reviewed MLX %s" % expected)


def _memory_snapshot(memory_api):
    return {
        "active_bytes": memory_api.get_active_memory(),
        "cache_bytes": memory_api.get_cache_memory(),
        "peak_bytes": memory_api.get_peak_memory(),
    }


def _memory_record(event, **fields):
    _LOGGER.info("%s", json.dumps({"event": event, "launcher_policy": LAUNCHER_POLICY_VERSION,
                                 **fields}, sort_keys=True))


def _traced_generate(generate, memory_api, *, worker_thread=None):
    """Keep serial generator/value semantics and sample only its owning worker."""
    sequence = 0

    @wraps(generate)
    def traced(*args, **kwargs):
        nonlocal sequence
        if worker_thread is not None and threading.get_ident() != worker_thread:
            _memory_record("mlx_generation_memory", phase="bypass",
                           measurement="unavailable-outside-inference-worker")
            return generate(*args, **kwargs)
        sequence += 1
        request_index = sequence
        owner_thread = threading.get_ident()
        started = time.monotonic()
        _memory_record("mlx_generation_memory", phase="start", request_index=request_index,
                       peak_scope="since-prior-reset", **_memory_snapshot(memory_api))
        memory_api.reset_peak_memory()

        def finish(outcome):
            if threading.get_ident() != owner_thread:
                # A discarded generator can be finalized by unrelated GC. Never
                # touch MLX's worker-owned state from that thread.
                _memory_record("mlx_generation_memory", phase="end", request_index=request_index,
                               outcome=outcome, measurement="unavailable-outside-owning-worker")
                return
            _memory_record("mlx_generation_memory", phase="end", request_index=request_index,
                           outcome=outcome, elapsed_ms=round((time.monotonic() - started) * 1000, 3),
                           peak_scope="serial-generation", **_memory_snapshot(memory_api))

        try:
            result = generate(*args, **kwargs)
        except BaseException:
            finish("error")
            raise
        if not isinstance(result, Iterator):
            finish("complete")
            return result

        def results():
            outcome = "closed"
            delegating = False
            try:
                # Enter the finally boundary before returning the iterator, so
                # cancellation before the first model yield is recorded too.
                yield None
                delegating = True
                yield from result
                outcome = "complete"
            except GeneratorExit:
                raise
            except BaseException:
                outcome = "error"
                raise
            finally:
                try:
                    # yield-from owns close after delegation begins. Before
                    # that boundary, close the original iterator ourselves.
                    close = getattr(result, "close", None)
                    if not delegating and callable(close):
                        close()
                except BaseException:
                    outcome = "error"
                    raise
                finally:
                    finish(outcome)

        iterator = results()
        next(iterator)
        return iterator

    return traced


def _voice_routed_generate(generate, catalog: VoiceCatalog):
    """Resolve voice ids/cycle/random on direct or broker-dispatched generate calls."""
    import inspect

    try:
        sig = inspect.signature(generate)
        params = list(sig.parameters.values())
        accepts_voice_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "voice"
            for p in params
        )
        positional_names = [
            p.name
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        voice_pos_idx = positional_names.index("voice") if "voice" in positional_names else None
    except (TypeError, ValueError):
        accepts_voice_kw = True
        voice_pos_idx = None
        positional_names = []

    @wraps(generate)
    def routed(*args, **kwargs):
        updated = dict(kwargs)
        updated_args = list(args)
        if "voice" in kwargs:
            entry = catalog.resolve_for_generate(kwargs.get("voice"))
            updated["voice"] = entry.backend_value
        elif voice_pos_idx is not None and len(args) > voice_pos_idx:
            entry = catalog.resolve_for_generate(args[voice_pos_idx])
            updated_args[voice_pos_idx] = entry.backend_value
        elif accepts_voice_kw:
            entry = catalog.resolve_for_generate(None)
            updated["voice"] = entry.backend_value
        else:
            return generate(*args, **kwargs)
        for name, value in entry.generation_options.items():
            position = positional_names.index(name) if name in positional_names else None
            if position is not None and position < len(updated_args):
                updated_args[position] = value
                updated.pop(name, None)
            else:
                updated[name] = value
        return generate(*updated_args, **updated)
    return routed


class _VoiceCatalogASGI:
    """Pure-stdlib ASGI wrapper for ``GET /health``, public model aliasing, and optional voice catalogs."""

    def __init__(self, app, catalog: VoiceCatalog | None, model: str, *, is_ready=None):
        self._app = app
        self._catalog = catalog
        self._model = model
        self._public_model = _public_model_label(model)
        self._is_ready = is_ready

    def __getattr__(self, name):
        return getattr(self._app, name)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self._app(scope, receive, send)
        path = (scope.get("path") or "").rstrip("/")
        method = (scope.get("method") or "").upper()
        if method == "GET" and path == "/health":
            ready = True if self._is_ready is None else bool(self._is_ready())
            status = 200 if ready else 503
            body = json.dumps({
                "status": "healthy" if ready else "starting",
                "model": self._public_model,
            }).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"cache-control", b"no-store"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": body, "more_body": False})
            return
        if method == "GET" and path == "/v1/audio/voices" and self._catalog is not None:
            body = json.dumps(self._catalog.public_payload(self._model)).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"cache-control", b"no-store"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": body, "more_body": False})
            return
        if method == "POST" and path == "/v1/audio/speech":
            chunks: list[bytes] = []
            total = 0
            while True:
                message = await receive()
                if message.get("type") == "http.disconnect":
                    return
                part = message.get("body", b"")
                if part:
                    total += len(part)
                    if total > _MAX_SPEECH_REQUEST_BYTES:
                        err = json.dumps({
                            "error": {
                                "type": "payload_too_large",
                                "message": "speech request body exceeds runtime limit",
                            }
                        }).encode("utf-8")
                        await send({
                            "type": "http.response.start",
                            "status": 413,
                            "headers": [
                                (b"content-type", b"application/json"),
                                (b"content-length", str(len(err)).encode("ascii")),
                            ],
                        })
                        await send({"type": "http.response.body", "body": err, "more_body": False})
                        return
                    chunks.append(part)
                if not message.get("more_body", False):
                    break
            raw_body = b"".join(chunks)
            resolved_entry: VoiceEntry | None = None
            forward_body = raw_body
            try:
                parsed = json.loads(raw_body.decode("utf-8")) if raw_body else None
            except (UnicodeDecodeError, ValueError, RecursionError):
                parsed = None
            if isinstance(parsed, dict) and parsed.get("model") in (self._model, self._public_model):
                rewritten: dict[str, object] | None = None
                if parsed.get("model") == self._public_model and self._public_model != self._model:
                    rewritten = dict(parsed)
                    rewritten["model"] = self._model
                if self._catalog is not None:
                    try:
                        resolved_entry = self._catalog.resolve(parsed.get("voice"))
                    except UnknownVoiceError as exc:
                        err = json.dumps({
                            "error": {
                                "type": "invalid_request_error",
                                "message": str(exc),
                                "available_voices": list(exc.available_voices),
                            }
                        }).encode("utf-8")
                        await send({
                            "type": "http.response.start",
                            "status": 400,
                            "headers": [
                                (b"content-type", b"application/json"),
                                (b"cache-control", b"no-store"),
                                (b"content-length", str(len(err)).encode("ascii")),
                            ],
                        })
                        await send({"type": "http.response.body", "body": err, "more_body": False})
                        return
                    if rewritten is None:
                        rewritten = dict(parsed)
                    rewritten["voice"] = (
                        resolved_entry.id if resolved_entry.generation_options else resolved_entry.backend_value
                    )
                if rewritten is not None:
                    forward_body = json.dumps(rewritten).encode("utf-8")
                    updated_headers = [
                        (k, v) for k, v in scope.get("headers", ())
                        if k.lower() not in (b"content-length", b"transfer-encoding")
                    ]
                    updated_headers.append((b"content-length", str(len(forward_body)).encode("ascii")))
                    scope = dict(scope, headers=updated_headers)

            body_sent = False

            async def replay_receive():
                nonlocal body_sent
                if not body_sent:
                    body_sent = True
                    return {"type": "http.request", "body": forward_body, "more_body": False}
                return await receive()

            async def wrapped_send(message):
                if (
                    resolved_entry is not None
                    and message.get("type") == "http.response.start"
                    and 200 <= int(message.get("status", 0)) < 300
                ):
                    headers = [
                        (k, v) for k, v in message.get("headers", ())
                        if k.lower() != b"x-anvil-voice-id"
                    ]
                    headers.append((b"x-anvil-voice-id", resolved_entry.id.encode("ascii")))
                    message = dict(message, headers=headers)
                await send(message)

            return await self._app(scope, replay_receive, wrapped_send)
        return await self._app(scope, receive, send)


def prepare_app(upstream, model, *, startup_timeout=600, stop_requested=lambda: False,
                mlx_cache_limit_mib=None, mlx_memory_trace=False,
                mlx_version=MLX_MEMORY_VERSION, voice_catalog=None):
    """Configure one provider dependency and compose the upstream ASGI lifespan."""
    model = validate_snapshot(model)
    catalog = (
        voice_catalog if isinstance(voice_catalog, VoiceCatalog)
        else load_voice_catalog(voice_catalog) if voice_catalog is not None
        else None
    )
    _validate_cache_limit(mlx_cache_limit_mib)
    if type(mlx_memory_trace) is not bool:
        raise AudioRuntimeError("MLX memory trace must be a boolean")
    if not math.isfinite(startup_timeout) or not 0 < startup_timeout <= 3600:
        raise AudioRuntimeError("startup timeout must be positive and at most 3600 seconds")
    if upstream.model_provider.models or upstream.INFERENCE_BROKER is not None:
        # Never repurpose an app already executing another model or broker.
        raise AudioRuntimeError("MLX Audio runtime must start from a fresh provider and broker")
    class PinnedModelProvider(upstream.ModelProvider):
        policy_applied = False
        traced_models = None
        routed_models = None
        inference_worker = None

        def load_model(self, model_name):
            if model_name != model:
                raise AudioRuntimeError("runtime accepts only its exact pinned local snapshot model")
            if not self.policy_applied:
                self.inference_worker = threading.get_ident()
                memory_api = upstream.mx if mlx_cache_limit_mib is not None or mlx_memory_trace else None
                previous = None
                if mlx_cache_limit_mib is not None:
                    previous = memory_api.set_cache_limit(mlx_cache_limit_mib * 1024**2)
                _memory_record("mlx_memory_policy", cache_limit_mib=mlx_cache_limit_mib,
                               previous_cache_limit_bytes=previous, trace=mlx_memory_trace,
                               mlx_version=mlx_version if memory_api else "upstream-default",
                               applied_on="inference-worker", memory_limit="upstream-default-guideline")
                self.policy_applied = True
                self.traced_models = []
                self.routed_models = []
            loaded = super().load_model(model_name)
            if catalog is not None and not any(item is loaded for item in self.routed_models):
                generate = getattr(loaded, "generate", None)
                if callable(generate):
                    loaded.generate = _voice_routed_generate(generate, catalog)
                self.routed_models.append(loaded)
            if mlx_memory_trace and not any(item is loaded for item in self.traced_models):
                generate = getattr(loaded, "generate", None)
                if callable(generate):
                    loaded.generate = _traced_generate(generate, upstream.mx,
                                                       worker_thread=self.inference_worker)
                self.traced_models.append(loaded)
            return loaded
        async def remove_model(self, model_name):
            raise AudioRuntimeError("runtime cannot remove or switch its pinned model")
    upstream.model_provider = PinnedModelProvider()
    original_lifespan = upstream.app.router.lifespan_context
    @asynccontextmanager
    async def managed_lifespan(app):
        async with original_lifespan(app):
            _LOGGER.info("preloading exact snapshot through the MLX Audio inference worker: %s", model)
            await _preload(upstream, model, startup_timeout, stop_requested)
            _LOGGER.info("real cached model is ready: %s", model)
            yield
    upstream.app.router.lifespan_context = managed_lifespan
    return _VoiceCatalogASGI(
        upstream.app,
        catalog,
        model,
        is_ready=lambda: model in getattr(upstream.model_provider, "models", ()),
    )


def _logging_config(log_dir):
    handlers = {"console": {"class": "logging.StreamHandler", "stream": "ext://sys.stderr",
                            "formatter": "runtime"}}
    selected = ["console"]
    if log_dir:
        if not os.path.isabs(log_dir):
            raise AudioRuntimeError("--log-dir must be an absolute path")
        directory = Path(os.path.abspath(log_dir))
        _directories(directory)
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / "mlx-audio-runtime.log"
        if os.path.lexists(target) and not stat.S_ISREG(target.lstat().st_mode):
            raise AudioRuntimeError("runtime log target must be a regular file")
        handlers["file"] = {"class": "logging.FileHandler", "filename": str(target),
                            "mode": "a", "encoding": "utf-8", "formatter": "runtime"}
        selected.append("file")
    return {"version": 1, "disable_existing_loggers": False,
            "formatters": {"runtime": {"format": "%(asctime)s %(levelname)s %(name)s: %(message)s"}},
            "handlers": handlers, "root": {"handlers": selected, "level": "INFO"},
            "loggers": {"uvicorn": {"handlers": selected, "level": "INFO", "propagate": False}}}


def _load_optional_runtime():
    return importlib.import_module("mlx_audio.server"), importlib.import_module("uvicorn")


def run(model, *, host="127.0.0.1", port=8000, log_dir=None, startup_timeout=600,
        mlx_audio_version=MLX_AUDIO_VERSION, mlx_audio_commit=MLX_AUDIO_COMMIT,
        mlx_cache_limit_mib=None, mlx_memory_trace=False, voice_catalog=None,
        _load_upstream=None):
    """Runtime process entrypoint; uvicorn owns signals and upstream broker cleanup."""
    if host != "127.0.0.1":
        raise AudioRuntimeError("native audio runtime host must be exactly 127.0.0.1")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise AudioRuntimeError("native audio runtime port must be from 1 through 65535")
    _validate_cache_limit(mlx_cache_limit_mib)
    if type(mlx_memory_trace) is not bool:
        raise AudioRuntimeError("MLX memory trace must be a boolean")
    model = validate_snapshot(model)
    catalog = load_voice_catalog(voice_catalog) if voice_catalog is not None else None
    verify_runtime_pin(mlx_audio_version, mlx_audio_commit)
    mlx_version = REVIEWED_PINS[(mlx_audio_version, mlx_audio_commit)]
    if mlx_cache_limit_mib is not None or mlx_memory_trace:
        _verify_memory_runtime(mlx_version)
    log_config = _logging_config(log_dir)
    # This process is a launcher in the external audio environment, never the
    # core operator. Artifacts and ancillary assets must already be installed.
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
    for name in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "HUGGINGFACE_HUB_TOKEN"):
        os.environ.pop(name, None)
    upstream, uvicorn = (_load_upstream or _load_optional_runtime)()
    server = None
    app = prepare_app(upstream, model, startup_timeout=startup_timeout,
                      stop_requested=lambda: server is not None and server.should_exit,
                      mlx_cache_limit_mib=mlx_cache_limit_mib, mlx_memory_trace=mlx_memory_trace,
                      mlx_version=mlx_version, voice_catalog=catalog)
    configuration = uvicorn.Config(app, host=host, port=port, workers=1, reload=False,
                                   loop="asyncio", lifespan="on", log_config=log_config,
                                   timeout_graceful_shutdown=30)
    server = uvicorn.Server(configuration)
    server.run()
    if not server.started:
        raise AudioRuntimeError("MLX Audio server failed its real model startup")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run one pinned local MLX Audio snapshot as a managed native service.")
    parser.add_argument("--model", required=True, help="absolute models--OWNER--REPO/snapshots/COMMIT path")
    parser.add_argument("--host", default="127.0.0.1", choices=("127.0.0.1",))
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--log-dir", help="optional absolute directory for append-only runtime logs")
    parser.add_argument("--startup-timeout", type=float, default=600, help="model preload deadline in seconds, at most 3600")
    parser.add_argument("--mlx-audio-version", default=MLX_AUDIO_VERSION,
                        choices=tuple(version for version, _commit in REVIEWED_PINS))
    parser.add_argument("--mlx-audio-commit", default=MLX_AUDIO_COMMIT,
                        choices=tuple(commit for _version, commit in REVIEWED_PINS))
    parser.add_argument("--mlx-cache-limit-mib", type=int,
                        help="optional free-buffer cache limit on the pin's reviewed MLX, 0..1048576 MiB; 0 disables cache")
    parser.add_argument("--mlx-memory-trace", action="store_true",
                        help="record serial generation active/cache/peak bytes on the inference worker")
    parser.add_argument("--voice-catalog",
                        help="optional absolute path to a voice-catalog/v1 JSON declaring approved voices and default/cycle/random mode")
    args = parser.parse_args(argv)
    try:
        return run(args.model, host=args.host, port=args.port, log_dir=args.log_dir,
                   startup_timeout=args.startup_timeout, mlx_audio_version=args.mlx_audio_version,
                   mlx_audio_commit=args.mlx_audio_commit,
                   mlx_cache_limit_mib=args.mlx_cache_limit_mib, mlx_memory_trace=args.mlx_memory_trace,
                   voice_catalog=args.voice_catalog)
    except (AudioRuntimeError, ImportError, OSError) as exc:
        print("native MLX Audio runtime refused: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
