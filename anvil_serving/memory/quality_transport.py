"""Scoped client transport for the owner-approved bank check."""
from contextlib import suppress
import http.client
import ipaddress
import json
import math
from pathlib import Path
import re
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

from ..memory_access import BANK
from ..observability.dashboard.contracts import strict_json


_ALIAS = "memory.user"
_REQUEST_PATH = "/v1/memory"
_MAX_RESPONSE = 2 * 1024 * 1024
_TOKEN_LIMITS = {"recall": 8192, "reflect": 4096}
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


class QualityTransportError(ValueError):
    """The approved query could not be sent or verified."""


def _router_origin(origin):
    if type(origin) is not str or not 1 <= len(origin) <= 256 or re.search(r"[^!-~]|[%?#\\]", origin):
        raise ValueError
    parsed = urlsplit(origin)
    host, port = parsed.hostname, parsed.port
    if (not host or parsed.scheme not in {"http", "https"} or parsed.username is not None
            or parsed.path not in {"", "/"} or (port is not None and port < 1)
            or (parsed.scheme == "http" and host != "127.0.0.1")):
        raise ValueError
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not all(_HOST_LABEL.fullmatch(label) for label in host.split(".")):
            raise ValueError from None
        authority = host
    else:
        authority = f"[{address}]" if address.version == 6 else str(address)
    if parsed.netloc.lower() != authority + (f":{port}" if port is not None else ""):
        raise ValueError
    return parsed.scheme, host, port


def _tls_context():
    defaults = ssl.get_default_verify_paths()
    # Use Python's compiled trust locations without honoring certificate env overrides.
    bundle = defaults.openssl_cafile
    directory = defaults.openssl_capath
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=bundle if bundle and Path(bundle).is_file() else None,
                                  capath=directory if directory and Path(directory).is_dir() else None)
    return context


def _result(response, operation):
    if response.status in {401, 403}:
        return PermissionError("Approved memory query was denied.")
    if response.status == 504:
        return TimeoutError("Approved memory query timed out.")
    content_types = response.headers.get_all("Content-Type") or []
    if (response.status != 200 or len(content_types) != 1
            or content_types[0].partition(";")[0].strip().lower() != "application/json"):
        raise ValueError
    raw = response.read(_MAX_RESPONSE + 1)
    if len(raw) > _MAX_RESPONSE:
        raise ValueError
    value = strict_json(raw)
    if (type(value) is not dict or set(value) != {"alias", "backend", "operation", "result"}
            or (value["alias"], value["backend"], value["operation"]) != (_ALIAS, "hindsight", operation)
            or type(value["result"]) is not dict):
        raise ValueError
    result = value["result"]
    if operation == "recall":
        facts, truncated, omitted = (result.get(field) for field in ("results", "truncated", "omitted_results"))
        if (type(facts) is not list or type(truncated) is not bool or type(omitted) is not int
                or omitted < 0 or truncated != (omitted > 0)
                or any(type(fact) is not dict or type(fact.get("id")) is not str
                       or not fact["id"] or type(fact.get("text")) is not str for fact in facts)):
            raise ValueError
    elif type(result.get("text")) is not str or ("truncated" in result and type(result["truncated"]) is not bool):
        raise ValueError
    return result


def query_factory(origin, bank, token):
    """Return a bounded recall/reflect caller using the approved human device key."""
    try:
        scheme, host, port = _router_origin(origin)
        if type(bank) is not str or not BANK.fullmatch(bank) or type(token) is not str or not re.fullmatch(
                r"ask_[A-Za-z0-9_-]{43}", token):
            raise ValueError
        context = _tls_context() if scheme == "https" else None
    except (OSError, ValueError, TypeError):
        raise QualityTransportError("Approved memory query configuration is invalid.") from None
    in_flight = threading.BoundedSemaphore(1)

    def query(operation, question, max_tokens, remaining_seconds):
        if type(remaining_seconds) in {int, float} and remaining_seconds <= 0:
            raise TimeoutError("Approved memory query timed out.")
        if (type(operation) is not str or operation not in _TOKEN_LIMITS
                or type(question) is not str or not 1 <= len(question) <= 4096 or not question.strip()
                or type(max_tokens) is not int or not 1 <= max_tokens <= _TOKEN_LIMITS[operation]
                or type(remaining_seconds) not in {int, float} or not 0 < remaining_seconds <= 300
                or not math.isfinite(remaining_seconds)):
            raise QualityTransportError("Approved memory query is invalid.")
        deadline = time.monotonic() + remaining_seconds
        body = json.dumps({"alias": _ALIAS, "bank": bank, "require_governed": True, "operation": operation,
                           "arguments": {"query": question, "max_tokens": max_tokens, "budget": "low"}}).encode()
        # A prior completed response may still be closing its connection.
        # Wait only within this request's own budget; a stalled prior worker
        # cannot authorize a new request or extend the absolute deadline.
        if not in_flight.acquire(timeout=max(0, deadline - time.monotonic())):
            raise TimeoutError("Approved memory query timed out.")
        if time.monotonic() >= deadline:
            in_flight.release()
            raise TimeoutError("Approved memory query timed out.")
        outcome = []
        connected = []
        abandoned = threading.Event()
        completed = threading.Event()

        def remaining():
            seconds = deadline - time.monotonic()
            if abandoned.is_set() or seconds <= 0:
                raise TimeoutError
            return seconds

        def exchange():
            connection = None
            try:
                connection = (http.client.HTTPSConnection(host, port, timeout=remaining(), context=context)
                              if context is not None else http.client.HTTPConnection(host, port, timeout=remaining()))
                connection.connect()
                connected.append(connection.sock)
                connection.sock.settimeout(remaining())
                connection.request("POST", _REQUEST_PATH, body=body, headers={
                    "Authorization": "Bearer " + token, "Content-Type": "application/json",
                    "Accept": "application/json", "Connection": "close",
                })
                with connection.getresponse() as response:
                    result = _result(response, operation)
                    # Publish a complete validated response before cleanup. A
                    # late result still permits disclosure-only scoring.
                    outcome.append(result)
                    completed.set()
            except TimeoutError:
                if not completed.is_set():
                    outcome.append(TimeoutError("Approved memory query timed out."))
                    completed.set()
            except Exception:
                if not completed.is_set():
                    outcome.append(QualityTransportError("Approved memory result is unavailable."))
                    completed.set()
            finally:
                try:
                    if connection is not None:
                        with suppress(OSError):
                            connection.close()
                finally:
                    in_flight.release()

        # DNS may block below the socket timeout. Keep it off the calling thread
        # and disallow a second worker while an abandoned exchange unwinds.
        worker = threading.Thread(target=exchange, daemon=True)
        try:
            worker.start()
        except RuntimeError:
            in_flight.release()
            raise QualityTransportError("Approved memory query could not start.") from None
        try:
            # Do not wait for socket cleanup once a full result is available;
            # do not wait for an unfinished response after the deadline.
            if not completed.wait(max(0, deadline - time.monotonic())) and not completed.is_set():
                raise TimeoutError("Approved memory query timed out.")
        finally:
            if not completed.is_set() and worker.is_alive():
                abandoned.set()
                if connected:
                    with suppress(OSError):
                        connected[0].shutdown(socket.SHUT_RDWR)
        if not outcome:
            raise QualityTransportError("Approved memory result is unavailable.")
        result = outcome[0]
        if isinstance(result, Exception):
            raise result from None
        return result

    return query
