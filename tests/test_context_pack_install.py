"""Offline tests for `anvil-serving harness context-pack` (Pi, OMP, Hermes, and Rust auto mode)."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest

from anvil_serving import context_pack_install as cpi
from anvil_serving.context_harness import LocalContextTool


def _init_temp_repo(tmp_path: Path, name: str = "sample-repo") -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True)
    src = repo / "pkg"
    src.mkdir()
    (src / "discount.py").write_text(
        "def apply_discount(total: float, rate: float) -> float:\n"
        "    \"\"\"Apply a percentage discount.\"\"\"\n"
        "    return round(total * (1.0 - rate), 2)\n",
        encoding="utf-8",
    )
    (src / "notes.md").write_text("# Sample\nNotes about apply_discount.\n", encoding="utf-8")
    # Oversized > 256 KiB file must be skipped cleanly by build_spec.
    (src / "oversized.txt").write_text("x" * 270_000, encoding="utf-8")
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


def test_build_spec_skips_oversized_and_preserves_dirty_isolation(tmp_path: Path):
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
    assert stat.S_IMODE(out.stat().st_mode) == 0o600

    payload = json.loads(out.read_text(encoding="utf-8"))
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


def test_registry_crud_and_install_auto(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo, _rev = _init_temp_repo(tmp_path, name="ws/demo")
    ws = tmp_path / "ws"
    reg = tmp_path / "repos.json"
    cache = tmp_path / "cache"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OMP_HOME", str(tmp_path / "omp-isolated"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))

    cpi.registry_add_repo(repo, prefixes=("pkg",), max_files=100, registry_path=reg, confirm=True)
    cpi.registry_add_auto_root(ws, registry_path=reg, confirm=True)
    listed = cpi.registry_list(registry_path=reg)
    assert str(repo.resolve()) in listed["repos"]
    assert str(ws.resolve()) in listed["autoWorkspaces"]

    cpi.registry_remove_repo(repo, registry_path=reg, confirm=True)
    cpi.registry_remove_auto_root(ws, registry_path=reg, confirm=True)
    listed2 = cpi.registry_list(registry_path=reg)
    assert listed2["repos"] == {}
    assert listed2["autoWorkspaces"] == []

    # --enable --auto works without requiring --spec.
    res = cpi.install_context_pack(
        "all",
        auto=True,
        enable=True,
        registry_path=reg,
        cache_dir=cache,
        confirm=True,
    )
    assert all(item["auto"] is True and item["enabled"] is True for item in res["harnesses"])

    # Syntax check generated JS extension when node is available.
    if shutil.which("node"):
        pi_js = tmp_path / ".pi" / "agent" / "extensions" / "anvil-context-pack" / "index.js"
        subprocess.run(["node", "--check", str(pi_js)], check=True)


def test_hermes_plugin_turn1_spill_guard_and_auto_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo, _rev = _init_temp_repo(tmp_path, name="ws/demo")
    ws = tmp_path / "ws"
    reg = tmp_path / "repos.json"
    cache = tmp_path / "cache"
    spec_path = tmp_path / "sample.json"
    cpi.build_spec(repo, out=spec_path, prefixes=("pkg",), confirm=True)
    cpi.registry_add_auto_root(ws, registry_path=reg, confirm=True)

    rust_bin = Path(__file__).resolve().parent.parent / "context_engine" / "target" / "release" / "anvil-context"
    plugin_dir = tmp_path / "hermes-plugin"
    cpi.install_context_pack(
        "hermes",
        target_dir=plugin_dir,
        spec_path=str(spec_path),
        binary=str(rust_bin) if rust_bin.is_file() else None,
        registry_path=reg,
        cache_dir=cache,
        enable=False,
        python_bin=sys.executable,
        pythonpath=str(Path(__file__).resolve().parent.parent),
        confirm=True,
    )
    monkeypatch.delenv("ANVIL_CONTEXT_PACK_OFF", raising=False)
    monkeypatch.delenv("ANVIL_CONTEXT_PACK_SPEC", raising=False)

    mod = _load_module_from_path("test_hermes_ctx_pack_plugin_v2", plugin_dir / "__init__.py")
    ctx = _FakeHermesCtx()
    mod.register(ctx)
    pre = ctx.hooks["pre_llm_call"][0]
    on_start = ctx.hooks["on_session_start"][0]
    on_end = ctx.hooks["on_session_end"][0]
    cmd = ctx.commands["context-pack"]["handler"]

    # Default-off returns None.
    assert pre(session_id="s1", user_message="apply_discount", is_first_turn=True, model="llm.primary", provider="anvil") is None
    assert "off" in cmd("status")

    # Manual on + turn-1-only + spill guard.
    assert "on (" in cmd(f"on {spec_path}")
    on_start(session_id="s2", model="llm.primary", provider="anvil")
    out = pre(
        session_id="s2",
        user_message="Where is apply_discount defined?",
        is_first_turn=True,
        model="llm.primary",
        provider="anvil",
    )
    assert isinstance(out, dict) and "context" in out
    block = out["context"]
    assert block.startswith('<untrusted_repo_context strategy="v5">')
    assert len(block) <= 9500
    assert "apply_discount" in block
    assert "dirty_only_symbol" not in block
    assert pre(session_id="s2", user_message="follow up", is_first_turn=False, model="llm.primary", provider="anvil") is None
    assert pre(session_id="s2", user_message="duplicate", is_first_turn=True, model="llm.primary", provider="anvil") is None
    on_end(session_id="s2")

    # Auto mode via Rust binary when compiled in this checkout.
    if rust_bin.is_file():
        monkeypatch.setenv("TERMINAL_CWD", str(repo))
        assert "auto (" in cmd("auto")
        on_start(session_id="s-auto", model="any-custom-anvil-model", provider="anvil")
        auto_out = pre(
            session_id="s-auto",
            user_message="Where is apply_discount defined?",
            is_first_turn=True,
            model="any-custom-anvil-model",
            provider="anvil",
        )
        assert isinstance(auto_out, dict) and "apply_discount" in auto_out["context"]
        assert "via rust" in cmd("status")

        # Outside autoWorkspaces -> clean no-op.
        monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
        on_start(session_id="s-outside", model="llm.primary", provider="anvil")
        assert pre(
            session_id="s-outside",
            user_message="apply_discount",
            is_first_turn=True,
            model="llm.primary",
            provider="anvil",
        ) is None

    # Escaping & spill guard.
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
    assert "\\u003ctag>" in f_block


def test_hermes_and_pi_omp_anvil_provider_only_and_state_db_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import sqlite3

    repo, _rev = _init_temp_repo(tmp_path, name="ws/demo")
    ws = tmp_path / "ws"
    reg = tmp_path / "repos.json"
    cache = tmp_path / "cache"
    spec_path = tmp_path / "sample.json"
    cpi.build_spec(repo, out=spec_path, prefixes=("pkg",), confirm=True)
    cpi.registry_add_auto_root(ws, registry_path=reg, confirm=True)

    # Create a fake HERMES_HOME with state.db proving provider + per-session cwd resolution.
    hermes_home = tmp_path / "fake-hermes-home"
    hermes_home.mkdir(parents=True)
    db = sqlite3.connect(hermes_home / "state.db")
    db.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, model_config TEXT, billing_provider TEXT, billing_base_url TEXT)"
    )
    db.execute(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?)",
        (
            "sess-anvil-db",
            str(repo),
            json.dumps({"gateway_runtime": {"provider": "anvil", "base_url": "http://127.0.0.1:8000/v1"}}),
            "custom",
            "http://127.0.0.1:8000/v1",
        ),
    )
    db.execute(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?)",
        (
            "sess-codex-db",
            str(repo),
            json.dumps({"gateway_runtime": {"provider": "openai-codex"}}),
            "openai-codex",
            "",
        ),
    )
    db.execute(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?)",
        (
            "sess-custom-other-db",
            str(repo),
            json.dumps({"gateway_runtime": {"provider": "custom", "base_url": "http://127.0.0.1:9999/v1"}}),
            "custom",
            "http://127.0.0.1:9999/v1",
        ),
    )
    db.commit()
    db.close()

    hermes_dir = tmp_path / "hermes-gate"
    cpi.install_context_pack(
        "hermes",
        target_dir=hermes_dir,
        spec_path=str(spec_path),
        registry_path=reg,
        cache_dir=cache,
        enable=True,
        python_bin=sys.executable,
        pythonpath=str(Path(__file__).resolve().parent.parent),
        confirm=True,
    )
    h_cfg = json.loads((hermes_dir / "config.json").read_text(encoding="utf-8"))
    assert h_cfg["allowedProviders"] == ["anvil"]
    assert "allowedModelPrefixes" not in h_cfg

    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.delenv("ANVIL_CONTEXT_PACK_OFF", raising=False)
    monkeypatch.delenv("ANVIL_CONTEXT_PACK_SPEC", raising=False)
    monkeypatch.delenv("ANVIL_CONTEXT_PACK_PROVIDERS", raising=False)
    monkeypatch.delenv("HERMES_INFERENCE_PROVIDER", raising=False)
    monkeypatch.delenv("TERMINAL_CWD", raising=False)

    mod = _load_module_from_path("test_hermes_ctx_pack_provider_only", hermes_dir / "__init__.py")
    ctx = _FakeHermesCtx()
    mod.register(ctx)
    pre = ctx.hooks["pre_llm_call"][0]
    on_start = ctx.hooks["on_session_start"][0]
    cmd = ctx.commands["context-pack"]["handler"]

    # Non-Anvil providers and unset provider fail open silently without consuming session.
    denied_cases = [
        ("d1", "anthropic", "claude-sonnet-4-5", "non_anvil_provider"),
        ("d2", "", "anthropic/claude-opus-4", "non_anvil_provider"),
        ("d3", "google", "gemini-2.5-pro", "non_anvil_provider"),
        ("d4", "openai-codex", "gpt-6.2-sol", "non_anvil_provider"),
        ("d5", "", "openai-codex/gpt-5.6-sol", "non_anvil_provider"),
        ("d6", "", "openrouter/llm.primary", "non_anvil_provider"),
        ("d7", "anthropic", "llm.primary", "non_anvil_provider"),
        ("sess-codex-db", "", "arbitrary-model", "non_anvil_provider"),
        ("sess-custom-other-db", "", "claude-sonnet-4-5", "non_anvil_provider"),
        ("d8", "", "", "no_active_provider"),
    ]
    for sid, prov, model, expected_reason in denied_cases:
        on_start(session_id=sid, model=model, provider=prov)
        res = pre(session_id=sid, user_message="apply_discount", is_first_turn=True, model=model, provider=prov)
        assert res is None, (sid, prov, model)
        status = cmd("status")
        assert expected_reason in status, (sid, prov, model, status)

    # HERMES_INFERENCE_PROVIDER=anthropic overrides bare model.
    monkeypatch.setenv("HERMES_INFERENCE_PROVIDER", "anthropic")
    assert pre(session_id="d-env", user_message="apply_discount", is_first_turn=True, model="llm.primary") is None
    monkeypatch.delenv("HERMES_INFERENCE_PROVIDER", raising=False)

    # ANY model served by Anvil injects (explicit provider, provider/model, or state.db gateway_runtime).
    for sid, prov, model in [
        ("a1", "anvil", "my-custom-deepseek"),
        ("a2", "anvil", "claude-style-local-alias"),
        ("a3", "", "anvil/any-arbitrary-model"),
        ("sess-anvil-db", "", "arbitrary-model-v2"),
    ]:
        on_start(session_id=sid, model="gpt-5.6-sol", provider="openai-codex")
        assert pre(session_id=sid, user_message="apply_discount", is_first_turn=True, model="gpt-5.6-sol", provider="openai-codex") is None
        out = pre(session_id=sid, user_message="Where is apply_discount?", is_first_turn=True, model=model, provider=prov)
        assert isinstance(out, dict) and "apply_discount" in out["context"], (sid, prov, model)

    # Verify _resolve_cwd reads state.db sessions.cwd when TERMINAL_CWD is unset.
    assert mod._resolve_cwd("sess-anvil-db") == str(repo)

    # Verify Pi/OMP extension JS allows ANY model under provider="anvil" and skips all others.
    if shutil.which("node"):
        pi_dir = tmp_path / "pi-gate"
        cpi.install_context_pack(
            "pi",
            target_dir=pi_dir,
            spec_path=str(spec_path),
            enable=True,
            python_bin=sys.executable,
            pythonpath=str(Path(__file__).resolve().parent.parent),
            confirm=True,
        )
        pi_cfg = json.loads((pi_dir / "config.json").read_text(encoding="utf-8"))
        assert pi_cfg["allowedProviders"] == ["anvil"]
        assert "allowedModelPrefixes" not in pi_cfg
        pi_js = pi_dir / "index.js"
        probe = f"""
import assert from "node:assert/strict";
import ext from {json.dumps(pi_js.as_uri())};
const handlers = new Map();
const commands = new Map();
const notices = [];
ext({{
  on(n, f) {{ handlers.set(n, f); }},
  registerCommand(n, d) {{ commands.set(n, d); }},
}});
const mkCtx = (model) => ({{
  cwd: {json.dumps(str(repo))},
  model,
  sessionManager: {{ getBranch: () => [] }},
  ui: {{ notify: (m) => notices.push(m) }},
}});
for (const [m, reason] of [
  [{{ provider: "anthropic", id: "claude-sonnet-4-5" }}, "non_anvil_model"],
  [{{ provider: "google", id: "gemini-2.5-pro" }}, "non_anvil_model"],
  [{{ provider: "google-gemini-cli", id: "gemini-2.5-pro" }}, "non_anvil_model"],
  [{{ provider: "openai-codex", id: "gpt-6.2-sol" }}, "non_anvil_model"],
  [undefined, "no_active_model"],
]) {{
  const ctx = mkCtx(m);
  handlers.get("session_start")({{}}, ctx);
  const out = await handlers.get("before_agent_start")({{ prompt: "apply_discount" }}, ctx);
  assert.equal(out, undefined);
  await commands.get("context-pack").handler("status", ctx);
  assert.match(notices.at(-1), new RegExp(reason));
}}
// Switch from openai-codex to an arbitrary model name under provider="anvil" -> injects cleanly.
const switchCtx = mkCtx({{ provider: "openai-codex", id: "gpt-6.2-sol" }});
handlers.get("session_start")({{}}, switchCtx);
assert.equal(await handlers.get("before_agent_start")({{ prompt: "apply_discount" }}, switchCtx), undefined);
switchCtx.model = {{ provider: "anvil", id: "any-arbitrary-anvil-model" }};
handlers.get("model_select")({{ model: switchCtx.model }}, switchCtx);
const okOut = await handlers.get("before_agent_start")({{ prompt: "Where is apply_discount?" }}, switchCtx);
assert.ok(okOut && okOut.message && okOut.message.content.includes("apply_discount"));
await commands.get("context-pack").handler("status", switchCtx);
assert.match(notices.at(-1), /providers: anvil/);
console.log("pi_omp_gate_ok");
"""
        res = subprocess.run(["node", "--input-type=module", "-e", probe], capture_output=True, text=True, check=True)
        assert "pi_omp_gate_ok" in res.stdout


def test_hermes_plugin_v140_no_private_imports_and_custom_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import ast
    import sqlite3

    repo, _rev = _init_temp_repo(tmp_path, name="ws/demo")
    hermes_home = tmp_path / "fake-hermes-v140"
    hermes_home.mkdir(parents=True)
    db = sqlite3.connect(hermes_home / "state.db")
    db.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, model_config TEXT, billing_provider TEXT, billing_base_url TEXT)"
    )
    rows = [
        (
            "sess-custom-anvil-url",
            str(repo),
            json.dumps({"gateway_runtime": {"provider": "custom:anvil", "base_url": "http://127.0.0.1:8000/v1"}}),
            "custom",
            "http://127.0.0.1:8000/v1",
        ),
        (
            "sess-custom-anvil-no-url",
            str(repo),
            json.dumps({"gateway_runtime": {"provider": "custom:anvil"}}),
            "",
            "",
        ),
        (
            "sess-custom-openai-other-url",
            str(repo),
            json.dumps({"gateway_runtime": {"provider": "custom:openai", "base_url": "http://127.0.0.1:9999/v1"}}),
            "custom",
            "http://127.0.0.1:9999/v1",
        ),
        (
            "sess-custom-openai-no-url",
            str(repo),
            json.dumps({"gateway_runtime": {"provider": "custom:openai"}}),
            "anvil",
            "",
        ),
        (
            "sess-custom-openai-anvil-url",
            str(repo),
            json.dumps({"gateway_runtime": {"provider": "custom:openai", "base_url": "http://127.0.0.1:8000/v1"}}),
            "custom",
            "http://127.0.0.1:8000/v1",
        ),
        (
            "sess-bill-custom-anvil",
            str(repo),
            json.dumps({}),
            "custom:anvil",
            "",
        ),
        (
            "sess-bill-custom-openai",
            str(repo),
            json.dumps({}),
            "custom:openai",
            "",
        ),
        (
            "sess-no-cwd",
            "",
            json.dumps({}),
            "",
            "",
        ),
    ]
    db.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?, ?)", rows)
    db.commit()
    db.close()

    plugin_dir = tmp_path / "hermes-v140"
    cpi.install_context_pack("hermes", target_dir=plugin_dir, confirm=True)

    # Manifest version is 1.4.0.
    manifest = (plugin_dir / "plugin.yaml").read_text(encoding="utf-8")
    assert 'version: "1.4.0"' in manifest

    # Zero private `agent.*` imports in generated __init__.py.
    source = (plugin_dir / "__init__.py").read_text(encoding="utf-8")
    assert "from agent." not in source
    assert "import agent." not in source
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("agent.") and alias.name != "agent", alias.name
        elif isinstance(node, ast.ImportFrom):
            mod_name = node.module or ""
            assert not mod_name.startswith("agent.") and mod_name != "agent", mod_name

    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.delenv("HERMES_INFERENCE_PROVIDER", raising=False)
    monkeypatch.delenv("TERMINAL_CWD", raising=False)

    mod = _load_module_from_path("test_hermes_ctx_pack_v140", plugin_dir / "__init__.py")
    monkeypatch.setattr(
        mod,
        "_load_hermes_yaml_config",
        lambda: {"providers": {"anvil": {"base_url": "http://127.0.0.1:8000/v1"}}},
    )
    cfg = {"allowedProviders": ["anvil"]}

    # custom:anvil allowed with or without base_url, explicit provider, billing_provider, or env.
    assert mod.is_allowed_model("m", "custom:anvil", cfg)[0] is True
    assert mod.is_allowed_model("m", "", cfg, session_id="sess-custom-anvil-url")[0] is True
    assert mod.is_allowed_model("m", "", cfg, session_id="sess-custom-anvil-no-url")[0] is True
    assert mod.is_allowed_model("m", "", cfg, session_id="sess-bill-custom-anvil")[0] is True
    assert mod.is_allowed_model("m", "", cfg, session_id="sess-custom-openai-anvil-url")[0] is True

    # custom:openai rejected with non-Anvil or absent base_url (even when billing_provider/env is anvil).
    assert mod.is_allowed_model("m", "custom:openai", cfg)[:2] == (False, "non_anvil_provider")
    assert mod.is_allowed_model("m", "", cfg, session_id="sess-custom-openai-other-url")[:2] == (
        False,
        "non_anvil_provider",
    )
    assert mod.is_allowed_model("m", "", cfg, session_id="sess-bill-custom-openai")[:2] == (
        False,
        "non_anvil_provider",
    )
    monkeypatch.setenv("HERMES_INFERENCE_PROVIDER", "anvil")
    assert mod.is_allowed_model("m", "", cfg, session_id="sess-custom-openai-no-url")[:2] == (
        False,
        "non_anvil_provider",
    )

    # HERMES_INFERENCE_PROVIDER normalization.
    monkeypatch.setenv("HERMES_INFERENCE_PROVIDER", "custom:anvil")
    assert mod.is_allowed_model("m", "", cfg)[0] is True
    monkeypatch.setenv("HERMES_INFERENCE_PROVIDER", "custom:openai")
    assert mod.is_allowed_model("m", "", cfg)[:2] == (False, "non_anvil_provider")
    monkeypatch.delenv("HERMES_INFERENCE_PROVIDER", raising=False)

    # Qualified model strings and config.yaml provider/alias/default normalization.
    assert mod.is_allowed_model("custom:anvil/any-model", "", cfg)[0] is True
    assert mod.is_allowed_model("custom:openai/any-model", "", cfg)[:2] == (
        False,
        "non_anvil_provider",
    )
    monkeypatch.setattr(
        mod,
        "_load_hermes_yaml_config",
        lambda: {
            "model": {"provider": "custom:anvil", "aliases": {"fast": "custom:anvil/llm.primary"}},
            "providers": {
                "custom:anvil": {
                    "base_url": "http://127.0.0.1:8000/v1",
                    "models": {"llm.secondary": {}},
                }
            },
        },
    )
    assert mod.is_allowed_model("fast", "", cfg)[0] is True
    assert mod.is_allowed_model("llm.secondary", "", cfg)[0] is True
    assert mod.is_allowed_model("unlisted-model", "", cfg)[0] is True
    assert mod.is_allowed_model("m", "", cfg, session_id="sess-custom-openai-anvil-url")[0] is True

    # _resolve_cwd reads state.db sessions.cwd without agent.runtime_cwd, then TERMINAL_CWD, then os.getcwd().
    assert mod._resolve_cwd("sess-custom-anvil-url") == str(repo)
    fallback_dir = tmp_path / "fallback-cwd"
    fallback_dir.mkdir()
    monkeypatch.setenv("TERMINAL_CWD", str(fallback_dir))
    assert mod._resolve_cwd("sess-no-cwd") == str(fallback_dir)
    assert mod._resolve_cwd("") == str(fallback_dir)

