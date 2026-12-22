import json
import os
import secrets
import time

import pytest

from anvil_serving.router import context_compare


pytestmark = pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "O_NOFOLLOW"), reason="protected local files required"
)


def setup_config(tmp_path):
    access = tmp_path / "access"
    access.write_text("a" * 32)
    access.chmod(0o600)
    env = tmp_path / "router-env"
    env.write_text("ANVIL_ROUTER_TOKEN=" + secrets.token_urlsafe(36) + "\n")
    env.chmod(0o600)
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "listen_port": 12001,
                "router_port": 12002,
                "counter_port": 12003,
                "expires": int(time.time()) + 300,
                "access_file": str(access),
                "router_env_file": str(env),
                "alias": "test",
                "collections": {"sample": {"revision": "a" * 40}},
            }
        )
    )
    config.chmod(0o600)
    return config


def test_preview_makes_no_requests(tmp_path, monkeypatch, capsys):
    config = setup_config(tmp_path)
    monkeypatch.setattr(
        context_compare, "_request", lambda *args: pytest.fail("request in preview")
    )
    assert (
        context_compare.main(
            ["--config", str(config), "--collection", "sample", "--question", "hello"]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["applied"] is False


def test_confirm_sends_three_explicit_requests_and_redacts(tmp_path, monkeypatch, capsys):
    config = setup_config(tmp_path)
    calls = []

    def request(port, path, body, token):
        calls.append((port, path, json.loads(body), token))
        return {
            "choices": [
                {"message": {"content": "visible", "reasoning_content": "private reasoning"}}
            ],
            "usage": {"prompt_tokens": 4, "completion_tokens": 5, "other": "secret"},
        }

    monkeypatch.setattr(context_compare, "_request", request)
    assert (
        context_compare.main(
            ["--config", str(config), "--collection", "sample", "--question", "hello", "--confirm"]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "secret" not in out and "private reasoning" not in out and "a" * 32 not in out
    assert [c[0] for c in calls] == [12002, 12001, 12001]
    assert [c[2].get("strategy") for c in calls] == [None, "v1", "v3"]
    assert all((c[2].get("chat") or c[2])["max_tokens"] == 32768 for c in calls)
    assert (
        calls[0][3] == context_compare._upstream_secret(json.loads(config.read_text()))
        and calls[1][3] == "a" * 32
    )


def test_failure_is_generic_and_does_not_retry(tmp_path, monkeypatch, capsys):
    config = setup_config(tmp_path)
    calls = []

    def fail(*args):
        calls.append(args)
        raise RuntimeError("secret-router-token")

    monkeypatch.setattr(context_compare, "_request", fail)
    assert (
        context_compare.main(
            ["--config", str(config), "--collection", "sample", "--question", "hello", "--confirm"]
        )
        == 1
    )
    assert len(calls) == 1
    assert "secret-router-token" not in capsys.readouterr().err


def test_section_candidate_preview(tmp_path, capsys):
    config = setup_config(tmp_path)
    assert (
        context_compare.main(
            [
                "--config",
                str(config),
                "--collection",
                "sample",
                "--question",
                "test",
                "--candidate",
                "v4",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["strategies"] == ["incumbent", "v1", "v4"]
