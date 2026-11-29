import asyncio
import errno
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

import src.cogs.photo_health as cog_module
import src.photo_storage as storage
from src.cogs.photo_health import PhotoHealthCog, gateway_ready
from src.cogs.photosaver import PhotoSaver
from src.photo_health import (ISSUE_ORDER, MESSAGES, PhotoHealth, classify_error, run_write_probe, shared_photo_health)
from src.photo_storage import NetworkPhotoStore, StorageConflict, StorageUnavailable


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def make(clock=None):
    clock = clock or Clock()
    path = Path(tempfile.mkdtemp()) / "state" / "bot-health.json"
    return PhotoHealth(path, clock), clock


class ClassifyTests(unittest.TestCase):
    def test_errors_map_to_fixed_codes(self):
        cases = [
            (OSError(errno.EROFS, "x"), "readonly"), (PermissionError(errno.EACCES, "x"), "denied"),
            (OSError(errno.EPERM, "x"), "denied"), (PermissionError("no errno"), "denied"),
            (OSError(errno.ENOSPC, "x"), "full"), (OSError(errno.EDQUOT, "x"), "full"),
            (OSError(errno.ESTALE, "x"), "unavailable"), (OSError(errno.EIO, "x"), "unavailable"),
            (TimeoutError(), "failing"), (ConnectionResetError(errno.ECONNRESET, "reset"), "unavailable"), (ConnectionError("net"), "failing"), (FileNotFoundError("gone"), "unavailable"),
            (StorageUnavailable("Network destination is read-only"), "readonly"),
            (StorageUnavailable("Required network filesystem is not mounted"), "unavailable"),
            (StorageUnavailable("Mount changed during directory open"), "unavailable"),
            (StorageConflict("Incomplete attachment"), "failing"), (StorageConflict("Content checksum mismatch"), "failing"),
            (StorageConflict("Legacy channel assignment needs identity review before use"), "review"),
            (StorageConflict("Existing attachment ID has a different size"), "review"),
            (ValueError("anything"), "failing"), (RuntimeError("x"), "failing"),
        ]
        for exc, expected in cases:
            self.assertEqual(classify_error(exc), expected, repr(exc))

    def test_every_code_has_a_message(self):
        self.assertEqual(set(MESSAGES), set(ISSUE_ORDER))


class LogicTests(unittest.TestCase):
    def test_a_single_blip_stays_quiet_and_two_confirm(self):
        health, _ = make()
        health.record_probe(False, "denied")
        self.assertEqual(health.issues(), [])
        health.record_probe(False, "denied")
        self.assertEqual(health.issues(), ["denied"])

    def test_one_failed_save_plus_one_failed_probe_confirm(self):
        health, _ = make()
        health.record_save_failure("denied")
        self.assertEqual(health.issues(), [])
        health.record_probe(False, "denied")
        self.assertEqual(health.issues(), ["denied"])

    def test_passing_probe_or_save_clears_share_problems(self):
        health, _ = make()
        for _ in range(3):
            health.record_probe(False, "readonly")
        self.assertEqual(health.issues(), ["readonly"])
        health.record_probe(True)
        self.assertEqual(health.issues(), [])
        health.record_save_failure("full"); health.record_save_failure("full")
        self.assertEqual(health.issues(), ["full"])
        health.record_save_ok()
        self.assertEqual(health.issues(), [])

    def test_a_passing_write_test_clears_earlier_failed_saves(self):
        health, _ = make()
        health.record_save_failure("denied"); health.record_save_failure("denied")
        self.assertEqual(health.issues(), ["denied"])
        health.record_probe(True)
        self.assertEqual(health.issues(), [])

    def test_save_failures_expire_after_the_window(self):
        health, clock = make()
        health.record_save_failure("failing"); health.record_save_failure("failing")
        self.assertEqual(health.issues(), ["failing"])
        clock.now += 1801
        self.assertEqual(health.issues(), [])

    def test_failing_needs_two_and_a_save_clears_it(self):
        health, _ = make()
        health.record_save_failure("failing")
        self.assertEqual(health.issues(), [])
        health.record_save_failure("failing")
        self.assertEqual(health.issues(), ["failing"])
        health.record_save_ok()
        self.assertEqual(health.issues(), [])

    def test_discord_check_failures_clear_on_any_successful_check(self):
        health, _ = make()
        health.record_save_failure("discord"); health.record_save_failure("discord")
        self.assertEqual(health.issues(), ["discord"])
        health.record_discord_ok()
        self.assertEqual(health.issues(), [])

    def test_review_is_one_event_lasts_six_hours_and_survives_saves(self):
        health, clock = make()
        health.record_save_failure("review")
        self.assertEqual(health.issues(), ["review"])
        health.record_save_ok()
        health.record_probe(True)
        self.assertEqual(health.issues(), ["review"])          # another channel saving fine does not prove this one is fixed
        clock.now += 5 * 3600
        self.assertEqual(health.issues(), ["review"])
        clock.now += 2 * 3600
        self.assertEqual(health.issues(), [])

    def test_gateway_needs_two_bad_heartbeats_and_recovers(self):
        health, _ = make()
        health.update_runtime(False, True)
        self.assertEqual(health.issues(), [])
        health.update_runtime(False, True)
        self.assertEqual(health.issues(), ["gateway"])
        health.update_runtime(True, True)
        self.assertEqual(health.issues(), [])

    def test_inactive_saver_and_stable_ordering(self):
        health, _ = make()
        health.update_runtime(True, False)
        health.record_save_failure("review")
        for _ in range(2):
            health.record_probe(False, "full")
        self.assertEqual(health.issues(), ["full", "review", "inactive"])

    def test_stats_summarise_the_last_24_hours(self):
        health, clock = make()
        health.record_save_ok()
        health.record_save_failure("failing")
        health.record_probe(False, "denied")
        clock.now += 25 * 3600
        health.record_probe(False, "denied")
        stats = health.stats()
        self.assertEqual((stats["saves_ok"], stats["saves_failed"]), (1, 1))
        self.assertEqual(stats["problems_24h"], {"denied": 1})
        self.assertFalse(stats["last_probe_ok"])


class FileTests(unittest.TestCase):
    def test_status_file_is_private_atomic_and_contains_only_codes_and_times(self):
        health, _ = make()
        for _ in range(2):
            health.record_probe(False, "denied")
        self.assertTrue(health.write())
        data = json.loads(health.path.read_text())
        self.assertEqual(set(data), {"schema_version", "updated_at", "started_at", "issues", "last_save_at", "last_write_check_at"})
        self.assertEqual((data["schema_version"], data["issues"]), (1, ["denied"]))
        self.assertEqual(stat.S_IMODE(health.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(health.path.parent.stat().st_mode), 0o700)
        self.assertEqual([p.name for p in health.path.parent.iterdir()], ["bot-health.json"])   # no temp files left behind

    def test_file_is_replaced_not_appended(self):
        health, clock = make()
        health.write()
        clock.now += 60
        health.record_save_ok()
        health.write()
        data = json.loads(health.path.read_text())
        self.assertTrue(data["updated_at"] > data["started_at"])
        self.assertIsNotNone(data["last_save_at"])

    def test_unwritable_location_returns_false_and_never_raises(self):
        blocker = Path(tempfile.mkdtemp()) / "file"
        blocker.write_text("x")
        health = PhotoHealth(blocker / "sub" / "h.json", Clock())
        self.assertFalse(health.write())
        self.assertFalse(health.write())                       # a second failure is quiet too

    def test_failure_and_recovery_are_logged_once_without_details(self):
        health, _ = make()
        for _ in range(2):
            health.record_probe(False, "full")
        with self.assertLogs("src.photo_health", level="WARNING") as logs:
            health.write(); health.write()
        self.assertEqual(len([line for line in logs.output if "Photo saving health" in line]), 1)
        self.assertIn("full", " ".join(logs.output))


class ProbeTests(unittest.TestCase):
    def store(self, directory):
        root = Path(directory)
        store = object.__new__(NetworkPhotoStore)
        store.base, store.mount, store.fs = root, root, "cifs"
        return store

    def fake_open_base(self, directory):
        flags = os.O_RDONLY | os.O_DIRECTORY
        return lambda *args, **kwargs: (os.open(directory, flags), ("test", 0))

    def test_probe_creates_and_removes_one_hidden_file(self):
        with tempfile.TemporaryDirectory() as folder:
            store = self.store(folder)
            with patch.object(storage, "open_base", self.fake_open_base(folder)):
                store.probe_write()
                store.probe_write()
            self.assertEqual(list(Path(folder).iterdir()), [])

    @unittest.skipIf(os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs permission checks as a normal user")
    def test_unwritable_directory_fails_and_classifies_as_denied(self):
        with tempfile.TemporaryDirectory() as folder:
            os.chmod(folder, 0o555)
            try:
                store = self.store(folder)
                with patch.object(storage, "open_base", self.fake_open_base(folder)):
                    with self.assertRaises(PermissionError):
                        store.probe_write()
                    self.assertEqual(run_write_probe(store), (False, "denied"))
            finally:
                os.chmod(folder, 0o755)

    def test_missing_destination_and_unmounted_share_fail_without_creating_anything(self):
        with tempfile.TemporaryDirectory() as folder:
            store = self.store(Path(folder) / "missing")
            with patch.object(storage, "mounted_share", side_effect=StorageUnavailable("Required network filesystem is not mounted")):
                self.assertEqual(run_write_probe(store), (False, "unavailable"))
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_read_only_flag_is_reported_as_readonly(self):
        store = Mock()
        store.probe_write.side_effect = StorageUnavailable("Network destination is read-only")
        self.assertEqual(run_write_probe(store), (False, "readonly"))

    def test_full_disk_is_reported(self):
        store = Mock()
        store.probe_write.side_effect = OSError(errno.ENOSPC, "No space left on device")
        self.assertEqual(run_write_probe(store), (False, "full"))

    def test_success(self):
        self.assertEqual(run_write_probe(Mock()), (True, None))


class PhotoSaverIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def cog(self, http=None):
        cog = object.__new__(PhotoSaver)
        cog.bot = SimpleNamespace(http=http or SimpleNamespace(get_channel=AsyncMock(return_value={"id": "1", "type": 0, "nsfw": False})))
        cog.store = Mock()
        cog._storage_lock = asyncio.Lock()
        cog.health = PhotoHealth(Path(tempfile.mkdtemp()) / "h.json", Clock())
        return cog

    def channel(self):
        return SimpleNamespace(id=1, name="example", guild=SimpleNamespace(id=9, name="Server"))

    def attachment(self, save=None):
        return SimpleNamespace(id=2, filename="a.jpg", content_type="image/jpeg", size=3, save=save or AsyncMock())

    async def test_successful_save_is_recorded(self):
        cog = self.cog()
        await cog.save_attachments(self.channel(), [self.attachment()])
        self.assertEqual((cog.health.saves_ok, cog.health.saves_failed), (1, 0))

    async def test_denied_write_during_save_is_recorded_as_denied(self):
        cog = self.cog()
        cog.store.prepare.side_effect = PermissionError(errno.EACCES, "denied")
        with self.assertLogs("src.cogs.photosaver", level="ERROR"):
            await cog.save_attachments(self.channel(), [self.attachment(), self.attachment()])
        self.assertEqual(cog.health.issues(), ["denied"])
        self.assertEqual(cog.health.saves_failed, 2)

    async def test_failure_during_finish_is_recorded_and_pending_is_still_closed(self):
        cog = self.cog()
        pending = cog.store.prepare.return_value
        pending.finish.side_effect = StorageConflict("Content checksum mismatch")
        with self.assertLogs("src.cogs.photosaver", level="ERROR"):
            await cog.save_attachments(self.channel(), [self.attachment(), self.attachment()])
        pending.close.assert_called()
        self.assertEqual(cog.health.issues(), ["failing"])

    async def test_download_error_counts_but_deleted_message_does_not(self):
        cog = self.cog()
        gone = AsyncMock(side_effect=discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "gone"))
        with self.assertLogs("src.cogs.photosaver", level="ERROR"):
            await cog.save_attachments(self.channel(), [self.attachment(gone), self.attachment(gone)])
        self.assertEqual((cog.health.saves_failed, cog.health.issues()), (0, []))
        broken = AsyncMock(side_effect=ConnectionError("net"))
        with self.assertLogs("src.cogs.photosaver", level="ERROR"):
            await cog.save_attachments(self.channel(), [self.attachment(broken), self.attachment(broken)])
        self.assertEqual(cog.health.issues(), ["failing"])

    async def test_conflict_needing_review_raises_review_after_one(self):
        cog = self.cog()
        cog.store.prepare.side_effect = StorageConflict("Legacy channel assignment needs identity review before use")
        with self.assertLogs("src.cogs.photosaver", level="ERROR"):
            await cog.save_attachments(self.channel(), [self.attachment()])
        self.assertEqual(cog.health.issues(), ["review"])

    async def test_metadata_outage_raises_discord_and_a_good_lookup_clears_it(self):
        cog = self.cog()
        with patch("src.cogs.photosaver.attachment_skip_reason", AsyncMock(return_value="restriction-metadata-unavailable")):
            await cog.save_attachments(self.channel(), [self.attachment(), self.attachment()])
        self.assertEqual(cog.health.issues(), ["discord"])
        with patch("src.cogs.photosaver.attachment_skip_reason", AsyncMock(return_value="age-restricted")):
            await cog.save_attachments(self.channel(), [self.attachment()])
        self.assertEqual(cog.health.issues(), [])               # age-restricted is a normal, healthy answer

    async def test_duplicates_and_age_restricted_channels_are_not_failures(self):
        cog = self.cog()
        cog.store.prepare.return_value = None
        await cog.save_attachments(self.channel(), [self.attachment(), self.attachment()])
        self.assertEqual((cog.health.saves_ok, cog.health.saves_failed, cog.health.issues()), (0, 0, []))

    async def test_saver_without_health_still_works(self):
        cog = self.cog()
        del cog.health
        await cog.save_attachments(self.channel(), [self.attachment()])


class CogTests(unittest.IsolatedAsyncioTestCase):
    def make(self, saver_store=None, ready=True):
        bot = SimpleNamespace(latency=0.05, is_ready=lambda: ready, is_closed=lambda: False,
                              get_cog=lambda name: SimpleNamespace(store=saver_store) if (name == "PhotoSaver" and saver_store is not None) else None)
        cog = object.__new__(PhotoHealthCog)
        cog.bot = bot
        cog.health = PhotoHealth(Path(tempfile.mkdtemp()) / "state" / "h.json", Clock())
        cog._ticks = 0
        return cog

    async def test_tick_probes_on_the_first_tick_then_every_fourth_and_writes_the_file(self):
        store = Mock()
        cog = self.make(store)
        for _ in range(5):
            await cog.tick()
        self.assertEqual(store.probe_write.call_count, 2)       # ticks 0 and 4
        self.assertTrue(cog.health.path.exists())

    async def test_failed_probes_publish_the_issue_in_the_file(self):
        store = Mock()
        store.probe_write.side_effect = PermissionError(errno.EACCES, "denied")
        cog = self.make(store)
        for _ in range(8):
            await cog.tick()
        self.assertEqual(json.loads(cog.health.path.read_text())["issues"], ["denied"])
        store.probe_write.side_effect = None
        for _ in range(4):
            await cog.tick()
        self.assertEqual(json.loads(cog.health.path.read_text())["issues"], [])

    async def test_missing_saver_is_reported_inactive_without_probing(self):
        cog = self.make(None)
        await cog.tick()
        self.assertEqual(json.loads(cog.health.path.read_text())["issues"], ["inactive"])

    async def test_gateway_down_is_reported_after_two_heartbeats(self):
        cog = self.make(Mock(), ready=False)
        await cog.tick()
        self.assertEqual(json.loads(cog.health.path.read_text())["issues"], [])
        await cog.tick()
        self.assertEqual(json.loads(cog.health.path.read_text())["issues"], ["gateway"])

    def test_gateway_ready_rejects_nan_latency_and_closed_bots(self):
        ok = SimpleNamespace(latency=0.1, is_ready=lambda: True, is_closed=lambda: False)
        self.assertTrue(gateway_ready(ok))
        for broken in (SimpleNamespace(latency=float("nan"), is_ready=lambda: True, is_closed=lambda: False),
                       SimpleNamespace(latency=0.1, is_ready=lambda: True, is_closed=lambda: True),
                       SimpleNamespace(latency=0.1, is_ready=lambda: False, is_closed=lambda: False), object()):
            self.assertFalse(gateway_ready(broken))

    async def test_a_failing_tick_does_not_kill_the_loop(self):
        cog = self.make(Mock())
        cog.health.write = Mock(side_effect=RuntimeError("boom"))
        await PhotoHealthCog._loop.coro(cog)                   # must swallow the error

    def test_shared_tracker_is_created_once_per_bot(self):
        bot = SimpleNamespace()
        self.assertIs(shared_photo_health(bot), shared_photo_health(bot))


if __name__ == "__main__":
    unittest.main()
