"""Remaining time of the run this agent belongs to, as one line after a tool call.

A model has no clock of its own. Whoever starts an agent with a time limit can write that limit
to a small ``countdown.v1`` file and pass its id in ``COUNTDOWN_ID``. The format belongs to
https://github.com/open201miles/201miles-scheduler (docs/countdown.md). This module only reads it;
tests/fixtures/countdown-cases.json holds the test cases shared by all implementations.
"""

from __future__ import annotations

import json
import os
import random
import re
import time
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

MAX_FILE_BYTES = 4096
MAX_MS = 366 * 24 * 60 * 60 * 1000
READ_PATIENCE = 0.3  # seconds

_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_INSTANT = re.compile(r"2[0-9]{3}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z")
_UNPRINTABLE = re.compile("[\\x00-\\x1f\\x7f-\\x9f\\u2028\\u2029\\ud800-\\udfff]")


class Reading(NamedTuple):
    id: str
    name: str
    state: str
    left_ms: int


def read(raw: bytes, now: datetime) -> Reading | None:
    """Read one countdown strictly; ``None`` if it does not follow the format."""
    if len(raw) > MAX_FILE_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("schema") != "countdown.v1":
        return None
    ident, name = data.get("id"), data.get("name")
    if not isinstance(ident, str) or not _ID.fullmatch(ident) or type(data.get("fixed")) is not bool:
        return None
    if not _is_label(name) or not name or not _is_label(data.get("owner")):
        return None
    if "ends_at" not in data or "remaining_ms" not in data:
        return None
    ends_at, remaining = data["ends_at"], data["remaining_ms"]
    if ends_at is None:
        # JSON has one number type: 5000.0 is 5000.
        if type(remaining) not in (int, float) or not 0 <= remaining <= MAX_MS or remaining != int(remaining):
            return None
        return Reading(ident, name, "paused", int(remaining))
    if remaining is not None or not isinstance(ends_at, str) or not _INSTANT.fullmatch(ends_at):
        return None
    try:
        end = datetime.strptime(ends_at, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    left = max(0, (end - now) // timedelta(milliseconds=1))
    return Reading(ident, name, "running" if left else "expired", left)


def clock(milliseconds: int) -> str:
    """``m:ss`` or ``h:mm:ss``, rounded down so it never promises too much."""
    minutes, seconds = divmod(milliseconds // 1000, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def limit_line(environ: Mapping[str, str] | None = None) -> str | None:
    """The line for this run. Never raises: a countdown is only information."""
    environ = os.environ if environ is None else environ
    ident = environ.get("COUNTDOWN_ID", "")
    if not _ID.fullmatch(ident):
        return None
    try:
        configured = environ.get("COUNTDOWN_DIR")
        folder = Path(configured) if configured else Path.home() / ".countdowns"
        if not folder.is_absolute():  # It would mean another folder in every program.
            return None
        found = read(_load(folder / f"{ident}.json"), datetime.now(timezone.utc))
    except (OSError, RuntimeError, ValueError):
        return None
    if found is None or found.id != ident:
        return None
    label = f"Deine Zeitgrenze ({found.name})"
    if found.state == "expired":
        return f"\u23f0 {label}: abgelaufen"
    if found.state == "paused":
        return f"\u23f8\ufe0f {label}: angehalten, noch {clock(found.left_ms)}"
    return f"\u23f3 {label}: noch {clock(found.left_ms)}"


def build_output(provider: str, event: str = "PostToolUse") -> dict | None:
    """Hook answer after a tool call in the form each host adds to the model's context."""
    line = limit_line()
    if line is None:
        return None
    if provider == "kimi":
        return {"hookSpecificOutput": {"appendToolOutput": line}}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": line}}


def _load(path: Path) -> bytes:
    give_up = time.monotonic() + READ_PATIENCE
    while True:
        try:
            with path.open("rb") as stream:
                return stream.read(MAX_FILE_BYTES + 1)
        except PermissionError:  # Windows refuses for a moment while the file is being replaced.
            if time.monotonic() > give_up:
                raise
            time.sleep(random.uniform(0.002, 0.022))


def _is_label(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 200 and not _UNPRINTABLE.search(value)


def _no_constant(value: str) -> None:
    raise ValueError(f"{value} is not JSON")


__all__ = ["Reading", "build_output", "clock", "limit_line", "read"]
