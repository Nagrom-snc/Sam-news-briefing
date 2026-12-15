#!/usr/bin/env python3
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import textwrap
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fetcher.auto_fetch import FetchLock, run  # noqa: E402
from fetcher.schedule import decide, in_morning_window, london_date  # noqa: E402


def at(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


class DecideTests(unittest.TestCase):
    def test_gmt_nine_utc_runs_and_eight_utc_does_not(self) -> None:
        nine = at("2026-01-15T09:00:00+00:00")
        eight = at("2026-01-15T08:00:00+00:00")
        self.assertEqual(self.schedule(nine), "run")
        self.assertEqual(self.schedule(eight), "skip_window")
        self.assertTrue(in_morning_window(nine))
        self.assertFalse(in_morning_window(eight))

    def test_bst_eight_utc_is_nine_london(self) -> None:
        slot = at("2026-07-15T08:00:00+00:00")
        too_early = at("2026-07-15T07:59:00+00:00")
        self.assertEqual(self.schedule(slot), "run")
        self.assertEqual(self.schedule(too_early), "skip_window")
        self.assertEqual(london_date(slot), "2026-07-15")

    def test_bst_nine_utc_retries_only_if_morning_missed(self) -> None:
        slot = at("2026-07-15T09:00:00+00:00")
        self.assertEqual(self.schedule(slot, already_done=False), "run")
        self.assertEqual(self.schedule(slot, already_done=True), "skip_done")

    def test_window_closes_at_eleven_london(self) -> None:
        self.assertEqual(self.schedule(at("2026-01-15T10:59:00+00:00")), "run")
        self.assertEqual(self.schedule(at("2026-01-15T11:00:00+00:00")), "skip_window")
        self.assertEqual(self.schedule(at("2026-07-15T09:59:00+00:00")), "run")
        self.assertEqual(self.schedule(at("2026-07-15T10:00:00+00:00")), "skip_window")

    def test_dst_transition_mornings(self) -> None:
        # 2026-03-29: clocks spring forward at 01:00 UTC. 08:00 UTC is 09:00 BST.
        self.assertEqual(self.schedule(at("2026-03-29T08:00:00+00:00")), "run")
        self.assertEqual(self.schedule(at("2026-03-29T09:00:00+00:00"), already_done=True), "skip_done")
        # 2026-10-25: clocks fall back at 01:00 UTC. By 09:00 the UK is on GMT.
        self.assertEqual(self.schedule(at("2026-10-25T08:00:00+00:00")), "skip_window")
        self.assertEqual(self.schedule(at("2026-10-25T09:00:00+00:00")), "run")

    def test_open_ignores_the_morning_window(self) -> None:
        afternoon = at("2026-12-15T15:00:00+00:00")
        self.assertEqual(
            decide(trigger="open", now=afternoon, already_done=False, locked=False, force=False),
            "run",
        )
        self.assertEqual(
            decide(trigger="open", now=afternoon, already_done=True, locked=False, force=False),
            "skip_done",
        )

    def test_force_does_not_override_an_in_progress_lock(self) -> None:
        now = at("2026-01-15T09:00:00+00:00")
        self.assertEqual(
            decide(trigger="schedule", now=now, already_done=True, locked=True, force=True),
            "skip_locked",
        )

    def test_force_runs_again_after_success(self) -> None:
        now = at("2026-01-15T15:00:00+00:00")
        self.assertEqual(
            decide(trigger="schedule", now=now, already_done=True, locked=False, force=True),
            "run",
        )

    def schedule(self, now: datetime, already_done: bool = False) -> str:
        return decide(
            trigger="schedule",
            now=now,
            already_done=already_done,
            locked=False,
            force=False,
        )


class AutoFetchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.stamp = self.tmp / "last_success.json"
        self.local_stamp = self.tmp / "last_success.local.json"
        self.lock_file = self.tmp / ".fetch.lock"
        self.fetch_dir = self.tmp / "fetches"
        self.latest_json = self.tmp / "latest.json"
        self.latest_list = self.tmp / "latest_urls.txt"
        self.calls: list[list[str]] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def fetch_ok(self, argv: list[str]) -> int:
        self.calls.append(argv)
        out = Path(argv[argv.index("--out") + 1])
        listing = Path(argv[argv.index("--list-out") + 1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps({"story_count": 2, "generated_at": "2026-01-15T09:00:00+00:00"}) + "\n",
            encoding="utf-8",
        )
        listing.write_text("https://example.com/a\n", encoding="utf-8")
        return 0

    def fetch_fail(self, argv: list[str]) -> int:
        self.calls.append(argv)
        return 1

    def common(self) -> list[str]:
        return [
            "--stamp",
            str(self.stamp),
            "--local-stamp",
            str(self.local_stamp),
            "--lock-file",
            str(self.lock_file),
            "--fetch-dir",
            str(self.fetch_dir),
            "--latest-json",
            str(self.latest_json),
            "--latest-list",
            str(self.latest_list),
            "--repo-root",
            str(self.tmp),
        ]

    def execute(self, trigger: str, now: datetime, fetch=None, extra: list[str] | None = None) -> str:
        argv = ["--trigger", trigger, *self.common(), *(extra or [])]
        return run(
            argv,
            now=now,
            fetch_main=fetch or self.fetch_ok,
            include_origin=False,
        )

    def test_schedule_writes_dated_intake_and_tracked_stamp(self) -> None:
        status = self.execute("schedule", at("2026-01-15T09:00:00+00:00"))
        self.assertEqual(status, "ran 2026-01-15")
        self.assertTrue((self.fetch_dir / "2026-01-15.json").is_file())
        self.assertTrue((self.fetch_dir / "2026-01-15_urls.txt").is_file())
        self.assertEqual(json.loads(self.latest_json.read_text())["story_count"], 2)
        stamp = json.loads(self.stamp.read_text())
        self.assertEqual(stamp["date"], "2026-01-15")
        self.assertEqual(stamp["timezone"], "Europe/London")
        self.assertTrue(stamp["ok"])
        self.assertEqual(stamp["trigger"], "schedule")
        self.assertFalse(self.local_stamp.exists())

    def test_second_schedule_same_london_day_does_not_fetch(self) -> None:
        now = at("2026-07-15T08:00:00+00:00")
        self.assertEqual(self.execute("schedule", now), "ran 2026-07-15")
        self.calls.clear()
        status = self.execute("schedule", at("2026-07-15T09:00:00+00:00"))
        self.assertEqual(status, "skipped done")
        self.assertEqual(self.calls, [])

    def test_winter_eight_utc_does_not_fetch(self) -> None:
        status = self.execute("schedule", at("2026-01-15T08:00:00+00:00"))
        self.assertEqual(status, "skipped window")
        self.assertEqual(self.calls, [])
        self.assertFalse(self.stamp.exists())

    def test_failed_fetch_is_not_stamped(self) -> None:
        status = self.execute("schedule", at("2026-01-15T09:00:00+00:00"), fetch=self.fetch_fail)
        self.assertEqual(status, "failed")
        self.assertFalse(self.stamp.exists())

    def test_open_skips_when_tracked_stamp_says_today(self) -> None:
        self.stamp.write_text(
            json.dumps({"ok": True, "timezone": "Europe/London", "date": "2026-12-15", "trigger": "schedule"}),
            encoding="utf-8",
        )
        status = self.execute("open", at("2026-12-15T15:30:00+00:00"))
        self.assertEqual(status, "skipped done")
        self.assertEqual(self.calls, [])

    def test_open_writes_local_stamp_and_refreshes_latest(self) -> None:
        status = self.execute("open", at("2026-12-15T08:15:00+00:00"))
        self.assertEqual(status, "ran 2026-12-15")
        self.assertFalse(self.stamp.exists())
        stamp = json.loads(self.local_stamp.read_text())
        self.assertEqual(stamp["trigger"], "open")
        self.assertEqual(stamp["date"], "2026-12-15")
        self.assertTrue(self.latest_json.is_file())
        self.assertEqual(self.execute("open", at("2026-12-15T18:00:00+00:00")), "skipped done")

    def test_open_after_london_midnight_is_a_new_day(self) -> None:
        self.local_stamp.write_text(
            json.dumps({"ok": True, "timezone": "Europe/London", "date": "2026-07-15"}),
            encoding="utf-8",
        )
        # 23:30 UTC is 00:30 the next day in London during BST.
        status = self.execute("open", at("2026-07-15T23:30:00+00:00"))
        self.assertEqual(status, "ran 2026-07-16")
        self.assertEqual(json.loads(self.local_stamp.read_text())["date"], "2026-07-16")

    def test_non_london_stamp_does_not_block_open(self) -> None:
        self.stamp.write_text(
            json.dumps({"ok": True, "timezone": "Asia/Hong_Kong", "date": "2026-12-15"}),
            encoding="utf-8",
        )
        status = self.execute("open", at("2026-12-15T12:00:00+00:00"))
        self.assertEqual(status, "ran 2026-12-15")

    def test_broken_stamp_does_not_count_as_success(self) -> None:
        self.stamp.write_text("{", encoding="utf-8")
        status = self.execute("open", at("2026-12-15T12:00:00+00:00"))
        self.assertEqual(status, "ran 2026-12-15")

    def test_open_fetches_origin_and_skips_when_that_stamp_is_today(self) -> None:
        stamp = {"ok": True, "timezone": "Europe/London", "date": "2026-12-15", "trigger": "schedule"}
        with (
            mock.patch("fetcher.auto_fetch.refresh_origin_main") as refresh,
            mock.patch("fetcher.auto_fetch.read_origin_stamp", return_value=stamp),
        ):
            status = run(
                ["--trigger", "open", *self.common()],
                now=at("2026-12-15T16:00:00+00:00"),
                fetch_main=self.fetch_ok,
                include_origin=True,
            )
        refresh.assert_called_once()
        self.assertEqual(status, "skipped done")
        self.assertEqual(self.calls, [])

    def test_schedule_does_not_contact_origin(self) -> None:
        with mock.patch("fetcher.auto_fetch.refresh_origin_main") as refresh:
            status = run(
                ["--trigger", "schedule", *self.common()],
                now=at("2026-01-15T08:00:00+00:00"),
                fetch_main=self.fetch_ok,
                include_origin=True,
            )
        refresh.assert_not_called()
        self.assertEqual(status, "skipped window")

    def test_denied_lock_skips_without_fetching(self) -> None:
        class Denied(FetchLock):
            def acquire(self) -> bool:
                return False

        status = run(
            ["--trigger", "open", *self.common()],
            now=at("2026-12-15T12:00:00+00:00"),
            fetch_main=self.fetch_ok,
            include_origin=False,
            lock_factory=Denied,
        )
        self.assertEqual(status, "skipped locked")
        self.assertEqual(self.calls, [])

    def test_lock_released_when_fetch_raises(self) -> None:
        def boom(argv: list[str]) -> int:
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            self.execute("open", at("2026-12-15T12:00:00+00:00"), fetch=boom)
        self.assertFalse(self.local_stamp.exists())
        again = FetchLock(self.lock_file)
        self.assertTrue(again.acquire())
        again.release()


class FetchLockTests(unittest.TestCase):
    def test_second_process_does_not_acquire(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".fetch.lock"
            lock = FetchLock(path)
            self.assertTrue(lock.acquire())
            try:
                proc = subprocess.run(
                    [sys.executable, "-c", self._probe(path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 2, proc.stderr)
            finally:
                lock.release()
            proc = subprocess.run(
                [sys.executable, "-c", self._probe(path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def _probe(self, path: Path) -> str:
        return textwrap.dedent(
            f"""
            import sys
            from pathlib import Path
            sys.path.insert(0, {str(ROOT)!r})
            from fetcher.auto_fetch import FetchLock
            lock = FetchLock(Path({str(path)!r}))
            ok = lock.acquire()
            if ok:
                lock.release()
            raise SystemExit(0 if ok else 2)
            """
        )


if __name__ == "__main__":
    unittest.main()
