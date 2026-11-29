"""Owner-only /botstatus: Pi health, bot health and ARK relay state in one private message.

Read-only. Every section is collected independently, so a failing probe shows
"unavailable" for that section instead of breaking the whole report. Nothing
secret is shown (no hosts, ports, paths, passwords or IDs).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from src.ark_perf import STALL_FPS
from src.ark_service import shared_ark_service
from src.photo_health import MESSAGES as PHOTO_MESSAGES, run_write_probe
from src.ark_stats import DEATH_TRACKING_ENABLED, STATS_ENABLED

log = logging.getLogger(__name__)

OWNER_ID = int(os.getenv("OWNER_ID", "0"))
REPO_DIR = Path(__file__).resolve().parents[2]
UPDATE_LOG = Path(os.getenv("UPDATE_LOG_FILE", "~/update-bot.log")).expanduser()
SERVICE_NAME = os.getenv("BOT_SERVICE_NAME", "discord-bot.service")
THERMAL_FILE = "/sys/class/thermal/thermal_zone0/temp"
STATUS_TIMEOUT = 25.0  # live fallback only; a loaded game server can take 10-20 s to answer RCON
TEMP_WARN_C = 75.0
DISK_WARN_PERCENT = 90
MEMORY_WARN_PERCENT = 90
UPDATE_RUN_WINDOW_SECONDS = 180
UPDATE_PROBLEM_MARKERS = ("ROLLING BACK", "Rolled back", "CRITICAL", "ABORT", "FAILED", "failed")
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f`]")
UPDATE_LINE = re.compile(r"^\[update (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]")
THROTTLE_BITS = {0: "under-voltage", 1: "frequency capped", 2: "throttled", 3: "temperature limit"}


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m {secs}s"


def read_cpu_temp(path: str = THERMAL_FILE) -> float | None:
    try:
        return int(Path(path).read_text().strip()) / 1000.0
    except (OSError, ValueError):
        return None


def read_meminfo(path: str = "/proc/meminfo") -> tuple[int, int] | None:
    """Return (total_kb, available_kb) or None."""
    values: dict[str, int] = {}
    try:
        for line in Path(path).read_text().splitlines():
            key, _, rest = line.partition(":")
            if key in ("MemTotal", "MemAvailable"):
                values[key] = int(rest.split()[0])
    except (OSError, ValueError, IndexError):
        return None
    if len(values) != 2:
        return None
    return values["MemTotal"], values["MemAvailable"]


def read_pi_uptime(path: str = "/proc/uptime") -> float | None:
    try:
        return float(Path(path).read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def parse_throttled(text: str | None) -> tuple[list[str], list[str]] | None:
    """Parse `vcgencmd get_throttled` into (active now, happened since boot)."""
    try:
        value = int(text.split("=")[1].strip(), 16)  # type: ignore[union-attr]
    except (AttributeError, IndexError, ValueError):
        return None
    now = [name for bit, name in THROTTLE_BITS.items() if value & (1 << bit)]
    since = [name for bit, name in THROTTLE_BITS.items() if value & (1 << (bit + 16))]
    return now, since


def run_text(args: list[str], timeout: float = 3.0) -> str | None:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def recent_update_lines(path: Path = UPDATE_LOG, window_seconds: int = UPDATE_RUN_WINDOW_SECONDS,
                        max_bytes: int = 65536) -> list[str]:
    """Time-stamped updater lines from the most recent run (the log is mostly pip noise)."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - max_bytes))
            tail = handle.read().decode("utf-8", "replace")
    except OSError:
        return []
    stamped: list[tuple[datetime, str]] = []
    for raw in tail.splitlines():
        line = CONTROL_CHARS.sub("", raw).strip()
        match = UPDATE_LINE.match(line)
        if match:
            try:
                stamped.append((datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S"), line[:200]))
            except ValueError:
                continue
    if not stamped:
        return []
    newest = stamped[-1][0]
    return [line for when, line in stamped if (newest - when).total_seconds() <= window_seconds]


def update_run_has_problem(lines: list[str]) -> bool:
    return any(marker in line for line in lines for marker in UPDATE_PROBLEM_MARKERS)


def _cog_module(cog):
    return sys.modules.get(type(cog).__module__)


def _flag(value) -> str:
    return "🟢 on" if value else "⚪ off"


class BotStatus(commands.Cog):
    """/botstatus: owner-only health report."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.started = time.monotonic()
        self.commit = self._git_commit()

    @staticmethod
    def _git_commit() -> str | None:
        sha = run_text(["git", "-C", str(REPO_DIR), "rev-parse", "--short", "HEAD"])
        branch = run_text(["git", "-C", str(REPO_DIR), "rev-parse", "--abbrev-ref", "HEAD"])
        return f"{sha} ({branch})" if sha and branch else sha

    # ---- sections: each returns (text, problems) ----

    def _bot_section(self) -> tuple[str, list[str]]:
        about = self.bot.get_cog("About")
        version = getattr(_cog_module(about), "VERSION", "?") if about else "?"
        latency = getattr(self.bot, "latency", None)
        latency_text = f"{latency * 1000:.0f} ms" if isinstance(latency, (int, float)) and latency == latency else "n/a"
        return (
            f"**Version** {version} · **Running commit** `{self.commit or 'unknown'}`\n"
            f"**Uptime** {format_duration(time.monotonic() - self.started)} · **Latency** {latency_text} · "
            f"**Servers** {len(self.bot.guilds)}",
            [],
        )

    def _pi_section(self) -> tuple[str, list[str]]:
        problems: list[str] = []
        lines: list[str] = []
        temp = read_cpu_temp()
        if temp is None:
            temp_text = "n/a"
        else:
            hot = temp >= TEMP_WARN_C
            temp_text = f"{temp:.1f} °C {'🔥' if hot else '✅'}"
            if hot:
                problems.append(f"CPU hot ({temp:.0f} °C)")
        try:
            load = " / ".join(f"{value:.2f}" for value in os.getloadavg())
        except (OSError, AttributeError):
            load = "n/a"
        lines.append(f"**CPU** {temp_text} · **Load** {load}")

        memory = read_meminfo()
        if memory:
            total, available = memory
            used_percent = 100 * (total - available) / total if total else 0
            lines.append(f"**Memory** {(total - available) / 1048576:.1f} / {total / 1048576:.1f} GB ({used_percent:.0f}%)")
            if used_percent >= MEMORY_WARN_PERCENT:
                problems.append(f"memory {used_percent:.0f}% used")
        try:
            usage = shutil.disk_usage("/")
            disk_percent = 100 * usage.used / usage.total
            lines.append(f"**Disk** {usage.used / 1e9:.0f} / {usage.total / 1e9:.0f} GB ({disk_percent:.0f}%)")
            if disk_percent >= DISK_WARN_PERCENT:
                problems.append(f"disk {disk_percent:.0f}% full")
        except OSError:
            lines.append("**Disk** n/a")

        power = parse_throttled(run_text(["vcgencmd", "get_throttled"]))
        if power is None:
            power_text = "n/a"
        else:
            now, since = power
            if now:
                power_text = "⚠️ " + ", ".join(now) + " **now**"
                problems.append("Pi is " + ", ".join(now) + " right now")
            elif since:
                power_text = "✅ OK now (earlier since boot: " + ", ".join(since) + ")"
            else:
                power_text = "✅ OK"
        pi_uptime = read_pi_uptime()
        lines.append(f"**Power** {power_text} · **Pi uptime** {format_duration(pi_uptime) if pi_uptime is not None else 'n/a'}")
        return "\n".join(lines), problems

    async def _service_section(self) -> tuple[str, list[str]]:
        problems: list[str] = []
        restarts = await asyncio.to_thread(run_text, ["systemctl", "show", SERVICE_NAME, "-p", "NRestarts", "--value"])
        lines = [f"**Crash restarts** {restarts if restarts is not None else 'n/a'}"]
        run = await asyncio.to_thread(recent_update_lines)
        if run:
            lines.append(f"**Last updater run:** `{run[-1]}`")
            if update_run_has_problem(run):
                problems.append("last update run reported a problem")
        else:
            lines.append("**Last updater run:** no log entries found")
        return "\n".join(lines), problems

    async def _share_section(self) -> tuple[str, list[str]]:
        cog = self.bot.get_cog("PhotoSaver")
        if cog is None:
            return "⚪ PhotoSaver not loaded", []
        try:
            await asyncio.to_thread(cog.store.verify)
        except Exception:
            return "❌ Network share **not mounted or not verified**; photo saving is paused", ["photo share unavailable"]
        problems: list[str] = []
        probe = getattr(cog.store, "probe_write", None)
        if probe is None:
            lines = ["✅ Mounted and verified"]
        else:
            ok, code = await asyncio.to_thread(run_write_probe, cog.store)
            if ok:
                lines = ["✅ Mounted, verified and **writable** (live write test passed)"]
            else:
                lines = [f"❌ **{PHOTO_MESSAGES[code]}** (live write test failed)"]
                problems.append(PHOTO_MESSAGES[code].lower())
        health = getattr(self.bot, "photo_health", None)
        if health is not None:
            stats = health.stats()
            when = "never" if stats["last_save_ts"] is None else f"{format_duration(time.time() - stats['last_save_ts'])} ago"
            lines.append(f"**Photos saved since restart** {stats['saves_ok']} · **failed** {stats['saves_failed']} · **last saved** {when}")
            if stats["problems_24h"]:
                parts = ", ".join(f"{name} ×{count}" for name, count in sorted(stats["problems_24h"].items()))
                lines.append(f"**Problems seen (24h):** {parts}")
            for code in health.issues():
                text = PHOTO_MESSAGES[code].lower()
                if text not in problems:
                    problems.append(text)
            if health.issues():
                lines.append("⚠️ **Active alert** (shown as the red border on the photo viewer): "
                             + "; ".join(PHOTO_MESSAGES[code] for code in health.issues()))
        return "\n".join(lines), problems

    async def _ark_section(self) -> tuple[str, list[str]]:
        players = self.bot.get_cog("ArkPlayers")
        if players is not None and getattr(players, "polling_enabled", False):
            return self._ark_from_poller(players)
        return await self._ark_live_check()

    def _perf_lines(self) -> tuple[list[str], list[str]]:
        """RCON speed and server FPS from the performance log (nothing when it is not recording)."""
        perf = getattr(shared_ark_service(self.bot), "perf", None)
        if perf is None or not getattr(perf, "available", False):
            return [], []
        lines: list[str] = []
        problems: list[str] = []

        def clock(ts):
            return datetime.fromtimestamp(ts).strftime("%I:%M %p").lstrip("0")

        rcon = perf.rcon_summary(24)
        if rcon:
            phases = ""
            if rcon.get("command_median_ms") is not None:
                phases = (f" (connect {(rcon['connect_median_ms'] or 0) / 1000:.1f}s · login {(rcon['auth_median_ms'] or 0) / 1000:.1f}s"
                          f" · command {rcon['command_median_ms'] / 1000:.1f}s)")
            lines.append(f"**RCON speed (24h)** median {rcon['median_ms'] / 1000:.1f}s{phases} · p95 {rcon['p95_ms'] / 1000:.1f}s · "
                         f"slowest {rcon['max_ms'] / 1000:.1f}s at {clock(rcon['max_ts'])} · failed {rcon['failures']}/{rcon['calls']}")
        else:
            lines.append("**RCON speed (24h)** no calls recorded yet")
        game = perf.game_summary(24)
        if game:
            horde = f" ({game['stalled_with_horde']} during horde activity)" if game["stalled_minutes"] and game["stalled_with_horde"] else ""
            lines.append(f"**Server FPS (24h)** typical {game['typical_fps']:.0f} · worst minute {game['worst_fps']:.1f} at "
                         f"{clock(game['worst_ts'])} · stalled minutes {game['stalled_minutes']}{horde}")
            recent = perf.recent_fps(5)
            if recent is not None and recent < STALL_FPS:
                problems.append(f"ARK server stalling (about {recent:.1f} FPS)")
        return lines, problems

    def _ark_from_poller(self, players) -> tuple[str, list[str]]:
        """Use the player poller's own recent results: no extra RCON load on the game server,
        and no queueing behind the bot's other RCON calls."""
        problems: list[str] = []
        failures = getattr(players, "_rcon_failures", 0)
        snapshot = getattr(players, "latest_snapshot", None)
        last_ok = getattr(players, "last_success", None)
        age = f"{format_duration(time.monotonic() - last_ok)} ago" if last_ok is not None else "none yet"
        if failures == 0 and snapshot is not None:
            line = f"**RCON** ✅ responding · **Players online** {len(snapshot)} · **Last good poll** {age}"
        elif failures == 0:
            line = "**RCON** ⚪ waiting for the first poll"
        else:
            line = f"**RCON** ⚠️ slow or not responding · **Failed polls in a row** {failures} · **Last good poll** {age}"
            problems.append(f"ARK RCON slow or failing ({failures} failed polls in a row)")
        outage = bool(getattr(players, "_outage_announced", False))
        text = f"{line}\n**Outage state** {'🔴 offline announced' if outage else '🟢 none'}"
        extra, extra_problems = self._perf_lines()
        problems.extend(extra_problems)
        return "\n".join([text] + extra), problems

    async def _ark_live_check(self) -> tuple[str, list[str]]:
        """Fallback when player polling is off: one live RCON status call."""
        problems: list[str] = []
        try:
            status = await asyncio.wait_for(shared_ark_service(self.bot).status(), STATUS_TIMEOUT)
        except asyncio.TimeoutError:
            return f"⚠️ RCON busy or slow (no answer within {STATUS_TIMEOUT:.0f}s)", ["ARK RCON busy or slow"]
        if not status.reachable:
            lines = [f"**RCON** ❌ unreachable ({status.error})"]
            problems.append("ARK RCON unreachable")
        elif not status.authenticated:
            lines = ["**RCON** ⚠️ reachable, authentication failed or not configured"]
            problems.append("ARK RCON not authenticated")
        else:
            lines = [f"**RCON** ✅ reachable and authenticated · **Players online** {len(status.players)}"]
        extra, extra_problems = self._perf_lines()
        lines.extend(extra)
        problems.extend(extra_problems)
        return "\n".join(lines), problems

    def _relay_section(self) -> tuple[str, list[str]]:
        chat = self.bot.get_cog("ArkChat")
        players = self.bot.get_cog("ArkPlayers")
        chat_mod = _cog_module(chat) if chat else None
        players_mod = _cog_module(players) if players else None
        flags = (
            f"**To Discord** {_flag(getattr(chat_mod, 'RELAY_TO_DISCORD', False))} · "
            f"**To ARK** {_flag(getattr(chat_mod, 'RELAY_TO_ARK', False))} · "
            f"**Join/leave posts** {_flag(getattr(players_mod, 'ENABLED', False))}\n"
            f"**Deaths** {_flag(DEATH_TRACKING_ENABLED)} · **Stats** {_flag(STATS_ENABLED)} · "
            f"**ChatGPT** {_flag('cogs.chat' in self.bot.extensions)}"
        )
        if chat is None:
            return flags + "\nRelay cog not loaded.", []
        c = chat.counters
        totals = (
            f"since restart, both directions: received {c.received} · queued {c.queued} · sent {c.sent} · "
            f"rejected {c.rejected} · failed {c.failed} · duplicates {c.duplicate} · queue-full {c.queue_full}"
        )
        reasons = ", ".join(f"{name} {count}" for name, count in sorted(c.reject_reasons.items()))
        text = f"{flags}\n**Relay counters** ({totals})"
        if reasons:
            text += f"\n**Rejected because:** {reasons}"
        return text, []

    async def build_embed(self) -> discord.Embed:
        sections = (
            ("🤖 Bot", self._bot_section),
            ("🍓 Raspberry Pi", self._pi_section),
            ("🔄 Service and updates", self._service_section),
            ("📷 Photo share", self._share_section),
            ("🦖 ARK server", self._ark_section),
            ("💬 Features and relay", self._relay_section),
        )
        embed = discord.Embed(title="🩺 BlittzBot status", timestamp=discord.utils.utcnow())
        problems: list[str] = []
        for name, collect in sections:
            try:
                result = collect()
                if asyncio.iscoroutine(result):
                    result = await result
                text, found = result
            except Exception:
                log.warning("botstatus section %r failed", name, exc_info=True)
                text, found = "unavailable", []
            embed.add_field(name=name, value=text[:1024], inline=False)
            problems.extend(found)
        if problems:
            embed.description = "⚠️ **Needs attention:** " + "; ".join(problems)
            embed.colour = discord.Colour.orange()
        else:
            embed.description = "✅ Everything looks healthy."
            embed.colour = discord.Colour.green()
        embed.set_footer(text="Owner-only • private to you")
        return embed

    @app_commands.default_permissions(administrator=True)  # hidden from non-admins; the owner check below still applies
    @app_commands.command(name="botstatus", description="Owner: private bot, Pi and ARK health report")
    async def botstatus(self, interaction: discord.Interaction):
        if not OWNER_ID or interaction.user.id != OWNER_ID:
            return await interaction.response.send_message("🔒 Owner only.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(embed=await self.build_embed(), ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(BotStatus(bot))
