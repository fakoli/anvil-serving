"""The management receipt authorizes a recipe, never a change of audience."""
from copy import deepcopy
import json

import pytest

from anvil_serving.memory import owner
from anvil_serving.memory.refresh_owner import admission
from anvil_serving.memory.store import StoreError
from tests.memory.test_owner import MANAGER, NOW, environment as environment


@pytest.fixture
def installed(environment):
    store, change, module = environment
    profile = {"schema": "anvil-publication/v1", "decision": "approved-1",
               "expires_at": int(NOW.timestamp()) + 1200, "recipe": {
                   "id": "guide", "revision": "one", "source_bank": "personal", "target_bank": "shared",
                   "source_ids": ["note-1"], "fields": ["text"], "audience": ["reader"],
                   "transformation": "summary", "transformation_digest": "a" * 64,
                   "policy_revision": store.snapshot().revision, "unattended": True}}
    module._private_file = lambda path: json.dumps(profile).encode()
    return store, profile, module


def test_enable_then_disable_with_missing_profile(installed):
    store, profile, module = installed
    preview = owner.run("notes publish", recipe="guide")
    receipt = preview["receipt"]
    assert preview["profile"] == profile
    with pytest.raises(StoreError):
        with admission(store, MANAGER, profile["recipe"], profile["decision"], receipt):
            pytest.fail()
    result = owner.run("notes publish", confirm=True, receipt=receipt)
    assert result["status"] == "owner_authorized" and not result["content_written"]
    with admission(store, MANAGER, profile["recipe"], profile["decision"], receipt) as deadline:
        assert deadline == profile["expires_at"]
    for recipe, decision in ((dict(profile["recipe"], audience=["changed"]), "approved-1"),
                             (profile["recipe"], "new")):
        with pytest.raises(StoreError):
            with admission(store, MANAGER, recipe, decision, receipt):
                pytest.fail()
    del module._private_file
    disable = owner.run("notes publish", recipe="guide", disable=True)
    assert owner.run("notes publish", confirm=True, receipt=disable["receipt"])["status"] == "disabled"
    with pytest.raises(StoreError):
        with admission(store, MANAGER, profile["recipe"], profile["decision"], receipt):
            pytest.fail()


def test_reapprove_cannot_resume_an_old_job(installed):
    store, profile, _ = installed
    def enable():
        receipt = owner.run("notes publish", recipe="guide")["receipt"]
        owner.run("notes publish", confirm=True, receipt=receipt)
        return receipt
    old = enable()
    new = enable()
    assert old != new
    with pytest.raises(StoreError):
        with admission(store, MANAGER, profile["recipe"], profile["decision"], old):
            pytest.fail()


def test_changed_approval_or_policy_holds_preview(installed):
    store, profile, _ = installed
    receipt = owner.run("notes publish", recipe="guide")["receipt"]
    profile["recipe"]["audience"].append("new")
    with pytest.raises(StoreError):
        owner.run("notes publish", receipt=receipt, confirm=True)
    original = deepcopy(profile["recipe"])
    for key, value in (("target_bank", "fleet-imported"), ("source_ids", []), ("policy_revision", "wrong"),
                       ("fields", ["raw"]), ("audience", ["reader"] * 2)):
        profile["recipe"] = dict(original, **{key:value})
        with pytest.raises(StoreError):
            owner.run("notes publish", recipe="guide")


@pytest.mark.parametrize('name', ['../escape', 'bad/name', '', None, 7])
def test_profile_rejects_unsafe_name_before_file_access(installed, name):
    from anvil_serving.memory.refresh_owner import _profile
    store, _, module = installed
    module._private_file = lambda _path: pytest.fail('invalid name reached file access')
    with pytest.raises(StoreError):
        _profile(name, store.snapshot())


@pytest.mark.parametrize('bad', ['profile-list', 'recipe-list', 'digest-number', 'source-list'])
def test_profile_rejects_malformed_types_as_store_error(installed, bad):
    from anvil_serving.memory.refresh_owner import _profile
    store, profile, module = installed
    if bad == 'profile-list': value = ['schema', 'recipe', 'decision', 'expires_at']
    elif bad == 'recipe-list': value = dict(profile, recipe=['id'])
    elif bad == 'digest-number': value = dict(profile, recipe=dict(profile['recipe'], transformation_digest=123))
    else: value = dict(profile, recipe=dict(profile['recipe'], source_bank=['bad']))
    module._private_file = lambda _path: json.dumps(value).encode()
    with pytest.raises(StoreError):
        _profile('guide', store.snapshot())


@pytest.mark.parametrize("kind,authenticated", [("human", True), ("management", False)])
def test_admission_requires_authenticated_manager(installed, kind, authenticated):
    from dataclasses import replace
    store, profile, _ = installed
    receipt = owner.run("notes publish", recipe="guide")["receipt"]
    owner.run("notes publish", confirm=True, receipt=receipt)
    actor = replace(MANAGER, kind=kind, authenticated=authenticated)
    with pytest.raises(StoreError):
        with admission(store, actor, profile["recipe"], profile["decision"], receipt):
            pytest.fail("wrong authority admitted")


@pytest.mark.parametrize("written", [False, True])
@pytest.mark.parametrize("disable", [False, True])
def test_recover_control_without_repeating_publication(installed, monkeypatch, written, disable):
    from anvil_serving.memory import publication_jobs, refresh_owner
    store, _, module = installed
    if disable:
        first = owner.run("notes publish", recipe="guide")["receipt"]
        owner.run("notes publish", confirm=True, receipt=first)
    receipt = owner.run("notes publish", recipe="guide", disable=disable)["receipt"]
    write = refresh_owner._atomic

    def interrupt(*args):
        if written:
            write(*args)
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(refresh_owner, "_atomic", interrupt)
        with pytest.raises(OSError):
            owner.run("notes publish", confirm=True, receipt=receipt)
    assert store.receipts.show(receipt, actor=MANAGER.subject)["status"] == "unknown"
    del module._private_file
    monkeypatch.setattr(publication_jobs, "dispatch", lambda *_: pytest.fail("no dispatch during recovery"))
    result = owner.run("notes publish", confirm=True, receipt=receipt)
    assert result["status"] == ("applied" if written else "not_applied")
    assert not result["content_written"]
    assert store.receipts.show(receipt, actor=MANAGER.subject)["status"] == result["status"]
    stop = owner.run("notes publish", recipe="guide", disable=True)
    assert owner.run("notes publish", confirm=True, receipt=stop["receipt"])["status"] == "disabled"
