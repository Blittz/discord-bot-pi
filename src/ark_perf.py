"""Short-lived performance log for the ARK server, for troubleshooting lag.

Two tables in one small SQLite file:

* rcon_calls   - one row per RCON call: when, which fixed operation, milliseconds queued behind other
                 RCON calls (wait), milliseconds the exchange took (run) split into connect / login /
                 command phases, the phase a failure happened in, success flag, exception class name,
                 and the player count for player-list calls.
* game_minutes - one row per minute derived from the game log: log lines seen, estimated server FPS
                 (median and minimum), horde-member deaths, longest world save, joins and leaves.

It never stores chat text, player names or IDs, hosts, passwords or exception messages.
Rows older than the retention window are deleted automatically. ARK_PERF_LOG_DAYS=0 switches it off.
Failures to write never affect RCON or the bot.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import statistics
import threading
import time
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

DB_PATH = Path.home() / ".local/state/discord-bot/ark-performance.sqlite3"
RETENTION_DAYS = float(os.getenv("ARK_PERF_LOG_DAYS", "7"))
PRUNE_INTERVAL_SECONDS = 3600.0
STALL_FPS = 10.0   # a minute whose typical server FPS is below this counts as a stall (normal is ~30)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rcon_calls (
    ts REAL NOT NULL,          -- unix seconds (UTC) when the call was made
    op TEXT NOT NULL,          -- players | player_snapshot | chat | server_chat
    wait_ms INTEGER NOT NULL,  -- queued behind other RCON calls (the bot's own backlog)
    run_ms INTEGER NOT NULL,   -- the RCON exchange itself, including time-outs (the game server's response)
    connect_ms INTEGER,        -- phase: TCP connect
    auth_ms INTEGER,           -- phase: RCON login
    command_ms INTEGER,        -- phase: command and response (includes a 0.5 s end-of-response wait)
    stage TEXT,                -- phase a failure happened in: connect | auth | command (NULL when ok)
    ok INTEGER NOT NULL,
    error TEXT,                -- exception class name only
    players INTEGER            -- player count, for player-list calls
);
CREATE INDEX IF NOT EXISTS idx_rcon_calls_ts ON rcon_calls(ts);
CREATE TABLE IF NOT EXISTS game_minutes (
    minute_ts INTEGER PRIMARY KEY,   -- start of the minute, unix seconds (game log clock, UTC)
    lines INTEGER NOT NULL,          -- log lines seen in that minute
    fps_samples INTEGER NOT NULL,    -- how many frame-rate estimates the minute produced
    fps_median REAL,                 -- NULL when the log was too sparse to estimate
    fps_min REAL,
    horde_deaths INTEGER NOT NULL,
    save_ms_max INTEGER,             -- longest "World Save Complete" in the minute
    joins INTEGER NOT NULL,
    leaves INTEGER NOT NULL,
    loading INTEGER NOT NULL DEFAULT 0   -- 1 = starting up or in its first 3 minutes after starting (FPS not meaningful)
);
"""


def _percentile(sorted_values: list, fraction: float):
    if not sorted_values:
        return 0
    return sorted_values[min(len(sorted_values) - 1, int(fraction * (len(sorted_values) - 1) + 0.5))]


def _ms(seconds):
    return None if seconds is None else round(seconds * 1000)


class ArkPerfLog:
    def __init__(self, path: str | Path = DB_PATH, retention_days: float = RETENTION_DAYS,
                 clock=time.time, read_only: bool = False):
        self.path = Path(path)
        self.retention_seconds = retention_days * 86400
        self.clock = clock
        self.enabled = retention_days > 0 or read_only
        self._lock = threading.RLock()
        self._db: sqlite3.Connection | None = None
        self._last_prune = 0.0
        if not self.enabled:
            return
        try:
            if read_only:
                self._db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False, timeout=5)
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.path, check_same_thread=False, timeout=5)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA busy_timeout=5000")
            db.executescript(_SCHEMA)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            self._db = db
            self.prune()
        except (sqlite3.Error, OSError):
            log.warning("ARK performance log unavailable; continuing without it", exc_info=False)
            self._db = None

    @property
    def available(self) -> bool:
        return self._db is not None

    # ---- writing ----

    def record(self, op: str, wait_seconds: float, run_seconds: float, ok: bool, error: str | None = None,
               players: int | None = None, phases: dict | None = None) -> None:
        """Record one RCON call. Never raises: a broken log must not break RCON."""
        if self._db is None or self.retention_seconds <= 0:
            return
        phases = phases or {}
        try:
            now = self.clock()
            with self._lock:
                self._db.execute(
                    "INSERT INTO rcon_calls (ts, op, wait_ms, run_ms, connect_ms, auth_ms, command_ms, stage, ok, error, players) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (now, op, round(wait_seconds * 1000), round(run_seconds * 1000), _ms(phases.get("connect")),
                     _ms(phases.get("auth")), _ms(phases.get("command")), None if ok else phases.get("stage"),
                     1 if ok else 0, error, players),
                )
                self._db.commit()
                if now - self._last_prune >= PRUNE_INTERVAL_SECONDS:
                    self._prune_locked(now)
        except Exception:
            log.warning("Could not record an RCON timing", exc_info=False)

    def record_game_minutes(self, rows: list[dict]) -> None:
        if self._db is None or self.retention_seconds <= 0 or not rows:
            return
        try:
            with self._lock:
                self._db.executemany(
                    "INSERT OR REPLACE INTO game_minutes (minute_ts, lines, fps_samples, fps_median, fps_min, horde_deaths, "
                    "save_ms_max, joins, leaves, loading) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    [(r["minute_ts"], r["lines"], r["fps_samples"], r["fps_median"], r["fps_min"], r["horde_deaths"],
                      r["save_ms_max"], r["joins"], r["leaves"], 1 if r["loading"] else 0) for r in rows],
                )
                self._db.commit()
        except Exception:
            log.warning("Could not record game-log metrics", exc_info=False)

    def _prune_locked(self, now: float) -> int:
        cutoff = now - self.retention_seconds
        removed = self._db.execute("DELETE FROM rcon_calls WHERE ts < ?", (cutoff,)).rowcount
        removed += self._db.execute("DELETE FROM game_minutes WHERE minute_ts < ?", (cutoff,)).rowcount
        self._db.commit()
        self._last_prune = now
        return removed

    def prune(self) -> int:
        """Delete rows older than the retention window; returns how many were removed."""
        if self._db is None:
            return 0
        try:
            with self._lock:
                return self._prune_locked(self.clock())
        except sqlite3.Error:
            return 0

    # ---- reading ----

    def _query(self, sql: str, params: tuple = ()) -> list[tuple]:
        if self._db is None:
            return []
        try:
            with self._lock:
                return self._db.execute(sql, params).fetchall()
        except sqlite3.Error:
            return []

    def game_minutes_count(self) -> int:
        rows = self._query("SELECT COUNT(*) FROM game_minutes")
        return rows[0][0] if rows else 0

    def rcon_summary(self, hours: float = 24) -> dict | None:
        rows = self._query("SELECT ts, op, run_ms, ok, connect_ms, auth_ms, command_ms FROM rcon_calls WHERE ts >= ? ORDER BY ts",
                           (self.clock() - hours * 3600,))
        if not rows:
            return None
        runs = sorted(row[2] for row in rows)
        slowest = max(rows, key=lambda row: row[2])

        def phase_median(index):
            values = [row[index] for row in rows if row[3] and row[index] is not None]
            return int(round(statistics.median(values))) if values else None

        return {
            "calls": len(rows),
            "failures": sum(1 for row in rows if not row[3]),
            "median_ms": int(round(statistics.median(runs))),
            "p95_ms": _percentile(runs, 0.95),
            "max_ms": slowest[2],
            "max_ts": slowest[0],
            "max_op": slowest[1],
            "connect_median_ms": phase_median(4),
            "auth_median_ms": phase_median(5),
            "command_median_ms": phase_median(6),
        }

    def game_summary(self, hours: float = 24) -> dict | None:
        rows = self._query(
            "SELECT minute_ts, fps_median, fps_min, horde_deaths FROM game_minutes "
            "WHERE minute_ts >= ? AND loading = 0 AND fps_median IS NOT NULL ORDER BY minute_ts",
            (self.clock() - hours * 3600,))
        if not rows:
            return None
        worst = min(rows, key=lambda row: row[2])
        stalled = [row for row in rows if row[1] < STALL_FPS]
        return {
            "minutes": len(rows),
            "typical_fps": statistics.median(row[1] for row in rows),
            "worst_fps": worst[2],
            "worst_ts": worst[0],
            "stalled_minutes": len(stalled),
            "stalled_with_horde": sum(1 for row in stalled if row[3] > 0),
        }

    def recent_fps(self, minutes: float = 5) -> float | None:
        rows = self._query(
            "SELECT fps_median FROM game_minutes WHERE minute_ts >= ? AND loading = 0 AND fps_median IS NOT NULL",
            (self.clock() - minutes * 60,))
        return statistics.median(row[0] for row in rows) if rows else None

    def stalled_minutes(self, hours: float = 24, limit: int = 30) -> list[tuple]:
        return self._query(
            "SELECT minute_ts, fps_median, fps_min, horde_deaths FROM game_minutes "
            "WHERE minute_ts >= ? AND loading = 0 AND fps_median IS NOT NULL AND fps_median < ? ORDER BY minute_ts LIMIT ?",
            (self.clock() - hours * 3600, STALL_FPS, limit))

    def slowest_calls(self, hours: float = 24, limit: int = 10) -> list[tuple]:
        return self._query(
            "SELECT ts, op, wait_ms, run_ms, ok, error, stage, players FROM rcon_calls WHERE ts >= ? ORDER BY run_ms DESC LIMIT ?",
            (self.clock() - hours * 3600, limit))

    def hourly(self, hours: float = 24) -> list[dict]:
        since = self.clock() - hours * 3600
        buckets: dict[int, dict] = {}
        for ts, run_ms, ok, players in self._query(
                "SELECT ts, run_ms, ok, players FROM rcon_calls WHERE ts >= ? ORDER BY ts", (since,)):
            buckets.setdefault(int(ts // 3600), {"rcon": [], "game": []})["rcon"].append((run_ms, ok, players))
        for minute_ts, fps_median, fps_min, horde in self._query(
                "SELECT minute_ts, fps_median, fps_min, horde_deaths FROM game_minutes "
                "WHERE minute_ts >= ? AND loading = 0 ORDER BY minute_ts", (since,)):
            buckets.setdefault(int(minute_ts // 3600), {"rcon": [], "game": []})["game"].append((fps_median, fps_min, horde))
        report = []
        for bucket in sorted(buckets):
            rcon, game = buckets[bucket]["rcon"], buckets[bucket]["game"]
            runs = sorted(row[0] for row in rcon)
            fps = [row for row in game if row[0] is not None]
            report.append({
                "hour_ts": bucket * 3600,
                "calls": len(rcon),
                "failures": sum(1 for row in rcon if not row[1]),
                "median_ms": int(round(statistics.median(runs))) if runs else None,
                "p95_ms": _percentile(runs, 0.95) if runs else None,
                "max_ms": runs[-1] if runs else None,
                "max_players": max((row[2] for row in rcon if row[2] is not None), default=None),
                "fps_median": statistics.median(row[0] for row in fps) if fps else None,
                "fps_min": min((row[1] for row in fps), default=None),
                "stalled_minutes": sum(1 for row in fps if row[0] < STALL_FPS),
                "horde_deaths": sum(row[2] for row in game),
            })
        return report


def _seconds(value_ms) -> str:
    return "-" if value_ms is None else f"{value_ms / 1000:.1f}s"


def format_hourly(report: list[dict]) -> str:
    if not report:
        return "No performance data recorded in that window."
    lines = ["hour (local)       | RCON: calls fail median   p95   max players | server FPS: typical  worst stalled | horde"]
    for row in report:
        when = datetime.fromtimestamp(row["hour_ts"]).strftime("%a %m-%d %H:00")
        players = "-" if row["max_players"] is None else str(row["max_players"])
        typical = "-" if row["fps_median"] is None else f"{row['fps_median']:.0f}"
        worst = "-" if row["fps_min"] is None else f"{row['fps_min']:.1f}"
        lines.append(
            f"{when:<18} | {row['calls']:>11} {row['failures']:>4} {_seconds(row['median_ms']):>6} {_seconds(row['p95_ms']):>5} "
            f"{_seconds(row['max_ms']):>5} {players:>7} | {typical:>16} {worst:>6} {row['stalled_minutes']:>7} | {row['horde_deaths']:>5}")
    return "\n".join(lines)


_shared: ArkPerfLog | None = None


def shared_perf_log() -> ArkPerfLog:
    """One process-wide log, shared by the RCON service, the log collector and /botstatus."""
    global _shared
    if _shared is None:
        _shared = ArkPerfLog()
    return _shared
