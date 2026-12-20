"""Bounded, session-local follow-up reads over owner-validated evidence."""

import re
import secrets
import threading
from dataclasses import asdict, dataclass

from .export import ContextError, canonical, digest
from .providers import Evidence, _generation, _source_id
from .sections import ranges


@dataclass(frozen=True)
class PartialEvidence:
    label: str
    start: int
    end: int
    text: str
    provenance: str
    file_size: int
    complete: bool
    section_complete: bool
    sections: tuple
    handle: str
    remaining_reads: int
    remaining_tokens: int


def _sections_complete(start, end, section_ranges):
    intersected = [
        (left, right) for _, left, right in section_ranges if start < right and end > left
    ]
    return bool(intersected) and all(start <= left and end >= right for left, right in intersected)


class ReadSession:
    """An explicit per-session budget; handles never contain source identifiers."""

    def __init__(self, permit, *, reads, tokens, count, max_handles=6):
        if (
            type(reads) is not int
            or not 0 <= reads <= 6
            or type(tokens) is not int
            or not 0 <= tokens <= 16384
            or type(max_handles) is not int
            or not 1 <= max_handles <= 6
            or not callable(count)
        ):
            raise ContextError("invalid_budget")
        permit.check()
        self._permit = permit
        self._reads = reads
        self._tokens = tokens
        self._count = count
        self._max_handles = max_handles
        self._handles = {}
        self._closed = False
        self._lock = threading.Lock()

    def describe(self, evidence):
        with self._lock:
            if (
                self._closed
                or not isinstance(evidence, Evidence)
                or not isinstance(evidence.label, str)
                or not isinstance(evidence.text, str)
                or not isinstance(evidence.provenance, str)
                or not isinstance(evidence.span_id, str)
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", evidence.provenance) is None
                or len(self._handles) >= self._max_handles
            ):
                raise ContextError("invalid_evidence")

            def validate(files):
                data = files.get(evidence.label)
                if data is None or type(evidence.start) is not int or type(evidence.end) is not int:
                    raise ContextError("invalid_evidence")
                start, end = evidence.start, evidence.end
                generation = _generation(self._permit.grant)
                file_id = _source_id(generation, evidence.label)
                expected = digest(
                    canonical(
                        [generation, self._permit.grant.revision, file_id, digest(data), start, end]
                    )
                )
                try:
                    encoded = evidence.text.encode("utf-8")
                except UnicodeEncodeError:
                    raise ContextError("invalid_evidence") from None
                if not (
                    0 <= start < end <= len(data)
                    and end - start <= 4096
                    and (start == 0 or data[start - 1] == 10)
                    and (end == len(data) or data[end - 1] == 10)
                    and data[start:end] == encoded
                    and expected == evidence.span_id
                ):
                    raise ContextError("invalid_evidence")
                return len(data), ranges(evidence.label, data)

            size, section_ranges = self._permit.evaluate(validate)
            self._permit.check()
            handle = secrets.token_urlsafe(32)
            result = PartialEvidence(
                evidence.label,
                evidence.start,
                evidence.end,
                evidence.text,
                evidence.provenance,
                size,
                evidence.start == 0 and evidence.end == size,
                _sections_complete(evidence.start, evidence.end, section_ranges),
                section_ranges,
                handle,
                self._reads,
                self._tokens,
            )
            if len(canonical(asdict(result))) > 32768:
                raise ContextError("overflow")
            self._permit.check()
            self._handles[handle] = (evidence.label, evidence.provenance)
            return result

    def close(self):
        """Revoke every retained handle in this session."""
        with self._lock:
            self._closed = True
            self._handles.clear()
            self._reads = 0

    def read(self, handle, *, start=None, end=None, section=None):
        with self._lock:
            if (
                self._closed
                or not isinstance(handle, str)
                or handle not in self._handles
                or self._reads <= 0
            ):
                raise ContextError("denied")
            label, provenance = self._handles[handle]

            def load(files):
                data = files[label]
                available = None
                if section is not None:
                    available = ranges(label, data)
                    if (
                        start is not None
                        or end is not None
                        or type(section) is not int
                        or not 0 <= section < len(available)
                    ):
                        raise ContextError("invalid_range")
                    _, left, right = available[section]
                else:
                    left, right = start, end
                if (
                    type(left) is not int
                    or type(right) is not int
                    or not 0 <= left < right <= len(data)
                    or right - left > 4096
                    or (left and data[left - 1] != 10)
                    or (right < len(data) and data[right - 1] != 10)
                ):
                    raise ContextError("invalid_range")
                try:
                    text = data[left:right].decode("utf-8")
                except UnicodeDecodeError:
                    raise ContextError("invalid_range") from None
                cost = self._count(text)
                if type(cost) is not int or cost <= 0 or cost > self._tokens:
                    raise ContextError("budget_exceeded")
                return (
                    left,
                    right,
                    text,
                    cost,
                    len(data),
                    (available if available is not None else ranges(label, data)),
                )

            left, right, text, cost, size, section_ranges = self._permit.evaluate(load)
            self._permit.check()
            result = PartialEvidence(
                label,
                left,
                right,
                text,
                provenance,
                size,
                left == 0 and right == size,
                _sections_complete(left, right, section_ranges),
                section_ranges,
                handle,
                self._reads - 1,
                self._tokens - cost,
            )
            if len(canonical(asdict(result))) > 32768:
                raise ContextError("overflow")
            self._permit.check()
            self._reads -= 1
            self._tokens -= cost
            return result
