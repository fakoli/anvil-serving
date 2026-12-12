"""Host-only enrollment against the managed router and a trusted local bank owner."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

from .. import memory_access, router_manage
from ..connect.key_transport import _container_id, _invoke
from ..observability.dashboard.contracts import strict_json
from .config import _parse_snapshot
from .keys import _prepared_verifier, _tailscale_key_id

PATHS = ["/v1/memory", "/v1/memory/mcp"]
CONTAINER = router_manage.DEFAULT_CONTAINER


def _require(condition):
    if not condition:
        raise ValueError("bot enrollment precondition failed")


def _check_access(custody, path, bank):
    path = Path(path)
    mount, = [m for m in custody["mounts"] if Path(m["destination"]) in (path, path.parent)]
    _require(mount["type"] == "bind" and mount["read_only"]
             and Path(mount["destination"]) == path.parent and Path(mount["source"]).is_absolute())
    policy = memory_access.read(str(Path(mount["source"]) / path.name))
    # A dedicated device route preserves Connect's existing all-bank administration.
    # Refuse explicit sharing, including native operation grants to an administrator.
    _require(all(bank not in grant["banks"] for grant in policy["users"].values()))
    return any(grant["admin"] for grant in policy["users"].values())


def _inspect(bank, verifier):
    key_id = _tailscale_key_id(verifier)
    alias = "memory." + bank
    custody = router_manage._restart_custody(CONTAINER, subprocess.run)
    raw = router_manage._mounted_router_boot_config(CONTAINER, _run=subprocess.run)
    router, server = _parse_snapshot(raw, router_manage.DEFAULT_INSTALLED_CONFIG, container_paths=True)
    path = server.api_keys_path
    _require(path and server.tailscale and bank != "user")
    container = _container_id(CONTAINER, path)
    _require(container == custody["container_id"])
    rule = server.tailscale.keys[key_id]
    _require(rule.category == "bot" and rule.login and rule.capability
             and sum(r.capability == rule.capability for r in server.tailscale.keys.values()) == 1)
    route, = [r for r in router.memory_routes if r.principal == key_id or r.alias == alias or r.bank == bank]
    _require(route.principal == key_id and route.alias == alias and route.bank == bank
             and route.backend == "hindsight" and not route.access_file)
    admin_access = False
    for other in router.memory_routes:
        if other.access_file:
            admin_access |= _check_access(custody, other.access_file, bank)
    binding = {"bank": bank, "alias": alias, "key_id": key_id, "category": rule.category,
               "login_sha256": hashlib.sha256(rule.login.encode()).hexdigest(),
               "capability": rule.capability, "origin": route.base_url}
    rows = _invoke(container, {"action": "list", "store_path": path})["data"]
    matches = [r for r in rows if r["name"] == bank or r["key_id"] == key_id or alias in r["models"]]
    if matches:
        row, = matches
        _require(row["key_id"] == key_id and row["name"] == bank and row["models"] == [alias]
                 and set(row["paths"]) == {"/v1/models", *PATHS} and row["rpm"] == 60
                 and row["revoked_at"] is None and row["expires_at"] is None)
    return binding, container, path, hashlib.sha256(raw).digest(), admin_access, bool(matches)


def _owner(program, binding, action):
    # An explicit local executable is operator authority. Never resolve it from router data.
    _require(program.is_absolute() and program.resolve(strict=True) == program)
    for item in (program, *program.parents):
        info = item.stat()
        _require(info.st_uid in (0, os.geteuid()) and not info.st_mode & 0o022)
    _require(stat.S_ISREG(program.stat().st_mode))
    result = subprocess.run([sys.executable, "-IB", str(program), action],
                            input=json.dumps(binding).encode(), capture_output=True, timeout=120)
    _require(not result.returncode and len(result.stdout) <= 4096)
    receipt = strict_json(result.stdout)
    _require(receipt["binding"] == binding)
    if receipt == {"binding": binding, "state": "absent"}:
        return False
    _require(set(receipt) == {"binding", "state", "journaled", "defense_verified"}
             and receipt["state"] == "verified" and receipt["journaled"] is True
             and receipt["defense_verified"] is True)
    return True


def enroll(bank, program, key_file, *, confirm=False):
    """Leave a bank in place across interruption. Only the last operation grants access."""
    receipt = {"status": "hold", "phase": "binding", "next": "Check the prepared key, mounted route and grants."}
    try:
        _require(sys.platform == "linux" and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", bank))
        key_file = key_file or Path.home() / ".config/anvil-serving/device-secrets" / (bank + ".key")
        verifier = _prepared_verifier(str(key_file))
        initial = _inspect(bank, verifier)
        binding, container, path, _, admin_access, active = initial
        fingerprint = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
        receipt.update(binding=binding, binding_sha256=fingerprint, phase="bank", key_active=active,
                       connect_admin_access=admin_access,
                       next="Check the approved capture release, bank ownership, journal and protection.")
        ready = _owner(program, binding, "preview")
        _require(not active or ready)
        if not confirm and not active:
            return {**receipt, "status": "preview", "bank_verified": ready,
                    "next": "Enroll key." if ready else "Create protected bank, verify, then enroll key."}
        if not ready:
            receipt.update(next="Reconcile the bank journal with the owner, then repeat preview.")
            _require(_owner(program, binding, "provision"))
            _require(_owner(program, binding, "preview"))
        receipt.update(phase="recheck", bank_verified=True, next="Repeat preview and reconcile changed inputs.")
        _require(_prepared_verifier(str(key_file)) == verifier and _inspect(bank, verifier) == initial)
        if not active:
            receipt.update(phase="activation", key_active=None,
                           next="Activation uncertain. Repeat preview before retrying or revoking.")
            _invoke(container, {"action": "create-tailscale", "store_path": path,
                                "name": bank, "model": [binding["alias"]], "path": PATHS,
                                "rpm": 60, "expires_days": None, "verifier": verifier.hex()})
            _require(_inspect(bank, verifier) == (*initial[:-1], True))
        return {"status": "active", "binding": binding, "binding_sha256": fingerprint, "key_active": True,
                "bank_verified": True, "connect_admin_access": admin_access, "changed": not active}
    except (ValueError, TypeError, OSError, KeyError, RuntimeError, subprocess.SubprocessError):
        return receipt


def dispatch(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--bank", required=True)
    parser.add_argument("--provisioner", type=Path,
                        default=Path.home() / ".config/anvil-serving/bot-bank/bot-bank.py")
    parser.add_argument("--prepared-tailscale", type=Path)
    parser.add_argument("--confirm", action="store_true")
    args = parser.parse_args(argv)
    result = enroll(args.bank, args.provisioner, args.prepared_tailscale, confirm=args.confirm)
    print(json.dumps(result, sort_keys=True))
    return 2 if result["status"] == "hold" else 0
