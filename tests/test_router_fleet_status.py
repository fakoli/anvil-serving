"""`router fleet-status` — is every configured capability actually served?

Feature 3 of docs/STRATEGY-MAKE-DIVERGENCE-LOUD.md. On 2026-08-08 the router
advertised three voice/audio routes whose backing serves had been off for hours
and no surface reported it.
"""
import json
import subprocess
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from anvil_serving import router_manage
from anvil_serving.router import config as router_config


def _config(tmp_path, body):
    path = tmp_path / "router.toml"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return router_config.load(str(path))


_TWO_TIERS = """
    [router]
    [[router.tiers]]
    id = "primary-local"
    base_url = "http://127.0.0.1:30002/v1"
    model = "m-primary"
    dialect = "openai"
    context_limit = 4096
    privacy = "local"
    tool_support = true
    auth_env = "ANVIL_PRIMARY_LOCAL_KEY"
    health_path = "/health"

    [[router.tiers]]
    id = "omni-local"
    base_url = "http://127.0.0.1:30003/v1"
    model = "m-omni"
    dialect = "openai"
    context_limit = 4096
    privacy = "local"
    tool_support = true
    auth_env = "ANVIL_OMNI_LOCAL_KEY"
    health_path = "/health"

    [router.model_routes]
    llm.primary = "primary-local"
    vision.ocr = "omni-local"
"""


def _probe_map(mapping, default=(False, "URLError")):
    def _probe(url, timeout=4.0):
        for fragment, result in mapping.items():
            if fragment in url:
                return result
        return default
    return _probe


def test_authenticated_endpoint_counts_as_reachable(tmp_path):
    # A 401 means something IS serving and is asking for a token. Treating it
    # as down would report every authenticated tier as broken.
    config = _config(tmp_path, _TWO_TIERS)
    report = router_manage.fleet_status(
        config, _probe=_probe_map({":30002": (True, "HTTP 401"),
                                   ":30003": (True, "HTTP 200")}))
    assert report["unreachable_aliases"] == []


def test_localhost_is_not_substituted(tmp_path):
    # CLAUDE.md: 127.0.0.1 is host-relative; `localhost` must never appear.
    config = _config(tmp_path, _TWO_TIERS.replace(
        "http://127.0.0.1:30002/v1", "http://host.docker.internal:30002/v1"))
    urls = []
    router_manage.fleet_status(
        config, _probe=lambda u, timeout=4.0: (urls.append(u), (True, "ok"))[1])
    assert all("localhost" not in u for u in urls)


def test_realtime_routes_use_their_configured_token_free_health_path(tmp_path):
    config = _config(tmp_path, _TWO_TIERS + """
        [[router.realtime_routes]]
        id = "voice-proxy"
        base_url = "http://127.0.0.1:30111/proxy/v1/"
        health_path = "/ready"
        default = true

        [[router.realtime_routes]]
        id = "voice-down"
        base_url = "http://127.0.0.1:30112/v1"
        health_path = "/not-ready"
    """)
    urls = []

    def probe(url, timeout=4.0):
        urls.append((url, timeout))
        return True, "HTTP 200"

    def realtime_probe(url, timeout=4.0):
        urls.append((url, timeout))
        return (
            url.endswith("/ready"),
            "HTTP 200" if url.endswith("/ready") else "HTTP 503",
        )

    report = router_manage.fleet_status(
        config,
        timeout=0.25,
        _probe=probe,
        _realtime_probe=realtime_probe,
    )

    rows = {row["name"]: row for row in report["rows"] if row["kind"] == "realtime"}
    assert rows["voice-proxy"]["reachable"] is True
    assert rows["voice-down"]["reachable"] is False
    assert rows["voice-down"]["detail"] == "HTTP 503"
    assert rows["voice-down"]["failure_class"] == "health_http_not_ready"
    assert report["unreachable"] == 1
    assert report["unreachable_aliases"] == []
    assert urls == [
        ("http://127.0.0.1:30002/health", 0.25),
        ("http://127.0.0.1:30003/health", 0.25),
        ("http://127.0.0.1:30111/ready", 0.25),
        ("http://127.0.0.1:30112/not-ready", 0.25),
    ]


@pytest.mark.parametrize("status", [302, 401, 503])
def test_realtime_probe_requires_the_relay_health_status(monkeypatch, status):
    monkeypatch.setattr(router_manage, "probe_realtime_health", lambda url, timeout: status)

    assert router_manage._probe_realtime_endpoint("http://127.0.0.1:30111/ready", 0.25) == (
        False, "HTTP %s" % status,
    )


def test_cmd_exits_nonzero_only_for_unreachable_aliases(tmp_path, capsys):
    path = tmp_path / "router.toml"
    path.write_text(textwrap.dedent(_TWO_TIERS), encoding="utf-8")

    rc = router_manage.cmd_fleet_status(
        str(path), _probe=_probe_map({":30002": (True, "HTTP 200"),
                                      ":30003": (True, "HTTP 200")}))
    assert rc == 0
    assert "0 unreachable" in capsys.readouterr().out

    rc = router_manage.cmd_fleet_status(
        str(path), _probe=_probe_map({":30002": (True, "HTTP 200")}))
    assert rc == 1
    assert "vision.ocr" in capsys.readouterr().out


def test_configured_fleet_status_executes_inside_router_with_stdin(tmp_path):
    path = tmp_path / "candidate-router.toml"
    path.write_text(textwrap.dedent(_TWO_TIERS), encoding="utf-8")
    nested = {
        "rows": [{
            "kind": "alias",
            "name": "llm.primary",
            "target": "primary-local",
            "host": "100.64.0.10",
            "endpoint": "http://100.64.0.10:30002/health",
            "endpoint_kind": "host-relative-loopback",
            "probe_perspective": "router-runtime",
            "reachable": True,
            "detail": "HTTP 200",
            "failure_class": None,
        }],
        "checked": 1,
        "unreachable": 0,
        "perspective_mismatches": 0,
        "unreachable_aliases": [],
        "evidence_source": "configured-file",
        "probe_perspective": "router-runtime",
    }
    seen = []

    def _run(argv, **kwargs):
        seen.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, json.dumps(nested), "")

    report = router_manage.configured_fleet_status(str(path), _run=_run)

    argv, kwargs = seen[0]
    assert argv[:4] == ["docker", "exec", "-i", "anvil-router"]
    assert "runtime_fleet_status" in argv[6]
    assert "router_manage.main" not in argv[6]
    assert str(path) not in argv
    assert kwargs["input"].replace("\r\n", "\n") == textwrap.dedent(_TWO_TIERS)
    assert report["evidence_source"] == "configured-file"
    assert report["probe_perspective"] == "router-runtime"
    assert len(report["config_sha256"]) == 64
    assert "host" not in report["rows"][0]
    assert "endpoint" not in report["rows"][0]


def test_installed_fleet_status_has_a_bounded_total_timeout():
    seen = {}

    def _run(argv, **kwargs):
        seen.update(kwargs)
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    with pytest.raises(ValueError, match="total timeout"):
        router_manage.installed_fleet_status(timeout=4, _run=_run)

    assert seen["timeout"] == 266.0


@pytest.mark.parametrize("timeout", [0, -1, 61, True, "4"])
def test_cmd_rejects_unbounded_probe_timeout(timeout, capsys):
    assert router_manage.cmd_fleet_status("ignored.toml", timeout=timeout) == 2
    assert "probe timeout" in capsys.readouterr().err


_REDIRECT_TIERS = """
    [router]
    [[router.tiers]]
    id = "primary-local"
    base_url = "http://127.0.0.1:30002/v1"
    model = "m-primary"
    dialect = "openai"
    context_limit = 4096
    privacy = "local"
    tool_support = true
    auth_env = "ANVIL_PRIMARY_LOCAL_KEY"
    health_path = "/health"

    [[router.tiers]]
    id = "secondary-local"
    base_url = "http://127.0.0.1:30004/v1"
    model = "m-secondary"
    dialect = "openai"
    context_limit = 4096
    privacy = "local"
    tool_support = true
    auth_env = "ANVIL_SECONDARY_LOCAL_KEY"
    health_path = "/health"

    [router.model_routes]
    llm.primary = "primary-local"
    llm.secondary = "secondary-local"

    [router.unavailable_redirects]
    llm.secondary = "llm.primary"
"""


@pytest.mark.parametrize(
    ("status", "expected_reachable"),
    [
        (200, True),
        (401, True),
        (403, True),
        (502, False),
        (503, False),
        (500, False),
        (404, False),
    ],
)
def test_probe_endpoint_http_statuses_over_loopback(status, expected_reachable):
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status)
            self.end_headers()

        def log_message(self, format, *args):  # noqa: A002 - BaseHTTPRequestHandler API
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = "http://127.0.0.1:%d/health" % server.server_port
        assert router_manage._probe_endpoint(url, timeout=2.0) == (
            expected_reachable,
            "HTTP %s" % status,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_http_502_sets_health_http_not_ready_for_all_kinds(tmp_path):
    config = _config(tmp_path, _TWO_TIERS + """
        [[router.purpose_models]]
        id = "embed-local"
        kind = "embedding"
        model = "m-embed"
        base_url = "http://127.0.0.1:30005/v1"

        [[router.audio_routes]]
        id = "tts-local"
        purpose = "tts"
        model = "m-tts"
        base_url = "http://127.0.0.1:30006/v1"
        source_sample_rate = 24000
    """)
    report = router_manage.fleet_status(
        config,
        _probe=_probe_map({
            ":30002": (False, "HTTP 502"),
            ":30003": (True, "HTTP 200"),
            ":30005": (False, "HTTP 502"),
            ":30006": (False, "HTTP 502"),
        }),
    )
    rows = {(row["kind"], row["name"]): row for row in report["rows"]}
    for key in [
        ("alias", "llm.primary"),
        ("purpose", "embed-local"),
        ("audio", "tts-local"),
    ]:
        assert rows[key]["reachable"] is False
        assert rows[key]["detail"] == "HTTP 502"
        assert rows[key]["failure_class"] == "health_http_not_ready"
    assert report["unreachable_aliases"] == ["llm.primary"]
    assert report["unserved_aliases"] == ["llm.primary"]
    assert report["redirected_aliases"] == {}


def test_unavailable_redirect_healthy_fallback_passes(tmp_path, capsys):
    path = tmp_path / "router.toml"
    path.write_text(textwrap.dedent(_REDIRECT_TIERS), encoding="utf-8")
    config = router_config.load(str(path))
    probe = _probe_map({
        ":30002": (True, "HTTP 200"),
        ":30004": (False, "HTTP 502"),
    })

    report = router_manage.fleet_status(config, _probe=probe)
    rows = {row["name"]: row for row in report["rows"]}
    assert rows["llm.secondary"]["reachable"] is False
    assert rows["llm.secondary"]["failure_class"] == "health_http_not_ready"
    assert rows["llm.secondary"]["redirect_target"] == "llm.primary"
    assert rows["llm.secondary"]["redirect_reachable"] is True
    assert report["unreachable_aliases"] == ["llm.secondary"]
    assert report["redirected_aliases"] == {"llm.secondary": "llm.primary"}
    assert report["unserved_aliases"] == []

    rc = router_manage.cmd_fleet_status(str(path), _probe=probe)
    out = capsys.readouterr().out
    assert rc == 0
    assert "-> redirect llm.primary" in out
    assert "redirected aliases (healthy fallback): llm.secondary -> llm.primary" in out

    rc_json = router_manage.cmd_fleet_status(str(path), as_json=True, _probe=probe)
    payload = json.loads(capsys.readouterr().out)
    assert rc_json == 0
    assert payload["redirected_aliases"] == {"llm.secondary": "llm.primary"}
    assert payload["unserved_aliases"] == []


def test_unavailable_redirect_down_target_fails(tmp_path, capsys):
    path = tmp_path / "router.toml"
    path.write_text(textwrap.dedent(_REDIRECT_TIERS), encoding="utf-8")
    config = router_config.load(str(path))
    probe = _probe_map({
        ":30002": (False, "HTTP 502"),
        ":30004": (False, "HTTP 502"),
    })

    report = router_manage.fleet_status(config, _probe=probe)
    rows = {row["name"]: row for row in report["rows"]}
    assert rows["llm.secondary"]["redirect_target"] == "llm.primary"
    assert rows["llm.secondary"]["redirect_reachable"] is False
    assert report["redirected_aliases"] == {}
    assert report["unserved_aliases"] == ["llm.primary", "llm.secondary"]

    rc = router_manage.cmd_fleet_status(str(path), _probe=probe)
    out = capsys.readouterr().out
    assert rc == 1
    assert "-> redirect llm.primary (UNAVAILABLE)" in out
    assert "aliases with no reachable backing serve: llm.primary, llm.secondary" in out


_REPLICA_REDIRECT_TIERS = """
    [router]
    [[router.tiers]]
    id = "primary-local"
    model = "m-primary"
    dialect = "openai"
    context_limit = 4096
    privacy = "local"
    tool_support = true
    auth_env = "ANVIL_PRIMARY_KEY"
    health_path = "/health"
    model_identity = true
    replicas = [
      { id = "member-a", base_url = "http://127.0.0.1:30011/v1", host_id = "host-a", resource_id = "gpu-a", qualification_ref = "qualification:a" },
      { id = "member-b", base_url = "http://127.0.0.1:30012/v1", host_id = "host-a", resource_id = "gpu-b", qualification_ref = "qualification:b" },
    ]
    replica_identity = { model_revision = "rev-1", engine_version = "eng-1", image_digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", config_fingerprint = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" }

    [[router.tiers]]
    id = "secondary-local"
    base_url = "http://127.0.0.1:30013/v1"
    model = "m-secondary"
    dialect = "openai"
    context_limit = 4096
    privacy = "local"
    tool_support = true
    auth_env = "ANVIL_SECONDARY_KEY"
    health_path = "/health"

    [router.model_routes]
    llm.primary = "primary-local"
    llm.secondary = "secondary-local"

    [router.unavailable_redirects.llm]
    secondary = "llm.primary"
"""


def test_unavailable_redirect_to_replica_tier_checks_members(tmp_path, capsys):
    path = tmp_path / "router.toml"
    path.write_text(textwrap.dedent(_REPLICA_REDIRECT_TIERS), encoding="utf-8")
    config = router_config.load(str(path))

    # One healthy replica member makes the redirect target reachable.
    partial_probe = _probe_map({
        ":30011": (True, "HTTP 200"),
        ":30012": (False, "URLError"),
        ":30013": (False, "HTTP 502"),
    })
    report = router_manage.fleet_status(config, _probe=partial_probe)
    rows = {row["name"]: row for row in report["rows"]}
    assert rows["llm.primary"]["reachable"] is True
    assert rows["llm.primary"]["detail"] == "1/2 replicas ok (HTTP 200)"
    assert rows["llm.secondary"]["reachable"] is False
    assert rows["llm.secondary"]["redirect_target"] == "llm.primary"
    assert rows["llm.secondary"]["redirect_reachable"] is True
    assert report["redirected_aliases"] == {"llm.secondary": "llm.primary"}
    assert report["unserved_aliases"] == []
    assert router_manage.cmd_fleet_status(str(path), _probe=partial_probe) == 0
    assert "redirected aliases (healthy fallback): llm.secondary -> llm.primary" in capsys.readouterr().out

    # All replica members failing with HTTP 502 marks both aliases unserved.
    down_probe = _probe_map({
        ":30011": (False, "HTTP 502"),
        ":30012": (False, "HTTP 502"),
        ":30013": (False, "HTTP 502"),
    })
    down_report = router_manage.fleet_status(config, _probe=down_probe)
    down_rows = {row["name"]: row for row in down_report["rows"]}
    assert down_rows["llm.primary"]["reachable"] is False
    assert down_rows["llm.primary"]["failure_class"] == "health_http_not_ready"
    assert down_report["redirected_aliases"] == {}
    assert down_report["unserved_aliases"] == ["llm.primary", "llm.secondary"]
    assert router_manage.cmd_fleet_status(str(path), _probe=down_probe) == 1


def test_decode_fleet_report_normalizes_legacy_350_payload():
    legacy = {
        "rows": [
            {
                "kind": "alias",
                "name": "llm.primary",
                "target": "primary-local",
                "endpoint_kind": "loopback",
                "probe_perspective": "router-runtime",
                "reachable": True,
                "detail": "HTTP 200",
                "failure_class": None,
            },
            {
                "kind": "alias",
                "name": "llm.secondary",
                "target": "secondary-local",
                "endpoint_kind": "dns",
                "probe_perspective": "router-runtime",
                "reachable": True,
                "detail": "HTTP 502",
                "failure_class": None,
            },
            {
                "kind": "alias",
                "name": "llm.auth",
                "target": "auth-local",
                "endpoint_kind": "loopback",
                "probe_perspective": "router-runtime",
                "reachable": True,
                "detail": "HTTP 401",
                "failure_class": None,
            },
            {
                "kind": "alias",
                "name": "llm.voice",
                "target": "voice-local",
                "endpoint_kind": "private-network",
                "probe_perspective": "router-runtime",
                "reachable": False,
                "detail": "URLError",
                "failure_class": "transport_unreachable",
            },
            {
                "kind": "realtime",
                "name": "voice-relay",
                "target": "realtime",
                "endpoint_kind": "loopback",
                "probe_perspective": "router-runtime",
                "reachable": False,
                "detail": "HTTP 401",
                "failure_class": "health_http_not_ready",
            },
        ],
        "checked": 5,
        "unreachable": 2,
        "unreachable_aliases": ["llm.voice"],
        "perspective_mismatches": 0,
        "_unavailable_redirects": {"llm.secondary": "llm.primary"},
    }
    report = router_manage._decode_fleet_report(json.dumps(legacy))
    assert "_unavailable_redirects" not in report
    rows = {r["name"]: r for r in report["rows"]}
    assert rows["llm.primary"]["reachable"] is True
    assert rows["llm.auth"]["reachable"] is True
    assert rows["voice-relay"]["reachable"] is False
    assert rows["llm.secondary"]["reachable"] is False
    assert rows["llm.secondary"]["failure_class"] == "health_http_not_ready"
    assert rows["llm.secondary"]["redirect_target"] == "llm.primary"
    assert rows["llm.secondary"]["redirect_reachable"] is True
    assert report["unreachable"] == 3
    assert report["unreachable_aliases"] == ["llm.secondary", "llm.voice"]
    assert report["redirected_aliases"] == {"llm.secondary": "llm.primary"}
    assert report["unserved_aliases"] == ["llm.voice"]


def test_decode_fleet_report_legacy_down_redirect_target_stays_unserved():
    legacy = {
        "rows": [
            {
                "kind": "alias",
                "name": "llm.primary",
                "target": "primary-local",
                "endpoint_kind": "loopback",
                "probe_perspective": "router-runtime",
                "reachable": True,
                "detail": "HTTP 503",
                "failure_class": None,
            },
            {
                "kind": "alias",
                "name": "llm.secondary",
                "target": "secondary-local",
                "endpoint_kind": "dns",
                "probe_perspective": "router-runtime",
                "reachable": True,
                "detail": "HTTP 502",
                "failure_class": None,
            },
        ],
        "checked": 2,
        "unreachable": 0,
        "unreachable_aliases": [],
        "_unavailable_redirects": {"llm.secondary": "llm.primary"},
    }
    report = router_manage._decode_fleet_report(json.dumps(legacy))
    rows = {r["name"]: r for r in report["rows"]}
    assert rows["llm.secondary"]["redirect_target"] == "llm.primary"
    assert rows["llm.secondary"]["redirect_reachable"] is False
    assert report["redirected_aliases"] == {}
    assert report["unserved_aliases"] == ["llm.primary", "llm.secondary"]
