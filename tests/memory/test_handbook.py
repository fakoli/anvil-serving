"""Synthetic handbook acceptance with real receipt and publication custody."""
from copy import deepcopy
import os
import secrets

import pytest

from anvil_serving.memory import publication
from anvil_serving.memory.handbook import HandbookError, prepare, preview, publish, reconcile, serve
from anvil_serving.memory.proposal_store import ProposalStore
from anvil_serving.memory.receipts import ReceiptStore
from tests.memory.test_publication import Backend, NOW

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='protected storage requires POSIX')


class Authority(Backend):
    def __init__(self):
        super().__init__()
        self.current_readers = ['human:owner']
        self.saved['audience'] = list(self.current_readers)
        self.page = {'id': 'guide', 'revision': 'h1', 'recipe_id': 'recipe', 'source_id': 'one',
                     'questions': ['q1'], 'audience': list(self.current_readers)}
        self.question_value = {'id': 'q1', 'revision': 'qv1', 'question': 'Where is it?', 'approved': True}
        self.evidence = {'bank': 'source', 'id': 'one', 'revision': 'v1'}
        self.refresh_value = {'question_revision': 'qv1', 'status': 'success', 'text': 'Allowed answer',
                              'evidence': [self.evidence]}
        self.histories = {'visible': {'revision': 'visible', 'text': 'Earlier reviewed answer',
                                     'evidence': [self.evidence]},
                          'hidden': {'revision': 'hidden', 'text': 'HIDDEN PRIVATE SENTINEL',
                                     'evidence': [self.evidence]}}
        self.history_reads = []
        self.visible = {'visible'}
        self.readable = True
        self.current = True
        self.reader_allowed = True
        self.screened = []

    def handbook(self, _id): return deepcopy(self.page)
    def question(self, _id, _question): return deepcopy(self.question_value)
    def refresh(self, _id, _question): return deepcopy(self.refresh_value)
    def previous_visible(self, *_args): return True
    def previous_page(self, _id): return None
    def history_ids(self, _id): return list(self.histories)
    def history_visible(self, _actor, _audience, _id, revision): return revision in self.visible
    def history(self, _id, revision):
        self.history_reads.append(revision)
        return deepcopy(self.histories[revision])
    def audience_can_read(self, _actor, _audience, _evidence): return self.readable
    def evidence_current(self, _actor, _evidence): return self.current
    def screen_markdown(self, text):
        self.screened.append(text)
        return 'UNSAFE SENTINEL' not in text
    def deadline_for_serve(self, _session, _record): return self.until
    def can_serve(self, _session, _record): return self.reader_allowed


@pytest.fixture
def setup(tmp_path):
    receipts = ReceiptStore(tmp_path, clock=lambda: NOW.timestamp(), initialize=True)
    records = ProposalStore(receipts, initialize=True)
    authority = Authority()
    first = preview('guide', 'human-session', authority)
    authority.source_value['fields']['text'] = first['markdown']
    return authority, receipts, records


def test_changed_page_is_reviewed_published_and_read_back_with_hidden_history_excluded(setup):
    authority, receipts, records = setup
    view = preview('guide', 'human-session', authority)
    assert view['publishable'] and view['requires_review']
    assert view['statuses'] == [{'question': 'q1', 'status': 'current'}]
    assert 'Earlier reviewed answer' in view['markdown'] and 'HIDDEN' not in str(view)
    assert 'hidden' not in authority.history_reads
    assert 'source/one@v1' in view['markdown'] and 'Allowed answer' in view['diff']
    receipt = prepare('guide', 'human-session', authority, receipts, records,
                      expires_at=int(NOW.timestamp()) + 60)['receipt']
    result = publish('guide', receipt, 'human-session', authority, receipts, records)
    assert result['status'] == 'applied' and authority.calls == 1
    authority.is_assistant = lambda _session: True
    with pytest.raises(HandbookError):
        serve(receipt, 'human-session', authority, receipts, records)
    authority.is_assistant = lambda _session: False
    exported = serve(receipt, 'human-session', authority, receipts, records)
    assert exported['markdown'] == view['markdown'] and 'HIDDEN' not in str(exported)
    authority.reader_allowed = False
    with pytest.raises(HandbookError): serve(receipt, 'human-session', authority, receipts, records)


@pytest.mark.parametrize(('operation', 'state'), [(publish, 'preview'), (reconcile, 'unknown')])
def test_handbook_refuses_matching_receipt_in_separate_custody(setup, tmp_path, monkeypatch, operation, state):
    authority, receipts, records = setup
    expiry = int(NOW.timestamp()) + 60
    receipt = prepare('guide', 'human-session', authority, receipts, records, expires_at=expiry)['receipt']
    scope = publication._scope(records.get(receipt))
    directory = tmp_path / 'separate-custody'
    directory.mkdir(mode=0o700)
    separate_receipts = ReceiptStore(directory, clock=lambda: NOW.timestamp(), initialize=True)
    token_hex = secrets.token_hex
    with monkeypatch.context() as patch:
        patch.setattr(secrets, 'token_hex', lambda size: receipt if size == 16 else token_hex(size))
        assert separate_receipts.create(scope, expires_at=expiry) == receipt
    if state == 'unknown':
        authority.lost = True
        with pytest.raises(HandbookError):
            publish('guide', receipt, 'human-session', authority, receipts, records)
        separate_receipts.begin(receipt, scope)
    authority.history_reads.clear()
    with pytest.raises(HandbookError):
        operation('guide', receipt, 'human-session', authority, separate_receipts, records)
    assert authority.history_reads == []
    assert authority.calls == (1 if state == 'unknown' else 0)
    assert records.get(receipt)['status'] == 'pending'
    assert receipts.show(receipt, actor='human:owner')['status'] == state
    assert separate_receipts.show(receipt, actor='human:owner')['status'] == state


def test_restricted_source_revision_and_unreviewed_question_are_held(setup):
    authority, receipts, records = setup
    authority.readable = False
    with pytest.raises(HandbookError): preview('guide', 'human-session', authority)
    with pytest.raises(HandbookError): prepare('guide', 'human-session', authority, receipts, records,
                                               expires_at=int(NOW.timestamp()) + 60)
    assert authority.calls == 0
    authority.readable = True
    authority.question_value['approved'] = False
    with pytest.raises(HandbookError): preview('guide', 'human-session', authority)


@pytest.mark.parametrize('status', ['stale', 'failed'])
def test_stale_and_failed_refreshes_are_distinct_and_never_published(setup, status):
    authority, receipts, records = setup
    if status == 'stale':
        authority.current = False
    else:
        authority.refresh_value.update(status='failed', text=None, evidence=[])
    view = preview('guide', 'human-session', authority)
    assert view['statuses'][0]['status'] == status and not view['publishable']
    with pytest.raises(HandbookError): prepare('guide', 'human-session', authority, receipts, records,
                                               expires_at=int(NOW.timestamp()) + 60)
    assert authority.calls == 0


def test_markdown_is_escaped_and_complete_bundle_is_screened(setup):
    authority, _, _ = setup
    authority.refresh_value['text'] = '<script>bad</script> ![image](https://example.test) `code`'
    result = preview('guide', 'human-session', authority)
    assert '<script>' not in result['markdown'] and '![image]' not in result['markdown']
    assert '&lt;script&gt;' in result['markdown'] and '&#33;&#91;image&#93;' in result['markdown']
    assert any('Reviewed history' in screened for screened in authority.screened)
    authority.histories['visible']['text'] = 'UNSAFE SENTINEL'
    with pytest.raises(HandbookError): preview('guide', 'human-session', authority)


def test_rendered_bundle_shares_recipe_byte_limit(setup):
    from anvil_serving.memory.recipes import _MAX_TEXT

    authority, _, _ = setup
    initial = preview('guide', 'human-session', authority)
    overhead = len(initial['markdown'].encode()) - len(authority.refresh_value['text'].encode())
    answer_bytes = _MAX_TEXT - overhead
    authority.refresh_value['text'] = 'é' * (answer_bytes // 2) + 'x' * (answer_bytes % 2)

    boundary = preview('guide', 'human-session', authority)
    assert len(boundary['markdown'].encode()) == _MAX_TEXT
    authority.source_value['fields']['text'] = boundary['markdown']
    assert preview('guide', 'human-session', authority)['publishable']

    authority.refresh_value['text'] += 'x'
    with pytest.raises(HandbookError):
        preview('guide', 'human-session', authority)


def test_expired_or_changed_evidence_holds_at_dispatch_and_serve(setup):
    authority, receipts, records = setup
    receipt = prepare('guide', 'human-session', authority, receipts, records,
                      expires_at=int(NOW.timestamp()) + 60)['receipt']
    authority.current = False
    with pytest.raises(HandbookError): publish('guide', receipt, 'human-session', authority, receipts, records)
    assert authority.calls == 0
    authority.current = True
    publish('guide', receipt, 'human-session', authority, receipts, records)
    authority.clock = authority.until
    with pytest.raises(HandbookError): serve(receipt, 'human-session', authority, receipts, records)


def test_history_permission_loss_during_read_holds_all_content(setup):
    authority, _, _ = setup
    original = authority.history
    def withdraw(*args):
        result = original(*args)
        authority.visible.clear()
        return result
    authority.history = withdraw
    with pytest.raises(HandbookError): preview('guide', 'human-session', authority)


def test_final_generation_expiry_blocks_preview(setup):
    authority, _, _ = setup
    original = authority.generation
    def expire_after_screen():
        if len(authority.screened) >= 2:
            authority.clock = authority.until
        return original()
    authority.screened.clear()
    authority.generation = expire_after_screen
    with pytest.raises(HandbookError): preview('guide', 'human-session', authority)


def test_unknown_publication_reconciles_without_repeating_write(setup):
    from anvil_serving.memory.handbook import reconcile

    authority, receipts, records = setup
    receipt = prepare('guide', 'human-session', authority, receipts, records,
                      expires_at=int(NOW.timestamp()) + 60)['receipt']
    authority.lost = True
    with pytest.raises(HandbookError): publish('guide', receipt, 'human-session', authority, receipts, records)
    assert authority.calls == 1
    authority.readable = False
    with pytest.raises(HandbookError): reconcile('guide', receipt, 'human-session', authority, receipts, records)
    authority.readable = True
    assert reconcile('guide', receipt, 'human-session', authority, receipts, records)['status'] == 'applied'
    assert authority.calls == 1


def test_unknown_publication_with_stale_citation_cannot_settle_before_pointer_update(setup):
    from anvil_serving.memory.handbook import reconcile

    authority, receipts, records = setup
    receipt = prepare('guide', 'human-session', authority, receipts, records,
                      expires_at=int(NOW.timestamp()) + 60)['receipt']
    authority.lost = True
    with pytest.raises(HandbookError):
        publish('guide', receipt, 'human-session', authority, receipts, records)
    assert authority.publication('recipe', 'one') is None

    authority.current = False
    assert preview('guide', 'human-session', authority)['statuses'] == [
        {'question': 'q1', 'status': 'stale'}]
    with pytest.raises(HandbookError):
        reconcile('guide', receipt, 'human-session', authority, receipts, records)
    assert records.get(receipt)['status'] == 'pending'
    assert receipts.show(receipt, actor='human:owner')['status'] == 'unknown'
    assert authority.publication('recipe', 'one') is None

    authority.current = True
    assert reconcile('guide', receipt, 'human-session', authority, receipts, records)['status'] == 'applied'
    assert authority.calls == 1


def test_revocation_immediately_before_retain_is_held(setup):
    authority, receipts, records = setup
    receipt = prepare('guide', 'human-session', authority, receipts, records,
                      expires_at=int(NOW.timestamp()) + 60)['receipt']
    original = authority.authorize
    def withdraw_on_authorization(*args):
        result = original(*args)
        authority.readable = False
        return result
    authority.authorize = withdraw_on_authorization
    with pytest.raises(HandbookError): publish('guide', receipt, 'human-session', authority, receipts, records)
    assert authority.calls == 0
    assert receipts.show(receipt, actor='human:owner')['status'] == 'preview'


def test_changed_approved_question_makes_prior_refresh_stale(setup):
    authority, _, _ = setup
    authority.question_value['revision'] = 'qv2'
    view = preview('guide', 'human-session', authority)
    assert view['statuses'] == [{'question': 'q1', 'status': 'stale'}]
    assert view['publishable'] is False


def test_same_rendered_text_cannot_reuse_receipt_for_changed_handbook_or_history(setup):
    authority, receipts, records = setup
    authority.previous_page = lambda _id: {'revision': 'old1', 'markdown': 'Prior reviewed page'}
    initial = preview('guide', 'human-session', authority)
    receipt = prepare('guide', 'human-session', authority, receipts, records,
                      expires_at=int(NOW.timestamp()) + 60)['receipt']
    record = records.get(receipt)
    assert record['context'] == {'kind': 'handbook/v1', 'handbook_id': 'guide',
        'handbook_revision': 'h1', 'digest': initial['review_digest']}
    assert record['selection_digest'] == initial['selection_digest']
    authority.previous_page = lambda _id: {'revision': 'old2', 'markdown': 'Prior reviewed page'}
    changed = preview('guide', 'human-session', authority)
    assert changed['markdown'] == initial['markdown'] and changed['diff'] == initial['diff']
    assert changed['review_digest'] != initial['review_digest']
    with pytest.raises(HandbookError): publish('guide', receipt, 'human-session', authority, receipts, records)
    authority.previous_page = lambda _id: {'revision': 'old1', 'markdown': 'Prior reviewed page'}
    authority.page['id'] = 'another-guide'
    same = preview('another-guide', 'human-session', authority)
    assert same['markdown'] == initial['markdown']
    with pytest.raises(HandbookError): publish('another-guide', receipt, 'human-session', authority, receipts, records)
    assert authority.calls == 0


def test_withdrawal_during_automatic_publish_readback_leaves_receipt_unknown(setup):
    from anvil_serving.memory.publication import PublicationError, reconcile as generic_reconcile

    authority, receipts, records = setup
    receipt = prepare('guide', 'human-session', authority, receipts, records,
                      expires_at=int(NOW.timestamp()) + 60)['receipt']
    readback = authority.readback
    def withdraw(*args):
        result = readback(*args)
        authority.readable = False
        return result
    authority.readback = withdraw
    with pytest.raises(HandbookError): publish('guide', receipt, 'human-session', authority, receipts, records)
    assert authority.calls == 1 and receipts.show(receipt, actor='human:owner')['status'] == 'unknown'
    # The generic reconciliation path cannot bypass the handbook context guard.
    authority.readable = True
    with pytest.raises(PublicationError): generic_reconcile(receipt, 'human-session', authority, receipts, records)
    assert receipts.show(receipt, actor='human:owner')['status'] == 'unknown'


def test_review_approval_binds_handbook_selection_and_evidence(setup):
    authority, receipts, records = setup
    view = preview('guide', 'human-session', authority)
    authority.reviewed = lambda _session, digest: digest == view['selection_digest']
    prepared = prepare('guide', 'human-session', authority, receipts, records,
                       expires_at=int(NOW.timestamp()) + 60)
    assert prepared['selection_digest'] == view['selection_digest']
    authority.question_value['revision'] = 'qv2'
    authority.refresh_value['question_revision'] = 'qv2'
    changed = preview('guide', 'human-session', authority)
    assert changed['markdown'] == view['markdown'] and changed['review_digest'] != view['review_digest']
    with pytest.raises(HandbookError):
        prepare('guide', 'human-session', authority, receipts, records, expires_at=int(NOW.timestamp()) + 60)


def test_reconcile_matches_only_exact_persisted_pointer_after_lost_ack(setup):
    from anvil_serving.memory.handbook import reconcile

    authority, receipts, records = setup
    receipt = prepare('guide', 'human-session', authority, receipts, records,
                      expires_at=int(NOW.timestamp()) + 60)['receipt']
    authority.lost = True
    with pytest.raises(HandbookError):
        publish('guide', receipt, 'human-session', authority, receipts, records)
    record = records.get(receipt)
    authority.destination_digest = record['output_digest']
    authority.record = {key: record[key] for key in ('scope_digest', 'source_digest', 'output_digest')}
    authority.record.update(destination_id='other', destination_digest=authority.destination_digest)
    with pytest.raises(HandbookError):
        reconcile('guide', receipt, 'human-session', authority, receipts, records)
    authority.record['destination_id'] = record['destination_id']
    assert not preview('guide', 'human-session', authority)['publishable']
    for _ in range(2):
        assert reconcile('guide', receipt, 'human-session', authority, receipts, records)['status'] == 'applied'
    assert authority.calls == 1


@pytest.mark.parametrize('stage', ['record', 'receipt'])
@pytest.mark.parametrize('change', ['expired', 'withdrawn'])
def test_reconcile_rechecks_generation_and_deadline_inside_each_write_lock(setup, monkeypatch, stage, change):
    from anvil_serving.memory.handbook import reconcile

    authority, receipts, records = setup
    receipt = prepare('guide', 'human-session', authority, receipts, records,
                      expires_at=int(NOW.timestamp()) + 60)['receipt']
    authority.lost = True
    with pytest.raises(HandbookError):
        publish('guide', receipt, 'human-session', authority, receipts, records)
    store, method = (records, '_begin') if stage == 'record' else (receipts, '_checked_transaction')
    acquire = getattr(store, method)

    def drift_on_lock(*args, **kwargs):
        result = acquire(*args, **kwargs)
        if kwargs.get('write', stage == 'receipt'):
            if change == 'expired':
                authority.clock = authority.until
            else:
                authority.epoch = 'withdrawn'
        return result

    with monkeypatch.context() as patch:
        patch.setattr(store, method, drift_on_lock)
        with pytest.raises(HandbookError):
            reconcile('guide', receipt, 'human-session', authority, receipts, records)
    assert authority.calls == 1
    assert records.get(receipt)['status'] == ('pending' if stage == 'record' else 'approved')
    assert receipts.show(receipt, actor='human:owner')['status'] == 'unknown'
    authority.clock = NOW
    authority.epoch = 'new-grant'
    assert reconcile('guide', receipt, 'human-session', authority, receipts, records)['status'] == 'applied'
    assert authority.calls == 1


def test_receipt_expires_during_last_handbook_preview(setup, monkeypatch):
    from datetime import timedelta

    authority, receipts, records = setup
    expiry = NOW + timedelta(seconds=10)
    receipt = prepare('guide', 'human-session', authority, receipts, records,
                      expires_at=int(expiry.timestamp()))['receipt']
    begin = receipts.begin
    original = authority.question

    def after_begin(*args, **kwargs):
        begin(*args, **kwargs)

        def delayed_question(*args):
            authority.clock = expiry
            return original(*args)

        authority.question = delayed_question

    monkeypatch.setattr(receipts, 'begin', after_begin)
    with pytest.raises(HandbookError):
        publish('guide', receipt, 'human-session', authority, receipts, records)
    assert authority.clock == expiry
    assert authority.calls == 0


def test_inline_settlement_accepts_own_exact_atomic_pointer_only(setup):
    authority, receipts, records = setup
    receipt = prepare('guide', 'human-session', authority, receipts, records,
                      expires_at=int(NOW.timestamp()) + 60)['receipt']
    retain = authority.retain

    def record_pointer(session, record, generation, deadline):
        retain(session, record, generation, deadline)
        authority.destination_digest = record['output_digest']
        authority.record = {key: record[key] for key in ('scope_digest', 'source_digest', 'output_digest', 'destination_id')}
        authority.record['destination_digest'] = authority.destination_digest

    authority.retain = record_pointer
    assert publish('guide', receipt, 'human-session', authority, receipts, records)['status'] == 'applied'
    assert receipts.show(receipt, actor='human:owner')['status'] == 'applied'
    assert authority.calls == 1
