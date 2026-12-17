"""Recompute publication measurements from the retained, sanitized sources."""
from pathlib import Path
import json
from statistics import median


def require(condition, message):
    if not condition:
        raise ValueError(message)


def derive(root):
    def read(name):
        return json.loads((root / name).read_text())

    output = {"speed": {}, "completion": {}, "scout": {}, "memory": {}}
    for arm in ["old", "qad"]:
        report = read(f"raw/{arm}-standard.json")
        require(report["status"] == "complete", f"{arm}: incomplete standard run")
        output["speed"][arm] = {
            "decode": {
                f"c{cell['concurrency']}_k{cell['context']}": cell["tok_s"]
                for cell in report["summary"]["decode"]
            },
            "prefill": {
                context: cell["tok_per_sec"]
                for context, cell in report["summary"]["prefill"].items()
            },
            "kv_tokens": report["flare"]["startup"]["kv_tokens"],
        }
        requests, failures = [], []
        for suffix in ["single", "multi", "long"]:
            diagnostic = read(f"raw/{arm}-{suffix}.json")
            requests.extend(diagnostic["request_timings"])
            failures.extend(diagnostic["failures"])
        output["completion"][arm] = {
            "requests": len(requests) + len(failures),
            "failed_stream_validation": len(failures),
            "visible": sum(row["content_chunks"] > 0 for row in requests),
            "normal_stop": sum("stop" in row["finish_reasons"] for row in requests),
            "length_limited": sum("length" in row["finish_reasons"] for row in requests)
            + sum("length" in row["response_metadata"]["finish_reasons"] for row in failures),
            "single_e2e_ms_p50": read(f"raw/{arm}-single.json")["metrics"]["e2e_p50_ms"],
            "single_completion_tokens_mean": read(f"raw/{arm}-single.json")["metrics"]["completion_tokens_mean"],
        }
    for arm in ["base", "long", "short", "interactive", "throughput", "restore"]:
        output["scout"][arm] = {}
        for concurrency in [1, 8, 16]:
            requests, rates, block_decode, points = [], [], [], []
            counters = {}
            for repeat in range(3):
                name = f"raw/scout/{arm}.{repeat}.{concurrency}"
                report = read(name + ".json")
                telemetry = read(name + ".telemetry.json")
                require(report["failed"] == 0, f"{name}: failed requests")
                require(report["client_concurrency_observed_max"] == concurrency, f"{name}: client concurrency mismatch")
                require(max(p["metrics"]["flare_active_requests"] for p in telemetry) == concurrency, f"{name}: engine concurrency mismatch")
                before, after = telemetry[0]["metrics"], telemetry[-1]["metrics"]
                rows = report["request_timings"]
                generated = sum(row["output_tokens"] for row in rows)
                for key, expected in [
                    ("requests_admitted_total", len(rows)),
                    ("requests_completed_total", len(rows)),
                    ("requests_failed_total", 0),
                    ("requests_cancelled_total", 0),
                    ("generated_tokens_total", generated),
                ]:
                    require(after["flare_" + key] - before["flare_" + key] == expected, f"{name}: {key} mismatch")
                require(all(row["finish_reasons"] == ["stop"] and row["content_chunks"] for row in rows), f"{name}: incomplete or empty response")
                for key in before.keys() | after.keys():
                    counters[key] = counters.get(key, 0) + after.get(key, 0) - before.get(key, 0)
                requests.extend(rows)
                points.extend(telemetry)
                rates.append(generated / (report["wall_clock_ms"] / 1000))
                block_decode.append(median(row["decode_tok_s"] for row in rows))

            def total(name):
                return sum(value for key, value in counters.items() if key.startswith("flare_speculative_" + name + "{"))

            rounds = total("rounds_total")
            output["scout"][arm][f"c{concurrency}"] = {
                "requests": len(requests),
                "decode_median": median(row["decode_tok_s"] for row in requests),
                "aggregate_median": median(rates),
                "aggregate_blocks": rates,
                "decode_blocks": block_decode,
                "first_output_ms_median": median(row["time_to_first_output_ms"] for row in requests),
                "visible_ms_median": median(row["ttft_ms"] for row in requests),
                "e2e_ms_median": median(row["e2e_ms"] for row in requests),
                "output_tokens_median": median(row["output_tokens"] for row in requests),
                "cache_reused_tokens": counters["flare_cache_reused_tokens_total"],
                "prompt_tokens": sum(row["prompt_tokens"] for row in requests),
                "rounds": rounds,
                "offered_per_round": total("offered_drafts_total") / rounds,
                "emitted_per_round": total("emitted_tokens_total") / rounds,
                "gpu_ms_per_round": total("gpu_nanoseconds_total") / rounds / 1e6,
                "min_host_available_gib": min(p["available"] for p in points) / 2**20,
                "max_cgroup_gib": max(p["usage"] for p in points) / 2**30,
                "samples": len(points),
            }
    memory = read("raw/ram-attribution.json")
    for label, phase in [("old", "pre-unload"), ("qad", "post-load")]:
        snapshot = memory[phase]
        output["memory"][label] = {
            "container_gib": snapshot["container"]["current"],
            "available_gib": snapshot["MemAvailable"],
            "host_footprint_estimate_gib": memory["pre-load"]["MemAvailable"] - snapshot["MemAvailable"],
        }
    return output


if __name__ == "__main__":
    directory = Path(__file__).resolve().parent
    (directory / "measurements.json").write_text(json.dumps(derive(directory), indent=2) + "\n")
