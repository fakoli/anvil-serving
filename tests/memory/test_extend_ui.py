from datetime import datetime, timezone

import pytest

from anvil_serving.memory import extend_ui


NOW = datetime(2030, 4, 14, tzinfo=timezone.utc)


def grant(**changes):
    value = {"grant_id": "grant-example", "principal": "bot:example", "kind": "bot", "bank": "research-library",
             "starts_at": "2030-01-01T00:00:00+00:00", "expires_at": "2030-04-15T00:00:00+00:00",
             "permanent": False, "revoked": False, "policy_binding_present": True,
             "operations": ["recall", "retain"], "policy_effective_operations": ["recall", "retain"]}
    value.update(changes)
    return value


def test_eligible_grants_only_returns_active_witnessed_bot_loans():
    rows = [grant(), grant(grant_id="revoked", revoked=True), grant(grant_id="permanent", permanent=True),
            grant(grant_id="service", kind="service"), grant(grant_id="bad", policy_effective_operations=[]),
            grant(grant_id="expired", expires_at="2030-04-13T00:00:00+00:00")]
    assert extend_ui.eligible_grants({"grants": rows, "truncated": False}, now=NOW) == [grant()]


def test_eligible_grants_allows_human_and_rejects_incomplete_or_drifted_rows():
    human = grant(grant_id="grant-human", principal="user-012345678901234567890123456789", kind="human")
    assert extend_ui.eligible_grants({"grants": [human], "truncated": False}, now=NOW) == [human]
    with pytest.raises(extend_ui.ExtendUIError):
        extend_ui.eligible_grants({"grants": [grant()]}, now=NOW)
    assert extend_ui.eligible_grants({"grants": [grant(operations=["recall"]), human], "truncated": False}, now=NOW) == [human]


@pytest.mark.parametrize("value", ["2030-04-16T00:00:00", "nope", 4])
def test_deadline_requires_explicit_timezone(value):
    with pytest.raises(extend_ui.ExtendUIError):
        extend_ui._utc(value)


def test_preview_must_preserve_identity_operations_and_selected_deadline():
    selected = grant()
    until = "2030-04-16T00:00:00Z"
    preview = {"grant_id": "grant-example", "principal": "bot:example", "bank": "research-library",
               "operations": ["recall", "retain"], "previous_expires_at": selected["expires_at"],
               "expires_at": until, "receipt": "receipt-a"}
    extend_ui._preview_matches(selected, preview, until)
    with pytest.raises(extend_ui.ExtendUIError):
        extend_ui._preview_matches(selected, {**preview, "bank": "other-bank"}, until)


def test_non_tty_cancels_without_contacting_owner(monkeypatch):
    monkeypatch.setattr(extend_ui.sys.stdin, "isatty", lambda: False)
    assert extend_ui.interactive_extend(lambda *_args, **_kwargs: pytest.fail("owner call")) == {
        "status": "cancelled", "reason": "tty_required"}


class Screen:
    def __init__(self, keys):
        self.keys = iter(keys)
        self.lines = []

    def clear(self):
        self.lines.clear()

    def getmaxyx(self):
        return 24, 80

    def addstr(self, row, column, text, *_style):
        assert row < 24 and column + len(text) <= 80
        self.lines.append((row, column, text))

    def refresh(self):
        pass

    def getch(self):
        return next(self.keys)


def preview():
    item = grant()
    return {"grant_id": item["grant_id"], "principal": item["principal"], "bank": item["bank"],
            "operations": item["policy_effective_operations"], "previous_expires_at": item["expires_at"],
            "expires_at": "2030-04-16T00:00:00Z", "receipt": "receipt-example"}


@pytest.mark.skipif(extend_ui.curses is None, reason="curses is unavailable")
def test_confirmation_keyboard_requires_moving_from_default_cancel():
    screen = Screen([extend_ui.curses.KEY_LEFT, 10])
    assert extend_ui._confirm(screen, grant(), preview()) is True
    assert any(text == "[ Extend ]" for _row, _column, text in screen.lines)
    assert any(text == "[ Cancel ]" for _row, _column, text in screen.lines)


@pytest.mark.skipif(extend_ui.curses is None, reason="curses is unavailable")
def test_confirmation_mouse_can_cancel_from_default_safe_action(monkeypatch):
    screen = Screen([extend_ui.curses.KEY_MOUSE])
    monkeypatch.setattr(extend_ui.curses, "getmouse", lambda: (0, 18, 11, 0, extend_ui.curses.BUTTON1_CLICKED))
    assert extend_ui._confirm(screen, grant(), preview()) is False


@pytest.mark.skipif(extend_ui.curses is None, reason="curses is unavailable")
def test_keyboard_selection_without_cursor_or_mouse_control(monkeypatch):
    def unsupported(*args):
        raise extend_ui.curses.error()
    monkeypatch.setattr(extend_ui.curses, "curs_set", unsupported)
    monkeypatch.setattr(extend_ui.curses, "mousemask", unsupported)
    monkeypatch.setattr(extend_ui, "eligible_grants", lambda _: [grant()])
    result = extend_ui._run(Screen([27]), lambda _: {})
    assert result == {"status": "cancelled"}


@pytest.mark.skipif(extend_ui.curses is None, reason="curses is unavailable")
@pytest.mark.parametrize("bank,days", [("fleet-imported", 7), ("other", 365)])
def test_deadline_retries_after_policy_limit(monkeypatch, bank, days):
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    screen = Screen([10])
    values = iter([(now + timedelta(days=days+1)).isoformat().encode(), b""])
    screen.getstr = lambda *_: next(values)
    monkeypatch.setattr(extend_ui.curses, "echo", lambda: None)
    monkeypatch.setattr(extend_ui.curses, "noecho", lambda: None)
    assert extend_ui._deadline(screen, grant(bank=bank, expires_at=(now + timedelta(hours=1)).isoformat())) is None
