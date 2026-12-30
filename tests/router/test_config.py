"""Direct and qualified replica router configuration contract."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from anvil_serving.router.config import (
    ConfigError,
    load,
    load_metrics_scrape_token,
    load_server_config,
)
from tests.conftest import isolated_case


_ROOT = Path(__file__).resolve().parents[2]
_EXAMPLE = _ROOT / "configs" / "example.toml"


def _write(tmp_path, router: str) -> Path:
    for declared, name in (('/synthetic/private/keys.sqlite3', 'keys.sqlite3'),
                           ('/synthetic/private/policy.toml', 'policy.toml'),
                           ('/synthetic/protected/signer', 'signer')):
        router = router.replace(json.dumps(declared), json.dumps(str(tmp_path / name)))
    path = tmp_path / "router.toml"
    path.write_text(router, encoding="utf-8")
    return path


_ONE_TIER = """
[router]
[[router.tiers]]
id = "primary"
base_url = "http://127.0.0.1:30000/v1"
model = "primary-model"
dialect = "openai"
context_limit = 4096
privacy = "local"
tool_support = true
auth_env = "ANVIL_PRIMARY_KEY"
[router.model_routes]
llm.primary = "primary"
"""

_WEBUI_SERVER = """
[server]
auth_env = "SYNTHETIC_ROUTER_AUTH"
api_keys_path = "/synthetic/private/keys.sqlite3"
authorization_policy_path = "/synthetic/private/policy.toml"
[[server.webui_identity]]
credential_id = "webui_service"
credential_kind = "device_key"
instance = "webui:synthetic"
signer_env = "SYNTHETIC_WEBUI_SIGNER"
"""


_WEBUI_PROFILE_BAD_CONFIGURATION_IS_CLOSED_AND_REDACTED_CASES = [
    ('credential_id = "webui_service"', 'credential_id = "_legacy"'),
    ('credential_id = "webui_service"', 'credential_id = "secret marker"'),
    ('credential_kind = "device_key"', 'credential_kind = "human"'),
    ('instance = "webui:synthetic"', 'instance = ""'),
    ('instance = "webui:synthetic"', 'instance = true'),
    ('signer_env = "SYNTHETIC_WEBUI_SIGNER"', ''),
    ('signer_env = "SYNTHETIC_WEBUI_SIGNER"', 'signer_env = "secret marker"'),
    ('signer_env = "SYNTHETIC_WEBUI_SIGNER"', 'signer_env = 32'),
    ('signer_env = "SYNTHETIC_WEBUI_SIGNER"', 'signer_file = "relative"'),
    ('signer_env = "SYNTHETIC_WEBUI_SIGNER"', 'signer_file = "/synthetic/file"\nsigner_env = "SYNTHETIC_WEBUI_SIGNER"'),
    ('signer_env = "SYNTHETIC_WEBUI_SIGNER"', 'signer_env = "SYNTHETIC_ROUTER_AUTH"'),
    ('signer_env = "SYNTHETIC_WEBUI_SIGNER"', 'signer_env = "AKIAABCDEFGHIJKLMNOP"'),
    ('signer_env = "SYNTHETIC_WEBUI_SIGNER"', 'signer_env = "SYNTHETIC_WEBUI_SIGNER"\nissuer = "secret marker"'),
    ('signer_env = "SYNTHETIC_WEBUI_SIGNER"', 'signer_env = "SYNTHETIC_WEBUI_SIGNER"\nrequire_user = false'),
    ('signer_env = "SYNTHETIC_WEBUI_SIGNER"', 'signer_env = "SYNTHETIC_WEBUI_SIGNER"\nclock_skew_seconds = -1'),
    ('signer_env = "SYNTHETIC_WEBUI_SIGNER"', 'signer_env = "SYNTHETIC_WEBUI_SIGNER"\nclock_skew_seconds = 31'),
    ('signer_env = "SYNTHETIC_WEBUI_SIGNER"', 'signer_env = "SYNTHETIC_WEBUI_SIGNER"\nclock_skew_seconds = true'),
    ('signer_env = "SYNTHETIC_WEBUI_SIGNER"', 'signer_env = "SYNTHETIC_WEBUI_SIGNER"\nclock_skew_seconds = 1.0'),
    ('signer_env = "SYNTHETIC_WEBUI_SIGNER"', 'signer_env = "SYNTHETIC_WEBUI_SIGNER"\nsecret_marker = "private"'),
    ('api_keys_path = "/synthetic/private/keys.sqlite3"', ''),
]


def test_webui_profile_bad_configuration_is_closed_and_redacted(subtests, tmp_path, monkeypatch):
    for index, (before, after) in enumerate(_WEBUI_PROFILE_BAD_CONFIGURATION_IS_CLOSED_AND_REDACTED_CASES):
        with (
            subtests.test(before=before, after=after),
            isolated_case(tmp_path, monkeypatch, index) as (case, mp),
        ):
            _webui_profile_bad_configuration_is_closed_and_redacted(tmp_path=case, before=before, after=after)


def _webui_profile_bad_configuration_is_closed_and_redacted(tmp_path, before, after):
    with pytest.raises(ConfigError) as caught:
        load_server_config(_write(tmp_path, _WEBUI_SERVER.replace(before, after)))
    assert str(caught.value) == "invalid [server].webui_identity profile"


def test_webui_scope_profile_requires_existing_authorization_config(tmp_path):
    body = _WEBUI_SERVER.replace('credential_kind = "device_key"', 'credential_kind = "configured_scope"')
    assert load_server_config(_write(tmp_path, body)).webui_identity[0].credential_kind == "configured_scope"
    with pytest.raises(ConfigError, match=r"invalid \[server\].webui_identity profile"):
        load_server_config(_write(tmp_path, body.replace('authorization_policy_path = "/synthetic/private/policy.toml"', '')))


def test_webui_profile_list_count_and_disabled_auth_fail_closed(tmp_path):
    repeated = _WEBUI_SERVER + ('\n[[server.webui_identity]]' +
                               _WEBUI_SERVER.split('[[server.webui_identity]]')[1]) * 32
    with pytest.raises(ConfigError, match=r"invalid \[server\].webui_identity profile"):
        load_server_config(_write(tmp_path, repeated))
    with pytest.raises(ConfigError, match=r"invalid \[server\].webui_identity profile"):
        body = _WEBUI_SERVER.replace('auth_env = "SYNTHETIC_ROUTER_AUTH"', '').replace(
            'api_keys_path = "/synthetic/private/keys.sqlite3"', '').replace(
            'authorization_policy_path = "/synthetic/private/policy.toml"', '')
        load_server_config(_write(tmp_path, body))

_REPLICA_TIER = """
[router]
[[router.tiers]]
id = "primary"
model = "primary-model"
dialect = "openai"
context_limit = 4096
privacy = "local"
tool_support = true
auth_env = "ANVIL_PRIMARY_KEY"
health_path = "/health"
model_identity = true
replicas = [
  { id = "member-a", base_url = "http://127.0.0.1:30000/v1", host_id = "host-a", resource_id = "gpu-a", qualification_ref = "qualification:primary-a" },
  { id = "member-b", base_url = "http://127.0.0.1:30001/v1", host_id = "host-a", resource_id = "gpu-b", qualification_ref = "qualification:primary-b" },
]
replica_identity = { model_revision = "revision-1", engine_version = "engine-1.0", image_digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", config_fingerprint = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" }
[router.model_routes]
llm.primary = "primary"
"""


def test_model_route_cannot_target_unknown_or_cloud_tier(tmp_path):
    unknown = _ONE_TIER.replace('llm.primary = "primary"', 'llm.primary = "missing"')
    with pytest.raises(ConfigError, match="unknown tier"):
        load(_write(tmp_path, unknown))

    cloud = _ONE_TIER.replace('privacy = "local"', 'privacy = "cloud"')
    with pytest.raises(ConfigError, match="privacy.*not in"):
        load(_write(tmp_path, cloud))


def test_replica_unknown_member_keys_and_shared_identity_requirements(tmp_path):
    unknown = _REPLICA_TIER.replace(
        'qualification_ref = "qualification:primary-a"',
        'qualification_ref = "qualification:primary-a", unexpected_ceiling = 1',
    )
    with pytest.raises(ConfigError, match="replica member contains unknown"):
        load(_write(tmp_path, unknown))

    unknown_identity = _REPLICA_TIER.replace(
        'config_fingerprint = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"',
        'config_fingerprint = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", other = "no"',
    )
    with pytest.raises(ConfigError, match="replica_identity contains unknown"):
        load(_write(tmp_path, unknown_identity))

    for old, new, message in (
        ('model_identity = true\n', '', "replicas require model_identity"),
        ('health_path = "/health"\n', '', "replicas require health_path"),
        ('model = "primary-model"\n', '', "replicas require a non-empty model"),
    ):
        with pytest.raises(ConfigError, match=message):
            load(_write(tmp_path, _REPLICA_TIER.replace(old, new)))

    upstream = _REPLICA_TIER.replace('model_identity = true', 'metadata_source = "upstream"')
    with pytest.raises(ConfigError, match="replicas require metadata_source='configured'"):
        load(_write(tmp_path, upstream))


_THINKING_BUDGET_FIELD = 'thinking_budget_field = "thinking_token_budget"'


def _tier_extra(router, *entries):
    return router.replace("[router.model_routes]", "\n".join(entries) + "\n[router.model_routes]")


def test_thinking_budget_field_opt_in_and_legacy_omission(tmp_path):
    legacy = load(_write(tmp_path, _ONE_TIER))
    assert legacy.tiers[0].thinking_budget_field is None
    opted = load(_write(tmp_path, _tier_extra(_ONE_TIER, _THINKING_BUDGET_FIELD)))
    tier = opted.tiers[0]
    assert tier.thinking_budget_field == "thinking_token_budget"
    assert tier.model == "primary-model" and tier.base_url == "http://127.0.0.1:30000/v1"


@pytest.mark.parametrize("line", [
    'thinking_budget_field = ""',
    'thinking_budget_field = "thinking_budget"',
    'thinking_budget_field = "thinking_token_budget "',
    'thinking_budget_field = 1',
    'thinking_budget_field = true',
    'thinking_budget_field = ["thinking_token_budget"]',
    'thinking_budget_field = { name = "thinking_token_budget" }',
])
def test_thinking_budget_field_rejects_invalid_values_and_kinds(tmp_path, line):
    with pytest.raises(ConfigError):
        load(_write(tmp_path, _tier_extra(_ONE_TIER, line)))


@pytest.mark.parametrize(("before", "after"), [
    ('dialect = "openai"', 'dialect = "anthropic"'),
    ('privacy = "local"', 'privacy = "cloud"'),
    ('model = "primary-model"', ''),
    ('model = "primary-model"', 'model = ""'),
    ('model = "primary-model"', 'model = "   "'),
    ('base_url = "http://127.0.0.1:30000/v1"', 'base_url = ""'),
    ('base_url = "http://127.0.0.1:30000/v1"', 'base_url = "   "'),
    ('model = "primary-model"', 'model = "primary-model"\nmetadata_source = "upstream"'),
])
def test_thinking_budget_field_rejects_incompatible_targets(tmp_path, before, after):
    candidate = _tier_extra(_ONE_TIER.replace(before, after), _THINKING_BUDGET_FIELD)
    with pytest.raises(ConfigError):
        load(_write(tmp_path, candidate))


def test_thinking_budget_field_rejects_replica_tier(tmp_path):
    with pytest.raises(ConfigError):
        load(_write(tmp_path, _tier_extra(_REPLICA_TIER, _THINKING_BUDGET_FIELD)))


@pytest.mark.parametrize("field", ["extra_body", "extra_body_defaults"])
@pytest.mark.parametrize("value", ["1", "4294967295"])
def test_body_maps_accept_uint32_thinking_budget(tmp_path, field, value):
    raw = _tier_extra(_ONE_TIER, _THINKING_BUDGET_FIELD, f'{field} = {{ thinking_budget = {value} }}')
    config = load(_write(tmp_path, raw))
    assert config.tiers[0].thinking_budget_field == "thinking_token_budget"
    assert getattr(config.tiers[0], field)["thinking_budget"] == int(value)


@pytest.mark.parametrize("field", ["extra_body", "extra_body_defaults"])
@pytest.mark.parametrize("entry", [
    'thinking_budget = "1024"',
    'thinking_budget = true',
    'thinking_budget = 1024.0',
    'thinking_budget = 0',
    'thinking_budget = -1',
    'thinking_budget = 4294967296',
    'thinking_budget = [1024]',
    'thinking_budget = { value = 1024 }',
])
def test_body_maps_reject_bad_thinking_budget_types_and_uint32(tmp_path, field, entry):
    raw = _tier_extra(_ONE_TIER, _THINKING_BUDGET_FIELD, f'{field} = {{ {entry} }}')
    with pytest.raises(ConfigError):
        load(_write(tmp_path, raw))


@pytest.mark.parametrize("field", ["extra_body", "extra_body_defaults"])
@pytest.mark.parametrize("entry", [
    'thinking_token_budget = 1024',
    'thinking_budget_tokens = 1024',
    'budget_tokens = 1024',
    'thinking = { budget_tokens = 1024 }',
    'chat_template_kwargs = { thinking_budget = 1024 }',
    'metadata = { thinking_token_budget = 1024 }',
    'model = "other"',
    'max_tokens = 2, max_completion_tokens = 3',
    'thinking_budget = 2, max_completion_tokens = 2',
    'reasoning = { max_tokens = 2 }',
    'max_completion_tokens = true',
])
def test_budget_tier_rejects_ambiguous_overrides(tmp_path, field, entry):
    raw = _tier_extra(_ONE_TIER, _THINKING_BUDGET_FIELD, f'{field} = {{ {entry} }}')
    with pytest.raises(ConfigError):
        load(_write(tmp_path, raw))


@pytest.mark.parametrize("field", ["extra_body", "extra_body_defaults"])
def test_budget_tier_accepts_equal_total_aliases(tmp_path, field):
    raw = _tier_extra(_ONE_TIER, _THINKING_BUDGET_FIELD,
                      f'{field} = {{ thinking_budget = 1, max_tokens = 2, max_completion_tokens = 2 }}')
    assert getattr(load(_write(tmp_path, raw)).tiers[0], field)["thinking_budget"] == 1


@pytest.mark.parametrize(("defaults", "hard"), [
    ('thinking_budget = 8', 'reasoning_effort = "none"'),
    ('reasoning_effort = "none"', 'thinking_budget = 8'),
    ('thinking = { type = "disabled" }', 'thinking_budget = 8'),
    ('thinking_budget = 16', 'max_completion_tokens = 32'),
    ('thinking_budget = 8', 'max_tokens = 8'),
    ('max_tokens = 8', 'thinking_budget = 8'),
])
def test_configured_budget_rejects_conflicting_layers(tmp_path, defaults, hard):
    raw = _tier_extra(_ONE_TIER, _THINKING_BUDGET_FIELD, 'max_output_tokens = 16',
                      f'extra_body_defaults = {{ {defaults} }}', f'extra_body = {{ {hard} }}')
    with pytest.raises(ConfigError):
        load(_write(tmp_path, raw))


def test_legacy_budget_passthrough_ignores_translation_rules(tmp_path):
    raw = _tier_extra(_ONE_TIER, 'max_output_tokens = 16', 'extra_body = { thinking_budget = "x" }')
    assert load(_write(tmp_path, raw)).tiers[0].extra_body["thinking_budget"] == "x"


def test_overridable_default_and_hard_budget_below_ceiling_can_load(tmp_path):
    raw = _tier_extra(_ONE_TIER, _THINKING_BUDGET_FIELD, 'max_output_tokens = 16',
                      'extra_body_defaults = { thinking_budget = 16, max_tokens = 32, reasoning_effort = "none" }',
                      'extra_body = { thinking_budget = 15, max_completion_tokens = 16, reasoning_effort = "high" }')
    tier = load(_write(tmp_path, raw)).tiers[0]
    assert tier.extra_body_defaults["thinking_budget"] == 16
    assert tier.extra_body["thinking_budget"] == 15


def test_audio_route_requires_safe_dark_owned_upstream_and_tts_sample_rate(tmp_path):
    config = load(_write(tmp_path, _ONE_TIER + """
[[router.audio_routes]]
id = "voice-tts"
purpose = "tts"
model = "tts-model"
base_url = "http://127.0.0.1:30111"
source_sample_rate = 24000
"""))

    assert config.audio_routes[0].id == "voice-tts"

    invalid = _ONE_TIER + """
[[router.audio_routes]]
id = "voice-tts"
purpose = "tts"
model = "tts-model"
base_url = "http://localhost:30111"
source_sample_rate = 24000
"""
    with pytest.raises(ConfigError, match="never localhost"):
        load(_write(tmp_path, invalid))


def test_metrics_scrape_token_file_config_validation(tmp_path):
    token_path = tmp_path / "metrics.token"
    cfg = _write(
        tmp_path,
        f'[server]\nauth_env = "SYNTH_AUTH"\nmetrics_scrape_token_file = {json.dumps(str(token_path))}\n',
    )
    # Config parsing records the reference without reading the secret file.
    parsed = load_server_config(cfg)
    assert parsed.metrics_scrape_token_file == str(token_path)

    for bad in ("relative/metrics.token", "", "   ", f"{token_path}\nextra"):
        bad_cfg = _write(
            tmp_path,
            f'[server]\nauth_env = "SYNTH_AUTH"\nmetrics_scrape_token_file = {json.dumps(bad)}\n',
        )
        with pytest.raises(ConfigError, match="metrics_scrape_token_file"):
            load_server_config(bad_cfg)


@pytest.mark.skipif(os.name != "posix", reason="metrics_scrape_token_file requires POSIX O_NOFOLLOW")
def test_load_metrics_scrape_token_enforces_protected_file_contract(tmp_path):
    secret = "synth-scrape-token-0123456789abcdef"
    token_file = tmp_path / "scrape.token"
    token_file.write_text(secret + "\n", encoding="utf-8")

    # Mode 0600 and 0400 succeed.
    token_file.chmod(0o600)
    assert load_metrics_scrape_token(str(token_file)) == secret
    token_file.chmod(0o400)
    assert load_metrics_scrape_token(str(token_file)) == secret

    # Mode 0644 fails closed without leaking token content.
    token_file.chmod(0o644)
    with pytest.raises(ConfigError) as exc_info:
        load_metrics_scrape_token(str(token_file))
    assert secret not in str(exc_info.value)

    # Restore 0600 then verify symlink and hardlink rejection.
    token_file.chmod(0o600)
    symlink = tmp_path / "scrape-link.token"
    symlink.symlink_to(token_file)
    with pytest.raises(ConfigError):
        load_metrics_scrape_token(str(symlink))

    hardlink = tmp_path / "scrape-hardlink.token"
    hardlink.hardlink_to(token_file)
    with pytest.raises(ConfigError):
        load_metrics_scrape_token(str(hardlink))
    hardlink.unlink()

    # Missing, oversized, invalid UTF-8, whitespace-containing, and short tokens fail closed.
    with pytest.raises(ConfigError):
        load_metrics_scrape_token(str(tmp_path / "missing.token"))

    oversized = tmp_path / "oversized.token"
    oversized.write_text("a" * 5000, encoding="utf-8")
    oversized.chmod(0o600)
    with pytest.raises(ConfigError):
        load_metrics_scrape_token(str(oversized))

    bad_utf8 = tmp_path / "bad-utf8.token"
    bad_utf8.write_bytes(b"\xff\xfe" * 20)
    bad_utf8.chmod(0o600)
    with pytest.raises(ConfigError):
        load_metrics_scrape_token(str(bad_utf8))

    spaced = tmp_path / "spaced.token"
    spaced.write_text("synth scrape token with spaces", encoding="utf-8")
    spaced.chmod(0o600)
    with pytest.raises(ConfigError) as exc_info:
        load_metrics_scrape_token(str(spaced))
    assert "synth scrape" not in str(exc_info.value)

    short = tmp_path / "short.token"
    short.write_text("too-short", encoding="utf-8")
    short.chmod(0o600)
    with pytest.raises(ConfigError) as exc_info:
        load_metrics_scrape_token(str(short))
    assert "too-short" not in str(exc_info.value)
