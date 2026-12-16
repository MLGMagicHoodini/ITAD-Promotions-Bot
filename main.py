"""
main.py - Bot entry point and task orchestrator.

Schedules:
  Every 15 minutes → deal_tracker checks ITAD for new deals
                   → subscriber_notifier posts to threads
                   → deal_notifier posts to notification channel

  Every 2 hours    → old_deal_remover cleans expired deal messages
                   → auto_archive syncs thread open/closed state
                     (always runs after old_deal_remover)

  Every 8 hours    → auto_tag updates all thread tags
                     (price, promo, platform — one pass)

  Every 24 hours   → embed_refresher updates volatile embed fields
                     (players, reviews, image…) + syncs the incomplete tag

On startup:
  → subscription_manager syncs reactions → thread membership

Real-time:
  → on_raw_reaction_add/remove → subscription_manager
"""

import asyncio
import discord
from datetime import datetime
from pathlib import Path
from discord import app_commands
from discord.ext import tasks
from config import (
    DISCORD_TOKEN,
    FORUM_CHANNEL_ID,
    DEAL_CHECK_INTERVAL_HOURS,
    CLEANUP_INTERVAL_HOURS,
    TAG_UPDATE_INTERVAL_HOURS,
    EMBED_REFRESH_INTERVAL_HOURS,
    GUILD_ID,
)
from logger import setup_logger

from deal_tracker import check_for_new_deals, record_deals_seen
from deal_notifier import notify_channel
from subscriber_notifier import notify_subscribers
from old_deal_remover import cleanup_all_threads
from auto_archive import sync_thread_archive_state
from auto_tag import update_all_tags, update_tags_for_deals
from embed_refresher import refresh_all_embeds
from search_commands import setup_search_commands, start_search_index
from legacy_tag import start_legacy_tag_scanner   # LEGACY-TAG (remove when all posts are ported)
from subscription_manager import sync_on_startup, on_reaction_add, on_reaction_remove
from game_post import setup_game_post_command
from media_post import setup_media_post_command
from mod_post import setup_mod_post_command
from ratings import RatingView, setup_rating_commands

log = setup_logger("main")


# ---------------------------------------------------------------------------
# Data persistence check
# ---------------------------------------------------------------------------

def check_data_persistence():
    """Warn if the data directory is empty — likely means Fly.io volume isn't mounted."""
    data_dir      = Path("data")
    history_files = list(data_dir.glob("*.json"))
    if not history_files:
        log.warning("=" * 60)
        log.warning("DATA DIRECTORY IS EMPTY — deal history will NOT persist!")
        log.warning("If running on Fly.io, ensure the volume is provisioned:")
        log.warning("  fly volumes create bot_data --region lhr --size 1")
        log.warning("Without this, the bot will re-send the same deals on every restart.")
        log.warning("=" * 60)
    else:
        log.info(f"✅ Data persistence OK — {len(history_files)} history file(s) found in data/")


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------

class ITADBot(discord.Client):

    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members          = True
        intents.reactions        = True
        super().__init__(intents=intents)
        self.tree            = app_commands.CommandTree(self)
        self._startup_synced = False
        # Serialises the jobs that edit threads (tags / archive state / embeds)
        self._maintenance_lock = asyncio.Lock()

    async def setup_hook(self):
        guild_obj = discord.Object(id=GUILD_ID) if GUILD_ID else None

        # Register slash commands scoped to the guild (instant) or globally (up to 1 hr)
        setup_game_post_command(self.tree, guild=guild_obj)
        setup_media_post_command(self.tree, guild=guild_obj)
        setup_mod_post_command(self.tree, guild=guild_obj)
        setup_search_commands(self.tree, guild=guild_obj)
        setup_rating_commands(self.tree, guild=guild_obj)

        # Persistent member-rating dropdown - one registration serves every post
        self.add_view(RatingView())

        if guild_obj:
            # Sync to this guild only — shows up immediately
            await self.tree.sync(guild=guild_obj)
            # Clear any leftover globally-synced copies (fixes duplicate commands)
            await self.tree.sync()
            log.info(f"✅ Slash commands synced to guild {GUILD_ID} (globals cleared)")
        else:
            await self.tree.sync()
            log.info("✅ Slash commands synced globally (may take up to 1 hour)")

        self.deal_check_task.start()
        self.cleanup_task.start()
        self.tag_update_task.start()
        self.embed_refresh_task.start()
        start_search_index(self)
        start_legacy_tag_scanner(self, self._maintenance_lock)   # LEGACY-TAG (remove when all posts are ported)

    # ── Startup ───────────────────────────────────────────────────────────

    async def on_ready(self):
        log.info(f"✅ Logged in as {self.user}")
        log.info(f"📅 Started at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        log.info(f"📋 Schedules:")
        log.info(f"   📢 Deal checks:    Every {DEAL_CHECK_INTERVAL_HOURS:g} hour(s)")
        log.info(f"   🗑️  Cleanup:        Every {CLEANUP_INTERVAL_HOURS:g} hour(s)")
        log.info(f"   🏷️  Tag updates:    Every {TAG_UPDATE_INTERVAL_HOURS:g} hour(s)")
        log.info(f"   🔄 Embed refresh:  Every {EMBED_REFRESH_INTERVAL_HOURS:g} hour(s)")
        log.info(f"   🦉 Subscriptions:  Real-time reactions + startup sync")

        if self._startup_synced:
            return

        self._startup_synced = True
        log.info("🔄 Running startup subscription sync...")
        await sync_on_startup(self)

        log.info("Running startup cleanup + archive sync...")
        await cleanup_all_threads(self)
        await sync_thread_archive_state(self)

    # ── Real-time reaction events ─────────────────────────────────────────

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        await on_reaction_add(payload, self)

    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        await on_reaction_remove(payload, self)

    # ── Scheduled tasks ───────────────────────────────────────────────────

    @tasks.loop(hours=DEAL_CHECK_INTERVAL_HOURS)
    async def deal_check_task(self):
        """
        Check ITAD for new deals and notify both the channel and thread subscribers.
        deal_tracker fetches once — both notifiers consume the same result.
        """
        try:
            log.info("📢 Running deal check...")
            forum     = await self.fetch_channel(FORUM_CHANNEL_ID)
            new_deals = await check_for_new_deals(forum)

            if new_deals:
                log.info(f"  🔔 {len(new_deals)} new deal(s) — notifying...")
                await update_tags_for_deals(forum, new_deals)
                await notify_subscribers(new_deals)
                await notify_channel(self, new_deals)
                record_deals_seen(new_deals)
            else:
                log.info("  ℹ️ No new deals found")

            log.info("✅ Deal check complete")
        except Exception as e:
            log.error(f"❌ Error in deal check: {e}", exc_info=True)

    @tasks.loop(hours=CLEANUP_INTERVAL_HOURS)
    async def cleanup_task(self):
        """
        Clean up expired deal messages, then sync thread archive state.
        Order matters — old_deal_remover must run before auto_archive so that
        deal_messages.json is up to date when archive state is evaluated.
        """
        try:
            async with self._maintenance_lock:
                log.info("🗑️  Running cleanup...")
                await cleanup_all_threads(self)

                log.info("🗂️  Syncing archive state...")
                await sync_thread_archive_state(self)

            log.info("✅ Cleanup + archive sync complete")
        except Exception as e:
            log.error(f"❌ Error in cleanup task: {e}", exc_info=True)

    @tasks.loop(hours=TAG_UPDATE_INTERVAL_HOURS)
    async def tag_update_task(self):
        """Update price, promo, and platform tags for all threads in one pass."""
        try:
            async with self._maintenance_lock:
                log.info("🏷️  Running tag update...")
                channel = await self.fetch_channel(FORUM_CHANNEL_ID)
                await update_all_tags(self, channel)
            log.info("✅ Tag update complete")
        except Exception as e:
            log.error(f"❌ Error in tag update: {e}", exc_info=True)

    @tasks.loop(hours=EMBED_REFRESH_INTERVAL_HOURS)
    async def embed_refresh_task(self):
        """Refresh volatile embed fields (players, reviews, image…) and sync the incomplete tag."""
        try:
            async with self._maintenance_lock:
                log.info("🔄 Running embed refresh...")
                await refresh_all_embeds(self)
            log.info("✅ Embed refresh complete")
        except Exception as e:
            log.error(f"❌ Error in embed refresh: {e}", exc_info=True)

    # ── Before loop delays ────────────────────────────────────────────────
    # Stagger initial runs so the bot isn't hammering APIs immediately on startup

    @deal_check_task.before_loop
    async def before_deal_check(self):
        await self.wait_until_ready()
        log.info("⏰ Deal check task ready — first run in 2 minutes")
        await asyncio.sleep(2 * 60)

    @cleanup_task.before_loop
    async def before_cleanup(self):
        await self.wait_until_ready()
        log.info("⏰ Cleanup task ready — first run in 2 hours")
        await asyncio.sleep(2 * 60 * 60)

    @tag_update_task.before_loop
    async def before_tag_update(self):
        await self.wait_until_ready()
        log.info("⏰ Tag update task ready — first run in 10 minutes")
        await asyncio.sleep(10 * 60)

    @embed_refresh_task.before_loop
    async def before_embed_refresh(self):
        await self.wait_until_ready()
        log.info("⏰ Embed refresh task ready — first run in 30 minutes")
        await asyncio.sleep(30 * 60)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    log.info("🚀 Starting ITAD Discord Bot...")
    check_data_persistence()
    ITADBot().run(DISCORD_TOKEN)
