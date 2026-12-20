"""Small, content-safe CLI adapter for the local memory owner."""
from __future__ import annotations

import argparse
import json
import sys

from ..operator_output import CommandResult, SafetyError, UsageError


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("invalid memory command arguments")


def _parser(command):
    parser = _Parser(prog="anvil-serving memory " + command, add_help=False, allow_abbrev=False)
    if command in {"outbox show", "outbox settle"}:
        parser.add_argument("--queue", required=True)
        if command == "outbox settle":
            parser.add_argument("--receipt", required=True)
            parser.add_argument("--proof", required=True)
            parser.add_argument("--proof-sha256")
            parser.add_argument("--confirm", action="store_true")
    elif command == "bank show":
        parser.add_argument("--bank")
        parser.add_argument("--receipt")
    elif command == "bank check":
        parser.add_argument("--set", required=True)
    elif command == "bank create":
        parser.add_argument("--principal")
        parser.add_argument("--template")
        parser.add_argument("--rehearsal")
        parser.add_argument("--receipt")
        parser.add_argument("--confirm", action="store_true")
    elif command == "notes transfer":
        parser.add_argument("--plan")
        parser.add_argument("--retire-copy")
        parser.add_argument("--receipt")
        parser.add_argument("--confirm", action="store_true")
    elif command == "notes publish":
        parser.add_argument("--recipe")
        parser.add_argument("--disable", action="store_true")
        parser.add_argument("--receipt")
        parser.add_argument("--confirm", action="store_true")
    elif command == "access show":
        parser.add_argument("--bank")
        parser.add_argument("--principal")
    elif command == "access grant":
        parser.add_argument("--bank")
        parser.add_argument("--principal")
        parser.add_argument("--for", dest="duration")
        parser.add_argument("--permanent", action="store_true")
        parser.add_argument("--operation", dest="operations", action="append")
        parser.add_argument("--receipt")
        parser.add_argument("--confirm", action="store_true")
    elif command == "access revoke":
        parser.add_argument("--grant")
        parser.add_argument("--receipt")
        parser.add_argument("--confirm", action="store_true")
    elif command == "access extend":
        parser.add_argument("--grant")
        parser.add_argument("--until")
        parser.add_argument("--receipt")
        parser.add_argument("--confirm", action="store_true")
    else:
        raise ValueError("invalid memory command")
    return parser


def dispatch(argv=None):
    argv = tuple(argv or ())
    try:
        if len(argv) < 2:
            raise ValueError
        command = " ".join(argv[:2])
        if command == "access extend" and len(argv) == 2:
            # _json_envelope and quiet mode redirect stdout to a non-TTY
            # even when the original input and output are both terminals.
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                raise ValueError
            try:
                from .extend_ui import interactive_extend
                from .owner import run as run_owner

                data = interactive_extend(run_owner)
                if type(data) is not dict:
                    raise ValueError
                rendered = json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + "\n"
                return CommandResult(data=data, human_stdout=rendered)
            except Exception:
                error = SafetyError("Memory owner request failed; inspect owner status before retrying.",
                                    code="memory_owner_failed")
                return CommandResult(error=error, human_stderr=error.message + "\n")
        parser = _parser(command)
        seen = set()
        for token in argv[2:]:
            flag = token.partition("=")[0]
            if flag.startswith("--"):
                if flag in seen and flag != "--operation":
                    raise ValueError
                seen.add(flag)
        parsed = vars(parser.parse_args(argv[2:]))
        if any(isinstance(value, str) and not value.strip() for value in parsed.values()):
            raise ValueError
        if parsed.get("operations") is not None and any(not value.strip() for value in parsed["operations"]):
            raise ValueError
        if command in {"bank create", "access grant", "access revoke", "access extend", "notes transfer", "notes publish"}:
            if parsed["confirm"]:
                if not parsed["receipt"] or any(value for key, value in parsed.items() if key not in {"confirm", "receipt"}):
                    raise ValueError
            elif parsed["receipt"]:
                raise ValueError
            elif command == "notes publish" and not parsed["recipe"]:
                raise ValueError
            elif command == "access grant":
                if not parsed["bank"] or not parsed["principal"] or bool(parsed["duration"]) == parsed["permanent"]:
                    raise ValueError
            elif command == "bank create" and sum(bool(parsed[key]) for key in ("principal", "template", "rehearsal")) != 1:
                raise ValueError
            elif command == "access revoke" and not parsed["grant"]:
                raise ValueError
            elif command == "access extend" and (not parsed["grant"] or not parsed["until"]):
                raise ValueError
            elif command == "notes transfer" and bool(parsed["plan"]) == bool(parsed["retire_copy"]):
                raise ValueError
        options = {key: value for key, value in parsed.items() if value is not None and value is not False}
    except (ValueError, TypeError):
        error = UsageError("Invalid memory command arguments; use focused help.", code="memory_invalid_arguments")
        return CommandResult(error=error, human_stderr=error.message + "\n")
    try:
        if command == "outbox show":
            from .outbox import show_outbox
            data = show_outbox(**options)
        elif command == "outbox settle":
            from .outbox import settle_outbox
            data = settle_outbox(**options)
        else:
            from .owner import run as run_owner
            data = run_owner(command, **options)
        if type(data) is not dict:
            raise ValueError
        rendered = json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + "\n"
        return CommandResult(data=data, human_stdout=rendered)
    except Exception:
        error = SafetyError("Memory owner request failed; inspect owner status before retrying.", code="memory_owner_failed")
        return CommandResult(error=error, human_stderr=error.message + "\n")
