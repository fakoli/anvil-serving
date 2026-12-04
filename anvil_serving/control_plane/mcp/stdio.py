"""MCP stdio transport loop and CLI argument coordination."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Iterable
from typing import Any

from .errors import ToolError
from .node_bridge import DEFAULT_SERVER_VERSION_POLICY, SERVER_VERSION_POLICIES
from .protocol import jsonrpc_error


def serve_stdio(
    stdin: Iterable[str],
    stdout: Any,
    *,
    controller_url: str,
    controller_token: str,
    handle_local_request: Callable[[dict], dict | None],
    handle_remote_request: Callable[[dict, str, str], dict | None],
) -> int:
    for line in stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
        except ValueError as exc:
            response = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32700,
                    "message": str(exc),
                },
            }
        else:
            if not isinstance(request, dict):
                response = jsonrpc_error(
                    None,
                    -32600,
                    "request must be a JSON object",
                )
            elif controller_url:
                response = handle_remote_request(
                    request,
                    controller_url,
                    controller_token,
                )
            else:
                response = handle_local_request(request)
        if response is not None:
            stdout.write(
                json.dumps(response, separators=(",", ":")) + "\n"
            )
            stdout.flush()
    return 0


def build_main_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="anvil-serving mcp serve",
        description=(
            "Run the stdio MCP control plane locally, list available tools, "
            "or use the official TypeScript SDK bridge to proxy legacy or "
            "modern MCP tool calls to a token-authenticated controller."
        ),
    )
    parser.add_argument(
        "action",
        nargs="?",
        choices=["list-tools"],
        help="compatibility alias for --list-tools",
    )
    parser.add_argument(
        "--list-tools",
        action="store_true",
        help="print the MCP tool catalog as JSON and exit",
    )
    parser.add_argument(
        "--controller-url",
        metavar="URL",
        help="modern remote controller URL for split-host dual-era bridge mode",
    )
    parser.add_argument(
        "--auth-env",
        metavar="ENV",
        help="environment variable containing the controller token",
    )
    parser.add_argument(
        "--auth-file",
        metavar="PATH",
        help="protected UTF-8 file containing the controller token",
    )
    parser.add_argument(
        "--server-version-policy",
        metavar="POLICY",
        choices=list(SERVER_VERSION_POLICIES),
        default=None,
        help=(
            "controller identity version policy for proxy mode: "
            "strict (exact installed-version pin), same-major (default), "
            "or any (name check only)"
        ),
    )
    return parser


def parse_main_args(argv: list[str]) -> tuple[str, str, str, str | None, bool]:
    parser = build_main_parser()
    args = parser.parse_args(argv)
    list_tools_requested = bool(args.list_tools or args.action == "list-tools")
    policy = args.server_version_policy
    if list_tools_requested and (
        args.controller_url or args.auth_env or args.auth_file or policy
    ):
        parser.error("--list-tools cannot be combined with proxy mode")
    has_auth_source = bool(args.auth_env) or bool(args.auth_file)
    if (
        bool(args.controller_url) != has_auth_source
        or (has_auth_source and bool(args.auth_env) == bool(args.auth_file))
    ):
        parser.error(
            "--controller-url and exactly one of --auth-env or --auth-file must be provided together"
        )
    if policy and not args.controller_url:
        parser.error("--server-version-policy requires proxy mode (--controller-url)")
    return (
        args.controller_url or "",
        args.auth_env or "",
        args.auth_file or "",
        policy,
        list_tools_requested,
    )


def main(
    argv: list[str],
    *,
    list_tools: Callable[[], list[dict]],
    safe_controller_url: Callable[[str], str],
    resolve_controller_token: Callable[[str], str],
    resolve_controller_token_file: Callable[[str], str],
    serve: Callable[..., int],
    serve_proxy: Callable[[str, str, str, str], int] | None = None,
) -> int:
    try:
        (
            controller_url,
            auth_env,
            auth_file,
            server_version_policy,
            list_tools_requested,
        ) = parse_main_args(argv)
    except SystemExit as exc:
        if exc.code == 0:
            raise
        return int(exc.code or 2)
    if list_tools_requested:
        print(
            json.dumps({"tools": list_tools()}, indent=2, sort_keys=True),
        )
        return 0
    if controller_url:
        try:
            controller_url = safe_controller_url(controller_url)
            token = (
                resolve_controller_token(auth_env)
                if auth_env
                else resolve_controller_token_file(auth_file)
            )
        except ToolError as exc:
            print(exc.message, file=sys.stderr)
            return 2
        if serve_proxy is not None:
            try:
                return serve_proxy(
                    controller_url,
                    auth_env,
                    auth_file,
                    server_version_policy or DEFAULT_SERVER_VERSION_POLICY,
                )
            except ToolError as exc:
                print(exc.message, file=sys.stderr)
                return 2
        return serve(
            controller_url=controller_url,
            controller_token=token,
        )
    return serve()
