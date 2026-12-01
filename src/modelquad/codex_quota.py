# SPDX-FileCopyrightText: 2026 Raz Ben Aharon
# SPDX-License-Identifier: Apache-2.0
"""The quota hold: the review gates step aside while the user's Codex quota is nearly spent.

ModelQuad does not read Codex's own logs: those are Codex's conversation
files (rollouts), and the hook never opens one (AGENTS.md invariant 6). The
``status`` tool has no quota either. So the quota comes from a small snapshot
file that the user's own tooling writes, for example a script that already
reads Codex's rate-limit events for the user:

    {"captured_at": "2026-12-01T09:00:00Z",
     "rate_limits": {"primary":   {"used_percent": 99, "window_minutes": 300,   "resets_at": 1764590000},
                     "secondary": {"used_percent": 31, "window_minutes": 10080, "resets_at": 1765100000}}}

``rate_limits`` has the shape Codex itself reports. A window is known only
while its ``resets_at`` is still ahead: until then the used share can only
grow, so an older snapshot still holds; after it the window has reset and
reads unknown. A missing, oversized or malformed file reads unknown, and
unknown keeps the gates as they are (invariant 4: unknown stays unknown).

Where it lives and the limits, in ``preferences.json``:

* ``codex_quota_file``: the snapshot's path; default ``<state root>/codex-quota.json``.
* ``quota_hold_five_hour``: hold at or above this share of the 5-hour window; default 80.
* ``quota_hold_weekly``: hold at or above this share of the weekly window; default 90.

A limit is a number above 0 and at most 100; anything else uses the default.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

SNAPSHOT_FILE_NAME = "codex-quota.json"
FILE_KEY = "codex_quota_file"
FIVE_HOUR_KEY = "quota_hold_five_hour"
WEEKLY_KEY = "quota_hold_weekly"
DEFAULT_FIVE_HOUR = 80.0
DEFAULT_WEEKLY = 90.0
#: A snapshot is a few hundred bytes; anything larger is not one.
MAX_BYTES = 64 * 1024
_FIVE_HOUR_MINUTES = 300
_WEEKLY_MINUTES = 7 * 24 * 60


@dataclass(frozen=True)
class Hold:
    """A window at or above its limit: which one, how full, the limit and when it resets."""

    window: str  # "5-hour" or "weekly"
    used: float
    limit: float
    resets_at: float

    def describe(self, now: float | None = None) -> str:
        return (f"Codex {self.window} window at {_percent(self.used)}% "
                f"(limit {_percent(self.limit)}%), resets {_when(self.resets_at, now)}")


def _percent(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.1f}"


def _when(epoch: float, now: float | None) -> str:
    now = time.time() if now is None else now
    stamp = time.localtime(epoch)
    if time.strftime("%Y-%m-%d", stamp) == time.strftime("%Y-%m-%d", time.localtime(now)):
        return time.strftime("%H:%M", stamp)
    return time.strftime("%Y-%m-%d %H:%M", stamp)


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if value == value and value not in (float("inf"), float("-inf")) else None


def _limit(preferences: dict, key: str, default: float) -> float:
    value = _number(preferences.get(key))
    return value if value is not None and 0 < value <= 100 else default


def _preferences(state: Path) -> dict:
    from .adapters.server_instructions import _load_preferences, preferences_path

    try:
        loaded = _load_preferences(preferences_path(state))
    except OSError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _snapshot_path(state: Path, preferences: dict) -> Path:
    chosen = preferences.get(FILE_KEY)
    if isinstance(chosen, str) and chosen.strip():
        return Path(chosen.strip()).expanduser()
    return Path(state) / SNAPSHOT_FILE_NAME


def _read_snapshot(path: Path) -> dict | None:
    try:
        if not path.is_file() or path.stat().st_size > MAX_BYTES:
            return None
        loaded = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _windows(rate_limits: dict) -> dict[str, dict]:
    """The 5-hour and weekly windows, by their length when given, else by position."""
    found: dict[str, dict] = {}
    for position, key in (("5-hour", "primary"), ("weekly", "secondary")):
        window = rate_limits.get(key)
        if not isinstance(window, dict):
            continue
        minutes = _number(window.get("window_minutes"))
        name = {_FIVE_HOUR_MINUTES: "5-hour", _WEEKLY_MINUTES: "weekly"}.get(
            int(minutes) if minutes is not None else -1, position if minutes is None else None)
        if name is not None and name not in found:
            found[name] = window
    return found


def hold(state: Path, *, now: float | None = None, preferences: dict | None = None) -> Hold | None:
    """The window that holds the gates, or None (below every limit, or unknown).

    Never raises: a hook must not fail on it.
    """
    try:
        now = time.time() if now is None else now
        preferences = _preferences(Path(state)) if preferences is None else preferences
        snapshot = _read_snapshot(_snapshot_path(Path(state), preferences))
        if snapshot is None or not isinstance(snapshot.get("rate_limits"), dict):
            return None
        limits = {"5-hour": _limit(preferences, FIVE_HOUR_KEY, DEFAULT_FIVE_HOUR),
                  "weekly": _limit(preferences, WEEKLY_KEY, DEFAULT_WEEKLY)}
        held: list[Hold] = []
        for name, window in _windows(snapshot["rate_limits"]).items():
            used = _number(window.get("used_percent"))
            resets_at = _number(window.get("resets_at"))
            if used is None or resets_at is None or resets_at <= now:
                continue  # Unknown, or the window has reset since the snapshot.
            if used >= limits[name]:
                held.append(Hold(name, used, limits[name], resets_at))
        # When both hold, the later reset is when the hold ends.
        return max(held, key=lambda h: h.resets_at) if held else None
    except Exception:  # noqa: BLE001 -- unknown keeps the gates as they are
        return None
