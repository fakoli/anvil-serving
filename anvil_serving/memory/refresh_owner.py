"""Serving-owner controls for a pinned publication recipe.

Owner consent is independent of human approval. Readers take the same lock
through admission and bind a queued job to the exact enablement receipt.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re

from . import plans
from .policy import Principal, _utc
from .receipts import Scope
from .recipes import _digest, _id
from .store import StoreError, _atomic, _decode, _read

_PROFILES = Path("/etc/anvil-serving/memory-publications")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def _profile(name, snapshot):
    from .owner_config import _private_file
    if type(name) is not str or not _NAME.fullmatch(name):
        raise StoreError("invalid publication name")
    raw = _private_file(_PROFILES / (name + ".json"))
    profile = _decode(raw)
    if (type(profile) is not dict or set(profile) != {"schema", "recipe", "decision", "expires_at"}
            or profile["schema"] != "anvil-publication/v1"
            or not _id(profile["decision"]) or type(profile["expires_at"]) is not int):
        raise StoreError("invalid publication profile")
    recipe = profile["recipe"]
    if (type(recipe) is not dict or set(recipe) != {"id", "revision", "source_bank", "target_bank", "source_ids", "fields",
                        "audience", "transformation", "transformation_digest", "policy_revision", "unattended"}
            or recipe["id"] != name or recipe["policy_revision"] != snapshot.revision
            or not all(_id(recipe[key]) for key in ("source_bank", "target_bank", "revision", "transformation"))
            or recipe["source_bank"] == recipe["target_bank"]
            or recipe["target_bank"] == "fleet-imported"
            or not {recipe["source_bank"], recipe["target_bank"]} <= {bank.bank_id for bank in snapshot.banks}
            or type(recipe["transformation_digest"]) is not str
            or not re.fullmatch("[0-9a-f]{64}", recipe["transformation_digest"])
            or type(recipe["unattended"]) is not bool):
        raise StoreError("publication scope unavailable")
    for key, limit in (("fields", 3), ("source_ids", 128), ("audience", 32)):
        values = recipe[key]
        if (type(values) is not list or not 1 <= len(values) <= limit
                or not all(_id(value) for value in values) or len(set(values)) != len(values)):
            raise StoreError("invalid publication selection")
    if not set(recipe["fields"]) <= {"title", "text", "summary"}:
        raise StoreError("invalid publication fields")
    return profile


@contextmanager
def _locked(receipts, name):
    import fcntl
    if type(name) is not str or not _NAME.fullmatch(name):
        raise StoreError("invalid publication name")
    receipts._check_ancestry()
    fd = os.open(receipts.directory, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != receipts._directory_identity:
            raise StoreError("publication custody changed")
        fcntl.flock(fd, fcntl.LOCK_EX)
        path = receipts.directory / ("publication-" + name + ".json")
        try:
            path.lstat()
        except FileNotFoundError:
            previous = None
        else:
            previous = _decode(_read(path, None, mode=0o600))
            if (type(previous) is not dict or set(previous) != {"receipt", "plan"}
                    or type(previous["plan"]) is not dict or previous["plan"].get("name") != name):
                raise StoreError("invalid publication custody")
        yield path, previous
    finally:
        os.close(fd)


def _scope(actor, plan):
    return Scope(actor.subject, "publication-control", "recipe-" + plan["name"],
                 plan["policy"], plan["previous"], _digest(plan))


def run_owner(store, actor, snapshot, now, *, recipe=None, disable=False, receipt=None, confirm=False):
    if (not isinstance(actor, Principal) or actor.kind != "management" or actor.authenticated is not True or not _utc(now)
            or type(disable) is not bool or type(confirm) is not bool):
        raise StoreError("publication authority unavailable")
    receipts = store.receipts
    if confirm:
        if recipe is not None or disable:
            raise StoreError("confirmation accepts only its receipt")
        saved = plans.load(receipts, receipt)
        if saved.get("action") != "publication-control":
            raise StoreError("invalid publication receipt")
        recipe, disable = saved["name"], saved["disable"]
    elif receipt is not None:
        raise StoreError("invalid publication preview")
    with _locked(receipts, recipe) as (path, previous):
        if store.snapshot() != snapshot:
            raise StoreError("publication policy changed")
        if confirm and receipts.show(receipt, actor=actor.subject)["status"] == "unknown":
            # Under the same exclusive lock the current file can prove the
            # exact replacement or its unchanged predecessor. Never dispatch.
            scope = _scope(actor, saved)
            receipts.require_unknown(receipt, scope)
            if previous == {"plan": saved, "receipt": receipt}:
                outcome = "applied"
            elif (previous["receipt"] if previous else "initial") == saved["previous"]:
                if previous:
                    receipts.require_applied(previous["receipt"], _scope(actor, previous["plan"]))
                outcome = "not_applied"
            else:
                raise StoreError("publication setting has diverged")
            receipts.reconcile(receipt, scope, outcome=outcome)
            return {"status": outcome, "receipt": receipt, "content_written": False}
        profile = None if disable else _profile(recipe, snapshot)
        plan = {"action": "publication-control", "name": recipe, "disable": disable,
                "policy": snapshot.revision, "profile_digest": _digest(profile),
                "previous": previous["receipt"] if previous else "initial"}
        scope = _scope(actor, plan)
        expires = int(now.timestamp()) + 300
        if profile:
            expires = min(expires, profile["expires_at"])
        if not confirm:
            receipt = receipts.create(scope, expires_at=expires)
            plans.save(receipts, receipt, plan)
            return {"status": "preview", "receipt": receipt, "recipe": recipe, "disable": disable,
                    "profile": profile, "expires_at": expires, "content_written": False}
        if saved != plan or receipts._now() >= expires:
            raise StoreError("publication approval changed")
        receipts.begin(receipt, scope)
        raw = json.dumps({"plan": plan, "receipt": receipt}, sort_keys=True).encode()
        _atomic(path, raw, None)
        if _read(path, None, mode=0o600) != raw or store.snapshot() != snapshot:
            raise StoreError("publication setting requires reconciliation")
        receipts.reconcile(receipt, scope, outcome="applied")
        return {"status": "disabled" if disable else "owner_authorized", "recipe": recipe,
                "receipt": receipt, "content_written": False,
                "requires": [] if disable else ["current_human_approval", "qualified_writer"]}


@contextmanager
def admission(store, actor, recipe, decision, receipt):
    """Hold the owner fence until synchronous, independently authorized admission."""
    if not isinstance(actor, Principal) or actor.kind != "management" or actor.authenticated is not True:
        raise StoreError("publication authority unavailable")
    name = recipe["id"]
    with _locked(store.receipts, name) as (_, current):
        if not current or current["receipt"] != receipt:
            raise StoreError("publication authorization replaced")
        plan = current["plan"]
        store.receipts.require_applied(receipt, _scope(actor, plan))
        snapshot = store.snapshot()
        profile = _profile(name, snapshot)
        if (plan["disable"] is not False or snapshot.revision != plan["policy"]
                or _digest(profile) != plan["profile_digest"] or recipe != profile["recipe"]
                or decision != profile["decision"] or store.receipts._now() >= profile["expires_at"]):
            raise StoreError("publication disabled or stale")
        yield profile["expires_at"]
