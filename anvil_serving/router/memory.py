"""Explicit, principal-bound supplemental-memory routing.

The router owns alias-to-bank binding.  Callers can request only retain,
recall, and reflect through a small request vocabulary; bank administration and
caller-selected upstream settings never cross this boundary.
"""

from __future__ import annotations

from .admission import owned_dispatch

from contextlib import contextmanager, nullcontext
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import threading
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import quote, urlsplit

from .backends.relay import (
    RelayBackendError, RelayTimeoutError, Transport, _close_controlled_response, _controlled_stream_open,
    _interrupt_response,
)
from .config import MemoryRoute, normalize_model_alias
from .internal import BackendClientError
from .request_control import RequestControl, RequestControlError
from .keys import Principal
from .. import memory_access
from . import memory_browser
from . import memory_governance
from ..memory.policy import decide


_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_RECALL_BYTES = 32 * 1024
_MAX_CONCURRENCY = 4
_BOT_WRITER_PREFIX = "writer:bot:"
_TAG_RE = re.compile(r"^[A-Za-z0-9._:/=-]+$")
_PATHS = {
    "retain": "/memories",
    "recall": "/memories/recall",
    "reflect": "/reflect",
}


def _canonical_json(value: Any) -> bytes:
    """Serialize a private deferred-write binding without accepting NaN values."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
                      sort_keys=True).encode("utf-8")


def _binding_digest(route: MemoryRoute) -> str:
    """Bind a deferred request to the configured route without persisting its token."""
    return hashlib.sha256(_canonical_json({
        "alias": route.alias,
        "access_file": route.access_file,
        "auth_env": route.auth_env,
        "backend": route.backend,
        "base_url": route.base_url,
        "bank": route.bank,
        "principal": route.principal,
        "timeout": route.timeout,
    })).hexdigest()


def _verified_requirement_digest(principal: str | Principal) -> str | None:
    """Fingerprint a verified device requirement without persisting its details."""
    if not isinstance(principal, Principal) or principal.verified_tailscale is None:
        return None
    if not is_dataclass(principal.verified_tailscale):
        raise ValueError("invalid verified device requirement")
    return hashlib.sha256(_canonical_json(asdict(principal.verified_tailscale))).hexdigest()


def _memory_transport(url, *, data, headers, timeout, max_bytes, method=None):
    """Reuse relay's cancellable connection and bound the entire body read."""
    control = RequestControl(total_timeout_s=timeout, startup_timeout_s=timeout)
    control.start_upstream()
    try:
        response = _controlled_stream_open(url, data=data, headers=headers, timeout=timeout, control=control,
                                           method=method or ("GET" if data is None else "POST"))
    except RelayBackendError as error:
        # Relay intentionally treats a model-server 404 as generic unavailability.
        # Hindsight's record endpoints give 404 a narrower, caller-safe meaning;
        # preserve it only inside this Memory transport.  The message is emitted
        # by our controlled opener and never contains provider response content.
        if error.args == ("model upstream returned HTTP 404",):
            raise BackendClientError(404, "not_found", "memory upstream did not find the record") from None
        raise
    def close():
        _interrupt_response(response)
    control.set_upstream_close(close)
    timer = threading.Timer(control.remaining_seconds(), control.cancel)
    timer.daemon = True
    timer.start()
    try:
        control.check()
        raw = response.read(max_bytes + 1)
        control.check()
        if len(raw) > max_bytes:
            raise ValueError("memory response exceeds limit")
        return raw
    except Exception:
        control.check()
        raise
    finally:
        timer.cancel()
        control.clear_upstream_close(close)
        _close_controlled_response(response)


class MemoryError(Exception):
    """A safe, caller-facing memory capability error."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class DeferredUnavailable(Exception):
    """Temporary local failure proven to precede any retain transport."""


class DeferredRejected(MemoryError):
    """A queued retain was conclusively denied before it reached Hindsight."""

    def __init__(self):
        super().__init__(409, "deferred_rejected", "deferred memory write no longer has authority")


@contextmanager
def _policy_errors(denied_message):
    """Redact policy failures while preserving denial and contention status."""
    try:
        yield
    except memory_governance.OwnerCheckBusy:
        raise MemoryError(503, "account_check_busy", "Connect account check busy") from None
    except PermissionError:
        raise MemoryError(403, "memory_forbidden", denied_message) from None
    except Exception:
        raise MemoryError(503, "memory_unavailable", "memory access policy is unavailable") from None


class MemoryRouter:
    """Dispatch bounded memory operations to their configured bank.

    Tokens are resolved once at construction and are only used in the outbound
    Authorization header.  There is deliberately no fallback between routes or
    memory backends.
    """

    def __init__(
        self,
        routes: Sequence[MemoryRoute],
        *,
        env: Optional[Mapping[str, str]] = None,
        transport: Optional[Transport] = None,
        policy_reader=None,
        clock=None,
    ) -> None:
        environ: Mapping[str, str] = os.environ if env is None else env
        self._transport: Transport = transport or _memory_transport
        self._policy_reader = policy_reader
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._routes: dict[tuple[str, str], tuple[MemoryRoute, Optional[str]]] = {}
        self._aliases: set[str] = set()
        for route in routes:
            alias = normalize_model_alias(route.alias)
            self._aliases.add(alias)
            token = environ.get(route.auth_env)
            if not isinstance(token, str) or not 1 <= len(token) <= 8192 or any(ord(c) < 33 or ord(c) > 126 for c in token):
                token = None
            self._routes[(alias, route.principal)] = (route, token)
        self._limit = threading.BoundedSemaphore(_MAX_CONCURRENCY)
        self._tracking = threading.local()
        self._deferred_retain = threading.local()
        # The serving owner installs this optional context-manager factory.  It
        # either admits one retain through a maintenance barrier or persists it
        # and yields an opaque receipt.  It is deliberately not configured from
        # caller input.
        self.retain_guard = None

    @contextmanager
    def track(self, invocation):
        """Bind one trusted handler invocation across REST/MCP dispatch only."""
        from .internal import UsageInvocation
        if type(invocation) is not UsageInvocation:
            raise ValueError("invalid accounting invocation")
        prior = getattr(self._tracking, "invocation", None)
        self._tracking.invocation = invocation
        try:
            yield
        finally:
            self._tracking.invocation = prior

    @contextmanager
    def request_path(self, path: str):
        """Bind the authenticated front-door path to a deferred retain."""
        if path not in {"/v1/memory", "/v1/memory/mcp"}:
            raise ValueError("invalid memory request path")
        prior = getattr(self._tracking, "path", "/v1/memory")
        self._tracking.path = path
        try:
            yield
        finally:
            self._tracking.path = prior

    def _retain_intent(self, *, kind, principal, route, bank, payload, arguments, grant_id=None,
                       requested_bank=None, require_governed=None) -> dict:
        """Create the complete, token-free binding persisted by a retain guard."""
        if kind not in {"direct", "grant"} or not isinstance(bank, str) or not memory_access.BANK.fullmatch(bank):
            raise ValueError("invalid deferred retain binding")
        if not isinstance(arguments, Mapping) or not isinstance(payload, Mapping):
            raise ValueError("invalid deferred retain payload")
        path = getattr(self._tracking, "path", "/v1/memory")
        if path not in {"/v1/memory", "/v1/memory/mcp"}:
            raise ValueError("invalid deferred retain path")
        key_id = principal.key_id if isinstance(principal, Principal) else principal
        if not isinstance(key_id, str) or not key_id:
            raise ValueError("invalid deferred retain principal")
        owner = list(principal.owner) if isinstance(principal, Principal) and principal.owner is not None else None
        if owner is not None and (len(owner) != 3 or any(not isinstance(item, str) for item in owner)):
            raise ValueError("invalid deferred retain owner")
        intent = {
            "version": 1,
            "kind": kind,
            "principal_key_id": key_id,
            "principal_category": principal.category if isinstance(principal, Principal) else "legacy",
            "principal_owner": owner,
            "verified_device_id": principal.verified_device_id if isinstance(principal, Principal) else None,
            "verified_tailscale_sha256": _verified_requirement_digest(principal),
            "path": path,
            "alias": route.alias,
            "route_binding_sha256": _binding_digest(route),
            "bank": bank,
            "operation": "retain",
            "arguments": dict(arguments),
            "payload_sha256": hashlib.sha256(_canonical_json(payload)).hexdigest(),
        }
        if requested_bank is not None:
            intent["requested_bank"] = requested_bank
        if require_governed is not None:
            intent["require_governed"] = require_governed
        if grant_id is not None:
            intent["grant_id"] = grant_id
        # Confirm it is JSON before a private durable outbox sees it.
        _canonical_json(intent)
        return intent

    @staticmethod
    def _intent_digest(intent: Mapping[str, Any]) -> str:
        return hashlib.sha256(_canonical_json(intent)).hexdigest()

    @contextmanager
    def _guard_retain(self, intent: Mapping[str, Any]):
        """Hold one native retain in flight or return its deferred receipt."""
        expected = getattr(self._deferred_retain, "expected_intent_digest", None)
        if expected is not None:
            if expected != self._intent_digest(intent):
                raise DeferredRejected()
            yield None
            return
        factory = self.retain_guard
        if factory is None:
            yield None
            return
        with factory(dict(intent)) as receipt_id:
            if receipt_id is not None and (not isinstance(receipt_id, str) or not 1 <= len(receipt_id) <= 256):
                raise ValueError("invalid deferred retain receipt")
            yield receipt_id

    def _native_response(self, raw, retain_intent):
        result = json.loads(raw.decode("utf-8"))
        if not isinstance(result, dict):
            raise ValueError("response is not an object")
        if retain_intent is not None and (self.retain_guard is not None
                                          or getattr(self._deferred_retain, "transport_started", False)):
            if (result.get("success") is not True or result.get("bank_id") != retain_intent["bank"]
                    or result.get("async") is not False or type(result.get("items_count")) is not int
                    or result["items_count"] != 1):
                raise ValueError("incomplete synchronous retain acknowledgement")
        return result

    def redeliver_deferred(self, intent: Mapping[str, Any], principal: str | Principal) -> dict:
        """Redeliver one exact queued retain after fresh authority validation.

        The owner supplies a freshly resolved principal.  A malformed, stale,
        revoked, moved, or substituted binding is rejected before transport.
        """
        if not isinstance(intent, Mapping):
            raise MemoryError(422, "invalid_request", "invalid deferred memory write")
        try:
            stable = json.loads(_canonical_json(intent).decode("utf-8"))
            required = {"version", "kind", "principal_key_id", "principal_category", "principal_owner",
                        "verified_device_id", "verified_tailscale_sha256", "path",
                        "alias", "route_binding_sha256", "bank", "operation", "arguments", "payload_sha256"}
            if set(stable) - (required | {"grant_id", "requested_bank", "require_governed"}) or not required <= set(stable):
                raise ValueError
            if (stable["version"] != 1 or stable["kind"] not in {"direct", "grant"}
                    or stable["operation"] != "retain" or not isinstance(stable["principal_key_id"], str)
                    or not isinstance(stable["principal_category"], str) or not isinstance(stable["alias"], str)
                    or not isinstance(stable["route_binding_sha256"], str) or len(stable["route_binding_sha256"]) != 64
                    or not isinstance(stable["bank"], str) or not memory_access.BANK.fullmatch(stable["bank"])
                    or stable["path"] not in {"/v1/memory", "/v1/memory/mcp"}
                    or not isinstance(stable["arguments"], dict) or not isinstance(stable["payload_sha256"], str)):
                raise ValueError
            if stable["kind"] == "grant":
                if set(stable) - (required | {"grant_id"}) or not isinstance(stable.get("grant_id"), str):
                    raise ValueError
            elif ("grant_id" in stable or ("requested_bank" in stable and not isinstance(stable["requested_bank"], str))
                  or ("require_governed" in stable and stable["require_governed"] is not True)):
                raise ValueError
            key_id = principal.key_id if isinstance(principal, Principal) else principal
            category = principal.category if isinstance(principal, Principal) else "legacy"
            owner = list(principal.owner) if isinstance(principal, Principal) and principal.owner is not None else None
            if (key_id != stable["principal_key_id"] or category != stable["principal_category"]
                    or owner != stable["principal_owner"]
                    or (principal.verified_device_id if isinstance(principal, Principal) else None) != stable["verified_device_id"]
                    or _verified_requirement_digest(principal) != stable["verified_tailscale_sha256"]):
                raise ValueError
        except (TypeError, ValueError, UnicodeError, json.JSONDecodeError):
            raise DeferredRejected() from None
        if stable["kind"] == "grant":
            request = {"grant_id": stable["grant_id"], "operation": "retain", "arguments": stable["arguments"]}
        else:
            request = {"alias": stable["alias"], "operation": "retain", "arguments": stable["arguments"]}
            if "requested_bank" in stable:
                request["bank"] = stable["requested_bank"]
            if "require_governed" in stable:
                request["require_governed"] = stable["require_governed"]
        prior_digest = getattr(self._deferred_retain, "expected_intent_digest", None)
        prior_started = getattr(self._deferred_retain, "transport_started", None)
        self._deferred_retain.expected_intent_digest = self._intent_digest(stable)
        self._deferred_retain.transport_started = False
        try:
            with self.request_path(stable["path"]):
                result = self.dispatch(request, principal=principal)
            response = result.get("result")
            if stable["kind"] == "grant":
                acknowledged = response == {"accepted": True}
            else:
                acknowledged = (isinstance(response, Mapping) and response.get("success") is True
                                and response.get("bank_id") == stable["bank"])
            if not acknowledged:
                raise MemoryError(503, "memory_unavailable", "deferred memory write acknowledgement is unavailable")
            return result
        except DeferredRejected:
            raise
        except Exception as error:
            if self._deferred_retain.transport_started:
                raise
            if isinstance(error, MemoryError) and error.status in {401, 403, 404, 422}:
                raise DeferredRejected() from error
            raise DeferredUnavailable() from error
        finally:
            self._deferred_retain.expected_intent_digest = prior_digest
            self._deferred_retain.transport_started = prior_started

    @owned_dispatch("memory")
    def dispatch(self, body: Mapping[str, Any], *, principal: str | Principal) -> dict:
        """Validate and dispatch one memory request for ``principal``."""
        key_id = principal.key_id if isinstance(principal, Principal) else principal
        if not isinstance(key_id, str) or not key_id.strip():
            raise MemoryError(401, "authentication_required", "memory authentication is required")
        if isinstance(body, Mapping) and "grant_id" in body:
            return self._dispatch_granted(body, principal)
        if (not isinstance(body, Mapping) or not {"alias", "operation", "arguments"} <= set(body)
                or set(body) - {"alias", "operation", "arguments", "bank", "require_governed"}):
            raise MemoryError(422, "invalid_request", "memory request must contain alias, operation, and arguments")
        alias_value = body["alias"]
        if not isinstance(alias_value, str) or not alias_value.strip():
            raise MemoryError(422, "invalid_request", "memory alias must be a non-empty string")
        alias = normalize_model_alias(alias_value)
        route_binding = self._routes.get((alias, key_id))
        if route_binding is None and isinstance(principal, Principal) and principal.category == "human":
            route_binding = self._routes.get((alias, "connect"))
        if route_binding is None:
            if alias in self._aliases:
                raise MemoryError(403, "memory_forbidden", "memory alias is not available to this principal")
            raise MemoryError(404, "memory_not_found", "unknown memory alias")
        if isinstance(principal, Principal) and not principal.allows_model(alias):
            raise MemoryError(403, "key_access_denied", "API key does not grant this model")
        route, token = route_binding
        if "bank" in body and (type(body["bank"]) is not str or not memory_access.BANK.fullmatch(body["bank"])):
            raise MemoryError(422, "invalid_request", "invalid memory bank")
        operation = body["operation"]
        if not isinstance(operation, str) or operation not in {*_PATHS, "banks", *memory_browser.OPERATIONS}:
            raise MemoryError(422, "invalid_request", "unsupported memory operation")
        if "require_governed" in body:
            if (body["require_governed"] is not True or alias_value != "memory.user"
                    or operation not in {"recall", "reflect"} or "bank" not in body):
                raise MemoryError(422, "invalid_request", "governed checks require a personal bank and a read operation")
            if (not isinstance(principal, Principal) or principal.category != "human"
                    or not principal.allows_path("POST", "/v1/memory")
                    or route.principal != "connect" or not route.access_file or route.backend != "hindsight"):
                raise MemoryError(403, "memory_forbidden", "governed personal memory is not available to this caller")
            if self._policy_reader is None:
                raise MemoryError(503, "memory_unavailable", "governed memory policy is unavailable")
        arguments = body["arguments"]
        native_path = native_method = None
        native_inventory = False
        if operation == "banks":
            if (not isinstance(arguments, Mapping) or set(arguments) - {"limit", "offset", "expected_principal", "native"}
                    or "bank" in body or not route.access_file):
                raise MemoryError(422, "invalid_request", "bank discovery requires a user memory route")
            if "native" in arguments and type(arguments["native"]) is not bool:
                raise MemoryError(422, "invalid_request", "invalid native inventory selector")
            native_inventory = arguments.get("native", False)
            if "expected_principal" in arguments:
                expected = arguments["expected_principal"]
                if type(expected) is not str or not memory_access.HUMAN.fullmatch(expected):
                    raise MemoryError(422, "invalid_request", "invalid expected memory principal")
                if not isinstance(principal, Principal) or principal.owner is None or principal.owner[0] != expected:
                    raise MemoryError(403, "memory_forbidden", "memory key does not belong to the expected user")
            page_limit, offset = arguments.get("limit", 100), arguments.get("offset", 0)
            if type(page_limit) is not int or not 1 <= page_limit <= 100 or type(offset) is not int or not 0 <= offset <= 1000000:
                raise MemoryError(422, "invalid_request", "invalid bank pagination")
            payload = None
        elif operation in memory_browser.OPERATIONS:
            if not route.access_file:
                raise MemoryError(403, "memory_forbidden", "native memory requires explicit bank grants")
            try:
                native_path, native_method, payload = memory_browser.request(operation, arguments)
            except (ValueError, TypeError, KeyError):
                raise MemoryError(422, "invalid_request", "invalid native memory arguments") from None
        else:
            payload = _payload(operation, arguments)
        bank = route.bank
        grant = None
        governed = self._policy_reader is not None and (bool(route.access_file) or
                    (isinstance(principal, Principal) and principal.category == "bot" and alias != "memory.imported"))
        bot_imported = (self._policy_reader is not None and alias == "memory.imported"
                        and isinstance(principal, Principal) and principal.category == "bot")
        if bot_imported:
            with _policy_errors("memory identity is unavailable"):
                self._check_bot_identity(principal)
        if route.access_file:
            with _policy_errors("memory bank is not available to this user"):
                if not isinstance(principal, Principal) or principal.owner is None:
                    raise PermissionError()
                if governed:
                    grant = self._owned_inventory(principal)
                    bank = body.get("bank", grant["default_bank"])
                    if bank != grant["default_bank"]:
                        raise PermissionError()
                    if operation != "banks":
                        self._owned_check(principal, bank, operation)
                else:
                    bank, grant = memory_access.resolve(route.access_file, principal.owner[0],
                        operation, body.get("bank"))
        elif "bank" in body:
            raise MemoryError(422, "invalid_request", "fixed memory routes do not accept bank selection")
        elif governed:
            with _policy_errors("memory bank is unavailable"):
                self._owned_check(principal, bank, operation)
        if route.backend == "hermes":
            raise MemoryError(501, "unsupported_backend", "selected memory backend is not available")
        if route.backend != "hindsight" or token is None:
            raise MemoryError(503, "memory_unavailable", "selected memory route is unavailable")
        if not self._limit.acquire(blocking=False):
            raise MemoryError(503, "memory_busy", "selected memory route is busy")
        try:
            # Re-read the protected grants at the dispatch boundary, including MCP.
            bot_home = None
            if bot_imported:
                bot_home = self._check_bot_identity(principal)
            if governed:
                if operation == "banks":
                    grant = self._owned_inventory(principal)
                    if grant["default_bank"] != bank:
                        raise PermissionError()
                else:
                    bot_home = self._owned_check(principal, bank, operation)
            elif route.access_file:
                try:
                    bank, grant = memory_access.resolve(route.access_file, principal.owner[0],
                        operation, body.get("bank"))
                except PermissionError:
                    raise MemoryError(403, "memory_forbidden", "memory bank is not available to this user") from None
            if operation == "retain":
                _stamp_bot_writer(payload, bot_home)
            if native_inventory:
                names = sorted(name for name, ops in grant["banks"].items() if {"list", "detail"} <= set(ops))
                return {"alias": route.alias, "backend": "hindsight", "operation": "banks", "result": {
                    "schema": "anvil-native-memory/v1", "principal": principal.owner[0],
                    "default_bank": bank if bank in names else (names[0] if names else None),
                    "total": len(names), "limit": page_limit, "offset": offset,
                    "banks": [{"bank_id": name, "operations": grant["banks"][name]} for name in names[offset:offset + page_limit]]}}
            if operation == "banks" and not grant["admin"]:
                return {"alias": route.alias, "backend": "hindsight", "operation": operation,
                        "result": {"default_bank": bank, "total": len(grant["banks"]), "banks": [
                            {"bank_id": name, "operations": grant["banks"][name]}
                            for name in sorted(grant["banks"])[offset:offset + page_limit]]}}
            invocation = getattr(self._tracking, "invocation", None)
            if invocation is not None:
                from .usage_store import RouteAssociation
                invocation.route = RouteAssociation(route_id=route.alias)
                if operation != "retain":
                    invocation.dispatch()
            if operation in {"invalidate", "restore"}:
                # Independently granted detail is required for safe preflight and reconciliation.
                if governed:
                    self._owned_check(principal, bank, "detail")
                else:
                    memory_access.resolve(route.access_file, principal.owner[0], "detail", bank)
                before = self._transport(route.base_url.rstrip("/") + "/v1/default/banks/" + quote(bank, safe="") + native_path,
                    data=None, headers={"Authorization": f"Bearer {token}"}, timeout=route.timeout, max_bytes=_MAX_RESPONSE_BYTES)
                current = memory_browser.project_record(json.loads(before), expected_id=arguments["id"])
                # Recheck permission after preflight; no stale authority can authorize PATCH.
                if governed:
                    self._owned_check(principal, bank, operation)
                    self._owned_check(principal, bank, "detail")
                else:
                    memory_access.resolve(route.access_file, principal.owner[0], operation, bank)
                    memory_access.resolve(route.access_file, principal.owner[0], "detail", bank)
                if current["type"] == "observation":
                    raise MemoryError(422, "memory_rejected", "derived observations must be curated through their source facts")
            retain_intent = None
            if operation == "retain":
                retain_intent = self._retain_intent(kind="direct", principal=principal, route=route, bank=bank,
                    payload=payload, arguments=arguments,
                    requested_bank=body.get("bank") if "bank" in body else None,
                    require_governed=body.get("require_governed") if "require_governed" in body else None)
            with self._guard_retain(retain_intent) if retain_intent is not None else nullcontext(None) as receipt_id:
                if receipt_id is not None:
                    return {"alias": route.alias, "backend": "hindsight", "operation": "retain",
                            "ok": False, "queued": True, "receipt_id": receipt_id}
                if retain_intent is not None:
                    if invocation is not None:
                        invocation.dispatch()
                    if getattr(self._deferred_retain, "expected_intent_digest", None) is not None:
                        self._deferred_retain.transport_started = True
                raw = self._transport(
                    route.base_url.rstrip("/") + "/v1/default/banks" + (
                        "?limit=" + str(page_limit) + "&offset=" + str(offset) if operation == "banks"
                        else "/" + quote(bank, safe="") + (native_path or _PATHS[operation])),
                    data=None if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
                    timeout=route.timeout,
                    max_bytes=_MAX_RESPONSE_BYTES,
                    **({"method": native_method} if native_method else {}),
                )
                result = self._native_response(raw, retain_intent)
            if bot_imported:
                self._check_bot_identity(principal)
            if governed and operation != "banks":
                self._owned_check(principal, bank, operation)
                if operation in {"invalidate", "restore"}:
                    self._owned_check(principal, bank, "detail")
            if operation == "list":
                result = memory_browser.project_list(result, arguments)
            elif operation in {"detail", "invalidate", "restore"}:
                result = memory_browser.project_record(result, expected_id=arguments["id"])
            elif operation == "recall":
                result = _recall_result(result)
            elif operation == "banks":
                if not isinstance(result.get("banks"), list):
                    raise ValueError("invalid bank inventory")
                result["default_bank"] = bank
        except MemoryError:
            raise
        except (RequestControlError, RelayTimeoutError, TimeoutError):
            raise MemoryError(504, "memory_timeout", "selected memory route timed out") from None
        except memory_governance.OwnerCheckBusy:
            raise MemoryError(503, "account_check_busy", "Connect account check busy") from None
        except PermissionError:
            raise MemoryError(403, "memory_forbidden", "memory bank is not available to this user") from None
        except BackendClientError as exc:
            with _policy_errors("memory bank is not available to this user"):
                if bot_imported:
                    self._check_bot_identity(principal)
                if governed:
                    if operation == "banks":
                        if self._owned_inventory(principal)["default_bank"] != bank:
                            raise PermissionError()
                    else:
                        self._owned_check(principal, bank, operation)
                        if operation in {"invalidate", "restore"}:
                            self._owned_check(principal, bank, "detail")
            if native_path and exc.status == 404:
                raise MemoryError(404, "memory_not_found", "memory record is not available in this bank") from None
            if exc.status in {400, 413, 422}:
                raise MemoryError(exc.status, "memory_rejected", "selected memory route rejected the request") from None
            raise MemoryError(503, "memory_unavailable", "selected memory route is unavailable") from None
        except Exception:
            raise MemoryError(503, "memory_unavailable", "selected memory route is unavailable") from None
        finally:
            self._limit.release()
        return {"alias": route.alias, "backend": "hindsight", "operation": operation, "result": result}

    def connect_aliases(self) -> tuple[str, ...]:
        """Catalog only routes whose bank grants come from a Connect account."""
        return tuple(sorted({alias for (alias, _), (route, _) in self._routes.items() if route.access_file}))

    @property
    def governed(self) -> bool:
        return self._policy_reader is not None

    def configured_aliases(self, principal: str | Principal, *, include_connect: bool = False) -> tuple[str, ...]:
        """Return this principal's declarations independently of current grant readiness."""
        key_id = principal.key_id if isinstance(principal, Principal) else principal
        if not isinstance(key_id, str) or not key_id.strip():
            return ()
        keys = {key_id}
        if include_connect and isinstance(principal, Principal) and principal.category == "human":
            keys.add("connect")
        return tuple(sorted({alias for alias, key in self._routes if key in keys}))

    @staticmethod
    def _authority(route):
        parsed = urlsplit(route.base_url)
        if (parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment):
            raise ValueError("invalid memory authority")
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        return (parsed.scheme.lower(), parsed.hostname.lower(), port, parsed.path.rstrip("/"), route.auth_env)

    def _verify_authority(self):
        governed = [(route, token) for (alias, _key), (route, token) in self._routes.items()
                    if route.backend == "hindsight" and alias != "memory.imported"]
        if not governed:
            raise PermissionError("governed memory authority is unavailable")
        if len({self._authority(route) for route, _ in governed}) != 1:
            raise PermissionError("governed memory authorities differ")

    def _governed_transport(self, principal):
        if not isinstance(principal, Principal) or not any(principal.allows_path("POST", path) for path in ("/v1/memory", "/v1/memory/mcp")):
            raise PermissionError("memory endpoint not granted")
        self._verify_authority()
        bindings = [(route, token) for (alias, key), (route, token) in self._routes.items()
                    if (key == principal.key_id or (key == "connect" and principal.category == "human"))
                    and principal.allows_model(alias) and route.backend == "hindsight" and alias != "memory.imported"]
        if len(bindings) != 1 or bindings[0][1] is None:
            raise PermissionError("memory transport is ambiguous or unavailable")
        return bindings[0]

    def _owned_check(self, principal, bank, operation):
        self._verify_authority()
        snapshot = self._policy_reader.snapshot()
        actor, bot_home = memory_governance.actor_with_bot_home(snapshot, principal)
        if not decide(snapshot, actor, bank, operation, now=self._clock())["allowed"]:
            raise PermissionError("memory bank unavailable")
        return bot_home

    def _check_bot_identity(self, principal):
        _, bot_home = memory_governance.actor_with_bot_home(self._policy_reader.snapshot(), principal)
        return bot_home

    def _owned_inventory(self, principal):
        self._verify_authority()
        snapshot = self._policy_reader.snapshot()
        return memory_access.personal_view(snapshot, memory_governance.actor(snapshot, principal), self._clock())

    def _grant(self, principal, grant_id, operation):
        if self._policy_reader is None:
            raise PermissionError("memory policy unavailable")
        snapshot = self._policy_reader.snapshot()
        actor, bot_home = memory_governance.actor_with_bot_home(snapshot, principal)
        grants = [grant for grant in snapshot.grants if grant.grant_id == grant_id]
        if len(grants) != 1 or not memory_access.BANK.fullmatch(grants[0].bank_id):
            raise PermissionError("memory grant unavailable")
        grant = grants[0]
        bank = next((item for item in snapshot.banks if item.bank_id == grant.bank_id), None)
        if bank is None or (bank.owner_subject, bank.owner_kind) == (actor.subject, actor.kind):
            raise PermissionError("borrowed grant required")
        decision = decide(snapshot, actor, grant.bank_id, operation, now=self._clock(), grant_id=grant_id)
        if not decision["allowed"]:
            raise PermissionError("memory grant unavailable")
        return grant.bank_id, bot_home

    def granted_operations(self, principal, *, raise_busy=False) -> dict:
        """Advertise only current opaque grants usable by this authenticated key."""
        try:
            self._governed_transport(principal)
            snapshot = self._policy_reader.snapshot()
            actor = memory_governance.actor(snapshot, principal)
            now = self._clock()
            result = {}
            for grant in snapshot.grants:
                if not memory_access.BANK.fullmatch(grant.bank_id):
                    continue
                bank = next((item for item in snapshot.banks if item.bank_id == grant.bank_id), None)
                if bank is not None and (bank.owner_subject, bank.owner_kind) == (actor.subject, actor.kind):
                    continue
                for operation in sorted(grant.operations & _PATHS.keys()):
                    if decide(snapshot, actor, grant.bank_id, operation, now=now, grant_id=grant.grant_id)["allowed"]:
                        result.setdefault(operation, []).append(grant.grant_id)
            return {operation: sorted(ids) for operation, ids in result.items()}
        except memory_governance.OwnerCheckBusy:
            if raise_busy:
                raise
            return {}
        except Exception:
            return {}

    def discovery(self, principal):
        """Build a governed catalog from one witnessed policy and identity check."""
        if self._policy_reader is None:
            return self.aliases(principal), {}
        if not isinstance(principal, Principal):
            return self.aliases(principal), {}
        key_id = principal.key_id
        aliases = {alias for alias, key in self._routes if key == key_id and principal.allows_model(alias)}
        if principal.category not in {'human', 'bot'}:
            return tuple(sorted(aliases)), {}
        if principal.category == 'human':
            aliases = {alias for alias in aliases if not self._routes[(alias, key_id)][0].access_file}
            if not any(alias != 'memory.imported' and principal.allows_model(alias)
                       and (key == key_id or key == 'connect')
                       for (alias, key), _ in self._routes.items()):
                return tuple(sorted(aliases)), {}
        try:
            snapshot = self._policy_reader.snapshot()
            actor = memory_governance.actor(snapshot, principal)
        except memory_governance.OwnerCheckBusy:
            raise
        except PermissionError:
            return (tuple(sorted(aliases)) if principal.category == 'human' else ()), {}
        except Exception:
            raise MemoryError(503, 'memory_unavailable', 'memory access policy is unavailable') from None
        if principal.category == 'human':
            try:
                self._verify_authority()
                memory_access.personal_view(snapshot, actor, self._clock())
                aliases.update(alias for (alias, _), (route, _) in self._routes.items()
                               if route.access_file and principal.allows_model(alias))
            except PermissionError:
                pass
            except Exception:
                raise MemoryError(503, 'memory_unavailable', 'memory access policy is unavailable') from None
        else:
            for alias in tuple(aliases):
                if alias == 'memory.imported':
                    continue
                try:
                    self._verify_authority()
                    route, _ = self._routes[(alias, key_id)]
                    if not any(decide(snapshot, actor, route.bank, op, now=self._clock())['allowed'] for op in _PATHS):
                        aliases.discard(alias)
                except Exception:
                    aliases.discard(alias)
        try:
            self._governed_transport(principal)
        except PermissionError:
            return tuple(sorted(aliases)), {}
        except Exception:
            raise MemoryError(503, 'memory_unavailable', 'memory access policy is unavailable') from None
        now = self._clock()
        result = {}
        for grant in snapshot.grants:
            bank = next((item for item in snapshot.banks if item.bank_id == grant.bank_id), None)
            if (bank is None or not memory_access.BANK.fullmatch(grant.bank_id)
                    or (bank.owner_subject, bank.owner_kind) == (actor.subject, actor.kind)):
                continue
            for operation in sorted(grant.operations & _PATHS.keys()):
                if decide(snapshot, actor, grant.bank_id, operation, now=now, grant_id=grant.grant_id)['allowed']:
                    result.setdefault(operation, []).append(grant.grant_id)
        return tuple(sorted(aliases)), {op: sorted(ids) for op, ids in result.items()}

    def _dispatch_granted(self, body, principal):
        if set(body) != {"grant_id", "operation", "arguments"}:
            raise MemoryError(422, "invalid_request", "grant requests cannot select an alias or bank")
        grant_id, operation = body["grant_id"], body["operation"]
        if type(grant_id) is not str or not 1 <= len(grant_id) <= 256 or not isinstance(operation, str) or operation not in _PATHS:
            raise MemoryError(422, "invalid_request", "invalid memory grant request")
        payload = _payload(operation, body["arguments"])
        with _policy_errors("memory grant is unavailable"):
            route, token = self._governed_transport(principal)
            bank, bot_home = self._grant(principal, grant_id, operation)
        if not self._limit.acquire(blocking=False):
            raise MemoryError(503, "memory_busy", "selected memory route is busy")
        try:
            if self._grant(principal, grant_id, operation) != (bank, bot_home):
                raise PermissionError()
            if operation == "retain":
                _stamp_bot_writer(payload, bot_home)
            invocation = getattr(self._tracking, "invocation", None)
            if invocation is not None:
                from .usage_store import RouteAssociation
                invocation.route = RouteAssociation(route_id=route.alias)
                if operation != "retain":
                    invocation.dispatch()
            retain_intent = None
            if operation == "retain":
                retain_intent = self._retain_intent(kind="grant", principal=principal, route=route, bank=bank,
                    payload=payload, arguments=body["arguments"], grant_id=grant_id)
            with self._guard_retain(retain_intent) if retain_intent is not None else nullcontext(None) as receipt_id:
                if receipt_id is not None:
                    return {"grant_id": grant_id, "operation": "retain", "ok": False,
                            "queued": True, "receipt_id": receipt_id}
                if retain_intent is not None:
                    if invocation is not None:
                        invocation.dispatch()
                    if getattr(self._deferred_retain, "expected_intent_digest", None) is not None:
                        self._deferred_retain.transport_started = True
                raw = self._transport(route.base_url.rstrip("/") + "/v1/default/banks/" + quote(bank, safe="") + _PATHS[operation],
                                      data=json.dumps(payload, separators=(",", ":")).encode(),
                                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
                                      timeout=route.timeout, max_bytes=_MAX_RESPONSE_BYTES)
                result = self._native_response(raw, retain_intent)
            if self._grant(principal, grant_id, operation) != (bank, bot_home):
                raise PermissionError()
            if operation == "recall":
                bounded = _recall_result(result)
                result = {"results": [{"text": fact["text"]} for fact in bounded["results"]],
                          "truncated": bounded["truncated"], "omitted_results": bounded["omitted_results"]}
            elif operation == "reflect":
                if not isinstance(result.get("text"), str):
                    raise ValueError("invalid reflection")
                raw_text = result["text"].encode("utf-8")
                result = {"text": raw_text[:_MAX_RECALL_BYTES].decode("utf-8", errors="ignore"),
                          "truncated": len(raw_text) > _MAX_RECALL_BYTES}
            else:
                if result.get("success") is not True or result.get("bank_id") != bank:
                    raise ValueError("retain acknowledgement unavailable")
                result = {"accepted": True}
            return {"grant_id": grant_id, "operation": operation, "result": result}
        except DeferredRejected:
            raise
        except memory_governance.OwnerCheckBusy:
            raise MemoryError(503, "account_check_busy", "Connect account check busy") from None
        except PermissionError:
            raise MemoryError(403, "memory_forbidden", "memory grant is unavailable") from None
        except (RequestControlError, RelayTimeoutError, TimeoutError):
            raise MemoryError(504, "memory_timeout", "selected memory route timed out") from None
        except BackendClientError as exc:
            with _policy_errors("memory grant is unavailable"):
                if self._grant(principal, grant_id, operation) != (bank, bot_home):
                    raise PermissionError()
            if exc.status in {400, 413, 422}:
                raise MemoryError(exc.status, "memory_rejected", "selected memory route rejected the request") from None
            raise MemoryError(503, "memory_unavailable", "selected memory route is unavailable") from None
        except Exception:
            raise MemoryError(503, "memory_unavailable", "selected memory route is unavailable") from None
        finally:
            self._limit.release()

    def aliases(self, principal: str | Principal) -> tuple[str, ...]:
        """Return the configured aliases available to one authenticated principal."""
        key_id = principal.key_id if isinstance(principal, Principal) else principal
        if not isinstance(key_id, str) or not key_id.strip():
            return ()
        aliases = {alias for alias, route_principal in self._routes if route_principal == key_id}
        if self._policy_reader is not None and isinstance(principal, Principal) and principal.category == "bot":
            for alias in tuple(aliases):
                if alias == "memory.imported":
                    try:
                        self._check_bot_identity(principal)
                    except Exception:
                        aliases.discard(alias)
                    continue
                route, _ = self._routes[(alias, key_id)]
                try:
                    self._verify_authority()
                    snapshot = self._policy_reader.snapshot()
                    actor = memory_governance.actor(snapshot, principal)
                    if not any(decide(snapshot, actor, route.bank, op, now=self._clock())["allowed"] for op in _PATHS):
                        aliases.discard(alias)
                except Exception:
                    aliases.discard(alias)
        if isinstance(principal, Principal) and principal.category == "human":
            dynamic = [(alias, route) for (alias, _), (route, _) in self._routes.items() if route.access_file]
            if self._policy_reader is not None and dynamic:
                try:
                    self._owned_inventory(principal)
                except memory_governance.OwnerCheckBusy:
                    raise
                except Exception:
                    return tuple(sorted(aliases))
                aliases.update(alias for alias, _ in dynamic)
            else:
                for alias, route in dynamic:
                    try:
                        if principal.owner[0] in memory_access.read(route.access_file)["users"]:
                            aliases.add(alias)
                    except Exception:
                        pass  # Invalid or missing policy grants nothing.
        return tuple(sorted(aliases))


def tool_schemas(aliases: Sequence[str], *, user_banks: bool = False) -> tuple[dict, ...]:
    """Return compact function schemas for the three caller-safe operations."""
    alias = {"type": "string", "enum": list(aliases)}
    tags = {
        "type": "array", "maxItems": 16,
        "items": {"type": "string", "minLength": 1, "maxLength": 128},
    }
    common = {
        "type": "object", "additionalProperties": False,
        "properties": {"alias": alias, "tags": tags},
    }
    if user_banks:
        common["properties"]["bank"] = {"type": "string", "pattern": r"^[A-Za-z][A-Za-z0-9_-]{0,63}$",
                                         "description": "Granted bank; omit to use your default bank."}
    retain = dict(common, required=["alias", "content"], properties={
        **common["properties"],
        "content": {"type": "string", "minLength": 1, "maxLength": 32768},
        "context": {"type": "string", "minLength": 1, "maxLength": 1024},
    })
    def query_schema(max_tokens: int, default_budget: str, default_tokens: int) -> dict:
        return dict(common, required=["alias", "query"], properties={
            **common["properties"],
            "query": {"type": "string", "minLength": 1, "maxLength": 4096},
            "budget": {"type": "string", "enum": ["low", "mid", "high"], "default": default_budget},
            "max_tokens": {"type": "integer", "minimum": 1, "maximum": max_tokens, "default": default_tokens},
        })
    tools = (
        {"type": "function", "function": {"name": "memory_retain", "parameters": retain}},
        {"type": "function", "function": {"name": "memory_recall", "parameters": query_schema(8192, "mid", 1024)}},
        {"type": "function", "function": {"name": "memory_reflect", "parameters": query_schema(4096, "low", 4096)}},
    )
    if user_banks:
        tools += ({"type": "function", "function": {"name": "memory_banks", "parameters": {
            "type": "object", "required": ["alias"], "additionalProperties": False,
            "properties": {"alias": alias, "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                           "offset": {"type": "integer", "minimum": 0, "maximum": 1000000}}}}},)
    return tools


def _stamp_bot_writer(payload: dict, bot_home: str | None) -> None:
    if bot_home is None:
        return
    if not memory_access.BANK.fullmatch(bot_home):
        raise PermissionError("invalid bot home")
    payload["items"][0].setdefault("tags", []).append(_BOT_WRITER_PREFIX + bot_home)


def _payload(operation: str, arguments: Any) -> dict:
    if not isinstance(arguments, Mapping):
        raise MemoryError(422, "invalid_request", "memory arguments must be an object")
    if operation == "retain":
        allowed = {"content", "context", "tags"}
        _exact_keys(arguments, allowed)
        content = _string(arguments.get("content"), "content", 32768)
        item: dict[str, Any] = {"content": content}
        if "context" in arguments:
            item["context"] = _string(arguments["context"], "context", 1024)
        if "tags" in arguments:
            item["tags"] = _tags(arguments["tags"])
            if any(tag.lower().startswith(_BOT_WRITER_PREFIX) for tag in item["tags"]):
                raise MemoryError(422, "invalid_request", "bot writer tags are reserved")
        return {"items": [item], "async": False}
    allowed = {"query", "budget", "max_tokens", "tags"}
    _exact_keys(arguments, allowed)
    query = _string(arguments.get("query"), "query", 4096)
    default_budget = "mid" if operation == "recall" else "low"
    budget = arguments.get("budget", default_budget)
    if not isinstance(budget, str) or budget not in {"low", "mid", "high"}:
        raise MemoryError(422, "invalid_request", "memory budget must be low, mid, or high")
    max_limit = 8192 if operation == "recall" else 4096
    max_tokens = arguments.get("max_tokens", 1024 if operation == "recall" else 4096)
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or not 1 <= max_tokens <= max_limit:
        raise MemoryError(422, "invalid_request", "memory max_tokens is out of range")
    result = {"query": query, "budget": budget, "max_tokens": max_tokens}
    if operation == "recall":
        result["include"] = {"entities": None, "chunks": None, "source_facts": None}
    if "tags" in arguments:
        result["tags"] = _tags(arguments["tags"])
    return result


def _recall_result(result: dict) -> dict:
    """Keep a ranked prefix of complete facts, including their source references."""
    facts = result.get("results")
    if not isinstance(facts, list) or any(
        not isinstance(fact, dict) or not isinstance(fact.get("id"), str)
        or not isinstance(fact.get("text"), str) for fact in facts
    ):
        raise ValueError("invalid recall results")
    bounded: dict[str, Any] = {"results": [], "truncated": False, "omitted_results": len(facts)}
    size = len(json.dumps(bounded).encode("utf-8"))
    for fact in facts:
        fact_size = len(json.dumps(fact).encode("utf-8")) + (2 if bounded["results"] else 0)
        if size + fact_size > _MAX_RECALL_BYTES:
            break
        bounded["results"].append(fact)
        size += fact_size
    bounded["omitted_results"] = len(facts) - len(bounded["results"])
    bounded["truncated"] = bounded["omitted_results"] > 0
    return bounded


def _exact_keys(arguments: Mapping[str, Any], allowed: set[str]) -> None:
    if set(arguments) - allowed:
        raise MemoryError(422, "invalid_request", "memory arguments contain unsupported fields")


def _string(value: Any, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value or len(value) > limit:
        raise MemoryError(422, "invalid_request", f"memory {name} is invalid")
    return value


def _tags(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) > 16:
        raise MemoryError(422, "invalid_request", "memory tags are invalid")
    if any(not isinstance(tag, str) or not tag or len(tag) > 128 or not _TAG_RE.fullmatch(tag) for tag in value):
        raise MemoryError(422, "invalid_request", "memory tags are invalid")
    return list(value)
