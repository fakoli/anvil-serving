"""Unit, differential parity, and CLI tests for ``anvil-serving datasets``."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys

import pytest

from anvil_serving import cli
from anvil_serving.datasets import cli as datasets_cli
from anvil_serving.datasets.config import DatasetConfigError, load_config
from anvil_serving.datasets.runner import DatasetExecutionError, find_rust_engine_binary, run_pipeline

REPO_ROOT = Path(__file__).resolve().parents[2]
REDACT_PLUGIN = REPO_ROOT / "examples" / "datasets" / "redact_secrets_plugin.py"

# Build synthetic test tokens dynamically so static secret scanners never flag fixtures.
SYNTHETIC_SK = "sk-" + "syntheticSecretToken" + "1234567890"
SYNTHETIC_GHP = "ghp_" + "abcdefghijklmnopqrstuv" + "123456"


def _write_pi_session(path: Path, entries: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(e) + "\n" for e in entries),
        encoding="utf-8",
    )


def _create_hermes_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE system_prompts (hash TEXT PRIMARY KEY, prompt TEXT);
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            model TEXT,
            billing_provider TEXT,
            started_at INTEGER,
            system_prompt TEXT,
            system_prompt_hash TEXT
        );
        CREATE TABLE session_model_usage (
            session_id TEXT,
            model TEXT
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            role TEXT,
            content TEXT,
            tool_call_id TEXT,
            tool_calls TEXT,
            tool_name TEXT,
            finish_reason TEXT,
            reasoning TEXT,
            reasoning_content TEXT,
            active INTEGER,
            compacted INTEGER,
            _compressed_summary INTEGER
        );
        """
    )
    con.execute("INSERT INTO system_prompts (hash, prompt) VALUES (?, ?)", ("h1", "You are a helpful coding assistant."))

    # 1. Healthy local Hermes session with tool call (empty id -> call_id fallback) + inactive/compacted/summary noise rows
    con.execute(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)",
        ("hermes-ok-1", "llm.primary", "anvil", 1000, None, "h1"),
    )
    con.execute("INSERT INTO session_model_usage VALUES (?, ?)", ("hermes-ok-1", "llm.primary"))
    con.executemany(
        """
        INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, finish_reason, reasoning, reasoning_content, active, compacted, _compressed_summary)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            ("hermes-ok-1", "user", f"Check config.toml with {SYNTHETIC_SK}", None, None, None, None, None, None, 1, 0, 0),
            ("hermes-ok-1", "user", "Old compacted user turn", None, None, None, None, None, None, 1, 1, 0),
            ("hermes-ok-1", "assistant", "Compressed summary", None, None, None, None, None, None, 1, 0, 1),
            ("hermes-ok-1", "assistant", "Inactive rewound turn", None, None, None, None, None, None, 0, 0, 0),
            (
                "hermes-ok-1",
                "assistant",
                "",
                None,
                json.dumps([{"id": "", "call_id": "tc_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"config.toml"}'}}]),
                None,
                "tool_calls",
                None,
                "Let me inspect the configuration file first to verify the port binding.",
                1,
                0,
                None,
            ),
            ("hermes-ok-1", "tool", "port = 8000", "tc_1", None, "read_file", None, None, None, 1, 0, 0),
            ("hermes-ok-1", "assistant", "Port is set to 8000.", None, None, None, "stop", None, "The config binds port 8000 cleanly.", 1, 0, 0),
        ],
    )

    # 2. Proprietary cloud Hermes session (must be dropped by model_allowlist)
    con.execute(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)",
        ("hermes-cloud-1", "claude-fable-5-2", "anthropic", 1001, "Sys", None),
    )
    con.execute("INSERT INTO session_model_usage VALUES (?, ?)", ("hermes-cloud-1", "claude-fable-5-2"))
    con.executemany(
        """
        INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, finish_reason, reasoning, reasoning_content, active, compacted, _compressed_summary)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            ("hermes-cloud-1", "user", "Hello", None, None, None, None, None, None, 1, 0, 0),
            ("hermes-cloud-1", "assistant", "Hi there", None, None, None, "stop", None, "Cloud reasoning", 1, 0, 0),
        ],
    )
    con.commit()
    con.close()


def _build_fixture_corpus(tmp_path: Path) -> tuple[Path, Path]:
    pi_dir = tmp_path / "pi_sessions"
    hermes_db = tmp_path / "dir#1" / "state?v=1.db"
    _create_hermes_db(hermes_db)

    # 1. Pi branching session: root -> abandoned branch, root -> active branch with tool call + non-object JSON args
    _write_pi_session(
        pi_dir / "s1_branching.jsonl",
        [
            {"type": "session", "id": "pi-ok-1", "timestamp": "2026-12-01T00:00:00Z", "cwd": "/tmp/proj"},
            {"type": "model_change", "id": "e1", "parentId": None, "provider": "anvil", "modelId": "llm.primary"},
            {"type": "message", "id": "e2", "parentId": "e1", "message": {"role": "user", "content": [{"type": "text", "text": "Run status check"}]}},
            {"type": "message", "id": "e3_dead", "parentId": "e2", "message": {"role": "assistant", "model": "llm.primary", "content": [{"type": "text", "text": "ABANDONED_BRANCH"}], "stopReason": "stop"}},
            {
                "type": "message",
                "id": "e3",
                "parentId": "e2",
                "message": {
                    "role": "assistant",
                    "model": "llm.primary",
                    "provider": "anvil",
                    "stopReason": "toolUse",
                    "content": [
                        {"type": "thinking", "thinking": "Check service health first.", "thinkingSignature": "sig-drop-me"},
                        {"type": "toolCall", "id": "call_pi_1", "name": "bash", "arguments": "[1, 2]"},
                    ],
                },
            },
            {
                "type": "message",
                "id": "e4",
                "parentId": "e3",
                "message": {
                    "role": "toolResult",
                    "toolCallId": "call_pi_1",
                    "toolName": "bash",
                    "content": [{"type": "text", "text": "ok"}],
                },
            },
            {
                "type": "message",
                "id": "e5",
                "parentId": "e4",
                "message": {
                    "role": "assistant",
                    "model": "llm.primary",
                    "provider": "anvil",
                    "stopReason": "stop",
                    "content": [{"type": "text", "text": f"Health check passed with token {SYNTHETIC_GHP}"}],
                },
            },
        ],
    )

    # 2. Pi GLM-5.3 thinking loop session (repetitive chunks -> dropped)
    loop_thinking = "Wait, I should re-verify line 88 in the router handler before concluding. " * 55
    _write_pi_session(
        pi_dir / "s2_loop.jsonl",
        [
            {"type": "session", "id": "pi-loop-1", "timestamp": "2026-12-01T00:01:00Z"},
            {"type": "message", "id": "m1", "parentId": None, "message": {"role": "user", "content": "Fix bug"}},
            {
                "type": "message",
                "id": "m2",
                "parentId": "m1",
                "message": {
                    "role": "assistant",
                    "model": "llm.primary",
                    "stopReason": "stop",
                    "content": [
                        {"type": "thinking", "thinking": loop_thinking},
                        {"type": "text", "text": "Done."},
                    ],
                },
            },
        ],
    )

    # 3. Pi length-exhausted thinking with empty final content
    varied_long = " ".join(f"Inspecting unique_symbol_{i} in module_part_{i % 17} for edge case {i * 3}." for i in range(420))
    _write_pi_session(
        pi_dir / "s3_len_exhausted.jsonl",
        [
            {"type": "session", "id": "pi-len-1", "timestamp": "2026-12-01T00:02:00Z"},
            {"type": "message", "id": "m1", "parentId": None, "message": {"role": "user", "content": "Explain"}},
            {
                "type": "message",
                "id": "m2",
                "parentId": "m1",
                "message": {
                    "role": "assistant",
                    "model": "llm.primary",
                    "stopReason": "length",
                    "content": [{"type": "thinking", "thinking": varied_long}],
                },
            },
        ],
    )

    # 4. Pi mixed-model session (started on proprietary gpt-6-astra, switched to llm.primary -> must be dropped!)
    _write_pi_session(
        pi_dir / "s4_mixed_proprietary.jsonl",
        [
            {"type": "session", "id": "pi-mixed-1", "timestamp": "2026-12-01T00:03:00Z"},
            {"type": "model_change", "id": "m0", "parentId": None, "provider": "openai", "modelId": "gpt-6-astra"},
            {"type": "message", "id": "m1", "parentId": "m0", "message": {"role": "user", "content": "Hi"}},
            {"type": "message", "id": "m2", "parentId": "m1", "message": {"role": "assistant", "model": "gpt-6-astra", "content": [{"type": "text", "text": "Cloud answer"}], "stopReason": "stop"}},
            {"type": "model_change", "id": "m3", "parentId": "m2", "provider": "anvil", "modelId": "llm.primary"},
            {"type": "message", "id": "m4", "parentId": "m3", "message": {"role": "user", "content": "Follow-up"}},
            {"type": "message", "id": "m5", "parentId": "m4", "message": {"role": "assistant", "model": "llm.primary", "content": [{"type": "text", "text": "Local answer"}], "stopReason": "stop"}},
        ],
    )

    # 5. Pi healthy varied thinking session on llm.secondary
    healthy_think = (
        "First, check the TOML parser rules for optional nested tables. "
        "Second, ensure invalid JSON arguments normalize cleanly to an object. "
        "Third, verify that the SQLite connection opens in read-only mode so concurrent gateways never lock. "
        "Fourth, validate that tool call IDs line up with tool result messages before exporting. "
        "Fifth, confirm that output shards split deterministically using the session identifier hash. "
        "Sixth, verify that no private hostnames or credential strings appear in the emitted JSONL. "
        "Seventh, check the unit tests cover both positive and negative boundary cases without flakiness. "
        "Eighth, compare the Rust batch output against the Python reference implementation line by line. "
        "Ninth, verify atomic manifest replacement leaves no partial files if interrupted mid-write. "
        "Tenth, summarize the measured counts and checksums accurately without inventing metrics. "
        "Eleventh, review the CLI help text and command manifest alignment across all subcommands. "
        "Twelfth, confirm the example plugin runs cleanly over stdio JSONL."
    )
    assert len(healthy_think) >= 1000
    _write_pi_session(
        pi_dir / "s5_healthy_secondary.jsonl",
        [
            {"type": "session", "id": "pi-ok-2", "timestamp": "2026-12-01T00:04:00Z"},
            {"type": "message", "id": "m1", "parentId": None, "message": {"role": "user", "content": "Summarize checks"}},
            {
                "type": "message",
                "id": "m2",
                "parentId": "m1",
                "message": {
                    "role": "assistant",
                    "model": "llm.secondary",
                    "stopReason": "stop",
                    "content": [
                        {"type": "thinking", "thinking": healthy_think, "thinkingSignature": "sig-2"},
                        {"type": "text", "text": "All checks look solid."},
                    ],
                },
            },
        ],
    )

    return pi_dir, hermes_db


def _load_jsonl(path: Path) -> list[dict[str, object]]:
    text = path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _assert_flare_qwen4_invariants(records: list[dict[str, object]]) -> None:
    allowed_efforts = {"xhigh", "high", "low", "off"}
    for rec in records:
        assert rec["reasoning_effort"] in allowed_efforts
        assert rec["preserve_thinking"] is True
        assert rec["loss_mask_policy"] == "assistant_only"
        assert rec["flare_target"] == {
            "engine": "flare",
            "model_family": "qwen4",
            "chat_template_contract": "qwen4-flare-v1",
        }
        seen_ids: set[str] = set()
        for msg in rec["messages"]:
            for tc in msg.get("tool_calls", []):
                assert isinstance(tc["function"]["arguments"], dict)
                if tc.get("id"):
                    seen_ids.add(tc["id"])
            if msg["role"] == "tool":
                assert msg["tool_call_id"] in seen_ids


def test_python_and_rust_pipeline_parity_and_plugins(tmp_path):
    pi_dir, hermes_db = _build_fixture_corpus(tmp_path)
    out_py = tmp_path / "out_py"
    cfg_py = load_config(
        sources=["pi", "hermes"],
        pi_dir=str(pi_dir),
        hermes_db=str(hermes_db),
        out_dir=str(out_py),
        val_percent=20,
        extra_exec_plugins=[str(REDACT_PLUGIN)],
    )
    res_py = run_pipeline(cfg_py, engine="python")
    m_py = res_py["manifest"]

    assert m_py["counts"]["sessions_ingested"] == 7
    assert m_py["counts"]["sessions_kept"] == 3
    assert m_py["counts"]["sessions_dropped"] == 4
    assert m_py["counts"]["dropped_by_plugin"]["model_allowlist"] == {"disallowed_source_model": 2}
    assert m_py["counts"]["dropped_by_plugin"]["thinking_loop"] == {
        "chunk_repetition_loop": 1,
        "length_exhausted_thinking": 1,
    }

    py_all = _load_jsonl(out_py / "train.jsonl") + _load_jsonl(out_py / "val.jsonl")
    assert len(py_all) == 3
    _assert_flare_qwen4_invariants(py_all)

    # Confirm Hermes call_id fallback kept tool turn and Pi non-object JSON normalized to {"value": [1, 2]}
    by_id = {rec["id"]: rec for rec in py_all}
    assert by_id["pi:pi-ok-1"]["messages"][1]["tool_calls"][0]["function"]["arguments"] == {"value": [1, 2]}
    assert any(m["role"] == "tool" and m.get("tool_call_id") == "tc_1" for m in by_id["hermes:hermes-ok-1"]["messages"])

    raw_text = json.dumps(py_all)
    assert "ABANDONED_BRANCH" not in raw_text
    assert "Old compacted user turn" not in raw_text
    assert "Inactive rewound turn" not in raw_text
    assert "Compressed summary" not in raw_text
    assert "sig-drop-me" not in raw_text
    assert SYNTHETIC_SK not in raw_text
    assert SYNTHETIC_GHP not in raw_text
    assert "[REDACTED_SECRET]" in raw_text

    rust_bin = find_rust_engine_binary()
    if rust_bin is None:
        pytest.skip("anvil-dataset-engine binary not built")

    out_rs = tmp_path / "out_rs"
    cfg_rs = load_config(
        sources=["pi", "hermes"],
        pi_dir=str(pi_dir),
        hermes_db=str(hermes_db),
        out_dir=str(out_rs),
        val_percent=20,
        extra_exec_plugins=[str(REDACT_PLUGIN)],
    )
    res_rs = run_pipeline(cfg_rs, engine="rust")
    m_rs = res_rs["manifest"]

    assert m_rs["engine"] == "rust"
    assert m_rs["counts"] == m_py["counts"]
    assert _load_jsonl(out_rs / "train.jsonl") == _load_jsonl(out_py / "train.jsonl")
    assert _load_jsonl(out_rs / "val.jsonl") == _load_jsonl(out_py / "val.jsonl")
    assert _load_jsonl(out_rs / "dropped.jsonl") == _load_jsonl(out_py / "dropped.jsonl")


def test_large_exec_plugin_batch_no_deadlock_and_timeout_enforced(tmp_path):
    """Verify >64 KiB streaming exec batches never deadlock and timeout_ms is honored."""
    pi_dir = tmp_path / "pi"
    big_text = "x" * 10_000
    for i in range(15):
        _write_pi_session(
            pi_dir / f"s_{i:02d}.jsonl",
            [
                {"type": "session", "id": f"pi-big-{i}", "timestamp": "2026-12-01T00:00:00Z"},
                {"type": "message", "id": "1", "parentId": None, "message": {"role": "user", "content": big_text}},
                {"type": "message", "id": "2", "parentId": "1", "message": {"role": "assistant", "model": "llm.primary", "content": [{"type": "text", "text": big_text}], "stopReason": "stop"}},
            ],
        )

    cfg = load_config(
        sources=["pi"],
        pi_dir=str(pi_dir),
        out_dir=str(tmp_path / "out_big"),
        extra_exec_plugins=[str(REDACT_PLUGIN)],
    )
    engines = ["python"] + (["rust"] if find_rust_engine_binary() is not None else [])
    for eng in engines:
        res = run_pipeline(cfg, engine=eng, dry_run=True)
        assert res["manifest"]["counts"]["sessions_kept"] == 15

    # Timeout enforcement check
    slow_plugin = tmp_path / "slow.py"
    slow_plugin.write_text(
        "import sys, time\ntime.sleep(1.2)\n",
        encoding="utf-8",
    )
    toml_path = tmp_path / "slow.toml"
    toml_path.write_text(
        f"""
out_dir = "out_slow"
[[sources]]
kind = "pi"
path = "pi"
limit = 1
[[plugins]]
id = "slow"
stage = "filter"
kind = "exec"
timeout_ms = 200
command = ["{sys.executable}", "slow.py"]
""",
        encoding="utf-8",
    )
    slow_cfg = load_config(toml_path)
    for eng in engines:
        with pytest.raises(DatasetExecutionError, match="timed out"):
            run_pipeline(slow_cfg, engine=eng, dry_run=True)


def test_turn_hygiene_utf8_chars_and_windowing_counts_parity(tmp_path):
    """Non-ASCII text uses char counts (not UTF-8 bytes) and never double-counts trimmed turns."""
    pi_dir = tmp_path / "pi"
    cjk_250 = "中" * 250  # 250 chars, 750 UTF-8 bytes
    _write_pi_session(
        pi_dir / "utf8.jsonl",
        [
            {"type": "session", "id": "pi-utf8", "timestamp": "2026-12-01T00:00:00Z"},
            {"type": "message", "id": "1", "parentId": None, "message": {"role": "user", "content": cjk_250}},
            {"type": "message", "id": "2", "parentId": "1", "message": {"role": "assistant", "model": "llm.primary", "content": [{"type": "text", "text": cjk_250}], "stopReason": "stop"}},
            {"type": "message", "id": "3", "parentId": "2", "message": {"role": "user", "content": cjk_250}},
            {"type": "message", "id": "4", "parentId": "3", "message": {"role": "assistant", "model": "llm.primary", "content": [{"type": "text", "text": cjk_250}], "stopReason": "stop"}},
        ],
    )
    # Total = 1000 chars (3000 bytes). Budget 1100 keeps all 4; budget 600 drops exactly [u1, a1] -> 2 turns_dropped.
    for budget, expected_dropped in ((1100, 0), (600, 2)):
        cfg_toml = tmp_path / f"cfg_{budget}.toml"
        cfg_toml.write_text(
            f"""
out_dir = "out_{budget}"
[[sources]]
kind = "pi"
path = "pi"
[[plugins]]
id = "model_allowlist"
stage = "filter"
kind = "builtin"
[[plugins]]
id = "turn_hygiene"
stage = "transform"
kind = "builtin"
[plugins.config]
max_total_chars = {budget}
""",
            encoding="utf-8",
        )
        cfg = load_config(cfg_toml)
        py_res = run_pipeline(cfg, engine="python", dry_run=True)
        assert py_res["manifest"]["counts"]["turns_dropped"] == expected_dropped
        if find_rust_engine_binary() is not None:
            rs_res = run_pipeline(cfg, engine="rust", dry_run=True)
            assert rs_res["manifest"]["counts"]["turns_dropped"] == expected_dropped


def test_model_allowlist_and_config_validation_edges(tmp_path):
    pi_dir = tmp_path / "pi"
    _write_pi_session(
        pi_dir / "zero1.jsonl",
        [
            {"type": "session", "id": "pi-zero1", "timestamp": "2026-12-01T00:00:00Z"},
            {"type": "message", "id": "1", "parentId": None, "message": {"role": "user", "content": "hi"}},
            {"type": "message", "id": "2", "parentId": "1", "message": {"role": "assistant", "model": "zero1", "content": [{"type": "text", "text": "ok"}], "stopReason": "stop"}},
        ],
    )
    cfg_toml = tmp_path / "allow.toml"
    cfg_toml.write_text(
        """
out_dir = "out_allow"
[[sources]]
kind = "pi"
path = "pi"
[[plugins]]
id = "model_allowlist"
stage = "filter"
kind = "builtin"
[plugins.config]
allow_exact = ["zero1"]
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_toml)
    # Relative paths resolved against config_path.parent
    assert Path(cfg.out_dir).is_absolute()
    assert Path(cfg.sources[0].path).is_absolute()

    for eng in ["python"] + (["rust"] if find_rust_engine_binary() is not None else []):
        res = run_pipeline(cfg, engine=eng, dry_run=True)
        assert res["manifest"]["counts"]["sessions_kept"] == 1

    # Invalid TOML inputs raise DatasetConfigError instead of ValueError/TypeError
    for bad_body in (
        '[target]\nval_percent = true\n',
        '[target]\nval_percent = "abc"\n',
        '[[sources]]\nkind = "pi"\npath = "pi"\nlimit = -1\n',
        '[[sources]]\nkind = "pi"\npath = "pi"\n[[sources]]\nkind = "pi"\npath = "pi"\n',
        '[[plugins]]\nid = "x"\nstage = "filter"\nkind = "exec"\ntimeout_ms = false\ncommand = ["true"]\n',
    ):
        bad_toml = tmp_path / "bad.toml"
        bad_toml.write_text(bad_body, encoding="utf-8")
        with pytest.raises(DatasetConfigError):
            load_config(bad_toml)

    with pytest.raises(DatasetConfigError):
        load_config(extra_exec_plugins=[""])


def test_thinking_loop_drop_turn_mode(tmp_path):
    pi_dir = tmp_path / "pi"
    loop_thinking = "Check the loop guard condition again and again. " * 60
    _write_pi_session(
        pi_dir / "s_drop_turn.jsonl",
        [
            {"type": "session", "id": "pi-turn-mode", "timestamp": "2026-12-01T00:00:00Z"},
            {"type": "message", "id": "1", "parentId": None, "message": {"role": "user", "content": "Hello"}},
            {"type": "message", "id": "2", "parentId": "1", "message": {"role": "assistant", "model": "llm.primary", "content": [{"type": "text", "text": "Good answer"}], "stopReason": "stop"}},
            {"type": "message", "id": "3", "parentId": "2", "message": {"role": "user", "content": "Followup"}},
            {"type": "message", "id": "4", "parentId": "3", "message": {"role": "assistant", "model": "llm.primary", "content": [{"type": "thinking", "thinking": loop_thinking}], "stopReason": "length"}},
        ],
    )
    cfg_file = tmp_path / "datasets.toml"
    cfg_file.write_text(
        f"""
out_dir = "{tmp_path / 'out'}"
[[sources]]
kind = "pi"
path = "{pi_dir}"
[[plugins]]
id = "model_allowlist"
stage = "filter"
kind = "builtin"
[[plugins]]
id = "thinking_loop"
stage = "filter"
kind = "builtin"
[plugins.config]
mode = "drop_turn"
[[plugins]]
id = "turn_hygiene"
stage = "transform"
kind = "builtin"
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    res = run_pipeline(cfg, engine="python")
    assert res["manifest"]["counts"]["sessions_kept"] == 1
    assert res["manifest"]["counts"]["turns_dropped"] >= 1
    if find_rust_engine_binary() is not None:
        cfg2 = load_config(cfg_file, out_dir=str(tmp_path / "out2"))
        res_rs = run_pipeline(cfg2, engine="rust")
        assert res_rs["manifest"]["counts"]["sessions_kept"] == 1
        assert res_rs["manifest"]["counts"]["turns_dropped"] == res["manifest"]["counts"]["turns_dropped"]


def test_datasets_cli_end_to_end_and_error_handling(tmp_path, capsys):
    pi_dir, hermes_db = _build_fixture_corpus(tmp_path)
    out_dir = tmp_path / "cli_out"

    assert cli.main(["datasets", "plugins", "--json"]) == 0
    plugins_env = json.loads(capsys.readouterr().out)
    assert plugins_env["ok"] is True
    assert plugins_env["data"]["protocol"] == "anvil.dataset.plugin/v1"

    assert (
        cli.main(
            [
                "datasets",
                "validate",
                "--config",
                str(REPO_ROOT / "examples" / "datasets" / "datasets.example.toml"),
                "--json",
            ]
        )
        == 0
    )
    val_env = json.loads(capsys.readouterr().out)
    assert val_env["ok"] is True
    # Confirm exec_argv is NOT redacted by operator_output
    assert val_env["data"]["plugins"][3]["exec_argv"][0] == "python3"

    # Dry-run succeeds without --confirm and writes nothing
    assert (
        cli.main(
            [
                "datasets",
                "run",
                "--sources",
                "pi,hermes",
                "--pi-dir",
                str(pi_dir),
                "--hermes-db",
                str(hermes_db),
                "--out-dir",
                str(out_dir),
                "--engine",
                "python",
                "--dry-run",
                "--json",
            ]
        )
        == 0
    )
    dry_env = json.loads(capsys.readouterr().out)
    assert dry_env["ok"] is True
    assert dry_env["data"]["dry_run"] is True
    assert not out_dir.exists()

    # Direct datasets_cli.main fails closed without --confirm
    assert (
        datasets_cli.main(
            [
                "run",
                "--sources",
                "pi",
                "--pi-dir",
                str(pi_dir),
                "--out-dir",
                str(out_dir),
                "--json",
            ]
        )
        == 3
    )
    err_json = json.loads(capsys.readouterr().out)
    assert err_json["ok"] is False
    assert err_json["error"]["code"] == "confirmation_required"
    assert not out_dir.exists()

    # Real run requires --confirm under dispatcher contract and emits manifest
    assert (
        cli.main(
            [
                "datasets",
                "run",
                "--sources",
                "pi,hermes",
                "--pi-dir",
                str(pi_dir),
                "--hermes-db",
                str(hermes_db),
                "--out-dir",
                str(out_dir),
                "--engine",
                "auto",
                "--confirm",
                "--json",
            ]
        )
        == 0
    )
    run_env = json.loads(capsys.readouterr().out)
    manifest_path = Path(run_env["data"]["manifest_path"])
    assert manifest_path.is_file()

    assert cli.main(["datasets", "inspect", "--manifest", str(manifest_path), "--json"]) == 0
    insp_env = json.loads(capsys.readouterr().out)
    assert insp_env["ok"] is True
    assert insp_env["data"]["manifest"]["counts"]["sessions_kept"] == 3

    # Malformed manifest returns usage error (2), never unhandled KeyError
    bad_manifest = tmp_path / "bad_manifest.json"
    bad_manifest.write_text('{"schema_version":"anvil.dataset.manifest/v1"}', encoding="utf-8")
    assert cli.main(["datasets", "inspect", "--manifest", str(bad_manifest), "--json"]) == 2
    bad_env = json.loads(capsys.readouterr().out)
    assert bad_env["ok"] is False
