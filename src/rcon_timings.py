"""Short-lived log of how long each ARK RCON call takes, for troubleshooting game-server lag.

Stores only: when, which fixed operation, milliseconds spent waiting for the shared RCON lock,
milliseconds the RCON exchange itself took, a success flag, the exception *class name* on failure,
and the player count for player-list calls. It never stores chat text, player names or IDs, hosts,
passwords or exception messages. Rows older than the retention window are deleted automatically.

Set ARK_RCON_TIMING_DAYS=0 to switch recording off. Failures to write never affect RCON itself.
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

DB_PATH = Path.home() / ".local/state/discord-bot/rcon-timings.sqlite3"
RETENTION_DAYS = float(os.getenv("ARK_RCON_TIMING_DAYS", "7"))
PRUNE_INTERVAL_SECONDS = 3600.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rcon_timings (
    ts REAL NOT NULL,          -- unix seconds (UTC)
    op TEXT NOT NULL,          -- players | player_snapshot | chat | server_chat
    wait_ms INTEGER NOT NULL,  -- time queued behind other RCON calls
    run_ms INTEGER NOT NULL,   -- time the RCON exchange itself took (includes time-outs)
    ok INTEGER NOT NULL,
    error TEXT,                -- exception class name only
    players INTEGER            -- player count, for player-list calls
);
CREATE INDEX IF NOT EXISTS idx_rcon_timings_ts ON rcon_timings(ts);
"""


def _percentile(sorted_values: list[int], fraction: float) -> int:
    if not sorted_values:
        return 0
    return sorted_values[min(len(sorted_values) - 1, int(fraction * (len(sorted_values) - 1) + 0.5))]


class RconTimings:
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
            log.warning("RCON timing log unavailable; continuing without it", exc_info=False)
            self._db = None

    @property
    def available(self) -> bool:
        return self._db is not None

    def record(self, op: str, wait_seconds: float, run_seconds: float, ok: bool,
               error: str | None = None, players: int | None = None) -> None:
        """Never raises: a broken log must not break RCON."""
        if self._db is None or self.retention_seconds <= 0:
            return
        try:
            now = self.clock()
            with self._lock:
                self._db.execute(
                    "INSERT INTO rcon_timings (ts, op, wait_ms, run_ms, ok, error, players) VALUES (?,?,?,?,?,?,?)",
                    (now, op, round(wait_seconds * 1000), round(run_seconds * 1000), 1 if ok else 0, error, players),
                )
                self._db.commit()
                if now - self._last_prune >= PRUNE_INTERVAL_SECONDS:
                    self._prune_locked(now)
        except Exception:
            log.warning("Could not record an RCON timing", exc_info=False)

    def _prune_locked(self, now: float) -> int:
        cursor = self._db.execute("DELETE FROM rcon_timings WHERE ts < ?", (now - self.retention_seconds,))
        self._db.commit()
        self._last_prune = now
        return cursor.rowcount

    def prune(self) -> int:
        """Delete rows older than the retention window; returns how many were removed."""
        if self._db is None:
            return 0
        try:
            with self._lock:
                return self._prune_locked(self.clock())
        except sqlite3.Error:
            return 0

    def _rows(self, hours: float, columns: str) -> list[tuple]:
        if self._db is None:
            return []
        try:
            with self._lock:
                return self._db.execute(
                    f"SELECT {columns} FROM rcon_timings WHERE ts >= ? ORDER BY ts", (self.clock() - hours * 3600,)
                ).fetchall()
        except sqlite3.Error:
            return []

    def summary(self, hours: float = 24) -> dict | None:
        rows = self._rows(hours, "ts, op, run_ms, ok")
        if not rows:
            return None
        runs = sorted(row[2] for row in rows)
        slowest = max(rows, key=lambda row: row[2])
        return {
            "calls": len(rows),
            "failures": sum(1 for row in rows if not row[3]),
            "median_ms": int(round(statistics.median(runs))),
            "p95_ms": _percentile(runs, 0.95),
            "max_ms": slowest[2],
            "max_ts": slowest[0],
            "max_op": slowest[1],
        }

    def hourly(self, hours: float = 24) -> list[dict]:
        buckets: dict[int, list[tuple]] = {}
        for ts, run_ms, ok, players in self._rows(hours, "ts, run_ms, ok, players"):
            buckets.setdefault(int(ts // 3600), []).append((run_ms, ok, players))
        report = []
        for bucket in sorted(buckets):
            rows = buckets[bucket]
            runs = sorted(row[0] for row in rows)
            report.append({
                "hour_ts": bucket * 3600,
                "calls": len(rows),
                "failures": sum(1 for row in rows if not row[1]),
                "median_ms": int(round(statistics.median(runs))),
                "p95_ms": _percentile(runs, 0.95),
                "max_ms": runs[-1],
                "max_players": max((row[2] for row in rows if row[2] is not None), default=None),
            })
        return report


def format_hourly(report: list[dict]) -> str:
    if not report:
        return "No RCON timings recorded in that window."
    lines = ["hour (local)     calls  failed  median    p95     max   players(max)"]
    for row in report:
        when = datetime.fromtimestamp(row["hour_ts"]).strftime("%a %m-%d %H:00")
        players = "-" if row["max_players"] is None else str(row["max_players"])
        lines.append(
            f"{when:<15} {row['calls']:>6} {row['failures']:>7} {row['median_ms'] / 1000:>6.1f}s {row['p95_ms'] / 1000:>6.1f}s "
            f"{row['max_ms'] / 1000:>6.1f}s   {players:>6}"
        )
    return "\n".join(lines)


_shared: RconTimings | None = None


def shared_rcon_timings() -> RconTimings:
    """One process-wide log, shared by the RCON service and /botstatus."""
    global _shared
    if _shared is None:
        _shared = RconTimings()
    return _shared
