import hashlib
import json
import subprocess
import sys
from pathlib import Path

from anvil_serving.benchmarking import records


ROOT = Path(__file__).resolve().parents[1]
FINDINGS = ROOT / "docs" / "findings"
STEM = "2026-12-05-anvil-forge-qwen4-lora-v2"
FINDING = FINDINGS / f"{STEM}.md"
EVIDENCE = FINDINGS / f"{STEM}-evidence"
FINALIZER = (
    ROOT / "skills" / "anvil-serving-benchmark-docs" / "scripts" / "finalize_artifact_set.py"
)


def test_forge_v2_publication_manifest_and_hashes():
    manifest_path = EVIDENCE / "artifact-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema"] == "anvil-serving.benchmark-artifact-set/v1"
    assert manifest["bundle_size_policy_verified"] is True
    assert manifest["campaign"]["promotion_authorized"] is False
    assert manifest["campaign"]["decision_labels"] == ["challenger", "no-promotion"]

    roles = manifest["artifact_roles"]
    assert len(roles) == 10
    statuses = {role["role"]: role["status"] for role in roles}
    assert statuses["workload-manifest"] == "not-applicable"
    assert all(
        status == "retained"
        for role_name, status in statuses.items()
        if role_name != "workload-manifest"
    )

    raw_role = next(role for role in roles if role["role"] == "raw-run-evidence")
    assert len(raw_role["files"]) == 9

    for role in roles:
        for entry in role["files"]:
            target = EVIDENCE / entry["path"]
            assert target.is_file(), f"missing artifact file: {entry['path']}"
            payload = target.read_bytes()
            assert len(payload) == entry["bytes"]
            assert hashlib.sha256(payload).hexdigest() == entry["sha256"]

    finalized = subprocess.run(
        [sys.executable, str(FINALIZER), str(EVIDENCE / "artifact-manifest-source.json")],
        capture_output=True,
        text=True,
        check=True,
    )
    assert '"roles": 10' in finalized.stdout


def test_forge_v2_records_index_and_matrix_links():
    index = records.build_index(FINDINGS)
    matching = [rec for rec in index["records"] if rec["id"] == STEM]
    assert len(matching) == 1
    record = matching[0]
    assert record["gaps"] == []
    assert record["decision"]["promotion_authorized"] is False
    assert record["decision"]["labels"] == ["challenger", "no-promotion"]
    assert record["subject"]["hardware"] == "RTX PRO 6000"
    assert record["links"]["finding"] == f"{STEM}.md"

    finding_text = FINDING.read_text(encoding="utf-8")
    assert "<!-- benchmark-result-card/v1 -->" in finding_text
    assert "artifact-manifest.json" in finding_text
    assert "publication-summary.md" in finding_text
    assert "restoration.json" in finding_text

    matrix_files = [
        ROOT / "docs" / "findings" / "README.md",
        ROOT / "docs" / "benchmarks" / "runs.md",
        ROOT / "docs" / "BENCHMARKS.md",
        ROOT / "docs" / "benchmarks" / "hardware" / "rtx-pro-6000.md",
        ROOT / "docs" / "benchmarks" / "models" / "qwen4-35b-a3b.md",
        ROOT / "docs" / "benchmarks" / "rtx-pro-6000-audit.md",
    ]
    for path in matrix_files:
        assert STEM in path.read_text(encoding="utf-8"), f"missing finding link in {path}"
