"""Admit one bounded batch for an owner-authorized unattended recipe.

A trusted publication writer locates the existing copy for each pinned source.
The protected worker can also invoke the same batch for a scheduled receipt.
"""
from . import plans, refresh, refresh_owner
from .proposal_store import ProposalStore
from .refresh_owner import admission
from .recipes import _digest
from .store import StoreError


def dispatch(store, actor, backend, owner_receipt):
    plan = plans.load(store.receipts, owner_receipt)
    if plan.get("action") != "publication-control" or plan.get("disable") is not False:
        raise StoreError("invalid refresh job")
    profile = refresh_owner._profile(plan["name"], store.snapshot())
    recipe, decision = profile["recipe"], profile["decision"]
    writer = getattr(backend, "publication_writer", None)
    with admission(store, actor, recipe, decision, owner_receipt):
        if not recipe["unattended"]:
            return {"status": "batch_review_required"}
        if writer is None or writer.recovered("retain") is not True:
            return {"status": "held_for_recovery", "missing": ["conditional_retain"]}
    records = ProposalStore(store.receipts)
    receipts = store.receipts
    deadline = min(int(receipts._now()) + 60, profile["expires_at"])
    counts = {"applied": 0, "unchanged": 0, "needs_review": 0}
    for source in recipe["source_ids"]:
        with admission(store, actor, recipe, decision, owner_receipt):
            if receipts._now() >= deadline:
                raise StoreError("refresh batch expired")
            previous = writer.latest_publication("pub-" + _digest(
                [recipe["id"], recipe["source_bank"], source, recipe["target_bank"]]))
            if previous is None:
                counts["needs_review"] += 1
                continue
            if records.get(previous)["source_id"] != source:
                raise StoreError("refresh predecessor mismatch")
        result = refresh.run(previous, writer, receipts, records, expires_at=deadline, owner_store=store,
                             management_actor=actor, recipe=recipe, decision=decision, owner_receipt=owner_receipt)
        counts[result["status"]] += 1
    with admission(store, actor, recipe, decision, owner_receipt):
        return {"status": "review_required" if counts["needs_review"] else "checked", **counts}
