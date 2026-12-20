"""Bounded generations for one owner-managed view.

A durable owner exclusively holds its directory. Restart discards source artifacts
and requires fresh approval above the persisted epoch; disk data never grants access.
Durable storage requires POSIX locking, no-follow opens and directory fsync.
Unsupported platforms receive a typed denial before any filesystem access.
The caller schedules tick() at least once a minute and supplies current source policy.
Use a monotonic policy version to detect changes that occur between observations;
a pull observer cannot detect an unseen change and restoration of the same value.
"""

from __future__ import annotations

import json
import math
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


@dataclass(frozen=True)
class Approval:
    """Trusted owner-issued, process-local approval; never deserialize from a caller."""

    grant: Grant
    policy: object
    fence: object


@dataclass(eq=False)
class _Generation:
    snapshot: object
    grant: Grant
    index: LexicalIndex
    policy: object = None
    directory: Path | None = None
    readers: int = 0
    operations: int = 0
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
        self._policy = self._read_policy()
        self._fence = object()
        self._observation_failed = False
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

            try:
                self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                if self._directory.is_symlink() or self._directory.stat().st_mode & 0o077:
                    raise ContextError("unsafe_storage")
            except OSError:
                raise ContextError("storage_unavailable") from None
            try:
                descriptor = os.open(
                    self._directory / "owner.lock",
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                    0o600,
                )
            except OSError:
                raise ContextError("unsafe_storage") from None
            try:
                metadata = os.fstat(descriptor)
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
                    raise ContextError("unsafe_storage")
                self._directory_lock = os.fdopen(descriptor, "a+b")
            except (OSError, ContextError):
                os.close(descriptor)
                raise ContextError("unsafe_storage") from None
            try:
                fcntl.flock(self._directory_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # Initialization decisions and writes are serialized with every owner.
                marker = self._directory / "owner.json"
                fresh_storage = not marker.exists() and not marker.is_symlink()
                if fresh_storage:
                    if any(path.name != "owner.lock" for path in self._directory.iterdir()):
                        raise ContextError("unowned_storage")
                    self._write(marker, b'{"owner":"context-generations/v1"}')
                if self._read_private(marker) != b'{"owner":"context-generations/v1"}':
                    raise ContextError("unowned_storage")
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
                    or not 0 <= state["epoch"] <= 2**63 - 1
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
            except Exception as error:
                self._directory_lock.close()
                if isinstance(error, ContextError) and str(error) == "unowned_storage":
                    raise
                raise ContextError("storage_unavailable") from None
        self._clock = clock
        self._wall_clock_high_water = 0
        self._monotonic = monotonic
        self._validator = Authority(None, clock=self._read_clock)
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
            now = self._read_clock(self._monotonic, allow_zero=True)
            if not self._dirty and now < self._next_reconcile:
                return self._observed
            self._current_policy()
            revision = self._read_ref()
            if self._failure == "observation_failed":
                self._failure = None
            self._dirty = False
            self._next_reconcile = now + 60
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

    def _read_policy(self):
        try:
            policy = self._observe_policy()
            if policy is not None and type(policy) not in (str, int):
                raise ValueError()
            return policy
        except Exception:
            raise ContextError("observation_failed") from None

    def _current_policy(self):
        """Reconcile observed authority at every boundary, including ABA changes."""
        try:
            policy = self._read_policy()
        except ContextError:
            self.revoke()
            self._failure = "observation_failed"
            self._observation_failed = True
            raise
        if policy != self._policy:
            self.revoke()
            self._policy = policy
        return policy

    def _read_ref(self):
        try:
            revision = self._observe_ref()
            if not isinstance(revision, str) or not re.fullmatch(
                r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision
            ):
                raise ValueError()
            if revision != self._observed:
                self._sequence += 1
                self._observed = revision
            self._observation_failed = False
            return revision
        except Exception:
            self._observed = None
            self._observation_failed = True
            self._failure = "observation_failed"
            self._dirty = True
            self._sequence += 1
            raise ContextError("observation_failed") from None

    def approve(self, snapshot, grant, *, approved_sha256, expected_policy):
        """Explicit trusted approval event, bound to current policy and owner lifetime.

        Invoke only after owner review, never automatically to refresh a stale token.
        Restart and revoke destroy every issued token, including unused higher epochs.
        """
        if not isinstance(grant, Grant):
            raise ContextError("denied")
        try:
            self._validator._check(grant, snapshot)
        except (AttributeError, TypeError, ValueError, OverflowError):
            raise ContextError("denied") from None
        with self._lock:
            current_policy = self._current_policy()
            if (
                self._closed
                or expected_policy != current_policy
                or approved_sha256 != grant.manifest
                or type(grant.epoch) is not int
                or not 0 < grant.epoch <= 2**63 - 1
            ):
                raise ContextError("denied")
            self._validator._check(grant, snapshot)
            return Approval(grant, expected_policy, self._fence)

    def _check_approval(self, approval, grant):
        current_policy = self._current_policy()
        if isinstance(approval, Approval) and approval.policy != current_policy:
            raise ContextError("policy_conflict")
        if (
            not isinstance(approval, Approval)
            or approval.grant != grant
            or approval.fence is not self._fence
        ):
            raise ContextError("approval_stale")

    def _validate_publication(self, approval, grant, snapshot, sequence=None):
        """Match ref observations around policy validation at each boundary.

        Callbacks report current owner-controlled state. Matching ref samples bracket
        the policy sample; this is not atomicity across independent external systems.
        Release checks still revalidate authority before disclosing any results.
        The owner clock must be trusted and side-effect-free.
        """
        try:
            self._check_approval(approval, grant)
            if self._read_ref() != grant.revision or (
                sequence is not None and sequence != self._sequence
            ):
                self._dirty = True
                raise ContextError("revision_conflict")
            self._validator._check(grant, snapshot)
            # Ref resolution may block; close policy changes observed during that I/O.
            self._check_approval(approval, grant)
            # Policy resolution can also block or observe a concurrent ref change.
            if self._read_ref() != grant.revision or (
                sequence is not None and sequence != self._sequence
            ):
                self._dirty = True
                raise ContextError("revision_conflict")
            # A policy/ref observer can be slow; bound expiry at the final boundary.
            self._validator._check(grant, snapshot)
        except ContextError as error:
            self._failure = str(error)
            raise

    def _storage_bytes(self):
        """Count regular files using directory-relative no-follow traversal."""
        total = 0

        def fail(error):
            raise error

        try:
            root_descriptor = os.open(self._directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                for _, directories, files, descriptor in os.fwalk(
                    ".", dir_fd=root_descriptor, follow_symlinks=False, onerror=fail
                ):
                    for name in directories + files:
                        metadata = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                        if stat.S_ISREG(metadata.st_mode):
                            total += metadata.st_size
            finally:
                os.close(root_descriptor)
            return total
        except OSError:
            self._failure = "storage_unavailable"
            raise ContextError("storage_unavailable") from None

    def publish(self, snapshot, grant, *, approved_sha256, approval=None, cancelled=lambda: False):
        """Keep request cancellation separate from authoritative observations."""

        def check_request():
            if cancelled():
                raise ContextError("cancelled")

        def validate(sequence=None):
            self._validate_publication(approval, grant, snapshot, sequence)
            check_request()

        if (
            not isinstance(grant, Grant)
            or approved_sha256 != grant.manifest
            or type(grant.epoch) is not int
            or not 0 < grant.epoch <= 2**63 - 1
        ):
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
            self._check_approval(approval, grant)
            check_request()
            if grant.epoch <= self._epoch:
                raise ContextError("stale_epoch")
            if self._building:
                raise ContextError("index_busy")
            self._reclaim_retired()
            if self._retired:
                raise ContextError("retirement_pending")
            if grant.revision != self._observed:
                raise ContextError("revision_conflict")
            if (
                len(snapshot.files) > 2000
                or any(len(data) > 262144 for data in snapshot.files.values())
                or sum(map(len, snapshot.files.values())) > 8 * 1024 * 1024
            ):
                raise ContextError("quota_exceeded")
            if self._directory is not None:
                used = self._storage_bytes()
                required = sum(map(len, snapshot.files.values())) + len(snapshot.manifest)
                if used + required + 4096 > self._quota_bytes:
                    raise ContextError("quota_exceeded")
            # Consume an approval before work starts, so cancellation/revocation
            # cannot replay an in-flight grant, including after a process crash.
            validate()
            try:
                self._record_epoch(grant)
            except (OSError, ContextError):
                self._failure = "storage_unavailable"
                raise ContextError("storage_unavailable") from None
            validate()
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
                    check_request()
                    self._write(staged / str(number), data)
                    if digest((staged / str(number)).read_bytes()) != digest(data):
                        raise ContextError("corrupt_staging")
                self._write(staged / "manifest.json", snapshot.manifest)
                if (staged / "manifest.json").read_bytes() != snapshot.manifest:
                    raise ContextError("corrupt_staging")
                self._sync_directory(staged)

            def build_cancelled():
                check_request()
                return sequence != self._sequence

            index = LexicalIndex(files, build_cancelled)
            if self._field_index:
                from .fields import FieldIndex

                index.fields = FieldIndex(files, index, build_cancelled)
            with self._lock:
                validate(sequence)
                if staged is not None:
                    target = self._directory / ("generation-" + str(grant.epoch))
                    os.replace(staged, target)
                    staged = target
                    self._sync_directory(self._directory)
                # Filesystem sync may block: recheck immediately before visibility.
                validate(sequence)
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
            with self._lock:
                self._failure = (
                    str(error) if isinstance(error, ContextError) else "storage_unavailable"
                )
            if isinstance(error, OSError):
                raise ContextError("storage_unavailable") from None
            raise
        finally:
            try:
                if staged is not None:
                    shutil.rmtree(staged)
            except OSError:
                # Unreclaimed staging forbids further builds until restart cleanup.
                with self._lock:
                    self._closed = True
                    self._failure = "storage_unavailable"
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
                if self._read_private(receipt) != expected_receipt:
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
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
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
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
                raise ContextError("unsafe_storage")
            stream.truncate(0)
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

    @staticmethod
    def _clock_value(callback, *, allow_zero=False):
        try:
            value = callback()
            if (
                type(value) not in (int, float)
                or not (0 <= value <= 253402300799 if allow_zero else 0 < value <= 253402300799)
                or not math.isfinite(value)
            ):
                raise ValueError()
            return value
        except Exception:
            raise ContextError("invalid_clock") from None

    def _read_clock(self, callback=None, *, allow_zero=False):
        """Latch valid wall time for this owner lifetime; never latch scheduler time.

        Clock correction cannot revive an expired grant or approval. A new owner
        starts a new high-water mark and already requires fresh explicit approval.
        Invalid samples revoke authority without advancing the high-water mark.
        """
        with self._lock:
            try:
                value = self._clock_value(
                    self._clock if callback is None else callback, allow_zero=allow_zero
                )
                if callback is None:
                    self._wall_clock_high_water = max(self._wall_clock_high_water, value)
                    return self._wall_clock_high_water
                return value
            except ContextError:
                self._invalidate_authority()
                self._failure = "invalid_clock"
                raise

    def _reclaim_retired(self):
        """Retry unpinned cleanup without changing committed authority or outcomes."""
        try:
            now = self._read_clock()
        except ContextError:
            now = float("nan")
        generations = tuple(self._retired) + ((self._active,) if self._active is not None else ())
        for generation in generations:
            if not math.isfinite(now) or now >= generation.grant.expires:
                generation.revoked = True
                if generation is self._active:
                    self._active = None
                    self._retired.append(generation)
        for generation in tuple(self._retired):
            if generation.operations or (generation.readers and not generation.revoked):
                continue
            try:
                self._discard(generation)
            except OSError:
                self._failure = "cleanup_pending"
            else:
                self._retired.remove(generation)
        if self._failure == "cleanup_pending" and not any(
            not generation.operations and (generation.revoked or not generation.readers)
            for generation in self._retired
        ):
            self._failure = None

    def cancel(self):
        with self._lock:
            self._sequence += 1

    def close(self):
        with self._lock:
            self._reclaim_retired()
            if (
                self._building
                or any(g.operations or (g.readers and not g.revoked) for g in self._retired)
                or (self._active is not None and (self._active.readers or self._active.operations))
            ):
                raise ContextError("index_busy")
            self.revoke()
            self._closed = True
            if self._directory_lock is not None:
                self._directory_lock.close()

    def bind(self, caller, destination, collection, revision):
        with self._lock:
            self._current_policy()
            self._reclaim_retired()
            generation = self._active
            if self._closed or generation is None or generation.revoked:
                raise ContextError("denied")
            if self._observation_failed or revision != self._observed:
                raise ContextError("revision_conflict")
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

    def _invalidate_authority(self):
        """Caller holds the lock. No callbacks or cleanup may run in this step."""
        self._sequence += 1
        self._fence = object()
        if self._active is not None:
            self._retired.append(self._active)
            self._active = None
        for generation in self._retired:
            generation.revoked = True

    def revoke(self):
        with self._lock:
            self._invalidate_authority()
            self._reclaim_retired()


class GenerationPermit:
    """Explicit lease pinned to a single grant and immutable generation."""

    def __init__(self, owner, generation):
        self._owner = owner
        self._generation = generation
        self._closed = False

    @property
    def grant(self):
        return self._generation.grant

    def check(self):
        with self._owner._lock:
            if self._closed or self._generation.revoked:
                raise ContextError("denied")
            self._owner._validator._check(self.grant, self._generation.snapshot)
            policy = self._owner._current_policy()
            if self._generation.revoked or policy != self._generation.policy:
                raise ContextError("denied")
            # The trusted clock has no authority-changing side effects. This last
            # read catches expiry while the policy observer was blocked.
            self._owner._validator._check(self.grant, self._generation.snapshot)

    def evaluate(self, operation):
        return self.evaluate_indexed(lambda files, index: operation(files))

    def evaluate_indexed(self, operation):
        """Run trusted retrieval code; the shared index must not be mutated."""
        with self._owner._lock:
            self.check()
            files = MappingProxyType(
                {k: self._generation.snapshot.files[k] for k in self.grant.labels}
            )
            index = self._generation.index
            self._generation.operations += 1
        try:
            result = operation(files, index)
        except BaseException:
            with self._owner._lock:
                self._generation.operations -= 1
                self._owner._reclaim_retired()
            raise
        with self._owner._lock:
            self._generation.operations -= 1
            self._owner._reclaim_retired()
            # Cleanup can observe expiry, clock faults or policy changes. Nothing
            # that affects authority may run after this final successful check.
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
