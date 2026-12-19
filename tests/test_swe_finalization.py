import pytest

from anvil_serving.benchmarking.swe_finalization import finalization_notice


def test_budget_notice_triggers_without_extra_calls():
    assert finalization_notice(4097, 4) == ""
    assert "4096 output tokens" in finalization_notice(4096, 4)
    assert "3 model calls" in finalization_notice(4097, 3)
    assert "submit explicitly" in finalization_notice(1, 1)
    for budgets in ((0, 1), (1, 0)):
        with pytest.raises(ValueError):
            finalization_notice(*budgets)
