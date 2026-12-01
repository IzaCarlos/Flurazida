#    "Flurazide" - A more than basic Discord bot with database functions
#    (okay "basic" is an understatement becuase of my autism)
#    © 2024-2026  Iza Carlos (Aka Carlos E.)
#    Licensed under the GNU Affero General Public License v3.0
#    THIS FILE IS NOT MEANT TO BE RUN DIRECTLY. Run `python bot.py` instead.

# Standard Library Imports
import asyncio
import io
import os
import psutil
import random
import signal
import socket
import subprocess
import shlex
import sys
import time
import contextlib
import zoneinfo
import datetime
from typing import Optional

# Third-Party Imports
import aiohttp
import discord
from discord import Interaction, app_commands
from discord.app_commands import CheckFailure
from discord.ext import commands

# Local Application Imports
import services.cloudflare_ping as cf
import config
import health
from config import IS_ALPHA, get_activity
from database import (
    get_expired_cases,
    clear_case_expiry,
    periodic_backup,
    init_databases,
    ECONOMY_DB_PATH,
    MODERATOR_DB_PATH,
    BACKUP_FOLDER_ID,
    backup_all_dbs_to_gdrive_env,
    restore_all_dbs_from_gdrive_env,
    get_total_economy_sum,
)
from logging_modules.custom_logger import get_logger
from status import StatusReporter, BotMonitor, ConfigSync

reporter = StatusReporter(
    api_url=os.getenv("DASHBOARD_URL"),          # Railway internal link
    private_key_pem=os.getenv("RSA_PRIVATE_KEY"), # PEM string
    bot_id="flurazide",
)

log = get_logger()

process = psutil.Process(os.getpid())
last_activity_signature = None

# Intents & Bot Setup
intents = discord.Intents.default()
intents.messages = True
intents.guilds = True
intents.message_content = True
intents.presences = False
intents.members = True
from extraconfig import BOT_OWNER, TEST_SERVER, FORBIDDEN_GUILDS, FORBIDDEN_USERS
bot_owner = BOT_OWNER
test_server = TEST_SERVER

# fucking prefixes istg
def prefix(bot, message):
    if not bot.user:
        return ['f!', 'F!', '>>']
    return ['f!', 'F!', '>>', bot.user.mention]
class Main(commands.AutoShardedBot):
    def __init__(self, *args, **kwargs):
        super().__init__(command_prefix=prefix, shard_count=3, intents=intents, max_messages=100, chunk_guilds_at_startup=False, *args, **kwargs)
        self.user_id = bot_owner
        self._ready_once = asyncio.Event()
        self._activity_sync_lock = asyncio.Lock()
        self.start_time = time.time()
        self.http_session: Optional[aiohttp.ClientSession] = None
        self.cached_economy = 0

    async def setup_hook(self):
        # Initialize shared HTTP session
        self.http_session = aiohttp.ClientSession()
        log.info("Initialized shared HTTP session")
        
        # Share http_session with reporter and config_sync
        reporter._session = self.http_session
        reporter._is_shared_session = True
        
        # Start Cloudflare ping loop with shared session
        cf.ensure_started(session=self.http_session)

        log.info("Starting background tasks")
        # Flurazide is do-it-all, so we can add more metrics here later
        monitor = BotMonitor(
            reporter, 
            self,
            custom_metrics_callback=lambda: {"economy": self.cached_economy}
        )
        asyncio.create_task(self._delayed_monitor_start(monitor, 5.0))
        
        # Start config polling with a staggered delay to avoid startup spike
        self.config_sync = ConfigSync(
            api_url=os.getenv("DASHBOARD_URL"),
            bot_id="flurazide",
            bot=self,
            session=self.http_session,
        )
        asyncio.create_task(self._delayed_config_sync_start(self.config_sync, 7.0))

        # Register global checks
        self.tree.interaction_check = global_blacklist_check
        
        # Dynamic cooldown tracking (user_id -> command_name -> timestamp)
        self._custom_cooldowns = {}

        asyncio.create_task(self.update_economy_metrics())
        self.cycle_activities_task = asyncio.create_task(cycle_activities())
        self.moderation_expiry_task = asyncio.create_task(moderation_expiry_task())
        self.delayed_backup_starter_task = asyncio.create_task(delayed_backup_starter(BACKUP_DELAY_HOURS))
        
        commands_dir = os.path.join(os.path.dirname(__file__), "commands")
        failed = []
        for filename in os.listdir(commands_dir):
            if not filename.endswith(".py"):
                continue
            cog_name = filename[:-3]
            cog_path = f"commands.{cog_name}"
            try:
                await self.load_extension(cog_path)
                log.success(f"Loaded cog: {cog_name}")
            except Exception as e:
                failed.append((cog_name, e))
                log.critical(f"Failed to load cog `{cog_name}`; continuing without it. Reason: {e}")

        if failed:
            log.error(f"{len(failed)} cog(s) failed to load: {[n for n, _ in failed]}")
        else:
            log.success("All cogs loaded successfully")

        async def reload(interaction: discord.Interaction, cog_name: str):
            if interaction.user.id != self.user_id:
                return await interaction.response.send_message("❌ You do not have permission.", ephemeral=True)

            cog_name = cog_name.lower()
            cog_path = f"commands.{cog_name}"
            cog_file = f"./commands/{cog_name}.py"

            if not os.path.exists(cog_file):
                return await interaction.response.send_message(f"❌ Cog `{cog_name}` not found.", ephemeral=True)

            try:
                if cog_path in self.extensions:
                    await self.reload_extension(cog_path)
                    msg = f"🔁 Reloaded `{cog_name}` successfully."
                    log.success(msg)
                    await interaction.response.send_message(msg, ephemeral=True)
                else:
                    await self.load_extension(cog_path)
                    msg = f"📥 Loaded new cog `{cog_name}` successfully."
                    log.success(msg)
                    await interaction.response.send_message(msg, ephemeral=True)
            except Exception as e:
                log.exception(f"Failed to load or reload `{cog_name}`")
                await interaction.response.send_message(f"❌ Failed to load `{cog_name}`: {e}", ephemeral=True)

        self.tree.add_command(app_commands.Command(
            name="reload",
            description="Reloads a specific cog.",
            callback=reload
        ))

        await self.tree.sync()
        await self.tree.sync(guild=discord.Object(id=test_server))

    async def change_activity_all(self, activity, status):
        """Force sync activities across all shards safely."""
        async with self._activity_sync_lock:
            for shard_id, ws in self.shards.items():
                try:
                    human_shard = shard_id + 1
                    activityname = getattr(activity, "name", None) or str(activity)
                    pershardactivity = f"{activityname} | {human_shard}/{self.shard_count}"
                    newactivity = discord.Activity(name=pershardactivity, type=activity.type)
                    await self.change_presence(activity=newactivity, status=status, shard_id=shard_id)
                    log.trace(f"[Shard {shard_id}] Synced activity: {pershardactivity} ({activity.type.name})")
                except Exception as e:
                    log.warning(f"[Shard {shard_id}] Failed to sync activity: {e}")

    async def update_economy_metrics(self):
        """Background task to update the economy cache every 5 minutes."""
        while True:
            try:
                self.cached_economy = await get_total_economy_sum()
                log.trace(f"Updated cached global economy: {self.cached_economy}")
            except Exception as e:
                log.error(f"Failed to update economy metrics: {e}")
            await asyncio.sleep(300) # 5 minutes

    async def _delayed_monitor_start(self, monitor, delay: float):
        """Start the BotMonitor after a delay to avoid startup spike."""
        await asyncio.sleep(delay)
        await monitor.run_forever()

    async def _delayed_config_sync_start(self, config_sync, delay: float):
        """Start the ConfigSync after a delay to avoid startup spike."""
        await asyncio.sleep(delay)
        await config_sync.run_forever()

bot = Main()
health.attach(bot)
bot.help_command = None

@bot.event
async def on_ready():
    # Only run once, even though each shard calls on_ready
    if not bot._ready_once.is_set():
        total_shards = bot.shard_count or 1
        log.event(f"Bot is online as {bot.user} (ID: {bot.user.id})")
        log.event(f"Connected to {len(bot.guilds)} guilds across {total_shards} shard(s).")
        log.event(f"Serving approximately {sum(g.member_count for g in bot.guilds)} users.")

        bot._ready_once.set()
    else:
        # Shard resumed event — bot reconnected
        log.info(f"[Shard {bot.shard_id or '?'}] resumed session in {time.time() - bot.start_time:.2f} seconds.")

@bot.event
async def on_shard_connect(shard_id):
    log.event(f"[Shard {shard_id}] connected successfully in {time.time() - bot.start_time:.2f} seconds.")

@bot.event
async def on_shard_ready(shard_id):
    guilds = [g for g in bot.guilds if g.shard_id == shard_id]
    log.event(f"[Shard {shard_id}] ready — handling {len(guilds)} guild(s).")

disconnect_time = {}
@bot.event
async def on_shard_disconnect(shard_id):
    disconnect_time[shard_id] = time.time()
    log.warning(f"[Shard {shard_id}] disconnected — waiting for resume.")

@bot.event
async def on_shard_resumed(shard_id):
    if shard_id in disconnect_time: delta = time.time() - disconnect_time[shard_id] 
    else: delta = 0
    log.event(f"[Shard {shard_id}] resumed connection cleanly in {delta:.2f} seconds.")
    disconnect_time.pop(shard_id, None)

class FakeResponse:
    def __init__(self, fake_interaction):
        self._interaction = fake_interaction
        self.responded = False

    def is_done(self):
        return self.responded

    async def send_message(self, content=None, *, embed=None, embeds=None, view=None, ephemeral=False, file=None, files=None, **kwargs):
        # If a prefix/fake interaction previously deferred, create the real
        # response now instead of having sent a "Thinking" message earlier.
        if getattr(self._interaction, "_deferred_thinking", False):
            # Clear the deferred marker before attempting to send so errors
            # don't leave the flag set.
            self._interaction._deferred_thinking = False
            if file or files:
                # Files can't be edited into a non-existent thinking message,
                # so just send a new message with the files attached.
                msg = await self._interaction.channel.send(
                    content=content,
                    embed=embed,
                    embeds=embeds,
                    view=view,
                    file=file,
                    files=files,
                )
                self._interaction._response_message = msg
                self.responded = True
                return msg
            try:
                msg = await self._interaction.channel.send(content=content, embed=embed, embeds=embeds, view=view)
                self._interaction._response_message = msg
                self.responded = True
                return msg
            except Exception:
                # Fall through to normal behavior if send fails
                self._interaction._response_message = None

        if self.responded:
            return await self._interaction.followup.send(
                content=content,
                embed=embed,
                embeds=embeds,
                view=view,
                ephemeral=ephemeral,
                file=file,
                files=files,
                **kwargs,
            )
        self.responded = True
        
        msg = await self._interaction.channel.send(
            content=content, 
            embed=embed, 
            embeds=embeds, 
            view=view,
            file=file,
            files=files
        )
        self._interaction._response_message = msg
        return msg

    async def defer(self, *, thinking=True, ephemeral=False):
        if self.responded:
            return
        self.responded = True
        # For prefix/fake interactions we avoid actually sending a "Thinking"
        # message. Set a lightweight boolean marker so subsequent sends will
        # create the real response when needed.
        self._interaction._deferred_thinking = True
        return None

    async def edit_message(self, *, content=None, embed=None, embeds=None, view=None):
        if self._interaction._response_message:
            await self._interaction._response_message.edit(content=content, embed=embed, embeds=embeds, view=view)
        else:
            msg = await self._interaction.channel.send(content=content, embed=embed, embeds=embeds, view=view)
            self._interaction._response_message = msg


class FakeFollowup:
    def __init__(self, fake_interaction):
        self._interaction = fake_interaction

    async def send(self, content=None, *, embed=None, embeds=None, view=None, ephemeral=False, file=None, files=None, wait=False, **kwargs):
        # Handle a previously-deferred prefix/fake interaction by creating
        # the real message now instead of editing a non-existent thinking
        # message.
        if getattr(self._interaction, "_deferred_thinking", False):
            self._interaction._deferred_thinking = False
            if not file and not files:
                try:
                    msg = await self._interaction.channel.send(
                        content=content,
                        embed=embed,
                        embeds=embeds,
                        view=view,
                    )
                    self._interaction._response_message = msg
                    return msg
                except Exception:
                    self._interaction._response_message = None
            else:
                try:
                    msg = await self._interaction.channel.send(
                        content=content,
                        embed=embed,
                        embeds=embeds,
                        view=view,
                        file=file,
                        files=files,
                    )
                    self._interaction._response_message = msg
                    return msg
                except Exception:
                    self._interaction._response_message = None

        # If there is an actual response message present, try to update it
        # (this is the behavior when a real thinking message exists).
        if self._interaction._response_message and getattr(self._interaction._response_message, "content", None) == "⏳ *Thinking...*":
            if not file and not files:
                try:
                    await self._interaction._response_message.edit(
                        content=content,
                        embed=embed,
                        embeds=embeds,
                        view=view,
                    )
                    return self._interaction._response_message
                except Exception:
                    try:
                        await self._interaction._response_message.delete()
                    except Exception:
                        pass
                    self._interaction._response_message = None
            else:
                try:
                    await self._interaction._response_message.delete()
                except Exception:
                    pass
                self._interaction._response_message = None

        msg = await self._interaction.channel.send(
            content=content, 
            embed=embed, 
            embeds=embeds, 
            view=view,
            file=file,
            files=files
        )
        self._interaction._response_message = msg
        return msg


class FakeInteraction:
    def __init__(self, message, client):
        self.id = message.id
        self.message = message
        self.user = message.author
        self.guild = message.guild
        self.guild_id = message.guild.id if message.guild else None
        self.channel = message.channel
        self.channel_id = message.channel.id if message.channel else None
        self.client = client
        self.response = FakeResponse(self)
        self.followup = FakeFollowup(self)
        self._response_message = None
        self.type = discord.InteractionType.application_command
        self.command = None
        self.command_failed = False
        self._state = client._connection
        self.extras = {}
        self.locale = getattr(discord, 'Locale', None).american_english if hasattr(discord, 'Locale') else 'en-US'
        self.guild_locale = getattr(discord, 'Locale', None).american_english if hasattr(discord, 'Locale') else 'en-US'

    @property
    def permissions(self):
        if self.guild and isinstance(self.user, discord.Member):
            return self.channel.permissions_for(self.user)
        return discord.Permissions.all()

    async def edit_original_response(self, *, content=None, embed=None, embeds=None, view=None):
        if self._response_message:
            return await self._response_message.edit(content=content, embed=embed, embeds=embeds, view=view)
        else:
            msg = await self.channel.send(content=content, embed=embed, embeds=embeds, view=view)
            self._response_message = msg
            return msg

    async def original_response(self):
        return self._response_message


class CustomNamespace(discord.app_commands.Namespace):
    def __init__(self, data: dict):
        self.__dict__.update(data)


async def convert_user(token, guild):
    if token.startswith("<@") and token.endswith(">"):
        uid = token.replace("<@", "").replace("!", "").replace(">", "")
        try:
            uid = int(uid)
            if guild:
                member = guild.get_member(uid)
                if member:
                    return member
                try:
                    return await guild.fetch_member(uid)
                except Exception:
                    pass
            return await bot.fetch_user(uid)
        except Exception:
            pass
    try:
        uid = int(token)
        if guild:
            member = guild.get_member(uid)
            if member:
                return member
            try:
                return await guild.fetch_member(uid)
            except Exception:
                pass
        return await bot.fetch_user(uid)
    except Exception:
        pass
    if guild:
        for m in guild.members:
            if m.name.lower() == token.lower() or (m.nick and m.nick.lower() == token.lower()):
                return m
    return None


async def convert_string(token: str, guild: discord.Guild, message: discord.Message) -> str:
    return token

async def convert_int(token: str, guild: discord.Guild, message: discord.Message) -> int:
    return int(token)

async def convert_float(token: str, guild: discord.Guild, message: discord.Message) -> float:
    return float(token)

async def convert_bool(token: str, guild: discord.Guild, message: discord.Message) -> bool:
    return token.lower() in ('true', 'yes', '1', 'y', 'on')

async def convert_user_param(token: str, guild: discord.Guild, message: discord.Message):
    return await convert_user(token, guild)

async def convert_role_param(token: str, guild: discord.Guild, message: discord.Message):
    if not guild:
        return None
    if token.startswith("<@&") and token.endswith(">"):
        rid = token.replace("<@&", "").replace(">", "")
        try:
            return guild.get_role(int(rid))
        except ValueError:
            pass
    try:
        return guild.get_role(int(token))
    except ValueError:
        pass
    for r in guild.roles:
        if r.name.lower() == token.lower():
            return r
    return None

async def convert_channel_param(token: str, guild: discord.Guild, message: discord.Message):
    if not guild:
        return None
    if token.startswith("<#") and token.endswith(">"):
        cid = token.replace("<#", "").replace(">", "")
        try:
            return guild.get_channel(int(cid))
        except ValueError:
            pass
    try:
        return guild.get_channel(int(token))
    except ValueError:
        pass
    for c in guild.channels:
        if c.name.lower() == token.lower():
            return c
    return None

async def convert_mentionable_param(token: str, guild: discord.Guild, message: discord.Message):
    user = await convert_user(token, guild)
    if user:
        return user
    role = await convert_role_param(token, guild, message)
    if role:
        return role
    return None

async def convert_attachment_param(token: str, guild: discord.Guild, message: discord.Message):
    if message.attachments:
        return message.attachments[0]
    return None

CONVERTERS = {
    discord.AppCommandOptionType.string: convert_string,
    discord.AppCommandOptionType.integer: convert_int,
    discord.AppCommandOptionType.number: convert_float,
    discord.AppCommandOptionType.boolean: convert_bool,
    discord.AppCommandOptionType.user: convert_user_param,
    discord.AppCommandOptionType.role: convert_role_param,
    discord.AppCommandOptionType.channel: convert_channel_param,
    discord.AppCommandOptionType.mentionable: convert_mentionable_param,
    discord.AppCommandOptionType.attachment: convert_attachment_param,
}

if hasattr(discord.AppCommandOptionType, 'member'):
    CONVERTERS[discord.AppCommandOptionType.member] = convert_user_param



def get_command_usage(cmd):
    usage = f"f!{cmd.qualified_name}"
    params_str = []
    for param in cmd.parameters:
        if param.choices:
            choice_labels = "|".join(str(c.value) for c in param.choices)
            if param.required:
                params_str.append(f"({choice_labels})")
            else:
                params_str.append(f"[{choice_labels}]")
        else:
            if param.required:
                params_str.append(f"({param.name})")
            else:
                params_str.append(f"[{param.name}]")
    if params_str:
        usage += " " + " ".join(params_str)
    return usage


def find_unique_command_by_name(name: str):
    name = name.lower()
    matches = []

    def walk(command):
        if getattr(command, "qualified_name", "").startswith("shop "):
            return
        if command.name.lower() == name and not isinstance(command, app_commands.Group):
            matches.append(command)
        if isinstance(command, app_commands.Group):
            for sub in command.commands:
                walk(sub)

    for root_cmd in bot.tree.get_commands():
        walk(root_cmd)

    return matches[0] if len(matches) == 1 else None


async def handle_prefix_command(message: discord.Message):
    content = message.content.strip()
    if not (content.startswith("f!") or content.startswith("F!")):
        return
        
    try:
        tokens = shlex.split(content[2:].strip())
    except ValueError:
        tokens = content[2:].strip().split()

    if not tokens:
        return
        
    cmd = None
    args_start_idx = 0

    # Special handling for shop prefix command exclusions (e.g. f!shop, f!shop buy)
    if tokens[0].lower() == "shop":
        shop_group = None
        for c in bot.tree.get_commands():
            if c.name.lower() == "shop" and isinstance(c, app_commands.Group):
                shop_group = c
                break
        if shop_group:
            has_subcommand = False
            if len(tokens) > 1 and tokens[1].lower() in ("buy", "use", "view"):
                has_subcommand = True
            
            if not has_subcommand:
                view_cmd = None
                for c in shop_group.commands:
                    if c.name.lower() == "view":
                        view_cmd = c
                        break
                if view_cmd:
                    cmd = view_cmd
                    args_start_idx = 1

    if cmd is None:
        node = None
        for i, token in enumerate(tokens):
            token_lower = token.lower()
            found = None
            if node is None:
                for c in bot.tree.get_commands():
                    if c.name.lower() == token_lower:
                        found = c
                        break
            elif isinstance(node, app_commands.Group):
                for c in node.commands:
                    if c.name.lower() == token_lower:
                        found = c
                        break
                        
            if found is not None:
                node = found
                args_start_idx = i + 1
                if isinstance(node, app_commands.Group):
                    continue
                if isinstance(node, app_commands.Command):
                    cmd = node
                    break
            else:
                break
            
    if not isinstance(cmd, app_commands.Command):
        if tokens:
            fallback = find_unique_command_by_name(tokens[0])
            if fallback is not None:
                cmd = fallback
                args_start_idx = 1
            else:
                return
        else:
            return

    fake_interaction = FakeInteraction(message, bot)
    fake_interaction.command = cmd
    
    if not await global_blacklist_check(fake_interaction):
        return

    args_tokens = tokens[args_start_idx:]
    kwargs = {}
    token_idx = 0

    for i, param in enumerate(cmd.parameters):
        if param.type == discord.AppCommandOptionType.attachment:
            if message.attachments:
                converted_val = message.attachments[0]
            else:
                if param.required:
                    embed = discord.Embed(
                        title="⚠️ Missing Attachment",
                        description=f"The field **{param.name}** requires an image/file attachment, but none was uploaded.\n\n"
                                    f"**Usage:** `{get_command_usage(cmd)}`",
                        color=0xFFCC00
                    )
                    return await message.channel.send(embed=embed)
                else:
                    converted_val = None
            kwargs[param.name] = converted_val
            continue

        if token_idx >= len(args_tokens):
            if param.required:
                embed = discord.Embed(
                    title="⚠️ Missing Required Fields",
                    description=f"You missed a required field: **{param.name}**.\n\n"
                                f"**Usage:** `{get_command_usage(cmd)}`\n"
                                f"**Description:** {cmd.description or 'No description'}",
                    color=0xFFCC00
                )
                embed.add_field(name="Parameter Description", value=f"**{param.name}**: {param.description or 'No description'}")
                return await message.channel.send(embed=embed)
            else:
                continue

        if i == len(cmd.parameters) - 1 and param.type == discord.AppCommandOptionType.string:
            token_val = " ".join(args_tokens[token_idx:])
            token_idx = len(args_tokens)
        else:
            token_val = args_tokens[token_idx]
            token_idx += 1

        converter = CONVERTERS.get(param.type)
        if converter:
            try:
                converted_val = await converter(token_val, message.guild, message)
            except Exception:
                type_name = "value"
                if param.type == discord.AppCommandOptionType.integer:
                    type_name = "an integer"
                elif param.type == discord.AppCommandOptionType.number:
                    type_name = "a number"
                elif param.type == discord.AppCommandOptionType.boolean:
                    type_name = "a boolean"
                
                embed = discord.Embed(
                    title="⚠️ Invalid Parameter Type",
                    description=f"The field **{param.name}** expects {type_name}, but got `{token_val}`.\n\n"
                                f"**Usage:** `{get_command_usage(cmd)}`",
                    color=0xFF3333
                )
                return await message.channel.send(embed=embed)
        else:
            converted_val = token_val

        if converted_val is None:
            if param.type in (
                discord.AppCommandOptionType.user,
                discord.AppCommandOptionType.role,
                discord.AppCommandOptionType.channel,
                discord.AppCommandOptionType.mentionable
            ) or (hasattr(discord.AppCommandOptionType, 'member') and param.type == discord.AppCommandOptionType.member):
                type_names = {
                    discord.AppCommandOptionType.user: "user/member",
                    discord.AppCommandOptionType.role: "role",
                    discord.AppCommandOptionType.channel: "channel",
                    discord.AppCommandOptionType.mentionable: "user, member, or role",
                }
                if hasattr(discord.AppCommandOptionType, 'member'):
                    type_names[discord.AppCommandOptionType.member] = "member"
                
                t_name = type_names.get(param.type, "value")
                
                embed = discord.Embed(
                    title=f"⚠️ {t_name.title()} Not Found",
                    description=f"Could not find {t_name} matching `{token_val}` for field **{param.name}**.\n\n"
                                f"**Usage:** `{get_command_usage(cmd)}`",
                    color=0xFF3333
                )
                return await message.channel.send(embed=embed)

        kwargs[param.name] = converted_val

    namespace = CustomNamespace(kwargs)

    try:
        fake_interaction._cs_command = cmd
        fake_interaction._cs_namespace = namespace
        
        await cmd._invoke_with_namespace(fake_interaction, namespace)
    except app_commands.AppCommandError as e:
        if not await cmd._invoke_error_handlers(fake_interaction, e):
            await bot.tree.on_error(fake_interaction, e)
    except Exception as e:
        log.error(
            f"Prefix command failed:\n"
            f" • Command: {cmd.qualified_name}\n"
            f" • User: {message.author} ({message.author.id})\n"
            f" • Guild: {message.guild.name if message.guild else 'DM'}",
            exc_info=e
        )
        embed = discord.Embed(
            title="💥 Command Error",
            description=f"The command imploded spectacularly.\n\n**Error:** `{e}`",
            color=0xFF3333
        )
        await message.channel.send(embed=embed)


@bot.event
async def on_message(message):
    if message.author.bot:
        return

    # Check prefix command triggers
    content = message.content.strip()
    if content.startswith("f!") or content.startswith("F!"):
        # Ignore prefix-based commands in DMs; allow slash commands in DMs where applicable.
        if message.guild is None:
            return
        return await handle_prefix_command(message)

    bot_name = str(bot.user.name).lower()
    msg_content_lower = content.lower()

    mentioned_by_name = bot_name in msg_content_lower.split()
    mentioned_directly = bot.user in message.mentions
    
    if mentioned_by_name or mentioned_directly:
        for emoji in ["🧪"]:
            try:
                await message.add_reaction(emoji)
            except Exception as e:
                log.warning(f"Failed to react {emoji}: {e}")
    await bot.process_commands(message)

@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: discord.app_commands.AppCommandError):
    from discord.app_commands import (
        CommandInvokeError,
        BotMissingPermissions,
        MissingPermissions,
        CheckFailure
    )

    original = error.original if isinstance(error, CommandInvokeError) else error

    cmd_name = getattr(interaction.command, "name", "Unknown")
    cmd_group = getattr(interaction.command, "qualified_name", cmd_name)
    user = f"{interaction.user} ({interaction.user.id})"
    guild = f"{getattr(interaction.guild, 'name', 'DM')} ({getattr(interaction.guild, 'id', 'N/A')})"

    # Handle missing permissions: don't log as 'ERROR' unless you want the pain
    if isinstance(original, BotMissingPermissions):
        perms = ", ".join(original.missing_permissions)
        await _safe_response(interaction, f'❌ I cant do that, im missing: {perms}', True)
        log.warning(
            f"Bot missing perms for command {cmd_group} by {user} in {guild}: {perms}"
        )
        return

    if isinstance(original, MissingPermissions):
        perms = ", ".join(original.missing_permissions)
        await _safe_response(interaction, f'❌ You cant do that, missing: {perms}', True)
        log.info(
            f"User missing perms for command {cmd_group} by {user} in {guild}: {perms}"
        )
        return

    if isinstance(original, CheckFailure):
        await _safe_response(interaction, '❌ You dont meet the requirements for that.', True)
        log.info(
            f"Check failed for command {cmd_group} by {user} in {guild}"
        )
        return

    # real errors beyond checks
    log.error(
        f"Slash command failed:\n"
        f" • Command: {cmd_group}\n"
        f" • User: {user}\n"
        f" • Guild: {guild}",
        exc_info=original
    )

    await _safe_response(interaction, f'💥 The command imploded spectacularly, call Stephen Hawking. \n\n Err: {original}', True)

async def _safe_response(interaction, message, ephemeral=False):
    try:
        await interaction.response.send_message(message, ephemeral=ephemeral)
    except discord.InteractionResponded:
        await interaction.followup.send(message, ephemeral=ephemeral)

# yes i am this petty.
async def global_blacklist_check(interaction: Interaction) -> bool:
    # Check if bot is shutting down/restarting
    if getattr(bot, "_is_shutting_down", False):
        await interaction.response.send_message(
            "🚧 Bot is restarting, please try again later.",
            ephemeral=True
        )
        return False

    # Check guild blacklist
    guild_id = interaction.guild.id if interaction.guild else None
    if guild_id in FORBIDDEN_GUILDS:
        reason = FORBIDDEN_GUILDS[guild_id].get("reason", "No reason")
        await interaction.response.send_message(
            f"**This server is not allowed to use the bot.**\nReason: {reason}",
            ephemeral=True
        )
        return False

    # Check user blacklist
    user_id = interaction.user.id
    if user_id in FORBIDDEN_USERS:
        reason = FORBIDDEN_USERS[user_id].get("reason", "No reason")
        await interaction.response.send_message(
            f"❌ You are not allowed to use this bot.\nReason: {reason}",
            ephemeral=True
        )
        return False

    # Check dashboard config overrides (if in a guild and it's a command)
    if guild_id and interaction.type == discord.InteractionType.application_command:
        client = interaction.client
        settings = getattr(client, "config_sync", None)
        if settings:
            guild_cfg = settings.get(guild_id)
            if guild_cfg:
                cmd = interaction.command
                cmd_name = cmd.name if cmd else "unknown"
                
                # 1. Module Resolution
                # We check root_parent, then the binding class name, then the cog name
                module_names = []
                if cmd:
                    if cmd.root_parent:
                        module_names.append(cmd.root_parent.name.lower())
                    module_names.append(cmd.name.lower())
                    
                    # Check binding (Group or Cog)
                    if hasattr(cmd, "binding"):
                        binding_name = cmd.binding.__class__.__name__.lower()
                        # Strip 'Commands', 'Cog', etc.
                        for suffix in ["commands", "cog", "commandsgroup"]:
                            if binding_name.endswith(suffix) and len(binding_name) > len(suffix):
                                binding_name = binding_name[:-len(suffix)]
                        module_names.append(binding_name)

                enabled_modules = guild_cfg.get("enabled_modules", {})
                
                # Block if ANY resolved module name is disabled
                blocked_module = None
                for m in module_names:
                    if enabled_modules.get(m) is False:
                        blocked_module = m
                        break
                
                if blocked_module:
                    log.info(f"Blocking command /{cmd.qualified_name} in guild {guild_id}: module '{blocked_module}' is disabled.")
                    await interaction.response.send_message(
                        f"❌ The `{blocked_module}` module is disabled in this server.",
                        ephemeral=True
                    )
                    return False
                
                # 2. Command Overrides Check (Unified Toggles & Cooldowns)
                overrides = guild_cfg.get("command_overrides", [])
                # Check both base name and qualified name
                override = next((o for o in overrides if o.get("name") in [cmd_name, cmd.qualified_name]), None)
                
                if override:
                    cooldown_val = override.get("cooldown", 0)
                    if cooldown_val < 0:
                        log.info(f"Blocking command /{cmd.qualified_name} in guild {guild_id}: command is explicitly disabled.")
                        await interaction.response.send_message(
                            f"❌ The `/{cmd.qualified_name}` command is disabled in this server.",
                            ephemeral=True
                        )
                        return False
                    
                    # Dynamic Cooldown Override
                    if cooldown_val > 0:
                        now = time.time()
                        user_cd = bot._custom_cooldowns.setdefault(user_id, {})

                        last_use = user_cd.get(cmd_name, 0)
                        if now - last_use < cooldown_val:
                            retry_after = cooldown_val - (now - last_use)
                            await interaction.response.send_message(
                                f"⏳ You are on cooldown for `/{cmd_name}`. Try again in {retry_after:.1f}s.",
                                ephemeral=True
                            )
                            return False

                        user_cd[cmd_name] = now
                        # Prune expired custom cooldown entries to keep dict bounded
                        if len(bot._custom_cooldowns) > 256:
                            stale_users = [
                                uid for uid, cmds in bot._custom_cooldowns.items()
                                if all(now - ts >= 3600 for ts in cmds.values())
                            ]
                            for uid in stale_users:
                                bot._custom_cooldowns.pop(uid, None)

    return True

BACKUP_DELAY_HOURS = 1
async def delayed_backup_starter(delay_hours):
    """Waits for delay_hours then starts the periodic backup loop."""
    if IS_ALPHA:
        log.warning("Skipping backup as this is an alpha version.")
        return
    await bot.wait_until_ready()
    await asyncio.sleep(delay_hours * 3600)
    asyncio.create_task(periodic_backup(delay_hours))
    log.info(f"Periodic backup started after {delay_hours}h delay.")

async def cycle_activities():
    global last_activity_signature
    eastern = zoneinfo.ZoneInfo("America/Belize")
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            now_hour = datetime.datetime.now(eastern).hour
            act = get_activity(now_hour)
            sig = (act.name, act.type)

            if sig != last_activity_signature:
                last_activity_signature = sig
                status = random.choice([discord.Status.online, discord.Status.idle, discord.Status.dnd])
                await bot.change_activity_all(activity=act, status=status)
                log.event(f"Changed presence to: {act.name} ({act.type})")
            else:
                log.debug(f"Activity signature unchanged: {act.name} ({act.type})")

            await asyncio.sleep(900)  # Sleep for 15 minutes before checking again
        except Exception as e:
            log.error(f"Error in cycle_activities: {e}", exc_info=True)
            await asyncio.sleep(60) # Short sleep on error to prevent busy-looping

async def moderation_expiry_task():
    await bot.wait_until_ready()
    log.event("Moderation expiry task started.")

    while not bot.is_closed():
        try:
            now = int(time.time())
            # Fetch all expired cases at once
            expired_cases = await get_expired_cases(None, "ban", now)
            # expected structure: [(guild_id, user_id), ...] when guild_id is None

            if not expired_cases:
                await asyncio.sleep(90 + random.randint(0, 10))  # no rush
                continue

            guild_map = {}
            for guild_id, user_id in expired_cases:
                guild_map.setdefault(guild_id, []).append(user_id)

            for guild_id, user_ids in guild_map.items():
                guild = bot.get_guild(guild_id)
                if not guild:
                    continue

                for user_id in user_ids:
                    try:
                        user = await bot.fetch_user(user_id)
                        await guild.unban(user, reason="Ban expired")
                        await clear_case_expiry(guild_id, user_id, "ban")
                        log.trace(f"Unbanned {user} ({user_id}) from {guild.name}")
                    except discord.NotFound:
                        await clear_case_expiry(guild_id, user_id, "ban")
                        log.warning(f"User {user_id} not found or already unbanned; cleared expiry.")
                    except Exception as e:
                        log.critical(f"Failed to unban {user_id} in {guild_id}: {e}")

            # sleep slightly randomized to desync ticks
            await asyncio.sleep(60 + random.randint(5, 20))

        except Exception as e:
            log.critical(f"moderation_expiry_task crashed: {e}")
            await asyncio.sleep(30) 

async def kill_all_tasks():
    current = asyncio.current_task()
    for task in asyncio.all_tasks():
        if task is current: continue
        task.cancel()
    await asyncio.sleep(1)

if __name__ == "__main__":
    log.error("This file is not meant to be run directly. Please run `python bot.py` instead. (Or whichever command fits your provider's requirements)")
    sys.exit(0)