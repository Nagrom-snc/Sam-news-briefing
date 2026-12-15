#!/usr/bin/env python3
"""Run the latest-news fetch once per Europe/London day.

This repo has no long-running program. Opening the briefing locally means
running this script (the default ``--trigger open``). The 09:00 run is
``.github/workflows/daily-fetch.yml``, which calls ``--trigger schedule``.

A successful run earlier today, in Europe/London, skips another automatic
fetch. ``python3 fetcher/fetch_latest.py`` is unchanged and always fetches.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fetcher.fetch_latest import DEFAULT_JSON_OUT, DEFAULT_LIST_OUT  # noqa: E402
from fetcher.schedule import (  # noqa: E402
    decide,
    london_date,
    london_now,
    stamp_is_success_for,
)

TRACKED_STAMP = REPO_ROOT / "data" / "latest" / "last_success.json"
LOCAL_STAMP = REPO_ROOT / "data" / "latest" / "last_success.local.json"
LOCK_PATH = REPO_ROOT / "data" / "latest" / ".fetch.lock"
FETCH_DIR = REPO_ROOT / "data" / "fetches"
FetchMain = Callable[[list[str]], int]

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl
    fcntl = None  # type: ignore[assignment]


class FetchLock:
    """Exclusive lock held for the duration of one fetch.

    ``flock`` is released when this process exits, including a crash, so a
    dead run does not block the next one. The lock file is gitignored.
    """

    def __init__(self, path: Path):
        self.path = path
        self._fh = None
        self._held = False

    def acquire(self) -> bool:
        if fcntl is None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps({"pid": os.getpid()}))
        fh.flush()
        self._fh = fh
        self._held = True
        return True

    def release(self) -> None:
        if not self._held or self._fh is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            self._fh.close()
            self._fh = None
            self._held = False


def load_stamp(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def refresh_origin_main(repo_root: Path = REPO_ROOT) -> None:
    """Update the origin/main ref so on-open can see today's Actions stamp.

    Does not merge, rebase, or push. A failure (offline, no origin) leaves the
    decision to the stamps already on disk.
    """

    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    try:
        subprocess.run(
            ["git", "fetch", "--no-tags", "origin", "main"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return


def read_origin_stamp(repo_root: Path = REPO_ROOT) -> dict[str, Any] | None:
    """Read ``origin/main``'s success stamp. Call ``refresh_origin_main`` first to update it."""

    try:
        result = subprocess.run(
            ["git", "show", "origin/main:data/latest/last_success.json"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def display_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path)


def story_count_of(path: Path) -> int | None:
    payload = load_stamp(path)
    if payload is None:
        return None
    count = payload.get("story_count")
    return count if isinstance(count, int) else None


def write_stamp(path: Path, stamp: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(stamp, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def default_fetch_main(argv: list[str]) -> int:
    from fetcher.fetch_latest import main

    return main(argv)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Fetch latest headlines once per Europe/London day. "
            "The default (open) is the on-open hook: run it when you open the briefing locally."
        )
    )
    parser.add_argument(
        "--trigger",
        choices=("open", "schedule"),
        default="open",
        help="open: local on-open hook. schedule: the 09:00 Europe/London Actions job.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Fetch even if today's Europe/London run already succeeded, and outside the 09:00 window.",
    )
    parser.add_argument("--stamp", type=Path, default=TRACKED_STAMP)
    parser.add_argument("--local-stamp", type=Path, default=LOCAL_STAMP)
    parser.add_argument("--lock-file", type=Path, default=LOCK_PATH)
    parser.add_argument("--fetch-dir", type=Path, default=FETCH_DIR)
    parser.add_argument("--latest-json", type=Path, default=DEFAULT_JSON_OUT)
    parser.add_argument("--latest-list", type=Path, default=DEFAULT_LIST_OUT)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    return parser


def already_succeeded(args: argparse.Namespace, date: str, *, include_origin: bool) -> bool:
    stamps = [load_stamp(args.stamp), load_stamp(args.local_stamp)]
    if include_origin and args.trigger == "open":
        stamps.append(read_origin_stamp(args.repo_root))
    return any(stamp_is_success_for(stamp, date) for stamp in stamps)


def output_paths(args: argparse.Namespace, date: str) -> tuple[Path, Path]:
    if args.trigger == "schedule":
        return args.fetch_dir / f"{date}.json", args.fetch_dir / f"{date}_urls.txt"
    return args.latest_json, args.latest_list


def copy_latest(json_out: Path, list_out: Path, latest_json: Path, latest_list: Path) -> None:
    if json_out.resolve() == latest_json.resolve():
        return
    if not json_out.is_file() or not list_out.is_file():
        return
    latest_json.parent.mkdir(parents=True, exist_ok=True)
    latest_list.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(json_out, latest_json)
    shutil.copyfile(list_out, latest_list)


def explain(code: str, now: datetime) -> str:
    local = london_now(now)
    clock = local.strftime("%Y-%m-%d %H:%M %Z")
    if code == "skip_window":
        return f"{clock} is outside 09:00–11:00 Europe/London; not fetching."
    if code == "skip_done":
        return f"Fetch already succeeded on {local.date().isoformat()} (Europe/London); not fetching again."
    if code == "skip_locked":
        return "A fetch is already in progress; not starting another."
    return clock


def run(
    argv: list[str] | None = None,
    *,
    now: datetime | None = None,
    fetch_main: FetchMain | None = None,
    include_origin: bool = True,
    lock_factory: type[FetchLock] = FetchLock,
) -> str:
    """Return a single status line: ``ran <date>``, ``skipped …``, or ``failed``."""

    args = build_parser().parse_args(argv)
    moment = now if now is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    fetch = fetch_main or default_fetch_main
    date = london_date(moment)
    if include_origin and args.trigger == "open":
        refresh_origin_main(args.repo_root)

    early = decide(
        trigger=args.trigger,
        now=moment,
        already_done=already_succeeded(args, date, include_origin=include_origin),
        locked=False,
        force=args.force,
    )
    if early != "run":
        print(explain(early, moment), file=sys.stderr)
        return _status_line(early, date)

    lock = lock_factory(args.lock_file)
    if not lock.acquire():
        print(explain("skip_locked", moment), file=sys.stderr)
        return _status_line("skip_locked", date)
    try:
        if already_succeeded(args, date, include_origin=include_origin) and not args.force:
            print(explain("skip_done", moment), file=sys.stderr)
            return _status_line("skip_done", date)
        json_out, list_out = output_paths(args, date)
        code = fetch(["--out", str(json_out), "--list-out", str(list_out)])
        if code != 0:
            print("Fetch failed; today's automatic run is not marked successful.", file=sys.stderr)
            return "failed"
        copy_latest(json_out, list_out, args.latest_json, args.latest_list)
        local = london_now(moment)
        stamp = {
            "ok": True,
            "timezone": "Europe/London",
            "date": date,
            "finished_at": moment.astimezone(timezone.utc).replace(microsecond=0).isoformat(),
            "finished_at_london": local.replace(microsecond=0).isoformat(),
            "trigger": args.trigger,
            "story_count": story_count_of(json_out),
            "json_out": display_path(json_out, args.repo_root),
            "list_out": display_path(list_out, args.repo_root),
        }
        write_stamp(args.stamp if args.trigger == "schedule" else args.local_stamp, stamp)
        print(
            f"Automatic fetch succeeded for {date} ({args.trigger}); "
            f"wrote {stamp['json_out']}",
            file=sys.stderr,
        )
        return f"ran {date}"
    finally:
        lock.release()


def _status_line(code: str, date: str) -> str:
    if code == "skip_done":
        return "skipped done"
    if code == "skip_window":
        return "skipped window"
    if code == "skip_locked":
        return "skipped locked"
    if code == "run":
        return f"ran {date}"
    return "failed"


def cli(argv: list[str] | None = None) -> int:
    status = run(argv)
    print(status)
    return 1 if status == "failed" else 0


if __name__ == "__main__":
    sys.exit(cli())
