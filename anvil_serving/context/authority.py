"""In-process evaluation only. The owner and credential resolver supply these objects."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from types import MappingProxyType

from .export import Collection, ContextError, _SCOPED_ACTIVATION
from .index import LexicalIndex


@dataclass(frozen=True)
class Caller:
    principal: str
    client: str
    scoped_context_read: bool


@dataclass(frozen=True)
class Destination:
    alias: str
    route_revision: str
    endpoint: str
    model_revision: str
    template: str
    tokenizer: str


@dataclass(frozen=True, repr=False)
class Grant:
    caller: Caller
    destination: Destination
    collection: str
    revision: str
    manifest: str
    epoch: int
    labels: frozenset[str]
    expires: float


class Authority:
    """One active read grant per study client. Revocation invalidates every open handle."""

    def __init__(self, owner: Collection, *, clock=time.time, field_index=False):
        self._field_index = field_index
        self._owner = owner
        self._clock = clock
        self._lock = threading.RLock()
        self._permit = None
        self._index = None
        self._building = None
        self._builds = 0
        self._reuses = 0
        self._sequence = 0

    @property
    def index_stats(self):
        with self._lock:
            return {"builds": self._builds, "reuses": self._reuses}

    def activate(self, snapshot, grant: Grant, *, approved_sha256: str):
        """Activate only after checking every owner-approved binding against the view."""
        if not isinstance(grant, Grant) or approved_sha256 != grant.manifest:
            raise ContextError("denied")
        try:
            self._check(grant, snapshot)
        except (AttributeError, TypeError, ValueError, OverflowError):
            raise ContextError("denied") from None
        # Share activation ownership across all authorities for this collection.
        # Revocation does not take this lock and remains nonblocking during builds.
        with self._owner._activation_lock:
            with self._lock:
                sequence = self._sequence
            self._owner.activate(
                snapshot, approved_sha256=approved_sha256, _authorization=_SCOPED_ACTIVATION
            )
            try:
                self.replace(grant, _expected=(sequence, snapshot))
            except Exception:
                self._owner.deactivate(expected=snapshot)
                raise

    def replace(self, grant: Grant | None, *, _expected=None):
        if grant is None:
            return self._replace(grant, _expected=_expected)
        with self._owner._activation_lock:
            return self._replace(grant, _expected=_expected)

    def _replace(self, grant: Grant | None, *, _expected=None):
        with self._lock:
            if _expected is not None:
                sequence, expected_snapshot = _expected
                if sequence != self._sequence:
                    raise ContextError("denied")
                with self._owner.read() as current:
                    if current is not expected_snapshot:
                        raise ContextError("denied")
            self._sequence += 1
            old_permit, old_index = self._permit, self._index
            self._permit = self._index = None
            if grant is not None and old_permit is not None and grant == old_permit.grant:
                with self._owner.read() as snapshot:
                    self._check(grant, snapshot)
                    self._index = old_index
                    self._permit = Permit(self, grant)
                    self._reuses += 1
                    return
            if self._building is not None:
                self._building.set()
                if grant is not None:
                    raise ContextError("index_busy")
            if grant is None:
                return
            cancelled = self._building = threading.Event()

        # Stage at most one index. Revocation never waits on tokenization.
        try:
            with self._owner.read() as snapshot:
                self._check(grant, snapshot)
                files = {label: snapshot.files[label] for label in grant.labels}
                index = LexicalIndex(files, cancelled.is_set)
                if self._field_index:
                    from .fields import FieldIndex

                    index.fields = FieldIndex(files, index, cancelled.is_set)
                with self._lock, self._owner.read() as current:
                    if cancelled.is_set() or current is not snapshot:
                        raise ContextError("denied")
                    self._check(grant, current)
                    self._index = index
                    self._builds += 1
                    self._permit = Permit(self, grant)
        finally:
            with self._lock:
                self._building = None

    def _check(self, grant, snapshot):
        now = self._clock()
        if not (
            grant.caller.scoped_context_read is True
            and grant.caller.principal
            and grant.caller.client
            and all(isinstance(v, str) and v for v in vars(grant.destination).values())
            and math.isfinite(now)
            and type(grant.expires) in (int, float)
            and grant.expires <= 253402300799
            and 0 < now < grant.expires
            and snapshot.destination == grant.destination.endpoint
            and snapshot.collection == grant.collection
            and snapshot.revision == grant.revision
            and type(grant.epoch) is int
            and snapshot.epoch == grant.epoch
            and snapshot.sha256 == grant.manifest
            and isinstance(grant.labels, frozenset)
            and grant.labels
            and grant.labels <= snapshot.files.keys()
        ):
            raise ContextError("denied")

    def bind(self, caller: Caller, destination: Destination, collection: str) -> Permit:
        with self._lock:
            permit = self._permit
            if (
                permit is None
                or caller != permit.grant.caller
                or caller.scoped_context_read is not True
                or destination != permit.grant.destination
                or collection != permit.grant.collection
            ):
                raise ContextError("denied")
            permit.check()
            return permit


@dataclass(frozen=True, eq=False, repr=False)
class Permit:
    _authority: Authority
    grant: Grant

    def check(self):
        authority = self._authority
        with authority._lock, authority._owner.read() as snapshot:
            if authority._permit is not self:
                raise ContextError("denied")
            authority._check(self.grant, snapshot)

    def evaluate(self, operation):
        """Run trusted owner code against the allowed subset. Discard stale results."""
        with self._authority._owner.read() as snapshot:
            self.check()
            if snapshot.sha256 != self.grant.manifest:
                raise ContextError("denied")
            result = operation(MappingProxyType({k: snapshot.files[k] for k in self.grant.labels}))
            self.check()
            return result

    def evaluate_indexed(self, operation):
        """Keep postings scoped to the same checked read as the excerpt bytes."""

        def select(files):
            with self._authority._lock:
                if self._authority._permit is not self:
                    raise ContextError("denied")
                index = self._authority._index
            return operation(files, index)

        return self.evaluate(select)
