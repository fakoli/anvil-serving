"""Real protected proposal store through the personal Connect review boundary."""
from dataclasses import replace
from datetime import timedelta
import os

import pytest

from anvil_serving.memory.policy import Bank, Grant, Policy, Principal
from anvil_serving.memory.proposal_store import ProposalStore
from anvil_serving.memory.proposals import ProposalService
from anvil_serving.memory.receipts import ReceiptStore
from anvil_serving.memory.review import ReviewError, ReviewService
from anvil_serving.observability.dashboard.access import ConnectAssertion, ConnectBinding
from tests.memory.test_proposals import Authority, NOW

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='protected store requires POSIX')
OWNER = 'human:' + 'a' * 64
SUBJECT = 'human:' + 'e' * 64


@pytest.fixture
def fixture(tmp_path):
    receipts = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    store = ProposalStore(receipts, initialize=True)
    authority = Authority()
    actor = Principal(SUBJECT, 'human', True)
    authority.policy = Policy('1', (Bank('personal', SUBJECT, 'human'),),
        (Grant('own', SUBJECT, 'human', 'personal', NOW,
               frozenset({'source', 'retain', 'invalidate', 'restore'}), permanent=True),))
    authority.authenticate = lambda _session: actor
    authority.resolve = lambda _subject, _kind: actor
    authority.interactive = lambda session: session == 'connect'
    authority.is_assistant = lambda session: session == 'assistant'
    authority.grant_reference = lambda *_args: None
    manager = ProposalService(store, receipts, authority)
    proposal = manager.submit('assistant', action='correction', source_bank='personal', source_id='doc',
        source_revision='revision-1', source_digest='a'*64, source_grant_id=None, target_bank='personal',
        audience=['owner'], proposed_text='private note')
    authority.generation = lambda: 'generation-1'
    authority.review_deadline = lambda *_args: NOW + timedelta(minutes=5)
    binding = ConnectBinding(OWNER, 'b'*32, 1, 1, 'c'*64, 'member')
    assertion = ConnectAssertion(binding, 300, 'member')
    live = {'value': True}
    review = ReviewService(manager, lambda *_args: live['value'], lambda _assertion: 'connect',
                           lambda owner, epoch: SUBJECT if (owner, epoch) == (OWNER, 'c'*64) else '', clock=lambda: 100)
    return review, assertion, proposal['id'], authority, live


def test_personal_review_and_exact_approval(fixture):
    review, assertion, proposal_id, authority, _ = fixture
    listing = review.dispatch(assertion, {'operation':'list'})['proposals']
    assert len(listing) == 1 and 'proposed_text' not in listing[0]
    record = review.dispatch(assertion, {'operation':'review', 'proposal_id':proposal_id})['proposal']
    assert record['proposed_text'] == 'private note' and 'author_binding' not in record
    result = review.dispatch(assertion, {'operation':'decide', 'proposal_id':proposal_id,
        'expected_digest':record['digest'], 'decision':'approve', 'reviewed_text':'redacted'})
    assert result['proposal']['status'] == 'approved'
    assert review.proposals.use('connect', proposal_id)['reviewed_text'] == 'redacted'


def test_reject_and_stale_digest(fixture):
    review, assertion, proposal_id, _, _ = fixture
    record = review.dispatch(assertion, {'operation':'review', 'proposal_id':proposal_id})['proposal']
    request = {'operation':'decide', 'proposal_id':proposal_id, 'decision':'reject',
               'expected_digest':'0'*64, 'reviewed_text':'private note'}
    with pytest.raises(ReviewError): review.dispatch(assertion, request)
    request['expected_digest'] = record['digest']
    assert review.dispatch(assertion, request)['proposal']['status'] == 'rejected'


def test_identity_and_policy_changes_fail_closed(fixture):
    review, assertion, proposal_id, authority, live = fixture
    with pytest.raises(ReviewError):
        review.dispatch(replace(assertion, binding=replace(assertion.binding, subject='human:'+'d'*64)),
                        {'operation':'review', 'proposal_id':proposal_id})
    record = review.dispatch(assertion, {'operation':'review', 'proposal_id':proposal_id})['proposal']
    authority.policy = replace(authority.policy, grants=())
    with pytest.raises(ReviewError):
        review.dispatch(assertion, {'operation':'decide', 'proposal_id':proposal_id, 'decision':'approve',
            'expected_digest':record['digest'], 'reviewed_text':'safe'})
    live['value'] = False
    with pytest.raises(ReviewError): review.dispatch(assertion, {'operation':'list'})


def test_other_banks_cannot_consume_personal_list_cap(fixture):
    from anvil_serving.memory.proposal_store import record_digest
    review, assertion, proposal_id, _, _ = fixture
    original = review.proposals.store.get(proposal_id)
    for number in range(60):
        hidden = dict(original, id=f'0-hidden-{number:03d}', source_bank='other', target_bank='other')
        hidden['digest'] = record_digest(hidden)
        review.proposals.store.create(hidden['id'], hidden)
    assert [row['id'] for row in review.dispatch(assertion, {'operation':'list'})['proposals']] == [proposal_id]


def test_deadline_crossed_after_second_visible_review_blocks_entire_list(fixture):
    review, assertion, _, authority, _ = fixture
    review.proposals.submit('assistant', action='correction', source_bank='personal', source_id='doc',
        source_revision='revision-1', source_digest='a'*64, source_grant_id=None, target_bank='personal',
        audience=['owner'], proposed_text='another')
    clock = {'now': NOW}
    authority.now = lambda: clock['now']
    original = review.proposals.review
    calls = 0
    def read(*args):
        nonlocal calls
        calls += 1
        result = original(*args)
        if calls == 4:
            clock['now'] = NOW + timedelta(minutes=5)
        return result
    review.proposals.review = read
    with pytest.raises(ReviewError): review.dispatch(assertion, {'operation':'list'})
    assert calls == 4


def test_principal_revoked_immediately_before_commit_holds_decision(fixture):
    review, assertion, proposal_id, _, live = fixture
    record = review.dispatch(assertion, {'operation':'review', 'proposal_id':proposal_id})['proposal']
    original = review.proposals.receipts.begin
    def begin(*args):
        original(*args)
        live['value'] = False
    review.proposals.receipts.begin = begin
    with pytest.raises(ReviewError):
        review.dispatch(assertion, {'operation':'decide', 'proposal_id':proposal_id, 'decision':'approve',
            'expected_digest':record['digest'], 'reviewed_text':'safe'})
    assert review.proposals.store.get(proposal_id)['status'] == 'pending'


def test_ineligible_same_bank_proposals_do_not_consume_list_cap(fixture):
    from anvil_serving.memory.proposal_store import record_digest
    review, assertion, proposal_id, _, _ = fixture
    original = review.proposals.store.get(proposal_id)
    for number in range(55):
        hidden = dict(original, id=f'0-stale-{number:03d}', source_digest='b'*64)
        hidden['digest'] = record_digest(hidden)
        review.proposals.store.create(hidden['id'], hidden)
    rows = review.dispatch(assertion, {'operation':'list'})['proposals']
    assert [row['id'] for row in rows] == [proposal_id]


def test_expiry_while_waiting_for_write_lock_reconciles_and_allows_retry(fixture):
    from concurrent.futures import ThreadPoolExecutor
    import sqlite3
    import threading

    review, assertion, proposal_id, authority, _ = fixture
    record = review.dispatch(assertion, {'operation':'review', 'proposal_id':proposal_id})['proposal']
    request = {'operation':'decide', 'proposal_id':proposal_id, 'decision':'approve',
               'expected_digest':record['digest'], 'reviewed_text':'safe'}
    receipts = review.proposals.receipts
    store = review.proposals.store
    clock = {'now': NOW}
    authority.now = lambda: clock['now']
    captured = []
    original_create, original_begin, original_connect = receipts.create, receipts.begin, store._connect
    locked, attempted = threading.Event(), threading.Event()
    blocker = sqlite3.connect(store.path, isolation_level=None, check_same_thread=False)
    def create(*args, **kwargs):
        result = original_create(*args, **kwargs)
        captured.append(result)
        return result
    def begin(*args):
        original_begin(*args)
        blocker.execute('BEGIN EXCLUSIVE')
        locked.set()
    def connect():
        if locked.is_set(): attempted.set()
        return original_connect()
    receipts.create, receipts.begin, store._connect = create, begin, connect
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(review.dispatch, assertion, request)
            assert locked.wait(5) and attempted.wait(5)
            clock['now'] = NOW + timedelta(minutes=5)
            blocker.execute('ROLLBACK')
            with pytest.raises(ReviewError): future.result(timeout=10)
    finally:
        blocker.close()
        receipts.begin, store._connect = original_begin, original_connect
    assert store.get(proposal_id)['status'] == 'pending'
    assert receipts.show(captured[0], actor=SUBJECT)['status'] == 'not_applied'
    clock['now'] = NOW
    assert review.dispatch(assertion, request)['proposal']['status'] == 'approved'


@pytest.mark.parametrize('expired', ['authority', 'session'])
def test_expiry_in_final_generation_callback_blocks_context(fixture, expired):
    review, assertion, _, authority, _ = fixture
    current = {'authority': NOW, 'session': 100, 'calls': 0}
    authority.now = lambda: current['authority']
    review.clock = lambda: current['session']
    def generation():
        current['calls'] += 1
        if current['calls'] == 2:
            if expired == 'authority': current['authority'] = NOW + timedelta(minutes=5)
            else: current['session'] = assertion.session_exp
        return 'generation-1'
    authority.generation = generation
    with pytest.raises(ValueError): review._context(assertion)
    assert current['calls'] == 2


def test_review_screened_current_evidence_and_incomplete_fallback(fixture):
    review, assertion, proposal_id, authority, _ = fixture
    request = {'operation':'review', 'proposal_id':proposal_id}
    assert review.dispatch(assertion, request)['proposal']['evidence'] == {
        'before':'', 'uncertainty':'', 'complete':False}
    authority.review_evidence = lambda *_: {'revision':'revision-1', 'digest':'a'*64,
        'before':'old value', 'uncertainty':'may be outdated', 'complete':True}
    authority.screen_evidence = lambda *_: True
    result = review.dispatch(assertion, request)['proposal']
    assert result['evidence'] == {'before':'old value', 'uncertainty':'may be outdated', 'complete':True}
    assert result['proposed_text'] == 'private note' and result['audience'] == ['owner']
    authority.screen_evidence = lambda *_: False
    with pytest.raises(ReviewError): review.dispatch(assertion, request)
    authority.screen_evidence = lambda *_: True
    authority.source_revision = 'revision-2'
    with pytest.raises(ReviewError): review.dispatch(assertion, request)


def test_history_requires_current_authority_and_applied_receipt(fixture):
    review, assertion, proposal_id, authority, _ = fixture
    proposal = review.dispatch(assertion, {'operation':'review', 'proposal_id':proposal_id})['proposal']
    review.dispatch(assertion, {'operation':'decide', 'proposal_id':proposal_id, 'decision':'reject',
        'expected_digest':proposal['digest'], 'reviewed_text':'redacted'})
    history = review.dispatch(assertion, {'operation':'history'})['decisions']
    assert history == [{'id':proposal_id, 'action':'correction', 'status':'rejected', 'source_revision':'revision-1'}]
    assert 'private note' not in str(history) and 'redacted' not in str(history)
    authority.source_revision = 'revision-2'
    assert review.dispatch(assertion, {'operation':'history'}) == {'decisions': []}


def test_evidence_source_mismatch_and_late_revocation_are_held(fixture):
    review, assertion, proposal_id, authority, live = fixture
    evidence = {'revision':'revision-1', 'digest':'b'*64, 'before':'hidden', 'uncertainty':None, 'complete':True}
    authority.review_evidence = lambda *_: evidence
    authority.screen_evidence = lambda *_: True
    with pytest.raises(ReviewError):
        review.dispatch(assertion, {'operation':'review', 'proposal_id':proposal_id})
    evidence['digest'] = 'a'*64
    def screen(*_args):
        live['value'] = False
        return True
    authority.screen_evidence = screen
    with pytest.raises(ReviewError):
        review.dispatch(assertion, {'operation':'review', 'proposal_id':proposal_id})


def test_evidence_mutation_and_generation_drift_suppress_result(fixture):
    review, assertion, proposal_id, authority, _ = fixture
    value = {'revision':'revision-1', 'digest':'a'*64, 'before':'safe', 'uncertainty':None, 'complete':True}
    authority.review_evidence = lambda *_args: value
    def mutate(*args):
        args[-1]['before'] = 'other'
        return True
    authority.screen_evidence = mutate
    with pytest.raises(ReviewError):
        review.dispatch(assertion, {'operation':'review', 'proposal_id':proposal_id})
    epoch = {'value':'generation-1'}
    authority.generation = lambda: epoch['value']
    def change(*_args):
        epoch['value'] = 'generation-2'
        return True
    authority.screen_evidence = change
    with pytest.raises(ReviewError):
        review.dispatch(assertion, {'operation':'review', 'proposal_id':proposal_id})


def test_list_fifty_uses_constant_home_checks(fixture):
    from anvil_serving.memory.proposal_store import record_digest
    review, assertion, proposal_id, _, _ = fixture
    original = review.proposals.store.get(proposal_id)
    for number in range(49):
        item = dict(original, id=f'p-{number:03d}')
        item['digest'] = record_digest(item)
        review.proposals.store.create(item['id'], item)
    checks = []
    review.principal_check = lambda *args: checks.append(args) or True
    result = review.dispatch(assertion, {'operation':'list'})
    assert len(result['proposals']) == 50
    assert len(checks) == 4


def test_history_many_stale_items_has_constant_home_checks(fixture):
    from anvil_serving.memory.proposals import ProposalError
    review, assertion, _, _, _ = fixture
    checks, reads = [], []
    review.principal_check = lambda *args: checks.append(args) or True
    review.proposals.store.decisions_for_bank = lambda _bank: [f'p-{i:03d}' for i in range(180)]
    review.proposals._get = lambda identity: {'id': identity, 'source_bank':'personal', 'target_bank':'personal'}
    def history(_session, identity):
        reads.append(identity)
        if int(identity[2:]) < 130:
            raise ProposalError('stale')
        return {'id':identity, 'action':'correction', 'status':'approved', 'source_revision':'revision-1'}
    review.proposals.history = history
    result = review.dispatch(assertion, {'operation':'history'})
    assert len(result['decisions']) == 50 and len(reads) == 230
    assert len(checks) == 4


def test_expired_session_in_ineligible_scan_stops_immediately(fixture):
    from anvil_serving.memory.proposals import ProposalError
    review, assertion, _, _, _ = fixture
    review.proposals.store.pending_for_bank = lambda _bank: [f'p-{i:03d}' for i in range(180)]
    reads = []
    def inaccessible(_session, identity):
        reads.append(identity)
        review.clock = lambda: assertion.session_exp
        raise ProposalError('not visible')
    review.proposals.review = inaccessible
    with pytest.raises(ReviewError):
        review.dispatch(assertion, {'operation':'list'})
    assert reads == ['p-000']


def test_native_revocation_during_scan_is_rechecked_before_response(fixture):
    review, assertion, proposal_id, _, live = fixture
    original = review.proposals.review
    calls = []
    def read(*args):
        record = original(*args)
        live['value'] = False
        return record
    review.proposals.review = read
    review.principal_check = lambda *_args: calls.append(1) or live['value']
    with pytest.raises(ReviewError):
        review.dispatch(assertion, {'operation':'list'})
    assert len(calls) == 3 and review.proposals.store.get(proposal_id)['status'] == 'pending'


def test_generation_revocation_in_ineligible_history_aborts_scan(fixture):
    from anvil_serving.memory.proposals import ProposalError
    review, assertion, _, authority, _ = fixture
    review.proposals.store.decisions_for_bank = lambda _bank: [f'p-{i:03d}' for i in range(180)]
    review.proposals._get = lambda identity: {'id':identity, 'source_bank':'personal', 'target_bank':'personal'}
    reads = []
    def inaccessible(_session, identity):
        reads.append(identity)
        authority.generation = lambda: 'generation-2'
        raise ProposalError('not visible')
    review.proposals.history = inaccessible
    with pytest.raises(ReviewError):
        review.dispatch(assertion, {'operation':'history'})
    assert reads == ['p-000']


@pytest.fixture
def bot_review(tmp_path):
    from types import SimpleNamespace
    from anvil_serving.memory.policy import BotBinding
    receipts = ReceiptStore(tmp_path, initialize=True, clock=lambda:100)
    store = ProposalStore(receipts, initialize=True)
    auth = Authority()
    reviewer = Principal(SUBJECT, 'human', True)
    bot = Principal('bot:writer', 'bot', True, key_id='key', login='login', device_id='node',
                    capability='capability', login_verified=True)
    binding = SimpleNamespace(bot_subject=bot.subject, source_bank='bot-home', reviewer_subject=SUBJECT, target_bank='personal')
    auth.policy = Policy('1', (Bank('personal', SUBJECT, 'human'), Bank('bot-home', bot.subject, 'bot')),
        (Grant('human-home', SUBJECT, 'human', 'personal', NOW, frozenset({'source', 'publish', 'retain'}), permanent=True),
         Grant('borrow', SUBJECT, 'human', 'bot-home', NOW, frozenset({'source', 'publish', 'retain'}), permanent=True),
         Grant('bot-home-grant', bot.subject, 'bot', 'bot-home', NOW, frozenset({'source', 'publish', 'retain'}), permanent=True)),
        (BotBinding(bot.subject, 'key', 'login', 'node', 'capability', 'bot-home'),))
    auth.authenticate = lambda session: bot if session == 'bot' else reviewer
    auth.resolve = lambda subject, kind: bot if (subject, kind) == (bot.subject, 'bot') else reviewer
    auth.author_binding = lambda session: 'bound-bot' if session == 'bot' else 'human-binding'
    auth.author_valid = lambda author, pin: (author == bot and pin == 'bound-bot') or (author == reviewer and pin == 'human-binding')
    auth.interactive = lambda session: session == 'connect'
    auth.is_assistant = lambda session: session == 'bot'
    auth.grant_reference = lambda actor, bank, _op: 'borrow' if actor == reviewer and bank == 'bot-home' else None
    auth.review_binding = lambda record, actor: (actor == reviewer and record['author'] == bot.subject
        and record['source_bank'] == 'bot-home' and ((record['action'] == 'correction' and record['target_bank'] == 'bot-home')
        or (record['action'] == 'publish' and record['target_bank'] == 'personal')))
    auth.review_bindings = lambda _session, _bank: (binding,)
    auth.generation = lambda:'generation-1'
    auth.review_deadline = lambda *_:NOW + timedelta(minutes=5)
    manager = ProposalService(store, receipts, auth)
    def submit(action, target):
        return manager.submit('bot', action=action, source_bank='bot-home', source_id='doc',
            source_revision='revision-1', source_digest='a'*64, source_grant_id=None,
            target_bank=target, audience=[SUBJECT], proposed_text='draft from bot')['id']
    correction = submit('correction', 'bot-home')
    lesson = submit('publish', 'personal')
    assertion = ConnectAssertion(ConnectBinding(OWNER, 'b'*32, 1, 1, 'c'*64, 'member'), 300, 'member')
    copies = []
    def controlled_writer(_assertion, proposal_id, guard):
        guard()
        approved = manager.use('connect', proposal_id)
        copies.append((approved['target_bank'], approved['reviewed_text']))
        guard()
    review = ReviewService(manager, lambda *_:True, lambda _:'connect', lambda _owner, _epoch:SUBJECT,
                           clock=lambda:100, on_approved=controlled_writer)
    return review, assertion, correction, lesson, auth, copies


def test_bound_bot_correction_and_cross_bank_lesson_reach_reviewer(bot_review):
    review, assertion, correction, lesson, _authority, copies = bot_review
    listed = review.dispatch(assertion, {'operation':'list'})['proposals']
    assert {item['id'] for item in listed} == {correction, lesson}
    record = review.dispatch(assertion, {'operation':'review', 'proposal_id':lesson})['proposal']
    assert record['proposed_text'] == 'draft from bot'
    assert not copies
    result = review.dispatch(assertion, {'operation':'decide', 'proposal_id':lesson, 'decision':'approve',
        'expected_digest':record['digest'], 'reviewed_text':'redacted reusable lesson'})
    assert result['proposal']['status'] == 'approved'
    assert copies == [('personal', 'redacted reusable lesson')]
    history = review.dispatch(assertion, {'operation':'history'})['decisions']
    assert [row['id'] for row in history] == [lesson] and 'draft from bot' not in str(history)
    assert review.dispatch(assertion, {'operation':'review', 'proposal_id':correction})['proposal']['action'] == 'correction'


@pytest.mark.parametrize('missing', ['source', 'publish'])
def test_revoked_borrowed_source_or_publish_hides_bot_and_blocks_direct_review(bot_review, missing):
    review, assertion, _correction, lesson, authority, copies = bot_review
    grants = list(authority.policy.grants)
    grants[1] = replace(grants[1], operations=grants[1].operations - {missing})
    authority.policy = replace(authority.policy, grants=tuple(grants))
    assert review.dispatch(assertion, {'operation':'list'}) == {'proposals':[]}
    with pytest.raises(ReviewError): review.dispatch(assertion, {'operation':'review', 'proposal_id':lesson})
    assert copies == []


def test_cross_bank_review_holds_when_binding_or_reviewer_changes(bot_review):
    review, assertion, _correction, lesson, authority, copies = bot_review
    authority.review_binding = lambda *_:False
    assert review.dispatch(assertion, {'operation':'list'}) == {'proposals':[]}
    with pytest.raises(ReviewError): review.dispatch(assertion, {'operation':'review', 'proposal_id':lesson})
    assert copies == []


def test_temporary_borrowed_grant_bounds_review_response(bot_review):
    review, assertion, _correction, _lesson, authority, _copies = bot_review
    grant = authority.policy.grants[1]
    authority.policy = replace(authority.policy, grants=(authority.policy.grants[0],
        replace(grant, permanent=False, expires_at=NOW + timedelta(seconds=2)), authority.policy.grants[2]))
    clock = {'value':NOW}
    authority.now = lambda:clock['value']
    original = review.proposals.review
    def expire(*args):
        value = original(*args)
        clock['value'] = NOW + timedelta(seconds=2)
        return value
    review.proposals.review = expire
    with pytest.raises(ReviewError): review.dispatch(assertion, {'operation':'list'})


def test_missing_bot_reviewer_binding_hides_even_an_authorized_source(bot_review):
    review, assertion, _, lesson, authority, copies = bot_review
    del authority.review_binding
    assert review.dispatch(assertion, {'operation': 'list'}) == {'proposals': []}
    with pytest.raises(ReviewError):
        review.dispatch(assertion, {'operation': 'review', 'proposal_id': lesson})
    assert copies == []
