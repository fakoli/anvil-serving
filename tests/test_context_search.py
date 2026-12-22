from dataclasses import replace

import pytest

from anvil_serving.context.export import ContextError, digest
from anvil_serving.context.search import search
from tests.test_context_authority import authorized


def test_complete_ranking_and_line_ranges(tmp_path):
    files = {f"a{i}.py": b"clock()\n" for i in range(257)}
    files.update(
        {
            "z.py": "# café\ndef clock():\n    return 1\n".encode(),
            "zz.py": b"def clock():\n",
            "aaa.py": b"clock" * 1000,
        }
    )
    _, p, _, _ = authorized(tmp_path, files)
    result = search(p, "How does clock work?")
    assert result.saturated and result.candidates == 256 and len(result.records) == 6
    assert [r.label for r in result.records[:2]] == ["z.py", "zz.py"]
    assert len(result.wire()) <= 32768
    for r in result.records:
        data = files[r.label][r.start : r.end]
        assert data == r.text.encode() and digest(data) == r.sha256
    assert search(p, "", hints=("clock",)) == result
    assert search(p, "absent").status == "missing"


def test_deadline_and_cleanup(tmp_path, monkeypatch):
    auth, p, _, _ = authorized(tmp_path, {"x": b"clock\n" * 100})
    ticks = iter([0, 0, 0, 0, 1])
    monkeypatch.setattr("anvil_serving.context.search.time.monotonic", lambda: next(ticks, 1))
    with pytest.raises(ContextError, match="deadline"):
        search(p, "clock")
    with pytest.raises(ContextError, match="cancelled"):
        search(p, "clock", cancelled=lambda: True)
    assert not auth._owner._readers


def test_recheck_and_bounds(tmp_path):
    auth, p, _, _ = authorized(tmp_path)
    for query, hints in [("é" * 4097, ()), ("\ud800", ()), ("", ["x"] * 9), ("", ["../x"])]:
        with pytest.raises(ContextError, match="invalid_query"):
            search(p, query, hints=hints)
    result = search(p, "clock")
    for key, value in [
        ("text", "other"),
        ("sha256", "0" * 64),
        ("manifest", "1" * 64),
        ("end", 2),
        ("label", "other"),
    ]:
        bad = replace(result.records[0], **{key: value})
        with pytest.raises(ContextError, match="invalid_result"):
            replace(result, records=(bad,)).verify(p)
    auth.replace(None)
    with pytest.raises(ContextError):
        result.verify(p)


def test_escape_budget_and_merging(tmp_path):
    files = {f"x{i}": b"clock\nclock\n" + bytes([1]) * 4000 for i in range(10)}
    files["z"] = b"clock"
    _, p, _, _ = authorized(tmp_path, files)
    result = search(p, "clock")
    assert [r.label for r in result.records] == ["x0", "z"]
    assert len(result.wire()) <= 32768


def test_long_question_keeps_project_symbols_and_hints(tmp_path):
    files = {
        "a.py": b"class InvoiceRules:\n    pass\n",
        "b.py": b"def update_rate():\n    pass\n",
        "c.py": b"def highlighted():\n    pass\n",
        "d.py": b"def finalword():\n    pass\n",
    }
    _, permit, _, _ = authorized(tmp_path, files)
    prose = " ".join("ordinary" + chr(97 + i // 26) + chr(97 + i % 26) for i in range(80))
    query = f"{prose} InvoiceRules update_rate {prose} finalword"
    result = search(permit, query, hints=("highlighted",))
    assert {r.label for r in result.records} == set(files)


def test_query_limit_is_shared_with_hints(tmp_path):
    symbols = [f"symbol_{n}" for n in range(45)]
    files = {"code.py": "".join(f"def {s}():\n" for s in symbols).encode()}
    _, permit, _, _ = authorized(tmp_path, files)
    result = search(permit, " ".join(symbols), hints=tuple(symbols[-8:]))
    assert result.candidates == 32
