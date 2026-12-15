"""Stage, review and authorize exact revisions without changing memory content.

All authority and source callbacks are trusted server-side adapters. Session
values are opaque credentials, never principal claims supplied by the client.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
from datetime import datetime
import hashlib
import json
import re
import secrets

from .policy import Principal, _utc, decide
from .proposal_store import ProposalPreWriteError, _record, record_digest
from .receipts import ReceiptError, Scope

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_OPERATIONS = {"correction": "retain", "invalidate": "invalidate", "restore": "restore", "publish": "publish"}


class ProposalError(ValueError):
    """Safe refusal without source contents or inaccessible identifiers."""


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()


def _seal(record):
    return {**record, "digest": record_digest(record)}


def _identifier(value):
    return type(value) is str and _ID.fullmatch(value) is not None


def _text(value):
    return type(value) is str and bool(value.strip()) and len(value.encode("utf-8")) <= 16384


class ProposalService:
    """Protected proposal lifecycle; never dispatches a source or destination write."""

    def __init__(self, store, receipts, authority):
        self.store, self.receipts, self.authority = store, receipts, authority

    def _actor(self, session, *, human=False):
        try:
            actor = self.authority.authenticate(session)
            if (not isinstance(actor, Principal) or actor.authenticated is not True
                    or not _identifier(actor.subject) or (human and
                        (actor.kind != "human" or self.authority.interactive(session) is not True
                         or self.authority.is_assistant(session) is not False))):
                raise ValueError
            return actor
        except Exception:
            raise ProposalError("proposal unavailable") from None

    def _get(self, proposal_id):
        try:
            if not _identifier(proposal_id):
                raise ValueError
            record = self.store.get(proposal_id)
            if (type(record) is not dict or record.get("id") != proposal_id
                    or record.get("digest") != _seal(record)["digest"]):
                raise ValueError
            return record
        except Exception:
            raise ProposalError("proposal unavailable") from None

    def _check(self, record, session, reviewer=None):
        """Re-read source, original author, effective rights and capability."""
        try:
            author = self.authority.resolve(record["author"], record["author_kind"])
            if (not isinstance(author, Principal) or author.authenticated is not True
                    or (author.subject, author.kind) != (record["author"], record["author_kind"])
                    or self.authority.author_valid(author, record["author_binding"]) is not True):
                raise ValueError
            snapshot, now = self.authority.snapshot(), self.authority.now()
            author_decision = decide(snapshot, author, record["source_bank"], "source", now=now,
                                     grant_id=record["source_grant_id"])
            if not author_decision["allowed"] or self.authority.available(record["action"]) is not True:
                raise ValueError
            if self.authority.can_read(author, record["source_bank"], record["source_id"]) is not True:
                raise ValueError
            # The trusted reader projects only the revision and content digest.
            source = self.authority.source(author, record["source_bank"], record["source_id"])
            if source != {"revision": record["source_revision"], "digest": record["source_digest"]}:
                raise ValueError
            decisions = [author_decision]
            if reviewer is not None:
                if (reviewer.kind != "human" or
                        (reviewer.subject == author.subject and not record["author_assistant"])):
                    raise ValueError
                binding_check = getattr(self.authority, 'review_binding', None)
                if author.kind == 'bot' and (not callable(binding_check)
                        or binding_check(deepcopy(record), reviewer) is not True):
                    raise ValueError
                reference = self.authority.grant_reference(reviewer, record["source_bank"], "source")
                source_right = decide(snapshot, reviewer, record["source_bank"], "source", now=now, grant_id=reference)
                target_operation = _OPERATIONS[record["action"]]
                target_ref = self.authority.grant_reference(reviewer, record["target_bank"], target_operation)
                target_right = decide(snapshot, reviewer, record["target_bank"], target_operation, now=now,
                                      grant_id=target_ref)
                decisions.extend((source_right, target_right))
                if record["action"] == "publish":
                    publish_ref = self.authority.grant_reference(reviewer, record["source_bank"], "publish")
                    decisions.append(decide(snapshot, reviewer, record["source_bank"], "publish", now=now,
                                            grant_id=publish_ref))
                if (not all(item["allowed"] for item in decisions)
                        or self.authority.can_read(reviewer, record["source_bank"], record["source_id"]) is not True
                        or self.authority.may_review(reviewer, record["target_bank"], record["audience"], record["action"]) is not True):
                    raise ValueError
            if self._actor(session, human=reviewer is not None) != (reviewer or author):
                raise ValueError
            if self.authority.snapshot().revision != snapshot.revision:
                raise ValueError
            # Reading a source or verifying a session may cross a grant deadline
            # without changing the policy revision. Check time after all callbacks.
            end = self.authority.now()
            if (not _utc(end) or end < now or any(item["valid_until"] is not None
                    and end >= datetime.fromisoformat(item["valid_until"]) for item in decisions)):
                raise ValueError
            if self.authority.available(record["action"]) is not True:
                raise ValueError
            final = self.authority.now()
            if not _utc(final) or final < end or any(item["valid_until"] is not None
                    and final >= datetime.fromisoformat(item["valid_until"]) for item in decisions):
                raise ValueError
            return snapshot.revision
        except Exception:
            raise ProposalError("proposal unavailable or stale") from None

    def submit(self, session, *, action, source_bank, source_id, source_revision, source_digest,
               source_grant_id, target_bank, audience, proposed_text, precommit=None):
        author = self._actor(session)
        try:
            author_binding = self.authority.author_binding(session)
            author_assistant = self.authority.is_assistant(session)
            if (action not in _OPERATIONS or not all(_identifier(value) for value in
                    (source_bank, source_id, source_revision, target_bank))
                    or type(source_digest) is not str or not _HASH.fullmatch(source_digest)
                    or (source_grant_id is not None and not _identifier(source_grant_id))
                    or type(audience) is not list or not 1 <= len(audience) <= 32
                    or any(not _identifier(item) for item in audience) or len(set(audience)) != len(audience)
                    or not _text(proposed_text) or not _identifier(author_binding)
                    or type(author_assistant) is not bool or precommit is not None and not callable(precommit)):
                raise ValueError
            if action != "publish" and source_bank != target_bank:
                raise ValueError
            record = _seal({"id": secrets.token_hex(16), "status": "pending", "author": author.subject,
                "author_kind": author.kind, "author_binding": author_binding, "author_assistant": author_assistant,
                "action": action, "source_bank": source_bank, "source_id": source_id,
                "source_revision": source_revision, "source_digest": source_digest, "source_grant_id": source_grant_id,
                "target_bank": target_bank, "audience": sorted(audience), "proposed_text": proposed_text})
            revision = self._check(record, session)
            def authorize_locked():
                if self._check(record, session) != revision:
                    return False
                if precommit is None:
                    return True
                return precommit() is True and self._check(record, session) == revision
            self.store.create(record["id"], record, precommit=authorize_locked)
            return {"id": record["id"], "status": "pending"}
        except ProposalError:
            raise
        except Exception:
            raise ProposalError("proposal could not be staged") from None

    def review(self, session, proposal_id):
        reviewer, record = self._actor(session, human=True), self._get(proposal_id)
        if record["status"] != "pending":
            raise ProposalError("proposal unavailable")
        self._check(record, session, reviewer)
        return record.copy()

    def evidence(self, session, proposal_id):
        """Read only screened evidence tied to the current authorized revision.

        The adapter must screen the returned excerpt independently. Unavailable
        evidence is explicitly incomplete; raw source reads are never projected.
        """
        reviewer, record = self._actor(session, human=True), self._get(proposal_id)
        try:
            if record["status"] != "pending":
                raise ValueError
            revision = self._check(record, session, reviewer)
            reader = getattr(self.authority, "review_evidence", None)
            if reader is None:
                value = None
            else:
                value = deepcopy(reader(reviewer, record["source_bank"], record["source_id"], record["source_revision"]))
            if value is None:
                result = {"before": "", "uncertainty": "", "complete": False}
            else:
                screened = deepcopy(value)
                if (type(value) is not dict or set(value) != {"revision", "digest", "before", "uncertainty", "complete"}
                        or value["revision"] != record["source_revision"] or value["digest"] != record["source_digest"]
                        or type(value["complete"]) is not bool
                        or any(item is not None and (type(item) is not str or not item.strip()
                            or len(item.encode("utf-8")) > limit)
                            for item, limit in ((value["before"], 8192), (value["uncertainty"], 1024)))
                        or (value["complete"] and value["before"] is None)
                        or self.authority.screen_evidence(reviewer, record["source_bank"], record["source_id"], value) is not True
                        or value != screened):
                    raise ValueError
                result = {"before": value["before"] or "", "uncertainty": value["uncertainty"] or "",
                          "complete": value["complete"]}
            if self._check(record, session, reviewer) != revision or self._get(proposal_id) != record:
                raise ValueError
            return result
        except Exception:
            raise ProposalError("proposal evidence unavailable") from None

    def history(self, session, proposal_id):
        """Return minimal terminal metadata only with a current applied receipt."""
        reviewer, record = self._actor(session, human=True), self._get(proposal_id)
        try:
            if record.get("status") not in {"approved", "rejected"} or record.get("reviewer") != reviewer.subject:
                raise ValueError
            scope = Scope(**record["receipt_scope"])
            original = {key: value for key, value in record.items()
                        if key not in {"reviewer", "reviewed_text", "receipt", "receipt_scope", "digest"}}
            original["status"] = "pending"
            original = _seal(original)
            revision = self._check(record, session, reviewer)
            if scope != self._scope(original, reviewer, record["status"], record["reviewed_text"], revision):
                raise ValueError
            self.receipts.require_applied(record["receipt"], scope)
            if self._check(record, session, reviewer) != revision or self._get(proposal_id) != record:
                raise ValueError
            return {key: record[key] for key in ("id", "action", "status", "source_revision")}
        except Exception:
            raise ProposalError("proposal history unavailable") from None

    def _scope(self, record, reviewer, decision, reviewed_text, revision):
        if decision not in {"approved", "rejected"} or not _text(reviewed_text):
            raise ProposalError("invalid decision")
        selection = _digest({"proposal_digest": record["digest"], "decision": decision, "reviewed_text": reviewed_text})
        try:
            return Scope(reviewer.subject, "proposal-" + decision, record["id"], revision, record["digest"], selection)
        except ReceiptError:
            raise ProposalError("invalid proposal receipt scope") from None

    def preview(self, session, proposal_id, *, decision, reviewed_text, expires_at):
        reviewer, record = self._actor(session, human=True), self._get(proposal_id)
        if record["status"] != "pending":
            raise ProposalError("proposal unavailable")
        revision = self._check(record, session, reviewer)
        scope = self._scope(record, reviewer, decision, reviewed_text, revision)
        try:
            receipt = self.receipts.create(scope, expires_at=expires_at)
            if self._check(record, session, reviewer) != revision:
                raise ValueError
        except Exception:
            raise ProposalError("proposal preview unavailable") from None
        return {"id": proposal_id, "proposal_digest": record["digest"], "decision": decision,
                "reviewed_text": reviewed_text, "receipt": receipt}

    def decide(self, session, proposal_id, *, decision, reviewed_text, receipt, expected_digest, precommit=None):
        reviewer, record = self._actor(session, human=True), self._get(proposal_id)
        if record["status"] != "pending" or record["digest"] != expected_digest:
            raise ProposalError("proposal unavailable or stale")
        revision = self._check(record, session, reviewer)
        scope = self._scope(record, reviewer, decision, reviewed_text, revision)
        try:
            # Serialize and validate everything before consuming the receipt.
            completed = _seal({**record, "status": decision, "reviewer": reviewer.subject,
                               "reviewed_text": reviewed_text, "receipt": receipt, "receipt_scope": asdict(scope)})
            _record(proposal_id, completed)
        except Exception:
            raise ProposalError("decision unavailable or stale") from None
        try:
            self.receipts.begin(receipt, scope)
        except Exception:
            # begin may itself have committed before its acknowledgement failed.
            raise ProposalError("decision requires reconciliation or is stale") from None
        try:
            try:
                receipt_state = self.receipts.show(receipt, actor=reviewer.subject)
                if receipt_state["status"] != "unknown":
                    raise ValueError
            except Exception:
                # No proposal-store write has been attempted in this path.
                self.receipts.reconcile(receipt, scope, outcome="not_applied")
                raise

            def authorize_locked():
                if self._check(record, session, reviewer) != revision:
                    return False
                if precommit is not None and (not callable(precommit) or precommit() is not True):
                    return False
                return self.receipts._now() < receipt_state["expires_at"]

            try:
                self.store.replace(proposal_id, record["digest"], completed, precommit=authorize_locked)
            except ProposalPreWriteError:
                # The store has proved the guarded transaction made no write.
                # Any failure to record that fact leaves the receipt unknown.
                self.receipts.reconcile(receipt, scope, outcome="not_applied")
                raise
            self.receipts.reconcile(receipt, scope, outcome="applied")
            self.receipts.require_applied(receipt, scope)
        except Exception:
            raise ProposalError("decision requires reconciliation or is stale") from None
        try:
            if self._check(completed, session, reviewer) != revision:
                raise ValueError
        except Exception:
            raise ProposalError("decision recorded but result unavailable") from None
        return {"id": proposal_id, "status": decision}

    def use(self, session, proposal_id):
        reviewer, record = self._actor(session, human=True), self._get(proposal_id)
        if record.get("status") != "approved" or record.get("reviewer") != reviewer.subject:
            raise ProposalError("proposal unavailable")
        try:
            scope = Scope(**record["receipt_scope"])
            original = {key: value for key, value in record.items()
                        if key not in {"reviewer", "reviewed_text", "receipt", "receipt_scope", "digest"}}
            original["status"] = "pending"
            original = _seal(original)
            revision = self._check(record, session, reviewer)
            if scope != self._scope(original, reviewer, "approved", record["reviewed_text"], revision):
                raise ValueError
            self.receipts.require_applied(record["receipt"], scope)
            if self._check(record, session, reviewer) != revision:
                raise ValueError
        except Exception:
            raise ProposalError("proposal unavailable or stale") from None
        return {"id": proposal_id, "action": record["action"], "target_bank": record["target_bank"],
                "audience": list(record["audience"]), "reviewed_text": record["reviewed_text"],
                "source_revision": record["source_revision"], "source_digest": record["source_digest"]}
