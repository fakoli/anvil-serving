from dataclasses import replace

import pytest

from anvil_serving.context.authority import Authority, Caller, Destination, Grant
from anvil_serving.context.export import Collection, ContextError, Snapshot


def authorized(tmp_path, files=None):
    snapshot = Snapshot(
        "demo",
        "1" * 40,
        1,
        "local-test",
        files or {"core.py": b"def clock():\n", "secret.py": b"other"},
    )
    owner = Collection(tmp_path, "demo")
    owner.activate(snapshot, approved_sha256=snapshot.sha256)
    now = [100]
    auth = Authority(owner, clock=lambda: now[0])
    caller = Caller("developer", "device", True)
    destination = Destination("test", "rev", "local-test", "model", "template", "tokenizer")
    grant = Grant(
        caller,
        destination,
        "demo",
        snapshot.revision,
        snapshot.sha256,
        1,
        frozenset(files or ["core.py"]),
        200,
    )
    auth.replace(grant)
    return auth, auth.bind(caller, destination, "demo"), now, snapshot


def test_scope_is_owner_derived(tmp_path):
    auth, p, _, _ = authorized(tmp_path)
    g = p.grant
    assert p.evaluate(lambda data: list(data)) == ["core.py"]
    for caller in [
        replace(g.caller, principal="other"),
        replace(g.caller, client="other"),
        replace(g.caller, scoped_context_read=False),
    ]:
        with pytest.raises(ContextError):
            auth.bind(caller, g.destination, "demo")
    for field in vars(g.destination):
        with pytest.raises(ContextError):
            auth.bind(g.caller, replace(g.destination, **{field: "other"}), "demo")
    with pytest.raises(ContextError):
        auth.bind(g.caller, g.destination, "other")
    for field, value in [
        ("manifest", "0" * 64),
        ("revision", "0" * 40),
        ("epoch", 2),
        ("labels", frozenset(["unknown"])),
        ("expires", 100),
    ]:
        with pytest.raises(ContextError):
            auth.replace(replace(g, **{field: value}))
        with pytest.raises(ContextError):
            auth.bind(g.caller, g.destination, "demo")


@pytest.mark.parametrize("change", ["replace", "revoke", "expire", "rotate", "clock"])
def test_discard_after_open(tmp_path, change):
    auth, p, now, snapshot = authorized(tmp_path)

    def read(data):
        excerpt = data["core.py"]
        if change == "rotate":
            new = replace(snapshot, epoch=2)
            auth._owner.activate(new, approved_sha256=new.sha256)
        elif change in ("expire", "clock"):
            now[0] = 200 if change == "expire" else float("nan")
        else:
            auth.replace(p.grant if change == "replace" else None)
        return excerpt

    with pytest.raises(ContextError, match="^denied$"):
        p.evaluate(read)
    assert not auth._owner._readers


def test_backwards_clock_does_not_revive_expired_grant(tmp_path):
    authority, permit, now, _ = authorized(tmp_path)
    grant = permit.grant
    now[0] = grant.expires
    with pytest.raises(ContextError, match="^denied$"):
        permit.check()
    now[0] -= 1
    with pytest.raises(ContextError, match="^denied$"):
        authority.bind(grant.caller, grant.destination, grant.collection)
    with pytest.raises(ContextError, match="^denied$"):
        authority.replace(grant)
