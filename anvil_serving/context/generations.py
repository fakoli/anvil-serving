"""Experimental, in-memory generation lifecycle for a single reviewed view.

The caller owns observation scheduling and grant persistence. This initial slice does
not provide restart recovery or durable publication and must not be used for serving.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from types import MappingProxyType

from .authority import Authority, Grant
from .export import ContextError
from .index import LexicalIndex


@dataclass(eq=False)
class _Generation:
    snapshot: object
    grant: Grant
    index: LexicalIndex
    readers: int = 0
    revoked: bool = False


class Generations:
    """Coalesce hints and publish complete immutable indexes for one view."""

    def __init__(self, observe_ref, *, clock=time.time, monotonic=time.monotonic):
        self._observe_ref = observe_ref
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
            now = self._monotonic()
            if not self._dirty and now < self._next_reconcile:
                return self._observed
            revision = self._observe_ref()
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
        with self._lock:
            if self._building:
                raise ContextError("index_busy")
            if self._retired:
                raise ContextError("retirement_pending")
            if grant.revision != self._observed:
                raise ContextError("revision_conflict")
            self._building = True
            sequence = self._sequence
        try:
            files = {name: snapshot.files[name] for name in grant.labels}
            index = LexicalIndex(files, lambda: sequence != self._sequence)
            with self._lock:
                current_ref = self._observe_ref()
                if sequence != self._sequence or current_ref != grant.revision:
                    self._dirty = True
                    raise ContextError("revision_conflict")
                self._validator._check(grant, snapshot)
                old = self._active
                self._active = _Generation(snapshot, grant, index)
                if old is not None and old.readers:
                    self._retired.append(old)
        finally:
            with self._lock:
                self._building = False

    def bind(self, caller, destination, collection, revision):
        with self._lock:
            generation = self._active
            if generation is None:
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
                self._active.revoked = True
                if self._active.readers:
                    self._retired.append(self._active)
                self._active = None
            for generation in self._retired:
                generation.revoked = True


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
            self._owner._validator._check(self.grant, self._generation.snapshot)

    def evaluate(self, operation):
        return self.evaluate_indexed(lambda files, index: operation(files))

    def evaluate_indexed(self, operation):
        self.check()
        files = MappingProxyType({k: self._generation.snapshot.files[k] for k in self.grant.labels})
        result = operation(files, self._generation.index)
        self.check()
        return result

    def close(self):
        with self._owner._lock:
            if not self._closed:
                self._closed = True
                self._generation.readers -= 1
                if self._generation in self._owner._retired and not self._generation.readers:
                    self._owner._retired.remove(self._generation)

    def __enter__(self):
        self.check()
        return self

    def __exit__(self, *args):
        self.close()
