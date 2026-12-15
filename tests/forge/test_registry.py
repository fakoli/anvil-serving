"""Tests for ``anvil_serving.forge.registry`` and ``anvil-serving forge adapters``."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from anvil_serving import cli as root_cli
from anvil_serving.forge.registry import (
    ADAPTER_REGISTRY_SCHEMA,
    AdapterRegistryError,
    AdapterRegistryIOError,
    attach_eval_scorecard,
    compute_adapter_digests,
    inspect_adapter,
    list_adapters,
    register_adapter,
    retire_adapter,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_manifest(tmp_path: Path) -> tuple[Path, str]:
    ds_dir = tmp_path / "dataset"
    ds_dir.mkdir(parents=True, exist_ok=True)
    train_p = ds_dir / "train.jsonl"
    val_p = ds_dir / "val.jsonl"
    train_p.write_text('{"messages":[{"role":"user","content":"hi"},{"role":"assistant","content":"ok"}]}\n', encoding="utf-8")
    val_p.write_text('{"messages":[{"role":"user","content":"yo"},{"role":"assistant","content":"ok"}]}\n', encoding="utf-8")
    manifest_p = ds_dir / "manifest.json"
    manifest_obj = {
        "schema_version": "anvil.dataset.manifest/v1",
        "artifacts": {
            "train_jsonl": str(train_p),
            "train_sha256": _sha256_bytes(train_p.read_bytes()),
            "val_jsonl": str(val_p),
            "val_sha256": _sha256_bytes(val_p.read_bytes()),
        },
        "counts": {"train_records": 1, "val_records": 1},
    }
    manifest_bytes = json.dumps(manifest_obj).encode("utf-8")
    manifest_p.write_bytes(manifest_bytes)
    return manifest_p, _sha256_bytes(manifest_bytes)


def _make_adapter_dir(tmp_path: Path, name: str = "adapter") -> Path:
    adir = tmp_path / name
    adir.mkdir(parents=True, exist_ok=True)
    (adir / "adapter_config.json").write_text('{"r":16,"lora_alpha":32}\n', encoding="utf-8")
    (adir / "adapter_model.safetensors").write_bytes(b"fake-adapter-weights-v1")
    return adir


def _make_worker_receipt(
    tmp_path: Path,
    *,
    adir: Path,
    manifest_p: Path,
    manifest_sha: str,
    base_model: str = "synthetic-qwen4-base",
    status: str = "completed",
    ok: bool = True,
    verified: bool = True,
    metrics_override: dict[str, object] | None = None,
) -> Path:
    digests, _ = compute_adapter_digests(adir)
    receipt_p = tmp_path / "training-receipt.json"
    receipt_p.parent.mkdir(parents=True, exist_ok=True)
    metrics = metrics_override if metrics_override is not None else {
        "initial_step_loss": 0.91,
        "final_20step_avg_loss": 0.42,
        "baseline_val": {"mean_token_loss": 0.80, "perplexity": 2.225, "val_examples_scored": 4},
        "post_val": {"mean_token_loss": 0.51, "perplexity": 1.665, "val_examples_scored": 4},
        "optimizer_steps": 120,
        "elapsed_s": 45.2,
        "max_seq_len": 4096,
        "trainable_params": 1000,
        "total_params": 50000,
    }
    payload = {
        "schema_version": "anvil.forge.training-receipt/v1",
        "run_id": "run-abc123",
        "ok": ok,
        "status": status,
        "dry_run": False,
        "config": {
            "base_model_path": base_model,
            "base_model_revision": "rev-001",
            "family_preset": "qwen4_moe",
            "dataset_manifest_path": str(manifest_p),
            "expected_manifest_sha256": manifest_sha,
        },
        "manifest_verification": {
            "verified": verified,
            "manifest_path": str(manifest_p),
            "manifest_sha256": manifest_sha,
        },
        "metrics": metrics,
        "adapter_dir": str(adir),
        "adapter_digests": digests,
    }
    receipt_p.write_text(json.dumps(payload), encoding="utf-8")
    return receipt_p


def test_register_from_real_worker_receipt_and_inspect(tmp_path: Path) -> None:
    manifest_p, manifest_sha = _make_manifest(tmp_path)
    adir = _make_adapter_dir(tmp_path)
    base_dir = tmp_path / "base-model"
    base_dir.mkdir()
    receipt_p = _make_worker_receipt(
        tmp_path,
        adir=adir,
        manifest_p=manifest_p,
        manifest_sha=manifest_sha,
        base_model=str(base_dir),
    )
    reg_p = tmp_path / "forge" / "adapters.json"

    preview = register_adapter(
        adapter_id="qwen4-v2",
        training_receipt_path=receipt_p,
        registry_path=reg_p,
        dry_run=True,
    )
    assert preview["dry_run"] is True
    assert not reg_p.exists()

    reg = register_adapter(
        adapter_id="qwen4-v2",
        training_receipt_path=receipt_p,
        registry_path=reg_p,
        notes="initial candidate",
    )
    assert reg["ok"] is True
    assert reg_p.is_file()
    entry = reg["adapter"]
    assert entry["base_model_revision"] == "rev-001"
    assert entry["family_preset"] == "qwen4_moe"
    assert entry["dataset_manifest_sha256"] == manifest_sha
    summary = entry["training_metrics_summary"]
    assert summary["train_loss"] == 0.42
    assert summary["initial_step_loss"] == 0.91
    assert summary["eval_loss_before"] == 0.80
    assert summary["eval_perplexity_before"] == 2.225
    assert summary["eval_loss"] == 0.51
    assert summary["eval_perplexity"] == 1.665
    assert summary["train_steps"] == 120
    assert summary["elapsed_seconds"] == 45.2
    assert summary["effective_max_seq_len"] == 4096

    listed = list_adapters(registry_path=reg_p, lifecycle_state="candidate", base_model=str(base_dir))
    assert listed["schema_version"] == ADAPTER_REGISTRY_SCHEMA
    assert listed["count"] == 1

    inspected = inspect_adapter("qwen4-v2", registry_path=reg_p)
    assert inspected["ok"] is True
    assert inspected["integrity_ok"] is True
    assert inspected["integrity"]["dataset_manifest_sha256_match"] is True
    assert inspected["integrity"]["training_receipt_sha256_match"] is True


def test_list_and_inspect_do_not_create_files(tmp_path: Path) -> None:
    missing_dir = tmp_path / "missing-home"
    reg_p = missing_dir / "forge" / "adapters.json"
    listed = list_adapters(registry_path=reg_p)
    assert listed["count"] == 0
    assert listed["registry_exists"] is False
    assert not missing_dir.exists()

    with pytest.raises(AdapterRegistryError, match="not found"):
        inspect_adapter("nonexistent", registry_path=reg_p)
    assert not missing_dir.exists()


def test_inspect_detects_weight_manifest_and_receipt_tampering(tmp_path: Path) -> None:
    manifest_p, manifest_sha = _make_manifest(tmp_path)
    adir = _make_adapter_dir(tmp_path)
    receipt_p = _make_worker_receipt(tmp_path, adir=adir, manifest_p=manifest_p, manifest_sha=manifest_sha)
    reg_p = tmp_path / "adapters.json"
    register_adapter(adapter_id="a1", training_receipt_path=receipt_p, registry_path=reg_p)

    # Modify a weight file
    (adir / "adapter_model.safetensors").write_bytes(b"corrupted-weights")
    rep_mod = inspect_adapter("a1", registry_path=reg_p)
    assert rep_mod["ok"] is False
    assert rep_mod["integrity_ok"] is False
    assert rep_mod["integrity"]["mismatched_files"] == ["adapter_model.safetensors"]

    # Skip verification -> metadata succeeds cleanly and reports integrity_ok=None (not True)
    rep_skip = inspect_adapter("a1", registry_path=reg_p, verify_integrity=False)
    assert rep_skip["ok"] is True
    assert rep_skip["integrity"]["verified"] is False
    assert rep_skip["integrity_ok"] is None

    # Restore weights, tamper manifest -> inspect must fail closed
    (adir / "adapter_model.safetensors").write_bytes(b"fake-adapter-weights-v1")
    manifest_p.write_text('{"tampered": true}\n', encoding="utf-8")
    rep_man = inspect_adapter("a1", registry_path=reg_p)
    assert rep_man["ok"] is False
    assert rep_man["integrity_ok"] is False
    assert rep_man["integrity"]["dataset_manifest_sha256_match"] is False

    # Restore manifest, delete a weight file + add unexpected file
    manifest_p2, _ = _make_manifest(tmp_path)
    assert manifest_p2 == manifest_p
    (adir / "adapter_config.json").unlink()
    (adir / "extra.bin").write_bytes(b"sneaky")
    rep_mix = inspect_adapter("a1", registry_path=reg_p)
    assert rep_mix["ok"] is False
    assert rep_mix["integrity"]["missing_files"] == ["adapter_config.json"]
    assert rep_mix["integrity"]["unexpected_files"] == ["extra.bin"]


def test_register_cross_check_and_rejection_guards(tmp_path: Path) -> None:
    manifest_p, manifest_sha = _make_manifest(tmp_path)
    adir = _make_adapter_dir(tmp_path)
    receipt_p = _make_worker_receipt(tmp_path, adir=adir, manifest_p=manifest_p, manifest_sha=manifest_sha)
    reg_p = tmp_path / "adapters.json"

    with pytest.raises(AdapterRegistryError, match="path separators"):
        register_adapter(adapter_id="../bad", adapter_dir=adir, base_model="m", registry_path=reg_p)

    with pytest.raises(AdapterRegistryError, match="localhost"):
        register_adapter(
            adapter_id="bad-url",
            adapter_dir="http://localhost:8000/weights",
            base_model="m",
            registry_path=reg_p,
        )

    with pytest.raises(AdapterRegistryError, match="auto-promote|directly as 'promoted'"):
        register_adapter(
            adapter_id="no-auto-promote",
            adapter_dir=adir,
            base_model="m",
            lifecycle_state="promoted",
            registry_path=reg_p,
        )

    with pytest.raises(AdapterRegistryError, match="dataset_manifest_sha256 cannot be recorded"):
        register_adapter(
            adapter_id="orphan-sha",
            adapter_dir=adir,
            base_model="m",
            dataset_manifest_sha256=manifest_sha,
            registry_path=reg_p,
        )

    for kwargs in (
        {"base_model": "other-base"},
        {"base_model_revision": "rev-999"},
        {"family_preset": "llama_dense"},
        {"dataset_manifest_sha256": "0" * 64},
    ):
        with pytest.raises(AdapterRegistryError, match="mismatch"):
            register_adapter(
                adapter_id="mismatch",
                training_receipt_path=receipt_p,
                registry_path=reg_p,
                **kwargs,
            )

    failed_receipt = _make_worker_receipt(
        tmp_path / "fail",
        adir=adir,
        manifest_p=manifest_p,
        manifest_sha=manifest_sha,
        status="failed",
        ok=False,
    )
    with pytest.raises(AdapterRegistryError, match="not completed"):
        register_adapter(adapter_id="fail-rec", training_receipt_path=failed_receipt, registry_path=reg_p)

    unverified_receipt = _make_worker_receipt(
        tmp_path / "unver",
        adir=adir,
        manifest_p=manifest_p,
        manifest_sha=manifest_sha,
        verified=False,
    )
    with pytest.raises(AdapterRegistryError, match="verified must be true"):
        register_adapter(adapter_id="unver-rec", training_receipt_path=unverified_receipt, registry_path=reg_p)

    # Duplicate rejected unless overwrite=True; overwrite preserves registered_at & scorecards if unchanged
    first = register_adapter(adapter_id="dup", training_receipt_path=receipt_p, registry_path=reg_p)
    summary_p = tmp_path / "eval" / "comparison-summary.json"
    summary_p.parent.mkdir(parents=True, exist_ok=True)
    summary_p.write_text('{"pass_rate": 0.8}\n', encoding="utf-8")
    attach_eval_scorecard(
        "dup",
        {
            "eval_id": "eval-prev",
            "summary_path": summary_p,
            "summary_sha256": _sha256_bytes(summary_p.read_bytes()),
            "recorded_at": "2026-12-05T10:00:00+00:00",
            "metrics": {"pass_rate": 0.8},
        },
        registry_path=reg_p,
        lifecycle_state="qualified",
    )

    with pytest.raises(AdapterRegistryError, match="already registered"):
        register_adapter(adapter_id="dup", training_receipt_path=receipt_p, registry_path=reg_p)

    updated = register_adapter(
        adapter_id="dup",
        training_receipt_path=receipt_p,
        registry_path=reg_p,
        notes="added notes",
        overwrite=True,
    )
    assert updated["overwritten"] is True
    assert updated["adapter"]["registered_at"] == first["adapter"]["registered_at"]
    assert len(updated["adapter"]["eval_scorecards"]) == 1
    assert updated["adapter"]["lifecycle_state"] == "qualified"


def test_symlink_fifo_empty_and_nonfinite_json_fail_closed(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(AdapterRegistryError, match="contains no files"):
        compute_adapter_digests(empty_dir)

    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    adir = _make_adapter_dir(tmp_path)
    (adir / "escape.txt").symlink_to(outside)
    with pytest.raises(AdapterRegistryError, match="symlink escapes root"):
        compute_adapter_digests(adir)
    (adir / "escape.txt").unlink()

    # Symlink to subdirectory must fail closed
    sub = tmp_path / "subdir"
    sub.mkdir()
    (adir / "sublink").symlink_to(sub)
    with pytest.raises(AdapterRegistryError, match="symlinked subdirectory"):
        compute_adapter_digests(adir)
    (adir / "sublink").unlink()

    # Non-finite JSON (NaN/Infinity) in registry or receipt metrics must raise AdapterRegistryError
    reg_p = tmp_path / "nan_reg.json"
    reg_p.write_text(
        '{"schema_version": "anvil.forge.adapter-registry/v1", "adapters": {"x": NaN}}',
        encoding="utf-8",
    )
    with pytest.raises(AdapterRegistryIOError, match="non-finite"):
        list_adapters(registry_path=reg_p)

    manifest_p, manifest_sha = _make_manifest(tmp_path)
    nan_receipt = _make_worker_receipt(
        tmp_path / "nan_rec",
        adir=adir,
        manifest_p=manifest_p,
        manifest_sha=manifest_sha,
        metrics_override={"initial_step_loss": float("nan")},
    )
    with pytest.raises(AdapterRegistryError, match="non-finite"):
        register_adapter(adapter_id="nan-a", training_receipt_path=nan_receipt, registry_path=tmp_path / "r2.json")


def test_attach_scorecard_validation_and_retire_adapter(tmp_path: Path) -> None:
    adir = _make_adapter_dir(tmp_path)
    reg_p = tmp_path / "adapters.json"
    register_adapter(adapter_id="cand-1", adapter_dir=adir, base_model="qwen4", registry_path=reg_p)

    summary_p = tmp_path / "eval" / "comparison-summary.json"
    summary_p.parent.mkdir(parents=True, exist_ok=True)
    summary_p.write_text('{"pass_rate": 0.9}\n', encoding="utf-8")
    summary_sha = _sha256_bytes(summary_p.read_bytes())

    # Invalid eval_id blames eval_id, not adapter_id
    with pytest.raises(AdapterRegistryError, match="invalid eval_id"):
        attach_eval_scorecard(
            "cand-1",
            {
                "eval_id": "../bad",
                "summary_path": summary_p,
                "summary_sha256": summary_sha,
                "recorded_at": "2026-12-05T10:00:00+00:00",
                "metrics": {},
            },
            registry_path=reg_p,
        )

    # Summary SHA mismatch fails closed
    with pytest.raises(AdapterRegistryError, match="summary_sha256 mismatch"):
        attach_eval_scorecard(
            "cand-1",
            {
                "eval_id": "eval-bad",
                "summary_path": summary_p,
                "summary_sha256": "f" * 64,
                "recorded_at": "2026-12-05T10:00:00+00:00",
                "metrics": {},
            },
            registry_path=reg_p,
        )

    # Cannot auto-promote via attach_eval_scorecard
    with pytest.raises(AdapterRegistryError, match="auto-promote"):
        attach_eval_scorecard(
            "cand-1",
            {
                "eval_id": "eval-001",
                "summary_path": summary_p,
                "summary_sha256": summary_sha,
                "recorded_at": "2026-12-05T10:00:00+00:00",
                "metrics": {"pass_rate": 0.9},
            },
            registry_path=reg_p,
            lifecycle_state="promoted",
        )

    # Nested dict lists (arms/tasks) and Path summary_path succeed cleanly
    attached = attach_eval_scorecard(
        "cand-1",
        {
            "eval_id": "eval-001",
            "summary_path": summary_p,
            "summary_sha256": summary_sha,
            "recorded_at": "2026-12-05T10:00:00+00:00",
            "arms": ["live_serve", "base_bf16", "adapter_bf16"],
            "passed": True,
            "metrics": {
                "base_pass_rate": 0.6,
                "adapter_pass_rate": 0.9,
                "tasks": [{"id": "T1", "pass": True}, {"id": "T2", "pass": False}],
            },
        },
        registry_path=reg_p,
        lifecycle_state="qualified",
    )
    assert attached["adapter"]["lifecycle_state"] == "qualified"
    assert len(attached["adapter"]["eval_scorecards"]) == 1

    # Retire preview dry-run does not mutate state
    retire_preview = retire_adapter("cand-1", reason="superseded", registry_path=reg_p, dry_run=True)
    assert retire_preview["dry_run"] is True
    assert list_adapters(registry_path=reg_p)["adapters"][0]["lifecycle_state"] == "qualified"

    retired = retire_adapter("cand-1", reason="superseded", registry_path=reg_p)
    assert retired["adapter"]["lifecycle_state"] == "retired"
    assert retired["adapter"]["retired_reason"] == "superseded"

    with pytest.raises(AdapterRegistryError, match="already retired"):
        retire_adapter("cand-1", reason="again", registry_path=reg_p)

    with pytest.raises(AdapterRegistryError, match="retired adapter"):
        attach_eval_scorecard(
            "cand-1",
            {
                "eval_id": "eval-002",
                "summary_path": summary_p,
                "summary_sha256": summary_sha,
                "recorded_at": "2026-12-05T10:05:00+00:00",
                "metrics": {"pass_rate": 0.9},
            },
            registry_path=reg_p,
        )


def test_concurrent_registrations_preserve_all_entries(tmp_path: Path) -> None:
    reg_p = tmp_path / "concurrent.json"
    dirs = [_make_adapter_dir(tmp_path, name=f"a{i}") for i in range(6)]

    def _reg(i: int) -> None:
        register_adapter(
            adapter_id=f"cand-{i}",
            adapter_dir=dirs[i],
            base_model="qwen4-base",
            registry_path=reg_p,
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_reg, range(6)))

    listed = list_adapters(registry_path=reg_p)
    assert listed["count"] == 6
    assert [a["adapter_id"] for a in listed["adapters"]] == [f"cand-{i}" for i in range(6)]


def test_cli_adapters_workflow_and_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ANVIL_SERVING_HOME", str(tmp_path / "op-home"))
    manifest_p, manifest_sha = _make_manifest(tmp_path)
    adir = _make_adapter_dir(tmp_path)
    receipt_p = _make_worker_receipt(tmp_path, adir=adir, manifest_p=manifest_p, manifest_sha=manifest_sha)

    # Missing confirmation -> exit 3
    rc_safety = root_cli.main(
        ["forge", "adapters", "register", "--id", "cli-a1", "--training-receipt", str(receipt_p)]
    )
    capsys.readouterr()
    assert rc_safety == 3

    # --dry-run succeeds without creating adapters.json
    rc_dry = root_cli.main(
        [
            "forge",
            "adapters",
            "register",
            "--id",
            "cli-a1",
            "--training-receipt",
            str(receipt_p),
            "--dry-run",
            "--json",
        ]
    )
    out_dry = json.loads(capsys.readouterr().out)
    assert rc_dry == 0
    assert out_dry["ok"] is True
    assert out_dry["data"]["dry_run"] is True
    assert not (tmp_path / "op-home" / "forge" / "adapters.json").exists()

    # --confirm persists into ANVIL_SERVING_HOME/forge/adapters.json without redacting training metrics
    rc_reg = root_cli.main(
        [
            "forge",
            "adapters",
            "register",
            "--id",
            "cli-a1",
            "--training-receipt",
            str(receipt_p),
            "--confirm",
            "--json",
        ]
    )
    out_reg = json.loads(capsys.readouterr().out)
    assert rc_reg == 0
    assert out_reg["data"]["adapter"]["adapter_id"] == "cli-a1"
    assert out_reg["data"]["adapter"]["training_metrics_summary"]["eval_loss_before"] == 0.80
    assert "<redacted>" not in json.dumps(out_reg)

    # inspect verifies cleanly -> exit 0; tamper triggers exit 1 with diagnostic details
    assert root_cli.main(["forge", "adapters", "inspect", "cli-a1", "--json"]) == 0
    out_insp = json.loads(capsys.readouterr().out)
    assert out_insp["data"]["integrity_ok"] is True

    (adir / "adapter_model.safetensors").write_bytes(b"tampered")
    rc_bad = root_cli.main(["forge", "adapters", "inspect", "cli-a1", "--json"])
    out_bad = json.loads(capsys.readouterr().out)
    assert rc_bad == 1
    assert out_bad["ok"] is False
    assert out_bad["data"]["integrity_ok"] is False
    assert out_bad["error"]["details"]["mismatched_files"] == ["adapter_model.safetensors"]

    # retire requires confirmation, then transitions to retired
    assert root_cli.main(["forge", "adapters", "retire", "cli-a1", "--reason", "tampered"]) == 3
    capsys.readouterr()
    assert (
        root_cli.main(
            ["forge", "adapters", "retire", "cli-a1", "--reason", "tampered", "--confirm", "--json"]
        )
        == 0
    )
    out_ret = json.loads(capsys.readouterr().out)
    assert out_ret["data"]["adapter"]["lifecycle_state"] == "retired"

    # corrupt registry file exits 1 (OperatorError)
    (tmp_path / "op-home" / "forge" / "adapters.json").write_text("{corrupt", encoding="utf-8")
    assert root_cli.main(["forge", "adapters", "list", "--json"]) == 1
    capsys.readouterr()

    # subprocess check for empty registry isolation
    proc = subprocess.run(
        [sys.executable, "-m", "anvil_serving.cli", "forge", "adapters", "list", "--json"],
        cwd=str(REPO_ROOT),
        env={"PATH": "", "ANVIL_SERVING_HOME": str(tmp_path / "other-home")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    listed = json.loads(proc.stdout)
    assert listed["data"]["count"] == 0
