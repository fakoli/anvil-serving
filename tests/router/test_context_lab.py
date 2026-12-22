import http.client
import socket
import threading

import pytest

from anvil_serving.router.context_lab import create_server


@pytest.fixture
def lab():
    calls = []

    def dispatch(path, raw):
        calls.append((path, raw))
        return 201, b'{"ok":true}', {"Content-Type": "application/json"}

    server = create_server(0, "test-token", dispatch)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, calls
    server.shutdown()
    server.server_close()
    thread.join()


def request(server, method, path, body=None, headers=None):
    connection = http.client.HTTPConnection(*server.server_address, timeout=2)
    connection.request(method, path, body=body, headers=headers or {})
    response = connection.getresponse()
    result = response.status, response.read()
    connection.close()
    return result


def test_authenticated_paths_and_dispatch(lab):
    server, calls = lab
    auth = {"Authorization": "Bearer test-token"}
    assert request(server, "GET", "/healthz")[0] == 401
    assert request(server, "GET", "/healthz", headers=auth)[0] == 200
    for path in ("/v1/chat/completions", "/v1/context/chat/completions"):
        assert request(server, "POST", path, b"{}", auth) == (201, b'{"ok":true}')
    assert len(calls) == 2
    assert request(server, "POST", "/other", b"{}", auth)[0] == 404
    assert request(server, "POST", "/v1/chat/completions", b'{"stream":true}', auth)[0] == 400
    # The listener rejects the advertised length before it reads the body.
    # Sending the payload concurrently can race the connection close on macOS.
    oversized = {**auth, "Content-Length": "262145"}
    assert request(server, "POST", "/v1/chat/completions", headers=oversized)[0] == 413
    assert len(calls) == 2


def test_duplicate_headers_fail_closed(lab):
    server, calls = lab
    with socket.create_connection(server.server_address, timeout=2) as connection:
        connection.sendall(
            b"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer test-token\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\n{}"
        )
        assert b" 400 " in connection.recv(1024)
    assert not calls


def test_rejects_empty_token():
    with pytest.raises(ValueError):
        create_server(0, "", lambda *_: None)
