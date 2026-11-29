import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import src.cogs.botstatus as module
from src.ark_service import ArkStatus
from src.cogs.botstatus import (
    BotStatus, format_duration, parse_throttled, read_cpu_temp, read_meminfo, recent_update_lines,
    update_run_has_problem,
)


def write(text):
    handle = tempfile.NamedTemporaryFile("w", delete=False, suffix=".txt")
    handle.write(text)
    handle.close()
    return Path(handle.name)


class HelperTests(unittest.TestCase):
    def test_format_duration(self):
        self.assertEqual(format_duration(5), "0m 5s")
        self.assertEqual(format_duration(3725), "1h 2m")
        self.assertEqual(format_duration(90061), "1d 1h 1m")
        self.assertEqual(format_duration(-4), "0m 0s")

    def test_cpu_temp(self):
        self.assertAlmostEqual(read_cpu_temp(str(write("52900\n"))), 52.9)
        self.assertIsNone(read_cpu_temp(str(write("garbage"))))
        self.assertIsNone(read_cpu_temp("/nonexistent/thermal"))

    def test_meminfo(self):
        path = write("MemTotal:       16000 kB\nMemFree: 5 kB\nMemAvailable:    4000 kB\n")
        self.assertEqual(read_meminfo(str(path)), (16000, 4000))
        self.assertIsNone(read_meminfo(str(write("MemTotal: 5 kB\n"))))
        self.assertIsNone(read_meminfo("/nonexistent/meminfo"))

    def test_throttled_flags(self):
        self.assertEqual(parse_throttled("throttled=0x0"), ([], []))
        self.assertEqual(parse_throttled("throttled=0x50005"), (["under-voltage", "throttled"], ["under-voltage", "throttled"]))
        self.assertEqual(parse_throttled("throttled=0x50000"), ([], ["under-voltage", "throttled"]))
        self.assertIsNone(parse_throttled("nonsense"))
        self.assertIsNone(parse_throttled(None))

    def test_update_log_uses_only_the_latest_run_and_ignores_pip_noise(self):
        path = write(
            "Requirement already satisfied: attrs in ./.venv\n"
            "[update] Restarting systemd service: discord-bot.service\n"
            "[update 2026-11-20 02:00:03] Tests FAILED:\n"
            "[update 2026-11-20 02:00:04] ROLLING BACK to abc1234\n"
            "[update 2026-11-28 02:00:03] Already up to date at 6e5d7e2; nothing to do.\n"
        )
        lines = recent_update_lines(path)
        self.assertEqual(lines, ["[update 2026-11-28 02:00:03] Already up to date at 6e5d7e2; nothing to do."])
        self.assertFalse(update_run_has_problem(lines))

    def test_rollback_in_latest_run_is_flagged_even_if_last_line_is_calm(self):
        path = write(
            "[update 2026-11-28 02:00:03] Updating aaa -> bbb\n"
            "[update 2026-11-28 02:00:20] Tests FAILED:\n"
            "[update 2026-11-28 02:00:21] ROLLING BACK to aaa\n"
            "[update 2026-11-28 02:00:21] Service was never restarted; it is still running the previous version.\n"
        )
        lines = recent_update_lines(path)
        self.assertEqual(len(lines), 4)
        self.assertTrue(update_run_has_problem(lines))

    def test_update_log_missing_or_hostile(self):
        self.assertEqual(recent_update_lines(Path("/nonexistent/update.log")), [])
        lines = recent_update_lines(write("[update 2026-11-28 02:00:03] hi `@everyone` \x1b[31m red\n"))
        self.assertNotIn("`", lines[0])
        self.assertNotIn("\x1b", lines[0])


def fake_interaction(user_id):
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def fake_bot(cogs=None, extensions=()):
    cogs = cogs or {}
    return SimpleNamespace(
        latency=0.042, guilds=[object()], extensions=set(extensions),
        get_cog=lambda name: cogs.get(name), ark_rcon_service=SimpleNamespace(
            status=AsyncMock(return_value=ArkStatus(True, True, ("A", "B")))),
    )


def embed_text(embed):
    return embed.description + "\n" + "\n".join(f"{f.name}\n{f.value}" for f in embed.fields)


class BotStatusCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_owner_is_refused_privately_and_nothing_is_collected(self):
        cog = BotStatus(fake_bot())
        interaction = fake_interaction(999)
        with patch.object(module, "OWNER_ID", 1):
            await BotStatus.botstatus.callback(cog, interaction)
        interaction.response.send_message.assert_awaited_once()
        self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])
        interaction.response.defer.assert_not_awaited()
        interaction.followup.send.assert_not_awaited()

    async def test_unset_owner_id_refuses_everyone(self):
        cog = BotStatus(fake_bot())
        interaction = fake_interaction(0)
        with patch.object(module, "OWNER_ID", 0):
            await BotStatus.botstatus.callback(cog, interaction)
        interaction.response.send_message.assert_awaited_once()
        interaction.followup.send.assert_not_awaited()

    async def test_owner_gets_private_report(self):
        cog = BotStatus(fake_bot())
        interaction = fake_interaction(1)
        with patch.object(module, "OWNER_ID", 1):
            await BotStatus.botstatus.callback(cog, interaction)
        self.assertTrue(interaction.response.defer.await_args.kwargs["ephemeral"])
        sent = interaction.followup.send.await_args
        self.assertTrue(sent.kwargs["ephemeral"])
        text = embed_text(sent.kwargs["embed"])
        for heading in ("Bot", "Raspberry Pi", "Service and updates", "Photo share", "ARK server", "Features and relay"):
            self.assertIn(heading, text)
        self.assertIn("Players online** 2", text)

    async def test_failing_section_degrades_without_breaking_the_report(self):
        cog = BotStatus(fake_bot())
        with patch.object(module, "read_cpu_temp", side_effect=RuntimeError("boom")):
            embed = await cog.build_embed()
        text = embed_text(embed)
        self.assertIn("unavailable", text)
        self.assertIn("ARK server", text)

    async def test_hot_cpu_unreachable_ark_and_missing_share_raise_the_alarm(self):
        bot = fake_bot({"PhotoSaver": SimpleNamespace(store=SimpleNamespace(verify=lambda: (_ for _ in ()).throw(OSError("x"))))})
        bot.ark_rcon_service.status = AsyncMock(return_value=ArkStatus(False, False, error="RCON server unavailable"))
        cog = BotStatus(bot)
        with patch.object(module, "read_cpu_temp", return_value=82.0):
            embed = await cog.build_embed()
        self.assertIn("Needs attention", embed.description)
        for expected in ("CPU hot", "ARK RCON unreachable", "photo share unavailable"):
            self.assertIn(expected, embed.description)
        self.assertEqual(embed.colour, module.discord.Colour.orange())

    async def test_ark_check_times_out_instead_of_hanging(self):
        async def hang():
            await asyncio.sleep(10)
        bot = fake_bot()
        bot.ark_rcon_service.status = hang
        cog = BotStatus(bot)
        with patch.object(module, "STATUS_TIMEOUT", 0.05):
            embed = await cog.build_embed()
        self.assertIn("busy or slow", embed_text(embed))
        self.assertNotIn("timed out", embed_text(embed))

    async def test_ark_uses_poller_state_without_a_live_rcon_call(self):
        import time as _time
        players = SimpleNamespace(polling_enabled=True, _rcon_failures=0, _outage_announced=False,
                                  latest_snapshot={"a": "A", "b": "B"}, last_success=_time.monotonic() - 12)
        bot = fake_bot({"ArkPlayers": players})
        text, problems = await BotStatus(bot)._ark_section()
        bot.ark_rcon_service.status.assert_not_awaited()
        self.assertIn("responding", text)
        self.assertIn("Players online** 2", text)
        self.assertIn("12s ago", text)
        self.assertEqual(problems, [])

    async def test_ark_slow_poller_is_flagged_as_slow_not_down(self):
        players = SimpleNamespace(polling_enabled=True, _rcon_failures=4, _outage_announced=False,
                                  latest_snapshot=None, last_success=None)
        bot = fake_bot({"ArkPlayers": players})
        text, problems = await BotStatus(bot)._ark_section()
        bot.ark_rcon_service.status.assert_not_awaited()
        self.assertIn("slow or not responding", text)
        self.assertIn("4", text)
        self.assertEqual(problems, ["ARK RCON slow or failing (4 failed polls in a row)"])

    async def test_rcon_speed_summary_is_shown_when_recording(self):
        import tempfile
        from pathlib import Path
        from src.ark_perf import ArkPerfLog
        timings = ArkPerfLog(Path(tempfile.mkdtemp()) / "t.sqlite3", 7)
        for run in (0.4, 0.6, 18.2):
            timings.record("players", 0, run, True, players=1)
        timings.record("chat", 0, 20.0, False, "TimeoutError")
        players = SimpleNamespace(polling_enabled=True, _rcon_failures=0, _outage_announced=False,
                                  latest_snapshot={"a": "A"}, last_success=None)
        bot = fake_bot({"ArkPlayers": players})
        bot.ark_rcon_service.perf = timings
        text, _ = await BotStatus(bot)._ark_section()
        self.assertIn("RCON speed (24h)", text)
        self.assertIn("slowest 20.0s", text)
        self.assertIn("failed 1/4", text)

    async def test_rcon_speed_line_absent_when_not_recording(self):
        players = SimpleNamespace(polling_enabled=True, _rcon_failures=0, _outage_announced=False,
                                  latest_snapshot={"a": "A"}, last_success=None)
        text, _ = await BotStatus(fake_bot({"ArkPlayers": players}))._ark_section()
        self.assertNotIn("RCON speed", text)

    async def test_server_fps_summary_and_active_stall_alarm(self):
        import tempfile
        import time as _time
        from pathlib import Path
        from src.ark_perf import ArkPerfLog
        perf = ArkPerfLog(Path(tempfile.mkdtemp()) / "t.sqlite3", 7)
        now = _time.time()
        perf.record_game_minutes([
            {"minute_ts": int(now // 60) * 60 - 7200, "lines": 9, "fps_samples": 5, "fps_median": 30.0, "fps_min": 29.0,
             "horde_deaths": 0, "save_ms_max": None, "joins": 0, "leaves": 0, "loading": False},
            {"minute_ts": int(now // 60) * 60 - 120, "lines": 9, "fps_samples": 5, "fps_median": 0.6, "fps_min": 0.2,
             "horde_deaths": 40, "save_ms_max": None, "joins": 0, "leaves": 0, "loading": False}])
        players = SimpleNamespace(polling_enabled=True, _rcon_failures=0, _outage_announced=False,
                                  latest_snapshot={"a": "A"}, last_success=None)
        bot = fake_bot({"ArkPlayers": players})
        bot.ark_rcon_service.perf = perf
        text, problems = await BotStatus(bot)._ark_section()
        self.assertIn("Server FPS (24h)", text)
        self.assertIn("worst minute 0.2", text)
        self.assertIn("stalled minutes 1 (1 during horde activity)", text)
        self.assertEqual(len(problems), 1)
        self.assertIn("ARK server stalling", problems[0])

    async def test_share_section_runs_live_write_test_and_shows_photo_health(self):
        from pathlib import Path
        import tempfile
        from src.photo_health import PhotoHealth
        store = SimpleNamespace(verify=lambda: None, probe_write=lambda: None)
        bot = fake_bot({"PhotoSaver": SimpleNamespace(store=store)})
        bot.photo_health = PhotoHealth(Path(tempfile.mkdtemp()) / "h.json")
        bot.photo_health.record_save_ok()
        text, problems = await BotStatus(bot)._share_section()
        self.assertIn("writable", text)
        self.assertIn("Photos saved since restart** 1", text)
        self.assertEqual(problems, [])

    async def test_share_section_flags_a_share_that_mounts_but_cannot_be_written(self):
        import errno
        def denied():
            raise PermissionError(errno.EACCES, "denied")
        store = SimpleNamespace(verify=lambda: None, probe_write=denied)
        text, problems = await BotStatus(fake_bot({"PhotoSaver": SimpleNamespace(store=store)}))._share_section()
        self.assertIn("no write permission", text)
        self.assertIn("live write test failed", text)
        self.assertEqual(problems, ["photo saving blocked: no write permission on the share"])

    async def test_share_section_shows_active_alerts_and_recent_problems(self):
        from pathlib import Path
        import tempfile
        from src.photo_health import PhotoHealth
        store = SimpleNamespace(verify=lambda: None, probe_write=lambda: None)
        bot = fake_bot({"PhotoSaver": SimpleNamespace(store=store)})
        health = bot.photo_health = PhotoHealth(Path(tempfile.mkdtemp()) / "h.json")
        health.record_save_failure("failing"); health.record_save_failure("failing")
        text, problems = await BotStatus(bot)._share_section()
        self.assertIn("Active alert", text)
        self.assertIn("red border", text)
        self.assertIn("failing ×2", text)
        self.assertEqual(problems, ["photo downloads are failing"])

    async def test_ark_before_first_poll_is_not_an_error(self):
        players = SimpleNamespace(polling_enabled=True, _rcon_failures=0, _outage_announced=False,
                                  latest_snapshot=None, last_success=None)
        text, problems = await BotStatus(fake_bot({"ArkPlayers": players}))._ark_section()
        self.assertIn("waiting for the first poll", text)
        self.assertEqual(problems, [])

    async def test_ark_outage_state_is_shown(self):
        players = SimpleNamespace(polling_enabled=True, _rcon_failures=5, _outage_announced=True,
                                  latest_snapshot=None, last_success=None)
        text, _ = await BotStatus(fake_bot({"ArkPlayers": players}))._ark_section()
        self.assertIn("offline announced", text)

    async def test_ark_falls_back_to_live_check_when_polling_is_off(self):
        players = SimpleNamespace(polling_enabled=False)
        bot = fake_bot({"ArkPlayers": players})
        text, _ = await BotStatus(bot)._ark_section()
        bot.ark_rcon_service.status.assert_awaited_once()
        self.assertIn("reachable and authenticated", text)

    async def test_relay_counters_and_flags_are_shown(self):
        counters = SimpleNamespace(received=5, queued=4, sent=9, rejected=1, failed=0, duplicate=120, queue_full=0,
                                   reject_reasons={"rate-limit": 1})
        chat = SimpleNamespace(counters=counters)
        bot = fake_bot({"ArkChat": chat}, extensions=["cogs.chat"])
        text, problems = BotStatus(bot)._relay_section()
        self.assertIn("received 5", text)
        self.assertIn("sent 9", text)
        self.assertIn("rate-limit 1", text)
        self.assertIn("ChatGPT** 🟢 on", text)
        self.assertEqual(problems, [])

    async def test_report_never_contains_secrets(self):
        with patch.dict("os.environ", {"ARK_RCON_PASSWORD": "hunter2-secret", "DISCORD_TOKEN": "tok-secret"}):
            embed = await BotStatus(fake_bot()).build_embed()
        text = embed_text(embed)
        self.assertNotIn("hunter2-secret", text)
        self.assertNotIn("tok-secret", text)


class HelpListingTests(unittest.IsolatedAsyncioTestCase):
    async def test_help_marks_botstatus_as_owner_only(self):
        from src.cogs.core import Core
        commands_ = [SimpleNamespace(name=name, description="d", checks=[]) for name in ("botstatus", "roll")]
        bot = SimpleNamespace(tree=SimpleNamespace(get_commands=lambda guild=None: commands_))
        interaction = SimpleNamespace(guild=None, response=SimpleNamespace(send_message=AsyncMock()))
        await Core.help_slash.callback(Core(bot), interaction)
        text = interaction.response.send_message.await_args.args[0]
        self.assertIn("/botstatus — d 🔒 (Owner only)", text)
        self.assertNotIn("/roll — d 🔒", text)


if __name__ == "__main__":
    unittest.main()
