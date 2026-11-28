import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import src.cogs.ark_metrics as metrics_cog
from src.ark_perf import ArkPerfLog
from src.game_metrics import LogParser, LogTail, backfill, ingest_file

BASE = datetime(2026, 11, 28, 14, 0, 0, tzinfo=timezone.utc).timestamp()
STARTED = '[{}][  0]Server: "Test Server" has successfully started!'


def stamp(offset):
    moment = datetime.fromtimestamp(BASE + offset, timezone.utc)
    return moment.strftime("%Y.%m.%d-%H.%M.%S:") + f"{moment.microsecond // 1000:03d}"


def line(offset, frame, text="LogTemp: something"):
    return f"[{stamp(offset)}][{frame % 1000:>3}]{text}"


def parse(lines, loading=False):
    parser = LogParser(loading=loading)
    for raw in lines:
        parser.feed(raw)
    return parser.flush(final=True)


class FpsEstimateTests(unittest.TestCase):
    def test_steady_30_fps(self):
        rows = parse([line(i * 5, i * 150) for i in range(12)])
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["fps_median"], 30.0)
        self.assertAlmostEqual(rows[0]["fps_min"], 30.0)
        self.assertEqual(rows[0]["fps_samples"], 11)

    def test_stall_shows_as_low_fps(self):
        rows = parse([line(i * 4, 100 + i) for i in range(10)])            # one frame every 4 s
        self.assertAlmostEqual(rows[0]["fps_median"], 0.25)

    def test_frame_counter_wraparound_is_handled(self):
        rows = parse([line(0, 990), line(5, 990 + 150)])                   # 990 -> 140
        self.assertAlmostEqual(rows[0]["fps_median"], 30.0)

    def test_gaps_that_cannot_be_resolved_are_skipped(self):
        rows = parse([line(0, 0), line(300, 123), line(600, 456)])         # 5-minute gaps: the counter wraps repeatedly
        self.assertEqual(rows[0]["fps_samples"], 0)
        self.assertIsNone(rows[0]["fps_median"])
        rows = parse([line(0, 0), line(0.5, 15)])                          # too close together to be reliable
        self.assertEqual(rows[0]["fps_samples"], 0)

    def test_startup_and_warmup_are_not_counted_but_normal_running_is(self):
        lines = ([line(i * 4, i) for i in range(5)] + [STARTED.format(stamp(20))]
                 + [line(24 + i * 5, 150 + i * 150) for i in range(5)]             # warm-up: still ignored
                 + [line(240 + i * 5, i * 150) for i in range(5)])                  # normal running
        rows = {r["minute_ts"]: r for r in parse(lines, loading=True)}
        warm = rows[int(BASE // 60) * 60]
        self.assertTrue(warm["loading"])
        self.assertIsNone(warm["fps_median"])
        running = rows[int((BASE + 240) // 60) * 60]
        self.assertFalse(running["loading"])
        self.assertEqual(running["fps_samples"], 4)
        self.assertAlmostEqual(running["fps_median"], 30.0)

    def test_the_started_line_itself_is_not_a_frame_rate_sample(self):
        rows = parse([line(0, 996), STARTED.format(stamp(4)), line(300, 0), line(305, 150)], loading=True)
        running = [r for r in rows if r["fps_samples"]]
        self.assertEqual(len(running), 1)
        self.assertEqual(running[0]["fps_samples"], 1)                           # only the 300 -> 305 pair

    def test_events_are_counted_without_keeping_text(self):
        rows = parse([
            line(0, 0, "ZombiBuff Horde Member Died"), line(0, 0, "ZombiBuff Horde Member Died"),
            line(10, 300, "2026.11.28_14.00.10: SecretPlayer [UniqueNetId:abc Platform:None] joined this ARK!"),
            line(20, 600, "2026.11.28_14.00.20: SecretPlayer [UniqueNetId:abc Platform:None] left this ARK!"),
            line(30, 900, "2026.11.28_14.00.30: World Save Complete. Took: 0.41"),
            line(40, 1200, "2026.11.28_14.00.40: World Save Complete. Took: 1.25"),
        ])
        row = rows[0]
        self.assertEqual((row["horde_deaths"], row["joins"], row["leaves"], row["save_ms_max"]), (2, 1, 1, 1250))
        self.assertNotIn("SecretPlayer", repr(rows))

    def test_flush_keeps_the_minute_still_being_written(self):
        parser = LogParser()
        for raw in (line(10, 0), line(70, 100), line(75, 250)):
            parser.feed(raw)
        done = parser.flush()
        self.assertEqual([r["minute_ts"] for r in done], [int(BASE // 60) * 60])
        self.assertEqual(len(parser.flush(final=True)), 1)

    def test_non_log_lines_are_ignored(self):
        self.assertEqual(parse(["", "garbage", "Log file open, 11/28/26"]), [])


def write(path, lines):
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class LogTailTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "ShooterGame.log"
        self.perf = ArkPerfLog(self.dir / "perf.sqlite3", 7, clock=lambda: BASE + 86400 * 100)

    def append(self, lines):
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(lines) + "\n")

    def rows(self):
        return self.perf._query("SELECT minute_ts, fps_median, loading FROM game_minutes ORDER BY minute_ts")

    def test_first_poll_starts_at_the_end_and_ignores_history(self):
        write(self.path, ["Log file open A"] + [line(i * 5, i * 150) for i in range(10)])
        tail = LogTail(self.path, self.perf)
        self.assertEqual(tail.poll(), 0)
        self.assertEqual(self.rows(), [])

    def test_new_lines_are_processed_and_finished_minutes_stored(self):
        write(self.path, ["Log file open A"])
        tail = LogTail(self.path, self.perf)
        tail.poll()
        self.append([line(i * 5, i * 150) for i in range(14)])             # spans 70 s: the first minute is finished
        self.assertEqual(tail.poll(), 1)
        (minute_ts, median, loading), = self.rows()
        self.assertAlmostEqual(median, 30.0)
        self.assertEqual(loading, 0)

    def test_partial_last_line_waits_for_its_newline(self):
        write(self.path, ["Log file open A"])
        tail = LogTail(self.path, self.perf)
        tail.poll()
        text = line(0, 0, "ZombiBuff Horde Member Died")
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(text[:30])
        tail.poll()
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(text[30:] + "\n" + line(90, 10) + "\n")
        tail.poll()
        self.assertEqual(self.perf._query("SELECT horde_deaths FROM game_minutes")[0][0], 1)

    def test_replaced_log_is_a_new_session_and_starts_in_loading_state(self):
        write(self.path, ["Log file open A"] + [line(i, i) for i in range(3)])
        tail = LogTail(self.path, self.perf)
        tail.poll()
        write(self.path, ["Log file open B different header"] + [line(200 + i * 4, i) for i in range(20)])   # server restarted
        tail.poll()
        self.assertTrue(tail.parser.loading)
        self.assertTrue(all(row[2] == 1 and row[1] is None for row in self.rows()))
        self.append([STARTED.format(stamp(300))] + [line(500 + i * 5, 150 + i * 150) for i in range(20)])
        tail.poll()
        self.assertFalse(tail.parser.loading)
        self.assertTrue(any(row[1] is not None and abs(row[1] - 30) < 0.5 for row in self.rows()))

    def test_growing_new_file_is_not_mistaken_for_a_replacement(self):
        write(self.path, ["Log file open A"])
        tail = LogTail(self.path, self.perf)
        tail.poll()
        self.append([line(i, i) for i in range(5)])
        tail.poll()
        before = tail.parser.loading
        self.append([line(10 + i, i) for i in range(5)])
        tail.poll()
        self.assertEqual(tail.parser.loading, before)

    def test_missing_file_is_harmless(self):
        tail = LogTail(self.dir / "nope.log", self.perf)
        self.assertEqual(tail.poll(), 0)


class BackfillTests(unittest.TestCase):
    def test_history_is_loaded_from_recent_logs_only(self):
        folder = Path(tempfile.mkdtemp())
        perf = ArkPerfLog(folder / "perf.sqlite3", 7, clock=lambda: BASE + 3600)
        recent = folder / "ShooterGame-backup-recent.log"
        old = folder / "ShooterGame-backup-old.log"
        for path in (recent, old):
            write(path, [STARTED.format(stamp(0))] + [line(200 + i * 5, i * 150) for i in range(30)])
        os.utime(old, (BASE - 30 * 86400, BASE - 30 * 86400))
        os.utime(recent, (BASE, BASE))
        stored = backfill(folder, perf, now=BASE + 3600, retention_seconds=7 * 86400)
        self.assertGreater(stored, 0)
        self.assertEqual(perf.game_minutes_count(), stored)
        self.assertAlmostEqual(perf.game_summary(24 * 365 * 10)["typical_fps"], 30.0)

    def test_ingest_file_applies_the_retention_cutoff(self):
        folder = Path(tempfile.mkdtemp())
        perf = ArkPerfLog(folder / "perf.sqlite3", 7, clock=lambda: BASE)
        path = folder / "ShooterGame.log"
        write(path, [line(i * 5, i * 150) for i in range(30)])
        self.assertEqual(ingest_file(path, perf, since_ts=BASE + 10_000), 0)


class CogSetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_cog_is_skipped_without_a_log_directory(self):
        bot = type("Bot", (), {"add_cog": AsyncMock()})()
        with patch.object(metrics_cog, "LOG_DIRECTORY", None):
            await metrics_cog.setup(bot)
        bot.add_cog.assert_not_awaited()

    async def test_cog_is_skipped_when_recording_is_off(self):
        bot = type("Bot", (), {"add_cog": AsyncMock()})()
        off = ArkPerfLog(Path(tempfile.mkdtemp()) / "x.sqlite3", 0)
        with patch.object(metrics_cog, "LOG_DIRECTORY", Path("/tmp")), patch.object(metrics_cog, "shared_perf_log", return_value=off):
            await metrics_cog.setup(bot)
        bot.add_cog.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
