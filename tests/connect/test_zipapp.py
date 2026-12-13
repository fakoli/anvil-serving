import importlib.util
import json
from pathlib import Path
import platform
import subprocess
import sys

import pytest

from tests.connect.test_config import governed_manifest as governed_manifest
from tests.connect.test_render import isolated_manifest


@pytest.mark.skipif(
    sys.platform != "linux" or platform.machine().lower() not in {"x86_64", "amd64"},
    reason="standalone Connect manager operations require Linux amd64",
)
def test_standalone_manager_loads_governed_memory(tmp_path, governed_manifest):
    packaging = Path(__file__).resolve().parents[2] / "connect" / "packaging" / "build_bundle.py"
    spec = importlib.util.spec_from_file_location("connect_bundle", packaging)
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    manager = tmp_path / "anvil-connect-ctl"
    builder.manager_archive(manager)

    deployment = isolated_manifest()
    deployment["memory"] = governed_manifest["memory"]
    deployment["memory"]["policy"]["receipt_directory"] = str(tmp_path / "absent-receipts")
    declaration = tmp_path / "deployment.json"
    declaration.write_text(json.dumps(deployment), encoding="utf-8")

    resources = subprocess.run(
        [sys.executable, "-I", "-S", str(manager), "resources", "--manifest", str(declaration)],
        cwd=tmp_path, capture_output=True, text=True, timeout=10,
    )
    assert resources.returncode == 0, resources.stderr or resources.stdout
    assert json.loads(resources.stdout)["data"]["read_only"] is True

    check = """
import sys
sys.path.insert(0, sys.argv[1])
from anvil_serving.connect import manage, user_memory
from anvil_serving.connect.config import read_manifest
from anvil_serving.connect.render import render
from anvil_serving.memory.lifecycle import publish_personal, withdraw_personal
from anvil_serving.native_memory_gateway.lifecycle import operate

manifest = read_manifest(sys.argv[2])
rendered = render(manifest)
assert render({key: value for key, value in manifest.items() if key != 'memory'}) == rendered
try:
    user_memory.governed_enrollment(manifest, 'fixture-subject')
except manage.ManageError as error:
    assert 'Governed memory enrollment is unavailable' in str(error)
else:
    raise AssertionError('missing receipt storage should be refused')
"""
    checked = subprocess.run(
        [sys.executable, "-I", "-S", "-c", check, str(manager), str(declaration)],
        cwd=tmp_path, capture_output=True, text=True, timeout=10,
    )
    assert checked.returncode == 0, checked.stderr
