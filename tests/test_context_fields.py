from dataclasses import replace

import pytest

from anvil_serving.context.export import ContextError
from anvil_serving.context.search import search
from tests.test_context_authority import authorized


def test_reuse_revokes_handles_and_scope_changes_build(tmp_path):
    auth, permit, _, _ = authorized(
        tmp_path, {"a.py": b"def load_config():\n pass\n", "guide.md": b"# Config\n"}
    )
    auth.replace(permit.grant)
    assert auth.index_stats == {"builds": 1, "reuses": 1}
    with pytest.raises(ContextError, match="denied"):
        permit.check()
    current = auth.bind(permit.grant.caller, permit.grant.destination, permit.grant.collection)
    auth.replace(replace(current.grant, labels=frozenset({"guide.md"})))
    assert auth.index_stats == {"builds": 2, "reuses": 1}
    with pytest.raises(ContextError, match="denied"):
        current.check()


def test_v3_mixed_fields_and_identifier_splitting(tmp_path):
    _, permit, _, _ = authorized(
        tmp_path,
        {
            "src/other.py": b"def other():\n    pass\n",
            "docs/setup.md": b"# Configure Widget Cache\nUse the cache.\n",
            "config/widget.yaml": b"widgetCacheSize: 20\n",
        },
    )
    auth = permit._authority
    auth.replace(None)
    auth._field_index = True
    auth.replace(permit.grant)
    permit = auth.bind(permit.grant.caller, permit.grant.destination, permit.grant.collection)
    result = search(permit, "widget cache", strategy="v3")
    result.verify(permit)
    assert {r.label for r in result.records} >= {"docs/setup.md", "config/widget.yaml"}
    assert result.records[0].label in {"docs/setup.md", "config/widget.yaml"}
    assert search(permit, "widgetCacheSize", strategy="v3").records[0].label == "config/widget.yaml"
    with pytest.raises(ContextError, match="deadline"):
        search(permit, "widget", strategy="v3", timeout=0)


@pytest.mark.parametrize("change", ["expire", "snapshot"])
def test_identical_regrant_fails_closed_after_view_changes(tmp_path, change):
    auth, permit, now, snapshot = authorized(tmp_path)
    if change == "expire":
        now[0] = permit.grant.expires
    else:
        new = replace(snapshot, epoch=2)
        auth._owner.activate(new, approved_sha256=new.sha256)
    with pytest.raises(ContextError, match="denied"):
        auth.replace(permit.grant)
    with pytest.raises(ContextError, match="denied"):
        permit.check()
    assert auth._index is None
    assert auth.index_stats == {"builds": 1, "reuses": 0}


def test_v3_requires_field_index(tmp_path):
    _, permit, _, _ = authorized(tmp_path)
    with pytest.raises(ContextError, match="field_index_unavailable"):
        search(permit, "clock", strategy="v3")
