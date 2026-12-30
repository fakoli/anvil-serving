"""Tests for monotonic front-door router Prometheus counters and histograms."""
from __future__ import annotations

import http.client
import json
import math
import os
import re
import threading

import pytest

from anvil_serving.router.availability import AvailabilityResult
from anvil_serving.router.config import RouterConfig, ServerConfig, Tier
from anvil_serving.router.decision_log import DecisionLog
from anvil_serving.router.front_door import PROMETHEUS_ENDPOINT, USAGE_METRICS_ENDPOINT, make_server
from anvil_serving.router.internal import (
    InternalRequest,
    Message,
    NoAvailableTierError,
    StructuredResult,
)
from anvil_serving.router.model_capacity import MetricsSnapshot
from anvil_serving.router.router_telemetry import (
    E2E_LATENCY_BUCKETS,
    REQUEST_OUTCOMES,
    TTFT_LATENCY_BUCKETS,
    UNKNOWN_LABEL,
    RouterMetrics,
    classify_request_outcome,
    normalize_admission_rejection_reason,
    normalize_outcome,
    normalize_redirect_reason,
)
from anvil_serving.router.serve import RoutingBackend
from tests.router.helpers import http_get, server_context

TOKEN = "synthetic-metrics-token"
_ALLOWED_LABEL_NAMES = frozenset({"alias", "tier", "model", "outcome", "reason", "le"})
_SAMPLE_RE = re.compile(
    r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(?P<labels>[^}]*)\})? (?P<value>[^\s]+)$"
)
_LABEL_PAIR_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"\\])*)"')


def _parse_prometheus(text: str) -> tuple[dict[str, str], list[tuple[str, dict[str, str], float]]]:
    types: dict[str, str] = {}
    samples: list[tuple[str, dict[str, str], float]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("# TYPE "):
            parts = line.split()
            types[parts[2]] = parts[3]
            continue
        if line.startswith("#"):
            continue
        match = _SAMPLE_RE.fullmatch(line)
        assert match is not None, f"malformed Prometheus line: {raw_line!r}"
        label_text = match.group("labels") or ""
        labels = dict(_LABEL_PAIR_RE.findall(label_text))
        samples.append((match.group("name"), labels, float(match.group("value"))))
    return types, samples


def _sum_samples(
    samples: list[tuple[str, dict[str, str], float]],
    name: str,
    **expected_labels: str,
) -> float:
    total = 0.0
    for sample_name, labels, value in samples:
        if sample_name != name:
            continue
        if all(labels.get(k) == v for k, v in expected_labels.items()):
            total += value
    return total


def _make_tier(
    tier_id: str,
    model: str,
    *,
    port: int,
    context_limit: int = 4096,
    tool_support: bool = True,
) -> Tier:
    return Tier(
        id=tier_id,
        base_url=f"http://127.0.0.1:{port}/v1",
        model=model,
        dialect="openai",
        context_limit=context_limit,
        privacy="local",
        tool_support=tool_support,
        auth_env="SYNTH_UPSTREAM_KEY",
        model_identity=True,
        health_path="/health",
    )


def _make_config(
    *,
    redirects: dict[str, str] | None = None,
    primary_tools: bool = True,
    primary_context: int = 4096,
) -> RouterConfig:
    primary = _make_tier(
        "primary-local",
        "synth-model-a",
        port=31001,
        context_limit=primary_context,
        tool_support=primary_tools,
    )
    secondary = _make_tier("secondary-local", "synth-model-b", port=31002)
    return RouterConfig(
        tiers=(primary, secondary),
        model_routes={
            "llm.primary": "primary-local",
            "llm.secondary": "secondary-local",
        },
        unavailable_redirects=redirects or {},
    )


class _StubAvailability:
    def __init__(self, states: dict[str, AvailabilityResult] | None = None) -> None:
        self.states = states or {}

    def _result(self, tier: Tier) -> AvailabilityResult:
        return self.states.get(
            tier.id,
            AvailabilityResult(
                True,
                "ready",
                "identity_passed",
                expected_model=tier.model,
                observed_model=tier.model,
            ),
        )

    def check(self, tier: Tier) -> AvailabilityResult:
        return self._result(tier)

    def check_completed(self, tier: Tier) -> AvailabilityResult:
        return self._result(tier)


class _CountingBackend:
    def __init__(
        self,
        chunks: tuple[str, ...] = ("hello ", "world"),
        *,
        prompt_tokens: int = 12,
        completion_tokens: int = 4,
        fail: Exception | None = None,
        fail_mid_stream: Exception | None = None,
    ) -> None:
        self._chunks = chunks
        self._prompt_tokens = prompt_tokens
        self._completion_tokens = completion_tokens
        self._fail = fail
        self._fail_mid_stream = fail_mid_stream
        self._last = None

    def generate(self, _request: InternalRequest):
        if self._fail is not None:
            raise self._fail

        def stream():
            if self._fail_mid_stream is not None:
                yield self._chunks[0]
                raise self._fail_mid_stream
            yield from self._chunks
            self._last = StructuredResult(
                finish_reason="stop",
                tool_calls=None,
                usage={
                    "input_tokens": self._prompt_tokens,
                    "output_tokens": self._completion_tokens,
                },
            )

        return stream()

    def get_last_structured(self):
        return self._last


def _stub_metrics(_tier: Tier) -> MetricsSnapshot:
    return MetricsSnapshot("available", {"requests_running": 0.0})


def _make_request(
    model: str = "llm.primary",
    content: str = "synthetic prompt text",
    *,
    raw: dict | None = None,
) -> InternalRequest:
    return InternalRequest(
        model=model,
        messages=[Message(role="user", content=content)],
        raw=dict(raw or {}),
    )


def _post_chat(host: str, port: int, payload: dict, *, headers: dict[str, str] | None = None):
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        req_headers = {
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json",
            **(headers or {}),
        }
        conn.request("POST", "/v1/chat/completions", body=json.dumps(payload), headers=req_headers)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def test_empty_metrics_render_all_monotonic_families_and_types():
    metrics = RouterMetrics.from_config(_make_config())
    types, samples = _parse_prometheus(metrics.render_prometheus())
    assert types == {
        "anvil_router_requests_total": "counter",
        "anvil_router_redirects_total": "counter",
        "anvil_router_admission_rejections_total": "counter",
        "anvil_router_prompt_tokens_total": "counter",
        "anvil_router_completion_tokens_total": "counter",
        "anvil_router_ttft_seconds": "histogram",
        "anvil_router_e2e_seconds": "histogram",
    }
    assert samples == []


def test_label_and_reason_normalization_bounds_unknown_values():
    assert normalize_outcome("served") == "served"
    assert normalize_outcome("USER_SECRET") == UNKNOWN_LABEL
    assert normalize_outcome(None) == UNKNOWN_LABEL

    assert normalize_admission_rejection_reason("over_context") == "over_context"
    assert normalize_admission_rejection_reason("arbitrary_reason_999") == UNKNOWN_LABEL

    assert normalize_redirect_reason("health_http_503") == "health_http"
    assert normalize_redirect_reason("health_http_502") == "health_http"
    assert normalize_redirect_reason("health_transport_ConnectionRefusedError") == "health_transport"
    assert normalize_redirect_reason("identity_http_500") == "identity_http"
    assert normalize_redirect_reason("identity_transport_TimeoutError") == "identity_transport"
    assert normalize_redirect_reason("identity_mismatch") == "identity_mismatch"
    assert normalize_redirect_reason("caller-supplied-text") == UNKNOWN_LABEL

    assert classify_request_outcome(served=True, reason="served") == "served"
    assert classify_request_outcome(served=False, reason="client_disconnected") == "cancelled"
    assert classify_request_outcome(served=False, reason="backend_error_TimeoutError", workload_outcome="timeout") == "timeout"
    assert classify_request_outcome(served=False, reason="over_context") == "rejected"
    assert classify_request_outcome(served=False, reason="media_admission_image_limit") == "rejected"
    assert classify_request_outcome(served=False, reason="backend_error_RuntimeError", workload_outcome="error") == "error"
    assert classify_request_outcome(served=False, reason="backend_unbound", workload_outcome="rejected") == "error"


def test_histogram_buckets_cumulative_invariants_and_ttft_not_fabricated():
    metrics = RouterMetrics.from_config(_make_config())
    # Observed served request with both TTFT and E2E
    metrics.record_request(
        alias="llm.primary",
        tier="primary-local",
        model="synth-model-a",
        outcome="served",
        prompt_tokens=100,
        completion_tokens=25,
        e2e_seconds=1.5,
        ttft_seconds=0.25,
    )
    # Observed second served request with larger latencies
    metrics.record_request(
        alias="llm.primary",
        tier="primary-local",
        model="synth-model-a",
        outcome="served",
        prompt_tokens=50,
        completion_tokens=10,
        e2e_seconds=700.0,
        ttft_seconds=150.0,
    )
    # Error before first content: TTFT must NOT be observed (never fabricated as 0)
    metrics.record_request(
        alias="llm.primary",
        tier="primary-local",
        model="synth-model-a",
        outcome="error",
        e2e_seconds=0.05,
        ttft_seconds=None,
    )

    rendered = metrics.render_prometheus()
    _, samples = _parse_prometheus(rendered)
    for _, labels, _ in samples:
        assert set(labels) <= _ALLOWED_LABEL_NAMES

    ttft_buckets = [
        (labels["le"], value)
        for name, labels, value in samples
        if name == "anvil_router_ttft_seconds_bucket"
        and labels["alias"] == "llm.primary"
    ]
    assert len(ttft_buckets) == len(TTFT_LATENCY_BUCKETS) + 1
    assert ttft_buckets[-1][0] == "+Inf"
    values = [v for _, v in ttft_buckets]
    assert values == sorted(values)
    assert values[-1] == 2.0
    assert _sum_samples(samples, "anvil_router_ttft_seconds_count", alias="llm.primary") == 2.0
    assert _sum_samples(samples, "anvil_router_ttft_seconds_sum", alias="llm.primary") == pytest.approx(150.25)

    e2e_served = [
        (labels["le"], value)
        for name, labels, value in samples
        if name == "anvil_router_e2e_seconds_bucket"
        and labels["alias"] == "llm.primary"
        and labels["outcome"] == "served"
    ]
    assert len(e2e_served) == len(E2E_LATENCY_BUCKETS) + 1
    assert e2e_served[-1] == ("+Inf", 2.0)
    e2e_vals = [v for _, v in e2e_served]
    assert e2e_vals == sorted(e2e_vals)
    assert _sum_samples(samples, "anvil_router_e2e_seconds_count", alias="llm.primary", outcome="served") == 2.0
    assert _sum_samples(samples, "anvil_router_e2e_seconds_sum", alias="llm.primary", outcome="served") == pytest.approx(701.5)
    assert _sum_samples(samples, "anvil_router_e2e_seconds_count", alias="llm.primary", outcome="error") == 1.0
    assert "e+" not in rendered.lower() and "e-" not in rendered.lower()


def test_unknown_labels_and_caller_identifiers_never_leak():
    metrics = RouterMetrics.from_config(_make_config(), max_groups=2)
    secret_alias = "user-alice-api-key-999"
    secret_tier = "secret-tier-token"
    secret_model = "private-model-name"
    secret_reason = "bearer-secret-reason"

    metrics.record_request(
        alias=secret_alias,
        tier=secret_tier,
        model=secret_model,
        outcome="caller-custom-outcome",
        prompt_tokens=10,
        completion_tokens=5,
        e2e_seconds=0.1,
    )
    metrics.record_redirect(
        alias=secret_alias,
        tier=secret_tier,
        model=secret_model,
        reason=secret_reason,
    )
    metrics.record_admission_rejection(
        alias=secret_alias,
        tier=secret_tier,
        model=secret_model,
        reason=secret_reason,
    )
    # Force overflow against max_groups=2 using configured aliases
    for extra in ("llm.primary", "llm.secondary"):
        metrics.record_request(
            alias=extra,
            tier="primary-local",
            model="synth-model-a",
            outcome="served",
            e2e_seconds=0.2,
        )

    rendered = metrics.render_prometheus()
    for forbidden in (
        secret_alias,
        secret_tier,
        secret_model,
        secret_reason,
        "caller-custom-outcome",
    ):
        assert forbidden not in rendered

    _, samples = _parse_prometheus(rendered)
    req_rows = [s for s in samples if s[0] == "anvil_router_requests_total"]
    assert len(req_rows) <= 3  # max_groups=2 + fallback key
    assert _sum_samples(
        samples,
        "anvil_router_requests_total",
        alias=UNKNOWN_LABEL,
        tier=UNKNOWN_LABEL,
        model=UNKNOWN_LABEL,
        outcome=UNKNOWN_LABEL,
    ) == 1.0
    assert _sum_samples(
        samples,
        "anvil_router_redirects_total",
        alias=UNKNOWN_LABEL,
        tier=UNKNOWN_LABEL,
        model=UNKNOWN_LABEL,
        reason=UNKNOWN_LABEL,
    ) == 1.0
    assert _sum_samples(
        samples,
        "anvil_router_admission_rejections_total",
        alias=UNKNOWN_LABEL,
        tier=UNKNOWN_LABEL,
        model=UNKNOWN_LABEL,
        reason=UNKNOWN_LABEL,
    ) == 1.0


def test_monotonic_counters_survive_ring_buffer_eviction():
    config = _make_config()
    small_log = DecisionLog(max_records=2)
    routing = RoutingBackend(
        config,
        {
            "primary-local": _CountingBackend(prompt_tokens=10, completion_tokens=5),
            "secondary-local": _CountingBackend(),
        },
        availability=_StubAvailability(),
        capacity_metrics=_stub_metrics,
        decision_log=small_log,
        start_background=False,
    )
    for _ in range(10):
        list(routing.generate(_make_request("llm.primary")))

    assert len(small_log.records) == 2
    rendered = routing.prometheus_metrics({})
    types, samples = _parse_prometheus(rendered)
    # Existing buffer gauges and process metadata remain intact
    assert types["anvil_router_decision_buffer_requests"] == "gauge"
    assert types["anvil_router_process_start_time_seconds"] == "gauge"
    assert types["anvil_router_decision_buffer_capacity"] == "gauge"
    assert _sum_samples(samples, "anvil_router_decision_buffer_requests", model="", outcome="total") == 2.0
    assert _sum_samples(samples, "anvil_router_decision_buffer_capacity") == 2.0
    # Monotonic counters & histograms retain all 10 requests
    assert _sum_samples(
        samples,
        "anvil_router_requests_total",
        alias="llm.primary",
        tier="primary-local",
        model="synth-model-a",
        outcome="served",
    ) == 10.0
    assert _sum_samples(
        samples,
        "anvil_router_prompt_tokens_total",
        alias="llm.primary",
        tier="primary-local",
        model="synth-model-a",
    ) == 100.0
    assert _sum_samples(
        samples,
        "anvil_router_completion_tokens_total",
        alias="llm.primary",
        tier="primary-local",
        model="synth-model-a",
    ) == 50.0
    assert _sum_samples(samples, "anvil_router_ttft_seconds_count", alias="llm.primary") == 10.0
    assert _sum_samples(samples, "anvil_router_e2e_seconds_count", alias="llm.primary", outcome="served") == 10.0


def test_http_metrics_tracks_outcomes_redirects_rejections_and_excludes_pii():
    config = _make_config(
        redirects={"llm.primary": "llm.secondary"},
        primary_tools=False,
        primary_context=12,
    )
    availability = _StubAvailability()
    primary_backend = _CountingBackend(prompt_tokens=20, completion_tokens=8)
    secondary_backend = _CountingBackend(prompt_tokens=30, completion_tokens=9)
    routing = RoutingBackend(
        config,
        {
            "primary-local": primary_backend,
            "secondary-local": secondary_backend,
        },
        availability=availability,
        capacity_metrics=_stub_metrics,
        start_background=False,
    )

    with server_context(routing, token=TOKEN) as (host, port):
        # 1) Served request on primary
        status, _, _ = _post_chat(
            host,
            port,
            {"model": "llm.primary", "messages": [{"role": "user", "content": "SECRET_PROMPT_XYZ"}]},
            headers={"X-Forwarded-User": "alice@example.test"},
        )
        assert status == 200

        # 2) Over-context rejection (no phantom prompt tokens!)
        with pytest.raises(NoAvailableTierError):
            routing.generate(
                _make_request("llm.primary", content="word " * 100)
            )

        # 3) Tools-unsupported rejection
        with pytest.raises(NoAvailableTierError):
            routing.generate(
                _make_request("llm.primary", content="hi", raw={"tools": [{"type": "function"}]})
            )

        # 4) Quiesced rejection
        routing.quiesce_tier("secondary-local", "maintenance")
        with pytest.raises(NoAvailableTierError):
            routing.generate(_make_request("llm.secondary", content="hi"))
        availability.states["secondary-local"] = AvailabilityResult(
            True, "ready", "identity_passed",
            expected_model="synth-model-b", observed_model="synth-model-b",
        )
        assert routing.readmit_tier("secondary-local")["readmitted"] is True

        # 5) Unknown model rejection (must map to "unknown", never leak caller model string)
        unknown_status, _, _ = _post_chat(
            host,
            port,
            {"model": "caller-probe-secret-model", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert unknown_status == 404

        # 6) Route-held rejection
        hold = routing.begin_route_update_hold(
            update_id="upd-1", expected_revision=0, tier_ids=("secondary-local",),
        )
        with pytest.raises(NoAvailableTierError):
            routing.bind_route_request(_make_request("llm.secondary", content="hi"))
        routing.open_route_update_hold(hold)

        # 7) Unavailable redirect (primary down with health_http_503 -> redirects to secondary)
        availability.states["primary-local"] = AvailabilityResult(
            False, "unavailable", "health_http_503",
        )
        redirect_status, _, _ = _post_chat(
            host,
            port,
            {"model": "llm.primary", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert redirect_status == 200

        # 8) Backend error on secondary
        secondary_backend._fail = RuntimeError("upstream boom")
        with pytest.raises(RuntimeError):
            routing.generate(_make_request("llm.secondary", content="hi"))
        secondary_backend._fail = None

        # 9) Client cancellation (closed before first next)
        stream = routing.generate(_make_request("llm.secondary", content="hi"))
        stream.close()

        # Scrape /metrics
        m_status, m_headers, m_raw = http_get(host, port, PROMETHEUS_ENDPOINT, token=TOKEN)
        assert m_status == 200
        assert m_headers["Content-Type"] == "text/plain; version=0.0.4; charset=utf-8"
        metrics_text = m_raw.decode("utf-8")

        # Filtered scrape ?model=llm.primary
        f_status, _, f_raw = http_get(host, port, PROMETHEUS_ENDPOINT + "?model=llm.primary", token=TOKEN)
        assert f_status == 200
        f_text = f_raw.decode("utf-8")

        # Unknown filter returns 404
        bad_status, _, _ = http_get(host, port, PROMETHEUS_ENDPOINT + "?model=does-not-exist", token=TOKEN)
        assert bad_status == 404

    # No PII / caller / prompt / completion leakage anywhere
    for forbidden in (
        "SECRET_PROMPT_XYZ",
        "alice@example.test",
        "caller-probe-secret-model",
        TOKEN,
        "upstream boom",
    ):
        assert forbidden not in metrics_text

    types, samples = _parse_prometheus(metrics_text)
    for name, labels, _ in samples:
        if name.startswith((
            "anvil_router_requests_total",
            "anvil_router_redirects_total",
            "anvil_router_admission_rejections_total",
            "anvil_router_prompt_tokens_total",
            "anvil_router_completion_tokens_total",
            "anvil_router_ttft_seconds",
            "anvil_router_e2e_seconds",
        )):
            assert set(labels) <= _ALLOWED_LABEL_NAMES

    assert types["anvil_router_process_start_time_seconds"] == "gauge"
    assert types["anvil_router_decision_buffer_requests"] == "gauge"
    assert _sum_samples(
        samples, "anvil_router_requests_total",
        alias="llm.primary", tier="primary-local", model="synth-model-a", outcome="served",
    ) == 1.0
    assert _sum_samples(
        samples, "anvil_router_prompt_tokens_total",
        alias="llm.primary", tier="primary-local", model="synth-model-a",
    ) == 20.0
    assert _sum_samples(
        samples, "anvil_router_completion_tokens_total",
        alias="llm.primary", tier="primary-local", model="synth-model-a",
    ) == 8.0
    assert _sum_samples(
        samples, "anvil_router_redirects_total",
        alias="llm.primary", tier="secondary-local", model="synth-model-b", reason="health_http",
    ) == 1.0
    assert _sum_samples(
        samples, "anvil_router_admission_rejections_total",
        alias="llm.primary", reason="over_context",
    ) == 1.0
    assert _sum_samples(
        samples, "anvil_router_admission_rejections_total",
        alias="llm.primary", reason="tools_unsupported",
    ) == 1.0
    assert _sum_samples(
        samples, "anvil_router_admission_rejections_total",
        alias="llm.secondary", reason="quiesced",
    ) == 1.0
    assert _sum_samples(
        samples, "anvil_router_admission_rejections_total",
        alias=UNKNOWN_LABEL, tier=UNKNOWN_LABEL, model=UNKNOWN_LABEL, reason="unknown_model",
    ) == 1.0
    assert _sum_samples(
        samples, "anvil_router_admission_rejections_total",
        alias="llm.secondary", tier="secondary-local", reason="route_held",
    ) == 1.0
    assert _sum_samples(
        samples, "anvil_router_requests_total",
        alias="llm.secondary", tier="secondary-local", outcome="error",
    ) == 1.0
    assert _sum_samples(
        samples, "anvil_router_requests_total",
        alias="llm.secondary", tier="secondary-local", outcome="cancelled",
    ) == 1.0

    # Filtered scrape includes llm.primary and omits llm.secondary
    _, f_samples = _parse_prometheus(f_text)
    f_aliases = {
        labels["alias"]
        for name, labels, _ in f_samples
        if name == "anvil_router_requests_total"
    }
    assert f_aliases == {"llm.primary"}


def test_thread_safety_under_concurrent_updates():
    metrics = RouterMetrics.from_config(_make_config())
    threads_count = 8
    per_thread = 100
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            outcome = REQUEST_OUTCOMES[idx % len(REQUEST_OUTCOMES)]
            for _ in range(per_thread):
                metrics.record_request(
                    alias="llm.primary",
                    tier="primary-local",
                    model="synth-model-a",
                    outcome=outcome,
                    prompt_tokens=3,
                    completion_tokens=2,
                    e2e_seconds=0.1,
                    ttft_seconds=0.05,
                )
                metrics.record_redirect(
                    alias="llm.primary",
                    tier="secondary-local",
                    model="synth-model-b",
                    reason="health_http_503",
                )
                metrics.record_admission_rejection(
                    alias="llm.primary",
                    tier="primary-local",
                    model="synth-model-a",
                    reason="quiesced",
                )
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(threads_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    snap = metrics.snapshot()
    expected = threads_count * per_thread
    assert sum(snap["requests_total"].values()) == expected
    assert sum(snap["redirects_total"].values()) == expected
    assert sum(snap["admission_rejections_total"].values()) == expected
    assert sum(snap["prompt_tokens_total"].values()) == expected * 3
    assert sum(snap["completion_tokens_total"].values()) == expected * 2
    assert sum(h["count"] for h in snap["ttft_seconds"].values()) == expected
    assert sum(h["count"] for h in snap["e2e_seconds"].values()) == expected
    assert math.isclose(
        sum(h["sum_seconds"] for h in snap["e2e_seconds"].values()),
        expected * 0.1,
        rel_tol=1e-9,
    )


@pytest.mark.skipif(os.name != "posix", reason="metrics_scrape_token_file requires POSIX O_NOFOLLOW")
def test_metrics_scrape_token_gates_endpoint_and_isolates_scopes(tmp_path):
    from anvil_serving.control_plane.authorization import load_authorization_policy

    scrape_token = "synth-metrics-scrape-token-0123456789"
    operator_token = "synth-usage-operator-token-0123456789"
    inference_token = "synth-inference-auth-token-0123456789"

    token_file = tmp_path / "metrics-scrape.token"
    token_file.write_text(scrape_token + "\n", encoding="utf-8")
    token_file.chmod(0o600)

    policy_file = tmp_path / "policy.json"
    policy_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "clients": [
                    {
                        "id": "usage-reader",
                        "scopes": ["workloads:read"],
                        "credential_env": "SYNTH_USAGE_READ_TOKEN",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    policy = load_authorization_policy(
        str(policy_file),
        env={"SYNTH_USAGE_READ_TOKEN": operator_token},
        legacy_token=inference_token,
    )

    config = _make_config()
    routing = RoutingBackend(
        config,
        {
            "primary-local": _CountingBackend(prompt_tokens=15, completion_tokens=6),
            "secondary-local": _CountingBackend(),
        },
        availability=_StubAvailability(),
        capacity_metrics=_stub_metrics,
        start_background=False,
    )
    server_cfg = ServerConfig(
        auth_env="SYNTH_INFERENCE_TOKEN",
        metrics_scrape_token_file=str(token_file),
    )
    httpd = make_server(
        "127.0.0.1",
        0,
        routing,
        auth_token=inference_token,
        authorization_policy=policy,
        server_config=server_cfg,
    )
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        host, port = httpd.server_address[:2]

        # Valid scrape token succeeds on GET /metrics (and trailing slash).
        for metrics_path in (PROMETHEUS_ENDPOINT, PROMETHEUS_ENDPOINT + "/"):
            status, headers, raw = http_get(host, port, metrics_path, token=scrape_token)
            assert status == 200
            assert headers["Content-Type"] == "text/plain; version=0.0.4; charset=utf-8"
            assert "anvil_router_requests_total" in raw.decode("utf-8")

        # Missing, invalid, inference, and operator tokens are all rejected on GET /metrics with zero leakage.
        for bad_token in (None, "wrong-scrape-token-value", inference_token, operator_token):
            status, _, raw = http_get(host, port, PROMETHEUS_ENDPOINT, token=bad_token)
            assert status == 401
            assert b"anvil_router_" not in raw

        # x-api-key header carrying scrape token is rejected (Bearer-only).
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request("GET", PROMETHEUS_ENDPOINT, headers={"x-api-key": scrape_token})
            resp = conn.getresponse()
            body = resp.read()
            assert resp.status == 401
            assert b"anvil_router_" not in body
        finally:
            conn.close()

        # Duplicate Authorization headers fail closed.
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.putrequest("GET", PROMETHEUS_ENDPOINT)
            conn.putheader("Authorization", f"Bearer {scrape_token}")
            conn.putheader("Authorization", "Bearer extra-token")
            conn.endheaders()
            resp = conn.getresponse()
            body = resp.read()
            assert resp.status == 401
            assert b"anvil_router_" not in body
        finally:
            conn.close()

        # Scrape token is strictly denied on /v1/admin/usage/metrics and inference/metadata routes.
        usage_status, _, _ = http_get(host, port, USAGE_METRICS_ENDPOINT, token=scrape_token)
        assert usage_status == 403
        for denied_path in ("/v1/models", "/v1/stats", "/v1/router/status"):
            status, _, _ = http_get(host, port, denied_path, token=scrape_token)
            assert status == 401

        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request(
                "POST",
                "/v1/chat/completions",
                body=json.dumps({"model": "llm.primary", "messages": [{"role": "user", "content": "hi"}]}),
                headers={"Authorization": f"Bearer {scrape_token}", "Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 401
        finally:
            conn.close()

        # Inference token continues to serve chat completions; operator token passes scope auth on usage metrics.
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request(
                "POST",
                "/v1/chat/completions",
                body=json.dumps({"model": "llm.primary", "messages": [{"role": "user", "content": "hi"}]}),
                headers={"Authorization": f"Bearer {inference_token}", "Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 200
        finally:
            conn.close()

        op_status, _, _ = http_get(host, port, USAGE_METRICS_ENDPOINT, token=operator_token)
        assert op_status != 403
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

    # Startup refuses token reuse matching either front-door auth_token or a scoped policy credential.
    dup_auth_file = tmp_path / "dup-auth.token"
    dup_auth_file.write_text(inference_token, encoding="utf-8")
    dup_auth_file.chmod(0o600)
    with pytest.raises(ValueError, match="distinct from front-door auth token"):
        make_server(
            "127.0.0.1",
            0,
            routing,
            auth_token=inference_token,
            server_config=ServerConfig(metrics_scrape_token_file=str(dup_auth_file)),
        )

    dup_op_file = tmp_path / "dup-op.token"
    dup_op_file.write_text(operator_token, encoding="utf-8")
    dup_op_file.chmod(0o600)
    with pytest.raises(ValueError, match="distinct from scoped authorization credentials"):
        make_server(
            "127.0.0.1",
            0,
            routing,
            auth_token=inference_token,
            authorization_policy=policy,
            server_config=ServerConfig(metrics_scrape_token_file=str(dup_op_file)),
        )

    # Non-inference/workloads scopes (e.g. node-admin:bootstrap) must also be rejected.
    bootstrap_token = "synth-bootstrap-admin-token-0123456789"
    bootstrap_policy_file = tmp_path / "bootstrap-policy.json"
    bootstrap_policy_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "clients": [
                    {
                        "id": "bootstrap-admin",
                        "scopes": ["node-admin:bootstrap"],
                        "credential_env": "SYNTH_BOOTSTRAP_TOKEN",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    bootstrap_policy = load_authorization_policy(
        str(bootstrap_policy_file),
        env={"SYNTH_BOOTSTRAP_TOKEN": bootstrap_token},
        legacy_token=inference_token,
    )
    dup_bootstrap_file = tmp_path / "dup-bootstrap.token"
    dup_bootstrap_file.write_text(bootstrap_token, encoding="utf-8")
    dup_bootstrap_file.chmod(0o600)
    with pytest.raises(ValueError, match="distinct from scoped authorization credentials"):
        make_server(
            "127.0.0.1",
            0,
            routing,
            auth_token=inference_token,
            authorization_policy=bootstrap_policy,
            server_config=ServerConfig(metrics_scrape_token_file=str(dup_bootstrap_file)),
        )

    # Reserved device-key prefix (ask_) must always be rejected.
    ask_token_file = tmp_path / "ask-prefix.token"
    ask_token_file.write_text("ask_" + "A" * 43, encoding="utf-8")
    ask_token_file.chmod(0o600)
    with pytest.raises(ValueError, match="reserved device-key prefix"):
        make_server(
            "127.0.0.1",
            0,
            routing,
            auth_token=inference_token,
            server_config=ServerConfig(metrics_scrape_token_file=str(ask_token_file)),
        )

    # Direct KeyStore collision (even without ask_ prefix) must also be rejected.
    from unittest.mock import patch

    non_ask_device_file = tmp_path / "device-collision.token"
    non_ask_device_file.write_text("synth-device-collision-token-0123456789", encoding="utf-8")
    non_ask_device_file.chmod(0o600)
    with patch("anvil_serving.router.front_door.KeyStore") as fake_key_store_cls:
        fake_key_store_cls.return_value._router_admission = routing._router_admission
        fake_key_store_cls.return_value.authenticate.return_value = object()
        with pytest.raises(ValueError, match="distinct from device API keys"):
            make_server(
                "127.0.0.1",
                0,
                routing,
                auth_token=inference_token,
                server_config=ServerConfig(
                    api_keys_path=str(tmp_path / "keys.sqlite3"),
                    metrics_scrape_token_file=str(non_ask_device_file),
                ),
            )
