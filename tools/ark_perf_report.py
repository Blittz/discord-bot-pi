"""Read-only report from the ARK performance log: RCON speed and server FPS by hour.

Run from the repository directory:   .venv/bin/python -m tools.ark_perf_report [hours]
"""
from __future__ import annotations

import sys
from datetime import datetime

from src.ark_perf import DB_PATH, STALL_FPS, ArkPerfLog, format_hourly


def main() -> int:
    hours = float(sys.argv[1]) if len(sys.argv) > 1 else 24.0
    if not DB_PATH.exists():
        print("No ARK performance database yet.")
        return 1
    perf = ArkPerfLog(DB_PATH, read_only=True)
    print(f"ARK performance, last {hours:g} hours (times are local)\n")
    print(format_hourly(perf.hourly(hours)))
    stalled = perf.stalled_minutes(hours)
    if stalled:
        print(f"\nStalled minutes (typical server FPS below {STALL_FPS:g}; normal is about 30):")
        for ts, typical, worst, horde in stalled:
            print(f"  {datetime.fromtimestamp(ts):%a %m-%d %H:%M}   typical {typical:5.1f}   worst {worst:5.1f}   horde deaths {horde}")
    slow = perf.slowest_calls(hours, 10)
    if slow:
        print("\nSlowest RCON calls:")
        for ts, op, wait_ms, run_ms, ok, error, stage, players in slow:
            when = datetime.fromtimestamp(ts).strftime("%a %m-%d %H:%M:%S")
            result = "ok" if ok else f"FAILED in {stage or '?'} ({error})"
            print(f"  {when}  {op:<16} ran {run_ms / 1000:>5.1f}s  waited {wait_ms / 1000:>5.1f}s  "
                  f"players={players if players is not None else '-'}  {result}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
