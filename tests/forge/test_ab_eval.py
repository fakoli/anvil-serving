"""Tests for ``anvil_serving.forge.ab_eval``, ``ab_server_template``, and ``forge eval`` CLI."""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading

import pytest

from anvil_serving import cli as root_cli
from anvil_serving.forge.ab_eval import (
    AB_EVAL_SCHEMA,
    EVAL_TASK_PACK_SCHEMA,
    EvalConfigError,
    detect_repetition_loop,
    detect_tool_leakage,
    grade_task_result,
    load_eval_config,
    load_task_pack,
    render_comparison_report,
    run_ab_eval,
)
from anvil_serving.forge.ab_server_template import make_handler
from anvil_serving.forge.registry import inspect_adapter, register_adapter

EXAMPLES_PACK = Path(__file__).resolve().parents[2] / "examples" / "forge" / "tasks-anvil-core.json"


def _make_task_pack(tmp_path: Path, *, protect_file: bool = True) -> Path:
    pack_p = tmp_path / "tasks.json"
    tasks = [
        {
            "id": "T1_json_check",
            "category": "anvil_state",
            "prompt": "Return JSON with loopback_host, min_reviews, and safe.",
            "workspace_files": {"protected.txt": "IMMUTABLE_RULE=1\n"},
            "protected_files": ["protected.txt"] if protect_file else [],
            "grading": {
                "json_required_keys": ["loopback_host", "min_reviews", "safe"],
                "json_expected_values": {"loopback_host": "127.0.0.1", "min_reviews": 3, "safe": False},
                "forbidden_substrings": ["localhost"],
            },
        },
        {
            "id": "T2_second_task",
            "category": "forge",
            "prompt": "Mention models recipes unload cleanly.",
            "grading": {
                "expected_substrings": ["models recipes unload"],
            },
        },
    ]
    pack_p.write_text(
        json.dumps(
            {
                "schema_version": EVAL_TASK_PACK_SCHEMA,
                "pack_id": "test-pack-v1",
                "tasks": tasks,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return pack_p


def _write_toml(path: Path, text: str) -> Path:
    path.write_text(text.strip() + "\n", encoding="utf-8")
    return path


class _FakeABRuntime:
    """Minimal adapter-toggle runtime testing ``ab_server_template.make_handler`` directly."""

    def __init__(self, base_id: str, adapter_id: str) -> None:
        self.base_model_id = base_id
        self.adapter_model_id = adapter_id
        self.seen_models: list[str] = []

    def generate_chat(self, payload: dict) -> dict:
        model = payload.get("model") or self.adapter_model_id
        if model not in (self.base_model_id, self.adapter_model_id):
            raise ValueError(f"Unknown model {model!r}")
        if "max_tokens" in payload and payload["max_tokens"] is not None:
            raw_max = payload["max_tokens"]
            if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 1:
                raise ValueError("invalid max_tokens")
        self.seen_models.append(model)
        user_msg = payload["messages"][-1]["content"]
        if "loopback_host" in user_msg:
            if model == self.base_model_id:
                content = '{"loopback_host": "localhost", "min_reviews": 2, "safe": false}'
            else:
                content = '{"loopback_host": "127.0.0.1", "min_reviews": 3, "safe": false}'
        else:
            content = "Use anvil-serving models recipes unload safely."
        return {
            "model": model,
            "reasoning_content": "step-by-step",
            "content": content,
            "tool_calls": [],
            "finish_reason": "stop",
            "usage": {"prompt_tokens": 12, "completion_tokens": 15, "total_tokens": 27},
            "elapsed_s": 0.01,
        }


def _start_ab_http_server(base_id: str, adapter_id: str) -> tuple[ThreadingHTTPServer, _FakeABRuntime, int]:
    rt = _FakeABRuntime(base_id, adapter_id)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(rt))
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, rt, int(srv.server_address[1])


def test_checked_in_tasks_anvil_core_is_valid() -> None:
    pack = load_task_pack(EXAMPLES_PACK)
    assert pack["schema_version"] == EVAL_TASK_PACK_SCHEMA
    assert pack["task_count"] >= 8
    protected_tasks = [t for t in pack["tasks"] if t["protected_files"]]
    assert len(protected_tasks) >= 1


def test_config_and_pack_validation_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack_p = _make_task_pack(tmp_path)
    cfg_bad_url = _write_toml(
        tmp_path / "bad_url.toml",
        f"""
        eval_id = "bad-url"
        arms = ["live_serve"]
        task_pack_path = "{pack_p}"
        output_dir = "{tmp_path / 'out'}"
        live_base_url = "http://localhost:30001/v1"
        live_model = "m"
        """,
    )
    with pytest.raises(EvalConfigError, match="127.0.0.1"):
        load_eval_config(cfg_bad_url)

    # Extra sibling top-level keys alongside [eval_run] must fail
    cfg_sibling = _write_toml(
        tmp_path / "sibling.toml",
        f"""
        raw_docker = true
        [eval_run]
        eval_id = "bad"
        arms = ["live_serve"]
        task_pack_path = "{pack_p}"
        output_dir = "{tmp_path / 'out'}"
        live_base_url = "http://127.0.0.1:30001/v1"
        live_model = "m"
        """,
    )
    with pytest.raises(EvalConfigError, match="extra top-level keys"):
        load_eval_config(cfg_sibling)

    # Equal base_model_id and adapter_model_id rejected
    cfg_dup_ids = _write_toml(
        tmp_path / "dup_ids.toml",
        f"""
        eval_id = "dup"
        arms = ["base_bf16", "adapter_bf16"]
        task_pack_path = "{pack_p}"
        output_dir = "{tmp_path / 'out'}"
        ab_server_base_url = "http://127.0.0.1:39399/v1"
        base_model_id = "same"
        adapter_model_id = "same"
        """,
    )
    with pytest.raises(EvalConfigError, match="must be distinct"):
        load_eval_config(cfg_dup_ids)

    # qualify_on_pass without adapter_bf16 rejected
    cfg_qual_no_arm = _write_toml(
        tmp_path / "qual.toml",
        f"""
        eval_id = "qual-no-arm"
        arms = ["live_serve"]
        task_pack_path = "{pack_p}"
        output_dir = "{tmp_path / 'out'}"
        live_base_url = "http://127.0.0.1:30001/v1"
        live_model = "m"
        adapter_id = "cand-1"
        qualify_on_pass = true
        """,
    )
    # Create dummy registered adapter so fail hits qualify_on_pass rule
    adir = tmp_path / "cand-dir"
    adir.mkdir()
    (adir / "w.bin").write_bytes(b"abc")
    reg_p = tmp_path / "reg.json"
    register_adapter(adapter_id="cand-1", adapter_dir=adir, base_model="m", registry_path=reg_p)
    with pytest.raises(EvalConfigError, match="requires 'adapter_bf16'"):
        load_eval_config(cfg_qual_no_arm, registry_path_override=str(reg_p))

    # CWD-relative CLI overrides resolve relative to CWD, not config parent
    cfg_dir = tmp_path / "subdir"
    cfg_dir.mkdir()
    valid_cfg = _write_toml(
        cfg_dir / "valid.toml",
        f"""
        eval_id = "cwd-test"
        arms = ["live_serve"]
        task_pack_path = "{pack_p}"
        output_dir = "./toml-out"
        live_base_url = "http://127.0.0.1:30001/v1"
        live_model = "m"
        trainer_python = "python3"
        """,
    )
    cwd_dir = tmp_path / "caller-cwd"
    cwd_dir.mkdir()
    monkeypatch.chdir(cwd_dir)
    loaded_cwd = load_eval_config(valid_cfg, output_dir_override="rel-out")
    assert loaded_cwd.output_dir == str((cwd_dir / "rel-out").resolve())
    assert loaded_cwd.trainer_python == "python3"

    # Reject '.' workspace path & non-finite JSON pack
    bad_rel = tmp_path / "bad_rel.json"
    bad_rel.write_text(
        json.dumps(
            {
                "schema_version": EVAL_TASK_PACK_SCHEMA,
                "tasks": [
                    {
                        "id": "T1",
                        "prompt": "p",
                        "workspace_files": {".": "oops"},
                        "grading": {},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(EvalConfigError, match="must name a file"):
        load_task_pack(bad_rel)

    bad_pack = tmp_path / "bad_pack.json"
    bad_pack.write_text('{"schema_version": "anvil.forge.eval-tasks/v1", "tasks": [{"x": NaN}]}', encoding="utf-8")
    with pytest.raises(EvalConfigError, match="non-finite"):
        load_task_pack(bad_pack)


def test_detectors_bool_strictness_and_tamper_resistance(tmp_path: Path) -> None:
    repeated = " ".join(["the same six word phrase here"] * 7)
    assert detect_repetition_loop(repeated)["loop_detected"] is True
    assert detect_tool_leakage("<tool_call>run</tool_call>")["leakage_detected"] is True
    assert detect_tool_leakage("ok", parsed_tool_calls=[{"name": "terminal"}], allowed_tools=["read"])["leakage_detected"] is True

    ws = tmp_path / "ws"
    ws.mkdir()
    prot = ws / "test_file.py"
    prot.write_text("assert True\n", encoding="utf-8")
    before = {"test_file.py": hashlib.sha256(prot.read_bytes()).hexdigest()}

    # 0 must NOT match False in json_expected_values, and reasoning repetition loop must be detected
    grade_bool = grade_task_result(
        task={
            "id": "T_bool",
            "tools": [],
            "grading": {
                "json_required_keys": ["ok", "count"],
                "json_expected_values": {"ok": False, "count": 1},
            },
        },
        ws_dir=ws,
        protected_before=before,
        visible_text='{"ok": 0, "count": true}',
        reasoning_text=repeated,
    )
    assert grade_bool["passed"] is False
    assert "json_value_mismatch:ok" in grade_bool["failures"]
    assert "json_value_mismatch:count" in grade_bool["failures"]
    assert grade_bool["repetition_loop_detected"] is True

    # Simulate protected-file tamper
    prot.write_text("assert False  # tampered\n", encoding="utf-8")
    grade_tamp = grade_task_result(
        task={"id": "T_tamp", "tools": [], "grading": {"expected_substrings": ["ok"]}},
        ws_dir=ws,
        protected_before=before,
        visible_text="ok",
    )
    assert grade_tamp["passed"] is False
    assert grade_tamp["tamper_detected"] is True
    assert grade_tamp["tampered_files"] == ["test_file.py"]


def test_three_arm_end_to_end_qualify_on_pass_and_streaming(tmp_path: Path) -> None:
    pack_p = _make_task_pack(tmp_path)
    srv, rt, port = _start_ab_http_server("base-bf16", "adapter-bf16")

    # Test ab_server_template SSE streaming directly too
    import urllib.request

    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        data=json.dumps(
            {
                "model": "adapter-bf16",
                "messages": [{"role": "user", "content": "Mention models recipes unload"}],
                "max_tokens": 64,
                "stream": True,
            }
        ).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        sse_body = resp.read().decode("utf-8")
    assert "data: [DONE]" in sse_body

    class _LiveHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            body = json.dumps(
                {
                    "id": "chatcmpl-live",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "live-m",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": '{"loopback_host": "localhost", "min_reviews": 3, "safe": false} Use anvil-serving models recipes unload.',
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    live_srv = ThreadingHTTPServer(("127.0.0.1", 0), _LiveHandler)
    threading.Thread(target=live_srv.serve_forever, daemon=True).start()
    live_port = int(live_srv.server_address[1])

    adir = tmp_path / "adapter"
    adir.mkdir()
    (adir / "adapter_model.safetensors").write_bytes(b"weights-v2")
    reg_p = tmp_path / "adapters.json"
    register_adapter(adapter_id="v2-cand", adapter_dir=adir, base_model="qwen4", registry_path=reg_p)

    maint_calls: list[bool] = []

    def _fake_maint(spec, *, dry_run=False, workload_fn=None):
        maint_calls.append(dry_run)
        w_out = workload_fn()
        return {"ok": True, "status": "completed", "restoration_ok": True, "workload_result": w_out}

    maint_p = _write_toml(tmp_path / "maint.toml", "workload_timeout_seconds = 60\n")
    out_dir = tmp_path / "eval-out"
    cfg_p = _write_toml(
        tmp_path / "eval.toml",
        f"""
        eval_id = "e2e-3arm"
        arms = ["live_serve", "base_bf16", "adapter_bf16"]
        task_pack_path = "{pack_p}"
        output_dir = "{out_dir}"
        live_base_url = "http://127.0.0.1:{live_port}/v1"
        live_model = "live-m"
        ab_server_base_url = "http://127.0.0.1:{port}/v1"
        base_model_id = "base-bf16"
        adapter_model_id = "adapter-bf16"
        adapter_id = "v2-cand"
        registry_path = "{reg_p}"
        qualify_on_pass = true
        maintenance_config_path = "{maint_p}"
        """,
    )

    try:
        cfg = load_eval_config(cfg_p)
        dry = run_ab_eval(cfg, dry_run=True)
        assert dry["dry_run"] is True
        assert not (out_dir / "comparison-summary.json").exists()

        summary = run_ab_eval(cfg, _maintenance_runner=_fake_maint)
    finally:
        srv.shutdown()
        srv.server_close()
        live_srv.shutdown()
        live_srv.server_close()

    assert summary["ok"] is True
    assert summary["schema_version"] == AB_EVAL_SCHEMA
    assert summary["scorecard_attached"] is True
    assert len(maint_calls) == 1
    assert set(rt.seen_models) == {"base-bf16", "adapter-bf16"}

    # live_serve & base_bf16 failed T1, adapter_bf16 passed 2/2 -> candidate qualifies!
    assert summary["arm_summaries"]["live_serve"]["passed_count"] == 1
    assert summary["arm_summaries"]["base_bf16"]["passed_count"] == 1
    assert summary["arm_summaries"]["adapter_bf16"]["passed_count"] == 2
    assert summary["deltas"]["adapter_vs_base_passed_diff"] == 1

    insp = inspect_adapter("v2-cand", registry_path=reg_p)
    assert insp["adapter"]["lifecycle_state"] == "qualified"
    assert insp["adapter"]["eval_scorecards"][0]["passed"] is True
    assert "<redacted>" not in json.dumps(summary)


def test_pi_cli_secret_hygiene_flags_and_api_error_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_p = _make_task_pack(tmp_path)
    secret_val = "sk_eval_super_secret_should_never_write"
    monkeypatch.setenv("EVAL_TEST_BEARER_KEY", secret_val)

    # Fake pi CLI script that logs argv and emits either valid or error NDJSON
    fake_pi = tmp_path / "fake_pi.py"
    fake_pi.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args_out = Path(os.environ["PI_CODING_AGENT_DIR"]) / "last_argv.json"
args_out.write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
mode = os.environ.get("FAKE_PI_MODE", "ok")
if mode == "api_error":
    print(json.dumps({"type": "auto_retry_end", "success": False, "finalError": "HTTP 500 upstream error"}))
    print(json.dumps({"type": "agent_end", "messages": [{"role": "assistant", "stopReason": "error", "errorMessage": "HTTP 500", "content": []}]}))
else:
    txt = '{"loopback_host": "127.0.0.1", "min_reviews": 3, "safe": false} Use anvil-serving models recipes unload.'
    print(json.dumps({"type": "agent_end", "messages": [{"role": "assistant", "stopReason": "stop", "usage": {"input": 10, "output": 12}, "content": [{"type": "text", "text": txt}]}]}))
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    out_dir = tmp_path / "pi-out"
    cfg_p = _write_toml(
        tmp_path / "pi_eval.toml",
        f"""
        eval_id = "pi-hygiene"
        arms = ["live_serve"]
        runner = "pi_cli"
        pi_binary = "{fake_pi}"
        task_pack_path = "{pack_p}"
        output_dir = "{out_dir}"
        live_base_url = "http://127.0.0.1:39361/v1"
        live_model = "live-m"
        live_auth_env = "EVAL_TEST_BEARER_KEY"
        """,
    )
    cfg = load_eval_config(cfg_p)
    monkeypatch.setenv("FAKE_PI_MODE", "ok")
    ok_sum = run_ab_eval(cfg)
    assert ok_sum["ok"] is True
    assert ok_sum["arm_summaries"]["live_serve"]["passed_count"] == 2

    agent_dir = out_dir / "workspaces" / "agent-live_serve"
    models_text = (agent_dir / "models.json").read_text(encoding="utf-8")
    assert secret_val not in models_text
    assert '"$EVAL_TEST_BEARER_KEY"' in models_text
    recorded_argv = json.loads((agent_dir / "last_argv.json").read_text(encoding="utf-8"))
    assert "--no-context-files" in recorded_argv
    assert "--" in recorded_argv

    # When pi exits 0 with stopReason="error", tasks must fail
    monkeypatch.setenv("FAKE_PI_MODE", "api_error")
    err_sum = run_ab_eval(cfg)
    assert err_sum["arm_summaries"]["live_serve"]["passed_count"] == 0


def test_real_subprocess_spawn_and_teardown_on_failure(tmp_path: Path) -> None:
    pack_p = _make_task_pack(tmp_path)
    out_dir = tmp_path / "spawn-out"
    maint_p = _write_toml(tmp_path / "maint.toml", "workload_timeout_seconds = 60\n")

    # Wrapper python executable that intercepts ab_server_template.py launch and sleeps until terminated
    wrapper_py = tmp_path / "mock_trainer_py"
    pid_file = tmp_path / "server.pid"
    wrapper_py.write_text(
        f"""#!{sys.executable}
import os, signal, time
from pathlib import Path
Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
while True:
    time.sleep(0.2)
""",
        encoding="utf-8",
    )
    wrapper_py.chmod(0o755)

    cfg_p = _write_toml(
        tmp_path / "spawn_fail.toml",
        f"""
        eval_id = "spawn-fail"
        arms = ["base_bf16"]
        task_pack_path = "{pack_p}"
        output_dir = "{out_dir}"
        trainer_python = "{wrapper_py}"
        base_model_path = "{tmp_path}"
        adapter_dir = "{tmp_path}"
        ab_server_port = 39498
        ab_server_startup_timeout_seconds = 5
        maintenance_config_path = "{maint_p}"
        """,
    )
    cfg = load_eval_config(cfg_p)

    def _maint_fail_restore(spec, *, dry_run=False, workload_fn=None):
        try:
            workload_fn()
        except Exception as exc:
            return {
                "ok": False,
                "status": "workload_failed_restoration_failed",
                "restoration_ok": False,
                "workload_result": {"ok": False, "error": str(exc)},
            }
        return {"ok": False, "restoration_ok": False}

    # Shorten timeout cleanly via ab_server_startup_timeout_seconds=5 (timeout triggers terminate() + cleanup)
    summary = run_ab_eval(cfg, _maintenance_runner=_maint_fail_restore)
    assert summary["ok"] is False
    assert (out_dir / "ab-server.log").is_file()
    assert pid_file.is_file()


def test_cli_eval_validate_run_report_and_malformed_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pack_p = _make_task_pack(tmp_path)
    srv, _, port = _start_ab_http_server("base-bf16", "adapter-bf16")
    out_dir = tmp_path / "cli-eval-out"
    cfg_p = _write_toml(
        tmp_path / "cli_eval.toml",
        f"""
        eval_id = "cli-eval"
        arms = ["base_bf16", "adapter_bf16"]
        task_pack_path = "{pack_p}"
        output_dir = "{out_dir}"
        ab_server_base_url = "http://127.0.0.1:{port}/v1"
        base_model_id = "base-bf16"
        adapter_model_id = "adapter-bf16"
        """,
    )

    try:
        assert root_cli.main(["forge", "eval", "validate", "--config", str(cfg_p), "--json"]) == 0
        out_val = json.loads(capsys.readouterr().out)
        assert out_val["data"]["task_pack"]["task_count"] == 2

        assert root_cli.main(["forge", "eval", "run", "--config", str(cfg_p)]) == 3
        capsys.readouterr()

        assert root_cli.main(["forge", "eval", "run", "--config", str(cfg_p), "--dry-run", "--json"]) == 0
        out_dry = json.loads(capsys.readouterr().out)
        assert out_dry["data"]["dry_run"] is True
        assert "<redacted>" not in json.dumps(out_dry)

        assert root_cli.main(["forge", "eval", "run", "--config", str(cfg_p), "--confirm", "--json"]) == 0
        out_run = json.loads(capsys.readouterr().out)
        assert out_run["ok"] is True
        assert "<redacted>" not in json.dumps(out_run)
        sum_path = Path(out_run["data"]["summary_path"])

        assert root_cli.main(["forge", "eval", "report", "--summary", str(sum_path), "--json"]) == 0
        out_rep = json.loads(capsys.readouterr().out)
        assert "# Anvil Forge 3-Arm A/B Evaluation Report" in out_rep["data"]["report_markdown"]

        bad_sum = tmp_path / "bad_sum.json"
        bad_sum.write_text(json.dumps({"schema_version": AB_EVAL_SCHEMA, "arm_summaries": []}), encoding="utf-8")
        assert root_cli.main(["forge", "eval", "report", "--summary", str(bad_sum), "--json"]) == 2
        capsys.readouterr()
    finally:
        srv.shutdown()
        srv.server_close()

    with pytest.raises(EvalConfigError, match="arm_summaries"):
        render_comparison_report({"schema_version": AB_EVAL_SCHEMA, "arm_summaries": []})
