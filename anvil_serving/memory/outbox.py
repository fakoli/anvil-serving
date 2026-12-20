"""Local POSIX operator review of uncertain sends. Never submit a retain."""

import hashlib
import json
import os
from pathlib import Path
import re

from ..router.memory_outbox import MemoryOutbox, _private_regular_file


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("ambiguous attestation")
    return dict(pairs)


def inspect_or_settle(command, *, queue, receipt=None, proof=None, proof_sha256=None, confirm=False):
    """An operator attests a separately inspected native outcome for one intent."""
    path = Path(queue)
    if (os.name != "posix" or not path.is_absolute() or path.resolve(strict=True) != path
            or path.name != "outbox.sqlite3" or not path.parent.name.endswith(".retains")):
        raise ValueError("expected the owner outbox")
    with MemoryOutbox(path, existing_only=True) as outbox, outbox.delivery_lock():
        rows = outbox.uncertain_receipts()
        if command == "outbox show":
            return {"unconfirmed": rows, "applied": False}
        if command != "outbox settle" or type(confirm) is not bool:
            raise ValueError("unsupported operation")
        entry = next((item for item in rows if item["receipt"] == receipt), None)
        source = Path(proof)
        if entry is None or not source.is_absolute() or source.resolve(strict=True) != source:
            raise ValueError("unknown receipt or proof")
        _private_regular_file(source)
        with source.open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            raise ValueError("oversized proof")
        attestation = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        outcome = attestation["outcome"]
        evidence = attestation["native_evidence_sha256"]
        native = Path(attestation["native_evidence"])
        if (not native.is_absolute() or native.resolve(strict=True) != native
                or native in (path, source)):
            raise ValueError("expected independent native evidence")
        _private_regular_file(native)
        with native.open("rb") as stream:
            observed = stream.read(1024 * 1024 + 1)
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
