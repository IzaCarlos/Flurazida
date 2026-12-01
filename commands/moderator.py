# Standard Library Imports
import asyncio
import datetime
import sys
import time
from collections import Counter
from typing import Optional

# Third-Party Imports
import discord
from discord.ext import commands
from discord import app_commands, Interaction

# Local Imports
from database import (
    get_cases_for_guild,
    get_cases_for_user,
    get_case,
    insert_case,
    remove_case,
    edit_case_reason,
    clear_case_expiry,
)
from config import cooldown
from logging_modules.custom_logger import get_logger
from utils.duration import parse_duration

log = get_logger()

# Helpers

async def check_moderation_target(
    interaction: Interaction,
    target: discord.Member,
    bot: commands.Bot,
    action: str,
    check_self: bool = True,
    check_admin: bool = True
) -> Optional[str]:
    """
    Performs standard moderation checks on a target user.
    Returns an error message if a check fails, otherwise None.
    """
    # Note: DM execution check is handled by @app_commands.guild_only(),
    # but we still double check interaction.guild just in case.
    if not interaction.guild:
        log.warningtrace(f"{action.capitalize()} used outside guild by {interaction.user.id}")
        return "❌ This command must be used in a guild."

    if check_self and target.id == interaction.user.id:
        log.warningtrace(f"{action.capitalize()} self-target by {interaction.user.id}")
        return f"❌ You cannot {action} yourself!"

    if target.id == bot.user.id:
        log.warningtrace(f"{action.capitalize()} bot-target by {interaction.user.id}")
        return f"❌ You cannot {action} the bot!"

    # Hierarchy checks: User executing vs target
    if not interaction.user.top_role or (target.top_role and target.top_role >= interaction.user.top_role):
        log.warningtrace(f"{action.capitalize()} hierarchy check failed for {interaction.user.id} on {target.id}")
        return f"❌ You cannot {action} someone with a higher or equal role!"

    # Hierarchy checks: Bot vs target
    bot_member = interaction.guild.me or interaction.guild.get_member(bot.user.id)
    if not bot_member:
        bot_member = await interaction.guild.fetch_member(bot.user.id)

    if not bot_member.top_role or (target.top_role and target.top_role >= bot_member.top_role):
        log.warningtrace(f"{action.capitalize()} bot hierarchy check failed for {interaction.user.id} on {target.id}")
        return f"❌ I cannot {action} a user with a higher or equal role than my own!"

    if check_admin and target.guild_permissions.administrator:
        log.warningtrace(f"{action.capitalize()} admin-target by {interaction.user.id} on {target.id}")
        return f"❌ You cannot {action} an administrator!"

    return None

# Commands

class ModeratorCommands(app_commands.Group):
    def __init__(self, bot):
        super().__init__(name="moderator", description="Moderation related commands")
        self.bot = bot

    @app_commands.command(name="mute", description="Mutes (timeouts) a user for a set duration.")
    @app_commands.describe(user="The user to mute", duration="Duration (e.g., 1h, 30m, 7d)", reason="Reason for the mute")
    @app_commands.checks.has_permissions(moderate_members=True)
    @app_commands.checks.bot_has_permissions(moderate_members=True)
    @app_commands.guild_only()
    @cooldown(cl=5, tm=15.0, ft=3)
    async def mute(self, interaction: Interaction, user: discord.Member, duration: str, reason: str = None):
        log.trace(f"Mute invoked by {interaction.user.id} on {user.id} for {duration}")
        await interaction.response.defer(ephemeral=True)

        error_msg = await check_moderation_target(interaction, user, self.bot, "mute")
        if error_msg:
            return await interaction.followup.send(error_msg, ephemeral=True)

        # Parse duration
        duration_seconds = parse_duration(duration)
        if duration_seconds is None or duration_seconds <= 0:
            log.warningtrace(f"Mute invalid duration format by {interaction.user.id}: {duration}")
            return await interaction.followup.send("❌ Invalid duration format! Use `1h`, `30m`, `7d`, `10 years`, etc.", ephemeral=True)
        
        if duration_seconds > 2419200:
            log.warningtrace(f"Mute duration too long by {interaction.user.id}: {duration}")
            return await interaction.followup.send("❌ Duration cannot exceed 28 days (Discord's maximum timeout limit)!", ephemeral=True)

        until_time = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=duration_seconds)

        if reason is None:
            reason = "No reason provided"

        try:
            await user.timeout(until_time, reason=reason)
            
            try:
                await insert_case(
                    interaction.guild.id, user.id, user.name,
                    reason, "mute", interaction.user.id, int(time.time()), expiry=int(until_time.timestamp())
                )
            except Exception as db_error:
                log.error(f"Failed to log mute case to database: {db_error}", exc_info=True)

            log.successtrace(f"Mute successful: {user.id} for {duration} by {interaction.user.id}")
            await interaction.followup.send(
                f"✅ **{user.mention} has been timed out for {duration}**",
                ephemeral=False
            )

        except discord.Forbidden:
            log.warningtrace(f"Mute permission denied for {interaction.user.id} on {user.id}")
            await interaction.followup.send("❌ I do not have permission to timeout this user!", ephemeral=True)
        except Exception as e:
            log.error(f"Error timing out user {user.id} in guild {interaction.guild.id}: {e}", exc_info=True)
            await interaction.followup.send("❌ An error occurred while trying to timeout the user.", ephemeral=True)

    @app_commands.command(name="unmute", description="Removes a mute (timeout) from a user.")
    @app_commands.describe(user="The user to unmute", reason="Reason for unmuting (optional)")
    @app_commands.checks.has_permissions(moderate_members=True)
    @app_commands.checks.bot_has_permissions(moderate_members=True)
    @app_commands.guild_only()
    @cooldown(cl=5, tm=15.0, ft=3)
    async def unmute(self, interaction: Interaction, user: discord.Member, reason: str = None):
        log.trace(f"Unmute invoked by {interaction.user.id} on {user.id}")
        await interaction.response.defer(ephemeral=True)

        if not user.is_timed_out():
            log.warningtrace(f"Unmute failed (not muted) for {user.id} by {interaction.user.id}")
            return await interaction.followup.send("⚠️ This user is not currently muted.", ephemeral=True)

        try:
            await user.timeout(None, reason=reason or "Manual unmute")
            log.successtrace(f"Unmute successful: {user.id} by {interaction.user.id}")
            await interaction.followup.send(f"✅ **{user.mention} has been unmuted.**", ephemeral=False)
        except discord.Forbidden:
            log.warningtrace(f"Unmute permission denied for {interaction.user.id} on {user.id}")
            await interaction.followup.send("❌ I don't have permission to unmute that user!", ephemeral=True)
        except Exception as e:
            log.error(f"Error unmuting user {user.id} in guild {interaction.guild.id}: {e}", exc_info=True)
            await interaction.followup.send("❌ Something went wrong while unmuting.", ephemeral=True)

    @app_commands.command(name="kick", description="Kicks a user from the server.")
    @app_commands.describe(user="The user to kick", reason="The reason for the kick")
    @app_commands.checks.has_permissions(kick_members=True)
    @app_commands.checks.bot_has_permissions(kick_members=True)
    @app_commands.guild_only()
    @cooldown(cl=5, tm=15.0, ft=3)
    async def kick(self, interaction: Interaction, user: discord.Member, reason: str = None):
        log.trace(f"Kick invoked by {interaction.user.id} on {user.id}")
        await interaction.response.defer(ephemeral=False)
        
        error_msg = await check_moderation_target(interaction, user, self.bot, "kick")
        if error_msg:
            return await interaction.followup.send(error_msg, ephemeral=True)

        if reason is None:
            reason = "No reason provided"

        try:
            await user.kick(reason=reason)
            try:
                await insert_case(interaction.guild.id, user.id, user.name, reason, "kick", interaction.user.id, int(time.time()))
            except Exception as db_error:
                log.error(f"Failed to log kick case to database: {db_error}", exc_info=True)
            
            log.successtrace(f"Kick successful: {user.id} by {interaction.user.id}")
            await interaction.followup.send(f"✅ **{user.mention} has been kicked**", ephemeral=False)
        except discord.Forbidden:
            log.warningtrace(f"Kick permission denied for {interaction.user.id} on {user.id}")
            await interaction.followup.send("❌ I do not have permission to kick this user!", ephemeral=True)
        except Exception as e:
            log.error(f"Error kicking user {user.id} in guild {interaction.guild.id}: {e}", exc_info=True)
            await interaction.followup.send("❌ An error occurred while trying to kick the user.", ephemeral=True)

    @app_commands.command(name="ban", description="Bans a user from the server (optionally timed).")
    @app_commands.describe(
        user="User to ban",
        duration="Ban duration (e.g. 1d, 12h, 7 days, or 'perm' for permanent). Default is 7 days.",
        reason="Reason for the ban"
    )
    @app_commands.checks.has_permissions(ban_members=True)
    @app_commands.checks.bot_has_permissions(ban_members=True)
    @app_commands.guild_only()
    @cooldown(cl=5, tm=15.0, ft=3)
    async def ban(
        self,
        interaction: Interaction,
        user: discord.Member,
        duration: str = "7d",
        reason: str = "No reason provided"
    ):
        log.trace(f"Ban invoked by {interaction.user.id} on {user.id} for {duration}")
        await interaction.response.defer(ephemeral=False)

        error_msg = await check_moderation_target(interaction, user, self.bot, "ban")
        if error_msg:
            return await interaction.followup.send(error_msg, ephemeral=True)

        dur_norm = (duration or "").strip().lower()
        if dur_norm in ("perm", "permanent", "forever", "0"):
            expiry = 0
            dur_label = "permanently"
        else:
            duration_seconds = parse_duration(duration)
            if duration_seconds is None or duration_seconds <= 0:
                return await interaction.followup.send(
                    "❌ Invalid duration format. Try `3d`, `12h`, `30m`, `7 days`, or `perm`.",
                    ephemeral=True
                )
            expiry = int(time.time()) + duration_seconds
            dur_label = f"for {duration}"

        # Execute ban
        try:
            await interaction.guild.ban(user, reason=reason, delete_message_seconds=0)
        except discord.Forbidden:
            log.warningtrace(f"Ban permission denied for {interaction.user.id} on {user.id}")
            return await interaction.followup.send("❌ I do not have permission to ban this user!", ephemeral=True)
        except Exception as e:
            log.error(f"[{interaction.guild.name}] Error banning user {user.id}: {e}", exc_info=True)
            return await interaction.followup.send("❌ An error occurred while trying to ban the user.", ephemeral=True)

        # Log case to DB
        try:
            await insert_case(
                interaction.guild.id,
                user.id,
                user.name,
                reason,
                "ban",
                interaction.user.id,
                int(time.time()),
                expiry=expiry
            )
        except Exception as db_error:
            log.error(f"Failed to log ban case to database: {db_error}", exc_info=True)

        await interaction.followup.send(
            f"✅ **{user.mention} has been banned {dur_label}.**\nReason: `{reason}`",
            ephemeral=False
        )

    @app_commands.command(name="unban", description="Unbans a user from the server.")
    @app_commands.describe(user_id="The ID or @mention of the user to unban", reason="Reason for unban")
    @app_commands.checks.has_permissions(ban_members=True)
    @app_commands.checks.bot_has_permissions(ban_members=True)
    @app_commands.guild_only()
    @cooldown(cl=5, tm=15.0, ft=3)
    async def unban(self, interaction: Interaction, user_id: str, reason: str = None):
        log.trace(f"Unban invoked by {interaction.user.id} on {user_id}")
        await interaction.response.defer(ephemeral=False)

        clean_id = user_id.strip().lstrip("<@!").rstrip(">")
        try:
            uid = int(clean_id)
            user_obj = await self.bot.fetch_user(uid)
            await interaction.guild.unban(user_obj, reason=reason or "Manual unban")
            try:
                await clear_case_expiry(interaction.guild.id, user_obj.id, "ban")
                await insert_case(
                    interaction.guild.id,
                    user_obj.id,
                    user_obj.name,
                    reason or "Manual unban",
                    "unban",
                    interaction.user.id,
                    int(time.time()),
                )
            except Exception as db_error:
                log.error(f"Failed to update/log unban case: {db_error}", exc_info=True)

            log.successtrace(f"Unban successful: {uid} by {interaction.user.id}")
            await interaction.followup.send(f"✅ **{user_obj.mention} has been unbanned.**", ephemeral=False)
        except discord.NotFound:
            log.warningtrace(f"Unban user not found: {user_id}")
            return await interaction.followup.send("❌ User not found or not banned.", ephemeral=True)
        except ValueError:
            log.warningtrace(f"Unban invalid user ID: {user_id}")
            return await interaction.followup.send("❌ Invalid User ID.", ephemeral=True)
        except discord.Forbidden:
            log.warningtrace(f"Unban permission denied for {interaction.user.id} on {user_id}")
            return await interaction.followup.send("❌ I do not have permission to unban this user!", ephemeral=True)
        except Exception as e:
            log.error(f"Error unbanning user {user_id} in guild {interaction.guild.id}: {e}", exc_info=True)
            await interaction.followup.send("❌ An error occurred while trying to unban the user.", ephemeral=True)

    @app_commands.command(name="warn", description="Warns a user.")
    @app_commands.describe(user="The user to warn", reason="The reason for the warning")
    @app_commands.checks.has_permissions(moderate_members=True)
    @app_commands.guild_only()
    @cooldown(cl=5, tm=15.0, ft=3)
    async def warn(self, interaction: Interaction, user: discord.Member, reason: str):
        log.trace(f"Warn invoked by {interaction.user.id} on {user.id}")
        await interaction.response.defer(ephemeral=False)

        error_msg = await check_moderation_target(interaction, user, self.bot, "warn", check_self=False)
        if error_msg:
            return await interaction.followup.send(error_msg, ephemeral=True)

        try:
            case_num = await insert_case(interaction.guild.id, user.id, user.name, reason, "warn", interaction.user.id, int(time.time()))
            log.successtrace(f"Warn successful: {user.id} by {interaction.user.id} (Case #{case_num})")
            await interaction.followup.send(f"✅ **{user.mention} has been warned.** (Case #{case_num})", ephemeral=False)
        except Exception as e:
            log.error(f"Error warning user {user.id}: {e}", exc_info=True)
            await interaction.followup.send("❌ An error occurred while logging the warning.", ephemeral=True)

    @app_commands.command(name="cases", description="View moderation cases for the server (optionally filtered by user).")
    @app_commands.describe(user="Filter cases for a specific user (optional)")
    @app_commands.checks.has_permissions(view_audit_log=True)
    @app_commands.checks.bot_has_permissions(view_audit_log=True)
    @app_commands.guild_only()
    @cooldown(cl=10, tm=20.0, ft=3)
    async def cases(self, interaction: Interaction, user: Optional[discord.User] = None):
        await interaction.response.defer(ephemeral=False)
        log.trace(f"Cases invoked by {interaction.user.id}")
        
        try:
            if user is not None:
                raw = await get_cases_for_user(interaction.guild.id, user.id)
                cases = [
                    (c[0], user.id, user.name, c[1], c[2], c[3], c[4], c[5])
                    for c in raw
                ]
            else:
                cases = await get_cases_for_guild(interaction.guild.id, limit=200)
        except Exception as e:
            log.error(f"Error fetching cases for guild {interaction.guild.id}: {e}", exc_info=True)
            return await interaction.followup.send("❌ An error occurred while fetching cases.", ephemeral=True)
        
        if not cases:
            msg = f"No cases found for {user.mention}." if user else "No cases found for this server."
            return await interaction.followup.send(msg, ephemeral=True)

        CASES_PER_PAGE = 10

        def get_page(page):
            embed = discord.Embed(
                title=f"Cases for {interaction.guild.name} (Page {page+1}/{(len(cases)-1)//CASES_PER_PAGE+1})",
                color=discord.Color.blue()
            )
            start = page * CASES_PER_PAGE
            end = start + CASES_PER_PAGE
            for case in cases[start:end]:
                embed.add_field(
                    name=f"Case #{case[0]}",
                    value=f"User: <@{case[1]}> ({case[2]})\n"
                          f"Type: {case[4]}\n"
                          f"Reason: {case[3]}\n",
                    inline=False
                )
            return embed

        class CasePaginator(discord.ui.View):
            def __init__(self):
                super().__init__(timeout=120)
                self.page = 0
                self.max_page = (len(cases) - 1) // CASES_PER_PAGE
                self._sync_buttons()

            def _sync_buttons(self):
                self.previous.disabled = (self.page == 0)
                self.next.disabled = (self.page >= self.max_page)

            @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
            async def previous(self, interaction_btn: discord.Interaction, button: discord.ui.Button):
                self.page -= 1
                self._sync_buttons()
                await interaction_btn.response.edit_message(embed=get_page(self.page), view=self)

            @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
            async def next(self, interaction_btn: discord.Interaction, button: discord.ui.Button):
                self.page += 1
                self._sync_buttons()
                await interaction_btn.response.edit_message(embed=get_page(self.page), view=self)

            async def on_timeout(self):
                for item in self.children:
                    item.disabled = True
                try:
                    await self.message.edit(view=self)
                except Exception:
                    pass

        view = CasePaginator()
        try:
            msg = await interaction.followup.send(embed=get_page(0), view=view, ephemeral=False)
        except discord.HTTPException as e:
            log.error(f"Failed to send cases message: {e}")
            return await interaction.followup.send("❌ An error occurred while trying to display cases.", ephemeral=True)
        view.message = msg

    @app_commands.command(name="case", description="View details of a specific case.")
    @app_commands.describe(case_id="The ID of the case to view")
    @app_commands.checks.has_permissions(view_audit_log=True)
    @app_commands.checks.bot_has_permissions(view_audit_log=True)
    @app_commands.guild_only()
    @cooldown(cl=5, tm=15.0, ft=3)
    async def case(self, interaction: Interaction, case_id: int):
        await interaction.response.defer(ephemeral=False)
        log.trace(f"Case invoked by {interaction.user.id}: #{case_id}")
        
        try:
            case = await get_case(interaction.guild.id, case_id)
        except Exception as e:
            log.error(f"Error fetching case {case_id} for guild {interaction.guild.id}: {e}", exc_info=True)
            return await interaction.followup.send("❌ An error occurred while fetching the case.", ephemeral=True)
        
        if not case:
            return await interaction.followup.send(f"❌ No case found with ID {case_id} in this server.", ephemeral=True)

        embed = discord.Embed(title=f"Case #{case[0]} Details", color=discord.Color.blue())
        details = (
            f"User: <@{case[1]}> ({case[2]})\n"
            f"Type: {case[4]}\n"
            f"Reason: {case[3]}\n"
            f"Moderator: <@{case[6]}>\n"
            f"Timestamp: <t:{case[5]}:F>"
        )
        if case[7]:
            details += f"\nExpiry: <t:{case[7]}:R>"
        embed.add_field(
            name=f"Case #{case[0]}",
            value=details,
            inline=False,
        )
        try:
            await interaction.followup.send(embed=embed, ephemeral=False)
        except discord.HTTPException as e:
            log.error(f"Failed to send case details message: {e}")
            return await interaction.followup.send("❌ An error occurred while trying to display case details.", ephemeral=True)

    @app_commands.command(name="deletecase", description="Delete a specific case.")
    @app_commands.describe(case_id="The ID of the case to delete, Please be sure before continuing.")
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.checks.bot_has_permissions(administrator=True)
    @app_commands.guild_only()
    @cooldown(cl=5, tm=15.0, ft=3)
    async def delete_case(self, interaction: Interaction, case_id: int):
        await interaction.response.defer(ephemeral=True)
        log.trace(f"DeleteCase invoked by {interaction.user.id}: #{case_id}")
        
        try:
            case = await get_case(interaction.guild.id, case_id)
            if not case:
                return await interaction.followup.send(f"❌ No case found with ID {case_id} in this server.", ephemeral=True)

            await remove_case(interaction.guild.id, case_id)
            await interaction.followup.send(f"✅ Case #{case_id} has been deleted.", ephemeral=True)
        except Exception as e:
            log.error(f"Error deleting case {case_id} in guild {interaction.guild.id}: {e}", exc_info=True)
            await interaction.followup.send("❌ An error occurred while trying to delete the case.", ephemeral=True)

    @app_commands.command(name="edit_case", description="Edit the reason for a specific case.")
    @app_commands.describe(case_number="The case number to edit", new_reason="The new reason")
    @app_commands.checks.has_permissions(moderate_members=True)
    @app_commands.guild_only()
    @cooldown(cl=5, tm=15.0, ft=3)
    async def edit_case(self, interaction: Interaction, case_number: int, new_reason: str):
        log.info(f"EditCase invoked by {interaction.user.id}: #{case_number}")
        await interaction.response.defer(ephemeral=True)

        try:
            updated = await edit_case_reason(interaction.guild.id, case_number, new_reason)
            if not updated:
                return await interaction.followup.send(f"❌ No case found with ID #{case_number}.", ephemeral=True)
            log.successtrace(f"Case edited: #{case_number} by {interaction.user.id}")
            await interaction.followup.send(f"✅ Case #{case_number} updated.", ephemeral=True)
        except Exception as e:
            log.error(f"Error editing case #{case_number}: {e}", exc_info=True)
            await interaction.followup.send("❌ Failed to edit case.", ephemeral=True)

    @app_commands.command(name="purge", description="Deletes messages with optional filters.")
    @app_commands.describe(
        user="Only delete messages from this user (optional)",
        limit="How many messages to scan (max 100, Discord API limit)",
        type="Filter type: all, links, or media",
        reason="Reason for purging (optional)"
    )
    @app_commands.choices(type=[
        app_commands.Choice(name="All messages", value="all"),
        app_commands.Choice(name="Messages containing links", value="links"),
        app_commands.Choice(name="Messages with media", value="media")
    ])
    @app_commands.checks.has_permissions(manage_messages=True)
    @app_commands.checks.bot_has_permissions(manage_messages=True)
    @app_commands.guild_only()
    @cooldown(cl=7, tm=200.0, ft=2) # some fucker made the bot get hit with 429s constantly (and still was)
    async def purge(self, interaction: Interaction, user: Optional[discord.Member] = None, limit: int = 50, type: str = "all", reason: str = None):
        await interaction.response.defer(ephemeral=True)
        log.trace(f"Purge invoked by {interaction.user.id}: {limit} messages, {type} filter, {user}")
        
        if not interaction.channel:
            return await interaction.followup.send("❌ This command must be used in a guild channel.", ephemeral=True)
        
        # Discord API limit, do not increases unless you want a nastly worded email.
        if limit > 100:
            limit = 100
        if limit < 1:
            return await interaction.followup.send("❌ Limit must be at least 1.", ephemeral=True)

        def check(msg: discord.Message):
            if user and msg.author != user:
                return False
            if type == "links" and not ("http" in (msg.content or "") or "www." in (msg.content or "")):
                return False
            if type == "media" and not msg.attachments:
                return False
            return True

        try:
            deleted = await interaction.channel.purge(limit=limit, check=check, reason=reason or "Purge command")
            
            if not deleted:
                return await interaction.followup.send("❌ No messages were deleted (none matched the filters or all were too old).", ephemeral=True)
            
            # Count messages by author
            author_counts = Counter()
            for msg in deleted:
                author_name = msg.author.display_name if hasattr(msg.author, 'display_name') else msg.author.name
                author_counts[author_name] += 1
            
            # Build response message
            total = len(deleted)
            response_lines = [f"🧹 Deleted **{total}** message{'s' if total != 1 else ''}"]
            
            # Add breakdown by user (always show if multiple users, or if filtering by specific user)
            if len(author_counts) > 1 or user is not None:
                response_lines.append("")  # Empty line separator
                for author_name, count in author_counts.most_common():
                    msg_text = "Msg." if count != 1 else "Message"
                    response_lines.append(f"**{author_name}**: {count} {msg_text}")
            
            await interaction.followup.send("\n".join(response_lines), ephemeral=True)
            
        except discord.Forbidden:
            await interaction.followup.send("❌ I don't have permission to delete messages in this channel!", ephemeral=True)
        except Exception as e:
            log.error(f"Error purging messages in channel {interaction.channel.id}: {e}", exc_info=True)
            await interaction.followup.send("❌ An error occurred while trying to purge messages.", ephemeral=True)

    @app_commands.command(name="slowmode", description="Sets the slowmode delay for the current channel.")
    @app_commands.describe(duration="Duration of slowmode (e.g., 10s, 1m, 1h). Set to 0 to disable.")
    @app_commands.checks.has_permissions(manage_channels=True)
    @app_commands.checks.bot_has_permissions(manage_channels=True)
    @app_commands.guild_only()
    @cooldown(cl=5, tm=15.0, ft=3)
    async def slowmode(self, interaction: Interaction, duration: str):
        await interaction.response.defer(ephemeral=True)
        log.trace(f"Slowmode invoked by {interaction.user.id} with duration {duration}")

        if not interaction.channel or not isinstance(interaction.channel, discord.TextChannel):
            return await interaction.followup.send("❌ This command can only be used in text channels.", ephemeral=True)

        delay_seconds = parse_duration(duration)
        if delay_seconds is None or delay_seconds < 0:
            return await interaction.followup.send("❌ Invalid duration format. Use something like `10s`, `1m`, `1h`, or `0` to disable.", ephemeral=True)
        
        if delay_seconds > 21600:
            return await interaction.followup.send("❌ Slowmode cannot exceed 6 hours (21600 seconds).", ephemeral=True)

        try:
            await interaction.channel.edit(slowmode_delay=delay_seconds, reason=f"Slowmode set by {interaction.user} via command")
            if delay_seconds == 0:
                await interaction.followup.send("✅ Slowmode has been disabled for this channel.", ephemeral=False)
            else:
                await interaction.followup.send(f"✅ Slowmode has been set to {duration} for this channel.", ephemeral=False)
        except discord.Forbidden:
            log.warningtrace(f"Slowmode permission denied for {interaction.user.id} in channel {interaction.channel.id}")
            await interaction.followup.send("❌ I don't have permission to edit this channel!", ephemeral=True)
        except Exception as e:
            log.error(f"Error setting slowmode in channel {interaction.channel.id}: {e}", exc_info=True)
            await interaction.followup.send("❌ An error occurred while trying to set slowmode.", ephemeral=True)

    @app_commands.command(name="whois", description="Get detailed information about a user.")
    @app_commands.describe(user="The user to look up (defaults to yourself).")
    @app_commands.guild_only()
    @cooldown(cl=3, tm=15.0, ft=2)
    async def whois(self, interaction: discord.Interaction, user: discord.User | discord.Member = None):
        await interaction.response.defer(thinking=True)

        member = user or interaction.user
        if isinstance(member, discord.User):
            member = interaction.guild.get_member(member.id) or member

        try:
            created_utc = getattr(member, "created_at", None)
            joined_utc = getattr(member, "joined_at", None)
            if created_utc:
                created_utc = created_utc.replace(tzinfo=datetime.timezone.utc)
            if joined_utc:
                joined_utc = joined_utc.replace(tzinfo=datetime.timezone.utc)

            age_days = (datetime.datetime.now(datetime.timezone.utc) - created_utc).days if created_utc else 0
            young_account = age_days < 60

            color = member.color if hasattr(member, "color") and getattr(member.color, "value", 0) != 0 else 0x5865F2
            embed = discord.Embed(
                title=f"🕵️ User Info — {getattr(member, 'display_name', member.name)}",
                color=color
            )

            embed.add_field(name="Display Name", value=getattr(member, "display_name", member.name), inline=True)
            embed.add_field(name="Username", value=member.name, inline=True)
            embed.add_field(name="User ID", value=f"`{member.id}`", inline=True)

            if created_utc:
                embed.add_field(name="Account Created", value=created_utc.strftime("%d/%m/%Y at %I:%M:%S %p UTC"), inline=False)
            if joined_utc:
                embed.add_field(name="Joined Server", value=joined_utc.strftime("%d/%m/%Y at %I:%M:%S %p UTC"), inline=False)

            if getattr(member, "communication_disabled_until", None):
                until_time = member.communication_disabled_until
                embed.add_field(name="⏳ Timed Out Until", value=until_time.strftime("%d/%m/%Y at %I:%M:%S %p UTC"), inline=False)

            if getattr(member, "nick", None):
                embed.add_field(name="Nickname", value=member.nick, inline=False)
            
            if isinstance(member, discord.Member):
                perms = member.guild_permissions
                notable = {
                    "Administrator": perms.administrator,
                    "Kick Members": perms.kick_members,
                    "Ban Members": perms.ban_members,
                    "Manage Channels": perms.manage_channels,
                    "Manage Guild": perms.manage_guild,
                    "Manage Messages": perms.manage_messages,
                    "Manage Roles": perms.manage_roles,
                    "Manage Webhooks": perms.manage_webhooks,
                    "Manage Emojis": perms.manage_emojis,
                    "Manage Nicknames": perms.manage_nicknames,
                    "View Audit Log": perms.view_audit_log,
                    "View Server Insights": getattr(perms, "view_server_insights", False) or getattr(perms, "view_guild_insights", False),
                }
                perm_list = [name for name, val in notable.items() if val]
                embed.add_field(name="Key Permissions", value=", ".join(perm_list) if perm_list else "None", inline=False)

            avatar_url = member.avatar.url if member.avatar else member.default_avatar.url
            banner_url = None
            try:
                user_obj = await interaction.client.fetch_user(member.id)
                if user_obj.banner:
                    banner_url = user_obj.banner.url
            except Exception as e:
                log.warning(f"Failed to fetch banner for {member.id}: {e}")

            embed.set_thumbnail(url=avatar_url)
            links = f"[Avatar]({avatar_url})" + (f" | [Banner]({banner_url})" if banner_url else "")
            embed.add_field(name="Links", value=links, inline=False)

            marker = "🤖 Bot Account" if member.bot else "🧍 Human Account"
            embed.add_field(name="Account Type", value=marker, inline=False)

            if young_account:
                embed.set_footer(text="⚠️ YOUNG ACCOUNT DETECTED — Registered less than 60 days ago")
            else:
                embed.set_footer(text=f"Requested by {interaction.user.display_name}")

            log.successtrace(f"Whois successful for {interaction.user.id}")
            await interaction.followup.send(embed=embed)

        except Exception as e:
            log.error(f"WHOIS failed for {member}: {e}", exc_info=True)
            await interaction.followup.send("❌ Failed to fetch user info. Check logs for details.", ephemeral=True)

    @app_commands.command(name="nickname", description="Change a user's nickname")
    @app_commands.describe(target="The user to nickname", name="The new nickname (leave empty to reset)")
    @app_commands.default_permissions(manage_nicknames=True)
    @app_commands.guild_only()
    @cooldown(cl=5, tm=15.0, ft=3)
    async def nickname(self, interaction: Interaction, target: discord.Member, name: str = None):
        if not interaction.guild:
            return await interaction.response.send_message("❌ This command must be used in a server.", ephemeral=True)
            
        err = await check_moderation_target(interaction, target, self.bot, "change nickname", check_self=False)
        if err:
            return await interaction.response.send_message(err, ephemeral=True)
            
        try:
            await target.edit(nick=name)
            log.success(f"Nickname of {target.id} changed to {name} by {interaction.user.id}")
            if name:
                await interaction.response.send_message(f"✅ Changed {target.mention}'s nickname to **{name}**.", ephemeral=True)
            else:
                await interaction.response.send_message(f"✅ Reset {target.mention}'s nickname.", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message("❌ I don't have permission to change that user's nickname.", ephemeral=True)
        except Exception as e:
            log.error(f"Failed to change nickname: {e}")
            await interaction.response.send_message("❌ Something went wrong.", ephemeral=True)

    @app_commands.command(name="history", description="View moderation history for a user")
    @app_commands.describe(target="The user to check")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    @cooldown(cl=5, tm=15.0, ft=3)
    async def history(self, interaction: Interaction, target: discord.Member):
        if not interaction.guild:
            return await interaction.response.send_message("❌ This command must be used in a server.", ephemeral=True)
            
        await interaction.response.defer(ephemeral=False)
        cases = await get_cases_for_user(interaction.guild.id, target.id)
        
        if not cases:
            return await interaction.followup.send(f"✅ {target.mention} has a clean record!")
            
        embed = discord.Embed(title=f"Moderation History: {target.display_name}", color=discord.Color.blue())
        desc = ""
        for c in cases[:15]: 
            c_num, c_reason, c_action, c_ts, _c_mod, _c_exp = c
            dt = datetime.datetime.fromtimestamp(c_ts).strftime("%Y-%m-%d")
            desc += f"`#{c_num}` **{c_action.upper()}** on {dt} - {c_reason}\n"
            
        if len(cases) > 15:
            desc += f"\n*...and {len(cases) - 15} more cases.*"
            
        embed.description = desc
        embed.set_thumbnail(url=target.display_avatar.url)
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="lockdown", description="Lockdown the current channel, category, or server.")
    @app_commands.choices(scope=[
        app_commands.Choice(name="Channel", value="channel"),
        app_commands.Choice(name="Category", value="category"),
        app_commands.Choice(name="Server", value="server"),
    ], action=[
        app_commands.Choice(name="Lock", value="lock"),
        app_commands.Choice(name="Unlock", value="unlock"),
    ])
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.guild_only()
    @cooldown(cl=10, tm=30.0, ft=3)
    async def lockdown(self, interaction: Interaction, scope: app_commands.Choice[str] = None, action: app_commands.Choice[str] = None):
        if not interaction.guild:
            return await interaction.response.send_message("❌ This command must be used in a server.", ephemeral=True)
            
        scope_val = scope.value if scope else "channel"
        action_val = action.value if action else "lock"
        is_lock = (action_val == "lock")
        
        await interaction.response.defer(ephemeral=False)
        
        channels_to_lock = []
        if scope_val == "channel":
            channels_to_lock = [interaction.channel]
        elif scope_val == "category":
            if not interaction.channel.category:
                channels_to_lock = [interaction.channel]
            else:
                channels_to_lock = interaction.channel.category.channels
        else:
            channels_to_lock = interaction.guild.channels
            
        locked_count = 0
        for channel in channels_to_lock:
            if not isinstance(channel, (discord.TextChannel, discord.ForumChannel, discord.Thread)):
                continue
                
            try:
                if isinstance(channel, discord.Thread):
                    if is_lock:
                        await channel.edit(locked=True, reason=f"Lockdown by {interaction.user}")
                    else:
                        await channel.edit(locked=False, reason=f"Unlockdown by {interaction.user}")
                    locked_count += 1
                    continue
                    
                overwrites = channel.overwrites
                everyone_role = interaction.guild.default_role
                everyone_ow = overwrites.get(everyone_role, discord.PermissionOverwrite())
                
                everyone_ow.send_messages = False if is_lock else None
                everyone_ow.create_public_threads = False if is_lock else None
                everyone_ow.send_messages_in_threads = False if is_lock else None
                overwrites[everyone_role] = everyone_ow
                
                if is_lock:
                    for target, ow in list(overwrites.items()):
                        if isinstance(target, discord.Role) and target != everyone_role:
                            if ow.send_messages == True:
                                if not (target.permissions.manage_messages or target.permissions.administrator or target.permissions.manage_channels):
                                    ow.send_messages = False
                                    ow.create_public_threads = False
                                    overwrites[target] = ow
                else:
                    for target, ow in list(overwrites.items()):
                        if isinstance(target, discord.Role) and target != everyone_role:
                            if ow.send_messages == False:
                                if not (target.permissions.manage_messages or target.permissions.administrator or target.permissions.manage_channels):
                                    ow.send_messages = None
                                    ow.create_public_threads = None
                                    overwrites[target] = ow
                
                await channel.edit(overwrites=overwrites, reason=f"{action_val.title()} by {interaction.user}")
                locked_count += 1
                await asyncio.sleep(0.5)
            except discord.Forbidden:
                pass
            except Exception as e:
                log.error(f"Lockdown error on channel {channel.name}: {e}")
                
        emoji = "🔒" if is_lock else "🔓"
        await interaction.followup.send(f"{emoji} {action_val.title()} applied to {locked_count} channels in `{scope_val}` scope.")


class ModeratorCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
    
    async def cog_load(self):
        self.bot.tree.add_command(ModeratorCommands(self.bot))


async def setup(bot):
    await bot.add_cog(ModeratorCog(bot))