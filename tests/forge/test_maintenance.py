"""Unit and CLI tests for ``anvil-serving forge maintenance`` (anvil-forge:T004)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest

from anvil_serving import cli
from anvil_serving.forge import (
    MAINTENANCE_RECEIPT_SCHEMA,
    ManagedRecipeTarget,
    MaintenanceConfigError,
    MaintenanceSpec,
    build_preflight_args,
    load_maintenance_config,
    run_maintenance_window,
)


def _completed(args, rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(list(args), rc, stdout=stdout, stderr=stderr)


def _fake_smi_factory(used_mib_seq):
    it = iter(used_mib_seq)

    def _smi(cmd, **kwargs):
        del cmd, kwargs
        used = next(it, used_mib_seq[-1])
        total = 32768
        free = total - used
        return f"0, NVIDIA GeForce RTX 5090, {used}, {free}, {total}\n"

    return _smi


def test_dry_run_previews_managed_plan_without_mutations_or_receipt(tmp_path):
    receipt_file = tmp_path / "out" / "receipt.json"
    calls: list[list[str]] = []

    def _run_cmd(args, **kwargs):
        calls.append(list(args))
        if args[3:7] == ["models", "recipes", "running", "--json"]:
            return _completed(
                args,
                0,
                json.dumps(
                    {
                        "ok": True,
                        "data": {
                            "containers": [
                                {
                                    "container": "anvil-primary",
                                    "model": "primary-model",
                                    "state": "running",
                                    "health": "healthy",
                                    "bound_port": 30001,
                                }
                            ]
                        },
                    }
                ),
            )
        pytest.fail(f"unexpected mutating/non-snapshot command during dry-run: {args}")

    spec = MaintenanceSpec(
        targets=(
            ManagedRecipeTarget(
                model="primary-model",
                container="anvil-primary",
                preflight_base_url="http://127.0.0.1:30001/v1",
                preflight_model="primary-model",
            ),
        ),
        workload_args=("python3", "train.py"),
        receipt_path=str(receipt_file),
    )
    res = run_maintenance_window(
        spec,
        dry_run=True,
        _run_cmd=_run_cmd,
        _run_smi=_fake_smi_factory([24000]),
        _read_meminfo=lambda: {"mem_total_mib": 65536, "mem_available_mib": 40000, "mem_used_mib": 25536},
    )

    assert res["schema_version"] == MAINTENANCE_RECEIPT_SCHEMA
    assert res["ok"] is True
    assert res["status"] == "dry_run"
    assert res["dry_run"] is True
    assert res["receipt_written"] is False
    assert not receipt_file.exists()
    assert len(calls) == 1  # Only read-only `models recipes running --json`
    assert res["before_snapshot"]["gpus"][0]["memory_used_mib"] == 24000
    assert res["before_snapshot"]["running_recipes"][0]["model"] == "primary-model"
    assert res["plan"]["unload_steps"][0]["managed_args"][-5:] == [
        "unload",
        "--container",
        "anvil-primary",
        "--confirm",
        "primary-model",
    ]
    assert res["plan"]["reload_steps"][0]["managed_args"][-5:] == [
        "load",
        "--container",
        "anvil-primary",
        "--confirm",
        "primary-model",
    ]
    for step_key in ("unload_steps", "reload_steps", "status_steps", "preflight_steps"):
        for step in res["plan"][step_key]:
            assert "docker" not in step["managed_args"][0].lower()


def test_happy_path_two_targets_reverse_reload_health_poll_preflight_and_receipt(tmp_path):
    receipt_file = tmp_path / "receipts" / "window.json"
    calls: list[list[str]] = []
    status_calls = {"a": 0, "b": 0}
    clock = [0.0]

    def _monotonic():
        return clock[0]

    def _sleep(sec):
        clock[0] += sec

    def _run_cmd(args, **kwargs):
        del kwargs
        calls.append(list(args))
        if args[3:7] == ["models", "recipes", "running", "--json"]:
            return _completed(args, 0, json.dumps({"ok": True, "data": {"containers": []}}))
        if args[3:6] == ["models", "recipes", "unload"]:
            return _completed(args, 0, f"unloaded {args[-1]}\n")
        if args[3:6] == ["models", "recipes", "load"]:
            return _completed(args, 0, f"loaded {args[-1]}\n")
        if args[3:6] == ["models", "recipes", "status"]:
            model = args[-1]
            status_calls[model] += 1
            if model == "b" and status_calls["b"] == 1:
                return _completed(
                    args,
                    0,
                    json.dumps({"state": "running", "running": True, "health": "starting"}),
                )
            return _completed(
                args,
                0,
                json.dumps({"state": "running", "running": True, "health": "healthy"}),
            )
        if args[3:5] == ["eval", "preflight"]:
            return _completed(args, 0, "preflight ok\n")
        if args == ["python3", "-c", "print('train-ok')"]:
            return _completed(args, 0, "train-ok\n")
        raise AssertionError(f"unexpected call: {args}")

    spec = MaintenanceSpec(
        targets=(
            ManagedRecipeTarget(
                model="a",
                container="c-a",
                verify_preflight=True,
                preflight_base_url="http://127.0.0.1:30001/v1",
                preflight_model="a",
            ),
            ManagedRecipeTarget(
                model="b",
                container=None,  # Native service-bound recipe: must NOT emit --container
                verify_preflight=False,
            ),
        ),
        workload_args=("python3", "-c", "print('train-ok')"),
        health_poll_seconds=0.5,
        health_timeout_seconds=30,
        receipt_path=str(receipt_file),
    )

    res = run_maintenance_window(
        spec,
        _run_cmd=_run_cmd,
        _run_smi=_fake_smi_factory([24000, 512, 24000]),
        _read_meminfo=lambda: {"mem_total_mib": 65536, "mem_available_mib": 40000, "mem_used_mib": 25536},
        _sleep=_sleep,
        _monotonic=_monotonic,
    )

    assert res["ok"] is True
    assert res["status"] == "completed"
    assert res["restoration_ok"] is True
    assert res["receipt_written"] is True
    assert receipt_file.is_file()
    disk_receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert disk_receipt["schema_version"] == MAINTENANCE_RECEIPT_SCHEMA
    assert disk_receipt["before_snapshot"]["gpus"][0]["memory_used_mib"] == 24000
    assert disk_receipt["post_unload_snapshot"]["gpus"][0]["memory_used_mib"] == 512
    assert disk_receipt["after_snapshot"]["gpus"][0]["memory_used_mib"] == 24000

    # Strip snapshot polls to verify exact lifecycle ordering:
    # unload(a), unload(b), workload, load(b), status(b)x2, load(a), status(a), preflight(a)
    lifecycle = [c for c in calls if c[3:7] != ["models", "recipes", "running", "--json"]]
    assert [
        c[5]
        if len(c) > 5 and c[3] == "models"
        else c[4]
        if len(c) > 4 and c[3] == "eval"
        else "workload"
        for c in lifecycle
    ] == [
        "unload",
        "unload",
        "workload",
        "load",
        "status",
        "status",
        "load",
        "status",
        "preflight",
    ]
    # Native target `b` has no `--container` flag
    assert "--container" not in lifecycle[1]
    assert lifecycle[1][-1] == "b"
    assert "--container" not in lifecycle[3]
    assert lifecycle[3][-1] == "b"


@pytest.mark.parametrize("failure_mode", ["nonzero", "exception", "timeout"])
def test_workload_failures_guarantee_finally_restoration(tmp_path, failure_mode):
    receipt_file = tmp_path / f"fail_{failure_mode}.json"
    calls: list[list[str]] = []

    def _run_cmd(args, **kwargs):
        del kwargs
        calls.append(list(args))
        if args[3:7] == ["models", "recipes", "running", "--json"]:
            return _completed(args, 0, json.dumps({"ok": True, "data": {"containers": []}}))
        if args[3:6] == ["models", "recipes", "unload"]:
            return _completed(args, 0, "unloaded\n")
        if args[3:6] == ["models", "recipes", "load"]:
            return _completed(args, 0, "loaded\n")
        if args[3:6] == ["models", "recipes", "status"]:
            return _completed(args, 0, json.dumps({"state": "running", "running": True, "health": "healthy"}))
        if args[0] == "train-bin":
            if failure_mode == "nonzero":
                return _completed(args, 2, stderr="oom failure")
            if failure_mode == "timeout":
                raise subprocess.TimeoutExpired(cmd=args, timeout=10)
        raise AssertionError(f"unexpected call: {args}")

    def _raising_workload():
        raise RuntimeError("boom inside trainer")

    spec = MaintenanceSpec(
        targets=(
            ManagedRecipeTarget(model="a", verify_preflight=False),
            ManagedRecipeTarget(model="b", verify_preflight=False),
        ),
        workload_args=("train-bin",) if failure_mode != "exception" else (),
        workload_timeout_seconds=10,
        receipt_path=str(receipt_file),
    )
    res = run_maintenance_window(
        spec,
        workload_fn=_raising_workload if failure_mode == "exception" else None,
        _run_cmd=_run_cmd,
        _run_smi=_fake_smi_factory([20000, 400, 20000]),
        _read_meminfo=lambda: None,
    )

    assert res["ok"] is False
    assert res["status"] == "workload_failed_restored"
    assert res["restoration_ok"] is True
    assert res["receipt_written"] is True
    assert receipt_file.is_file()
    reloaded = [c[-1] for c in calls if c[3:6] == ["models", "recipes", "load"]]
    assert reloaded == ["b", "a"]


def test_partial_unload_failure_restores_only_unloaded_targets(tmp_path):
    calls: list[list[str]] = []

    def _run_cmd(args, **kwargs):
        del kwargs
        calls.append(list(args))
        if args[3:7] == ["models", "recipes", "running", "--json"]:
            return _completed(args, 0, json.dumps({"ok": True, "data": {"containers": []}}))
        if args[3:6] == ["models", "recipes", "unload"]:
            if args[-1] == "b":
                return _completed(args, 1, stderr="cannot stop b")
            return _completed(args, 0, "ok")
        if args[3:6] == ["models", "recipes", "load"]:
            return _completed(args, 0, "ok")
        if args[3:6] == ["models", "recipes", "status"]:
            return _completed(args, 0, json.dumps({"state": "running", "running": True, "health": "healthy"}))
        if args == ["trainer"]:
            pytest.fail("workload must not run if unload fails")
        raise AssertionError(f"unexpected call: {args}")

    spec = MaintenanceSpec(
        targets=(
            ManagedRecipeTarget(model="a", verify_preflight=False),
            ManagedRecipeTarget(model="b", verify_preflight=False),
        ),
        workload_args=("trainer",),
        receipt_path=str(tmp_path / "partial_unload.json"),
    )
    res = run_maintenance_window(
        spec,
        _run_cmd=_run_cmd,
        _run_smi=_fake_smi_factory([1000]),
        _read_meminfo=lambda: None,
    )

    assert res["ok"] is False
    assert res["status"] == "unload_failed_restored"
    assert res["restoration_ok"] is True
    assert res["workload_result"]["executed"] is False
    assert [c[-1] for c in calls if c[3:6] == ["models", "recipes", "load"]] == ["a"]


def test_restoration_failure_continues_remaining_targets():
    calls: list[list[str]] = []

    def _run_cmd(args, **kwargs):
        del kwargs
        calls.append(list(args))
        if args[3:7] == ["models", "recipes", "running", "--json"]:
            return _completed(args, 0, json.dumps({"ok": True, "data": {"containers": []}}))
        if args[3:6] == ["models", "recipes", "unload"]:
            return _completed(args, 0, "ok")
        if args[3:6] == ["models", "recipes", "load"]:
            if args[-1] == "b":
                return _completed(args, 1, stderr="load b failed")
            return _completed(args, 0, "ok")
        if args[3:6] == ["models", "recipes", "status"]:
            return _completed(args, 0, json.dumps({"state": "running", "running": True, "health": "healthy"}))
        if args == ["trainer"]:
            return _completed(args, 0, "done")
        raise AssertionError(f"unexpected call: {args}")

    spec = MaintenanceSpec(
        targets=(
            ManagedRecipeTarget(model="a", verify_preflight=False),
            ManagedRecipeTarget(model="b", verify_preflight=False),
        ),
        workload_args=("trainer",),
    )
    res = run_maintenance_window(
        spec,
        _run_cmd=_run_cmd,
        _run_smi=_fake_smi_factory([1000]),
        _read_meminfo=lambda: None,
    )

    assert res["ok"] is False
    assert res["restoration_ok"] is False
    assert res["status"] == "restoration_failed"
    assert [c[-1] for c in calls if c[3:6] == ["models", "recipes", "load"]] == ["b", "a"]
    assert res["restore_events"][0]["restored_ok"] is False
    assert res["restore_events"][1]["restored_ok"] is True


def test_config_validation_rejects_raw_docker_localhost_and_bad_shapes(tmp_path):
    raw_docker_toml = tmp_path / "raw_docker.toml"
    raw_docker_toml.write_text('raw_docker = true\nworkload = ["true"]\n', encoding="utf-8")
    with pytest.raises(MaintenanceConfigError, match="raw Docker"):
        load_maintenance_config(raw_docker_toml)

    localhost_toml = tmp_path / "localhost.toml"
    localhost_toml.write_text(
        'workload = ["true"]\n[[targets]]\nmodel = "m1"\n'
        'preflight_base_url = "http://localhost:30001/v1"\npreflight_model = "m1"\n',
        encoding="utf-8",
    )
    with pytest.raises(MaintenanceConfigError, match="127.0.0.1"):
        load_maintenance_config(localhost_toml)

    bad_workload_toml = tmp_path / "raw_wl.toml"
    bad_workload_toml.write_text('workload = ["docker", "stop", "c1"]\n', encoding="utf-8")
    with pytest.raises(MaintenanceConfigError, match="raw container lifecycle"):
        load_maintenance_config(bad_workload_toml)

    dup_toml = tmp_path / "dup.toml"
    dup_toml.write_text(
        'workload = ["true"]\n[[targets]]\nmodel = "m1"\n[[targets]]\nmodel = "m1"\n',
        encoding="utf-8",
    )
    with pytest.raises(MaintenanceConfigError, match="duplicate target"):
        load_maintenance_config(dup_toml)


def test_forge_cli_end_to_end_confirmation_and_unredacted_json(tmp_path, monkeypatch, capsys):
    import anvil_serving.forge.cli as forge_cli
    import anvil_serving.forge.maintenance as forge_maint

    cfg_path = tmp_path / "maint.toml"
    cfg_path.write_text(
        'workload = ["python3", "-c", "print(1)"]\n'
        '[[targets]]\nmodel = "m1"\ncontainer = "c1"\nverify_preflight = false\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(
        forge_cli,
        "capture_host_snapshot",
        lambda: {"observed_at_utc": "2026-12-05T00:00:00+00:00", "gpus": [], "host_ram": None, "running_recipes": []},
    )
    assert cli.main(["forge", "maintenance", "snapshot", "--json"]) == 0
    snap_env = json.loads(capsys.readouterr().out)
    assert snap_env["ok"] is True

    assert cli.main(["forge", "maintenance", "validate", "--config", str(cfg_path), "--json"]) == 0
    val_env = json.loads(capsys.readouterr().out)
    assert val_env["ok"] is True
    assert val_env["data"]["targets"][0]["model"] == "m1"

    # Dry-run succeeds without --confirm and preserves plan details without `<redacted>`
    monkeypatch.setattr(
        forge_maint,
        "_query_running_recipes",
        lambda _cmd: [],
    )
    monkeypatch.setattr(forge_maint, "_query_gpu_vram", lambda _smi: [])
    monkeypatch.setattr(forge_maint, "_read_linux_meminfo", lambda: None)
    assert cli.main(["forge", "maintenance", "run", "--config", str(cfg_path), "--dry-run", "--json"]) == 0
    dry_env = json.loads(capsys.readouterr().out)
    assert dry_env["ok"] is True
    assert dry_env["data"]["status"] == "dry_run"
    assert dry_env["data"]["plan"]["unload_steps"][0]["managed_args"][-1] == "m1"

    # Non-dry-run without --confirm is refused (safety exit code 3)
    assert cli.main(["forge", "maintenance", "run", "--config", str(cfg_path), "--json"]) == 3
    err_env = json.loads(capsys.readouterr().out)
    assert err_env["ok"] is False
    assert err_env["error"]["code"] == "confirmation_required"

    # Confirmed run maps workload_failed_restored -> exit 1, completed -> exit 0
    monkeypatch.setattr(
        forge_cli,
        "run_maintenance_window",
        lambda spec, *, dry_run=False: {
            "schema_version": MAINTENANCE_RECEIPT_SCHEMA,
            "ok": True,
            "status": "completed",
            "dry_run": dry_run,
            "restoration_ok": True,
            "elapsed_ms": 5,
            "receipt_path": spec.receipt_path,
        },
    )
    assert cli.main(["forge", "maintenance", "run", "--config", str(cfg_path), "--confirm", "--json"]) == 0
    ok_env = json.loads(capsys.readouterr().out)
    assert ok_env["ok"] is True
    assert ok_env["data"]["status"] == "completed"

    monkeypatch.setattr(
        forge_cli,
        "run_maintenance_window",
        lambda spec, *, dry_run=False: {
            "schema_version": MAINTENANCE_RECEIPT_SCHEMA,
            "ok": False,
            "status": "workload_failed_restored",
            "dry_run": dry_run,
            "restoration_ok": True,
            "elapsed_ms": 5,
            "receipt_path": spec.receipt_path,
        },
    )
    assert cli.main(["forge", "maintenance", "run", "--config", str(cfg_path), "--confirm", "--json"]) == 1
    wfail_env = json.loads(capsys.readouterr().out)
    assert wfail_env["ok"] is False
    assert wfail_env["error"]["code"] == "maintenance_workload_failed"

    monkeypatch.setattr(
        forge_cli,
        "run_maintenance_window",
        lambda spec, *, dry_run=False: {
            "schema_version": MAINTENANCE_RECEIPT_SCHEMA,
            "ok": False,
            "status": "restoration_failed",
            "dry_run": dry_run,
            "restoration_ok": False,
            "elapsed_ms": 5,
            "receipt_path": spec.receipt_path,
        },
    )
    assert cli.main(["forge", "maintenance", "run", "--config", str(cfg_path), "--confirm", "--json"]) == 5
    rfail_env = json.loads(capsys.readouterr().out)
    assert rfail_env["ok"] is False
    assert rfail_env["error"]["code"] == "maintenance_restoration_failed"


def test_unhealthy_and_status_timeout_fail_restoration():
    clock = [0.0]

    def _run_unhealthy(args, **kwargs):
        del kwargs
        if args[3:7] == ["models", "recipes", "running", "--json"]:
            return _completed(args, 0, json.dumps({"ok": True, "data": {"containers": []}}))
        if args[3:6] in (["models", "recipes", "unload"], ["models", "recipes", "load"]):
            return _completed(args, 0, "ok")
        if args[3:6] == ["models", "recipes", "status"]:
            return _completed(
                args,
                0,
                json.dumps({"state": "running", "running": True, "health": "unhealthy"}),
            )
        if args == ["trainer"]:
            return _completed(args, 0, "ok")
        raise AssertionError(f"unexpected call: {args}")

    spec = MaintenanceSpec(
        targets=(ManagedRecipeTarget(model="m1", verify_preflight=False),),
        workload_args=("trainer",),
        health_timeout_seconds=10,
        health_poll_seconds=2.0,
    )
    res_unhealthy = run_maintenance_window(
        spec,
        _run_cmd=_run_unhealthy,
        _run_smi=_fake_smi_factory([1000]),
        _read_meminfo=lambda: None,
        _sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        _monotonic=lambda: clock[0],
    )
    assert res_unhealthy["ok"] is False
    assert res_unhealthy["restoration_ok"] is False
    assert res_unhealthy["status"] == "restoration_failed"
    assert res_unhealthy["restore_events"][0]["health"]["attempts"] == 1

    clock[0] = 0.0

    def _run_starting(args, **kwargs):
        del kwargs
        if args[3:7] == ["models", "recipes", "running", "--json"]:
            return _completed(args, 0, json.dumps({"ok": True, "data": {"containers": []}}))
        if args[3:6] in (["models", "recipes", "unload"], ["models", "recipes", "load"]):
            return _completed(args, 0, "ok")
        if args[3:6] == ["models", "recipes", "status"]:
            return _completed(
                args,
                0,
                json.dumps({"state": "running", "running": True, "health": "starting"}),
            )
        if args == ["trainer"]:
            return _completed(args, 0, "ok")
        raise AssertionError(f"unexpected call: {args}")

    res_timeout = run_maintenance_window(
        spec,
        _run_cmd=_run_starting,
        _run_smi=_fake_smi_factory([1000]),
        _read_meminfo=lambda: None,
        _sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        _monotonic=lambda: clock[0],
    )
    assert res_timeout["ok"] is False
    assert res_timeout["restoration_ok"] is False
    assert res_timeout["status"] == "restoration_failed"
    assert res_timeout["restore_events"][0]["health"]["attempts"] >= 2


def test_native_service_status_polling_and_validation_hardening(tmp_path, capsys):
    # 1. Native service-bound recipe status: supervisor.running=False must keep polling / time out
    status_seq = [False, True]
    idx = [0]
    clock = [0.0]

    def _run_native_recover(args, **kwargs):
        del kwargs
        if args[3:7] == ["models", "recipes", "running", "--json"]:
            return _completed(args, 0, json.dumps({"ok": True, "data": {"containers": []}}))
        if args[3:6] in (["models", "recipes", "unload"], ["models", "recipes", "load"]):
            return _completed(args, 0, "ok")
        if args[3:6] == ["models", "recipes", "status"]:
            running_flag = status_seq[min(idx[0], len(status_seq) - 1)]
            idx[0] += 1
            return _completed(
                args,
                0,
                json.dumps(
                    {
                        "applied": False,
                        "services": [
                            {"id": "flare", "supervisor": {"running": running_flag, "state": "active" if running_flag else "activating"}}
                        ],
                    }
                ),
            )
        if args == ["trainer"]:
            return _completed(args, 0, "ok")
        raise AssertionError(f"unexpected call: {args}")

    spec = MaintenanceSpec(
        targets=(ManagedRecipeTarget(model="native-flare", verify_preflight=False),),
        workload_args=("trainer",),
        health_timeout_seconds=10,
        health_poll_seconds=2.0,
    )
    res_native = run_maintenance_window(
        spec,
        _run_cmd=_run_native_recover,
        _run_smi=_fake_smi_factory([1000]),
        _read_meminfo=lambda: None,
        _sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        _monotonic=lambda: clock[0],
    )
    assert res_native["ok"] is True
    assert res_native["restore_events"][0]["health"]["attempts"] == 2

    # Permanently stopped native service fails restoration instead of passing on attempt 1
    clock[0] = 0.0

    def _run_native_stopped(args, **kwargs):
        del kwargs
        if args[3:7] == ["models", "recipes", "running", "--json"]:
            return _completed(args, 0, json.dumps({"ok": True, "data": {"containers": []}}))
        if args[3:6] in (["models", "recipes", "unload"], ["models", "recipes", "load"]):
            return _completed(args, 0, "ok")
        if args[3:6] == ["models", "recipes", "status"]:
            return _completed(
                args,
                0,
                json.dumps({"applied": False, "services": [{"id": "flare", "supervisor": {"running": False, "state": "inactive"}}]}),
            )
        if args == ["trainer"]:
            return _completed(args, 0, "ok")
        raise AssertionError(f"unexpected call: {args}")

    res_native_stopped = run_maintenance_window(
        spec,
        _run_cmd=_run_native_stopped,
        _run_smi=_fake_smi_factory([1000]),
        _read_meminfo=lambda: None,
        _sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        _monotonic=lambda: clock[0],
    )
    assert res_native_stopped["ok"] is False
    assert res_native_stopped["status"] == "restoration_failed"
    assert res_native_stopped["restore_events"][0]["health"]["attempts"] >= 2

    # 2. NaN health_poll_seconds, unclosed quotes, flag-prefixed docker bypass, and orphaned per-target CLI flags
    nan_toml = tmp_path / "nan.toml"
    nan_toml.write_text('health_poll_seconds = nan\nworkload = ["true"]\n', encoding="utf-8")
    with pytest.raises(MaintenanceConfigError, match="finite number"):
        load_maintenance_config(nan_toml)

    bad_quote_toml = tmp_path / "bad_quote.toml"
    bad_quote_toml.write_text('workload = "python -c \\"unclosed"\n', encoding="utf-8")
    with pytest.raises(MaintenanceConfigError, match="invalid shell quoting"):
        load_maintenance_config(bad_quote_toml)

    flag_docker_toml = tmp_path / "flag_docker.toml"
    flag_docker_toml.write_text('workload = ["docker", "--context", "prod", "stop", "c1"]\n', encoding="utf-8")
    with pytest.raises(MaintenanceConfigError, match="raw container lifecycle"):
        load_maintenance_config(flag_docker_toml)

    cfg_path = tmp_path / "maint2.toml"
    cfg_path.write_text('workload = ["true"]\n[[targets]]\nmodel = "m1"\n', encoding="utf-8")
    assert cli.main(["forge", "maintenance", "validate", "--config", str(cfg_path), "--no-preflight", "--json"]) == 2
    bad_cli_env = json.loads(capsys.readouterr().out)
    assert bad_cli_env["ok"] is False
    assert bad_cli_env["error"]["code"] == "invalid_maintenance_config"


def test_preflight_reasoning_headroom_tokens_validation_and_args(tmp_path: Path) -> None:
    default_toml = tmp_path / "maint_default.toml"
    default_toml.write_text('workload = ["true"]\n[[targets]]\nmodel = "m1"\n', encoding="utf-8")
    spec_default = load_maintenance_config(default_toml)
    assert spec_default.targets[0].preflight_reasoning_headroom_tokens == 0
    assert "--reasoning-headroom-tokens" not in build_preflight_args(spec_default.targets[0])

    hr_toml = tmp_path / "maint_hr.toml"
    hr_toml.write_text(
        'workload = ["true"]\n[[targets]]\nmodel = "m1"\npreflight_reasoning_headroom_tokens = 1024\n',
        encoding="utf-8",
    )
    spec_hr = load_maintenance_config(hr_toml)
    assert spec_hr.targets[0].preflight_reasoning_headroom_tokens == 1024
    pf_args = build_preflight_args(spec_hr.targets[0])
    assert "--reasoning-headroom-tokens" in pf_args
    idx = pf_args.index("--reasoning-headroom-tokens")
    assert pf_args[idx + 1] == "1024"
    assert spec_hr.targets[0].identity_dict()["preflight_reasoning_headroom_tokens"] == 1024

    max_hr_toml = tmp_path / "maint_max_hr.toml"
    max_hr_toml.write_text(
        'workload = ["true"]\n[[targets]]\nmodel = "m1"\npreflight_reasoning_headroom_tokens = 65280\n',
        encoding="utf-8",
    )
    assert load_maintenance_config(max_hr_toml).targets[0].preflight_reasoning_headroom_tokens == 65280

    for raw_val in ("-1", "true", '"1024"', "65281", "65536"):
        bad_toml = tmp_path / "maint_bad_hr.toml"
        bad_toml.write_text(
            f'workload = ["true"]\n[[targets]]\nmodel = "m1"\npreflight_reasoning_headroom_tokens = {raw_val}\n',
            encoding="utf-8",
        )
        with pytest.raises(MaintenanceConfigError, match="preflight_reasoning_headroom_tokens"):
            load_maintenance_config(bad_toml)
