"""Body binding and strict Connect review transport."""
import hashlib

import pytest

from anvil_serving.router.memory_review import MemoryReviewError, dispatch


class Verifier:
    def verify(self, _headers, *, method, target, consume_replay):
        assert method == 'POST' and target.startswith('/v1/connect/memory?') and consume_replay
        return 'signed'


class Service:
    def dispatch(self, assertion, request):
        assert assertion == 'signed'
        return request


def call(body, *, target=None):
    target = target or '/v1/connect/memory?body_sha256=' + hashlib.sha256(body).hexdigest()
    return dispatch(Verifier(), {}, target, body, Service())


def test_body_is_bound_and_closed_parser_rejects_duplicates():
    body = b'{"operation":"list"}'
    assert call(body) == {'operation':'list'}
    with pytest.raises(MemoryReviewError): call(body, target='/v1/connect/memory?body_sha256='+'0'*64)
    with pytest.raises(MemoryReviewError): call(b'{"operation":"list","operation":"decide"}')
    with pytest.raises(MemoryReviewError): call(b'{"operation":NaN}')
    with pytest.raises(MemoryReviewError): call(b'x'*32769)


def test_real_signature_covers_target_and_replay():
    from email.message import Message
    from anvil_serving.observability.dashboard.access import ConnectVerifier
    from tests.router.test_connect_keys import assertion
    secret = 'A' * 43
    verifier = ConnectVerifier({'resource':'router-keys', 'keys':[{'id':'router-keys',
        'secret_env':'TEST_SECRET'}], 'principals':{}}, origin='https://home.example.test',
        environment={'TEST_SECRET':secret})
    class SignedService:
        def dispatch(self, signed, request):
            assert signed.binding.role == 'member'
            return request
    body = b'{"operation":"list"}'
    target = '/v1/connect/memory?body_sha256=' + hashlib.sha256(body).hexdigest()
    headers = Message()
    headers['X-Anvil-Connect-Identity'] = assertion(secret, target=target)
    assert dispatch(verifier, headers, target, body, SignedService()) == {'operation':'list'}
    with pytest.raises(MemoryReviewError): dispatch(verifier, headers, target, body, SignedService())
    headers.replace_header('X-Anvil-Connect-Identity', assertion(secret, target=target))
    with pytest.raises(MemoryReviewError): dispatch(verifier, headers, target, b'{}', SignedService())
