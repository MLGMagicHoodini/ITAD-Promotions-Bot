"""
Main bot file - Runs continuously with scheduled background tasks
Optimized to avoid unnecessary work and API calls
"""
import discord
import asyncio
from datetime import datetime
from pathlib import Path
from discord.ext import tasks
from config import DISCORD_TOKEN, FORUM_CHANNEL_ID, NOTIFICATION_CHANNEL_ID
from logger import setup_logger

# Import task modules
from itad_discord import update_tags_with_client
from subscriptions_manager import check_subscriptions_with_client
from notifications import check_deals_with_client
from cleanup_expired_deals import cleanup_all_threads
from platform_tagger import update_platform_tags

log = setup_logger("bot_main")

# File to track if one-time cleanup was done
ONESHOT_MARKER = Path("data/oneshot_cleanup_done.txt")

async def sync_all_subscribers(client):
    """Sync reactions to thread followers - imported inline to avoid circular imports"""
    from sync_subscribers import sync_all_subscribers as sync_func
    await sync_func(client)

async def run_oneshot_cleanup(client):
    """Run the one-time cleanup of all old deals"""
    from cleanup_all_deals_oneshot import cleanup_all_deal_messages
    log.info("🧹 Running ONE-TIME cleanup of all old deal notifications...")
    log.info("⚠️  This will delete ALL existing deal notifications for a fresh start")
    await cleanup_all_deal_messages(client)
    # Mark as done
    ONESHOT_MARKER.parent.mkdir(exist_ok=True)
    ONESHOT_MARKER.write_text(datetime.now().isoformat())
    log.info("✅ One-time cleanup completed and marked as done")

class ITADBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.reactions = True
        super().__init__(intents=intents)
        
        # Track task runs for smart scheduling
        self.last_full_tag_update = None
        self.notification_runs = 0
        self.subscription_runs = 0
        self.cleanup_runs = 0
        self.sync_runs = 0
        self.platform_tag_runs = 0
        self.oneshot_cleanup_done = ONESHOT_MARKER.exists()
    
    async def setup_hook(self):
        """Called when bot is setting up"""
        # Start background tasks
        self.smart_checker_task.start()
        self.full_tag_update_task.start()
        self.cleanup_task.start()
        self.subscriber_sync_task.start()
        self.platform_tag_task.start()
    
    async def on_ready(self):
        log.info(f"✅ Bot logged in as {self.user}")
        log.info(f"📅 Started at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        log.info(f"🧠 Smart Mode Enabled:")
        log.info(f"   🏷️  Full tag updates: Every 6 hours (deep scan)")
        log.info(f"   🖥️  Platform tag updates: Every 3 hours")
        log.info(f"   👥 Subscription checks: Every 15 minutes (subscribers only)")
        log.info(f"   📢 Deal notifications: Every 15 minutes (good deals only)")
        log.info(f"   🗑️  Expired deal cleanup: Every 2 hours")
        log.info(f"   🔄 Subscriber sync: Every 12 hours")
        log.info(f"   ⚡ Optimized to reduce unnecessary API calls")
        
        # Check if we need to run one-time cleanup
        if not self.oneshot_cleanup_done:
            log.warning("⚠️  One-time cleanup not done yet - will run in 1 minute...")
    
    @tasks.loop(minutes=15)
    async def smart_checker_task(self):
        """
        Smart task that runs every 15 minutes
        Handles both subscriptions and notifications in one pass
        """
        try:
            self.notification_runs += 1
            self.subscription_runs += 1
            
            log.info(f"🧠 Running smart check (Run #{self.notification_runs})...")
            
            # Run one-time cleanup on first run if needed
            if not self.oneshot_cleanup_done and self.notification_runs == 1:
                await run_oneshot_cleanup(self)
                self.oneshot_cleanup_done = True
            
            # Run subscription checks (only threads with subscribers)
            # This also cleans up expired deals when posting new ones
            log.info("👥 Checking subscriptions...")
            await check_subscriptions_with_client(self)
            
            # Run notifications (only threads with good deals)
            log.info("📢 Checking for deals to notify...")
            await check_deals_with_client(self)
            
            log.info(f"✅ Smart check completed")
            
        except Exception as e:
            log.error(f"❌ Error in smart checker: {e}", exc_info=True)
    
    @tasks.loop(hours=6)
    async def full_tag_update_task(self):
        """
        Full tag update every 6 hours
        This is a deep scan to ensure all tags are accurate
        """
        try:
            log.info("🏷️  Running FULL tag update (deep scan)...")
            self.last_full_tag_update = datetime.now()
            
            channel = await self.fetch_channel(FORUM_CHANNEL_ID)
            await update_tags_with_client(self, channel)
            
            log.info("✅ Full tag update completed")
            log.info(f"⏰ Next full update in 6 hours")
            
        except Exception as e:
            log.error(f"❌ Error in tag update: {e}", exc_info=True)
    
    @tasks.loop(hours=3)
    async def platform_tag_task(self):
        """
        Update platform tags (Windows/Linux) every 3 hours
        Reads starter messages for platform compatibility info
        """
        try:
            self.platform_tag_runs += 1
            log.info(f"🖥️  Running platform tag update (Run #{self.platform_tag_runs})...")
            
            channel = await self.fetch_channel(FORUM_CHANNEL_ID)
            await update_platform_tags(self, channel)
            
            log.info("✅ Platform tag update completed")
            log.info(f"⏰ Next platform tag update in 3 hours")
            
        except Exception as e:
            log.error(f"❌ Error in platform tag update: {e}", exc_info=True)
    
    @tasks.loop(hours=2)
    async def cleanup_task(self):
        """
        Cleanup expired deal notifications every 2 hours
        This ensures threads stay clean without manual intervention
        """
        try:
            self.cleanup_runs += 1
            log.info(f"🗑️  Running cleanup task (Run #{self.cleanup_runs})...")
            
            await cleanup_all_threads(self)
            
            log.info("✅ Cleanup task completed")
            log.info(f"⏰ Next cleanup in 2 hours")
            
        except Exception as e:
            log.error(f"❌ Error in cleanup task: {e}", exc_info=True)
    
    @tasks.loop(hours=12)
    async def subscriber_sync_task(self):
        """
        Sync subscriber reactions to thread followers every 12 hours
        Ensures users who react with 🦉 are following the thread
        """
        try:
            self.sync_runs += 1
            log.info(f"🔄 Running subscriber sync (Run #{self.sync_runs})...")
            
            await sync_all_subscribers(self)
            
            log.info("✅ Subscriber sync completed")
            log.info(f"⏰ Next sync in 12 hours")
            
        except Exception as e:
            log.error(f"❌ Error in subscriber sync: {e}", exc_info=True)
    
    @smart_checker_task.before_loop
    async def before_smart_checker(self):
        await self.wait_until_ready()
        log.info("⏰ Smart checker ready - starting in 1 minute...")
        await asyncio.sleep(1 * 60)  # Start quickly for oneshot cleanup
    
    @full_tag_update_task.before_loop
    async def before_full_tag_update(self):
        await self.wait_until_ready()
        log.info("⏰ Full tag updater ready - first run in 5 minutes...")
        await asyncio.sleep(5 * 60)
    
    @platform_tag_task.before_loop
    async def before_platform_tag(self):
        await self.wait_until_ready()
        log.info("⏰ Platform tag updater ready - first run in 10 minutes...")
        await asyncio.sleep(10 * 60)
    
    @cleanup_task.before_loop
    async def before_cleanup(self):
        await self.wait_until_ready()
        log.info("⏰ Cleanup task ready - first run in 2 hours...")
        # Start after 2 hours to let oneshot cleanup run first
        await asyncio.sleep(2 * 60 * 60)
    
    @subscriber_sync_task.before_loop
    async def before_subscriber_sync(self):
        await self.wait_until_ready()
        log.info("⏰ Subscriber sync ready - first run in 15 minutes...")
        await asyncio.sleep(15 * 60)

if __name__ == "__main__":
    log.info("🚀 Starting ITAD Discord Bot (Smart Mode)...")
    bot = ITADBot()
    bot.run(DISCORD_TOKEN)
