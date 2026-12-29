"""A requested thinking ceiling must survive the real Aider/router seams."""
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from anvil_serving.benchmarking import aider, aider_adapter, campaign_execution, harnesses, worker
from anvil_serving.model_controls import validate_budget_control
from anvil_serving.benchmarking.jobs import BenchmarkJobError
from anvil_serving.benchmarking.preflight import run_benchmark_preflight
from anvil_serving.benchmarking.request_controls import resolve_job_request_controls
from anvil_serving.benchmarking.submission import validate_submission_spec
from anvil_serving.router.backends.relay import RelayBackend
from anvil_serving.router.config import validate_budget_layer
from anvil_serving.router.serve import RoutingBackend
from anvil_serving.router.dialects.openai import OpenAIDialect
from anvil_serving.router.internal import BackendClientError
from tests.router.helpers import make_tier
from tests.test_aider_adapter import offline_model_client
from tests.test_aider_benchmark import prepared_plan_inputs
from tests.test_aider_worker import spec
from tests.test_benchmark_preflight import _opener


def test_aider_budget_survives_admission_worker_plan_and_wire_guard(tmp_path, monkeypatch):
    profile, manifest, kwargs, _, rows, _ = prepared_plan_inputs(tmp_path, monkeypatch)
    job = spec()
    job["parameters"].update(instance_ids=[rows[0]["task_id"]], reasoning_effort="max",
                             thinking_budget_tokens=512)
    admitted = validate_submission_spec(job)
    assert admitted["request_controls"]["thinking_budget_tokens"] == 512
    monkeypatch.setenv("ANVIL_BENCHMARK_CACHE_ROOT", kwargs["cache_root"])
    monkeypatch.setattr(aider, "run_aider_benchmark", lambda plan: plan)
    plan = worker._run_suite(SimpleNamespace(run_root=kwargs["run_root"]),
                             {"spec": job}, profile, manifest)
    assert plan["request_controls"]["thinking_budget_tokens"] == 512
    job["profile_sha256"] = profile["content_sha256"]
    monkeypatch.setattr(harnesses, "prepare_harness_assets", lambda *_a, **_kw: manifest)
    prepared = campaign_execution.prepare_child(job, run_root=kwargs["run_root"], cache_root=kwargs["cache_root"])
    campaign_plan = json.loads((tmp_path / "runs/pilot/aider-run" / prepared["path"]).read_text())["plan"]
    assert campaign_plan["request_controls"]["thinking_budget_tokens"] == 512
    controls = aider_adapter.request_body_controls(plan["request_controls"])
    assert controls["thinking_budget"] == 512 and controls["reasoning_effort"] == "max"

    Model, Client, sent = offline_model_client()
    recorder = aider_adapter.EventRecorder(tmp_path / "events.jsonl")
    budget = aider_adapter.SuiteBudget(plan["budgets"], recorder)
    restore = aider_adapter.install_transport_guard(Client, Model, endpoint=plan["endpoint"],
        controls=plan["request_controls"], budget=budget, recorder=recorder)
    body = {"model": "llm.primary", "max_tokens": plan["budgets"]["max_completion_tokens"], **controls}
    try:
        with pytest.raises(aider_adapter.BudgetStopped, match="preserved"):
            Model().send_completion({key: value for key, value in body.items() if key != "thinking_budget"})
        assert not sent
        Model().send_completion(body)
        assert len(sent) == 1
    finally:
        restore()
        recorder.close(outcome="completed")


@pytest.mark.parametrize("budget", [True, None, 0, -1, 1.5, 16384])
def test_aider_rejects_invalid_or_no_headroom_thinking_limits(budget):
    job = spec()
    job.update(profile="aider-diagnostic-16k-v1")
    job["parameters"]["thinking_budget_tokens"] = budget
    with pytest.raises(BenchmarkJobError):
        validate_submission_spec(job)


def test_preflight_records_request_without_claiming_engine_enforcement(tmp_path):
    job = spec()
    job.update(profile="aider-diagnostic-16k-v1")
    job["parameters"].update(thinking_budget_tokens=4096, model_host_id="model-host")
    artifact = run_benchmark_preflight(job, run_root=str(tmp_path), opener=_opener([{
        "id": "llm.primary", "max_output_tokens": 32768, "context_length": 131072}]))
    assert artifact["passed"]
    assert artifact["generation_budget"]["thinking_limit"] == {
        "requested_tokens": 4096, "wire_field": "thinking_budget",
        "endpoint_enforcement": "unverified", "answer_tokens_reserved": None,
    }
    assert artifact["generation_budget"]["reasoning_tokens_reserved"] is None
    assert "thinking_budget_tokens" not in resolve_job_request_controls({})


@pytest.mark.parametrize("suite", ["context", "performance"])
def test_other_suites_reject_an_unimplemented_control(suite):
    job = spec()
    job.update(suite=suite)
    job["parameters"] = {"thinking_budget_tokens": 512}
    with pytest.raises(BenchmarkJobError) as error:
        validate_submission_spec(job)
    assert error.value.code == "suite_incompatible_parameter"
    assert error.value.details["parameters"] == ["thinking_budget_tokens"]


def test_explicitly_disabled_reasoning_cannot_request_a_thinking_budget():
    job = spec()
    job["parameters"].update(reasoning_effort="none", thinking_budget_tokens=512)
    with pytest.raises(BenchmarkJobError):
        validate_submission_spec(job)
    request = OpenAIDialect().parse_request({"model": "llm.primary",
        "messages": [{"role": "user", "content": "Solve the task."}],
        "max_tokens": 16, "thinking_budget": 4, "reasoning_effort": "none"})
    with pytest.raises(BackendClientError):
        RelayBackend(make_tier("openai"), env={"EXAMPLE_KEY": "fixture"})._build_body(request)


@pytest.mark.parametrize("wire_override", [{"thinking_budget": True}, {"thinking_budget": 1.0},
    {"reasoning_effort": "none"}, {"chat_template_kwargs": {"enable_thinking": False}}])
def test_wire_guard_rejects_invalid_thinking_controls_before_transport(tmp_path, wire_override):
    controls = resolve_job_request_controls({"thinking_budget_tokens": 1}, max_completion_tokens=8)
    Model, Client, sent = offline_model_client()
    recorder = aider_adapter.EventRecorder(tmp_path / "events.jsonl")
    budget = aider_adapter.SuiteBudget({"max_model_calls": 2, "max_completion_tokens": 8,
        "deadline_s": 60, "max_retries": 0, "min_free_disk_bytes": 0}, recorder)
    restore = aider_adapter.install_transport_guard(Client, Model,
        endpoint={"base_url": "http://127.0.0.1:8000/v1", "model": "llm.primary"},
        controls=controls, budget=budget, recorder=recorder)
    try:
        with pytest.raises(aider_adapter.BudgetStopped):
            Model().send_completion({"model": "llm.primary", "max_tokens": 8,
                                    "thinking_budget": 1, **wire_override})
        assert not sent and budget.model_calls == 0
    finally:
        restore()
        recorder.close(outcome="failed")


def test_router_preserves_validated_budget_and_explicit_tier_precedence():
    request = OpenAIDialect().parse_request({"model": "llm.primary",
        "messages": [{"role": "user", "content": "Solve the task."}],
        "max_completion_tokens": 16, "thinking_budget": 4})
    tier = replace(make_tier("openai"), extra_body_defaults={"thinking_budget": 8})
    backend = RelayBackend(tier, env={"EXAMPLE_KEY": "fixture"})
    assert backend._build_body(request)["thinking_budget"] == 4
    hard = RelayBackend(replace(tier, extra_body={"thinking_budget": 6}), env={"EXAMPLE_KEY": "fixture"})
    assert hard._build_body(request)["thinking_budget"] == 6
    invalid = RelayBackend(replace(tier, extra_body={"max_tokens": 4}), env={"EXAMPLE_KEY": "fixture"})
    with pytest.raises(BackendClientError):
        invalid._build_body(request)
    disabled = RelayBackend(replace(tier, extra_body={"chat_template_kwargs": {"enable_thinking": False}}),
        env={"EXAMPLE_KEY": "fixture"})
    with pytest.raises(BackendClientError):
        disabled._build_body(request)


@pytest.mark.parametrize("budget,cap,dialect", [(True, 16, "openai"), (None, 16, "openai"),
    (0, 16, "openai"), (16, 16, "openai"), (4, None, "openai"), (4, 16, "anthropic")])
def test_router_rejects_invalid_or_cross_dialect_budget_before_dispatch(budget, cap, dialect):
    sent = []
    backend = RelayBackend(make_tier(dialect), env={"EXAMPLE_KEY": "fixture"},
        transport=lambda *_a, **_kw: sent.append(True) or b"{}")
    request = OpenAIDialect().parse_request({"model": "llm.primary",
        "messages": [{"role": "user", "content": "Solve the task."}],
        "max_tokens": cap, "thinking_budget": budget})
    with pytest.raises(BackendClientError) as error:
        list(backend.generate(request))
    assert error.value.status == 400 and not sent


def _budget_tier(**changes):
    return replace(make_tier("openai"), model="concrete-model",
                   thinking_budget_field="thinking_token_budget", **changes)


def _buffered_transport(captured):
    def transport(url, *, data, headers, timeout):
        captured.append(json.loads(data))
        return json.dumps({
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        }).encode()
    return transport


def test_budget_layer_validates_canonical_and_recursive_controls():
    assert validate_budget_layer({"thinking_budget": 4}) is None
    assert validate_budget_layer({"thinking_budget": 4, "max_completion_tokens": 16}) == 16
    assert validate_budget_layer({"thinking_budget": 2**32 - 1, "max_tokens": 2**32}) == 2**32
    assert validate_budget_layer({
        "messages": [{"thinking_budget": 4}],
        "tools": [{"function": {"parameters": {"thinking_token_budget": 4}}}],
        "response_format": {"schema": {"budget_tokens": 4}},
        "chat_template_kwargs": {"enable_thinking": True},
    }) is None


@pytest.mark.parametrize("body", [
    {"thinking_budget": True}, {"thinking_budget": 0}, {"thinking_budget": 2**32},
    {"max_tokens": 16, "max_completion_tokens": 32}, {"max_tokens": 0},
    {"thinking_budget": 4, "max_tokens": 4}, {"thinking_token_budget": 4},
    {"reasoning": {"budget": 4}}, {"metadata": {"thinking_budget": 4}},
])
def test_budget_layer_rejects_invalid_or_aliased_controls(body):
    with pytest.raises(ValueError):
        validate_budget_layer(body)


@pytest.mark.parametrize("total_field", ["max_tokens", "max_completion_tokens"])
def test_opted_tier_captures_single_budget_and_total_alias(total_field):
    captured = []
    backend = RelayBackend(_budget_tier(), env={"EXAMPLE_KEY": "fixture"},
                           transport=_buffered_transport(captured))
    request = OpenAIDialect().parse_request({
        "model": "llm.primary",
        "messages": [{"role": "user", "content": "Solve."}],
        total_field: 16, "thinking_budget": 4,
    })
    assert list(backend.generate(request)) == ["ok"]
    assert len(captured) == 1
    body = captured[0]
    assert body["model"] == "concrete-model"
    assert body["thinking_token_budget"] == 4
    assert body["max_tokens"] == 16
    assert "thinking_budget" not in body and "max_completion_tokens" not in body


@pytest.mark.parametrize("defaults,hard,caller,expected", [
    ({"thinking_budget": 8, "max_completion_tokens": 64}, None,
     {"thinking_budget": 4, "max_tokens": 32}, (4, 32)),
    ({"thinking_budget": 8, "max_tokens": 64},
     {"thinking_budget": 6, "max_completion_tokens": 48},
     {"thinking_budget": 4, "max_completion_tokens": 32}, (6, 48)),
    ({"thinking_budget": 8}, None, {"max_completion_tokens": 32}, (8, 32)),
    (None, {"thinking_budget": 8}, {"max_tokens": 32}, (8, 32)),
    ({"thinking_budget": 8, "max_completion_tokens": 64}, None, {}, (8, 64)),
    (None, {"thinking_budget": 8, "max_completion_tokens": 64}, {}, (8, 64)),
    ({"thinking_budget": 8, "max_tokens": 64}, None,
     {"max_completion_tokens": 32}, (8, 32)),
])
def test_opted_tier_budget_precedence_and_operator_only_maps(
    defaults, hard, caller, expected,
):
    captured = []
    backend = RelayBackend(_budget_tier(extra_body_defaults=defaults, extra_body=hard),
                           env={"EXAMPLE_KEY": "fixture"},
                           transport=_buffered_transport(captured))
    request = OpenAIDialect().parse_request({
        "model": "llm.primary",
        "messages": [{"role": "user", "content": "Solve."}], **caller,
    })
    assert list(backend.generate(request)) == ["ok"]
    body = captured[0]
    assert (body["thinking_token_budget"], body["max_tokens"]) == expected
    assert "thinking_budget" not in body and "max_completion_tokens" not in body


def test_budget_tier_does_not_invent_a_budget_or_override_enabled_reasoning():
    backend = RelayBackend(_budget_tier(extra_body_defaults={"reasoning_effort": "none"}),
                           env={"EXAMPLE_KEY": "fixture"})
    request = OpenAIDialect().parse_request({"max_tokens": 32, "reasoning_effort": "high"})
    body = backend._build_body(request)
    assert "thinking_budget" not in body and "thinking_token_budget" not in body
    request.raw["thinking_budget"] = 4
    body = backend._build_body(request)
    assert body["reasoning_effort"] == "high" and body["thinking_token_budget"] == 4


def test_clamp_cannot_mask_conflicts_or_exhaust_budget_headroom():
    tier = _budget_tier(max_output_tokens=16)
    conflict = OpenAIDialect().parse_request({"max_tokens": 64, "max_completion_tokens": 32})
    with pytest.raises(BackendClientError):
        RoutingBackend._apply_output_cap(conflict, tier, warn=False)
    captured = []
    backend = RelayBackend(tier, env={"EXAMPLE_KEY": "fixture"}, transport=_buffered_transport(captured))
    for budget in (16, 8):
        request = OpenAIDialect().parse_request({"max_tokens": 64, "thinking_budget": budget})
        RoutingBackend._apply_output_cap(request, tier, warn=False)
        if budget == 16:
            with pytest.raises(BackendClientError):
                list(backend.generate(request))
            assert not captured
        else:
            assert list(backend.generate(request)) == ["ok"]
            assert captured[0]["max_tokens"] == 16 and captured[0]["thinking_token_budget"] == 8


@pytest.mark.parametrize(("defaults", "hard", "raw"), [
    (None, {"thinking_budget": 8, "max_tokens": 32},
     {"max_tokens": 32, "thinking_budget": 0}),
    (None, {"thinking_budget": 8, "max_tokens": 32},
     {"max_tokens": 32, "thinking_budget": 2**32}),
    (None, {"thinking_budget": 8, "max_tokens": 32},
     {"max_tokens": 16, "thinking_budget": 4, "reasoning_effort": "none"}),
    (None, {"thinking_budget": 8, "max_tokens": 32,
            "chat_template_kwargs": {"enable_thinking": False}},
     {"max_tokens": 16, "thinking_budget": 4}),
    (None, {"thinking_budget": 8, "max_tokens": 32},
     {"max_tokens": 16, "thinking_budget": 4,
      "chat_template_kwargs": {"enable_thinking": False}}),
    (None, None, {"max_tokens": 16, "max_completion_tokens": 32, "thinking_budget": 4}),
    (None, None, {"thinking_budget": 4}),
    (None, {"max_tokens": 64}, {"thinking_budget": 4}),
    (None, {"thinking_budget": 4}, {}),
    ({"thinking_budget": 8}, None, {"max_tokens": 8}),
    (None, {"max_tokens": 3}, {"thinking_budget": 4, "max_tokens": 8}),
    (None, None, {"max_tokens": 16, "chat_template_kwargs": {"thinking_token_budget": 4}}),
    (None, None, {"max_tokens": 16, "thinking_budget": 4, "reasoning": {"effort": "none"}}),
    (None, None, {"max_tokens": 16, "thinking_budget": 4, "thinking": {"type": "disabled"}}),
    (None, None, {"max_tokens": 16, "thinking_budget": 4, "enable_thinking": False}),
    (None, None, {"max_tokens": 16, "thinking_budget": 4, "chat_template_kwargs": {"enable_thinking": 0}}),
    (None, None, {"max_tokens": 4, "thinking_budget": 4}),
    (None, None, {"max_completion_tokens": 4, "thinking_budget": 4}),
    (None, None, {"max_tokens": 16, "thinking_token_budget": 4}),
    (None, None, {"max_tokens": 16, "thinking_budget_field": "thinking_token_budget"}),
    (None, None, {"max_tokens": 16, "chat_template_kwargs": {"thinking": {"budget": 4}}}),
    (None, {"thinking_token_budget": 4, "max_tokens": 16},
     {"max_tokens": 16, "thinking_budget": 4}),
    (None, None, {"max_tokens": 16, "metadata": {"thinking_budget": 4}}),
    (None, None, {"max_tokens": 16, "reasoning": {"budget": 4}}),
    ({"metadata": {"thinking_budget": 4}, "max_tokens": 16}, None,
     {"max_tokens": 16, "thinking_budget": 4}),
    (None, None, {"max_tokens": 16, "thinking_budget": 4, "_anvil_responses": True}),
])
def test_opted_tier_rejects_invalid_controls_with_zero_transport(defaults, hard, raw):
    captured = []
    backend = RelayBackend(_budget_tier(extra_body_defaults=defaults, extra_body=hard),
                           env={"EXAMPLE_KEY": "fixture"},
                           transport=_buffered_transport(captured))
    request = OpenAIDialect().parse_request({
        "model": "llm.primary",
        "messages": [{"role": "user", "content": "Solve."}], **raw,
    })
    with pytest.raises(BackendClientError) as error:
        list(backend.generate(request))
    assert error.value.status == 400
    assert not captured


def test_opted_budget_rejects_cross_dialect_tier_before_transport():
    captured = []
    tier = replace(make_tier("anthropic"), model="concrete-model",
                   thinking_budget_field="thinking_token_budget")
    backend = RelayBackend(tier, env={"EXAMPLE_KEY": "fixture"},
                           transport=_buffered_transport(captured))
    request = OpenAIDialect().parse_request({
        "model": "llm.primary",
        "messages": [{"role": "user", "content": "Solve."}],
        "max_tokens": 16, "thinking_budget": 4,
    })
    with pytest.raises(BackendClientError) as error:
        list(backend.generate(request))
    assert error.value.status == 400 and not captured


def test_unset_budget_field_preserves_legacy_passthrough():
    captured = []
    backend = RelayBackend(make_tier("openai"), env={"EXAMPLE_KEY": "fixture"},
                           transport=_buffered_transport(captured))
    request = OpenAIDialect().parse_request({
        "model": "llm.primary",
        "messages": [{"role": "user", "content": "Solve."}],
        "max_completion_tokens": 16, "thinking_budget": 4,
    })
    assert list(backend.generate(request)) == ["ok"]
    body = captured[0]
    assert body["max_tokens"] == 16 and body["thinking_budget"] == 4
    assert "thinking_token_budget" not in body and "max_completion_tokens" not in body


def _budget_identity():
    return {
        "route": "llm.primary",
        "route_revision": "synthetic-generation",
        "override_digest": "synthetic-settings",
        "binding": "fixture-binding",
        "relay_build": "relay-fixture",
        "engine_build": "engine-fixture",
        "model": "concrete-model",
        "effort": "high",
        "prompt_digest": "sha256:fixture",
    }


def _budget_evidence(request_id, reasoning, *, limit=None, cutoff=False, **changes):
    record = {
        "request_id": request_id,
        "identity": _budget_identity(),
        "total_output_tokens": 65536,
        "requested_limit": limit,
        "forwarded_limit": limit,
        "reasoning_tokens": reasoning,
        "visible_tokens": 12,
        "finish_reason": "stop",
        "answer_correct": True,
        "retries": 0,
        "fallback": False,
        "cutoff": {"request_id": request_id, "limit": limit} if cutoff else None,
        "forwarded_field": "thinking_token_budget" if limit is not None else None,
    }
    record.update(changes)
    return record


def _bracket(cap, *, cutoff=None, reasoning=None, prefix="req"):
    before = _budget_evidence(f"{prefix}-before", 300)
    capped = _budget_evidence(
        f"{prefix}-cap", reasoning if reasoning is not None else min(cap, 180),
        limit=cap, cutoff=bool(cutoff),
    )
    after = _budget_evidence(f"{prefix}-after", 320)
    return [before, capped, after]


def test_budget_control_accepts_correlated_cutoff_bracket():
    primary = _bracket(256, cutoff=True)
    assert validate_budget_control(primary, _budget_identity()) is None
    validate_budget_control(primary, _budget_identity(), lower_boundary=_bracket(128, prefix="lower"))
    lower = _bracket(128, cutoff=True, reasoning=120, prefix="lower")
    validate_budget_control(primary, _budget_identity(), lower_boundary=lower)
    lower[1]["cutoff"]["limit"] = 256
    with pytest.raises(ValueError, match="cutoff"):
        validate_budget_control(primary, _budget_identity(), lower_boundary=lower)


def test_budget_control_accepts_exact_boundary_with_lower_cap_sequence():
    primary = _bracket(256, cutoff=False, reasoning=256, prefix="primary")
    lower = _bracket(128, cutoff=False, reasoning=128, prefix="lower")
    assert validate_budget_control(primary, _budget_identity(), lower_boundary=lower) is None


@pytest.mark.parametrize(("changes", "reason"), [
    ({"total_output_tokens": 32768}, "wrong total"),
    ({"identity": {**_budget_identity(), "engine_build": "other"}}, "stale identity"),
    ({"requested_limit": True}, "boolean limit"),
    ({"forwarded_limit": 128}, "forwarded mismatch"),
    ({"reasoning_tokens": 0}, "zero reasoning"),
    ({"visible_tokens": 0}, "zero visible"),
    ({"reasoning_tokens": 256, "visible_tokens": 65300}, "tokens exceed total"),
    ({"finish_reason": "length"}, "truncated finish"),
    ({"answer_correct": False}, "wrong answer"),
    ({"retries": 1}, "retry"),
    ({"fallback": True}, "fallback"),
    ({"cutoff": True}, "uncorrelated cutoff"),
    ({"cutoff": {"request_id": "other", "limit": 256}}, "wrong request"),
    ({"cutoff": {"request_id": "req-cap", "limit": 128}}, "wrong cutoff limit"),
    ({"forwarded_field": "thinking_budget"}, "wrong wire field"),
    ({"identity": {**_budget_identity(), "route_revision": "other"}}, "stale route"),
    ({"identity": {**_budget_identity(), "binding": "other"}}, "stale binding"),
    ({"identity": {**_budget_identity(), "relay_build": "other"}}, "stale relay"),
    ({"identity": {**_budget_identity(), "model": "other"}}, "stale model"),
])
def test_budget_control_refuses_inconclusive_records(changes, reason):
    sequence = _bracket(256, cutoff=True)
    sequence[1].update(changes)
    with pytest.raises(ValueError):
        validate_budget_control(sequence, _budget_identity())


def test_budget_control_refuses_missing_duplicate_and_misordered_evidence():
    sequence = _bracket(256, cutoff=True)
    missing = dict(sequence[1])
    del missing["visible_tokens"]
    with pytest.raises(ValueError, match="missing"):
        validate_budget_control([sequence[0], missing, sequence[2]], _budget_identity())
    duplicate = _bracket(256, cutoff=True)
    duplicate[2]["request_id"] = duplicate[0]["request_id"]
    with pytest.raises(ValueError, match="duplicate"):
        validate_budget_control(duplicate, _budget_identity())
    with pytest.raises(ValueError, match="before, capped, and after"):
        validate_budget_control(sequence[:2], _budget_identity())
    uncapped_low = _bracket(256, cutoff=True, reasoning=256)
    uncapped_low[0]["reasoning_tokens"] = 256
    with pytest.raises(ValueError, match="exceed 256"):
        validate_budget_control(uncapped_low, _budget_identity())


def test_budget_control_refuses_cutoff_or_boundary_gaps():
    for reasoning in (128, 256):
        with pytest.raises(ValueError, match="exact boundary"):
            validate_budget_control(_bracket(256, reasoning=reasoning), _budget_identity())
    with pytest.raises(ValueError, match="lower-cap"):
        validate_budget_control(
            _bracket(256, reasoning=256), _budget_identity(),
            lower_boundary=_bracket(256, reasoning=256, prefix="lower"),
        )
    with pytest.raises(ValueError, match="lower-cap sequence"):
        validate_budget_control(
            _bracket(256, reasoning=256), _budget_identity(),
            lower_boundary=_bracket(128, reasoning=64, prefix="lower"),
        )
    with pytest.raises(ValueError, match="lower-cap sequence"):
        validate_budget_control(
            _bracket(256, cutoff=True), _budget_identity(),
            lower_boundary=_bracket(128, reasoning=64, prefix="lower"),
        )
    with pytest.raises(ValueError, match="capped reasoning"):
        sequence = _bracket(256, cutoff=True)
        sequence[1]["reasoning_tokens"] = 257
        validate_budget_control(sequence, _budget_identity())
    with pytest.raises(ValueError, match="requested and forwarded"):
        sequence = _bracket(256, cutoff=True)
        sequence[1]["forwarded_limit"] = 128
        validate_budget_control(sequence, _budget_identity())
