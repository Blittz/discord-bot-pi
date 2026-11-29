"""Photo-saving health: tracks failures and publishes a small status file for the photo viewer.

The viewer never talks to Discord, so the bot reports in through a private atomic file (the same pattern as the
scheduled-event feed). The file holds only a schema version, timestamps and a short list of fixed issue codes; it never
contains paths, names, messages, IDs or exception text. The viewer turns the codes into its own warning text, so a
damaged file cannot inject text.

What counts as a problem (an issue is confirmed only after more than one failed sample, so a single blip stays quiet):

* share problems (readonly / denied / full / unavailable): failed live write tests and failed real saves, two or more
  in total. Cleared by one successful write test or one successful save.
* failing: two or more downloads/integrity failures in 30 minutes. Cleared by a successful save.
* discord: two or more failed Discord channel checks in 30 minutes. Cleared by any successful channel check.
* review: a save refused for a mapping/identity conflict (one is enough, kept for 6 hours; a restart clears it).
* gateway: the Discord connection has been down for two heartbeats (about a minute).
* inactive: the photo saver is not loaded.
The viewer separately flags a stale file (bot frozen) or a missing one.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import tempfile
import threading
import time
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path

from src.photo_storage import StorageConflict, StorageUnavailable

log = logging.getLogger(__name__)

DEFAULT_HEALTH_FILE = Path.home() / ".local/state/discord-photo-viewer/bot-health.json"
HEALTH_FILE = Path(os.getenv("BOT_HEALTH_FILE", str(DEFAULT_HEALTH_FILE))).expanduser()
SCHEMA_VERSION = 1
TRANSIENT_WINDOW = 1800.0
REVIEW_WINDOW = 6 * 3600.0
HISTORY_WINDOW = 24 * 3600.0
GATEWAY_CONFIRM = 2
MAX_EVENTS = 500

SHARE_CODES = ("readonly", "denied", "full", "unavailable")
ISSUE_ORDER = SHARE_CODES + ("failing", "review", "discord", "gateway", "inactive")
THRESHOLDS = {"failing": 2, "discord": 2, "review": 1}
CLEARED_BY_SAVE = ("failing", "discord") + SHARE_CODES

# Full sentences for /botstatus (the viewer has its own shorter wording).
MESSAGES = {
    "readonly": "Photo saving blocked: the share is mounted read-only",
    "denied": "Photo saving blocked: no write permission on the share",
    "full": "Photo saving blocked: the share is full",
    "unavailable": "Photo saving blocked: the share is unavailable",
    "failing": "Photo downloads are failing",
    "review": "A photo was refused and its folder needs review",
    "discord": "Discord channel checks are failing, so photos are being skipped",
    "gateway": "The Discord connection is down",
    "inactive": "The photo saver is not running",
}

_NEUTRAL_ERRNOS = {getattr(errno, name) for name in ("EACCES", "EPERM") if hasattr(errno, name)}
_DENIED = _NEUTRAL_ERRNOS
_FULL = {getattr(errno, name) for name in ("ENOSPC", "EDQUOT") if hasattr(errno, name)}
_UNAVAILABLE = {getattr(errno, name) for name in (
    "ESTALE", "EIO", "ETIMEDOUT", "EHOSTDOWN", "EHOSTUNREACH", "ENETDOWN", "ENETUNREACH", "ECONNRESET",
    "ECONNREFUSED", "ENOTCONN", "ENODEV", "ENOENT", "ENOTDIR") if hasattr(errno, name)}
_INTEGRITY = ("Incomplete attachment", "Content checksum mismatch", "Published content checksum mismatch")


def classify_error(exc: BaseException, default: str = "failing") -> str:
    """Map an exception to one fixed issue code. Only the type and errno are inspected, never the message text
    beyond the bot's own fixed storage messages."""
    if isinstance(exc, StorageConflict):
        return "failing" if str(exc) in _INTEGRITY else "review"
    if isinstance(exc, StorageUnavailable):
        return "readonly" if "read-only" in str(exc) else "unavailable"
    if isinstance(exc, OSError):
        code = exc.errno
        if code == getattr(errno, "EROFS", None):
            return "readonly"
        if code in _DENIED or (code is None and isinstance(exc, PermissionError)):
            return "denied"
        if code in _FULL:
            return "full"
        if code in _UNAVAILABLE or (code is None and isinstance(exc, (FileNotFoundError, NotADirectoryError))):
            return "unavailable"
    return default


def run_write_probe(store) -> tuple[bool, str | None]:
    """Run the live write test; returns (ok, issue code). Never raises."""
    try:
        store.probe_write()
        return True, None
    except Exception as exc:
        return False, classify_error(exc, default="unavailable")


def _iso(timestamp: float | None) -> str | None:
    return None if timestamp is None else datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


class PhotoHealth:
    def __init__(self, path: str | Path = HEALTH_FILE, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.started = clock()
        self._lock = threading.RLock()
        self._events: deque = deque(maxlen=MAX_EVENTS)      # (timestamp, code): the evidence behind live issues
        self._history: deque = deque(maxlen=MAX_EVENTS)     # (timestamp, code): 24-hour statistics for /botstatus
        self.probe_streak = 0
        self.probe_code: str | None = None
        self.last_probe_ts: float | None = None
        self.last_probe_ok: bool | None = None
        self.last_save_ts: float | None = None
        self.saves_ok = 0
        self.saves_failed = 0
        self.gateway_bad = 0
        self.saver_loaded = True
        self._write_failed = False
        self._published: tuple = ()

    # ---- recording ----

    def record_save_ok(self) -> None:
        """A real photo was saved: proves the share, downloads and checks work again."""
        with self._lock:
            self.last_save_ts = self.clock()
            self.saves_ok += 1
            self.probe_streak = 0
            self._events = deque((e for e in self._events if e[1] not in CLEARED_BY_SAVE), maxlen=MAX_EVENTS)

    def record_save_failure(self, code: str) -> None:
        with self._lock:
            now = self.clock()
            self.saves_failed += 1
            self._events.append((now, code))
            self._history.append((now, code))

    def record_discord_ok(self) -> None:
        """A Discord channel check worked (whatever its verdict), so clear earlier check failures."""
        with self._lock:
            self._events = deque((e for e in self._events if e[1] != "discord"), maxlen=MAX_EVENTS)

    def record_probe(self, ok: bool, code: str | None = None) -> None:
        with self._lock:
            now = self.clock()
            self.last_probe_ts, self.last_probe_ok = now, ok
            if ok:
                self.probe_streak = 0
                self._events = deque((e for e in self._events if e[1] not in SHARE_CODES), maxlen=MAX_EVENTS)
            else:
                self.probe_streak += 1
                self.probe_code = code or "unavailable"
                self._history.append((now, self.probe_code))

    def update_runtime(self, ready: bool, saver_loaded: bool) -> None:
        with self._lock:
            self.gateway_bad = 0 if ready else self.gateway_bad + 1
            self.saver_loaded = saver_loaded

    # ---- evaluation ----

    def issues(self) -> list[str]:
        with self._lock:
            now = self.clock()
            found: set[str] = set()
            share_events = [code for ts, code in self._events if code in SHARE_CODES and now - ts <= TRANSIENT_WINDOW]
            if self.probe_streak + len(share_events) >= 2:
                found.add(self.probe_code if self.probe_streak else share_events[-1])
            for code, needed in THRESHOLDS.items():
                window = REVIEW_WINDOW if code == "review" else TRANSIENT_WINDOW
                if sum(1 for ts, c in self._events if c == code and now - ts <= window) >= needed:
                    found.add(code)
            if self.gateway_bad >= GATEWAY_CONFIRM:
                found.add("gateway")
            if not self.saver_loaded:
                found.add("inactive")
            return [code for code in ISSUE_ORDER if code in found]

    def stats(self) -> dict:
        with self._lock:
            now = self.clock()
            recent = Counter(code for ts, code in self._history if now - ts <= HISTORY_WINDOW)
            return {
                "saves_ok": self.saves_ok,
                "saves_failed": self.saves_failed,
                "last_save_ts": self.last_save_ts,
                "last_probe_ts": self.last_probe_ts,
                "last_probe_ok": self.last_probe_ok,
                "problems_24h": dict(recent),
            }

    # ---- publishing ----

    def snapshot(self) -> dict:
        issues = self.issues()
        with self._lock:
            return {
                "schema_version": SCHEMA_VERSION,
                "updated_at": _iso(self.clock()),
                "started_at": _iso(self.started),
                "issues": issues,
                "last_save_at": _iso(self.last_save_ts),
                "last_write_check_at": _iso(self.last_probe_ts),
            }

    def write(self) -> bool:
        """Atomically publish the status file (0600 in a 0700 directory). Never raises."""
        try:
            snapshot = self.snapshot()
            data = json.dumps(snapshot, separators=(",", ":")).encode("utf-8")
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".bot-health-", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as handle:
                    os.fchmod(handle.fileno(), 0o600)
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self.path)
            except BaseException:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise
        except OSError:
            if not self._write_failed:
                log.warning("Photo health file could not be written; the photo viewer will show the bot as unresponsive")
            self._write_failed = True
            return False
        if self._write_failed:
            log.info("Photo health file is being written again")
        self._write_failed = False
        issues = tuple(snapshot["issues"])
        if issues != self._published:
            log.warning("Photo saving health: %s", ", ".join(issues) if issues else "recovered")
            self._published = issues
        return True


def shared_photo_health(bot) -> PhotoHealth:
    """One process-wide tracker, shared by the photo saver, the heartbeat cog and /botstatus."""
    health = getattr(bot, "photo_health", None)
    if health is None:
        health = PhotoHealth()
        bot.photo_health = health
    return health
