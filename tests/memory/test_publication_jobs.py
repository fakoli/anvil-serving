"""An authorized owner command reaches only an installed conditional writer."""
import os
from types import SimpleNamespace

import pytest

from anvil_serving.memory import owner, publication_jobs
from anvil_serving.memory.store import StoreError
from tests.memory.test_refresh import setup as setup
from tests.memory.test_recipes import NOW

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='protected custody')


def test_owner_run_refreshes_only_existing_approved_copy(setup, monkeypatch):
    authority, receipts, records, prior = setup
    store = authority.owner_options["owner_store"]
    actor = authority.owner_options["management_actor"]
    backend = SimpleNamespace(publication_writer=authority)
    monkeypatch.setattr(owner, "_environment", lambda: (store, actor, backend, {"revision": store.snapshot().revision}))
    monkeypatch.setattr(owner, "_now", lambda: NOW)
    authority.latest_publication = lambda key: authority.latest if key == records.get(prior)["target_key"] else None
    preview = owner.run("notes publish", recipe="recipe")
    result = owner.run("notes publish", receipt=preview["receipt"], confirm=True)
    assert result["jobs"]["applied"] == 1
    assert authority.calls == 2
    assert "updated note" not in str(result)
    assert publication_jobs.dispatch(store, actor, backend, preview["receipt"])["unchanged"] == 1
    disable = owner.run("notes publish", recipe="recipe", disable=True)
    owner.run("notes publish", receipt=disable["receipt"], confirm=True)
    with pytest.raises(StoreError):
        publication_jobs.dispatch(store, actor, backend, preview["receipt"])
    assert authority.calls == 2
