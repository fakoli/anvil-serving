import json
import ssl
import threading
from email.message import Message

import pytest

from anvil_serving.memory import quality_transport as transport


TOKEN = "ask_" + "a" * 43
RECALL = {"results": [{"id": "fact-1", "text": "safe", "document_id": "document-1"}],
          "truncated": False, "omitted_results": 0}


class Response:
    def __init__(self, raw, status=200, content_type="application/json"):
        self.raw, self.status, self.reads = raw, status, []
        self.headers = Message()
        self.headers["Content-Type"] = content_type

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass

    def read(self, limit):
        self.reads.append(limit)
        return self.raw[:limit]


class Connection:
    def __init__(self, response):
        self.response, self.requests = response, []
        self.sock = self
        self.closed = threading.Event()
        self.interrupted = threading.Event()

    def connect(self):
        pass

    def settimeout(self, seconds):
        assert seconds > 0

    def request(self, method, path, **kwargs):
        self.requests.append((method, path, kwargs))

    def getresponse(self):
        return self.response

    def shutdown(self, _how):
        self.interrupted.set()

    def close(self):
        self.closed.set()


def wire(operation, result, **fields):
    return json.dumps({"alias": "memory.user", "backend": "hindsight", "operation": operation,
                       "result": result, **fields}).encode()


@pytest.mark.parametrize("origin", ["http://127.0.0.1:9876", "https://router.example.test/"])
def test_query_sends_only_exact_read_operations_to_fresh_connections(monkeypatch, origin):
    ctx = object()
    monkeypatch.setattr(transport, "_tls_context", lambda: ctx)
    pending = [Response(wire("recall", RECALL)), Response(wire("reflect", {"text": "answer"}))]
    opened = []

    def connect(host, port, **options):
        connection = Connection(pending.pop(0))
        opened.append((host, port, options, connection))
        return connection

    monkeypatch.setattr(transport.http.client, "HTTPConnection", connect)
    monkeypatch.setattr(transport.http.client, "HTTPSConnection", connect)
    query = transport.query_factory(origin, "approved-home", TOKEN)
    assert query("recall", "fixture query", 64, 2) == RECALL
    assert query("reflect", "fixture query", 64, 2) == {"text": "answer"}
    assert len(opened) == 2
    for (host, port, options, connection), operation in zip(opened, ("recall", "reflect"), strict=True):
        if origin.startswith("https:"):
            assert (host, port, options["context"]) == ("router.example.test", None, ctx)
        else:
            assert (host, port) == ("127.0.0.1", 9876) and "context" not in options
        assert 0 < options["timeout"] <= 2
        [(method, path, request)] = connection.requests
        assert (method, path) == ("POST", "/v1/memory")
        assert request["headers"]["Authorization"] == "Bearer " + TOKEN
        assert json.loads(request["body"]) == {
            "alias": "memory.user", "bank": "approved-home", "require_governed": True,
            "operation": operation, "arguments": {"query": "fixture query", "max_tokens": 64, "budget": "low"},
        }
        assert connection.closed.wait(1)


@pytest.mark.parametrize("origin", ["http://router.example.test", "http://[::1]", "http://127.0.0.2",
                                    "https://name@router.example.test", "https://router.example.test/v1",
                                    "https://router.example.test?", "https://router.example.test#",
                                    "https://router.example.test:", "https://router.example.test\n",
                                    "https://[fe80::1%25zone]"])
def test_invalid_origin_cannot_start_transport(origin):
    with pytest.raises(transport.QualityTransportError, match="configuration is invalid"):
        transport.query_factory(origin, "bank", TOKEN)


@pytest.mark.parametrize("token", ["operator-token", "ask_ts1_" + "a" * 43, TOKEN + "\r\nPrivate: fixture"])
def test_factory_requires_a_human_device_key(token):
    with pytest.raises(transport.QualityTransportError) as caught:
        transport.query_factory("http://127.0.0.1:9876", "bank", token)
    assert token not in str(caught.value)


def test_tls_context_ignores_environment_overrides(monkeypatch, tmp_path):
    system_bundle = tmp_path / "system.pem"
    system_bundle.touch()
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "user.pem"))
    defaults = ssl.DefaultVerifyPaths(None, None, "SSL_CERT_FILE", str(system_bundle), "SSL_CERT_DIR", "")
    monkeypatch.setattr(transport.ssl, "get_default_verify_paths", lambda: defaults)
    calls = []
    monkeypatch.setattr(transport.ssl, "SSLContext", lambda protocol: type("Fixture", (), {
        "load_verify_locations": lambda self, **kwargs: calls.append((protocol, kwargs)),
    })())
    transport._tls_context()
    assert calls == [(ssl.PROTOCOL_TLS_CLIENT, {"cafile": str(system_bundle), "capath": None})]


@pytest.mark.parametrize("status, error", [(401, PermissionError), (403, PermissionError), (504, TimeoutError),
                                          (307, transport.QualityTransportError), (503, transport.QualityTransportError)])
def test_refusal_never_reads_error_body_or_redirects(monkeypatch, status, error):
    response = Response(b"private content", status=status)
    response.headers["Location"] = "https://unapproved.example.test"
    connection = Connection(response)
    monkeypatch.setattr(transport.http.client, "HTTPConnection", lambda *_args, **_kwargs: connection)
    query = transport.query_factory("http://127.0.0.1:9876", "bank", TOKEN)
    with pytest.raises(error) as caught:
        query("recall", "fixture query", 64, 2)
    assert len(connection.requests) == 1 and not response.reads and connection.closed.wait(1)
    assert not any(value in str(caught.value) for value in (TOKEN, "unapproved", "private"))


@pytest.mark.parametrize("raw", [
    b'{"result":"private","result":{}}',
    wire("reflect", {"text": "private"}),
    wire("recall", {"results": [], "truncated": False}),
    wire("recall", RECALL, backend="private"),
    wire("recall", RECALL, leaked="private"),
])
def test_malformed_result_is_redacted(monkeypatch, raw):
    connection = Connection(Response(raw))
    monkeypatch.setattr(transport.http.client, "HTTPConnection", lambda *_args, **_kwargs: connection)
    query = transport.query_factory("http://127.0.0.1:9876", "bank", TOKEN)
    with pytest.raises(transport.QualityTransportError, match=r"^Approved memory result is unavailable\.$"):
        query("recall", "fixture query", 64, 2)


def test_response_size_and_content_type_are_checked(monkeypatch):
    response = Response(wire("recall", RECALL))
    connection = Connection(response)
    monkeypatch.setattr(transport.http.client, "HTTPConnection", lambda *_args, **_kwargs: connection)
    monkeypatch.setattr(transport, "_MAX_RESPONSE", 32)
    query = transport.query_factory("http://127.0.0.1:9876", "bank", TOKEN)
    with pytest.raises(transport.QualityTransportError):
        query("recall", "fixture query", 64, 2)
    assert response.reads == [33]
    response.headers["Content-Type"] = "application/json"
    with pytest.raises(transport.QualityTransportError):
        query("recall", "fixture query", 64, 2)
    assert response.reads == [33]


def test_expired_budget_and_unsupported_operations_never_connect(monkeypatch):
    monkeypatch.setattr(transport.http.client, "HTTPConnection", lambda *_args, **_kwargs: pytest.fail("unexpected call"))
    query = transport.query_factory("http://127.0.0.1:9876", "bank", TOKEN)
    with pytest.raises(TimeoutError):
        query("recall", "fixture query", 64, 0)
    with pytest.raises(transport.QualityTransportError):
        query("retain", "fixture query", 64, 2)
    with pytest.raises(transport.QualityTransportError):
        query("reflect", "fixture query", 8192, 2)


def test_absolute_deadline_interrupts_a_blocked_response(monkeypatch):
    connection = Connection(Response(wire("recall", RECALL)))

    def stalled_read(_limit):
        assert connection.interrupted.wait(2)
        return wire("recall", RECALL)

    monkeypatch.setattr(connection.response, "read", stalled_read)
    monkeypatch.setattr(transport.http.client, "HTTPConnection", lambda *_args, **_kwargs: connection)
    query = transport.query_factory("http://127.0.0.1:9876", "bank", TOKEN)
    with pytest.raises(TimeoutError):
        query("recall", "fixture query", 64, 0.1)
    assert connection.interrupted.is_set() and connection.closed.wait(1)


def test_late_connect_cannot_send_question_or_accumulate_workers(monkeypatch):
    connection = Connection(Response(wire("recall", RECALL)))
    release = threading.Event()
    opened = []

    def delayed_connect():
        assert release.wait(2)

    def connect(*_args, **_kwargs):
        opened.append(True)
        return connection

    monkeypatch.setattr(connection, "connect", delayed_connect)
    monkeypatch.setattr(transport.http.client, "HTTPConnection", connect)
    query = transport.query_factory("http://127.0.0.1:9876", "bank", TOKEN)
    try:
        with pytest.raises(TimeoutError):
            query("recall", "fixture query", 64, 0.1)
        with pytest.raises(TimeoutError):
            query("recall", "fixture query", 64, 0.1)
    finally:
        release.set()
    assert connection.closed.wait(1) and not connection.requests and len(opened) == 1


def test_complete_response_is_returned_when_clock_crosses_deadline(monkeypatch):
    from types import SimpleNamespace
    clock = {'value': 0}
    response = Response(wire('recall', {**RECALL, 'results':[{'id':'fact', 'text':'private-canary'}]}))
    original_read = response.read
    def read(limit):
        raw = original_read(limit)
        clock['value'] = 2
        return raw
    response.read = read
    connection = Connection(response)
    monkeypatch.setattr(transport, 'time', SimpleNamespace(monotonic=lambda: clock['value']))
    monkeypatch.setattr(transport.http.client, 'HTTPConnection', lambda *_args, **_kwargs: connection)
    query = transport.query_factory('http://127.0.0.1:9876', 'bank', TOKEN)
    result = query('recall', 'fixture query', 64, 1)
    assert result['results'][0]['text'] == 'private-canary'
    assert connection.closed.wait(1)


def test_completed_result_does_not_wait_for_response_cleanup(monkeypatch):
    from types import SimpleNamespace
    cleanup_started, release = threading.Event(), threading.Event()
    response = Response(wire('recall', RECALL))
    def exit_response(*_args):
        cleanup_started.set()
        assert release.wait(2)
    response.__class__ = type('BlockingResponse', (Response,), {'__exit__': exit_response})
    connection = Connection(response)
    main = threading.current_thread()
    main_calls = 0
    def clock():
        nonlocal main_calls
        if threading.current_thread() is main:
            main_calls += 1
            if main_calls == 4:
                assert cleanup_started.wait(1)
                return 2
        return 0
    monkeypatch.setattr(transport, 'time', SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(transport.http.client, 'HTTPConnection', lambda *_args, **_kwargs: connection)
    query = transport.query_factory('http://127.0.0.1:9876', 'bank', TOKEN)
    try:
        assert query('recall', 'fixture query', 64, 1) == RECALL
        assert not connection.closed.is_set()
    finally:
        release.set()
    assert connection.closed.wait(1)


def test_next_serial_query_waits_for_previous_connection_cleanup(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    cleanup_started, release, next_started = threading.Event(), threading.Event(), threading.Event()
    first = Response(wire('recall', RECALL))
    def exit_response(*_args):
        cleanup_started.set()
        assert release.wait(2)
    first.__class__ = type('BlockingResponse', (Response,), {'__exit__': exit_response})
    opened = []
    pending = [first, Response(wire('reflect', {'text':'answer'}))]
    def connect(*_args, **_kwargs):
        connection = Connection(pending.pop(0))
        opened.append(connection)
        return connection
    monkeypatch.setattr(transport.http.client, 'HTTPConnection', connect)
    query = transport.query_factory('http://127.0.0.1:9876', 'bank', TOKEN)
    try:
        assert query('recall', 'question', 64, 1) == RECALL
        assert cleanup_started.wait(1)
        def reflect():
            next_started.set()
            return query('reflect', 'question', 64, 1)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(reflect)
            assert next_started.wait(1)
            assert not future.done() and len(opened) == 1
            release.set()
            assert future.result(timeout=2) == {'text':'answer'}
    finally:
        release.set()
    assert len(opened) == 2 and opened[0].closed.wait(1) and opened[1].closed.wait(1)


@pytest.mark.parametrize('status', [401, 403])
def test_completed_denial_is_preserved_at_deadline(monkeypatch, status):
    from types import SimpleNamespace
    clock = {'value':0}
    response = Response(b'private response', status=status)
    connection = Connection(response)
    def getresponse():
        clock['value'] = 2
        return response
    connection.getresponse = getresponse
    monkeypatch.setattr(transport, 'time', SimpleNamespace(monotonic=lambda: clock['value']))
    monkeypatch.setattr(transport.http.client, 'HTTPConnection', lambda *_args, **_kwargs: connection)
    query = transport.query_factory('http://127.0.0.1:9876', 'bank', TOKEN)
    with pytest.raises(PermissionError, match='^Approved memory query was denied\\.$'):
        query('recall', 'question', 64, 1)
    assert response.reads == [] and connection.closed.wait(1)


def test_deadline_crossing_while_acquiring_slot_does_not_dispatch_or_leak(monkeypatch):
    from types import SimpleNamespace
    ticks = iter([0, 0, 1])
    monkeypatch.setattr(transport, 'time', SimpleNamespace(monotonic=lambda: next(ticks)))
    connection = Connection(Response(wire('recall', RECALL)))
    opened = []
    def connect(*_args, **_kwargs):
        opened.append(True)
        return connection
    monkeypatch.setattr(transport.http.client, 'HTTPConnection', connect)
    query = transport.query_factory('http://127.0.0.1:9876', 'bank', TOKEN)
    with pytest.raises(TimeoutError):
        query('recall', 'question', 64, 1)
    assert not opened
    monkeypatch.setattr(transport, 'time', SimpleNamespace(monotonic=lambda: 0))
    assert query('recall', 'question', 64, 1) == RECALL
    assert len(opened) == 1
