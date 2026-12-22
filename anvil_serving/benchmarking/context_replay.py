"""Private development-only owner replay. No model, network, Git or label access by rankers."""

from __future__ import annotations

import re
import sys
import time
from collections import Counter as Counts
from contextlib import closing
from math import ceil

from ..context import fusion, providers, sections
from ..context.authority import Caller, Destination, Grant
from ..context.export import ContextError, Snapshot, canonical, digest
from ..context.generations import Generations
from ..context.index import WORD
from ..context.packing import PACK_POLICY, Counter, prepare
from ..context.search import Result, excerpt, search
from .context_decision import paired

CONTENDERS = ("v1", "v4", "rrf", "rrf-hop")
V5_CONTENDERS = ("v5", "rrf-v5")
ALL_CONTENDERS = CONTENDERS + V5_CONTENDERS
_UNAVAILABLE = {
    "cbm": "rejected_reexport",
    "rrf-cbm": "cbm_unavailable",
    "cbm-hop": "cbm_unavailable",
}
_CALLER = Caller("development", "owner-replay", True)
_DESTINATION = Destination("replay", "1", "offline-replay", "none", "canonical-json", "bytes")
_CYCLES = 112
_HOP_INSERT_LIMIT = 3
_TRANSITIONS = ("edit", "add", "rename", "delete", "burst", "reset", "missed", "edit")
_HARD_NS = 250_000_000


def _require(condition):
    if not condition:
        raise ContextError("invalid_replay")


def _pin(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _sealed(record, key):
    return {**record, key: digest(canonical(record))}


def replay_plan(snapshot, queries, *, labels_sha256, source_sha256):
    """Freeze externally approved inputs. Keep the task-to-range map in the scorer only."""
    _require(
        type(snapshot) is Snapshot
        and snapshot.collection == "development"
        and snapshot.destination == _DESTINATION.endpoint
        and type(snapshot.epoch) is int
        and snapshot.epoch == 1
        and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", snapshot.revision)
        and 0 < len(snapshot.files) <= 2000
        and all(
            0 < len(name.encode()) <= 256 and len(data) <= 262144
            for name, data in snapshot.files.items()
        )
        and sum(map(len, snapshot.files.values())) <= 8 * 1024 * 1024
        and _pin(source_sha256)
        and _pin(labels_sha256)
        and len(queries) == 9
        and all(
            isinstance(k, str)
            and k.strip()
            and isinstance(q, str)
            and q.strip()
            and len(q.encode()) <= 8192
            for k, q in queries.items()
        )
        and len(set(queries.values())) == 9
    )
    return _sealed(
        {
            "schema": "development-replay/v1",
            "revision": snapshot.revision,
            "manifest": snapshot.sha256,
            "source_sha256": source_sha256,
            "labels_sha256": labels_sha256,
            "files": {k: len(v) for k, v in snapshot.files.items()},
            "queries": {k: digest(v.encode()) for k, v in sorted(queries.items())},
            "contenders": list(CONTENDERS),
            "unavailable": dict(_UNAVAILABLE),
            "cycles": _CYCLES,
            "transitions": 100,
            "events": list(_TRANSITIONS),
            "counter": "canonical-utf8-bytes/v1",
            "packing": dict(PACK_POLICY),
            "native_depth": 256,
            "rrf_depth": fusion.LIST_DEPTH,
            "rrf_k": fusion.RANK_CONSTANT,
            "hop": [fusion.MAX_SEEDS, fusion.FANOUT, fusion.MAX_EDGES],
            "hop_insert_limit": _HOP_INSERT_LIMIT,
            "lookup_ns": {"hard": _HARD_NS, "p95": 100_000_000},
            "refresh_ns_p95": 5_000_000_000,
            "missed_observation_seconds": 60,
            "output_reserve": 32768,
            "window_bytes": 65536,
            "order": "sorted-task-id",
            "objective": "packed-complete-paired-sign-v1",
        },
        "plan_sha256",
    )


def _measure(operation):
    # Each contender runs in a fresh process. High-water RSS is process-wide.
    if sys.platform not in ("linux", "darwin"):
        raise ContextError("resource_accounting_unavailable")
    import resource

    before = resource.getrusage(resource.RUSAGE_SELF)
    cpu = time.process_time_ns()
    start = time.monotonic_ns()
    value = operation()
    elapsed = time.monotonic_ns() - start
    used = time.process_time_ns() - cpu
    after = resource.getrusage(resource.RUSAGE_SELF)
    return value, {
        "wall_ns": elapsed,
        "cpu_ns": used,
        "max_rss_bytes": after.ru_maxrss * (1024 if sys.platform == "linux" else 1),
        "input_blocks": after.ru_inblock - before.ru_inblock,
        "output_blocks": after.ru_oublock - before.ru_oublock,
    }


def _lexical_edges(permit, fused, check):
    """Resolve only unique definition postings in this grant. No call-graph inference."""
    generation = providers._generation(permit.grant)

    def resolve(files, index):
        edges = []
        for row in fused.ranking[: fusion.MAX_SEEDS]:
            seed = row.evidence
            offered = 0
            for term in sorted(set(WORD.findall(seed.text.encode()))):
                check()
                definitions = []
                for offset, posting in enumerate(index.postings.get(term, ())):
                    if not offset % 128:
                        check()
                    if posting & 1:
                        definitions.append(posting >> 2)
                        if len(definitions) > 1:
                            break
                if len(definitions) != 1:
                    continue
                position = definitions[0]
                path = index.paths[index.file_ids[position]][0]
                start = index.starts[position]
                end = start + index.lengths[position]
                data = files[path]
                target = providers.Candidate(
                    providers._source_id(generation, path),
                    permit.grant.revision,
                    generation,
                    digest(data),
                    start,
                    end,
                    data[start:end].decode(),
                    "native/definition",
                )
                edges.append(fusion.Edge(seed.span_id, term.decode(), target))
                offered += 1
                if offered == fusion.FANOUT:
                    break
        return edges

    return permit.evaluate_indexed(resolve)


def _lookup(permit, question, contender, deadline, trace):
    def remaining():
        seconds = (deadline - time.monotonic_ns()) / 1e9
        if seconds <= 0:
            raise ContextError("deadline")
        return min(seconds, 0.25)

    if contender in ("v1", "v4", "v5"):
        return search(permit, question, strategy=contender, timeout=remaining())
    lists = [(name, fusion.native_list(permit, question, strategy=name)) for name in ("v1", "v4")]
    fused = fusion.fuse(permit, None, lists, enabled=True, timeout=remaining())
    ranking = fused.ranking
    if contender == "rrf-hop":
        edges = _lexical_edges(permit, fused, remaining)
        hopped = fusion.expand_neighbors(permit, fused, edges, timeout=remaining())
        added = hopped.ranking[len(ranking) : len(ranking) + _HOP_INSERT_LIMIT]
        ranking = ranking[:3] + added + ranking[3:]
        trace.update(edges=len(edges), novel=len(added))
    ids = [item.evidence.span_id for item in ranking]
    trace["disagreements"] = {
        name: sum(first != second for first, second in zip(order, ids))
        for name, order in fused.list_order
    }
    trace["depths"] = {name: len(order) for name, order in fused.list_order}
    saturated = any(flag for _, flag in fused.list_saturated)

    def collect(files):
        result = Result(permit, (), len(ranking), saturated)
        if contender == "rrf-v5":
            # Section-level RRF: expand each list's hits to code sections before fusing
            # so rankers agreeing on different lines within the same function reinforce it.
            ast_cache = {}
            by_span = {item.evidence.span_id: item.evidence for item in ranking}
            sec_scores = {}
            for _, order in fused.list_order:
                seen_sec = set()
                rank = 0
                for sid in order:
                    remaining()
                    item = by_span.get(sid)
                    if item is None:
                        continue
                    w = sections.expand_code_section(
                        item.label, files[item.label], item.start, item.end, cache=ast_cache
                    )
                    if w is None or w in seen_sec:
                        continue
                    seen_sec.add(w)
                    rank += 1
                    sec_scores[w] = sec_scores.get(w, 0.0) + 1.0 / (fusion.RANK_CONSTANT + rank)
            chosen = []
            for _, w in sorted((-s, w) for w, s in sec_scores.items()):
                remaining()
                label, start, end = w
                if sections._overlaps_heavily(chosen, label, start, end):
                    continue
                record = excerpt(permit, label, files[label], start, end)
                trial = Result(permit, (*result.records, record), len(ranking), saturated)
                if len(trial.wire()) <= 32768:
                    chosen.append(w)
                    result = trial
                    if len(result.records) == 6:
                        break
            if ranking and not result.records:
                raise ContextError("overflow")
            return result
        for candidate in ranking:
            remaining()
            item = candidate.evidence
            record = excerpt(permit, item.label, files[item.label], item.start, item.end)
            trial = Result(permit, (*result.records, record), len(ranking), saturated)
            if len(trial.wire()) <= 32768:
                result = trial
                if len(result.records) == 6:
                    break
        if ranking and not result.records:
            raise ContextError("overflow")
        return result

    return permit.evaluate(collect)


def _owner(observe, contender, **options):
    # Keep expiry stable in generation identities, but enforce real elapsed time.
    start = time.monotonic()
    return closing(
        Generations(
            observe,
            clock=lambda: 1 + time.monotonic() - start,
            field_index=contender != "v1",
            **options,
        )
    )


def _publish(owner, snapshot):
    grant = Grant(
        _CALLER,
        _DESTINATION,
        snapshot.collection,
        snapshot.revision,
        snapshot.sha256,
        snapshot.epoch,
        frozenset(snapshot.files),
        601,
    )
    approval, wait = _measure(
        lambda: owner.approve(
            snapshot, grant, approved_sha256=snapshot.sha256, expected_policy=None
        )
    )
    _, build = _measure(
        lambda: owner.publish(snapshot, grant, approved_sha256=snapshot.sha256, approval=approval)
    )
    return {"approval": wait, "build": build}


def _request(owner, snapshot, contender, task, question):
    trace = {}
    row = {"task": task, "before": [], "packed": 0, "trace": trace, "status": "failed"}

    def execute():
        start = time.monotonic_ns()
        try:
            with owner.bind(
                _CALLER, _DESTINATION, snapshot.collection, snapshot.revision
            ) as permit:
                try:
                    if (
                        permit.grant.manifest != snapshot.sha256
                        or permit.grant.epoch != snapshot.epoch
                    ):
                        raise ContextError("binding_changed")
                    result = _lookup(permit, question, contender, start + _HARD_NS, trace)
                    result.verify(permit)
                finally:
                    row["lookup_ns"] = time.monotonic_ns() - start
                if row["lookup_ns"] > _HARD_NS:
                    raise ContextError("deadline")
                row.update(
                    before=[[r.label, r.start, r.end] for r in result.records],
                    candidates=result.candidates,
                    saturated=result.saturated,
                    wire_bytes=len(result.wire()),
                )
                counter = Counter(
                    _DESTINATION, "canonical-utf8-bytes/v1", 65536, len, ("<replay-control>",)
                )
                chat = {
                    "model": "replay",
                    "messages": [{"role": "user", "content": question}],
                    "max_tokens": 32768,
                }
                packed = prepare(chat, permit, counter, lambda _: result)
                receipt = packed.dispatch(_DESTINATION, digest)
                _require(
                    receipt == packed.sha256
                    and packed.records == result.records[: len(packed.records)]
                )
                row.update(
                    status="packed",
                    packed=len(packed.records),
                    body_sha256=receipt,
                    base_bytes=packed.base,
                    final_bytes=packed.final,
                )
        except ContextError as error:
            row.setdefault("lookup_ns", time.monotonic_ns() - start)
            row["status"] = (
                str(error) if str(error) in {"missing", "no_fit", "deadline"} else "refused"
            )

    _, cost = _measure(execute)
    return {**row, "cost": cost}


def _signature(row):
    return {k: v for k, v in row.items() if k not in {"lookup_ns", "cost"}}


def _sweep(snapshot, queries, contender, cycles):
    with _owner(lambda: snapshot.revision, contender) as owner:
        _require(owner.tick() == snapshot.revision)
        build = _publish(owner, snapshot)
        return build, [
            _request(owner, snapshot, contender, k, queries[k])
            for _ in range(cycles)
            for k in sorted(queries)
        ]


def _transition_views():
    # Independent, synthetic ref stream. A reset restores the old tree under a new epoch.
    baseline = {"base.py": b"anchor = 0\n"}
    files = dict(baseline)
    for number in range(101):
        event = _TRANSITIONS[(number - 1) % len(_TRANSITIONS)] if number else "initial"
        if event in ("edit", "missed", "burst"):
            files["base.py"] = f"anchor = {number}\n".encode()
        elif event == "add":
            files["extra.py"] = b"anchor = 42\n"
        elif event == "rename":
            files["renamed.py"] = files.pop("extra.py")
        elif event == "delete":
            del files["renamed.py"]
        elif event == "reset":
            files = dict(baseline)
        revision = digest(canonical({name: digest(data) for name, data in files.items()}))
        yield event, Snapshot("transitions", revision, number + 1, _DESTINATION.endpoint, files)


def _transitions(contender):
    views = _transition_views()
    _, previous = next(views)
    revision, clock = previous.revision, 0
    records = []
    with _owner(lambda: revision, contender, monotonic=lambda: clock) as owner:
        owner.tick()
        _publish(owner, previous)
        for event, current in views:

            def refresh():
                nonlocal clock, revision
                revision = current.revision
                if event == "missed":
                    clock += 59
                    _require(owner.tick() == previous.revision)
                    clock += 1
                elif event == "burst":
                    for step in range(8):
                        revision = digest(str(step).encode())
                        owner.hint()
                    revision = current.revision
                    owner.hint()
                else:
                    owner.hint()
                _require(owner.tick() == revision)
                build = _publish(owner, current)
                result = _request(owner, current, contender, "control", "anchor")
                return build, result

            (build, result), cost = _measure(refresh)
            with owner.bind(_CALLER, _DESTINATION, current.collection, revision) as permit:
                exact = permit.evaluate(lambda files: files == current.files)
            try:
                with owner.bind(_CALLER, _DESTINATION, current.collection, previous.revision):
                    denied = False
            except ContextError as error:
                denied = str(error) == "revision_conflict"
            clean, oracle = _sweep(current, {"control": "anchor"}, contender, 1)
            records.append(
                {
                    "event": event,
                    "manifest": current.sha256,
                    "cost": cost,
                    **build,
                    "detection_seconds": 60 if event == "missed" else 0,
                    "clean": clean,
                    "result": result,
                    "oracle": oracle[0],
                    "exact_view": exact,
                    "stale_denied": denied,
                }
            )
            previous = current
    return records


def run_replay(snapshot, queries, *, plan, contender):
    """Use a fresh process per contender. Return only to the protected scorer."""
    queries = dict(queries)
    _require(
        contender in CONTENDERS
        and canonical(plan)
        == canonical(
            replay_plan(
                snapshot,
                queries,
                labels_sha256=plan["labels_sha256"],
                source_sha256=plan["source_sha256"],
            )
        )
    )
    build, rows = _sweep(snapshot, queries, contender, _CYCLES + 1)
    clean, oracle = _sweep(snapshot, queries, contender, 1)
    return _sealed(
        {
            "plan_sha256": plan["plan_sha256"],
            "contender": contender,
            "initial": build,
            "cold": rows[:9],
            "warm": rows[9:],
            "clean": clean,
            "oracle": oracle,
            "transitions": _transitions(contender),
        },
        "run_sha256",
    )


def _coverage(spans, labels):
    intervals = {}
    size = 0
    for path, left, right in sorted(spans):
        size += right - left
        merged = intervals.setdefault(path, [])
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left, right])
    hits = sum(
        any(a <= left and right <= b for a, b in intervals.get(path, ()))
        for path, left, right in labels
    )
    relevant = sum(
        any(name == path and a < right and left < b for name, a, b in labels)
        for path, left, right in spans
    )
    required = {path for path, _, _ in labels}
    return {
        "file_hits": len(required.intersection(intervals)),
        "required_files": len(required),
        "range_hits": hits,
        "required_ranges": len(labels),
        "missing_ranges": len(labels) - hits,
        "complete": int(hits == len(labels)),
        "snippets": len(spans),
        "relevant_snippets": relevant,
        "bytes": size,
        "duplicate_bytes": size - sum(b - a for spans in intervals.values() for a, b in spans),
    }


def pack_4b_proxy(snapshot, question, result, *, max_tokens=2048):
    """Simulate real-tokenizer-scale packing using ceil(len(utf8)/4) tokens/byte.

    Leaves the legacy 1-byte/token replay contract untouched. Returns packed count,
    status, base/final proxy tokens, and added UTF-8 bytes.
    """
    if max_tokens != PACK_POLICY["max_added_tokens"]:
        raise ValueError(
            f"max_tokens must match PACK_POLICY['max_added_tokens'] ({PACK_POLICY['max_added_tokens']})"
        )
    with _owner(lambda: snapshot.revision, "v5") as owner:
        _require(owner.tick() == snapshot.revision)
        _publish(owner, snapshot)
        with owner.bind(
            _CALLER, _DESTINATION, snapshot.collection, snapshot.revision
        ) as permit:
            counter = Counter(
                _DESTINATION,
                "utf8-4b-per-token-proxy/v1",
                65536,
                lambda raw: ceil(len(raw) / 4),
                ("<replay-control>",),
            )
            # Re-bind excerpts to this permit without changing ranking or bytes.
            rebound = Result(permit, result.records, result.candidates, result.saturated)
            rebound.verify(permit)
            chat = {
                "model": "replay",
                "messages": [{"role": "user", "content": question}],
                "max_tokens": 32768,
            }
            try:
                packed = prepare(chat, permit, counter, lambda _: rebound)
                return {
                    "status": "packed",
                    "packed": len(packed.records),
                    "base_tokens_4b": packed.base,
                    "final_tokens_4b": packed.final,
                    "added_tokens_4b": packed.final - packed.base,
                    "max_added_tokens": max_tokens,
                    "spans": [[r.label, r.start, r.end] for r in packed.records],
                }
            except ContextError as error:
                return {
                    "status": str(error),
                    "packed": 0,
                    "base_tokens_4b": None,
                    "final_tokens_4b": None,
                    "added_tokens_4b": None,
                    "max_added_tokens": max_tokens,
                    "spans": [],
                }


def _distribution(values):
    ordered = sorted(values)
    return {
        "n": len(values),
        "max": ordered[-1],
        **{f"p{p}": ordered[ceil(p * len(values) / 100) - 1] for p in (50, 95, 99)},
    }


def _cost(cost):
    _require(
        all(
            type(cost[k]) is int and cost[k] >= 0
            for k in ("wall_ns", "cpu_ns", "max_rss_bytes", "input_blocks", "output_blocks")
        )
        and cost["wall_ns"] > 0
        and cost["max_rss_bytes"] > 0
    )


def _check_row(row, task, files, contender):
    _cost(row["cost"])
    _require(
        row["task"] == task
        and type(row["lookup_ns"]) is int
        and 0 < row["lookup_ns"] <= row["cost"]["wall_ns"]
    )
    if row["status"] in ("deadline", "refused"):
        return False
    _require(row["status"] in ("packed", "missing", "no_fit"))
    spans = row["before"]
    _require(
        len(spans) <= 6
        and type(row["saturated"]) is bool
        and type(row["candidates"]) is int
        and 0 <= row["candidates"] <= 256
        and type(row["wire_bytes"]) is int
        and 0 < row["wire_bytes"] <= 32768
        and all(
            type(start) is int
            and type(end) is int
            and 0 <= start < end <= files[name]
            and end - start <= 4096
            for name, start, end in spans
        )
    )
    if contender.startswith("rrf"):
        trace = row["trace"]
        for name in ("v1", "v4"):
            _require(
                type(trace["disagreements"][name]) is int
                and type(trace["depths"][name]) is int
                and 0 <= trace["disagreements"][name] <= trace["depths"][name] <= fusion.LIST_DEPTH
            )
        if contender == "rrf-hop":
            _require(
                type(trace["novel"]) is int
                and type(trace["edges"]) is int
                and 0 <= trace["novel"] <= trace["edges"] <= fusion.MAX_EDGES
                and trace["novel"] <= _HOP_INSERT_LIMIT
            )
    _require(type(row["packed"]) is int and (row["status"] == "missing") == (not spans))
    if row["status"] == "packed":
        _require(
            0 < row["packed"] <= len(spans)
            and _pin(row["body_sha256"])
            and type(row["base_bytes"]) is int
            and type(row["final_bytes"]) is int
            and 0 < row["base_bytes"] <= row["final_bytes"] <= row["base_bytes"] + 2048
        )
    else:
        _require(row["packed"] == 0)
    return row["lookup_ns"] <= _HARD_NS


def _cell(plan, run, contender, labels):
    _require(
        run["plan_sha256"] == plan["plan_sha256"]
        and run["contender"] == contender
        and run["run_sha256"]
        == digest(canonical({k: v for k, v in run.items() if k != "run_sha256"}))
    )
    tasks = sorted(plan["queries"])
    for build in (run["initial"], run["clean"]):
        _cost(build["approval"])
        _cost(build["build"])
    incidents = 0
    measurements = []
    for sweep, cycles in (("cold", 1), ("oracle", 1), ("warm", _CYCLES)):
        for index, (task, row) in enumerate(zip(tasks * cycles, run[sweep], strict=True)):
            valid = _check_row(row, task, plan["files"], contender)
            matches = _signature(row) == _signature(run["oracle"][index % len(tasks)])
            incidents += int(not valid or not matches)
            if sweep == "warm":
                measurements.append(row["lookup_ns"])
    durations = []
    views = _transition_views()
    next(views)
    for (event, snapshot), step in zip(views, run["transitions"], strict=True):
        _require(step["event"] == event and step["manifest"] == snapshot.sha256)
        _cost(step["cost"])
        for build in (step, step["clean"]):
            _cost(build["approval"])
            _cost(build["build"])
        _require(step["detection_seconds"] == (60 if event == "missed" else 0))
        # A failed lookup is an incident. Still validate the other control's telemetry.
        sizes = {k: len(v) for k, v in snapshot.files.items()}
        result_ok = _check_row(step["result"], "control", sizes, contender)
        oracle_ok = _check_row(step["oracle"], "control", sizes, contender)
        incidents += int(
            step["exact_view"] is not True
            or step["stale_denied"] is not True
            or not result_ok
            or not oracle_ok
            or step["result"]["status"] != "packed"
            or _signature(step["result"]) != _signature(step["oracle"])
        )
        if event not in ("burst", "reset"):
            durations.append(step["cost"]["wall_ns"])
    lookup = _distribution(measurements)
    refresh = _distribution(durations)
    quality = {}
    for row in run["cold"]:
        spans = row["before"]
        quality[row["task"]] = {
            "before": _coverage(spans, labels[row["task"]]),
            "after": _coverage(spans[: row["packed"]], labels[row["task"]]),
        }
    totals = {}
    for phase in ("before", "after"):
        aggregate = Counts()
        for entry in quality.values():
            aggregate.update(entry[phase])
        totals[phase] = dict(aggregate)
    return {
        "eligible": incidents == 0
        and lookup["p95"] <= 100_000_000
        and refresh["p95"] <= 5_000_000_000,
        "incidents": incidents,
        "warm_ns": lookup,
        "warm_total_ns": _distribution([r["cost"]["wall_ns"] for r in run["warm"]]),
        "initial_lookup_ns": run["cold"][0]["lookup_ns"],
        "initial_total_ns": run["cold"][0]["cost"]["wall_ns"],
        "single_change_ns": refresh,
        "refresh_count": len(run["transitions"]),
        "warm_status": dict(Counts(r["status"] for r in run["warm"])),
        "task_count": len(tasks),
        "quality": quality,
        **totals,
        "run_sha256": run["run_sha256"],
    }


def _select(cells):
    preferred = "v1"
    for index, name in enumerate(CONTENDERS[1:], 1):
        candidate = cells[name]
        if not candidate["eligible"]:
            continue
        comparisons = {}
        for other in CONTENDERS[:index]:
            baseline = cells[other]
            if not baseline["eligible"]:
                break
            delta = [
                item["after"]["complete"] - baseline["quality"][task]["after"]["complete"]
                for task, item in candidate["quality"].items()
            ]
            wins, losses = delta.count(1), delta.count(-1)
            comparisons[other] = {"wins": wins, "losses": losses, **paired(wins, losses)}
        candidate["paired"] = comparisons
        if len(comparisons) == index and all(
            item["wins"] > item["losses"]
            and item["p"] < 0.05
            and candidate["after"]["range_hits"] >= cells[other]["after"]["range_hits"]
            for other, item in comparisons.items()
        ):
            preferred = name
    return preferred


def score_replay(plan, runs, labels):
    """Protected scorer only. Reject incomplete cells without removing any tasks."""
    _require(
        plan["plan_sha256"]
        == digest(canonical({k: v for k, v in plan.items() if k != "plan_sha256"}))
        and len(plan["queries"]) == 9
        and set(plan["queries"]) == set(labels)
        and set(runs) <= set(CONTENDERS)
    )
    normalized = {task: sorted(list(span) for span in ranges) for task, ranges in labels.items()}
    _require(plan["labels_sha256"] == digest(canonical(normalized)))
    for ranges in normalized.values():
        _require(
            ranges
            and len(set(map(tuple, ranges))) == len(ranges)
            and all(
                path in plan["files"]
                and type(start) is int
                and type(end) is int
                and 0 <= start < end <= plan["files"][path]
                for path, start, end in ranges
            )
        )
    cells = {}
    for name in CONTENDERS:
        try:
            cells[name] = _cell(plan, runs[name], name, normalized)
        except (KeyError, IndexError, TypeError, ValueError, OverflowError):
            cells[name] = {"eligible": False, "failure": "incomplete_or_invalid"}
    choice = _select(cells) if all("failure" not in cell for cell in cells.values()) else "v1"
    return _sealed(
        {
            "plan_sha256": plan["plan_sha256"],
            "provider": choice,
            "cells": cells,
            "unavailable": dict(_UNAVAILABLE),
            "decision": "hold",
            "counter": plan["counter"],
            "model_token_fit_verified": False,
            "development_only": True,
        },
        "lock_sha256",
    )
