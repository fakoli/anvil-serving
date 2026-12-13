"""Personal-bank proposal review through a trusted Connect session."""
from copy import deepcopy
import re

from .policy import Principal, _utc
from .proposals import ProposalError
from ..router.connect_keys import identity

_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z')
_HASH = re.compile(r'[0-9a-f]{64}\Z')
_PUBLICATION_STATES = {'held_for_writer', 'held_for_recovery', 'preview', 'unknown', 'applied', 'not_applied'}


class ReviewError(ValueError):
    """Personal review is unavailable or stale."""


class ReviewService:
    """Trusted native sessions only; grants and personal ownership are rechecked.

    `session_factory` supplies an opaque session that the proposal authority
    independently authenticates as the signed binding. `principal_check` must
    recheck the current native Connect identity; it must not trust client input.
    The subject projector binds the raw native owner and epoch to the governed
    subject. The authority generation covers all session, policy and object
    visibility changes; review_deadline is the earliest UTC expiry for any
    permission or session contributing to that bank's visible review set.
    """
    def __init__(self, proposals, principal_check, session_factory, subject_projection, *,
                 clock, on_approved=None, publication_status=None, settle_publication=None):
        self.proposals = proposals
        self.principal_check = principal_check
        self.session_factory = session_factory
        self.subject_projection = subject_projection
        self.clock = clock
        self.on_approved = on_approved
        self.publication_status = publication_status
        self.settle_publication = settle_publication

    def _context(self, assertion):
        generation = self.proposals.authority.generation()
        now = self.proposals.authority.now()
        binding = assertion.binding
        owner = identity(binding.subject, str(binding.policy_generation), binding.epoch)
        if (binding.role != 'member' or assertion.role != 'member'
                or type(assertion.session_exp) is not int or self.clock() >= assertion.session_exp
                or self.principal_check(*owner) is not True):
            raise ValueError
        session = self.session_factory(assertion)
        actor = self.proposals._actor(session, human=True)
        subject = self.subject_projection(owner[0], owner[2])
        if not isinstance(actor, Principal) or actor.subject != subject:
            raise ValueError
        snapshot = self.proposals.authority.snapshot()
        owned = [bank.bank_id for bank in snapshot.banks
                 if bank.owner_kind == 'human' and bank.owner_subject == subject]
        if len(owned) != 1:
            raise ValueError
        deadline = self.proposals.authority.review_deadline(session, owned[0])
        if self.principal_check(*owner) is not True:
            raise ValueError
        final_generation = self.proposals.authority.generation()
        end = self.proposals.authority.now()
        session_now = self.clock()
        if (type(generation) is not str or not _ID.fullmatch(generation)
                or not _utc(now) or not _utc(end) or not _utc(deadline)
                or end < now or end >= deadline or session_now >= assertion.session_exp
                or final_generation != generation):
            raise ValueError
        return owner, session, owned[0], snapshot.revision, generation, deadline

    def _check(self, assertion, context, record=None):
        current = self._context(assertion)
        if current != context:
            raise ValueError
        if record is not None and (record['source_bank'] != context[2] or record['target_bank'] != context[2]):
            raise ValueError

    def _check_local(self, assertion, context, record=None):
        """Check the coherent local fence without another Home network call.

        The trusted generation covers native-session revocation and all
        relevant policy, source and visibility changes. Authentication and
        fence callbacks here must be local; full native network checks still
        surround every list or history response.
        """
        owner, session, bank, revision, generation, deadline = context
        authority = self.proposals.authority
        started = authority.now()
        current_generation = authority.generation()
        actor = self.proposals._actor(session, human=True)
        current_revision = authority.snapshot().revision
        current_deadline = authority.review_deadline(session, bank)
        subject = self.subject_projection(owner[0], owner[2])
        final_generation = authority.generation()
        end = authority.now()
        session_now = self.clock()
        if (current_generation != generation or final_generation != generation
                or current_revision != revision or current_deadline != deadline
                or actor.subject != subject
                or not _utc(started) or not _utc(end) or end < started or end >= deadline
                or session_now >= assertion.session_exp
                or (record is not None and (record['source_bank'] != bank or record['target_bank'] != bank))):
            raise ValueError

    def _precommit(self, assertion, context, record):
        self._check(assertion, context, record)
        return True

    @staticmethod
    def _project(record):
        return {key: deepcopy(record[key]) for key in ('id', 'digest', 'action', 'source_id',
                'source_revision', 'source_digest', 'audience', 'proposed_text')}

    def dispatch(self, assertion, request):
        try:
            context = self._context(assertion)
            session = context[1]
            operation = request.get('operation') if type(request) is dict else None
            if operation == 'list' and set(request) == {'operation'}:
                ids = self.proposals.store.pending_for_bank(context[2])
                visible = []
                for proposal_id in ids:
                    self._check_local(assertion, context)
                    try:
                        record = self.proposals.review(session, proposal_id)
                    except ProposalError:
                        self._check_local(assertion, context)
                        continue
                    self._check_local(assertion, context, record)
                    visible.append(record)
                    if len(visible) == 50:
                        break
                result = [{'id': item['id'], 'digest': item['digest'], 'action': item['action']} for item in visible]
                for record in visible:
                    self._check_local(assertion, context, record)
                    if self.proposals.review(session, record['id']) != record:
                        raise ValueError
                    self._check_local(assertion, context, record)
                self._check(assertion, context)
                return {'proposals': result}
            if operation == 'history' and set(request) == {'operation'}:
                ids = self.proposals.store.decisions_for_bank(context[2])
                visible = []
                for proposal_id in ids:
                    self._check_local(assertion, context)
                    try:
                        record = self.proposals._get(proposal_id)
                        item = self.proposals.history(session, proposal_id)
                    except ProposalError:
                        self._check_local(assertion, context)
                        continue
                    self._check_local(assertion, context, record)
                    visible.append((record, item))
                    if len(visible) == 50:
                        break
                for record, item in visible:
                    self._check_local(assertion, context, record)
                    if self.proposals.history(session, record['id']) != item:
                        raise ValueError
                    self._check_local(assertion, context, record)
                if self.publication_status is not None:
                    for record, item in visible:
                        if item['action'] != 'publish' or item['status'] != 'approved':
                            continue
                        try:
                            status = self.publication_status(session, record,
                                lambda record=record: self._check(assertion, context, record))
                        except ReviewError:
                            self._check_local(assertion, context, record)
                            continue
                        if status not in _PUBLICATION_STATES:
                            raise ValueError
                        item['publication_status'] = status
                self._check(assertion, context)
                return {'decisions': [item for _, item in visible]}
            if operation == 'reconcile_publication' and set(request) == {'operation', 'proposal_id'}:
                proposal_id = request['proposal_id']
                if self.settle_publication is None or type(proposal_id) is not str or not _ID.fullmatch(proposal_id):
                    raise ValueError
                record = self.proposals._get(proposal_id)
                self._check(assertion, context, record)
                status = self.settle_publication(session, record, lambda: self._check(assertion, context, record))
                if status != 'applied':
                    raise ValueError
                self._check(assertion, context, record)
                return {'publication': {'id': proposal_id, 'status': status}}
            if operation == 'review' and set(request) == {'operation', 'proposal_id'}:
                if type(request['proposal_id']) is not str or not _ID.fullmatch(request['proposal_id']):
                    raise ValueError
                record = self.proposals.review(session, request['proposal_id'])
                self._check(assertion, context, record)
                result = self._project(record)
                result["evidence"] = self.proposals.evidence(session, request["proposal_id"])
                if self.proposals.review(session, request['proposal_id']) != record:
                    raise ValueError
                self._check(assertion, context, record)
                return {'proposal': result}
            if operation == 'decide' and set(request) == {'operation', 'proposal_id', 'decision', 'expected_digest', 'reviewed_text'}:
                proposal_id, digest = request['proposal_id'], request['expected_digest']
                if (type(proposal_id) is not str or not _ID.fullmatch(proposal_id)
                        or type(digest) is not str or not _HASH.fullmatch(digest)
                        or request['decision'] not in {'approve', 'reject'}):
                    raise ValueError
                record = self.proposals.review(session, proposal_id)
                self._check(assertion, context, record)
                if record['digest'] != digest:
                    raise ValueError
                decision = {'approve': 'approved', 'reject': 'rejected'}[request['decision']]
                text = request['reviewed_text']
                expires = min(int(self.proposals.receipts._now()) + 60, assertion.session_exp)
                plan = self.proposals.preview(session, proposal_id, decision=decision, reviewed_text=text, expires_at=expires)
                self._check(assertion, context, record)
                result = self.proposals.decide(session, proposal_id, decision=decision, reviewed_text=text,
                    receipt=plan['receipt'], expected_digest=digest,
                    precommit=lambda: self._precommit(assertion, context, record))
                self._check(assertion, context, record)
                if decision == "approved" and record["action"] == "publish" and self.on_approved is not None:
                    try:
                        self.on_approved(assertion, proposal_id, lambda: self._check(assertion, context, record))
                    except Exception:
                        # Approval has already committed. Publication has its
                        # own scoped receipt and may still require readback.
                        pass
                    self._check(assertion, context, record)
                return {'proposal': result}
            raise ValueError
        except Exception:
            raise ReviewError('personal review unavailable or stale') from None
