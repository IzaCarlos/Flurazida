# Standard Library Imports
import asyncio
import base64
import config
import io
import json
import math
import os
import platform
import psutil
import random
import re
import subprocess
import threading
import time
import urllib.parse
import secrets
import platform
from datetime import timezone, timedelta, datetime
from typing import Optional


# Third-Party Imports
import aiohttp
import discord
from discord.ext import commands
from discord import app_commands, Interaction, Embed


# Local Imports
import services.cloudflare_ping as cf
import config
from config import cooldown, IS_ALPHA
from extraconfig import BOT_OWNER
from logging_modules.custom_logger import get_logger
from utils.roll_logic import execute_roll
from utils.eightball_responses import EIGHTBALL_RESPONSES
from utils.duration import parse_duration
from database.manager import add_reminder, get_due_reminders, delete_reminder
from discord.ext import tasks

log = get_logger()

# Constants/cache

exchange_cache = {}
CACHE_DURATION = 86400
MAX_AMOUNT = 1e8
MAX_VALUE = 1e8
MAX_SIMPLE_ROLL_BREAKDOWN = 1500
DEFAULT_HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json, text/html;q=0.9",
}

_URBAN_BLOCKED_RE = re.compile(
    r"\b(?:"
    r"n[i1!|l*]+[g9]{2,}[e3a4@u]+[hrsz]*"
    r"|f[a@4*]+[g9]{2,}(?:[o0e3i1]*t)?s*"
    r"|k[i1!|]+k[e3]+s*"
    r"|ch[i1!|]+nks*"
    r"|sp[i1!|]+cs*"
    r"|tr[a@4]+nn(?:y|ies)"
    r"|r[e3]+t[a@4]+rd(?:ed|s)?"
    r")\b",
    re.IGNORECASE,
)


def _is_urban_entry_safe(entry: dict) -> bool:
    for field in ("word", "definition", "example"):
        val = entry.get(field) or ""
        # Strip Urban Dictionary [bracket] markup before checking boundaries
        cleaned = val.replace("[", "").replace("]", "")
        if _URBAN_BLOCKED_RE.search(cleaned):
            return False
    return True


def format_simple_roll_message(mention: str, dice: str, total, breakdown: str) -> str:
    if breakdown and breakdown != str(total):
        if breakdown.startswith("[") and breakdown.endswith("]"):
            breakdown = breakdown[1:-1]
        if len(breakdown) > MAX_SIMPLE_ROLL_BREAKDOWN:
            breakdown = breakdown[:MAX_SIMPLE_ROLL_BREAKDOWN - 3] + "..."
        return f"{mention} rolled `{dice}`: {breakdown}. Total: **{total}**"
    return f"{mention} rolled `{dice}`: **{total}**"

# Commands

class FunCommands(app_commands.Group):
    def __init__(self, bot):
        super().__init__(name="fun", description="Fun commands like dice rolling, 8ball, ping, etc.")
        self.bot = bot
        self.process = psutil.Process(os.getpid())
        psutil.cpu_percent(interval=None) 
        # channel_id: (comic_num, timestamp)
        self.xkcd_history = {}
        # Per-user dice roll failure counter — cleared every 10 minutes
        self._roll_fail_cache = {}
        self._clear_roll_fail_cache.start()

    def cog_unload(self):
        self._clear_roll_fail_cache.cancel()

    @tasks.loop(minutes=10)
    async def _clear_roll_fail_cache(self):
        self._roll_fail_cache.clear()
    # table tennis?
    @app_commands.command(name="ping", description="Check the bot's response time!")
    @cooldown(cl=10, tm=30.0, ft=3)
    async def ping(self, interaction: discord.Interaction):
        start_time = time.perf_counter()
        log.trace(f"Ping invoked by {interaction.user.id}")
        await interaction.response.defer(ephemeral=False)
        end_time = time.perf_counter()
        thinking_time = (end_time - start_time) * 1000
        latency = round(self.bot.latency * 1000, 2)

        embed = discord.Embed(title="🏓 Pong!", color=0x00FF00)
        embed.add_field(name="📡 API Latency", value=f"`{latency} ms`", inline=True)
        embed.add_field(name="⏳ Thinking Time", value=f"`{thinking_time:.2f} ms`", inline=True)

        # Detect environment (used for IPv6 handling)
        is_railway = "RAILWAY_PROJECT_ID" in os.environ
        is_docker = os.path.exists("/.dockerenv")

        try:
            cf_cache = await cf.get_cached_pings() or {}
            ipv4 = cf_cache.get("ipv4")
            ipv6 = cf_cache.get("ipv6")
            ts = cf_cache.get("ts")

            # IPv4 RTT
            embed.add_field(
                name="🟠 CF IPv4 RTT",
                value=f"`{ipv4:.1f} ms`" if ipv4 is not None else "N/A",
                inline=False,
            )

            # IPv6 RTT or reason it's missing
            if ipv6 is not None:
                embed.add_field(name="🟣 CF IPv6 RTT", value=f"`{ipv6:.1f} ms`", inline=False)
            else:
                if is_docker:
                    ipv6_text = "Not available, Docker lacks IPv6"
                else:
                    ipv6_text = "N/A"
                embed.add_field(name="🟣 CF IPv6 RTT", value=ipv6_text, inline=False)

            # Footer with timestamp and environment note
            footer_note = []
            if ts:
                footer_note.append(
                    f"CF cached: {datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S')}"
                )
            if is_railway:
                footer_note.append("Running on Railway (IPv6 Enabled)")
            elif is_docker:
                footer_note.append("Running in Docker (IPv6 disabled)")

            if footer_note:
                embed.set_footer(text=" | ".join(footer_note))

        except Exception as e:
            log.warning(f"Cloudflare ping cache read failed: {e}")
            embed.add_field(name="🟠 CF RTT", value="Unavailable", inline=False)

        await interaction.followup.send(embed=embed, ephemeral=False)

    # the bane of my existance
    @app_commands.command(name="roll", description="Roll a set of dice!")
    @app_commands.describe(dice="Dice expression to roll, type 'help' for syntax.", expand="Show detailed breakdown of the roll")
    @cooldown(cl=5, tm=20.0, ft=3)
    async def roll(self, interaction: discord.Interaction, dice: str, expand: bool = False):
        await interaction.response.defer(ephemeral=False)
        log.trace(f"Roll invoked by {interaction.user.id}: {dice}")

        # Quick help
        if dice.strip().lower() == "help":
            help_pages = [
                {
                    "title": "🎯 Basics & 🔄 Rerolls",
                    "fields": [
                        ("🎯 Basics", "`d20` / `1d20` — roll 1 twenty-sided die\n`2d6+5` — roll 2d6 and add 5\n`d%` — percentile die (1-100)\n`2d6*2`, `2d6-3` — arithmetic on pools"),
                        ("🔄 Rerolls", "`2d6r1` — reroll 1s (infinite)\n`2d6ro1` — reroll 1s (once)\n`2d6r<3` — reroll below 3\n`2d6r[1,2]` — reroll 1s and 2s\n`2d6r[1,2]o` — reroll list, once")
                    ]
                },
                {
                    "title": "💥 Exploding & 📊 Keep / Drop",
                    "fields": [
                        ("💥 Exploding", "`4d6!` — explode on max face\n`4d6!!` — compound explode\n`4d6!p` — penetrating explode\n`4d6!>4` — explode on 5+\n`4d6![6: 2d6, 5: 1d8]` — cascade"),
                        ("📊 Keep / Drop", "`4d6kh3` — keep highest 3\n`4d6kl1` — keep lowest 1\n`4d6dh1` / `4d6dl1` — drop high/low\n`4d6k[gt3]` — keep dice > 3\n`4d6k[neq1,neq6]` — predicate keep")
                    ]
                },
                {
                    "title": "✅ Successes/Failures & 🧮 Advanced",
                    "fields": [
                        ("✅ Successes & Failures", "`5d10>=8` — count successes ≥ 8\n`5d10>=8f1` — minus failures on 1s\n`5d10>=8f<=2` — failures ≤ 2"),
                        ("🧮 Advanced", "`4d6&2+3` — add 3 to first 2 dice\n`5d10[0]` — lowest die (index)\n`5d10[1:3]` — slice sorted pool\n`(4d6) vs (3d8)` — opposed rolls")
                    ]
                },
                {
                    "title": "🔗 Macros & 🏷️ Labels",
                    "fields": [
                        ("🔗 Sequences & Macros", "`[1d6 -> d8]` — chain rolls\n`adv(n) = nd20kh1; adv(2)+5`\nDefine macros, call nested: `f(f(2))`"),
                        ("🏷️ Labels & Conditionals", "`(2d6+3):hit` — label a result\n`if hit>10 then 2d8 else 1d8`\nReference labels in expressions")
                    ]
                },
                {
                    "title": "🎰 Patterns & 🔀 Dependent Dice",
                    "fields": [
                        ("🎰 Patterns & Weights", "`4d6{3-of-a-kind: +5}` — set bonus\n`5d6{straight: x2}` — multiply\n`1d6{1:10, 6:100}` — remap faces"),
                        ("🔀 Dependent Dice", "`4d6[r=1: 1d4]` — if any raw 1, +1d4\n`4d6[all=6: x2]` — if all 6s, x2\n`4d6[count>=3: 1d8]` — count trigger")
                    ]
                },
                {
                    "title": "🤯 Jesus Mode Examples",
                    "fields": [
                        ("Baby's First Roll", "`d20` — Classic, simple, clean."),
                        ("The Stat Roller", "`4d6kh3` — Roll 4d6, keep the highest 3."),
                        ("Overkill Fireball", "`8d6![6: 2d6]r1` — Roll 8d6. Reroll 1s. If you roll a 6, it explodes into 2 more d6s!"),
                        ("The Casino", "`5d6{full-house: +10, straight: x2}` — Roll 5d6. If it's a full house, add 10. If it's a straight, double the total."),
                        ("Absolute Jesus Mode", "`adv(n,s) = nd20kh1+s; if adv(2,5)>=18 then 4d6[all=6: x2] else 1d4` — Define a macro for advantage with a modifier. If it beats 18, roll a nuke that doubles on max rolls. Otherwise, take 1d4 damage in shame.")
                    ]
                }
            ]

            def get_roll_help_embed(page: int):
                embed = discord.Embed(
                    title=f"🎲 Dice Roller Syntax ({page+1}/{len(help_pages)})",
                    description="Flurazide's dice roller supports advanced TTRPG notation.\nPass `expand=True` for a detailed breakdown.",
                    color=0x3498db
                )
                page_data = help_pages[page]
                for name, value in page_data["fields"]:
                    embed.add_field(name=name, value=value, inline=False)
                embed.set_footer(text="Tip: pass expand=True for a full breakdown of any roll.")
                return embed

            class RollHelpView(discord.ui.View):
                def __init__(self):
                    super().__init__(timeout=60)
                    self.page = 0
                    self.total_pages = len(help_pages)

                @discord.ui.button(label="⬅️", style=discord.ButtonStyle.secondary)
                async def prev(self, i: discord.Interaction, b: discord.ui.Button):
                    if self.page > 0:
                        self.page -= 1
                        await i.response.edit_message(embed=get_roll_help_embed(self.page), view=self)
                    else:
                        await i.response.defer()

                @discord.ui.button(label="❌", style=discord.ButtonStyle.danger)
                async def close(self, i: discord.Interaction, b: discord.ui.Button):
                    await i.response.edit_message(content="Help menu closed.", embed=None, view=None)

                @discord.ui.button(label="➡️", style=discord.ButtonStyle.secondary)
                async def next(self, i: discord.Interaction, b: discord.ui.Button):
                    if self.page < self.total_pages - 1:
                        self.page += 1
                        await i.response.edit_message(embed=get_roll_help_embed(self.page), view=self)
                    else:
                        await i.response.defer()

                async def on_timeout(self):
                    for item in self.children:
                        item.disabled = True

            await interaction.followup.send(embed=get_roll_help_embed(0), view=RollHelpView(), ephemeral=False)
            return

        # Execute roll using roll_logic.py
        try:
            roll_result = execute_roll(dice)
        except ValueError as e:
            # Track per-user failures for contextual help hint
            uid = interaction.user.id
            if not hasattr(self, '_roll_fail_cache'):
                self._roll_fail_cache = {}
            self._roll_fail_cache[uid] = self._roll_fail_cache.get(uid, 0) + 1
            error_msg = f"❌ **{str(e)}**"
            if self._roll_fail_cache[uid] >= 2:
                error_msg += "\n💡 Stuck? Try passing `help` as the dice expression."
            await interaction.followup.send(error_msg, ephemeral=False)
            return
        except Exception as e:
            log.error(f"Error executing roll: {e}", exc_info=True)
            await interaction.followup.send("❌ **An error occurred while rolling dice.**", ephemeral=False)
            return

        # Clear fail counter on success
        if hasattr(self, '_roll_fail_cache') and interaction.user.id in self._roll_fail_cache:
            del self._roll_fail_cache[interaction.user.id]

        total = roll_result["total"]
        breakdown = roll_result["breakdown"]

        # CONTRACTED (simple): "@user rolled `expr`: each die. Total: **total**"
        if not expand:
            await interaction.followup.send(
                format_simple_roll_message(interaction.user.mention, dice, total, breakdown),
                ephemeral=False
            )
            return

        # EXPANDED: Build rich embed with breakdown
        embed = discord.Embed(
            title=f"🎲 Dice Roll — {interaction.user.display_name}",
            color=0x3498db
        )
        embed.add_field(name="📝 Expression", value=f"`{dice}`", inline=True)
        embed.add_field(name="🎯 Result", value=f"**{total}**", inline=True)

        # Breakdown — truncate if too long for embed field
        if len(breakdown) > 900:
            breakdown_display = breakdown[:897] + "..."
        else:
            breakdown_display = breakdown
        embed.add_field(name="🔍 Breakdown", value=f"```{breakdown_display}```", inline=False)

        embed.set_footer(text=f"Dice rolled: {dice}")

        # Size-check for Discord limits
        total_embed_length = (
            len(embed.title or "") +
            len(embed.description or "") +
            sum((len(field.name or "") + len(field.value or "")) for field in embed.fields) +
            (len(embed.footer.text or "") if embed.footer else 0)
        )
        if total_embed_length > 6000 or any(len(field.value) > 1024 for field in embed.fields):
            file = io.BytesIO(json.dumps(embed.to_dict(), indent=2).encode('utf-8'))
            error_embed = discord.Embed(title="🎲 Dice Roll (Output to File)", color=0x3498db)
            error_embed.add_field(
                name="📝 Expression", value=f"`{dice}`", inline=True
            )
            error_embed.add_field(
                name="🎯 Result", value=f"**{total}**", inline=True
            )
            error_embed.add_field(
                name="⚠️ Note",
                value="Full breakdown exceeded Discord's size limit — see attached file.",
                inline=False
            )
            error_embed.set_footer(text=f"Dice rolled: {dice}")
            await interaction.followup.send(
                embed=error_embed,
                file=discord.File(file, filename="dice_roll_breakdown.json"),
                ephemeral=False
            )
            file.close()
        else:
            await interaction.followup.send(embed=embed, ephemeral=False)

    @app_commands.command(name="8ball" , description="Ask the magic 8-ball a question!")
    @cooldown(cl=5, tm=20.0, ft=3)
    async def eight_ball(self, interaction: discord.Interaction, question: str):
        await interaction.response.defer(ephemeral=False)
        log.trace(f"8ball invoked by {interaction.user.id}: {question}")
        if not question:
            return await interaction.followup.send("❌ **I'm not a mind reader! Ask a question!**", ephemeral=True)
        
        index = secrets.randbelow(len(EIGHTBALL_RESPONSES))  # Using secrets for better randomness
        answer = EIGHTBALL_RESPONSES[index]
        embed = discord.Embed(title="🎱 Magic 8-Ball", color=0x3498db)
        embed.add_field(name="Question", value=f"`{question}`", inline=False)
        embed.add_field(name="Answer", value=f"`{answer}`", inline=False)
        await interaction.followup.send(embed=embed, ephemeral=False)

    @app_commands.command(name="hack", description="Hack another user! Totally 100% legit.")
    @cooldown(cl=60, tm=25.0, ft=3)
    async def hack(self, interaction: discord.Interaction, target: discord.Member):
        log.trace(f"Hack invoked by {interaction.user.id} on {target.id}")
        await interaction.response.defer(ephemeral=False)

        if target == interaction.user:
            return await interaction.followup.send("❌ You can't hack yourself (unless you want to be roasted by your own IP).", ephemeral=True)

        # Tiny friendly disclaimer so we dont get banished by discord
        disclaimer = "-# ⚠️ **Disclaimer:** This is a simulated gag — no personal data is accessed or stored."
        msg = await interaction.followup.send(f"💻 Initializing hack sequence on {target.mention}...\n{disclaimer}", ephemeral=False)
        try:
            msg = await interaction.original_response()
        except Exception:
            # fallback if original_response not available
            pass

        # Flavorful staged messages
        stages = [
            "Establishing connection via Mcdonald's wifi",
            "Verifying captcha by yelling at the screen",
            "Scanning ports (why are there so many open ports?)",
            "Bypassing cookie consent... delicious crumbs detected",
            "Probing social media for embarrassing karaoke clips",
            "Cracking password (this is probably 'password123' tbh)",
            "Injecting tasteful malware (just kidding, it's glitter)",
            "Compiling list of suspiciously common hobbies...",
            "Accessing private folder: `mildly_awkward_memes/`",
            "Checking clipboard history... oh no...",
            "Uploading hypebeast.exe to cloud (takes a sec)",
            "Downloading more ram...",
            "Planting digital cactus 🌵 — can't remove remotely, oops",
            "Consulting stackoverflow...",
            "Printing final report into the shredder"
        ]

        # Randomized leak pool (completely fictional/fake)
        fake_emails = [
            f"{target.name.lower()}{random.randint(1,999)}@example.com",
            f"{target.name.lower()}.{random.randint(10,99)}@mailinator.com",
            f"{target.name[0].lower()}{secrets.token_hex(2)}@nope.invalid"
        ]
        fake_passwords = [
            "hunter2", "ilovepizza", "correcthorsebatterystaple", "123456789", "letmeinpls",
            "password123", "iloveyou", "123456", "qwerty", "password", "admin", "adminlecom",
            "admin123", "Aa123123"
        ]
        fake_ips = [
            f"10.{random.randint(0,255)}.{random.randint(0,255)}.{random.randint(0,255)}",
            f"172.1{random.randint(6,31)}.{random.randint(0,255)}.{random.randint(0,255)}"
        ]
        fake_files = [
            "mildly_awkward_meme.png", 
            "favorite_thanksgiving_dish.txt", 
            "guitar_solo.mid", 
            "shopping_list.xlsx", 
            "super_duper_secret.py",
            "school_grades.pdf",
            "mcdonalds_receipt.jpg",
            "amazon_orders.html",
            "coffee_recepie.txt",
            "chatgpt_chats.xlsx",
            "pc_specs.txt",
            "theory_of_everything.pdf",
            "proof_that_i_am_not_a_robot.txt"
            ]

        progress = 0
        bar_len = 20

        # chance to "backfire" on the invoker (comedic)
        backfire = random.random() < 0.03  # 3% chance to backfire
        if backfire:
            final_status = "BACKFIRE"
            final_text = f"💥 Whoops — security flagged your machine! You got pwned instead. Better luck next time, {interaction.user.mention}."
        else:
            final_status = "SUCCESS"
            final_text = f"✅ Hack complete! Collected a tasteful pile of totally-fictional evidence on {target.display_name}."

        # perform stages with progress updates
        total = random.randint(4, 6)
        for i, stage in enumerate(random.sample(stages, k=total)):
            progress = int(((i + 1) / total) * 95)
            blocks = "█" * (progress * bar_len // 100)
            spaces = "░" * (bar_len - len(blocks))
            content = f"💻 Hacking **{target.display_name}**...\n`[{blocks}{spaces}] {progress}%`\n🔧 {stage}"
            await msg.edit(content=content)
            await asyncio.sleep(random.uniform(0.9, 1.6))

        # final flash to 100
        progress = 100
        blocks = "█" * bar_len
        await asyncio.sleep(0.6)
        try:
            await msg.edit(content=f"💻 Hacking **{target.display_name}**...\n`[{blocks}] 100%`\n🎯 Finalizing...")
        except Exception:
            pass
        await asyncio.sleep(0.9)

        # Build a quirky embed of fake 'leaked' info (strictly fictional)
        embed = discord.Embed(title=f"📂 Leak — {target.display_name}", color=0xE74C3C)
        if backfire:
            embed.description = final_text
            embed.add_field(name="Effect", value="You have been roasted. Console: `¯\\_(ツ)_/¯`", inline=False)
            embed.add_field(name="Remediation", value="Reboot, unplug, *maybe* beg for mercy.", inline=False)
        else:
            embed.add_field(name="Primary Email", value=random.choice(fake_emails), inline=True)
            embed.add_field(name="Favorite Password (leaked)", value=random.choice(fake_passwords), inline=True)
            embed.add_field(name="Last Known IP", value=random.choice(fake_ips), inline=True)
            embed.add_field(name="Top Secret Files", value=", ".join(random.sample(fake_files, (random.randint(1, 5)))), inline=False)
            embed.add_field(name="Note", value="All fake data!", inline=False)
            embed.set_footer(text=final_text)

        # Final send/replace
        try:
            await msg.edit(content=None, embed=embed)
        except Exception:
            # fallback: send as a new message
            await interaction.followup.send(embed=embed)

        return

    @app_commands.command(name="info", description="Get information about the bot.")
    @cooldown(cl=5, tm=20.0, ft=3)
    async def info_of_bot(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=False)
        log.trace(f"Info invoked by {interaction.user.id}")
        bot_user = self.bot.user

        now = time.time()
        bot_start_time = getattr(self.bot, "start_time", time.time())
        if bot_start_time is None:
            uptime_seconds = 0
        else:
            uptime_seconds = int(now - bot_start_time)

        if platform.system() == "Windows" and platform.release() == "11":
            System = "Loc. Machine Testing"
        elif platform.system() == "Linux":
            System = "VPS/Railway Hosting"
        else:
            System = "Other"

        def count_all_slash_commands(commands_list):
            total = 0
            for cmd in commands_list:
                if isinstance(cmd, discord.app_commands.ContextMenu):
                    continue
                elif isinstance(cmd, discord.app_commands.Group):
                    total += len(cmd._children)
                else:
                    total += 1
            return total

        def format_uptime(seconds):
            days, seconds = divmod(seconds, 86400)
            hours, seconds = divmod(seconds, 3600)
            minutes, seconds = divmod(seconds, 60)
            parts = []
            if days: parts.append(f"{days}d")
            if hours: parts.append(f"{hours}h")
            if minutes: parts.append(f"{minutes}m")
            parts.append(f"{seconds}s")
            return " ".join(parts)

        # Get fun fact
        fun_fact = "Fetching fun fact..."
        session = self.bot.http_session
        if session:
            try:
                async with session.get("https://uselessfacts.jsph.pl/random.json?language=en", headers=DEFAULT_HTTP_HEADERS, timeout=10) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        fun_fact = data.get("text", "No fun fact found.")
                    else:
                        fun_fact = "Could not fetch fun fact."
            except Exception:
                fun_fact = "Error fetching fun fact."

        embed = discord.Embed(
            title=f"🤖 Bot Info: {bot_user.name}",
            description="Here's some info about me, your friendly bot!",
            color=0x3498db
        )
        embed.set_thumbnail(url=bot_user.avatar.url if bot_user.avatar else None)
        embed.add_field(name="🆔 Bot ID", value=f"`{bot_user.id}`", inline=True)
        embed.add_field(name="👤 Created By", value="Iza Carlos (`_izacarlos`)", inline=True)
        embed.add_field(
            name="📅 Created At",
            value=f"`{bot_user.created_at.strftime('%Y-%m-%d %H:%M:%S')}`",
            inline=False
        )
        embed.add_field(
            name="🛠️ Commands",
            value=f"`{count_all_slash_commands(self.bot.tree.get_commands())}` slash commands available",
            inline=True
        )
        embed.add_field(
            name="⏳ Uptime",
            value=f"`{format_uptime(uptime_seconds)}`",
            inline=True
        )
        embed.add_field(
            name="💻 Python Version",
            value=f"`{platform.python_version()}`",
            inline=True
        )
        embed.add_field(
            name="🖥️ Host OS",
            value=f"`{platform.system()} {platform.release()}` ",
            inline=True
        )
        embed.add_field(
            name="💾 Hosting Env.",
            value=f"`{System}`",
            inline=True
        )
        embed.add_field(
            name="📋 Terms of Service",
            value="[View Terms of Service](https://tonic.up.railway.app/viewer.html?bot=flurazide&page=tos)",
            inline=False
        )
        embed.add_field(
            name="🔒 Privacy policy",
            value="[View Privacy policy](https://tonic.up.railway.app/viewer.html?bot=flurazide&page=privacy)",
            inline=False
        )
        embed.set_footer(text=f"Fun Fact: {fun_fact}")

        await interaction.followup.send(embed=embed, ephemeral=False)
    # stupid dum dum discord reserves bot_ for their own shit, i'm angry
    
    @app_commands.command(name="serverinfo", description="Get information about current server")
    @cooldown(cl=5, tm=20.0, ft=3)
    async def serverinfo(self, interaction: discord.Interaction, hidden: bool = False):
        await interaction.response.defer(ephemeral=False)
        log.trace(f"Serverinfo invoked by {interaction.user.id}")
        guild = interaction.guild
        embed = discord.Embed(
            title=f"{guild.name} Info",
            color=0x5865f2
        )

        # Server icon
        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        else:
            embed.set_thumbnail(url=None)

        # Owner
        owner = guild.owner
        if not owner:
            try:
                owner = await self.bot.fetch_user(guild.owner_id)
            except Exception:
                owner = None
        owner_display = owner.mention if owner else f"`{guild.owner_id}`"

        embed.add_field(name="Server ID", value=str(guild.id), inline=False)
        embed.add_field(name="Owner", value=owner_display, inline=True)
        embed.add_field(name="Member Count", value=str(guild.member_count), inline=True)
        embed.add_field(
            name="Created At",
            value=guild.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            inline=False
        )
        embed.add_field(name="Roles", value=str(len(guild.roles)), inline=True)
        embed.add_field(name="Channels", value=str(len(guild.channels)), inline=True)
        embed.add_field(name="Boosts", value=str(getattr(guild, "premium_subscription_count", 0)), inline=True)
        
        # Member counts - chunk on demand if not already cached
        total_members = guild.member_count
        if not guild.chunked:
            try:
                await guild.chunk()
            except Exception:
                pass  # Chunking can fail if members intent is restricted; fall back gracefully

        if guild.members:
            bot_count = sum(1 for m in guild.members if m.bot)
            human_count = total_members - bot_count
        else:
            # Fallback if chunking failed or members unavailable
            bot_count = "?"
            human_count = "?"

        embed.add_field(name="Total Members", value=str(total_members), inline=True)
        embed.add_field(name="Humans", value=str(human_count), inline=True)
        embed.add_field(name="Bots", value=str(bot_count), inline=True)

        # User info (just from interaction.user)
        user = interaction.user
        embed.add_field(
            name=f"Your Info ({user.display_name})",
            value=f"• ID: `{user.id}`\n• Joined: {user.joined_at.strftime('%Y-%m-%d %H:%M:%S') if hasattr(user, 'joined_at') and user.joined_at else 'Unknown'}",
            inline=False
        )

        # Permissions
        user = interaction.user
        if isinstance(user, discord.Member):
            perms = user.guild_permissions
            is_admin = perms.administrator
            is_mod = perms.manage_messages or perms.kick_members or perms.ban_members or perms.manage_guild
            is_owner = user.id == guild.owner_id

            perm_text = []
            if is_owner:
                perm_text.append("Owner")
            elif is_admin:
                perm_text.append("Administrator")
            elif is_mod:
                perm_text.append("Moderator")
            else:
                perm_text.append("Member")

            embed.add_field(
                name="Your Permissions",
                value=", ".join(perm_text),
                inline=True
            )
        else:
            embed.add_field(
                name="Your Permissions",
                value="Unknown (not a guild member)",
                inline=True
            )

        embed.set_footer(text=f"Requested by {user.name} ({user.id})")

        await interaction.followup.send(embed=embed, ephemeral=hidden)

    @app_commands.command(name="letter", description="Generate a random letter.")
    @cooldown(cl=5, tm=20.0, ft=3)
    async def letter(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=False)
        letter = random.choice("abcdefghijklmnopqrstuvwxyz")
        embed = discord.Embed(title="🔤 Random Letter", color=0x3498db)
        embed.add_field(name="Generated Letter", value=f"`{letter}`", inline=False)
        await interaction.followup.send(embed=embed, ephemeral=False) # What are we letter-gatekeeping now?

    @app_commands.command(name="cat", description="Get a random cat image")
    @cooldown(cl=5, tm=20.0, ft=3)
    async def cat(self, interaction: discord.Interaction):
        log.trace(f"Cat invoked by {interaction.user.id}")
        await interaction.response.defer(ephemeral=False)
        session = self.bot.http_session
        if not session:
            log.error("HTTP session missing for cat command")
            await interaction.followup.send("😿 HTTP session not available.", ephemeral=True)
            return
        try:
            async with session.get("https://api.thecatapi.com/v1/images/search", headers=DEFAULT_HTTP_HEADERS, timeout=10) as resp:
                if resp.status != 200:
                    log.error(f"Cat API failed: {resp.status}")
                    await interaction.followup.send("❌ Failed to fetch cat image.", ephemeral=True)
                    return
                data = await resp.json()
        except Exception as e:
            log.error(f"Cat API error: {e}")
            await interaction.followup.send("❌ Error contacting Cat API.", ephemeral=True)
            return

        if not data or "url" not in data[0]:
            await interaction.followup.send("😿 No cat image found.", ephemeral=True)
            return
        cat_url = data[0]["url"]
        cat_id = data[0].get("id", "unknown")
        embed = discord.Embed(title="🐱 Random Cat", color=0x3498db)
        embed.set_image(url=cat_url)
        embed.set_footer(text=f"Cat ID: {cat_id}")
        await interaction.followup.send(embed=embed, ephemeral=False)

    @app_commands.command(name="dog", description="Get a random dog image")
    @cooldown(cl=5, tm=20.0, ft=3)
    async def dog(self, interaction: discord.Interaction):
        log.trace(f"Dog invoked by {interaction.user.id}")
        await interaction.response.defer(ephemeral=False)
        session = self.bot.http_session
        if not session:
            log.error("HTTP session missing for dog command")
            await interaction.followup.send("🐶 HTTP session not available.", ephemeral=True)
            return
        try:
            async with session.get("https://dog.ceo/api/breeds/image/random", headers=DEFAULT_HTTP_HEADERS, timeout=10) as resp:
                if resp.status != 200:
                    log.error(f"Dog API failed: {resp.status}")
                    await interaction.followup.send("🐶 Failed to fetch a dog image.", ephemeral=True)
                    return
                data = await resp.json()
        except Exception as e:
            log.error(f"Dog API error: {e}")
            await interaction.followup.send("🐶 Error contacting Dog API.", ephemeral=True)
            return

        if "message" not in data or not data["message"]:
            await interaction.followup.send("🐶 No dog image found.", ephemeral=True)
            return
        dog_url = data["message"]
        embed = discord.Embed(title="🐶 Random Dog", color=0x3498db)
        embed.set_image(url=dog_url)
        await interaction.followup.send(embed=embed, ephemeral=False)

    @app_commands.command(name="help", description="Get a list of available commands (paginated).")
    @cooldown(cl=2, tm=10.0, ft=3)
    async def help_command(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=False)
        log.trace(f"Help invoked by {interaction.user.id}")

        def walk_commands(commands_list):
            """Flatten commands recursively into (full_name, description) tuples."""
            result = []
            for cmd in commands_list:
                # Skip context menu commands
                if isinstance(cmd, discord.app_commands.ContextMenu):
                    continue
                if isinstance(cmd, discord.app_commands.Group):
                    # recurse into children
                    for child_name, child_cmd in cmd._children.items():
                        full_name = f"{cmd.name} {child_name}"
                        result.append((full_name, child_cmd.description or "No description available"))
                else:
                    result.append((cmd.name, cmd.description or "No description available"))
            return result

        all_cmds = walk_commands(self.bot.tree.get_commands())
        per_page = 12
        total_pages = (len(all_cmds) + per_page - 1) // per_page

        def get_embed(page: int):
            embed = discord.Embed(title="🆘 Help - Available Commands", color=0x3498db)
            embed.description = f"Page {page+1}/{total_pages}\nHere are the commands you can use:"
            start = page * per_page
            end = start + per_page
            for name, desc in all_cmds[start:end]:
                embed.add_field(name=f"/{name}", value=desc, inline=False)
            embed.set_footer(text="Use /<command_name> to execute a command.")
            return embed

        class HelpView(discord.ui.View):
            def __init__(self):
                super().__init__(timeout=60)
                self.page = 0

            @discord.ui.button(label="⏮️", style=discord.ButtonStyle.secondary)
            async def first(self, i, b): self.page = 0; await i.response.edit_message(embed=get_embed(self.page), view=self)
            @discord.ui.button(label="⬅️", style=discord.ButtonStyle.secondary)
            async def prev(self, i, b):
                if self.page > 0: self.page -= 1; await i.response.edit_message(embed=get_embed(self.page), view=self)
                else: await i.response.defer()
            @discord.ui.button(label="❌", style=discord.ButtonStyle.danger)
            async def close(self, i, b): await i.response.edit_message(content="Help menu closed.", embed=None, view=None)
            @discord.ui.button(label="➡️", style=discord.ButtonStyle.secondary)
            async def next(self, i, b):
                if self.page < total_pages-1: self.page += 1; await i.response.edit_message(embed=get_embed(self.page), view=self)
                else: await i.response.defer()
            @discord.ui.button(label="⏭️", style=discord.ButtonStyle.secondary)
            async def last(self, i, b): self.page = total_pages-1; await i.response.edit_message(embed=get_embed(self.page), view=self)
            async def on_timeout(self):
                for item in self.children: item.disabled = True

        await interaction.followup.send(embed=get_embed(0), view=HelpView(), ephemeral=False)

    @app_commands.command(name="pokedex", description="Get information about a Pokémon.")
    @app_commands.describe(pokemon="The name/number of the Pokémon to look up, empty for random")
    @cooldown(cl=10, tm=30.0, ft=3)
    async def pokedex(self, interaction: discord.Interaction, pokemon: str | None = None):
        await interaction.response.defer(ephemeral=False)
        if pokemon is None:
            poke_name = str(random.randint(1, 1025))
        else:
            poke_name = urllib.parse.quote(pokemon.lower().strip(), safe="")
        api_url = f"https://pokeapi.co/api/v2/pokemon/{poke_name}"

        session = self.bot.http_session
        if not session:
            log.error("HTTP session missing for pokedex command")
            await interaction.followup.send("❌ HTTP session not available.", ephemeral=True)
            return
        try:
            async with session.get(api_url, headers=DEFAULT_HTTP_HEADERS, timeout=10) as resp:
                if resp.status != 200:
                    await interaction.followup.send(f"❌ Pokémon `{pokemon}` not found.", ephemeral=True)
                    return
                data = await resp.json()
        except Exception as e:
            log.error(f"PokeAPI error: {e}")
            await interaction.followup.send("❌ Error contacting PokéAPI.", ephemeral=True)
            return

        # Build embed
        embed = discord.Embed(
            title=f"Pokédex Entry: {data['name'].title()} (#{data['id']})",
            color=0x3498db
        )
        sprite_url = data['sprites']['front_default']
        if sprite_url:
            embed.set_thumbnail(url=sprite_url)

        types = ", ".join(t['type']['name'].title() for t in data['types'])
        abilities = ", ".join(a['ability']['name'].title() for a in data['abilities'])
        height_m = data['height'] / 10  # decimeters to meters
        weight_kg = data['weight'] / 10  # hectograms to kilograms

        embed.add_field(name="Type", value=types or "Unknown", inline=True)
        embed.add_field(name="Abilities", value=abilities or "Unknown", inline=True)
        embed.add_field(name="Height", value=f"{height_m} m", inline=True)
        embed.add_field(name="Weight", value=f"{weight_kg} kg", inline=True)

        stats_lines = []
        for stat in data['stats']:
            stat_name = stat['stat']['name'].replace('-', ' ').title()
            stat_value = stat['base_stat']
            stats_lines.append(f"**{stat_name}:** {stat_value}")
        embed.add_field(name="Base Stats", value="\n".join(stats_lines), inline=False)

        await interaction.followup.send(embed=embed, ephemeral=False)

    @app_commands.command(name="xkcd", description="Get an XKCD comic and optional explanation.")
    @app_commands.describe(
        comic="The comic number to fetch (leave empty for random or most recent)",
        explain="Set to True to show the explanation from explainxkcd.com"
    )
    @cooldown(cl=7, tm=30.0, ft=3)
    async def xkcd(self, interaction: discord.Interaction, comic: int | None = None, explain: bool = False):
        await interaction.response.defer(ephemeral=False)
        log.trace(f"XKCD invoked by {interaction.user.id}: comic={comic}, explain={explain}")
        session = self.bot.http_session
        if not session:
            await interaction.followup.send("❌ HTTP session not available.", ephemeral=True)
            return

        # 1. Determine target comic number
        latest_num = None
        try:
            async with session.get("https://xkcd.com/info.0.json", headers=DEFAULT_HTTP_HEADERS, timeout=10) as resp:
                if resp.status == 200:
                    latest_data = await resp.json()
                    latest_num = latest_data['num']
        except Exception as e:
            log.error(f"XKCD metadata error: {e}")

        target_num = comic
        if target_num is None:
            if explain:
                # If explaining without a number, check history
                history = self.xkcd_history.get(interaction.channel_id)
                if history and (time.time() - history[1] <= 3600):
                    target_num = history[0]
                else:
                    # No recent history? Just pick random if latest_num exists
                    if latest_num:
                        target_num = random.randint(1, latest_num)
                    else:
                        return await interaction.followup.send("❌ Could not determine comic number.", ephemeral=True)
            else:
                # Just random
                if latest_num:
                    target_num = random.randint(1, latest_num)
                else:
                    return await interaction.followup.send("❌ Could not fetch metadata for random comic.", ephemeral=True)

        if latest_num and (target_num < 1 or target_num > latest_num):
            return await interaction.followup.send(f"❌ Comic number must be between 1 and {latest_num}.", ephemeral=True)

        # 2. Fetch Comic Image Data
        try:
            async with session.get(f"https://xkcd.com/{target_num}/info.0.json", headers=DEFAULT_HTTP_HEADERS, timeout=10) as resp:
                if resp.status != 200:
                    return await interaction.followup.send(f"❌ Failed to fetch comic #{target_num}.", ephemeral=True)
                comic_data = await resp.json()
        except Exception:
            return await interaction.followup.send("❌ Error contacting XKCD API.", ephemeral=True)

        # Update history
        self.xkcd_history[interaction.channel_id] = (comic_data['num'], time.time())

        # 3. Handle Explanation if requested
        explanation_text = None
        explain_url = f"https://www.explainxkcd.com/wiki/index.php/{target_num}"
        
        if explain:
            try:
                # We use the raw text scraping approach for speed
                async with session.get(explain_url, headers=DEFAULT_HTTP_HEADERS, timeout=10) as resp:
                    if resp.status == 200:
                        html = await resp.text()
                        parts = re.split(
                            r'<h2[^>]*>(?:<span[^>]*id="Explanation"[^>]*>.*?</span>|.*?id="Explanation".*?)</h2>',
                            html,
                            flags=re.DOTALL | re.IGNORECASE,
                        )
                        if len(parts) > 1:
                            content = parts[1].split('<h2')[0]
                            # Clean up HTML tags
                            explanation_text = re.sub(r'<[^>]+>', '', content).strip()
                            # Truncate and clean whitespace
                            explanation_text = " ".join(explanation_text.split())
                            if len(explanation_text) > 800:
                                explanation_text = explanation_text[:797] + "..."
            except Exception as e:
                log.error(f"Failed to scrape explanation for #{target_num}: {e}")

        # 4. Build Embed
        embed = discord.Embed(
            title=f"XKCD #{comic_data['num']}: {comic_data['title']}",
            url=f"https://xkcd.com/{comic_data['num']}/",
            color=0x3498db
        )
        embed.set_image(url=comic_data['img'].replace('-small', ''))
        embed.set_footer(text=comic_data.get('alt', ''))

        if explain:
            val = explanation_text or "Could not extract text. Click the link above to read!"
            embed.add_field(name="💡 Explanation", value=val, inline=False)
            embed.add_field(name="🔗 Source", value=f"[explainxkcd.com]({explain_url})", inline=False)

        await interaction.followup.send(embed=embed, ephemeral=False)

    @app_commands.command(name="urban", description="Search Urban Dictionary.")
    @app_commands.describe(term="The term to search for")
    @cooldown(cl=5, tm=10.0, ft=3)
    async def urban(self, interaction: discord.Interaction, term: str = None):
        log.trace(f"Urban invoked by {interaction.user.id}: {term}")
        await interaction.response.defer(ephemeral=False)
        
        if term:
            api_url = f"https://api.urbandictionary.com/v0/define?term={urllib.parse.quote_plus(term)}"
        else:
            api_url = "https://api.urbandictionary.com/v0/random"

        session = self.bot.http_session
        if not session:
            log.error("HTTP session missing for Urban Dictionary")
            await interaction.followup.send("❌ HTTP session not available.", ephemeral=True)
            return
        try:
            async with session.get(api_url, headers=DEFAULT_HTTP_HEADERS, timeout=10) as resp:
                if resp.status != 200:
                    log.error(f"Urban Dictionary API failed: {resp.status}")
                    await interaction.followup.send("❌ Failed to fetch definition.", ephemeral=True)
                    return
                data = await resp.json()
        except Exception as e:
            log.error(f"Urban Dictionary error: {e}")
            await interaction.followup.send("❌ Error contacting Urban Dictionary.", ephemeral=True)
            return

        entries = data.get("list", [])
        if not entries:
            log.warningtrace(f"No Urban Dictionary definition found for: {term}")
            await interaction.followup.send(f"❌ No definitions found for `{term}`." if term else "❌ No random definitions found.", ephemeral=True)
            return

        safe_entries = [e for e in entries if _is_urban_entry_safe(e)]
        if not safe_entries:
            log.warningtrace(f"Urban Dictionary results filtered for: {term or 'random'}")
            await interaction.followup.send("🛡️ Returned definitions were filtered for slurs/explicit hate speech.", ephemeral=True)
            return

        log.successtrace(f"Urban Dictionary definition fetched for {interaction.user.id}: {term or 'random'}")
        entry = random.choice(safe_entries)
        definition = entry.get("definition", "No definition provided.").replace("[", "").replace("]", "").strip()
        example = entry.get("example", "").replace("[", "").replace("]", "").strip()
        thumbs_up = entry.get("thumbs_up", 0)
        thumbs_down = entry.get("thumbs_down", 0)
        author = entry.get("author", "Unknown")
        word = entry.get("word", term or "random")

        embed = discord.Embed(
            title=f"Urban Dictionary: {word}",
            color=0xdfdc00
        )
        embed.add_field(name="Definition", value=(definition[:1000] + "…") if len(definition) > 1000 else definition, inline=False)
        if example:
            embed.add_field(name="Example", value=(example[:1000] + "…") if len(example) > 1000 else example, inline=False)
        embed.add_field(name="👍 Upvotes", value=str(thumbs_up), inline=True)
        embed.add_field(name="👎 Downvotes", value=str(thumbs_down), inline=True)
        embed.set_footer(text=f"Defined by {author}")

        await interaction.followup.send(embed=embed, ephemeral=False)

    @app_commands.command(name="debug", description="Shows system and bot stats.")
    @cooldown(cl=16, tm=15.0, ft=3)
    async def debug(self, interaction: discord.Interaction):
        log.trace(f"Debug invoked by {interaction.user.id}")
        await interaction.response.defer(ephemeral=False)

        # Core data
        current_shard = interaction.guild.shard_id if interaction.guild else interaction.client.shard_id
        cpu_count = psutil.cpu_count(logical=True)
        cpu_freq = psutil.cpu_freq()
        total_mem = psutil.virtual_memory().total / (1024 * 1024 * 1024)
        used_mem = psutil.virtual_memory().used / (1024 * 1024 * 1024) # GB
        mem = self.process.memory_full_info()
        latency = round(self.bot.latency * 1000, 2)
        now = time.time()
        bot_start_time = getattr(self.bot, "start_time", time.time())
        if bot_start_time is None:
            uptime_seconds = 0
        else:
            uptime_seconds = int(now - bot_start_time)

        total_rss_mb = mem.rss / (1024 * 1024)

        shard_stats = []
        for shard_id, shard in self.bot.shards.items():
            shard_latency = round(shard.latency * 1000, 2)
            shard_guilds = [g for g in self.bot.guilds if g.shard_id == shard_id]
            shard_members = sum(g.member_count or 0 for g in shard_guilds)
            marker = " < You're here" if shard_id == current_shard else ""
            shard_stats.append(
                f"`Shard {shard_id}` | 🏠 {len(shard_guilds)} guilds "
                f"({shard_members} users) | 📶 {shard_latency} ms{marker}"
            )

        def format_uptime(seconds: int):
            days, seconds = divmod(seconds, 86400)
            hours, seconds = divmod(seconds, 3600)
            minutes, seconds = divmod(seconds, 60)
            parts = []
            if days: parts.append(f"{days}d")
            if hours: parts.append(f"{hours}h")
            if minutes: parts.append(f"{minutes}m")
            parts.append(f"{seconds}s")
            return " ".join(parts)

        # Embed
        embed = discord.Embed(
            title="📊 Bot Diagnostics",
            color=discord.Color.blurple(),
            description=f"**Status snapshot for:** `{self.bot.user}`"
        )

        embed.add_field(
            name="📡 Core",
            value=(
                f"**Latency:** `{latency}` ms\n"
                f"**Uptime:** `{format_uptime(uptime_seconds)}`\n"
                f"**Python:** `{platform.python_version()}`\n"
                f"**discord.py:** `{discord.__version__}`"
            ),
            inline=False
        )

        embed.add_field(
            name="🧠 Host System",
            value=(
                f"**CPU:** `{cpu_count}` cores @ `{cpu_freq.current:.0f}` MHz\n"
                f"**System RAM:** `{used_mem:.1f}` / `{total_mem:.1f}` GB\n"
                f"**Bot RSS:** `{total_rss_mb:.1f}` MB\n"
                f"**OS:** {platform.system()} {platform.release()}"
            ),
            inline=True
        )

        embed.add_field(
            name="🌍 Network",
            value=(
                f"**Guilds:** `{len(self.bot.guilds)}`\n"
                f"**Users:** `{len(self.bot.users)}`\n"
            ),
            inline=True
        )

        embed.add_field(
            name="🧩 Shards",
            value="\n".join(shard_stats),
            inline=False
        )
        footer_note = []
        if IS_ALPHA:
            footer_note.append("Alpha version")
        else:
            footer_note.append("Stable version")
        footer_note = " | ".join(footer_note)

        embed.set_footer(text=f"{footer_note} | {interaction.client.user.name}")
        log.successtrace(f"Debug info sent to {interaction.user.id}")
        await interaction.followup.send(embed=embed, ephemeral=False)

    @app_commands.command(name="base64", description="Encode or decode a message in Base64.")
    @app_commands.describe(action="Choose to encode or decode", message="The message to encode/decode")
    @cooldown(cl=10, tm=30.0, ft=3)
    async def base64_command(self, interaction: discord.Interaction, action: str, message: str):
        log.trace(f"Base64 invoked by {interaction.user.id}: {action}")
        await interaction.response.defer(ephemeral=False)
        action = action.lower()
        if action not in ["encode", "decode"]:
            log.warningtrace(f"Invalid base64 action by {interaction.user.id}: {action}")
            await interaction.followup.send("❌ Action must be either 'encode' or 'decode'.", ephemeral=True)
            return

        if action == "encode":
            encoded_bytes = base64.b64encode(message.encode('utf-8'))
            encoded_str = encoded_bytes.decode('utf-8')
            embed = discord.Embed(title="🔐 Base64 Encode", color=0x3498db)
            embed.add_field(name="Original Message", value=f"`{message}`", inline=False)
            embed.add_field(name="Encoded Message", value=f"`{encoded_str}`", inline=False)
        else:  # decode
            try:
                decoded_bytes = base64.b64decode(message.encode('utf-8'))
                decoded_str = decoded_bytes.decode('utf-8')
                embed = discord.Embed(title="🔓 Base64 Decode", color=0x3498db)
                embed.add_field(name="Encoded Message", value=f"`{message}`", inline=False)
                embed.add_field(name="Decoded Message", value=f"`{decoded_str}`", inline=False)
            except Exception as e:
                log.warningtrace(f"Base64 decode failed for {interaction.user.id}: {e}")
                await interaction.followup.send("❌ Failed to decode the provided Base64 message. Ensure it is valid Base64.", ephemeral=True)
                return

        log.successtrace(f"Base64 {action} successful for {interaction.user.id}")
        await interaction.followup.send(embed=embed, ephemeral=False)

    @app_commands.command(name="explode", description="Always returns an error! Used for testing error handling.")
    @cooldown(cl=2, tm=10.0, ft=3)
    async def explode(self, interaction: discord.Interaction):
       log.trace(f"Explode invoked by {interaction.user.id}")
       await interaction.response.defer(ephemeral=False)

       if interaction.user.id != BOT_OWNER:
           log.warningtrace(f"Explode blocked for non-owner {interaction.user.id}")
           return await interaction.followup.send("❌ This is a dev only command!")

       toresult = 1 / 0  # This will raise a ZeroDivisionError
       await interaction.followup.send(f"The result is {toresult}- Wait how did you see this?", ephemeral=False)

    @app_commands.command(name="slowpoke", description="A command that intentionally responds slowly.")
    @cooldown(cl=2, tm=4.0, ft=3)
    async def slowpoke(self, interaction: discord.Interaction):
        log.trace(f"Slowpoke invoked by {interaction.user.id}")
        await interaction.response.defer()

        if interaction.user.id != BOT_OWNER:
            log.warningtrace(f"Slowpoke blocked for non-owner {interaction.user.id}")
            return await interaction.followup.send("❌ This is a dev only command!")

        await asyncio.sleep(5) # This will outtime the timeout limit
        log.successtrace(f"Slowpoke finished for {interaction.user.id}")
        await interaction.followup.send("🐢 Sorry for the wait! I'm a bit slow today.")

    @app_commands.command(name="exchange", description="Convert between two currencies (e.g. USD → EUR).")
    @app_commands.describe(amount="Amount to convert", from_currency="Base currency (e.g. USD)", to_currency="Target currency (e.g. EUR)")
    @cooldown(cl=10, tm=30.0, ft=3)
    async def exchange(self, interaction: Interaction, amount: float, from_currency: str, to_currency: str):
        log.trace(f"Exchange invoked by {interaction.user.id}: {amount} {from_currency} -> {to_currency}")
        await interaction.response.defer(ephemeral=False)

        # basic validation
        if amount <= 0:
            log.warningtrace(f"Invalid exchange amount by {interaction.user.id}: {amount}")
            return await interaction.followup.send("❌ Amount must be positive.", ephemeral=True)
        if amount > MAX_AMOUNT:
            log.warningtrace(f"Exchange amount exceeds limit by {interaction.user.id}: {amount}")
            return await interaction.followup.send("🚫 Amount exceeds safe conversion limit (1e8).", ephemeral=True)

        from_currency = from_currency.strip().upper()
        to_currency = to_currency.strip().upper()

        if not re.fullmatch(r"[A-Z]{3}", from_currency) or not re.fullmatch(r"[A-Z]{3}", to_currency):
            log.warningtrace(f"Invalid currency codes by {interaction.user.id}: {from_currency}, {to_currency}")
            return await interaction.followup.send("❌ Invalid currency codes (use 3-letter ISO codes like USD, EUR).", ephemeral=True)

        # cache lookup
        now = time.time()
        cached = exchange_cache.get(from_currency)
        if cached and now - cached["timestamp"] < CACHE_DURATION:
            rates = cached["rates"]
        else:
            url = f"https://open.er-api.com/v6/latest/{from_currency}"
            session = self.bot.http_session
            if not session:
                log.error("HTTP session missing for exchange command")
                return await interaction.followup.send("❌ HTTP session not available.", ephemeral=True)
            try:
                async with session.get(url, headers=DEFAULT_HTTP_HEADERS, timeout=10) as resp:
                    if resp.status != 200:
                        log.error(f"Exchange API returned status {resp.status}: {await resp.text()}")
                        return await interaction.followup.send(f"❌ API error: Status {resp.status}", ephemeral=True)
                    
                    data = await resp.json()
            except Exception as e:
                log.error(f"Exchange API error: {e}")
                return await interaction.followup.send(f"❌ API error: {e}", ephemeral=True)

            if data.get("result") != "success":
                log.error(f"Exchange API returned failure: {data}")
                return await interaction.followup.send("❌ Failed to retrieve exchange data.", ephemeral=True)

            rates = data.get("rates", {})
            exchange_cache[from_currency] = {"timestamp": now, "rates": rates}

        if to_currency not in rates:
            log.warningtrace(f"Target currency not found: {to_currency}")
            return await interaction.followup.send(f"❌ Target currency `{to_currency}` not available.", ephemeral=True)

        rate = rates[to_currency]
        converted = amount * rate
        log.successtrace(f"Exchange successful for {interaction.user.id}: {amount} {from_currency} -> {converted} {to_currency}")

        embed = Embed(title="💱 Currency Exchange", color=0x00AAFF)
        embed.add_field(name="From", value=f"`{amount:,.2f} {from_currency}`", inline=True)
        embed.add_field(name="To", value=f"`{converted:,.2f} {to_currency}`", inline=True)
        embed.add_field(name="Rate", value=f"1 {from_currency} → {rate:.4f} {to_currency}", inline=False)
        embed.set_footer(text="Rates cached up to 24 h | Data: open.er-api.com")

        await interaction.followup.send(embed=embed)

    @app_commands.command(name="heights", description="Convert between meters, feet, and inches.")
    @app_commands.describe(value="Height value (positive number)", unit="Unit of input (m, ft, or in)")
    @cooldown(cl=10, tm=30.0, ft=3)
    async def heights(self, interaction: Interaction, value: float, unit: str):
        log.trace(f"Heights invoked by {interaction.user.id}: {value} {unit}")
        await interaction.response.defer(ephemeral=False)

        if value <= 0:
            log.warningtrace(f"Invalid height value by {interaction.user.id}: {value}")
            return await interaction.followup.send("❌ Height must be positive.", ephemeral=True)
        if value > MAX_VALUE:
            log.warningtrace(f"Height value exceeds limit by {interaction.user.id}: {value}")
            return await interaction.followup.send("🚫 Height too large (max 1e8).", ephemeral=True)

        unit = unit.strip().lower()
        embed = Embed(title="📏 Height Conversion", color=0x33CC33)

        try:
            if unit in ("m", "meter", "meters"):
                meters = value
                feet_total = meters * 3.28084
                feet = int(feet_total)
                inches = (feet_total - feet) * 12
                embed.add_field(name="Input", value=f"`{meters:.3f} m`", inline=False)
                embed.add_field(name="Feet/Inches", value=f"`{feet} ft {inches:.1f} in`", inline=False)
                embed.add_field(name="Inches", value=f"`{feet_total*12:.1f} in`", inline=False)

            elif unit in ("ft", "feet", "foot"):
                feet = value
                meters = feet * 0.3048
                inches_total = feet * 12
                embed.add_field(name="Input", value=f"`{feet:.3f} ft`", inline=False)
                embed.add_field(name="Meters", value=f"`{meters:.3f} m`", inline=False)
                embed.add_field(name="Inches", value=f"`{inches_total:.1f} in`", inline=False)

            elif unit in ("in", "inch", "inches"):
                inches = value
                meters = inches * 0.0254
                feet_total = inches / 12
                feet = int(feet_total)
                rem_in = (feet_total - feet) * 12
                embed.add_field(name="Input", value=f"`{inches:.1f} in`", inline=False)
                embed.add_field(name="Meters", value=f"`{meters:.3f} m`", inline=False)
                embed.add_field(name="Feet/Inches", value=f"`{feet} ft {rem_in:.1f} in`", inline=False)

            else:
                log.warningtrace(f"Invalid height unit by {interaction.user.id}: {unit}")
                return await interaction.followup.send("❌ Unit must be `m`, `ft`, or `in`.", ephemeral=True)

        except Exception as e:
            log.error(f"Height conversion error: {e}")
            return await interaction.followup.send(f"❌ Conversion error: {e}", ephemeral=True)

        log.successtrace(f"Height conversion successful for {interaction.user.id}")
        await interaction.followup.send(embed=embed)

    @app_commands.command(name='activity', description='Get a random activity')
    @cooldown(cl=30, tm=30.0, ft=3)
    async def bored(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=False)
        log.trace(f'Bored invoked by {interaction.user.id}')

        try:
            session = self.bot.http_session
            if not session:
                return await interaction.followup.send('❌ HTTP session not available.', ephemeral=True)

            url = 'https://bored-api.appbrewery.com/random'
            
            async with session.get(url, headers=DEFAULT_HTTP_HEADERS, timeout=10) as resp:
                http_status = resp.status
                
                if http_status == 429:
                    return await interaction.followup.send('❌ Slow down! You are making too many requests.', ephemeral=True)
                
                if http_status != 200:
                    log.warning(f"Bored API returned status {http_status}")
                    return await interaction.followup.send(f'❌ Failed to retrieve activity data (Status {http_status}).', ephemeral=True)

                try:
                    data = await resp.json()
                except Exception as e:
                    log.warning(f"Failed to decode Bored API JSON: {e}")
                    # Try to be lenient and decode anyway if it's just a mimetype issue
                    try:
                        data = await resp.json(content_type=None)
                    except Exception:
                        return await interaction.followup.send('❌ Failed to parse activity data.', ephemeral=True)

            if data.get('error'):
                return await interaction.followup.send('❌ Failed to retrieve activity data.', ephemeral=True)

            activity = data.get('activity')
            type_ = data.get('type')
            participants = data.get('participants')
            price = data.get('price')
            accessibility = data.get('accessibility')
            availability = data.get('availability')
            key = data.get('key')

            # Price emoji
            if not isinstance(price, (int, float)):
                price_emoji = '❓'
            elif price <= 0.1:
                price_emoji = '💸'
            elif price <= 0.3:
                price_emoji = '🪙'
            elif price <= 0.6:
                price_emoji = '💵'
            else:
                price_emoji = '🤑'

            # Availability emoji
            if not isinstance(availability, (int, float)):
                av_emoji = '♾️'
            elif availability >= 0.6:
                av_emoji = '✨'
            elif availability >= 0.3:
                av_emoji = '❗'
            else:
                av_emoji = '♾️'

            # Accessibility emoji
            acc_map = {
                'Few to no challenges': '🧘',
                'Minor challenges': '🧩',
                'Significant challenges': '🧗'
            }
            acc_emoji = acc_map.get(accessibility, '❓')

            # Participants emoji
            if participants == 1:
                part_emoji = '👤'
            elif participants == 2:
                part_emoji = '👥'
            else:
                part_emoji = '🧑‍🤝‍🧑'

            embed = Embed(title='Activity', color=0x33CC33)
            embed.add_field(name='Activity', value=f'{activity}', inline=False)
            embed.add_field(name='Type', value=f'{type_}', inline=False)
            embed.add_field(name='Participants', value=f'{part_emoji} {participants}', inline=True)
            embed.add_field(name='Price', value=f'{price_emoji} {price}', inline=True)
            embed.add_field(name='Availability', value=f'{av_emoji} {availability}', inline=True)
            embed.add_field(name='Accessibility', value=f'{acc_emoji} {accessibility}', inline=False)
            embed.set_footer(text=f'bored-api.appbrewery.com | Key: {key}')

            await interaction.followup.send(embed=embed)

        except Exception as e:
            log.error(f'Bored error: {e}')
            return await interaction.followup.send(f'❌ No activity today folks! Reason: {e}', ephemeral=True)

    @app_commands.command(name="reminder", description="Set a reminder")
    @app_commands.describe(time_str="Time in relative format (e.g. 10m, 1h) or timestamp", message="The message to remind you")
    @cooldown(cl=5, tm=5.0, ft=3)
    async def reminder(self, interaction: Interaction, time_str: str, message: str):
        await interaction.response.defer(ephemeral=False)
        duration = parse_duration(time_str)
        if duration is None:
            return await interaction.followup.send("❌ Invalid time format. Try things like `10m`, `1h30m`, `2d`.")
            
        due_time = int(time.time()) + duration
        if duration > 31536000 * 5: 
            return await interaction.followup.send("❌ Reminder is too far in the future.")
            
        await add_reminder(interaction.user.id, interaction.channel.id, message, due_time)
        dt = datetime.fromtimestamp(due_time).strftime("%Y-%m-%d %H:%M:%S")
        await interaction.followup.send(f"✅ Okay, I will remind you on **{dt}** (in {duration} seconds).")

class FunCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.check_reminders.start()
    
    async def cog_load(self):
        self.bot.tree.add_command(FunCommands(self.bot))

    def cog_unload(self):
        self.check_reminders.cancel()

    @tasks.loop(seconds=30)
    async def check_reminders(self):
        try:
            current_time = int(time.time())
            due = await get_due_reminders(current_time)
            for reminder in due:
                r_id, u_id, c_id, msg = reminder
                channel = self.bot.get_channel(c_id)
                if channel:
                    try:
                        await channel.send(f"🔔 <@{u_id}> **Reminder!**\n> {msg}")
                    except:
                        pass
                await delete_reminder(r_id)
        except Exception as e:
            log.error(f"Error in check_reminders loop: {e}")

    @check_reminders.before_loop
    async def before_check_reminders(self):
        await self.bot.wait_until_ready()

async def setup(bot):
    await bot.add_cog(FunCog(bot))
