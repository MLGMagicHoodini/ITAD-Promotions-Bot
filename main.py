"""
Main bot file - Runs continuously with scheduled background tasks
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

log = setup_logger("bot_main")

class ITADBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(intents=intents)
    
    async def setup_hook(self):
        """Called when bot is setting up"""
        # Start background tasks
        self.update_tags_task.start()
        self.check_subscriptions_task.start()
        self.send_notifications_task.start()
    
    async def on_ready(self):
        log.info(f"✅ Bot logged in as {self.user}")
        log.info(f"📅 Started at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        log.info(f"🏷️  Tag updates: Every 1 hour")
        log.info(f"👥 Subscription checks: Every 15 minutes")
        log.info(f"📢 Notifications: Every 15 minutes")
    
    @tasks.loop(hours=1)
    async def update_tags_task(self):
        """Update game tags every 1 hour"""
        try:
            log.info("🏷️  Running tag update task...")
            channel = await self.fetch_channel(FORUM_CHANNEL_ID)
            await update_tags_with_client(self, channel)
            log.info("✅ Tag update completed")
        except Exception as e:
            log.error(f"❌ Error in tag update: {e}", exc_info=True)
    
    @tasks.loop(minutes=15)
    async def check_subscriptions_task(self):
        """Check subscriptions every 15 minutes"""
        try:
            log.info("👥 Running subscription check task...")
            await check_subscriptions_with_client(self)
            log.info("✅ Subscription check completed")
        except Exception as e:
            log.error(f"❌ Error in subscription check: {e}", exc_info=True)
    
    @tasks.loop(minutes=15)
    async def send_notifications_task(self):
        """Send deal notifications every 15 minutes"""
        try:
            log.info("📢 Running notification task...")
            await check_deals_with_client(self)
            log.info("✅ Notification task completed")
        except Exception as e:
            log.error(f"❌ Error in notifications: {e}", exc_info=True)
    
    @update_tags_task.before_loop
    async def before_update_tags(self):
        await self.wait_until_ready()
        log.info("⏰ Tag update task ready")
    
    @check_subscriptions_task.before_loop
    async def before_check_subscriptions(self):
        await self.wait_until_ready()
        # Offset by 2 minutes
        await asyncio.sleep(2 * 60)
        log.info("⏰ Subscription check task ready")
    
    @send_notifications_task.before_loop
    async def before_send_notifications(self):
        await self.wait_until_ready()
        # Offset by 5 minutes
        await asyncio.sleep(5 * 60)
        log.info("⏰ Notification task ready")

if __name__ == "__main__":
    log.info("🚀 Starting ITAD Discord Bot...")
    bot = ITADBot()
    bot.run(DISCORD_TOKEN)
