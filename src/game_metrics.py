"""Derive per-minute server metrics from the ARK game log (read-only).

UE log lines look like  [2026.11.28-14.18.04:257][762]text  where the second bracket is the engine
frame counter modulo 1000. For two lines a few seconds apart, (frame delta mod 1000) / seconds is the
average server frame rate between them (a healthy ARK server runs ~30). Lines further apart are
ambiguous (the counter wraps) and are skipped, so quiet periods produce no estimate. The very worst
freezes, where no log line appears for a long time, are covered by the RCON timings instead.

Chat text, player names and IDs are never read into the output: only counts and numbers.
"""
from __future__ import annotations

import io
import logging
import re
import statistics
from datetime import datetime, timezone
from pathlib import Path

from src.ark_stats import parse_server_start_line

log = logging.getLogger(__name__)

LINE = re.compile(r"^\[(\d{4})\.(\d\d)\.(\d\d)-(\d\d)\.(\d\d)\.(\d\d):(\d{3})\]\[\s*(\d+)\](.*)$")
SAVE_TOOK = re.compile(r"World Save Complete\. Took: ([\d.]+)")
MIN_GAP_SECONDS = 1.5
MAX_GAP_SECONDS = 12.0
WARMUP_SECONDS = 180.0   # the server is slow for its first minutes after it reports it has started
SIGNATURE_BYTES = 256
READ_LIMIT_BYTES = 4 * 1024 * 1024


def _empty_minute() -> dict:
    return {"lines": 0, "fps": [], "horde": 0, "save_ms": None, "joins": 0, "leaves": 0, "loading": False}


class LogParser:
    """Feed log lines in order; collect per-minute aggregates."""

    def __init__(self, loading: bool = False):
        self.loading = loading
        self.warmup_until = 0.0
        self.prev: tuple[float, int] | None = None
        self.minutes: dict[int, dict] = {}
        self.latest_minute = -1

    def begin_session(self) -> None:
        """A new log file means the server (re)started: ignore FPS until it has started and warmed up."""
        self.prev = None
        self.loading = True
        self.warmup_until = 0.0

    def feed(self, raw: str) -> None:
        match = LINE.match(raw.rstrip("\r\n"))
        if not match:
            return
        stamp = datetime(*(int(match[i]) for i in range(1, 7)), tzinfo=timezone.utc).timestamp() + int(match[7]) / 1000
        frame, rest = int(match[8]), match[9]
        minute = int(stamp // 60)
        self.latest_minute = max(self.latest_minute, minute)
        bucket = self.minutes.setdefault(minute, _empty_minute())
        bucket["lines"] += 1
        # Startup, plus a warm-up after the server reports it has started: its FPS says nothing about lag then.
        in_startup = self.loading or stamp < self.warmup_until
        if parse_server_start_line(raw.rstrip("\r\n")):
            self.loading = False
            self.warmup_until = stamp + WARMUP_SECONDS
        if in_startup:
            bucket["loading"] = True
        if "Horde Member Died" in rest:
            bucket["horde"] += 1
        elif "joined this ARK" in rest:
            bucket["joins"] += 1
        elif "left this ARK" in rest:
            bucket["leaves"] += 1
        saved = SAVE_TOOK.search(rest)
        if saved:
            took = round(float(saved.group(1)) * 1000)
            bucket["save_ms"] = max(bucket["save_ms"] or 0, took)
        if self.prev is not None and not in_startup:
            gap = stamp - self.prev[0]
            if MIN_GAP_SECONDS <= gap <= MAX_GAP_SECONDS:
                bucket["fps"].append(((frame - self.prev[1]) % 1000) / gap)
        self.prev = (stamp, frame)

    def flush(self, final: bool = False) -> list[dict]:
        """Rows for finished minutes (all minutes when final=True), removed from memory."""
        rows = []
        for minute in sorted(self.minutes):
            if not final and minute >= self.latest_minute:
                continue
            bucket = self.minutes.pop(minute)
            samples = bucket["fps"]
            rows.append({
                "minute_ts": minute * 60,
                "lines": bucket["lines"],
                "fps_samples": len(samples),
                "fps_median": statistics.median(samples) if samples else None,
                "fps_min": min(samples) if samples else None,
                "horde_deaths": bucket["horde"],
                "save_ms_max": bucket["save_ms"],
                "joins": bucket["joins"],
                "leaves": bucket["leaves"],
                "loading": bucket["loading"] and not samples,
            })
        return rows


def _same_file(old: bytes | None, new: bytes) -> bool:
    """Compare first bytes of a log; a still-growing new file compares only the common prefix."""
    if old is None:
        return True
    n = min(len(old), len(new))
    return old[:n] == new[:n]


class LogTail:
    """Follow the live ShooterGame.log and write finished minutes into the performance log."""

    def __init__(self, path: str | Path, perf):
        self.path = Path(path)
        self.perf = perf
        self.parser = LogParser(loading=False)
        self.offset: int | None = None   # None until the first poll; the first poll starts at the end
        self.signature: bytes | None = None
        self.partial = b""

    def poll(self) -> int:
        """Read new log data; returns how many finished minutes were stored. Never raises."""
        try:
            return self._poll()
        except OSError:
            return 0
        except Exception:
            log.warning("ARK log metrics poll failed", exc_info=False)
            return 0

    def _poll(self) -> int:
        with self.path.open("rb") as handle:
            signature = handle.read(SIGNATURE_BYTES)
            size = handle.seek(0, 2)
            if self.offset is None:
                self.offset, self.signature = size, signature
                return 0
            if size < self.offset or not _same_file(self.signature, signature):
                self.parser.begin_session()
                self.offset, self.partial = 0, b""
            self.signature = signature if len(signature) >= len(self.signature or b"") else self.signature
            if size == self.offset:
                return 0
            handle.seek(self.offset)
            data = handle.read(min(size - self.offset, READ_LIMIT_BYTES))
            self.offset += len(data)
        data = self.partial + data
        *complete, self.partial = data.split(b"\n")
        for raw in complete:
            self.parser.feed(raw.decode("utf-8", errors="replace"))
        rows = self.parser.flush()
        self.perf.record_game_minutes(rows)
        return len(rows)


def ingest_file(path: str | Path, perf, since_ts: float = 0.0) -> int:
    """Process a whole finished log file (one server session); returns rows stored."""
    parser = LogParser(loading=True)
    with open(path, "rb") as handle:
        for raw in io.TextIOWrapper(handle, encoding="utf-8", errors="replace"):
            parser.feed(raw)
    rows = [row for row in parser.flush(final=True) if row["minute_ts"] >= since_ts]
    perf.record_game_minutes(rows)
    return len(rows)


def backfill(directory: str | Path, perf, now: float, retention_seconds: float) -> int:
    """Load history from the logs already on disk, so the database is useful straight away."""
    cutoff = now - retention_seconds
    total = 0
    files = sorted((p for p in Path(directory).glob("ShooterGame*.log") if p.is_file()), key=lambda p: p.stat().st_mtime)
    for path in files:
        try:
            if path.stat().st_mtime < cutoff:
                continue
            total += ingest_file(path, perf, since_ts=cutoff)
        except OSError:
            continue
    return total
