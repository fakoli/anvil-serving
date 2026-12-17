"""Check the retained QAD evidence without contacting a serving endpoint."""

import json
from pathlib import Path
import runpy
import subprocess
import sys


BUNDLE = Path(__file__).resolve().parents[1] / "docs/findings/2026-12-17-deepseek-v41-flash-1214-qad-evidence"


def test_qad_measurements_include_failed_streams_and_reconcile_counters():
    measured = runpy.run_path(str(BUNDLE / "derive.py"))["derive"](BUNDLE)
    assert measured == json.loads((BUNDLE / "measurements.json").read_text())
    assert measured["completion"]["old"]["requests"] == 25
    assert measured["completion"]["old"]["failed_stream_validation"] == 2
    assert measured["completion"]["old"]["length_limited"] == 12
    assert sum(cell["requests"] for arm in measured["scout"].values() for cell in arm.values()) == 486
    summary = json.loads((BUNDLE / "summary.json").read_text())
    qad = measured["speed"]["qad"]
    assert [item["value"] for item in summary["headline_results"]] == [
        round(qad["decode"]["c1_k0"], 1), round(qad["decode"]["c16_k0"], 1),
        qad["kv_tokens"], qad["prefill"]["131072"],
    ]


def test_optimized_python_refuses_incomplete_evidence_before_overwriting(tmp_path):
    script = tmp_path / "derive.py"
    script.write_bytes((BUNDLE / "derive.py").read_bytes())
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "old-standard.json").write_text('{"status":"incomplete"}')
    output = tmp_path / "measurements.json"
    output.write_text("preserve previous measurements\n")
    result = subprocess.run([sys.executable, "-O", str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert "old: incomplete standard run" in result.stderr
    assert output.read_text() == "preserve previous measurements\n"
