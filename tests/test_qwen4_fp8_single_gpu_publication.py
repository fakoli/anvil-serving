import hashlib
import json
import subprocess
import sys
from pathlib import Path

from anvil_serving.benchmarking import records


ROOT = Path(__file__).resolve().parents[1]
FINDINGS = ROOT / "docs" / "findings"
STEM = "2026-12-09-qwen4-35b-a3b-fp8-single-gpu"
EVIDENCE = FINDINGS / f"{STEM}-evidence"
FINALIZER = (
    ROOT / "skills" / "anvil-serving-benchmark-docs" / "scripts" / "finalize_artifact_set.py"
)


def test_qwen4_fp8_single_gpu_publication_manifest_is_deterministic_and_bounded():
    manifest_path = EVIDENCE / "artifact-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema"] == "anvil-serving.benchmark-artifact-set/v1"
    assert manifest["campaign"]["promotion_authorized"] is False
    assert manifest["native_evidence_schemas"] == []
    assert manifest["bundle_size_policy_verified"] is True

    for role in manifest["artifact_roles"]:
        for entry in role["files"]:
            payload = (EVIDENCE / entry["path"]).read_bytes()
            assert len(payload) == entry["bytes"]
            assert hashlib.sha256(payload).hexdigest() == entry["sha256"]

    before = manifest_path.read_bytes()
    finalized = subprocess.run(
        [sys.executable, str(FINALIZER), str(EVIDENCE / "artifact-manifest-source.json")],
        capture_output=True,
        text=True,
        check=True,
    )
    assert '"roles": 10' in finalized.stdout
    assert manifest_path.read_bytes() == before


def test_qwen4_fp8_single_gpu_publication_marks_remaining_gates():
    summary = json.loads((EVIDENCE / "summary.json").read_text(encoding="utf-8"))
    assert summary["complete"] is False
    assert summary["workload"]["context_tokens"] == 1_048_576
    assert summary["workload"]["concurrency"] == [1, 4]
    assert summary["measurement"]["sample_counts"] == {
        "capacity_c1_shared": 4,
        "capacity_c4_shared": 4,
        "capacity_c1_unique_8k": 4,
        "context_boundary": 1,
        "multimodal_cases": 4,
        "quality_control": 128,
    }
    restoration_role = next(
        role for role in json.loads((EVIDENCE / "artifact-manifest.json").read_text(encoding="utf-8"))["artifact_roles"]
        if role["role"] == "restoration"
    )
    assert restoration_role["status"] == "missing"
    assert restoration_role["files"] == []

    index = records.build_index(FINDINGS)
    record = next(item for item in index["records"] if item["id"] == STEM)
    assert record["decision"]["promotion_authorized"] is False
    assert record["decision"]["labels"] == ["no-promotion"]
