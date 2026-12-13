"""Create protected user banks before publishing access; never delete memories."""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
from pathlib import Path
from urllib.parse import quote

from .. import memory_access
from ..control_plane.mcp.auth_file import read_private_auth_file
from . import manage, memory_backend

DEFENSE = {"enabled": True, "rules": [{"on": "sensitive_data", "action": "block"}]}
PERSONAL_BANK = re.compile(r"user-[0-9a-f]{48}")


def governed_enrollment(data, subject):
    """Read witnessed enrollment and reject incomplete creation intents."""
    from ..memory.lifecycle import _store
    from .users import _principal
    try:
        config = data["memory"]
        principal = _principal(data["gateway"]["oidc"]["issuer"], subject)
        store, actor = _store(config)
        store._root()
        document = store._document()
        store._actor(actor, document)
        binding = next((item for item in document.get("humans", []) if item["principal"] == principal), None)
        access = Path(config["access_file"])
        manage._safe_root_ancestors(access)
        info = access.parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_gid != config["reader_gid"] or stat.S_IMODE(info.st_mode) != 0o750):
            raise ValueError("unsafe memory projection directory")
        receipt = access.parent / ("." + principal.removeprefix("human:") + ".creation.json")
        receipt_exists = os.path.lexists(receipt)
        if (binding is None) != (not receipt_exists):
            raise ValueError("incomplete personal enrollment")
        if binding is not None:
            saved = manage._strict_json(read_private_auth_file(str(receipt), max_bytes=4096), "invalid creation receipt")
            if (type(saved) is not dict or saved.get("schema") not in {"anvil-memory-creation/v1", "anvil-memory-creation/v2"}
                    or set(saved) != ({"schema", "principal", "bank", "name", "fence"}
                                      if saved.get("schema") == "anvil-memory-creation/v2"
                                      else {"schema", "principal", "bank", "name"})
                    or saved.get("principal") != principal or saved.get("bank") != binding["bank"]
                    or saved.get("name") != "anvil-connect:" + principal
                    or (saved["schema"] == "anvil-memory-creation/v2" and saved.get("fence") != binding["fence"])):
                raise ValueError("personal creation receipt differs")
        return binding is not None, str(document["revision"])
    except Exception:
        raise manage.ManageError("Governed memory enrollment is unavailable; inspect policy and receipts before retrying.") from None


def provision(data: dict, username: str, subject: str, *, admin: bool, publish: bool = True,
              bank_id: str | None = None, identity_fence: str | None = None,
              preview: bool = False, existing_binding: bool = False) -> dict:
    try:
        return _provision(data, username, subject, admin=admin, publish=publish, bank_id=bank_id,
                          identity_fence=identity_fence, preview=preview, existing_binding=existing_binding)
    except manage.ManageError:
        raise
    except Exception:
        raise manage.ManageError("User memory provisioning failed; bank access remains closed. Retry users memory or users access after checking the bank service.") from None


def _provision(data: dict, username: str, subject: str, *, admin: bool, publish: bool,
               bank_id: str | None, identity_fence: str | None, preview: bool, existing_binding: bool) -> dict:
    """Called under Connect's deployment lock, using the reserved OIDC identity.

    A durable intent and bank name marker distinguish a retry from adoption of
    someone else's bank. Uncreated random bank IDs stay in private receipts.
    Shared overrides are verified, never created or taken into ownership. The
    existing per-bank map can also explicitly add native operations to an
    already receipt-owned personal bank; legacy personal grants stay intact.
    """
    from .users import _principal
    config = data["memory"]
    governed = "policy" in config
    if bank_id is not None:
        if (not governed or not PERSONAL_BANK.fullmatch(bank_id) or type(identity_fence) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", identity_fence) or publish):
            raise ValueError("protected enrollment requires an exact personal bank and identity")
    elif preview or identity_fence is not None or existing_binding:
        raise ValueError("exact bank is required for protected enrollment")
    principal = _principal(data["gateway"]["oidc"]["issuer"], subject)
    marker = "anvil-connect:" + principal
    path = Path(config["access_file"])
    manage._safe_root_ancestors(path)
    info = path.parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or info.st_uid != os.geteuid() or info.st_gid != config["reader_gid"]
            or stat.S_IMODE(info.st_mode) != 0o750):
        raise ValueError("install a dedicated protected memory policy directory first")
    receipt = path.parent / ("." + principal.removeprefix("human:") + ".creation.json")
    raw_receipt = read_private_auth_file(str(receipt), max_bytes=4096) if os.path.lexists(receipt) else None
    creation_fence = None
    if raw_receipt is not None:
        saved = manage._strict_json(raw_receipt, "invalid memory creation receipt")
        if type(saved) is dict and saved.get("schema") == "anvil-memory-creation/v2" and governed:
            creation_fence = saved.get("fence")
            if type(creation_fence) is not str or not re.fullmatch(r"[0-9a-f]{64}", creation_fence):
                raise ValueError("invalid creation receipt identity")
        expected_fields = {"schema", "principal", "bank", "name"} | ({"fence"} if creation_fence else set())
        if (type(saved) is not dict or set(saved) != expected_fields
                or saved["schema"] != ("anvil-memory-creation/v2" if creation_fence else "anvil-memory-creation/v1")
                or saved["principal"] != principal
                or saved["name"] != marker or type(saved["bank"]) is not str
                or not memory_access.BANK.fullmatch(saved["bank"]) or not saved["bank"].startswith("user-")):
            raise ValueError("memory creation receipt does not match this account")
        bank = saved["bank"]
        if bank_id is not None and (bank != bank_id or (creation_fence != identity_fence
                                                       and not (creation_fence is None and existing_binding))):
            raise ValueError("memory creation receipt does not match this enrollment")
    elif governed:
        if bank_id is None or existing_binding:
            raise ValueError("use memory bank create with an approved identity and bank")
        bank, creation_fence = bank_id, identity_fence
    else:
        bank = "user-" + secrets.token_hex(24)
    default = config["default_banks"].get(username, bank)
    shared_banks = dict(config["shared_banks"].get(username, {}))
    personal_operations = shared_banks.pop(bank, None)
    if "policy" in config and (default != bank or shared_banks):
        raise ValueError("governed memory requires a personal bank; configure shared access separately")
    if personal_operations is not None and raw_receipt is None:
        raise ValueError("personal operation opt-in requires an existing creation receipt")
    if default != bank and default not in shared_banks:
        raise ValueError("default shared bank requires explicit operation grants")
    token = read_private_auth_file(config["auth_file"], max_bytes=8192).decode().strip()
    if not token or any(ord(c) < 33 or ord(c) > 126 for c in token):
        raise ValueError("memory credential is unavailable")

    def request(target, method="GET", body=None):
        raw = memory_backend.request(config["base_url"].rstrip("/") + target,
            data=None if body is None else json.dumps(body, sort_keys=True, separators=(",", ":")).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
            timeout=30, max_bytes=memory_access.MAX_BYTES, method=method)
        return manage._strict_json(raw, "memory provisioning response is invalid")

    found = None
    inventory_banks = set()
    offset = 0
    total = None
    while offset <= 4096:
        inventory = request("/v1/default/banks?limit=256&offset=" + str(offset))
        entries = inventory.get("banks")
        if type(entries) is not list or len(entries) > 256:
            raise ValueError("memory bank inventory is invalid")
        if governed:
            observed = inventory.get("total")
            limit = inventory.get("limit")
            if (type(observed) is not int or not 0 <= observed <= 4096 or total not in {None, observed}
                    or type(limit) is not int or not 1 <= limit <= 256 or inventory.get("offset") != offset
                    or len(entries) != min(limit, observed - offset)):
                raise ValueError("protected bank inventory is incomplete")
            total = observed
        for entry in entries:
            identifier = entry["bank_id"]
            if governed and (type(identifier) is not str or not memory_access.BANK.fullmatch(identifier)
                             or identifier in inventory_banks):
                raise ValueError("protected bank inventory identity differs")
            inventory_banks.add(identifier)
            if identifier == bank:
                found = entry
        offset += len(entries)
        if (offset == total if governed else len(entries) < 256 or offset >= inventory.get("total", 2**63)):
            break
    else:
        raise ValueError("memory bank inventory is too large")
    target = "/v1/default/banks/" + quote(bank, safe="")
    if set(shared_banks) - inventory_banks:
        raise ValueError("configured shared memory bank does not exist")
    if personal_operations is not None and (found is None or found.get("name") != marker):
        raise ValueError("personal operation opt-in requires a verified existing owned bank")
    if raw_receipt is None and found is not None:
        raise ValueError("refusing to adopt an existing user memory bank")
    if found is not None and found.get("name") != marker:
        raise ValueError("user memory bank ownership marker does not match")
    if governed and found is None and (bank_id is None or existing_binding or creation_fence is None):
        raise ValueError("protected bank is absent; compatible enrollment is required")
    if raw_receipt is None and not preview:
        expected = {"schema": "anvil-memory-creation/v1", "principal": principal, "bank": bank, "name": marker}
        if governed:
            expected.update(schema="anvil-memory-creation/v2", fence=creation_fence)
        manage._write_atomic(receipt, json.dumps(expected).encode(), 0o600)
    if found is None and not preview:
        if governed:
            payload = {"name": marker, "memory_defense": DEFENSE}
            if request("/anvil/protected-banks/" + bank, "PUT", payload) != payload:
                raise ValueError("protected creation acknowledgment differs")
        else:
            request(target, "PUT", {"name": marker})
    if not governed:
        request(target + "/config", "PATCH", {"updates": {"memory_defense": DEFENSE}})
    if found is not None or not preview:
        if creation_fence is not None:
            # A v2 intent can outlive a crash between the native write and
            # durable journal completion. Native presence alone is insufficient.
            applied = request("/anvil/protected-banks/" + bank)
            if (applied != {"name": marker, "memory_defense": DEFENSE}
                    or applied["memory_defense"]["enabled"] is not True):
                raise ValueError("protected creation outcome is not verified")
        state = request(target + "/config")
        effective = state.get("config", {}).get("memory_defense")
        stored = state.get("overrides", {}).get("memory_defense")
        if (effective != DEFENSE or governed and (effective["enabled"] is not True or state.get("bank_id") != bank
                                  or stored != DEFENSE or stored["enabled"] is not True)):
            raise ValueError("user memory protection did not persist")
        check = request("/v1/default/banks?q=" + quote(bank, safe="") + "&limit=256&offset=0")
        matches = [entry for entry in check.get("banks", []) if entry.get("bank_id") == bank]
        if len(matches) != 1 or matches[0].get("name") != marker:
            raise ValueError("user memory bank creation did not persist")
    # Keep the historical manifest shape so older account-deletion managers
    # still withdraw all username mappings. Only this exact receipt bank is a
    # personal opt-in; every other entry retains explicit shared semantics.
    personal_grant = sorted(memory_access.LEGACY_OPERATIONS | set(personal_operations or []))
    prepared = {"principal": principal, "grant": {"default_bank": default,
                "admin": False if "policy" in config else admin,
                "banks": {bank: personal_grant, **shared_banks}},
                "bank": bank, "default_bank": default, "shared": default != bank, "ready": found is not None or not preview}
    if creation_fence is not None:
        prepared["creation_fence"] = creation_fence
    if publish:
        publish_grant(data, prepared)
        return {key: prepared[key] for key in ("bank", "default_bank", "shared", "ready")}
    return prepared


def _publish(data, policy):
    path = Path(data["memory"]["access_file"])
    memory_access.validate(policy)
    mode = 0o640
    gid = data["memory"]["reader_gid"]
    # Preserve the reader group when atomically replacing the policy inode.
    payload = (json.dumps(policy, sort_keys=True, indent=2) + "\n").encode()
    temporary = path.with_name("." + path.name + ".publish")
    if os.path.lexists(temporary):
        raise ValueError("memory policy publication requires recovery")
    try:
        manage._write_atomic(temporary, payload, mode)
        os.chown(temporary, os.geteuid(), gid)
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temporary.exists():
            temporary.unlink()


def publish_projection(data, principal, grant):
    path = Path(data["memory"]["access_file"])
    policy = memory_access.read(str(path)) if path.exists() else {"schema": memory_access.SCHEMA, "users": {}}
    if policy["users"].get(principal) != grant:
        policy["users"][principal] = grant
        _publish(data, policy)


def publish_grant(data, prepared, *, fence=None, expected_revision=None, reenroll=False):
    governed = "policy" in data["memory"]
    if governed:
        from ..memory.lifecycle import personal_reenrollment_required, publish_personal
        from .user_memory_key import validate_identity
        principal = prepared["principal"]
        if type(fence) is not str or type(expected_revision) is not str:
            raise ValueError("verified native identity is required")
        if "creation_fence" in prepared and prepared["creation_fence"] != fence:
            raise ValueError("protected bank belongs to a different account incarnation")
        validate_identity(principal, "1", fence)
        bank, grant = prepared["bank"], prepared["grant"]
        if (grant["default_bank"] != bank or grant["admin"] is not False
                or set(grant["banks"]) != {bank}):
            raise ValueError("governed projection must be personal only")
        try:
            required = personal_reenrollment_required(data["memory"], principal, fence,
                                                       expected_revision=expected_revision)
            if required and reenroll is not True:
                raise ValueError("explicit personal re-enrollment required")
        except Exception:
            raise manage.ManageError("Governed memory publication failed; access remains held.") from None
        try:
            published = publish_personal(data["memory"], principal, fence, bank, grant["banks"][bank],
                                         expected_revision=expected_revision, reenroll=required)
        except Exception:
            raise manage.ManageError("Governed memory publication may have changed policy; inspect policy and receipts before retrying.",
                                     may_have_executed=True) from None
        operations = published["operations"]
        grant = {"default_bank": bank, "admin": False, "banks": {bank: operations}}
        prepared = {**prepared, "grant": grant, "default_bank": bank, "shared": False}
    try:
        publish_projection(data, prepared["principal"], prepared["grant"])
    except Exception:
        if governed:
            raise manage.ManageError("Governed memory changed but its derived view could not be published; inspect before retrying.",
                                     may_have_executed=True) from None
        raise
    return {key: prepared[key] for key in ("bank", "default_bank", "shared", "ready")}


def quarantine(data, subject, *, allow_unenrolled=False, expected_revision=None):
    from .users import _principal
    quarantine_principal(data, _principal(data["gateway"]["oidc"]["issuer"], subject),
                         allow_unenrolled=allow_unenrolled, expected_revision=expected_revision)


def quarantine_principal(data, principal, *, allow_unenrolled=False, expected_revision=None):
    if type(principal) is not str or not memory_access.HUMAN.fullmatch(principal):
        raise ValueError("invalid memory principal")
    if "policy" not in data["memory"]:
        quarantine_projection(data, principal)
        return

    from ..memory.lifecycle import current_revision, withdraw_personal
    try:
        revision = current_revision(data["memory"]) if expected_revision is None else expected_revision
    except Exception:
        raise manage.ManageError("Memory access withdrawal failed; account action is held.") from None
    try:
        withdraw_personal(data["memory"], principal, expected_revision=revision,
                          allow_unenrolled=allow_unenrolled)
    except Exception:
        raise manage.ManageError("Memory access withdrawal may have changed policy; inspect policy and receipts before retrying.",
                                 may_have_executed=True) from None
    try:
        quarantine_projection(data, principal)
    except Exception:
        raise manage.ManageError("Memory access was withdrawn but its derived view could not be cleared; inspect before retrying.",
                                 may_have_executed=True) from None


def quarantine_projection(data, principal):
    if type(principal) is not str or not memory_access.HUMAN.fullmatch(principal):
        raise ValueError("invalid memory principal")
    path = Path(data["memory"]["access_file"])
    if path.exists():
        policy = memory_access.read(str(path))
        if principal in policy["users"]:
            del policy["users"][principal]
            _publish(data, policy)


def configure(manifest: str, input_file: str, *, apply: bool = False) -> dict:
    """Install non-secret bank settings from protected, outside-Git input."""
    from .config import _json_load, read_manifest, validate_manifest
    from .users import _read_users, _database, _require_root
    _require_root()
    source = Path(input_file)
    if any((parent / ".git").exists() for parent in source.parents):
        raise ValueError("memory account mappings must be outside Git")
    declaration = _json_load(read_private_auth_file(str(source), max_bytes=memory_access.MAX_BYTES).decode())
    if type(declaration) is not dict or set(declaration) != {"memory", "user_defaults"} or type(declaration["user_defaults"]) is not list:
        raise ValueError("invalid memory installation declaration")
    data = read_manifest(manifest)
    raw, _ = _read_users(data)
    accounts = _database(raw)["users"]
    desired = validate_manifest({**data, "memory": declaration["memory"]})["memory"]
    if "policy" in data.get("memory", {}) and desired.get("policy") != data["memory"]["policy"]:
        raise ValueError("governed memory policy cannot be removed or replaced through configure-memory")
    if "policy" in desired and declaration["user_defaults"]:
        raise ValueError("governed memory requires separate explicit shared grants")
    for override in declaration["user_defaults"]:
        if type(override) is not dict or set(override) != {"email", "bank", "operations"} or type(override["email"]) is not str:
            raise ValueError("invalid memory default mapping")
        matches = [user for user, account in accounts.items() if account["email"].casefold() == override["email"].casefold() and not account.get("disabled", False)]
        if len(matches) != 1:
            raise ValueError("memory default must match exactly one enabled account")
        user = matches[0]
        if user in desired["default_banks"] or user in desired["shared_banks"]:
            raise ValueError("duplicate memory default mapping")
        desired["default_banks"][user] = override["bank"]
        desired["shared_banks"][user] = {override["bank"]: override["operations"]}
    validated = validate_manifest({**data, "memory": desired})
    path = Path(validated["memory"]["access_file"])
    result = {"applied": False, "account_defaults": len(desired["default_banks"]), "existing_users_require_memory_provisioning": True}
    if not apply:
        return result
    with manage._deployment_lock(Path(data["config_root"])):
        manage._require_no_authelia_upgrade(Path(data["config_root"]))
        manage._safe_root_ancestors(Path(manifest))
        if read_manifest(manifest) != data or _read_users(data)[0] != raw:
            raise ValueError("Connect declaration or accounts changed during preparation")
        manage._safe_root_ancestors(path.parent)
        if not os.path.lexists(path.parent):
            path.parent.mkdir(mode=0o750)
            os.chown(path.parent, os.geteuid(), desired["reader_gid"])
            os.chmod(path.parent, 0o750)
        info = path.parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_gid != desired["reader_gid"] or stat.S_IMODE(info.st_mode) != 0o750):
            raise ValueError("memory policy directory ownership differs")
        if os.path.lexists(path):
            memory_access.read(str(path))
            info = path.lstat()
            if info.st_uid != os.geteuid() or info.st_gid != desired["reader_gid"] or stat.S_IMODE(info.st_mode) != 0o640:
                raise ValueError("memory policy ownership differs from the configured reader group")
        else:
            _publish(validated, {"schema": memory_access.SCHEMA, "users": {}})
        manage._write_atomic(Path(manifest), (json.dumps(validated, indent=2, sort_keys=True) + "\n").encode(), 0o600)
    result["applied"] = True
    return result
