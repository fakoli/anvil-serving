import pytest

from anvil_serving.context.export import ContextError
from anvil_serving.context.search import search
from tests.test_context_authority import authorized


def test_python_return_neighbor_is_local_and_uses_body(tmp_path):
    _, permit, _, _ = authorized(
        tmp_path,
        {
            "api/wrapper.py": b"def do_work():\n    return obj.calculate()\n",
            "api/helper.py": b"def calculate():\n    '''one\ntwo\nthree\nfour\nfive'''\n    return 42\n",
            "others/helper.py": b"def calculate():\n    return 999\n",
            "examples.py": b"# def do_work():\n",
        },
    )
    result = search(permit, "do_work()", strategy="v2")
    result.verify(permit)
    assert [x.label for x in result.records[:2]] == ["api/wrapper.py", "api/helper.py"]
    assert "return 42" in result.records[1].text
    assert not any("999" in x.text for x in result.records)
    assert not any(x.label == "api/helper.py" for x in search(permit, "do_work()").records)


def test_v2_uses_only_grant_and_checks_deadline(tmp_path):
    _, permit, _, _ = authorized(tmp_path)
    assert search(permit, "other", strategy="v2").status == "missing"
    with pytest.raises(ContextError, match="deadline"):
        search(permit, "clock()", strategy="v2", timeout=0)
    with pytest.raises(ContextError, match="invalid_strategy"):
        search(permit, "clock()", strategy="auto")
    calls = iter([False] * 3 + [True])
    with pytest.raises(ContextError, match="cancelled"):
        search(permit, "clock()", strategy="v2", cancelled=lambda: next(calls))


def test_non_python_retains_original_ranking(tmp_path):
    _, permit, _, _ = authorized(
        tmp_path, {"test.js": b"function run_task() {}", "example.js": b"//run_task"}
    )
    assert search(permit, "run_task()", strategy="v2") == search(permit, "run_task()")
