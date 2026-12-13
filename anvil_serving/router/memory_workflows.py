"""Personal-memory workflows. Only the signed Home boundary accepts decisions."""
from datetime import datetime, timezone
from hashlib import sha256
import re
import unicodedata
from pathlib import Path
import time

from ..memory.explain import Explainer
from ..memory.identity import human_subject
from ..memory.policy import Principal as Actor, decide
from ..memory.proposal_store import ProposalStore
from ..memory.proposals import ProposalService
from ..memory.receipts import ReceiptStore
from ..memory.review import ReviewError, ReviewService
from ..memory_access import BANK
from ..observability.dashboard.access import ConnectAssertion
from .connect_keys import identity
from .keys import Principal
from .memory_assistant import AssistantEvidence
from .memory_governance import OwnerCheckBusy


def _screened(text):
    """Keep control sequences and obvious credential material out of Home."""
    if not text.strip() or any(unicodedata.category(ch) in {"Cc", "Cf"} and ch not in "\n\t\r" for ch in text):
        return False
    return not re.search(
        r"(?i)-----BEGIN [^-]*PRIVATE KEY|\bbearer\s+|\b(?:ask_|sk-|ghp_|github_pat_)"
        r"|\b(?:password|secret|api[_ -]?key|token)\s*[:=]", text)


class AssistantWorkflows:
    """Reopen already provisioned state. Never initialize empty state on loss."""

    def __init__(self, memory, directory):
        reader = memory._policy_reader
        path = Path(directory)
        try:
            for protected in (reader.directory, reader.witness_directory):
                if (path.is_relative_to(protected) or protected.is_relative_to(path)
                        or path.samefile(protected)):
                    raise ValueError("separate workflow directory required")
        except OSError:
            raise ValueError("workflow directory unavailable") from None
        self.memory = memory
        self.receipts = ReceiptStore(path)
        self.store = ProposalStore(self.receipts)
        self.keys = None

    def review_service(self, api_keys, principal_check):
        if self.keys is not None or not callable(principal_check):
            raise ValueError("invalid workflow authority")
        self.keys = api_keys
        self.principal_check = principal_check
        return self

    def dispatch(self, assertion, request):
        try:
            authority = _Authority(self, assertion)
            service = ReviewService(authority.service, self.principal_check, lambda value: value,
                                    human_subject, clock=time.time)
            return service.dispatch(assertion, request)
        except Exception:
            raise ReviewError("personal review unavailable") from None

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
            result = authority.service.submit(principal, action=arguments["action"],
                source_id=arguments["source_id"], source_revision=arguments["source_revision"],
                source_digest=arguments["source_digest"], source_bank=bank, source_grant_id=None,
                target_bank=bank, audience=[authority.actor.subject], proposed_text=arguments["proposed_text"])
        authority.authenticate(principal)
        if name not in authority.permitted_operations():
            raise PermissionError
        return result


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
        if self.assistant:
            self.owner = identity(*session.owner)
        elif isinstance(session, ConnectAssertion) and session.role == session.binding.role == "member":
            binding = session.binding
            self.owner = identity(binding.subject, str(binding.policy_generation), binding.epoch)
        else:
            raise PermissionError
        self.actor = Actor(human_subject(self.owner[0], self.owner[2]), "human", True)
        self.revision = self.memory._policy_reader.snapshot().revision
        banks = [bank.bank_id for bank in self.snapshot().banks
                 if bank.owner_kind == "human" and bank.owner_subject == self.actor.subject]
        if len(banks) != 1 or BANK.fullmatch(banks[0]) is None:
            raise PermissionError
        self.bank = banks[0]
        self.service = ProposalService(workflows.store, workflows.receipts, self)
        if self.assistant:
            self.binding = self.keys.workflow_binding(session)
            self._bind(self.binding)

    def _bind(self, binding):
        principal = self.keys.workflow_author(binding)
        if principal.owner != self.owner:
            raise PermissionError
        if binding not in self.bindings:
            self.bindings[binding] = principal
            self.readers[binding] = AssistantEvidence(self.memory, self.bank, principal=principal)
        elif self.bindings[binding] != principal:
            raise PermissionError
        self.current = binding

    @property
    def evidence(self):
        if self.current is None:
            raise PermissionError
        return self.readers[self.current]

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
            if self.keys.workflow_author(binding) != expected:
                raise PermissionError
        revision = self.snapshot().revision
        self.now()
        return revision

    def review_deadline(self, session, bank):
        if not self.interactive(session) or bank != self.bank:
            raise PermissionError
        now = self.now()
        deadline = datetime.fromtimestamp(session.session_exp, timezone.utc)
        for grant in self.snapshot().grants:
            if (grant.subject == self.actor.subject and grant.bank_id == bank and not grant.revoked
                    and not grant.permanent and grant.starts_at <= now < grant.expires_at):
                deadline = min(deadline, grant.expires_at)
        return deadline

    def authenticate(self, session):
        if session is not self.session:
            raise PermissionError
        if self.assistant:
            if session.memory_owner_recheck() is not True or self.keys.workflow_binding(session) != self.binding:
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
        if (subject, kind) != (self.actor.subject, self.actor.kind):
            raise PermissionError
        return self.actor

    def author_valid(self, author, binding):
        if author != self.actor or (self.assistant and binding != self.binding):
            return False
        self._bind(binding)
        return True

    def available(self, action):
        return ((action == "publish" and self._allowed("publish"))
                or (action == "correction" and self._allowed("retain")))

    def may_review(self, reviewer, bank, audience, action):
        return (reviewer == self.actor and bank == self.bank and audience == [self.actor.subject]
                and self.available(action))

    def grant_reference(self, actor, bank, operation):
        if actor != self.actor or bank != self.bank:
            raise PermissionError
        return None

    def can_read(self, actor, bank, *selection):
        operation = "detail" if len(selection) == 2 and selection[0] == "memory" else "source"
        return (self.current is not None and actor == self.actor and bank == self.bank and self._allowed(operation)
                and self.keys.workflow_author(self.current) == self.bindings[self.current])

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
        if actor != self.actor:
            raise PermissionError
        return self._read("document", bank, selection, self.evidence.source)
