"""Publish non-secret local recipe identities for an unprivileged observer.

Opt in with recipe-monitoring.json in the operator home. The lifecycle writer
owns monitoring/active-serves.json (multi-slot receipt keyed by slot identifier)
and mirrors a valid single-slot monitoring/active-recipe.json for backwards
compatibility. Consumers mount that directory read-only. This registration is
not a lease or proof that a container is still running. Consumers must
independently verify health and model identity on every poll.
"""
import argparse
import copy
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import time

from .observability.engine_adapters import normalize_engine_family
from .paths import config_path

SCHEMA = "recipe-monitoring/v1"
MULTI_SLOT_SCHEMA = "recipe-monitoring-serves/v1"
MAX_BYTES = 65536
MAX_SLOTS = 16
MAX_CONTRACT_OVERRIDES = 64
SUPPORTED_CONTRACTS = frozenset({"vllm", "sglang", "flare", "llamacpp", "tensorfold", "ignis"})
_VALID_STATES = frozenset({"pending", "active", "withdrawn"})
_SLOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_LEGACY_KEYS = frozenset({"schema", "ports", "engine_contracts", "model_api_key_files"})
_SERVES_KEYS = frozenset({"schema", "updated", "slots"})


def _valid_port(value):
    return type(value) is int and 1 <= value <= 65535


def _normalize_slot_id(slot=None, *, port=None):
    if slot is not None:
        if not isinstance(slot, str) or not _SLOT_ID_RE.fullmatch(slot):
            raise ValueError("invalid monitoring slot identifier")
        return slot
    if _valid_port(port):
        return str(port)
    raise ValueError("monitoring slot identifier or valid port required")


def _encode_bounded_json(value):
    payload = (json.dumps(value, sort_keys=True) + "\n").encode("utf-8")
    if len(payload) > MAX_BYTES:
        raise ValueError("monitoring receipt exceeds byte bound")
    return payload


def _check_parent_not_symlink(path):
    parent = Path(path).parent
    if parent.is_symlink():
        raise ValueError("monitoring directory must not be a symlink")


def read_json(path):
    target = Path(path)
    dir_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(target.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("monitoring input must be a regular file")
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("monitoring input exceeds byte bound")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("monitoring input must be an object")
    return value


def _validate_receipt_entry(entry, *, expected_slot=None):
    if not isinstance(entry, dict) or entry.get("schema") != SCHEMA:
        raise ValueError("invalid monitoring receipt schema")
    if "state" in entry and entry["state"] not in _VALID_STATES:
        raise ValueError("invalid monitoring receipt state")
    if "bound_port" in entry and entry["bound_port"] is not None and not _valid_port(entry["bound_port"]):
        raise ValueError("invalid monitoring receipt bound_port")
    if "container" in entry and entry["container"] is not None:
        container = entry["container"]
        if not isinstance(container, str) or not 1 <= len(container) <= 256:
            raise ValueError("invalid monitoring receipt container")
    if "generation" in entry and (
        not isinstance(entry["generation"], str) or not 1 <= len(entry["generation"]) <= 128
    ):
        raise ValueError("invalid monitoring receipt generation")
    if "slot" in entry:
        slot = entry["slot"]
        if not isinstance(slot, str) or not _SLOT_ID_RE.fullmatch(slot):
            raise ValueError("invalid monitoring receipt slot")
        if expected_slot is not None and slot != expected_slot:
            raise ValueError("monitoring slot key mismatch")
    if "metrics_contract" in entry and entry["metrics_contract"] not in SUPPORTED_CONTRACTS:
        raise ValueError("invalid monitoring receipt metrics_contract")
    return entry


def _validate_serves_receipt(value):
    if (not isinstance(value, dict)
            or value.get("schema") != MULTI_SLOT_SCHEMA
            or "slots" not in value
            or not set(value).issubset(_SERVES_KEYS)):
        raise ValueError("invalid multi-slot monitoring receipt schema")
    slots = value["slots"]
    if not isinstance(slots, dict) or len(slots) > MAX_SLOTS:
        raise ValueError("invalid multi-slot monitoring receipt slots")
    for slot_id, entry in slots.items():
        if not isinstance(slot_id, str) or not _SLOT_ID_RE.fullmatch(slot_id):
            raise ValueError("invalid monitoring slot identifier")
        _validate_receipt_entry(entry, expected_slot=slot_id)
        if entry.get("state") not in _VALID_STATES:
            raise ValueError("monitoring slot entry requires a valid state")
    return value


def resolve_metrics_contract(engine, config=None, *, engine_family=None):
    """Resolve a supported metrics contract from overrides, declared family, or engine prefix."""
    if not isinstance(engine, str) or not 1 <= len(engine.strip()) <= 128:
        raise ValueError("recipe engine must be a non-empty string")
    engine = engine.strip()
    overrides = {}
    if config is not None:
        if not isinstance(config, dict):
            raise ValueError("invalid monitoring configuration")
        raw_overrides = config.get("engine_contracts")
        if raw_overrides is not None:
            if not isinstance(raw_overrides, dict):
                raise ValueError("invalid engine_contracts overrides")
            overrides = raw_overrides
    if engine in overrides:
        contract = overrides[engine]
        if not isinstance(contract, str) or contract not in SUPPORTED_CONTRACTS:
            raise ValueError("recipe engine override is not a supported monitoring contract")
        return contract
    engine_norm = normalize_engine_family(engine)
    if engine_family is not None:
        if not isinstance(engine_family, str) or not 1 <= len(engine_family.strip()) <= 128:
            raise ValueError("recipe engine_family must be a non-empty string")
        family_norm = normalize_engine_family(engine_family.strip())
        if family_norm not in SUPPORTED_CONTRACTS:
            raise ValueError("unsupported or unknown engine family")
        if engine_norm in SUPPORTED_CONTRACTS and engine_norm != family_norm:
            raise ValueError("declared engine_family conflicts with recipe engine prefix")
        family = family_norm
    else:
        if engine_norm not in SUPPORTED_CONTRACTS:
            raise ValueError("recipe engine has no supported monitoring contract")
        family = engine_norm
    contract = overrides.get(family, family)
    if not isinstance(contract, str) or contract not in SUPPORTED_CONTRACTS:
        raise ValueError("resolved monitoring contract is not supported")
    return contract


def configuration():
    try:
        value = read_json(config_path("recipe-monitoring.json"))
    except FileNotFoundError:
        return None
    if (not isinstance(value, dict) or value.get("schema") != SCHEMA
            or not {"schema", "ports"} <= set(value)
            or set(value) - _LEGACY_KEYS
            or not isinstance(value["ports"], list) or not 1 <= len(value["ports"]) <= MAX_SLOTS
            or any(not _valid_port(p) for p in value["ports"])
            or len(set(value["ports"])) != len(value["ports"])):
        raise ValueError("invalid recipe-monitoring.json contract")
    contracts = value.get("engine_contracts")
    if contracts is not None:
        if (not isinstance(contracts, dict)
                or len(contracts) > MAX_CONTRACT_OVERRIDES
                or any(not isinstance(k, str) or not 1 <= len(k) <= 128
                       or not isinstance(v, str) or v not in SUPPORTED_CONTRACTS
                       for k, v in contracts.items())):
            raise ValueError("invalid recipe-monitoring.json contract")
    keys = value.get("model_api_key_files", {})
    from .recipe_secrets import safe_path
    if not isinstance(keys, dict) or any(p not in {str(v) for v in value["ports"]} for p in keys):
        raise ValueError("model_api_key_files must map declared ports to protected files")
    for path in keys.values():
        safe_path(path)
    return value


def receipt_path():
    return Path(config_path("monitoring", "active-recipe.json"))


def serves_receipt_path():
    return Path(config_path("monitoring", "active-serves.json"))


def read_serves():
    """Read and validate the multi-slot monitoring receipt, or return None if absent."""
    path = serves_receipt_path()
    try:
        return _validate_serves_receipt(read_json(path))
    except FileNotFoundError:
        return None


def _ensure_safe_target(dir_fd, name):
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("monitoring receipt target must be a regular file")


def _write_encoded(dir_fd, name, payload):
    _ensure_safe_target(dir_fd, name)
    for _ in range(8):
        tmp_name = ".active-%s.tmp" % secrets.token_hex(16)
        try:
            fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o644,
                dir_fd=dir_fd,
            )
            break
        except FileExistsError:
            continue
    else:
        raise ValueError("could not allocate temporary monitoring receipt file")
    replaced = False
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
    finally:
        if not replaced:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except FileNotFoundError:
                pass


def _write_receipts(slots, legacy_entry, *, updated):
    if len(slots) > MAX_SLOTS:
        raise ValueError("monitoring receipt exceeds slot bound")
    serves_value = _validate_serves_receipt({
        "schema": MULTI_SLOT_SCHEMA,
        "updated": updated,
        "slots": slots,
    })
    _validate_receipt_entry(legacy_entry)
    serves_payload = _encode_bounded_json(serves_value)
    legacy_payload = _encode_bounded_json(legacy_entry)

    serves_path = serves_receipt_path()
    legacy_path = receipt_path()
    legacy_path.parent.mkdir(mode=0o755, exist_ok=True)
    dir_fd = os.open(legacy_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _ensure_safe_target(dir_fd, serves_path.name)
        _ensure_safe_target(dir_fd, legacy_path.name)
        _write_encoded(dir_fd, serves_path.name, serves_payload)
        _write_encoded(dir_fd, legacy_path.name, legacy_payload)
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    return serves_value


def _load_existing_state():
    """Load and validate existing multi-slot and legacy receipts fail closed."""
    legacy_path = receipt_path()
    serves_path = serves_receipt_path()
    _check_parent_not_symlink(legacy_path)

    legacy = None
    try:
        legacy = _validate_receipt_entry(read_json(legacy_path))
    except FileNotFoundError:
        pass

    serves = None
    try:
        serves = _validate_serves_receipt(read_json(serves_path))
    except FileNotFoundError:
        pass

    if serves is not None:
        return copy.deepcopy(serves["slots"]), legacy, True
    if legacy is not None:
        legacy_slot = legacy.get("slot")
        if legacy_slot is None:
            legacy_slot = str(legacy["bound_port"]) if _valid_port(legacy.get("bound_port")) else "default"
        seeded = copy.deepcopy(legacy)
        seeded["slot"] = legacy_slot
        return {legacy_slot: seeded}, legacy, False
    return {}, None, False


def _port_rank(slot_id, entry, configured_ports):
    port = entry.get("bound_port")
    if port is None and slot_id.isdigit():
        port = int(slot_id)
    if _valid_port(port) and port in configured_ports:
        return (0, configured_ports.index(port), port, slot_id)
    if _valid_port(port):
        return (1, port, port, slot_id)
    return (2, 0, 0, slot_id)


def _select_legacy_receipt(slots, target_entry, config):
    configured_ports = list(config["ports"]) if config is not None else []
    active_items = [
        (slot_id, entry)
        for slot_id, entry in slots.items()
        if entry.get("state") == "active"
    ]
    if active_items:
        _, chosen = min(
            active_items,
            key=lambda item: _port_rank(item[0], item[1], configured_ports),
        )
        return copy.deepcopy(chosen)
    if target_entry is not None:
        return copy.deepcopy(target_entry)
    if slots:
        _, chosen = min(
            slots.items(),
            key=lambda item: _port_rank(item[0], item[1], configured_ports),
        )
        return copy.deepcopy(chosen)
    return None


def _slot_matches(slot_id, entry, *, requested_slot, port, container):
    same_slot = requested_slot is not None and slot_id == requested_slot
    same_container = bool(container) and entry.get("container") == container
    same_port = _valid_port(port) and _valid_port(entry.get("bound_port")) and entry["bound_port"] == port
    return same_slot or same_container or same_port


def withdraw(*, port=None, container=None, slot=None, pending=False):
    """Invalidate old scrape paths for one slot before a selected lifecycle mutation."""
    config = configuration()
    requested_slot = _normalize_slot_id(slot, port=None) if slot is not None else None
    if port is not None and not _valid_port(port):
        raise ValueError("invalid monitoring port")
    _check_parent_not_symlink(receipt_path())
    any_exists = os.path.lexists(receipt_path()) or os.path.lexists(serves_receipt_path())
    if config is None and not any_exists:
        return None
    from .serve_recipes import registry_lock
    with registry_lock(receipt_path()):
        slots, _legacy, _had_serves = _load_existing_state()
        port_configured = config is not None and _valid_port(port) and port in config["ports"]
        now = time.time()
        generation = secrets.token_hex(32)

        if port_configured:
            target_slot = requested_slot or str(port)
            if target_slot not in slots and len(slots) >= MAX_SLOTS:
                raise ValueError("monitoring receipt exceeds slot bound")
            target_entry = {
                "schema": SCHEMA,
                "slot": target_slot,
                "state": "pending" if pending else "withdrawn",
                "generation": generation,
                "container": container,
                "bound_port": port,
                "updated": now,
            }
            for other_id, other_entry in list(slots.items()):
                if other_id == target_slot:
                    continue
                if _slot_matches(other_id, other_entry, requested_slot=None, port=port, container=container):
                    slots[other_id] = {
                        "schema": SCHEMA,
                        "slot": other_id,
                        "state": "withdrawn",
                        "generation": secrets.token_hex(32),
                        "container": other_entry.get("container"),
                        "bound_port": other_entry.get("bound_port"),
                        "updated": now,
                    }
            slots[target_slot] = target_entry
            legacy_entry = _select_legacy_receipt(slots, target_entry, config)
            _write_receipts(slots, legacy_entry, updated=now)
            return generation

        matched_ids = [
            slot_id
            for slot_id, entry in slots.items()
            if _slot_matches(slot_id, entry, requested_slot=requested_slot, port=port, container=container)
        ]
        if not matched_ids:
            return None
        last_entry = None
        for slot_id in matched_ids:
            entry = slots[slot_id]
            entry_port = entry.get("bound_port")
            keep_pending = (
                pending and config is not None and _valid_port(entry_port) and entry_port in config["ports"]
            )
            updated_entry = {
                "schema": SCHEMA,
                "slot": slot_id,
                "state": "pending" if keep_pending else "withdrawn",
                "generation": generation if len(matched_ids) == 1 else secrets.token_hex(32),
                "container": container if container is not None else entry.get("container"),
                "bound_port": port if _valid_port(port) else entry_port,
                "updated": now,
            }
            slots[slot_id] = updated_entry
            last_entry = updated_entry
        legacy_entry = _select_legacy_receipt(slots, last_entry, config)
        _write_receipts(slots, legacy_entry, updated=now)
        return last_entry["generation"]


def publish(recipe, container, *, registry_digest=None, slot=None, _run=subprocess.run, _fetch=None):
    """Bind one exact running container and verified model to a slot generation."""
    config = configuration()
    serve = recipe["serve"]
    port = serve.get("port")
    if config is None or not _valid_port(port) or port not in config["ports"]:
        return None
    from . import serve_recipes
    engine = serve["engine"]
    engine_family = serve.get("engine_family")
    contract = resolve_metrics_contract(engine, config, engine_family=engine_family)
    slot_id = _normalize_slot_id(slot, port=port)

    before_slots, _legacy, _had_serves = _load_existing_state()
    before = before_slots.get(slot_id)
    if (before is None
            or before.get("state") not in {"pending", "active"}
            or before.get("container") != container
            or type(before.get("bound_port")) is not int
            or before.get("bound_port") != port):
        raise ValueError("monitoring registration was withdrawn or superseded")

    from .transports import _run_bounded_process
    deadline = time.monotonic() + 12

    def remaining():
        value = deadline - time.monotonic()
        if value <= 0:
            raise ValueError("monitoring verification deadline expired")
        return value

    def bounded_run(argv, **kwargs):
        if _run is not subprocess.run:
            return _run(argv, **{**kwargs, "timeout": remaining()})
        result = _run_bounded_process(argv, timeout=remaining(), max_output_bytes=4 * 1024 * 1024)
        completed = subprocess.CompletedProcess(argv, result.returncode,
            result.stdout.decode("utf-8", "replace"), result.stderr.decode("utf-8", "replace"))
        if kwargs.get("check"):
            completed.check_returncode()
        return completed

    def discover():
        inventory = serve_recipes.discover_recipe_containers(_run=bounded_run, strict=True)
        active = [r for r in inventory["containers"] if r["running"] and port in r["bound_ports"]]
        if len(active) != 1:
            raise ValueError("monitoring requires exactly one running recipe in its configured slot")
        row = active[0]
        if (row["container"] != container or row.get("model") != recipe["model"]
                or row.get("bound_endpoints") != [
                    {"host_ip": "127.0.0.1", "host_port": port, "container_port": port}]
                or row["bound_ports"] != [port]
                or row["recipe_digest"] != serve_recipes.recipe_digest(recipe)
                or not registry_digest or row["registry_digest"] != registry_digest
                or not row["image_digest"] or serve_recipes._recipe_time(row.get("started_at")) is None
                or row.get("started_at") == serve_recipes._RECIPE_ZERO_TIME
                or not row.get("gpu_selection") or "all" in row["gpu_selection"]):
            raise ValueError("monitoring recipe identity, digest, port or incarnation mismatch")
        return copy.deepcopy({key: row[key] for key in ("container", "container_id", "image_digest",
                "recipe_digest", "registry_digest", "served_identity", "bound_port",
                "gpu_selection", "started_at", "bound_endpoints")})

    endpoint = serve_recipes.recipe_memory._docker_endpoint(bounded_run)
    if not isinstance(endpoint, str) or not endpoint.startswith("unix://"):
        raise ValueError("monitoring requires a local Linux Docker endpoint")
    identity = discover()
    from .recipe_secrets import read_key
    key_file = config.get("model_api_key_files", {}).get(str(port))
    key, key_identity = read_key(key_file) if key_file else (None, None)

    def fetch(path):
        from .router.model_capacity import _default_metrics_read
        headers = {"Authorization": "Bearer " + key} if key and path == "/v1/models" else {}
        try:
            status, raw = _default_metrics_read("http://127.0.0.1:%s%s" % (port, path),
                headers, timeout=min(3, remaining()), max_bytes=MAX_BYTES)
        except (OSError, http.client.HTTPException) as exc:
            raise ValueError("monitoring probe failed") from exc
        if status != 200 or len(raw) > MAX_BYTES:
            raise ValueError("monitoring probe failed or exceeds byte bound")
        return raw

    fetcher = _fetch or fetch
    fetcher("/ready" if contract == "ignis" else "/health")
    models = json.loads(fetcher("/v1/models"))
    if (not isinstance(models, dict) or not isinstance(models.get("data"), list)
            or len(models["data"]) != 1 or not isinstance(models["data"][0], dict)
            or models["data"][0].get("id") != identity["served_identity"]):
        raise ValueError("monitoring live model identity differs from recipe container")
    if contract == "tensorfold":
        from .tensorfold_telemetry import parse_metrics, parse_request_counts
        raw_metrics = fetcher("/metrics").decode("utf-8")
        telemetry = parse_metrics(raw_metrics)
        if telemetry["version"] != 1:
            raise ValueError("monitoring requires the TensorFold v1 telemetry contract")
        parse_request_counts(raw_metrics)
    if discover() != identity:
        raise ValueError("monitoring container changed during verification")
    with serve_recipes.registry_lock(receipt_path()):
        remaining()
        current_slots, _current_legacy, _had_serves = _load_existing_state()
        if current_slots.get(slot_id) != before or configuration() != config:
            raise ValueError("monitoring registration changed during verification")
        if key_file and read_key(key_file)[1] != key_identity:
            raise ValueError("monitoring credential changed during verification")
        now = time.time()
        value = {
            "schema": SCHEMA,
            "slot": slot_id,
            "state": "active",
            "generation": secrets.token_hex(32),
            "updated": now,
            "engine": engine,
            "metrics_contract": contract,
            "model": identity.pop("served_identity"),
            **identity,
        }
        current_slots[slot_id] = value
        legacy_entry = _select_legacy_receipt(current_slots, value, config)
        _write_receipts(current_slots, legacy_entry, updated=now)
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model")
    parser.add_argument("--container", required=True)
    parser.add_argument("--registry", required=True)
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    from . import serve_recipes
    try:
        config = configuration()
        recipe = serve_recipes.find_recipe(serve_recipes.load_registry(args.registry), args.model)
        if config is None or recipe is None or recipe["serve"].get("port") not in config["ports"]:
            raise ValueError("configured monitoring slot and matching recipe required")
        if args.dry_run or not args.confirm:
            print(json.dumps({"mode": "preview", "container": args.container,
                              "receipt": str(receipt_path()), "changes_serving": False}))
            return 0
        withdraw(port=recipe["serve"]["port"], container=args.container, pending=True)
        print(json.dumps(publish(recipe, args.container,
                                registry_digest=serve_recipes.registry_digest(args.registry)), sort_keys=True))
        return 0
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
        print(json.dumps({"ok": False, "error": "monitoring registration failed; inspect configuration and managed identity"}))
        return 1
