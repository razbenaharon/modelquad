# SPDX-FileCopyrightText: 2026 Raz Ben Aharon
# SPDX-License-Identifier: Apache-2.0
"""The quota hold: the review gates step aside while the user's Codex quota is nearly spent.

Above a limit, neither gate stops anything; the user is told once, with the
reset time, and the ledger records it. Below every limit the gates act as
before. A quota that cannot be read is unknown and also keeps the gates as
before (AGENTS.md invariant 4).
"""

from __future__ import annotations

import io
import json
import time

import pytest

from modelquad import codex_quota
from modelquad.adapters import review_reminder as rr

SESSION = "session-quota-1"
#: Fixed, far ahead of the real clock: the parallel workers must collect the same
#: parametrized ids, and the hook tests (which read the real clock) need a reset
#: still ahead.
NOW = 4_000_000_000.0
IN_TWO_HOURS = NOW + 2 * 3600
IN_SIX_DAYS = NOW + 6 * 86400


def _snapshot(five_hour=None, weekly=None, five_reset=IN_TWO_HOURS, weekly_reset=IN_SIX_DAYS):
    limits = {}
    if five_hour is not None:
        limits["primary"] = {"used_percent": five_hour, "window_minutes": 300, "resets_at": five_reset}
    if weekly is not None:
        limits["secondary"] = {"used_percent": weekly, "window_minutes": 10080,
                               "resets_at": weekly_reset}
    return {"captured_at": "2026-12-01T09:00:00Z", "rate_limits": limits}


def _write(state, snapshot, name=codex_quota.SNAPSHOT_FILE_NAME):
    target = state / name
    target.write_text(json.dumps(snapshot) if isinstance(snapshot, dict) else snapshot,
                      encoding="utf-8")
    return target


def _prefs(state, **values):
    from modelquad.adapters.server_instructions import preferences_path

    preferences_path(state).write_text(json.dumps(values), encoding="utf-8")


# ------------------------------------------------------------ reading the quota


def test_above_the_five_hour_limit_holds(tmp_path):
    _write(tmp_path, _snapshot(five_hour=99, weekly=31))
    hold = codex_quota.hold(tmp_path, now=NOW)
    assert hold is not None and hold.window == "5-hour" and hold.used == 99 and hold.limit == 80
    assert hold.resets_at == IN_TWO_HOURS
    text = hold.describe(now=NOW)
    assert "5-hour window at 99%" in text and "limit 80%" in text and "resets " in text


def test_at_the_weekly_limit_holds(tmp_path):
    _write(tmp_path, _snapshot(five_hour=10, weekly=90))
    hold = codex_quota.hold(tmp_path, now=NOW)
    assert hold is not None and hold.window == "weekly"


def test_when_both_hold_the_later_reset_is_named(tmp_path):
    _write(tmp_path, _snapshot(five_hour=95, weekly=95))
    assert codex_quota.hold(tmp_path, now=NOW).window == "weekly"


def test_below_every_limit_does_not_hold(tmp_path):
    _write(tmp_path, _snapshot(five_hour=79.9, weekly=89))
    assert codex_quota.hold(tmp_path, now=NOW) is None


@pytest.mark.parametrize("content", [
    None,  # no snapshot at all
    "not json",
    "[1, 2]",
    json.dumps({"captured_at": "x"}),  # no rate_limits
    json.dumps({"rate_limits": {"primary": {"used_percent": "99", "resets_at": IN_TWO_HOURS}}}),
    json.dumps({"rate_limits": {"primary": {"used_percent": 99}}}),  # no reset time
    json.dumps({"rate_limits": {"primary": {"used_percent": True, "resets_at": IN_TWO_HOURS}}}),
    json.dumps({"rate_limits": {"primary": {"used_percent": 99, "window_minutes": 60,
                                            "resets_at": IN_TWO_HOURS}}}),  # an unknown window
])
def test_an_unreadable_quota_is_unknown(tmp_path, content):
    if content is not None:
        _write(tmp_path, content)
    assert codex_quota.hold(tmp_path, now=NOW) is None


def test_a_window_that_has_reset_since_the_snapshot_is_unknown(tmp_path):
    _write(tmp_path, _snapshot(five_hour=99, five_reset=NOW - 60))
    assert codex_quota.hold(tmp_path, now=NOW) is None


def test_an_oversized_snapshot_is_not_read(tmp_path):
    snapshot = _snapshot(five_hour=99)
    snapshot["padding"] = "x" * codex_quota.MAX_BYTES
    _write(tmp_path, snapshot)
    assert codex_quota.hold(tmp_path, now=NOW) is None


def test_the_limits_and_the_file_come_from_preferences(tmp_path):
    elsewhere = tmp_path / "mine"
    elsewhere.mkdir()
    _write(elsewhere, _snapshot(five_hour=60, weekly=10), name="quota.json")
    _prefs(tmp_path, codex_quota_file=str(elsewhere / "quota.json"), quota_hold_five_hour=50)
    hold = codex_quota.hold(tmp_path, now=NOW)
    assert hold is not None and hold.window == "5-hour" and hold.limit == 50


@pytest.mark.parametrize("bad", [0, -5, 101, "80", None, True])
def test_a_bad_limit_falls_back_to_the_default(tmp_path, bad):
    _write(tmp_path, _snapshot(five_hour=85))
    _prefs(tmp_path, quota_hold_five_hour=bad)
    hold = codex_quota.hold(tmp_path, now=NOW)
    assert hold is not None and hold.limit == codex_quota.DEFAULT_FIVE_HOUR


def test_a_window_without_its_length_is_taken_by_position(tmp_path):
    _write(tmp_path, json.dumps({"rate_limits": {
        "primary": {"used_percent": 99, "resets_at": IN_TWO_HOURS}}}))
    assert codex_quota.hold(tmp_path, now=NOW).window == "5-hour"


# ------------------------------------------------------------ the gates


def _still():
    return 0.0


def _hook(state, event, *, granted=True, mode="decide"):
    out = io.StringIO()
    assert rr.run_hook("claude", io.BytesIO(json.dumps(event).encode()), out, environ={},
                       clock=_still, state=state, mode=lambda cwd: mode,
                       standing=lambda cwd: granted) == 0
    return out.getvalue()


def _edit(state, name, tool="Edit"):
    return _hook(state, {"hook_event_name": "PostToolUse", "tool_name": tool,
                         "session_id": SESSION, "cwd": "C:/proj",
                         "tool_input": {"file_path": f"C:/proj/{name}"}})


def _pre(state, name, **kwargs):
    return _hook(state, {"hook_event_name": "PreToolUse", "tool_name": "Edit",
                         "session_id": SESSION, "cwd": "C:/proj",
                         "tool_input": {"file_path": f"C:/proj/{name}"}}, **kwargs)


def _stop(state, active=False):
    return _hook(state, {"hook_event_name": "Stop", "session_id": SESSION, "cwd": "C:/proj",
                         "stop_hook_active": active})


def _run_tests(state):
    return _hook(state, {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                         "session_id": SESSION, "cwd": "C:/proj",
                         "tool_input": {"command": "python -m pytest -q"}})


def _gate_counts():
    from modelquad import review_ledger

    return review_ledger.report()["gate"]


def test_above_the_limit_the_review_gate_does_not_block(tmp_path):
    _write(tmp_path, _snapshot(five_hour=99, weekly=31))
    for name in ("a.py", "b.py", "c.py"):
        _edit(tmp_path, name)
    out = json.loads(_stop(tmp_path))
    assert "decision" not in out
    message = out["systemMessage"]
    assert "skipped for quota" in message and "3 file(s)" in message
    assert "5-hour window at 99%" in message and "resets " in message
    assert "\n" not in message  # one short line
    assert _gate_counts()["quota_skipped_review"] == 1
    assert _gate_counts().get("blocked", 0) == 0
    assert _stop(tmp_path) == ""  # said once per change set


def test_above_the_limit_the_consultation_gate_does_not_deny(tmp_path):
    _write(tmp_path, _snapshot(five_hour=99))
    output = _pre(tmp_path, "src/auth.py")
    out = json.loads(output)
    assert "hookSpecificOutput" not in out  # no deny, no decision of any kind
    assert "consultation skipped for quota" in out["systemMessage"]
    assert "5-hour window at 99%" in out["systemMessage"]
    assert _gate_counts()["quota_skipped_consult"] == 1
    assert _gate_counts().get("consult_blocked", 0) == 0
    assert _pre(tmp_path, "src/auth.py") == ""  # said once per change set


def test_above_the_limit_no_reminder_asks_for_codex(tmp_path):
    _write(tmp_path, _snapshot(weekly=95))
    for name in ("a.py", "b.py", "c.py"):
        _edit(tmp_path, name)
    assert _run_tests(tmp_path) == ""
    assert _pre(tmp_path, "src/auth.py", granted=False) == ""


def test_below_the_limit_the_gates_act_as_before(tmp_path):
    _write(tmp_path, _snapshot(five_hour=40, weekly=31))
    inner = json.loads(_pre(tmp_path, "src/auth.py"))["hookSpecificOutput"]
    assert inner["permissionDecision"] == "deny" and "trigger pre_change" in inner["permissionDecisionReason"]
    for name in ("a.py", "b.py", "c.py"):
        _edit(tmp_path, name)
    assert json.loads(_stop(tmp_path))["decision"] == "block"
    counts = _gate_counts()
    assert counts.get("quota_skipped_review", 0) == 0 and counts.get("quota_skipped_consult", 0) == 0


def test_an_unknown_quota_keeps_the_gates_as_before(tmp_path):
    _write(tmp_path, "{broken")
    inner = json.loads(_pre(tmp_path, "src/auth.py"))["hookSpecificOutput"]
    assert inner["permissionDecision"] == "deny"
    for name in ("a.py", "b.py", "c.py"):
        _edit(tmp_path, name)
    assert json.loads(_stop(tmp_path))["decision"] == "block"


def test_a_quota_that_reset_keeps_the_gates_as_before(tmp_path):
    _write(tmp_path, _snapshot(five_hour=99, five_reset=time.time() - 60))
    for name in ("a.py", "b.py", "c.py"):
        _edit(tmp_path, name)
    assert json.loads(_stop(tmp_path))["decision"] == "block"


def test_without_a_grant_the_quota_changes_nothing_at_stop(tmp_path):
    _write(tmp_path, _snapshot(five_hour=99))
    for name in ("a.py", "b.py", "c.py"):
        _edit(tmp_path, name)
    assert _hook(tmp_path, {"hook_event_name": "Stop", "session_id": SESSION, "cwd": "C:/proj",
                            "stop_hook_active": False}, granted=False) == ""


def test_the_quota_is_read_only_when_a_gate_would_act(tmp_path):
    calls = []

    def quota():
        calls.append(1)
        return None

    out = io.StringIO()
    event = {"hook_event_name": "PreToolUse", "tool_name": "Edit", "session_id": SESSION,
             "cwd": "C:/proj", "tool_input": {"file_path": "C:/proj/readme.md"}}
    rr.run_hook("claude", io.BytesIO(json.dumps(event).encode()), out, environ={}, clock=_still,
                state=tmp_path, mode=lambda cwd: "decide", standing=lambda cwd: True, quota=quota)
    assert out.getvalue() == "" and calls == []  # a small, ordinary edit: nothing to hold
