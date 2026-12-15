"""Narrow temporary bot loans for the protected imported fleet bank."""
from datetime import timedelta

import pytest

from anvil_serving.memory import owner
from anvil_serving.memory.policy import Bank, BotBinding, Grant, Principal, decide
from anvil_serving.memory.store import StoreError
from tests.memory import test_owner

NOW = test_owner.NOW
environment = test_owner.environment


BOT = "bot:researcher"
BINDING = BotBinding(BOT, "bot-key", "login", "device", "capability", "bot-home")


def enrolled_bot(environment):
    store, change, _ = environment
    change("add-bank", Bank("bot-home", BOT, "bot"))
    change("bind-bot", BINDING)
    change("grant", Grant("fixed-fleet", "service:fleet", "service", "fleet-imported", NOW,
                            frozenset({"recall", "retain"}), permanent=True))
    return store


def test_enrolled_bot_can_borrow_imported_fleet_bank_for_exactly_one_day(environment):
    store = enrolled_bot(environment)

    preview = owner.run("access grant", bank="fleet-imported", principal=BOT, duration="24h",
                        operations=["recall", "retain"])

    assert preview["bank"] == "fleet-imported"
    assert preview["operations"] == ["recall", "retain"]
    assert preview["expires_at"] == (NOW + timedelta(hours=24)).isoformat()
    assert store.snapshot().revision == preview["revision"]
    grant = owner.run("access grant", confirm=True, receipt=preview["receipt"])
    assert grant["applied"] is True
    snapshot = store.snapshot()
    borrowed = next(item for item in snapshot.grants if item.grant_id == grant["grant_id"])
    actor = Principal(BOT, "bot", True, BINDING.key_id, BINDING.login, BINDING.device_id,
                      BINDING.capability, True)
    for operation in ("recall", "retain"):
        assert decide(snapshot, actor, "fleet-imported", operation, now=NOW,
                      grant_id=borrowed.grant_id)["allowed"] is True
        assert decide(snapshot, actor, "fleet-imported", operation,
                      now=borrowed.expires_at, grant_id=borrowed.grant_id)["allowed"] is False
    assert not decide(snapshot, actor, "fleet-imported", "recall", now=NOW)["allowed"]
    assert decide(snapshot, actor, "fleet-imported", "reflect", now=NOW,
                  grant_id=borrowed.grant_id)["allowed"] is False
    assert next(item for item in snapshot.grants if item.grant_id == "fixed-fleet").revoked is False


@pytest.mark.parametrize("options", [
    {"principal": test_owner.RAW, "duration": "24h", "operations": ["recall"]},
    {"principal": BOT, "permanent": True, "operations": ["recall"]},
    {"principal": BOT, "duration": "25h", "operations": ["recall"]},
    {"principal": BOT, "duration": "24h", "operations": ["reflect"]},
    {"principal": BOT, "duration": "24h", "operations": ["recall", "publish"]},
])
def test_imported_fleet_loan_refuses_unapproved_principals_duration_and_operations(environment, options):
    enrolled_bot(environment)

    with pytest.raises(StoreError):
        owner.run("access grant", bank="fleet-imported", **options)


def test_imported_fleet_loan_can_be_revoked_without_touching_fixed_service_grant(environment):
    store = enrolled_bot(environment)
    preview = owner.run("access grant", bank="fleet-imported", principal=BOT, duration="24h",
                        operations=["recall", "retain"])
    loan = owner.run("access grant", confirm=True, receipt=preview["receipt"])

    with pytest.raises(StoreError, match="protected"):
        owner.run("access revoke", grant="fixed-fleet")
    revoke = owner.run("access revoke", grant=loan["grant_id"])
    assert revoke["grant_id"] == loan["grant_id"]
    assert owner.run("access revoke", confirm=True, receipt=revoke["receipt"])["applied"] is True
    grants = {item.grant_id: item for item in store.snapshot().grants}
    assert grants[loan["grant_id"]].revoked is True
    assert grants["fixed-fleet"].revoked is False
