"""Build the comparison picker from reviewed, hardware-specific capacity runs."""

import json
import re
from pathlib import Path

from anvil_serving import benchmark_evidence as evidence
from scripts import benchmark_cards


# Exact public labels used by the selected historical reports. Verify count
# as well as family. New spellings need review against the dated finding.
GPU_GROUPS = {
    "2 × RTX PRO 6000": {
        "2x RTX PRO 6000 Blackwell Max-Q", "2x-rtx-pro-6000",
        "dual-rtx-pro-6000-maxq", "dual-rtx-pro-6000-blackwell-max-q",
    },
    "1 × RTX PRO 6000": {"rtx-pro-6000-maxq-tp1", "RTX PRO 6000 Blackwell Max-Q"},
    "1 × RTX 5090": {"1x RTX 5090", "rtx5090-primary"},
}


def _run(path, expected_model, gpu):
    raw = evidence._load_json(path)
    model, _, metrics = benchmark_cards.sample(raw, {}, path)
    if model != expected_model or raw.get("model") != expected_model:
        raise ValueError(f"comparison model mismatch in {path}")
    if raw.get("gpu") not in GPU_GROUPS.get(gpu, ()):
        raise ValueError(f"comparison GPU mismatch in {path}")
    for key in ("context_tokens", "concurrency", "max_tokens"):
        if type(raw.get(key)) is not int or raw[key] <= 0:
            raise ValueError(f"invalid {key} in {path}")
    if type(raw.get("response_words")) is not int or raw["response_words"] < 0:
        raise ValueError(f"missing output target in {path}")
    if raw.get("prompt_cache_mode") not in {"shared", "unique"}:
        raise ValueError(f"unknown cache mode in {path}")
    completion = benchmark_cards._metric("Output tokens", "tokens", raw["metrics"]["completion_tokens_p50"])
    if any(item["value"] < 0 for item in [*metrics, completion]):
        raise ValueError(f"negative measurement in {path}")
    flags = raw["serve_flags"]
    return {
        "context": raw["context_tokens"], "concurrency": raw["concurrency"],
        "requests": raw["requests"], "limit": raw["max_tokens"],
        "words": raw["response_words"], "cache": raw["prompt_cache_mode"],
        "reasoning": flags.get("reasoning_effort") or flags["thinking_mode"],
        "values": {metric["metric"]: metric["value"] for metric in metrics},
        "completion": completion["value"],
    }


def load_profiles(docs: Path):
    # GPU count and topology belong to the arm, not the parent finding.
    root = (docs / "findings").resolve()
    catalog = evidence._load_json(docs / "benchmarks/comparison-sources.json")
    if not catalog:
        raise ValueError("empty comparison catalog")
    profiles = []
    seen = set()
    for key, profile in catalog.items():
        folder = profile["folder"]
        if not re.fullmatch(r"[a-z0-9-]+", key) or not re.fullmatch(
            r"[a-z0-9-]+-evidence(?:/[a-z0-9-]+)*", folder
        ):
            raise ValueError(f"invalid comparison profile {key}")
        finding = folder.split("/")[0].removesuffix("-evidence")
        if not (root / f"{finding}.md").is_file() or not profile["files"]:
            raise ValueError(f"missing comparison evidence for {key}")
        runs = []
        for filename in profile["files"]:
            path = root / folder / filename
            if (not re.fullmatch(r"[a-zA-Z0-9._-]+\.json", filename)
                    or path.resolve() != path or path in seen):
                raise ValueError(f"invalid or duplicate comparison source {filename}")
            seen.add(path)
            run = _run(path, profile["model"], profile["gpu"])
            run["source"] = f"{folder}/{filename}"
            run["id"] = f"{key}.{run['context']}.{run['concurrency']}.{run['cache']}"
            runs.append(run)
        if len({run["id"] for run in runs}) != len(runs):
            raise ValueError(f"ambiguous comparison runs in {key}")
        runs.sort(key=lambda run: (run["context"], run["concurrency"], run["cache"]))
        profiles.append({
            "id": key, "name": profile["name"], "setup": profile["setup"],
            "gpu": profile["gpu"], "note": profile.get("note", ""),
            "finding": finding, "runs": runs,
        })
    return profiles


def render(profiles):
    data = json.dumps(profiles, allow_nan=False, separators=(",", ":")).replace("<", r"\u003c")
    return f'<script type="application/json" id="compare-data">{data}</script>'
