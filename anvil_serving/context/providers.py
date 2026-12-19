"""Experimental, owner-validated candidate boundary for scoped retrieval."""

from dataclasses import dataclass, replace
from itertools import islice
import math
import re
import time

from .export import ContextError, canonical, digest


@dataclass(frozen=True)
class Source:
    file_id: str
    blob: str


@dataclass(frozen=True)
class Candidate:
    file_id: str
    revision: str
    generation: str
    blob: str
    start: int
    end: int
    text: str
    provenance: str


@dataclass(frozen=True)
class Evidence:
    span_id: str
    label: str
    start: int
    end: int
    text: str
    provenance: str


@dataclass(frozen=True)
class CandidateBatch:
    provider: str
    version: str
    count: int
    saturated: bool
    candidates: object


@dataclass(frozen=True)
class ProviderResult:
    provider: str
    version: str
    candidates: int
    saturated: bool
    evidence: tuple[Evidence, ...]
    ranked_candidates: int | None = None


def _generation(grant):
    return digest(
        canonical(
            [
                grant.collection,
                grant.revision,
                grant.manifest,
                grant.epoch,
                sorted(grant.labels),
                grant.expires,
                vars(grant.caller),
                vars(grant.destination),
            ]
        )
    )


def _source_id(generation, label):
    return digest(canonical([generation, label]))


def _valid_timeout(timeout):
    return type(timeout) in (int, float) and 0 < timeout <= 0.25 and math.isfinite(timeout)


def hydrate(permit, provider, *, limit=256, timeout=0.25, cancelled=lambda: False, _deadline=None):
    """Ask a provider for candidates and hydrate only from the checked owner view.

    Providers must cooperate with the supplied check for prompt cancellation. Results
    are checked again after each call and before release, including permit revocation.
    """
    if type(limit) is not int or not 1 <= limit <= 256 or not _valid_timeout(timeout):
        raise ContextError("invalid_provider_request")
    deadline = time.monotonic() + timeout
    if _deadline is not None:
        try:
            valid_deadline = type(_deadline) in (int, float) and math.isfinite(_deadline)
        except OverflowError:
            valid_deadline = False
        if not valid_deadline:
            raise ContextError("invalid_provider_request")
        deadline = min(deadline, _deadline)

    check_abort = None

    def check():
        nonlocal check_abort
        reason = (
            "cancelled" if cancelled() else "deadline" if time.monotonic() >= deadline else None
        )
        if reason is not None:
            error = ContextError(reason)
            check_abort = (error, reason)
            raise error from None

    def provider_failure(error):
        if check_abort is not None and error is check_abort[0]:
            raise ContextError(check_abort[1]) from None
        raise ContextError("invalid_provider_result") from None

    def evaluate(files):
        check()
        grant = permit.grant
        generation = _generation(grant)
        check()
        sources = {}
        for label, data in files.items():
            check()
            sources[_source_id(generation, label)] = (label, data, digest(data))
        catalog_items = []
        for key, (_, _, blob) in sorted(sources.items()):
            check()
            catalog_items.append(Source(key, blob))
        catalog = tuple(catalog_items)
        check()
        try:
            batch = provider(catalog, grant.revision, generation, check)
        except Exception as error:
            provider_failure(error)
        check()
        identifier = r"[A-Za-z0-9][A-Za-z0-9._/-]{0,63}"
        if not (
            isinstance(batch, CandidateBatch)
            and isinstance(batch.provider, str)
            and re.fullmatch(identifier, batch.provider)
            and isinstance(batch.version, str)
            and re.fullmatch(identifier, batch.version)
            and type(batch.count) is int
            and 0 <= batch.count <= limit
            and type(batch.saturated) is bool
        ):
            raise ContextError("invalid_provider_result")
        if isinstance(batch.candidates, (str, bytes, bytearray)):
            raise ContextError("invalid_provider_result")
        try:
            offered = iter(batch.candidates)
        except Exception as error:
            provider_failure(error)

        def checked():
            while True:
                check()
                try:
                    item = next(offered)
                except StopIteration:
                    return
                except Exception as error:
                    provider_failure(error)
                check()
                yield item

        items = list(islice(checked(), limit + 1))
        if len(items) > limit:
            raise ContextError("candidate_overflow")
        if len(items) != batch.count:
            raise ContextError("invalid_provider_result")
        evidence = []
        for item in items:
            check()
            if (
                not isinstance(item, Candidate)
                or not isinstance(item.file_id, str)
                or item.file_id not in sources
            ):
                raise ContextError("invalid_candidate")
            label, data, blob = sources[item.file_id]
            if not (
                item.revision == grant.revision
                and item.generation == generation
                and item.blob == blob
                and type(item.start) is int
                and type(item.end) is int
                and 0 <= item.start < item.end <= len(data)
                and item.end - item.start <= 4096
                and isinstance(item.text, str)
                and isinstance(item.provenance, str)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", item.provenance) is not None
            ):
                raise ContextError("invalid_candidate")
            try:
                text = data[item.start : item.end].decode("utf-8")
            except UnicodeDecodeError:
                raise ContextError("invalid_candidate") from None
            if text != item.text:
                raise ContextError("invalid_candidate")
            span_id = digest(
                canonical(
                    [
                        generation,
                        grant.revision,
                        item.file_id,
                        item.blob,
                        item.start,
                        item.end,
                    ]
                )
            )
            evidence.append(Evidence(span_id, label, item.start, item.end, text, item.provenance))
        check()
        return ProviderResult(
            batch.provider, batch.version, batch.count, batch.saturated, tuple(evidence)
        )

    result = permit.evaluate(evaluate)
    check()
    return result


def native_search(
    permit, question, *, strategy="v1", hints=(), timeout=0.25, cancelled=lambda: False
):
    """Validate existing native output without changing its ranking or packing."""
    from . import search

    if strategy not in ("v1", "v4") or not _valid_timeout(timeout):
        raise ContextError("invalid_provider_request")
    deadline = time.monotonic() + timeout
    native = search.search(
        permit,
        question,
        strategy=strategy,
        hints=hints,
        timeout=timeout,
        cancelled=cancelled,
        _deadline=deadline,
    )
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ContextError("deadline")

    def offer(catalog, revision, generation, check):
        blobs = {source.file_id: source.blob for source in catalog}
        for record in native.records:
            check()
            file_id = _source_id(generation, record.label)
            if file_id not in blobs or digest(record.text.encode("utf-8")) != record.sha256:
                raise ContextError("invalid_candidate")
            yield Candidate(
                file_id,
                revision,
                generation,
                blobs[file_id],
                record.start,
                record.end,
                record.text,
                f"native/{strategy}",
            )

    result = hydrate(
        permit,
        lambda *args: CandidateBatch(
            "native", strategy, len(native.records), native.saturated, offer(*args)
        ),
        limit=6,
        timeout=remaining,
        cancelled=cancelled,
        _deadline=deadline,
    )
    return replace(result, ranked_candidates=native.candidates)


def native_candidates(
    permit, question, *, strategy="v1", hints=(), timeout=0.25, cancelled=lambda: False
):
    """Return ranked native candidates before section selection and packing.

    Native rankers are trusted in-process implementations. Their work checks the
    deadline cooperatively; this API does not execute arbitrary remote workers.
    """
    from . import search

    if strategy not in ("v1", "v4") or not _valid_timeout(timeout):
        raise ContextError("invalid_provider_request")
    deadline = time.monotonic() + timeout

    def check():
        if cancelled():
            raise ContextError("cancelled")
        if time.monotonic() >= deadline:
            raise ContextError("deadline")

    check()
    terms = search._validate_query(question, hints, strategy)

    def rank(files, index):
        ranked, saturated, _, _ = search._rank_candidates(
            files, index, terms, question, strategy, check
        )
        records = []
        for row in ranked:
            check()
            label, start, end = row[-3:]
            data = files[label]
            records.append((label, start, end, data[start:end].decode("utf-8")))
        return records, saturated

    records, saturated = permit.evaluate_indexed(rank)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ContextError("deadline")

    def offer(catalog, revision, generation, check):
        blobs = {source.file_id: source.blob for source in catalog}
        for label, start, end, text in records:
            check()
            file_id = _source_id(generation, label)
            yield Candidate(
                file_id,
                revision,
                generation,
                blobs[file_id],
                start,
                end,
                text,
                f"native/{strategy}",
            )

    result = hydrate(
        permit,
        lambda *args: CandidateBatch("native", strategy, len(records), saturated, offer(*args)),
        timeout=remaining,
        cancelled=cancelled,
        _deadline=deadline,
    )
    check()
    return result
