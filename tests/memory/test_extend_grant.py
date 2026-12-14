"""Only explicit, current, receipt-bound grants may move to a later deadline."""
from dataclasses import replace
from datetime import timedelta

import pytest

from anvil_serving.memory import owner
from anvil_serving.memory.policy import Grant, Principal, decide
from anvil_serving.memory.store import StoreError
from tests.memory.test_fleet_loans import BINDING, BOT, NOW, enrolled_bot
from tests.memory.test_owner import RAW, SUBJECT
from tests.memory import test_owner

environment = test_owner.environment

UNTIL = "2026-01-03T23:59:00-08:00"


def loan(environment):
    store = enrolled_bot(environment)
    preview = owner.run("access grant", bank="fleet-imported", principal=BOT, duration="24h",
                        operations=["recall", "retain"])
    result = owner.run("access grant", confirm=True, receipt=preview["receipt"])
    return store, result["grant_id"]


def test_in_place_extension_preserves_every_other_field_and_revocation(environment):
    store, reference = loan(environment)
    before = store.snapshot()
    old = next(g for g in before.grants if g.grant_id == reference)
    preview = owner.run("access extend", grant=reference, until=UNTIL)
    assert store.snapshot() == before
    assert preview["previous_expires_at"] == old.expires_at.isoformat()
    assert preview["expires_at"] == "2026-01-04T07:59:00+00:00"
    assert preview["grant_id"] == reference and preview["operations"] == ["recall", "retain"]
    result = owner.run("access extend", confirm=True, receipt=preview["receipt"])
    assert result["applied"] and result["grant_id"] == reference
    assert result["expires_at"] == preview["expires_at"]
    after = store.snapshot()
    deadline = NOW + timedelta(days=3, hours=7, minutes=59)
    assert after.grants == tuple(replace(g, expires_at=deadline) if g == old else g for g in before.grants)
    actor = Principal(BOT, "bot", True, BINDING.key_id, BINDING.login, BINDING.device_id, BINDING.capability, True)
    for operation in old.operations:
        assert decide(after, actor, old.bank_id, operation, now=old.expires_at, grant_id=reference)["allowed"]
        assert not decide(after, actor, old.bank_id, operation, now=deadline, grant_id=reference)["allowed"]
    with pytest.raises(StoreError):
        owner.run("access extend", confirm=True, receipt=preview["receipt"])
    revoke = owner.run("access revoke", grant=reference)
    owner.run("access revoke", confirm=True, receipt=revoke["receipt"])
    with pytest.raises(StoreError):
        owner.run("access extend", grant=reference, until="2026-01-06T12:00Z")


@pytest.mark.parametrize("until", ["2026-01-01T23:59Z", "2026-01-02T00:00Z", "2026-01-08T00:00:01Z",
                                    "2026-01-03", "2026-01-03T05:00", "2026-01-03T05:00+01:60", "forever"])
def test_invalid_deadline_preserves_grant(environment, until):
    store, reference = loan(environment)
    revision = store.snapshot().revision
    with pytest.raises(StoreError):
        owner.run("access extend", grant=reference, until=until)
    assert store.snapshot().revision == revision


def test_extension_cannot_revive_or_replace_scope(environment, monkeypatch):
    store, reference = loan(environment)
    for invalid in ("fixed-fleet", "home", "missing"):
        with pytest.raises(StoreError):
            owner.run("access extend", grant=invalid, until=UNTIL)
    with pytest.raises(StoreError):
        owner.run("access extend", grant=reference, until=UNTIL, operations=["reflect"])
    pending = owner.run("access extend", grant=reference, until=UNTIL)
    with pytest.raises(StoreError):
        owner.run("access grant", confirm=True, receipt=pending["receipt"])
    monkeypatch.setattr(owner, "_now", lambda: NOW + timedelta(days=1))
    with pytest.raises(StoreError):
        owner.run("access extend", confirm=True, receipt=pending["receipt"])
    with pytest.raises(StoreError):
        owner.run("access extend", grant=reference, until=UNTIL)


def test_stale_human_extension_cannot_undo_a_revocation(environment):
    _, change, _ = environment
    change("grant", Grant("temp", SUBJECT, "human", "shared", NOW, expires_at=NOW + timedelta(hours=1)))
    preview = owner.run("access extend", grant="temp", until=UNTIL)
    assert preview["principal"] == SUBJECT
    change("revoke", "temp")
    with pytest.raises(StoreError):
        owner.run("access extend", confirm=True, receipt=preview["receipt"])
    assert owner.run("access show", principal=RAW, bank="shared")["grants"][0]["revoked"]


def test_extension_refuses_expiry_while_waiting_for_policy_lock(environment, monkeypatch):
    store, reference = loan(environment)
    pending = owner.run("access extend", grant=reference, until=UNTIL)
    before = store.snapshot()
    times = iter((NOW, NOW + timedelta(hours=24)))
    monkeypatch.setattr(owner, "_now", lambda: next(times))
    with pytest.raises(StoreError, match="before write"):
        owner.run("access extend", confirm=True, receipt=pending["receipt"])
    assert store.snapshot() == before


def test_extension_store_rejects_changed_permissions(environment):
    store, reference = loan(environment)
    before = store.snapshot()
    loan_grant = next(g for g in before.grants if g.grant_id == reference)
    changed = replace(loan_grant, expires_at=NOW + timedelta(days=2), operations=frozenset({"reflect"}))
    with pytest.raises(StoreError, match="only increase"):
        environment[1]("extend", changed)
    assert store.snapshot() == before


def test_new_grant_stales_extension_and_cannot_change_original_reference(environment):
    store, reference = loan(environment)
    pending = owner.run("access extend", grant=reference, until="2026-01-08T00:00:00Z")
    environment[1]("grant", Grant("another", SUBJECT, "human", "shared", NOW, permanent=True))
    before = store.snapshot()
    with pytest.raises(StoreError, match="stale"):
        owner.run("access extend", confirm=True, receipt=pending["receipt"])
    assert store.snapshot() == before
