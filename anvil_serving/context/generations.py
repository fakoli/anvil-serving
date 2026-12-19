"""Bounded generations for one owner-managed view.

A durable owner exclusively holds its directory. Restart discards source artifacts
and requires fresh approval above the persisted epoch; disk data never grants access.
Durable storage requires POSIX locking, no-follow opens and directory fsync.
Unsupported platforms receive a typed denial before any filesystem access.
The caller schedules tick() at least once a minute and supplies current source policy.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path

import threading
import time
from dataclasses import dataclass
from types import MappingProxyType

from .authority import Authority, Grant
from .export import ContextError, _git, canonical, digest
from .index import LexicalIndex


def git_ref_observer(root, ref="HEAD"):
    """Resolve a registered local ref without shell, hooks or lazy network fetches."""
    root = Path(root).resolve()
    if ref != "HEAD" and not re.fullmatch(r"refs/[A-Za-z0-9_./-]+", ref):
        raise ContextError("invalid_ref")

    def observe():
        revision = _git(root, "rev-parse", "--verify", ref + "^{commit}").strip().decode("ascii")
        if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision):
            raise ContextError("invalid_revision")
        return revision

    return observe


@dataclass(eq=False)
class _Generation:
    snapshot: object
    grant: Grant
    index: LexicalIndex
    policy: object = None
    directory: Path | None = None
    readers: int = 0
    revoked: bool = False


class Generations:
    """Coalesce hints and publish complete immutable indexes for one view."""

    def __init__(
        self,
        observe_ref,
        *,
        clock=time.time,
        monotonic=time.monotonic,
        directory=None,
        quota_bytes=32 * 1024 * 1024,
        observe_policy=lambda: None,
        field_index=False,
    ):
        if directory is not None and (os.name != "posix" or not hasattr(os, "O_NOFOLLOW")):
            raise ContextError("storage_unavailable")
        self._observe_ref = observe_ref
        self._observe_policy = observe_policy
        self._policy = observe_policy()
        self._field_index = field_index
        self._quota_bytes = quota_bytes
        self._directory = Path(directory) if directory is not None else None
        self._directory_lock = None
        self._epoch = 0
        self._approved = None
        self._failure = None
        self._closed = False
        if type(quota_bytes) is not int or quota_bytes <= 0:
            raise ContextError("invalid_quota")
        if self._directory is not None:
            try:
                import fcntl
            except ImportError:
                raise ContextError("storage_unavailable") from None

            self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self._directory.is_symlink() or self._directory.stat().st_mode & 0o077:
                raise ContextError("unsafe_storage")
            marker = self._directory / "owner.json"
            fresh_storage = not marker.exists()
            if fresh_storage:
                if any(self._directory.iterdir()):
                    raise ContextError("unowned_storage")
                self._write(marker, b'{"owner":"context-generations/v1"}')
            if self._read_private(marker) != b'{"owner":"context-generations/v1"}':
                raise ContextError("unowned_storage")
            try:
                descriptor = os.open(
                    self._directory / "owner.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
                )
            except OSError:
                raise ContextError("unsafe_storage") from None
            self._directory_lock = os.fdopen(descriptor, "a+b")
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
                self._directory_lock.close()
                raise ContextError("unsafe_storage")
            try:
                fcntl.flock(self._directory_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                receipt = self._directory / "receipt.json"
                if receipt.is_symlink():
                    raise ValueError()
                if fresh_storage:
                    self._write(receipt, canonical({"epoch": 0, "manifest": None}))
                    self._sync_directory(self._directory)
                # An initialized owner without its receipt has lost authority history.
                # Never remove orphan artifacts or reset the epoch in that state.
                state = json.loads(self._read_private(receipt))
                if (
                    type(state["epoch"]) is not int
                    or state["epoch"] < 0
                    or (state["epoch"] == 0 and state["manifest"] is not None)
                    or (state["epoch"] > 0 and not re.fullmatch(r"[0-9a-f]{64}", state["manifest"]))
                ):
                    raise ValueError()
                self._epoch = state["epoch"]
                for path in self._directory.iterdir():
                    if re.fullmatch(r"generation-[1-9][0-9]*|staging-[a-z0-9_]{8}", path.name):
                        if path.is_symlink() or not path.is_dir():
                            raise ValueError()
                        shutil.rmtree(path)
                temporary_receipt = self._directory / "receipt.tmp"
                if temporary_receipt.is_symlink():
                    raise ValueError()
                temporary_receipt.unlink(missing_ok=True)
            except Exception:
                self._directory_lock.close()
                raise ContextError("storage_unavailable") from None
        self._clock = clock
        self._monotonic = monotonic
        self._validator = Authority(None, clock=clock)
        self._lock = threading.RLock()
        self._dirty = True
        self._next_reconcile = 0
        self._observed = None
        self._active = None
        self._retired = []
        self._building = False
        self._sequence = 0

    def hint(self):
        with self._lock:
            self._dirty = True

    def tick(self):
        """Reconcile once per minute or after any number of coalesced hints."""
        with self._lock:
            self._reclaim_retired()
            now = self._monotonic()
            if not self._dirty and now < self._next_reconcile:
                return self._observed
            revision = self._observe_ref()
            policy = self._observe_policy()
            if policy != self._policy:
                self.revoke()
                self._policy = policy
            self._dirty = False
            self._next_reconcile = now + 60
            if revision != self._observed:
                self._sequence += 1
                self._observed = revision
            return revision

    def status(self):
        with self._lock:
            return {
                "observed": self._observed,
                "approved": self._approved,
                "epoch": self._epoch,
                "failure": self._failure,
                "retired": len(self._retired),
                "active": self._active.grant.revision if self._active else None,
                "pending_review": self._active is None
                or self._active.grant.revision != self._observed,
                "building": self._building,
                "queued": int(self._dirty),
            }

    def publish(self, snapshot, grant, *, approved_sha256):
        if not isinstance(grant, Grant) or approved_sha256 != grant.manifest:
            raise ContextError("denied")
        try:
            self._validator._check(grant, snapshot)
        except (AttributeError, TypeError, ValueError, OverflowError):
            raise ContextError("denied") from None
        if grant.labels != snapshot.files.keys():
            raise ContextError("scope_mismatch")
        with self._lock:
            if self._closed:
                raise ContextError("denied")
            if grant.epoch <= self._epoch:
                raise ContextError("stale_epoch")
            if self._building:
                raise ContextError("index_busy")
            self._reclaim_retired()
            if self._retired:
                raise ContextError("retirement_pending")
            if grant.revision != self._observed:
                raise ContextError("revision_conflict")
            if self._observe_policy() != self._policy:
                self.revoke()
                raise ContextError("policy_conflict")
            if (
                len(snapshot.files) > 2000
                or any(len(data) > 262144 for data in snapshot.files.values())
                or sum(map(len, snapshot.files.values())) > 8 * 1024 * 1024
            ):
                raise ContextError("quota_exceeded")
            if self._directory is not None:
                used = sum(p.stat().st_size for p in self._directory.rglob("*") if p.is_file())
                required = sum(map(len, snapshot.files.values())) + len(snapshot.manifest)
                if used + required + 4096 > self._quota_bytes:
                    raise ContextError("quota_exceeded")
            # Consume an approval before work starts, so cancellation/revocation
            # cannot replay an in-flight grant, including after a process crash.
            self._record_epoch(grant)
            self._approved = grant.revision
            self._failure = None
            self._building = True
            sequence = self._sequence
        staged = None
        try:
            files = {name: snapshot.files[name] for name in grant.labels}
            if self._directory is not None:
                staged = Path(tempfile.mkdtemp(prefix="staging-", dir=self._directory))
                for number, data in enumerate(snapshot.files.values()):
                    self._write(staged / str(number), data)
                    if digest((staged / str(number)).read_bytes()) != digest(data):
                        raise ContextError("corrupt_staging")
                self._write(staged / "manifest.json", snapshot.manifest)
                if (staged / "manifest.json").read_bytes() != snapshot.manifest:
                    raise ContextError("corrupt_staging")
                self._sync_directory(staged)

            def cancelled():
                return sequence != self._sequence

            index = LexicalIndex(files, cancelled)
            if self._field_index:
                from .fields import FieldIndex

                index.fields = FieldIndex(files, index, cancelled)
            with self._lock:
                current_ref = self._observe_ref()
                if sequence != self._sequence or current_ref != grant.revision:
                    self._dirty = True
                    raise ContextError("revision_conflict")
                if self._observe_policy() != self._policy:
                    self.revoke()
                    raise ContextError("policy_conflict")
                self._validator._check(grant, snapshot)
                if staged is not None:
                    target = self._directory / ("generation-" + str(grant.epoch))
                    os.replace(staged, target)
                    staged = target
                    self._sync_directory(self._directory)
                # Filesystem sync may block: recheck immediately before visibility.
                if self._observe_ref() != grant.revision or sequence != self._sequence:
                    self._dirty = True
                    raise ContextError("revision_conflict")
                if self._observe_policy() != self._policy:
                    self.revoke()
                    raise ContextError("policy_conflict")
                self._validator._check(grant, snapshot)
                old = self._active
                self._active = _Generation(snapshot, grant, index, self._policy, staged)
                staged = None
                self._epoch = grant.epoch
                if old is not None:
                    self._retired.append(old)
                # Publication has committed. Cleanup failure is a retryable status,
                # never an exception implying that the new generation was not visible.
                self._reclaim_retired()
        except Exception as error:
            self._failure = str(error) if isinstance(error, ContextError) else "storage_unavailable"
            if isinstance(error, OSError):
                raise ContextError("storage_unavailable") from None
            raise
        finally:
            try:
                if staged is not None:
                    shutil.rmtree(staged)
            except OSError:
                # Unreclaimed staging forbids further builds until restart cleanup.
                self._closed = True
                raise ContextError("storage_unavailable") from None
            finally:
                with self._lock:
                    self._building = False

    def _record_epoch(self, grant):
        if self._directory is not None:
            receipt = self._directory / "receipt.tmp"
            try:
                expected_receipt = canonical({"epoch": grant.epoch, "manifest": grant.manifest})
                self._write(receipt, expected_receipt)
                if receipt.read_bytes() != expected_receipt:
                    raise ContextError("corrupt_staging")
                os.replace(receipt, self._directory / "receipt.json")
                self._epoch = grant.epoch
                self._sync_directory(self._directory)
            except OSError:
                raise ContextError("storage_unavailable") from None
            finally:
                receipt.unlink(missing_ok=True)
        self._epoch = grant.epoch

    @staticmethod
    def _read_private(path):
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            raise ContextError("unsafe_storage") from None
        with os.fdopen(descriptor, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
                raise ContextError("unsafe_storage")
            data = stream.read(4097)
            if len(data) > 4096:
                raise ContextError("unsafe_storage")
            return data

    @staticmethod
    def _write(path, data):
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

    @staticmethod
    def _sync_directory(path):
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _discard(generation):
        if generation.directory is not None:
            try:
                shutil.rmtree(generation.directory)
            except FileNotFoundError:
                # A missing child can interrupt rmtree while the root still exists.
                if generation.directory.exists() or generation.directory.is_symlink():
                    raise
            generation.directory = None
        generation.snapshot = None
        generation.index = None

    def _reclaim_retired(self):
        """Retry unpinned cleanup without changing committed authority or outcomes."""
        for generation in tuple(self._retired):
            if generation.readers:
                continue
            try:
                self._discard(generation)
            except OSError:
                self._failure = "cleanup_pending"
            else:
                self._retired.remove(generation)
        if self._failure == "cleanup_pending" and not any(
            not generation.readers for generation in self._retired
        ):
            self._failure = None

    def cancel(self):
        with self._lock:
            self._sequence += 1

    def close(self):
        with self._lock:
            if (
                self._building
                or any(g.readers for g in self._retired)
                or (self._active is not None and self._active.readers)
            ):
                raise ContextError("index_busy")
            self.revoke()
            self._closed = True
            if self._directory_lock is not None:
                self._directory_lock.close()

    def bind(self, caller, destination, collection, revision):
        with self._lock:
            generation = self._active
            if self._closed or generation is None or generation.revoked:
                raise ContextError("denied")
            if self._observe_policy() != self._policy:
                self.revoke()
                raise ContextError("denied")
            grant = generation.grant
            if (caller, destination, collection, revision) != (
                grant.caller,
                grant.destination,
                grant.collection,
                grant.revision,
            ):
                raise ContextError("denied")
            self._validator._check(grant, generation.snapshot)
            generation.readers += 1
            return GenerationPermit(self, generation)

    def revoke(self):
        with self._lock:
            self._sequence += 1
            if self._active is not None:
                self._retired.append(self._active)
                self._active = None
            # Deny every generation before touching fallible storage.
            for generation in self._retired:
                generation.revoked = True
            self._reclaim_retired()


class GenerationPermit:
    """Explicit lease pinned to a single grant and immutable generation."""

    def __init__(self, owner, generation):
        self._owner = owner
        self._generation = generation
        self.grant = generation.grant
        self._closed = False

    def check(self):
        with self._owner._lock:
            if self._closed or self._generation.revoked:
                raise ContextError("denied")
            if self._owner._observe_policy() != self._generation.policy:
                if self._owner._active is self._generation:
                    self._owner.revoke()
                else:
                    self._generation.revoked = True
                raise ContextError("denied")
            self._owner._validator._check(self.grant, self._generation.snapshot)

    def evaluate(self, operation):
        return self.evaluate_indexed(lambda files, index: operation(files))

    def evaluate_indexed(self, operation):
        with self._owner._lock:
            self.check()
            files = MappingProxyType(
                {k: self._generation.snapshot.files[k] for k in self.grant.labels}
            )
            index = self._generation.index
        result = operation(files, index)
        self.check()
        return result

    def close(self):
        with self._owner._lock:
            if not self._closed:
                self._closed = True
                self._generation.readers -= 1
                self._owner._reclaim_retired()

    def __enter__(self):
        try:
            self.check()
        except Exception:
            self.close()
            raise
        return self

    def __exit__(self, *args):
        self.close()
