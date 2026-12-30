"""Closing-review reproducer: absent /metrics degrades to readiness-only for declared families."""
from __future__ import annotations

import pytest

from anvil_serving.observability.engine_adapters import (
    detect_engine_family,
    parse_engine_metrics,
)


@pytest.mark.parametrize(
    "family",
    ["vllm", "sglang", "flare", "llamacpp", "tensorfold", "ignis"],
)
def test_declared_engine_without_metrics_endpoint_degrades_to_readiness_only(family: str) -> None:
    assert detect_engine_family(None) == "none"

    result = parse_engine_metrics(None, engine=family)
    assert result.status == "readiness_only"
    assert result.reason == "metrics_not_exposed"
    assert result.values == {}
    assert result.histograms == {}
