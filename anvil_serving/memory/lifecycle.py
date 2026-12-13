"""Connect's root-only personal-memory lifecycle over the common policy writer.

The caller verifies the Connect identity, native fence, owned bank and the
operator-confirmed enrollment before invoking these functions. Uncertain
receipt or policy outcomes are never retried automatically.
"""
from datetime import datetime, timezone
import re
import secrets
import time

from .identity import human_subject
from .policy import Principal
from .receipts import ReceiptStore
from .store import PolicyStore, StoreError


def _store(memory):
    if type(memory) is not dict or type(memory.get("policy")) is not dict:
        raise StoreError("memory policy is not configured")
    config = memory["policy"]
    if (set(config) != {"directory", "witness_directory", "receipt_directory", "owner"}
            or type(memory.get("reader_gid")) is not int):
        raise StoreError("invalid memory policy configuration")
    receipts = ReceiptStore(config["receipt_directory"])
    store = PolicyStore(config["directory"], config["witness_directory"],
                        reader_gid=memory["reader_gid"], receipts=receipts)
    return store, Principal(config["owner"], "management", True)


def _execute(store, actor, action, payload, expected_revision):
    store._root()
    snapshot = store.snapshot()
    if snapshot.revision != expected_revision:
        raise StoreError("stale policy revision")
    now = datetime.now(timezone.utc)
    receipt, scope = store.preview(actor, action, payload, expected_revision=snapshot.revision,
                                   expires_at=int(time.time()) + 300)
    return store.apply(actor, action, payload, receipt=receipt, scope=scope, now=now)


def current_revision(memory):
    """Read a verified revision before checking the external identity authority."""
    store, _ = _store(memory)
    store._root()
    return store.snapshot().revision


def personal_reenrollment_required(memory, principal, fence, *, expected_revision):
    """Inspect a verified binding at the revision preceding native identity verification."""
    subject = human_subject(principal, fence)
    store, actor = _store(memory)
    store._root()
    document = store._document()
    store._actor(actor, document)
    if str(document["revision"]) != expected_revision:
        raise StoreError("stale policy revision")
    binding = next((item for item in document.get("humans", []) if item["principal"] == principal), None)
    if binding is None:
        return False
    if (binding["subject"], binding["fence"]) != (subject, fence):
        raise StoreError("personal identity changed")
    return subject in document["withdrawn"]


def publish_personal(memory, principal, fence, bank, operations, *, expected_revision, reenroll=False):
    """Publish the verified personal bank, without restoring borrowed access."""
    subject = human_subject(principal, fence)
    if type(operations) not in (list, tuple, set, frozenset):
        raise StoreError("invalid personal operations")
    values = list(operations)
    if any(type(value) is not str for value in values):
        raise StoreError("invalid personal operations")
    store, actor = _store(memory)
    payload = {"principal": principal, "fence": fence, "bank": bank, "operations": sorted(values),
               "grant_id": "personal-" + secrets.token_hex(16), "starts_at": datetime.now(timezone.utc).isoformat(),
               "reenroll": reenroll}
    receipt = _execute(store, actor, "personal-publish", payload, expected_revision)
    doc = store._document()
    if str(doc["revision"]) != receipt["revision"]:
        raise StoreError("personal access changed during readback")
    binding = next((item for item in doc["humans"] if item["principal"] == principal), None)
    if binding is None or (binding["subject"], binding["bank"]) != (subject, bank):
        raise StoreError("personal binding readback differs")
    grant = next(item for item in doc["grants"] if item["grant_id"] == binding["home_grant"])
    if grant["revoked"] or subject in doc["withdrawn"]:
        raise StoreError("personal grant is unavailable")
    return {"applied": True, "subject": subject, "bank": bank, "operations": list(grant["operations"]),
            "revision": receipt["revision"]}


def withdraw_personal(memory, principal, *, expected_revision, allow_unenrolled=False):
    """Suspend a bound principal, or accept verified absence when explicitly requested."""
    if type(principal) is not str or not re.fullmatch(r"human:[0-9a-f]{64}", principal):
        raise StoreError("invalid Connect principal")
    if type(allow_unenrolled) is not bool:
        raise StoreError("invalid unenrolled policy")
    store, actor = _store(memory)
    receipt = _execute(store, actor, "personal-withdraw", {"principal": principal, "allow_unenrolled": allow_unenrolled}, expected_revision)
    doc = store._document()
    if str(doc["revision"]) != receipt["revision"]:
        raise StoreError("personal access changed during readback")
    binding = next((item for item in doc["humans"] if item["principal"] == principal), None)
    if binding is None:
        if not allow_unenrolled:
            raise StoreError("personal identity binding unavailable")
        return {"applied": True, "subject": None, "bank": None, "operations": [], "revision": receipt["revision"]}
    if binding["subject"] not in doc["withdrawn"]:
        raise StoreError("personal withdrawal did not persist")
    return {"applied": True, "subject": binding["subject"], "bank": binding["bank"], "operations": [],
            "revision": receipt["revision"]}
