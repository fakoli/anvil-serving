"""Trusted, in-process session views for the synthetic context lab."""

import re
import secrets
import threading
from contextlib import contextmanager
from dataclasses import replace
from types import MappingProxyType

from .authority import Grant
from .client import check_controls
from .export import ContextError, canonical, digest
from .fields import FieldIndex
from .index import LexicalIndex


def _validate_binding(owner, grant, peer_uid, peer_pid):
    if (
        not isinstance(grant, Grant)
        or grant != owner.grant
        or grant.caller.scoped_context_read is not True
        or type(grant.epoch) is not int
        or not isinstance(grant.labels, frozenset)
        or grant.destination.endpoint != "context-local"
        or type(peer_uid) is not int
        or peer_uid < 0
        or type(peer_pid) is not int
        or peer_pid <= 0
    ):
        raise ContextError("denied")


class SyntheticOverlay:
    """One owner attestation for one session. Never constructed from client input."""

    def __init__(self, owner, *, worktree, peer_uid, peer_pid):
        _validate_binding(owner, owner.grant, peer_uid, peer_pid)
        if type(worktree) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", worktree):
            raise ContextError("denied")
        self._generations = owner.generations
        self._grant = owner.grant
        self._scope = (worktree, peer_uid, peer_pid)
        self._session_id = secrets.token_hex(16)
        self._lock = threading.Lock()
        self._revision = None
        self._changes = None

    def __copy__(self):
        raise ContextError("denied")

    def approve_synthetic(self, changes):
        """Attest to reviewed synthetic bytes only. None deletes an allowed label."""
        with self._lock:
            if self._revision is not None:
                raise ContextError("edit_conflict")
            grant = self._grant
            with self._generations.bind(
                grant.caller, grant.destination, grant.collection, grant.revision
            ) as permit:
                if grant != permit.grant:
                    raise ContextError("denied")
                changes, self._revision = permit.evaluate(
                    lambda files: self._review(files, changes)
                )
            self._changes = changes
            return self._revision

    def _review(self, files, changes):
        if type(changes) is not dict:
            raise ContextError("denied")
        changes = changes.copy()
        if not 0 < len(changes) <= len(files):
            raise ContextError("denied")
        pins = {}
        size = sum(len(data) for label, data in files.items() if label not in changes)
        for label, data in changes.items():
            if type(label) is not str or label not in files:
                raise ContextError("denied")
            if data is None:
                pins[label] = None
                continue
            if type(data) is not bytes:
                raise ContextError("invalid_text")
            size += len(data)
            if len(data) > 262144 or size > 8 * 1024 * 1024:
                raise ContextError("quota_exceeded")
            if b"\0" in data or re.search(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----", data):
                raise ContextError("excluded_source")
            try:
                check_controls(data.decode("utf-8"))
            except UnicodeDecodeError:
                raise ContextError("invalid_text") from None
            pins[label] = digest(data)
        revision = digest(canonical([self._session_id, self._scope, self._grant.manifest, pins]))
        return changes, revision

    def _consume(self, generations, grant, worktree, peer_uid, peer_pid):
        with self._lock:
            if (
                self._changes is None
                or self._generations is not generations
                or self._grant != grant
                or type(worktree) is not str
                or self._scope != (worktree, peer_uid, peer_pid)
            ):
                raise ContextError("denied")
            changes, self._changes = self._changes, None
            return self._session_id, self._revision, changes


def _private_index(base, changes, check):
    # Filter before building any postings, path statistics, references or candidate IDs.
    files = dict(base)
    for label, data in changes.items():
        if data is None:
            del files[label]
        else:
            files[label] = data

    def cancelled():
        check()  # Propagate revocation or expiry during a build.
        return False

    index = LexicalIndex(files, cancelled)
    index.fields = FieldIndex(files, index, cancelled)
    return MappingProxyType(files), index


class _SessionView:
    """Use the exact generation lease for all checks, including release after a wait."""

    def __init__(self, permit, binding):
        self._base = permit
        self.grant = permit.grant
        self._private = None
        self._edited = frozenset()
        if binding is None:
            self.session_id = secrets.token_hex(16)
            self.coverage = "committed-only"
            self.edit_revision = None
        else:
            self.session_id, self.edit_revision, changes = binding
            self.coverage = "synthetic-overlay"
            self._edited = frozenset(changes)
            self._private = permit.evaluate(
                lambda files: _private_index(files, changes, permit.check)
            )
            # Separate provider/handle identity. Never use this derived manifest
            # as authority to open a generation or publish a shared snapshot.
            self.grant = replace(
                permit.grant, manifest=self.edit_revision, labels=frozenset(self._private[0])
            )

    def origin(self, label):
        self.check()
        if type(label) is not str or label not in self.grant.labels:
            raise ContextError("denied")
        return "synthetic-overlay" if label in self._edited else "committed"

    def check(self):
        self._base.check()

    def evaluate(self, operation):
        return self.evaluate_indexed(lambda files, index: operation(files))

    def evaluate_indexed(self, operation):
        private = self._private
        if private is None:
            return self._base.evaluate_indexed(operation)
        return self._base.evaluate(lambda _: operation(*private))

    def close(self):
        self._base.close()
        self._private = None


@contextmanager
def session_view(owner, grant, *, peer_uid, peer_pid, overlay=None, worktree=None):
    """Pin one trusted peer to an immutable view for a single tool history."""
    _validate_binding(owner, grant, peer_uid, peer_pid)
    if overlay is None:
        if worktree is not None:
            raise ContextError("denied")
    elif type(overlay) is not SyntheticOverlay:
        raise ContextError("denied")
    generations = owner.generations
    with generations.bind(
        grant.caller, grant.destination, grant.collection, grant.revision
    ) as base:
        if grant != base.grant:
            raise ContextError("denied")
        binding = None
        if overlay is not None:
            binding = overlay._consume(generations, grant, worktree, peer_uid, peer_pid)
        view = _SessionView(base, binding)
        del binding
        try:
            yield view
        finally:
            view.close()
