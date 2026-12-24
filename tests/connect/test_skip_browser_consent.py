import json
from pathlib import Path

import pytest

from anvil_serving.connect.config import ManifestError, validate_manifest
from anvil_serving.connect.render import render_for_inspection


def test_skip_browser_consent_is_validated_and_changes_only_authelia():
    value = json.loads((Path(__file__).parents[2] / "connect/examples/deployment.json").read_text())
    before = render_for_inspection(value)["files"]
    gateway_client_header = f"      - client_id: '{value['gateway']['oidc']['client_id']}'\n"
    before_gateway_block = before["authelia/configuration.yml"].split(gateway_client_header, 1)[1].split("      - client_id:", 1)[0]
    assert "        consent_mode: implicit\n" not in before_gateway_block

    value["authelia"]["skip_browser_consent"] = True
    normalized = validate_manifest(value)
    assert validate_manifest(normalized) == normalized
    assert normalized["authelia"]["skip_browser_consent"] is True
    after = render_for_inspection(value)["files"]
    after_gateway_block = after["authelia/configuration.yml"].split(gateway_client_header, 1)[1].split("      - client_id:", 1)[0]
    assert "        consent_mode: implicit\n" in after_gateway_block
    assert {name for name in before if before[name] != after[name]} == {"authelia/configuration.yml", "managed.json"}

    value["authelia"]["skip_browser_consent"] = False
    disabled = validate_manifest(value)
    assert disabled["authelia"]["skip_browser_consent"] is False
    disabled_files = render_for_inspection(disabled)["files"]
    disabled_gateway_block = disabled_files["authelia/configuration.yml"].split(gateway_client_header, 1)[1].split("      - client_id:", 1)[0]
    assert "        consent_mode: implicit\n" not in disabled_gateway_block

    for invalid in (1, 0, "true", None, []):
        value["authelia"]["skip_browser_consent"] = invalid
        with pytest.raises(ManifestError, match=r"\$\.authelia"):
            validate_manifest(value)
