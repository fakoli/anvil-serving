"""A bounded, loopback-only HTTP boundary for an isolated context lab."""

import hmac
import json
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_MAX_BODY = 262144
_MAX_CONCURRENT = 16
_TIMEOUT_SECONDS = 15
_PATHS = {"/v1/chat/completions", "/v1/context/chat/completions"}
_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("invalid JSON constant")


class _LabServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, port, access_token, dispatch):
        self.access_token = access_token
        self.dispatch = dispatch
        self.slots = threading.BoundedSemaphore(_MAX_CONCURRENT)
        super().__init__(("127.0.0.1", port), _LabHandler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(_TIMEOUT_SECONDS)
        return connection, address

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        # Request data and authentication must never reach the server log.
        pass


class _LabHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def _reply(self, status, body=b"", headers=None):
        self.close_connection = True
        self.send_response(status)
        for name, value in (headers or {}).items():
            if (
                isinstance(name, str)
                and isinstance(value, str)
                and _HEADER_NAME.fullmatch(name)
                and name.lower()
                not in {"content-length", "connection", "transfer-encoding", "server", "date"}
                and all(32 <= ord(char) <= 126 for char in value)
            ):
                self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _authorize(self):
        names = [name.lower() for name in self.headers.keys()]
        if (
            self.headers.defects
            or len(names) != len(set(names))
            or any(not _HEADER_NAME.fullmatch(name) for name in names)
            or self.headers.get("Transfer-Encoding") is not None
        ):
            self._reply(400)
            return False
        auth = self.headers.get("Authorization", "")
        expected = "Bearer " + self.server.access_token
        if not hmac.compare_digest(auth.encode("utf-8"), expected.encode("utf-8")):
            self._reply(401)
            return False
        return True

    def do_GET(self):
        if not self._authorize():
            return
        if self.path != "/healthz":
            self._reply(404)
            return
        self._reply(200, b'{"status":"ok"}', {"Content-Type": "application/json"})

    def do_POST(self):
        if not self._authorize():
            return
        if self.path not in _PATHS:
            self._reply(404)
            return
        length = self.headers.get("Content-Length")
        if length is None or not re.fullmatch(r"[0-9]{1,6}", length):
            self._reply(400)
            return
        size = int(length)
        if size > _MAX_BODY:
            self._reply(413)
            return
        try:
            raw = self.rfile.read(size)
            if len(raw) != size:
                self._reply(400)
                return
            payload = json.loads(
                raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant
            )
            if not isinstance(payload, dict) or payload.get("stream", False) is not False:
                self._reply(400)
                return
        except (ValueError, UnicodeDecodeError, RecursionError, socket.timeout):
            self._reply(400)
            return
        try:
            status, body, headers = self.server.dispatch(self.path, raw)
            if (
                not isinstance(status, int)
                or not 200 <= status <= 599
                or not isinstance(body, bytes)
                or not isinstance(headers, dict)
            ):
                raise ValueError("invalid dispatch response")
            self._reply(status, body, headers)
        except Exception:
            self._reply(502)


def create_server(port, access_token, dispatch):
    """Bind a short-lived lab server; the caller owns serving and shutdown."""
    if (
        not isinstance(access_token, str)
        or not access_token
        or not access_token.isascii()
        or any(ord(c) <= 32 or ord(c) == 127 for c in access_token)
    ):
        raise ValueError("access_token must be a nonempty ASCII token")
    if not callable(dispatch):
        raise ValueError("dispatch must be callable")
    return _LabServer(port, access_token, dispatch)
