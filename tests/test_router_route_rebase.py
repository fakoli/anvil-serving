"""The stopped authority rebase only runs through its receipt-bound host gate."""
from contextlib import contextmanager
import hashlib
import os
from types import SimpleNamespace

from anvil_serving import router_manage, router_route_rebase
from anvil_serving.router.container_owner import digest
import pytest


def _arguments():
    return [
        "routes", "rebase", "--old-config", "/protected/old.toml", "--new-config", "/protected/new.toml",
        "--compose", "/protected/successor.yml", "--startup-abort-config", "/protected/abort.json",
        "--current-stop-receipt", "/protected/stop.json", "--helper-image-id", "sha256:" + "b" * 64,
        "--expected-state-sha256", "a" * 64,
    ]


def test_rebase_cli_refuses_implicit_apply_or_preview(capsys):
    assert router_manage.main(_arguments()) == 1
    assert "router route update failed" in capsys.readouterr().err


def test_rebase_host_binds_preview_digest_before_apply(monkeypatch):
    values = {
        "abort_declaration": {"helper_image_id": "sha256:" + "b" * 64, "compose_sha256": "d" * 64},
        "helper_custody": {"helper_image_id": "sha256:" + "e" * 64,
                           "helper_module_sha256": "f" * 64},
        "stopped": {"daemon_id": "daemon", "container_id": "a" * 64, "image_id": "sha256:" + "b" * 64,
                    "finished_at": "2026-11-20T00:00:00Z"},
        "abort_receipt": {"receipt": "abort"}, "current_stop_receipt": {"receipt": "stop"},
        "user": "1000:1000",
        "old_mount": {"type": "bind", "source": "/protected/old.toml", "destination": "/run/old"},
        "new_mount": {"type": "bind", "source": "/protected/new.toml", "destination": "/etc/anvil/config.toml"},
        "route_mount": {"type": "volume", "name": "router-state", "destination": "/var/lib/anvil-router"},
        "old_raw": b"old", "new_raw": b"new", "state_path": "/var/lib/anvil-router/routes.json",
    }
    checks = []
    monkeypatch.setattr(router_route_rebase, "_validated_inputs", lambda **_kwargs: checks.append(1) or values)

    observed = []
    @contextmanager
    def helper(*_args, **_kwargs):
        yield "helper-id", "helper-name", observed.append
    monkeypatch.setattr(router_route_rebase, "_native_container", helper)

    preview = {"applied": False, "state_sha256": "a" * 64, "direction": "add", "memory_route_count": 1,
               "route_revision": 3, "effective_route_sha256": "c" * 64,
               "previous_base_config_sha256": "d" * 64, "base_config_sha256": "e" * 64}
    final = {**preview, "applied": True, "state_sha256": "f" * 64}
    plan = router_route_rebase._plan(preview, values)
    calls = []
    def native(_helper, request):
        calls.append(request)
        return final if request["apply"] else preview

    dry = router_route_rebase.run(old_config="old", new_config="new", compose="compose", env_file=None,
        startup_abort_config="abort", current_stop_receipt="stop", helper_image_id="sha256:" + "e" * 64,
        expected_state_sha256="a" * 64,
        dry_run=True, _native_run=native)
    assert dry == {"applied": False, "dry_run": True, "plan": plan, "plan_sha256": digest(plan)}
    assert calls == [{"expected_old_config_sha256": router_route_rebase._sha256(b"old"),
                      "expected_new_config_sha256": router_route_rebase._sha256(b"new"),
                      "expected_state_sha256": "a" * 64,
                      "state_path": "/var/lib/anvil-router/routes.json", "helper_module_sha256": "f" * 64,
                      "apply": False}]
    assert observed == ["exited"]

    calls.clear(); observed.clear(); checks.clear()
    applied = router_route_rebase.run(old_config="old", new_config="new", compose="compose", env_file=None,
        startup_abort_config="abort", current_stop_receipt="stop", helper_image_id="sha256:" + "e" * 64,
        expected_state_sha256="a" * 64,
        expected_plan_sha256=digest(plan), confirm=True, _native_run=native)
    assert applied == {"applied": True, "dry_run": False, "plan_sha256": digest(plan), "result": final}
    assert [call["apply"] for call in calls] == [False, True]
    assert len(checks) == 3 and observed == ["exited"]


@pytest.mark.parametrize("workflow", [False, True])
def test_reverse_policy_rebase_uses_receipt_bound_paths_and_cas(tmp_path, monkeypatch, workflow):
    from anvil_serving import router_current_stop
    from anvil_serving.router import route_updates
    from tests.router.test_route_state import MEMORY_POLICY, memory_configuration, sha256

    old = memory_configuration(('memory.alpha', 'device_a', 'bank_a'))
    new = old + MEMORY_POLICY
    if workflow:
        old = new
        new = old + b'workflow_directory="/run/anvil-workflows"\n'
    state = tmp_path / 'routes.json'
    route_updates.initialize_route_state(old, state)
    initial = state.read_bytes()
    forward = route_updates.migrate_route_state_base_config(old, new, state,
        expected_old_config_sha256=sha256(old), expected_new_config_sha256=sha256(new),
        expected_state_sha256=sha256(initial), apply=True)
    values = {'abort_declaration':None, 'abort_receipt':None,
        'current_stop_receipt':{'authorization':{'successor':{'compose_sha256':'d'*64}}},
        'helper_custody':{'helper_image_id':'sha256:'+'e'*64, 'helper_module_sha256':'f'*64},
        'stopped':{'daemon_id':'daemon', 'container_id':'a'*64, 'image_id':'sha256:'+'e'*64, 'finished_at':'time'},
        'user':'1000:1000', 'old_raw':old, 'new_raw':new, 'state_path':str(state),
        'old_mount':{'type':'bind', 'source':'/old', 'destination':'/run/anvil-router-rebase/old.toml'},
        'new_mount':{'type':'bind', 'source':'/new', 'destination':'/etc/anvil/config.toml'},
        'route_mount':{'type':'bind', 'source':'/state', 'destination':'/state'}}
    monkeypatch.setattr(router_route_rebase, '_validated_inputs', lambda **_kwargs: values)
    monkeypatch.setattr(router_manage, '_compose_execution_env', lambda *_a, **_k: {'PATH':'/bin'})
    death = []
    monkeypatch.setattr(router_current_stop, '_verify_unconsumed_death',
                        lambda *_a, **kw: death.append(kw['verify_startup']))
    mounted = []
    @contextmanager
    def helper(_image, _user, mounts, *_a, **_kw):
        mounted.append(mounts)
        yield 'helper', 'name', lambda _: None
    monkeypatch.setattr(router_route_rebase, '_native_container', helper)
    def native(_helper, request):
        return route_updates.migrate_route_state_base_config(new, old, state,
            expected_old_config_sha256=request['expected_old_config_sha256'],
            expected_new_config_sha256=request['expected_new_config_sha256'],
            expected_state_sha256=request['expected_state_sha256'], apply=request['apply'])
    kwargs = dict(old_config='/old', new_config='/new', compose='/successor', env_file=None,
        startup_abort_config=None, current_stop_receipt='/receipt', helper_image_id=None,
        expected_state_sha256=forward['state_sha256'], reverse_current_stop=True, _native_run=native)
    preview = router_route_rebase.run(**kwargs, dry_run=True)
    assert preview['plan']['native']['direction'] == ('update_memory_workflow' if workflow else 'remove_memory_policy')
    assert mounted[0][0][0]['source'] == '/new' and mounted[0][1][0]['source'] == '/old'
    assert state.read_bytes() != initial
    monkeypatch.setattr(router_current_stop, '_verify_unconsumed_death',
                        lambda *_a, **_kw: (_ for _ in ()).throw(ValueError('death consumed')))
    with pytest.raises(ValueError, match='death consumed'):
        router_route_rebase.run(**kwargs, confirm=True, expected_plan_sha256=preview['plan_sha256'])
    assert state.read_bytes() != initial
    monkeypatch.setattr(router_current_stop, '_verify_unconsumed_death',
                        lambda *_a, **kw: death.append(kw['verify_startup']))
    result = router_route_rebase.run(**kwargs, confirm=True, expected_plan_sha256=preview['plan_sha256'])
    assert result['applied'] is True and state.read_bytes() == initial
    assert death == [False, False, False, False]
    with pytest.raises(ValueError):
        router_route_rebase.run(**kwargs, dry_run=True)


def test_reverse_rebase_requires_original_stopped_owner_and_unconsumed_death(monkeypatch):
    def refused(**_kwargs):
        raise ValueError('changed owner')
    monkeypatch.setattr(router_route_rebase, '_validated_inputs', refused)
    with pytest.raises(ValueError, match='changed owner'):
        router_route_rebase.run(old_config='old', new_config='new', compose='compose', env_file=None,
            startup_abort_config=None, current_stop_receipt='stop', helper_image_id=None,
            expected_state_sha256='a'*64, reverse_current_stop=True, dry_run=True)


@pytest.mark.parametrize('policy_delta', [None, 'unchanged', 'add', 'remove', 'replace'])
def test_validated_inputs_links_distinct_predecessor_to_aborted_successor(tmp_path, monkeypatch, policy_delta):
    old_config = tmp_path / "old.toml"; new_config = tmp_path / "new.toml"
    predecessor_compose = tmp_path / "old-compose.json"; successor_compose = tmp_path / "new-compose.json"
    config = ('[server]\nauth_env = "ROUTER_TOKEN"\napi_keys_path = "/var/lib/anvil-router/keys.sqlite"\n'
              'admission_state_path = "/var/lib/anvil-router/admission.json"\n'
              'route_state_path = "/var/lib/anvil-router/routes.json"\n[router]\n')
    policy = ('\n[router.memory_policy]\ndirectory="/run/policy"\n'
              'witness_directory="/run/witness"\nreader_gid=1000\n')
    old_policy = policy if policy_delta in {'unchanged', 'remove', 'replace'} else ''
    new_policy = policy.replace('1000', '1001') if policy_delta in {'add', 'replace'} else ''
    old_config.write_text(config + old_policy)
    new_config.write_text(config + (policy if policy_delta == 'unchanged' else new_policy))
    for path in (old_config, new_config): path.chmod(0o600)
    predecessor_compose.write_text("old"); successor_compose.write_text("new")
    old_sha, new_sha = (hashlib.sha256(path.read_bytes()).hexdigest() for path in (old_config, new_config))
    old_compose_sha, new_compose_sha = (hashlib.sha256(path.read_bytes()).hexdigest()
                                        for path in (predecessor_compose, successor_compose))
    predecessor_id, successor_id, image_id = "1" * 64, "2" * 64, "sha256:" + "3" * 64
    stopped = dict(daemon_id="daemon", container_id=successor_id, image_id=image_id,
                   started_at="2026-11-20T00:00:00Z", restart_count=0, finished_at="2026-11-20T00:01:00Z",
                   status="exited", running=False, paused=False, restarting=False, pid=0,
                   compose_project=router_manage.DEFAULT_COMPOSE_PROJECT, compose_service=router_manage.DEFAULT_SERVICE)
    predecessor = {"services": {"router": {"volumes": [
        {"type": "bind", "source": str(old_config), "target": router_manage.DEFAULT_INSTALLED_CONFIG, "read_only": True},
        {"type": "volume", "source": "router-state", "target": "/var/lib/anvil-router", "read_only": False},
    ]}}, "volumes": {"router-state": {"name": "router-state"}}}
    successor = {"services": {"router": {"image": "fixture:successor", "volumes": [
        {"type": "bind", "source": str(new_config), "target": router_manage.DEFAULT_INSTALLED_CONFIG, "read_only": True},
        {"type": "volume", "source": "router-state", "target": "/var/lib/anvil-router"},
    ]}}, "volumes": {"router-state": {"name": "router-state"}}}
    scope = {"sources": [("volume", "router-state")], "directories": ["/synthetic/router-state"],
             "lineages": [("/synthetic/router-state", (0, 0, 0, 0))]}
    receipt = {"authorization": {"expected_configuration_revision": old_sha, "successor": {
        "compose": str(successor_compose), "compose_sha256": new_compose_sha, "image_id": image_id,
        "configuration_revision": new_sha}}, "preview": {"compose_path": str(predecessor_compose),
        "compose_sha256": old_compose_sha, "incarnation": {"image_id": image_id,
        "compose_project": router_manage.DEFAULT_COMPOSE_PROJECT}}}
    monkeypatch.setattr(router_manage, "_container_incarnation", lambda *_args, **_kwargs: stopped)
    monkeypatch.setattr(router_route_rebase.router_startup_abort, "completed_receipt",
        lambda *_args, **_kwargs: ({"compose": str(successor_compose), "compose_sha256": new_compose_sha,
            "expected_image_id": image_id, "configuration_revision": new_sha}, {"abort": True}))
    from anvil_serving import router_current_stop
    monkeypatch.setattr(router_current_stop, "completed_receipt", lambda *_args, **_kwargs: receipt)
    from anvil_serving.router import maintenance
    monkeypatch.setattr(maintenance, "_current_successor", lambda *_args, **_kwargs: predecessor)
    monkeypatch.setattr(router_manage, "_offline_compose_roster", lambda *_args, **_kwargs:
                        {"rendered": successor, "owner_storage": scope})
    monkeypatch.setattr(router_manage, "_owner_storage_scope", lambda *_args, **_kwargs: scope)
    monkeypatch.setattr(router_route_rebase, "_helper_custody", lambda *_args, **_kwargs: {"helper_image_id": "sha256:" + "4" * 64})
    def run(argv, **_kwargs):
        if argv[:3] == ["docker", "image", "inspect"]:
            return SimpleNamespace(returncode=0, stdout=image_id + "\n")
        if argv[:2] == ["docker", "inspect"]:
            return SimpleNamespace(returncode=0, stdout='"%s:%s"' % (os.getuid(), os.getgid()))
        return SimpleNamespace(returncode=0, stdout="/synthetic/router-state\n")
    inputs = dict(old_config=str(old_config), new_config=str(new_config),
        compose=str(successor_compose), env_file=None, startup_abort_config="abort", current_stop_receipt="stop",
        helper_image_id="sha256:" + "4" * 64, _run=run)
    if policy_delta in {'add', 'remove', 'replace'}:
        def unexpected_receipt(*_args, **_kwargs):
            pytest.fail('startup-abort receipt must not be used to rebase memory policy')
        monkeypatch.setattr(router_route_rebase.router_startup_abort, 'completed_receipt', unexpected_receipt)
        with pytest.raises(ValueError):
            router_route_rebase._validated_inputs(**inputs)
        return
    values = router_route_rebase._validated_inputs(**inputs)
    assert values["stopped"]["container_id"] == successor_id != predecessor_id
    assert values["old_raw"] == old_config.read_bytes() and values["new_raw"] == new_config.read_bytes()
    assert values["new_mount"]["destination"] == router_manage.DEFAULT_INSTALLED_CONFIG
    assert values["route_mount"]["destination"] == "/var/lib/anvil-router"


def test_validated_inputs_clean_current_stop_without_startup_abort_or_derived_helper(tmp_path, monkeypatch):
    import json
    import pytest
    old_config = tmp_path / "old.toml"
    new_config = tmp_path / "new.toml"
    predecessor_compose = tmp_path / "old-compose.json"
    successor_compose = tmp_path / "new-compose.json"
    env_file = tmp_path / "router.env"
    env_file.write_text("ROUTER_TOKEN=secret\n")
    config = (
        '[server]\nauth_env = "ROUTER_TOKEN"\napi_keys_path = "/var/lib/anvil-router/keys.sqlite"\n'
        'admission_state_path = "/var/lib/anvil-router/admission.json"\n'
        'route_state_path = "/var/lib/anvil-router/routes.json"\n[router]\n'
    )
    old_config.write_text(config)
    new_config.write_text(config + '\n[[router.audio_routes]]\nid = "stt"\npurpose = "stt"\n'
                          'model = "parakeet"\nbase_url = "http://100.64.0.10:30110/v1"\ndefault = true\n')
    for path in (old_config, new_config):
        path.chmod(0o600)
    predecessor_compose.write_text("old")
    successor_compose.write_text("new")
    old_sha, new_sha = (hashlib.sha256(path.read_bytes()).hexdigest() for path in (old_config, new_config))
    old_compose_sha, new_compose_sha = (
        hashlib.sha256(path.read_bytes()).hexdigest() for path in (predecessor_compose, successor_compose)
    )
    image_id = "sha256:" + "3" * 64
    stopped = dict(
        daemon_id="daemon",
        container_id="1" * 64,
        image_id=image_id,
        started_at="2026-12-04T00:00:00Z",
        restart_count=0,
        finished_at="2026-12-04T00:01:00Z",
        status="exited",
        running=False,
        paused=False,
        restarting=False,
        pid=0,
        compose_project=router_manage.DEFAULT_COMPOSE_PROJECT,
        compose_service=router_manage.DEFAULT_SERVICE,
    )
    predecessor = {
        "services": {
            "router": {
                "volumes": [
                    {
                        "type": "bind",
                        "source": str(old_config),
                        "target": router_manage.DEFAULT_INSTALLED_CONFIG,
                        "read_only": True,
                    },
                    {"type": "volume", "source": "router-state", "target": "/var/lib/anvil-router", "read_only": False},
                ]
            }
        },
        "volumes": {"router-state": {"name": "router-state"}},
    }
    successor = {
        "services": {
            "router": {
                "image": "fixture:successor",
                "volumes": [
                    {
                        "type": "bind",
                        "source": str(new_config),
                        "target": router_manage.DEFAULT_INSTALLED_CONFIG,
                        "read_only": True,
                    },
                    {"type": "volume", "source": "router-state", "target": "/var/lib/anvil-router"},
                ],
            }
        },
        "volumes": {"router-state": {"name": "router-state"}},
    }
    receipt = {
        "authorization": {
            "expected_configuration_revision": old_sha,
            "successor": {
                "compose": str(successor_compose),
                "compose_sha256": new_compose_sha,
                "image_id": image_id,
                "configuration_revision": new_sha,
            },
        },
        "preview": {
            "compose_path": str(predecessor_compose),
            "compose_sha256": old_compose_sha,
            "environment": {"file": str(env_file), "sha256": hashlib.sha256(env_file.read_bytes()).hexdigest()},
            "incarnation": {"image_id": image_id, "compose_project": router_manage.DEFAULT_COMPOSE_PROJECT},
        },
    }
    monkeypatch.setattr(router_manage, "_container_incarnation", lambda *_args, **_kwargs: stopped)
    monkeypatch.setattr(router_manage, "_compose_execution_env", lambda *_args, **_kwargs: {"PATH": os.defpath})
    from anvil_serving import router_current_stop

    monkeypatch.setattr(router_current_stop, "completed_receipt", lambda *_args, **_kwargs: receipt)
    monkeypatch.setattr(
        router_current_stop,
        "_snapshot",
        lambda *_args, **_kwargs: (receipt, {"rendered": predecessor}, successor, {"sources": [], "policy_custody": [("protected", 3, 4)]}),
    )

    def run(argv, **_kwargs):
        if argv[:3] == ["docker", "image", "inspect"]:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps([{"Id": image_id, "RootFS": {"Layers": ["sha256:" + "9" * 64]}}]),
            )
        assert argv[:2] == ["docker", "inspect"]
        return SimpleNamespace(returncode=0, stdout='"%s:%s"' % (os.getuid(), os.getgid()))

    values = router_route_rebase._validated_inputs(
        old_config=str(old_config),
        new_config=str(new_config),
        compose=str(successor_compose),
        env_file=str(env_file),
        startup_abort_config=None,
        current_stop_receipt="stop",
        helper_image_id=None,
        _run=run,
    )
    assert values["abort_declaration"] is None and values["abort_receipt"] is None
    assert values["helper_custody"]["same_image"] is True
    assert values["helper_custody"]["helper_image_id"] == image_id
    plan = router_route_rebase._plan({"applied": False, "state_sha256": "a" * 64}, values)
    assert plan["custody"]["policy_custody_sha256"] == digest([("protected", 3, 4)])
    changed = {**values, "policy_custody_sha256": digest([("protected", 3, 5)])}
    assert digest(router_route_rebase._plan(plan["native"], changed)) != digest(plan)
    assert plan["custody"]["compose_sha256"] == new_compose_sha
    assert plan["custody"]["startup_abort_receipt_sha256"] is None

    with pytest.raises(ValueError):
        router_route_rebase._validated_inputs(
            old_config=str(old_config),
            new_config=str(new_config),
            compose=str(successor_compose),
            env_file=None,
            startup_abort_config=None,
            current_stop_receipt="stop",
            helper_image_id=None,
            _run=run,
        )


def test_rebase_cli_accepts_clean_current_stop_without_startup_abort_flags(monkeypatch, capsys):
    captured = {}

    def fake_run(**kwargs):
        captured.update(kwargs)
        return {"applied": False, "dry_run": True, "plan_sha256": "e" * 64}

    monkeypatch.setattr(router_route_rebase, "run", fake_run)
    rc = router_manage.main([
        "routes", "rebase",
        "--old-config", "/protected/old.toml",
        "--new-config", "/protected/new.toml",
        "--compose", "/protected/successor.yml",
        "--current-stop-receipt", "/protected/stop.json",
        "--expected-state-sha256", "a" * 64,
        "--dry-run",
    ])
    assert rc == 0
    assert captured["startup_abort_config"] is None
    assert captured["helper_image_id"] is None
    assert captured["dry_run"] is True and captured["confirm"] is False
    assert "plan_sha256" in capsys.readouterr().out


def test_helper_custody_refuses_same_image_when_aborted_mode():
    import json
    import pytest
    image_id = "sha256:" + "3" * 64

    def run(argv, **_kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps([{"Id": image_id, "RootFS": {"Layers": ["sha256:" + "9" * 64]}}]),
        )

    assert router_route_rebase._helper_custody(
        image_id, image_id, "1000:1000", allow_same_image=True, _run=run
    )["same_image"] is True
    for bad_helper in (None, image_id):
        with pytest.raises(ValueError):
            router_route_rebase._helper_custody(
                bad_helper, image_id, "1000:1000", allow_same_image=False, _run=run
            )


def test_rebase_refuses_mismatched_route_state_path_image_env_and_invalid_flags(
    tmp_path, monkeypatch, capsys
):
    import json
    import subprocess
    import pytest
    from anvil_serving import router_current_stop

    old_config = tmp_path / "old.toml"
    new_config = tmp_path / "new.toml"
    compose = tmp_path / "compose.json"
    env_file = tmp_path / "router.env"
    env_file.write_text("ROUTER_TOKEN=secret\n")
    base_cfg = (
        '[server]\nauth_env = "ROUTER_TOKEN"\napi_keys_path = "/var/lib/anvil-router/keys.sqlite"\n'
        'admission_state_path = "/var/lib/anvil-router/admission.json"\n'
        'route_state_path = "{state_path}"\n[router]\n'
    )
    old_config.write_text(base_cfg.format(state_path="/var/lib/anvil-router/routes.json"))
    new_config.write_text(base_cfg.format(state_path="/var/lib/anvil-router/other-routes.json"))
    for p in (old_config, new_config):
        p.chmod(0o600)
    compose.write_text("{}")
    old_sha = hashlib.sha256(old_config.read_bytes()).hexdigest()
    new_sha = hashlib.sha256(new_config.read_bytes()).hexdigest()
    compose_sha = hashlib.sha256(compose.read_bytes()).hexdigest()
    image_id = "sha256:" + "3" * 64
    stopped = dict(
        daemon_id="daemon", container_id="1" * 64, image_id=image_id,
        started_at="2026-12-04T00:00:00Z", restart_count=0, finished_at="2026-12-04T00:01:00Z",
        status="exited", running=False, paused=False, restarting=False, pid=0,
        compose_project=router_manage.DEFAULT_COMPOSE_PROJECT, compose_service=router_manage.DEFAULT_SERVICE,
    )
    predecessor = {"services": {"router": {"volumes": [
        {"type": "bind", "source": str(old_config), "target": router_manage.DEFAULT_INSTALLED_CONFIG, "read_only": True},
        {"type": "volume", "source": "router-state", "target": "/var/lib/anvil-router", "read_only": False},
    ]}}, "volumes": {"router-state": {"name": "router-state"}}}
    successor = {"services": {"router": {"image": "fixture:successor", "volumes": [
        {"type": "bind", "source": str(new_config), "target": router_manage.DEFAULT_INSTALLED_CONFIG, "read_only": True},
        {"type": "volume", "source": "router-state", "target": "/var/lib/anvil-router"},
    ]}}, "volumes": {"router-state": {"name": "router-state"}}}
    receipt = {
        "authorization": {"expected_configuration_revision": old_sha, "successor": {
            "compose": str(compose), "compose_sha256": compose_sha, "image_id": image_id,
            "configuration_revision": new_sha,
        }},
        "preview": {"compose_path": str(compose), "compose_sha256": compose_sha,
                    "incarnation": {"image_id": image_id}},
    }
    monkeypatch.setattr(router_manage, "_container_incarnation", lambda *_a, **_kw: stopped)
    monkeypatch.setattr(router_manage, "_compose_execution_env", lambda *_a, **_kw: {"PATH": os.defpath})
    monkeypatch.setattr(router_current_stop, "completed_receipt", lambda *_a, **_kw: receipt)
    monkeypatch.setattr(router_current_stop, "_snapshot",
                        lambda *_a, **_kw: (receipt, {"rendered": predecessor}, successor, {"sources": []}))

    def run(argv, **_kwargs):
        if argv[:3] == ["docker", "image", "inspect"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps([{"Id": image_id, "RootFS": {"Layers": ["sha256:" + "9" * 64]}}]))
        return SimpleNamespace(returncode=0, stdout='"%s:%s"' % (os.getuid(), os.getgid()))

    # 1. route_state_path changed between old and new config
    with pytest.raises(ValueError):
        router_route_rebase._validated_inputs(
            old_config=str(old_config), new_config=str(new_config), compose=str(compose),
            env_file=None, startup_abort_config=None, current_stop_receipt="stop",
            helper_image_id=None, _run=run,
        )
    # 2. env_file passed when preview environment is None
    new_config.write_text(base_cfg.format(state_path="/var/lib/anvil-router/routes.json"))
    new_config.chmod(0o600)
    receipt["authorization"]["successor"]["configuration_revision"] = hashlib.sha256(new_config.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        router_route_rebase._validated_inputs(
            old_config=str(old_config), new_config=str(new_config), compose=str(compose),
            env_file=str(env_file), startup_abort_config=None, current_stop_receipt="stop",
            helper_image_id=None, _run=run,
        )
    # 3. successor image_id != stopped image_id
    receipt["authorization"]["successor"]["image_id"] = "sha256:" + "4" * 64
    with pytest.raises(ValueError):
        router_route_rebase._validated_inputs(
            old_config=str(old_config), new_config=str(new_config), compose=str(compose),
            env_file=None, startup_abort_config=None, current_stop_receipt="stop",
            helper_image_id=None, _run=run,
        )
    # 4. startup_abort_config without helper_image_id
    with pytest.raises(ValueError):
        router_route_rebase._validated_inputs(
            old_config=str(old_config), new_config=str(new_config), compose=str(compose),
            env_file=None, startup_abort_config="abort.json", current_stop_receipt="stop",
            helper_image_id=None, _run=run,
        )
    # 5. invalid confirm/dry_run combinations
    for bad in (dict(confirm=True, dry_run=True), dict(confirm=False, dry_run=False)):
        with pytest.raises(ValueError):
            router_route_rebase.run(
                old_config="old", new_config="new", compose="compose", env_file=None,
                startup_abort_config=None, current_stop_receipt="stop", helper_image_id=None,
                expected_state_sha256="a" * 64, expected_plan_sha256="b" * 64, **bad,
            )
    # 6. CLI catches TimeoutExpired cleanly without traceback
    monkeypatch.setattr(
        router_route_rebase, "run",
        lambda **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(["docker", "inspect"], 10)),
    )
    rc = router_manage.main([
        "routes", "rebase", "--old-config", "/protected/old.toml", "--new-config", "/protected/new.toml",
        "--compose", "/protected/successor.yml", "--current-stop-receipt", "/protected/stop.json",
        "--expected-state-sha256", "a" * 64, "--dry-run",
    ])
    err = capsys.readouterr().err
    assert rc == 1 and "router route update failed: route_update_unavailable" in err
    assert "Traceback" not in err


def test_clean_current_stop_validated_inputs_runs_real_snapshot(tmp_path, monkeypatch):
    import json
    import time
    from anvil_serving.router import container_owner as custody, maintenance

    tmp_path.chmod(0o700)
    old_config = tmp_path / "old.toml"
    new_config = tmp_path / "new.toml"
    predecessor_compose = tmp_path / "old-compose.json"
    successor_compose = tmp_path / "new-compose.json"
    env_file = tmp_path / "router.env"
    env_file.write_text("ROUTER_TOKEN=secret\n")
    env_file.chmod(0o600)
    base_cfg = (
        '[server]\nauth_env = "ROUTER_TOKEN"\napi_keys_path = "/var/lib/anvil-router/keys.sqlite"\n'
        'admission_state_path = "/var/lib/anvil-router/admission.json"\n'
        'route_state_path = "/var/lib/anvil-router/routes.json"\n'
        'router_owner_backend = "managed-container"\nrouter_owner_id = "anvil-router"\n'
        'router_owner_roster = ["anvil-router"]\nusage_domain_id = "anvil-router"\n[router]\n'
    )
    old_config.write_text(base_cfg)
    new_config.write_text(
        base_cfg + '\n[[router.audio_routes]]\nid = "stt"\npurpose = "stt"\n'
        'model = "parakeet"\nbase_url = "http://100.64.0.10:30110/v1"\ndefault = true\n'
    )
    for p in (old_config, new_config):
        p.chmod(0o600)

    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    image_id = "sha256:" + "3" * 64
    container_id = "1" * 64
    user = f"{os.getuid()}:{os.getgid()}"
    if user.startswith("0:"):
        user = "1000:1000"

    def make_compose(cfg_path):
        return {
            "name": router_manage.DEFAULT_COMPOSE_PROJECT,
            "services": {
                router_manage.DEFAULT_SERVICE: {
                    "container_name": router_manage.DEFAULT_CONTAINER,
                    "image": "fixture:router",
                    "user": user,
                    "volumes": [
                        {
                            "type": "bind",
                            "source": str(cfg_path),
                            "target": router_manage.DEFAULT_INSTALLED_CONFIG,
                            "read_only": True,
                        },
                        {
                            "type": "volume",
                            "source": "router-state",
                            "target": "/var/lib/anvil-router",
                            "read_only": False,
                        },
                    ],
                }
            },
            "volumes": {"router-state": {"name": "router-state"}},
        }

    old_compose_obj = make_compose(old_config)
    new_compose_obj = make_compose(new_config)
    predecessor_compose.write_text(json.dumps(old_compose_obj))
    successor_compose.write_text(json.dumps(new_compose_obj))
    predecessor_compose.chmod(0o600)
    successor_compose.chmod(0o600)

    old_sha = hashlib.sha256(old_config.read_bytes()).hexdigest()
    new_sha = hashlib.sha256(new_config.read_bytes()).hexdigest()
    old_compose_sha = hashlib.sha256(predecessor_compose.read_bytes()).hexdigest()
    new_compose_sha = hashlib.sha256(successor_compose.read_bytes()).hexdigest()
    env_sha = hashlib.sha256(env_file.read_bytes()).hexdigest()

    incarnation = {
        "daemon_id": "daemon-1",
        "container_id": container_id,
        "image_id": image_id,
        "started_at": "2026-12-04T00:00:00Z",
        "restart_count": 0,
        "compose_project": router_manage.DEFAULT_COMPOSE_PROJECT,
        "compose_service": router_manage.DEFAULT_SERVICE,
    }
    stopped = {
        **incarnation,
        "finished_at": "2026-12-04T00:01:00Z",
        "status": "exited",
        "running": False,
        "paused": False,
        "restarting": False,
        "pid": 0,
    }
    run_id = "00000000-0000-4000-8000-000000000001"
    run_owner = {
        "host_domain_id": "anvil-router",
        "boot_id": "00000000-0000-4000-8000-000000000002",
        "pid_namespace_device": 1,
        "pid_namespace_inode": 2,
        "procfs_pid_namespace_device": 1,
        "procfs_pid_namespace_inode": 3,
        "uid": 1000,
        "user_namespace_device": 1,
        "user_namespace_inode": 4,
        "pid": 1,
        "start_ticks": 100,
    }
    from anvil_serving.router.usage_store import RunOwner
    roster_rev = custody.roster(RunOwner(**run_owner))
    store_binding = {
        "schema": "router-store-owner/v1",
        "store_identity": [1, 2],
        "gate_identity": [1, 3],
        "state_path": "/var/lib/anvil-router/admission.json.router",
        "owner_id": "anvil-router",
    }
    anchor = {
        "owner_backend": "managed-container",
        "owner_id": "anvil-router",
        "domain_id": "anvil-router",
        "run_id": run_id,
        "run_owner": run_owner,
        "store_binding_sha256": custody.digest(store_binding),
        "configuration_revision": old_sha,
        "roster_revision": roster_rev,
        "docker": incarnation,
        "native_view": {
            **{k: v for k, v in run_owner.items() if k not in {"host_domain_id", "pid", "start_ticks"}},
            "container_init_start_ticks": 100,
        },
    }
    now = int(time.time())
    successor_decl = {
        "image_id": image_id,
        "configuration_revision": new_sha,
        "compose": str(successor_compose),
        "compose_sha256": new_compose_sha,
    }
    auth = {
        "schema": "router-current-stop-authorization/v1",
        "operation_id": "a" * 64,
        "phase": "current-instrumented-stop",
        "authorization_sha256": "b" * 64,
        "expected_container_id": container_id,
        "expected_image_id": image_id,
        "expected_configuration_revision": old_sha,
        "preview_sha256": None,
        "expires_at": now + 600,
        "legacy_receipt_sha256": "c" * 64,
        "acknowledge_uncertainty": "remote-memory-terminal-only",
        "ingress_barrier": "closed-generation-exact-container-stop",
        "successor": successor_decl,
    }
    native = {
        "observation": {
            "schema": "router-maintenance-preview/v1",
            "legacy_receipt_sha256": "c" * 64,
            "run_id": run_id,
            "owner_id": "anvil-router",
            "domain_id": "anvil-router",
            "store_binding": store_binding,
            "anchor_sha256": custody.digest(anchor),
            "closure": {
                "barrier_token": "d" * 64,
                "configuration_revision": old_sha,
                "roster_revision": roster_rev,
                "policy_revision": old_sha,
                "generation": 1,
                "consumed": False,
            },
            "counts": {k: 0 for k in ("chat", "purpose", "audio", "memory", "media", "internal", "delivery", "maintenance")},
            "eligible_uncertainty": "remote-memory-terminal-unknown",
            "remote_frontier": "UNKNOWN; backend supplies no terminal operation readback",
            "nonce": "e" * 64,
            "expires_at": now + 50,
            "observation_revision": "f" * 64,
        },
        "record": {
            "schema": "router-managed-incarnation/v1",
            "phase": "live",
            "anchor": anchor,
            "sequence": 0,
            "death": None,
            "transfer": None,
        },
    }
    preview = {
        "schema": "router-current-stop-preview/v1",
        "incarnation": incarnation,
        "native": native,
        "compose_path": str(predecessor_compose),
        "compose_sha256": old_compose_sha,
        "successor": successor_decl,
        "environment": {"file": str(env_file), "sha256": env_sha},
        "local_frontier": "instrumented-quiesced",
        "remote_memory_terminal": "UNKNOWN",
        "drained": False,
    }
    auth["preview_sha256"] = custody.digest(preview)
    receipt = {
        "schema": "router-current-stop/v1",
        "authorization": auth,
        "preview": preview,
        "acknowledged_at": now,
        "stopped": stopped,
        "death_sha256": "1" * 64,
        "local_frontier": "instrumented-quiesced",
        "remote_memory_terminal": "UNKNOWN",
        "legacy_receipt_sha256": "c" * 64,
        "drained": False,
    }
    receipt_path = tmp_path / "current-stop.json"
    receipt_path.write_text(json.dumps(receipt))
    receipt_path.chmod(0o600)

    def fake_run(argv, **_kwargs):
        if argv[:2] == ["docker", "info"]:
            return SimpleNamespace(returncode=0, stdout="daemon-1\n")
        if argv[:3] == ["docker", "image", "inspect"]:
            if "--format" in argv:
                return SimpleNamespace(returncode=0, stdout=image_id + "\n")
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps([{"Id": image_id, "RootFS": {"Layers": ["sha256:" + "9" * 64]}}]),
            )
        if argv[:3] == ["docker", "volume", "inspect"]:
            return SimpleNamespace(returncode=0, stdout=str(state_dir) + "\n")
        if argv[:2] == ["docker", "ps"]:
            return SimpleNamespace(returncode=0, stdout=container_id + "\n")
        if argv[:2] == ["docker", "inspect"]:
            fmt = argv[3]
            if fmt == "{{.State.Status}}":
                return SimpleNamespace(returncode=0, stdout="exited\n")
            if fmt == "{{json .Config.User}}":
                return SimpleNamespace(returncode=0, stdout=json.dumps(user))
            if fmt == "{{json .State}}":
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "FinishedAt": stopped["finished_at"],
                        "Status": "exited",
                        "Running": False,
                        "Paused": False,
                        "Restarting": False,
                        "Pid": 0,
                    }),
                )
            if "mounts" in fmt and "started_at" in fmt:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "container_id": container_id,
                        "image_id": image_id,
                        "image_reference": "fixture:router",
                        "started_at": incarnation["started_at"],
                        "restart_count": 0,
                        "compose_project": router_manage.DEFAULT_COMPOSE_PROJECT,
                        "compose_service": router_manage.DEFAULT_SERVICE,
                        "mounts": [
                            {"Type": "bind", "Name": "", "Source": str(old_config),
                             "Destination": router_manage.DEFAULT_INSTALLED_CONFIG, "RW": False},
                            {"Type": "volume", "Name": "router-state", "Source": str(state_dir),
                             "Destination": "/var/lib/anvil-router", "RW": True},
                        ],
                    }),
                )
            if '"status"' in fmt:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "id": container_id,
                        "status": "exited",
                        "mounts": [
                            {"Type": "bind", "Source": str(old_config), "RW": False},
                            {"Type": "volume", "Name": "router-state", "Source": str(state_dir), "RW": True},
                        ],
                    }) + "\n",
                )
            if "Config.Labels" in fmt:
                return SimpleNamespace(returncode=0, stdout=router_manage.DEFAULT_COMPOSE_PROJECT + "\n")
        if argv[:2] == ["docker", "compose"]:
            if "config" in argv:
                compose_file = argv[argv.index("-f") + 1]
                payload = old_compose_obj if compose_file == str(predecessor_compose) else new_compose_obj
                return SimpleNamespace(returncode=0, stdout=json.dumps(payload))
            if "ps" in argv:
                return SimpleNamespace(returncode=0, stdout=container_id + "\n")
        raise AssertionError(f"unexpected docker call: {argv}")

    monkeypatch.setattr(router_manage, "_compose_execution_env", lambda *_a, **_kw: {"PATH": os.defpath})
    monkeypatch.setattr(maintenance.time, "time", lambda: now + 5)

    values = router_route_rebase._validated_inputs(
        old_config=str(old_config),
        new_config=str(new_config),
        compose=str(successor_compose),
        env_file=str(env_file),
        startup_abort_config=None,
        current_stop_receipt=str(receipt_path),
        helper_image_id=None,
        _run=fake_run,
    )
    assert values["helper_custody"]["same_image"] is True
    assert values["new_mount"]["source"] == str(new_config)
    assert values["route_mount"]["name"] == "router-state"
