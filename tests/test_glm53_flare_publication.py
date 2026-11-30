"""Keep the bounded comparison consistent with its retained public evidence."""

import hashlib
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FINDING = ROOT / "docs/findings/2026-11-30-glm53-flare-az-focus.md"
BUNDLE = FINDING.with_name(FINDING.stem + "-evidence")


def read_json(relative_path):
    return json.loads((BUNDLE / relative_path).read_text(encoding="utf-8"))


def test_flare_publication_matches_retained_evidence():
    summary = read_json("summary.json")
    projection = read_json("raw/benchmark-results.json")
    finding = FINDING.read_text(encoding="utf-8")
    publication = (BUNDLE / "publication-summary.md").read_text(encoding="utf-8")
    assert summary["decision"]["decision_labels"] == ["no-promotion"]
    assert summary["decision"]["promotion_authorized"] is False
    assert projection["decision"]["promotion_authorized"] is False
    assert summary["complete"] is False
    assert summary["comparison_evidence"] is None
    assert len(summary["headline_results"]) == 3

    gates = {gate["name"]: gate["result"] for gate in summary["gates"]}
    for suite, gate_name, numerator in (
        ("matched_full60", "full-60 quality", "correct"),
        ("swe_scout", "SWE scout", "resolved"),
        ("raw_agentic", "raw agentic", "passed"),
    ):
        for arm in ("flare", "az_focus"):
            result = projection["quality"][suite][arm]
            score = f'{result[numerator]}/{result["attempted"]}'
            assert score in gates[gate_name]
            assert score in finding and score in publication

    for arm in ("flare", "az_focus"):
        cold = projection["cold_three_request"][arm]
        assert cold["correct"] == cold["attempted"] == 3
        value = f'{cold["summed_request_seconds"]:.2f}'
        assert value in summary["headline_results"][0]["value"]
        assert value in finding and value in publication

    graph = read_json("graphs/cold-latency-data.json")
    assert len(graph["charts"]) == 2
    for chart in graph["charts"]:
        metric = chart["metric"].removeprefix("metrics.")
        assert metric in {"e2e_p50_ms", "e2e_p95_ms"}
        assert len(chart["series"]) == 2
        for series in chart["series"]:
            assert len(series["points"]) == 2
            for cell_index, point in enumerate(series["points"]):
                raw = (BUNDLE / point["artifact"]).read_bytes()
                native = json.loads(raw)
                assert hashlib.sha256(raw).hexdigest() == point["artifact_sha256"]
                timings = sorted(row["e2e_ms"] for row in native["request_timings"])
                assert len(timings) == native["completed"] == 4
                assert native["failed"] == 0
                nearest_rank = timings[1] if metric == "e2e_p50_ms" else timings[-1]
                assert point["value"] == native["metrics"][metric] == nearest_rank
                if metric == "e2e_p50_ms":
                    value = f"{nearest_rank / 1000:.2f}"
                    headline = summary["headline_results"][cell_index + 1]
                    assert "nearest-rank p50" in headline["metric"]
                    assert value in headline["value"] and value in finding
                    if cell_index == 1:
                        assert value in publication

    manifest = read_json("artifact-manifest.json")
    assert manifest["campaign"]["promotion_authorized"] is False
    declared_paths = set()
    for role in manifest["artifact_roles"]:
        for entry in role["files"]:
            raw = (BUNDLE / entry["path"]).read_bytes()
            assert len(raw) == entry["bytes"]
            assert hashlib.sha256(raw).hexdigest() == entry["sha256"]
            declared_paths.add(entry["path"])
    assert declared_paths == {
        path.relative_to(BUNDLE).as_posix()
        for path in BUNDLE.rglob("*")
        if path.is_file()
        and path.name not in {"artifact-manifest.json", "artifact-manifest-source.json"}
    }
