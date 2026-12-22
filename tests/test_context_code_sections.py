"""Tests for stdlib-only code-aware section expansion (v5) and section-level RRF."""

from dataclasses import replace

import pytest

from anvil_serving.benchmarking import context_replay as replay
from anvil_serving.context import providers, sections
from anvil_serving.context.export import ContextError, Snapshot
from anvil_serving.context.search import search
from tests.test_context_authority import authorized


def _assert_line_invariants(data: bytes, start: int, end: int, limit: int = 4096):
    assert 0 <= start < end <= len(data)
    assert end - start <= limit
    assert start == 0 or data[start - 1] == 10
    assert end == len(data) or data[end - 1] == 10
    data[start:end].decode("utf-8")


def _lookup_v5(tmp_path, files, query, *, field_index=True):
    auth, original, _, _ = authorized(tmp_path, files)
    auth.replace(None)
    auth._field_index = field_index
    grant = replace(original.grant)
    auth.replace(grant)
    permit = auth.bind(grant.caller, grant.destination, grant.collection)
    result = search(permit, query, strategy="v5")
    result.verify(permit)
    return result, permit


def test_python_ast_enclosing_function_and_decorators():
    padding = b"x = 0\n" * 180
    func = (
        b"@dec_one\n"
        b"@dec_two\n"
        b"async def compute_widget(alpha):\n"
        b"    # step one\n"
        b"    total = alpha + 1\n"
        b"    return total * 2\n"
    )
    data = padding + func + b"\ndef other():\n    return 9\n"
    hit = data.index(b"return total * 2")
    label, left, right = sections.expand_code_section("mod.py", data, hit, hit + 16)
    assert label == "mod.py"
    _assert_line_invariants(data, left, right)
    assert data[left:right] == func


def test_python_ast_prefers_nested_method_over_large_class():
    methods = []
    for i in range(65):
        methods.append(
            f"    def helper_{i}(self):\n"
            f"        val = {i} * 2\n"
            f"        return val + {i}\n\n".encode()
        )
    target = (
        b"    @staticmethod\n"
        b"    def target_needle(value):\n"
        b"        cleaned = value.strip()\n"
        b"        return cleaned.lower()\n\n"
    )
    data = b"class HugeService:\n" + b"".join(methods) + target
    assert len(data) > 4096
    hit = data.index(b"cleaned.lower()")
    _, left, right = sections.expand_code_section("svc.py", data, hit, hit + 15)
    _assert_line_invariants(data, left, right)
    assert data[left:right].rstrip(b"\n") == target.rstrip(b"\n")
    assert b"class HugeService" not in data[left:right]


def test_python_oversized_function_centers_around_match():
    header = b"def giant(n):\n"
    body = b"".join(f"    line_{i} = {i}\n".encode() for i in range(300))
    needle = b"    sentinel_needle = 42\n"
    tail = b"".join(f"    after_{i} = {i}\n".encode() for i in range(300))
    data = header + body + needle + tail
    assert len(data) > 4096
    hit = data.index(b"sentinel_needle")
    _, left, right = sections.expand_code_section("big.py", data, hit, hit + len(b"sentinel_needle"))
    _assert_line_invariants(data, left, right)
    chunk = data[left:right]
    assert b"sentinel_needle = 42" in chunk
    # Match should be roughly centered inside the 4096-byte window.
    rel = hit - left
    assert 1000 < rel < 3200


def test_python_decorators_partially_kept_when_function_barely_fits():
    dec_lines = [f"@decorator_{i}\n".encode() for i in range(25)]
    body = b"def tightly_packed():\n" + b"    a = 123456789\n" * 215
    data = b"# preamble\n" + b"".join(dec_lines) + body
    assert len(body) <= 4096 < len(b"".join(dec_lines) + body)
    hit = data.index(b"def tightly_packed")
    _, left, right = sections.expand_code_section("dec.py", data, hit, hit + 18)
    _assert_line_invariants(data, left, right)
    assert b"def tightly_packed" in data[left:right]
    assert data[left:right].endswith(b"    a = 123456789\n")


def test_python_syntax_error_falls_back_safely():
    data = (
        b"# padding\n" * 120
        + b"def broken(:\n"
        + b"    alpha = 1\n"
        + b"    needle_sym = alpha + 2\n"
        + b"    return needle_sym\n"
        + b"def next_fn():\n"
        + b"    return 0\n"
    )
    hit = data.index(b"needle_sym")
    _, left, right = sections.expand_code_section("bad.py", data, hit, hit + 10)
    _assert_line_invariants(data, left, right)
    assert b"needle_sym" in data[left:right]


def test_utf8_multibyte_and_no_trailing_newline():
    header = "# café résumé 日本語\n".encode() * 80
    func = "def greet(name):\n    msg = 'héllo 🌍 ' + name\n    return msg".encode()
    data = header + func
    hit = data.index("🌍".encode())
    _, left, right = sections.expand_code_section("i18n.py", data, hit, hit + len("🌍".encode()))
    _assert_line_invariants(data, left, right)
    assert data[left:right] == func


@pytest.mark.parametrize(
    ("name", "snippet"),
    [
        (
            "lib.rs",
            b"pub fn compute_total(x: i32) -> i32 {\n"
            b'    let ignored = "{ not a brace }";\n'
            b"    // } comment brace\n"
            b"    x + 42\n"
            b"}\n",
        ),
        (
            "app.ts",
            b"export async function fetchItem(id: string) {\n"
            b"    /* } block comment */\n"
            b"    const label = `${id}`;\n"
            b"    return label;\n"
            b"}\n",
        ),
        (
            "main.go",
            b"func handleReq(id int) int {\n"
            b"    total := id * 2\n"
            b"    return total\n"
            b"}\n",
        ),
        (
            "util.c",
            b"int add_nums(int a, int b) {\n"
            b"    int sum = a + b;\n"
            b"    return sum;\n"
            b"}\n",
        ),
        (
            "Service.java",
            b"public class Service {\n"
            b"    int calc(int x) {\n"
            b"        return x + 1;\n"
            b"    }\n"
            b"}\n",
        ),
    ],
)
def test_brace_language_enclosing_block(name, snippet):
    filler = b"// filler line for size threshold\n" * 60
    data = filler + snippet + b"\n// trailing\n"
    needle = snippet.splitlines()[-2].strip()
    hit = data.index(needle)
    _, left, right = sections.expand_code_section(name, data, hit, hit + len(needle))
    _assert_line_invariants(data, left, right)
    assert needle in data[left:right]
    # Should capture opening signature and closing brace.
    assert data[left:right].strip().endswith(b"}")


def test_indent_fallback_and_small_file_and_config_marker():
    small = b"tiny = 1\n"
    assert sections.expand_code_section("small.py", small, 0, 8) == ("small.py", 0, len(small))

    rb_block = b"def calculate_tax(amount)\n  rate = 0.08\n  amount * rate\nend\n"
    rb_data = b"# filler\n" * 150 + rb_block
    hit = rb_data.index(b"rate = 0.08")
    _, left, right = sections.expand_code_section("tax.rb", rb_data, hit, hit + 11)
    _assert_line_invariants(rb_data, left, right)
    assert b"rate = 0.08" in rb_data[left:right]

    toml_block = b"[worker]\nconcurrency = 8\nretry_limit = 3\n"
    toml_data = b"# filler line\n" * 100 + toml_block + b"[other]\nflag = true\n"
    hit = toml_data.index(b"retry_limit")
    _, left, right = sections.expand_code_section("cfg.toml", toml_data, hit, hit + 11)
    assert toml_data[left:right] == toml_block


def test_search_v5_returns_full_enclosing_function_and_preserves_v4(tmp_path):
    padding = b"# padding comment line\n" * 80
    target_fn = (
        b"def reconcile_invoice(amount, fee):\n"
        b"    subtotal = amount + fee\n"
        b"    tax = subtotal * 0.08\n"
        b"    adjusted = subtotal + tax\n"
        b"    rounded = round(adjusted, 2)\n"
        b"    return rounded\n"
    )
    files = {
        "billing.py": padding + target_fn + b"\ndef unrelated():\n    return 0\n",
        "archive/billing.py": padding + target_fn,
    }
    res_v5, permit_v5 = _lookup_v5(tmp_path, files, "How does reconcile_invoice compute rounded?")
    res_v5.verify(permit_v5)
    assert res_v5.records[0].label == "billing.py"
    assert res_v5.records[0].text.encode() == target_fn
    assert len(res_v5.wire()) <= 32768

    # Ensure v4 remains unchanged and v5 works through providers.native_search.
    res_v4 = search(permit_v5, "reconcile_invoice", strategy="v4")
    res_v4.verify(permit_v5)
    assert len(res_v4.records[0].text.encode()) < len(target_fn)

    wrapped = providers.native_search(permit_v5, "reconcile_invoice", strategy="v5")
    assert wrapped.evidence[0].text.encode() == target_fn


def test_search_v5_mixed_collection_requires_field_index(tmp_path):
    files = {
        "app.py": b"def alpha_task():\n    return 1\n",
        "notes.md": b"# Notes\nalpha_task documentation\n",
    }
    _, permit, _, _ = authorized(tmp_path, files)
    with pytest.raises(ContextError, match="field_index_unavailable"):
        search(permit, "alpha_task", strategy="v5")

    res, _ = _lookup_v5(tmp_path / "with_fi", files, "alpha_task", field_index=True)
    assert {r.label for r in res.records} == {"app.py", "notes.md"}


def test_search_v5_python_collection_dedups_same_function_and_ranks_distinct_defs(tmp_path):
    padding = b"y = 0\n" * 200
    fn_a = (
        b"def process_order(order_id):\n"
        b"    record = order_id\n"
        b"    validated = record\n"
        b"    return validated\n"
    )
    fn_b = b"def audit_order(order_id):\n    return order_id\n"
    files = {"orders.py": padding + fn_a + b"\n" + fn_b}
    res, _ = _lookup_v5(tmp_path, files, "process_order validated order_id")
    texts = [r.text.encode() for r in res.records]
    assert texts[0] == fn_a
    # No duplicate copies of fn_a.
    assert texts.count(fn_a) == 1
    assert fn_b in texts


def test_sections_ranges_backwards_compatible():
    data = b"intro\n# First\nbody\n# Second\nmore\n"
    assert sections.ranges("guide.md", data) == (
        ("preamble", 0, 6),
        ("section 2", 6, 19),
        ("section 3", 19, len(data)),
    )


def test_replay_supports_v5_and_rrf_v5_without_changing_contenders():
    assert replay.CONTENDERS == ("v1", "v4", "rrf", "rrf-hop")
    assert replay.V5_CONTENDERS == ("v5", "rrf-v5")
    padding = b"# pad line for size\n" * 80
    fn = (
        b"def lookup_price(item_id):\n"
        b"    base = item_id * 10\n"
        b"    return base + 5\n"
    )
    source = {
        "pricing.py": padding + fn,
        "caller.py": padding + b"def run_bill(item):\n    return lookup_price(item)\n",
    }
    snap = Snapshot("development", "b" * 40, 1, "offline-replay", source)
    for contender in ("v5", "rrf-v5"):
        _, rows = replay._sweep(snap, {"q": "lookup_price base"}, contender, 1)
        assert rows[0]["status"] == "packed"
        assert replay._check_row(rows[0], "q", {k: len(v) for k, v in source.items()}, contender)
        start, end = rows[0]["before"][0][1], rows[0]["before"][0][2]
        label = rows[0]["before"][0][0]
        _assert_line_invariants(source[label], start, end)
        assert any(
            source[sp[0]][sp[1] : sp[2]] == fn for sp in rows[0]["before"]
        )


def test_local_context_tool_accepts_opt_in_v5(tmp_path):
    import subprocess

    from anvil_serving.context_harness import LocalContextTool, prepare_candidate

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    py_file = repo / "mod.py"
    py_file.write_text(
        "# header filler\n" * 80
        + "def compute_total(items):\n"
        + "    running = 0\n"
        + "    for item in items:\n"
        + "        running += item\n"
        + "    return running\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "mod.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    candidate = prepare_candidate(
        str(repo), collection="demo", revision=rev, epoch=1, paths=["mod.py"]
    )
    with LocalContextTool(
        str(repo),
        collection="demo",
        revision=rev,
        epoch=1,
        reviewed=candidate["reviewed"],
        approved_manifest=candidate["manifest"],
        strategy="v5",
    ) as tool:
        msg = tool.invoke(tool_call_id="c1", question="compute_total")
    assert "return running" in msg["content"]


def test_single_line_over_4096_returns_none_and_is_skipped_in_v5(tmp_path):
    # ASCII > 4096 B single line and multibyte UTF-8 straddling byte 4096.
    ascii_blob = b"needle_ascii " + (b"x" * 4200) + b"\n"
    assert sections.expand_code_section("big.py", ascii_blob, 0, 12) is None
    utf8_blob = b"needle_utf8 " + (b"a" * 4083) + ("é" * 20).encode("utf-8") + b"\n"
    assert sections.expand_code_section("utf8.py", utf8_blob, 0, 11) is None

    good_fn = (
        b"def helper_target():\n"
        b"    needle_ascii = 1\n"
        b"    return needle_ascii\n"
    )
    valid_source = b"# pad\n" * 180 + good_fn
    result, _ = _lookup_v5(
        tmp_path,
        {"big.py": ascii_blob, "utf8.py": utf8_blob, "good.py": valid_source},
        "needle_ascii needle_utf8",
    )
    assert result.records
    for record in result.records:
        assert record.label != "big.py"
        assert record.label != "utf8.py"
        assert len(record.text.encode("utf-8")) <= 4096
    assert any("return needle_ascii" in r.text for r in result.records)


def test_rust_lifetimes_do_not_swallow_braces():
    padding = b"// pad line for file size\n" * 50
    fn = (
        b"pub fn borrow_key<'a>(map: &'a Map) -> &'a str {\n"
        b"    let found = map.get_key();\n"
        b"    let ch = 'k';\n"
        b"    let _ = ch;\n"
        b"    found\n"
        b"}\n"
    )
    data = padding + fn
    hit_start = len(padding) + fn.index(b"found =")
    _, left, right = sections.expand_code_section(
        "store.rs", data, hit_start, hit_start + 5
    )
    _assert_line_invariants(data, left, right)
    assert data[left:right] == fn


def test_tool_broker_session_validates_strategy_eagerly():
    from anvil_serving.context_harness import ToolBroker

    broker = ToolBroker()
    with pytest.raises(ContextError, match="invalid_strategy"):
        with broker.session(
            object(),
            object(),
            peer_uid=0,
            peer_pid=0,
            count=lambda _: 0,
            strategy="bogus",
        ):
            pass


def test_python_if_def_guard_keeps_both_branches():
    padding = b"x = 0\n" * 200
    guard = (
        b"if PLATFORM_A:\n"
        b"    def guarded_setter(obj, name, value):\n"
        b"        return obj.__dict__.__setitem__(name, value)\n"
        b"else:\n"
        b"    def guarded_setter(obj, name, value):\n"
        b"        raise RuntimeError(name)\n"
    )
    data = padding + guard + b"\ndef trailing():\n    return 1\n"
    hit = data.index(b"raise RuntimeError")
    _, left, right = sections.expand_code_section("compat.py", data, hit, hit + 18)
    _assert_line_invariants(data, left, right)
    assert data[left:right] == guard


def test_python_compact_class_preferred_over_tiny_method():
    padding = b"# header filler\n" * 80
    cls_block = (
        b"@register\n"
        b"class CompactBox:\n"
        b"    def __call__(self, value):\n"
        b"        return value + 1\n\n"
        b"    def __repr__(self):\n"
        b"        return '<CompactBox>'\n"
    )
    data = padding + cls_block + b"\ndef other():\n    return 0\n"
    hit = data.index(b"'<CompactBox>'")
    _, left, right = sections.expand_code_section("boxes.py", data, hit, hit + 14)
    _assert_line_invariants(data, left, right)
    assert data[left:right] == cls_block


def test_v5_code_outranks_docstring_and_reexport_and_expands_one_hop(tmp_path):
    padding = b"# pad line for size\n" * 80
    init_mod = b"from .core import run_pipeline\n" * 35
    core_mod = (
        padding
        + b"def run_pipeline(item):\n"
        b"    '''Example run_pipeline documentation prose.'''\n"
        b"    return _internal_stage(item)\n\n"
        b"def _internal_stage(val):\n"
        b"    return val * 3\n"
    )
    files = {
        "pkg/__init__.py": init_mod,
        "pkg/core.py": core_mod,
    }
    res, permit = _lookup_v5(tmp_path, files, "How does run_pipeline transform item?")
    res.verify(permit)
    assert res.records[0].label == "pkg/core.py"
    assert "def run_pipeline" in res.records[0].text
    # 1-hop AST callee _internal_stage should be promoted right behind run_pipeline.
    assert any("def _internal_stage" in r.text for r in res.records[:2])


def test_v5_reverse_one_hop_reinforces_private_helper_caller(tmp_path):
    padding = b"# filler\n" * 140
    mod = (
        padding
        + b"def _rare_guard_hook(target):\n"
        b"    return target.check_magic_token()\n\n"
        + b"def decoy_a(note):\n    # note mention\n    return note\n\n" * 10
        + b"def wire_runner(note):\n"
        b"    return _rare_guard_hook(note)\n"
    )
    res, permit = _lookup_v5(tmp_path, {"runner.py": mod}, "check_magic_token note")
    res.verify(permit)
    texts = [r.text for r in res.records]
    assert any("def _rare_guard_hook" in t for t in texts[:2])
    assert any("def wire_runner" in t for t in texts[:2])


def test_v5_query_terms_prioritize_dotted_paths_and_keep_v1_unchanged():
    from anvil_serving.context.search import _query_terms, _v5_query_terms

    tail = " ".join(f"missing_boilerplate_code_{i}" for i in range(40))
    question = f"Export using pkg.filters.include. {tail}"
    v5_terms = _v5_query_terms(question, ())
    v1_terms = _query_terms(question, ())
    assert len(v5_terms) <= 32
    assert len(v1_terms) <= 32
    assert b"filters" in v5_terms and b"include" in v5_terms
    # Legacy _query_terms remains unchanged (snake_case tail fills the 32-term cap).
    assert b"filters" not in v1_terms


def test_v5_overlap_dedup_and_4b_proxy_packing(tmp_path):
    padding = b"# filler line for threshold\n" * 60
    big_fn = (
        b"def giant_worker(x):\n"
        + b"".join(f"    step_{i} = x + {i}\n".encode() for i in range(180))
        + b"    return step_179\n"
    )
    source = {"worker.py": padding + big_fn}
    res, permit = _lookup_v5(tmp_path, source, "giant_worker step_20 step_25 step_30")
    res.verify(permit)
    # Near-identical overlapping windows of giant_worker should be deduplicated.
    if len(res.records) >= 2:
        a, b = res.records[0], res.records[1]
        if a.label == b.label:
            ov = min(a.end, b.end) - max(a.start, b.start)
            assert ov < sections._OVERLAP_DEDUP_RATIO * min(a.end - a.start, b.end - b.start)

    snap = Snapshot("development", "c" * 40, 1, "offline-replay", source)
    with replay._owner(lambda: snap.revision, "v5") as owner:
        owner.tick()
        replay._publish(owner, snap)
        with owner.bind(
            replay._CALLER, replay._DESTINATION, snap.collection, snap.revision
        ) as snap_permit:
            snap_res = search(snap_permit, "giant_worker step_20", strategy="v5")
            recs, cands, sat = snap_res.records, snap_res.candidates, snap_res.saturated
    from anvil_serving.context.search import Result

    packed4 = replay.pack_4b_proxy(
        snap, "giant_worker step_20", Result(snap_permit, recs, cands, sat), max_tokens=2048
    )
    assert packed4["status"] == "packed"
    assert packed4["packed"] >= 1
    assert packed4["added_tokens_4b"] <= 2048
    assert replay.CONTENDERS == ("v1", "v4", "rrf", "rrf-hop")


def test_tool_broker_session_rejects_unwired_strategies():
    from anvil_serving.context_harness import ToolBroker

    broker = ToolBroker()
    for strat in ("v2", "v3"):
        with pytest.raises(ContextError, match="invalid_strategy"):
            with broker.session(
                object(),
                object(),
                peer_uid=0,
                peer_pid=0,
                count=lambda raw: len(raw),
                strategy=strat,
            ):
                pass


def test_scope_cache_concurrent_threads():
    from concurrent.futures import ThreadPoolExecutor

    blobs = [
        b"# filler padding line for non-trivial file\n" * 40
        + f"def compute_{i}(val):\n    marker_{i} = val + {i}\n    return marker_{i}\n".encode()
        for i in range(6)
    ]
    with sections._scope_cache_lock:
        sections._scope_cache.clear()
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(sections._python_ast_info_for, blobs[i % 6]) for i in range(64)]
        results = [f.result() for f in futs]
    assert all(res[1] for res in results)
    assert all(results[i] == results[i % 6] for i in range(64))


def test_rust_unicode_escape_char_literal_in_brace_scope():
    src = (
        b"// header comment padding so file exceeds 1024 bytes threshold\n" * 20
        + b"pub fn decode_max<'a>(s: &'a str) -> char {\n"
        + b"    let ch = '\\u{10FFFF}';\n"
        + b"    let _unused = s;\n"
        + b"    ch\n"
        + b"}\n"
        + b"pub fn trailing_helper() -> u32 {\n    42\n}\n"
    )
    needle = b"let ch = '\\u{10FFFF}';"
    pos = src.index(needle)
    span = sections.expand_code_section("lib.rs", src, pos, pos + len(needle))
    assert span is not None
    _, start, end = span
    snippet = src[start:end]
    assert b"pub fn decode_max" in snippet
    assert b"trailing_helper" not in snippet


def test_pack_4b_proxy_rejects_mismatched_max_tokens():
    from anvil_serving.context.search import Result

    snap = Snapshot("development", "d" * 40, 1, "offline-replay", {"a.py": b"def f():\n    return 1\n"})
    with replay._owner(lambda: snap.revision, "v5") as owner:
        owner.tick()
        replay._publish(owner, snap)
        with owner.bind(
            replay._CALLER, replay._DESTINATION, snap.collection, snap.revision
        ) as permit:
            empty = Result(permit, (), 0, False)
    with pytest.raises(ValueError, match="PACK_POLICY"):
        replay.pack_4b_proxy(snap, "f", empty, max_tokens=1024)
