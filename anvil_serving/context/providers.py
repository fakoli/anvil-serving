"""Experimental, owner-validated candidate boundary for scoped retrieval."""

from dataclasses import dataclass
from itertools import islice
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


def _source_id(grant, label):
    return digest(canonical([grant.manifest, grant.revision, label]))


def hydrate(permit, provider, *, limit=256, timeout=0.25, cancelled=lambda: False):
    """Ask a provider for candidates and hydrate only from the checked owner view.

    Providers must cooperate with the supplied check for prompt cancellation. Results
    are checked again after each call and before release, including permit revocation.
    """
    if type(limit) is not int or not 1 <= limit <= 256 or not 0 < timeout <= 0.25:
        raise ContextError("invalid_provider_request")
    deadline = time.monotonic() + timeout

    def check():
        if cancelled():
            raise ContextError("cancelled")
        if time.monotonic() >= deadline:
            raise ContextError("deadline")

    def evaluate(files):
        check()
        grant = permit.grant
        sources = {_source_id(grant, label): (label, data) for label, data in files.items()}
        catalog = tuple(Source(key, digest(data)) for key, (_, data) in sorted(sources.items()))
        offered = iter(provider(catalog, grant.revision, grant.manifest, check))

        def checked():
            while True:
                check()
                try:
                    item = next(offered)
                except StopIteration:
                    return
                check()
                yield item

        items = list(islice(checked(), limit + 1))
        if len(items) > limit:
            raise ContextError("candidate_overflow")
        evidence = []
        for item in items:
            check()
            if not isinstance(item, Candidate) or item.file_id not in sources:
                raise ContextError("invalid_candidate")
            label, data = sources[item.file_id]
            if not (
                item.revision == grant.revision
                and item.generation == grant.manifest
                and item.blob == digest(data)
                and type(item.start) is int
                and type(item.end) is int
                and 0 <= item.start < item.end <= len(data)
                and isinstance(item.text, str)
                and isinstance(item.provenance, str)
                and 0 < len(item.provenance) <= 128
            ):
                raise ContextError("invalid_candidate")
            try:
                text = data[item.start : item.end].decode("utf-8")
            except UnicodeDecodeError:
                raise ContextError("invalid_candidate") from None
            if text != item.text:
                raise ContextError("invalid_candidate")
            span_id = digest(
                canonical([grant.manifest, grant.revision, item.blob, item.start, item.end])
            )
            evidence.append(Evidence(span_id, label, item.start, item.end, text, item.provenance))
        check()
        return tuple(evidence)

    result = permit.evaluate(evaluate)
    check()
    return result
