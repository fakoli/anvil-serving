from __future__ import annotations

import os

import pytest

from anvil_serving import mcp
from anvil_serving.control_plane.mcp.errors import ToolError
from anvil_serving.control_plane.mcp.node_bridge import run_node_bridge
from anvil_serving.control_plane.mcp.stdio import parse_main_args


def test_packaged_bridge_launcher_reads_file_token_only_into_child_environment(
    tmp_path,
    monkeypatch,
):
    token = "file-controller-secret"
    auth_file = tmp_path / "controller.token"
    auth_file.write_text(token + "\n", encoding="utf-8")
    monkeypatch.delenv("ANVIL_MCP_CONTROLLER_TOKEN", raising=False)
    monkeypatch.setattr(
        "anvil_serving.control_plane.mcp.node_bridge.resolve_controller_token_file",
        lambda value: token if value == str(auth_file) else pytest.fail("wrong auth file"),
    )
    seen = {}

    def call(argv, *, env):
        seen["argv"] = argv
        seen["env"] = env
        return 8

    result = run_node_bridge(
        "http://127.0.0.1:8765",
        "",
        "0.17.0",
        auth_file=str(auth_file),
        replace_process=False,
        which=lambda _name: "/opt/homebrew/bin/node",
        call=call,
    )

    assert result == 8
    assert "file-controller-secret" not in "\0".join(seen["argv"])
    assert seen["argv"][seen["argv"].index("--auth-env") + 1] == "ANVIL_MCP_CONTROLLER_TOKEN"
    assert seen["env"]["ANVIL_MCP_CONTROLLER_TOKEN"] == token
    assert "ANVIL_MCP_CONTROLLER_TOKEN" not in os.environ


@pytest.mark.parametrize(
    "contents",
    ["", "must-not-leak\nsecond", b"\xff", "x" * 4097],
)
def test_packaged_bridge_launcher_rejects_malformed_auth_file(tmp_path, contents):
    auth_file = tmp_path / "controller.token"
    if isinstance(contents, bytes):
        auth_file.write_bytes(contents)
    else:
        auth_file.write_text(contents, encoding="utf-8")

    with pytest.raises(ToolError) as exc:
        run_node_bridge(
            "http://127.0.0.1:8765",
            "",
            "0.17.0",
            auth_file=str(auth_file),
            replace_process=False,
            which=lambda _name: "/opt/homebrew/bin/node",
        )

    assert exc.value.code == "bad_auth_file"
    assert "must-not-leak" not in exc.value.message


def test_mcp_proxy_arguments_preserve_env_mode_and_accept_auth_file():
    assert parse_main_args([]) == ("", "", "", None, False)
    assert parse_main_args(["--list-tools"]) == ("", "", "", None, True)
    assert parse_main_args(
        [
            "--controller-url",
            "http://127.0.0.1:8765",
            "--auth-env",
            "ANVIL_CONTROLLER_TOKEN",
        ]
    ) == (
        "http://127.0.0.1:8765",
        "ANVIL_CONTROLLER_TOKEN",
        "",
        None,
        False,
    )
    assert parse_main_args(
        [
            "--controller-url",
            "http://127.0.0.1:8765",
            "--auth-env",
            "ANVIL_CONTROLLER_TOKEN",
            "--server-version-policy",
            "strict",
        ]
    ) == (
        "http://127.0.0.1:8765",
        "ANVIL_CONTROLLER_TOKEN",
        "",
        "strict",
        False,
    )


def test_mcp_proxy_arguments_require_one_auth_source():
    with pytest.raises(SystemExit):
        parse_main_args(
            [
                "--controller-url",
                "http://127.0.0.1:8765",
                "--auth-env",
                "ANVIL_CONTROLLER_TOKEN",
                "--auth-file",
                "C:/private/controller.token",
            ]
        )
    with pytest.raises(SystemExit):
        parse_main_args(["--controller-url", "http://127.0.0.1:8765"])
    assert parse_main_args(
        [
            "--controller-url",
            "http://127.0.0.1:8765",
            "--auth-file",
            "C:/private/controller.token",
        ]
    ) == (
        "http://127.0.0.1:8765",
        "",
        "C:/private/controller.token",
        None,
        False,
    )


def test_mcp_proxy_arguments_validate_server_version_policy():
    with pytest.raises(SystemExit):
        parse_main_args(
            [
                "--controller-url",
                "http://127.0.0.1:8765",
                "--auth-env",
                "ANVIL_CONTROLLER_TOKEN",
                "--server-version-policy",
                "loose",
            ]
        )
    with pytest.raises(SystemExit):
        parse_main_args(
            [
                "--list-tools",
                "--server-version-policy",
                "any",
            ]
        )
    with pytest.raises(SystemExit):
        parse_main_args(["--server-version-policy", "any"])


def test_mcp_proxy_cli_delegates_to_packaged_bridge(tmp_path, monkeypatch):
    monkeypatch.setenv("ANVIL_CONTROLLER_TOKEN", "controller-secret")
    auth_file = tmp_path / "controller.token"
    auth_file.write_text("file-controller-secret\n", encoding="utf-8")
    monkeypatch.setattr(
        mcp,
        "resolve_controller_token_file",
        lambda value: "file-controller-secret" if value == str(auth_file) else pytest.fail("wrong auth file"),
    )
    seen = {}

    def run(
        controller_url,
        auth_env,
        version,
        *,
        auth_file="",
        server_version_policy="same-major",
    ):
        seen.update(
            controller_url=controller_url,
            auth_env=auth_env,
            auth_file=auth_file,
            version=version,
            server_version_policy=server_version_policy,
        )
        return 9

    monkeypatch.setattr(mcp, "_run_node_bridge", run)

    assert (
        mcp.main(
            [
                "--controller-url",
                "http://127.0.0.1:8765",
                "--auth-env",
                "ANVIL_CONTROLLER_TOKEN",
            ]
        )
        == 9
    )
    assert seen == {
        "controller_url": "http://127.0.0.1:8765",
        "auth_env": "ANVIL_CONTROLLER_TOKEN",
        "auth_file": "",
        "version": mcp.__version__,
        "server_version_policy": "same-major",
    }

    seen.clear()
    assert (
        mcp.main(
            [
                "--controller-url",
                "http://127.0.0.1:8765",
                "--auth-env",
                "ANVIL_CONTROLLER_TOKEN",
                "--server-version-policy",
                "strict",
            ]
        )
        == 9
    )
    assert seen["server_version_policy"] == "strict"

    seen.clear()
    assert (
        mcp.main(
            [
                "--controller-url",
                "http://127.0.0.1:8765",
                "--auth-file",
                str(auth_file),
            ]
        )
        == 9
    )
    assert seen == {
        "controller_url": "http://127.0.0.1:8765",
        "auth_env": "",
        "auth_file": str(auth_file),
        "version": mcp.__version__,
        "server_version_policy": "same-major",
    }

    seen.clear()
    assert (
        mcp.main(
            [
                "--controller-url",
                "http://127.0.0.1:8765",
                "--auth-file",
                str(auth_file),
                "--server-version-policy",
                "any",
            ]
        )
        == 9
    )
    assert seen == {
        "controller_url": "http://127.0.0.1:8765",
        "auth_env": "",
        "auth_file": str(auth_file),
        "version": mcp.__version__,
        "server_version_policy": "any",
    }


def test_packaged_bridge_launcher_passes_the_version_policy(monkeypatch):
    monkeypatch.setenv("ANVIL_CONTROLLER_TOKEN", "controller-secret")
    monkeypatch_seen = {}

    def call(argv, *, env=None):
        monkeypatch_seen["argv"] = argv
        return 7

    base = dict(
        replace_process=False,
        which=lambda _name: "/opt/homebrew/bin/node",
        call=call,
    )
    run_node_bridge(
        "http://127.0.0.1:8765",
        "ANVIL_CONTROLLER_TOKEN",
        "3.3.0",
        **base,
    )
    argv = monkeypatch_seen["argv"]
    assert argv[argv.index("--server-version-policy") + 1] == "same-major"

    run_node_bridge(
        "http://127.0.0.1:8765",
        "ANVIL_CONTROLLER_TOKEN",
        "3.3.0",
        server_version_policy="strict",
        **base,
    )
    argv = monkeypatch_seen["argv"]
    assert argv[argv.index("--server-version-policy") + 1] == "strict"


def test_packaged_bridge_launcher_rejects_an_unknown_version_policy(monkeypatch):
    monkeypatch.delenv("ANVIL_MCP_CONTROLLER_TOKEN", raising=False)
    monkeypatch.setenv("ANVIL_CONTROLLER_TOKEN", "controller-secret")
    with pytest.raises(ToolError) as exc:
        run_node_bridge(
            "http://127.0.0.1:8765",
            "ANVIL_CONTROLLER_TOKEN",
            "3.3.0",
            server_version_policy="loose",
            replace_process=False,
            which=lambda _name: "/opt/homebrew/bin/node",
        )
    assert exc.value.code == "bad_server_version_policy"
    assert "controller-secret" not in exc.value.message


def test_packaged_bridge_launcher_passes_policy_with_file_credentials(
    tmp_path, monkeypatch
):
    token = "file-controller-secret"
    auth_file = tmp_path / "controller.token"
    auth_file.write_text(token + "\n", encoding="utf-8")
    monkeypatch.delenv("ANVIL_MCP_CONTROLLER_TOKEN", raising=False)
    monkeypatch.setattr(
        "anvil_serving.control_plane.mcp.node_bridge.resolve_controller_token_file",
        lambda value: token if value == str(auth_file) else pytest.fail("wrong auth file"),
    )
    seen = {}

    def call(argv, *, env):
        seen["argv"] = argv
        seen["env"] = env
        return 8

    run_node_bridge(
        "http://127.0.0.1:8765",
        "",
        "3.3.0",
        auth_file=str(auth_file),
        server_version_policy="strict",
        replace_process=False,
        which=lambda _name: "/opt/homebrew/bin/node",
        call=call,
    )
    argv = seen["argv"]
    assert argv[argv.index("--server-version-policy") + 1] == "strict"
    assert token not in "\0".join(argv)
    assert seen["env"]["ANVIL_MCP_CONTROLLER_TOKEN"] == token
