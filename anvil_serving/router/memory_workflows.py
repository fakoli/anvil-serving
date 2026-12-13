"""Personal-memory workflows. Only the signed Home boundary accepts decisions."""
from dataclasses import asdict, replace
from datetime import datetime, timezone
from functools import cache
from hashlib import sha256
import re
import unicodedata
from pathlib import Path
import time

from ..memory import plans, refresh_review
from ..memory.explain import Explainer
from ..memory.identity import human_subject
from ..memory.policy import Principal as Actor, _utc, decide
from ..memory.proposal_store import ProposalStore
from ..memory.proposals import ProposalService
from ..memory.receipts import ReceiptStore
from ..memory.review import ReviewError, ReviewService
from ..memory_access import BANK
from ..observability.dashboard.access import ConnectAssertion
from .config import BotWorkflowBinding
from .connect_keys import identity
from .keys import Principal
from .memory_assistant import AssistantEvidence
from . import memory_governance
from .memory_governance import OwnerCheckBusy
from .tailscale import Requirement


def _screened(text):
    """Keep control sequences and obvious credential material out of Home."""
    if not text.strip() or any(unicodedata.category(ch) in {"Cc", "Cf"} and ch not in "\n\t\r" for ch in text):
        return False
    return not re.search(
        r"(?i)-----BEGIN [^-]*PRIVATE KEY|\bbearer\s+|\b(?:ask_|sk-|ghp_|github_pat_)"
        r"|\b(?:password|secret|api[_ -]?key|token)\s*[:=]", text)


class AssistantWorkflows:
    """Reopen already provisioned state. Never initialize empty state on loss."""

    def __init__(self, memory, directory, *, publication_writer=None, bot_bindings=()):
        reader = memory._policy_reader
        path = Path(directory)
        try:
            for protected in (reader.directory, reader.witness_directory):
                if (path.is_relative_to(protected) or protected.is_relative_to(path)
                        or path.samefile(protected)):
                    raise ValueError("separate workflow directory required")
        except OSError:
            raise ValueError("workflow directory unavailable") from None
        if (type(bot_bindings) is not tuple or len(bot_bindings) > 32
                or any(type(binding) is not BotWorkflowBinding for binding in bot_bindings)
                or len({binding.bot_subject for binding in bot_bindings}) != len(bot_bindings)):
            raise ValueError("invalid bot workflow bindings")
        self.memory = memory
        self.receipts = ReceiptStore(path)
        self.store = ProposalStore(self.receipts)
        self.keys = None
        self.publication_writer = publication_writer
        self.bot_bindings = tuple(bot_bindings)

    def review_service(self, api_keys, principal_check):
        if self.keys is not None or not callable(principal_check):
            raise ValueError("invalid workflow authority")
        self.keys = api_keys
        self.principal_check = principal_check
        return self

    def dispatch(self, assertion, request):
        try:
            authority = _Authority(self, assertion)
            # All rows compare against one writer sample after Home admission
            # and receipt/review reads complete.
            final_sample = cache(lambda: self._sample_publication_writer(authority))

            def project(session, record, guard, *, settle=False):
                link, current = self._publication_status(
                    authority, session, record, guard, final_sample, settle=settle)
                return link["status"], current

            service = ReviewService(authority.service, self.principal_check, lambda value: value,
                                    human_subject, clock=time.time,
                                    on_approved=lambda session, proposal_id, guard: self._publish(
                                        authority, session, proposal_id, guard),
                                    publication_status=project,
                                    settle_publication=lambda session, record, guard: project(
                                        session, record, guard, settle=True))
            return service.dispatch(assertion, request)
        except Exception:
            raise ReviewError("personal review unavailable") from None

    def _publish(self, authority, session, proposal_id, guard):
        guard()
        approved = authority.service.use(session, proposal_id)
        record = self.store.get(proposal_id)
        decision_receipt = record["receipt"]
        if approved["action"] != "publish":
            raise ValueError("publication unavailable")
        link = {"version": 1, "proposal_id": proposal_id, "decision_receipt": decision_receipt,
                "job_receipt": None, "status": "held_for_writer"}
        current_writer = self.publication_writer
        if current_writer is None:
            plans.save(self.receipts, decision_receipt, link)
            return

        def check_writer():
            guard()
            if self.publication_writer is not current_writer:
                raise ValueError

        writer = _PublicationAuthority(current_writer, authority, check_writer)
        expiry = min(int(self.receipts._now()) + 60, session.session_exp)
        preview = refresh_review.prepare(proposal_id, session, authority.service, writer,
                                         self.receipts, expires_at=expiry)
        if preview["status"] == "held_for_recovery":
            link["status"] = "held_for_recovery"
            plans.save(self.receipts, decision_receipt, link)
            return
        link.update(status="job", job_receipt=preview["receipt"])
        plans.save(self.receipts, decision_receipt, link)
        check_writer()
        refresh_review.publish(preview["receipt"], session, authority.service, writer, self.receipts,
                               native_admission=check_writer)

    def publication_status(self, assertion, proposal_id):
        """Protected status for the currently authorized interactive reviewer."""
        try:
            authority = _Authority(self, assertion)
            service = ReviewService(authority.service, self.principal_check, lambda value: value,
                                    human_subject, clock=time.time)
            context = service._context(assertion)
            record = self.store.get(proposal_id)
            link, current = self._publication_status(authority, assertion, record,
                lambda: service._check(assertion, context, record),
                lambda: self._sample_publication_writer(authority))
            if not current():
                raise ValueError
            return link
        except Exception:
            raise ReviewError("publication status unavailable") from None

    def _sample_publication_writer(self, authority):
        writer = self.publication_writer
        failed = False
        generation = now = receipt_now = None
        if writer is not None:
            try:
                generation = writer.generation()
                now = writer.now()
            except Exception:
                failed = True
        # Writer callbacks can block. Home is checked after those callbacks;
        # the remaining checks are local and end with fresh clock samples.
        # This is a bounded final observation, not a lock on Home state.
        if self.principal_check(*authority.owner) is not True:
            raise PermissionError
        authority.generation()
        key_deadlines = [principal.caller_snapshot.grant.expires_at
                         for principal in authority.bindings.values()
                         if principal.caller_snapshot.grant.expires_at is not None]
        receipt_now = self.receipts._now()
        native_now = authority.now()
        session_now = time.time()
        if (not _utc(native_now) or session_now >= authority.session.session_exp
                or (key_deadlines and native_now.timestamp() >= min(key_deadlines))):
            raise PermissionError
        return writer, generation, now, receipt_now, native_now, failed

    def _publication_status(self, authority, session, record, guard, sample, *, settle=False):
        try:
            guard()
            proposal_id = record["id"]
            approved = authority.service.use(session, proposal_id)
            if approved["action"] != "publish":
                raise ValueError
            link = plans.load(self.receipts, record["receipt"])
            if (set(link) != {"version", "proposal_id", "decision_receipt", "job_receipt", "status"}
                    or link["version"] != 1 or link["proposal_id"] != proposal_id
                    or link["decision_receipt"] != record["receipt"]):
                raise ValueError
            current_writer = self.publication_writer
            fence = None

            def observe(generation, deadline, receipt_expiry=None):
                nonlocal fence
                fence = generation, deadline, receipt_expiry

            def check_writer():
                guard()
                if current_writer is not self.publication_writer:
                    raise ValueError

            if link["status"] == "job":
                if link["job_receipt"] is None:
                    raise ValueError
                if current_writer is None:
                    if settle:
                        raise ValueError
                    link["status"] = "held_for_writer"
                else:
                    writer = _PublicationAuthority(current_writer, authority, check_writer)
                    if settle:
                        outcome = refresh_review.reconcile(link["job_receipt"], session, authority.service, writer,
                            self.receipts, native_admission=check_writer, expected_proposal_id=proposal_id, observe=observe)
                        link["status"] = outcome["status"]
                    else:
                        link["status"] = refresh_review.status(link["job_receipt"], proposal_id, session,
                                                               authority.service, writer, self.receipts, observe=observe)
            elif settle or link["job_receipt"] is not None or link["status"] not in {"held_for_writer", "held_for_recovery"}:
                raise ValueError
            elif current_writer is None:
                link["status"] = "held_for_writer"
            else:
                writer = _PublicationAuthority(current_writer, authority, check_writer)
                ready = refresh_review.recovery_ready(proposal_id, session, authority.service, writer, observe=observe)
                if link["status"] == "held_for_writer" or ready:
                    # A historical hold produced no job and cannot be settled.
                    link["status"] = "not_applied"
            check_writer()
            review_deadline = authority.review_deadline(session, authority.bank)

            def current():
                writer, generation, now, receipt_now, native_now, failed = sample()
                if native_now >= review_deadline:
                    raise PermissionError
                if failed or writer is not current_writer or writer is not self.publication_writer:
                    return False
                if writer is None:
                    return True
                if fence is None:
                    return False
                expected_generation, deadline, receipt_expiry = fence
                return (generation == expected_generation and _utc(now) and now < deadline and native_now < deadline
                        and (receipt_expiry is None or (receipt_now < receipt_expiry
                                                         and native_now.timestamp() < receipt_expiry)))

            return link, current
        except Exception:
            raise ReviewError("publication status unavailable") from None

    def operations(self, principal, *, discovery=True):
        try:
            authority = _Authority(self, principal)
            if discovery:
                return authority.operations()
            # MCP already checked the owner for this boundary. Recheck local
            # rights here. Only invoke needs to probe the backend for a call.
            return authority.permitted_operations()
        except OwnerCheckBusy:
            raise
        except Exception:
            return ()

    def check_projection(self, principal, name, projected, policy, *, action=None):
        authority = _Authority(self, principal)
        authority.authenticate(principal)
        if name == "memory_explain":
            required = {"detail"}
            if projected.get("source") is not None:
                required.add("source")
        elif name == "memory_propose":
            operation = {"publish": "publish", "correction": "retain"}.get(action)
            if operation is None:
                raise PermissionError
            required = {"source", operation}
        else:
            raise PermissionError
        if not required <= authority.current_rights(policy):
            raise PermissionError

    def invoke(self, principal, name, arguments):
        authority = _Authority(self, principal)
        if name not in authority.operations():
            raise PermissionError
        bank = authority.bank
        if name == "memory_explain":
            result = Explainer(principal=authority.actor, bank=bank, grant_id=None,
                policy_snapshot=authority.snapshot, clock=authority.now,
                deployment=authority.evidence.deployment, adapter=authority).explain(arguments["memory_id"])
        else:
            target = bank
            audience = [authority.actor.subject]
            if authority.actor.kind == "bot":
                relation = authority.bot_relation()
                target = relation.target_bank if arguments["action"] == "publish" else bank
                audience = [relation.reviewer_subject]
            result = authority.service.submit(principal, action=arguments["action"],
                source_id=arguments["source_id"], source_revision=arguments["source_revision"],
                source_digest=arguments["source_digest"], source_bank=bank, source_grant_id=None,
                target_bank=target, audience=audience, proposed_text=arguments["proposed_text"])
        authority.authenticate(principal)
        if name not in authority.permitted_operations():
            raise PermissionError
        return result


class _PublicationAuthority:
    """Guard each trusted writer operation with current native admission.

    The writer independently authenticates the session and must provide
    interactive() and is_assistant() in addition to the native checks.
    """

    def __init__(self, writer, authority, guard):
        self.writer, self.authority, self.guard = writer, authority, guard

    def deadline(self, session, approved):
        self.guard()
        deadline = min(self.writer.deadline(session, approved),
                       self.authority.review_deadline(session, approved["target_bank"]))
        self.guard()
        return deadline

    def retain(self, session, target_bank, destination_id, text, proposal_id, generation, deadline, *, guard):
        self.guard()

        def native_guard():
            self.guard()
            if guard() is not True:
                return False
            # Source reads in guard can block while the reviewer is suspended.
            self.guard()
            self.authority.generation()
            if self.authority.now() >= deadline:
                raise PermissionError
            return True

        self.writer.retain(session, target_bank, destination_id, text, proposal_id, generation, deadline,
                           guard=native_guard)

    def destination(self, *args):
        self.guard()
        result = self.writer.destination(*args)
        self.guard()
        return result

    def readback(self, *args):
        self.guard()
        result = self.writer.readback(*args)
        self.guard()
        return result

    def __getattr__(self, name):
        return getattr(self.writer, name)


class _Authority:
    """One request, one native account incarnation, one personal bank.

    No bank or audience comes from the assistant. On review the saved device
    binding has to resolve to the same native account and policy generation as
    the independently authenticated browser session.
    """

    def __init__(self, workflows, session):
        self.workflows = workflows
        self.session = session
        self.memory = workflows.memory
        self.keys = workflows.keys
        # Browser review has no bearer key. ProposalService._check first
        # calls author_valid to bind the recorded assistant for each item.
        self.current = None
        self.bindings = {}
        self.readers = {}
        self.started = time.monotonic()
        self.assistant = isinstance(session, Principal)
        self.revision = self.memory._policy_reader.snapshot().revision
        if self.assistant and session.category == "bot":
            self.owner = None
            self.actor = memory_governance.actor(self.snapshot(), session)
        else:
            if self.assistant and session.category == "human":
                self.owner = identity(*session.owner)
            elif isinstance(session, ConnectAssertion) and session.role == session.binding.role == "member":
                binding = session.binding
                self.owner = identity(binding.subject, str(binding.policy_generation), binding.epoch)
            else:
                raise PermissionError
            self.actor = Actor(human_subject(self.owner[0], self.owner[2]), "human", True)
        banks = [bank.bank_id for bank in self.snapshot().banks
                 if bank.owner_kind == self.actor.kind and bank.owner_subject == self.actor.subject]
        if len(banks) != 1 or BANK.fullmatch(banks[0]) is None:
            raise PermissionError
        self.bank = banks[0]
        self.service = ProposalService(workflows.store, workflows.receipts, self)
        if self.assistant:
            if self.actor.kind == "bot":
                relation = self.bot_relation()
                self.binding = self.keys.workflow_bot_binding(session, self._bot_context(relation))
            else:
                self.binding = self.keys.workflow_binding(session)
            self._bind(self.binding)

    def _bot_context(self, relation):
        matches = [item for item in self.snapshot().bot_bindings if item.subject == relation.bot_subject
                   and item.home_bank == relation.source_bank]
        if len(matches) != 1:
            raise PermissionError
        return {"enrollment": asdict(matches[0]), "workflow": asdict(relation)}

    def _reference(self, actor, bank, operation):
        owned = any(item.bank_id == bank and (item.owner_subject, item.owner_kind) == (actor.subject, actor.kind)
                    for item in self.snapshot().banks)
        if owned:
            return None
        candidates = [grant.grant_id for grant in self.snapshot().grants
                      if grant.subject == actor.subject and grant.subject_kind == actor.kind and grant.bank_id == bank
                      and decide(self.snapshot(), actor, bank, operation, now=self.now(), grant_id=grant.grant_id)["allowed"]]
        if len(candidates) != 1:
            raise PermissionError
        return candidates[0]

    def _relation_valid(self, relation):
        snapshot = self.snapshot()
        enrolled = [item for item in snapshot.bot_bindings if item.subject == relation.bot_subject
                    and item.home_bank == relation.source_bank]
        targets = [bank for bank in snapshot.banks if bank.bank_id == relation.target_bank
                   and bank.owner_kind == "human" and bank.owner_subject == relation.reviewer_subject]
        if len(enrolled) != 1 or len(targets) != 1:
            return False
        reviewer = Actor(relation.reviewer_subject, "human", True)
        try:
            for operation in ("source", "publish"):
                ref = self._reference(reviewer, relation.source_bank, operation)
                if not decide(snapshot, reviewer, relation.source_bank, operation, now=self.now(), grant_id=ref)["allowed"]:
                    return False
            for operation in ("publish", "retain", "detail"):
                if not decide(snapshot, reviewer, relation.target_bank, operation, now=self.now())["allowed"]:
                    return False
        except Exception:
            return False
        return True

    def bot_relation(self):
        relations = [item for item in self.workflows.bot_bindings
                     if item.bot_subject == self.actor.subject and item.source_bank == self.bank]
        if len(relations) != 1 or not self._relation_valid(relations[0]):
            raise PermissionError
        return relations[0]

    def review_bindings(self, session, reviewer_home):
        if not self.interactive(session) or self.actor.kind != "human" or reviewer_home != self.bank:
            raise PermissionError
        relations = tuple(item for item in self.workflows.bot_bindings
                          if item.reviewer_subject == self.actor.subject and item.target_bank == self.bank
                          and self._relation_valid(item))
        if len(relations) > 32:
            raise PermissionError
        return relations

    def review_binding(self, record, reviewer):
        if reviewer != self.actor or reviewer.kind != "human":
            return False
        relations = self.review_bindings(self.session, self.bank)
        return any(item.bot_subject == record.get("author") and item.source_bank == record.get("source_bank")
                   and record.get("audience") == [reviewer.subject]
                   and ((record.get("action") == "publish" and record.get("target_bank") == item.target_bank)
                        or (record.get("action") == "correction" and record.get("target_bank") == item.source_bank))
                   for item in relations)

    def _bind(self, binding):
        if binding.startswith("key_ts_"):
            matches = []
            for relation in self.workflows.bot_bindings:
                try:
                    context = self._bot_context(relation)
                    principal = self.keys.workflow_bot_author(binding, context)
                    enrolled = context["enrollment"]
                    if principal.key_id != enrolled["key_id"] or not self._relation_valid(relation):
                        continue
                    principal = replace(principal, verified_tailscale=Requirement(enrolled["login"],
                        enrolled["capability"], "bot"), verified_device_id=enrolled["device_id"])
                    actor = memory_governance.actor(self.snapshot(), principal)
                    if actor.subject == relation.bot_subject:
                        matches.append((principal, relation.source_bank))
                except Exception:
                    continue
            if len(matches) != 1:
                raise PermissionError
            principal, bank = matches[0]
        else:
            principal = self.keys.workflow_author(binding)
            if principal.owner != self.owner:
                raise PermissionError
            bank = self.bank
        if binding not in self.bindings:
            self.bindings[binding] = principal
            self.readers[binding] = AssistantEvidence(self.memory, bank, principal=principal)
        elif self.bindings[binding] != principal:
            raise PermissionError
        self.current = binding

    @property
    def evidence(self):
        if self.current is None:
            raise PermissionError
        return self.readers[self.current]

    def _current_binding(self, binding):
        if not binding.startswith("key_ts_"):
            return self.keys.workflow_author(binding)
        candidates = []
        for relation in self.workflows.bot_bindings:
            try:
                context = self._bot_context(relation)
                if self._relation_valid(relation):
                    principal = self.keys.workflow_bot_author(binding, context)
                    node = context["enrollment"]
                    if principal.key_id == node["key_id"]:
                        candidates.append(principal)
            except Exception:
                continue
        if len(candidates) != 1:
            raise PermissionError
        return candidates[0]

    def now(self):
        if time.monotonic() - self.started > 10:
            raise PermissionError
        now = self.memory._clock()
        self._check_key_expiry(now)
        return now

    def snapshot(self):
        policy = self.memory._policy_reader.snapshot()
        if policy.revision != self.revision:
            raise PermissionError
        return policy

    def generation(self):
        # Device revocation need not change the policy revision. Refuse
        # disclosure if any contributing key changed while assembling a list.
        for binding, expected in self.bindings.items():
            if self._current_binding(binding) != expected:
                raise PermissionError
        revision = self.snapshot().revision
        self.now()
        return revision

    def review_deadline(self, session, bank):
        deadline = self.review_context_deadline(session, bank)
        for principal in self.bindings.values():
            expiry = principal.caller_snapshot.grant.expires_at
            if expiry is not None:
                deadline = min(deadline, datetime.fromtimestamp(expiry, timezone.utc))
        return deadline

    def review_context_deadline(self, session, bank):
        """Stable session and policy deadline before discovering proposal authors."""
        if not self.interactive(session) or bank != self.bank:
            raise PermissionError
        now = self.now()
        deadline = datetime.fromtimestamp(session.session_exp, timezone.utc)
        relations = self.review_bindings(session, bank)
        relevant = {bank} | {item.source_bank for item in relations}
        bot_sources = {(item.bot_subject, item.source_bank) for item in relations}
        for grant in self.snapshot().grants:
            if (((grant.subject == self.actor.subject and grant.subject_kind == 'human' and grant.bank_id in relevant)
                 or (grant.subject_kind == 'bot' and (grant.subject, grant.bank_id) in bot_sources)) and not grant.revoked
                    and not grant.permanent and grant.starts_at <= now < grant.expires_at):
                deadline = min(deadline, grant.expires_at)
        return deadline

    def authenticate(self, session):
        if session is not self.session:
            raise PermissionError
        if self.assistant:
            if self.actor.kind == "bot":
                if (memory_governance.actor(self.snapshot(), session) != self.actor
                        or self.keys.workflow_bot_binding(session, self._bot_context(self.bot_relation())) != self.binding):
                    raise PermissionError
            elif session.memory_owner_recheck() is not True or self.keys.workflow_binding(session) != self.binding:
                raise PermissionError
        elif time.time() >= session.session_exp:
            raise PermissionError
        return self.actor

    def is_assistant(self, session):
        return session is self.session and self.assistant

    def interactive(self, session):
        return session is self.session and not self.assistant

    def _allowed(self, operation):
        return decide(self.snapshot(), self.actor, self.bank, operation, now=self.now())["allowed"]

    def _check_key_expiry(self, now):
        for principal in self.bindings.values():
            expiry = principal.caller_snapshot.grant.expires_at
            if expiry is not None and now.timestamp() >= expiry:
                raise PermissionError

    def current_rights(self, policy):
        # Finish all I/O before sampling the same instant for each decision.
        # A temporary grant can expire without a policy revision change.
        if self.generation() != policy.revision or self.snapshot() != policy:
            raise PermissionError
        now = self.now()
        return {operation for operation in ("source", "detail", "publish", "retain")
                if decide(policy, self.actor, self.bank, operation, now=now)["allowed"]}

    @staticmethod
    def _catalog(rights):
        names = []
        if "detail" in rights:
            names.append("memory_explain")
        if "source" in rights and rights.intersection({"retain", "publish"}):
            names.append("memory_propose")
        return tuple(names)

    def permitted_operations(self):
        return self._catalog(self.current_rights(self.snapshot())) if self.assistant else ()

    def operations(self):
        if not self.assistant:
            return ()
        self.authenticate(self.session)
        policy = self.snapshot()
        initial = self.current_rights(policy)
        if not self._catalog(initial):
            return ()
        self.evidence.deployment()
        self.authenticate(self.session)
        return self._catalog(initial & self.current_rights(policy))

    def author_binding(self, session):
        if not self.is_assistant(session):
            raise PermissionError
        return self.binding

    def resolve(self, subject, kind):
        if (subject, kind) == (self.actor.subject, self.actor.kind):
            return self.actor
        relations = [item for item in self.workflows.bot_bindings if item.bot_subject == subject
                     and item.reviewer_subject == self.actor.subject and item.target_bank == self.bank]
        if kind != "bot" or len(relations) != 1 or not self._relation_valid(relations[0]):
            raise PermissionError
        node = self._bot_context(relations[0])["enrollment"]
        return Actor(subject, "bot", True, node["key_id"], node["login"], node["device_id"], node["capability"], True)

    def author_valid(self, author, binding):
        if self.assistant and (author != self.actor or binding != self.binding):
            return False
        self._bind(binding)
        principal = self.bindings[binding]
        return (memory_governance.actor(self.snapshot(), principal) == author if principal.is_bot
                else author == self.actor)

    def available(self, action):
        operation = {"publish": "publish", "correction": "retain"}.get(action)
        if operation is None:
            return False
        if self.current is not None and self.bindings[self.current].is_bot:
            author = memory_governance.actor(self.snapshot(), self.bindings[self.current])
            return decide(self.snapshot(), author, self.readers[self.current]._bank, operation, now=self.now())["allowed"]
        return self._allowed(operation)

    def may_review(self, reviewer, bank, audience, action):
        if reviewer != self.actor or audience != [self.actor.subject]:
            return False
        if bank == self.bank:
            return self.available(action)
        return any(item.source_bank == bank for item in self.review_bindings(self.session, self.bank))

    def grant_reference(self, actor, bank, operation):
        if actor != self.actor:
            raise PermissionError
        return self._reference(actor, bank, operation)

    def can_read(self, actor, bank, *selection):
        operation = "detail" if len(selection) == 2 and selection[0] == "memory" else "source"
        if self.current is None or self._current_binding(self.current) != self.bindings[self.current]:
            return False
        principal = self.bindings[self.current]
        author = memory_governance.actor(self.snapshot(), principal) if principal.is_bot else self.actor
        if actor not in (self.actor, author) or bank != self.readers[self.current]._bank:
            return False
        try:
            reference = self._reference(actor, bank, operation)
            return decide(self.snapshot(), actor, bank, operation, now=self.now(), grant_id=reference)["allowed"]
        except PermissionError:
            return False

    def _read(self, kind, bank, selection, read):
        if not self.can_read(self.actor, bank, kind, selection):
            raise PermissionError
        result = read(bank, selection)
        if not self.can_read(self.actor, bank, kind, selection):
            raise PermissionError
        return result

    def read_memory(self, bank, selection):
        return self._read("memory", bank, selection, self.evidence.read_memory)

    def read_source(self, bank, selection):
        return self._read("document", bank, selection, self.evidence.read_source)

    def review_evidence(self, actor, bank, selection, revision):
        if not self.interactive(self.session) or actor != self.actor:
            raise PermissionError
        source = self.read_source(bank, selection)
        if source["revision"] != revision:
            raise PermissionError
        text = source["passage"]
        if not _screened(text):
            return None
        complete = sha256(text.encode()).hexdigest() == source["digest"]
        return {"revision": revision, "digest": source["digest"], "before": text,
                "complete": complete, "uncertainty": None if complete else "Current document excerpt only."}

    def screen_evidence(self, actor, bank, selection, value):
        return (self.interactive(self.session) and self.can_read(actor, bank, selection)
                and _screened(value["before"]))

    def source(self, actor, bank, selection):
        return self._read("document", bank, selection, self.evidence.source)
