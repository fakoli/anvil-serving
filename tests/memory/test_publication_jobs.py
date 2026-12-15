"""An authorized owner command reaches only an installed conditional writer."""
import os
from types import SimpleNamespace

import pytest

from anvil_serving.memory import owner, publication_jobs
from anvil_serving.memory.receipts import ReceiptError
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


def test_owner_receives_and_inspects_lost_ack_receipt(setup, monkeypatch):
    from anvil_serving.memory.policy import Principal
    authority, receipts, records, prior = setup
    store = authority.owner_options['owner_store']
    actor = authority.owner_options['management_actor']
    backend = SimpleNamespace(publication_writer=authority)
    monkeypatch.setattr(owner, '_environment', lambda:(store, actor, backend, {'revision':store.snapshot().revision}))
    monkeypatch.setattr(owner, '_now', lambda:NOW)
    authority.latest_publication = lambda key:authority.latest if key == records.get(prior)['target_key'] else None
    preview = owner.run('notes publish', recipe='recipe')
    authority.lost = True
    result = owner.run('notes publish', receipt=preview['receipt'], confirm=True)
    assert result['jobs']['status'] == 'unresolved'
    assert result['content_written'] is None
    job_receipt = result['jobs']['unresolved_receipt']
    assert 'receipt_status' not in result['jobs']
    shown = owner.run('bank show', receipt=job_receipt)
    historical = {'id': job_receipt, 'custody': 'historical', 'settlement': 'withheld'}
    assert shown['receipt'] == historical
    assert 'updated note' not in str(shown)
    disabled = owner.run('notes publish', recipe='recipe', disable=True)
    owner.run('notes publish', receipt=disabled['receipt'], confirm=True)
    assert owner.run('bank show', receipt=job_receipt)['receipt'] == historical
    with pytest.raises(ValueError):
        owner.run('notes publish', receipt=job_receipt, confirm=True)
    monkeypatch.setattr(owner, '_environment', lambda:(store, Principal('different', 'management', True), backend,
                                                        {'revision':store.snapshot().revision}))
    with pytest.raises(ValueError): owner.run('bank show', receipt=job_receipt)
    assert receipts.show(job_receipt, actor='human:owner')['status'] == 'unknown'


@pytest.mark.parametrize(('state', 'earlier_write'), [('preview', False), ('not_applied', False), ('preview', True)])
def test_owner_reports_refresh_refused_before_dispatch(setup, monkeypatch, state, earlier_write):
    from anvil_serving.memory import publication

    authority, receipts, records, prior = setup
    store, actor = authority.owner_options['owner_store'], authority.owner_options['management_actor']
    backend = SimpleNamespace(publication_writer=authority)
    monkeypatch.setattr(owner, '_environment', lambda: (store, actor, backend, {'revision': store.snapshot().revision}))
    monkeypatch.setattr(owner, '_now', lambda: NOW)
    blocked_source = 'two' if earlier_write else 'one'
    predecessors = {records.get(prior)['target_key']: prior}
    if earlier_write:
        authority.saved['source_ids'] = ['one', 'two']
        authority.members = ['one', 'two']
        authority.current_readers = sorted(authority.current_readers)
        for source in authority.members:
            receipt = publication.prepare('recipe', source, 'human-session', authority, receipts, records,
                                          expires_at=int(NOW.timestamp()) + 60)['receipt']
            publication.publish(receipt, 'human-session', authority, receipts, records)
            predecessors[records.get(receipt)['target_key']] = receipt
        authority.source_value = {'revision': 'v3', 'fields': {'text': 'latest note'}}
        profile = {'schema': 'anvil-publication/v1', 'recipe': authority.recipe('recipe'),
                   'decision': 'human-decision', 'expires_at': int(NOW.timestamp()) + 300}
        monkeypatch.setattr(publication_jobs.refresh_owner, '_profile', lambda *_: profile)

    def latest(target_key):
        authority.latest = predecessors[target_key]
        return authority.latest

    authority.latest_publication = latest
    setup_writes = authority.calls
    preview = owner.run('notes publish', recipe='recipe')
    blocked_receipts = []
    create = type(records).create
    begin = receipts.begin

    def protect_record(proposals, receipt, record, **kwargs):
        create(proposals, receipt, record, **kwargs)
        if record['source_id'] == blocked_source:
            blocked_receipts.append(receipt)
            if state == 'preview':
                authority.epoch = 'withdrawn-generation'

    def begin_refresh(receipt, scope):
        begin(receipt, scope)
        if state == 'not_applied' and receipt in blocked_receipts:
            authority.epoch = 'withdrawn-generation'

    monkeypatch.setattr(type(records), 'create', protect_record)
    monkeypatch.setattr(receipts, 'begin', begin_refresh)
    result = owner.run('notes publish', receipt=preview['receipt'], confirm=True)
    blocked, = blocked_receipts
    assert receipts.show(blocked, actor='human:owner')['status'] == state
    assert records.get(blocked)['status'] == 'pending'
    assert authority.calls == setup_writes + int(earlier_write)
    assert result['jobs'] == {
        'status': 'not_dispatched', 'applied': int(earlier_write), 'unchanged': 0, 'needs_review': 0,
        'receipts': [authority.last_record['id']] if earlier_write else [],
    }
    assert result['content_written'] is earlier_write


@pytest.mark.parametrize(('transition', 'committed', 'state', 'readable'), [
    ('begin', False, 'preview', True),
    ('begin', True, 'unknown', True),
    ('not_applied', False, 'unknown', True),
    ('not_applied', True, 'not_applied', True),
    ('begin', True, 'unknown', False),
])
def test_owner_reports_durable_receipt_after_transition_failure(setup, monkeypatch, transition, committed, state, readable):
    authority, receipts, records, prior = setup
    store, actor = authority.owner_options['owner_store'], authority.owner_options['management_actor']
    backend = SimpleNamespace(publication_writer=authority)
    monkeypatch.setattr(owner, '_environment', lambda: (store, actor, backend, {'revision': store.snapshot().revision}))
    monkeypatch.setattr(owner, '_now', lambda: NOW)
    authority.latest_publication = lambda key: prior if key == records.get(prior)['target_key'] else None
    preview = owner.run('notes publish', recipe='recipe')
    observed = []
    begin, reconcile = receipts.begin, receipts.reconcile
    show = receipts.show

    def begin_refresh(receipt, scope):
        if scope.action != 'publish':
            return begin(receipt, scope)
        observed.append(receipt)
        if transition == 'begin':
            if committed:
                begin(receipt, scope)
            raise OSError('synthetic begin interruption')
        begin(receipt, scope)
        authority.epoch = 'withdrawn-generation'

    def abort_refresh(receipt, scope, *, outcome, **kwargs):
        if outcome == 'not_applied' and receipt in observed:
            if committed:
                reconcile(receipt, scope, outcome=outcome, **kwargs)
            raise OSError('synthetic not_applied interruption')
        return reconcile(receipt, scope, outcome=outcome, **kwargs)

    def read_status(receipt, *, actor):
        if not readable and receipt in observed:
            raise ReceiptError('synthetic custody outage')
        return show(receipt, actor=actor)

    with monkeypatch.context() as patch:
        patch.setattr(receipts, 'begin', begin_refresh)
        patch.setattr(receipts, 'reconcile', abort_refresh)
        patch.setattr(receipts, 'show', read_status)
        result = owner.run('notes publish', receipt=preview['receipt'], confirm=True)
    receipt, = observed
    assert receipts.show(receipt, actor='human:owner')['status'] == state
    assert records.get(receipt)['status'] == 'pending'
    assert authority.calls == 1 and result['jobs']['applied'] == 0
    if not readable:
        assert result['jobs']['status'] == 'unresolved'
        assert receipt not in str(result)
        assert 'unresolved_receipt' not in result['jobs']
        assert result['content_written'] is None
    elif state == 'unknown':
        assert result['jobs']['status'] == 'unresolved'
        assert result['jobs']['unresolved_receipt'] == receipt
        assert result['content_written'] is None
        assert owner.run('bank show', receipt=receipt)['receipt'] == {
            'id': receipt, 'custody': 'historical', 'settlement': 'withheld',
        }
        with pytest.raises(publication_jobs.refresh.RefreshError):
            owner.run('notes publish', receipt=receipt, confirm=True)
        assert receipts.show(receipt, actor='human:owner')['status'] == 'unknown'
        assert authority.calls == 1
    else:
        assert result['jobs']['status'] == 'not_dispatched'
        assert 'unresolved_receipt' not in result['jobs']
        assert result['content_written'] is False


def test_completed_batch_reports_receipts(setup, monkeypatch):
    authority, _, records, prior = setup
    store, actor = authority.owner_options['owner_store'], authority.owner_options['management_actor']
    backend = SimpleNamespace(publication_writer=authority)
    authority.latest_publication = lambda key: authority.latest if key == records.get(prior)['target_key'] else None
    result = publication_jobs.dispatch(store, actor, backend, authority.owner_options['owner_receipt'])
    assert result['applied'] == 1 and len(result['receipts']) == 1
    assert records.get(result['receipts'][0])['status'] == 'approved'


def test_batch_keeps_refresh_unsettled_when_writer_withdraws_during_readback(setup):
    authority, receipts, records, prior = setup
    store, actor = authority.owner_options['owner_store'], authority.owner_options['management_actor']
    backend = SimpleNamespace(publication_writer=authority)
    authority.latest_publication = lambda key: authority.latest if key == records.get(prior)['target_key'] else None
    readback = authority.refresh_readback

    def withdraw_after_readback(*args):
        result = readback(*args)
        backend.publication_writer = None
        return result

    authority.refresh_readback = withdraw_after_readback
    result = publication_jobs.dispatch(store, actor, backend, authority.owner_options['owner_receipt'])
    refresh_receipt = authority.last_record['id']
    assert result['status'] == 'unresolved'
    assert records.get(refresh_receipt)['status'] == 'pending'
    assert receipts.show(refresh_receipt, actor='human:owner')['status'] == 'unknown'


def test_batch_stops_before_next_lookup_when_writer_withdraws(setup, monkeypatch):
    from contextlib import nullcontext

    authority, _, records, prior = setup
    store, actor = authority.owner_options['owner_store'], authority.owner_options['management_actor']
    backend = SimpleNamespace(publication_writer=authority)
    profile = {'recipe': dict(authority.saved, source_ids=['one', 'two']), 'decision': 'decision',
               'expires_at': int(NOW.timestamp()) + 300}
    monkeypatch.setattr(publication_jobs.refresh_owner, '_profile', lambda *_: profile)
    monkeypatch.setattr(publication_jobs, 'admission', lambda *_: nullcontext())
    lookups = []

    def latest(_key):
        lookups.append(True)
        return prior if len(lookups) == 1 else None

    def refresh_once(*_args, **_kwargs):
        backend.publication_writer = None
        return {'status': 'applied', 'receipt': prior}

    authority.latest_publication = latest
    monkeypatch.setattr(publication_jobs.refresh, 'run', refresh_once)
    result = publication_jobs.dispatch(store, actor, backend, authority.owner_options['owner_receipt'])
    assert result['status'] == 'unresolved' and lookups == [True]
    assert records.get(prior)['status'] == 'approved'


def test_batch_preserves_completed_receipt_if_later_source_fails(setup, monkeypatch):
    from contextlib import nullcontext
    authority, _, records, prior = setup
    store, actor = authority.owner_options['owner_store'], authority.owner_options['management_actor']
    profile = {'recipe':dict(authority.saved, source_ids=['one', 'two']), 'decision':'decision',
               'expires_at':int(NOW.timestamp())+300}
    monkeypatch.setattr(publication_jobs.refresh_owner, '_profile', lambda *_:profile)
    monkeypatch.setattr(publication_jobs, 'admission', lambda *_:nullcontext())
    calls = []
    def latest(_key):
        calls.append(True)
        if len(calls) == 1: return prior
        raise OSError('backend unavailable')
    authority.latest_publication = latest
    monkeypatch.setattr(publication_jobs.refresh, 'run', lambda *_args, **_kwargs:{'status':'applied', 'receipt':prior})
    result = publication_jobs.dispatch(store, actor, SimpleNamespace(publication_writer=authority),
                                       authority.owner_options['owner_receipt'])
    assert result['status'] == 'unresolved' and result['applied'] == 1 and result['receipts'] == [prior]
    assert records.get(prior)['status'] == 'approved'



@pytest.mark.parametrize('changed', [None, 'source', 'reader', 'destination', 'recovery', 'writer', 'writer_during_readback'])
def test_owner_cli_settles_only_exact_current_refresh_with_readback(setup, monkeypatch, changed):
    from anvil_serving.memory.cli import dispatch

    authority, receipts, records, prior = setup
    store = authority.owner_options['owner_store']
    actor = authority.owner_options['management_actor']
    backend = SimpleNamespace(publication_writer=authority)
    monkeypatch.setattr(owner, '_environment', lambda: (store, actor, backend, {'revision': store.snapshot().revision}))
    monkeypatch.setattr(owner, '_now', lambda: NOW)
    authority.latest_publication = lambda key: authority.latest if key == records.get(prior)['target_key'] else None
    preview = owner.run('notes publish', recipe='recipe')
    authority.lost = True
    result = owner.run('notes publish', receipt=preview['receipt'], confirm=True)
    receipt = result['jobs']['unresolved_receipt']
    if changed == 'source':
        authority.source_value['revision'] = 'v3'
    elif changed == 'reader':
        authority.can_read = lambda *_: False
    elif changed == 'destination':
        next(iter(authority.data.values()))['text'] = 'changed destination'
    elif changed == 'recovery':
        authority.recovery_ok = False
    elif changed == 'writer':
        backend.publication_writer = None
    elif changed == 'writer_during_readback':
        original = authority.refresh_readback
        def withdraw(*args):
            result = original(*args)
            backend.publication_writer = None
            return result
        authority.refresh_readback = withdraw

    args = ('notes', 'publish', '--confirm', '--receipt', receipt)
    result = dispatch(args)
    if changed:
        assert result.error is not None
        assert receipts.show(receipt, actor='human:owner')['status'] == 'unknown'
    else:
        expected = {'status': 'applied', 'receipt': receipt, 'content_written': False}
        assert result.data == expected
        assert dispatch(args).data == expected
        assert receipts.show(receipt, actor='human:owner')['status'] == 'applied'
    assert authority.calls == 2


def test_invalid_control_plan_cannot_be_treated_as_a_refresh_job(setup, monkeypatch):
    authority, receipts, _, _ = setup
    store, actor = authority.owner_options['owner_store'], authority.owner_options['management_actor']
    monkeypatch.setattr(owner, '_environment', lambda: (store, actor, None, {'revision': store.snapshot().revision}))
    monkeypatch.setattr(owner, '_now', lambda: NOW)
    monkeypatch.setattr(publication_jobs, 'settle', lambda *_: pytest.fail('unexpected job settlement'))
    receipt = owner.run('notes publish', recipe='recipe')['receipt']
    (receipts.directory / ('policy-plan-' + receipt + '.json')).write_text('malformed')
    with pytest.raises(StoreError):
        owner.run('notes publish', receipt=receipt, confirm=True)
