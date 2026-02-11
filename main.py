"""
Main bot file - Runs continuously with scheduled background tasks
Optimized to avoid unnecessary work and API calls
"""
import discord
import asyncio
from datetime import datetime
from discord.ext import tasks
from config import DISCORD_TOKEN, FORUM_CHANNEL_ID, NOTIFICATION_CHANNEL_ID
from logger import setup_logger

# Import task modules
from itad_discord import update_tags_with_client
from subscriptions_manager import check_subscriptions_with_client
from notifications import check_deals_with_client
from cleanup_expired_deals import cleanup_all_threads

log = setup_logger("bot_main")

class ITADBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(intents=intents)
        
        # Track task runs for smart scheduling
        self.last_full_tag_update = None
        self.notification_runs = 0
        self.subscription_runs = 0
        self.cleanup_runs = 0
    
    async def setup_hook(self):
        """Called when bot is setting up"""
        # Start background tasks
        self.smart_checker_task.start()
        self.full_tag_update_task.start()
        self.cleanup_task.start()
    
    async def on_ready(self):
        log.info(f"✅ Bot logged in as {self.user}")
        log.info(f"📅 Started at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        log.info(f"🧠 Smart Mode Enabled:")
        log.info(f"   🏷️  Full tag updates: Every 6 hours (deep scan)")
        log.info(f"   👥 Subscription checks: Every 15 minutes (subscribers only)")
        log.info(f"   📢 Deal notifications: Every 15 minutes (good deals only)")
        log.info(f"   🗑️  Expired deal cleanup: Every 2 hours")
        log.info(f"   ⚡ Optimized to reduce unnecessary API calls")
    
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
    
    @smart_checker_task.before_loop
    async def before_smart_checker(self):
        await self.wait_until_ready()
        log.info("⏰ Smart checker ready - starting in 2 minutes...")
        await asyncio.sleep(2 * 60)
    
    @full_tag_update_task.before_loop
    async def before_full_tag_update(self):
        await self.wait_until_ready()
        log.info("⏰ Full tag updater ready - first run in 5 minutes...")
        # Start after 5 minutes to let smart checker run first
        await asyncio.sleep(5 * 60)
    
    @cleanup_task.before_loop
    async def before_cleanup(self):
        await self.wait_until_ready()
        log.info("⏰ Cleanup task ready - first run in 30 minutes...")
        # Start after 30 minutes to let other tasks stabilize
        await asyncio.sleep(30 * 60)

if __name__ == "__main__":
    log.info("🚀 Starting ITAD Discord Bot (Smart Mode)...")
    bot = ITADBot()
    bot.run(DISCORD_TOKEN)
