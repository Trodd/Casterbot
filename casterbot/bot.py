"""Main bot logic and sync loop."""
from __future__ import annotations  # AGENTS-AUDIT: banned by AGENTS for active Python 3.14-oriented code.

import asyncio  # AGENTS-AUDIT: ruff reports this import is unused.
import logging
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

from . import config, db, sheets, sheet_sources
from .views import ClaimView, CloseChannelView

# === MAINTAINABILITY / AGENTS AUDIT ANNOTATIONS ===
# AGENTS violation: uses `from __future__ import annotations` in an active module.
# AGENTS violation: many broad `except Exception` blocks log and continue without re-raise.
# AGENTS violation: command callbacks are missing explicit return type annotations (`-> None`).
# AGENTS violation: no Protocol boundaries for external services (Discord/OpenAI/DB), increasing coupling.
# AGENTS violation: no pydantic validation at untrusted boundaries before state-changing operations.
# Code smell: this module is oversized and multi-responsibility (bot lifecycle, sync engine, command registry).
# Code smell: `_register_commands` is a very large nested function, difficult to test and reason about.
# Code smell: global mutable singleton `bot_instance` introduces hidden lifecycle state.
# Code smell: role checks and team-role lookups are duplicated across commands.
# Code smell: repeated message refresh/update logic appears in multiple command handlers.
# AUDIT COUNTS: format gate failed for this file; ruff findings=1; pyright findings=31.
# AUDIT COUNTS: source scan found future_imports=1, broad_except=13, untyped_defs=15, print_calls=0.
# AUDIT SCOPE: every `except Exception` in this file is part of the AGENTS fail-closed violation class.
# AUDIT SCOPE: every command callback lacking `-> None` is part of the complete-typing violation class.

# Set up logging to both console and file
log_format = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
log_dir = Path(__file__).resolve().parent.parent / "logs"
log_dir.mkdir(exist_ok=True)
log_file = log_dir / "casterbot.log"

# Create handlers
console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)
console_handler.setFormatter(logging.Formatter(log_format))

file_handler = RotatingFileHandler(
    log_file,
    maxBytes=5 * 1024 * 1024,  # 5 MB
    backupCount=3,  # Keep 3 backup files
    encoding="utf-8",
)
file_handler.setLevel(logging.INFO)
file_handler.setFormatter(logging.Formatter(log_format))

# Configure root logger
logging.basicConfig(
    level=logging.INFO,
    format=log_format,
    handlers=[console_handler, file_handler],
)
log = logging.getLogger("casterbot")

# Quiet discord.py's noisy gateway logs
logging.getLogger("discord.gateway").setLevel(logging.WARNING)
logging.getLogger("discord.http").setLevel(logging.WARNING)
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
logging.getLogger("aiohttp.server").setLevel(logging.CRITICAL)

# Suppress Windows asyncio connection reset errors
class ConnectionResetFilter(logging.Filter):
    def filter(self, record):
        if record.exc_info:
            exc_type = record.exc_info[0]
            if exc_type and issubclass(exc_type, ConnectionResetError):
                return False
        return True

logging.getLogger("asyncio").addFilter(ConnectionResetFilter())


class CasterBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.guilds = True
        intents.members = True
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)
        self._web_runner = None

    async def setup_hook(self) -> None:
        await db.init_db()
        log.info("Database initialized")

        # Load any admin-saved sheet URLs from the database
        await sheet_sources.ensure_loaded()

        # Eagerly preload rankings and rosters so the web UI has team data immediately
        try:
            await sheets.fetch_rankings()
            await sheets.fetch_rosters()
            await sheets.fetch_player_history()
            await sheets.fetch_cooldowns()
            await sheets.fetch_actions()
            await sheets.fetch_team_roles()
            log.info("Rankings, rosters, player history, cooldowns, actions, and team roles preloaded")
        except Exception as exc:
            log.warning(f"Could not preload rankings/rosters/player history/cooldowns/actions/team roles: {exc}")

        # Register persistent views for existing matches
        await self._register_persistent_views()

        # Start web server if enabled
        if config.WEB_ENABLED:
            from . import web
            self._web_runner = await web.start_web_server(
                bot=self,
                host=config.WEB_HOST,
                port=config.WEB_PORT,
                ssl_cert=config.WEB_SSL_CERT,
                ssl_key=config.WEB_SSL_KEY,
            )

        # Sync slash commands
        if config.GUILD_ID:
            guild = discord.Object(id=config.GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        log.info("Slash commands synced")

        # Start background sync loop
        self.sync_matches_loop.start()

    async def _register_persistent_views(self) -> None:
        """Re-register views for matches that have claim messages."""
        matches_with_msg = await db.get_matches_with_message()
        claim_rows = [m for m in matches_with_msg if m.get("message_id")]
        for row in claim_rows:
            self.add_view(ClaimView(row["match_id"]))
        log.info(f"Registered {len(claim_rows)} persistent claim views")
        
        # Register close channel views for private channels
        channel_rows = [m for m in matches_with_msg if m.get("private_channel_id")]
        for row in channel_rows:
            self.add_view(CloseChannelView(row["match_id"]))
            self.add_view(CloseChannelView(row["match_id"], confirming=True))
        log.info(f"Registered {len(channel_rows)} persistent close channel views")

    async def on_ready(self) -> None:
        log.info(f"Logged in as {self.user} (ID: {self.user.id})")

    async def on_message(self, message: discord.Message) -> None:
        # Ignore messages from bots (including self)
        if message.author.bot:
            return

        # Only respond to replies to the bot in private match channels
        if not message.reference or not message.reference.message_id:
            return

        # Check if OpenAI is configured
        if not config.OPENAI_API_KEY:
            return

        # Check if this is a private match channel
        match = await db.get_match_by_channel_id(message.channel.id)
        if not match:
            return

        # Check if the replied-to message is from the bot
        try:
            replied_msg = await message.channel.fetch_message(message.reference.message_id)
        except discord.NotFound:
            return
        if replied_msg.author != self.user:
            return

        # Generate AI response
        try:
            from openai import AsyncOpenAI

            client = AsyncOpenAI(api_key=config.OPENAI_API_KEY)
            response = await client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are Jack, the AI companion from the VR game Lone Echo. "
                            "You're helpful, witty, and have a calm but warm personality. "
                            "You refer to the user casually, like a trusted crewmate. "
                            "You're currently assisting a broadcast crew for an Echo VR esports league. "
                            "Keep responses concise and conversational — a few sentences max. "
                            "Sprinkle in subtle space/zero-g references when it feels natural, but don't overdo it."
                        ),
                    },
                    {"role": "user", "content": message.content},
                ],
            )
            reply_text = response.choices[0].message.content
            if reply_text:
                await message.reply(reply_text)
        except Exception as e:  # AGENTS-AUDIT: broad exception is logged without re-raise/fail-closed behavior.
            log.error(f"OpenAI response error: {e}")

    async def close(self) -> None:
        # Stop web server if running
        if self._web_runner:
            from . import web
            await web.stop_web_server(self._web_runner)
        await super().close()

    @tasks.loop(seconds=config.SYNC_INTERVAL_SECONDS)
    async def sync_matches_loop(self) -> None:
        await self.wait_until_ready()
        try:
            await sync_matches(self)
            # Check if leaderboard cycle has ended
            cycle_id = await db.check_cycle_end()
            if cycle_id:
                log.info(f"Leaderboard cycle ended and archived (#{cycle_id})")
        except Exception as e:
            log.exception(f"Sync loop error: {e}")

    @sync_matches_loop.before_loop
    async def before_sync_loop(self) -> None:
        await self.wait_until_ready()
        # Run once immediately
        await sync_matches(self)


async def sync_matches(bot: CasterBot) -> int:
    """Fetch matches from sheet, insert new ones, post claim messages. Returns count of new messages."""
    import time
    
    log.debug("Syncing matches from sheet...")
    await sheet_sources.ensure_loaded()
    matches = await sheets.fetch_upcoming_matches()
    log.debug(f"Fetched {len(matches)} upcoming matches")

    # Refresh team rankings cache
    await sheets.fetch_rankings()

    # Refresh roster cache
    await sheets.fetch_rosters()

    # Refresh player name history (before cooldowns so IDs can resolve)
    await sheets.fetch_player_history()

    # Refresh cooldown list cache
    await sheets.fetch_cooldowns()

    # Refresh action list (suspensions/bans)
    await sheets.fetch_actions()

    # Refresh team roles cache
    await sheets.fetch_team_roles()

    existing_matches = await db.get_matches_with_message()

    # Get current match IDs from sheet
    sheet_match_ids = {m.match_id for m in matches}

    # SAFETY: If sheet returned 0 matches but we have existing matches,
    # this is likely a fetch failure - don't mark anything as missing
    if len(matches) == 0 and len(existing_matches) > 0:
        log.warning("Sheet returned 0 matches but we have existing matches - skipping (possible fetch failure)")
        return 0
    
    channel = bot.get_channel(config.CLAIM_CHANNEL_ID)
    current_time = int(time.time())
    
    for match in existing_matches:
        # Check if match has expired (past match time) and has no private channel
        match_ts = match.get("match_timestamp")
        if match_ts and match_ts < current_time and not match.get("private_channel_id"):
            # Match time has passed and no private channel was created - clean up
            if channel and match.get("message_id"):
                try:
                    msg = await channel.fetch_message(match["message_id"])
                    await msg.delete()
                    log.info(f"Deleted expired claim message: {match['team_a']} vs {match['team_b']}")
                except discord.NotFound:
                    log.debug(f"Message already deleted for expired match: {match['match_id']}")
                except Exception as e:
                    log.error(f"Failed to delete message for expired match {match['match_id']}: {e}")
            await db.delete_match(match["match_id"])
            log.info(f"Removed expired match from DB: {match['team_a']} vs {match['team_b']}")
            continue
        
        if match["match_id"] not in sheet_match_ids:
            # Match not in sheet
            # Keep match if there's still an active private channel
            if match.get("private_channel_id"):
                log.debug(f"Keeping {match['team_a']} vs {match['team_b']} - private channel still active")
                continue
            
            # Mark as missing and check if it's been missing long enough (5 minutes)
            await db.mark_match_missing(match["match_id"])
            missing_since = await db.get_missing_since(match["match_id"])
            
            if missing_since and (time.time() - missing_since) >= 300:  # 5 minutes
                # Been missing for 5+ minutes, safe to delete
                if channel and match.get("message_id"):
                    try:
                        msg = await channel.fetch_message(match["message_id"])
                        await msg.delete()
                        log.info(f"Deleted message for removed match: {match['team_a']} vs {match['team_b']}")
                    except discord.NotFound:
                        log.debug(f"Message already deleted for match: {match['match_id']}")
                    except Exception as e:
                        log.error(f"Failed to delete message for {match['match_id']}: {e}")
                await db.delete_match(match["match_id"])
                log.info(f"Removed match from DB (missing 5+ min): {match['team_a']} vs {match['team_b']}")
            else:
                log.debug(f"Match {match['team_a']} vs {match['team_b']} missing from sheet, waiting before deletion...")
        else:
            # Match still on sheet - clear missing flag and verify message exists
            await db.clear_match_missing(match["match_id"])
            
            if channel and match.get("message_id"):
                try:
                    await channel.fetch_message(match["message_id"])
                except discord.NotFound:
                    # Message was deleted externally, clear ID so it gets reposted
                    await db.clear_message_id(match["match_id"])
                    log.info(f"Message missing for {match['team_a']} vs {match['team_b']}, will repost")
                except Exception as e:
                    log.error(f"Error checking message for {match['match_id']}: {e}")

    new_count = 0
    for m in matches:
        inserted = await db.upsert_match(
            match_id=m.match_id,
            team_a=m.team_a,
            team_b=m.team_b,
            match_date=m.match_date,
            match_time=m.match_time,
            match_timestamp=int(m.match_datetime.timestamp()),
            match_type=m.match_type,
        )
        # Clear missing flag since match is on sheet
        await db.clear_match_missing(m.match_id)
        if inserted:
            new_count += 1

    # Post messages for matches without one
    pending = await db.get_matches_without_message()
    if not channel:
        log.warning(f"Claim channel {config.CLAIM_CHANNEL_ID} not found")
        return new_count

    for match in pending:
        claims = await db.get_claims(match["match_id"])
        view = ClaimView(match["match_id"], match, claims)
        bot.add_view(view)
        try:
            msg = await channel.send(view=view)
            await db.set_message_id(match["match_id"], msg.id, channel.id)
            log.info(f"Posted claim message for {match['team_a']} vs {match['team_b']}")
        except Exception as e:
            log.error(f"Failed to post claim message: {e}")

    return new_count


# Slash commands
bot_instance: CasterBot | None = None


def get_bot() -> CasterBot:
    global bot_instance
    if bot_instance is None:
        bot_instance = CasterBot()
        _register_commands(bot_instance)
    return bot_instance


def _register_commands(bot: CasterBot) -> None:
    @bot.tree.command(name="sync_matches", description="Manually sync upcoming matches from the sheet")
    async def cmd_sync_matches(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        count = await sync_matches(bot)
        await interaction.followup.send(f"Sync complete. {count} new matches added.", ephemeral=True)

    @bot.tree.command(name="match_status", description="Show claim status for a match")
    @app_commands.describe(match_id="The match ID number (shown on claim message)")
    async def cmd_match_status(interaction: discord.Interaction, match_id: int):
        match = await db.get_match_by_simple_id(match_id)
        if not match:
            await interaction.response.send_message("Match not found.", ephemeral=True)
            return
        claims = await db.get_claims(match["match_id"])
        view = ClaimView(match["match_id"], match, claims)
        await interaction.response.send_message(view=view, ephemeral=True)

    @bot.tree.command(name="force_channel", description="Force create the private channel for a match (admin)")
    @app_commands.describe(match_id="The match ID number")
    async def cmd_force_channel(interaction: discord.Interaction, match_id: int):
        match = await db.get_match_by_simple_id(match_id)
        if not match:
            await interaction.response.send_message("Match not found.", ephemeral=True)
            return
        if match.get("private_channel_id"):
            await interaction.response.send_message(
                f"Channel already exists: <#{match['private_channel_id']}>", ephemeral=True
            )
            return
        claims = await db.get_claims(match["match_id"])
        from .views import create_private_match_channel
        channel = await create_private_match_channel(interaction, match, claims)
        if channel:
            await interaction.response.send_message(f"Created <#{channel.id}>", ephemeral=True)
        else:
            await interaction.response.send_message("Failed to create channel.", ephemeral=True)

    @bot.tree.command(name="refresh_messages", description="Refresh all claim messages (updates UI)")
    async def cmd_refresh_messages(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        matches = await db.get_matches_with_message()
        channel = bot.get_channel(config.CLAIM_CHANNEL_ID)
        if not channel:
            await interaction.followup.send("Claim channel not found.", ephemeral=True)
            return
        
        updated = 0
        for match in matches:
            if not match.get("message_id"):
                continue
            try:
                msg = await channel.fetch_message(match["message_id"])
                claims = await db.get_claims(match["match_id"])
                new_view = ClaimView(match["match_id"], match, claims)
                await msg.edit(view=new_view)
                updated += 1
            except discord.NotFound:
                log.info(f"Message not found for {match['match_id']}")
            except Exception as e:
                log.error(f"Failed to refresh message for {match['match_id']}: {e}")
        
        await interaction.followup.send(f"Refreshed {updated} claim messages.", ephemeral=True)

    @bot.tree.command(name="refresh_roster", description="Refresh the roster message in this match channel")
    async def cmd_refresh_roster(interaction: discord.Interaction):
        # Find match by current channel
        match = await db.get_match_by_channel_id(interaction.channel_id)
        if not match:
            await interaction.response.send_message(
                "This command must be used in a match channel.", ephemeral=True
            )
            return
        
        claims = await db.get_claims(match["match_id"])
        
        # Find team roles for pings
        team_roles = []
        if interaction.guild:
            team_a_lower = match['team_a'].lower()
            team_b_lower = match['team_b'].lower()
            for role in interaction.guild.roles:
                if role.name.lower().startswith("team:"):
                    team_name = role.name[5:].strip().lower()
                    if team_name == team_a_lower or team_name == team_b_lower:
                        team_roles.append(role)
        
        from .views import _build_roster_message
        roster_msg = _build_roster_message(match, claims, team_roles)
        await interaction.response.send_message(roster_msg)

    @bot.tree.command(name="manage_claim", description="Add or remove a user from a match slot (admin)")
    @app_commands.describe(
        match_id="The match ID number (shown on claim message)",
        action="Add or remove a user",
        role="Role type",
        slot="Slot number (1-2 for caster, 1 for camop/sideline)",
        user="User to add (required for Add action)"
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Add", value="add"),
            app_commands.Choice(name="Remove", value="remove"),
        ],
        role=[
            app_commands.Choice(name="Caster", value="caster"),
            app_commands.Choice(name="Cam Op", value="camop"),
            app_commands.Choice(name="Sideline", value="sideline"),
        ]
    )
    async def cmd_manage_claim(interaction: discord.Interaction, match_id: int, action: str, role: str, slot: int, user: discord.Member | None = None):
        match = await db.get_match_by_simple_id(match_id)
        if not match:
            await interaction.response.send_message("Match not found.", ephemeral=True)
            return
        
        internal_match_id = match["match_id"]
        
        # Validate slot number
        from .views import MAX_CASTERS, MAX_CAMOPS, MAX_SIDELINE
        max_slot = MAX_CASTERS if role == "caster" else (MAX_CAMOPS if role == "camop" else MAX_SIDELINE)
        if slot < 1 or slot > max_slot:
            await interaction.response.send_message(f"Invalid slot. {role} has slots 1-{max_slot}.", ephemeral=True)
            return
        
        role_display = role.capitalize() if role != "camop" else "Cam Op"
        
        if action == "add":
            if not user:
                await interaction.response.send_message("You must specify a user to add.", ephemeral=True)
                return
            # Add user to slot
            previous = await db.claim_slot(internal_match_id, user.id, role, slot)
            if previous:
                result_msg = f"Added {user.mention} as {role_display} {slot} (replaced <@{previous}>)."
            else:
                result_msg = f"Added {user.mention} as {role_display} {slot}."
        else:
            # Remove current holder
            removed_user = await db.remove_claim_by_slot(internal_match_id, role, slot)
            if not removed_user:
                await interaction.response.send_message("That slot is already empty.", ephemeral=True)
                return
            result_msg = f"Removed <@{removed_user}> from {role_display} {slot}."
        
        # Refresh the claim message
        channel = bot.get_channel(config.CLAIM_CHANNEL_ID)
        if channel and match.get("message_id"):
            try:
                msg = await channel.fetch_message(match["message_id"])
                claims = await db.get_claims(internal_match_id)
                new_view = ClaimView(internal_match_id, match, claims)
                await msg.edit(view=new_view)
            except Exception as e:
                log.error(f"Failed to refresh message: {e}")
        
        await interaction.response.send_message(result_msg, ephemeral=True)

    @bot.tree.command(name="force_delete", description="Force delete a match and its private channel without counting toward leaderboard (admin)")
    @app_commands.describe(
        match_id="The match ID number (shown on claim message)"
    )
    async def cmd_force_delete(interaction: discord.Interaction, match_id: int):
        match = await db.get_match_by_simple_id(match_id)
        if not match:
            await interaction.response.send_message("Match not found.", ephemeral=True)
            return
        
        await interaction.response.defer(ephemeral=True)
        
        internal_match_id = match["match_id"]
        deleted_items = []
        
        # Delete private channel if it exists
        if match.get("private_channel_id"):
            try:
                private_channel = interaction.client.get_channel(match["private_channel_id"])
                if private_channel:
                    await private_channel.delete(reason=f"Force deleted by {interaction.user}")
                    deleted_items.append("private channel")
            except discord.NotFound:
                pass
            except Exception as e:
                log.error(f"Failed to delete private channel: {e}")
        
        # Delete claim message if it exists
        if match.get("message_id"):
            try:
                claim_channel = interaction.client.get_channel(config.CLAIM_CHANNEL_ID)
                if claim_channel:
                    msg = await claim_channel.fetch_message(match["message_id"])
                    await msg.delete()
                    deleted_items.append("claim message")
            except discord.NotFound:
                pass
            except Exception as e:
                log.error(f"Failed to delete claim message: {e}")
        
        # Delete match from DB (does NOT increment leaderboard)
        await db.delete_match(internal_match_id)
        deleted_items.append("match data")
        
        await interaction.followup.send(
            f"Force deleted match **{match['team_a']} vs {match['team_b']}** (ID: {match_id}).\n"
            f"Deleted: {', '.join(deleted_items)}.\n"
            f"⚠️ Leaderboard was NOT updated.",
            ephemeral=True
        )

    @bot.tree.command(name="margarita", description="Request a margarita from the margarita machine")
    async def cmd_margarita(interaction: discord.Interaction):
        import random
        flavors = ["Classic Lime", "Strawberry", "Mango", "Spicy Jalapeño", "Blue Curaçao", "Watermelon", "Peach", "Pineapple", "Coconut", "Passion Fruit", "Blood Orange", "Blackberry"]
        flavor = random.choice(flavors)
        responses = [
            f"🍹 **WHIRRRR** The margarita machine dispenses a fresh {flavor} margarita for {interaction.user.mention}!",
            f"🧊 Ice crushed. Tequila poured. Lime squeezed. {interaction.user.mention} receives a {flavor} margarita! 🍹",
            f"🍹 One {flavor} margarita, coming right up! *slides drink across the bar to {interaction.user.mention}*",
            f"⚠️ ERROR: Margarita machine is out of... just kidding! 🍹 Here's your {flavor} margarita, {interaction.user.mention}!",
            f"🎰 *slot machine noises* 🍹🍹🍹 JACKPOT! {interaction.user.mention} wins a {flavor} margarita!",
            f"🤖 BEEP BOOP. Margarita protocol initiated. Dispensing {flavor} margarita to {interaction.user.mention}. 🍹",
            f"🌴 A tiny beach umbrella pops out, followed by a {flavor} margarita for {interaction.user.mention}! 🍹🏖️",
            f"🍹 The margarita machine hums approvingly and presents {interaction.user.mention} with a perfectly crafted {flavor} margarita.",
            f"🎵 *Margaritaville plays softly* 🍹 {interaction.user.mention}, your {flavor} margarita awaits!",
            f"🧪 After careful scientific analysis... the optimal drink for {interaction.user.mention} is a {flavor} margarita! 🍹",
            # Echo Arena themed
            f"🥏 {interaction.user.mention} catches the disc— wait no, it's a {flavor} margarita! 🍹",
            f"💥 STUNNED! {interaction.user.mention} gets hit with a {flavor} margarita to the face! 🍹",
            f"🚀 {interaction.user.mention} launches out of the tube and grabs a {flavor} margarita mid-flight! 🍹",
            f"🎯 GOAL! {interaction.user.mention} scores a {flavor} margarita! The crowd goes wild! 🍹",
            f"⚡ {interaction.user.mention} jousts the margarita machine and wins a {flavor} margarita! 🍹",
            f"🔄 Self-pass into regrab! {interaction.user.mention} secures the {flavor} margarita! 🍹",
            f"🍹 {interaction.user.mention} boosts off the wall and intercepts a {flavor} margarita!",
            f"🎮 **OVERTIME!** {interaction.user.mention} clutches it with a {flavor} margarita! 🍹",
            f"🛸 {interaction.user.mention} floats through zero-g and catches a {flavor} margarita drifting by. 🍹",
            f"💫 {interaction.user.mention} arcs a beautiful {flavor} margarita right into their own hands! 🍹",
            f"🧤 Clean catch! {interaction.user.mention} grabs the {flavor} margarita out of the air! 🍹",
            f"🏆 ESL Champion {interaction.user.mention} is awarded a ceremonial {flavor} margarita! 🍹",
            f"🤖 RAD clears {interaction.user.mention} for a {flavor} margarita. No headbutting detected. 🍹",
        ]
        await interaction.response.send_message(random.choice(responses))

    @bot.tree.command(name="leaderboard", description="Show the caster leaderboard (including cam ops and sideline)")
    async def cmd_leaderboard(interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("Could not access server.", ephemeral=True)
            return
        
        # Get all members with caster or cam op roles (including training roles)
        eligible_members: set[int] = set()
        for role_id in (config.CASTER_ROLE_ID, config.CAMOP_ROLE_ID, config.CASTER_TRAINING_ROLE_ID, config.CAMOP_TRAINING_ROLE_ID):
            if role_id:
                role = guild.get_role(role_id)
                if role:
                    for member in role.members:
                        eligible_members.add(member.id)
        
        # Exclude the bot itself
        if bot.user:
            eligible_members.discard(bot.user.id)
        
        if not eligible_members:
            await interaction.response.send_message("No casters or cam ops found.", ephemeral=True)
            return
        
        # Get cast counts for all eligible members
        entries = []
        for user_id in eligible_members:
            count = await db.get_user_cast_count(user_id)
            entries.append({"user_id": user_id, "cast_count": count})
        
        # Sort by cast count descending
        entries.sort(key=lambda e: e["cast_count"], reverse=True)
        
        lines = ["# 🎙️ Caster Leaderboard\n"]
        for i, entry in enumerate(entries, start=1):
            medal = "🥇" if i == 1 else "🥈" if i == 2 else "🥉" if i == 3 else f"**{i}.**"
            lines.append(f"{medal} <@{entry['user_id']}> — **{entry['cast_count']}** casts")
        
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @bot.tree.command(name="set_week", description="Set the current season and week number")
    @app_commands.describe(
        season="Season number or name (e.g., '5' or 'S5')",
        week="Week number (e.g., '3')"
    )
    async def cmd_set_week(interaction: discord.Interaction, season: str, week: str):
        await db.set_setting("season", season)
        await db.set_setting("week", week)
        await interaction.response.send_message(
            f"Updated to **Season {season}, Week {week}**", ephemeral=True
        )

    @bot.tree.command(name="reset_leaderboard", description="Reset the caster leaderboard (admin)")
    async def cmd_reset_leaderboard(interaction: discord.Interaction):
        count = await db.reset_leaderboard()
        await interaction.response.send_message(
            f"Leaderboard reset. Cleared {count} entries.", ephemeral=True
        )

    @bot.tree.command(name="edit_leaderboard", description="Edit a user's cast count (admin)")
    @discord.app_commands.describe(
        user="The user to edit",
        count="The new cast count (0 to remove from leaderboard)"
    )
    async def cmd_edit_leaderboard(
        interaction: discord.Interaction,
        user: discord.Member,
        count: int
    ):
        old_count = await db.get_user_cast_count(user.id)
        await db.set_cast_count(user.id, count)
        if count <= 0:
            await interaction.response.send_message(
                f"Removed {user.mention} from the leaderboard (was {old_count} casts).", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                f"Updated {user.mention}'s cast count: {old_count} → {count}", ephemeral=True
            )

    @bot.tree.command(name="start_cycle", description="Archive current leaderboard and start a new cycle (admin)")
    @discord.app_commands.describe(
        weeks="Number of weeks for this cycle",
        cycle_name="Optional name for the cycle (defaults to date range)"
    )
    async def cmd_start_cycle(
        interaction: discord.Interaction,
        weeks: int,
        cycle_name: str = None
    ):
        end_date = datetime.now().strftime("%Y-%m-%d")
        # Calculate approximate start date
        from datetime import timedelta
        start_date = (datetime.now() - timedelta(weeks=weeks)).strftime("%Y-%m-%d")
        
        if not cycle_name:
            cycle_name = f"{start_date} to {end_date}"
        
        cycle_id = await db.archive_cycle(cycle_name, weeks, start_date, end_date)
        await interaction.response.send_message(
            f"Archived current leaderboard as **{cycle_name}** (Cycle #{cycle_id}, {weeks} weeks).\n"
            f"Leaderboard has been reset for the new cycle.",
            ephemeral=True
        )

    @bot.tree.command(name="view_cycles", description="View all archived leaderboard cycles")
    async def cmd_view_cycles(interaction: discord.Interaction):
        cycles = await db.get_cycles()
        if not cycles:
            await interaction.response.send_message("No archived cycles found.", ephemeral=True)
            return
        
        lines = ["# 📊 Archived Leaderboard Cycles\n"]
        for c in cycles:
            lines.append(f"**Cycle #{c['cycle_id']}**: {c['cycle_name']} ({c['weeks']} weeks)")
        lines.append("\nUse `/view_cycle <id>` to view a specific cycle's leaderboard.")
        
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @bot.tree.command(name="view_cycle", description="View a specific archived cycle's leaderboard")
    @discord.app_commands.describe(cycle_id="The cycle ID to view")
    async def cmd_view_cycle(interaction: discord.Interaction, cycle_id: int):
        cycle = await db.get_cycle_by_id(cycle_id)
        if not cycle:
            await interaction.response.send_message(f"Cycle #{cycle_id} not found.", ephemeral=True)
            return
        
        entries = await db.get_cycle_leaderboard(cycle_id)
        if not entries:
            await interaction.response.send_message(
                f"**{cycle['cycle_name']}** ({cycle['weeks']} weeks)\nNo entries in this cycle.",
                ephemeral=True
            )
            return
        
        lines = [f"# 🎙️ {cycle['cycle_name']}\n*{cycle['weeks']} weeks ({cycle['start_date']} to {cycle['end_date']})*\n"]
        for i, entry in enumerate(entries, start=1):
            medal = "🥇" if i == 1 else "🥈" if i == 2 else "🥉" if i == 3 else f"**{i}.**"
            lines.append(f"{medal} <@{entry['user_id']}> — **{entry['cast_count']}** casts")
        
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @bot.tree.command(name="profile_pic", description="Upload or reset your custom profile picture")
    @app_commands.describe(
        action="What to do with your profile picture",
        image="The image to use (for upload action only)"
    )
    @app_commands.choices(action=[
        app_commands.Choice(name="Upload new picture", value="upload"),
        app_commands.Choice(name="Reset to Discord avatar", value="reset"),
        app_commands.Choice(name="View current", value="view"),
    ])
    async def cmd_profile_pic(
        interaction: discord.Interaction,
        action: app_commands.Choice[str],
        image: discord.Attachment = None
    ):
        # Check if user is a crew member
        member = interaction.user
        crew_role_ids = set()
        if config.CASTER_ROLE_ID:
            crew_role_ids.add(config.CASTER_ROLE_ID)
        if config.CAMOP_ROLE_ID:
            crew_role_ids.add(config.CAMOP_ROLE_ID)
        if config.CASTER_TRAINING_ROLE_ID:
            crew_role_ids.add(config.CASTER_TRAINING_ROLE_ID)
        if config.CAMOP_TRAINING_ROLE_ID:
            crew_role_ids.add(config.CAMOP_TRAINING_ROLE_ID)
        if config.WEB_LEAD_ROLE_ID:
            crew_role_ids.add(config.WEB_LEAD_ROLE_ID)
        
        if not any(role.id in crew_role_ids for role in member.roles):
            await interaction.response.send_message(
                "Only crew members (casters, cam ops) can use custom profile pictures.",
                ephemeral=True
            )
            return
        
        user_id = member.id
        
        if action.value == "view":
            custom_pic = await db.get_profile_picture(user_id)
            if custom_pic:
                await interaction.response.send_message(
                    f"Your current profile picture: {config.WEB_PUBLIC_URL}/profile-pic/{user_id}",
                    ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    "You're using your Discord avatar (no custom picture set).",
                    ephemeral=True
                )
        
        elif action.value == "reset":
            old_filename = await db.delete_profile_picture(user_id)
            if old_filename:
                # Delete the file
                old_path = config.PROFILE_PICS_DIR / old_filename
                if old_path.exists():
                    old_path.unlink()
                await interaction.response.send_message(
                    "Profile picture reset to your Discord avatar.",
                    ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    "You don't have a custom profile picture set.",
                    ephemeral=True
                )
        
        elif action.value == "upload":
            if not image:
                await interaction.response.send_message(
                    "Please attach an image to upload.\nUsage: `/profile_pic action:Upload new picture image:<attach file>`",
                    ephemeral=True
                )
                return
            
            # Check content type
            if not image.content_type or not image.content_type.startswith("image/"):
                await interaction.response.send_message(
                    "Please attach an image file (PNG, JPG, GIF, or WebP).",
                    ephemeral=True
                )
                return
            
            # Check file size (5MB max)
            if image.size > 5 * 1024 * 1024:
                await interaction.response.send_message(
                    "Image is too large. Maximum size is 5MB.",
                    ephemeral=True
                )
                return
            
            await interaction.response.defer(ephemeral=True)
            
            try:
                import uuid
                
                # Get file extension
                ext_map = {
                    "image/jpeg": ".jpg",
                    "image/png": ".png",
                    "image/gif": ".gif",
                    "image/webp": ".webp",
                }
                ext = ext_map.get(image.content_type, ".png")
                
                # Create profile pics directory if needed
                config.PROFILE_PICS_DIR.mkdir(exist_ok=True)
                
                # Delete old profile picture if exists
                old_filename = await db.delete_profile_picture(user_id)
                if old_filename:
                    old_path = config.PROFILE_PICS_DIR / old_filename
                    if old_path.exists():
                        old_path.unlink()
                
                # Download and save new file
                filename = f"{user_id}_{uuid.uuid4().hex[:8]}{ext}"
                filepath = config.PROFILE_PICS_DIR / filename
                
                data = await image.read()
                filepath.write_bytes(data)
                
                # Update database
                await db.set_profile_picture(user_id, filename)
                
                await interaction.followup.send(
                    f"Profile picture updated! View it at: {config.WEB_PUBLIC_URL}/profile-pic/{user_id}",
                    ephemeral=True
                )
                
            except Exception as e:
                log.error(f"Profile picture upload error: {e}")
                await interaction.followup.send(
                    "Failed to upload profile picture. Please try again.",
                    ephemeral=True
                )

    @bot.tree.command(name="team_logo", description="Submit a team's logo for review (leads only)")
    @app_commands.describe(
        team="The team role this logo is for",
        image="The logo image to submit (PNG, JPG, GIF, or WebP)"
    )
    async def cmd_submit_logo(
        interaction: discord.Interaction,
        team: discord.Role,
        image: discord.Attachment
    ):
        # Check TEAM_LOGO_CHANNEL_ID is configured
        if not config.TEAM_LOGO_CHANNEL_ID:
            await interaction.response.send_message(
                "Team logo submissions are not configured on this server.",
                ephemeral=True
            )
            return
        
        # Check if user is a lead
        member = interaction.user
        if not config.WEB_LEAD_ROLE_ID or config.WEB_LEAD_ROLE_ID not in [r.id for r in member.roles]:
            await interaction.response.send_message(
                "This command is for leads only.",
                ephemeral=True
            )
            return
        
        # Validate team role
        if team.name.lower().startswith("team:"):
            team_name = team.name[5:].strip()
        else:
            await interaction.response.send_message(
                f"'{team.name}' doesn't look like a team role. Team roles should start with 'Team:'.",
                ephemeral=True
            )
            return
        
        if not team_name:
            await interaction.response.send_message(
                "Invalid team role.",
                ephemeral=True
            )
            return
        
        # Validate image
        if not image.content_type or not image.content_type.startswith("image/"):
            await interaction.response.send_message(
                "Please attach an image file (PNG, JPG, GIF, or WebP).",
                ephemeral=True
            )
            return
        
        # Check file size (5MB max)
        if image.size > 5 * 1024 * 1024:
            await interaction.response.send_message(
                "Image is too large. Maximum size is 5MB.",
                ephemeral=True
            )
            return
        
        await interaction.response.defer(ephemeral=True)
        
        try:
            import uuid
            
            # Download the image
            image_data = await image.read()
            
            # Get file extension from content type
            ext_map = {
                "image/jpeg": ".jpg",
                "image/png": ".png",
                "image/gif": ".gif",
                "image/webp": ".webp",
            }
            ext = ext_map.get(image.content_type, ".png")
            
            # Create logos directory if needed
            config.TEAM_LOGOS_DIR.mkdir(parents=True, exist_ok=True)
            
            # Delete old logo if exists
            old_filename = await db.delete_team_logo(team_name)
            if old_filename:
                old_path = config.TEAM_LOGOS_DIR / old_filename
                if old_path.exists():
                    old_path.unlink()
            
            # Save new logo
            safe_team_name = "".join(c if c.isalnum() else "_" for c in team_name)
            filename = f"{safe_team_name}_{uuid.uuid4().hex[:8]}{ext}"
            filepath = config.TEAM_LOGOS_DIR / filename
            filepath.write_bytes(image_data)
            
            # Save to database (approved by the lead who ran the command)
            await db.set_team_logo(team_name, filename, 0, str(member.id))
            
            # Optionally post to the logo channel for record
            if config.TEAM_LOGO_CHANNEL_ID:
                logo_channel = bot.get_channel(config.TEAM_LOGO_CHANNEL_ID)
                if logo_channel:
                    try:
                        msg = await logo_channel.send(
                            content=f"**Team:** {team_name}",
                            file=await image.to_file()
                        )
                        await msg.add_reaction("\u2705")  # ✅
                    except Exception as e:
                        log.warning(f"Failed to post logo to channel: {e}")
            
            await interaction.followup.send(
                f"✅ Logo for **{team_name}** has been added!\n"
                f"View it at: {config.WEB_PUBLIC_URL}/team-logo/{team_name}",
                ephemeral=True
            )
            
        except Exception as e:
            log.error(f"Logo submission error: {e}")
            await interaction.followup.send(
                "Failed to add logo. Please try again.",
                ephemeral=True
            )


def run() -> None:
    bot = get_bot()
    bot.run(config.DISCORD_TOKEN)
