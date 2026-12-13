"""Host-only enrollment against the managed router and a trusted local bank owner."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import time
from urllib.parse import urlsplit

from .. import memory_access, router_manage
from ..connect.key_transport import _container_id, _invoke
from ..observability.dashboard.contracts import strict_json
from .config import _parse_snapshot
from .key_container import bot_grant_matches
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


def _origin(url):
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def _inspect(bank, verifier, *, legacy=False):
    key_id = _tailscale_key_id(verifier)
    alias = "memory." + bank
    custody = router_manage._restart_custody(CONTAINER, subprocess.run)
    raw = router_manage._mounted_router_boot_config(CONTAINER, _run=subprocess.run)
    router, server = _parse_snapshot(raw, router_manage.DEFAULT_INSTALLED_CONFIG, container_paths=True)
    _require(not legacy or router.memory_policy is None)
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
        if other.access_file and other.backend == route.backend and _origin(other.base_url) == _origin(route.base_url):
            admin_access |= _check_access(custody, other.access_file, bank)
    binding = {"bank": bank, "alias": alias, "key_id": key_id, "category": rule.category,
               "login_sha256": hashlib.sha256(rule.login.encode()).hexdigest(),
               "capability": rule.capability, "origin": route.base_url}
    rows = _invoke(container, {"action": "list", "store_path": path,
                               "bot_bank": bank, "key_id": key_id})["data"]
    # Older workers ignore the filter. Recheck locally for either protocol.
    matches = bot_grant_matches(rows, bank, key_id)
    if matches:
        row, = matches
        _require(row["key_id"] == key_id and row["name"] == bank and row["models"] == [alias]
                 and set(row["paths"]) == {"/v1/models", *PATHS} and row["rpm"] == 60
                 and row["revoked_at"] is None and row["expires_at"] is None)
    return binding, container, path, hashlib.sha256(raw).digest(), admin_access, bool(matches)


def verify_readonly_directory(custody, destination, source):
    destination = Path(destination)
    mounts = [m for m in custody["mounts"] if Path(m["destination"]).is_relative_to(destination)]
    _require(len(mounts) == 1 and Path(mounts[0]["destination"]) == destination
             and mounts[0]["type"] == "bind" and mounts[0]["read_only"] is True
             and Path(mounts[0]["source"]) == source)


def verify_policy_mounts(store, policy, custody):
    _require(policy is not None and policy.reader_gid == store.gid)
    verify_readonly_directory(custody, policy.directory, store.directory)
    verify_readonly_directory(custody, policy.witness_directory, store.witness_directory)


def inspect_governed(bank, verifier, store):
    """Bind enrollment to the mounted policy authority and exact router rule."""
    from .memory import MemoryRouter
    initial = _inspect(bank, verifier)
    custody = router_manage._restart_custody(CONTAINER, subprocess.run)
    raw = router_manage._mounted_router_boot_config(CONTAINER, _run=subprocess.run)
    _require(custody["container_id"] == initial[1] and hashlib.sha256(raw).digest() == initial[3])
    router, server = _parse_snapshot(raw, router_manage.DEFAULT_INSTALLED_CONFIG, container_paths=True)
    verify_policy_mounts(store, router.memory_policy, custody)
    _require(len({MemoryRouter._authority(route) for route in router.memory_routes
                  if route.backend == "hindsight" and route.alias != "memory.imported"}) == 1)
    rule = server.tailscale.keys[initial[0]["key_id"]]
    return initial, rule


def _owner_reply(program, binding, action):
    request = json.dumps(binding).encode()
    _require(len(request) <= 4096)
    deadline = time.monotonic() + 120
    args = [sys.executable, "-IB", str(program), action]
    if action == "provision":
        args.append("--confirm")
    with subprocess.Popen(args, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
        try:
            # One Linux PIPE_BUF-sized request fits even before the child reads.
            child.stdin.write(request)
            child.stdin.close()
            data = bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    _require(remaining > 0 and selector.select(remaining))
                    block = os.read(child.stdout.fileno(), 4097 - len(data))
                    if not block:
                        break
                    data.extend(block)
                    _require(len(data) <= 4096)
            _require(child.wait(timeout=max(0, deadline - time.monotonic())) == 0)
            return strict_json(bytes(data))
        finally:
            if child.poll() is None:
                child.kill()


def _owner(program, binding, action):
    # An explicit local executable is operator authority. Never resolve it from router data.
    _require(program.is_absolute() and program.resolve(strict=True) == program)
    for item in (program, *program.parents):
        info = item.stat()
        _require(info.st_uid in (0, os.geteuid()) and not info.st_mode & 0o022)
    _require(stat.S_ISREG(program.stat().st_mode))
    receipt = _owner_reply(program, binding, action)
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
        with ExitStack() as locks:
            if confirm:
                import fcntl
                held = locks.enter_context(Path(key_file).expanduser().open("rb"))
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                _require(_prepared_verifier(str(key_file)) == verifier)
            return _process(bank, program, key_file, verifier, receipt, confirm)
    except (ValueError, TypeError, OSError, KeyError, RuntimeError, subprocess.SubprocessError):
        return receipt


def _process(bank, program, key_file, verifier, receipt, confirm, *, expected_initial=None, expected_ready=None, on_verified=None):
    initial = _inspect(bank, verifier, legacy=expected_initial is None)
    _require(expected_initial is None or initial == expected_initial)
    binding, container, path, _, admin_access, active = initial
    fingerprint = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
    receipt.update(binding=binding, binding_sha256=fingerprint, phase="bank", grant_present=active,
                   connect_admin_access=admin_access,
                   next="Check the approved capture release, bank ownership, journal and protection.")
    ready = _owner(program, binding, "preview")
    _require(not active or ready)
    _require(expected_ready is None or ready is expected_ready)
    if on_verified is not None:
        _require(confirm and callable(on_verified) and _prepared_verifier(str(key_file)) == verifier
                 and _inspect(bank, verifier) == initial)
        on_verified()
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
        receipt.update(phase="activation", grant_present=None,
                       next="Activation uncertain. Repeat preview before retrying or revoking.")
        issued = _invoke(container, {
            "action": "create-tailscale", "store_path": path,
            "name": bank, "model": [binding["alias"]], "path": PATHS,
            "rpm": 60, "expires_days": None, "verifier": verifier.hex(),
        })
        key_id = binding["key_id"]
        _require(issued["data"]["key_id"] == key_id)
        # Only compensate an acknowledged creation by this invocation. An
        # uncertain response or a pre-existing key requires reconciliation.
        verified = False
        try:
            _require(_prepared_verifier(str(key_file)) == verifier)
            _require(_inspect(bank, verifier) == (*initial[:-1], True))
            verified = True
        finally:
            if not verified:
                receipt.update(next="Verify revocation of the newly issued key before proceeding.")
                retired = _invoke(container, {"action": "revoke", "store_path": path, "key_id": key_id})
                _require(retired["data"] == {"key_id": key_id, "revoked": True})
                receipt.update(grant_present=False, next="New key revoked. Reconcile drift and have the owner approve a fresh binding.")
    return {"status": "grant_present", "credential_verified": False, "binding": binding, "binding_sha256": fingerprint, "grant_present": True,
            "bank_verified": True, "connect_admin_access": admin_access, "changed": not active}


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
