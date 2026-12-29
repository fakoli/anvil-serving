"""Exercise the real HTTP/router/state seam with independent synthetic serves."""
import http.client
import json
import os
import threading
import time
from pathlib import Path

import pytest

from anvil_serving.router.availability import AvailabilityResult
from anvil_serving.router import route_updates
from anvil_serving.router.admission import RouterAdmission
from anvil_serving.router.config import ConfigError, load_bytes
from anvil_serving.router.model_metadata import build_router_status
from anvil_serving.router.route_updates import initialize_route_state
from anvil_serving.router import serve as serve_module
from anvil_serving.router.serve import build_server
from anvil_serving.router.keys import KeyStore
from anvil_serving.router.usage_store import UsageStore
from tests.router.helpers import StaticBackend, slow_per_server_slots
from tests.router.test_route_state import PREFILL_DECLARATION, Runtime, apply, configuration

pytestmark = pytest.mark.skipif(os.name != "posix", reason="route authority requires POSIX durability")


class ExactIdentity:
    def check(self, tier):
        return AvailabilityResult(True, "ready", "identity_passed", tier.model, tier.model)

    def invalidate(self, tier_id):
        pass


@pytest.fixture
def live_routes(tmp_path):
    state_path = tmp_path / "routes.json"
    raw = configuration().replace(b"[server]", f'[server]\nroute_state_path = "{state_path}"'.encode())
    config_path = tmp_path / "router.toml"
    config_path.write_bytes(raw)
    initialize_route_state(raw, state_path)
    server = build_server(str(config_path), port=0, env={"ROUTER_TOKEN": "test-route-operator"},
                          backends={"a": StaticBackend(["first"]), "b": StaticBackend(["second"])},
                          availability=ExactIdentity())
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield server, raw
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_build_server_restores_prepared_replacement_with_usage_ledger_wired_early(tmp_path, monkeypatch):
    state_path = tmp_path / "routes.json"
    keys_path = tmp_path / "keys.sqlite3"
    admission_path = tmp_path / "admission.json"
    raw = configuration().replace(
        b"[server]", (
            b"[server]\nroute_state_path = " + json.dumps(str(state_path)).encode()
            + b"\napi_keys_path = " + json.dumps(str(keys_path)).encode()
            + b"\nadmission_state_path = " + json.dumps(str(admission_path)).encode()
            + b'\nrouter_owner_id = "fixture"\nrouter_owner_roster = ["fixture"]'
            + b'\nusage_domain_id = "fixture"\nusage_enabled = true'
        ),
    )
    config_path = tmp_path / "router.toml"
    config_path.write_bytes(raw)
    initialize_route_state(raw, state_path)

    # Persist a prepared replacement as the predecessor process would. Its
    # Runtime is only a state writer; the restarted path below is build_server.
    stager = route_updates.RouteUpdateManager(Runtime(raw), raw, state_path)
    try:
        stager.restore()
        preview = stager.preview(raw.replace(b'model = "model-a"', b'model = "replacement"'))
        assert stager.apply(preview["preview_id"], confirm=True, prepare_only=True)["state"] == "held"
    finally:
        stager.close()

    usage = UsageStore(KeyStore.initialize(keys_path))
    usage.migrate()
    owner = RouterAdmission("fixture-revision")
    owner.usage_scope = lambda: object()
    owner.usage_run_id = "fixture-run"
    monkeypatch.setattr(serve_module, "managed_router_admission",
                        lambda _settings, _revision: (owner, usage, owner.usage_run_id))
    server = build_server(
        str(config_path), port=0, env={"ROUTER_TOKEN": "test-route-operator"},
        backends={"a": StaticBackend(["first"]), "b": StaticBackend(["second"])},
        availability=ExactIdentity(),
    )
    try:
        assert server.anvil_route_manager.status()["state"] == "held"
    finally:
        server.server_close()


def request(server, path, body=None, *, token="test-route-operator"):
    connection = http.client.HTTPConnection(*server.server_address, timeout=5)
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    try:
        connection.request("GET" if body is None else "POST", path,
                           None if body is None else json.dumps(body), headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def test_http_alias_apply_preserves_boot_identity_and_changes_new_requests(live_routes):
    server, raw = live_routes
    status, before = request(server, "/v1/router/status")
    assert status == 200
    chat = {"model": "llm.primary", "messages": [{"role": "user", "content": "hello"}], "stream": False}
    status, response = request(server, "/v1/chat/completions", chat)
    assert status == 200 and response["choices"][0]["message"]["content"] == "first"
    candidate = raw.replace(b'"llm.primary" = "a"', b'"llm.primary" = "b"')
    status, preview = request(server, "/v1/router/routes/preview", {"config": candidate.decode()})
    assert status == 200 and preview["mode"] == "alias_only"
    status, result = request(server, "/v1/router/routes/apply", {"preview_id": preview["preview_id"], "confirm": True})
    assert status == 200 and result["route_revision"] == 1
    status, response = request(server, "/v1/chat/completions", chat)
    assert status == 200 and response["choices"][0]["message"]["content"] == "second"
    _, after = request(server, "/v1/router/status")
    assert after["config_sha256"] == before["config_sha256"]
    assert after["route_revision"] == 1 and after["effective_route_sha256"] != before["effective_route_sha256"]
    _, capabilities = request(server, "/v1/models/capabilities")
    assert (capabilities["route_revision"], capabilities["effective_route_sha256"]) == (
        after["route_revision"], after["effective_route_sha256"])


def test_http_auth_confirmation_and_body_boundaries(live_routes):
    server, raw = live_routes
    for path, body in (("/v1/router/routes/status", None), ("/v1/router/routes/preview", {"config": raw.decode()})):
        assert request(server, path, body, token=None)[0] == 401
    assert request(server, "/v1/router/routes/preview", {"config_path": "/private/path"})[0] == 400
    assert request(server, "/v1/router/routes/apply", {"preview_id": [], "confirm": True})[0] == 400
    status, preview = request(server, "/v1/router/routes/preview", {"config": raw.decode()})
    assert status == 200
    assert request(server, "/v1/router/routes/apply", {"preview_id": preview["preview_id"], "confirm": "true"})[0] == 400


def test_back_to_back_management_requests_never_see_their_own_busy_slot(live_routes, monkeypatch):
    # A late-scheduled handler thread must not hold the one management slot
    # after the client already has its response: the next request follows at once.
    from anvil_serving.router import front_door

    class SlowRelease:
        def __init__(self):
            self._inner = threading.BoundedSemaphore(1)

        def acquire(self, *args, **kwargs):
            return self._inner.acquire(*args, **kwargs)

        def release(self):
            time.sleep(0.05)
            self._inner.release()

    monkeypatch.setattr(front_door, "_MANAGEMENT_MUTATION_LIMIT", SlowRelease())
    server, raw = live_routes
    candidate = raw.replace(b'"llm.primary" = "a"', b'"llm.primary" = "b"')
    status, preview = request(server, "/v1/router/routes/preview", {"config": candidate.decode()})
    assert status == 200
    status, _ = request(server, "/v1/router/routes/apply", {"preview_id": preview["preview_id"], "confirm": "true"})
    assert status == 400
    status, result = request(server, "/v1/router/routes/apply", {"preview_id": preview["preview_id"], "confirm": True})
    assert status == 200 and result["route_revision"] == 1


def test_duplicate_confirmation_is_rejected_without_consuming_preview(live_routes):
    server, raw = live_routes
    candidate = raw.replace(b'"llm.primary" = "a"', b'"llm.primary" = "b"')
    _, preview = request(server, "/v1/router/routes/preview", {"config": candidate.decode()})
    connection = http.client.HTTPConnection(*server.server_address, timeout=5)
    try:
        connection.request("POST", "/v1/router/routes/apply",
                           '{"preview_id":"' + preview["preview_id"] + '","confirm":false,"confirm":true}',
                           {"Authorization": "Bearer test-route-operator", "Content-Type": "application/json"})
        response = connection.getresponse()
        assert response.status == 400
        response.read()
    finally:
        connection.close()
    _, unchanged = request(server, "/v1/router/routes/status")
    assert unchanged["route_revision"] == 0
    status, applied = request(server, "/v1/router/routes/apply", {"preview_id": preview["preview_id"], "confirm": True})
    assert status == 200 and applied["route_revision"] == 1


@pytest.mark.parametrize("late_release", [False, True])
def test_device_key_is_denied_on_every_route_management_endpoint(tmp_path, monkeypatch, late_release):
    if late_release:
        # The denial and its audit must free their key-store slot before the
        # 403 leaves, so back-to-back denials never see a spurious 503.
        slow_per_server_slots(monkeypatch)
    state_path = tmp_path / "routes.json"
    key_path = tmp_path / "keys.sqlite3"
    raw = configuration().replace(
        b"[server]", f'[server]\nroute_state_path = "{state_path}"\napi_keys_path = "{key_path}"'.encode(),
    )
    config_path = tmp_path / "router.toml"
    config_path.write_bytes(raw)
    initialize_route_state(raw, state_path)
    store = KeyStore.initialize(key_path)
    # A real inference credential has no supported management-path grant.
    _meta, device_key = store.create("device", models=["llm.primary"],
                                     paths=["/v1/chat/completions"], rpm=10)
    server = build_server(str(config_path), port=0, env={"ROUTER_TOKEN": "test-route-operator"},
                          backends={"a": StaticBackend(["first"]), "b": StaticBackend(["second"])},
                          availability=ExactIdentity())
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        for path, body in (("/v1/router/routes/status", None),
                           ("/v1/router/routes/preview", {"config": raw.decode()}),
                           ("/v1/router/routes/apply", {"preview_id": "x", "confirm": True}),
                           ("/v1/router/routes/rollback", {"revision": 0}),
                           ("/v1/router/routes/resume", {"transaction_id": "x"})):
            assert request(server, path, body, token=device_key)[0] == 403
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_active_sse_keeps_old_backend_while_alias_switches_new_requests(live_routes):
    server, raw = live_routes

    class BlockingBackend:
        def __init__(self):
            self.started, self.release = threading.Event(), threading.Event()

        def generate(self, request):
            self.started.set()
            yield "old-one"
            assert self.release.wait(5)
            yield "old-two"

    old = BlockingBackend()
    server.anvil_routing._backends["a"] = old
    server.anvil_routing._active_route_runtime = type(server.anvil_routing._active_route_runtime)(
        0, server.anvil_routing._active_route_runtime.effective_route_sha256,
        server.anvil_routing._active_route_runtime.config,
        {**server.anvil_routing._active_route_runtime.backends, "a": old},
    )
    received = []

    def stream_old():
        conn = http.client.HTTPConnection(*server.server_address, timeout=5)
        try:
            conn.request("POST", "/v1/chat/completions", json.dumps({
                "model": "llm.primary", "messages": [{"role": "user", "content": "hello"}], "stream": True,
            }), {"Authorization": "Bearer test-route-operator", "Content-Type": "application/json"})
            response = conn.getresponse()
            received.append(response.read())
        finally:
            conn.close()

    worker = threading.Thread(target=stream_old, daemon=True)
    worker.start()
    assert old.started.wait(5)
    candidate = raw.replace(b'"llm.primary" = "a"', b'"llm.primary" = "b"')
    status, preview = request(server, "/v1/router/routes/preview", {"config": candidate.decode()})
    assert status == 200 and preview["mode"] == "alias_only"
    assert request(server, "/v1/router/routes/apply", {"preview_id": preview["preview_id"], "confirm": True})[0] == 200
    status, response = request(server, "/v1/chat/completions", {
        "model": "llm.primary", "messages": [{"role": "user", "content": "new"}], "stream": False,
    })
    assert status == 200 and response["choices"][0]["message"]["content"] == "second"
    old.release.set()
    worker.join(5)
    assert not worker.is_alive() and b"old-one" in received[0] and b"old-two" in received[0]


_THINKING_BUDGET_FIELD = 'thinking_budget_field = "thinking_token_budget"'


def test_thinking_budget_field_legacy_digest_and_active_round_trip(tmp_path):
    legacy = load_bytes(configuration())
    raw = configuration(extra=_THINKING_BUDGET_FIELD)
    opted = load_bytes(raw)
    assert "thinking_budget_field" not in route_updates.route_projection(legacy)["tiers"]["a"]
    assert route_updates.route_digest(legacy) != route_updates.route_digest(opted)
    assert (build_router_status(legacy, started_at=0)["config_sha256"]
            != build_router_status(opted, started_at=0)["config_sha256"])
    path = tmp_path / "routes.json"
    initialize_route_state(raw, path)
    manager = route_updates.RouteUpdateManager(Runtime(raw), raw, path)
    try:
        manager.restore()
        apply(manager, configuration(concurrency=2, extra=_THINKING_BUDGET_FIELD))
    finally:
        manager.close()

    restored = route_updates.RouteUpdateManager(Runtime(raw), raw, path)
    try:
        assert restored.restore()["route_revision"] == 1
        tier = restored.routing.snapshot.config.tier("a")
        assert tier.thinking_budget_field == "thinking_token_budget"
        assert tier.max_concurrency == 2
    finally:
        restored.close()


@pytest.mark.parametrize("opted_in", [False, True])
def test_thinking_budget_route_rejects_hot_changes_atomically(tmp_path, opted_in):
    opted = configuration(extra=_THINKING_BUDGET_FIELD)
    raw = opted if opted_in else configuration()
    path = tmp_path / "routes.json"
    initialize_route_state(raw, path)
    manager = route_updates.RouteUpdateManager(Runtime(raw), raw, path)
    try:
        manager.restore()
        original = manager.routing.snapshot
        saved = path.read_bytes()
        candidates = [opted]
        if opted_in:
            candidates = [
                configuration(), configuration(selected="b", extra=_THINKING_BUDGET_FIELD),
                configuration(model="other", extra=_THINKING_BUDGET_FIELD),
                opted.replace(b"30001/v1", b"30009/v1"),
                configuration(extra=_THINKING_BUDGET_FIELD + "\nextra_body = { thinking_budget = -1 }"),
            ]
        for candidate in candidates:
            with pytest.raises(route_updates.RouteUpdateError, match="restart_required|candidate_invalid"):
                manager.preview(candidate)
            assert manager.routing.snapshot == original
            assert not manager.routing.holds
            assert path.read_bytes() == saved
    finally:
        manager.close()


def test_same_endpoint_engine_switch_cannot_inherit_budget_translation():
    for setting in ("", _THINKING_BUDGET_FIELD):
        current = load_bytes(configuration(extra=setting + '\nengine = "flare"'))
        for change in (
            'engine = "sglang"',
            'engine = "flare"\nquantization = "fp8"',
            'engine = "flare"\nparams = { fingerprint = { engine_version = "new" } }',
        ):
            candidate = load_bytes(configuration(extra=setting + "\n" + change))
            if setting:
                with pytest.raises(route_updates.RouteUpdateError, match="route_target_restart_required"):
                    route_updates.validate_change(current, candidate)
            else:
                assert route_updates.validate_change(current, candidate)["tier_ids"] == ["a"]


def test_budget_field_requires_one_fixed_relay():
    direct = configuration(extra=_THINKING_BUDGET_FIELD)
    redirect = b'\n[router.unavailable_redirects]\n"llm.primary" = "llm.anchor_b"\n'
    for candidate in (direct + redirect, configuration(extra=_THINKING_BUDGET_FIELD + "\n" + PREFILL_DECLARATION)):
        with pytest.raises(ConfigError, match="direct routes|fixed local"):
            load_bytes(candidate)


@pytest.mark.parametrize("totals", [{"max_tokens": 16}, {"max_completion_tokens": 16},
                                    {"max_tokens": 16, "max_completion_tokens": 16}])
def test_guide_budget_setting_translates_only_on_the_configured_relay(tmp_path, totals):
    guide = (Path(__file__).resolve().parents[2] / "docs/cli/router.md").read_text(encoding="utf-8")
    section = guide.split("## Set a reasoning limit for a local relay", 1)[1].split("## Live route updates", 1)[0]
    setting = section.split("```toml", 1)[1].split("```", 1)[0].strip()
    assert setting == _THINKING_BUDGET_FIELD
    path = tmp_path / "router.toml"
    base = {"model": "llm.primary", "messages": [{"role": "user", "content": "Solve."}], **totals}

    def restart(extra):
        state = tmp_path / ("opted.json" if extra else "legacy.json")
        raw = configuration(extra=extra).replace(
            b"[server]", f'[server]\nroute_state_path = "{state}"'.encode(),
        )
        if not state.exists():
            initialize_route_state(raw, state)
        path.write_bytes(raw)
        captured = []

        def transport(url, *, data, headers, timeout):
            captured.append(json.loads(data))
            return json.dumps({
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1},
            }).encode()

        server = build_server(str(path), port=0, transport=transport, availability=ExactIdentity(),
                              env={"ROUTER_TOKEN": "test-route-operator", "MODEL_TOKEN": "fixture"})
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            for body in ({**base, "thinking_budget": 4}, base):
                status, response = request(server, "/v1/chat/completions", body)
                assert status == 200 and response["choices"][0]["message"]["content"] == "ok"
            assert len(captured) == 2
            return server.anvil_routing.active_route_snapshot().config, captured
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)

    legacy, (original, plain) = restart("")
    opted, (translated, absent) = restart(setting)
    restored, (rolled_back, restored_plain) = restart("")
    assert restored_plain == absent == plain
    assert rolled_back == original
    assert original["thinking_budget"] == 4 and "thinking_token_budget" not in original
    assert absent["max_tokens"] == 16 and "max_completion_tokens" not in absent
    assert "thinking_budget" not in absent and "thinking_token_budget" not in absent
    assert original == {**absent, "thinking_budget": 4}
    assert translated == {**absent, "thinking_token_budget": 4}
    assert route_updates.route_digest(opted) != route_updates.route_digest(legacy)
    assert route_updates.route_digest(restored) == route_updates.route_digest(legacy)
    assert route_updates.route_projection(restored) == route_updates.route_projection(legacy)
