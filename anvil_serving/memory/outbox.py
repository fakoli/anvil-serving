"""Local POSIX operator review of uncertain sends. Never submit a retain."""

import hashlib
import json
import os
from pathlib import Path
import re

from ..router.memory_outbox import MemoryOutbox, private_file_identity


def _read_private(path, limit):
    """Read only the validated regular file, without following any symlink."""
    expected = private_file_identity(path.lstat())
    flags = os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        descriptor = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        if private_file_identity(os.fstat(descriptor)) != expected:
            raise ValueError("reviewed evidence changed")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            return stream.read(limit + 1)
    finally:
        os.close(descriptor)


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("ambiguous attestation")
    return dict(pairs)


def _existing(queue):
    path = Path(queue)
    if (os.name != "posix" or not path.is_absolute() or path.resolve(strict=True) != path
            or path.name != "outbox.sqlite3" or not path.parent.name.endswith(".retains")):
        raise ValueError("expected the owner outbox")
    return MemoryOutbox(path, existing_only=True)


def show_outbox(*, queue):
    with _existing(queue) as outbox, outbox.delivery_lock():
        return {"unconfirmed": outbox.uncertain_receipts(), "applied": False}


def settle_outbox(*, queue, receipt, proof, proof_sha256=None, confirm=False):
    """An operator attests a separately inspected native outcome for one intent."""
    if type(confirm) is not bool:
        raise ValueError("invalid confirmation")
    with _existing(queue) as outbox, outbox.delivery_lock():
        path = outbox.path
        rows = outbox.uncertain_receipts()
        entry = next((item for item in rows if item["receipt"] == receipt), None)
        source = Path(proof)
        if entry is None or not source.is_absolute() or source.resolve(strict=True) != source:
            raise ValueError("unknown receipt or proof")
        raw = _read_private(source, 4096)
        if len(raw) > 4096:
            raise ValueError("oversized proof")
        attestation = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        outcome = attestation["outcome"]
        evidence = attestation["native_evidence_sha256"]
        native = Path(attestation["native_evidence"])
        if (not native.is_absolute() or native.resolve(strict=True) != native
                or native in (path, source)):
            raise ValueError("expected independent native evidence")
        observed = _read_private(native, 1024 * 1024)
        if (not 0 < len(observed) <= 1024 * 1024 or hashlib.sha256(observed).hexdigest() != evidence
                or attestation != {**entry, "schema": "memory-outbox-outcome/v1", "outcome": outcome,
                            "native_evidence": str(native),
                            "native_evidence_sha256": evidence}
                or outcome not in ("saved", "no_effect") or not re.fullmatch("[a-f0-9]{64}", evidence)):
            raise ValueError("receipt does not match the reviewed outcome")
        digest = hashlib.sha256(raw).hexdigest()
        if confirm:
            if proof_sha256 != digest:
                raise ValueError("reviewed proof required")
            if outcome == "saved":
                outbox.acknowledge(receipt)
            else:
                outbox.reject_before_send(receipt)
        return {**entry, "outcome": outcome, "proof_sha256": digest,
                "native_evidence_sha256": evidence, "applied": confirm, "replayed": False}
