import pytest

from anvil_serving.router.config import ConfigError, load_bytes


_BASE = '''[server]
auth_env = "ROUTER_TOKEN"
[router.model_routes]
"llm.primary" = "a"
[[router.tiers]]
id = "a"
base_url = "http://127.0.0.1:30001/v1"
dialect = "openai"
privacy = "local"
context_limit = 8192
tool_support = true
auth_env = "MODEL_TOKEN"
model = "model-a"
thinking_budget_field = "thinking_token_budget"
'''


@pytest.mark.parametrize("field", ["extra_body", "extra_body_defaults"])
@pytest.mark.parametrize("disabled", [
    'reasoning_effort = "none"',
    'chat_template_kwargs = { enable_thinking = false }',
    'thinking = { type = "disabled" }',
    'reasoning = { enabled = false }',
])
def test_configured_budget_maps_reject_disabled_reasoning_at_load(field, disabled):
    raw = _BASE + f'{field} = {{ thinking_budget = 8, max_tokens = 32, {disabled} }}\n'
    with pytest.raises(ConfigError):
        load_bytes(raw.encode())


@pytest.mark.parametrize("extra", [
    'max_output_tokens = 16\nextra_body = { thinking_budget = 16, max_tokens = 32 }\n',
    'max_output_tokens = 16\nextra_body = { thinking_budget = 20, max_tokens = 32 }\n',
    'max_output_tokens = 16\nextra_body = { thinking_budget = 16 }\n',
])
def test_hard_configured_budget_rejects_exhausted_tier_ceiling_at_load(extra):
    with pytest.raises(ConfigError):
        load_bytes((_BASE + extra).encode())
