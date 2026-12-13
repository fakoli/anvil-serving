"""Small, local Authelia account operations; no new authentication protocol."""
from __future__ import annotations

from datetime import datetime, timezone
from email.utils import getaddresses, parseaddr
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import time
from urllib.parse import parse_qsl, urlsplit
import uuid

from ..operator_output import UsageError
from . import manage
from .config import _json_load, read_manifest, role_identity
from .render import _authelia
from .recovery import _path

DEFAULT_MANIFEST = "/etc/anvil-connect/deployment.json"
_USER = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")
_UNIT = "anvil-connect-authelia.service"
_MAX_FILE = 1024 * 1024
_RESOURCE = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")
_ROLE = frozenset(("member", "admin"))
_USER_FIELDS = frozenset((
    "displayname", "password", "email", "groups", "disabled", "given_name", "middle_name", "family_name",
    "nickname", "profile", "picture", "website", "gender", "birthdate", "zoneinfo", "locale", "phone_number",
    "phone_extension", "address", "extra",
))
_USER_TEXT_FIELDS = _USER_FIELDS - {"groups", "disabled", "address", "extra"}
_CODE = re.compile(
    r"(?ms)^A ONE-TIME CODE HAS BEEN GENERATED TO COMPLETE A REQUESTED ACTION\n"
    r".*?^----------------------------------------\n\n"
    r"([ABCDEFGHJKLMNPQRTUVWYXZ2346789]{8})\n\n----------------------------------------(?:\n|$)"
)
_AUTHELIA_RECIPIENT = re.compile(r"\{([^{}\r\n]+) ([^{}\s]+)\}\Z")
_SETUP_URL = re.compile(r"https://[^\s]+")
_RESET_TOKEN = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\Z")
_NOTIFICATION_MAX = 32768
_SETUP_TIMEOUT = 5
_SETUP_RETRY_DELAY = 0.1
_OPERATOR_GROUP = "anvil-connect-operators"


def _invalid(message: str) -> UsageError:
    return UsageError(message, code="connect_users_invalid")


def _partial(message: str, result: dict) -> manage.ManageError:
    error = manage.ManageError(message, may_have_executed=True)
    error.recovery = {key: result[key] for key in ("operation", "username", "backup", "gateway_backup", "handoff_file", "classification", "destination", "sha256", "existing_connect_sessions_revoked", "account_disabled", "account_deleted") if key in result}
    # This is selected by this module's fixed call sites. Keep child-process and
    # exception output out of the CLI receipt.
    error.recovery["recovery_hint"] = message
    return error


def _require_root() -> None:
    if os.geteuid() != 0:
        raise _invalid("Run Connect user administration with sudo on the authentication host.")


def _scalar(value: str):
    """Only unambiguous scalars from the provisioned file format are accepted."""
    if value.startswith(('"', '[', '{')) or value in {"true", "false", "null"}:
        return _json_load(value)
    if re.fullmatch(r"'([^']|'')*'", value):
        return value[1:-1].replace("''", "'")
    if value == value.strip() and re.fullmatch(r"[A-Za-z0-9_$][A-Za-z0-9_.$/@+=, -]*", value) and value.lower() not in {
        "yes", "no", "on", "off", "null", "true", "false",
    }:
        return value
    raise _invalid("Unsupported users-file YAML; use simple mappings or JSON-compatible YAML.")


def _database(raw: bytes) -> dict:
    text = raw.decode("utf-8")
    if text.lstrip().startswith("{"):
        data = _json_load(text)
    else:
        # ponytail: accept only the documented simple user-file layout. Refuse
        # YAML aliases/tags/multiline values; use a YAML library if needed later.
        data = {"users": {}}
        current = None
        user_indent = None
        field_indent = None
        group_indent = None
        groups = False
        header = False
        for line in text.splitlines():
            if not line.strip() or line.lstrip().startswith("#") or line in {"---", "..."}:
                continue
            if line == "users:" and not header:
                header = True
                continue
            match = re.fullmatch(r"( +)([a-z][a-z0-9_.-]*):(?: (.*))?", line)
            if match and header:
                indent, key, value = len(match[1]), match[2], match[3]
                if value is None and (user_indent is None or indent == user_indent):
                    if key in data["users"] or not _USER.fullmatch(key):
                        raise _invalid("Duplicate or unsupported username in users file.")
                    current = data["users"][key] = {}
                    user_indent = indent
                    field_indent = None
                    group_indent = None
                    groups = False
                    continue
                if current is not None and indent > user_indent and (field_indent is None or indent == field_indent) and key not in current:
                    field_indent = indent
                    groups = key == "groups" and value is None
                    group_indent = None
                    current[key] = [] if groups else _scalar(value or "")
                    continue
            if groups:
                match = re.fullmatch(r"( +)- (.+)", line)
                if match and len(match[1]) > field_indent and (group_indent is None or len(match[1]) == group_indent):
                    group_indent = len(match[1])
                    current["groups"].append(_scalar(match[2]))
                    continue
            raise _invalid("Unsupported users-file YAML; use simple mappings or JSON-compatible YAML.")
    if not isinstance(data, dict) or set(data) != {"users"} or not isinstance(data["users"], dict):
        raise _invalid("Expected an Authelia users mapping.")
    for name, user in data["users"].items():
        if not _USER.fullmatch(name) or not isinstance(user, dict):
            raise _invalid("Unsupported account record.")
        if set(user) - _USER_FIELDS:
            raise _invalid("Account attributes outside the simple file backend are not supported by this command.")
        if any(not isinstance(user.get(field), str) for field in ("displayname", "password", "email")):
            raise _invalid("Account requires displayname, password hash and email.")
        if not user["password"].startswith(("$argon2", "$scrypt$", "$pbkdf2", "$2", "$5$", "$6$")):
            raise _invalid("Account password must be a supported hash.")
        if "disabled" in user and type(user["disabled"]) is not bool:
            raise _invalid("Account disabled flag must be boolean.")
        if not isinstance(user.get("groups", []), list) or any(not isinstance(g, str) for g in user.get("groups", [])):
            raise _invalid("Account groups must be strings.")
        if any(not isinstance(user[field], str) for field in _USER_TEXT_FIELDS & set(user)):
            raise _invalid("Account text attributes must be strings.")
        if "address" in user and user["address"] is not None:
            raise _invalid("Account address is outside the simple file backend format.")
        if "extra" in user and (not isinstance(user["extra"], dict) or any(not isinstance(key, str) for key in user["extra"])):
            raise _invalid("Account extra attributes are outside the simple file backend format.")
    return data


def _read_users(data: dict) -> tuple[bytes, os.stat_result]:
    path = manage._safe_authelia_users_file(data)
    info = path.lstat()
    if info.st_nlink != 1:
        raise _invalid("Users file must not have hard links.")
    raw = manage._read_regular(path, _MAX_FILE)
    if raw is None:
        raise _invalid("Users file is missing; provision the Authelia file backend first.")
    return raw, info


def _exclusive(path: Path, raw: bytes, uid: int | None = None, gid: int | None = None, mode: int = 0o600) -> tuple[int, int]:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    info = os.fstat(fd)
    inode = (info.st_dev, info.st_ino)
    try:
        if uid is not None and gid is not None:
            os.fchown(fd, uid, gid)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(fd)
    except BaseException:
        _remove_owned(path, inode)
        raise
    finally:
        os.close(fd)
    return inode


def _remove_owned(path: Path, inode: tuple[int, int]) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if (info.st_dev, info.st_ino) == inode:
        path.unlink()


def _next_handoff(directory: Path, username: str, operation: str) -> Path:
    for number in range(1, 10001):
        path = directory / f"{username}-{operation}-{number:04d}.txt"
        if not os.path.lexists(path):
            return path
    raise _invalid("Handoff directory is full; remove delivered handoff files.")


def _replace_users(path: Path, raw: bytes, info: os.stat_result) -> None:
    temporary = path.with_name("." + path.name + ".users-" + secrets.token_hex(12))
    try:
        _exclusive(temporary, raw, info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


def _password_digest(binary: str, runner) -> str:
    """Generate an unknown native password and retain only its hash."""
    result = manage._run(runner, (binary, "crypto", "hash", "generate", "argon2", "--random",
                                  "--random.length", "40", "--no-confirm"), 15)
    manage._fail(result, "Authelia password generation failed")
    output = result.stdout.decode("utf-8")
    digests = re.findall(r"(?m)^Digest: (\$argon2id\$v=19\$m=\d+,t=\d+,p=\d+\$[A-Za-z0-9+/]+\$[A-Za-z0-9+/]+)\s*$", output)
    if len(re.findall(r"(?m)^Random Password: [A-Za-z0-9]{40}\s*$", output)) != 1 or len(digests) != 1:
        raise manage.ManageError("Authelia returned an unexpected password result")
    return digests[0]


def _recipient_matches(recipient: str, email: str) -> bool:
    """Accept one RFC mailbox or Authelia's pinned brace-formatted recipient."""
    addresses = getaddresses([recipient])
    if len(addresses) == 1 and parseaddr(recipient)[1] == email and addresses[0][1] == email:
        return True
    brace = _AUTHELIA_RECIPIENT.fullmatch(recipient)
    if brace is None:
        return False
    display, candidate = brace.groups()
    return display == display.strip() and "@" not in display and candidate == email and parseaddr(candidate)[1] == candidate and getaddresses([candidate]) == [("", candidate)]


def _notification_text(raw: bytes, email: str, subject: str, now: datetime, kind: str) -> str:
    text = raw.decode("utf-8").replace("\r\n", "\n")
    header = re.match(r"\ADate: (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:\.\d+)? ([+-]\d{4}) [^\n]+\nRecipient: ([^\n]+)\nSubject: " + re.escape(subject) + r"\n", text)
    if header is None or not _recipient_matches(header[3], email):
        raise _invalid("No current " + kind + " notification for this account; request a new one in Authelia first.")
    created = datetime.strptime(header[1] + " " + header[2], "%Y-%m-%d %H:%M:%S %z")
    if not 0 <= (now - created).total_seconds() < 300:
        raise _invalid(kind.capitalize() + " notification is stale; request a new one in Authelia.")
    return text


def _notification(raw: bytes, email: str, now: datetime) -> str:
    text = _notification_text(raw, email, "Confirm your identity", now, "enrollment")
    matches = _CODE.findall(text)
    if len(matches) != 1:
        raise _invalid("Enrollment notification format is not recognized.")
    return matches[0]


def _setup_url(raw: bytes, email: str, host: str, now: datetime) -> str:
    text = _notification_text(raw, email, "Reset your password", now, "password setup")
    prefix = "https://" + host + "/reset-password/step2"
    matches = [value for value in _SETUP_URL.findall(text) if value.startswith(prefix)]
    if len(matches) != 1:
        raise _invalid("Password setup notification format is not recognized.")
    value = matches[0]
    try:
        parsed = urlsplit(value)
        query = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
    except ValueError as exc:
        raise _invalid("Password setup notification format is not recognized.") from exc
    if (parsed.scheme != "https" or parsed.netloc != host or parsed.path != "/reset-password/step2"
            or parsed.fragment or len(query) != 1 or query[0][0] != "token"
            or parsed.query != "token=" + query[0][1] or not _RESET_TOKEN.fullmatch(query[0][1])):
        raise _invalid("Password setup notification format is not recognized.")
    return value


def _notification_file(auth: dict, uid: int, gid: int) -> bytes:
    notice = Path(auth["state_directory"]) / "notifications.txt"
    manage._safe_private_runtime_directory(notice.parent, uid, gid)
    info = notice.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o600:
        raise _invalid("Notification file has unsafe ownership or permissions.")
    return manage._read_regular(notice, _NOTIFICATION_MAX) or b""


def _start_password_setup(auth: dict, username: str) -> None:
    """Start the reset flow after the just-restarted loopback listener accepts connections."""
    connection = None
    try:
        endpoint = urlsplit("http://" + auth["listen"])
        if endpoint.hostname is None or endpoint.port is None or endpoint.path or endpoint.query or endpoint.fragment:
            raise ValueError("invalid listener")
        deadline = time.monotonic() + _SETUP_TIMEOUT
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ConnectionRefusedError("Authelia listener did not become ready")
            connection = http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=remaining)
            try:
                # Retrying is safe only before the POST has been sent. A failed
                # request or response is deliberately not replayed.
                connection.connect()
                break
            except ConnectionRefusedError:
                connection.close()
                connection = None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(_SETUP_RETRY_DELAY, remaining))
        if connection.sock is None:
            raise OSError("Authelia listener connection is unavailable")
        # The readiness deadline only bounds establishing a connection. Once it
        # succeeds, retain the request/response bound even if that took nearly
        # the whole readiness window.
        connection.sock.settimeout(_SETUP_TIMEOUT)
        body = json.dumps({"username": username}, separators=(",", ":")).encode()
        connection.request("POST", "/api/reset-password/identity/start", body=body, headers={
            "Content-Type": "application/json", "Host": auth["host"],
            "Origin": "https://" + auth["host"], "X-Forwarded-Proto": "https",
        })
        response = connection.getresponse()
        response.read(4096)
        if response.read(1) or response.status != 200:
            raise manage.ManageError("Authelia password setup request failed")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise manage.ManageError("Authelia password setup request failed") from exc
    finally:
        if connection is not None:
            connection.close()


def _password_setup_url(auth: dict, uid: int, gid: int, username: str, email: str) -> str:
    _start_password_setup(auth, username)
    return _setup_url(_notification_file(auth, uid, gid), email, auth["host"], datetime.now(timezone.utc))


def _password_setup_delivery(auth: dict) -> str:
    """Choose the declared notifier without reading its password material."""
    smtp = auth.get("smtp")
    if smtp is None:
        return "filesystem"
    if (not isinstance(smtp, dict) or set(smtp) != {"address", "username", "password_file", "sender"}
            or any(not isinstance(smtp[key], str) or not smtp[key] for key in smtp)):
        raise _invalid("Authelia SMTP notifier declaration is invalid.")
    return "email"


def _setup_handoff(username: str, url: str, service_home: str | None) -> bytes:
    handoff = f"Username: {username}\nSetup URL: {url}\n"
    if service_home is not None:
        handoff += f"Your services: {service_home}\n"
    return (handoff + "Open the setup URL in a new browser session and choose your password within five minutes.\n").encode()


def _remove_legacy_password_handoffs(manifest: str, username: str, destination: Path | None) -> None:
    directory = Path(manifest).parent / "handoffs"
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return
    if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise _invalid("Handoff directory has unsafe ownership or permissions.")
    for operation in ("create", "reset-password"):
        for candidate in directory.glob(username + "-" + operation + "-[0-9][0-9][0-9][0-9].txt"):
            if candidate == destination:
                continue
            candidate_info = candidate.lstat()
            if (not stat.S_ISREG(candidate_info.st_mode) or stat.S_ISLNK(candidate_info.st_mode)
                    or candidate_info.st_nlink != 1 or candidate_info.st_uid != os.geteuid()
                    or stat.S_IMODE(candidate_info.st_mode) != 0o600):
                raise _invalid("Legacy password handoff has unsafe ownership or permissions.")
            candidate.unlink()


def _grant_map(grants: list[str] | None, data: dict) -> dict[str, str] | None:
    """Turn the CLI's complete desired grant list into native human-set input."""
    if grants is None:
        return None
    if not isinstance(grants, list) or not grants or len(grants) > 64:
        raise _invalid("Provide between one and 64 --grant resource:member or resource:admin values.")
    declared = {item["rule"]["id"] for item in data["gateway"]["gateway"]["resources"] if item["rule"]["access"] == "browser"}
    result: dict[str, str] = {}
    for value in grants:
        if not isinstance(value, str) or value.count(":") != 1:
            raise _invalid("Use --grant resource:member or resource:admin.")
        resource, role = value.split(":")
        if not _RESOURCE.fullmatch(resource) or role not in _ROLE or resource not in declared or resource in result:
            raise _invalid("Grants must name unique declared browser resources and member or admin roles.")
        result[resource] = role
    return {resource: result[resource] for resource in sorted(result)}


def _service_home(data: dict, grants: dict[str, str] | None) -> str | None:
    if not grants:
        return None
    resources = {item["rule"]["id"]: item["rule"] for item in data["gateway"]["gateway"]["resources"]}
    rule = resources[next(iter(grants))]
    return "https://" + rule["host"] + rule["path_prefix"].rstrip("/") + "/_anvil-connect/home"


def _principal(issuer: str, subject: str) -> str:
    return "human:" + hashlib.sha256((issuer + "\0" + subject).encode()).hexdigest()


def _identifier_value(value: str) -> str:
    if value.startswith('"'):
        parsed = _json_load(value)
        if isinstance(parsed, str):
            return parsed
    if re.fullmatch(r"[A-Za-z0-9_.-]+", value):
        return value
    raise _invalid("Authelia opaque-identifier export is invalid.")


def _identifier_records(raw: bytes) -> list[dict[str, str]]:
    """Parse the closed all-identifiers export without trusting its YAML."""
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise _invalid("Authelia opaque-identifier export is invalid.") from exc
    records: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    header = False
    list_indent = None
    for line in lines:
        if not line or line.startswith("#") or line in {"---", "..."}:
            continue
        if line in {"identifiers:", "identifiers: []"} and not header:
            header = True
            continue
        match = re.fullmatch(r"( +)- ([a-z_]+): (.*)", line)
        if match and header:
            if list_indent is None:
                list_indent = len(match[1])
            if len(match[1]) != list_indent:
                raise _invalid("Authelia opaque-identifier export is invalid.")
            if current is not None:
                records.append(current)
            current = {match[2]: _identifier_value(match[3])}
            continue
        match = re.fullmatch(r"( +)([a-z_]+): (.*)", line)
        if match and current is not None and len(match[1]) == list_indent + 2 and match[2] not in current:
            current[match[2]] = _identifier_value(match[3])
            continue
        raise _invalid("Authelia opaque-identifier export is invalid.")
    if current is not None:
        records.append(current)
    if not header or any(set(record) != {"service", "sector_id", "username", "identifier"} for record in records):
        raise _invalid("Authelia opaque-identifier export is invalid.")
    for record in records:
        if record["service"] != "openid" or record["sector_id"] != "":
            continue
        try:
            subject = uuid.UUID(record["identifier"])
        except ValueError as exc:
            raise _invalid("Authelia opaque-identifier export is invalid.") from exc
        if subject.version != 4 or str(subject) != record["identifier"].lower() or not _USER.fullmatch(record["username"]):
            raise _invalid("Authelia opaque-identifier export is invalid.")
    return records


def _identifier_subject(raw: bytes, username: str, *, missing_ok: bool = False) -> str | None:
    """Read exactly the one OIDC identifier this account is entitled through."""
    records = _identifier_records(raw)
    matches = [record["identifier"] for record in records if record["service"] == "openid" and record["sector_id"] == "" and record["username"] == username]
    if not matches and missing_ok:
        return None
    if len(matches) != 1:
        raise _invalid("The account has no unambiguous OpenID Connect subject; sign in once or repair its Authelia identifier.")
    return str(uuid.UUID(matches[0]))


def _oidc_identifiers(data: dict, config: Path, runner, *, missing_ok: bool = False) -> list[dict[str, str]]:
    """Export bounded opaque OIDC identifiers privately, then delete the export."""
    state = Path(data["authelia"]["state_directory"])
    uid, gid = role_identity(data, "idp")
    manage._safe_private_runtime_directory(state, uid, gid)
    directory = Path(tempfile.mkdtemp(prefix=".anvil-connect-identifiers-", dir=state))
    os.chown(directory, uid, gid)
    os.chmod(directory, 0o700)
    export = directory / "identifiers.yml"
    try:
        result = manage._run(runner, (data["components"]["authelia"], "storage", "user", "identifiers", "export", "--file", str(export), "--config", str(config), "--config.experimental.filters", "template"), 15, manage._role_service_identity(data, "idp"))
        if (missing_ok and result.returncode == 1 and result.stdout == b""
                and result.stderr.splitlines()[:1] == [b"Error: no data to export"]):
            return []
        manage._fail(result, "Authelia opaque-identifier export failed")
        info = export.lstat()
        if (not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != uid or info.st_gid != gid):
            raise _invalid("Authelia opaque-identifier export has unsafe ownership or permissions.")
        raw = manage._read_regular(export, _MAX_FILE)
        if raw is None:
            raise _invalid("Authelia opaque-identifier export is unavailable.")
        return _identifier_records(raw)
    finally:
        try:
            export.unlink()
        except FileNotFoundError:
            pass
        try:
            directory.rmdir()
        except FileNotFoundError:
            pass


def _oidc_subject(data: dict, config: Path, username: str, runner, *, missing_ok: bool = False) -> str | None:
    """Read exactly the one OIDC subject without retaining the PII-bearing export."""
    state = Path(data["authelia"]["state_directory"])
    if missing_ok and not os.path.lexists(state / "authelia.sqlite3"):
        return None
    records = _oidc_identifiers(data, config, runner, missing_ok=missing_ok)
    matches = [row["identifier"] for row in records if row["service"] == "openid" and row["sector_id"] == "" and row["username"] == username]
    if not matches and missing_ok:
        return None
    if len(matches) != 1:
        raise _invalid("The account has no unambiguous OpenID Connect subject; sign in once or repair its Authelia identifier.")
    return str(uuid.UUID(matches[0]))


def _human_set(data: dict, manifest: str, username: str, subject: str, grants: dict[str, str], runner) -> dict:
    """Use the pinned same-user native admin socket; never touch Connect storage."""
    return _human_admin(data, manifest, {"operation": "human-set", "username": username, "subject": subject,
                                       "resources": list(grants), "application_roles": grants}, runner)


def _prepare_user_memory(data, username, subject, account, grants):
    from . import user_memory
    # Deny first while native authority rotates the account generation.
    governed = "policy" in data["memory"]
    principal = _principal(data["gateway"]["oidc"]["issuer"], subject) if governed else None
    if governed:
        enrolled, revision = user_memory.governed_enrollment(data, subject)
    try:
        if governed:
            user_memory.quarantine_projection(data, principal)
            if not enrolled:
                return None
        else:
            user_memory.quarantine(data, subject)
        prepared = user_memory.provision(data, username, subject, publish=False,
            admin=("admins" in account["groups"] or (grants or {}).get("hindsight-ui") == "admin"))
        if governed:
            prepared["expected_revision"] = revision
        return prepared
    except Exception:
        if not governed:
            raise
        raise _partial("Memory preparation may have changed bank access; inspect policy and receipts "
                       "and the compatibility view before retrying.", {"username": username}) from None


def _set_user_access(data, manifest, username, subject, account, grants, runner, result, reenroll=False):
    prepared = _prepare_user_memory(data, username, subject, account, grants) if "memory" in data else None
    if prepared is None and "policy" in data.get("memory", {}):
        if reenroll:
            raise _partial("Personal memory is not enrolled. The compatibility view may have changed; inspect policy and receipts before using the owner memory bank create command.", result)
        result["memory"] = {"enrolled": False}
    if grants is not None or "router" in data.get("memory", {}) or "policy" in data.get("memory", {}):
        try:
            _human_set(data, manifest, username, subject, grants or {}, runner)
        except Exception:
            if "policy" not in data.get("memory", {}):
                raise
            raise _partial("Account or memory access may have changed; inspect native access, policy and "
                           "receipts before retrying.", result) from None
    if prepared is not None:
        from . import user_memory
        # Projection quarantine and native account changes precede publication.
        # A pre-dispatch refusal here does not undo those earlier writes.
        try:
            fence = (_memory_identity_fence(data, manifest, username, prepared["principal"], runner)
                     if "policy" in data["memory"] else None)
            result["memory"] = user_memory.publish_grant(data, prepared, fence=fence,
                expected_revision=prepared.get("expected_revision"), reenroll=reenroll)
        except Exception:
            if "policy" not in data["memory"]:
                raise
            raise _partial("Account access may have changed. If the identity changed or memory publication failed, "
                           "inspect native access, policy and receipts before retrying.", result) from None
        if "router" in data["memory"]:
            from .user_memory_key import provision
            try:
                result["memory"]["api_key"] = provision(data, manifest, username, subject, apply=True, runner=runner)
            except Exception as exc:
                raise _partial("Bank access is ready, but key setup is incomplete; retry users memory-key for this account without rerunning users memory.", result) from exc


def _memory_identity_fence(data, manifest, username, principal, runner):
    _, fence = _memory_identity(data, manifest, username, principal, runner)
    return fence


def _memory_identity(data, manifest, username, principal, runner):
    from .user_memory_key import validate_identity
    operators = data["gateway"]["gateway"].get("browser_administration", {}).get("operators", [])
    operation = "operator-inspect" if principal in operators else "human-inspect"
    native = _human_admin_read(data, manifest, {"operation": operation, "principal": principal}, runner)
    human = native.get("human", {})
    if type(human) is not dict:
        raise manage.ManageError("Enabled native account identity is required for memory access")
    generation = human.get("generation")
    if (native.get("operation") != operation or native.get("found") is not True
            or human.get("id") != principal or human.get("username") != username
            or human.get("disabled") is not False or human.get("deletion_request")
            or type(generation) is not int or not 1 <= generation < 2**64):
        raise manage.ManageError("Enabled native account identity is required for memory access")
    identity = _human_admin_read(data, manifest, {"operation": "human-router-identity", "principal": principal,
                                                   "expected_generation": generation}, runner)
    if (identity.get("operation") != "human-router-identity" or identity.get("principal") != principal
            or identity.get("generation") != generation):
        raise manage.ManageError("Native router identity changed")
    validate_identity(principal, str(generation), identity.get("epoch"))
    return generation, identity["epoch"]


def _human_admin(data: dict, manifest: str, payload: dict, runner) -> dict:
    if "memory" in data and payload.get("operation") == "human-suspend":
        from .user_memory import quarantine
        if "policy" in data["memory"]:
            from ..memory.lifecycle import current_revision
            try:
                revision = current_revision(data["memory"])
                principal = _principal(data["gateway"]["oidc"]["issuer"], payload["subject"])
                operators = data["gateway"].get("gateway", {}).get("browser_administration", {}).get("operators", [])
                operation = "operator-inspect" if principal in operators else "human-inspect"
                inspected = _human_admin_read(data, manifest,
                    {"operation": operation, "principal": principal}, runner)
                if (type(inspected) is not dict or inspected.get("operation") != operation
                        or type(inspected.get("found")) is not bool
                        or (inspected["found"] and (type(inspected.get("human")) is not dict
                            or inspected["human"].get("id") != principal
                            or type(inspected["human"].get("generation")) is not int
                            or inspected["human"]["generation"] < 1))):
                    raise ValueError("invalid native identity")
            except Exception:
                raise manage.ManageError("Native account identity is unavailable; suspension is held.") from None
            quarantine(data, payload["subject"], allow_unenrolled=True, expected_revision=revision)
        else:
            quarantine(data, payload["subject"])
    state = Path(data["gateway"]["state_directory"])
    uid, gid = role_identity(data, "gateway")
    manage._safe_private_runtime_directory(state, uid, gid)
    request = state / (".anvil-connect-human-" + secrets.token_hex(12) + ".json")
    inode = _exclusive(request, (json.dumps({**payload, "issuer": data["gateway"]["oidc"]["issuer"]}) + "\n").encode(), uid, gid)
    try:
        return manage.admin(manifest, request_path=request, apply=True, runner=runner)
    finally:
        _remove_owned(request, inode)


def _human_admin_read(data: dict, manifest: str, payload: dict, runner) -> dict:
    """Read one closed native human response through a gateway-owned output file."""
    governed_quarantined = False
    if "memory" in data and payload.get("operation") in {"human-delete-prepare", "human-delete-prepare-absent"}:
        if "policy" in data["memory"]:
            from ..memory.lifecycle import current_revision
            try:
                revision = current_revision(data["memory"])
            except Exception:
                raise manage.ManageError("Memory access is unavailable; deletion is held.") from None
            inspected = _human_admin_read(data, manifest,
                {"operation": "human-inspect", "principal": payload["principal"]}, runner)
            if type(inspected) is not dict:
                raise manage.ManageError("Native account identity changed; deletion is held.")
            if payload["operation"] == "human-delete-prepare":
                human = inspected.get("human", {})
                if (inspected.get("operation") != "human-inspect" or inspected.get("found") is not True
                        or type(human) is not dict or human.get("id") != payload["principal"]
                        or type(human.get("generation")) is not int
                        or human["generation"] != payload.get("expected_generation")):
                    raise manage.ManageError("Native account identity changed; deletion is held.")
            elif inspected.get("operation") != "human-inspect" or inspected.get("found") is not False:
                raise manage.ManageError("Native account identity changed; deletion is held.")
        from .user_memory import quarantine_principal
        if "policy" in data["memory"]:
            quarantine_principal(data, payload["principal"], allow_unenrolled=True, expected_revision=revision)
            governed_quarantined = True
        else:
            quarantine_principal(data, payload["principal"])
    try:
        response = _human_admin_read_native(data, manifest, payload, runner)
        if governed_quarantined:
            from .user_delete import _deletion
            if type(response) is not dict or response.get("operation") != payload["operation"]:
                raise ValueError("invalid deletion response")
            deletion = _deletion(response.get("deletion"))
            if (deletion["request_id"] != payload["request_id"] or deletion["principal"] != payload["principal"]
                    or deletion["complete"] or (payload["operation"] == "human-delete-prepare-absent"
                        and (deletion["username"] != payload["username"] or deletion["generation"] != 2))):
                raise ValueError("invalid deletion response")
        return response
    except Exception:
        if governed_quarantined:
            raise _partial("Memory access was withdrawn, but deletion preparation may not have completed; "
                           "inspect native account state, policy and receipts before retrying.", {}) from None
        raise


def _human_admin_read_native(data: dict, manifest: str, payload: dict, runner) -> dict:
    state = Path(data["gateway"]["state_directory"])
    uid, gid = role_identity(data, "gateway")
    manage._safe_private_runtime_directory(state, uid, gid)
    request = state / (".anvil-connect-human-" + secrets.token_hex(12) + ".json")
    inode = _exclusive(request, (json.dumps(payload, sort_keys=True) + "\n").encode(), uid, gid)
    directory = Path(tempfile.mkdtemp(prefix=".anvil-connect-human-output-", dir=state))
    output = directory / "response.json"
    try:
        os.chown(directory, uid, gid)
        os.chmod(directory, 0o700)
        manage.admin(manifest, request_path=request, output_path=output, apply=True, runner=runner)
        info = output.lstat()
        if (not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != uid or info.st_gid != gid):
            raise _invalid("Native human response is unavailable.")
        raw = manage._read_regular(output, 32 * 1024)
        if raw is None:
            raise _invalid("Native human response is unavailable.")
        return manage._strict_json(raw, "Native human response is invalid")
    finally:
        _remove_owned(request, inode)
        try:
            output.unlink()
        except FileNotFoundError:
            pass
        try:
            directory.rmdir()
        except FileNotFoundError:
            pass


def _operator_usernames(data: dict, manifest: str, users: dict, runner) -> set[str]:
    """Resolve the exact enabled browser administrators without exposing identities."""
    administration = data["gateway"]["gateway"].get("browser_administration")
    enabled_clients = [client for client in data["authelia"].get("additional_oidc_clients", [])
                       if client.get("groups_scope") is True]
    if not enabled_clients:
        return set()
    if not isinstance(administration, dict):
        return set()
    resource = administration["browser_resource"]
    result: set[str] = set()
    for principal in administration["operators"]:
        response = _human_admin_read(data, manifest, {"operation": "operator-inspect", "principal": principal}, runner)
        if response.get("operation") != "operator-inspect" or type(response.get("found")) is not bool:
            raise _invalid("Native Connect operator inspection is invalid.")
        if response["found"] is False:
            continue
        human = response.get("human")
        if not isinstance(human, dict) or human.get("id") != principal or type(human.get("generation")) is not int or human["generation"] <= 0:
            raise _invalid("Native Connect operator inspection is invalid.")
        username = human.get("username")
        resources = human.get("resources")
        if (human.get("disabled") is not False or human.get("deletion_request") not in (None, "")
                or not isinstance(username, str) or _USER.fullmatch(username) is None
                or not isinstance(resources, list) or any(not isinstance(item, str) for item in resources)
                or resource not in resources):
            continue
        account = users.get(username)
        if account is None or account.get("disabled", False) is True:
            continue
        if username in result:
            raise _invalid("Configured Connect operators do not resolve to unique accounts.")
        result.add(username)
    return result


def _operator_group_changes(users: dict, desired: set[str]) -> tuple[dict, int, int]:
    updated = json.loads(json.dumps({"users": users}))["users"]
    additions = removals = 0
    for username, account in updated.items():
        groups = account.setdefault("groups", [])
        if len(groups) != len(set(groups)):
            raise _invalid("Account groups must be unique before operator reconciliation.")
        present = _OPERATOR_GROUP in groups
        wanted = username in desired
        if present == wanted:
            continue
        if wanted:
            groups.append(_OPERATOR_GROUP)
            additions += 1
        else:
            account["groups"] = [group for group in groups if group != _OPERATOR_GROUP]
            removals += 1
    return updated, additions, removals


def sync_operators(manifest: str = DEFAULT_MANIFEST, *, apply: bool = False, runner=None,
                   unit_root: Path = Path("/etc/systemd/system")) -> dict:
    """Project current Connect browser administrators into one Authelia group."""
    _require_root()
    _path(manifest)
    data = read_manifest(manifest)
    opt_in = any(client.get("groups_scope") is True for client in data["authelia"].get("additional_oidc_clients", []))
    result = {"schema": "anvil-connect.operator-group/v1", "group": _OPERATOR_GROUP,
              "enabled": opt_in, "applied": False, "changed": False,
              "eligible_operators": 0, "additions": 0, "removals": 0}
    if not opt_in:
        return result
    manage._safe_authelia_users_file(data, writable=True)
    raw, info = _read_users(data)
    database = _database(raw)
    desired = _operator_usernames(data, manifest, database["users"], runner)
    updated, additions, removals = _operator_group_changes(database["users"], desired)
    result.update(eligible_operators=len(desired), additions=additions, removals=removals,
                  changed=bool(additions or removals))
    if not apply or not result["changed"]:
        return result
    root = Path(data["config_root"])
    path = Path(data["authelia"]["users_file"])
    binary = data["components"]["authelia"]
    with manage._deployment_lock(root):
        manage._require_no_authelia_upgrade(root)
        manage._verify_owned_tree(root)
        config = root / "authelia/configuration.yml"
        if manage._read_regular(config, _MAX_FILE) != _authelia(data).encode():
            raise _invalid("Authelia configuration differs from this declaration; reconcile it before operator reconciliation.")
        if manage._digest(Path(binary)) != manage._component_lock()["authelia"]:
            raise _invalid("Authelia executable does not match the pinned component.")
        source = manage._read_unit(root / "systemd" / _UNIT)
        if source is None or manage._unit_exec_path(source) != Path(binary):
            raise _invalid("Authelia unit does not match its declared executable.")
        manage._verify_unit(unit_root, _UNIT, source)
        manage._unit_metadata(runner, unit_root, (_UNIT,), present=True)
        latest, latest_info = _read_users(data)
        if latest != raw:
            raise _invalid("Users file changed during operator reconciliation; retry the command.")
        # Re-read native authority immediately before mutation. The periodic
        # worker converges a later authority change without inventing a hook
        # across the gateway and identity-provider ownership boundary.
        latest_database = _database(latest)
        latest_desired = _operator_usernames(data, manifest, latest_database["users"], runner)
        if latest_desired != desired:
            raise _invalid("Connect operator authority changed during reconciliation; retry the command.")
        latest_updated, latest_additions, latest_removals = _operator_group_changes(latest_database["users"], desired)
        if (latest_additions, latest_removals) != (additions, removals):
            raise _invalid("Operator group membership changed during reconciliation; retry the command.")
        active, _ = manage._unit_state(runner, _UNIT)
        stopped = False
        replaced = False
        try:
            if active:
                stopped = True
                manage._action(runner, (manage._SYSTEMCTL, "stop", _UNIT), 30, "Authelia stop failed")
            if manage._unit_state(runner, _UNIT)[0]:
                raise manage.ManageError("Authelia is still active")
            final_raw, latest_info = _read_users(data)
            if final_raw != raw:
                raise _invalid("Users file changed during operator reconciliation; retry the command.")
            from .user_backup import snapshot
            result["backup"] = snapshot(data, manifest, users_raw=raw)
            payload = json.dumps({"users": latest_updated}, indent=2, ensure_ascii=True).encode() + b"\n"
            _replace_users(path, payload, latest_info)
            replaced = True
            result["applied"] = True
        except BaseException as exc:
            if stopped or replaced:
                raise _partial("Operator group reconciliation may have partially completed; inspect the retained backup.", result) from exc
            raise
        finally:
            if stopped:
                try:
                    manage._action(runner, (manage._SYSTEMCTL, "start", _UNIT), 30, "Authelia restart failed")
                    if not manage._unit_state(runner, _UNIT)[0]:
                        raise manage.ManageError("Authelia did not become active", may_have_executed=True)
                except BaseException as exc:
                    try:
                        manage._action(runner, (manage._SYSTEMCTL, "stop", _UNIT), 30, "Authelia recovery stop failed")
                        if manage._unit_state(runner, _UNIT)[0]:
                            raise manage.ManageError("Authelia recovery did not stop")
                        if replaced:
                            _replace_users(path, raw, info)
                        manage._action(runner, (manage._SYSTEMCTL, "start", _UNIT), 30, "Authelia recovery start failed")
                        if not manage._unit_state(runner, _UNIT)[0]:
                            raise manage.ManageError("Authelia recovery did not become active")
                    except BaseException as recovery_error:
                        raise _partial("Operator group recovery failed; inspect the retained backup.", result) from recovery_error
                    raise _partial("Operator group reconciliation rolled back after Authelia restart failed.", result) from exc
    return result


def operate(manifest: str, operation: str, username: str | None, *, email: str | None = None, role: str | None = None,
            output: str | None = None, grants: list[str] | None = None, apply: bool = False, runner=None,
            unit_root: Path = Path("/etc/systemd/system"), include_gateway: bool = False) -> dict:
    _require_root()
    if operation == "memory-key":
        from .user_memory_key import operate as memory_key
        return memory_key(manifest, username, apply=apply, runner=runner)
    if operation not in {"create", "access", "memory", "suspend", "delete", "reset-password", "reset-mfa", "code", "backup"}:
        raise _invalid("Unsupported account operation.")
    if operation == "backup" and username is not None:
        raise _invalid("Authentication backup includes all accounts; omit the username.")
    if include_gateway and operation != "backup":
        raise _invalid("--include-gateway is only accepted for authentication backup.")
    if operation != "backup" and (not isinstance(username, str) or not _USER.fullmatch(username)):
        raise _invalid("Use a lowercase username containing letters, digits, dots, underscores or hyphens.")
    if operation == "create":
        if not isinstance(email, str) or not re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}", email):
            raise _invalid("Account creation requires a valid --email for Authelia identity verification.")
        role = role or "member"
        if role not in _ROLE:
            raise _invalid("Choose --role member or --role admin.")
    elif email is not None:
        raise _invalid("--email is only accepted for account creation.")
    elif role is not None:
        raise _invalid("--role is only accepted for account creation; resets preserve existing groups.")
    if operation not in {"create", "reset-password", "code"} and output is not None:
        raise _invalid("This operation does not produce a credential handoff file.")
    if operation == "delete":
        if grants is not None:
            raise _invalid("--grant is only accepted for account creation or access provisioning.")
        if include_gateway:
            raise _invalid("--include-gateway is not supported for permanent account deletion.")
        from .user_delete import delete
        return delete(manifest, username, apply=apply, runner=runner, unit_root=unit_root)
    _path(manifest)
    data = read_manifest(manifest)
    if operation == "memory" and "memory" not in data:
        raise _invalid("User memory is not declared in this Connect deployment.")
    auth = data["authelia"]
    delivery = _password_setup_delivery(auth)
    passkey_login = auth.get("webauthn", {}).get("enable_passkey_login") is True
    passkey_uv_two_factors = passkey_login and auth.get("webauthn", {}).get("experimental_enable_passkey_uv_two_factors") is True
    if operation in {"create", "reset-password"}:
        manage._safe_authelia_users_file(data, writable=True)
    uid, gid = role_identity(data, "idp")
    path, root = Path(auth["users_file"]), Path(data["config_root"])
    raw, info = _read_users(data)
    database = _database(raw)
    users = database["users"]
    if operation != "backup" and (operation == "create") == (username in users):
        raise _invalid("Account already exists; use reset-password." if operation == "create" else "Account does not exist.")
    if operation == "create" and any(u["email"].casefold() == email.casefold() for u in users.values()):
        raise _invalid("Email is already assigned to another account.")
    if operation not in {"create", "backup", "access", "suspend", "delete"} and users[username].get("disabled", False):
        raise _invalid("Account is disabled; this command does not enable accounts or grant access.")
    grant_map = _grant_map(grants, data)
    if operation not in {"create", "access"} and grant_map is not None:
        raise _invalid("--grant is only accepted for account creation or access provisioning.")
    if operation == "access" and grant_map is None:
        raise _invalid("Access provisioning requires at least one --grant.")
    uses_handoff = delivery == "filesystem" and operation in {"create", "reset-password", "code"}
    if output is not None and not uses_handoff:
        raise _invalid("Configured SMTP delivery does not produce a credential handoff file.")
    destination = (_path(output) if output else _next_handoff(Path(manifest).parent / "handoffs", username or "all", operation)) if uses_handoff else None
    result = {"operation": operation, "username": username, "applied": False,
              "grants_changed": False, "existing_connect_sessions_revoked": False,
              "authelia_restart_if_active": operation not in {"code", "access", "memory"}, "classification": "restricted-authentication"}
    if grant_map is not None:
        result["resources"] = list(grant_map)
        result["application_roles"] = grant_map
    if operation == "create":
        result["role"] = role
        result["groups"] = ["admins" if role == "admin" else "members"]
    if operation in {"create", "reset-password"}:
        result["password_setup_required"] = True
        result["initial_password_saved"] = False
        result["password_setup_delivery"] = delivery
    if operation == "access":
        result["impact"] = "Replaces the complete browser grant list and enables the account; invalidates existing Connect browser and terminal credentials. Resuming a suspended account briefly restarts Authelia."
        result["authelia_restart_if_active"] = users[username].get("disabled", False)
    if operation not in {"code", "access", "memory"}:
        result["impact"] = "If active, briefly stops Authelia and clears its in-memory sessions; existing Connect sessions and API keys are not revoked."
        result["backup_directory"] = str(Path(manifest).parent / "backups")
    if operation in {"create", "reset-password"}:
        if delivery == "email":
            result["impact"] = "Requires active Authelia, stores only an unknown password hash, and requests a password setup email after Authelia resumes. Authelia accepts reset requests without confirming email delivery."
        else:
            result["impact"] = "Requires active Authelia, stores only an unknown password hash, and writes a private five-minute password setup link after Authelia resumes."
        if operation == "reset-password":
            result["impact"] += " Registered factors are preserved."
            if passkey_uv_two_factors:
                result["impact"] += " A registered qualifying passkey can continue passwordless sign-in."
            result["impact"] += " Choose a new password before password sign-in. Invalidates existing Connect browser sessions, pending login transactions, and human-approved terminal credentials."
    if operation == "code" and delivery == "email":
        result["code_delivery"] = "email"
        result["impact"] = "Authelia sends enrollment codes and password setup links directly to the account email; this command does not copy them to a handoff file."
    if operation in {"suspend", "delete"}:
        result["impact"] = "Disables sign-in and invalidates Connect browser and human-approved terminal credentials. Briefly restarts Authelia if active. Separately issued API keys and application data remain unchanged."
        result["account_disabled"] = False
        result["account_deleted"] = False
        if operation == "delete":
            result["impact"] += " Removes the account and registered factors; retained OIDC identifiers reserve the username. Backups and disabled authority history remain."
    if operation == "memory":
        if users[username].get("disabled", False):
            raise _invalid("Memory provisioning does not enable suspended accounts.")
        result["impact"] = "Creates and protects the personal memory bank, verifies shared grants, preserves browser access, and invalidates existing Connect browser and terminal credentials. No Authelia restart."
    if include_gateway:
        result["include_gateway"] = True
        result["impact"] += " Then briefly stops only the native gateway for a sequential authority backup and restores its prior running state."
    if destination is not None:
        result["handoff_file"] = str(destination)
    if not apply:
        result["preview"] = (
            "Preview only. No account was created and no password setup email was sent. "
            "Run again with --confirm to apply."
            if operation == "create" else
            "Preview only. No password changed or email was sent. Run again with --confirm to apply."
            if operation == "reset-password" else
            "Preview only. No changes were made. Run again with --confirm to apply."
        )
        return result
    if operation in {"access", "memory"} and not users[username].get("disabled", False):
        with manage._deployment_lock(root):
            manage._require_no_authelia_upgrade(root)
            # Do not re-enable a human after a concurrent suspension/deletion.
            latest, _ = _read_users(data)
            if latest != raw:
                raise _invalid("Users file changed during preparation; retry the command.")
            config = root / "authelia/configuration.yml"
            manage._verify_owned_tree(root)
            if manage._read_regular(config, _MAX_FILE) != _authelia(data).encode():
                raise _invalid("Authelia configuration differs from this declaration; reconcile it before user administration.")
            if manage._digest(Path(data["components"]["authelia"])) != manage._component_lock()["authelia"]:
                raise _invalid("Authelia executable does not match the pinned component.")
            subject = _oidc_subject(data, config, username, runner)
            if operation == "memory":
                principal = _principal(data["gateway"]["oidc"]["issuer"], subject)
                operators = data["gateway"]["gateway"].get("browser_administration", {}).get("operators", [])
                inspection = "operator-inspect" if principal in operators else "human-inspect"
                native = _human_admin_read(data, manifest, {"operation": inspection, "principal": principal}, runner)
                human = native.get("human", {})
                if (native.get("operation") != inspection or native.get("found") is not True or human.get("id") != principal
                        or human.get("username") != username or type(human.get("disabled")) is not bool
                        or type(human.get("resources")) is not list
                        or type(human.get("application_roles")) is not dict
                        or set(human["resources"]) != set(human["application_roles"])):
                    raise _invalid("Current Connect account grants could not be verified; use users access with the intended grants.")
                if human["disabled"]:
                    raise _invalid("Account is disabled; this command does not enable accounts or grant access.")
                grant_map = _grant_map([resource + ":" + role for resource, role in human["application_roles"].items()], data)
            _set_user_access(data, manifest, username, subject, users[username], grant_map, runner, result, operation == "memory")
        return {**result, "applied": True, "grants_changed": operation == "access", "existing_connect_sessions_revoked": True,
                "principal": _principal(data["gateway"]["oidc"]["issuer"], subject)}
    with manage._deployment_lock(root):
        manage._require_no_authelia_upgrade(root)
        manage._verify_owned_tree(root)
        config = root / "authelia/configuration.yml"
        if manage._read_regular(config, _MAX_FILE) != _authelia(data).encode():
            raise _invalid("Authelia configuration differs from this declaration; reconcile it before user administration.")
        binary = data["components"]["authelia"]
        if manage._digest(Path(binary)) != manage._component_lock()["authelia"]:
            raise _invalid("Authelia executable does not match the pinned component.")
        if operation == "create" and _oidc_subject(data, config, username, runner, missing_ok=True) is not None:
            raise _invalid("Username has a retained OpenID identifier; use a new username, or use users access to resume an existing suspended account.")
        if destination is not None:
            if output is None:
                manage._safe_root_ancestors(destination.parent)
                destination.parent.mkdir(mode=0o700, exist_ok=True)
            manage._safe_root_ancestors(destination)
            if any((ancestor / ".git").exists() for ancestor in destination.parents):
                raise _invalid("Credential handoff files must be outside Git workspaces.")
            parent = destination.parent.stat()
            if parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) != 0o700:
                raise _invalid("Handoff directory must be root-owned with mode 0700.")
            if os.path.lexists(destination):
                raise _invalid("Handoff output already exists; select a new file.")
        if operation == "code":
            if delivery == "email":
                return {**result, "applied": True}
            notice = _notification_file(auth, uid, gid)
            now = datetime.now(timezone.utc)
            try:
                handoff = (_notification(notice, users[username]["email"], now) + "\n").encode()
                kind = "enrollment-code"
            except UsageError:
                handoff = ("Username: " + username + "\nSetup URL: " + _setup_url(notice, users[username]["email"], auth["host"], now) + "\n").encode()
                kind = "password-setup"
            _exclusive(destination, handoff)
            return {**result, "applied": True, "handoff_kind": kind}
        resume_memory = None
        resume_subject = None
        if operation == "access" and "memory" in data:
            # Bank I/O must finish before the global identity-provider stop.
            resume_subject = _oidc_subject(data, config, username, runner)
            resume_memory = _prepare_user_memory(data, username, resume_subject, users[username], grant_map)
        try:
            source = manage._read_unit(root / "systemd" / _UNIT)
            if source is None or manage._unit_exec_path(source) != Path(binary):
                raise _invalid("Authelia unit does not match its declared executable.")
            manage._verify_unit(unit_root, _UNIT, source)
            manage._unit_metadata(runner, unit_root, (_UNIT,), present=True)
            active, _ = manage._unit_state(runner, _UNIT)
            result["authelia_was_active"] = active
            result["restarted"] = False
            if operation in {"create", "reset-password"} and not active:
                raise _invalid("Authelia must be active to issue a password setup link.")
            digest = _password_digest(binary, runner) if operation in {"create", "reset-password"} else None
        except Exception:
            if operation == "access" and "policy" in data.get("memory", {}):
                raise _partial("Memory preparation may have changed bank access; inspect policy and receipts "
                               "and the compatibility view before retrying.", result) from None
            raise
        changed = False
        replaced = False
        stopped = False
        handoff_inode = None
        identity_attempted = False
        oidc_subject = None
        try:
            if active:
                stopped = True
                manage._action(runner, (manage._SYSTEMCTL, "stop", _UNIT), 30, "Authelia stop failed")
            if manage._unit_state(runner, _UNIT)[0]:
                raise manage.ManageError("Authelia is still active")
            # Read again after stopping the writer. Never overwrite a concurrent
            # self-service password change using the earlier preview snapshot.
            latest, info = _read_users(data)
            if latest != raw:
                raise _invalid("Users file changed during preparation; retry the command.")
            from .user_backup import snapshot
            result["backup"] = snapshot(data, manifest, users_raw=raw)
            if operation == "backup":
                pass
            elif operation in {"suspend", "delete", "access"}:
                subject = _oidc_subject(data, config, username, runner, missing_ok=operation != "access")
                if subject is not None:
                    changed = True
                    if operation == "access":
                        if resume_subject is not None and subject != resume_subject:
                            raise _invalid("Account identity changed during bank preparation; retry.")
                        _human_set(data, manifest, username, subject, grant_map, runner)
                    else:
                        _human_admin(data, manifest, {"operation": "human-suspend", "subject": subject}, runner)
                    result["existing_connect_sessions_revoked"] = True
                    result["principal"] = _principal(data["gateway"]["oidc"]["issuer"], subject)
                changed = True
                users[username]["disabled"] = operation != "access"
                _replace_users(path, (json.dumps(database, indent=2, ensure_ascii=True) + "\n").encode(), info)
                result["account_disabled"] = operation != "access"
                result["grants_changed"] = operation == "access"
            if operation in {"reset-mfa", "delete"}:
                identity = manage._role_service_identity(data, "idp")
                for factor, extra in (("webauthn", ("--all",)), ("totp", ())):
                    changed = True
                    deletion = manage._run(runner, (binary, "storage", "user", factor, "delete", username, *extra,
                                                  "--config", str(config), "--config.experimental.filters", "template"),
                                           15, identity)
                    # The pinned provider reports an absent TOTP as an error;
                    # accept only that exact condition, never an arbitrary failure.
                    missing = f"Error: failed to delete TOTP configuration for user '{username}': no TOTP configuration for user"
                    first_line = deletion.stderr.decode("utf-8", "replace").splitlines()[:1]
                    if not (factor == "totp" and deletion.returncode == 1 and first_line == [missing]):
                        manage._fail(deletion, "Authelia factor reset failed")
                if operation == "delete":
                    del users[username]
                    _replace_users(path, (json.dumps(database, indent=2, ensure_ascii=True) + "\n").encode(), info)
                    result["account_deleted"] = True
            elif operation in {"create", "reset-password"}:
                if operation == "create":
                    users[username] = {"displayname": username, "email": email, "groups": result["groups"], "disabled": False}
                users[username]["password"] = digest
                changed = True
                replaced = True
                _replace_users(path, (json.dumps(database, indent=2, ensure_ascii=True) + "\n").encode(), info)
                if operation == "reset-password":
                    subject = _oidc_subject(data, config, username, runner, missing_ok=True)
                    if subject is not None:
                        _human_admin(data, manifest, {"operation": "human-revoke-sessions", "subject": subject}, runner)
                        result["existing_connect_sessions_revoked"] = True
                        result["principal"] = _principal(data["gateway"]["oidc"]["issuer"], subject)
                if operation == "create" and (grant_map is not None or "memory" in data):
                    oidc_subject = str(uuid.uuid4())
                    identity_attempted = True
                    manage._action(runner, (binary, "storage", "user", "identifiers", "add", username,
                                           "--identifier", oidc_subject, "--service", "openid", "--sector", "",
                                           "--config", str(config), "--config.experimental.filters", "template"),
                                   15, "Authelia OpenID Connect identifier provisioning failed", manage._role_service_identity(data, "idp"))
            result["applied"] = True
        except BaseException as exc:
            if replaced and not identity_attempted:
                try:
                    _replace_users(path, raw, info)
                    if handoff_inode is not None:
                        _remove_owned(destination, handoff_inode)
                    replaced = False
                except BaseException as rollback_error:
                    raise _partial("Account rollback failed; inspect the retained backup and account state.", result) from rollback_error
            if operation == "access" and "policy" in data.get("memory", {}):
                raise _partial("Account or memory access may have changed; inspect native account state, policy "
                               "and receipts and the compatibility view before retrying.", result) from None
            if changed or stopped or "backup" in result:
                raise _partial("User operation may have partially completed; inspect the retained backup and account state.", result) from exc
            raise
        finally:
            if stopped:
                try:
                    manage._action(runner, (manage._SYSTEMCTL, "start", _UNIT), 30, "Authelia restart failed")
                    if not manage._unit_state(runner, _UNIT)[0]:
                        raise manage.ManageError("Authelia did not become active", may_have_executed=True)
                    result["restarted"] = True
                except BaseException as exc:
                    try:
                        manage._action(runner, (manage._SYSTEMCTL, "stop", _UNIT), 30, "Authelia recovery stop failed")
                        if replaced and not identity_attempted:
                            _replace_users(path, raw, info)
                            if handoff_inode is not None:
                                _remove_owned(destination, handoff_inode)
                        manage._action(runner, (manage._SYSTEMCTL, "start", _UNIT), 30, "Authelia recovery start failed")
                        if not manage._unit_state(runner, _UNIT)[0]:
                            raise manage.ManageError("Authelia recovery did not become active")
                    except BaseException as recovery_error:
                        raise _partial("Authelia recovery failed; inspect service health and the retained backup.", result) from recovery_error
                    if operation in {"suspend", "delete", "access"}:
                        raise _partial("Authelia activation failed; account changes were retained and restart completed. Inspect the retained backup and account state.", result) from exc
                    if identity_attempted:
                        raise _partial("Authelia activation failed after account and OpenID Connect identity provisioning; restart completed. Inspect the retained backup before retrying.", result) from exc
                    raise _partial("Authelia activation failed; password replacement was rolled back and restart completed. Inspect the retained backup before retrying.", result) from exc
        if resume_memory is not None:
            try:
                from . import user_memory
                fence = _memory_identity_fence(data, manifest, username, resume_memory["principal"], runner) if "policy" in data["memory"] else None
                result["memory"] = user_memory.publish_grant(data, resume_memory, fence=fence,
                    expected_revision=resume_memory.get("expected_revision"), reenroll=True)
            except BaseException as exc:
                if "policy" in data["memory"]:
                    raise _partial("Account access changed, but memory publication may be uncertain; inspect native "
                                   "access, policy and receipts before retrying.", result) from None
                raise _partial("Account access changed, but memory remains closed; use users memory to finish provisioning.", result) from exc
            if "router" in data["memory"]:
                from .user_memory_key import provision
                try:
                    result["memory"]["api_key"] = provision(data, manifest, username, resume_subject, apply=True, runner=runner)
                except BaseException as exc:
                    if "policy" in data["memory"]:
                        raise _partial("Bank access is ready, but key setup is incomplete; retry users memory-key "
                                       "for this account without rerunning users memory.", result) from None
                    raise _partial("Account access changed, but memory remains closed; use users memory to finish provisioning.", result) from exc
        if operation in {"create", "reset-password"}:
            try:
                if delivery == "email":
                    _start_password_setup(auth, username)
                    result["password_setup_email_requested"] = True
                    result["delivery_status"] = "Email requested; inbox delivery not verified."
                else:
                    setup_url = _password_setup_url(auth, uid, gid, username, users[username]["email"])
                    handoff_inode = _exclusive(destination, _setup_handoff(username, setup_url, _service_home(data, grant_map)))
                _remove_legacy_password_handoffs(manifest, username, destination)
            except BaseException as exc:
                if delivery == "email":
                    raise _partial("Password was replaced with an unknown value, but the password setup email request could not be confirmed; inspect the retained backup and account state before retrying.", result) from exc
                raise _partial("Password was replaced with an unknown value, but the password setup link was not delivered; inspect the retained backup and account state before retrying.", result) from exc
        if not include_gateway:
            from .user_backup import prune
            try:
                result["backup"].update(prune(Path(result["backup"]["file"]).parent))
            except BaseException as exc:
                raise _partial("Account operation completed, but backup retention did not finish.", result) from exc
        if operation == "create" and (grant_map is not None or "memory" in data):
            try:
                _set_user_access(data, manifest, username, oidc_subject, users[username], grant_map, runner, result)
            except BaseException as exc:
                raise _partial("Account and OpenID Connect identity were created, but access provisioning may not have completed; inspect the account, then use users access with the intended grants to retry access provisioning.", result) from exc
            result.update({"grants_changed": grant_map is not None, "principal": _principal(data["gateway"]["oidc"]["issuer"], oidc_subject)})
        completed = result
    if include_gateway:
        try:
            from .gateway_backup import snapshot
            completed["gateway_backup"] = snapshot(data, manifest, completed["backup"], runner=runner, unit_root=unit_root)
            from .gateway_backup import prune
            gateway_root = Path(data["gateway"]["state_directory"]).parent / "gateway-backups"
            gateway_uid, _ = role_identity(data, "gateway")
            from .user_backup import prune as prune_auth
            with manage._deployment_lock(Path(data["config_root"])):
                manage._require_no_authelia_upgrade(Path(data["config_root"]))
                completed["gateway_backup"].update(prune(Path(completed["backup"]["file"]).parent, gateway_root, gateway_uid))
                completed["backup"].update(prune_auth(Path(completed["backup"]["file"]).parent))
        except BaseException as exc:
            partial = {**completed, **getattr(exc, "recovery", {})}
            raise _partial("Authentication backup completed, but gateway authority backup failed; inspect the retained authentication backup and gateway state.", partial) from exc
    return completed
