"""Unit and CLI tests for ``anvil-serving forge train`` (anvil-forge:T005)."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from anvil_serving import cli
from anvil_serving.forge import (
    FAMILY_PRESETS,
    TRAINING_RECEIPT_SCHEMA,
    TrainerConfigError,
    TrainingConfig,
    _train_worker,
    load_training_config,
    run_training,
    verify_dataset_manifest,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_verified_dataset(root: Path, *, exporter: str = "flare_qwen4_sft") -> tuple[Path, str]:
    root.mkdir(parents=True, exist_ok=True)
    train_p = root / "train.jsonl"
    val_p = root / "val.jsonl"
    train_p.write_text(
        '{"id":"t1","messages":[{"role":"user","content":"hi"},{"role":"assistant","content":"ok"}]}\n',
        encoding="utf-8",
    )
    val_p.write_text(
        '{"id":"v1","messages":[{"role":"user","content":"q"},{"role":"assistant","content":"a"}]}\n',
        encoding="utf-8",
    )
    contract = "preference-dpo-v1" if exporter == "preference_jsonl" else "qwen4-flare-v1"
    manifest = {
        "schema_version": "anvil.dataset.manifest/v1",
        "config_sha256": "a" * 64,
        "target": {"exporter": exporter, "chat_template_contract": contract},
        "counts": {"train_records": 1, "val_records": 1},
        "artifacts": {
            "train_jsonl": str(train_p),
            "val_jsonl": str(val_p),
            "train_sha256": _sha256(train_p),
            "val_sha256": _sha256(val_p),
        },
    }
    m_path = root / "manifest.json"
    m_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return m_path, _sha256(m_path)


def test_stdlib_only_imports_in_anvil_serving_forge():
    forge_dir = Path(__file__).resolve().parents[2] / "anvil_serving" / "forge"
    forbidden = {"torch", "transformers", "peft", "accelerate", "bitsandbytes", "datasets", "numpy"}
    for py_file in sorted(forge_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = (
                    [alias.name.split(".")[0] for alias in node.names]
                    if isinstance(node, ast.Import)
                    else ([node.module.split(".")[0]] if node.module else [])
                )
                hit = set(names) & forbidden
                if not hit:
                    continue
                if py_file.name in {"_train_worker.py", "ab_server_template.py", "_merge_worker.py"}:
                    assert node.col_offset > 0, f"top-level third-party import {hit} in {py_file}"
                else:
                    pytest.fail(f"forbidden third-party import {hit} in {py_file}:{node.lineno}")


def test_verify_dataset_manifest_catches_tampering_dpo_and_bad_counts(tmp_path):
    m_path, m_sha = _create_verified_dataset(tmp_path / "ds")
    ver = verify_dataset_manifest(m_path, expected_manifest_sha256=m_sha)
    assert ver["verified"] is True
    assert ver["train_records"] == 1
    assert ver["val_records"] == 1

    with pytest.raises(TrainerConfigError, match="manifest SHA-256 mismatch"):
        verify_dataset_manifest(m_path, expected_manifest_sha256="0" * 64)

    dpo_m, _ = _create_verified_dataset(tmp_path / "dpo_ds", exporter="preference_jsonl")
    with pytest.raises(TrainerConfigError, match="SFT dataset exporter"):
        verify_dataset_manifest(dpo_m)

    # Malformed non-int count fails closed with TrainerConfigError
    bad_cnt_manifest = json.loads(m_path.read_text(encoding="utf-8"))
    bad_cnt_manifest["counts"]["train_records"] = "one"
    bad_cnt_path = tmp_path / "ds" / "bad_cnt.json"
    bad_cnt_path.write_text(json.dumps(bad_cnt_manifest), encoding="utf-8")
    with pytest.raises(TrainerConfigError, match="non-negative integer"):
        verify_dataset_manifest(bad_cnt_path)

    # Tamper train.jsonl without updating manifest
    (tmp_path / "ds" / "train.jsonl").write_text("tampered\n", encoding="utf-8")
    with pytest.raises(TrainerConfigError, match="checksum mismatch"):
        verify_dataset_manifest(m_path)


def test_training_config_validation_hardening(tmp_path):
    base_dir = tmp_path / "base_model"
    base_dir.mkdir()
    m_path, m_sha = _create_verified_dataset(tmp_path / "ds")

    cfg_path = tmp_path / "train.toml"
    cfg_path.write_text(
        f'base_model_path = "{base_dir}"\n'
        f'dataset_manifest_path = "{m_path}"\n'
        f'output_dir = "{tmp_path / "out"}"\n'
        'family_preset = "qwen4_moe"\n',
        encoding="utf-8",
    )
    cfg = load_training_config(cfg_path)
    assert cfg.max_seq_len == 4096
    assert cfg.target_modules == FAMILY_PRESETS["qwen4_moe"]

    # Rejects http://localhost URLs BEFORE _resolve_path strips '://'
    loc_toml = tmp_path / "localhost.toml"
    loc_toml.write_text(
        f'base_model_path = "http://localhost:8000/model"\n'
        f'dataset_manifest_path = "{m_path}"\n'
        f'output_dir = "{tmp_path / "out"}"\n',
        encoding="utf-8",
    )
    with pytest.raises(TrainerConfigError, match="127.0.0.1"):
        load_training_config(loc_toml)

    # Empty expected_manifest_sha256 / maintenance_config_path fail closed (never silently ignored)
    with pytest.raises(TrainerConfigError, match="non-empty string"):
        load_training_config(cfg_path, expected_manifest_sha256_override="")
    with pytest.raises(TrainerConfigError, match="non-empty string"):
        load_training_config(cfg_path, maintenance_config_override="   ")

    # Direct TrainingConfig(family_preset="custom") cannot silently inherit qwen4_moe regex
    bad_direct = TrainingConfig(
        base_model_path=str(base_dir),
        dataset_manifest_path=str(m_path),
        output_dir=str(tmp_path / "out"),
        family_preset="custom",
    )
    assert bad_direct.target_modules is None

    # Non-string target_modules list element, invalid regex, NaN lr, out-of-range seq len, shortcut keys
    for body, pattern in (
        ('family_preset = "custom"\n', "requires explicit target_modules"),
        ('target_modules = [123, "q_proj"]\n', "non-empty module strings"),
        ('target_modules = "[unclosed"\n', "invalid regex"),
        ("max_seq_len = true\n", "integer"),
        ("learning_rate = nan\n", "finite"),
        ('expected_manifest_sha256 = "nothex"\n', "64-character lowercase hex"),
        ("skip_manifest_verify = true\n", "forbidden"),
    ):
        bad_p = tmp_path / "bad.toml"
        bad_p.write_text(
            f'base_model_path = "{base_dir}"\ndataset_manifest_path = "{m_path}"\n'
            f'output_dir = "{tmp_path / "out"}"\n{body}',
            encoding="utf-8",
        )
        with pytest.raises(TrainerConfigError, match=pattern):
            load_training_config(bad_p)

    # Valid override propagates cleanly
    over = load_training_config(
        cfg_path,
        expected_manifest_sha256_override=m_sha,
        max_seq_len_override=8192,
        epochs_override=2,
        dry_run_tokenize_override=True,
    )
    assert over.max_seq_len == 8192
    assert over.epochs == 2
    assert over.dry_run_tokenize is True


def test_train_worker_tokenization_masking_and_grad_accum_math(tmp_path):
    class _FakeTokenizer:
        def apply_chat_template(
            self,
            messages,
            *,
            tools=None,
            tokenize=True,
            add_generation_prompt=False,
            return_dict=True,
        ):
            del tokenize
            tokens: list[int] = []
            if tools:
                tokens.append(9900 + len(tools))
            for idx, m in enumerate(messages):
                role_id = {"system": 100, "user": 200, "assistant": 300, "tool": 400}[m["role"]]
                tokens.append(role_id + idx)
                for ch in m.get("content") or "":
                    tokens.append(1000 + ord(ch))
                if m.get("tool_calls"):
                    tokens.append(8800 + len(m["tool_calls"]))
                if m.get("tool_call_id"):
                    tokens.append(7700)
                tokens.append(999)
            if add_generation_prompt:
                next_idx = len(messages)
                tokens.append(300 + next_idx)
            # Simulate transformers >= 5.x BatchEncoding default when return_dict=True
            if return_dict:
                return {"input_ids": tokens, "attention_mask": [1] * len(tokens)}
            return tokens

    tok = _FakeTokenizer()
    # Multi-turn conversation with tool_calls ending cleanly in assistant turn
    msgs = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "U"},
        {
            "role": "assistant",
            "content": "A1",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "T"},
        {"role": "assistant", "content": "A2"},
    ]
    tools = [{"type": "function", "function": {"name": "bash"}}]
    full_ids, labels = _train_worker._render_generic_chat_tokens(tok, msgs, tools, -100)
    assert 8801 in full_ids  # tool_calls preserved
    assert 7700 in full_ids  # tool_call_id preserved
    assert 9901 in full_ids  # tools preserved
    # System/user/tool turns remain masked (-100); BOTH A1 and A2 assistant content unmasked
    unmasked = [lbl for lbl in labels if lbl != -100]
    assert 1000 + ord("S") not in labels
    assert 1000 + ord("U") not in labels
    assert 1000 + ord("T") not in labels
    assert 1000 + ord("1") in unmasked
    assert 1000 + ord("2") in unmasked

    # Conversation ending in user/tool masks EVERY non-assistant token (never leaks prompt loss)
    u_end_ids, u_end_labels = _train_worker._render_generic_chat_tokens(
        tok, [{"role": "user", "content": "hi"}], None, -100
    )
    assert all(lbl == -100 for lbl in u_end_labels)

    # Bad JSONL line counted in errors; trailing user-only record dropped cleanly
    ds_file = tmp_path / "split.jsonl"
    ds_file.write_text(
        "{not-json\n"
        + json.dumps({"id": "user-only", "messages": [{"role": "user", "content": "hello"}]})
        + "\n"
        + json.dumps({"id": "ok", "messages": [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]})
        + "\n",
        encoding="utf-8",
    )
    kept, stats = _train_worker._load_and_tokenize_split(ds_file, tok, None, max_seq_len=64)
    assert stats["errors"] == 1
    assert stats["dropped_zero_trainable"] == 1
    assert stats["kept"] == 1
    assert kept[0]["id"] == "ok"

    # Partial-batch grad_accum denominator applies uniformly across the trailing remainder
    denoms = [_train_worker._microbatch_grad_accum_denom(i, 6, 4) for i in range(6)]
    assert denoms == [4, 4, 4, 4, 2, 2]


def test_run_training_dry_run_maintenance_stale_and_failure_paths(tmp_path):
    base_dir = tmp_path / "base_model"
    base_dir.mkdir()
    m_path, m_sha = _create_verified_dataset(tmp_path / "ds")
    maint_toml = tmp_path / "maint.toml"
    maint_toml.write_text(
        'workload = ["true"]\n[[targets]]\nmodel = "live-serve"\nverify_preflight = false\n',
        encoding="utf-8",
    )
    out_dir = tmp_path / "lora_out"
    train_toml = tmp_path / "train.toml"
    train_toml.write_text(
        f'base_model_path = "{base_dir}"\n'
        f'dataset_manifest_path = "{m_path}"\n'
        f'expected_manifest_sha256 = "{m_sha}"\n'
        f'output_dir = "{out_dir}"\n'
        f'maintenance_config_path = "{maint_toml}"\n'
        "max_seq_len = 4096\n",
        encoding="utf-8",
    )
    cfg = load_training_config(train_toml)

    dry = run_training(cfg, dry_run=True)
    assert dry["schema_version"] == TRAINING_RECEIPT_SCHEMA
    assert dry["ok"] is True
    assert dry["status"] == "dry_run"
    assert dry["receipt_written"] is False
    assert not out_dir.exists()

    # Pre-seed stale artifacts from a hypothetical old run to prove they get invalidated
    (out_dir / "evidence").mkdir(parents=True)
    (out_dir / "adapter").mkdir(parents=True)
    (out_dir / "adapter" / "old.safetensors").write_bytes(b"stale")
    (out_dir / "evidence" / "training-metrics.json").write_text(
        json.dumps({"run_id": "old-run", "post_val": {"perplexity": 1.1}}), encoding="utf-8"
    )

    # 1. Worker succeeds cleanly with matching run_id
    def _fake_cmd_ok(args, timeout=None):
        del timeout
        spec = json.loads(Path(args[-1]).read_text(encoding="utf-8"))
        # Stale files must already be removed before worker launches
        assert not (Path(spec["adapter_dir"]) / "old.safetensors").exists()
        assert not (Path(spec["evidence_dir"]) / "training-metrics.json").exists()
        Path(spec["evidence_dir"]).mkdir(parents=True, exist_ok=True)
        Path(spec["adapter_dir"]).mkdir(parents=True, exist_ok=True)
        (Path(spec["adapter_dir"]) / "adapter_model.safetensors").write_bytes(b"weights")
        (Path(spec["evidence_dir"]) / "training-metrics.json").write_text(
            json.dumps(
                {"run_id": spec["run_id"], "baseline_val": {"perplexity": 2.8}, "post_val": {"perplexity": 2.3}}
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(list(args), 0, stdout="ok", stderr="")

    def _fake_maint_ok(maint_spec, *, dry_run=False, workload_fn=None):
        assert not dry_run
        assert len(maint_spec.targets) == 1
        out = workload_fn()
        return {
            "ok": out["ok"],
            "status": "completed",
            "restoration_ok": True,
            "workload_result": {"ok": out["ok"], "returncode": out.get("returncode"), "details": out},
        }

    receipt = run_training(cfg, _run_cmd=_fake_cmd_ok, _maintenance_runner=_fake_maint_ok)
    assert receipt["ok"] is True
    assert receipt["status"] == "completed"
    assert receipt["receipt_written"] is True
    assert "adapter_model.safetensors" in receipt["adapter_digests"]
    assert Path(receipt["receipt_path"]).is_file()

    # 2. Timeout inside maintenance preserves timed_out=True and config.timeout_seconds
    def _fake_cmd_timeout(args, timeout=None):
        raise subprocess.TimeoutExpired(cmd=args, timeout=timeout or 60)

    r_to = run_training(cfg, _run_cmd=_fake_cmd_timeout, _maintenance_runner=_fake_maint_ok)
    assert r_to["ok"] is False
    assert r_to["worker_result"]["timed_out"] is True
    assert r_to["receipt_written"] is True

    # 3. Direct mode (no maintenance) OSError still writes atomic failed receipt
    direct_cfg = load_training_config(train_toml, maintenance_config_override=None)
    direct_no_maint = TrainingConfig(**{**direct_cfg.as_dict(), "maintenance_config_path": None})

    def _fake_cmd_oserror(args, timeout=None):
        raise FileNotFoundError("no trainer python")

    r_err = run_training(direct_no_maint, _run_cmd=_fake_cmd_oserror)
    assert r_err["ok"] is False
    assert r_err["receipt_written"] is True
    assert "no trainer python" in r_err["worker_result"]["error"]

    # 4. Buggy worker exiting 0 without writing metrics/adapter fails closed
    def _fake_cmd_empty(args, timeout=None):
        return subprocess.CompletedProcess(list(args), 0, stdout="", stderr="")

    r_empty = run_training(direct_no_maint, _run_cmd=_fake_cmd_empty)
    assert r_empty["ok"] is False
    assert "training-metrics.json" in r_empty["worker_result"]["error"]


def test_forge_train_cli_end_to_end_and_exit_codes(tmp_path, capsys, monkeypatch):
    base_dir = tmp_path / "base_model"
    base_dir.mkdir()
    m_path, m_sha = _create_verified_dataset(tmp_path / "ds")
    maint_toml = tmp_path / "maint.toml"
    maint_toml.write_text('workload = ["true"]\n', encoding="utf-8")
    train_toml = tmp_path / "train.toml"
    train_toml.write_text(
        f'base_model_path = "{base_dir}"\n'
        f'dataset_manifest_path = "{m_path}"\n'
        f'expected_manifest_sha256 = "{m_sha}"\n'
        f'maintenance_config_path = "{maint_toml}"\n'
        f'output_dir = "{tmp_path / "out"}"\n',
        encoding="utf-8",
    )

    assert cli.main(["forge", "train", "validate", "--config", str(train_toml), "--json"]) == 0
    val_env = json.loads(capsys.readouterr().out)
    assert val_env["ok"] is True
    assert val_env["data"]["manifest_verification"]["manifest_sha256"] == m_sha

    # `validate` must fail (exit 2) when base_model_path or maintenance_config_path is invalid/missing
    assert (
        cli.main(
            [
                "forge",
                "train",
                "validate",
                "--config",
                str(train_toml),
                "--base-model",
                str(tmp_path / "missing_base"),
                "--json",
            ]
        )
        == 2
    )
    capsys.readouterr()
    assert (
        cli.main(
            [
                "forge",
                "train",
                "validate",
                "--config",
                str(train_toml),
                "--maintenance-config",
                str(tmp_path / "missing_maint.toml"),
                "--json",
            ]
        )
        == 2
    )
    capsys.readouterr()

    assert cli.main(["forge", "train", "run", "--config", str(train_toml), "--dry-run", "--json"]) == 0
    dry_env = json.loads(capsys.readouterr().out)
    assert dry_env["ok"] is True
    assert dry_env["data"]["status"] == "dry_run"
    assert dry_env["data"]["worker_args"][-2] == "--spec-json"

    assert cli.main(["forge", "train", "run", "--config", str(train_toml), "--json"]) == 3
    ref_env = json.loads(capsys.readouterr().out)
    assert ref_env["error"]["code"] == "confirmation_required"

    import anvil_serving.forge.cli as forge_cli

    monkeypatch.setattr(
        forge_cli,
        "run_training",
        lambda cfg, *, dry_run=False: {
            "schema_version": TRAINING_RECEIPT_SCHEMA,
            "ok": True,
            "status": "completed",
            "elapsed_ms": 12,
            "manifest_verification": {"train_records": 1, "val_records": 1},
        },
    )
    assert cli.main(["forge", "train", "run", "--config", str(train_toml), "--confirm", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # Execution failure -> exit 1; maintenance restoration failure -> exit 5
    monkeypatch.setattr(
        forge_cli,
        "run_training",
        lambda cfg, *, dry_run=False: {
            "schema_version": TRAINING_RECEIPT_SCHEMA,
            "ok": False,
            "status": "failed",
            "elapsed_ms": 12,
            "manifest_verification": {"train_records": 1, "val_records": 1},
            "maintenance_result": {"restoration_ok": True},
        },
    )
    assert cli.main(["forge", "train", "run", "--config", str(train_toml), "--confirm", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "training_failed"

    monkeypatch.setattr(
        forge_cli,
        "run_training",
        lambda cfg, *, dry_run=False: {
            "schema_version": TRAINING_RECEIPT_SCHEMA,
            "ok": False,
            "status": "failed",
            "elapsed_ms": 12,
            "manifest_verification": {"train_records": 1, "val_records": 1},
            "maintenance_result": {"restoration_ok": False},
        },
    )
    assert cli.main(["forge", "train", "run", "--config", str(train_toml), "--confirm", "--json"]) == 5
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "maintenance_restoration_failed"
