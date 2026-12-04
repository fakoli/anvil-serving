import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

from anvil_serving.benchmarking import records


ROOT = Path(__file__).resolve().parents[1]
FINDINGS = ROOT / "docs" / "findings"
STEM = "2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark"
FINDING = FINDINGS / f"{STEM}.md"
EVIDENCE = FINDINGS / f"{STEM}-evidence"
FINALIZER = (
    ROOT / "skills" / "anvil-serving-benchmark-docs" / "scripts" / "finalize_artifact_set.py"
)
PLOTTER = (
    ROOT / "skills" / "anvil-serving-benchmark-docs" / "scripts" / "plot_benchmark_matrix.py"
)
REQUIRED_DOSSIER_HEADINGS = [
    "## Current status and review date",
    "## Immutable identity",
    "## Tested hardware and topology",
    "## Engine, quantization, KV, context, and concurrency recipe",
    "## Evidence by measurement class",
    "## Decision and promotion state",
    "## Failures and gotchas",
    "## Dated run history",
]


def test_1p1d_publication_manifest_and_hashes():
    manifest_path = EVIDENCE / "artifact-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema"] == "anvil-serving.benchmark-artifact-set/v1"
    assert manifest["bundle_size_policy_verified"] is True
    assert manifest["campaign"]["promotion_authorized"] is True
    assert "anvil-serving.benchmark/v1" in manifest["native_evidence_schemas"]
    roles = manifest["artifact_roles"]
    assert len(roles) == 10
    assert all(role["status"] == "retained" for role in roles)

    raw_role = next(role for role in roles if role["role"] == "raw-run-evidence")
    assert len(raw_role["files"]) == 52

    results_text = (EVIDENCE / "raw" / "benchmark-results.json").read_text(encoding="utf-8")
    assert '"t2_swift15_secondary"' in results_text
    assert ("mid" + "mod") not in results_text.lower()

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


def test_1p1d_graph_manifest_is_deterministic():
    svg_path = EVIDENCE / "graphs" / "four-stack-comparison.svg"
    data_path = EVIDENCE / "graphs" / "four-stack-comparison-data.json"
    before_svg = svg_path.read_bytes()
    before_data = data_path.read_bytes()
    assert b'data-anvil-schema="anvil-serving.benchmark-graph-data/v1"' in before_svg

    subprocess.run(
        [sys.executable, str(PLOTTER), str(EVIDENCE / "graph-manifest.json")],
        capture_output=True,
        text=True,
        check=True,
    )
    assert svg_path.read_bytes() == before_svg
    assert data_path.read_bytes() == before_data


def test_1p1d_records_index_and_matrix_links():
    index = records.build_index(FINDINGS)
    matching = [rec for rec in index["records"] if rec["id"] == STEM]
    assert len(matching) == 1
    record = matching[0]
    assert record["gaps"] == []
    assert record["decision"]["promotion_authorized"] is True
    assert "promoted" in record["decision"]["labels"]
    assert "current" in record["decision"]["labels"]
    assert record["subject"]["hardware"] == "RTX PRO 6000 + RTX 5090"
    assert record["artifacts"]["capacity"] == 51
    assert record["links"]["finding"] == f"{STEM}.md"

    finding_text = FINDING.read_text(encoding="utf-8")
    assert "<!-- benchmark-result-card/v1 -->" in finding_text
    assert "publication-summary.md" in finding_text
    assert "graphs/four-stack-comparison.svg" in finding_text

    pub_summary = (EVIDENCE / "publication-summary.md").read_text(encoding="utf-8")
    assert "<!-- benchmark-publication-summary/v1 -->" in pub_summary
    for section in ("## Canonical facts", "## X / short post", "## Reddit", "## Screenshot alt text", "## Claim ledger"):
        assert section in pub_summary
    x_match = re.search(r"## X / short post\s+```text\n(.+?)\n```", pub_summary, re.S)
    assert x_match is not None and len(x_match.group(1).strip()) <= 260
    reddit_match = re.search(r"\*\*Title:\*\*\s*`(.+?)`", pub_summary)
    assert reddit_match is not None and len(reddit_match.group(1).strip()) <= 120

    matrix_files = [
        ROOT / "docs" / "findings" / "README.md",
        ROOT / "docs" / "benchmarks" / "runs.md",
        ROOT / "docs" / "benchmarks" / "decisions.md",
        ROOT / "docs" / "BENCHMARKS.md",
        ROOT / "docs" / "benchmarks" / "hardware" / "rtx-pro-6000.md",
        ROOT / "docs" / "benchmarks" / "hardware" / "rtx-5090.md",
        ROOT / "docs" / "benchmarks" / "models" / "inkling-2-mini.md",
        ROOT / "docs" / "benchmarks" / "models" / "glm53-flash.md",
        ROOT / "docs" / "benchmarks" / "models" / "swift15-qwen38-27b.md",
        ROOT / "docs" / "benchmarks" / "rtx-pro-6000-audit.md",
    ]
    for path in matrix_files:
        assert STEM in path.read_text(encoding="utf-8"), f"missing finding link in {path}"

    models_index = (ROOT / "docs" / "benchmarks" / "models" / "index.md").read_text(encoding="utf-8")
    assert "inkling-2-mini.md" in models_index and "2026-12-03" in models_index

    for dossier_name in ("inkling-2-mini.md", "swift15-qwen38-27b.md", "glm53-flash.md"):
        dossier = (ROOT / "docs" / "benchmarks" / "models" / dossier_name).read_text(encoding="utf-8")
        assert "<!-- benchmark-dossier/v2 -->" in dossier
        for heading in REQUIRED_DOSSIER_HEADINGS:
            assert heading in dossier, f"missing {heading} in {dossier_name}"
        assert "2026-12-03" in dossier.split("## Dated run history", 1)[1]
