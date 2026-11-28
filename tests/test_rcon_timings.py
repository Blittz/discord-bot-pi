import asyncio
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from src.ark_service import ArkRconService
from src.rcon_timings import RconTimings, format_hourly


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def tmp_db():
    folder = Path(tempfile.mkdtemp())
    return folder / "state" / "rcon-timings.sqlite3"


def rows(path):
    return sqlite3.connect(path).execute("SELECT op, wait_ms, run_ms, ok, error, players FROM rcon_timings ORDER BY ts").fetchall()


class StoreTests(unittest.TestCase):
    def test_records_and_summarises(self):
        clock = Clock()
        store = RconTimings(tmp_db(), 7, clock)
        for run in (100, 200, 300, 400, 10_000):
            clock.now += 10
            store.record("players", 0.0, run / 1000, True, players=1)
        clock.now += 10
        store.record("chat", 0.5, 20.0, False, "TimeoutError")
        stats = store.summary(24)
        self.assertEqual(stats["calls"], 6)
        self.assertEqual(stats["failures"], 1)
        self.assertEqual(stats["max_ms"], 20_000)
        self.assertEqual(stats["max_op"], "chat")
        self.assertEqual(stats["median_ms"], 350)
        self.assertGreaterEqual(stats["p95_ms"], 10_000)

    def test_summary_window_excludes_older_rows(self):
        clock = Clock()
        store = RconTimings(tmp_db(), 7, clock)
        store.record("chat", 0, 9.0, True)
        clock.now += 3 * 3600
        store.record("chat", 0, 0.1, True)
        self.assertEqual(store.summary(1)["calls"], 1)
        self.assertEqual(store.summary(24)["calls"], 2)

    def test_prune_removes_only_rows_older_than_retention(self):
        clock = Clock()
        path = tmp_db()
        store = RconTimings(path, 7, clock)
        store.record("chat", 0, 0.1, True)                  # t0
        clock.now += 6 * 86400
        store.record("chat", 0, 0.2, True)                  # day 6, inside the week
        clock.now += 2 * 86400                              # day 8: the first row is now > 7 days old
        removed = store.prune()
        self.assertEqual(removed, 1)
        self.assertEqual([r[2] for r in rows(path)], [200])

    def test_recording_prunes_automatically_once_an_hour(self):
        clock = Clock()
        path = tmp_db()
        store = RconTimings(path, 7, clock)
        store.record("chat", 0, 0.1, True)
        clock.now += 8 * 86400
        store.record("chat", 0, 0.2, True)                  # hourly prune runs on this write
        self.assertEqual([r[2] for r in rows(path)], [200])

    def test_reopening_prunes_old_rows(self):
        clock = Clock()
        path = tmp_db()
        RconTimings(path, 7, clock).record("chat", 0, 0.1, True)
        clock.now += 30 * 86400
        RconTimings(path, 7, clock)
        self.assertEqual(rows(path), [])

    def test_disabled_when_retention_is_zero(self):
        path = tmp_db()
        store = RconTimings(path, 0)
        store.record("chat", 0, 1.0, True)
        self.assertFalse(store.enabled)
        self.assertFalse(path.exists())
        self.assertIsNone(store.summary())

    def test_unwritable_location_never_raises(self):
        blocker = Path(tempfile.mkdtemp()) / "file"
        blocker.write_text("x")
        store = RconTimings(blocker / "sub" / "t.sqlite3", 7)      # parent is a file, so it cannot be created
        store.record("chat", 0, 1.0, True)
        self.assertFalse(store.available)
        self.assertIsNone(store.summary())

    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_database_file_is_private(self):
        path = tmp_db()
        RconTimings(path, 7)
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")

    def test_hourly_report_groups_calls(self):
        clock = Clock(1_800_000_000.0 - (1_800_000_000.0 % 3600))
        store = RconTimings(tmp_db(), 7, clock)
        store.record("players", 0, 0.5, True, players=0)
        clock.now += 60
        store.record("players", 0, 8.0, True, players=1)
        clock.now += 3600
        store.record("chat", 0, 20.0, False, "TimeoutError")
        report = store.hourly(24)
        self.assertEqual(len(report), 2)
        self.assertEqual((report[0]["calls"], report[0]["failures"], report[0]["max_ms"], report[0]["max_players"]), (2, 0, 8000, 1))
        self.assertEqual((report[1]["calls"], report[1]["failures"]), (1, 1))
        text = format_hourly(report)
        self.assertIn("20.0s", text)
        self.assertIn("8.0s", text)
        self.assertEqual(format_hourly([]), "No RCON timings recorded in that window.")

    def test_read_only_open_cannot_modify(self):
        path = tmp_db()
        RconTimings(path, 7).record("chat", 0, 0.1, True)
        reader = RconTimings(path, read_only=True)
        self.assertEqual(reader.summary(24)["calls"], 1)
        with self.assertRaises(sqlite3.OperationalError):
            reader._db.execute("DELETE FROM rcon_timings")


class ServiceTimingTests(unittest.IsolatedAsyncioTestCase):
    def make(self):
        path = tmp_db()
        return ArkRconService(password="hunter2-secret", timings=RconTimings(path, 7)), path

    async def test_successful_calls_are_recorded_with_player_counts(self):
        service, path = self.make()
        service._players_sync = lambda: ["a", "b"]
        service._player_snapshot_sync = lambda: {"id:1": "A"}
        service._chat_sync = lambda: "line"
        await service.players()
        await service.player_snapshot()
        await service.chat()
        got = rows(path)
        self.assertEqual([(r[0], r[3], r[4], r[5]) for r in got],
                         [("players", 1, None, 2), ("player_snapshot", 1, None, 1), ("chat", 1, None, None)])

    async def test_failure_is_recorded_by_class_name_and_still_raises(self):
        service, path = self.make()

        def boom():
            raise TimeoutError("secret detail that must not be stored")
        service._chat_sync = boom
        with self.assertRaises(TimeoutError):
            await service.chat()
        op, _wait, _run, ok, error, players = rows(path)[0]
        self.assertEqual((op, ok, error, players), ("chat", 0, "TimeoutError", None))

    async def test_wait_and_run_are_measured_separately(self):
        service, path = self.make()
        service._chat_sync = lambda: time.sleep(0.25) or "x"
        await asyncio.gather(service.chat(), service.chat())
        first, second = rows(path)
        self.assertGreaterEqual(first[2], 200)             # ran about 250 ms
        self.assertLess(first[1], 100)                     # first call did not wait
        self.assertGreaterEqual(second[1], 200)            # second waited for the first

    async def test_nothing_sensitive_is_stored(self):
        service, path = self.make()
        sent = []
        service._server_chat_sync = lambda text: sent.append(text)
        await service.server_chat("a very private chat message from Someone")
        raw = Path(path).read_bytes()
        for forbidden in (b"hunter2-secret", b"private chat", b"Someone"):
            self.assertNotIn(forbidden, raw)
        self.assertEqual(rows(path)[0][0], "server_chat")

    async def test_service_works_without_a_timing_log(self):
        service = ArkRconService(password="x")
        service._players_sync = lambda: ["a"]
        self.assertEqual(await service.players(), ["a"])

    async def test_broken_timing_log_does_not_break_rcon(self):
        service, _path = self.make()
        service._players_sync = lambda: ["a"]
        service.timings._db = SimpleNamespace(execute=lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("x")), commit=lambda: None)
        self.assertEqual(await service.players(), ["a"])


if __name__ == "__main__":
    unittest.main()
