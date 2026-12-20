"""Offline CBM rejection controls. Never run a worker or execute the source fixture."""

import json
from pathlib import Path

import pytest

from anvil_serving.context import providers, search
from anvil_serving.context.export import ContextError
from tests.test_context_authority import authorized

FIXTURE = Path(__file__).parent / "fixtures/context/cbm/reexport.json"


@pytest.mark.parametrize("module", ["alpha", "beta"])
def test_fake_trace_misses_the_reexport_in_both_directions(tmp_path, module):
    fixture = json.loads(FIXTURE.read_bytes())
    files = {name: text.encode() for name, text in fixture["files"].items()}
    if module == "beta":
        files["facade.py"] = b"from beta import choose\n"
    _, permit, _, _ = authorized(tmp_path, files)
    # The source oracle is independent of the worker's status and reported totals.
    source = permit.evaluate(dict)
    assert source["facade.py"] == f"from {module} import choose\n".encode()
    assert b"from facade import choose as indirect\n" in source["invoke.py"]
    assert b"return indirect(value)" in source["invoke.py"]
    assert b"from alpha import choose as plain\n" in source["invoke.py"]
    assert b"return plain(value)" in source["invoke.py"]
    assert b"def choose(value):" in source[f"{module}.py"]
    expected = {("direct", "fixture.alpha.choose"), ("module_from", f"fixture.{module}.choose")}

    assert [(r["direction"], r["function"]) for r in fixture["fake_trace_path"]] == [
        ("outbound", "direct"),
        ("outbound", "module_from"),
        ("inbound", "fixture.alpha.choose"),
        ("inbound", "fixture.beta.choose"),
    ]
    outbound, inbound = set(), set()
    for reply in fixture["fake_trace_path"]:
        outgoing = reply["direction"] == "outbound"
        table = "callees" if outgoing else "callers"
        groups = reply[table]["groups"]
        assert sum(len(group["rows"]) for group in groups) == reply[f"{table}_total"]
        for group in groups:
            for name, hop, _ in group["rows"]:
                assert hop == 1
                if outgoing:
                    outbound.add((reply["function"], f"{group['qn_prefix']}.{name}"))
                else:
                    assert group["qn_prefix"] == "fixture.invoke"
                    inbound.add((name, reply["function"]))
    assert inbound == outbound == {("direct", "fixture.alpha.choose")}
    assert expected - outbound == {("module_from", f"fixture.{module}.choose")}


def test_unqualified_cbm_cannot_silently_run_native_search(tmp_path):
    _, permit, _, _ = authorized(tmp_path, {"api.py": b"def choose(value):\n    return value\n"})
    assert providers.native_candidates(permit, "choose").evidence
    with pytest.raises(ContextError, match="^invalid_provider_request$"):
        providers.native_candidates(permit, "choose", strategy="cbm")
    with pytest.raises(ContextError, match="^invalid_strategy$"):
        search.search(permit, "choose", strategy="cbm")
