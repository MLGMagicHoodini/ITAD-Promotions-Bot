"""
Unified ITAD Discord Bot - Runs all tasks on schedule
"""
import discord
import asyncio
from datetime import datetime
from config import DISCORD_TOKEN
from logger import setup_logger

log = setup_logger("bot_main")

# Import the task functions
import itad_discord
import subscriptions_manager
import notifications

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
client = discord.Client(intents=intents)

@client.event
async def on_ready():
    log.info(f"✅ Bot logged in as {client.user}")
    log.info(f"📅 Started at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    
    # Start all scheduled tasks
    client.loop.create_task(scheduled_tag_updates())
    client.loop.create_task(scheduled_subscription_checks())
    client.loop.create_task(scheduled_notifications())
    
    log.info("✅ All scheduled tasks started!")

async def scheduled_tag_updates():
    """Update game tags every 6 hours"""
    await client.wait_until_ready()
    
    while not client.is_closed():
        try:
            log.info("🏷️  Running tag update task...")
            
            # Run the tag update logic
            channel = await client.fetch_channel(itad_discord.FORUM_CHANNEL_ID)
            # Call the update logic directly
            await itad_discord.update_tags_with_client(client, channel)
            
            log.info("✅ Tag update completed")
        except Exception as e:
            log.error(f"❌ Error in tag update: {e}", exc_info=True)
        
        # Wait 6 hours
        await asyncio.sleep(6 * 60 * 60)

async def scheduled_subscription_checks():
    """Check subscriptions every 1 hour"""
    await client.wait_until_ready()
    
    # Wait 5 minutes before first run (offset from tag updates)
    await asyncio.sleep(5 * 60)
    
    while not client.is_closed():
        try:
            log.info("👥 Running subscription check task...")
            
            # Run the subscription check logic
            await subscriptions_manager.check_subscriptions_with_client(client)
            
            log.info("✅ Subscription check completed")
        except Exception as e:
            log.error(f"❌ Error in subscription check: {e}", exc_info=True)
        
        # Wait 1 hour
        await asyncio.sleep(1 * 60 * 60)

async def scheduled_notifications():
    """Send deal notifications every 2 hours"""
    await client.wait_until_ready()
    
    # Wait 10 minutes before first run (offset from other tasks)
    await asyncio.sleep(10 * 60)
    
    while not client.is_closed():
        try:
            log.info("📢 Running notification task...")
            
            # Run the notification logic
            await notifications.check_deals_with_client(client)
            
            log.info("✅ Notification task completed")
        except Exception as e:
            log.error(f"❌ Error in notifications: {e}", exc_info=True)
        
        # Wait 2 hours
        await asyncio.sleep(2 * 60 * 60)

if __name__ == "__main__":
    log.info("🚀 Starting ITAD Discord Bot...")
    client.run(DISCORD_TOKEN)
