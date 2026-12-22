"""Workspace-owner API. Only the owner may supply roots and approved content pins."""

from __future__ import annotations
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from types import MappingProxyType
from typing import Mapping


class ContextError(ValueError):
    """Bounded reason code, never include source or Git diagnostics."""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _git(root, *args, input_bytes=None):
    executable = shutil.which("git.exe") if os.name == "nt" else "git"
    if not executable:
        raise ContextError("git_unavailable")
    try:
        return subprocess.run(
            [
                executable,
                "--no-replace-objects",
                "--literal-pathspecs",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=" + os.devnull,
                *args,
            ],
            cwd=root,
            check=True,
            timeout=5,
            input=input_bytes,
            stdin=subprocess.DEVNULL if input_bytes is None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={
                "PATH": os.defpath,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_ALLOW_PROTOCOL": "",
                "GIT_TERMINAL_PROMPT": "0",
            },
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise ContextError("git_unavailable") from None


def _slug(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value)


@dataclass(frozen=True, repr=False)
class Snapshot:
    collection: str
    revision: str
    epoch: int
    destination: str
    files: Mapping[str, bytes]
    scope: str | None = None

    def __post_init__(self):
        object.__setattr__(
            self, "files", MappingProxyType({k: bytes(v) for k, v in self.files.items()})
        )

    @property
    def manifest(self):
        algorithm = "sha1" if len(self.revision) == 40 else "sha256"
        records = []
        for name, data in sorted(self.files.items()):
            oid = hashlib.new(algorithm, b"blob %d\0" % len(data) + data).hexdigest()
            records.append(
                dict(
                    label=name,
                    bytes=len(data),
                    oid=oid,
                    sha256=digest(data),
                    lines=data.count(b"\n") + int(bool(data) and not data.endswith(b"\n")),
                )
            )
        manifest = dict(
            schema="anvil-serving.context-export/v1",
            collection=self.collection,
            revision=self.revision,
            algorithm=algorithm,
            epoch=self.epoch,
            destination=self.destination,
            records=records,
        )
        if self.scope is not None:
            manifest["scope"] = self.scope
        return canonical(manifest)

    @cached_property
    def sha256(self):
        return digest(self.manifest)


def preview(
    root: Path,
    *,
    collection: str,
    revision: str,
    epoch: int,
    destination: str,
    reviewed: Mapping[str, str],
    scope: str | None = None,
) -> Snapshot:
    """Resolve exact path/hash pairs after explicit content review."""
    if (
        not isinstance(reviewed, Mapping)
        or not reviewed
        or any(
            not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
            for value in reviewed.values()
        )
    ):
        raise ContextError("invalid_export")
    return _read_snapshot(root, collection, revision, epoch, destination, reviewed, scope)


def candidate_snapshot(
    root: Path,
    *,
    collection: str,
    revision: str,
    epoch: int,
    destination: str,
    paths: list[str],
    scope: str | None = None,
) -> Snapshot:
    """Read a candidate for review; the resulting manifest is not approval."""
    if not isinstance(paths, list) or not paths or any(not isinstance(p, str) for p in paths):
        raise ContextError("invalid_export")
    if len(set(paths)) != len(paths):
        raise ContextError("invalid_export")
    return _read_snapshot(
        root, collection, revision, epoch, destination, dict.fromkeys(paths), scope
    )


def _read_snapshot(root, collection, revision, epoch, destination, reviewed, scope):
    if not (
        _slug(collection)
        and _slug(destination)
        and type(epoch) is int
        and epoch > 0
        and 0 < len(reviewed) <= 2000
        and isinstance(revision, str)
        and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision)
        and all(isinstance(name, str) for name in reviewed)
    ):
        raise ContextError("invalid_export")
    if scope is not None and (
        not isinstance(scope, str)
        or not scope
        or any(not part or part.startswith(".") for part in scope.split("/"))
        or any(not name.startswith(scope + "/") for name in reviewed)
    ):
        raise ContextError("invalid_export")
    labels = set()
    for name in reviewed:
        folded = name.casefold()
        if (
            len(name.encode()) > 256
            or folded in labels
            or unicodedata.normalize("NFKC", name) != name
            or re.search(r"[\\:\x00-\x1f\x7f]", name)
            or any(
                not p
                or p.startswith(".")
                or p.endswith((" ", "."))
                or p in {"vendor", "dist", "build", "generated", "node_modules", "__pycache__"}
                for p in folded.split("/")
            )
            or folded.endswith((".key", ".pem", ".env", ".p12", ".min.js", ".generated.py"))
        ):
            raise ContextError("excluded_source")
        labels.add(folded)
    top = _git(root, "rev-parse", "--show-toplevel").removesuffix(b"\n")
    if not top or Path(os.fsdecode(top)).resolve() != root.resolve():
        raise ContextError("unknown_root")
    if _git(root, "cat-file", "-t", revision) != b"commit\n":
        raise ContextError("invalid_revision")
    files = {}
    total = 0
    byte_limit = (
        8 * 1024 * 1024 if destination == "context-local" or scope is not None else 33554432
    )
    names = sorted(reviewed)
    # Keep path arguments bounded even on hosts with a small argument limit.
    trees = (
        _git(root, "ls-tree", "-z", "--full-tree", revision, "--", *names[start : start + 128])
        for start in range(0, len(names), 128)
    )
    entries = {}
    for row in b"".join(trees).split(b"\0"):
        if not row:
            continue
        match = re.fullmatch(rb"100(?:644|755) blob ([0-9a-f]+)\t(.+)", row)
        if not match:
            raise ContextError("invalid_tree_entry")
        try:
            name = match[2].decode("utf8")
        except UnicodeDecodeError:
            raise ContextError("invalid_tree_entry") from None
        if name not in reviewed or name in entries:
            raise ContextError("invalid_tree_entry")
        entries[name] = match[1].decode("ascii")
    if set(entries) != set(names):
        raise ContextError("invalid_tree_entry")
    oids = [entries[name] for name in names]
    query = ("\n".join(oids) + "\n").encode("ascii")
    sizes = _git(root, "cat-file", "--batch-check", input_bytes=query).splitlines()
    if len(sizes) != len(names):
        raise ContextError("invalid_tree_entry")
    lengths = []
    for oid, row in zip(oids, sizes):
        match = re.fullmatch(oid.encode() + rb" blob ([0-9]+)", row)
        if not match:
            raise ContextError("invalid_tree_entry")
        size = int(match[1])
        total += size
        if size > 262144 or total > byte_limit:
            raise ContextError("export_too_large")
        lengths.append(size)
    blobs = _git(root, "cat-file", "--batch", input_bytes=query)
    offset = 0
    for name, oid, size in zip(names, oids, lengths):
        header = f"{oid} blob {size}\n".encode("ascii")
        if blobs[offset : offset + len(header)] != header:
            raise ContextError("invalid_tree_entry")
        offset += len(header)
        data = blobs[offset : offset + size]
        offset += size
        if blobs[offset : offset + 1] != b"\n":
            raise ContextError("invalid_tree_entry")
        offset += 1
        approved = reviewed[name]
        if len(data) != size or (approved is not None and digest(data) != approved):
            raise ContextError("unreviewed_content")
        try:
            data.decode("utf8")
        except UnicodeDecodeError:
            raise ContextError("invalid_text") from None
        if b"\0" in data or re.search(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----", data):
            raise ContextError("excluded_source")
        files[name] = data
    if offset != len(blobs):
        raise ContextError("invalid_tree_entry")
    return Snapshot(collection, revision, epoch, destination, files, scope)


_SCOPED_ACTIVATION = object()


class Collection:
    """Single owner per collection. Keep immutable source in memory and persist only
    the epoch receipt. After restart, require approval at a higher epoch.
    """

    def __init__(self, directory: Path, collection: str):
        if not _slug(collection):
            raise ContextError("invalid_collection")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.name = collection
        self._path = directory / (collection + ".json")
        self._lock = threading.RLock()
        self._version = 0
        self._active = None
        self._readers = {}
        self._epoch = json.loads(self._path.read_bytes())["epoch"] if self._path.exists() else 0

    def activate(self, snapshot: Snapshot, *, approved_sha256: str, _authorization=None):
        with self._lock:
            if snapshot.scope is not None and _authorization is not _SCOPED_ACTIVATION:
                raise ContextError("denied")
            if (
                snapshot.collection != self.name
                or snapshot.epoch <= self._epoch
                or snapshot.sha256 != approved_sha256
            ):
                raise ContextError("approval_mismatch")
            if any(e != self._epoch for e in self._readers):
                raise ContextError("retirement_pending")
            with tempfile.NamedTemporaryFile(dir=self._path.parent, delete=False) as staged:
                path = Path(staged.name)
                try:
                    staged.write(canonical(dict(epoch=snapshot.epoch, digest=approved_sha256)))
                    staged.flush()
                    os.fsync(staged.fileno())
                    staged.close()
                    os.replace(path, self._path)
                finally:
                    path.unlink(missing_ok=True)
            self._active = snapshot
            self._epoch = snapshot.epoch
            self._version += 1
            return self._version

    def deactivate(self, *, expected=None, expected_version=None):
        with self._lock:
            if (expected is None or self._active is expected) and (
                expected_version is None or self._version == expected_version
            ):
                self._active = None
                self._version += 1

    @contextmanager
    def read(self):
        with self._lock:
            snapshot = self._active
            if snapshot is None:
                raise ContextError("inactive")
            epoch = snapshot.epoch
            self._readers[epoch] = self._readers.get(epoch, 0) + 1
        try:
            yield snapshot
        finally:
            with self._lock:
                self._readers[epoch] -= 1
                if not self._readers[epoch]:
                    del self._readers[epoch]
