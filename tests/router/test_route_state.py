"""Independent transaction oracle: persistence phases, not implementation calls."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from anvil_serving.router import route_updates as updates
from anvil_serving.router.config import load_bytes
from anvil_serving.router.serve import RoutingBackend

pytestmark = pytest.mark.skipif(os.name != "posix", reason="route authority requires POSIX durability")


PREFILL_DECLARATION = '[router.tiers.prefill_offload]\nbase_url = "http://127.0.0.1:30003/v1"\nheader = "X-Prefill"'
MEMORY_POLICY = b'''\n[router.memory_policy]
directory = "/protected/policy"
witness_directory = "/protected/witness"
reader_gid = 1234
'''


def configuration(*, selected="a", model="model-a", concurrency=1, extra=""):
    return f'''[server]
auth_env = "ROUTER_TOKEN"
[router.model_routes]
"llm.primary" = "{selected}"
"llm.anchor_a" = "a"
"llm.anchor_b" = "b"
[[router.tiers]]
id = "a"
base_url = "http://127.0.0.1:30001/v1"
dialect = "openai"
privacy = "local"
tool_support = true
auth_env = "MODEL_TOKEN"
model = "{model}"
context_limit = 8192
max_concurrency = {concurrency}
health_path = "/health"
model_identity = true
{extra}
[[router.tiers]]
id = "b"
base_url = "http://127.0.0.1:30002/v1"
dialect = "openai"
privacy = "local"
tool_support = true
auth_env = "MODEL_TOKEN"
model = "model-b"
context_limit = 4096
health_path = "/health"
model_identity = true
'''.encode()


def memory_configuration(*routes, selected="a"):
    raw = configuration(selected=selected).replace(
        b'auth_env = "ROUTER_TOKEN"',
        b'auth_env = "ROUTER_TOKEN"\napi_keys_path = "/protected/keys.sqlite3"',
        1,
    )
    for alias, principal, bank in routes:
        raw += f'''\n[[router.memory_routes]]
alias = "{alias}"
principal = "{principal}"
backend = "hindsight"
bank = "{bank}"
base_url = "http://127.0.0.1:4318"
auth_env = "HINDSIGHT_TOKEN"
'''.encode()
    return raw


def sha256(value):
    import hashlib
    return hashlib.sha256(value).hexdigest()


@dataclass
class Snapshot:
    config: object
    route_revision: int
    effective_route_sha256: str


class Runtime:
    def __init__(self, raw):
        config = load_bytes(raw)
        self.snapshot = Snapshot(config, 0, updates.route_digest(config))
        self.holds = {}
        self.admission = "admitting"
        self.drained = True
        self.ready = True
        self.ledger_ready = True
        self.events = []

    def active_route_snapshot(self):
        return self.snapshot

    def route_admission_fingerprint(self):
        return self.admission

    def route_drain_accounting_ready(self):
        return self.ledger_ready

    def prepare_route_runtime(self, candidate, *, revision, digest):
        return Snapshot(candidate, revision, digest)

    def begin_route_update_hold(self, *, update_id, expected_revision, tier_ids=(), aliases=()):
        assert self.snapshot.route_revision == expected_revision
        hold = SimpleNamespace(id=update_id, tiers=tier_ids, aliases=aliases)
        self.holds[update_id] = hold
        self.events.append("hold")
        return hold

    def wait_route_update_drain(self, hold, timeout):
        self.events.append("drain")
        return {"drained": self.drained}

    def probe_route_update_targets(self, runtime, tiers, *, require_admitting=False):
        self.events.append("probe")
        if not self.ready:
            raise updates.RouteUpdateError("route_identity_unavailable")

    def publish_route_runtime(self, prepared, *, expected_revision, hold=None, alias_only=False):
        assert self.snapshot.route_revision == expected_revision
        if not alias_only:
            assert self.drained
        self.events.append("publish")
        self.snapshot = prepared

    def open_route_update_hold(self, hold):
        self.events.append("open")
        self.holds.pop(hold.id)

    def route_update_status(self):
        return {"route_revision": self.snapshot.route_revision, "holds": sorted(self.holds)}


@pytest.fixture
def manager(tmp_path):
    raw = configuration()
    path = tmp_path / "routes.json"
    updates.initialize_route_state(raw, path)
    value = updates.RouteUpdateManager(Runtime(raw), raw, path)
    value.restore()
    yield value
    value.close()


def apply(manager, raw, **kwargs):
    preview = manager.preview(raw)
    return manager.apply(preview["preview_id"], confirm=True, **kwargs)


def test_memory_policy_rebase_preserves_settled_routes_and_supports_exact_removal(tmp_path):
    route = ("memory.alpha", "device_a", "bank_a")
    old = memory_configuration(route)
    new = old + MEMORY_POLICY
    path = tmp_path / "routes.json"
    updates.initialize_route_state(old, path)
    manager = updates.RouteUpdateManager(Runtime(old), old, path)
    try:
        manager.restore()
        apply(manager, memory_configuration(route, selected="b"))
    finally:
        manager.close()
    before = json.loads(path.read_bytes())

    preview = updates.migrate_route_state_base_config(
        old, new, path, expected_old_config_sha256=sha256(old), expected_new_config_sha256=sha256(new),
        expected_state_sha256=sha256(path.read_bytes()),
    )
    assert preview["direction"] == "add_memory_policy" and preview["memory_route_count"] == 0
    assert preview["applied"] is False and json.loads(path.read_bytes()) == before
    applied = updates.migrate_route_state_base_config(
        old, new, path, expected_old_config_sha256=sha256(old), expected_new_config_sha256=sha256(new),
        expected_state_sha256=sha256(path.read_bytes()), apply=True,
    )
    assert applied == {**preview, "applied": True}
    assert json.loads(path.read_bytes()) == {**before, "base_config_sha256": sha256(new)}

    restored = updates.RouteUpdateManager(Runtime(new), new, path)
    try:
        assert restored.restore()["route_revision"] == before["route_revision"] == 1
        config = restored.routing.active_route_snapshot().config
        assert config.memory_policy == load_bytes(new).memory_policy
        assert config.model_routes["llm.primary"] == "b"
    finally:
        restored.close()

    reverse = updates.migrate_route_state_base_config(
        new, old, path, expected_old_config_sha256=sha256(new), expected_new_config_sha256=sha256(old),
        expected_state_sha256=sha256(path.read_bytes()), apply=True,
    )
    assert reverse["direction"] == "remove_memory_policy" and json.loads(path.read_bytes()) == before


@pytest.mark.parametrize(("before", "after", "expected_error"), [
    (memory_configuration(), memory_configuration(("memory.alpha", "device_a", "bank_a")) + MEMORY_POLICY,
     "route_memory_policy_migration_scope_invalid"),
    (memory_configuration() + MEMORY_POLICY, memory_configuration(selected="b"),
     "route_memory_policy_migration_scope_invalid"),
    (memory_configuration(), memory_configuration().replace(b'auth_env = "ROUTER_TOKEN"', b'auth_env = "NEW_TOKEN"', 1) + MEMORY_POLICY,
     "route_memory_policy_migration_scope_invalid"),
    (memory_configuration() + MEMORY_POLICY, memory_configuration() + MEMORY_POLICY.replace(b'1234', b'1235'),
     "route_memory_policy_migration_replacement_unsupported"),
    (memory_configuration() + MEMORY_POLICY, memory_configuration() + MEMORY_POLICY.replace(b'/policy"', b'/policy/"'),
     "route_memory_policy_migration_replacement_unsupported"),
    (memory_configuration(), memory_configuration() + MEMORY_POLICY.replace(b'/protected/witness', b'/protected/policy/witness'),
     "route_candidate_invalid"),
])
def test_memory_policy_rebase_refuses_mixed_replacement_or_invalid_changes(tmp_path, before, after, expected_error):
    path = tmp_path / "routes.json"
    updates.initialize_route_state(before, path)
    state = path.read_bytes()
    with pytest.raises(updates.RouteUpdateError, match=expected_error):
        updates.migrate_route_state_base_config(
            before, after, path, expected_old_config_sha256=sha256(before), expected_new_config_sha256=sha256(after),
            expected_state_sha256=sha256(state), apply=True,
        )
    assert path.read_bytes() == state


def test_memory_route_authority_rebase_preserves_settled_route_history_and_reverses(tmp_path):
    old = memory_configuration()
    path = tmp_path / "routes.json"
    updates.initialize_route_state(old, path)
    manager = updates.RouteUpdateManager(Runtime(old), old, path)
    try:
        manager.restore()
        apply(manager, memory_configuration(selected="b"))
    finally:
        manager.close()
    before = json.loads(path.read_text())
    assert before["route_revision"] == 1 and before["operation"]["phase"] == "complete"
    new = memory_configuration(("memory.alpha", "device_a", "bank_a"),
                               ("memory.beta", "device_b", "bank_b"))
    preview = updates.migrate_route_state_base_config(
        old, new, path, expected_old_config_sha256=sha256(old), expected_new_config_sha256=sha256(new),
        expected_state_sha256=sha256(path.read_bytes()), apply=False,
    )
    assert preview["applied"] is False and preview["direction"] == "add"
    assert json.loads(path.read_text()) == before
    applied = updates.migrate_route_state_base_config(
        old, new, path, expected_old_config_sha256=sha256(old), expected_new_config_sha256=sha256(new),
        expected_state_sha256=sha256(path.read_bytes()), apply=True,
    )
    after = json.loads(path.read_text())
    assert applied["route_revision"] == before["route_revision"] == 1
    assert {key: value for key, value in after.items() if key != "base_config_sha256"} == {
        key: value for key, value in before.items() if key != "base_config_sha256"
    }
    assert after["base_config_sha256"] == sha256(new)
    restored = updates.RouteUpdateManager(Runtime(new), new, path)
    try:
        assert restored.restore()["route_revision"] == 1
    finally:
        restored.close()
    reverse = updates.migrate_route_state_base_config(
        new, old, path, expected_old_config_sha256=sha256(new), expected_new_config_sha256=sha256(old),
        expected_state_sha256=sha256(path.read_bytes()), apply=True,
    )
    assert reverse["direction"] == "remove" and json.loads(path.read_text()) == before


def test_paired_device_route_rebase_preserves_other_keys_and_server(tmp_path):
    first = "key_ts_" + "1" * 16
    second = "key_ts_" + "2" * 16
    alpha = ("memory.alpha", first, "alpha")
    beta = ("memory.beta", second, "beta")
    base = memory_configuration()
    policy = b'\n[server.tailscale]\nsocket="/run/private/serve.sock"\n'
    def binding(key):
        return f'[server.tailscale.keys.{key}]\nlogin="member@example.test"\n'.encode()

    one = memory_configuration(alpha) + policy + binding(first)
    both = memory_configuration(alpha, beta) + policy + binding(first) + binding(second)
    path = tmp_path / "routes.json"
    updates.initialize_route_state(base, path)
    original = path.read_bytes()

    def migrate(old, new):
        return updates.migrate_route_state_base_config(
            old, new, path, expected_old_config_sha256=sha256(old), expected_new_config_sha256=sha256(new),
            expected_state_sha256=sha256(path.read_bytes()), apply=True)

    assert migrate(base, one)["direction"] == "add"
    for invalid in (both.replace(b"member@", b"other@", 1), both.replace(b"serve.sock", b"other.sock"),
                    both.replace(b"ROUTER_TOKEN", b"OTHER_TOKEN"), both.replace(binding(second), binding("key_ts_" + "3" * 16)),
                    both.replace(binding(first), b"")):
        with pytest.raises(updates.RouteUpdateError, match="migration_restart_required"):
            migrate(one, invalid)
    assert migrate(one, both)["direction"] == "add"
    assert migrate(both, one)["direction"] == "remove"
    assert migrate(one, base)["direction"] == "remove"
    assert path.read_bytes() == original


def test_memory_route_authority_rebase_fails_closed_on_hash_scope_and_pending_state(tmp_path):
    old = memory_configuration(("memory.alpha", "device_a", "bank_a"))
    path = tmp_path / "routes.json"
    updates.initialize_route_state(old, path)
    add_one = memory_configuration(("memory.alpha", "device_a", "bank_a"),
                                   ("memory.beta", "device_b", "bank_b"))
    arguments = dict(expected_old_config_sha256=sha256(old), expected_new_config_sha256=sha256(add_one),
                     expected_state_sha256=sha256(path.read_bytes()))
    with pytest.raises(updates.RouteUpdateError, match="old_config_mismatch"):
        updates.migrate_route_state_base_config(old, add_one, path,
                                                **{**arguments, "expected_old_config_sha256": "0" * 64})
    with pytest.raises(updates.RouteUpdateError, match="authority_changed"):
        updates.migrate_route_state_base_config(old, add_one, path,
                                                **{**arguments, "expected_state_sha256": "0" * 64})
    with pytest.raises(updates.RouteUpdateError, match="new_config_mismatch"):
        updates.migrate_route_state_base_config(old, add_one, path,
                                                **{**arguments, "expected_new_config_sha256": "0" * 64})
    with pytest.raises(updates.RouteUpdateError, match="migration_restart_required"):
        updates.migrate_route_state_base_config(old, memory_configuration(
            ("memory.alpha", "device_a", "bank_a"), ("memory.beta", "device_b", "bank_b"), selected="b"),
            path, expected_old_config_sha256=sha256(old),
            expected_new_config_sha256=sha256(memory_configuration(
                ("memory.alpha", "device_a", "bank_a"), ("memory.beta", "device_b", "bank_b"), selected="b")),
            expected_state_sha256=sha256(path.read_bytes()))
    changed_server = add_one.replace(b'api_keys_path = "/protected/keys.sqlite3"',
                                     b'api_keys_path = "/protected/other-keys.sqlite3"')
    with pytest.raises(updates.RouteUpdateError, match="migration_restart_required"):
        updates.migrate_route_state_base_config(old, changed_server, path,
                                                expected_old_config_sha256=sha256(old),
                                                expected_new_config_sha256=sha256(changed_server),
                                                expected_state_sha256=sha256(path.read_bytes()))
    replacement = memory_configuration(("memory.alpha", "device_a", "other_bank"))
    with pytest.raises(updates.RouteUpdateError, match="replacement_unsupported"):
        updates.migrate_route_state_base_config(old, replacement, path,
                                                expected_old_config_sha256=sha256(old),
                                                expected_new_config_sha256=sha256(replacement),
                                                expected_state_sha256=sha256(path.read_bytes()))
    too_many = memory_configuration(*[(f"memory.{index}", f"device_{index}", f"bank_{index}") for index in range(4)])
    with pytest.raises(updates.RouteUpdateError, match="scope_invalid"):
        updates.migrate_route_state_base_config(memory_configuration(), too_many, path,
                                                expected_old_config_sha256=sha256(memory_configuration()),
                                                expected_new_config_sha256=sha256(too_many),
                                                expected_state_sha256=sha256(path.read_bytes()))
    manager = updates.RouteUpdateManager(Runtime(old), old, path)
    try:
        manager.restore()
        manager.routing.drained = False
        with pytest.raises(updates.RouteUpdateError, match="drain_timeout"):
            apply(manager, old.replace(b'model = "model-a"', b'model = "replacement"'))
    finally:
        manager.close()
    with pytest.raises(updates.RouteUpdateError, match="transaction_pending"):
        updates.migrate_route_state_base_config(old, add_one, path,
                                                expected_old_config_sha256=sha256(old),
                                                expected_new_config_sha256=sha256(add_one),
                                                expected_state_sha256=sha256(path.read_bytes()))


@pytest.mark.parametrize("loss", ["missing", "corrupt"])
def test_status_and_restart_guard_refuse_lost_durable_authority(manager, loss):
    from anvil_serving import router_manage
    assert manager.status()["authority_available"] is True
    if loss == "missing":
        manager.path.unlink()
    else:
        manager.path.write_bytes(b'{"unexpected":true}')
    observed = manager.status()
    assert observed["authority_available"] is False
    assert observed["state"] == "reconciliation_required"
    with pytest.raises(ValueError, match="authority status is unavailable"):
        router_manage._guard_route_authority_base_config(
            configuration(), _route_status=lambda *_args, **_kwargs: manager.status(),
        )


def test_alias_switch_commits_without_hold_or_drain_and_retry_is_idempotent(manager):
    preview = manager.preview(configuration(selected="b"), mode="alias_only")
    result = manager.apply(preview["preview_id"], confirm=True)
    assert result["route_revision"] == 1
    assert manager.routing.snapshot.config.model_routes["llm.primary"] == "b"
    assert "hold" not in manager.routing.events and "drain" not in manager.routing.events
    assert manager.apply(preview["preview_id"], confirm=True)["route_revision"] == 1
    state = json.loads(manager.path.read_text())
    assert state["operation"]["phase"] == "complete" and not state["operation"]["publish_pending"]
    assert state["previous"]["projection"]["model_routes"]["llm.primary"] == "a"


def test_prefill_toggle_keeps_inflight_request_and_one_concurrency_budget(tmp_path):
    from anvil_serving.router.availability import AvailabilityResult
    from anvil_serving.router.internal import InternalRequest, Message
    from tests.router.helpers import StaticBackend

    class Ready:
        def check(self, tier):
            return AvailabilityResult(True, "ready", "identity_passed", tier.model, tier.model)

    def backends(config):
        mode = "split" if config.tier("a").prefill_offload.enabled else "single"
        return {"a": StaticBackend([mode, mode]), "b": StaticBackend(["other"])}

    raw = configuration(extra=PREFILL_DECLARATION)
    config = load_bytes(raw)
    path = tmp_path / "routes.json"
    updates.initialize_route_state(raw, path)
    routing = RoutingBackend(config, backends(config), availability=Ready())
    routing.set_route_backend_factory(backends)
    manager = updates.RouteUpdateManager(routing, raw, path)
    old_stream = None
    try:
        manager.restore()
        request = InternalRequest("llm.primary", (Message("user", "old revision"),))
        old_stream = routing.generate(request)
        assert next(old_stream) == "split"
        preview = manager.preview(configuration(extra=PREFILL_DECLARATION + "\nenabled = false"))
        assert preview["mode"] == "prefill_toggle"
        assert preview["changes"][0]["old_prefill_enabled"] is True
        assert preview["changes"][0]["new_prefill_enabled"] is False
        result = manager.apply(preview["preview_id"], confirm=True)
        assert result["route_revision"] == 1 and routing.route_update_status()["holds"] == []
        assert result["runtime"]["prefill_offload_enabled"] == {"a": False}
        # The one allowed slot is still held by the request using the old relay.
        new_backend = routing.active_route_snapshot().backends["a"]
        assert not new_backend._sem.acquire(blocking=False)
        assert list(old_stream) == ["split"]
        assert list(routing.generate(InternalRequest("llm.primary", (Message("user", "new revision"),)))) == [
            "single", "single"]
        undo = manager.rollback(0)
        assert manager.apply(undo["preview_id"], confirm=True)["route_revision"] == 2
        assert routing.active_route_snapshot().config.tier("a").prefill_offload.enabled
    finally:
        if old_stream is not None:
            old_stream.close()
        manager.close()
        routing.close()


def test_prefill_toggle_projection_persists_only_disabled_tier_ids(tmp_path):
    enabled = configuration(extra=PREFILL_DECLARATION)
    disabled = configuration(extra=PREFILL_DECLARATION + "\nenabled = false")
    enabled_config, disabled_config = load_bytes(enabled), load_bytes(disabled)
    assert updates.route_projection(enabled_config)["schema"] == "router-route-projection/v2"
    assert updates.route_digest(enabled_config) == updates.route_digest(load_bytes(configuration()))
    assert updates._config_from_projection(disabled_config, updates.route_projection(enabled_config)) == enabled_config
    assert updates.route_projection(disabled_config)["disabled_prefill_tiers"] == ["a"]
    assert updates.route_digest(enabled_config) != updates.route_digest(disabled_config)
    malformed = updates.route_projection(enabled_config)
    malformed["disabled_prefill_tiers"] = [1]
    with pytest.raises(updates.RouteUpdateError, match="route_state_invalid"):
        updates._config_from_projection(enabled_config, malformed)

    path = tmp_path / "routes.json"
    updates.initialize_route_state(enabled, path)
    # Older routers stored only the hot tier fields. The original digest stays
    # authoritative on upgrade, including as the previous revision after apply.
    old_state = json.loads(path.read_bytes())
    legacy = load_bytes(configuration())
    old_state.update(projection=updates.route_projection(legacy), effective_route_sha256=updates.route_digest(legacy))
    path.write_text(json.dumps(old_state))
    archived_bytes = path.read_bytes()
    manager = updates.RouteUpdateManager(Runtime(enabled), enabled, path)
    try:
        assert manager.restore()["effective_route_sha256"] == old_state["effective_route_sha256"]
        assert path.read_bytes() == archived_bytes
        apply(manager, disabled)
        assert json.loads(path.read_bytes())["previous"]["projection"] == old_state["projection"]
    finally:
        manager.close()

    restored = updates.RouteUpdateManager(Runtime(enabled), enabled, path)
    try:
        restored.restore()
        assert restored.routing.snapshot.config.tier("a").prefill_offload.enabled is False
        rollback = restored.rollback(0)
        result = restored.apply(rollback["preview_id"], confirm=True)
        assert result["effective_route_sha256"] == old_state["effective_route_sha256"]
    finally:
        restored.close()


def test_disabled_prefill_with_shared_listener_allows_unrelated_tier_replacement(tmp_path):
    shared = b'\n[[router.purpose_models]]\nid = "embed"\nkind = "embedding"\nmodel = "embed"\nbase_url = "http://127.0.0.1:30003/v1"'
    raw = configuration(extra=PREFILL_DECLARATION) + shared
    disabled = configuration(extra=PREFILL_DECLARATION + "\nenabled = false") + shared
    path = tmp_path / "routes.json"
    updates.initialize_route_state(raw, path)
    manager = updates.RouteUpdateManager(Runtime(raw), raw, path)
    try:
        manager.restore()
        apply(manager, disabled)
        result = apply(manager, disabled.replace(b'model = "model-b"', b'model = "new-b"'))
        assert result["route_revision"] == 2
    finally:
        manager.close()
    restored = updates.RouteUpdateManager(Runtime(raw), raw, path)
    try:
        restored.restore()
        assert restored.routing.snapshot.config.tier("a").prefill_offload.enabled is False
        assert restored.routing.snapshot.config.tier("b").model == "new-b"
    finally:
        restored.close()


def test_prefill_toggle_refuses_endpoint_retarget_and_removal(tmp_path):
    raw = configuration(extra=PREFILL_DECLARATION)
    path = tmp_path / "routes.json"
    updates.initialize_route_state(raw, path)
    manager = updates.RouteUpdateManager(Runtime(raw), raw, path)
    try:
        manager.restore()
        with pytest.raises(updates.RouteUpdateError, match="restart_required"):
            manager.preview(configuration())
        with pytest.raises(updates.RouteUpdateError, match="restart_required"):
            manager.preview(configuration(extra=PREFILL_DECLARATION.replace(":30003", ":30004") + "\nenabled = false"))
    finally:
        manager.close()


def test_combined_prefill_toggle_uses_existing_replacement_transaction(tmp_path):
    raw = configuration(extra=PREFILL_DECLARATION)
    path = tmp_path / "routes.json"
    updates.initialize_route_state(raw, path)
    manager = updates.RouteUpdateManager(Runtime(raw), raw, path)
    try:
        manager.restore()
        preview = manager.preview(configuration(model="replacement", extra=PREFILL_DECLARATION + "\nenabled = false"))
        assert preview["mode"] == "tier_replacement" and preview["tier_ids"] == ["a"]
    finally:
        manager.close()


def test_replacement_requires_complete_drain_and_recovers_same_prepared_operation(manager):
    manager.routing.drained = False
    with pytest.raises(updates.RouteUpdateError, match="route_drain_timeout"):
        apply(manager, configuration(model="replacement"))
    assert manager.status()["route_revision"] == 0
    assert manager.routing.holds
    state = json.loads(manager.path.read_text())
    assert state["operation"]["phase"] == "prepared"
    manager.routing.drained = True
    preview = manager.resume(state["operation"]["transaction_id"])
    result = manager.apply(preview["preview_id"], confirm=True)
    assert result["route_revision"] == 1 and not manager.routing.holds
    assert manager.routing.snapshot.config.tier("a").model == "replacement"


def test_tier_replacement_refuses_missing_durable_drain_accounting_before_hold(manager):
    manager.routing.ledger_ready = False
    with pytest.raises(updates.RouteUpdateError, match="route_drain_accounting_required"):
        manager.preview(configuration(model="replacement"))
    assert not manager.routing.holds and "hold" not in manager.routing.events


def test_real_runtime_refuses_missing_ledger_before_preview_and_prepared_restore(tmp_path):
    raw = configuration()
    path = tmp_path / "routes.json"
    updates.initialize_route_state(raw, path)
    routing = RoutingBackend(load_bytes(raw), {})
    manager = updates.RouteUpdateManager(routing, raw, path)
    try:
        manager.restore()
        with pytest.raises(updates.RouteUpdateError, match="route_drain_accounting_required"):
            manager.preview(configuration(model="replacement"))
        assert routing.route_update_status()["holds"] == []

        class DurableLedger:
            def unresolved_route_starts(self, tier_ids, *, authority_scope):
                return 0

        routing.set_route_drain_usage(DurableLedger(), lambda: object())
        prepared = apply(manager, configuration(model="replacement"), prepare_only=True)
        assert prepared["state"] == "held"
    finally:
        manager.close()

    recovered_routing = RoutingBackend(load_bytes(raw), {})
    recovered = updates.RouteUpdateManager(recovered_routing, raw, path)
    try:
        with pytest.raises(updates.RouteUpdateError, match="route_drain_accounting_required"):
            recovered.restore()
        assert recovered_routing.route_update_status()["holds"] == []
    finally:
        recovered.close()


def test_prepared_promotion_survives_restart_without_publication(manager):
    result = apply(manager, configuration(model="replacement"), prepare_only=True)
    assert result["state"] == "held"
    manager.close()
    restored = updates.RouteUpdateManager(Runtime(configuration()), configuration(), manager.path)
    try:
        restored.restore()
        assert restored.status()["state"] == "held"
        assert restored.routing.snapshot.config.tier("a").model == "model-a"
        preview = restored.resume(result["transaction_id"], owner_evidence={
            "source": "campaign_activation/v1", "binding_sha256": "a" * 64,
            "container_id": "b" * 64, "served_model": "replacement"})
        assert restored.apply(preview["preview_id"], confirm=True)["route_revision"] == 1
    finally:
        restored.close()


def test_restore_retains_only_pending_scope_after_prior_completed_revision(manager):
    first = configuration(model="replacement-a")
    apply(manager, first)
    second = first.replace(b'model = "model-b"', b'model = "replacement-b"')
    prepared = apply(manager, second, prepare_only=True)
    assert prepared["state"] == "held"
    manager.close()
    restored = updates.RouteUpdateManager(Runtime(configuration()), configuration(), manager.path)
    try:
        restored.restore()
        hold = next(iter(restored.routing.holds.values()))
        assert hold.tiers == ("b",)
        assert "a" not in hold.tiers
    finally:
        restored.close()


def test_readiness_failure_commits_held_revision_and_resume_does_not_increment(manager):
    manager.routing.ready = False
    with pytest.raises(updates.RouteUpdateError, match="identity"):
        apply(manager, configuration(model="replacement"))
    assert manager.status()["route_revision"] == 1
    assert manager.routing.holds
    manager.routing.ready = True
    preview = manager.resume(manager.status()["transaction_id"])
    assert manager.apply(preview["preview_id"], confirm=True)["route_revision"] == 1


def test_noop_and_explicit_mode_do_not_mutate(manager):
    assert apply(manager, configuration())["no_op"]
    assert manager.status()["route_revision"] == 0
    for raw in (configuration(), configuration(selected="b")):
        preview = manager.preview(raw)
        with pytest.raises(updates.RouteUpdateError, match="prepare_requires_replacement"):
            manager.apply(preview["preview_id"], confirm=True, prepare_only=True)
    with pytest.raises(updates.RouteUpdateError, match="mode_mismatch"):
        manager.preview(configuration(model="replacement"), mode="alias_only")
    assert not manager.routing.holds


def test_stale_preview_and_bounded_cache(manager):
    preview = manager.preview(configuration(selected="b"))
    manager.routing.admission = "operator-held"
    with pytest.raises(updates.RouteUpdateError, match="preview_stale"):
        manager.apply(preview["preview_id"], confirm=True)
    for _ in range(3):
        manager.preview(configuration())
    with pytest.raises(updates.RouteUpdateError, match="preview_capacity"):
        manager.preview(configuration())
    assert manager.status()["route_revision"] == 0


@pytest.mark.parametrize("change", [
    lambda raw: raw.replace(b'auth_env = "MODEL_TOKEN"', b'auth_env = "OTHER_TOKEN"'),
    lambda raw: raw.replace(b'dialect = "openai"', b'dialect = "anthropic"'),
    lambda raw: raw.replace(b'[router.model_routes]', b'[router]\nrelay_timeout = 99\n[router.model_routes]'),
])
def test_restart_only_fields_reject_before_mutation(manager, change):
    with pytest.raises(updates.RouteUpdateError, match="restart_required"):
        manager.preview(change(configuration()))
    assert not manager.routing.holds and manager.status()["route_revision"] == 0


def test_rollback_is_a_new_revision(manager):
    apply(manager, configuration(selected="b"))
    preview = manager.rollback(0)
    result = manager.apply(preview["preview_id"], confirm=True)
    assert result["route_revision"] == 2
    assert manager.routing.snapshot.config.model_routes["llm.primary"] == "a"


def test_crash_after_alias_commit_reconciles_committed_target(manager, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("publication fault")
    monkeypatch.setattr(manager.routing, "publish_route_runtime", fail)
    with pytest.raises(RuntimeError, match="publication"):
        apply(manager, configuration(selected="b"))
    assert manager.status()["route_revision"] == 1
    hold = next(iter(manager.routing.holds.values()))
    assert hold.tiers == () and hold.aliases == ("llm.primary",)
    manager.close()
    restored = updates.RouteUpdateManager(Runtime(configuration()), configuration(), manager.path)
    try:
        restored.restore()
        assert restored.routing.snapshot.config.model_routes["llm.primary"] == "b"
        assert not restored.routing.holds and restored.status()["route_revision"] == 1
    finally:
        restored.close()


def test_readmission_durable_cleanup_failure_does_not_rehold(manager, monkeypatch):
    original = updates._write_state
    def fail_cleanup(path, value, *, expected):
        if value["operation"]["phase"] == "complete":
            raise OSError("cleanup fault")
        original(path, value, expected=expected)
    monkeypatch.setattr(updates, "_write_state", fail_cleanup)
    with pytest.raises(updates.RouteUpdateError, match="reconciliation"):
        apply(manager, configuration(model="replacement"))
    assert not manager.routing.holds
    assert json.loads(manager.path.read_text())["operation"]["phase"] == "readmitted"
    monkeypatch.setattr(updates, "_write_state", original)
    preview = manager.resume(manager.status()["transaction_id"])
    assert manager.apply(preview["preview_id"], confirm=True)["route_revision"] == 1


@pytest.mark.parametrize("fault", ["missing", "corrupt", "permissions", "symlink", "base_drift"])
def test_invalid_authority_fails_before_admission(tmp_path, fault):
    raw = configuration()
    path = tmp_path / "routes.json"
    updates.initialize_route_state(raw, path)
    if fault == "missing":
        path.unlink()
    elif fault == "corrupt":
        path.write_text("{")
    elif fault == "permissions":
        path.chmod(0o644)
    elif fault == "symlink":
        target = tmp_path / "other.json"
        path.rename(target)
        path.symlink_to(target)
    else:
        raw += b"\n# changed bootstrap bytes\n"
    value = updates.RouteUpdateManager(Runtime(raw), raw, path)
    with pytest.raises(updates.RouteUpdateError, match="state_unavailable"):
        value.restore()
    assert not value.routing.events


def test_single_authority_lock_survives_atomic_replace(manager):
    apply(manager, configuration(selected="b"))
    contender = updates.RouteUpdateManager(Runtime(configuration()), configuration(), manager.path)
    with pytest.raises(updates.RouteUpdateError, match="unavailable"):
        contender.restore()


def test_deep_freeze_detaches_metadata():
    raw = configuration(extra='params = { capabilities = { modalities = ["text"] } }')
    config = updates.freeze_config(load_bytes(raw))
    with pytest.raises(TypeError):
        config.tier("a").params["capabilities"]["modalities"] = ("image",)
    assert config.tier("a").params["capabilities"]["modalities"] == ("text",)


def test_capacity_gpu_roles_survives_an_unrelated_hot_update(tmp_path):
    raw = configuration(extra='params = { capacity = { gpu_roles = ["gpu-a", "gpu-b"] } }')
    path = tmp_path / "routes.json"
    updates.initialize_route_state(raw, path)
    manager = updates.RouteUpdateManager(Runtime(raw), raw, path)
    try:
        manager.restore()
        result = apply(manager, raw.replace(b"max_concurrency = 1", b"max_concurrency = 2", 1))
        assert result["route_revision"] == 1
        roles = manager.routing.snapshot.config.tier("a").params["capacity"]["gpu_roles"]
        assert roles == ("gpu-a", "gpu-b")
        with pytest.raises(TypeError):
            manager.routing.snapshot.config.tier("a").params["capacity"]["gpu_roles"] = ()
        state = json.loads(path.read_text())
        assert state["projection"] == updates.route_projection(manager.routing.snapshot.config)
    finally:
        manager.close()


@pytest.mark.parametrize(("extra", "error"), [
    ('params = { capacity = { unsupported = 1 } }', "route_metadata_invalid"),
    ('params = { capacity = { gpu_roles = ["gpu-a\\n"] } }', "route_control_character"),
])
def test_capacity_metadata_rejects_unknown_keys_and_control_characters_before_hold(manager, extra, error):
    candidate = configuration(extra=extra).replace(b"max_concurrency = 1", b"max_concurrency = 2", 1)
    with pytest.raises(updates.RouteUpdateError, match=error):
        manager.preview(candidate)
    assert not manager.routing.holds and manager.status()["route_revision"] == 0


def test_initialize_reconciles_lost_directory_sync_and_is_exactly_idempotent(tmp_path, monkeypatch):
    original = updates._sync_directory
    calls = []
    def lose_once(path):
        calls.append(path)
        if len(calls) == 1:
            raise OSError("lost directory sync")
        original(path)
    monkeypatch.setattr(updates, "_sync_directory", lose_once)
    path = tmp_path / "routes.json"
    assert updates.initialize_route_state(configuration(), path)["route_revision"] == 0
    assert updates.initialize_route_state(configuration(), path)["route_revision"] == 0
    with pytest.raises(updates.RouteUpdateError, match="already_initialized"):
        updates.initialize_route_state(configuration(selected="b"), path)


def test_revision_zero_cannot_claim_different_routes(manager):
    manager.close()
    value = json.loads(manager.path.read_text())
    config = load_bytes(configuration(selected="b"))
    value["projection"] = updates.route_projection(config)
    value["effective_route_sha256"] = updates.route_digest(config)
    manager.path.write_text(json.dumps(value))
    restored = updates.RouteUpdateManager(Runtime(configuration()), configuration(), manager.path)
    with pytest.raises(updates.RouteUpdateError, match="unavailable"):
        restored.restore()
    assert not restored.routing.events


def test_completed_restore_never_rewrites_authority(manager, monkeypatch):
    apply(manager, configuration(selected="b"))
    manager.close()
    original = manager.path.read_bytes()
    monkeypatch.setattr(updates, "_write_state", lambda *a, **kw: pytest.fail("completed state was rewritten"))
    restored = updates.RouteUpdateManager(Runtime(configuration()), configuration(), manager.path)
    try:
        restored.restore()
        assert not restored.routing.holds
        assert manager.path.read_bytes() == original
    finally:
        restored.close()


@pytest.mark.parametrize("route_path", ["/protected/policy", "/protected/./policy", "/protected/policy.lock"])
def test_route_authority_cannot_alias_policy_or_lock(route_path):
    from anvil_serving.router.config import ConfigError
    raw = configuration().replace(b'[server]', f'[server]\nroute_state_path = "{route_path}"\nauthorization_policy_path = "/protected/policy"'.encode())
    with pytest.raises(ConfigError, match="distinct"):
        load_bytes(raw)


def test_preview_checks_complete_authority_envelope_before_preparation(tmp_path):
    extra = 'params = { custom = "' + 'x' * 350_000 + '" }'
    raw = configuration(extra=extra)
    path = tmp_path / "routes.json"
    updates.initialize_route_state(raw, path)
    manager = updates.RouteUpdateManager(Runtime(raw), raw, path)
    try:
        manager.restore()
        with pytest.raises(updates.RouteUpdateError, match="state_too_large"):
            manager.preview(configuration(selected="b", extra=extra))
        assert not manager.routing.holds
    finally:
        manager.close()


def test_applied_noops_do_not_consume_preview_slots(manager):
    for _ in range(10):
        assert apply(manager, configuration())["no_op"]


def test_prepare_rejects_shared_nonchat_endpoint(tmp_path):
    raw = configuration() + b'''\n[[router.purpose_models]]
id = "embedding"
kind = "embedding"
model = "embedding"
base_url = "http://127.0.0.1:30001/v1"
'''
    path = tmp_path / "routes.json"
    updates.initialize_route_state(raw, path)
    manager = updates.RouteUpdateManager(Runtime(raw), raw, path)
    try:
        manager.restore()
        with pytest.raises(updates.RouteUpdateError, match="shared_owner"):
            manager.preview(raw.replace(b'model = "model-a"', b'model = "replacement"'))
        assert not manager.routing.holds and manager.status()["route_revision"] == 0
    finally:
        manager.close()


def test_tier_replacement_rejects_shared_realtime_listener(tmp_path):
    realtime = b'''\n[[router.realtime_routes]]
id = "voice"
base_url = "http://127.0.0.1:30001/v1"
auth_env = "VOICE_TOKEN"
default = true
'''
    raw = configuration() + realtime
    candidate = raw.replace(b'model = "model-a"', b'model = "replacement"')
    path = tmp_path / "routes.json"
    updates.initialize_route_state(raw, path)
    manager = updates.RouteUpdateManager(Runtime(raw), raw, path)
    try:
        manager.restore()
        with pytest.raises(updates.RouteUpdateError, match="shared_owner"):
            manager.preview(candidate)
        assert not manager.routing.holds and manager.status()["route_revision"] == 0
    finally:
        manager.close()


def test_tier_replacement_allows_distinct_realtime_listener(tmp_path):
    raw = configuration() + b'''\n[[router.realtime_routes]]
id = "voice"
base_url = "http://127.0.0.1:8765/v1"
auth_env = "VOICE_TOKEN"
default = true
'''
    candidate = raw.replace(b'model = "model-a"', b'model = "replacement"')
    path = tmp_path / "routes.json"
    updates.initialize_route_state(raw, path)
    manager = updates.RouteUpdateManager(Runtime(raw), raw, path)
    try:
        manager.restore()
        assert apply(manager, candidate)["route_revision"] == 1
        assert manager.routing.snapshot.config.tier("a").model == "replacement"
    finally:
        manager.close()


@pytest.mark.parametrize("phase", ["committed", "readmitted", "complete"])
@pytest.mark.parametrize("failed_reads", [1, 2])
def test_installed_write_with_uncertain_readback_recovers_in_process(manager, monkeypatch, phase, failed_reads):
    write, read = updates._write_state, updates._read_state
    remaining = [0]
    injected = [False]
    def interrupted_write(path, value, *, expected):
        write(path, value, expected=expected)
        if value["operation"]["phase"] == phase and not injected[0]:
            injected[0] = True
            remaining[0] = failed_reads
            raise OSError("lost write receipt")
    def failed_read(path):
        if remaining[0]:
            remaining[0] -= 1
            raise OSError("transient read fault")
        return read(path)
    monkeypatch.setattr(updates, "_write_state", interrupted_write)
    monkeypatch.setattr(updates, "_read_state", failed_read)
    preview = manager.preview(configuration(selected="b"))
    with pytest.raises(updates.RouteUpdateError, match="reconciliation"):
        manager.apply(preview["preview_id"], confirm=True)
    transaction = manager.status()["transaction_id"]
    assert transaction is not None
    if phase == "complete":
        assert manager.apply(preview["preview_id"], confirm=True)["route_revision"] == 1
    else:
        resumed = manager.resume(transaction)
        assert manager.apply(resumed["preview_id"], confirm=True)["route_revision"] == 1
    assert manager.routing.snapshot.config.model_routes["llm.primary"] == "b"
    assert not manager.routing.holds


@pytest.mark.parametrize("restart", [False, True])
def test_held_committed_revision_can_rollback_without_orphaned_hold(manager, restart):
    manager.routing.ready = False
    with pytest.raises(updates.RouteUpdateError, match="identity"):
        apply(manager, configuration(model="replacement"))
    original = manager
    if restart:
        original.close()
        manager = updates.RouteUpdateManager(Runtime(configuration()), configuration(), original.path)
        manager.restore()
    try:
        manager.routing.ready = True
        preview = manager.rollback(0)
        result = manager.apply(preview["preview_id"], confirm=True)
        assert result["route_revision"] == 2
        assert manager.routing.snapshot.config.tier("a").model == "model-a"
        assert not manager.routing.holds
    finally:
        if restart:
            manager.close()


def test_older_operation_id_cannot_replay_after_next_commit(manager):
    first = manager.preview(configuration(selected="b"))
    manager.apply(first["preview_id"], confirm=True)
    apply(manager, configuration())
    with pytest.raises(updates.RouteUpdateError, match="preview_expired"):
        manager.apply(first["preview_id"], confirm=True)
    assert manager.status()["route_revision"] == 2


def test_identity_text_bounds_fail_at_configuration_load():
    from anvil_serving.router.config import ConfigError
    for raw in (configuration(model="x" * 4097), configuration().replace(b'id = "a"', b'id = "' + b'x' * 4097 + b'"')):
        with pytest.raises(ConfigError, match="4096"):
            load_bytes(raw)


def test_cancel_prepared_update_requires_fresh_original_identity_and_survives_restart(manager):
    prepared = apply(manager, configuration(model="replacement"), prepare_only=True)
    original_id = prepared["transaction_id"]
    preview = manager.rollback(0)
    assert preview["action"] == "cancel_prepared_update"
    manager.routing.ready = False
    with pytest.raises(updates.RouteUpdateError, match="identity"):
        manager.apply(preview["preview_id"], confirm=True)
    assert manager.status()["state"] == "held"
    manager.routing.ready = True
    result = manager.apply(preview["preview_id"], confirm=True)
    assert result["route_revision"] == 0 and result["state"] == "cancelled"
    assert result["transaction_id"] == original_id
    assert not manager.routing.holds
    assert manager.apply(preview["preview_id"], confirm=True) == result
    manager.close()
    restored = updates.RouteUpdateManager(Runtime(configuration()), configuration(), manager.path)
    try:
        restored.restore()
        assert restored.status()["state"] == "cancelled" and not restored.routing.holds
        assert restored.routing.snapshot.config.tier("a").model == "model-a"
    finally:
        restored.close()


def test_owner_release_preview_cannot_authorize_two_tiers_with_one_receipt(manager):
    candidate = configuration(model="replacement-a").replace(b'model = "model-b"', b'model = "replacement-b"')
    preview = manager.preview(candidate)
    with pytest.raises(updates.RouteUpdateError, match="owner_scope_unsupported"):
        manager.apply(preview["preview_id"], confirm=True, prepare_only=True)
    assert not manager.routing.holds and manager.status()["route_revision"] == 0


def test_prepared_promotion_requires_preview_bound_owner_evidence(manager):
    result = apply(manager, configuration(model="replacement"), prepare_only=True)
    preview = manager.resume(result["transaction_id"])
    with pytest.raises(updates.RouteUpdateError, match="owner_evidence_required"):
        manager.apply(preview["preview_id"], confirm=True)
    assert manager.status()["route_revision"] == 0 and manager.routing.holds
    evidence = {"source": "campaign_activation/v1", "binding_sha256": "a" * 64,
                "container_id": "b" * 64, "served_model": "replacement"}
    preview = manager.resume(result["transaction_id"], owner_evidence=evidence)
    evidence["container_id"] = "c" * 64
    result = manager.apply(preview["preview_id"], confirm=True)
    assert result["owner_evidence"]["container_id"] == "b" * 64
    assert result["artifact_identity_verified"] is False


def test_target_side_shared_endpoint_fails_at_preview(manager):
    candidate = configuration(model="model-b").replace(b"30001/v1", b"30002/v1")
    with pytest.raises(updates.RouteUpdateError, match="shared_owner"):
        manager.preview(candidate)
    assert not manager.routing.holds


def test_close_keeps_authority_lock_until_inflight_mutation_finishes(manager, monkeypatch):
    entered, release, close_started = threading.Event(), threading.Event(), threading.Event()
    errors = []
    def wait_for_release(hold, timeout):
        entered.set()
        assert release.wait(5)
        return {"drained": True}
    monkeypatch.setattr(manager.routing, "wait_route_update_drain", wait_for_release)
    preview = manager.preview(configuration(model="replacement"))
    def apply_operation():
        try:
            manager.apply(preview["preview_id"], confirm=True)
        except Exception as error:
            errors.append(error)
    def close_manager():
        close_started.set()
        manager.close()
    mutation = threading.Thread(target=apply_operation)
    closing = threading.Thread(target=close_manager)
    mutation.start()
    assert entered.wait(5)
    closing.start()
    assert close_started.wait(5)
    successor = updates.RouteUpdateManager(Runtime(configuration()), configuration(), manager.path)
    try:
        with pytest.raises(updates.RouteUpdateError, match="unavailable"):
            successor.restore()
        assert closing.is_alive()
    finally:
        release.set()
        mutation.join(5)
        closing.join(5)
    assert not errors and not mutation.is_alive() and not closing.is_alive()
    try:
        successor.restore()
        assert successor.status()["route_revision"] == 1
    finally:
        successor.close()


@pytest.fixture
def legacy_authority(tmp_path):
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/router-legacy-route-state.json").read_text())
    def restore(phase):
        raw = fixture["base_config"].encode()
        state = fixture["states"][phase]
        path = tmp_path / "legacy.json"
        path.write_text(json.dumps(state))
        path.chmod(0o600)
        manager = updates.RouteUpdateManager(Runtime(raw), raw, path)
        return manager, raw, state
    return restore


@pytest.mark.parametrize("phase", ["revision_zero", "complete", "prepared", "committed", "readmitted",
                                   "alias_prepared", "alias_committed"])
def test_legacy_restore_and_resume_preserve_frozen_projection_identity(legacy_authority, phase):
    manager, raw, state = legacy_authority(phase)
    original = manager.path.read_bytes()
    try:
        manager.restore()
        assert manager.path.read_bytes() == original
        assert manager.routing.snapshot.route_revision == state["route_revision"]
        assert manager.routing.snapshot.effective_route_sha256 == state["effective_route_sha256"]
        assert manager.routing.snapshot.config.tier("a").extra_body == {"reasoning_effort": "medium"}
        if phase not in {"revision_zero", "complete"}:
            evidence = {"source": "campaign_activation/v1", "binding_sha256": "a" * 64,
                        "container_id": "b" * 64, "served_model": "fourth"}
            if phase.startswith("alias_"):
                evidence = None
                assert manager.routing.holds
            preview = manager.resume(state["operation"]["transaction_id"], owner_evidence=evidence)
            assert preview["candidate_sha256"] == state["operation"]["candidate_sha256"]
            result = manager.apply(preview["preview_id"], confirm=True)
            assert result["route_revision"] == 4
            assert result["effective_route_sha256"] == state["operation"]["candidate_sha256"]
    finally:
        manager.close()


def test_hot_reasoning_override_removal_preserves_caller_choice_and_restart(legacy_authority):
    from anvil_serving.router.backends.relay import RelayBackend
    manager, raw, original = legacy_authority("complete")
    try:
        manager.restore()
        old_backend = RelayBackend(manager.routing.snapshot.config.tier("a"))
        candidate = raw.replace(b'reasoning_effort = "medium"', b'').replace(
            b'temperature = 1.0, top_p = 0.95', b'temperature = 0.6, top_p = 0.95, reasoning_effort = "max"')
        result = apply(manager, candidate)
        assert result["route_revision"] == 4
        backend = RelayBackend(manager.routing.snapshot.config.tier("a"))
        assert backend._apply_tier_extra_body({}) == {"reasoning_effort": "max", "temperature": 0.6, "top_p": 0.95}
        assert backend._apply_tier_extra_body({"reasoning_effort": "low"})["reasoning_effort"] == "low"
        assert old_backend._apply_tier_extra_body({"reasoning_effort": "low"})["reasoning_effort"] == "medium"
        state = json.loads(manager.path.read_text())
        assert state["schema"] == "router-route-state/v2"
        assert state["projection"]["schema"] == "router-route-projection/v2"
        assert state["previous"]["projection"] == original["projection"]
        assert state["previous"]["effective_route_sha256"] == original["effective_route_sha256"]
    finally:
        manager.close()
    restored = updates.RouteUpdateManager(Runtime(raw), raw, manager.path)
    try:
        restored.restore()
        assert restored.status()["effective_route_sha256"] == result["effective_route_sha256"]
        assert restored.routing.snapshot.config.tier("a").extra_body_defaults["reasoning_effort"] == "max"
        preview = restored.rollback(3)
        assert restored.apply(preview["preview_id"], confirm=True)["route_revision"] == 5
        assert restored.routing.snapshot.config.tier("a").extra_body["reasoning_effort"] == "medium"
    finally:
        restored.close()


@pytest.mark.parametrize("field", ["extra_body", "extra_body_defaults"])
def test_hot_request_settings_cannot_change_identity_or_protocol(manager, field):
    for entry in ['model = "other"', 'messages = []', 'stream = false', 'chat_template_kwargs = {}']:
        with pytest.raises(updates.RouteUpdateError, match="request_setting_restart_required"):
            manager.preview(configuration(extra=f'{field} = {{ {entry} }}'))
    assert not manager._previews and not manager.routing.holds
    assert manager.status()["route_revision"] == 0


@pytest.mark.parametrize("entry", ['reasoning_effort = "max\\r\\n"', 'temperature = nan', 'top_p = inf',
                                   'reasoning_effort = { bad = true }', 'temperature = "hot"',
                                   'temperature = true', 'temperature = 2.1', 'top_p = -1', 'top_p = 0'])
def test_hot_request_settings_reject_control_characters_and_nonfinite_values(manager, entry):
    for field in ("extra_body", "extra_body_defaults"):
        with pytest.raises(updates.RouteUpdateError, match="route_control_character|route_.*invalid"):
            manager.preview(configuration(extra=f'{field} = {{ {entry} }}'))
    assert not manager._previews and not manager.routing.holds


def test_hot_reasoning_setting_must_match_declared_supported_efforts(manager):
    candidate = configuration(extra='extra_body_defaults = { reasoning_effort = "medium" }\n'
        'params = { capabilities = { compat = { supportedReasoningEfforts = ["max", "high", "low"] } } }')
    with pytest.raises(updates.RouteUpdateError, match="route_request_setting_invalid"):
        manager.preview(candidate)
    assert not manager._previews and not manager.routing.holds


@pytest.mark.parametrize("supported", ['3', '"max"', '{ max = true }', '["max", "max"]', '["", "max"]'])
def test_hot_reasoning_setting_rejects_malformed_effort_metadata(manager, supported):
    candidate = configuration(extra='extra_body_defaults = { reasoning_effort = "max" }\n'
        f'params = {{ capabilities = {{ compat = {{ supportedReasoningEfforts = {supported} }} }} }}')
    with pytest.raises(updates.RouteUpdateError, match="route_request_setting_invalid"):
        manager.preview(candidate)
    assert not manager._previews and not manager.routing.holds


def test_nonfinite_unlisted_body_value_is_a_controlled_refusal(manager):
    with pytest.raises(updates.RouteUpdateError, match="route_metadata_invalid"):
        manager.preview(configuration(extra='extra_body = { custom = { nested = nan } }'))
    assert not manager._previews and not manager.routing.holds


@pytest.mark.parametrize("fault", ["legacy_with_new_projection", "unmarked_body", "partial_body", "unknown_schema"])
def test_mixed_projection_formats_fail_closed_without_rewrite(legacy_authority, fault):
    manager, raw, state = legacy_authority("revision_zero")
    if fault == "legacy_with_new_projection":
        state["projection"] = updates.route_projection(load_bytes(raw))
    elif fault == "unmarked_body":
        state["projection"]["tiers"]["a"]["extra_body"] = {}
    else:
        state["schema"] = "router-route-state/v2"
        state["projection"] = updates.route_projection(load_bytes(raw))
        if fault == "partial_body":
            del state["projection"]["tiers"]["a"]["extra_body_defaults"]
        else:
            state["projection"]["schema"] = "unknown"
    state["effective_route_sha256"] = updates._digest(state["projection"])
    manager.path.write_text(json.dumps(state))
    original = manager.path.read_bytes()
    with pytest.raises(updates.RouteUpdateError, match="state_unavailable"):
        manager.restore()
    assert manager.path.read_bytes() == original and not manager.routing.events


def realtime_configuration(*route_ids, cap=None, memory=()):
    raw = memory_configuration(*memory)
    if cap is not None:
        raw = raw.replace(b"[router.model_routes]", f"[router]\nrealtime_max_concurrency = {cap}\n[router.model_routes]".encode(), 1)
    for index, route_id in enumerate(route_ids):
        raw += f'''\n[[router.realtime_routes]]
id = "{route_id}"
base_url = "http://127.0.0.1:{8765 + index}/v1"
auth_env = "VOICE_TOKEN"
default = {"true" if index == 0 else "false"}
'''.encode()
    return raw


def test_realtime_route_rebase_preserves_route_authority_and_reverses(tmp_path):
    old = realtime_configuration()
    path = tmp_path / "routes.json"
    updates.initialize_route_state(old, path)
    before = json.loads(path.read_text())
    new = realtime_configuration("voice-proxy", "spare", cap=2)
    applied = updates.migrate_route_state_base_config(
        old, new, path, expected_old_config_sha256=sha256(old), expected_new_config_sha256=sha256(new),
        expected_state_sha256=sha256(path.read_bytes()), apply=True,
    )
    assert applied["direction"] == "realtime" and applied["realtime_route_count"] == 2
    after = json.loads(path.read_text())
    assert after["base_config_sha256"] == sha256(new)
    assert {k: v for k, v in after.items() if k != "base_config_sha256"} == {
        k: v for k, v in before.items() if k != "base_config_sha256"}
    reverse = updates.migrate_route_state_base_config(
        new, old, path, expected_old_config_sha256=sha256(new), expected_new_config_sha256=sha256(old),
        expected_state_sha256=sha256(path.read_bytes()), apply=True,
    )
    assert reverse["realtime_route_count"] == 0 and json.loads(path.read_text()) == before


def test_realtime_route_rebase_refuses_mixed_or_unrelated_changes(tmp_path):
    old = realtime_configuration()
    path = tmp_path / "routes.json"
    updates.initialize_route_state(old, path)
    mixed = realtime_configuration("voice-proxy", memory=[("memory.alpha", "device_a", "bank_a")])
    unrelated = realtime_configuration("voice-proxy").replace(b"context_limit = ", b"context_limit = 1", 1)
    for candidate in (mixed, unrelated):
        assert candidate != old
        with pytest.raises(updates.RouteUpdateError) as raised:
            updates.migrate_route_state_base_config(
                old, candidate, path, expected_old_config_sha256=sha256(old),
                expected_new_config_sha256=sha256(candidate),
                expected_state_sha256=sha256(path.read_bytes()), apply=False,
            )
        assert raised.value.code == "route_realtime_migration_restart_required"


def audio_configuration(*routes, max_concurrency=None, max_input_bytes=None, max_output_bytes=None, max_text_chars=None, memory=(), realtime=()):
    raw = realtime_configuration(*realtime, memory=memory)
    extra = []
    if max_concurrency is not None:
        extra.append(f"audio_max_concurrency = {max_concurrency}")
    if max_input_bytes is not None:
        extra.append(f"audio_max_input_bytes = {max_input_bytes}")
    if max_output_bytes is not None:
        extra.append(f"audio_max_output_bytes = {max_output_bytes}")
    if max_text_chars is not None:
        extra.append(f"audio_max_text_chars = {max_text_chars}")
    if extra:
        raw = raw.replace(
            b"[router.model_routes]",
            ("[router]\n" + "\n".join(extra) + "\n[router.model_routes]").encode(),
            1,
        )
    for index, (route_id, purpose, base_url) in enumerate(routes):
        sample_rate = 'source_sample_rate = 24000\n' if purpose == 'tts' else ''
        raw += f'''\n[[router.audio_routes]]
id = "{route_id}"
purpose = "{purpose}"
model = "audio-model-{index}"
base_url = "{base_url}"
{sample_rate}default = true
'''.encode()
    return raw


def test_audio_route_rebase_preserves_route_authority_and_reverses(tmp_path):
    old = audio_configuration(
        ("audio-stt", "stt", "http://100.64.0.10:30110/v1"),
        ("audio-tts", "tts", "http://100.64.0.10:30111/v1"),
    )
    path = tmp_path / "routes.json"
    updates.initialize_route_state(old, path)
    manager = updates.RouteUpdateManager(Runtime(old), old, path)
    try:
        manager.restore()
        apply(manager, old.replace(b'"llm.primary" = "a"', b'"llm.primary" = "b"'))
    finally:
        manager.close()
    before = json.loads(path.read_text())
    assert before["route_revision"] == 1 and before["operation"]["phase"] == "complete"
    new = audio_configuration(
        ("audio-stt", "stt", "http://100.64.0.20:30110/v1"),
        ("audio-tts", "tts", "http://100.64.0.20:30111/v1"),
        max_concurrency=8,
        max_input_bytes=2 * 1024 * 1024,
        max_output_bytes=4 * 1024 * 1024,
        max_text_chars=2048,
    )
    applied = updates.migrate_route_state_base_config(
        old, new, path, expected_old_config_sha256=sha256(old),
        expected_new_config_sha256=sha256(new),
        expected_state_sha256=sha256(path.read_bytes()), apply=True,
    )
    assert applied["direction"] == "audio" and applied["audio_route_count"] == 2
    after = json.loads(path.read_text())
    assert after["base_config_sha256"] == sha256(new)
    assert {k: v for k, v in after.items() if k != "base_config_sha256"} == {
        k: v for k, v in before.items() if k != "base_config_sha256"
    }
    reverse = updates.migrate_route_state_base_config(
        new, old, path, expected_old_config_sha256=sha256(new),
        expected_new_config_sha256=sha256(old),
        expected_state_sha256=sha256(path.read_bytes()), apply=True,
    )
    assert reverse["direction"] == "audio" and json.loads(path.read_text()) == before


def test_audio_route_rebase_refuses_mixed_unrelated_or_pending(tmp_path):
    old = audio_configuration(("audio-stt", "stt", "http://100.64.0.10:30110/v1"))
    path = tmp_path / "routes.json"
    updates.initialize_route_state(old, path)
    mixed_memory = audio_configuration(
        ("audio-stt", "stt", "http://100.64.0.20:30110/v1"),
        memory=[("memory.alpha", "device_a", "bank_a")],
    )
    mixed_realtime = audio_configuration(
        ("audio-stt", "stt", "http://100.64.0.20:30110/v1"),
        realtime=["voice-proxy"],
    )
    unrelated = audio_configuration(
        ("audio-stt", "stt", "http://100.64.0.20:30110/v1"),
    ).replace(b"context_limit = ", b"context_limit = 1", 1)
    for candidate, expected_code in (
        (mixed_memory, "route_audio_migration_restart_required"),
        (mixed_realtime, "route_realtime_migration_restart_required"),
        (unrelated, "route_audio_migration_restart_required"),
    ):
        with pytest.raises(updates.RouteUpdateError) as raised:
            updates.migrate_route_state_base_config(
                old, candidate, path, expected_old_config_sha256=sha256(old),
                expected_new_config_sha256=sha256(candidate),
                expected_state_sha256=sha256(path.read_bytes()), apply=False,
            )
        assert raised.value.code == expected_code
    manager = updates.RouteUpdateManager(Runtime(old), old, path)
    try:
        manager.restore()
        manager.routing.drained = False
        with pytest.raises(updates.RouteUpdateError, match="drain_timeout"):
            apply(manager, old.replace(b'model = "model-a"', b'model = "replacement"'))
    finally:
        manager.close()
    new = audio_configuration(("audio-stt", "stt", "http://100.64.0.20:30110/v1"))
    with pytest.raises(updates.RouteUpdateError, match="transaction_pending"):
        updates.migrate_route_state_base_config(
            old, new, path, expected_old_config_sha256=sha256(old),
            expected_new_config_sha256=sha256(new),
            expected_state_sha256=sha256(path.read_bytes()), apply=False,
        )


def test_stopped_rebase_removes_one_prefill_endpoint_and_preserves_hot_projection(tmp_path):
    old = configuration(extra=PREFILL_DECLARATION)
    new = configuration()
    path = tmp_path / "routes.json"
    updates.initialize_route_state(old, path)
    manager = updates.RouteUpdateManager(Runtime(old), old, path)
    try:
        manager.restore()
        apply(manager, configuration(model="promoted", extra=PREFILL_DECLARATION))
    finally:
        manager.close()
    before = json.loads(path.read_bytes())

    def migrate(source, candidate, *, apply_change=False):
        return updates.migrate_route_state_base_config(
            source, candidate, path,
            expected_old_config_sha256=sha256(source),
            expected_new_config_sha256=sha256(candidate),
            expected_state_sha256=sha256(path.read_bytes()), apply=apply_change,
        )

    for candidate in (new.replace(b"MODEL_TOKEN", b"OTHER_TOKEN", 1),
                      old.replace(b":30003", b":30004", 1),
                      new.replace(b'auth_env = "ROUTER_TOKEN"', b'auth_env = "ANOTHER_TOKEN"')):
        with pytest.raises(updates.RouteUpdateError):
            migrate(old, candidate, apply_change=True)
        assert json.loads(path.read_bytes()) == before
    assert migrate(old, new)["direction"] == "remove_prefill_offload"
    assert json.loads(path.read_bytes()) == before
    assert migrate(old, new, apply_change=True)["tier_id"] == "a"
    assert json.loads(path.read_bytes()) == {**before, "base_config_sha256": sha256(new)}
    with pytest.raises(updates.RouteUpdateError):
        migrate(new, old, apply_change=True)
    runtime = Runtime(new)
    manager = updates.RouteUpdateManager(runtime, new, path)
    try:
        manager.restore()
        tier = next(t for t in runtime.snapshot.config.tiers if t.id == "a")
        assert tier.model == "promoted" and tier.prefill_offload is None
    finally:
        manager.close()


def test_stopped_removal_preserves_state_when_disabled_declaration_is_retained(tmp_path):
    old = configuration(extra=PREFILL_DECLARATION + "\nenabled = false")
    new = configuration()
    path = tmp_path / "routes.json"
    updates.initialize_route_state(old, path)
    before = path.read_bytes()
    with pytest.raises(updates.RouteUpdateError, match="route_prefill_declaration_required"):
        updates.migrate_route_state_base_config(
            old, new, path, expected_old_config_sha256=sha256(old), expected_new_config_sha256=sha256(new),
            expected_state_sha256=sha256(before), apply=True)
    assert path.read_bytes() == before


def test_workflow_only_rebase_add_update_and_reverse_preserves_history(tmp_path):
    route = ('memory.alpha', 'device_a', 'bank_a')
    old = memory_configuration(route) + MEMORY_POLICY
    added = old + b'workflow_directory="/run/anvil-workflows"\n'
    binding = (b'bot_workflows=[{bot_subject="bot:one",source_bank="bot-bank",reviewer_subject="human:'
               + b'a' * 64 + b'",target_bank="human-bank"}]\n')
    updated = added + binding
    changed_binding = updated.replace(b'target_bank="human-bank"', b'target_bank="other-bank"')
    path = tmp_path / 'routes.json'
    updates.initialize_route_state(old, path)
    original = json.loads(path.read_bytes())
    for before, after in ((old, added), (added, updated), (updated, changed_binding),
                          (changed_binding, updated), (updated, added), (added, old)):
        result = updates.migrate_route_state_base_config(before, after, path,
            expected_old_config_sha256=sha256(before), expected_new_config_sha256=sha256(after),
            expected_state_sha256=sha256(path.read_bytes()), apply=True)
        assert result['direction'] == 'update_memory_workflow'
        assert json.loads(path.read_bytes()) == {**original, 'base_config_sha256': sha256(after)}


@pytest.mark.parametrize('change', ['policy_directory', 'reader_gid', 'workflow_replacement', 'unrelated'])
def test_workflow_rebase_rejects_other_policy_or_router_changes(tmp_path, change):
    old = memory_configuration(('memory.alpha', 'device_a', 'bank_a')) + MEMORY_POLICY + b'workflow_directory="/run/anvil-workflows"\n'
    new = old + (b'bot_workflows=[{bot_subject="bot:one",source_bank="bot-bank",reviewer_subject="human:'
                 + b'a' * 64 + b'",target_bank="human-bank"}]\n')
    if change == 'policy_directory': new = new.replace(b'/protected/policy', b'/protected/other-policy')
    elif change == 'reader_gid': new = new.replace(b'reader_gid = 1234', b'reader_gid = 1235')
    elif change == 'workflow_replacement': new = new.replace(b'/run/anvil-workflows', b'/run/other-workflows')
    else: new = new.replace(b'memory.alpha', b'memory.beta')
    path = tmp_path / 'routes.json'
    updates.initialize_route_state(old, path)
    with pytest.raises(updates.RouteUpdateError):
        updates.migrate_route_state_base_config(old, new, path,
            expected_old_config_sha256=sha256(old), expected_new_config_sha256=sha256(new),
            expected_state_sha256=sha256(path.read_bytes()), apply=True)
