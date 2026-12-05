"""Tests for ``anvil_serving.forge.package``, ``_merge_worker``, and ``forge package`` CLI."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import types
import tomllib

import pytest

from anvil_serving import cli as root_cli, serve_recipes
from anvil_serving.forge import _merge_worker
from anvil_serving.forge.package import (
    PACKAGE_RECEIPT_SCHEMA,
    PackageConfigError,
    load_package_config,
    run_packaging,
)
from anvil_serving.forge.registry import AdapterRegistryIOError, register_adapter


def _write_toml(path: Path, text: str) -> Path:
    path.write_text(text.strip() + "\n", encoding="utf-8")
    return path


def _setup_model_and_adapter(tmp_path: Path) -> tuple[Path, Path]:
    base_dir = tmp_path / "base-model"
    base_dir.mkdir()
    (base_dir / "config.json").write_text('{"model_type": "qwen4"}\n', encoding="utf-8")
    adir = tmp_path / "adapter"
    adir.mkdir()
    (adir / "adapter_config.json").write_text('{"r": 16}\n', encoding="utf-8")
    (adir / "adapter_model.safetensors").write_bytes(b"adapter-weights")
    return base_dir, adir


def test_package_config_guards_and_promoted_refusal(tmp_path: Path) -> None:
    base_dir, adir = _setup_model_and_adapter(tmp_path)

    # Example config parses and validates cleanly (only validate syntax/path-less invariants or override paths).
    repo_root = Path(__file__).resolve().parents[2]
    example_cfg_path = repo_root / "examples" / "forge" / "flare-package.example.toml"
    example_raw = tomllib.loads(example_cfg_path.read_text(encoding="utf-8"))
    assert example_raw["export_args"] == ["--expert-scale-compression", "csf"]
    assert not example_raw.get("serve_image", "").startswith("-")
    cfg_example = load_package_config(
        example_cfg_path,
        output_dir_override=str(tmp_path / "ex-out"),
        candidate_recipe_override=str(tmp_path / "ex-cand.toml"),
    )
    assert cfg_example.export_output_path is not None
    assert cfg_example.export_output_path.endswith(".safetensors")

    # Rejects shared serve-recipes.toml target and symlinks to it
    shared_target = tmp_path / "serve-recipes.toml"
    shared_target.write_text('schema = "anvil-serving.serve-recipes/v1"\n', encoding="utf-8")
    link_target = tmp_path / "alias-cand.toml"
    os.symlink(shared_target, link_target)
    for bad_target in (shared_target, link_target):
        cfg_shared = _write_toml(
            tmp_path / f"shared_{bad_target.name}.toml",
            f"""
            package_id = "bad-shared"
            output_dir = "{tmp_path / 'out'}"
            trainer_python = "{sys.executable}"
            base_model_path = "{base_dir}"
            adapter_dir = "{adir}"
            candidate_recipe_path = "{bad_target}"
            """,
        )
        with pytest.raises(PackageConfigError, match="promoted registry"):
            load_package_config(cfg_shared)

    # Rejects overwriting existing verified/promoted/[recipe.activation] or non-list recipe targets
    prom_rec = _write_toml(
        tmp_path / "prom.toml",
        """
        schema = "anvil-serving.serve-recipes/v1"
        [[recipe]]
        model = "prod-model"
        status = "candidate"
        [recipe.activation.primary]
        plan = "prod"
        direction = "promote"
        compose_service = "flare-p0"
        """,
    )
    cfg_prom = _write_toml(
        tmp_path / "prom_pkg.toml",
        f"""
        package_id = "bad-prom"
        output_dir = "{tmp_path / 'out'}"
        trainer_python = "{sys.executable}"
        base_model_path = "{base_dir}"
        adapter_dir = "{adir}"
        candidate_recipe_path = "{prom_rec}"
        overwrite_candidate_recipe = true
        """,
    )
    with pytest.raises(PackageConfigError, match="verified/promoted recipe"):
        load_package_config(cfg_prom)

    nonlist_rec = _write_toml(
        tmp_path / "nonlist.toml",
        """
        [recipe]
        model = "weird"
        """,
    )
    cfg_nonlist = _write_toml(
        tmp_path / "nonlist_pkg.toml",
        f"""
        package_id = "bad-nonlist"
        output_dir = "{tmp_path / 'out'}"
        trainer_python = "{sys.executable}"
        base_model_path = "{base_dir}"
        adapter_dir = "{adir}"
        candidate_recipe_path = "{nonlist_rec}"
        overwrite_candidate_recipe = true
        """,
    )
    with pytest.raises(PackageConfigError, match="non-list 'recipe'"):
        load_package_config(cfg_nonlist)

    # Rejects raw docker/shell binaries and reserved flags in export_args & ignition_binary
    for bad_args, match_re in (
        ('["/usr/bin/docker", "run"]', "raw docker"),
        ('["--model", "/tmp/x"]', "--model"),
        ('["--model=/tmp/x"]', "--model"),
        ('["--output", "/tmp/y"]', "--output"),
        ('["--output=/tmp/y"]', "--output"),
        ('["http://localhost:39365"]', "127.0.0.1"),
    ):
        cfg_bad_args = _write_toml(
            tmp_path / "bad_args.toml",
            f"""
            package_id = "bad-args"
            output_dir = "{tmp_path / 'out'}"
            trainer_python = "{sys.executable}"
            base_model_path = "{base_dir}"
            adapter_dir = "{adir}"
            export_args = {bad_args}
            """,
        )
        with pytest.raises(PackageConfigError, match=match_re):
            load_package_config(cfg_bad_args)

    cfg_bad_bin = _write_toml(
        tmp_path / "bad_bin.toml",
        f"""
        package_id = "bad-bin"
        output_dir = "{tmp_path / 'out'}"
        trainer_python = "{sys.executable}"
        ignition_binary = "sh"
        base_model_path = "{base_dir}"
        adapter_dir = "{adir}"
        """,
    )
    with pytest.raises(PackageConfigError, match="disallowed ignition_binary"):
        load_package_config(cfg_bad_bin)

    for bad_checks in ("smoke,unknown_probe", "smoke,thinking"):
        cfg_bad_checks = _write_toml(
            tmp_path / "bad_checks.toml",
            f"""
            package_id = "bad-checks"
            output_dir = "{tmp_path / 'out'}"
            trainer_python = "{sys.executable}"
            base_model_path = "{base_dir}"
            adapter_dir = "{adir}"
            preflight_checks = "{bad_checks}"
            """,
        )
        with pytest.raises(PackageConfigError, match="unsupported preflight_checks"):
            load_package_config(cfg_bad_checks)

    cfg_valid_checks = _write_toml(
        tmp_path / "valid_checks.toml",
        f"""
        package_id = "valid-checks"
        output_dir = "{tmp_path / 'out'}"
        trainer_python = "{sys.executable}"
        base_model_path = "{base_dir}"
        adapter_dir = "{adir}"
        preflight_checks = "smoke,needle,long-tools,streaming-tools,responses"
        """,
    )
    assert (
        load_package_config(cfg_valid_checks).preflight_checks
        == "smoke,needle,long-tools,streaming-tools,responses"
    )
    assert load_package_config(cfg_valid_checks).preflight_reasoning_headroom_tokens == 0

    cfg_max_hr = _write_toml(
        tmp_path / "max_headroom.toml",
        f"""
        package_id = "max-hr-pkg"
        output_dir = "{tmp_path / 'out-max-hr'}"
        export_format = "merged_bf16"
        trainer_python = "{sys.executable}"
        base_model_path = "{base_dir}"
        adapter_dir = "{adir}"
        run_preflight = true
        preflight_base_url = "http://127.0.0.1:39365/v1"
        preflight_reasoning_headroom_tokens = 65280
        """,
    )
    assert load_package_config(cfg_max_hr).preflight_reasoning_headroom_tokens == 65280

    cfg_hr = _write_toml(
        tmp_path / "headroom.toml",
        f"""
        package_id = "hr-pkg"
        output_dir = "{tmp_path / 'out-hr'}"
        export_format = "merged_bf16"
        trainer_python = "{sys.executable}"
        base_model_path = "{base_dir}"
        adapter_dir = "{adir}"
        run_preflight = true
        preflight_base_url = "http://127.0.0.1:39365/v1"
        preflight_reasoning_headroom_tokens = 1024
        """,
    )
    loaded_hr = load_package_config(cfg_hr)
    assert loaded_hr.preflight_reasoning_headroom_tokens == 1024
    dry_hr = run_packaging(loaded_hr, dry_run=True)
    assert "--reasoning-headroom-tokens" in dry_hr["preflight_args"]
    hr_idx = dry_hr["preflight_args"].index("--reasoning-headroom-tokens")
    assert dry_hr["preflight_args"][hr_idx + 1] == "1024"

    recorded_cmds: list[list[str]] = []

    def _exec_hr_runner(args, *, timeout=None):
        recorded_cmds.append(list(args))
        if "_merge_worker.py" in str(args[1]):
            spec = json.loads(Path(args[3]).read_text(encoding="utf-8"))
            mdir = Path(spec["merged_output_dir"])
            mdir.mkdir(parents=True, exist_ok=True)
            (mdir / "model.safetensors").write_bytes(b"weights")
            Path(spec["metrics_path"]).write_text(
                json.dumps({"run_id": spec["run_id"], "ok": True}), encoding="utf-8"
            )
            return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout='{"ok": true}', stderr="")

    exec_hr = run_packaging(loaded_hr, dry_run=False, _run_cmd=_exec_hr_runner)
    assert exec_hr["ok"] is True
    assert exec_hr["stages"]["preflight"]["ok"] is True
    pf_cmds = [cmd for cmd in recorded_cmds if "preflight" in cmd]
    assert len(pf_cmds) == 1
    assert "--reasoning-headroom-tokens" in pf_cmds[0]
    assert pf_cmds[0][pf_cmds[0].index("--reasoning-headroom-tokens") + 1] == "1024"

    for bad_hr in ("-1", "true", '"1024"', "65281", "65536"):
        cfg_bad_hr = _write_toml(
            tmp_path / "bad_hr.toml",
            f"""
            package_id = "bad-hr"
            output_dir = "{tmp_path / 'out'}"
            trainer_python = "{sys.executable}"
            base_model_path = "{base_dir}"
            adapter_dir = "{adir}"
            preflight_reasoning_headroom_tokens = {bad_hr}
            """,
        )
        with pytest.raises(PackageConfigError, match="preflight_reasoning_headroom_tokens"):
            load_package_config(cfg_bad_hr)

    cfg_local = _write_toml(
        tmp_path / "local_pf.toml",
        f"""
        package_id = "bad-pf"
        output_dir = "{tmp_path / 'out'}"
        trainer_python = "{sys.executable}"
        base_model_path = "{base_dir}"
        adapter_dir = "{adir}"
        run_preflight = true
        preflight_base_url = "http://localhost:39365/v1"
        """,
    )
    with pytest.raises(PackageConfigError, match="127.0.0.1"):
        load_package_config(cfg_local)

    # export_output_path without .safetensors gets normalized on flare_nvfp4_csf
    cfg_no_ext = _write_toml(
        tmp_path / "no_ext.toml",
        f"""
        package_id = "no-ext"
        output_dir = "{tmp_path / 'out'}"
        export_format = "flare_nvfp4_csf"
        export_output_path = "{tmp_path / 'out' / 'custom_export'}"
        trainer_python = "{sys.executable}"
        base_model_path = "{base_dir}"
        adapter_dir = "{adir}"
        """,
    )
    loaded_no_ext = load_package_config(cfg_no_ext)
    assert loaded_no_ext.export_output_path == str(tmp_path / "out" / "custom_export.safetensors")


def test_package_adapter_registry_crosscheck_and_corrupt_registry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_dir, adir = _setup_model_and_adapter(tmp_path)
    reg_p = tmp_path / "adapters.json"
    register_adapter(
        adapter_id="cand-reg",
        adapter_dir=adir,
        base_model=str(base_dir),
        base_model_revision="rev-123",
        registry_path=reg_p,
    )

    other_base = tmp_path / "other-base"
    other_base.mkdir()
    cfg_wrong_base = _write_toml(
        tmp_path / "wrong_base.toml",
        f"""
        package_id = "wrong-base"
        output_dir = "{tmp_path / 'out'}"
        trainer_python = "{sys.executable}"
        adapter_id = "cand-reg"
        registry_path = "{reg_p}"
        base_model_path = "{other_base}"
        """,
    )
    with pytest.raises(PackageConfigError, match="base_model_path .* disagrees"):
        load_package_config(cfg_wrong_base)

    cfg_wrong_rev = _write_toml(
        tmp_path / "wrong_rev.toml",
        f"""
        package_id = "wrong-rev"
        output_dir = "{tmp_path / 'out'}"
        trainer_python = "{sys.executable}"
        adapter_id = "cand-reg"
        registry_path = "{reg_p}"
        base_model_revision = "rev-999"
        """,
    )
    with pytest.raises(PackageConfigError, match="base_model_revision .* disagrees"):
        load_package_config(cfg_wrong_rev)

    # Corrupt registry -> AdapterRegistryIOError in Python API and exit 1 in CLI
    reg_p.write_text("{corrupt json", encoding="utf-8")
    cfg_ok = _write_toml(
        tmp_path / "corrupt_reg.toml",
        f"""
        package_id = "corrupt-reg"
        output_dir = "{tmp_path / 'out'}"
        trainer_python = "{sys.executable}"
        adapter_id = "cand-reg"
        registry_path = "{reg_p}"
        """,
    )
    with pytest.raises(AdapterRegistryIOError):
        load_package_config(cfg_ok)

    assert root_cli.main(["forge", "package", "validate", "--config", str(cfg_ok), "--json"]) == 1
    out_val = json.loads(capsys.readouterr().out)
    assert out_val["error"]["code"] == "adapter_registry_io_error"
    assert root_cli.main(["forge", "package", "run", "--config", str(cfg_ok), "--confirm", "--json"]) == 1
    out_run = json.loads(capsys.readouterr().out)
    assert out_run["error"]["code"] == "adapter_registry_io_error"


def test_run_packaging_full_flare_export_and_serve_recipes_compatibility(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_dir, adir = _setup_model_and_adapter(tmp_path)
    reg_p = tmp_path / "adapters.json"
    register_adapter(adapter_id="cand-v2", adapter_dir=adir, base_model=str(base_dir), registry_path=reg_p)

    out_dir = tmp_path / "pkg-out"
    maint_p = _write_toml(tmp_path / "maint.toml", "workload_timeout_seconds = 60\n")
    cfg_p = _write_toml(
        tmp_path / "pkg.toml",
        f"""
        package_id = "qwen4-cand-pkg"
        output_dir = "{out_dir}"
        export_format = "flare_nvfp4_csf"
        trainer_python = "{sys.executable}"
        adapter_id = "cand-v2"
        registry_path = "{reg_p}"
        candidate_recipe_name = "qwen4-forge-cand"
        serve_image = "local-inference-lab/flare-runtime:candidate"
        export_args = ["--expert-scale-compression", "csf"]
        run_preflight = true
        preflight_base_url = "http://127.0.0.1:39365/v1"
        preflight_timeout_seconds = 90
        maintenance_config_path = "{maint_p}"
        """,
    )
    cfg = load_package_config(cfg_p)

    dry = run_packaging(cfg, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["promotion_applied"] is False
    assert not (out_dir / "package-receipt.json").exists()

    calls: list[list[str]] = []

    def _fake_cmd(args, *, timeout=None):
        calls.append(list(args))
        if "_merge_worker.py" in str(args[1]):
            spec = json.loads(Path(args[3]).read_text(encoding="utf-8"))
            mdir = Path(spec["merged_output_dir"])
            mdir.mkdir(parents=True, exist_ok=True)
            (mdir / "model.safetensors").write_bytes(b"merged-bf16-weights")
            Path(spec["metrics_path"]).write_text(
                json.dumps(
                    {
                        "run_id": spec["run_id"],
                        "ok": True,
                        "effective_dtype": "torch.bfloat16",
                        "elapsed_s": 0.2,
                        "total_params": 42,
                    }
                ),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(args, 0, stdout="merged ok", stderr="")
        if args[0] == "ignition" and args[1] == "export":
            # Verify positional <merged_dir> and absence of --model
            assert args[2] == str(out_dir / "merged_bf16")
            assert "--model" not in args
            assert "--expert-scale-compression" in args
            out_idx = args.index("--output") + 1
            exp_p = Path(args[out_idx])
            assert exp_p.suffix == ".safetensors"
            exp_p.parent.mkdir(parents=True, exist_ok=True)
            exp_p.write_bytes(b"csf-nvfp4-package-bytes")
            return subprocess.CompletedProcess(args, 0, stdout="exported", stderr="")
        assert "--timeout" in args and args[args.index("--timeout") + 1] == "90"
        return subprocess.CompletedProcess(args, 0, stdout='{"ok": true}', stderr="")

    maint_calls = []

    def _fake_maint(spec, *, dry_run=False, workload_fn=None):
        maint_calls.append(dry_run)
        res = workload_fn()
        return {"ok": True, "status": "completed", "restoration_ok": True, "workload_result": res}

    receipt = run_packaging(cfg, _run_cmd=_fake_cmd, _maintenance_runner=_fake_maint)
    assert receipt["ok"] is True
    assert receipt["schema_version"] == PACKAGE_RECEIPT_SCHEMA
    assert receipt["promotion_applied"] is False
    assert len(maint_calls) == 1
    assert len(calls) == 3  # merge + ignition export + eval preflight
    assert receipt["exported_sha256"] == hashlib.sha256(b"csf-nvfp4-package-bytes").hexdigest()

    cand_recipe = Path(receipt["candidate_recipe_path"])
    assert cand_recipe.is_file()
    parsed_cand = tomllib.loads(cand_recipe.read_text(encoding="utf-8"))
    rec0 = parsed_cand["recipe"][0]
    assert rec0["status"] == "candidate"
    assert "activation_roles" not in rec0
    assert rec0["serve"]["image"] == "local-inference-lab/flare-runtime:candidate"
    assert rec0["lineage"]["merged_sha256"] == receipt["merged_sha256"]
    assert rec0["lineage"]["exported_sha256"] == receipt["exported_sha256"]
    assert "<redacted>" not in json.dumps(receipt)

    # Emitted candidate recipe must be directly loadable by serve_recipes and CLI `models recipes`.
    loaded_reg = serve_recipes.load_registry(cand_recipe)
    assert loaded_reg["schema"] == "anvil-serving.serve-recipes/v1"
    serve_recipes.validate_recipe(loaded_reg["recipe"][0], require_loadable=True)
    assert (
        root_cli.main(["models", "recipes", "show", "qwen4-forge-cand", "--registry", str(cand_recipe)])
        == 0
    )
    show_stdout = capsys.readouterr().out
    assert "qwen4-forge-cand" in show_stdout
    assert (
        root_cli.main(
            [
                "models",
                "recipes",
                "load",
                "qwen4-forge-cand",
                "--container",
                "cand-c",
                "--gpu-device",
                "0",
                "--registry",
                str(cand_recipe),
                "--dry-run",
            ]
        )
        == 0
    )
    capsys.readouterr()


def test_run_packaging_failure_modes_and_broken_symlink_cleanup(tmp_path: Path) -> None:
    base_dir, adir = _setup_model_and_adapter(tmp_path)
    out_dir = tmp_path / "stale-out"
    out_dir.mkdir()
    (out_dir / "merge-metrics.json").write_text('{"run_id": "stale-old-run"}', encoding="utf-8")
    broken_export = tmp_path / "broken-export.safetensors"
    os.symlink(tmp_path / "does-not-exist", broken_export)

    cfg_p = _write_toml(
        tmp_path / "pkg_bf16.toml",
        f"""
        package_id = "bf16-only"
        output_dir = "{out_dir}"
        export_format = "flare_nvfp4_csf"
        export_output_path = "{broken_export}"
        trainer_python = "{sys.executable}"
        base_model_path = "{base_dir}"
        adapter_dir = "{adir}"
        """,
    )
    cfg = load_package_config(cfg_p)

    # 1) Stale run_id rejected & broken symlink cleaned safely
    def _stale_worker(args, *, timeout=None):
        spec = json.loads(Path(args[3]).read_text(encoding="utf-8"))
        Path(spec["metrics_path"]).write_text('{"run_id": "wrong-id", "ok": true}', encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    failed = run_packaging(cfg, _run_cmd=_stale_worker)
    assert not broken_export.is_symlink()
    assert failed["ok"] is False
    assert failed["status"] == "failed"
    assert "run_id mismatch" in str(failed["error"])
    assert not (out_dir / "candidate-recipe.toml").exists()

    # 2) ok != true in metrics rejected
    def _not_ok_worker(args, *, timeout=None):
        spec = json.loads(Path(args[3]).read_text(encoding="utf-8"))
        Path(spec["metrics_path"]).write_text(
            json.dumps({"run_id": spec["run_id"], "ok": False}), encoding="utf-8"
        )
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    failed_ok = run_packaging(cfg, _run_cmd=_not_ok_worker)
    assert failed_ok["ok"] is False
    assert "ok!=true" in str(failed_ok["error"])

    # 3) TimeoutExpired handled cleanly
    def _timeout_worker(args, *, timeout=None):
        raise subprocess.TimeoutExpired(args, timeout or 1, stderr=b"hung")

    failed_to = run_packaging(cfg, _run_cmd=_timeout_worker)
    assert failed_to["ok"] is False
    assert failed_to["stages"]["merge"]["timed_out"] is True

    # 4) Preflight failure prevents writing candidate-recipe.toml
    cfg_pf_p = _write_toml(
        tmp_path / "pkg_pf_fail.toml",
        f"""
        package_id = "pf-fail"
        output_dir = "{tmp_path / 'pf-out'}"
        export_format = "merged_bf16"
        trainer_python = "{sys.executable}"
        base_model_path = "{base_dir}"
        adapter_dir = "{adir}"
        run_preflight = true
        preflight_base_url = "http://127.0.0.1:39365/v1"
        """,
    )
    cfg_pf = load_package_config(cfg_pf_p)

    def _merge_ok_preflight_fail(args, *, timeout=None):
        if "_merge_worker.py" in str(args[1]):
            spec = json.loads(Path(args[3]).read_text(encoding="utf-8"))
            mdir = Path(spec["merged_output_dir"])
            mdir.mkdir(parents=True, exist_ok=True)
            (mdir / "model.safetensors").write_bytes(b"weights")
            Path(spec["metrics_path"]).write_text(
                json.dumps({"run_id": spec["run_id"], "ok": True}), encoding="utf-8"
            )
            return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
        return subprocess.CompletedProcess(args, 4, stdout="", stderr="preflight gate failed")

    failed_pf = run_packaging(cfg_pf, _run_cmd=_merge_ok_preflight_fail)
    assert failed_pf["ok"] is False
    assert failed_pf["stages"]["preflight"]["ok"] is False
    assert failed_pf["candidate_recipe_path"] is None
    assert not ((tmp_path / "pf-out") / "candidate-recipe.toml").exists()


def test_cli_package_validate_run_and_restoration_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base_dir, adir = _setup_model_and_adapter(tmp_path)
    maint_p = _write_toml(tmp_path / "maint.toml", "workload_timeout_seconds = 60\n")
    cfg_p = _write_toml(
        tmp_path / "cli_pkg.toml",
        f"""
        package_id = "cli-pkg"
        output_dir = "{tmp_path / 'cli-out'}"
        export_format = "merged_bf16"
        trainer_python = "{sys.executable}"
        base_model_path = "{base_dir}"
        adapter_dir = "{adir}"
        maintenance_config_path = "{maint_p}"
        """,
    )

    assert root_cli.main(["forge", "package", "validate", "--config", str(cfg_p), "--json"]) == 0
    out_val = json.loads(capsys.readouterr().out)
    assert out_val["data"]["ok"] is True
    assert out_val["data"]["promotion_applied"] is False
    assert "<redacted>" not in json.dumps(out_val)

    # Missing --confirm / --dry-run -> exit 3
    assert root_cli.main(["forge", "package", "run", "--config", str(cfg_p)]) == 3
    capsys.readouterr()

    assert root_cli.main(["forge", "package", "run", "--config", str(cfg_p), "--dry-run", "--json"]) == 0
    out_dry = json.loads(capsys.readouterr().out)
    assert out_dry["data"]["dry_run"] is True
    assert out_dry["data"]["promotion_applied"] is False
    assert "<redacted>" not in json.dumps(out_dry)

    # Simulated maintenance restoration_ok=False -> exit 5 (PartialResultError)
    monkeypatch.setattr(
        "anvil_serving.forge.package.run_maintenance_window",
        lambda spec, *, dry_run=False, workload_fn=None: {
            "ok": False,
            "status": "completed_restore_failed",
            "restoration_ok": False,
            "workload_result": {"ok": False, "error": "failed"},
        },
    )
    assert root_cli.main(["forge", "package", "run", "--config", str(cfg_p), "--confirm", "--json"]) == 5
    out_partial = json.loads(capsys.readouterr().out)
    assert out_partial["error"]["code"] == "maintenance_restoration_failed"
    assert out_partial["data"]["ok"] is False


def test_merge_worker_direct_with_packed_refs_and_dtype_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_dir = tmp_path / "qwen4-base"
    base_dir.mkdir()
    (base_dir / "config.json").write_text('{"model_type": "qwen4"}\n', encoding="utf-8")
    git_dir = base_dir / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git_dir / "packed-refs").write_text(
        "# pack-refs\nabcdef123456 refs/heads/main\n", encoding="utf-8"
    )
    adir = tmp_path / "adapter"
    adir.mkdir()
    merged_dir = tmp_path / "merged"
    metrics_path = tmp_path / "merge-metrics.json"

    class _FakeParam:
        def numel(self) -> int:
            return 10

    class _FakeMergedModel:
        def save_pretrained(self, out: str, *, safe_serialization: bool = True) -> None:
            Path(out, "model.safetensors").write_bytes(b"fake-merged")

        def parameters(self):
            return [_FakeParam(), _FakeParam()]

    class _FakePeft:
        @classmethod
        def from_pretrained(cls, base_model, adir_str: str):
            return cls()

        def merge_and_unload(self) -> _FakeMergedModel:
            return _FakeMergedModel()

    class _FakeTokenizer:
        @classmethod
        def from_pretrained(cls, path_str: str, **kwargs):
            return cls()

        def save_pretrained(self, out: str) -> None:
            Path(out, "tokenizer.json").write_text("{}", encoding="utf-8")

    seen_dtype_keys: list[str] = []

    class _FakeQwen4Loader:
        @classmethod
        def from_pretrained(cls, path_str: str, **kwargs):
            if "dtype" in kwargs:
                seen_dtype_keys.append("dtype")
                raise TypeError("unexpected keyword argument 'dtype'")
            seen_dtype_keys.append("torch_dtype")
            return object()

    fake_torch = types.SimpleNamespace(
        bfloat16="torch.bfloat16",
        float32="torch.float32",
        cuda=types.SimpleNamespace(is_available=lambda: True, device_count=lambda: 1),
    )
    fake_transformers = types.SimpleNamespace(
        AutoModelForCausalLM=object,
        AutoTokenizer=_FakeTokenizer,
        Qwen4MoeForConditionalGeneration=_FakeQwen4Loader,
    )
    fake_peft = types.SimpleNamespace(PeftModel=_FakePeft)

    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)
    monkeypatch.setitem(sys.modules, "peft", fake_peft)

    result = _merge_worker._run_merge(
        {
            "run_id": "worker-test-1",
            "base_model_path": str(base_dir),
            "base_model_revision": "abcdef123456",
            "adapter_dir": str(adir),
            "merged_output_dir": str(merged_dir),
            "metrics_path": str(metrics_path),
        }
    )
    assert seen_dtype_keys == ["dtype", "torch_dtype"]
    assert result["ok"] is True
    assert result["effective_dtype"] == "torch.bfloat16"
    assert result["total_params"] == 20
    assert (merged_dir / "model.safetensors").is_file()
    assert metrics_path.is_file()

    # Revision mismatch must raise
    with pytest.raises(RuntimeError, match="base_model_revision mismatch"):
        _merge_worker._verify_base_model_revision(base_dir, "wrong-sha")
