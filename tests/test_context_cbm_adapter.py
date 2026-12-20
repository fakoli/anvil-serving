"""Offline CBM rejection controls. Never run a worker or execute the source fixture."""

import pytest

from anvil_serving.context import providers, search
from anvil_serving.context.export import ContextError
from tests.test_context_authority import authorized


def test_unqualified_cbm_cannot_silently_run_native_search(tmp_path):
    _, permit, _, _ = authorized(tmp_path, {"api.py": b"def choose(value):\n    return value\n"})
    assert providers.native_candidates(permit, "choose").evidence
    with pytest.raises(ContextError, match="^invalid_provider_request$"):
        providers.native_candidates(permit, "choose", strategy="cbm")
    with pytest.raises(ContextError, match="^invalid_strategy$"):
        search.search(permit, "choose", strategy="cbm")
