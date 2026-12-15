"""Body binding and strict Connect review transport."""
import hashlib
import sys

import pytest

from anvil_serving.router.memory_review import MemoryReviewError, dispatch
from anvil_serving.router.memory import MemoryRouter
from tests.router.test_connect_keys import portal, running, send_http, assertion  # noqa: F401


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
    with pytest.raises(MemoryReviewError): call(b'x'*(128*1024 + 1))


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


@pytest.mark.parametrize('text', ['<' * 16384, '😀' * 4096, '\x01' * 16383 + 'x'])
def test_legal_full_size_escaped_text_passes_bounded_transport(text):
    import json
    body = json.dumps({'operation':'decide', 'proposal_id':'p', 'decision':'approve',
                       'expected_digest':'a'*64, 'reviewed_text':text}, ensure_ascii=True).encode()
    assert len(body) < 128*1024
    assert call(body)['reviewed_text'] == text


def test_go_html_escaped_full_size_reviewed_text():
    import json
    body = (b'{"operation":"decide","reviewed_text":"' + b'\\u003c'*16384 + b'"}')
    assert len(body) > 32768 and len(body) < 128*1024
    assert json.loads(body)['reviewed_text'] == '<'*16384
    assert call(body)['reviewed_text'] == '<'*16384

# Exercise actual HTTP ingress, signing and replay rather than only the adapter.
def test_http_review_uses_signed_member_and_shared_account_checker(request, monkeypatch):
    review_portal = request.getfixturevalue("portal")
    calls = []
    class Workflows:
        def review_service(self, store, checker):
            assert callable(checker) and store.owner_check is checker
            class Review:
                def dispatch(self, signed, request):
                    calls.append((signed.binding.subject, request))
                    if not checker(signed.binding.subject, str(signed.binding.policy_generation), signed.binding.epoch):
                        raise ValueError
                    return {"proposals": []}
            return Review()
    memory = MemoryRouter([])
    memory.workflows = Workflows()
    body = b'{"operation":"list"}'
    target = '/v1/connect/memory?body_sha256=' + hashlib.sha256(body).hexdigest()
    with running(review_portal, monkeypatch, memory=memory) as (address, secret, _check, master):
        signed = assertion(secret, target=target)
        status, headers, raw = send_http(address, target, body, {'X-Anvil-Connect-Identity':signed})
        assert status == 200 and headers['Cache-Control'] == 'no-store' and raw == b'{"proposals": []}'
        assert send_http(address, target, body, {'X-Anvil-Connect-Identity':signed})[0] != 200
        assert send_http(address, target, body, {'Authorization':'Bearer '+master})[0] == 401
        assert send_http(address, target, body, {'X-Anvil-Connect-Identity':assertion(secret, role='admin', target=target)})[0] == 401
        assert send_http(address, target, b'{}', {'X-Anvil-Connect-Identity':assertion(secret, target=target)})[0] != 200
        assert send_http(address, target+'&extra=1', body, {'X-Anvil-Connect-Identity':assertion(secret, target=target+'&extra=1')})[0] != 200
        assert len(calls) == 1
        review_portal[1].clear()
        assert send_http(address, target, body, {'X-Anvil-Connect-Identity':assertion(secret, target=target)})[0] != 200


def test_http_review_holds_unavailable_service_and_invalid_projection(request, monkeypatch):
    review_portal = request.getfixturevalue("portal")
    memory = MemoryRouter([])
    with running(review_portal, monkeypatch, memory=memory) as (address, secret, _check, master):
        body=b'{}';target='/v1/connect/memory?body_sha256='+hashlib.sha256(body).hexdigest()
        assert send_http(address,target,body,{'Authorization':'Bearer '+master})[0] == 404
        assert send_http(address,target,body,{'Authorization':'Bearer unrelated'})[0] == 401
    class Workflows:
        def review_service(self, _store, _checker):
            class Review:
                def dispatch(self, _signed, _request):
                    return {'bad': float('nan')}
            return Review()
    memory.workflows=Workflows()
    with running(review_portal, monkeypatch, memory=memory) as (address, secret, _check, _master):
        status, headers, _raw=send_http(address,target,body,{'X-Anvil-Connect-Identity':assertion(secret,target=target)})
        assert status == 503 and headers['Cache-Control'] == 'no-store'


def test_http_review_rejects_framing_and_large_signed_bodies(request, monkeypatch):
    review_portal = request.getfixturevalue("portal")
    class Workflows:
        def review_service(self, _store, _checker):
            class Review:
                def dispatch(self, _signed, _request):
                    pytest.fail("invalid request reached review")
            return Review()
    memory = MemoryRouter([])
    memory.workflows = Workflows()
    with running(review_portal, monkeypatch, memory=memory) as (address, secret, _check, _master):
        for body, content_type, expected in [(b'{}', 'text/plain', 400), (b'x' * (128*1024+1), 'application/json', 413)]:
            target = '/v1/connect/memory?body_sha256=' + hashlib.sha256(body).hexdigest()
            # Both rejections must happen before reading a body. Sending it
            # can race the server closing the connection after its response.
            status, headers, _ = send_http(address, target, b'', {
                'Content-Type': content_type, 'Content-Length': str(len(body)),
                'X-Anvil-Connect-Identity': assertion(secret, target=target)})
            assert status == expected and headers['Cache-Control'] == 'no-store'


@pytest.mark.skipif(sys.platform != "linux", reason="Tailscale Unix ingress requires Linux")
def test_review_is_denied_on_tailscale_unix_ingress(request, monkeypatch):
    import secrets
    import tempfile
    import threading
    from pathlib import Path
    from anvil_serving.router import connect_keys
    from anvil_serving.router.config import ServerConfig
    from anvil_serving.router.front_door import make_server
    from anvil_serving.router.tailscale import ServePolicy
    from tests.router.helpers import StaticBackend
    from tests.router.test_tailscale_keys import send

    review_portal = request.getfixturevalue("portal")
    store = review_portal[0].store
    monkeypatch.setattr(connect_keys, "principal_checker", lambda *_: store.owner_check)
    secret, check, master = (secrets.token_urlsafe(32) for _ in range(3))
    monkeypatch.setenv("TEST_REVIEW_SIGNING", secret)
    monkeypatch.setenv("TEST_REVIEW_CHECK", check)
    class Workflows:
        def review_service(self, _store, _checker):
            class Review:
                def dispatch(self, *_args):
                    pytest.fail("Serve reached personal review")
            return Review()
    memory = MemoryRouter([])
    memory.workflows = Workflows()
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        path = Path(directory) / "serve.sock"
        config = ServerConfig(api_keys_path=str(store.path), connect_keys_env="TEST_REVIEW_SIGNING",
                              connect_check_env="TEST_REVIEW_CHECK", connect_home_url="https://home.example.test",
                              tailscale=ServePolicy(str(path), {}))
        server = make_server("127.0.0.1", 0, StaticBackend(["ok"]), auth_token=master,
                             model_routes=["llm.primary"], server_config=config, memory=memory)
        server.daemon_threads = False
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            body=b'{}'; target='/v1/connect/memory?body_sha256='+hashlib.sha256(body).hexdigest()
            status, _ = send(path, master, target, body={}, headers={"X-Anvil-Connect-Identity": assertion(secret, target=target)})
            assert status == 403
        finally:
            server.shutdown(); server.server_close(); thread.join(5)


@pytest.mark.parametrize("size,expected", [(16384, 200), (32768, 503)])
def test_review_matches_home_escaped_response_budget(request, monkeypatch, size, expected):
    review_portal = request.getfixturevalue("portal")
    class Workflows:
        def review_service(self, _store, _checker):
            return self

        def dispatch(self, _signed, _request):
            return {"proposal": {"proposed_text": "a" + "\u0001" * (size - 1),
                                 "evidence": {"before": "a" * 8192}}}

    memory = MemoryRouter([])
    memory.workflows = Workflows()
    with running(review_portal, monkeypatch, memory=memory) as (address, secret, _check, _master):
        body = b'{"operation":"review","proposal_id":"item"}'
        target = '/v1/connect/memory?body_sha256=' + hashlib.sha256(body).hexdigest()
        status, headers, raw = send_http(address, target, body, {
            'X-Anvil-Connect-Identity': assertion(secret, target=target)})
        assert status == expected and headers['Cache-Control'] == 'no-store'
        if expected == 200:
            assert 65536 < len(raw) <= 192 * 1024


def test_single_token_router_authenticates_before_disabled_review_route():
    from tests.router.test_front_door import running_server

    with running_server(auth=True) as address:
        assert send_http(address, "/v1/connect/memory", b"{}", {})[0] == 401


def test_replayed_assertion_is_rejected_before_waiting_for_body(request, monkeypatch):
    import socket

    review_portal = request.getfixturevalue('portal')
    class Workflows:
        def review_service(self, _store, _checker):
            return self
        def dispatch(self, _signed, _request):
            return {'proposals': []}
    memory = MemoryRouter([])
    memory.workflows = Workflows()
    body = b'{"operation":"list"}'
    target = '/v1/connect/memory?body_sha256=' + hashlib.sha256(body).hexdigest()
    with running(review_portal, monkeypatch, memory=memory) as (address, secret, _check, _master):
        signed = assertion(secret, target=target)
        assert send_http(address, target, body, {'X-Anvil-Connect-Identity': signed})[0] == 200
        with socket.create_connection(address, timeout=1) as client:
            client.settimeout(1)
            client.sendall((f'POST {target} HTTP/1.1\r\nHost: home.example.test\r\n'
                            f'Content-Type: application/json\r\nContent-Length: {len(body)}\r\n'
                            f'X-Anvil-Connect-Identity: {signed}\r\n\r\n').encode())
            assert b' 401 ' in client.recv(4096).split(b'\r\n', 1)[0]


def test_invalid_framing_does_not_consume_signed_assertion(request, monkeypatch):
    review_portal = request.getfixturevalue('portal')
    class Workflows:
        def review_service(self, _store, _checker): return self
        def dispatch(self, _signed, _request): return {'proposals': []}
    memory = MemoryRouter([])
    memory.workflows = Workflows()
    body = b'{"operation":"list"}'
    target = '/v1/connect/memory?body_sha256=' + hashlib.sha256(body).hexdigest()
    with running(review_portal, monkeypatch, memory=memory) as (address, secret, _check, _master):
        signed = assertion(secret, target=target)
        assert send_http(address, target, body, {'Content-Type': 'text/plain',
                          'X-Anvil-Connect-Identity': signed})[0] == 400
        assert send_http(address, target, body, {'X-Anvil-Connect-Identity': signed})[0] == 200
