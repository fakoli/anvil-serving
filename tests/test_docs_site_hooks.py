"""The documentation site's generated views stay tied to their sources."""

import importlib.util
import json
import shlex
from pathlib import Path
from types import SimpleNamespace

from anvil_serving.product_families import PRODUCT_FAMILIES

REPO = Path(__file__).resolve().parents[1]


def _hook(name):
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_journey_step_is_a_command_in_the_cli_manifest():
    manifest = json.loads((REPO / "docs" / "CLI-COMMAND-MANIFEST.json").read_text())
    commands = {command["path"] for command in manifest["commands"]}
    for family in PRODUCT_FAMILIES:
        assert (REPO / "docs" / "journeys" / f"{family.id}.md").is_file(), family.id
        for step in family.journey:
            words = shlex.split(step.cli)
            if family.id == "anvil-memory":
                assert words.pop(0) == "sudo", step.cli
            assert words[0] == "anvil-serving", step.cli
            path = []
            for word in words[1:]:
                if " ".join([*path, word]) not in commands:
                    break
                path.append(word)
            assert path, f"{family.id}/{step.stage}: {step.cli!r} names no CLI command"


def test_journey_views_render_every_family_and_step():
    hook = _hook("mkdocs_product_journeys")
    href = "../journeys/{}/".format
    cards, sheet = hook.render_cards(href), hook.render_cheatsheet(href)
    for family in PRODUCT_FAMILIES:
        page = hook.render(family)
        assert f'href="../journeys/{family.id}/"' in cards and family.name.replace("&", "&amp;") in cards
        assert page.count('class="av-step"') == len(family.journey)
        for step in family.journey:
            assert step.cli in page
            assert step.cli.replace("<", "&lt;").replace(">", "&gt;") in sheet


def test_record_views_escape_values_and_show_unrecorded_fields():
    hook = _hook("mkdocs_benchmark_records")
    record = {
        "id": "2026-01-02-x", "date": "2026-01-02", "title": "A <b>result</b>",
        "categories": ["capacity"], "decision": {"labels": "`challenger`, `no-promotion`"},
        "subject": {"model": ["m<1>", "m2"], "engine": "not recorded", "quantization": "fp8", "hardware": "RTX 5090"},
        "workload": {"context_tokens": [8192], "concurrency": "not recorded"},
        "headline": [{"metric": "TTFT p50", "value": 120, "unit": "ms", "condition": "C1"}],
        "limitations": ["one <task>"], "gaps": ["engine", "concurrency"],
        "artifacts": {"capacity": 2, "quality_suites": 0},
        "links": {"finding": "2026-01-02-x.md", "evidence_index": "2026-01-02-x-evidence/README.md"},
    }
    hook._index = {"not_recorded": "not recorded", "records": [record, {**record, "links": {"finding": None, "evidence_index": None}}]}
    href = "../findings/{}".format

    header = hook.render_record(record, href)
    assert "m&lt;1&gt;, m2" in header and "one &lt;task&gt;" in header
    assert header.count('class="is-gap"') == 2
    assert 'av-badge--info">challenger<' in header and 'av-badge--warn">no-promotion<' in header
    assert "\n\n" not in header  # one raw HTML block inside Markdown

    latest = hook.render_latest(5, href)
    assert latest.count('class="av-card"') == 1 and "A &lt;b&gt;result&lt;/b&gt;" in latest
    table = hook.render_table(href)
    assert table.count("<tr>") == 3 and table.count("Metric cards") == 1


def test_latest_markers_render_the_current_policy_on_both_landing_pages():
    """Both real marker entry points use the six-newest-finding policy."""
    hook = _hook("mkdocs_benchmark_records")
    def record(day: int) -> dict:
        identifier = f"2040-01-{day:02d}-finding"
        return {
            "id": identifier,
            "date": f"2040-01-{day:02d}",
            "title": f"Finding {day}",
            "categories": ["quality"],
            "decision": {"labels": ["no-promotion"]},
            "subject": {"hardware": "RTX PRO 6000"},
            "links": {"finding": f"{identifier}.md", "evidence_index": None},
        }

    class Files:
        def get_file_from_path(self, path):
            return SimpleNamespace(url_relative_to=lambda _page: f"generated/{path.removesuffix('.md')}/")

    hook._index = {"not_recorded": "not recorded", "records": [record(day) for day in range(8, 0, -1)]}
    files = Files()
    expected_target = "generated/findings/2040-01-08-finding/"

    for source, source_uri in (
        (REPO / "docs" / "index.md", "index.md"),
        (REPO / "docs" / "benchmarks" / "index.md", "benchmarks/index.md"),
    ):
        rendered = hook.on_page_markdown(
            source.read_text(encoding="utf-8"),
            SimpleNamespace(file=SimpleNamespace(src_uri=source_uri)),
            {},
            files,
        )

        assert "<!-- benchmark-records:latest:6 -->" not in rendered
        assert rendered.count(">Finding ") == 6
        assert "Finding 8" in rendered and "Finding 3" in rendered
        assert "Finding 2" not in rendered and "Finding 1" not in rendered
        assert f'href="{expected_target}"' in rendered


def test_metric_cards_preserve_units_conditions_and_text_results():
    hook = _hook("mkdocs_benchmark_records")
    headlines = [
        {"metric": "KV <cache>", "value": 12345, "unit": "tokens & more", "condition": "<shared>"},
        {"metric": "Flag", "value": True, "unit": None, "condition": None},
        {"metric": "Answer", "value": "x < y", "unit": None, "condition": "a & b"},
    ]
    html = hook.render_metrics(headlines)
    assert "12,345" in html and "tokens &amp; more" in html and "&lt;shared&gt;" in html
    assert "KV &lt;cache&gt;" in html and 'aria-hidden="true"' in html
    assert "<li>Answer" in html and "x &lt; y" in html and "a &amp; b" in html
    assert "Flag: <b>True" in html and html.count("<dt>") == 1
    assert hook.render_metrics([]) == ""


def test_flash_metrics_on_comparison_and_dossier_match_standard_run():
    hook = _hook("mkdocs_benchmark_records")
    slug = "2026-12-15-deepseek-v41-flash-1214"
    bundle = REPO / "docs" / "findings" / f"{slug}-evidence"
    report = json.loads((bundle / "raw/lil-standard.json").read_text(encoding="utf-8"))
    config = json.loads((bundle / "configuration.json").read_text(encoding="utf-8"))
    pull = config["verified_pull"]
    assert pull["revision"] == config["revision"] and pull["repo_id"] == config["model"]
    assert pull["index"]["verified"] and pull["index"]["observed_hash"] == report["flare"]["package"]["file"]["sha256"]
    assert report["image"] == {"reference": config["image"], "revision": config["revision_flare"]}
    assert report["server"]["options"] == config["options"]
    assert report["flare"]["startup"] == {
        "ranks": config["tensor_parallel_size"], "kv_tokens": report["kv_tokens"],
        "concurrency": config["profiles"]["disk16"]["slots"],
    }
    metrics = json.loads((bundle / "summary.json").read_text(encoding="utf-8"))["headline_results"]
    results = report["summary"]
    empty = {row["concurrency"]: row for row in results["decode"] if row["context"] == 0}
    assert [item["value"] for item in metrics] == [
        round(empty[1]["tok_s"], 1), round(empty[16]["tok_s"], 1), report["kv_tokens"],
        results["prefill"]["32768"]["tok_per_sec"], results["prefill"]["131072"]["tok_per_sec"],
        round(empty[16]["per_user_tok_s"], 1),
    ]
    hook._index = {}
    hook._by_finding[f"findings/{slug}.md"] = {"headline": metrics}
    marker = f"<!-- benchmark-records:metrics:{slug} -->"
    for path in ("comparison.md", "models/deepseek-v41-flash.md", "hardware/rtx-pro-6000.md"):
        assert marker in (REPO / "docs/benchmarks" / path).read_text(encoding="utf-8")
        page = SimpleNamespace(file=SimpleNamespace(src_uri=f"benchmarks/{path}"))
        html = hook.on_page_markdown(marker, page, {}, None)
        assert html == hook.render_metrics(metrics) and "6,924,928" in html


def test_historical_samples_reuse_their_source_and_keep_denominators():
    hook = _hook("mkdocs_benchmark_records")
    samples = hook.benchmark_cards.load_cards(REPO / "docs")
    qwen, = samples["benchmarks/models/qwen4-35b-a3b.md"]
    assert samples[f"findings/{qwen['finding']}.md"] == [qwen]
    assert "32 requests" in qwen["condition"] and "concurrency 16" in qwen["condition"]
    assert qwen["metrics"][1]["value"] == 867.06
    assert qwen["metrics"][5]["value"] == 3644  # observed input, not nominal 4K
    html = hook.render_sample(qwen, "../findings/{}".format, link_finding=True)
    assert qwen["artifact"] in html and qwen["finding"] + ".md" in html
    quality, = samples["benchmarks/models/mistral-small-4.md"]
    assert "Suite failed" in quality["condition"]
    assert [(m["value"], m["total"]) for m in quality["metrics"]] == [(3, 10), (14, 30), (5, 10)]
    assert hook.render_metrics(quality["metrics"]).count("<meter ") == 3
    speech, = samples["benchmarks/models/nemotron35-asr.md"]
    assert speech["metrics"][1]["value"] == 6.24 and speech["metrics"][1]["unit"] == "%"
    failed, = samples["benchmarks/models/mimo-v26-flash.md"]
    assert failed["metrics"][0]["value"] == 0 and "mimo" in failed["model"]
    assert len(samples["findings/2026-08-28-comfyui-media-qualification.md"]) == 2


def test_card_sources_reject_ineligible_runs_and_invalid_selectors(tmp_path):
    import pytest

    cards = _hook("mkdocs_benchmark_records").benchmark_cards
    path = REPO / "docs/findings/2026-12-15-deepseek-v41-flash-1214-evidence/raw/qual/c1-4k.json"
    failed = json.loads(path.read_text(encoding="utf-8"))
    for source in ({}, {"legacy": True}, {"metrics": [["Speed", "tok/s", ["metrics", "throughput_tok_s"]]]}):
        with pytest.raises(ValueError):
            cards.sample(failed, source, path)
    with pytest.raises(ValueError):
        cards.sample({**failed, "performance_eligible": True, "completed": 0}, {}, path)
    source = {"model": "m", "condition": "probe", "metrics": [["Error", "fraction-to-percent", ["rate"]]]}
    for value in (True, float("nan"), "2", 10):
        with pytest.raises(ValueError):
            cards.sample({"rate": value}, source, path)
    (tmp_path / "benchmarks").mkdir()
    (tmp_path / "findings").mkdir()
    catalog = tmp_path / "benchmarks/card-sources.json"
    catalog.write_text('{"x-evidence/../../private.json":{}}', encoding="utf-8")
    with pytest.raises(ValueError, match="invalid benchmark card path"):
        cards.load_cards(tmp_path)


def test_card_sources_validate_selected_native_evidence():
    import pytest

    cards = _hook("mkdocs_benchmark_records").benchmark_cards
    catalog = json.loads((REPO / "docs/benchmarks/card-sources.json").read_text(encoding="utf-8"))

    def report(dossier):
        artifact, source = next((a, s) for a, s in catalog.items() if s.get("dossier") == dossier)
        path = REPO / "docs/findings" / artifact
        return json.loads(path.read_text(encoding="utf-8")), source, path

    capacity, source, path = report("qwen4-35b-a3b")
    with pytest.raises(ValueError, match="concurrency"):
        cards.sample({**capacity, "concurrency": 0}, source, path)
    quality, source, path = report("mistral-small-4")
    quality["suites"][source["suite"]]["status"] = "not_run"
    with pytest.raises(ValueError, match="invalid status"):
        cards.sample(quality, source, path)
    custom = {"model": "m", "condition": "test", "metrics": [["Count", "items", ["count"]]]}
    for schema in cards.evidence.BENCHMARK_SCHEMAS:
        with pytest.raises(ValueError, match="native"):
            cards.sample({"schema": schema, "count": 1}, custom, path)


def test_compare_models_uses_measured_arm_and_single_source():
    compare = _hook("benchmark_compare")
    profiles = compare.load_profiles(REPO / "docs")
    by_id = {profile["id"]: profile for profile in profiles}
    inkling, swift = by_id["inkling"], by_id["swift-ninfer"]
    assert inkling["finding"] == swift["finding"]
    assert inkling["gpu"] == "2 × RTX PRO 6000" and swift["gpu"] == "1 × RTX 5090"
    assert len([p for p in profiles if p["gpu"] == inkling["gpu"]]) >= 5
    runs = {run["id"]: run for profile in profiles for run in profile["runs"]}
    qwen = runs["qwen4.4096.16.unique"]
    assert qwen["requests"] == 32 and qwen["values"]["Aggregate output"] == 867.06
    assert qwen["values"]["Prompt length"] == 3644
    assert qwen["source"].endswith("/qwen4-1p1d-c16-4k.json")
    assert runs["flash-1214-16.32768.1.shared"]["reasoning"] == "high"
    assert "</script>" not in compare.render(["</script>"]).removesuffix("</script>")


def test_compare_models_rejects_mislabeled_or_incomplete_runs():
    import pytest

    compare = _hook("benchmark_compare")
    path = REPO / "docs/findings/2026-12-15-deepseek-v41-flash-1214-evidence/raw"
    with pytest.raises(ValueError, match="model mismatch"):
        compare._run(path / "c16/32768-1.json", "some-other-model", "2 × RTX PRO 6000")
    for wrong_group in ("1 × RTX 5090", "1 × RTX PRO 6000", "unknown"):
        with pytest.raises(ValueError, match="GPU mismatch"):
            compare._run(path / "c16/32768-1.json", "DeepSeek-V4.1-Flash", wrong_group)
    with pytest.raises(ValueError, match="performance-eligible"):
        compare._run(path / "qual/c16-4k.json", "DeepSeek-V4.1-Flash", "2 × RTX PRO 6000")


def test_site_assets_refresh_when_contents_change(tmp_path):
    hook = _hook("mkdocs_benchmark_records")
    style = "stylesheets/extra.css"
    other = "https://example.test/other.css?v=1"
    config = {"docs_dir": str(tmp_path), "extra_css": [style, other]}
    path = tmp_path / style
    path.parent.mkdir()
    path.write_bytes(b"old")
    first, unchanged = hook.on_config(config)["extra_css"]
    assert first.startswith(style + "?v=") and unchanged == other
    assert hook.on_config(config)["extra_css"][0] == first
    path.write_bytes(b"new")
    assert hook.on_config(config)["extra_css"][0] != first
    assert hook.on_config(config)["extra_css"][0].count("?v=") == 1
