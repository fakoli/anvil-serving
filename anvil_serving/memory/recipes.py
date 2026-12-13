"""Read-only previews of approved, audience-bound publication recipes.

The authority is a trusted server-side adapter. Its callbacks authenticate the
session and read protected recipe, source, publication and destination state;
none accepts an authority assertion or backend address from the caller.
"""
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import re

from .policy import Principal, _utc, decide

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_MAX_ITEMS = 128
_MAX_TEXT = 16384
_FIELDS = frozenset({"text", "title", "summary"})


class RecipeError(ValueError):
    """Safe refusal without source content or inaccessible identifiers."""


def _id(value):
    return type(value) is str and _ID.fullmatch(value) is not None


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def publication_scope(recipe, source_id):
    """Bind a copy to the entire approved recipe, including both banks and revision."""
    return _digest({"recipe": recipe, "source_id": source_id})


def _ids(values, limit):
    return (type(values) is list and len(values) <= limit and len(values) == len(set(values))
            and all(_id(value) for value in values))


def preview(recipe_id, session, authority):
    """Return a bounded review preview; this function never writes or approves.

    Recipes and prior records are returned by trusted, protected adapter reads.
    The adapter verifies human approval and session. Its atomic ``generation``
    must change for any recipe, session, object visibility, content, audience,
    transformation or authority change. ``deadline`` bounds all authorizations
    independently of generation, including object and destination grants.
    No caller-supplied policy is accepted.
    """
    try:
        if not _id(recipe_id):
            raise ValueError
        generation = authority.generation()
        if not _id(generation):
            raise ValueError
        actor = authority.authenticate(session)
        if (not isinstance(actor, Principal) or actor.kind != "human" or actor.authenticated is not True
                or authority.interactive(session) is not True or authority.is_assistant(session) is not False):
            raise ValueError
        recipe = deepcopy(authority.recipe(recipe_id))
        fields = {"id", "revision", "source_bank", "target_bank", "source_ids", "fields", "audience",
                  "transformation", "transformation_digest", "policy_revision", "unattended"}
        if (type(recipe) is not dict or set(recipe) != fields or recipe["id"] != recipe_id
                or any(not _id(recipe[key]) for key in ("id", "revision", "source_bank", "target_bank",
                                                         "transformation", "policy_revision"))
                or recipe["source_bank"] == recipe["target_bank"]
                or not _ids(recipe["source_ids"], _MAX_ITEMS) or not recipe["source_ids"]
                or not _ids(recipe["fields"], len(_FIELDS)) or not recipe["fields"]
                or not set(recipe["fields"]) <= _FIELDS
                or not _ids(recipe["audience"], 32) or not recipe["audience"]
                or type(recipe["unattended"]) is not bool
                or type(recipe["transformation_digest"]) is not str
                or not _HASH.fullmatch(recipe["transformation_digest"]) or authority.approved(deepcopy(recipe)) is not True):
            raise ValueError
        snapshot = deepcopy(authority.snapshot())
        initial_revision = snapshot.revision
        first_time = authority.now()
        deadline = authority.deadline(actor, deepcopy(recipe))
        if (not _utc(first_time) or not _utc(deadline) or deadline <= first_time
                or authority.generation() != generation):
            raise ValueError
        last_time = first_time

        def guard():
            nonlocal last_time
            now = authority.now()
            current = authority.snapshot()
            if (not _utc(now) or now < last_time or now >= deadline or authority.generation() != generation
                    or authority.deadline(actor, deepcopy(recipe)) != deadline
                    or current != snapshot or authority.authenticate(session) != actor
                    or authority.interactive(session) is not True or authority.is_assistant(session) is not False
                    or authority.recipe(recipe_id) != recipe or authority.approved(deepcopy(recipe)) is not True):
                raise ValueError
            # No reference on the source means a borrowed grant cannot confer
            # publication rights, even when it contains source/publish bits.
            target_ref = authority.grant_reference(actor, recipe["target_bank"], "retain")
            decisions = [decide(current, actor, recipe["source_bank"], op, now=now)
                         for op in ("source", "publish")]
            decisions.append(decide(current, actor, recipe["target_bank"], "retain", now=now,
                                    grant_id=target_ref))
            if (not all(item["allowed"] for item in decisions)
                    or any(authority.available(op) is not True for op in ("source", "publish", "retain"))):
                raise ValueError
            end = authority.now()
            if (not _utc(end) or end < now or end >= deadline or authority.generation() != generation
                    or authority.deadline(actor, deepcopy(recipe)) != deadline or authority.snapshot() != snapshot
                    or authority.authenticate(session) != actor
                    or any(item["valid_until"] is not None and end >= datetime.fromisoformat(item["valid_until"])
                           for item in decisions)):
                raise ValueError
            final = authority.now()
            if (not _utc(final) or final < end or final >= deadline
                    or authority.generation() != generation):
                raise ValueError
            last_time = final

        def read(callback, *args):
            guard()
            value = deepcopy(callback(*args))
            guard()
            return value

        def destination(destination_id):
            def check():
                reference = read(authority.grant_reference, actor, recipe["target_bank"], "detail")
                if (not decide(authority.snapshot(), actor, recipe["target_bank"], "detail", now=authority.now(),
                               grant_id=reference)["allowed"]
                        or read(authority.can_read, actor, recipe["target_bank"], destination_id) is not True):
                    raise ValueError
            check()
            value = read(authority.destination, actor, recipe["target_bank"], destination_id)
            check()
            return value

        guard()
        readers = read(authority.readers, actor, recipe["target_bank"])
        if not _ids(readers, 32) or read(authority.may_review, actor, recipe["target_bank"], readers) is not True:
            raise ValueError
        candidates = read(authority.candidates, actor, recipe["source_bank"], recipe_id)
        if not _ids(candidates, _MAX_ITEMS):
            raise ValueError
        reasons = set()
        if initial_revision != recipe["policy_revision"]:
            reasons.add("policy_changed")
        if sorted(readers) != sorted(recipe["audience"]):
            reasons.add("audience_changed")
        transformation_digest = read(authority.transformation_digest, recipe["transformation"])
        if transformation_digest != recipe["transformation_digest"]:
            reasons.add("transformation_changed")
        excluded = len(set(candidates) - set(recipe["source_ids"]))
        rows, source_checks, destination_checks, publication_checks = [], [], [], []
        destination_ids = set()
        for source_id in recipe["source_ids"]:
            if read(authority.can_read, actor, recipe["source_bank"], source_id) is not True:
                raise ValueError
            if source_id not in candidates:
                rows.append({"source_id": source_id, "status": "removed"})
                reasons.add("source_removed")
                continue
            source = read(authority.source, actor, recipe["source_bank"], source_id, tuple(recipe["fields"]))
            if read(authority.can_read, actor, recipe["source_bank"], source_id) is not True:
                raise ValueError
            if (type(source) is not dict or set(source) != {"revision", "fields"} or not _id(source["revision"])
                    or type(source["fields"]) is not dict or set(source["fields"]) != set(recipe["fields"])
                    or any(type(value) is not str or len(value.encode()) > _MAX_TEXT for value in source["fields"].values())):
                raise ValueError
            source_checks.append((source_id, deepcopy(source)))
            prior = read(authority.publication, recipe_id, source_id)
            publication_checks.append((source_id, deepcopy(prior)))
            if prior is not None and (type(prior) is not dict or set(prior) != {"scope_digest", "source_digest", "output_digest", "destination_id", "destination_digest"}
                    or any(type(prior[key]) is not str or not _HASH.fullmatch(prior[key])
                           for key in ("scope_digest", "source_digest", "output_digest", "destination_digest"))
                    or not _id(prior["destination_id"]) or prior["destination_id"] == source_id):
                raise ValueError
            row = {"source_id": source_id, "source_revision": source["revision"], "source_digest": _digest(source)}
            row["scope_digest"] = publication_scope(recipe, source_id)
            if prior is not None and prior["scope_digest"] != row["scope_digest"]:
                row["status"] = "conflict"
                reasons.add("publication_scope_changed")
                rows.append(row)
                continue
            if "transformation_changed" in reasons:
                row["status"] = "excluded"
                rows.append(row)
                continue
            text = read(authority.transform, recipe["transformation"], recipe["transformation_digest"], deepcopy(source["fields"]))
            if type(text) is not str or not text.strip() or len(text.encode()) > _MAX_TEXT:
                raise ValueError
            if read(authority.screen, text) is not True:
                row["status"] = "excluded"
                reasons.add("redaction_failed")
                rows.append(row)
                continue
            row.update(text=text, output_digest=_digest(text))
            if prior is None:
                row["status"] = "new"
                reasons.add("new_source")
            else:
                if prior["destination_id"] in destination_ids:
                    raise ValueError
                destination_ids.add(prior["destination_id"])
                actual = destination(prior["destination_id"])
                if actual is not None and (type(actual) is not str or not _HASH.fullmatch(actual)):
                    raise ValueError
                destination_checks.append((prior["destination_id"], actual))
                if actual != prior["destination_digest"]:
                    row["status"] = "conflict"
                    reasons.add("destination_conflict")
                else:
                    row["status"] = "unchanged" if (row["source_digest"], row["output_digest"]) == (
                        prior["source_digest"], prior["output_digest"]) else "changed"
            rows.append(row)
        # Recheck each observed revision and destination immediately before returning.
        for source_id, source in source_checks:
            if (read(authority.can_read, actor, recipe["source_bank"], source_id) is not True
                    or read(authority.source, actor, recipe["source_bank"], source_id, tuple(recipe["fields"])) != source
                    or read(authority.can_read, actor, recipe["source_bank"], source_id) is not True):
                raise ValueError
        for destination_id, actual in destination_checks:
            if destination(destination_id) != actual:
                raise ValueError
        for source_id, prior in publication_checks:
            if read(authority.publication, recipe_id, source_id) != prior:
                raise ValueError
        if (read(authority.readers, actor, recipe["target_bank"]) != readers
                or read(authority.may_review, actor, recipe["target_bank"], readers) is not True):
            raise ValueError
        if read(authority.candidates, actor, recipe["source_bank"], recipe_id) != candidates:
            raise ValueError
        if read(authority.transformation_digest, recipe["transformation"]) != transformation_digest:
            raise ValueError
        for row in rows:
            if "text" in row and read(authority.screen, row["text"]) is not True:
                raise ValueError
        guard()
        return {"schema": "anvil-memory-recipe-preview/v1", "recipe_id": recipe_id,
                "recipe_revision": recipe["revision"], "policy_revision": initial_revision,
                "target_bank": recipe["target_bank"], "audience": sorted(readers),
                "excluded_count": excluded, "items": rows, "review_reasons": sorted(reasons),
                "requires_review": bool(reasons) or not recipe["unattended"],
                "automatic_refresh_eligible": recipe["unattended"] and not reasons,
                "unmanaged_copies": "unknown"}
    except Exception:
        raise RecipeError("recipe preview unavailable or stale") from None
