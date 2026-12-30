"""Unit tests for the unified stdlib engine telemetry adapter registry."""

from __future__ import annotations

import json

import pytest

from anvil_serving.observability.engine_adapters import (
    CANONICAL_METRICS,
    CAPABILITY_METRIC_NAME,
    CAPABILITY_STATES,
    ENGINE_ADAPTERS,
    ENGINE_FAMILIES,
    detect_engine_family,
    get_engine_adapter,
    normalize_engine_family,
    parse_engine_metrics,
    to_capacity_values,
)


def _histogram(prefix: str, buckets: list[tuple[str, int]], count: int, total: float) -> str:
    lines = [f'{prefix}_bucket{{le="{edge}"}} {val}' for edge, val in buckets]
    lines.append(f"{prefix}_count {count}")
    lines.append(f"{prefix}_sum {total}")
    return "\n".join(lines)


def _flare_full_fixture() -> str:
    ttft = _histogram(
        "flare_time_to_first_token_seconds",
        [("0.05", 2), ("0.1", 5), ("0.5", 10), ("+Inf", 10)],
        10,
        1.25,
    )
    e2e = _histogram(
        "flare_request_e2e_seconds",
        [("0.5", 1), ("2", 7), ("10", 10), ("+Inf", 10)],
        10,
        18.5,
    )
    itl = _histogram(
        "flare_inter_token_latency_seconds",
        [("0.01", 40), ("0.05", 100), ("+Inf", 100)],
        100,
        2.0,
    )
    return "\n".join(
        [
            "# HELP flare_active_requests Active scheduler requests.",
            "# TYPE flare_active_requests gauge",
            "flare_active_requests 4",
            "flare_pending_requests 2",
            "flare_requests_completed_total 120",
            "flare_requests_cancelled_total 3",
            "flare_requests_failed_total 1",
            "flare_preemptions_total 2",
            "flare_input_tokens_total 50000",
            "flare_output_tokens_total 19953",
            "flare_decode_tokens_total 19000",
            "flare_generated_tokens_last_minute 7200",
            "flare_kv_cache_usage_ratio 0.35",
            "flare_total_kv_tokens 500000",
            "flare_free_kv_tokens 325000",
            "flare_cached_kv_tokens 80000",
            "flare_request_kv_tokens 175000",
            "flare_cache_lookups_total 200",
            "flare_cache_hits_total 150",
            "flare_cache_lookup_tokens_total 40000",
            "flare_cache_reused_tokens_total 30000",
            ttft,
            e2e,
            itl,
            "process_cpu_seconds_total 42.0",
        ]
    ) + "\n"


def _vllm_clean_fixture() -> str:
    return "\n".join(
        [
            'vllm:num_requests_running{model_name="synthetic-model-a",tp_rank="0",pp_rank="0"} 3',
            'vllm:num_requests_running{model_name="synthetic-model-a",tp_rank="1",pp_rank="0"} 3',
            'vllm:num_requests_waiting{model_name="synthetic-model-a",tp_rank="0",pp_rank="0"} 5',
            'vllm:request_success_total{model_name="synthetic-model-a",finished_reason="stop"} 10',
            'vllm:request_success_total{model_name="synthetic-model-a",finished_reason="length"} 4',
            'vllm:num_preemptions_total{model_name="synthetic-model-a"} 1',
            'vllm:prompt_tokens_total{model_name="synthetic-model-a"} 4000',
            'vllm:generation_tokens_total{model_name="synthetic-model-a"} 1200',
            'vllm:kv_cache_usage_perc{model_name="synthetic-model-a"} 0.42',
            'vllm:prefix_cache_queries_total{model_name="synthetic-model-a"} 100',
            'vllm:prefix_cache_hits_total{model_name="synthetic-model-a"} 60',
            'vllm:mm_cache_queries_total{model_name="synthetic-model-a"} 8',
            'vllm:mm_cache_hits_total{model_name="synthetic-model-a"} 6',
            'vllm:time_to_first_token_seconds_bucket{model_name="synthetic-model-a",le="0.1"} 3',
            'vllm:time_to_first_token_seconds_bucket{model_name="synthetic-model-a",le="1"} 5',
            'vllm:time_to_first_token_seconds_bucket{model_name="synthetic-model-a",le="+Inf"} 5',
            'vllm:time_to_first_token_seconds_count{model_name="synthetic-model-a"} 5',
            'vllm:time_to_first_token_seconds_sum{model_name="synthetic-model-a"} 0.9',
        ]
    ) + "\n"


def _sglang_fixture() -> str:
    return "\n".join(
        [
            'sglang:num_running_reqs{model_name="synthetic-model-b",dp_rank="0",tp_rank="0",pp_rank="0"} 2',
            'sglang:num_running_reqs{model_name="synthetic-model-b",dp_rank="0",tp_rank="1",pp_rank="0"} 2',
            'sglang:num_running_reqs{model_name="synthetic-model-b",dp_rank="1",tp_rank="0",pp_rank="0"} 3',
            'sglang:num_queue_reqs{model_name="synthetic-model-b",dp_rank="0",tp_rank="0",pp_rank="0"} 4',
            'sglang:num_queue_reqs{model_name="synthetic-model-b",dp_rank="1",tp_rank="0",pp_rank="0"} 5',
            'sglang:token_usage{model_name="synthetic-model-b",dp_rank="0",tp_rank="0",pp_rank="0"} 0.25',
            'sglang:token_usage{model_name="synthetic-model-b",dp_rank="1",tp_rank="0",pp_rank="0"} 0.75',
            'sglang:generation_tokens_total{model_name="synthetic-model-b",dp_rank="0",tp_rank="0",pp_rank="0"} 12',
            'sglang:generation_tokens_total{model_name="synthetic-model-b",dp_rank="1",tp_rank="0",pp_rank="0"} 18',
            'sglang:gen_throughput{model_name="synthetic-model-b",dp_rank="0",tp_rank="0",pp_rank="0"} 42.5',
            'sglang:gen_throughput{model_name="synthetic-model-b",dp_rank="1",tp_rank="0",pp_rank="0"} 57.5',
            'sglang:cache_hit_rate{model_name="synthetic-model-b",dp_rank="0",tp_rank="0",pp_rank="0"} 0.25',
            'sglang:cache_hit_rate{model_name="synthetic-model-b",dp_rank="1",tp_rank="0",pp_rank="0"} 0.75',
        ]
    ) + "\n"


def _llamacpp_fixture() -> str:
    return "\n".join(
        [
            'llamacpp:requests_processing{model="synthetic-model-c"} 2',
            'llamacpp:requests_deferred{model="synthetic-model-c"} 1',
            'llamacpp:prompt_tokens_total{model="synthetic-model-c"} 800',
            'llamacpp:tokens_predicted_total{model="synthetic-model-c"} 350',
            'llamacpp:predicted_tokens_seconds{model="synthetic-model-c"} 64.5',
            'llamacpp:kv_cache_usage_ratio{model="synthetic-model-c"} 0.5',
        ]
    ) + "\n"


def _tensorfold_fixture() -> str:
    return "\n".join(
        [
            'tensorfold:anvil_contract_info{version="1"} 1',
            "tensorfold:requests_running 2",
            "tensorfold:requests_waiting 1",
            "tensorfold:anvil_kv_allocation_available 1",
            'tensorfold:anvil_kv_pool_info{scope="global_logical_decode_kv_pool"} 1',
            "tensorfold:anvil_kv_pool_partitions 1",
            "tensorfold:anvil_kv_allocated_pages 25",
            "tensorfold:anvil_kv_free_pages 75",
            "tensorfold:anvil_kv_total_pages 100",
            "tensorfold:anvil_kv_reserved_pages 5",
            "tensorfold:anvil_kv_page_size_tokens 128",
            'tensorfold:kv_cache_usage_ratio{pool="0"} 0.125',
            'tensorfold:anvil_prefill_to_first_token_seconds_bucket{le="0.1"} 4',
            'tensorfold:anvil_prefill_to_first_token_seconds_bucket{le="+Inf"} 4',
            "tensorfold:anvil_prefill_to_first_token_seconds_count 4",
            "tensorfold:anvil_prefill_to_first_token_seconds_sum 0.2",
        ]
    ) + "\n"


def _ignis_fixture() -> str:
    ttft = _histogram(
        "ignis:time_to_first_token_seconds",
        [("0.05", 2), ("0.5", 6), ("+Inf", 6)],
        6,
        0.75,
    )
    return "\n".join(
        [
            "ignis:requests_running 1",
            "ignis:requests_waiting 3",
            "ignis:requests_completed_total 9",
            "ignis:requests_cancelled_total 1",
            "ignis:requests_failed_total 0",
            "ignis:input_tokens_total 2048",
            "ignis:output_tokens_total 512",
            "ignis:kv_cache_usage_ratio 0.2",
            ttft,
        ]
    ) + "\n"


def test_registry_covers_all_engine_families_and_aliases():
    assert set(ENGINE_ADAPTERS) == set(ENGINE_FAMILIES)
    assert normalize_engine_family("vllm-v0.8.0") == "vllm"
    assert normalize_engine_family("SGLang-v0.4.3-custom") == "sglang"
    assert normalize_engine_family("HyperFlare-v0.7.10") == "flare"
    assert normalize_engine_family("flare-1p1d") == "flare"
    assert normalize_engine_family("llama.cpp") == "llamacpp"
    assert normalize_engine_family("llama-cpp") == "llamacpp"
    assert normalize_engine_family("tensorfold-v1") == "tensorfold"
    assert normalize_engine_family("ignis-beta") == "ignis"
    assert normalize_engine_family(None) == "none"
    assert normalize_engine_family("") == "none"
    assert normalize_engine_family("unknown-engine") == "unknown"
    assert get_engine_adapter("hyperflare").family == "flare"
    assert get_engine_adapter("unknown-engine") is None
    assert get_engine_adapter("llamacpp").query_model_param is True


@pytest.mark.parametrize(
    ("family", "payload", "expected_running", "expected_waiting", "expected_kv"),
    [
        ("vllm", _vllm_clean_fixture(), 3.0, 5.0, 0.42),
        ("sglang", _sglang_fixture(), 5.0, 9.0, 0.5),
        ("flare", _flare_full_fixture(), 4.0, 2.0, 0.35),
        ("llamacpp", _llamacpp_fixture(), 2.0, 1.0, 0.5),
        ("tensorfold", _tensorfold_fixture(), 2.0, 1.0, 0.25),
        ("ignis", _ignis_fixture(), 1.0, 3.0, 0.2),
    ],
)
def test_auto_detect_and_parse_all_six_engine_families(
    family, payload, expected_running, expected_waiting, expected_kv
):
    assert detect_engine_family(payload) == family
    assert detect_engine_family(payload.encode("utf-8")) == family

    result = parse_engine_metrics(payload)
    assert result.engine == family
    assert result.status == "available"
    assert result.reason is None
    assert result.values["anvil_engine_requests_running"] == pytest.approx(expected_running)
    assert result.values["anvil_engine_requests_waiting"] == pytest.approx(expected_waiting)
    assert result.values["anvil_engine_kv_cache_usage_ratio"] == pytest.approx(expected_kv)
    assert result.capabilities["anvil_engine_requests_running"] == "exposed"
    assert result.capabilities["anvil_engine_requests_waiting"] == "exposed"
    assert result.capabilities["anvil_engine_kv_cache_usage_ratio"] == "exposed"
    assert set(result.capabilities) == set(CANONICAL_METRICS)
    assert set(result.capabilities.values()) <= set(CAPABILITY_STATES)

    # Verify JSON-safe serialization and capability records.
    encoded = json.dumps(result.to_dict(), allow_nan=False)
    assert encoded
    records = result.to_records()
    cap_records = [r for r in records if r["name"] == CAPABILITY_METRIC_NAME]
    assert len(cap_records) == len(CANONICAL_METRICS)


def test_flare_full_mapping_kv_prefix_reuse_and_histograms():
    result = parse_engine_metrics(_flare_full_fixture())
    assert result.engine == "flare"
    assert result.status == "available"

    expected_values = {
        "anvil_engine_requests_running": 4.0,
        "anvil_engine_requests_waiting": 2.0,
        "anvil_engine_requests_completed_total": 120.0,
        "anvil_engine_requests_cancelled_total": 3.0,
        "anvil_engine_requests_failed_total": 1.0,
        "anvil_engine_preemptions_total": 2.0,
        "anvil_engine_input_tokens_total": 50000.0,
        "anvil_engine_output_tokens_total": 19953.0,
        "anvil_engine_decode_tokens_total": 19000.0,
        "anvil_engine_generation_throughput_tokens_per_second": 120.0,
        "anvil_engine_kv_cache_usage_ratio": 0.35,
        "anvil_engine_kv_cache_total_tokens": 500000.0,
        "anvil_engine_kv_cache_free_tokens": 325000.0,
        "anvil_engine_kv_cache_cached_tokens": 80000.0,
        "anvil_engine_kv_cache_request_tokens": 175000.0,
        "anvil_engine_prefix_cache_queries_total": 200.0,
        "anvil_engine_prefix_cache_hits_total": 150.0,
        "anvil_engine_prefix_cache_hit_ratio": 0.75,
        "anvil_engine_prefix_cache_lookup_tokens_total": 40000.0,
        "anvil_engine_prefix_cache_reused_tokens_total": 30000.0,
        "anvil_engine_prefix_cache_reuse_ratio": 0.75,
    }
    for key, expected in expected_values.items():
        assert result.values[key] == pytest.approx(expected), key
        assert result.capabilities[key] == "exposed", key

    assert result.histograms["anvil_engine_ttft_seconds"].count == 10.0
    assert result.histograms["anvil_engine_ttft_seconds"].sum == pytest.approx(1.25)
    assert result.histograms["anvil_engine_e2e_seconds"].count == 10.0
    assert result.histograms["anvil_engine_e2e_seconds"].sum == pytest.approx(18.5)
    assert result.histograms["anvil_engine_itl_seconds"].count == 100.0
    assert result.histograms["anvil_engine_itl_seconds"].sum == pytest.approx(2.0)
    for hist_key in (
        "anvil_engine_ttft_seconds",
        "anvil_engine_e2e_seconds",
        "anvil_engine_itl_seconds",
    ):
        assert result.capabilities[hist_key] == "exposed"

    # Legacy capacity key projection parity
    legacy = to_capacity_values(result)
    assert legacy["requests_running"] == 4.0
    assert legacy["requests_waiting"] == 2.0
    assert legacy["kv_cache_usage_fraction"] == 0.35
    assert legacy["generation_tokens_total"] == 19953.0
    assert legacy["generation_throughput_tokens_per_second"] == 120.0
    assert legacy["prefix_cache_hit_rate"] == 0.75


def test_flare_legacy_alias_names_and_absent_sources_never_become_zero():
    payload = "\n".join(
        [
            "flare_http_inflight_requests 3",
            "flare_generated_tokens_total 500",
            "flare_cache_lookups_total 0",
            "flare_cache_hits_total 0",
            "flare_cache_lookup_tokens_total 0",
            "flare_cache_reused_tokens_total 0",
            'flare_time_to_first_token_seconds_bucket{le="0.1"} 0',
            'flare_time_to_first_token_seconds_bucket{le="+Inf"} 0',
            "flare_time_to_first_token_seconds_count 0",
            "flare_time_to_first_token_seconds_sum 0",
        ]
    )
    result = parse_engine_metrics(payload)
    assert result.engine == "flare"
    assert result.values["anvil_engine_requests_running"] == 3.0
    assert result.sources["anvil_engine_requests_running"] == "flare_http_inflight_requests"
    assert result.values["anvil_engine_output_tokens_total"] == 500.0
    assert result.sources["anvil_engine_output_tokens_total"] == "flare_generated_tokens_total"

    # Zero-denominator ratios & zero-count histograms report not_yet_observed, never 0.0 ratio.
    assert "anvil_engine_prefix_cache_hit_ratio" not in result.values
    assert result.capabilities["anvil_engine_prefix_cache_hit_ratio"] == "not_yet_observed"
    assert "anvil_engine_prefix_cache_reuse_ratio" not in result.values
    assert result.capabilities["anvil_engine_prefix_cache_reuse_ratio"] == "not_yet_observed"
    assert result.capabilities["anvil_engine_ttft_seconds"] == "not_yet_observed"

    # Missing metrics are never fabricated as zeros.
    for absent in (
        "anvil_engine_requests_waiting",
        "anvil_engine_kv_cache_usage_ratio",
        "anvil_engine_kv_cache_total_tokens",
        "anvil_engine_kv_cache_free_tokens",
        "anvil_engine_kv_cache_cached_tokens",
        "anvil_engine_kv_cache_request_tokens",
        "anvil_engine_e2e_seconds",
        "anvil_engine_itl_seconds",
        "anvil_engine_decode_tokens_total",
    ):
        assert absent not in result.values
        assert result.capabilities[absent] == "not_exposed", absent


def test_none_and_empty_metrics_degrade_to_readiness_only():
    for empty in (None, "", "   \n# comment only\n", "process_cpu_seconds_total 1.5\n"):
        assert detect_engine_family(empty) == "none"
        result = parse_engine_metrics(empty)
        assert result.engine == "none"
        assert result.status == "readiness_only"
        assert result.reason == "metrics_not_exposed"
        assert result.values == {}
        assert result.histograms == {}
        assert all(state == "not_exposed" for state in result.capabilities.values())

    explicit_none = parse_engine_metrics("vllm:num_requests_running 5\n", engine="none")
    assert explicit_none.engine == "none"
    assert explicit_none.status == "readiness_only"
    assert explicit_none.values == {}


def test_unsupported_metrics_marked_unsupported():
    result = parse_engine_metrics(_llamacpp_fixture())
    assert result.engine == "llamacpp"
    assert result.capabilities["anvil_engine_preemptions_total"] == "unsupported"
    assert result.capabilities["anvil_engine_kv_cache_total_tokens"] == "unsupported"
    assert result.capabilities["anvil_engine_ttft_seconds"] == "unsupported"
    assert result.capabilities["anvil_engine_requests_running"] == "exposed"
    assert "anvil_engine_preemptions_total" not in result.values


def test_conflicting_engine_prefixes_fail_closed():
    mixed = "flare_active_requests 2\nvllm:num_requests_running 9\n"
    assert detect_engine_family(mixed) == "unknown"

    auto_result = parse_engine_metrics(mixed)
    assert auto_result.engine == "unknown"
    assert auto_result.status == "unavailable"
    assert auto_result.reason == "conflicting_engine_prefixes"
    assert auto_result.values == {}
    assert all(state == "unknown" for state in auto_result.capabilities.values())

    declared_result = parse_engine_metrics(mixed, engine="flare")
    assert declared_result.status == "unavailable"
    assert declared_result.reason == "conflicting_engine_prefixes"
    assert declared_result.values == {}

    # Explicit opt-in for legacy declared-engine filtering ignores foreign prefixes.
    compat_result = parse_engine_metrics(mixed, engine="flare", allow_foreign_prefixes=True)
    assert compat_result.status == "available"
    assert compat_result.values == {"anvil_engine_requests_running": 2.0}

    mismatch = parse_engine_metrics("flare_active_requests 2\n", engine="vllm")
    assert mismatch.status == "unavailable"
    assert mismatch.reason == "engine_prefix_mismatch"
    assert mismatch.values == {}


def test_unexpected_and_ambiguous_model_labels_fail_closed():
    multi_model = (
        'vllm:num_requests_running{model_name="synthetic-model-a"} 2\n'
        'vllm:num_requests_running{model_name="synthetic-model-b"} 4\n'
    )
    ambiguous = parse_engine_metrics(multi_model)
    assert ambiguous.status == "unavailable"
    assert ambiguous.reason == "ambiguous_multi_model_scope"
    assert ambiguous.values == {}
    assert all(state == "unknown" for state in ambiguous.capabilities.values())

    unexpected = parse_engine_metrics(multi_model, expected_model="synthetic-model-a")
    assert unexpected.status == "unavailable"
    assert unexpected.reason == "unexpected_model_label"
    assert unexpected.values == {}

    filtered = parse_engine_metrics(
        multi_model, expected_model="synthetic-model-a", strict_model_scope=False
    )
    assert filtered.status == "available"
    assert filtered.observed_model == "synthetic-model-a"
    assert filtered.values["anvil_engine_requests_running"] == 2.0


def test_invalid_values_divergent_schedulers_and_bad_histograms_fail_closed():
    bad_samples = "\n".join(
        [
            "flare_active_requests 2",
            "flare_kv_cache_usage_ratio 1.25",
            "flare_preemptions_total -1",
            "flare_generated_tokens_last_minute +Inf",
            "flare_cache_lookups_total 10",
            "flare_cache_hits_total 12",
            "flare_cache_lookup_tokens_total 50",
            "flare_cache_reused_tokens_total 75",
            'flare_time_to_first_token_seconds_bucket{le="0.1"} 5',
            'flare_time_to_first_token_seconds_bucket{le="+Inf"} 3',
            "flare_time_to_first_token_seconds_count 3",
            "flare_time_to_first_token_seconds_sum 0.5",
        ]
    )
    result = parse_engine_metrics(bad_samples)
    assert result.status == "available"
    assert result.values["anvil_engine_requests_running"] == 2.0
    for invalid_metric in (
        "anvil_engine_kv_cache_usage_ratio",
        "anvil_engine_preemptions_total",
        "anvil_engine_generation_throughput_tokens_per_second",
        "anvil_engine_prefix_cache_hit_ratio",
        "anvil_engine_prefix_cache_reuse_ratio",
        "anvil_engine_ttft_seconds",
    ):
        assert invalid_metric not in result.values
        assert invalid_metric not in result.histograms
        assert result.capabilities[invalid_metric] == "unknown", invalid_metric

    divergent = (
        'vllm:num_requests_running{dp_rank="0",tp_rank="0"} 2\n'
        'vllm:num_requests_running{dp_rank="0",tp_rank="0"} 5\n'
        'vllm:num_requests_waiting{dp_rank="0",tp_rank="0"} 1\n'
    )
    div_result = parse_engine_metrics(divergent)
    assert "anvil_engine_requests_running" not in div_result.values
    assert div_result.capabilities["anvil_engine_requests_running"] == "unknown"
    assert div_result.values["anvil_engine_requests_waiting"] == 1.0


def test_tensorfold_kv_derived_and_inconsistent_fail_closed():
    ok = parse_engine_metrics(_tensorfold_fixture())
    assert ok.values["anvil_engine_kv_cache_total_tokens"] == 12800.0
    assert ok.values["anvil_engine_kv_cache_free_tokens"] == 9600.0
    assert ok.values["anvil_engine_kv_cache_request_tokens"] == 3200.0
    assert ok.values["anvil_engine_kv_cache_usage_ratio"] == pytest.approx(0.25)
    assert ok.histograms["anvil_engine_ttft_seconds"].count == 4.0

    # Partitioned KV without temporary twin count degrades to not_exposed.
    part_missing = _tensorfold_fixture().replace(
        "anvil_kv_pool_partitions 1", "anvil_kv_pool_partitions 2"
    )
    pm = parse_engine_metrics(part_missing)
    assert "anvil_engine_kv_cache_total_tokens" not in pm.values
    assert pm.capabilities["anvil_engine_kv_cache_total_tokens"] == "not_exposed"

    # Inconsistent page sum fails closed to unknown.
    bad_pages = _tensorfold_fixture().replace(
        "anvil_kv_allocated_pages 25", "anvil_kv_allocated_pages 30"
    )
    bp = parse_engine_metrics(bad_pages)
    assert "anvil_engine_kv_cache_total_tokens" not in bp.values
    assert bp.capabilities["anvil_engine_kv_cache_total_tokens"] == "unknown"


def test_malformed_oversized_and_unknown_prefix_fail_closed():
    assert detect_engine_family(b"\xff\xfe") == "unknown"
    bad_utf8 = parse_engine_metrics(b"\xff\xfe")
    assert bad_utf8.status == "unavailable"
    assert bad_utf8.reason == "metrics_malformed"

    oversized = "flare_active_requests 1\n" * 10
    big = parse_engine_metrics(oversized, max_bytes=32)
    assert big.status == "unavailable"
    assert big.reason == "metrics_oversized"
    assert big.values == {}

    malformed = 'flare_active_requests{broken="unterminated 1\n'
    assert detect_engine_family(malformed) == "unknown"
    mal_result = parse_engine_metrics(malformed)
    assert mal_result.status == "unavailable"
    assert mal_result.reason == "metrics_malformed"

    unknown_prefix = "custom_engine_requests_running 7\n"
    assert detect_engine_family(unknown_prefix) == "unknown"
    unk_result = parse_engine_metrics(unknown_prefix)
    assert unk_result.status == "unavailable"
    assert unk_result.reason == "unknown_engine_prefix"
    assert unk_result.values == {}

    vllm_result = parse_engine_metrics(_vllm_clean_fixture())
    assert vllm_result.values["anvil_engine_requests_completed_total"] == 14.0
    assert vllm_result.values["anvil_engine_prefix_cache_hit_ratio"] == pytest.approx(0.6)
    assert vllm_result.values["anvil_engine_multimodal_cache_queries_total"] == 8.0
    assert vllm_result.values["anvil_engine_multimodal_cache_hits_total"] == 6.0
    assert vllm_result.histograms["anvil_engine_ttft_seconds"].count == 5.0


def test_ignis_underscore_prefix_and_mixed_malformed_line_fail_closed():
    ignis_alt = "ignis_requests_running 2\nignis_requests_waiting 1\n"
    assert detect_engine_family(ignis_alt) == "ignis"
    alt_res = parse_engine_metrics(ignis_alt)
    assert alt_res.status == "available"
    assert alt_res.values["anvil_engine_requests_running"] == 2.0
    assert alt_res.values["anvil_engine_requests_waiting"] == 1.0

    mixed_malformed = 'flare_active_requests 2\nvllm:num_requests_running{broken 1\n'
    res = parse_engine_metrics(mixed_malformed)
    assert res.status == "unavailable"
    assert res.reason == "metrics_malformed"
    assert res.values == {}


def test_multi_scheduler_histogram_aggregation_deduplicates_tp_ranks():
    payload = "\n".join(
        [
            'vllm:time_to_first_token_seconds_bucket{dp_rank="0",tp_rank="0",le="0.1"} 2',
            'vllm:time_to_first_token_seconds_bucket{dp_rank="0",tp_rank="0",le="+Inf"} 3',
            'vllm:time_to_first_token_seconds_count{dp_rank="0",tp_rank="0"} 3',
            'vllm:time_to_first_token_seconds_sum{dp_rank="0",tp_rank="0"} 0.4',
            'vllm:time_to_first_token_seconds_bucket{dp_rank="0",tp_rank="1",le="0.1"} 2',
            'vllm:time_to_first_token_seconds_bucket{dp_rank="0",tp_rank="1",le="+Inf"} 3',
            'vllm:time_to_first_token_seconds_count{dp_rank="0",tp_rank="1"} 3',
            'vllm:time_to_first_token_seconds_sum{dp_rank="0",tp_rank="1"} 0.4',
            'vllm:time_to_first_token_seconds_bucket{dp_rank="1",tp_rank="0",le="0.1"} 1',
            'vllm:time_to_first_token_seconds_bucket{dp_rank="1",tp_rank="0",le="+Inf"} 4',
            'vllm:time_to_first_token_seconds_count{dp_rank="1",tp_rank="0"} 4',
            'vllm:time_to_first_token_seconds_sum{dp_rank="1",tp_rank="0"} 1.1',
        ]
    )
    res = parse_engine_metrics(payload)
    hist = res.histograms["anvil_engine_ttft_seconds"]
    assert hist.count == 7.0
    assert hist.sum == pytest.approx(1.5)
    assert hist.buckets == {"0.1": 3.0, "+Inf": 7.0}
    assert res.capabilities["anvil_engine_ttft_seconds"] == "exposed"


def test_detect_engine_family_rejects_mixed_malformed_line():
    # A valid line beside a broken line must not mask a potential conflict.
    assert detect_engine_family('flare_active_requests 2\nvllm:num_requests_running{bad 1\n') == "unknown"


def test_label_escape_decoding_preserves_literal_backslash_n_and_rejects_invalid_escape():
    # In Prometheus text format, \\n decodes to literal backslash + 'n', not backslash + newline.
    escaped_payload = r'vllm:num_requests_running{model="foo\\nbar"} 2' + "\n"
    matched = parse_engine_metrics(escaped_payload, expected_model=r"foo\nbar")
    assert matched.status == "available"
    assert matched.observed_model == r"foo\nbar"
    assert matched.values["anvil_engine_requests_running"] == 2.0

    # Must not match backslash + actual newline.
    wrong = parse_engine_metrics(escaped_payload, expected_model="foo\\\nbar")
    assert wrong.status == "unavailable"
    assert wrong.reason == "unexpected_model_label"

    # Single \n decodes to an actual newline, and \\" decodes to backslash + quote.
    newline_quote = r'vllm:num_requests_running{model="a\nb\\\"c"} 3' + "\n"
    nq_res = parse_engine_metrics(newline_quote, expected_model='a\nb\\"c')
    assert nq_res.status == "available"
    assert nq_res.values["anvil_engine_requests_running"] == 3.0

    # Unknown escape sequence fails closed as malformed.
    bad_escape = r'vllm:num_requests_running{model="foo\xbar"} 1' + "\n"
    assert detect_engine_family(bad_escape) == "unknown"
    bad_res = parse_engine_metrics(bad_escape)
    assert bad_res.status == "unavailable"
    assert bad_res.reason == "metrics_malformed"


def test_scheduler_cardinality_cap_enforces_exact_256_limit():
    exact_256 = "\n".join(
        f'vllm:num_requests_running{{dp_rank="{idx}"}} 1' for idx in range(256)
    )
    ok_res = parse_engine_metrics(exact_256)
    assert ok_res.status == "available"
    assert ok_res.values["anvil_engine_requests_running"] == 256.0

    over_256 = "\n".join(
        f'vllm:num_requests_running{{dp_rank="{idx}"}} 1' for idx in range(257)
    )
    cap_res = parse_engine_metrics(over_256)
    assert "anvil_engine_requests_running" not in cap_res.values
    assert cap_res.capabilities["anvil_engine_requests_running"] == "unknown"


def test_derived_ratio_propagates_unknown_source_capability():
    # Negative numerator fails to unknown; derived hit ratio must also be unknown, not not_exposed.
    payload = "flare_cache_lookups_total 100\nflare_cache_hits_total -1\n"
    res = parse_engine_metrics(payload)
    assert res.values["anvil_engine_prefix_cache_queries_total"] == 100.0
    assert "anvil_engine_prefix_cache_hits_total" not in res.values
    assert res.capabilities["anvil_engine_prefix_cache_hits_total"] == "unknown"
    assert "anvil_engine_prefix_cache_hit_ratio" not in res.values
    assert res.capabilities["anvil_engine_prefix_cache_hit_ratio"] == "unknown"

    # Absent source keeps derived ratio as not_exposed.
    missing = "flare_cache_lookups_total 100\n"
    miss_res = parse_engine_metrics(missing)
    assert miss_res.capabilities["anvil_engine_prefix_cache_hit_ratio"] == "not_exposed"


def test_sum_labels_enforces_exact_256_scheduler_cap():
    exact_256 = "\n".join(
        f'vllm:request_success_total{{dp_rank="{idx}",finished_reason="stop"}} 1'
        for idx in range(256)
    )
    ok_res = parse_engine_metrics(exact_256)
    assert ok_res.status == "available"
    assert ok_res.values["anvil_engine_requests_completed_total"] == 256.0

    over_256 = "\n".join(
        f'vllm:request_success_total{{dp_rank="{idx}",finished_reason="stop"}} 1'
        for idx in range(257)
    )
    cap_res = parse_engine_metrics(over_256)
    assert "anvil_engine_requests_completed_total" not in cap_res.values
    assert cap_res.capabilities["anvil_engine_requests_completed_total"] == "unknown"


def test_trailing_comma_with_whitespace_in_labels_fails_closed():
    for bad in (
        'vllm:num_requests_running{model="x", } 1\n',
        'vllm:num_requests_running{model="x",} 1\n',
        'vllm:num_requests_running{model="x",   \t} 1\n',
    ):
        assert detect_engine_family(bad) == "unknown"
        res = parse_engine_metrics(bad)
        assert res.status == "unavailable"
        assert res.reason == "metrics_malformed"

    # Comma inside a quoted label value remains valid.
    valid = 'vllm:num_requests_running{model="a,b"} 2\n'
    ok_res = parse_engine_metrics(valid, expected_model="a,b")
    assert ok_res.status == "available"
    assert ok_res.values["anvil_engine_requests_running"] == 2.0


def test_exact_ignored_names_do_not_mask_unknown_prefixes():
    # Exact "up" and "target_info" degrade to readiness-only.
    for exact in ("up 1\n", 'target_info{service="x"} 1\n'):
        assert detect_engine_family(exact) == "none"
        res = parse_engine_metrics(exact)
        assert res.engine == "none"
        assert res.status == "readiness_only"
        assert res.reason == "metrics_not_exposed"

    # Unknown metrics that merely share a prefix ("up", "target_info") fail closed.
    for unknown in (
        "upstream_requests_running 1\n",
        "uptime_seconds 42\n",
        "update_failures_total 3\n",
        "target_info_extra 1\n",
    ):
        assert detect_engine_family(unknown) == "unknown"
        res = parse_engine_metrics(unknown)
        assert res.engine == "unknown"
        assert res.status == "unavailable"
        assert res.reason == "unknown_engine_prefix"
        assert res.values == {}


def test_lone_surrogate_str_payload_fails_closed():
    assert detect_engine_family("\ud800") == "unknown"
    res = parse_engine_metrics("\ud800")
    assert res.status == "unavailable"
    assert res.reason == "metrics_malformed"
    assert res.values == {}
    assert all(state == "unknown" for state in res.capabilities.values())
