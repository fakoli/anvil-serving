"""Protected single-writer memory policy and read-only verified snapshots.

Both directories must be owner-provisioned, on independent recovery boundaries,
root-owned and group-readable. Mount both directories read-only into consumers.
The witness must never be restored with the policy snapshot. Readers reopen both
files on each request; any uncertain publication or rollback fails closed.
"""
from __future__ import annotations

from contextlib import suppress
from dataclasses import asdict, is_dataclass, replace
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat

try:
    import fcntl
except ImportError:  # Read-only imports remain available on non-POSIX clients.
    fcntl = None

from .policy import Bank, BotBinding, EmergencyRead, Grant, Policy, Principal, _utc, _valid_policy
from .receipts import ReceiptError, ReceiptStore, Scope
from .identity import human_subject
from .. import memory_access

SCHEMA = "anvil-memory-policy-store/v1"
_OWNER_UID = 0
_MAX_BYTES = 2 * 1024 * 1024


class StoreError(ValueError):
    """The policy store is stale, unavailable, or outside the reviewed scope."""


def _canonical(value):
    if is_dataclass(value):
        return _canonical(asdict(value))
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, frozenset):
        return sorted(value)
    if isinstance(value, dict):
        return {key: _canonical(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_canonical(item) for item in value]
    return value


def _bytes(value):
    raw = json.dumps(_canonical(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    if len(raw) > _MAX_BYTES:
        raise StoreError("policy data too large")
    return raw


def _hash(value):
    return hashlib.sha256(_bytes(value)).hexdigest()


def _text(value):
    return type(value) is str and bool(value.strip()) and len(value) <= 256


def _private_dir(path, gid):
    if not path.is_absolute() or ".." in path.parts or os.name != "posix":
        raise StoreError("invalid policy directory")
    try:
        for parent in (path, *path.parents):
            info = parent.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, _OWNER_UID}
                    or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
                raise StoreError("unsafe policy directory ancestry")
        info = path.lstat()
        if info.st_uid != _OWNER_UID or info.st_gid != gid or stat.S_IMODE(info.st_mode) != 0o750:
            raise StoreError("invalid policy directory custody")
    except OSError as exc:
        raise StoreError("policy directory unavailable") from exc


def _read(path, gid, *, mode=0o640):
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != _OWNER_UID
                    or (gid is not None and info.st_gid != gid)
                    or stat.S_IMODE(info.st_mode) != mode or info.st_nlink != 1):
                raise StoreError("invalid policy file custody")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(_MAX_BYTES + 1)
        finally:
            os.close(fd)
        if len(raw) > _MAX_BYTES:
            raise StoreError("policy file too large")
        return raw
    except OSError as exc:
        raise StoreError("policy file unavailable") from exc


def _sync_parent(path):
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _atomic(path, payload, gid, *, create=False):
    temporary = path.parent / (".memory-" + secrets.token_hex(16))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        # Receipt plans have no group reader. Policy snapshots and witnesses do.
        if gid is not None:
            os.fchown(fd, _OWNER_UID, gid)
        os.fchmod(fd, 0o600 if gid is None else 0o640)
        with os.fdopen(fd, "wb") as out:
            fd = -1
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        if create:
            os.link(temporary, path, follow_symlinks=False)
            temporary.unlink()
        else:
            os.replace(temporary, path)
        _sync_parent(path)
    except BaseException:
        if fd != -1:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            temporary.unlink()
        raise


def _decode(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise StoreError("duplicate policy field")
            result[key] = value
        return result
    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (ValueError, UnicodeError) as exc:
        raise StoreError("invalid policy snapshot") from exc


def _policy(document):
    try:
        fields = {"schema", "revision", "owner", "banks", "grants", "bots", "emergencies", "withdrawn"}
        if (type(document) is not dict or set(document) not in (fields, fields | {"humans"})
                or document["schema"] != SCHEMA or type(document["revision"]) is not int
                or document["revision"] < 1 or not _text(document["owner"])
                or any(type(document[k]) is not list for k in ("banks", "grants", "bots", "emergencies", "withdrawn"))
                or any(not _text(subject) for subject in document["withdrawn"])
                or len(document["withdrawn"]) != len(set(document["withdrawn"]))):
            raise ValueError
        grants = []
        for item in document["grants"]:
            item = dict(item)
            if (type(item.get("starts_at")) is not str
                    or (item.get("expires_at") is not None and type(item["expires_at"]) is not str)
                    or type(item.get("operations")) is not list
                    or len(item["operations"]) != len(set(item["operations"]))):
                raise ValueError
            item["starts_at"] = datetime.fromisoformat(item["starts_at"])
            item["expires_at"] = datetime.fromisoformat(item["expires_at"]) if item["expires_at"] is not None else None
            item["operations"] = frozenset(item["operations"])
            grants.append(Grant(**item))
        policy = Policy(str(document["revision"]), tuple(Bank(**item) for item in document["banks"]),
                        tuple(grants), tuple(BotBinding(**item) for item in document["bots"]))
        if not _valid_policy(policy):
            raise ValueError
        if any(not grant.revoked and grant.subject in document["withdrawn"] for grant in policy.grants):
            raise ValueError
        humans = document.get("humans", [])
        if type(humans) is not list:
            raise ValueError
        human_ids, human_banks = set(), set()
        for binding in humans:
            if (type(binding) is not dict or set(binding) != {"principal", "fence", "subject", "bank", "home_grant", "resume_operations"}
                    or binding["subject"] != human_subject(binding["principal"], binding["fence"])
                    or binding["principal"] in human_ids or binding["bank"] in human_banks
                    or type(binding["resume_operations"]) is not list
                    or len(binding["resume_operations"]) != len(set(binding["resume_operations"]))
                    or not set(binding["resume_operations"]) <= memory_access.OPERATIONS
                    or not any(bank.bank_id == binding["bank"] and bank.owner_subject == binding["subject"]
                               and bank.owner_kind == "human" for bank in policy.banks)
                    or not any(grant.grant_id == binding["home_grant"] and grant.bank_id == binding["bank"]
                               and grant.subject == binding["subject"] and grant.subject_kind == "human" for grant in policy.grants)):
                raise ValueError
            human_ids.add(binding["principal"])
            human_banks.add(binding["bank"])
        ids = set()
        for item in document["emergencies"]:
            if (type(item) is not dict or set(item) != {"audit_id", "actor_subject", "bank_id", "reason", "starts_at", "expires_at"}
                    or not all(_text(item[k]) for k in ("audit_id", "actor_subject", "bank_id", "reason"))
                    or item["audit_id"] in ids or item["actor_subject"] != document["owner"]
                    or item["bank_id"] not in {bank.bank_id for bank in policy.banks}):
                raise ValueError
            start, end = datetime.fromisoformat(item["starts_at"]), datetime.fromisoformat(item["expires_at"])
            if not _utc(start) or not _utc(end) or start >= end:
                raise ValueError
            ids.add(item["audit_id"])
        return policy
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise StoreError("invalid policy snapshot") from exc


class PolicyReader:
    """Read group-readable state and its separately mounted rollback witness."""

    def __init__(self, directory, witness_directory, *, reader_gid):
        self.directory, self.witness_directory = Path(directory), Path(witness_directory)
        if (not self.directory.is_absolute() or not self.witness_directory.is_absolute()
                or '..' in self.directory.parts or '..' in self.witness_directory.parts
                or self.directory.is_relative_to(self.witness_directory)
                or self.witness_directory.is_relative_to(self.directory)
                or type(reader_gid) is not int or reader_gid < 0):
            raise StoreError("separate witness directory is required")
        self.gid = reader_gid

    def _document(self):
        _private_dir(self.directory, self.gid)
        _private_dir(self.witness_directory, self.gid)
        witness = _read(self.witness_directory / "policy.witness", self.gid)
        raw = _read(self.directory / "policy.json", self.gid)
        if witness != _read(self.witness_directory / "policy.witness", self.gid):
            raise StoreError("policy changed during read")
        if witness != hashlib.sha256(raw).hexdigest().encode():
            raise StoreError("policy witness mismatch")
        document = _decode(raw)
        _policy(document)
        if document["emergencies"]:
            raise StoreError("emergency records must remain owner-only")
        return document

    def snapshot(self):
        document = self._document()
        policy = _policy(document)
        subjects = {binding["subject"] for binding in document.get("humans", [])}
        # Unbound human-shaped records are inert at the actual application
        # boundary. Pure Policy/decide fixtures remain usable independently.
        withdrawn = set(document["withdrawn"])
        return replace(policy,
                       grants=tuple(grant for grant in policy.grants
                                    if grant.subject_kind != "human" or grant.subject in subjects),
                       bot_bindings=tuple(binding for binding in policy.bot_bindings
                                          if binding.subject not in withdrawn))


class PolicyStore(PolicyReader):
    """Root-only CAS writer; caller verifies management identity before entry."""

    def __init__(self, directory, witness_directory, *, reader_gid, receipts: ReceiptStore):
        super().__init__(directory, witness_directory, reader_gid=reader_gid)
        if not isinstance(receipts, ReceiptStore):
            raise StoreError("receipt store required")
        self.receipts = receipts

    def _root(self):
        if os.name != "posix" or fcntl is None or os.geteuid() != 0:
            raise StoreError("policy writes require root")
        _private_dir(self.directory, self.gid)
        _private_dir(self.witness_directory, self.gid)

    def initialize(self, owner):
        self._root()
        try:
            Scope(owner, "initialize", "memory-policy", "1", "1", "0" * 64)
        except ReceiptError as exc:
            raise StoreError("invalid serving owner") from exc
        document = {"schema": SCHEMA, "revision": 1, "owner": owner, "banks": [], "grants": [], "bots": [], "emergencies": [], "withdrawn": []}
        # Exclusive creation is explicit and cannot replace an existing store.
        raw = _bytes(document)
        policy = self.directory / "policy.json"
        if os.path.lexists(policy):
            raise FileExistsError("policy already exists")
        witness = self.witness_directory / "policy.witness"
        initial_digest = hashlib.sha256(raw).hexdigest().encode()
        try:
            _atomic(witness, initial_digest, self.gid, create=True)
        except FileExistsError:
            # Resume an interrupted first install only for the identical empty
            # document. Never replace a witness for a later policy revision.
            if _read(witness, self.gid) != initial_digest:
                raise StoreError("existing policy witness differs") from None
            # The previous attempt may have stopped just before the directory sync.
            _sync_parent(witness)
        _atomic(policy, raw, self.gid, create=True)

    def _actor(self, actor, document):
        if (not isinstance(actor, Principal) or actor.kind != "management" or actor.authenticated is not True
                or actor.subject != document["owner"]):
            raise StoreError("verified serving owner required")

    def _audit_path(self, audit_id):
        if not _text(audit_id):
            raise StoreError("invalid emergency record")
        return self.receipts.directory / ("emergency-" + hashlib.sha256(audit_id.encode()).hexdigest() + ".json")

    def _write_audit(self, payload, receipt, scope):
        record = {"event": _canonical(payload), "receipt": receipt, "revision": scope.policy_revision}
        raw = _bytes(record)
        path = self._audit_path(payload["audit_id"])
        # An interrupted or uncertain write is never silently adopted on retry.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            with os.fdopen(fd, "wb") as out:
                fd = -1
                out.write(raw)
                out.flush()
                os.fsync(out.fileno())
            self.receipts._sync_directory()
        finally:
            if fd != -1:
                os.close(fd)

    def _require_new_audit(self, action, payload):
        if action == "emergency" and os.path.lexists(self._audit_path(payload["audit_id"])):
            raise StoreError("emergency audit ID already used")

    def emergency(self, audit_id, *, actor):
        """Read a record only after its exact owner-scoped receipt is applied."""
        self._root()
        document = self._document()
        self._actor(actor, document)
        try:
            raw = _read(self._audit_path(audit_id), None, mode=0o600)
            record = _decode(raw)
            if type(record) is not dict or set(record) != {"event", "receipt", "revision"}:
                raise StoreError("invalid emergency record")
            event = record["event"]
            if (type(event) is not dict or set(event) != {"audit_id", "actor_subject", "bank_id", "reason", "starts_at", "expires_at"}
                    or event["audit_id"] != audit_id or event["actor_subject"] != actor.subject):
                raise StoreError("emergency record does not match actor")
            scope = Scope(actor.subject, "emergency", "memory-policy", record["revision"], record["revision"], _hash(event))
            self.receipts.require_applied(record["receipt"], scope)
            start, end = datetime.fromisoformat(event["starts_at"]), datetime.fromisoformat(event["expires_at"])
            if (not all(_text(event[key]) for key in ("bank_id", "reason")) or not _utc(start) or not _utc(end)
                    or start >= end or event["bank_id"] not in {bank.bank_id for bank in _policy(document).banks}):
                raise StoreError("invalid emergency record")
            return EmergencyRead(audit_id, actor.subject, event["bank_id"], event["reason"], start, end, True)
        except (OSError, KeyError, TypeError, ValueError, ReceiptError) as exc:
            raise StoreError("emergency record unavailable") from exc

    def preview(self, actor, action, payload, *, expected_revision, expires_at):
        self._root()
        doc = self._document()
        self._actor(actor, doc)
        candidate = self._transition(doc, action, payload)
        self._require_new_audit(action, payload)
        candidate["revision"] += 1
        _bytes(candidate)
        revision = str(doc["revision"])
        if expected_revision != revision:
            raise StoreError("stale policy revision")
        scope = Scope(actor.subject, action, "memory-policy", revision, revision, _hash(payload))
        receipt = self.receipts.create(scope, expires_at=expires_at)
        return receipt, scope

    def apply(self, actor, action, payload, *, receipt, scope, now, precommit=None):
        self._root()
        if not _utc(now):
            raise StoreError("trusted UTC time required")
        lock_path = self.witness_directory / "policy.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != _OWNER_UID or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
                raise StoreError("invalid policy lock")
            fcntl.flock(fd, fcntl.LOCK_EX)
            doc = self._document()
            self._actor(actor, doc)
            revision = str(doc["revision"])
            expected = Scope(actor.subject, action, "memory-policy", revision, revision, _hash(payload))
            if scope != expected:
                raise StoreError("stale or mismatched policy preview")
            next_doc = self._transition(doc, action, payload)
            self._require_new_audit(action, payload)
            if action == "emergency":
                next_doc["emergencies"].pop()
            next_doc["revision"] += 1
            _policy(next_doc)
            raw = _bytes(next_doc)
            self.receipts.begin(receipt, scope)
            if precommit is not None:
                try:
                    if not callable(precommit) or precommit() is not True:
                        raise ValueError
                except Exception:
                    self.receipts.reconcile(receipt, scope, outcome="not_applied")
                    raise StoreError("policy authorization changed before write") from None
            if action == "emergency":
                self._write_audit(payload, receipt, scope)
            # Publish the witness first. A crash or partial write denies all reads.
            _atomic(self.witness_directory / "policy.witness", hashlib.sha256(raw).hexdigest().encode(), self.gid)
            _atomic(self.directory / "policy.json", raw, self.gid)
            self.receipts.reconcile(receipt, scope, outcome="applied")
            result = {"revision": str(next_doc["revision"]), "receipt": receipt, "action": action}
            if action in {"revoke", "withdraw"}:
                policy = _policy(next_doc)
                affected = [g for g in policy.grants if (g.grant_id == payload if action == "revoke" else g.subject == payload)]
                residual = []
                for grant in affected:
                    for other in policy.grants:
                        if (other.subject, other.subject_kind, other.bank_id) != (grant.subject, grant.subject_kind, grant.bank_id):
                            continue
                        if not other.revoked and other.starts_at <= now and (other.permanent or now < other.expires_at):
                            residual.append(other.grant_id)
                result["residual_grant_ids"] = sorted(set(residual))
            return result
        finally:
            os.close(fd)

    @staticmethod
    def _transition(doc, action, payload):
        value = _decode(_bytes(doc))
        value.setdefault("humans", [])
        if action == "personal-publish" and type(payload) is dict:
            if set(payload) != {"principal", "fence", "bank", "operations", "grant_id", "starts_at", "reenroll"}:
                raise StoreError("invalid personal enrollment")
            try:
                subject = human_subject(payload["principal"], payload["fence"])
                starts_at = datetime.fromisoformat(payload["starts_at"])
            except (ValueError, TypeError, OverflowError) as exc:
                raise StoreError("invalid personal enrollment") from exc
            bank, operations = payload["bank"], payload["operations"]
            if (type(bank) is not str or not memory_access.BANK.fullmatch(bank)
                    or type(operations) is not list or not operations or any(type(op) is not str for op in operations)
                    or len(operations) != len(set(operations)) or not set(operations) <= memory_access.OPERATIONS
                    or type(payload["reenroll"]) is not bool
                    or not _text(payload["grant_id"]) or any(g["grant_id"] == payload["grant_id"] for g in value["grants"])
                    or not _utc(starts_at)):
                raise StoreError("invalid personal enrollment")
            binding = next((item for item in value["humans"] if item["principal"] == payload["principal"]), None)
            if binding is None:
                if payload["reenroll"]:
                    raise StoreError("personal identity binding unavailable")
                if (any(grant["subject"] == subject for grant in value["grants"])
                        or any(item["owner_subject"] == subject for item in value["banks"])):
                    raise StoreError("unbound historical identity requires reconciliation")
                if any(item["bank_id"] == bank for item in value["banks"]):
                    raise StoreError("refusing to adopt existing bank")
                value["banks"].append(asdict(Bank(bank, subject, "human")))
                binding = {"principal": payload["principal"], "fence": payload["fence"], "subject": subject,
                           "bank": bank, "home_grant": payload["grant_id"], "resume_operations": []}
                value["humans"].append(binding)
                selected = operations
            else:
                if (binding["subject"], binding["fence"], binding["bank"]) != (subject, payload["fence"], bank):
                    raise StoreError("personal identity or bank changed")
                existing = next(g for g in value["grants"] if g["grant_id"] == binding["home_grant"])
                if subject not in value["withdrawn"]:
                    if payload["reenroll"]:
                        raise StoreError("personal identity is not withdrawn")
                    if existing["revoked"]:
                        raise StoreError("personal grant was revoked")
                    if set(existing["operations"]) == set(operations):
                        _policy(value)
                        return value
                    existing["revoked"] = True
                    selected = operations
                else:
                    if not payload["reenroll"]:
                        raise StoreError("explicit re-enrollment is required")
                    selected = sorted(set(operations) & set(binding["resume_operations"]))
                    if not selected:
                        raise StoreError("no previously authorized personal operations")
                    value["withdrawn"].remove(subject)
                binding["home_grant"] = payload["grant_id"]
                binding["resume_operations"] = []
            value["grants"].append(_canonical(asdict(Grant(payload["grant_id"], subject, "human", bank,
                starts_at, frozenset(selected), permanent=True))))
        elif action == "personal-withdraw" and type(payload) is dict and set(payload) == {"principal", "allow_unenrolled"}:
            if type(payload["allow_unenrolled"]) is not bool:
                raise StoreError("invalid unenrolled policy")
            binding = next((item for item in value["humans"] if item["principal"] == payload["principal"]), None)
            if binding is None:
                if not payload["allow_unenrolled"]:
                    raise StoreError("personal identity binding unavailable")
                _policy(value)
                return value
            subject = binding["subject"]
            if subject not in value["withdrawn"]:
                personal = next(g for g in value["grants"] if g["grant_id"] == binding["home_grant"])
                binding["resume_operations"] = [] if personal["revoked"] else list(personal["operations"])
                for grant in value["grants"]:
                    if grant["subject"] == subject:
                        grant["revoked"] = True
                value["withdrawn"].append(subject)
        elif action == "bot-publish" and type(payload) is dict and set(payload) == {"bank", "binding", "grant"}:
            bank, binding, grant = payload["bank"], payload["binding"], payload["grant"]
            if (not isinstance(bank, Bank) or not isinstance(binding, BotBinding) or not isinstance(grant, Grant)
                    or bank.owner_kind != "bot" or binding.subject != bank.owner_subject
                    or binding.home_bank != bank.bank_id or grant.subject != bank.owner_subject
                    or grant.subject_kind != "bot" or grant.bank_id != bank.bank_id
                    or grant.revoked or not grant.permanent or bank.owner_subject in value["withdrawn"]):
                raise StoreError("invalid bot enrollment")
            if (any(b["bank_id"] == bank.bank_id or b["owner_subject"] == bank.owner_subject for b in value["banks"])
                    or any(b["subject"] == binding.subject or b["key_id"] == binding.key_id
                           or b["device_id"] == binding.device_id or b["capability"] == binding.capability
                           for b in value["bots"])
                    or any(g["subject"] == grant.subject or g["grant_id"] == grant.grant_id for g in value["grants"])):
                raise StoreError("bot identity or bank already exists")
            value["banks"].append(asdict(bank))
            value["bots"].append(asdict(binding))
            value["grants"].append(_canonical(grant))
        elif action == "add-bank" and isinstance(payload, Bank):
            if any(bank["bank_id"] == payload.bank_id for bank in value["banks"]):
                raise StoreError("bank already exists")
            value["banks"].append(asdict(payload))
        elif action == "bind-bot" and isinstance(payload, BotBinding):
            if any(bot["subject"] == payload.subject for bot in value["bots"]):
                raise StoreError("bot binding already exists")
            value["bots"].append(asdict(payload))
        elif action == "grant" and isinstance(payload, Grant):
            if payload.revoked or payload.subject in value["withdrawn"] or any(grant["grant_id"] == payload.grant_id for grant in value["grants"]):
                raise StoreError("grant ID already used or revoked")
            value["grants"].append(_canonical(asdict(payload)))
        elif action == "extend" and isinstance(payload, Grant):
            prior = next((g for g in _policy(value).grants if g.grant_id == payload.grant_id), None)
            if (prior is None or prior.revoked or prior.permanent or prior.subject in value["withdrawn"]
                    or not _utc(payload.expires_at) or payload.expires_at <= prior.expires_at
                    or replace(prior, expires_at=payload.expires_at) != payload):
                raise StoreError("extension must only increase a temporary grant deadline")
            row = next(g for g in value["grants"] if g["grant_id"] == prior.grant_id)
            row["expires_at"] = payload.expires_at.isoformat()
        elif action in {"revoke", "withdraw"} and _text(payload):
            matches = [g for g in value["grants"] if (g["grant_id"] == payload if action == "revoke" else g["subject"] == payload)]
            if action == "revoke" and not matches:
                raise StoreError("grant or subject unavailable")
            for grant in matches:
                grant["revoked"] = True
            for binding in value["humans"]:
                if (action == "withdraw" and binding["subject"] == payload
                        or action == "revoke" and binding["home_grant"] == payload):
                    binding["resume_operations"] = []
            if action == "withdraw" and payload not in value["withdrawn"]:
                value["withdrawn"].append(payload)
        elif action == "resume" and _text(payload):
            if payload not in value["withdrawn"]:
                raise StoreError("subject is not withdrawn")
            if any(binding["subject"] == payload for binding in value["humans"]):
                raise StoreError("personal identity requires explicit Connect re-enrollment")
            value["withdrawn"].remove(payload)
        elif action == "emergency" and type(payload) is dict and set(payload) == {"audit_id", "actor_subject", "bank_id", "reason", "starts_at", "expires_at"}:
            value["emergencies"].append(_canonical(payload))
        else:
            raise StoreError("unsupported policy operation")
        _policy(value)
        return value
