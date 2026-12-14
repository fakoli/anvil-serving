"""Small owner-terminal flow for extending an existing temporary memory grant.

This module deliberately owns presentation only.  The policy owner remains the
sole authority for previews and the receipt-bound confirmation.
"""
from __future__ import annotations

from datetime import datetime, timezone
import sys

from .owner import _deadline as parse_deadline, extension_horizon

try:  # Keep the policy library importable in non-terminal test environments.
    import curses
except ImportError:  # pragma: no cover - Windows lacks curses in some Python builds.
    curses = None


class ExtendUIError(ValueError):
    """Raised for an invalid interactive extension request."""


def _utc(value):
    if not _safe(value, limit=64):
        raise ExtendUIError("invalid grant deadline")
    try:
        parsed = parse_deadline(value)
    except ValueError as error:
        raise ExtendUIError("enter a timezone-aware ISO 8601 deadline") from error
    return parsed


def _safe(value, *, limit=256):
    return isinstance(value, str) and 0 < len(value) <= limit and all(32 <= ord(char) <= 126 for char in value)


def eligible_grants(result, *, now=None):
    """Return active, extendable rows without accepting incomplete policy rows."""
    if (not isinstance(result, dict) or result.get("truncated") is not False
            or not isinstance(result.get("grants"), list)):
        raise ExtendUIError("owner access listing is unavailable")
    current = now or datetime.now(timezone.utc)
    selected = []
    for row in result["grants"]:
        if not isinstance(row, dict):
            continue
        if not _safe(row.get("starts_at"), limit=64) or not _safe(row.get("expires_at"), limit=64):
            continue
        try:
            starts_at, expires_at = _utc(row["starts_at"]), _utc(row["expires_at"])
        except (KeyError, ExtendUIError):
            continue
        operations, configured = row.get("policy_effective_operations"), row.get("operations")
        if (not _safe(row.get("grant_id")) or not _safe(row.get("principal"))
                or not _safe(row.get("bank")) or row.get("kind") not in {"bot", "human"}
                or row.get("permanent") is not False
                or row.get("revoked") is not False or row.get("policy_binding_present") is not True
                or not isinstance(operations, list) or not operations or operations != configured
                or any(not _safe(operation, limit=32) for operation in operations)
                or starts_at > current or expires_at <= current):
            continue
        selected.append(row)
    return sorted(selected, key=lambda row: (row["expires_at"], row["grant_id"]))


def _line(screen, row, text):
    height, width = screen.getmaxyx()
    if row >= height or len(text) > width - 2 or any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ExtendUIError("terminal is too narrow for safe grant review")
    screen.addstr(row, 1, text)


def _buttons(screen, row, selected, *, left="Continue", right="Cancel"):
    left_text, right_text = "[ " + left + " ]", "[ " + right + " ]"
    height, width = screen.getmaxyx()
    if row >= height or len(left_text) + len(right_text) + 5 > width - 2:
        raise ExtendUIError("terminal is too narrow for safe confirmation")
    left_col = 2
    right_col = left_col + len(left_text) + 4
    for index, (column, text) in enumerate(((left_col, left_text), (right_col, right_text))):
        screen.addstr(row, column, text, curses.A_REVERSE if selected == index else curses.A_NORMAL)
    return (left_col, right_col, row)


def _choose(screen, grants):
    index = 0
    while True:
        screen.clear()
        _line(screen, 1, "Extend temporary Anvil Memory grant")
        _line(screen, 3, "Up/Down changes grant. Enter continues. Esc cancels.")
        grant = grants[index]
        _line(screen, 5, "Grant {} of {}".format(index + 1, len(grants)))
        _line(screen, 7, "Principal: " + grant["principal"])
        _line(screen, 8, "Bank: " + grant["bank"])
        _line(screen, 9, "Scope: " + ",".join(grant["policy_effective_operations"]))
        _line(screen, 10, "Ends UTC: " + grant["expires_at"])
        _line(screen, 11, "ID: " + grant["grant_id"])
        bottom = 13
        if bottom + 1 >= screen.getmaxyx()[0]:
            raise ExtendUIError("terminal is too short for safe grant review")
        _line(screen, bottom, "Enter selects. Esc cancels.")
        screen.refresh()
        key = screen.getch()
        if key == curses.KEY_UP:
            index = (index - 1) % len(grants)
        elif key == curses.KEY_DOWN:
            index = (index + 1) % len(grants)
        elif key in (10, 13, curses.KEY_ENTER):
            return grant
        elif key in (27, ord("q"), ord("Q")):
            return None


def _deadline(screen, grant):
    while True:
        screen.clear()
        _line(screen, 1, "Extend " + grant["grant_id"])
        _line(screen, 3, "Current UTC deadline: " + grant["expires_at"])
        horizon = extension_horizon(grant["bank"])
        _line(screen, 5, f"Policy limit: within {horizon.days} days from now.")
        _line(screen, 6, "Example: 2030-06-15T18:00:00+02:00. Blank cancels.")
        _line(screen, 8, "> ")
        screen.refresh()
        curses.echo()
        try:
            raw = screen.getstr(8, 3, 64).decode("ascii", errors="replace")
        finally:
            curses.noecho()
        if not raw:
            return None
        try:
            candidate = _utc(raw)
            if candidate <= _utc(grant["expires_at"]):
                raise ExtendUIError("new deadline must be after the current deadline")
            if candidate > datetime.now(timezone.utc) + horizon:
                raise ExtendUIError(f"deadline exceeds the {horizon.days}-day limit")
            return candidate.isoformat().replace("+00:00", "Z")
        except ExtendUIError as error:
            _line(screen, 10, str(error) + ". Press any key to retry.")
            screen.refresh()
            screen.getch()


def _confirm(screen, grant, preview):
    screen.clear()
    _line(screen, 1, "Review grant extension")
    _line(screen, 3, "Grant: " + grant["grant_id"])
    _line(screen, 2, "Bank: " + grant["bank"])
    _line(screen, 4, "Principal: " + grant["principal"])
    _line(screen, 5, "Operations: " + ",".join(grant["policy_effective_operations"]))
    _line(screen, 6, "Previous UTC deadline: " + preview["previous_expires_at"])
    _line(screen, 7, "New UTC deadline: " + preview["expires_at"])
    _line(screen, 9, "Choose Extend to confirm this exact receipt. Cancel is selected by default.")
    choice = 1
    while True:
        positions = _buttons(screen, 11, choice, left="Extend", right="Cancel")
        screen.refresh()
        key = screen.getch()
        if key in (curses.KEY_LEFT, curses.KEY_RIGHT, 9):
            choice = 1 - choice
        elif key in (10, 13, curses.KEY_ENTER):
            return choice == 0
        elif key in (27, ord("q"), ord("Q")):
            return False
        elif key == getattr(curses, "KEY_MOUSE", None):
            try:
                _, x, y, _, state = curses.getmouse()
            except curses.error:
                continue
            if state & curses.BUTTON1_CLICKED and y == positions[2]:
                if positions[0] <= x < positions[0] + len("[ Extend ]"):
                    return True
                if positions[1] <= x < positions[1] + len("[ Cancel ]"):
                    return False


def _preview_matches(grant, preview, until):
    if not isinstance(preview, dict):
        raise ExtendUIError("extension preview is unavailable")
    expected = ("grant_id", "principal", "bank", "operations", "previous_expires_at", "expires_at", "receipt")
    if any(not _safe(preview.get(name)) if name == "receipt" else not preview.get(name) for name in expected):
        raise ExtendUIError("extension preview is incomplete")
    if (preview["grant_id"] != grant["grant_id"] or preview["principal"] != grant["principal"]
            or preview["bank"] != grant["bank"]
            or preview["operations"] != grant["policy_effective_operations"]
            or preview["previous_expires_at"] != grant["expires_at"]
            or _utc(preview["expires_at"]) != _utc(until)
            or _utc(preview["expires_at"]) <= _utc(preview["previous_expires_at"])):
        raise ExtendUIError("extension preview does not match the selected grant")


def _run(screen, run_owner):
    try:
        curses.curs_set(0)
    except curses.error:
        pass  # Terminals with a fixed cursor still support keyboard selection.
    try:
        curses.mousemask(curses.BUTTON1_CLICKED)
    except (AttributeError, curses.error):
        pass  # Mouse support is optional on keyboard-only terminals.
    grants = eligible_grants(run_owner("access show"))
    if not grants:
        return {"status": "cancelled", "reason": "no_extendable_grants"}
    grant = _choose(screen, grants)
    if grant is None:
        return {"status": "cancelled"}
    until = _deadline(screen, grant)
    if until is None:
        return {"status": "cancelled"}
    preview = run_owner("access extend", grant=grant["grant_id"], until=until)
    _preview_matches(grant, preview, until)
    if not _confirm(screen, grant, preview):
        return {"status": "cancelled", "grant_id": grant["grant_id"]}
    confirmed = run_owner("access extend", confirm=True, receipt=preview["receipt"])
    if (not isinstance(confirmed, dict) or confirmed.get("applied") is not True
            or confirmed.get("grant_id") != grant["grant_id"]):
        raise ExtendUIError("extension confirmation is unavailable")
    return confirmed


def interactive_extend(run_owner):
    """Run the owner-terminal extension journey, safely cancelling outside a TTY."""
    if curses is None:
        return {"status": "cancelled", "reason": "curses_unavailable"}
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return {"status": "cancelled", "reason": "tty_required"}
    return curses.wrapper(lambda screen: _run(screen, run_owner))
