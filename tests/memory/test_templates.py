"""Role template creation through the owner surface and protected receipts."""
from datetime import timedelta
import json
import os
from types import SimpleNamespace

import pytest

from anvil_serving.memory import owner
from anvil_serving.memory.policy import Grant, Principal
from anvil_serving.memory.proposal_store import ProposalStore
from anvil_serving.memory.proposals import ProposalService
from anvil_serving.memory.store import StoreError
from tests.memory.test_owner import MANAGER, NOW, SUBJECT

pytest_plugins = ('tests.memory.test_owner',)
pytestmark = pytest.mark.skipif(os.name != 'posix', reason='protected policy storage')


class TemplateAuthority:
    def __init__(self, store):
        self.store = store
        self.clock = NOW
        self.epoch = 'generation1'
        self.enabled = True
        self.allowed = True
        self.safe = True
        self.banks = {}
        self.calls = []
        self.fail = False
        self.source_revision = 'source1'
    def generation(self): return self.epoch
    def now(self): return self.clock
    def deadline(self): return NOW + timedelta(minutes=10)
    def available(self, *args): return self.enabled
    def recovered(self, action): return self.enabled and action == 'role_create'
    def authenticate(self, _session): return Principal(SUBJECT, 'human', True)
    def interactive(self, session): return session == 'human'
    def is_assistant(self, session): return session == 'assistant'
    def author_binding(self, _session): return 'binding1'
    def author_valid(self, _actor, binding): return self.allowed and binding == 'binding1'
    def resolve(self, subject, kind): return Principal(subject, kind, True)
    def snapshot(self): return self.store.snapshot()
    def source(self, *_args): return {'revision':self.source_revision, 'digest':'a'*64}
    def can_read(self, *_args): return self.allowed
    def grant_reference(self, *_args): return None
    def may_review(self, *_args): return self.allowed
    def review_current(self, record, reviewer, snapshot):
        return (self.allowed and reviewer.subject == SUBJECT and snapshot == self.store.snapshot()
                and record['source_revision'] == self.source_revision)
    def screen(self, _definition): return self.safe
    def inspect(self, bank): return self.banks.get(bank)
    def create(self, plan, definition, generation, deadline, *, precommit):
        assert self.generation() == generation and self.now() < deadline and plan['bank'] not in self.banks
        if precommit() is not True:
            raise ValueError
        self.calls.append(plan['bank'])
        self.banks[plan['bank']] = {'bank':plan['bank'], 'instructions':definition['instructions'],
            'questions':definition['questions'], 'documents':0, 'facts':0, 'grants':0,
            'keys':0, 'history':0, 'webhooks':0}
        if self.fail: raise TimeoutError
    def readback(self, bank): return dict(self.banks[bank])


@pytest.fixture
def setup(environment, monkeypatch):
    store, change, _ = environment
    change('grant', Grant('template-source', SUBJECT, 'human', 'personal', NOW,
                          frozenset({'source','publish'}), permanent=True))
    authority = TemplateAuthority(store)
    records = ProposalStore(store.receipts, initialize=True)
    proposals = ProposalService(records, store.receipts, authority)
    monkeypatch.setattr(owner, '_environment', lambda:(store, MANAGER, SimpleNamespace(template_writer=authority), store._document()))
    return store, authority, proposals


def approval(setup, definition=None, *, source_grant_id=None):
    _, _, proposals = setup
    value = definition or {'schema':'anvil-role-template/v1', 'instructions':'Help with planning.',
                           'questions':['What changed?', 'What remains?']}
    text = json.dumps(value, separators=(',', ':'))
    item = proposals.submit('assistant', action='publish', source_bank='personal', source_id='template-source',
                            source_revision='source1', source_digest='a'*64, source_grant_id=source_grant_id,
                            target_bank='personal', audience=['reader'], proposed_text=text)
    preview = proposals.preview('human', item['id'], decision='approved', reviewed_text=text,
                                expires_at=int(NOW.timestamp())+60)
    proposals.decide('human', item['id'], decision='approved', reviewed_text=text, receipt=preview['receipt'],
                     expected_digest=preview['proposal_digest'])
    return item['id']


def test_reviewed_template_creates_clean_bank_through_owner(setup):
    store, writer, _ = setup
    template = approval(setup)
    before = store.snapshot()
    view = owner.run('bank create', template=template)
    assert view['status'] == 'preview' and view['grants'] == view['keys'] == []
    assert view['questions'] == ['What changed?', 'What remains?'] and not writer.calls
    result = owner.run('bank create', confirm=True, receipt=view['receipt'])
    assert result['status'] == 'verified' and result['empty'] and not result['starter_content']
    after = store.snapshot()
    assert len(after.banks) == len(before.banks)+1 and after.grants == before.grants
    assert all(g.bank_id != result['bank'] for g in after.grants)
    assert store.receipts.show(view['receipt'], actor=MANAGER.subject)['status'] == 'applied'
    with pytest.raises(StoreError): owner.run('bank create', confirm=True, receipt=view['receipt'])


@pytest.mark.parametrize('extra', [{'instructions':'pass\u200bword'}, {'instructions':'example\x7f'},
                                  {'credentials':'secret'}, {'history':[]}, {'webhooks':['example']}, {'instructions':'send to user@example.test'}])
def test_sensitive_or_inherited_template_is_held(setup, extra):
    _, writer, _ = setup
    template = approval(setup, {'schema':'anvil-role-template/v1', 'instructions':'Basic role',
                                'questions':['What changed?'], **extra})
    assert owner.run('bank create', template=template)['status'] == 'held_for_review'
    assert not writer.calls


def test_unqualified_backend_holds_without_creating(setup):
    store, _, _ = setup
    template = approval(setup)
    owner_backend = owner._environment
    try:
        owner._environment = lambda:(store, MANAGER, None, store._document())
        assert owner.run('bank create', template=template)['status'] == 'held_for_recovery'
    finally:
        owner._environment = owner_backend


@pytest.mark.parametrize('drift', ['policy', 'review', 'screen', 'backend', 'recovery'])
def test_stale_authority_and_sensitive_changes_block_confirmation(setup, drift):
    store, writer, _ = setup
    view = owner.run('bank create', template=approval(setup))
    if drift == 'policy': writer.epoch = 'generation2'
    elif drift == 'review': writer.allowed = False
    elif drift == 'screen': writer.safe = False
    elif drift == 'backend': writer.banks[view['bank']] = {'preexisting':True}
    else: writer.enabled = False
    if drift == 'recovery':
        assert owner.run('bank create', confirm=True, receipt=view['receipt'])['status'] == 'held_for_recovery'
    elif drift == 'screen':
        assert owner.run('bank create', confirm=True, receipt=view['receipt'])['status'] == 'held_for_review'
    else:
        with pytest.raises(StoreError): owner.run('bank create', confirm=True, receipt=view['receipt'])
    assert not writer.calls and store.receipts.show(view['receipt'], actor=MANAGER.subject)['status'] == 'preview'


def test_uncertain_creation_is_never_retried(setup):
    store, writer, _ = setup
    template = approval(setup)
    view = owner.run('bank create', template=template)
    competing = owner.run('bank create', template=template)
    writer.fail = True
    with pytest.raises(StoreError): owner.run('bank create', confirm=True, receipt=view['receipt'])
    assert store.receipts.show(view['receipt'], actor=MANAGER.subject)['status'] == 'unknown'
    with pytest.raises(StoreError): owner.run('bank create', confirm=True, receipt=view['receipt'])
    with pytest.raises(StoreError): owner.run('bank create', template=template)
    writer.screen = lambda _definition: pytest.fail('unresolved work must block screening')
    with pytest.raises(StoreError): owner.run('bank create', confirm=True, receipt=competing['receipt'])
    assert len(writer.calls) == 1


@pytest.mark.parametrize('change', ['source', 'reviewer', 'screen', 'expiry'])
def test_atomic_backend_rechecks_authority_at_commit(setup, change):
    store, writer, _ = setup
    view = owner.run('bank create', template=approval(setup))
    original = writer.create
    def delayed(*args, **kwargs):
        if change == 'source': writer.source_revision = 'source2'
        elif change == 'reviewer': writer.allowed = False
        elif change == 'screen': writer.safe = False
        else: writer.clock = NOW + timedelta(seconds=300)
        return original(*args, **kwargs)
    writer.create = delayed
    with pytest.raises(StoreError): owner.run('bank create', confirm=True, receipt=view['receipt'])
    assert not writer.calls and not writer.banks
    assert store.receipts.show(view['receipt'], actor=MANAGER.subject)['status'] == 'unknown'


def test_policy_lock_rechecks_deadline_before_publishing(setup, monkeypatch):
    store, writer, _ = setup
    view = owner.run('bank create', template=approval(setup))
    before = store.snapshot()
    original = store.receipts.begin
    def delayed(receipt, scope):
        original(receipt, scope)
        if scope.action == 'add-bank':
            writer.clock = NOW + timedelta(seconds=300)
    monkeypatch.setattr(store.receipts, 'begin', delayed)
    with pytest.raises(StoreError): owner.run('bank create', confirm=True, receipt=view['receipt'])
    assert store.snapshot() == before
    assert len(writer.calls) == 1 and store.receipts.show(view['receipt'], actor=MANAGER.subject)['status'] == 'unknown'


@pytest.mark.parametrize('clock', ['writer', 'receipt'])
def test_final_receipt_lock_rechecks_deadline(setup, monkeypatch, clock):
    store, writer, _ = setup
    view = owner.run('bank create', template=approval(setup))
    original_reconcile = store.receipts.reconcile
    original_transaction = store.receipts._checked_transaction
    def reconcile(receipt, scope, **kwargs):
        if scope.action == 'role-create':
            def delayed(connection, *, write=True):
                original_transaction(connection, write=write)
                if write:
                    if clock == 'writer':
                        writer.clock = NOW + timedelta(seconds=300)
                    else:
                        patch.setattr(store.receipts, 'clock', lambda: NOW.timestamp() + 300)
            with monkeypatch.context() as patch:
                patch.setattr(store.receipts, '_checked_transaction', delayed)
                return original_reconcile(receipt, scope, **kwargs)
        return original_reconcile(receipt, scope, **kwargs)
    monkeypatch.setattr(store.receipts, 'reconcile', reconcile)
    with pytest.raises(StoreError): owner.run('bank create', confirm=True, receipt=view['receipt'])
    assert store.receipts.show(view['receipt'], actor=MANAGER.subject)['status'] == 'unknown'
    assert len(writer.calls) == 1


def test_writer_must_invoke_atomic_guard_before_acknowledgement(setup):
    store, writer, _ = setup
    view = owner.run('bank create', template=approval(setup))
    def ignores_guard(plan, definition, generation, deadline, *, precommit):
        writer.calls.append(plan['bank'])
    writer.create = ignores_guard
    with pytest.raises(StoreError): owner.run('bank create', confirm=True, receipt=view['receipt'])
    assert store.receipts.show(view['receipt'], actor=MANAGER.subject)['status'] == 'unknown'
    assert len(writer.calls) == 1


def test_writer_ignoring_negative_guard_cannot_install_policy(setup):
    store, writer, _ = setup
    view = owner.run('bank create', template=approval(setup))
    before = store.snapshot()
    create = writer.create

    def ignores_failure(plan, definition, generation, deadline, *, precommit):
        writer.allowed = False
        assert precommit() is False
        writer.allowed = True
        create(plan, definition, generation, deadline, precommit=lambda: True)

    writer.create = ignores_failure
    with pytest.raises(StoreError):
        owner.run('bank create', confirm=True, receipt=view['receipt'])
    assert store.snapshot() == before
    assert store.receipts.show(view['receipt'], actor=MANAGER.subject)['status'] == 'unknown'


@pytest.mark.parametrize('drift', ['sensitive', 'expired', 'withdrawn_during_screen'])
def test_unauthorized_review_never_discloses_template_classification(setup, drift):
    _, writer, _ = setup
    template = approval(setup, {'history': ['hidden']} if drift == 'sensitive' else None)
    screened = []

    def screen(definition):
        screened.append(True)
        writer.allowed = False
        return False

    writer.screen = screen
    if drift == 'sensitive':
        writer.allowed = False
    elif drift == 'expired':
        writer.clock = writer.deadline()
    with pytest.raises(StoreError):
        owner.run('bank create', template=template)
    assert bool(screened) is (drift == 'withdrawn_during_screen')
    assert not writer.calls


@pytest.mark.parametrize('change', ['expired', 'generation'])
@pytest.mark.parametrize('when', ['before', 'during'])
def test_confirmation_does_not_disclose_screening_after_preview_drift(setup, change, when):
    store, writer, _ = setup
    view = owner.run('bank create', template=approval(setup))
    screened = []

    def drift():
        if change == 'expired':
            writer.clock = NOW + timedelta(seconds=300)
        else:
            writer.epoch = 'generation2'

    def screen(_definition):
        screened.append(True)
        if when == 'during':
            drift()
        return False

    writer.screen = screen
    if when == 'before':
        drift()
    with pytest.raises(StoreError):
        owner.run('bank create', confirm=True, receipt=view['receipt'])
    assert bool(screened) is (when == 'during')
    assert not writer.calls
    assert store.receipts.show(view['receipt'], actor=MANAGER.subject)['status'] == 'preview'


@pytest.mark.parametrize('phase', ['before_write', 'readback', 'policy_commit'])
@pytest.mark.parametrize('drift', ['writer_clock', 'receipt_clock', 'generation'])
def test_no_screening_after_confirmation_drift(setup, monkeypatch, phase, drift):
    store, writer, _ = setup
    preview = owner.run('bank create', template=approval(setup))
    original_begin = store.receipts.begin
    original_readback = writer.readback
    original_review = writer.review_current
    armed, changed, late_screen = [], [], []

    def begin(receipt, scope):
        original_begin(receipt, scope)
        if ((phase == 'before_write' and scope.action == 'role-create')
                or (phase == 'policy_commit' and scope.action == 'add-bank')):
            armed.append(True)

    def readback(bank):
        value = original_readback(bank)
        if phase == 'readback':
            armed.append(True)
        return value

    def review(*args):
        valid = original_review(*args)
        if armed and not changed:
            changed.append(True)
            if drift == 'writer_clock':
                writer.clock = NOW + timedelta(seconds=300)
            elif drift == 'receipt_clock':
                monkeypatch.setattr(store.receipts, 'clock', lambda: NOW.timestamp() + 300)
            else:
                writer.epoch = 'generation2'
        return valid

    def screen(_definition):
        if changed:
            late_screen.append(True)
        return True

    monkeypatch.setattr(store.receipts, 'begin', begin)
    writer.readback, writer.review_current, writer.screen = readback, review, screen
    with pytest.raises(StoreError):
        owner.run('bank create', confirm=True, receipt=preview['receipt'])
    assert changed and not late_screen
    assert len(writer.calls) == (0 if phase == 'before_write' else 1)
    status = store.receipts.show(preview['receipt'], actor=MANAGER.subject)['status']
    assert status == ('not_applied' if phase == 'before_write' else 'unknown')


@pytest.mark.parametrize('drift', ['generation', 'recovery', 'availability', 'policy'])
def test_preview_does_not_disclose_classification_after_drift(setup, monkeypatch, drift):
    store, writer, _ = setup
    template = approval(setup)

    def screen(_definition):
        if drift == 'generation':
            writer.epoch = 'generation2'
        elif drift == 'policy':
            monkeypatch.setattr(store, 'snapshot', lambda: None)
        elif drift == 'availability':
            writer.enabled = False
        else:
            writer.recovered = lambda _action: False
        return False

    writer.screen = screen
    with pytest.raises(StoreError):
        owner.run('bank create', template=template)
    assert not writer.calls


@pytest.mark.parametrize('drift', ['expired', 'scope', 'unresolved'])
def test_recovery_hold_cannot_mask_invalid_template_receipt(setup, monkeypatch, drift):
    store, writer, _ = setup
    template = approval(setup)
    view = owner.run('bank create', template=template)
    if drift == 'expired':
        monkeypatch.setattr(store.receipts, 'clock', lambda: view['expires_at'])
    elif drift == 'scope':
        from anvil_serving.memory import plans
        load_plan = plans.load
        monkeypatch.setattr(plans, 'load', lambda *args: {**load_plan(*args), 'bank': 'different'})
    else:
        other = owner.run('bank create', template=template)
        writer.fail = True
        with pytest.raises(StoreError):
            owner.run('bank create', confirm=True, receipt=other['receipt'])
    writer.enabled = False
    with pytest.raises(StoreError):
        owner.run('bank create', confirm=True, receipt=view['receipt'])
    if drift == 'unresolved':
        with pytest.raises(StoreError):
            owner.run('bank create', template=template)
    assert store.receipts.show(view['receipt'], actor=MANAGER.subject)['status'] == 'preview'


def test_applied_receipt_survives_clock_tick_after_commit(setup, monkeypatch):
    store, writer, _ = setup
    view = owner.run('bank create', template=approval(setup))
    reconcile = store.receipts.reconcile

    def advance_after_commit(receipt, scope, **kwargs):
        reconcile(receipt, scope, **kwargs)
        if scope.action == 'role-create':
            writer.clock = NOW + timedelta(seconds=300)
            monkeypatch.setattr(store.receipts, 'clock', lambda: view['expires_at'])

    monkeypatch.setattr(store.receipts, 'reconcile', advance_after_commit)
    result = owner.run('bank create', confirm=True, receipt=view['receipt'])
    assert result['status'] == 'verified' and result['applied']
    assert store.receipts.show(view['receipt'], actor=MANAGER.subject)['status'] == 'applied'
    assert writer.calls == [view['bank']]


def test_template_preserves_specific_author_grant_expiry(setup, environment):
    _, change, _ = environment
    _, writer, _ = setup
    deadline = NOW + timedelta(seconds=15)
    change('grant', Grant('short-source', SUBJECT, 'human', 'personal', NOW,
                          frozenset({'source'}), expires_at=deadline))
    template = approval(setup, source_grant_id='short-source')
    preview = owner.run('bank create', template=template)
    assert preview['expires_at'] == int(deadline.timestamp())
    writer.clock = deadline
    with pytest.raises(StoreError):
        owner.run('bank create', template=template)
    with pytest.raises(StoreError):
        owner.run('bank create', confirm=True, receipt=preview['receipt'])
    assert not writer.calls


@pytest.mark.parametrize('phase', ['preview', 'writer_commit', 'policy_commit'])
def test_template_review_rejects_deadline_drift_during_screening(setup, monkeypatch, phase):
    store, writer, _ = setup
    template = approval(setup)
    before = store.snapshot()
    adapter_deadline = writer.deadline()
    armed = phase == 'preview'

    def screen(_definition):
        nonlocal adapter_deadline
        if not armed:
            return True
        # The shorter adapter deadline is still later than the receipt expiry.
        adapter_deadline = NOW + timedelta(seconds=450)
        return phase != 'preview'

    monkeypatch.setattr(writer, 'deadline', lambda: adapter_deadline)
    monkeypatch.setattr(writer, 'screen', screen)
    if phase == 'preview':
        with pytest.raises(StoreError):
            owner.run('bank create', template=template)
        assert not writer.calls
        return

    preview = owner.run('bank create', template=template)
    original_create = writer.create
    original_begin = store.receipts.begin

    def create(*args, **kwargs):
        nonlocal armed
        armed = phase == 'writer_commit'
        return original_create(*args, **kwargs)

    def begin(receipt, scope):
        nonlocal armed
        original_begin(receipt, scope)
        if phase == 'policy_commit' and scope.action == 'add-bank':
            armed = True

    monkeypatch.setattr(writer, 'create', create)
    monkeypatch.setattr(store.receipts, 'begin', begin)
    with pytest.raises(StoreError):
        owner.run('bank create', confirm=True, receipt=preview['receipt'])
    assert adapter_deadline == NOW + timedelta(seconds=450)
    assert store.snapshot() == before
    assert writer.calls == ([preview['bank']] if phase == 'policy_commit' else [])
    assert store.receipts.show(preview['receipt'], actor=MANAGER.subject)['status'] == 'unknown'


@pytest.mark.parametrize(('phase', 'drift'), [
    ('writer_commit', 'availability'),
    ('writer_commit', 'recovery'),
    ('writer_commit', 'collision'),
    ('policy_commit', 'availability'),
    ('policy_commit', 'recovery'),
])
def test_template_commit_rechecks_writer_state_after_screening(setup, monkeypatch, phase, drift):
    store, writer, _ = setup
    preview = owner.run('bank create', template=approval(setup))
    before = store.snapshot()
    original_create = writer.create
    original_begin = store.receipts.begin
    collision = {'bank':preview['bank'], 'instructions':'Independently created role'}
    armed = changed = False

    def create(*args, **kwargs):
        nonlocal armed
        armed = phase == 'writer_commit'
        return original_create(*args, **kwargs)

    def begin(receipt, scope):
        nonlocal armed
        original_begin(receipt, scope)
        if phase == 'policy_commit' and scope.action == 'add-bank':
            armed = True

    def screen(_definition):
        nonlocal changed
        if armed and not changed:
            changed = True
            if drift == 'availability':
                monkeypatch.setattr(writer, 'available', lambda: False)
            elif drift == 'recovery':
                monkeypatch.setattr(writer, 'recovered', lambda _action: False)
            else:
                writer.banks[preview['bank']] = collision
        return True

    monkeypatch.setattr(writer, 'create', create)
    monkeypatch.setattr(store.receipts, 'begin', begin)
    monkeypatch.setattr(writer, 'screen', screen)
    with pytest.raises(StoreError):
        owner.run('bank create', confirm=True, receipt=preview['receipt'])
    assert changed
    assert store.snapshot() == before
    assert writer.calls == ([preview['bank']] if phase == 'policy_commit' else [])
    if drift == 'collision':
        assert writer.banks[preview['bank']] == collision
    assert store.receipts.show(preview['receipt'], actor=MANAGER.subject)['status'] == 'unknown'


def test_existing_backend_bank_refuses_before_template_screening(setup, monkeypatch):
    store, writer, _ = setup
    preview = owner.run('bank create', template=approval(setup))
    existing = {'bank':preview['bank'], 'instructions':'Independently created role'}
    writer.banks[preview['bank']] = existing
    screened = []

    def screen(_definition):
        screened.append(True)
        return False

    monkeypatch.setattr(writer, 'screen', screen)
    with pytest.raises(StoreError):
        owner.run('bank create', confirm=True, receipt=preview['receipt'])
    assert not screened and not writer.calls
    assert writer.banks[preview['bank']] == existing
    assert store.receipts.show(preview['receipt'], actor=MANAGER.subject)['status'] == 'preview'
