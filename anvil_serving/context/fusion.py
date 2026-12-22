"""Offline, opt-in rank fusion over owner-validated candidate spans."""

from dataclasses import dataclass
from fractions import Fraction
import re
import threading
import time
from weakref import WeakValueDictionary

from .export import ContextError, canonical, digest
from .providers import Candidate, CandidateBatch, _source_id, hydrate, native_candidates

# The experiment intentionally fixes its work budget and ranking convention.
MAX_LISTS = 4
LIST_DEPTH = 64
MAX_EDGES = 64
MAX_SEEDS = 16
FANOUT = 4
RANK_CONSTANT = 60


@dataclass(frozen=True, slots=True)
class Contribution:
    source: str
    rank: int
    score: Fraction
    provenance: str


@dataclass(frozen=True, slots=True)
class FusedEvidence:
    evidence: object
    score: Fraction
    contributions: tuple[Contribution, ...]


@dataclass(frozen=True, slots=True, weakref_slot=True)
class FusionResult:
    ranking: tuple[FusedEvidence, ...]
    list_order: tuple[tuple[str, tuple[str, ...]], ...]
    list_saturated: tuple[tuple[str, bool], ...] = ()
    added_edges: tuple[tuple[str, str, str], ...] = ()


# Provider provenance and saturation cannot be reconstructed from span IDs.
# Keep identity only for the lifetime of the original, immutable in-process result.
_original_results = WeakValueDictionary()
_results_lock = threading.Lock()


@dataclass(frozen=True)
class Edge:
    source: str
    symbol: str
    target: object


def _deadline(timeout):
    if type(timeout) not in (int, float) or not 0 < timeout <= 0.25:
        raise ContextError("invalid_provider_request")
    return time.monotonic() + timeout


def _remaining(deadline, cancelled):
    if cancelled():
        raise ContextError("cancelled")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ContextError("deadline")
    return min(remaining, 0.25)


def fuse(permit, baseline, lists, *, enabled=False, timeout=0.25, cancelled=lambda: False):
    """Fuse named providers; disabled returns the caller's baseline unchanged.

    Rank is one-based after within-list span deduplication. Every provider's
    entire bounded response is hydrated before ranking; no raw text is trusted.
    """
    if enabled is False:
        return baseline
    if (
        enabled is not True
        or not isinstance(lists, (list, tuple))
        or not 1 <= len(lists) <= MAX_LISTS
    ):
        raise ContextError("invalid_fusion_request")
    deadline = _deadline(timeout)
    scores = {}
    evidence = {}
    contributions = {}
    orders = []
    saturation = []
    names = set()
    for entry in lists:
        if not isinstance(entry, (tuple, list)) or len(entry) != 2:
            raise ContextError("invalid_fusion_request")
        name, provider = entry
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,63}", name)
            or name in names
            or not callable(provider)
        ):
            raise ContextError("invalid_fusion_request")
        names.add(name)
        result = hydrate(
            permit,
            provider,
            limit=LIST_DEPTH,
            timeout=_remaining(deadline, cancelled),
            cancelled=cancelled,
            _deadline=deadline,
        )
        seen = set()
        order = []
        for item in result.evidence:
            order.append(item.span_id)
            if item.span_id in seen:
                continue
            seen.add(item.span_id)
            rank = len(seen)
            score = Fraction(1, RANK_CONSTANT + rank)
            scores[item.span_id] = scores.get(item.span_id, Fraction()) + score
            evidence.setdefault(item.span_id, item)
            contributions.setdefault(item.span_id, []).append(
                Contribution(name, rank, score, item.provenance)
            )
        orders.append((name, tuple(order)))
        saturation.append((name, result.saturated))
    ranking = tuple(
        FusedEvidence(evidence[key], scores[key], tuple(contributions[key]))
        for key in sorted(
            scores,
            key=lambda key: (
                -scores[key],
                evidence[key].label,
                evidence[key].start,
                evidence[key].end,
                key,
            ),
        )
    )
    _remaining(deadline, cancelled)
    permit.check()
    fused = FusionResult(ranking, tuple(orders), tuple(saturation))
    with _results_lock:
        _original_results[id(fused)] = fused
    return fused


def native_list(permit, question, *, strategy="v1", hints=()):
    """Adapt native ranked candidates into the same checked fusion boundary."""

    def provide(catalog, revision, generation, check):
        check()
        native = native_candidates(
            permit, question, strategy=strategy, hints=hints, cancelled=lambda: check() or False
        )
        sources = {item.file_id: item for item in catalog}
        candidates = []
        for item in native.evidence[:LIST_DEPTH]:
            check()
            file_id = _source_id(generation, item.label)
            source = sources.get(file_id)
            if source is None or item.span_id != digest(
                canonical([generation, revision, file_id, source.blob, item.start, item.end])
            ):
                raise ContextError("invalid_candidate")
            candidates.append(
                Candidate(
                    file_id,
                    revision,
                    generation,
                    source.blob,
                    item.start,
                    item.end,
                    item.text,
                    item.provenance,
                )
            )
        return CandidateBatch(
            "native",
            strategy,
            len(candidates),
            native.saturated or len(native.evidence) > LIST_DEPTH,
            candidates,
        )

    return provide


def expand_neighbors(permit, result, edges, *, timeout=0.25, cancelled=lambda: False):
    """Add validated direct edges from the first fixed set of original results.

    Pass the original result of fuse() in this process, not a reconstructed copy.
    Edges carry exact candidates, never names to resolve against ambient files.
    Ambiguous source/symbol pairs fail; fanout is selected in stable byte order.
    Added nodes are not visited, so cycles cannot trigger a second hop.
    """
    deadline = _deadline(timeout)
    if (
        not isinstance(result, FusionResult)
        or not isinstance(edges, (tuple, list))
        or len(edges) > MAX_EDGES
    ):
        raise ContextError("invalid_edges")
    if any(
        not isinstance(edge, Edge)
        or not isinstance(edge.source, str)
        or not isinstance(edge.symbol, str)
        or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", edge.symbol)
        for edge in edges
    ):
        raise ContextError("invalid_edges")
    with _results_lock:
        if _original_results.get(id(result)) is not result:
            raise ContextError("invalid_edges")

    # Recheck the original spans against the current permit even for empty edges.
    def validate_sources(catalog, revision, generation, check):
        sources = {item.file_id: item for item in catalog}
        candidates = []
        for row in result.ranking:
            check()
            try:
                item = row.evidence
                file_id = _source_id(generation, item.label)
                source = sources[file_id]
                candidates.append(
                    Candidate(
                        file_id,
                        revision,
                        generation,
                        source.blob,
                        item.start,
                        item.end,
                        item.text,
                        item.provenance,
                    )
                )
            except (AttributeError, TypeError, KeyError, ValueError):
                raise ContextError("invalid_edges") from None
        return CandidateBatch("graph", "v1", len(candidates), False, candidates)

    checked = hydrate(
        permit,
        validate_sources,
        limit=MAX_LISTS * LIST_DEPTH,
        timeout=_remaining(deadline, cancelled),
        cancelled=cancelled,
        _deadline=deadline,
    )
    if tuple(row.evidence for row in result.ranking) != checked.evidence:
        raise ContextError("invalid_edges")
    seeds = {row.evidence.span_id for row in result.ranking[:MAX_SEEDS]}
    if any(edge.source not in seeds for edge in edges):
        raise ContextError("invalid_edges")
    hydrated = hydrate(
        permit,
        lambda *args: CandidateBatch(
            "graph", "v1", len(edges), False, [edge.target for edge in edges]
        ),
        limit=MAX_EDGES,
        timeout=_remaining(deadline, cancelled),
        cancelled=cancelled,
        _deadline=deadline,
    )
    resolved = {}
    for edge, target in zip(edges, hydrated.evidence):
        key = (edge.source, edge.symbol)
        previous = resolved.get(key)
        if previous is not None and previous.span_id != target.span_id:
            raise ContextError("ambiguous_edge")
        resolved[key] = target
    existing = {row.evidence.span_id for row in result.ranking}
    added = []
    rows = list(result.ranking)
    counts = {}
    for (source, symbol), target in sorted(
        resolved.items(),
        key=lambda pair: (pair[0][0], pair[1].label, pair[1].start, pair[1].end, pair[0][1]),
    ):
        if counts.get(source, 0) >= FANOUT:
            continue
        counts[source] = counts.get(source, 0) + 1
        if target.span_id not in existing:
            existing.add(target.span_id)
            rows.append(FusedEvidence(target, Fraction(), ()))
            added.append((source, symbol, target.span_id))
    _remaining(deadline, cancelled)
    permit.check()
    return FusionResult(tuple(rows), result.list_order, result.list_saturated, tuple(added))
