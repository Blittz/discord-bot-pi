"""Read-only report of recorded ARK RCON timings, by hour and the slowest calls.

Run from the repository directory:   .venv/bin/python -m tools.rcon_timing_report [hours]
"""
from __future__ import annotations

import sqlite3
import sys
from datetime import datetime

from src.rcon_timings import DB_PATH, RconTimings, format_hourly


def main() -> int:
    hours = float(sys.argv[1]) if len(sys.argv) > 1 else 24.0
    if not DB_PATH.exists():
        print("No RCON timing database yet.")
        return 1
    timings = RconTimings(DB_PATH, read_only=True)
    print(f"RCON timings, last {hours:g} hours\n")
    print(format_hourly(timings.hourly(hours)))
    try:
        rows = timings._db.execute(
            "SELECT ts, op, wait_ms, run_ms, ok, error, players FROM rcon_timings WHERE ts >= strftime('%s','now') - ? "
            "ORDER BY run_ms DESC LIMIT 10", (hours * 3600,)).fetchall()
    except sqlite3.Error:
        rows = []
    if rows:
        print("\nSlowest calls:")
        for ts, op, wait_ms, run_ms, ok, error, players in rows:
            when = datetime.fromtimestamp(ts).strftime("%a %m-%d %H:%M:%S")
            result = "ok" if ok else f"FAILED ({error})"
            print(f"  {when}  {op:<16} ran {run_ms / 1000:>5.1f}s  waited {wait_ms / 1000:>5.1f}s  players={players if players is not None else '-'}  {result}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
