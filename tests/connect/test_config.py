import json

import pytest

from anvil_serving.connect.config import ManifestError, canonical_manifest, parse_manifest_text, validate_manifest
from anvil_serving.memory.receipts import Scope
from tests.connect.test_render import manifest


PERSONAL_BANK = "user-" + "a" * 48


@pytest.fixture
def governed_manifest():
    value = manifest()
    value["memory"] = {
        "base_url": "http://127.0.0.1:8888",
        "auth_file": "/etc/example/credentials/hindsight",
        "access_file": "/var/lib/example/compat/access.json",
        "default_banks": {},
        "shared_banks": {"member": {PERSONAL_BANK: ["list", "detail"]}},
        "reader_gid": 1234,
        "router": {
            "container": "example-router",
            "store_path": "/var/lib/example/router/keys.json",
            "key_directory": "/var/lib/example/connect-keys",
        },
        "policy": {
            "directory": "/var/lib/example/policy",
            "witness_directory": "/var/lib/example/policy-witness",
            "receipt_directory": "/var/lib/example/policy-receipts",
            "owner": "Operator:memory.writer-v1",
        },
    }
    return value


def test_memory_policy_roundtrips(governed_manifest):
    value = parse_manifest_text(json.dumps(governed_manifest))
    assert value["memory"] == governed_manifest["memory"]
    assert parse_manifest_text(canonical_manifest(value).decode()) == value
    assert Scope(value["memory"]["policy"]["owner"], "reconcile", "memory-policy", "v1", "v2", "f" * 64)


def test_legacy_memory_still_supports_shared_default(governed_manifest):
    memory = governed_manifest["memory"]
    del memory["policy"]
    del memory["router"]
    memory["default_banks"] = {"member": "shared"}
    memory["shared_banks"] = {"member": {"shared": ["retain", "recall"]}}
    assert validate_manifest(governed_manifest)["memory"] == memory


@pytest.mark.parametrize("field", ["directory", "witness_directory", "receipt_directory", "owner"])
def test_memory_policy_requires_each_field(governed_manifest, field):
    del governed_manifest["memory"]["policy"][field]
    with pytest.raises(ManifestError, match=f"missing keys: {field}"):
        validate_manifest(governed_manifest)


@pytest.mark.parametrize("field", ["reader_gid", "admin", "enabled"])
def test_memory_policy_rejects_unknown_fields(governed_manifest, field):
    governed_manifest["memory"]["policy"][field] = True
    with pytest.raises(ManifestError, match=f"unknown keys: {field}"):
        validate_manifest(governed_manifest)


@pytest.mark.parametrize("value", [None, [], "policy", True])
def test_memory_policy_must_be_an_object(governed_manifest, value):
    governed_manifest["memory"]["policy"] = value
    with pytest.raises(ManifestError, match=r"\$\.memory.*(?:must be an object|null is not allowed)"):
        validate_manifest(governed_manifest)


def test_memory_policy_requires_router_and_reader_group(governed_manifest):
    memory = governed_manifest["memory"]
    router = memory.pop("router")
    with pytest.raises(ManifestError, match=r"requires memory\.router"):
        validate_manifest(governed_manifest)
    memory["router"] = router
    del memory["reader_gid"]
    with pytest.raises(ManifestError, match=r"missing keys: reader_gid"):
        validate_manifest(governed_manifest)


@pytest.mark.parametrize("owner", [True, "bad owner", "_operator", "owner\n", "A" * 129])
def test_memory_policy_rejects_invalid_receipt_owner(governed_manifest, owner):
    governed_manifest["memory"]["policy"]["owner"] = owner
    with pytest.raises(ManifestError, match=r"\$\.memory\.policy\.owner"):
        validate_manifest(governed_manifest)


@pytest.mark.parametrize("directory", ["relative", "/", "//a/b", "/a/../b", "/a/./b", "/a/b/"])
def test_memory_policy_paths_are_clean_absolute_posix(governed_manifest, directory):
    governed_manifest["memory"]["policy"]["directory"] = directory
    with pytest.raises(ManifestError, match=r"\$\.memory\.policy\.directory: must be a clean absolute path"):
        validate_manifest(governed_manifest)


@pytest.mark.parametrize(("field", "location"), [
    ("directory", "/var/lib/example/policy-witness"),
    ("directory", "/var/lib/example/policy-receipts/child"),
    ("witness_directory", "/var/lib/example/policy/child"),
    ("receipt_directory", "/etc/anvil-connect/rendered/policy"),
    ("receipt_directory", "/etc/anvil-connect"),
    ("access_file", "/var/lib/example/policy-witness/access.json"),
    ("auth_file", "/var/lib/example/policy-receipts"),
])
def test_memory_policy_paths_cannot_overlap_other_roles(governed_manifest, field, location):
    memory = governed_manifest["memory"]
    target = memory if field in memory else memory["policy"]
    target[field] = location
    with pytest.raises(ManifestError, match=r"\$\.memory\.policy: .*must be disjoint paths"):
        validate_manifest(governed_manifest)


@pytest.mark.parametrize("policy_field", ["directory", "witness_directory", "receipt_directory"])
@pytest.mark.parametrize("router_field", ["key_directory", "store_path"])
@pytest.mark.parametrize("relationship", ["same", "router_child", "policy_child"])
def test_memory_policy_and_router_paths_must_be_disjoint(governed_manifest, policy_field, router_field, relationship):
    memory = governed_manifest["memory"]
    original = memory["policy"][policy_field]
    if relationship == "policy_child":
        memory["router"][router_field] = original
        memory["policy"][policy_field] = original + "/nested"
    else:
        memory["router"][router_field] = original + ("/nested" if relationship == "router_child" else "")
    with pytest.raises(ManifestError, match=r"\$\.memory\.policy: .*must be disjoint paths"):
        validate_manifest(governed_manifest)


def test_memory_policy_refuses_shared_default(governed_manifest):
    governed_manifest["memory"]["default_banks"] = {"member": PERSONAL_BANK}
    with pytest.raises(ManifestError, match=r"\$\.memory\.default_banks: shared defaults"):
        validate_manifest(governed_manifest)


@pytest.mark.parametrize("banks", [
    {"shared": ["list"]},
    {"user-public": ["list"]},
    {PERSONAL_BANK: ["list", "retain"]},
    {PERSONAL_BANK: ["list"], "user-" + "b" * 48: ["detail"]},
])
def test_memory_policy_refuses_nonpersonal_opt_in_shape(governed_manifest, banks):
    governed_manifest["memory"]["shared_banks"]["member"] = banks
    with pytest.raises(ManifestError, match=r"\$\.memory\.shared_banks: .*only personal native operation opt-ins"):
        validate_manifest(governed_manifest)
