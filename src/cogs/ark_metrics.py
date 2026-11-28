"""Collect ARK server performance metrics (FPS estimate, horde deaths, saves) from the game log.

Read-only and command-free: it follows the same ShooterGame.log the death tracker reads and writes one
row per minute into the performance log. Off unless ARK_LOG_DIRECTORY is set and ARK_PERF_LOG_DAYS > 0.
"""
from __future__ import annotations

import asyncio
import logging
import time

from discord.ext import commands, tasks

from src.ark_perf import shared_perf_log
from src.ark_stats import LOG_DIRECTORY, LOG_FILENAME
from src.game_metrics import LogTail, backfill

log = logging.getLogger(__name__)
POLL_SECONDS = 15.0


class ArkMetrics(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.perf = shared_perf_log()
        self.directory = LOG_DIRECTORY
        self.tail = LogTail(self.directory / LOG_FILENAME, self.perf)
        self._poll.start()

    def cog_unload(self):
        self._poll.cancel()

    @tasks.loop(seconds=POLL_SECONDS)
    async def _poll(self):
        await asyncio.to_thread(self.tail.poll)

    @_poll.before_loop
    async def _before_poll(self):
        await self.bot.wait_until_ready()
        try:
            if await asyncio.to_thread(self.perf.game_minutes_count) == 0:
                count = await asyncio.to_thread(backfill, self.directory, self.perf, time.time(), self.perf.retention_seconds)
                log.info("ARK metrics: loaded %d minutes of history from existing logs", count)
        except Exception:
            log.warning("ARK metrics backfill failed; continuing with live data only", exc_info=False)


async def setup(bot: commands.Bot):
    if LOG_DIRECTORY is None or not shared_perf_log().available:
        log.info("ARK metrics disabled (needs ARK_LOG_DIRECTORY and ARK_PERF_LOG_DAYS > 0)")
        return
    await bot.add_cog(ArkMetrics(bot))
