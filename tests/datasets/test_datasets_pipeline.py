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
    builtin_ids = [p["id"] for p in plugins_env["data"]["builtin_plugins"]]
    for expected_id in (
        "model_allowlist",
        "thinking_loop",
        "turn_hygiene",
        "redact_secrets",
        "quality_filter",
        "dedup_sessions",
        "turn_chunker",
        "harness_balance",
    ):
        assert expected_id in builtin_ids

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
    exec_plugins = [p for p in val_env["data"]["plugins"] if p["kind"] == "exec"]
    assert exec_plugins and exec_plugins[0]["exec_argv"][0] == "python3"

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


def test_t001_builtin_plugins_rust_python_full_parity(tmp_path):
    """Exercise redact_secrets, quality_filter, dedup_sessions, turn_chunker, and harness_balance."""
    pi_dir = tmp_path / "pi"
    sess_root = pi_dir / "ws"
    sess_root.mkdir(parents=True)

    # Construct synthetic tokens dynamically so static scanners never see literal key prefixes
    tok_oai = "sk-" + "synthOpenAiKey0123456789abcd"
    tok_ghp = "ghp_" + "synthGithubToken0123456789ab"
    tok_pat = "github_pat_" + "synthPatToken_0123456789abcd"
    tok_hf = "hf_" + "synthHfToken0123456789abcd"
    tok_aws = "AKIA" + "0123456789ABCDEF"
    tok_slk = "xoxb-" + "1234567890-abcdef"
    tok_br = "Bearer " + "AbCdEfGhIjKlMnOpQrSt01"
    tok_pem = "\n".join(
        [
            "-----BEGIN " + "EC PRIVATE KEY-----",
            "MOCKBASE64KEYDATAONLYFORTESTING",
            "-----END " + "EC PRIVATE KEY-----",
        ]
    )

    def _write_pi(name: str, lines: list[dict]) -> None:
        p = sess_root / name
        p.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")

    # 1. Long session with secrets + atomic tool_call/tool pairs -> chunked + zero-leak split
    long_filler = "anvil-serving verification notes " + ("abcdefghij " * 30)
    _write_pi(
        "s_long_secret.jsonl",
        [
            {"type": "session", "id": "long1", "timestamp": "2026-12-04T00:00:00Z"},
            {"type": "model_change", "id": "mc", "parentId": None, "provider": "anvil", "modelId": "llm.primary"},
            {
                "type": "message",
                "id": "u1",
                "parentId": "mc",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": f"Check {tok_oai} {tok_ghp} {tok_pat}"}],
                },
            },
            {
                "type": "message",
                "id": "a1",
                "parentId": "u1",
                "message": {
                    "role": "assistant",
                    "model": "llm.primary",
                    "stopReason": "toolUse",
                    "content": [
                        {"type": "thinking", "thinking": f"Inspect {tok_hf} and {tok_aws}"},
                        {
                            "type": "toolCall",
                            "id": "tc_1",
                            "name": "bash",
                            "arguments": {"cmd": f"curl -H '{tok_br}' http://127.0.0.1:8000", "pem": tok_pem},
                        },
                    ],
                },
            },
            {
                "type": "message",
                "id": "tr1",
                "parentId": "a1",
                "message": {
                    "role": "toolResult",
                    "toolCallId": "tc_1",
                    "content": [{"type": "text", "text": f"ok {tok_slk} {long_filler}"}],
                },
            },
            {
                "type": "message",
                "id": "a2",
                "parentId": "tr1",
                "message": {
                    "role": "assistant",
                    "model": "llm.primary",
                    "stopReason": "stop",
                    "content": [{"type": "text", "text": f"First phase complete: {long_filler}"}],
                },
            },
            {
                "type": "message",
                "id": "u2",
                "parentId": "a2",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "Run second verification step."}],
                },
            },
            {
                "type": "message",
                "id": "a3",
                "parentId": "u2",
                "message": {
                    "role": "assistant",
                    "model": "llm.primary",
                    "stopReason": "stop",
                    "content": [{"type": "text", "text": "All anvil-serving checks passed."}],
                },
            },
        ],
    )

    # 2 & 3. Duplicate conversations -> second one dropped by dedup_sessions
    for fname, sid in (("s_dup_a.jsonl", "dupA"), ("s_dup_b.jsonl", "dupB")):
        _write_pi(
            fname,
            [
                {"type": "session", "id": sid, "timestamp": "2026-12-04T00:01:00Z"},
                {"type": "model_change", "id": "mc", "parentId": None, "provider": "anvil", "modelId": "llm.primary"},
                {
                    "type": "message",
                    "id": "u1",
                    "parentId": "mc",
                    "message": {"role": "user", "content": [{"type": "text", "text": "Inspect anvil-serving"}]},
                },
                {
                    "type": "message",
                    "id": "a1",
                    "parentId": "u1",
                    "message": {
                        "role": "assistant",
                        "model": "llm.primary",
                        "stopReason": "stop",
                        "content": [{"type": "text", "text": "Service healthy."}],
                    },
                },
            ],
        )

    # 4. High tool error ratio session -> dropped by quality_filter
    _write_pi(
        "s_bad_tools.jsonl",
        [
            {"type": "session", "id": "badtools", "timestamp": "2026-12-04T00:02:00Z"},
            {"type": "model_change", "id": "mc", "parentId": None, "provider": "anvil", "modelId": "llm.primary"},
            {
                "type": "message",
                "id": "u1",
                "parentId": "mc",
                "message": {"role": "user", "content": [{"type": "text", "text": "Run anvil-serving test"}]},
            },
            {
                "type": "message",
                "id": "a1",
                "parentId": "u1",
                "message": {
                    "role": "assistant",
                    "model": "llm.primary",
                    "stopReason": "toolUse",
                    "content": [{"type": "toolCall", "id": "tc1", "name": "bash", "arguments": {"cmd": "false"}}],
                },
            },
            {
                "type": "message",
                "id": "tr1",
                "parentId": "a1",
                "message": {
                    "role": "toolResult",
                    "toolCallId": "tc1",
                    "content": [{"type": "text", "text": "Command exited with code 2"}],
                },
            },
            {
                "type": "message",
                "id": "a2",
                "parentId": "tr1",
                "message": {
                    "role": "assistant",
                    "model": "llm.primary",
                    "stopReason": "stop",
                    "content": [{"type": "text", "text": "Failed cleanly."}],
                },
            },
        ],
    )

    # 5. Missing keyword -> dropped by quality_filter
    _write_pi(
        "s_no_kw.jsonl",
        [
            {"type": "session", "id": "nokw", "timestamp": "2026-12-04T00:03:00Z"},
            {"type": "model_change", "id": "mc", "parentId": None, "provider": "anvil", "modelId": "llm.primary"},
            {
                "type": "message",
                "id": "u1",
                "parentId": "mc",
                "message": {"role": "user", "content": [{"type": "text", "text": "Hello unrelated topic"}]},
            },
            {
                "type": "message",
                "id": "a1",
                "parentId": "u1",
                "message": {
                    "role": "assistant",
                    "model": "llm.primary",
                    "stopReason": "stop",
                    "content": [{"type": "text", "text": "Hi there."}],
                },
            },
        ],
    )

    # 6 & 7. Extra valid sessions so harness_balance caps pi at 4 total outputs
    for fname, sid in (("s_extra.jsonl", "extra1"), ("s_extra2.jsonl", "extra2")):
        _write_pi(
            fname,
            [
                {"type": "session", "id": sid, "timestamp": "2026-12-04T00:04:00Z"},
                {"type": "model_change", "id": "mc", "parentId": None, "provider": "anvil", "modelId": "llm.primary"},
                {
                    "type": "message",
                    "id": "u1",
                    "parentId": "mc",
                    "message": {"role": "user", "content": [{"type": "text", "text": f"Check anvil-serving {sid}"}]},
                },
                {
                    "type": "message",
                    "id": "a1",
                    "parentId": "u1",
                    "message": {
                        "role": "assistant",
                        "model": "llm.primary",
                        "stopReason": "stop",
                        "content": [{"type": "text", "text": "All clear."}],
                    },
                },
            ],
        )

    cfg_toml = tmp_path / "t001.toml"
    cfg_toml.write_text(
        f"""out_dir = "{tmp_path / 'out_py'}"

[target]
engine = "flare"
model_family = "qwen4"
exporter = "flare_qwen4_sft"
val_percent = 50

[[sources]]
kind = "pi"
path = "{pi_dir}"

[[plugins]]
id = "model_allowlist"
stage = "filter"
kind = "builtin"

[[plugins]]
id = "redact_secrets"
stage = "transform"
kind = "builtin"

[[plugins]]
id = "turn_hygiene"
stage = "transform"
kind = "builtin"

[[plugins]]
id = "quality_filter"
stage = "filter"
kind = "builtin"
[plugins.config]
min_assistant_turns = 1
max_tool_error_ratio = 0.25
require_final_assistant_text = true
require_any_keywords = ["anvil-serving"]

[[plugins]]
id = "dedup_sessions"
stage = "filter"
kind = "builtin"
[plugins.config]
include_system = false

[[plugins]]
id = "turn_chunker"
stage = "transform"
kind = "builtin"
[plugins.config]
max_chunk_chars = 650
overlap_turns = 1
min_chunk_assistant_turns = 1

[[plugins]]
id = "harness_balance"
stage = "filter"
kind = "builtin"
[plugins.config.max_per_harness]
pi = 4
""",
        encoding="utf-8",
    )

    py_cfg = load_config(cfg_toml, out_dir=str(tmp_path / "out_py"))
    py_res = run_pipeline(py_cfg, engine="python")
    py_counts = py_res["manifest"]["counts"]
    assert py_counts["sessions_ingested"] == 7
    assert py_counts["dropped_by_plugin"]["quality_filter"]["high_tool_error_ratio"] == 1
    assert py_counts["dropped_by_plugin"]["quality_filter"]["missing_required_keyword"] == 1
    assert py_counts["dropped_by_plugin"]["dedup_sessions"]["duplicate_session"] == 1
    assert py_counts["dropped_by_plugin"]["harness_balance"]["harness_cap_exceeded"] >= 1
    assert py_counts["sessions_kept"] == 4

    all_records = []
    splits_by_base: dict[str, set[str]] = {}
    chunks_by_base: dict[str, int] = {}
    for split_name in ("train.jsonl", "val.jsonl"):
        p = tmp_path / "out_py" / split_name
        for ln in p.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            rec = json.loads(ln)
            all_records.append(rec)
            base_id = rec["id"].rsplit("#c", 1)[0]
            splits_by_base.setdefault(base_id, set()).add(rec["split"])
            chunks_by_base[base_id] = chunks_by_base.get(base_id, 0) + 1
            # Atomic tool pairing invariant in every chunk
            seen_tc_ids: set[str] = set()
            for msg in rec["messages"]:
                if msg["role"] == "assistant":
                    for tc in msg.get("tool_calls") or ():
                        seen_tc_ids.add(tc["id"])
                elif msg["role"] == "tool":
                    assert msg["tool_call_id"] in seen_tc_ids

    # Zero train/val leakage across chunked session
    assert chunks_by_base.get("pi:long1", 0) >= 2
    assert len(splits_by_base["pi:long1"]) == 1
    assert all(len(s) == 1 for s in splits_by_base.values())

    joined = json.dumps(all_records)
    for raw_secret in (tok_oai, tok_ghp, tok_pat, tok_hf, tok_aws, tok_slk, tok_br, "MOCKBASE64KEYDATAONLYFORTESTING"):
        assert raw_secret not in joined
    for marker in (
        "[REDACTED:OPENAI_KEY]",
        "[REDACTED:GITHUB_TOKEN]",
        "[REDACTED:HF_TOKEN]",
        "[REDACTED:AWS_KEY]",
        "[REDACTED:SLACK_TOKEN]",
        "[REDACTED:BEARER_TOKEN]",
        "[REDACTED:PRIVATE_KEY]",
    ):
        assert marker in joined

    rust_bin = find_rust_engine_binary()
    if rust_bin is not None:
        rs_cfg = load_config(cfg_toml, out_dir=str(tmp_path / "out_rs"))
        rs_res = run_pipeline(rs_cfg, engine="rust")
        assert rs_res["manifest"]["counts"] == py_counts
        assert rs_res["manifest"]["artifacts"]["train_sha256"] == py_res["manifest"]["artifacts"]["train_sha256"]
        assert rs_res["manifest"]["artifacts"]["val_sha256"] == py_res["manifest"]["artifacts"]["val_sha256"]
        assert (tmp_path / "out_rs" / "train.jsonl").read_bytes() == (tmp_path / "out_py" / "train.jsonl").read_bytes()
        assert (tmp_path / "out_rs" / "val.jsonl").read_bytes() == (tmp_path / "out_py" / "val.jsonl").read_bytes()
        assert (tmp_path / "out_rs" / "dropped.jsonl").read_bytes() == (tmp_path / "out_py" / "dropped.jsonl").read_bytes()


def test_t001_config_validation_rejects_invalid_plugin_settings(tmp_path):
    bad_configs = [
        '[plugins.config]\nbogus = 1\n',
        'id = "quality_filter"\n[plugins.config]\nmax_tool_error_ratio = true\n',
        'id = "quality_filter"\n[plugins.config]\nmax_tool_error_ratio = 1.5\n',
        'id = "quality_filter"\n[plugins.config]\nrequire_any_keywords = [""]\n',
        'id = "dedup_sessions"\n[plugins.config]\ninclude_system = "yes"\n',
        'id = "turn_chunker"\n[plugins.config]\nmax_chunk_chars = 100\n',
        'id = "turn_chunker"\n[plugins.config]\noverlap_turns = 99\n',
        'id = "harness_balance"\n[plugins.config.max_per_harness]\npi = 0\n',
        'id = "model_allowlist"\n[plugins.config]\nallow_exakt = ["x"]\n',
        'id = "model_allowlist"\n[plugins.config]\nallow_exact = [""]\n',
        'id = "thinking_loop"\n[plugins.config]\nmode = "drop_none"\n',
        'id = "thinking_loop"\n[plugins.config]\nmin_chars = true\n',
        'id = "thinking_loop"\n[plugins.config]\nchunk_dup_threshold = 1.5\n',
        'id = "turn_hygiene"\n[plugins.config]\nmax_total_chars = true\n',
        'id = "turn_hygiene"\n[plugins.config]\nmax_total_chars = -5\n',
        'id = "turn_hygiene"\nstage = "filter"\n',
        'id = "redact_secrets"\nenabled = "yes"\n',
        '[target]\nengine = ""\n',
        '[[sources]]\nkind = "pi"\npath = ""\n',
    ]
    for idx, snippet in enumerate(bad_configs):
        cfg_file = tmp_path / f"bad_{idx}.toml"
        if snippet.startswith(("id =", "stage =")):
            body = f"[[plugins]]\n{snippet}"
        elif snippet.startswith(("[target]", "[[sources]]")):
            body = snippet
        else:
            body = f'[[plugins]]\nid = "redact_secrets"\n{snippet}'
        cfg_file.write_text(body, encoding="utf-8")
        with pytest.raises(DatasetConfigError):
            load_config(cfg_file)


def test_t001_edge_cases_and_parity_matrix(tmp_path):
    """Verify Rust<->Python parity across remaining edge cases for all 5 T001 plugins."""
    pi_dir = tmp_path / "pi"
    sess_root = pi_dir / "ws"
    sess_root.mkdir(parents=True)

    tok_gho = "gho_" + "oauthToken0123456789abcdef"
    tok_ghs = "ghs_" + "serverToken0123456789abcde"
    tok_bearer_lower = "bearer   " + "lowercaseBearer0123456"
    tok_slack_p = "xoxp-" + "9988776655-abcdef"
    tok_pgp = "\n".join(
        [
            "-----BEGIN " + "PGP PRIVATE KEY BLOCK-----",
            "MOCKPGPKEYBLOCKDATAONLY",
            "-----END " + "PGP PRIVATE KEY BLOCK-----",
        ]
    )
    safe_sk_substring = "my_sk-" + "notATokenBecauseUnderscore123456"
    safe_aws_substring = "AKIA" + "0123456789ABCDEFZ"
    already_redacted = "Bearer [REDACTED:BEARER_TOKEN]"

    def _write_pi(name: str, lines: list[dict]) -> None:
        (sess_root / name).write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")

    # 1. Kept session: Unicode keyword ("Café"), exit code 0 non-error + 1 error (exact ratio 0.5 <= 0.5),
    # new redaction prefixes + idempotency + boundary negatives, and chunking.
    pad1 = "word " * 20
    pad2 = "note " * 90
    _write_pi(
        "s_edge_keep.jsonl",
        [
            {"type": "session", "id": "edgekeep", "timestamp": "2026-12-04T01:00:00Z"},
            {"type": "model_change", "id": "mc", "parentId": None, "provider": "anvil", "modelId": "llm.primary"},
            {
                "type": "message",
                "id": "u1",
                "parentId": "mc",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": f"Café check {tok_gho} {safe_sk_substring} {already_redacted} {pad1}"}],
                },
            },
            {
                "type": "message",
                "id": "a1",
                "parentId": "u1",
                "message": {
                    "role": "assistant",
                    "model": "llm.primary",
                    "stopReason": "toolUse",
                    "content": [
                        {"type": "thinking", "thinking": f"Note {tok_ghs} and {safe_aws_substring}"},
                        {"type": "toolCall", "id": "tc1", "name": "bash", "arguments": {"z": tok_bearer_lower, "a": tok_slack_p}},
                        {"type": "toolCall", "id": "tc2", "name": "bash", "arguments": {"pem": tok_pgp}},
                    ],
                },
            },
            {
                "type": "message",
                "id": "tr1",
                "parentId": "a1",
                "message": {"role": "toolResult", "toolCallId": "tc1", "content": [{"type": "text", "text": "Command exited with code 0"}]},
            },
            {
                "type": "message",
                "id": "tr2",
                "parentId": "tr1",
                "message": {"role": "toolResult", "toolCallId": "tc2", "content": [{"type": "text", "text": "Error: one non-fatal miss"}]},
            },
            {
                "type": "message",
                "id": "u2",
                "parentId": "tr2",
                "message": {"role": "user", "content": [{"type": "text", "text": f"Second turn {pad2}"}]},
            },
            {
                "type": "message",
                "id": "a2",
                "parentId": "u2",
                "message": {"role": "assistant", "model": "llm.primary", "stopReason": "stop", "content": [{"type": "text", "text": "Done cleanly."}]},
            },
        ],
    )

    # 2. Dropped by quality_filter: exclude_any_keywords
    _write_pi(
        "s_excl.jsonl",
        [
            {"type": "session", "id": "excl1", "timestamp": "2026-12-04T01:01:00Z"},
            {"type": "model_change", "id": "mc", "parentId": None, "provider": "anvil", "modelId": "llm.primary"},
            {"type": "message", "id": "u1", "parentId": "mc", "message": {"role": "user", "content": "CAFÉ forbidden_kw"}},
            {"type": "message", "id": "a1", "parentId": "u1", "message": {"role": "assistant", "model": "llm.primary", "content": "t1"}},
            {"type": "message", "id": "u2", "parentId": "a1", "message": {"role": "user", "content": "u2"}},
            {"type": "message", "id": "a2", "parentId": "u2", "message": {"role": "assistant", "model": "llm.primary", "content": "done"}},
        ],
    )

    # 3. Dropped by quality_filter: too_few_assistant_turns (1 < 2)
    _write_pi(
        "s_short.jsonl",
        [
            {"type": "session", "id": "short1", "timestamp": "2026-12-04T01:02:00Z"},
            {"type": "model_change", "id": "mc", "parentId": None, "provider": "anvil", "modelId": "llm.primary"},
            {"type": "message", "id": "u1", "parentId": "mc", "message": {"role": "user", "content": "café quick"}},
            {"type": "message", "id": "a1", "parentId": "u1", "message": {"role": "assistant", "model": "llm.primary", "content": "only one"}},
        ],
    )

    # 4. Dropped by quality_filter: missing_final_assistant_text (trailing tool_calls without text)
    _write_pi(
        "s_nofinal.jsonl",
        [
            {"type": "session", "id": "nofinal1", "timestamp": "2026-12-04T01:03:00Z"},
            {"type": "model_change", "id": "mc", "parentId": None, "provider": "anvil", "modelId": "llm.primary"},
            {"type": "message", "id": "u1", "parentId": "mc", "message": {"role": "user", "content": "café step1"}},
            {"type": "message", "id": "a1", "parentId": "u1", "message": {"role": "assistant", "model": "llm.primary", "content": "ok"}},
            {"type": "message", "id": "u2", "parentId": "a1", "message": {"role": "user", "content": "step2"}},
            {
                "type": "message",
                "id": "a2",
                "parentId": "u2",
                "message": {
                    "role": "assistant",
                    "model": "llm.primary",
                    "content": [{"type": "toolCall", "id": "tc9", "name": "bash", "arguments": {"cmd": "ls"}}],
                },
            },
        ],
    )

    cfg_toml = tmp_path / "edge.toml"
    cfg_toml.write_text(
        f"""
[target]
exporter = "flare_qwen4_sft"
val_percent = 10

[[sources]]
kind = "pi"
path = "{pi_dir}"

[[plugins]]
id = "redact_secrets"
stage = "transform"
kind = "builtin"

[[plugins]]
id = "quality_filter"
stage = "filter"
kind = "builtin"
[plugins.config]
min_assistant_turns = 2
max_tool_error_ratio = 0.5
require_final_assistant_text = true
require_any_keywords = ["café"]
exclude_any_keywords = ["FORBIDDEN_KW"]

[[plugins]]
id = "dedup_sessions"
stage = "filter"
kind = "builtin"
[plugins.config]
include_system = true

[[plugins]]
id = "turn_chunker"
stage = "transform"
kind = "builtin"
[plugins.config]
max_chunk_chars = 750
overlap_turns = 0
min_chunk_assistant_turns = 1

[[plugins]]
id = "harness_balance"
stage = "filter"
kind = "builtin"
[plugins.config.max_per_harness]
hermes = 10
""",
        encoding="utf-8",
    )

    py_res = run_pipeline(load_config(cfg_toml, out_dir=str(tmp_path / "edge_py")), engine="python")
    py_counts = py_res["manifest"]["counts"]
    assert py_counts["dropped_by_plugin"]["quality_filter"]["too_few_assistant_turns"] == 1
    assert py_counts["dropped_by_plugin"]["quality_filter"]["excluded_keyword"] == 1
    assert py_counts["dropped_by_plugin"]["quality_filter"]["missing_final_assistant_text"] == 1
    assert py_counts["sessions_kept"] >= 2

    out_text = (tmp_path / "edge_py" / "train.jsonl").read_text(encoding="utf-8") + (
        tmp_path / "edge_py" / "val.jsonl"
    ).read_text(encoding="utf-8")
    assert tok_gho not in out_text
    assert tok_ghs not in out_text
    assert tok_bearer_lower not in out_text
    assert "MOCKPGPKEYBLOCKDATAONLY" not in out_text
    assert "[REDACTED:GITHUB_TOKEN]" in out_text
    assert "Bearer [REDACTED:BEARER_TOKEN]" in out_text
    assert "[REDACTED:PRIVATE_KEY]" in out_text
    assert "[REDACTED:SLACK_TOKEN]" in out_text
    assert safe_sk_substring in out_text
    assert safe_aws_substring in out_text
    assert "[REDACTED:[REDACTED:" not in out_text

    if find_rust_engine_binary() is not None:
        rs_res = run_pipeline(load_config(cfg_toml, out_dir=str(tmp_path / "edge_rs")), engine="rust")
        assert rs_res["manifest"]["counts"] == py_counts
        assert rs_res["manifest"]["artifacts"]["train_sha256"] == py_res["manifest"]["artifacts"]["train_sha256"]
        assert rs_res["manifest"]["artifacts"]["val_sha256"] == py_res["manifest"]["artifacts"]["val_sha256"]
        assert (tmp_path / "edge_rs" / "train.jsonl").read_bytes() == (tmp_path / "edge_py" / "train.jsonl").read_bytes()
        assert (tmp_path / "edge_rs" / "dropped.jsonl").read_bytes() == (tmp_path / "edge_py" / "dropped.jsonl").read_bytes()


def _create_anvil_state_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE prds (id TEXT PRIMARY KEY, title TEXT, summary TEXT, goals TEXT, non_goals TEXT);
        CREATE TABLE requirements (id TEXT PRIMARY KEY, prd_id TEXT, prd_section TEXT, text TEXT);
        CREATE TABLE features (id TEXT PRIMARY KEY, prd_id TEXT, title TEXT, description TEXT);
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY, feature_id TEXT, prd_id TEXT, title TEXT, description TEXT,
            status TEXT, priority TEXT, dependencies TEXT, acceptance_criteria TEXT, verification TEXT
        );
        CREATE TABLE evidence (
            id TEXT PRIMARY KEY, task_id TEXT, claim_id TEXT, commands_run TEXT,
            files_changed TEXT, output_excerpt TEXT, known_limitations TEXT, submitted_at TEXT
        );
        CREATE TABLE reviews (
            id TEXT PRIMARY KEY, target_kind TEXT, target_id TEXT, decision TEXT,
            rejection_category TEXT, notes TEXT, claim_id TEXT
        );
        """
    )
    con.execute(
        "INSERT INTO prds VALUES (?, ?, ?, ?, ?)",
        (
            "demo-prd",
            "Demo Plan",
            "Build a modular source extractor with Rust and Python parity.",
            json.dumps(["Parity across engines"]),
            json.dumps(["Cloud fallbacks"]),
        ),
    )
    con.execute(
        "INSERT INTO requirements VALUES (?, ?, ?, ?)",
        ("demo-prd:R001", "demo-prd", "core", "Support read-only Anvil State SQLite queries."),
    )
    con.execute(
        "INSERT INTO features VALUES (?, ?, ?, ?)",
        ("demo-prd:F001", "demo-prd", "SQLite extractor", "Extract planning, evidence, and reviews."),
    )
    con.execute(
        "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "demo-prd:T001",
            "demo-prd:F001",
            "demo-prd",
            "Add anvil_state source",
            "Implement read-only extractor.",
            "done",
            "high",
            json.dumps([]),
            json.dumps(["Reads SQLite with mode=ro"]),
            json.dumps({"commands": ["pytest -q tests/datasets/"]}),
        ),
    )
    con.execute(
        "INSERT INTO evidence VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "EV1",
            "demo-prd:T001",
            "CL1",
            json.dumps(["pytest -q tests/datasets/"]),
            json.dumps(["anvil_serving/datasets/python_engine.py"]),
            "9 passed in 0.42s",
            "",
            "2026-12-01T00:00:00Z",
        ),
    )
    con.execute(
        "INSERT INTO reviews VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "REV1",
            "task",
            "demo-prd:T001",
            "rejected",
            "quality",
            "Rejected because split_group grouping was missing across PRD records.",
            "CL1",
        ),
    )
    con.commit()
    con.close()


def test_t002_multi_sources_parity_split_group_and_validation(tmp_path: Path) -> None:
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    (claude_dir / "sess1.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"type": "queue-operation", "uuid": "q0", "sessionId": "cl-1"}),
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "u1",
                        "parentUuid": "q0",
                        "sessionId": "cl-1",
                        "timestamp": "2026-12-01T01:00:00Z",
                        "message": {"role": "user", "content": "Inspect anvil status"},
                    }
                ),
                json.dumps(
                    {
                        "type": "attachment",
                        "uuid": "att1",
                        "parentUuid": "u1",
                        "sessionId": "cl-1",
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "a-side",
                        "parentUuid": "u1",
                        "isSidechain": True,
                        "sessionId": "cl-1",
                        "message": {"role": "assistant", "model": "llm.primary", "content": [{"type": "text", "text": "sidechain"}]},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "a1",
                        "parentUuid": "att1",
                        "sessionId": "cl-1",
                        "message": {
                            "role": "assistant",
                            "model": "claude-sonnet-4-5",
                            "stop_reason": "tool_use",
                            "content": [
                                {"type": "thinking", "thinking": "Proprietary cloud trace should be stripped"},
                                {"type": "text", "text": "Checking status."},
                                {"type": "tool_use", "id": "tu1", "name": "run", "input": {"cmd": "anvil status"}},
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "u2",
                        "parentUuid": "a1",
                        "sessionId": "cl-1",
                        "message": {
                            "role": "user",
                            "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": "ok"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "a2",
                        "parentUuid": "u2",
                        "sessionId": "cl-1",
                        "message": {"role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": "Done checking."}]},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # Local Claude-hosted trace where local thinking is kept because strip_cloud_thinking=false
    (claude_dir / "sess2_local.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "u1",
                        "sessionId": "cl-local",
                        "message": {"role": "user", "content": "Check datasets plugins"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "a1",
                        "parentUuid": "u1",
                        "sessionId": "cl-local",
                        "message": {
                            "role": "assistant",
                            "model": "llm.primary",
                            "stop_reason": "stop",
                            "content": [{"type": "text", "text": "Use anvil-serving datasets plugins."}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    codex_dir = tmp_path / "codex"
    codex_dir.mkdir()
    (codex_dir / "cx1.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "session_meta",
                        "payload": {
                            "session_id": "cx-1",
                            "model_provider": "anvil",
                            "timestamp": "2026-12-01T02:00:00Z",
                            "base_instructions": {"text": "Follow AGENTS.md."},
                        },
                    }
                ),
                json.dumps({"type": "turn_context", "payload": {"model": "llm.primary"}}),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "List tasks"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {"type": "reasoning", "encrypted_content": "ENCRYPTED_CIPHERTEXT"},
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "custom_tool_call",
                            "call_id": "call_1",
                            "name": "exec_command",
                            "input": "{\"cmd\":\"anvil list\"}",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "custom_tool_call_output",
                            "call_id": "call_1",
                            "output": "T001 ready",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "T001 is ready."}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    jsonl_file = tmp_path / "mixed.jsonl"
    jsonl_file.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "id": "sg1",
                        "conversations": [
                            {"from": "human", "value": "How do I check Anvil status?"},
                            {"from": "gpt", "value": "Run anvil status --json."},
                        ],
                    }
                ),
                json.dumps(
                    {
                        "id": "oa1",
                        "model": "llm.secondary",
                        "messages": [
                            {"role": "user", "content": "Where does state live?"},
                            {"role": "assistant", "content": "SQLite inside ~/.anvil/workspaces/."},
                        ],
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "guide.md").write_text(
        "---\ntitle: Guide\n---\n# Anvil Guide\n\n## Workflow\n\n```sh\n# Heading inside code\nanvil init\n```\nUse `anvil prd parse` followed by `anvil plan` and `anvil score`.\n\n## Short\n\nToo tiny\n",
        encoding="utf-8",
    )

    ws_root = tmp_path / "workspaces"
    _create_anvil_state_db(ws_root / "anvil-demo" / ".anvil" / "state.db")
    _create_anvil_state_db(ws_root / "fixture-ignored" / ".anvil" / "state.db")

    cfg_toml = tmp_path / "multi.toml"
    cfg_toml.write_text(
        f"""
[target]
exporter = "flare_qwen4_sft"
val_percent = 50

[[sources]]
kind = "claude"
path = "{claude_dir}"

[[sources]]
kind = "codex"
path = "{codex_dir}"

[[sources]]
kind = "jsonl"
path = "{jsonl_file}"
[sources.config]
default_model = "anvil.first_party"

[[sources]]
kind = "anvil_docs"
path = "{docs_dir}"
[sources.config]
min_section_chars = 30

[[sources]]
kind = "anvil_state"
path = "{ws_root}"

[[plugins]]
id = "model_allowlist"
stage = "filter"
kind = "builtin"

[[plugins]]
id = "turn_hygiene"
stage = "transform"
kind = "builtin"
""",
        encoding="utf-8",
    )

    py_res = run_pipeline(load_config(cfg_toml, out_dir=str(tmp_path / "out_py")), engine="python")
    c = py_res["manifest"]["counts"]
    # cl-1 (claude-sonnet-4-5) dropped by model_allowlist; cl-local, cx-1, sg1, oa1, 1 docs section, 3 anvil_state kept (8 kept, 1 dropped)
    assert c["sessions_ingested"] == 9
    assert c["sessions_kept"] == 8
    assert c["sessions_dropped"] == 1
    assert c["dropped_by_plugin"]["model_allowlist"]["disallowed_source_model"] == 1

    all_records = []
    for fn in ("train.jsonl", "val.jsonl"):
        for line in (tmp_path / "out_py" / fn).read_text(encoding="utf-8").splitlines():
            if line.strip():
                all_records.append((fn, json.loads(line)))

    joined_text = json.dumps(all_records)
    assert "ENCRYPTED_CIPHERTEXT" not in joined_text
    assert "sidechain" not in joined_text
    assert "Heading inside code" in joined_text

    # Every anvil_state record for demo-prd must share one split file
    anvil_state_splits = {fn for fn, r in all_records if r["harness"] == "anvil_state"}
    assert len(anvil_state_splits) == 1

    if find_rust_engine_binary() is not None:
        rs_res = run_pipeline(load_config(cfg_toml, out_dir=str(tmp_path / "out_rs")), engine="rust")
        assert rs_res["manifest"]["counts"] == c
        assert rs_res["manifest"]["artifacts"]["train_sha256"] == py_res["manifest"]["artifacts"]["train_sha256"]
        assert rs_res["manifest"]["artifacts"]["val_sha256"] == py_res["manifest"]["artifacts"]["val_sha256"]
        assert (tmp_path / "out_rs" / "train.jsonl").read_bytes() == (tmp_path / "out_py" / "train.jsonl").read_bytes()
        assert (tmp_path / "out_rs" / "val.jsonl").read_bytes() == (tmp_path / "out_py" / "val.jsonl").read_bytes()
        assert (tmp_path / "out_rs" / "dropped.jsonl").read_bytes() == (tmp_path / "out_py" / "dropped.jsonl").read_bytes()

    # Negative config & CLI validation
    bad_toml = tmp_path / "bad_src.toml"
    bad_toml.write_text('[[sources]]\nkind = "anvil_docs"\n', encoding="utf-8")
    with pytest.raises(DatasetConfigError, match="requires an explicit path"):
        load_config(bad_toml)

    bad_kind = tmp_path / "bad_state_kind.toml"
    bad_kind.write_text(
        f'[[sources]]\nkind = "anvil_state"\npath = "{ws_root}"\n[sources.config]\nkinds = ["unknown_kind"]\n',
        encoding="utf-8",
    )
    with pytest.raises(DatasetConfigError, match="unsupported value"):
        load_config(bad_kind)

    rc = datasets_cli.main(
        [
            "validate",
            "--sources",
            "anvil_state,anvil_docs",
            "--anvil-state-path",
            str(ws_root),
            "--anvil-docs-dir",
            str(docs_dir),
            "--json",
        ]
    )
    assert rc == 0

    # Regression test: nullable keys in JSONL/Codex and codex config rejection and partial SQLite errors
    null_jsonl = tmp_path / "null_keys.jsonl"
    null_jsonl.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "source_model": None,
                        "model": "gpt-5",
                        "messages": [
                            {"role": "user", "content": "Hi"},
                            {"role": "assistant", "content": "Hello"},
                        ],
                    }
                ),
                json.dumps(
                    {
                        "session_id": None,
                        "id": 42,
                        "source_model": "",
                        "model": "llm.primary",
                        "messages": [
                            {"role": "user", "content": "Ping"},
                            {"role": "assistant", "content": "Pong"},
                        ],
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    null_codex = tmp_path / "codex_null"
    null_codex.mkdir()
    (null_codex / "n.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "session_meta",
                        "timestamp": "2026-12-01T09:00:00Z",
                        "payload": {"session_id": None, "id": "cx-fallback", "timestamp": None},
                    }
                ),
                json.dumps({"type": "turn_context", "payload": {"model": "llm.primary"}}),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {"type": "message", "role": "user", "content": "Check"},
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {"type": "message", "role": "assistant", "content": "Checked."},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    reg_toml = tmp_path / "reg.toml"
    reg_toml.write_text(
        f"""
[target]
exporter = "flare_qwen4_sft"
val_percent = 10

[[sources]]
kind = "jsonl"
path = "{null_jsonl}"

[[sources]]
kind = "codex"
path = "{null_codex}"
""",
        encoding="utf-8",
    )
    reg_py = run_pipeline(load_config(reg_toml, out_dir=str(tmp_path / "reg_py")), engine="python")
    assert reg_py["manifest"]["counts"]["sessions_dropped"] == 1
    assert reg_py["manifest"]["counts"]["sessions_kept"] == 2
    reg_train = (tmp_path / "reg_py" / "train.jsonl").read_text(encoding="utf-8") + (
        tmp_path / "reg_py" / "val.jsonl"
    ).read_text(encoding="utf-8")
    assert "jsonl:42" in reg_train
    assert "codex:cx-fallback" in reg_train
    if find_rust_engine_binary() is not None:
        reg_rs = run_pipeline(load_config(reg_toml, out_dir=str(tmp_path / "reg_rs")), engine="rust")
        assert reg_rs["manifest"]["artifacts"]["train_sha256"] == reg_py["manifest"]["artifacts"]["train_sha256"]
        assert reg_rs["manifest"]["artifacts"]["val_sha256"] == reg_py["manifest"]["artifacts"]["val_sha256"]

    bad_codex_cfg = tmp_path / "bad_codex.toml"
    bad_codex_cfg.write_text(
        f'[[sources]]\nkind = "codex"\npath = "{null_codex}"\n[sources.config]\nstrip_cloud_thinking = false\n',
        encoding="utf-8",
    )
    with pytest.raises(DatasetConfigError, match="unknown config key"):
        load_config(bad_codex_cfg)

    broken_ws = tmp_path / "broken_ws"
    broken_db = broken_ws / "b1" / ".anvil" / "state.db"
    broken_db.parent.mkdir(parents=True)
    bcon = sqlite3.connect(broken_db)
    bcon.executescript(
        "CREATE TABLE prds (id TEXT, title TEXT, summary TEXT, goals TEXT, non_goals TEXT);"
        "CREATE TABLE features (id TEXT, prd_id TEXT, title TEXT, description TEXT);"
        "CREATE TABLE tasks (id TEXT, prd_id TEXT);"
        "INSERT INTO prds VALUES ('p1','P1','sum','[]','[]');"
    )
    bcon.commit()
    bcon.close()
    broken_toml = tmp_path / "broken.toml"
    broken_toml.write_text(f'[[sources]]\nkind = "anvil_state"\npath = "{broken_ws}"\n', encoding="utf-8")
    broken_py = run_pipeline(load_config(broken_toml), engine="python", dry_run=True)
    assert broken_py["manifest"]["counts"]["parse_errors"] == 1
    if find_rust_engine_binary() is not None:
        broken_rs = run_pipeline(load_config(broken_toml), engine="rust", dry_run=True)
        assert broken_rs["manifest"]["counts"]["parse_errors"] == 1


def test_t003_tool_schemas_multimodal_and_exporters_parity(tmp_path: Path) -> None:
    # 1. Mixed multimodal (pi image_url / base64 stripped) + tool_calls + openai_sft parity
    pi_dir = tmp_path / "pi"
    _write_pi_session(
        pi_dir / "s_mm.jsonl",
        [
            {"type": "session", "id": "mm-1", "timestamp": "2026-12-01T00:00:00Z"},
            {"type": "model_change", "id": "m1", "modelId": "llm.primary", "provider": "anvil"},
            {
                "type": "message",
                "id": "u1",
                "parentId": "m1",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "SECRETBASE64"}}
                    ],
                },
            },
            {
                "type": "message",
                "id": "a1",
                "parentId": "u1",
                "message": {
                    "role": "assistant",
                    "stopReason": "toolUse",
                    "content": [
                        {"type": "toolCall", "id": "c1", "name": "read", "arguments": {"path": "README.md"}}
                    ],
                },
            },
            {
                "type": "message",
                "id": "t1",
                "parentId": "a1",
                "message": {"role": "toolResult", "toolCallId": "c1", "content": "ok"},
            },
            {
                "type": "message",
                "id": "a2",
                "parentId": "t1",
                "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Done."}]},
            },
        ],
    )

    # Policy 1: strip_with_placeholder + tool_schemas + openai_sft
    oai_toml = tmp_path / "openai.toml"
    oai_toml.write_text(
        f"""
[target]
engine = "openai"
model_family = "qwen4"
exporter = "openai_sft"
val_percent = 0

[[sources]]
kind = "pi"
path = "{pi_dir}"

[[plugins]]
id = "model_allowlist"
stage = "filter"
kind = "builtin"

[[plugins]]
id = "turn_hygiene"
stage = "transform"
kind = "builtin"

[[plugins]]
id = "multimodal_policy"
stage = "transform"
kind = "builtin"
[plugins.config]
policy = "strip_with_placeholder"

[[plugins]]
id = "tool_schemas"
stage = "transform"
kind = "builtin"
""",
        encoding="utf-8",
    )
    oai_py = run_pipeline(load_config(oai_toml, out_dir=str(tmp_path / "oai_py")), engine="python")
    oai_line = (tmp_path / "oai_py" / "train.jsonl").read_text(encoding="utf-8").strip()
    oai_rec = json.loads(oai_line)
    assert "SECRETBASE64" not in oai_line
    assert "[multimodal:image:image/png]" in oai_rec["messages"][0]["content"]
    assert len(oai_rec["tools"]) == 4
    assert isinstance(oai_rec["messages"][1]["tool_calls"][0]["function"]["arguments"], str)
    assert oai_py["manifest"]["target"]["chat_template_contract"] == "openai-chat-v1"
    if find_rust_engine_binary() is not None:
        oai_rs = run_pipeline(load_config(oai_toml, out_dir=str(tmp_path / "oai_rs")), engine="rust")
        assert oai_rs["manifest"]["artifacts"]["train_sha256"] == oai_py["manifest"]["artifacts"]["train_sha256"]
        assert (tmp_path / "oai_rs" / "train.jsonl").read_bytes() == (tmp_path / "oai_py" / "train.jsonl").read_bytes()

    # Policy 2 & 3: drop_session and preserve_metadata
    drop_toml = tmp_path / "mm_drop.toml"
    drop_toml.write_text(
        oai_toml.read_text(encoding="utf-8").replace("strip_with_placeholder", "drop_session"),
        encoding="utf-8",
    )
    d_res = run_pipeline(load_config(drop_toml), engine="python", dry_run=True)
    assert d_res["manifest"]["counts"]["dropped_by_plugin"]["multimodal_policy"]["multimodal_content_dropped"] == 1

    pres_toml = tmp_path / "mm_pres.toml"
    pres_toml.write_text(
        oai_toml.read_text(encoding="utf-8")
        .replace("strip_with_placeholder", "preserve_metadata")
        .replace('exporter = "openai_sft"', 'exporter = "flare_qwen4_sft"'),
        encoding="utf-8",
    )
    pres_py = run_pipeline(load_config(pres_toml, out_dir=str(tmp_path / "pres_py")), engine="python")
    pres_rec = json.loads((tmp_path / "pres_py" / "train.jsonl").read_text(encoding="utf-8").strip())
    assert pres_rec["messages"][0]["multimodal_parts"] == [
        {"kind": "image", "media_type": "image/png", "source_type": "base64"}
    ]
    assert "SECRETBASE64" not in json.dumps(pres_rec)
    if find_rust_engine_binary() is not None:
        pres_rs = run_pipeline(load_config(pres_toml, out_dir=str(tmp_path / "pres_rs")), engine="rust")
        assert pres_rs["manifest"]["artifacts"]["train_sha256"] == pres_py["manifest"]["artifacts"]["train_sha256"]
        assert (tmp_path / "pres_rs" / "train.jsonl").read_bytes() == (tmp_path / "pres_py" / "train.jsonl").read_bytes()

    # 2. preference_jsonl exporter: explicit JSONL pair + anvil_state contrast pair + unpaired drops
    ws_root = tmp_path / "pref_ws"
    _create_anvil_state_db(ws_root / "ws1" / ".anvil" / "state.db")
    rej_secret = "sk-" + "synthRejectedSecret0123456789abcd"
    pref_jsonl = tmp_path / "pref.jsonl"
    pref_jsonl.write_text(
        json.dumps(
            {
                "id": "p-exp",
                "prompt": "How do I validate dataset config?",
                "chosen": "Run anvil-serving datasets validate --config path.toml --json.",
                "rejected": f"Edit SQLite directly with token {rej_secret}.",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    pref_toml = tmp_path / "pref.toml"
    pref_toml.write_text(
        f"""
[target]
exporter = "preference_jsonl"
val_percent = 0

[[sources]]
kind = "jsonl"
path = "{pref_jsonl}"

[[sources]]
kind = "anvil_state"
path = "{ws_root}"

[[plugins]]
id = "model_allowlist"
stage = "filter"
kind = "builtin"

[[plugins]]
id = "redact_secrets"
stage = "transform"
kind = "builtin"
""",
        encoding="utf-8",
    )
    pref_py = run_pipeline(load_config(pref_toml, out_dir=str(tmp_path / "pref_py")), engine="python")
    pc = pref_py["manifest"]["counts"]
    # 1 explicit pair + 1 anvil_state contrast pair (prd_to_tasks dropped as no_preference_pair)
    assert pc["sessions_kept"] == 2
    assert pc["dropped_by_plugin"]["preference_jsonl"]["no_preference_pair"] == 1
    assert pref_py["manifest"]["target"]["chat_template_contract"] == "preference-dpo-v1"
    pref_train_text = (tmp_path / "pref_py" / "train.jsonl").read_text(encoding="utf-8")
    assert rej_secret not in pref_train_text
    assert "[REDACTED:OPENAI_KEY]" in pref_train_text
    if find_rust_engine_binary() is not None:
        pref_rs = run_pipeline(load_config(pref_toml, out_dir=str(tmp_path / "pref_rs")), engine="rust")
        assert pref_rs["manifest"]["counts"] == pc
        assert pref_rs["manifest"]["artifacts"]["train_sha256"] == pref_py["manifest"]["artifacts"]["train_sha256"]
        assert (tmp_path / "pref_rs" / "train.jsonl").read_bytes() == (tmp_path / "pref_py" / "train.jsonl").read_bytes()
        assert (tmp_path / "pref_rs" / "dropped.jsonl").read_bytes() == (tmp_path / "pref_py" / "dropped.jsonl").read_bytes()

    # Corrupt non-SQLite state.db parity check
    corrupt_ws = tmp_path / "corrupt_ws"
    bad_db = corrupt_ws / "c1" / ".anvil" / "state.db"
    bad_db.parent.mkdir(parents=True)
    bad_db.write_text("NOT A SQLITE DATABASE", encoding="utf-8")
    corrupt_toml = tmp_path / "corrupt.toml"
    corrupt_toml.write_text(f'[[sources]]\nkind = "anvil_state"\npath = "{corrupt_ws}"\n', encoding="utf-8")
    cpy = run_pipeline(load_config(corrupt_toml), engine="python", dry_run=True)
    assert cpy["manifest"]["counts"]["parse_errors"] == 1
    if find_rust_engine_binary() is not None:
        crs = run_pipeline(load_config(corrupt_toml), engine="rust", dry_run=True)
        assert crs["manifest"]["counts"]["parse_errors"] == 1

    # Strict config validation for T003 plugins
    bad_mm = tmp_path / "bad_mm.toml"
    bad_mm.write_text(
        f'[[sources]]\nkind = "pi"\npath = "{pi_dir}"\n[[plugins]]\nid = "multimodal_policy"\n[plugins.config]\npolicy = "invalid"\n',
        encoding="utf-8",
    )
    with pytest.raises(DatasetConfigError, match="strip_with_placeholder"):
        load_config(bad_mm)

    bad_ts = tmp_path / "bad_ts.toml"
    bad_ts.write_text(
        f'[[sources]]\nkind = "pi"\npath = "{pi_dir}"\n[[plugins]]\nid = "tool_schemas"\n[plugins.config.attach_by_harness]\npi = ["not_a_dict"]\n',
        encoding="utf-8",
    )
    with pytest.raises(DatasetConfigError, match="list of tool objects"):
        load_config(bad_ts)
