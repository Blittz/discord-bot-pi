"""Heartbeat for the photo viewer: live write test, Discord connection check and the status file.

Every 30 seconds it refreshes the status file; every 2 minutes it also proves the photo share can really be written
(create, sync and remove one tiny hidden file). No commands, no messages, nothing posted to Discord.
"""
from __future__ import annotations

import asyncio
import logging
import math

from discord.ext import commands, tasks

from src.photo_health import run_write_probe, shared_photo_health

log = logging.getLogger(__name__)
HEARTBEAT_SECONDS = 30.0
PROBE_EVERY_TICKS = 4          # 4 x 30 s = a live write test every 2 minutes


def gateway_ready(bot) -> bool:
    try:
        latency = bot.latency
        return bool(bot.is_ready()) and not bot.is_closed() and isinstance(latency, (int, float)) and not math.isnan(latency)
    except Exception:
        return False


class PhotoHealthCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.health = shared_photo_health(bot)
        self._ticks = 0
        self._loop.start()

    def cog_unload(self):
        self._loop.cancel()

    async def tick(self) -> None:
        saver = self.bot.get_cog("PhotoSaver")
        self.health.update_runtime(gateway_ready(self.bot), saver is not None)
        if saver is not None and self._ticks % PROBE_EVERY_TICKS == 0:
            ok, code = await asyncio.to_thread(run_write_probe, saver.store)
            self.health.record_probe(ok, code)
        self._ticks += 1
        await asyncio.to_thread(self.health.write)

    @tasks.loop(seconds=HEARTBEAT_SECONDS)
    async def _loop(self):
        try:
            await self.tick()
        except Exception:
            log.warning("Photo health heartbeat failed", exc_info=False)


async def setup(bot: commands.Bot):
    await bot.add_cog(PhotoHealthCog(bot))
