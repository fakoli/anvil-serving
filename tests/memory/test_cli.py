"""Anvil Memory owner CLI registry and protected dispatch."""
import json
import sys
from types import ModuleType

import pytest

from anvil_serving import cli
from anvil_serving.commands import COMMAND_TREE
from anvil_serving.product_families import family_for_id


@pytest.fixture
def owner(monkeypatch):
    calls = []
    module = ModuleType("anvil_serving.memory.owner")
    def run(command, **options):
        calls.append((command, options))
        return {"status": "ok"}
    module.run = run
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return calls


def test_memory_family_has_six_owner_leaves():
    family = family_for_id("memory")
    assert family.id == "anvil-memory" and family.commands == ("memory",)
    root = next(node for node in COMMAND_TREE.nodes if node.name == "memory")
    assert {group.name: {leaf.name for leaf in group.children} for group in root.children} == {
        "bank": {"show", "check", "create"}, "access": {"show", "grant", "revoke"}}
    assert all(leaf.docs_anchor == "docs/HINDSIGHT.md#owner-commands"
               for group in root.children for leaf in group.children)


@pytest.mark.parametrize("argv,expected", [
    (["bank", "show"], ("bank show", {})),
    (["bank", "check", "--set", "set-a"], ("bank check", {"set": "set-a"})),
    (["bank", "create", "--principal", "user-a"], ("bank create", {"principal": "user-a"})),
    (["bank", "create", "--template", "template-a"], ("bank create", {"template": "template-a"})),
    (["bank", "create", "--rehearsal", "fixture-a"], ("bank create", {"rehearsal": "fixture-a"})),
    (["bank", "create", "--confirm", "--receipt", "receipt-a"],
     ("bank create", {"confirm": True, "receipt": "receipt-a"})),
    (["bank", "show", "--bank", "bank-a", "--receipt", "receipt-a"],
     ("bank show", {"bank": "bank-a", "receipt": "receipt-a"})),
    (["access", "show", "--bank", "bank-a", "--principal", "user-a"],
     ("access show", {"bank": "bank-a", "principal": "user-a"})),
    (["access", "grant", "--bank", "bank-a", "--principal", "user-a", "--for", "2h",
      "--operation", "recall", "--operation", "reflect"],
     ("access grant", {"bank": "bank-a", "principal": "user-a", "duration": "2h",
                        "operations": ["recall", "reflect"]})),
    (["access", "grant", "--bank", "bank-a", "--principal", "user-a", "--permanent"],
     ("access grant", {"bank": "bank-a", "principal": "user-a", "permanent": True})),
    (["access", "revoke", "--grant", "grant-a"], ("access revoke", {"grant": "grant-a"})),
    (["access", "grant", "--confirm", "--receipt", "receipt-a"],
     ("access grant", {"confirm": True, "receipt": "receipt-a"})),
    (["access", "revoke", "--confirm", "--receipt", "receipt-a"],
     ("access revoke", {"confirm": True, "receipt": "receipt-a"})),
])
def test_dispatch_and_json_envelope(owner, capsys, argv, expected):
    assert cli.main(["memory", *argv, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is True and result["data"] == {"status": "ok"}
    assert owner == [expected]


@pytest.mark.parametrize("argv", [
    ["bank", "create"],
    ["bank", "check"],
    ["bank", "check", "--set", ""],
    ["bank", "check", "--set", "secret-a", "--set", "secret-b"],
    ["bank", "check", "--set", "secret-a", "--bank", "secret-b"],
    ["bank", "create", "--principal", "sensitive", "--receipt", "receipt-a"],
    ["bank", "create", "--principal", "sensitive", "--template", "secret"],
    ["bank", "create", "--rehearsal", "secret", "--template", "sensitive"],
    ["bank", "create", "--rehearsal", "secret", "--confirm", "--receipt", "receipt-a"],
    ["bank", "create", "--template", "secret", "--confirm", "--receipt", "receipt-a"],
    ["bank", "create", "--confirm", "--receipt", "receipt-a", "--principal", "sensitive"],
    ["bank", "create", "--confirm"],
    ["bank", "create", "--receipt", "receipt-a"],
    ["access", "grant", "--confirm", "--receipt", "receipt-a", "--bank", "sensitive"],
    ["access", "grant", "--bank", "bank-a", "--principal", "user-a", "--for", "2h", "--permanent"],
    ["access", "grant", "--bank", "bank-a", "--principal", "user-a"],
    ["access", "revoke", "--grant", "grant-a", "--receipt", "receipt-a"],
    ["access", "revoke", "--confirm"],
    ["bank", "show", "--bank", "secret-a", "--bank", "secret-b"],
    ["bank", "show", "--target", "secret-target"],
    ["access", "sensitive-unknown"],
])
@pytest.mark.parametrize("json_mode", [False, True])
def test_invalid_args_do_not_reflect_operands(owner, capsys, argv, json_mode):
    assert cli.main(["memory", *argv, *( ["--json"] if json_mode else [])]) != 0
    output = capsys.readouterr()
    assert "secret" not in output.out + output.err
    assert "sensitive" not in output.out + output.err
    assert not owner


def test_owner_failure_is_redacted_in_plain_and_json(monkeypatch, capsys):
    module = ModuleType("anvil_serving.memory.owner")
    def fail(*_args, **_kwargs):
        raise RuntimeError("secret upstream detail")
    module.run = fail
    monkeypatch.setitem(sys.modules, module.__name__, module)
    for suffix in ([], ["--json"]):
        assert cli.main(["memory", "bank", "show", *suffix]) != 0
        result = capsys.readouterr()
        assert "secret" not in result.out + result.err


def test_plain_output_uses_owner_result(owner, capsys):
    assert cli.main(["memory", "bank", "show"]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == {"status": "ok"} and not output.err
    assert owner == [("bank show", {})]


def test_resolution_options_keep_typed_error_in_json_mode(owner, capsys):
    assert cli.main(["memory", "bank", "show", "--transport", "local", "--json"]) != 0
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "memory_invalid_arguments"
    assert result["data"] is None and not owner
