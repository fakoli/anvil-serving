"""Exercise the real transition and retain boundaries without live inference."""
from contextlib import contextmanager
import json
import os
import threading
from types import SimpleNamespace

import pytest

from anvil_serving.router.availability import AvailabilityResult
from anvil_serving.router.config import MemoryRoute, RouterConfig, Tier
from anvil_serving.router.keys import Principal
from anvil_serving.router.memory import MemoryRouter, MemoryError
from anvil_serving.router.memory_maintenance import MemoryMaintenance, current_writer
from anvil_serving.router.serve import RoutingBackend


ALIAS = "memory.fixture"
KEY = "fixture"
BANK = "fixture-bank"
REQUEST = {"alias": ALIAS, "operation": "retain", "arguments": {"content": "private note"}}


class Health:
    observed = "original"

    def __init__(self):
        self.calls = []

    def probe_now(self, tier):
        self.calls.append(tier.id)
        return AvailabilityResult(True, "ready", "identity_passed", tier.model, self.observed)

    check = probe_now


@pytest.fixture
def system(tmp_path):
    if os.name != "posix":
        pytest.skip("private outbox requires POSIX storage")
    health = Health()
    tier = Tier(id="local", base_url="http://127.0.0.1:8001/v1", dialect="openai", context_limit=4096,
                privacy="local", tool_support=True, auth_env="TEST", model="original",
                health_path="/health", model_identity=True)
    routing = RoutingBackend(RouterConfig(tiers=(tier,), model_routes={"llm.primary": tier.id}),
                             {"local": object()}, availability=health)
    route = MemoryRoute(ALIAS, KEY, "hindsight", BANK, "http://127.0.0.1:8010", "TEST")
    calls = []

    def send(url, **kwargs):
        calls.append(json.loads(kwargs["data"]))
        if url.endswith("/recall"):
            return b'{"results":[]}'
        return json.dumps({"bank_id": BANK, "success": True, "items_count": 1, "async": False}).encode()

    memory = MemoryRouter([route], env={"TEST": "test-only"}, transport=send)
    memory._router_admission = routing._router_admission
    writes = MemoryMaintenance(tmp_path / "private" / "db", ready=routing.memory_inference_ready,
                               owner=routing._router_admission, writer=lambda intent: KEY,
                               deliver=memory.redeliver_deferred)
    routing._router_admission.memory_maintenance = writes
    memory.retain_guard = writes.guard
    try:
        yield routing, memory, writes, health, calls
    finally:
        writes.close()
        routing.close()


def test_benchmark_pause_defers_writes_until_exact_identity_returns(system):
    routing, memory, writes, health, calls = system
    assert memory.dispatch(REQUEST, principal=KEY)["result"]["success"]
    routing.quiesce_tier("local", "operator")
    assert routing.drain_tier("local", 1)["drained"]
    with memory.request_path("/v1/memory/mcp"):
        queued = memory.dispatch(REQUEST, principal=KEY)
    assert queued["queued"] and queued["ok"] is False
    assert not writes.deliver_one()
    assert len(calls) == 1
    recall = {"alias": ALIAS, "operation": "recall", "arguments": {"query": "check"}}
    assert memory.dispatch(recall, principal=KEY)["result"]["results"] == []
    health.observed = "different"
    assert not routing.readmit_tier("local")["readmitted"]
    assert not writes.deliver_one()
    health.observed = "original"
    assert routing.readmit_tier("local")["readmitted"]
    assert routing.transition_status("local")["memory_writes"]["pending"] == 1
    assert writes.deliver_one()
    assert not writes.deliver_one()
    assert len(calls) == 3 and calls[0] == calls[2]
    assert writes.status()["total"] == 0


def test_drain_cannot_interrupt_an_existing_retain(system):
    routing, memory, writes, _, calls = system
    entered, finish = threading.Event(), threading.Event()
    send = memory._transport

    def block(*args, **kwargs):
        entered.set()
        assert finish.wait(4)
        return send(*args, **kwargs)

    memory._transport = block
    thread = threading.Thread(target=memory.dispatch, args=(REQUEST,), kwargs={"principal": KEY})
    thread.start()
    try:
        assert entered.wait(1)
        with pytest.raises(RuntimeError, match="still running"):
            with writes.transition(timeout=0):
                pytest.fail("closed during retain")
        assert routing._source_admitting("local")
        with pytest.raises(RuntimeError, match="still running"):
            routing.quiesce_tier("local")
        assert routing._source_admitting("local")
    finally:
        finish.set()
        thread.join(5)
    assert len(calls) == 1
    routing.quiesce_tier("local")


def test_drift_and_uncertain_send_never_replayed(system):
    _, memory, writes, health, calls = system
    health.observed = "wrong"
    assert memory.dispatch(REQUEST, principal=KEY)["queued"]
    health.observed = "original"
    memory._transport = lambda *a, **k: b'{"success":true}'
    with pytest.raises(MemoryError):
        writes.deliver_one()
    assert writes.status()["sending"] == 1
    assert memory.dispatch(REQUEST, principal=KEY)["queued"]
    assert not writes.deliver_one() and not calls


def test_closed_router_and_route_hold_exclude_worker(system):
    routing, memory, writes, _, calls = system
    snapshot = routing.active_route_snapshot()
    routing.begin_route_update_hold(update_id="example", expected_revision=snapshot.route_revision,
                                    aliases=("llm.primary",))
    assert memory.dispatch(REQUEST, principal=KEY)["queued"]
    routing._router_admission._persist = lambda state: None
    routing._router_admission.quiesce_router(confirm=True, dry_run=False)
    assert not writes.deliver_one() and not calls


def test_background_delivery_after_readmission(system):
    routing, memory, writes, _, calls = system
    routing.quiesce_tier("local")
    with writes.transition():
        assert memory.dispatch(REQUEST, principal=KEY)["queued"]
    routing.readmit_tier("local")
    writes.start()
    for _ in range(100):
        if not writes.status()["total"]:
            break
        threading.Event().wait(0.01)
    assert len(calls) == 1 and writes.status()["total"] == 0


def test_revocation_rejects_before_transport(system):
    routing, memory, writes, _, calls = system
    routing.quiesce_tier("local")
    assert memory.dispatch(REQUEST, principal=KEY)["queued"]
    routing.readmit_tier("local")

    def revoked(_):
        raise PermissionError

    writes._writer = revoked
    assert writes.deliver_one()
    assert not calls and writes.status()["rejected"] == 1


def test_live_writer_checks_path_and_human_account():
    @contextmanager
    def connect():
        yield SimpleNamespace(execute=lambda sql: None)

    owner = ("example", "1", "2")
    keys = SimpleNamespace(_connect=connect, owner_check=lambda *args: args == owner)
    keys._caller_candidate = lambda *a, **k: Principal(KEY, (ALIAS,), ("/v1/memory",), owner)
    intent = {"principal_key_id": KEY, "path": "/v1/memory"}
    assert current_writer(keys, None, intent).memory_owner_recheck()
    with pytest.raises(PermissionError):
        current_writer(keys, None, dict(intent, path="/v1/memory/mcp"))
    keys.owner_check = lambda *args: False
    with pytest.raises(PermissionError):
        current_writer(keys, None, intent)


def test_bot_delivery_requires_the_live_enrolled_device():
    @contextmanager
    def connect():
        yield SimpleNamespace(execute=lambda sql: None)

    key_id = "key_ts_fixture"
    bot = Principal(key_id, (ALIAS,), ("/v1/memory/mcp",), is_bot=True)
    keys = SimpleNamespace(_connect=connect, _caller_candidate=lambda *args, **kwargs: bot)
    requirement = SimpleNamespace(login="bot", capability="memory")
    policy = SimpleNamespace(keys={key_id: requirement})
    enrolled = SimpleNamespace(key_id=key_id, login="bot", capability="memory", device_id="100.64.0.10")
    reader = SimpleNamespace(snapshot=lambda: SimpleNamespace(bot_bindings=[enrolled]))
    intent = {"principal_key_id": key_id, "path": "/v1/memory/mcp", "verified_device_id": "100.64.0.10"}
    assert current_writer(keys, policy, intent, reader).verified_device_id == enrolled.device_id
    enrolled.device_id = "100.64.0.11"
    with pytest.raises(PermissionError):
        current_writer(keys, policy, intent, reader)


@pytest.mark.parametrize("failure", ["writer", "dispatch"])
def test_only_predispatch_failure_is_retried(system, monkeypatch, failure):
    routing, memory, writes, _, calls = system
    routing.quiesce_tier("local")
    assert memory.dispatch(REQUEST, principal=KEY)["queued"]
    routing.readmit_tier("local")

    def unavailable(*args, **kwargs):
        raise MemoryError(503, "memory_busy", "local check busy")

    with monkeypatch.context() as patch:
        if failure == "writer":
            patch.setattr(writes, "_writer", unavailable)
        else:
            patch.setattr(memory, "dispatch", unavailable)
        assert writes.deliver_one()
    assert not calls and writes.status()["pending"] == 1
    assert not writes.deliver_one()
    import time
    later = time.time() + 10
    monkeypatch.setattr(time, "time", lambda: later)
    assert writes.deliver_one()
    assert len(calls) == 1 and writes.status()["total"] == 0


def test_deapproved_connect_account_does_not_retry(system):
    from anvil_serving.router.connect_keys import Denied

    routing, memory, writes, _, calls = system
    routing.quiesce_tier("local")
    assert memory.dispatch(REQUEST, principal=KEY)["queued"]
    routing.readmit_tier("local")

    def denied(_):
        raise Denied("disabled")

    writes._writer = denied
    assert writes.deliver_one()
    assert writes.status()["rejected"] == 1 and not calls


@pytest.mark.parametrize("ack", [{"async": True}, {"items_count": True}, {"items_count": 0},
                                  {"bank_id": "other"}, {"success": False}])
def test_live_maintenance_waits_for_synchronous_ack_validation(system, ack):
    _, memory, writes, _, _ = system

    class Reply(bytes):
        def decode(self, *args):
            assert writes.status()["active"] == 1
            return super().decode(*args)

    result = {"success": True, "items_count": 1, "async": False, "bank_id": BANK, **ack}
    memory._transport = lambda *args, **kwargs: Reply(json.dumps(result).encode())
    with pytest.raises(MemoryError):
        memory.dispatch(REQUEST, principal=KEY)
    assert writes.status()["active"] == 0
