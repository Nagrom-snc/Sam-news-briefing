"""Decide when an automatic Sam News fetch should run.

Story timestamps in the fetcher are UTC, and the repo does not pin a briefing
timezone. Daily automation uses Europe/London so 09:00 is 09:00 GMT in winter
and 09:00 BST in summer.

GitHub Actions cron is UTC only. The workflow therefore queues a job at both
08:00 UTC (09:00 BST) and 09:00 UTC (09:00 GMT). This module drops the slot
that is not 09:00 in London, and it drops a second success on the same London
calendar day.
"""

from __future__ import annotations

from datetime import datetime, time, timezone
from typing import Any
from zoneinfo import ZoneInfo

LONDON = ZoneInfo("Europe/London")
MORNING_START = time(9, 0)
# 11:00 is exclusive. A runner that starts late still counts as the morning
# job, including the 09:00 UTC queue which lands at 10:00 London during BST.
# The success stamp, not this cutoff, stops that second queue from fetching
# again after the 09:00 London run has already succeeded.
MORNING_END = time(11, 0)


def as_utc(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def london_now(now: datetime | None = None) -> datetime:
    return as_utc(now).astimezone(LONDON)


def london_date(now: datetime | None = None) -> str:
    return london_now(now).date().isoformat()


def in_morning_window(now: datetime | None = None) -> bool:
    local = london_now(now)
    start = datetime.combine(local.date(), MORNING_START, tzinfo=LONDON)
    end = datetime.combine(local.date(), MORNING_END, tzinfo=LONDON)
    return start <= local < end


def stamp_is_success_for(stamp: Any, date: str) -> bool:
    if not isinstance(stamp, dict) or not stamp.get("ok"):
        return False
    if stamp.get("date") != date:
        return False
    timezone_name = stamp.get("timezone")
    return timezone_name in (None, "", "Europe/London")


def decide(
    *,
    trigger: str,
    now: datetime,
    already_done: bool,
    locked: bool,
    force: bool,
) -> str:
    """Return run, skip_locked, skip_done, or skip_window.

    ``force`` fetches again after a success and outside the morning window.
    It does not start a second fetch while one is already in progress.
    """

    if locked:
        return "skip_locked"
    if already_done and not force:
        return "skip_done"
    if trigger == "schedule" and not force and not in_morning_window(now):
        return "skip_window"
    return "run"
