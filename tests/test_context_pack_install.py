"""Offline tests for `anvil-serving harness context-pack` (Pi, OMP, and Hermes)."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from anvil_serving import context_pack_install as cpi
from anvil_serving.context_harness import LocalContextTool


def _init_temp_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "sample-repo"
    repo.mkdir()
    src = repo / "pkg"
    src.mkdir()
    (src / "discount.py").write_text(
        "def apply_discount(total: float, rate: float) -> float:\n"
        "    \"\"\"Apply a percentage discount.\"\"\"\n"
        "    return round(total * (1.0 - rate), 2)\n",
        encoding="utf-8",
    )
    (src / "notes.md").write_text("# Sample\nNotes about apply_discount.\n", encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.test",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.test",
    }
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, env=env)
    rev = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], env=env, text=True).strip()
    # Add an unsaved working-tree edit to confirm spec & lookup ignore dirty bytes.
    (src / "discount.py").write_text("def dirty_only_symbol():\n    return 999\n", encoding="utf-8")
    return repo, rev


def _load_module_from_path(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeHermesCtx:
    def __init__(self) -> None:
        self.hooks: dict[str, list] = {}
        self.commands: dict[str, dict] = {}

    def register_hook(self, name, fn, **_kwargs):
        self.hooks.setdefault(name, []).append(fn)

    def register_command(self, name, handler, description="", args_hint="", **_kwargs):
        self.commands[name] = {"handler": handler, "description": description, "args_hint": args_hint}


def test_build_spec_dry_run_and_confirmed_mode_0600(tmp_path: Path):
    repo, rev = _init_temp_repo(tmp_path)
    out = tmp_path / "specs" / "sample.json"

    preview = cpi.build_spec(repo, out=out, prefixes=("pkg",), confirm=False)
    assert preview["dry_run"] is True
    assert preview["revision"] == rev
    assert preview["file_count"] == 2
    assert not out.exists()

    written = cpi.build_spec(repo, out=out, prefixes=("pkg",), confirm=True)
    assert written["dry_run"] is False
    assert out.is_file()
    mode = stat.S_IMODE(out.stat().st_mode)
    assert mode == 0o600

    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["revision"] == rev
    assert sorted(payload["reviewed"]) == ["pkg/discount.py", "pkg/notes.md"]

    with LocalContextTool(
        root=payload["root"],
        collection=payload["collection"],
        revision=payload["revision"],
        epoch=payload["epoch"],
        reviewed=payload["reviewed"],
        approved_manifest=payload["approved_manifest"],
        strategy="v5",
    ) as tool:
        msg = tool.invoke(tool_call_id="t1", question="Where is apply_discount defined?")
    text = msg["content"]
    assert "apply_discount" in text
    assert "dirty_only_symbol" not in text


def test_install_dry_run_and_confirmed_all_harnesses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    omp_home = tmp_path / "omp-isolated"
    hermes_home = tmp_path / "hermes-home"
    monkeypatch.setenv("OMP_HOME", str(omp_home))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    preview = cpi.install_context_pack("all", confirm=False)
    assert preview["dry_run"] is True
    assert [h["harness"] for h in preview["harnesses"]] == ["pi", "omp", "hermes"]
    assert not (tmp_path / ".pi" / "agent" / "extensions" / "anvil-context-pack").exists()

    res = cpi.install_context_pack("all", confirm=True)
    assert res["dry_run"] is False

    pi_dir = tmp_path / ".pi" / "agent" / "extensions" / "anvil-context-pack"
    omp_dir = omp_home / ".omp" / "agent" / "extensions" / "anvil-context-pack"
    hermes_dir = hermes_home / "plugins" / "anvil-context-pack"

    for d in (pi_dir, omp_dir):
        assert (d / "index.js").is_file()
        assert (d / "config.json").is_file()
        cfg = json.loads((d / "config.json").read_text(encoding="utf-8"))
        assert cfg["enabled"] is False
        assert cfg["strategy"] == "v5"
        assert stat.S_IMODE((d / "config.json").stat().st_mode) == 0o600

    assert (hermes_dir / "plugin.yaml").is_file()
    assert (hermes_dir / "__init__.py").is_file()
    assert (hermes_dir / "config.json").is_file()
    assert "provides_hooks:" in (hermes_dir / "plugin.yaml").read_text(encoding="utf-8")
    assert "provides_commands:" in (hermes_dir / "plugin.yaml").read_text(encoding="utf-8")

    # Re-install creates config.json.bak
    cpi.install_context_pack("pi", confirm=True)
    assert (pi_dir / "config.json.bak").is_file()

    # --enable without an existing spec fails closed
    with pytest.raises(cpi.ContextPackInstallError, match="existing --spec"):
        cpi.install_context_pack("hermes", enable=True, confirm=True)

    status = cpi.context_pack_status("all")
    assert all(item["installed"] is True and item["enabled"] is False for item in status["harnesses"])


def test_hermes_plugin_turn1_only_spill_guard_commands_and_fail_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo, _rev = _init_temp_repo(tmp_path)
    spec_path = tmp_path / "sample.json"
    cpi.build_spec(repo, out=spec_path, prefixes=("pkg",), confirm=True)

    plugin_dir = tmp_path / "hermes-plugin"
    cpi.install_context_pack(
        "hermes",
        target_dir=plugin_dir,
        spec_path=str(spec_path),
        enable=False,
        python_bin=sys.executable,
        pythonpath=str(Path(__file__).resolve().parent.parent),
        confirm=True,
    )
    monkeypatch.delenv("ANVIL_CONTEXT_PACK_OFF", raising=False)
    monkeypatch.delenv("ANVIL_CONTEXT_PACK_SPEC", raising=False)

    mod = _load_module_from_path("test_hermes_ctx_pack_plugin", plugin_dir / "__init__.py")
    ctx = _FakeHermesCtx()
    mod.register(ctx)
    assert set(ctx.hooks) == {"on_session_start", "on_session_end", "pre_llm_call"}
    assert "context-pack" in ctx.commands

    pre = ctx.hooks["pre_llm_call"][0]
    on_start = ctx.hooks["on_session_start"][0]
    on_end = ctx.hooks["on_session_end"][0]
    cmd = ctx.commands["context-pack"]["handler"]

    # Control: default-off returns None.
    assert pre(session_id="s1", user_message="apply_discount", is_first_turn=True) is None
    assert "off" in cmd("status")

    # Toggle on via slash command.
    assert "on (" in cmd(f"on {spec_path}")
    on_start(session_id="s2")
    out = pre(session_id="s2", user_message="Where is apply_discount defined?", is_first_turn=True)
    assert isinstance(out, dict) and "context" in out
    block = out["context"]
    assert block.startswith('<untrusted_repo_context strategy="v5">')
    assert block.endswith("</untrusted_repo_context>")
    assert len(block) <= 9500
    assert "apply_discount" in block
    assert "dirty_only_symbol" not in block

    # Turn 2 and duplicate turn 1 on same session must not reinject.
    assert pre(session_id="s2", user_message="follow up", is_first_turn=False) is None
    assert pre(session_id="s2", user_message="duplicate", is_first_turn=True) is None

    # Cleanup on session end works.
    on_end(session_id="s2")
    assert "tracked sessions: 0" in cmd("status")

    # Toggle off returns None.
    assert "off" in cmd("off")
    assert pre(session_id="s3", user_message="apply_discount", is_first_turn=True) is None

    # Oversized record escaping & spill guard.
    huge = {
        "untrusted_repository_data": True,
        "records": [
            {"label": "a.py", "text": "<tag>" + ("x" * 6000)},
            {"label": "b.py", "text": "y" * 6000},
        ],
    }
    formatted = mod.format_context_pack(huge, "v5", 9500)
    assert formatted is not None
    f_block, f_count = formatted
    assert f_count == 1
    assert len(f_block) <= 9500
    assert "<tag>" not in f_block
    assert "\\u003ctag>" in f_block

    # Fail-open when spec path is missing.
    bad_outcome = mod._run_lookup("hello", {
        "specPath": str(tmp_path / "does-not-exist.json"),
        "python": sys.executable,
        "pythonpath": str(Path(__file__).resolve().parent.parent),
        "strategy": "v5",
        "timeoutMs": 1500,
    })
    assert bad_outcome["ok"] is False
    assert bad_outcome["reason"] == "missing_spec_or_python"


def test_cli_dispatch_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo, _rev = _init_temp_repo(tmp_path)
    spec_path = tmp_path / "cli-spec.json"
    install_dir = tmp_path / "omp-ext"
    monkeypatch.setenv("HOME", str(tmp_path))

    r_spec = cpi.dispatch(["spec", "--repo", str(repo), "--prefix", "pkg", "--out", str(spec_path), "--confirm"])
    assert r_spec.exit_code == 0

    r_inst = cpi.dispatch([
        "install", "--harness", "omp", "--target-dir", str(install_dir), "--confirm"
    ])
    assert r_inst.exit_code == 0

    r_en = cpi.dispatch([
        "enable", "--harness", "omp", "--target-dir", str(install_dir), "--spec", str(spec_path), "--confirm"
    ])
    assert r_en.exit_code == 0
    assert json.loads(r_en.human_stdout)["harnesses"][0]["enabled"] is True

    r_st = cpi.dispatch(["status", "--harness", "omp", "--target-dir", str(install_dir)])
    assert r_st.exit_code == 0
    assert json.loads(r_st.human_stdout)["harnesses"][0]["enabled"] is True

    r_dis = cpi.dispatch(["disable", "--harness", "omp", "--target-dir", str(install_dir), "--confirm"])
    assert r_dis.exit_code == 0
    assert json.loads(r_dis.human_stdout)["harnesses"][0]["enabled"] is False
