"""Guided governed bot enrollment using the existing protected bank owner."""
from dataclasses import asdict
from datetime import datetime
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat

from .. import memory_access
from ..router import bot_enrollment
from ..router.keys import _prepared_verifier
from .policy import Bank, BotBinding, Grant, Principal, _utc, decide
from .store import PolicyStore, StoreError, _canonical


def _protected(path, *, private=False):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise StoreError("invalid bot enrollment path")
    for parent in path.parents:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise StoreError("unsafe bot enrollment directory")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or info.st_mode & (0o077 if private else 0o022) or not 0 < info.st_size <= 1024 * 1024):
            raise StoreError("unsafe bot enrollment file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(info.st_size + 1)
        if len(raw) != info.st_size:
            raise StoreError("bot enrollment file changed")
        return hashlib.sha256(raw).hexdigest()
    finally:
        os.close(fd)


def _inputs(profile, store, actor, now):
    if (type(profile) is not dict or set(profile) != {"kind", "principal", "bank", "device_id", "program", "key_file", "operations"}
            or profile["kind"] != "bot" or not isinstance(store, PolicyStore) or not _utc(now)
            or type(profile["principal"]) is not str or not re.fullmatch(r"bot:[A-Za-z0-9_.:-]{1,120}", profile["principal"])
            or type(profile["bank"]) is not str or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", profile["bank"])
            or profile["bank"] in {"imported", "fleet-imported", "user"}
            or type(profile["operations"]) is not list or not profile["operations"]
            or any(type(op) is not str for op in profile["operations"])
            or len(set(profile["operations"])) != len(profile["operations"])
            or not set(profile["operations"]) <= memory_access.OPERATIONS):
        raise StoreError("invalid bot enrollment profile")
    try:
        address = ipaddress.ip_address(profile["device_id"])
        if str(address) != profile["device_id"] or not (address in ipaddress.ip_network("100.64.0.0/10")
                or address in ipaddress.ip_network("fd7a:115c:a1e0::/48")):
            raise ValueError
        program_digest = _protected(profile["program"])
        _protected(profile["key_file"], private=True)
        verifier = _prepared_verifier(profile["key_file"])
        initial, rule = bot_enrollment.inspect_governed(profile["bank"], verifier, store)
        store._root()
        document = store._document()
        store._actor(actor, document)
        binding = BotBinding(profile["principal"], initial[0]["key_id"], rule.login, profile["device_id"],
                             rule.capability, profile["bank"])
        identity = {"profile": profile, "route": initial[0], "verifier_sha256": hashlib.sha256(verifier).hexdigest(),
                    "binding": asdict(binding), "policy": str(store.directory),
                    "witness": str(store.witness_directory), "gid": store.gid}
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        # Keep the durable identity stable across unrelated configuration changes.
        deployment = hashlib.sha256(initial[3] + program_digest.encode()).hexdigest()
        return initial, binding, verifier, digest, deployment, document
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise StoreError("bot enrollment prerequisites unavailable") from exc


def _payload(profile, binding, prepared):
    try:
        grant = Grant(prepared["grant_id"], binding.subject, "bot", binding.home_bank,
                      datetime.fromisoformat(prepared["starts_at"]), frozenset(profile["operations"]), permanent=True)
    except (KeyError, ValueError, TypeError) as exc:
        raise StoreError("invalid bot enrollment plan") from exc
    return {"bank": Bank(binding.home_bank, binding.subject, "bot"), "binding": binding, "grant": grant}


def _already(document, payload):
    return (payload["bank"] in [Bank(**b) for b in document["banks"]]
            and payload["binding"] in [BotBinding(**b) for b in document["bots"]]
            and _canonical(payload["grant"]) in document["grants"]
            and payload["binding"].subject not in document["withdrawn"])


def prepare(profile, store, actor, now):
    initial, binding, _verifier, digest, deployment, document = _inputs(profile, store, actor, now)
    prepared = {"bank": binding.home_bank, "subject": binding.subject, "operations": sorted(profile["operations"]),
                "identity_sha256": digest, "deployment_sha256": deployment, "revision": str(document["revision"]),
                "grant_id": "bot-" + digest[:32], "starts_at": now.isoformat()}
    existing = next((g for g in document["grants"] if g["grant_id"] == prepared["grant_id"]), None)
    if existing is not None:
        prepared["starts_at"] = existing["starts_at"]
    payload = _payload(profile, binding, prepared)
    if not _already(document, payload):
        store._transition(document, "bot-publish", payload)
    ready = bot_enrollment._owner(Path(profile["program"]), initial[0], "preview")
    if _already(document, payload) and not (initial[-1] and ready):
        raise StoreError("enrolled bot missing key or bank requires reconciliation")
    if initial[-1] and not ready:
        raise StoreError("bot bank protection is unverified")
    prepared.update(bank_verified=ready, grant_present=initial[-1])
    return prepared


def activate(profile, prepared, store, actor, now, expected_revision, *, on_verified=None):
    if type(prepared) is not dict or set(prepared) != {"bank", "subject", "operations", "identity_sha256", "deployment_sha256", "revision", "grant_id", "starts_at", "bank_verified", "grant_present"}:
        raise StoreError("invalid bot enrollment plan")
    initial, binding, verifier, digest, deployment, document = _inputs(profile, store, actor, now)
    ready = bot_enrollment._owner(Path(profile["program"]), initial[0], "preview")
    if (type(prepared["bank_verified"]) is not bool or type(prepared["grant_present"]) is not bool
            or (initial[-1] and not ready) or prepared["bank_verified"] != ready
            or prepared["grant_present"] != initial[-1]):
        raise StoreError("bot enrollment protections changed")
    if (prepared["deployment_sha256"] != deployment or prepared["identity_sha256"] != digest or prepared["bank"] != binding.home_bank
            or prepared["subject"] != binding.subject or prepared["operations"] != sorted(profile["operations"])
            or prepared["grant_id"] != "bot-" + digest[:32] or str(document["revision"]) != expected_revision):
        raise StoreError("stale bot enrollment plan")
    payload = _payload(profile, binding, prepared)
    already = _already(document, payload)
    if already and not (initial[-1] and ready):
        raise StoreError("enrolled bot missing key or bank requires reconciliation")
    if not already:
        if prepared["revision"] != expected_revision:
            raise StoreError("stale bot enrollment plan")
        store._transition(document, "bot-publish", payload)
    import fcntl
    with Path(profile["key_file"]).open("rb") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if _prepared_verifier(profile["key_file"]) != verifier:
            raise StoreError("bot key changed")
        result = bot_enrollment._process(profile["bank"], Path(profile["program"]), Path(profile["key_file"]),
                                         verifier, {}, True, expected_initial=initial, expected_ready=ready,
                                         on_verified=on_verified)
        if result.get("status") != "grant_present":
            raise StoreError("bot bank or key unavailable")
        checked, binding2, _verifier, digest2, deployment2, document = _inputs(profile, store, actor, now)
        if deployment2 != deployment or digest2 != digest or binding2 != binding or not checked[-1] or str(document["revision"]) != expected_revision:
            raise StoreError("bot enrollment inputs changed")
        if not already:
            receipt, scope = store.preview(actor, "bot-publish", payload, expected_revision=expected_revision,
                                           expires_at=int(store.receipts._now()) + 300)
            store.apply(actor, "bot-publish", payload, receipt=receipt, scope=scope, now=now)
        snapshot = store.snapshot()
        principal = Principal(binding.subject, "bot", True, binding.key_id, binding.login, binding.device_id,
                              binding.capability, True)
        if not all(decide(snapshot, principal, binding.home_bank, operation, now=now)["allowed"]
                   for operation in profile["operations"]):
            raise StoreError("bot access readback failed")
