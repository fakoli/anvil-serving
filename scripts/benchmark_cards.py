"""Read selected historical measurements for the static documentation cards."""

from __future__ import annotations

import math
import re
from pathlib import Path

from anvil_serving import benchmark_evidence as evidence

CAPACITY_METRICS = (
    ("Decode per stream", "tok/s", "decode_tok_s_p50", "Median during generation"),
    ("Aggregate output", "tok/s", "throughput_tok_s", "All streams over the run"),
    ("Effective prefill", "tok/s", "effective_prefill_tok_s_p50", "Median, includes client wait"),
    ("First visible text", "ms", "ttft_p50_ms", "Median request latency"),
    ("End to end", "ms", "e2e_p50_ms", "Median request duration"),
    ("Prompt length", "tokens", "prompt_tokens_p50", "Median observed input"),
)


def _metric(label, unit, value, condition=""):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise ValueError(f"{label} needs a finite measurement")
    if unit == "fraction-to-percent":
        if not 0 <= value <= 1:
            raise ValueError(f"{label} needs a fraction in [0, 1]")
        value, unit = value * 100, "%"
    if isinstance(value, float):
        value = round(value, 2) if abs(value) >= 1 else float(f"{value:.4g}")
        if value.is_integer():
            value = int(value)
    return {"metric": label, "unit": unit, "value": value, "condition": condition}


def _capacity(raw, legacy):
    requests = raw.get("requests")
    eligible = "performance_eligible" not in raw if legacy else raw.get("performance_eligible") is True
    if (not eligible or type(requests) is not int
            or requests <= 0 or type(raw.get("completed")) is not int
            or raw["completed"] != requests or raw.get("failed", 0)):
        raise ValueError("capacity cards require a complete performance-eligible report")
    workload = [
        f"{requests} requests", f"Requested concurrency {raw['concurrency']}",
    ]
    if legacy:
        workload.append("Historical run without an eligibility flag")
    if raw.get("prompt_cache_mode"):
        workload.append(f"{raw['prompt_cache_mode']} prompts")
    if raw.get("response_words"):
        workload.append(f"{raw['response_words']}-word target")
    effort = raw.get("serve_flags", {}).get("reasoning_effort")
    if effort:
        workload.append(f"{effort} reasoning")
    return " · ".join(workload), [
        _metric(label, unit, raw["metrics"][key], note)
        for label, unit, key, note in CAPACITY_METRICS
    ]


def _quality(summary, name):
    matches = [s for s in summary["quality"]["suites"] if s["name"] == name]
    if len(matches) != 1:
        raise ValueError(f"expected one valid suite named {name}")
    # Historical reports can include unexecuted sibling suites. Validate
    # the selected counts and status independently of those siblings.
    errors = evidence._validate_summary({"quality": {"suites": matches}})
    if errors:
        raise ValueError(", ".join(errors))
    suite = matches[0]
    condition = f"Suite {suite['status']} · {name}"
    if suite["evidence_use"] == "diagnostic" or summary["validation_errors"]:
        condition += " · Diagnostic only"

    def count(label, numerator, denominator, note):
        return {**_metric(label, f"of {denominator}", numerator, note), "total": denominator}

    return condition, [
        count("Fully correct", suite["fully_correct_items"], suite["items"], "All attempts passed"),
        count("Passing attempts", suite["passed_attempts"], suite["attempts"], "Individual trials"),
        count("Met threshold", suite["threshold_passed_items"], suite["items"], "Suite pass rule"),
    ]


def _custom_metrics(raw, selectors):
    if not 1 <= len(selectors) <= 6:
        raise ValueError("choose one to six measurements")
    metrics = []
    for label, unit, path in selectors:
        if not isinstance(path, list) or not path:
            raise ValueError(f"missing JSON path for {label}")
        value = raw
        for key in path:
            if not isinstance(key, str) and not (type(key) is int and key >= 0):
                raise ValueError(f"invalid JSON key for {label}")
            value = value[key]
        metrics.append(_metric(label, unit, value))
    return metrics


def sample(raw, source, path):
    """Keep one model, one measured workload and its sibling counts together."""
    if sum(key in source for key in ("metrics", "suite", "legacy")) > 1:
        raise ValueError("conflicting benchmark card sources")
    if "metrics" in source:
        if (raw.get("performance_eligible", True) is not True
                or raw.get("schema") in evidence.BENCHMARK_SCHEMAS
                or evidence._artifact_kind(raw) is not None):
            raise ValueError("use native selectors for benchmark reports")
        return source["model"], source["condition"], _custom_metrics(raw, source["metrics"])
    summary = evidence.summarize_payload(raw, path)
    if "suite" in source:
        condition, metrics = _quality(summary, source["suite"])
    elif summary["kind"] == "capacity":
        if summary["validation_errors"]:
            raise ValueError(", ".join(summary["validation_errors"]))
        condition, metrics = _capacity(raw, source.get("legacy") is True)
    else:
        raise ValueError("select a named quality suite or a capacity report")
    return summary["model"], " · ".join(filter(None, [source.get("condition"), condition])), metrics


def load_cards(docs: Path) -> dict[str, list[dict]]:
    """Resolve the curated catalog only within its public finding directories."""
    catalog = evidence._load_json(docs / "benchmarks/card-sources.json")
    root = (docs / "findings").resolve()
    pages = {}
    for artifact, source in catalog.items():
        path = root / artifact
        parts = Path(artifact).parts
        if (Path(artifact).as_posix() != artifact or Path(artifact).is_absolute() or "\\" in artifact
                or ".." in parts or path.suffix != ".json" or path.resolve() != path):
            raise ValueError(f"invalid benchmark card path {artifact}")
        if parts[0] == "artifacts" and len(parts) > 2:
            slug = parts[1]
        elif parts[0].endswith("-evidence"):
            slug = parts[0].removesuffix("-evidence")
        else:
            raise ValueError(f"expected an evidence bundle for {artifact}")
        finding = f"findings/{slug}.md"
        targets = [finding]
        if "dossier" in source:
            if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", source["dossier"]):
                raise ValueError(f"invalid model dossier in {artifact}")
            targets.append(f"benchmarks/models/{source['dossier']}.md")
        try:
            model, condition, metrics = sample(evidence._load_json(path), source, path)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ValueError(f"cannot render benchmark cards from {artifact}: {exc}") from exc
        for page in targets:
            if not (docs / page).is_file():
                raise ValueError(f"missing card destination {page}")
            pages.setdefault(page, []).append({
                "finding": slug, "artifact": artifact, "model": model,
                "condition": condition, "metrics": metrics,
            })
    return pages
