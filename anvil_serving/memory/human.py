"""Enroll a verified active Connect account into its approved protected bank."""

from contextlib import contextmanager
from pathlib import Path
import time

from .. import memory_access
from ..connect import manage, user_memory, user_memory_key, users
from ..connect.config import read_manifest
from ..connect.render import _authelia
from .identity import human_subject
from .store import StoreError, _hash


@contextmanager
def _authority(profile, store, actor):
    if (type(profile) is not dict or set(profile) != {"kind", "principal", "bank"}
            or profile["kind"] != "human" or type(profile["principal"]) is not str
            or not users._USER.fullmatch(profile["principal"]) or type(profile["bank"]) is not str
            or not user_memory.PERSONAL_BANK.fullmatch(profile["bank"])):
        raise StoreError("invalid human enrollment profile")
    manifest = users.DEFAULT_MANIFEST
    manage._safe_root_ancestors(Path(manifest))
    data = read_manifest(manifest)
    root = Path(data["config_root"])
    with manage._deployment_lock(root, deadline=time.monotonic() + 10):
        if read_manifest(manifest) != data:
            raise StoreError("Connect configuration changed")
        manage._require_no_authelia_upgrade(root)
        manage._verify_owned_tree(root)
        auth_config = root / "authelia/configuration.yml"
        if (manage._read_regular(auth_config, users._MAX_FILE) != _authelia(data).encode()
                or manage._digest(Path(data["components"]["authelia"])) != manage._component_lock()["authelia"]):
            raise StoreError("Connect authentication owner differs")
        memory = data.get("memory", {})
        if ("router" not in memory or memory.get("reader_gid") != store.gid or memory.get("policy") != {
                "directory": str(store.directory), "witness_directory": str(store.witness_directory),
                "receipt_directory": str(store.receipts.directory), "owner": actor.subject}):
            raise StoreError("Connect does not use the installed governed memory authority")
        store._root()
        store._actor(actor, store._document())
        yield data, manifest, auth_config


def _account(data, manifest, auth_config, username):
    raw, _ = users._read_users(data)
    account = users._database(raw)["users"].get(username)
    if account is None or account.get("disabled", False):
        raise StoreError("an active Connect account is required")
    oidc_subject = users._oidc_subject(data, auth_config, username, None)
    principal = users._principal(data["gateway"]["oidc"]["issuer"], oidc_subject)
    generation, fence = users._memory_identity(data, manifest, username, principal, None)
    subject = human_subject(principal, fence)
    return oidc_subject, principal, subject, generation, fence


def _binding(document, principal, subject, fence, bank):
    binding = next((item for item in document.get("humans", []) if item["principal"] == principal), None)
    owned = next((item for item in document["banks"] if item["bank_id"] == bank), None)
    if binding is None:
        if owned is not None or subject in document["withdrawn"]:
            raise StoreError("refusing to adopt an existing bank or withdrawn identity")
        return None
    if ((binding["subject"], binding["fence"], binding["bank"]) != (subject, fence, bank)
            or not owned or (owned["owner_subject"], owned["owner_kind"]) != (subject, "human")
            or subject in document["withdrawn"]):
        raise StoreError("personal enrollment differs or was withdrawn")
    grant = next((item for item in document["grants"] if item["grant_id"] == binding["home_grant"]), None)
    if (not grant or grant["revoked"] or not grant["permanent"]
            or (grant["subject"], grant["subject_kind"], grant["bank_id"]) != (subject, "human", bank)):
        raise StoreError("personal enrollment grant unavailable")
    return grant


def _proposal(profile, store, data, identity, *, expected_revision=None):
    oidc_subject, principal, subject, generation, fence = identity
    bank, username = profile["bank"], profile["principal"]
    document = store._document()
    if expected_revision is not None and str(document["revision"]) != expected_revision:
        raise StoreError("stale Connect enrollment")
    grant = _binding(document, principal, subject, fence, bank)
    checked = user_memory.provision(data, username, oidc_subject, admin=False, publish=False, bank_id=bank,
                                    identity_fence=fence, preview=True, existing_binding=grant is not None)
    operations = checked["grant"]["banks"][bank]
    if grant is not None and operations != grant["operations"]:
        raise StoreError("configured personal operations differ from the current grant")
    return {"bank": bank, "subject": subject, "operations": operations, "bank_verified": checked["ready"],
            "identity_sha256": _hash([data, principal, generation, fence])}, checked, grant is not None


def prepare(profile, store, actor, now):
    with _authority(profile, store, actor) as (data, manifest, auth_config):
        identity = _account(data, manifest, auth_config, profile["principal"])
        proposal, _, _ = _proposal(profile, store, data, identity)
        return proposal


def activate(profile, prepared, store, actor, now, expected_revision):
    with _authority(profile, store, actor) as (data, manifest, auth_config):
        username = profile["principal"]
        identity = _account(data, manifest, auth_config, username)
        proposal, bank, existing_binding = _proposal(profile, store, data, identity,
                                                       expected_revision=expected_revision)
        if proposal != prepared:
            raise StoreError("Connect enrollment no longer matches its preview")
        oidc_subject, principal, subject, _, fence = identity
        bank_id = prepared["bank"]
        if not bank["ready"]:
            bank = user_memory.provision(data, username, oidc_subject, admin=False, publish=False,
                                         bank_id=bank_id, identity_fence=fence)
        if (_account(data, manifest, auth_config, username) != identity or read_manifest(manifest) != data
                or not bank["ready"] or bank["grant"] != {"admin": False, "default_bank": bank_id,
                                                           "banks": {bank_id: prepared["operations"]}}
                or store.snapshot().revision != expected_revision):
            raise StoreError("Connect bank or identity changed before publication")
        if existing_binding:
            user_memory.publish_projection(data, principal, bank["grant"])
        else:
            user_memory.publish_grant(data, bank, fence=fence, expected_revision=expected_revision,
                                      reenroll=False)
        document = store._document()
        grant = _binding(document, principal, subject, fence, bank_id)
        authority, reader_gid = data["memory"]["policy"], data["memory"]["reader_gid"]
        if (not grant or grant["operations"] != prepared["operations"]
                or memory_access.personal_grant(authority, reader_gid, principal, fence) != bank["grant"]
                or memory_access.resolve(data["memory"]["access_file"], principal, "banks") != (bank_id, bank["grant"])):
            raise StoreError("Connect personal bank readback differs")
        key = user_memory_key.provision(data, manifest, username, oidc_subject, apply=True)
        if (key.get("applied") is not True or key.get("default_bank") != bank_id or not key.get("key_id")
                or _account(data, manifest, auth_config, username) != identity
                or store.snapshot().revision != str(document["revision"])):
            raise StoreError("Connect key or authorization changed during enrollment")
