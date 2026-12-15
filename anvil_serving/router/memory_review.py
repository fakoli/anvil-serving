"""Signed, body-bound Connect transport for personal proposal review."""
import hashlib
import hmac
import json
import re

_TARGET = re.compile(r'/v1/connect/memory\?body_sha256=([0-9a-f]{64})\Z')
_MAX_BODY = 128 * 1024


class MemoryReviewError(ValueError):
    """Invalid authentication, request, or unavailable review."""


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def dispatch(verifier, headers, target, body, service):
    """Verify exact signed POST target and raw body before dispatching.

    Caller must cap the body before reading, require JSON, use no-store, and
    expose this only on its dedicated Connect listener with bounded slots.
    """
    try:
        match = _TARGET.fullmatch(target) if type(target) is str else None
        if match is None or type(body) is not bytes or len(body) > _MAX_BODY:
            raise ValueError
        assertion = verifier.verify(headers, method='POST', target=target, consume_replay=True)
        if not hmac.compare_digest(hashlib.sha256(body).hexdigest(), match.group(1)):
            raise ValueError
        request = json.loads(body.decode('utf-8'), object_pairs_hook=_unique,
                             parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()))
        if type(request) is not dict:
            raise ValueError
        return service.dispatch(assertion, request)
    except Exception:
        raise MemoryReviewError('personal review unavailable') from None
