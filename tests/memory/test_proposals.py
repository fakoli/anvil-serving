"""Proposal decisions use the real protected stores and trusted fixture authority."""
from dataclasses import replace
from datetime import datetime, timezone
import os

import pytest

from anvil_serving.memory.policy import Bank, BotBinding, Grant, Policy, Principal
from anvil_serving.memory.proposal_store import ProposalStore
from anvil_serving.memory.proposals import ProposalError, ProposalService
from anvil_serving.memory.receipts import ReceiptStore

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
HUMAN = Principal("human:alice", "human", True)
BOT = Principal("bot:one", "bot", True, key_id="key", login="login", device_id="node",
                capability="capability", login_verified=True)


class Authority:
    def __init__(self):
        self.policy = Policy("1", (Bank("source", HUMAN.subject, "human"), Bank("destination", BOT.subject, "bot")),
            (Grant("source-own", HUMAN.subject, "human", "source", NOW, frozenset({"source", "publish", "retain"}), permanent=True),
             Grant("destination-publish", HUMAN.subject, "human", "destination", NOW, frozenset({"publish"}), permanent=True)),
            (BotBinding(BOT.subject, "key", "login", "node", "capability", "destination"),))
        self.source_revision = "revision-1"
        self.source_digest = "a" * 64
        self.binding_live = True
        self.audience_live = True
        self.capability_live = True

    def authenticate(self, session):
        return BOT if session == "bot" else HUMAN

    def interactive(self, session):
        return session == "human"

    def is_assistant(self, session):
        return session in {"assistant", "bot"}

    def author_binding(self, session):
        return "binding-" + session

    def author_valid(self, actor, binding):
        return self.binding_live and binding.startswith("binding-")

    def resolve(self, subject, kind):
        return BOT if (subject, kind) == (BOT.subject, BOT.kind) else HUMAN

    def snapshot(self):
        return self.policy

    def now(self):
        return NOW

    def source(self, actor, bank, identity):
        return {"revision": self.source_revision, "digest": self.source_digest}

    def can_read(self, actor, bank, identity):
        return True

    def grant_reference(self, actor, bank, operation):
        return "destination-publish" if bank == "destination" else None

    def may_review(self, actor, target, audience, action):
        return self.audience_live

    def available(self, action):
        return self.capability_live


@pytest.fixture
def service(tmp_path):
    if os.name != "posix":
        pytest.skip("protected receipt storage requires POSIX")
    directory = tmp_path / "receipts"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    receipts = ReceiptStore(directory, initialize=True, clock=lambda: 100)
    store = ProposalStore(receipts, initialize=True)
    authority = Authority()
    return ProposalService(store, receipts, authority), store, receipts, authority


def submit(service, *, session="assistant", action="publish", target="destination"):
    return service.submit(session, action=action, source_bank="source", source_id="document-1",
        source_revision="revision-1", source_digest="a" * 64, source_grant_id=None,
        target_bank=target, audience=["team"], proposed_text="draft lesson")


def approve(service, proposal_id, *, decision="approved", text="redacted lesson"):
    plan = service.preview("human", proposal_id, decision=decision, reviewed_text=text, expires_at=110)
    service.decide("human", proposal_id, decision=decision, reviewed_text=text,
                   receipt=plan["receipt"], expected_digest=plan["proposal_digest"])
    return plan


def test_assistant_proposal_requires_interactive_review_and_explicit_publish_grants(service):
    manager, store, _, _ = service
    proposal_id = submit(manager)["id"]
    with pytest.raises(ProposalError):
        manager.review("assistant", proposal_id)
    reviewed = manager.review("human", proposal_id)
    assert reviewed["proposed_text"] == "draft lesson"
    approve(manager, proposal_id)
    assert manager.use("human", proposal_id)["reviewed_text"] == "redacted lesson"
    assert store.get(proposal_id)["proposed_text"] == "draft lesson"
    with pytest.raises(ProposalError):
        approve(manager, proposal_id, text="changed after approval")


def test_submit_rechecks_authority_after_precommit_callback(service):
    manager, store, _, auth = service

    def revoke_publish_authority():
        auth.binding_live = False
        return True

    with pytest.raises(ProposalError):
        manager.submit('assistant', action='publish', source_bank='source', source_id='document-1',
                       source_revision='revision-1', source_digest='a' * 64, source_grant_id=None,
                       target_bank='destination', audience=['team'], proposed_text='draft lesson',
                       precommit=revoke_publish_authority)
    assert store.pending() == []


def test_borrowed_source_read_is_not_publish_authority(service):
    manager, _, _, auth = service
    proposal_id = submit(manager)["id"]
    source = auth.policy.grants[0]
    auth.policy = replace(auth.policy, grants=(replace(source, operations=frozenset({"source"})), auth.policy.grants[1]))
    with pytest.raises(ProposalError):
        manager.review("human", proposal_id)


def test_bot_with_only_borrowed_source_can_submit_without_destination_authority(service):
    manager, _, _, auth = service
    borrowed = Grant("bot-source", BOT.subject, "bot", "source", NOW,
                     frozenset({"source"}), permanent=True)
    auth.policy = replace(auth.policy, grants=(*auth.policy.grants, borrowed))
    proposal = manager.submit("bot", action="publish", source_bank="source", source_id="document-1",
        source_revision="revision-1", source_digest="a" * 64, source_grant_id="bot-source",
        target_bank="destination", audience=["team"], proposed_text="draft lesson")
    with pytest.raises(ProposalError):
        manager.review("bot", proposal["id"])
    with pytest.raises(ProposalError):
        manager.review("human", proposal["id"])
    auth.review_binding = lambda record, reviewer: record["id"] == proposal["id"] and reviewer == HUMAN
    approve(manager, proposal["id"])
    assert manager.use("human", proposal["id"])["reviewed_text"] == "redacted lesson"
    auth.policy = replace(auth.policy, grants=(*auth.policy.grants[:-1], replace(borrowed, revoked=True)))
    with pytest.raises(ProposalError):
        manager.use("human", proposal["id"])


def test_human_origin_cannot_self_approve_and_review_requires_explicit_target_grant(service):
    manager, _, _, auth = service
    own = submit(manager, session="human")["id"]
    with pytest.raises(ProposalError):
        manager.review("human", own)
    proposed = submit(manager)["id"]
    auth.policy = replace(auth.policy, grants=(auth.policy.grants[0], replace(auth.policy.grants[1], revoked=True)))
    with pytest.raises(ProposalError):
        manager.review("human", proposed)


@pytest.mark.parametrize("change", ["source", "author", "audience", "capability", "destination", "revision"])
def test_review_preview_goes_stale_when_authority_or_source_changes(service, change):
    manager, _, _, auth = service
    proposal_id = submit(manager)["id"]
    plan = manager.preview("human", proposal_id, decision="approved", reviewed_text="safe", expires_at=110)
    if change == "source":
        auth.source_revision = "revision-2"
    elif change == "author":
        auth.binding_live = False
    elif change == "audience":
        auth.audience_live = False
    elif change == "capability":
        auth.capability_live = False
    elif change == "destination":
        auth.policy = replace(auth.policy, grants=(auth.policy.grants[0], replace(auth.policy.grants[1], revoked=True)))
    else:
        auth.policy = replace(auth.policy, revision="2")
    with pytest.raises(ProposalError):
        manager.decide("human", proposal_id, decision="approved", reviewed_text="safe",
                       receipt=plan["receipt"], expected_digest=plan["proposal_digest"])


def test_rejected_revision_is_immutable_and_never_usable(service):
    manager, store, _, _ = service
    proposal_id = submit(manager)["id"]
    approve(manager, proposal_id, decision="rejected")
    assert store.get(proposal_id)["status"] == "rejected"
    with pytest.raises(ProposalError):
        manager.use("human", proposal_id)


def test_interrupted_decision_stays_unusable_until_receipt_reconciliation(service, monkeypatch):
    manager, store, receipts, _ = service
    proposal_id = submit(manager)["id"]
    plan = manager.preview("human", proposal_id, decision="approved", reviewed_text="safe", expires_at=110)
    monkeypatch.setattr(receipts, "reconcile", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("private")))
    with pytest.raises(ProposalError, match="reconciliation"):
        manager.decide("human", proposal_id, decision="approved", reviewed_text="safe",
                       receipt=plan["receipt"], expected_digest=plan["proposal_digest"])
    assert store.get(proposal_id)["status"] == "approved"
    with pytest.raises(ProposalError):
        manager.use("human", proposal_id)


def test_current_policy_and_author_binding_are_rechecked_at_use(service):
    manager, _, _, auth = service
    proposal_id = submit(manager)["id"]
    approve(manager, proposal_id)
    auth.policy = replace(auth.policy, revision="2")
    with pytest.raises(ProposalError):
        manager.use("human", proposal_id)
    auth.policy = replace(auth.policy, revision="1")
    auth.binding_live = False
    with pytest.raises(ProposalError):
        manager.use("human", proposal_id)


@pytest.mark.parametrize("boundary", ["review", "approve", "use"])
@pytest.mark.parametrize("grant_index", [0, 1])
def test_expiry_during_review_callbacks_blocks_delivery(service, boundary, grant_index):
    from datetime import timedelta

    manager, store, _, auth = service
    expiry = NOW + timedelta(seconds=1)
    grants = list(auth.policy.grants)
    grants[grant_index] = replace(grants[grant_index], permanent=False, expires_at=expiry)
    auth.policy = replace(auth.policy, grants=tuple(grants))
    proposal_id = submit(manager)["id"]
    if boundary == "use":
        approve(manager, proposal_id)
    if boundary == "approve":
        plan = manager.preview("human", proposal_id, decision="approved", reviewed_text="safe", expires_at=110)

    def may_review(*args):
        auth.now = lambda: expiry
        return True

    auth.may_review = may_review
    with pytest.raises(ProposalError):
        if boundary == "approve":
            manager.decide("human", proposal_id, decision="approved", reviewed_text="safe",
                           receipt=plan["receipt"], expected_digest=plan["proposal_digest"])
        else:
            getattr(manager, boundary)("human", proposal_id)
    assert store.get(proposal_id)["status"] == ("approved" if boundary == "use" else "pending")


def test_interactive_agent_does_not_count_as_a_person(service):
    manager, store, _, auth = service
    proposal_id = submit(manager)["id"]
    auth.interactive = lambda session: True
    with pytest.raises(ProposalError):
        manager.review("assistant", proposal_id)
    assert store.get(proposal_id)["status"] == "pending"


def test_decision_committed_before_authority_changes_is_not_retryable(service, monkeypatch):
    manager, store, receipts, auth = service
    proposal_id = submit(manager)["id"]
    reconcile = receipts.reconcile

    def revoke_after_commit(*args, **kwargs):
        reconcile(*args, **kwargs)
        auth.binding_live = False

    monkeypatch.setattr(receipts, "reconcile", revoke_after_commit)
    with pytest.raises(ProposalError, match="decision recorded but result unavailable"):
        approve(manager, proposal_id)
    assert store.get(proposal_id)["status"] == "approved"
    with pytest.raises(ProposalError):
        manager.use("human", proposal_id)


def test_unrepresentable_policy_revision_is_a_safe_refusal(service):
    manager, store, _, auth = service
    proposal_id = submit(manager)["id"]
    plan = manager.preview("human", proposal_id, decision="approved", reviewed_text="safe", expires_at=110)
    auth.policy = replace(auth.policy, revision="unsupported version")
    with pytest.raises(ProposalError, match="receipt scope"):
        manager.preview("human", proposal_id, decision="approved", reviewed_text="safe", expires_at=110)
    with pytest.raises(ProposalError, match="receipt scope"):
        manager.decide("human", proposal_id, decision="approved", reviewed_text="safe",
                       receipt=plan["receipt"], expected_digest=plan["proposal_digest"])
    assert store.get(proposal_id)["status"] == "pending"


@pytest.mark.parametrize("action", ["correction", "invalidate", "restore"])
def test_curation_does_not_require_a_publication_reference(service, action):
    manager, _, _, auth = service
    principal = replace(auth.policy.grants[0], operations=frozenset({"source", "retain", "invalidate", "restore"}))
    auth.policy = replace(auth.policy, grants=(principal,))
    def reference(actor, bank, operation):
        assert operation != "publish"
        return None
    auth.grant_reference = reference
    proposal_id = submit(manager, action=action, target="source")["id"]
    approve(manager, proposal_id)
    assert manager.use("human", proposal_id)["action"] == action


def test_full_size_json_escaped_proposal_and_review_are_stored_and_usable(service):
    manager, store, receipts, _ = service
    proposed = 'p' + '\x01' * 16383
    reviewed_text = 'r' + '\x02' * 16383
    proposal_id = manager.submit('assistant', action='publish', source_bank='source', source_id='document-1',
        source_revision='revision-1', source_digest='a'*64, source_grant_id=None,
        target_bank='destination', audience=['team'], proposed_text=proposed)['id']
    plan = manager.preview('human', proposal_id, decision='approved', reviewed_text=reviewed_text, expires_at=110)
    result = manager.decide('human', proposal_id, decision='approved', reviewed_text=reviewed_text,
                            receipt=plan['receipt'], expected_digest=plan['proposal_digest'])
    assert result['status'] == 'approved'
    assert store.get(proposal_id)['proposed_text'] == proposed
    assert manager.use('human', proposal_id)['reviewed_text'] == reviewed_text
    assert receipts.show(plan['receipt'], actor=HUMAN.subject)['status'] == 'applied'


def test_deterministic_record_failure_happens_before_receipt_consumed(service, monkeypatch):
    from anvil_serving.memory import proposals
    manager, store, receipts, _ = service
    proposal_id = submit(manager)['id']
    plan = manager.preview('human', proposal_id, decision='approved', reviewed_text='safe', expires_at=110)
    original = proposals._record
    def invalid_record(*_args):
        raise ValueError('private detail')
    monkeypatch.setattr(proposals, '_record', invalid_record)
    with pytest.raises(ProposalError):
        manager.decide('human', proposal_id, decision='approved', reviewed_text='safe',
                       receipt=plan['receipt'], expected_digest=plan['proposal_digest'])
    assert receipts.show(plan['receipt'], actor=HUMAN.subject)['status'] == 'preview'
    assert store.get(proposal_id)['status'] == 'pending'
    monkeypatch.setattr(proposals, '_record', original)
    assert manager.decide('human', proposal_id, decision='approved', reviewed_text='safe',
        receipt=plan['receipt'], expected_digest=plan['proposal_digest'])['status'] == 'approved'


def test_receipt_read_failure_before_store_write_is_reconciled_and_retryable(service, monkeypatch):
    manager, store, receipts, _ = service
    proposal_id = submit(manager)['id']
    plan = manager.preview('human', proposal_id, decision='approved', reviewed_text='safe', expires_at=110)
    original_show = receipts.show
    def unavailable(*_args, **_kwargs):
        raise OSError('private detail')
    monkeypatch.setattr(receipts, 'show', unavailable)
    with pytest.raises(ProposalError):
        manager.decide('human', proposal_id, decision='approved', reviewed_text='safe',
                       receipt=plan['receipt'], expected_digest=plan['proposal_digest'])
    assert original_show(plan['receipt'], actor=HUMAN.subject)['status'] == 'not_applied'
    assert store.get(proposal_id)['status'] == 'pending'
    monkeypatch.setattr(receipts, 'show', original_show)
    assert approve(manager, proposal_id, text='safe')


def test_uncertain_store_write_does_not_reconcile_as_not_applied(service, monkeypatch):
    manager, store, receipts, _ = service
    proposal_id = submit(manager)['id']
    plan = manager.preview('human', proposal_id, decision='approved', reviewed_text='safe', expires_at=110)
    original = store.replace
    def interrupted(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError('acknowledgment lost')
    monkeypatch.setattr(store, 'replace', interrupted)
    with pytest.raises(ProposalError):
        manager.decide('human', proposal_id, decision='approved', reviewed_text='safe',
                       receipt=plan['receipt'], expected_digest=plan['proposal_digest'])
    assert store.get(proposal_id)['status'] == 'approved'
    assert receipts.show(plan['receipt'], actor=HUMAN.subject)['status'] == 'unknown'
