import asyncio
import os
import socket
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from src.ark_perf import ArkPerfLog, STALL_FPS, format_hourly
from src.ark_service import ArkRconService, SourceRconClient


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def tmp_db():
    return Path(tempfile.mkdtemp()) / "state" / "ark-performance.sqlite3"


def calls(path):
    return sqlite3.connect(path).execute(
        "SELECT op, wait_ms, run_ms, ok, error, players, connect_ms, auth_ms, command_ms, stage FROM rcon_calls ORDER BY ts").fetchall()


def minute(ts, median=30.0, low=29.0, horde=0, loading=False, samples=5):
    return {"minute_ts": int(ts // 60) * 60, "lines": 20, "fps_samples": samples, "fps_median": median, "fps_min": low,
            "horde_deaths": horde, "save_ms_max": None, "joins": 0, "leaves": 0, "loading": loading}


class RconTableTests(unittest.TestCase):
    def test_records_and_summarises(self):
        clock = Clock()
        store = ArkPerfLog(tmp_db(), 7, clock)
        for run in (100, 200, 300, 400, 10_000):
            clock.now += 10
            store.record("players", 0.0, run / 1000, True, players=1)
        clock.now += 10
        store.record("chat", 0.5, 20.0, False, "TimeoutError")
        stats = store.rcon_summary(24)
        self.assertEqual((stats["calls"], stats["failures"], stats["max_ms"], stats["max_op"]), (6, 1, 20_000, "chat"))
        self.assertEqual(stats["median_ms"], 350)
        self.assertGreaterEqual(stats["p95_ms"], 10_000)

    def test_phases_and_failure_stage_are_stored(self):
        path = tmp_db()
        store = ArkPerfLog(path, 7)
        store.record("players", 0, 0.7, True, phases={"connect": 0.01, "auth": 0.02, "command": 0.6, "stage": "command"})
        store.record("chat", 0, 20.0, False, "TimeoutError", phases={"connect": 0.01, "stage": "auth"})
        ok, failed = calls(path)
        self.assertEqual((ok[6], ok[7], ok[8], ok[9]), (10, 20, 600, None))      # stage only kept for failures
        self.assertEqual((failed[3], failed[4], failed[9]), (0, "TimeoutError", "auth"))
        stats = store.rcon_summary(24)
        self.assertEqual((stats["connect_median_ms"], stats["auth_median_ms"], stats["command_median_ms"]), (10, 20, 600))

    def test_window_excludes_older_rows(self):
        clock = Clock()
        store = ArkPerfLog(tmp_db(), 7, clock)
        store.record("chat", 0, 9.0, True)
        clock.now += 3 * 3600
        store.record("chat", 0, 0.1, True)
        self.assertEqual(store.rcon_summary(1)["calls"], 1)
        self.assertEqual(store.rcon_summary(24)["calls"], 2)

    def test_slowest_calls(self):
        store = ArkPerfLog(tmp_db(), 7, Clock())
        for run in (0.5, 18.0, 2.0):
            store.record("players", 0, run, True)
        self.assertEqual([row[3] for row in store.slowest_calls(24, 2)], [18_000, 2_000])


class GameTableTests(unittest.TestCase):
    def test_rows_are_stored_idempotently_and_summarised(self):
        clock = Clock(1_800_000_600.0)
        store = ArkPerfLog(tmp_db(), 7, clock)
        rows = [minute(clock.now - 600), minute(clock.now - 540, median=0.5, low=0.1, horde=12),
                minute(clock.now - 480, median=30.1), minute(clock.now - 420, loading=True, median=None, low=None, samples=0)]
        store.record_game_minutes(rows)
        store.record_game_minutes(rows)                     # re-ingesting the same minutes must not duplicate
        self.assertEqual(store.game_minutes_count(), 4)
        summary = store.game_summary(24)
        self.assertEqual(summary["minutes"], 3)             # the startup minute is excluded
        self.assertEqual((summary["worst_fps"], summary["stalled_minutes"], summary["stalled_with_horde"]), (0.1, 1, 1))
        self.assertAlmostEqual(summary["typical_fps"], 30.0)

    def test_recent_fps_and_stalled_listing(self):
        clock = Clock(1_800_000_600.0)
        store = ArkPerfLog(tmp_db(), 7, clock)
        store.record_game_minutes([minute(clock.now - 3600, median=30.0), minute(clock.now - 120, median=2.0, low=0.5),
                                   minute(clock.now - 60, median=4.0, low=1.0)])
        self.assertAlmostEqual(store.recent_fps(5), 3.0)
        self.assertLess(store.recent_fps(5), STALL_FPS)
        self.assertEqual(len(store.stalled_minutes(24)), 2)
        self.assertIsNone(ArkPerfLog(tmp_db(), 7, clock).recent_fps(5))

    def test_hourly_report_merges_rcon_and_game_data(self):
        base = 1_800_000_000.0 - (1_800_000_000.0 % 3600)
        clock = Clock(base)
        store = ArkPerfLog(tmp_db(), 7, clock)
        store.record("players", 0, 0.5, True, players=0)
        clock.now += 60
        store.record("players", 0, 8.0, True, players=1)
        store.record_game_minutes([minute(base + 120, median=1.0, low=0.2, horde=30), minute(base + 180, median=30.0)])
        clock.now += 3600
        store.record("chat", 0, 20.0, False, "TimeoutError")
        report = store.hourly(24)
        self.assertEqual(len(report), 2)
        first = report[0]
        self.assertEqual((first["calls"], first["failures"], first["max_ms"], first["max_players"]), (2, 0, 8000, 1))
        self.assertEqual((first["stalled_minutes"], first["horde_deaths"], first["fps_min"]), (1, 30, 0.2))
        self.assertEqual((report[1]["calls"], report[1]["failures"], report[1]["fps_median"]), (1, 1, None))
        text = format_hourly(report)
        for expected in ("8.0s", "20.0s", "0.2"):
            self.assertIn(expected, text)
        self.assertEqual(format_hourly([]), "No performance data recorded in that window.")


class RetentionAndSafetyTests(unittest.TestCase):
    def test_prune_removes_only_rows_older_than_retention_in_both_tables(self):
        clock = Clock()
        path = tmp_db()
        store = ArkPerfLog(path, 7, clock)
        store.record("chat", 0, 0.1, True)
        store.record_game_minutes([minute(clock.now)])
        clock.now += 6 * 86400
        store.record("chat", 0, 0.2, True)
        store.record_game_minutes([minute(clock.now)])
        clock.now += 2 * 86400                              # day 8: the first rows are now more than 7 days old
        self.assertEqual(store.prune(), 2)
        self.assertEqual([row[2] for row in calls(path)], [200])
        self.assertEqual(store.game_minutes_count(), 1)

    def test_recording_prunes_automatically_once_an_hour(self):
        clock = Clock()
        path = tmp_db()
        store = ArkPerfLog(path, 7, clock)
        store.record("chat", 0, 0.1, True)
        clock.now += 8 * 86400
        store.record("chat", 0, 0.2, True)
        self.assertEqual([row[2] for row in calls(path)], [200])

    def test_reopening_prunes_old_rows(self):
        clock = Clock()
        path = tmp_db()
        ArkPerfLog(path, 7, clock).record("chat", 0, 0.1, True)
        clock.now += 30 * 86400
        ArkPerfLog(path, 7, clock)
        self.assertEqual(calls(path), [])

    def test_disabled_when_retention_is_zero(self):
        path = tmp_db()
        store = ArkPerfLog(path, 0)
        store.record("chat", 0, 1.0, True)
        store.record_game_minutes([minute(1_800_000_000)])
        self.assertFalse(store.enabled)
        self.assertFalse(path.exists())
        self.assertIsNone(store.rcon_summary())
        self.assertIsNone(store.game_summary())

    def test_unwritable_location_never_raises(self):
        blocker = Path(tempfile.mkdtemp()) / "file"
        blocker.write_text("x")
        store = ArkPerfLog(blocker / "sub" / "t.sqlite3", 7)
        store.record("chat", 0, 1.0, True)
        store.record_game_minutes([minute(1_800_000_000)])
        self.assertFalse(store.available)
        self.assertIsNone(store.rcon_summary())
        self.assertEqual(store.game_minutes_count(), 0)

    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_database_file_is_private(self):
        path = tmp_db()
        ArkPerfLog(path, 7)
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")

    def test_read_only_open_cannot_modify(self):
        path = tmp_db()
        ArkPerfLog(path, 7).record("chat", 0, 0.1, True)
        reader = ArkPerfLog(path, read_only=True)
        self.assertEqual(reader.rcon_summary(24)["calls"], 1)
        with self.assertRaises(sqlite3.OperationalError):
            reader._db.execute("DELETE FROM rcon_calls")

    def test_no_text_columns_for_chat_or_names(self):
        columns = {row[1] for table in ("rcon_calls", "game_minutes")
                   for row in sqlite3.connect(ArkPerfLog(tmp_db(), 7).path).execute(f"PRAGMA table_info({table})")}
        for forbidden in ("message", "text", "name", "player", "ip", "host", "password"):
            self.assertFalse([c for c in columns if c == forbidden], forbidden)


class ServiceTimingTests(unittest.IsolatedAsyncioTestCase):
    def make(self):
        path = tmp_db()
        return ArkRconService(password="hunter2-secret", perf=ArkPerfLog(path, 7)), path

    async def test_successful_calls_are_recorded_with_player_counts(self):
        service, path = self.make()
        service._players_sync = lambda: ["a", "b"]
        service._player_snapshot_sync = lambda: {"id:1": "A"}
        service._chat_sync = lambda: "line"
        await service.players()
        await service.player_snapshot()
        await service.chat()
        self.assertEqual([(r[0], r[3], r[4], r[5]) for r in calls(path)],
                         [("players", 1, None, 2), ("player_snapshot", 1, None, 1), ("chat", 1, None, None)])

    async def test_failure_is_recorded_by_class_name_and_still_raises(self):
        service, path = self.make()

        def boom():
            service._phases["stage"] = "auth"
            raise TimeoutError("secret detail that must not be stored")
        service._chat_sync = boom
        with self.assertRaises(TimeoutError):
            await service.chat()
        row = calls(path)[0]
        self.assertEqual((row[0], row[3], row[4], row[9]), ("chat", 0, "TimeoutError", "auth"))

    async def test_wait_and_run_are_measured_separately(self):
        service, path = self.make()
        service._chat_sync = lambda: time.sleep(0.25) or "x"
        await asyncio.gather(service.chat(), service.chat())
        first, second = calls(path)
        self.assertGreaterEqual(first[2], 200)
        self.assertLess(first[1], 100)
        self.assertGreaterEqual(second[1], 200)

    async def test_phases_written_by_the_client_reach_the_log(self):
        service, path = self.make()

        def fake():
            service._phases.update({"connect": 0.004, "auth": 0.006, "command": 0.55, "stage": "command"})
            return ["a"]
        service._players_sync = fake
        await service.players()
        row = calls(path)[0]
        self.assertEqual((row[6], row[7], row[8]), (4, 6, 550))

    async def test_nothing_sensitive_is_stored(self):
        service, path = self.make()
        service._server_chat_sync = lambda text: None
        await service.server_chat("a very private chat message from Someone")
        raw = Path(path).read_bytes()
        for forbidden in (b"hunter2-secret", b"private chat", b"Someone"):
            self.assertNotIn(forbidden, raw)
        self.assertEqual(calls(path)[0][0], "server_chat")

    async def test_service_works_without_a_log(self):
        service = ArkRconService(password="x")
        service._players_sync = lambda: ["a"]
        self.assertEqual(await service.players(), ["a"])

    async def test_broken_log_does_not_break_rcon(self):
        service, _path = self.make()
        service._players_sync = lambda: ["a"]
        service.perf._db = SimpleNamespace(execute=lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("x")), commit=lambda: None)
        self.assertEqual(await service.players(), ["a"])


# ---- real client phases against a tiny local RCON server ----

def _recv_exact(conn, size):
    data = b""
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            raise ConnectionError
        data += chunk
    return data


def _read_packet(conn):
    length = struct.unpack("<i", _recv_exact(conn, 4))[0]
    payload = _recv_exact(conn, length)
    request_id, packet_type = struct.unpack("<ii", payload[:8])
    return request_id, packet_type


def _write_packet(conn, request_id, packet_type, body=""):
    payload = struct.pack("<ii", request_id, packet_type) + body.encode() + b"\0\0"
    conn.sendall(struct.pack("<i", len(payload)) + payload)


def serve_once(handler):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)

    def run():
        try:
            conn, _ = server.accept()
            handler(conn)
            conn.close()
        except OSError:
            pass
        finally:
            server.close()
    threading.Thread(target=run, daemon=True).start()
    return server.getsockname()[1]


class ClientPhaseTests(unittest.TestCase):
    def test_phases_are_measured_for_a_normal_exchange(self):
        def handler(conn):
            request_id, _ = _read_packet(conn)
            time.sleep(0.15)                                     # slow login
            _write_packet(conn, request_id, 2)
            request_id, _ = _read_packet(conn)
            _write_packet(conn, request_id, 0, "No Players Connected")
            time.sleep(1.0)
        port = serve_once(handler)
        phases = {}
        with SourceRconClient("127.0.0.1", port, "pw", 5.0, phases=phases) as client:
            client.run("ListPlayers")
        self.assertGreaterEqual(phases["auth"], 0.12)
        self.assertLess(phases["connect"], 0.1)
        self.assertGreaterEqual(phases["command"], 0.4)           # includes the 0.5 s end-of-response wait
        self.assertEqual(phases["stage"], "command")

    def test_stall_during_login_is_attributed_to_auth(self):
        def handler(conn):
            _read_packet(conn)
            time.sleep(1.0)                                      # never answers the login in time
        port = serve_once(handler)
        phases = {}
        with self.assertRaises(OSError):
            SourceRconClient("127.0.0.1", port, "pw", 0.3, phases=phases)
        self.assertEqual(phases["stage"], "auth")
        self.assertIn("connect", phases)
        self.assertNotIn("auth", phases)

    def test_refused_connection_is_attributed_to_connect(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()                                            # nothing listens on this port any more
        phases = {}
        with self.assertRaises(OSError):
            SourceRconClient("127.0.0.1", port, "pw", 0.5, phases=phases)
        self.assertEqual(phases["stage"], "connect")

    def test_phases_argument_is_optional(self):
        def handler(conn):
            request_id, _ = _read_packet(conn)
            _write_packet(conn, request_id, 2)
            time.sleep(0.2)
        port = serve_once(handler)
        with SourceRconClient("127.0.0.1", port, "pw", 2.0) as client:
            self.assertIn("auth", client.phases)


if __name__ == "__main__":
    unittest.main()
