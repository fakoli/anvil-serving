"""Stateless MCP facade for supplemental, device-bound memory."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from ..control_plane.mcp import protocol
from .config import normalize_model_alias
from .keys import Principal
from .memory import MemoryError, MemoryRouter, tool_schemas
from .memory_governance import OwnerCheckBusy

_LEGACY = "2025-11-25"
_OPERATIONS = {
    "memory_retain": "retain",
    "memory_recall": "recall",
    "memory_reflect": "reflect",
    "memory_banks": "banks",
}


class MemoryMCP:
    """Narrow JSON-only Streamable HTTP MCP adapter; no sessions or SSE."""

    def __init__(self, memory: MemoryRouter, principal: str | Principal, aliases: Sequence[str]):
        self.memory = memory
        self.principal = principal
        self.aliases = tuple(dict.fromkeys(normalize_model_alias(alias) for alias in aliases))
        self.tools = _tools(self.aliases, user_banks=getattr(principal, "owner", None) is not None)

    def _grants(self, *, raise_busy=False) -> dict[str, list[str]]:
        discover = getattr(self.memory, "granted_operations", None)
        if not callable(discover):
            return {}
        try:
            grants = (discover(self.principal, raise_busy=raise_busy) if isinstance(self.memory, MemoryRouter)
                      else discover(self.principal))
            if type(grants) is not dict:
                return {}
            result = {}
            for operation in ("recall", "reflect", "retain"):
                ids = grants.get(operation, [])
                if (type(ids) is not list or len(ids) > 256 or any(
                        type(item) is not str or not 1 <= len(item) <= 256 for item in ids)):
                    return {}
                if ids:
                    result[operation] = sorted(set(ids))
            return result
        except OwnerCheckBusy:
            if raise_busy:
                raise
            return {}
        except Exception:
            return {}

    def _current_tools(self):
        if isinstance(self.memory, MemoryRouter) and self.memory.governed:
            aliases, grants = self.memory.discovery(self.principal)
            return _tools(tuple(alias for alias in aliases if alias in self.aliases),
                          user_banks=getattr(self.principal, "owner", None) is not None, grants=grants)
        try:
            available = self.memory.aliases(self.principal)
            aliases = tuple(alias for alias in self.aliases if alias in available and (
                not callable(getattr(self.principal, "allows_model", None)) or self.principal.allows_model(alias)))
        except Exception:
            aliases = ()
        return _tools(aliases, user_banks=getattr(self.principal, "owner", None) is not None,
                      grants=self._grants())

    def _list_tools(self) -> list[dict]:
        self.tools = self._current_tools()
        return list(self.tools.values())

    def handle(self, request: Mapping[str, Any], headers) -> dict | None:
        if not isinstance(request, dict):
            return protocol.jsonrpc_error(None, -32600, "invalid JSON-RPC request")
        request_id = request.get("id")
        if (request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str) or not request["method"]
                or not isinstance(request.get("params", {}), dict)
                or ("id" in request and (isinstance(request_id, bool)
                    or not isinstance(request_id, (str, int))))):
            return protocol.jsonrpc_error(None, -32600, "invalid JSON-RPC request")
        if "id" not in request:
            return None
        version = headers.get("MCP-Protocol-Version")
        metadata = request.get("params", {}).get("_meta")
        body_version = metadata.get(protocol.PROTOCOL_VERSION_META_KEY, _LEGACY) if isinstance(metadata, dict) else _LEGACY
        try:
            if (version == body_version == _LEGACY) or (version is None and self._legacy_request(request)):
                response = self._legacy(request)
            else:
                response = self._current(request, version)
        except OwnerCheckBusy:
            return protocol.jsonrpc_error(request_id, -32000, "Connect account check busy", {"code": "account_check_busy"})
        except MemoryError as error:
            return protocol.jsonrpc_error(request_id, -32000, error.message, {"code": error.code})
        # No outputSchema: text carries the complete result without duplicating memory.
        if request["method"] == "tools/call" and "result" in response:
            response["result"].pop("structuredContent", None)
        return response

    @staticmethod
    def _legacy_request(request: Mapping[str, Any]) -> bool:
        params = request.get("params")
        metadata = params.get("_meta") if isinstance(params, Mapping) else None
        return request.get("method") in {"initialize", "ping", "notifications/initialized", "tools/list", "tools/call"} and not isinstance(metadata, dict)

    def _current(self, request: dict, header_version: str | None) -> dict:
        metadata_error = protocol.request_metadata_error(request, protocol_version=protocol.PROTOCOL_VERSION)
        if metadata_error is not None:
            return metadata_error
        body_version = request["params"]["_meta"][protocol.PROTOCOL_VERSION_META_KEY]
        if header_version is not None and header_version != body_version:
            return protocol.jsonrpc_error(request.get("id"), protocol.HEADER_MISMATCH,
                                          "MCP-Protocol-Version header does not match request metadata")
        if request.get("method") == "ping":
            return {"jsonrpc": "2.0", "id": request.get("id"), "result": protocol.complete_result(
                {}, server_info=protocol.SERVER_INFO)}
        if request.get("method") == "server/discover":
            return {"jsonrpc": "2.0", "id": request.get("id"), "result": protocol.complete_result(
                {"supportedVersions": [protocol.PROTOCOL_VERSION], "capabilities": {"tools": {}},
                 "instructions": "Supplemental memory only; existing harness memory remains authoritative. No transcript ingestion occurs automatically."},
                server_info=protocol.SERVER_INFO, cacheable=True)}
        # Known legacy names retain their structured denial for callers whose
        # current catalog is empty; _call rechecks every grant before dispatch.
        callable_tools = _tools(self.aliases, user_banks=getattr(self.principal, "owner", None) is not None,
                                include_empty_alias_tools=True)
        callable_tools.update(self.tools)
        response = protocol.handle_request(
            request, tools=callable_tools, protocol_version=protocol.PROTOCOL_VERSION,
            server_info=protocol.SERVER_INFO, list_tools=self._list_tools,
            call_tool=self._call, target_context=lambda _value: {},
        ) or {"jsonrpc": "2.0", "id": request.get("id"), "result": {}}
        if request.get("method") == "tools/list" and (getattr(self.memory, "governed", False) or any(
                "grant_id" in tool["inputSchema"]["properties"] for tool in self.tools.values())):
            # The modern bridge requires both fields, even for an empty catalog.
            # Authority can change before the next request.
            response.get("result", {}).update(ttlMs=0, cacheScope="private")
        return response

    def _legacy(self, request: dict) -> dict:
        method, request_id = request.get("method"), request.get("id")
        if method == "initialize":
            params = request.get("params", {})
            if not isinstance(params, dict) or params.get("protocolVersion", _LEGACY) != _LEGACY:
                return protocol.jsonrpc_error(request_id, protocol.UNSUPPORTED_PROTOCOL_VERSION, "unsupported MCP protocol version")
            return {"jsonrpc": "2.0", "id": request_id, "result": {"protocolVersion": _LEGACY, "capabilities": {"tools": {}}, "serverInfo": protocol.SERVER_INFO, "instructions": "Supplemental memory only; existing harness memory remains authoritative. No transcript ingestion occurs automatically."}}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": request_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": self._list_tools()}}
        if method == "tools/call":
            params = request.get("params")
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return protocol.jsonrpc_error(request_id, -32602, "invalid tool arguments")
            return {"jsonrpc": "2.0", "id": request_id, "result": protocol.tool_result(self._call(params["name"], params.get("arguments")), server_info=protocol.SERVER_INFO)}
        return protocol.jsonrpc_error(request_id, -32601, "method not found")

    def _call(self, name: str, arguments: dict | None) -> dict:
        operation = _OPERATIONS.get(name)
        if operation is None:
            return {"ok": False, "code": "unknown_tool", "message": "unknown memory tool"}
        if not isinstance(arguments, dict):
            return {"ok": False, "code": "invalid_request", "message": "tool arguments must be an object"}
        if "grant_id" in arguments:
            grant_id = arguments["grant_id"]
            if "alias" in arguments or "bank" in arguments:
                return {"ok": False, "code": "invalid_request", "message": "grant cannot be combined with alias or bank"}
            if type(grant_id) is not str or operation not in {"recall", "reflect", "retain"}:
                return {"ok": False, "code": "memory_forbidden", "message": "memory grant is not available"}
            if not isinstance(self.memory, MemoryRouter):
                try:
                    if grant_id not in self._grants(raise_busy=True).get(operation, []):
                        return {"ok": False, "code": "memory_forbidden", "message": "memory grant is not available"}
                except OwnerCheckBusy:
                    return {"ok": False, "code": "account_check_busy", "message": "Connect account check busy"}
            try:
                result = self.memory.dispatch({"grant_id": grant_id, "operation": operation,
                    "arguments": {key: value for key, value in arguments.items() if key != "grant_id"}},
                    principal=self.principal)
                return {"ok": True, **result}
            except MemoryError as exc:
                return {"ok": False, "code": exc.code, "message": exc.message}
        alias = arguments.get("alias")
        if isinstance(alias, str):
            alias = normalize_model_alias(alias)
            if alias and alias in self.aliases:
                try:
                    result = self.memory.dispatch({"alias": alias, "operation": operation,
                                                   **({"bank": arguments["bank"]} if "bank" in arguments else {}),
                                                   "arguments": {key: value for key, value in arguments.items() if key not in {"alias", "bank"}}},
                                                  principal=self.principal)
                    return {"ok": True, **result}
                except MemoryError as exc:
                    if exc.code != "memory_not_found":
                        return {"ok": False, "code": exc.code, "message": exc.message}
            elif alias:
                try:
                    if isinstance(self.memory, MemoryRouter):
                        configured = self.memory.configured_aliases(self.principal, include_connect=True)
                    else:
                        configured = self.memory.aliases(self.principal)
                    if alias in configured:
                        return {"ok": False, "code": "key_access_denied", "message": "API key does not grant this model"}
                except Exception:
                    pass  # An unavailable declaration cannot authorize or disclose an alias.
        return {"ok": False, "code": "memory_forbidden", "message": "memory alias is not available to this principal"}


def _tools(aliases: Sequence[str], *, user_banks=False, grants=None,
           include_empty_alias_tools=False) -> dict[str, dict]:
    tools = {
        tool["function"]["name"]: {
            "name": tool["function"]["name"],
            "description": "Supplemental memory; existing harness memory remains authoritative.",
            "inputSchema": tool["function"]["parameters"],
            "annotations": {"readOnlyHint": tool["function"]["name"] in {"memory_recall", "memory_reflect", "memory_banks"}},
        }
        for tool in tool_schemas(aliases, user_banks=user_banks)
    }
    grants = grants or {}
    for name, operation in _OPERATIONS.items():
        ids = grants.get(operation, [])
        if not aliases and not ids and not include_empty_alias_tools:
            tools.pop(name, None)
            continue
        if not ids or operation == "banks":
            continue
        schema = tools[name]["inputSchema"]
        schema["properties"]["grant_id"] = {"type": "string", "enum": ids}
        if aliases:
            schema["required"] = [item for item in schema["required"] if item != "alias"]
            schema["oneOf"] = [
                {"required": ["alias"], "not": {"required": ["grant_id"]}},
                {"required": ["grant_id"], "not": {"anyOf": [{"required": ["alias"]}, {"required": ["bank"]}]}},
            ]
        else:
            schema["properties"].pop("alias", None)
            schema["properties"].pop("bank", None)
            schema["required"] = ["grant_id" if item == "alias" else item for item in schema["required"]]
    return tools
