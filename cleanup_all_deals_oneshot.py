"""
One-time cleanup script - Delete ALL deal notifications from threads
This is useful for cleaning up old messages that weren't tracked before the update

WARNING: This will delete ALL messages from the bot that look like deal notifications
Run this ONCE after deploying the new cleanup system, then use the regular cleanup_expired_deals.py
"""
import discord
import asyncio
from datetime import datetime
from pathlib import Path
from config import DISCORD_TOKEN, FORUM_CHANNEL_ID
from logger import setup_logger

log = setup_logger("full_cleanup")

IGNORED_THREAD_IDS = [1455562757557457100]

async def is_deal_notification(message):
    """Check if a message is a deal notification from the bot"""
    # Must be from the bot
    if not message.author.bot:
        return False
    
    # Must have an embed with "Deal Alert" title
    if not message.embeds:
        return False
    
    embed = message.embeds[0]
    if not embed.title or "Deal Alert" not in embed.title:
        return False
    
    # Must have @everyone mention
    if "@everyone" not in message.content:
        return False
    
    return True

async def cleanup_all_deal_messages(client):
    """Delete ALL deal notification messages from all threads"""
    try:
        forum = await client.fetch_channel(FORUM_CHANNEL_ID)
    except Exception as e:
        log.error(f"Failed to fetch forum: {e}")
        return

    # GET ALL THREADS (active + archived)
    threads = list(forum.threads)
    
    log.info("Fetching archived threads...")
    try:
        async for archived_thread in forum.archived_threads(limit=None):
            threads.append(archived_thread)
    except Exception as e:
        log.warning(f"Error fetching archived threads: {e}")
    
    log.info(f"Cleaning up ALL deal messages from {len(threads)} threads\n")
    log.warning("⚠️  This will delete ALL deal notifications!")
    log.warning("⚠️  Press Ctrl+C within 10 seconds to cancel...\n")
    
    await asyncio.sleep(10)
    
    total_deleted = 0
    threads_cleaned = 0
    
    for i, thread in enumerate(threads, 1):
        # Skip ignored threads
        if thread.id in IGNORED_THREAD_IDS:
            log.info(f"[{i}/{len(threads)}] ⏭️ Skipping: {thread.name} (ignored)")
            continue
        
        log.info(f"[{i}/{len(threads)}] Scanning: {thread.name}")
        
        try:
            deleted_in_thread = 0
            
            # Fetch all messages in the thread (except starter)
            async for message in thread.history(limit=None, oldest_first=False):
                # Skip the starter message
                if message.id == thread.id:
                    continue
                
                # Check if it's a deal notification
                if await is_deal_notification(message):
                    try:
                        await message.delete()
                        deleted_in_thread += 1
                        total_deleted += 1
                        log.info(f"  🗑️ Deleted deal notification from {message.created_at.strftime('%Y-%m-%d')}")
                        await asyncio.sleep(0.5)  # Rate limit protection
                    except discord.Forbidden:
                        log.warning(f"  ⚠️ No permission to delete message {message.id}")
                    except discord.NotFound:
                        log.debug(f"  ℹ️ Message {message.id} already deleted")
                    except Exception as e:
                        log.warning(f"  ⚠️ Failed to delete message: {e}")
            
            if deleted_in_thread > 0:
                threads_cleaned += 1
                log.info(f"  ✅ Deleted {deleted_in_thread} deal notification(s)")
            else:
                log.info(f"  ✓ No deal notifications found")
            
            await asyncio.sleep(1)
            
        except Exception as e:
            log.error(f"  ❌ Error scanning thread: {e}", exc_info=True)
    
    log.info(f"\n{'='*50}")
    log.info(f"📊 FULL CLEANUP SUMMARY")
    log.info(f"{'='*50}")
    log.info(f"🔍 Total threads scanned: {len(threads)}")
    log.info(f"🧹 Threads cleaned: {threads_cleaned}")
    log.info(f"🗑️ Total messages deleted: {total_deleted}")
    log.info(f"{'='*50}\n")
    log.info(f"✅ Full cleanup complete!")
    log.info(f"💡 From now on, use cleanup_expired_deals.py for regular maintenance")

# Standalone mode
if __name__ == "__main__":
    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)
    
    @client.event
    async def on_ready():
        log.info(f"Logged in as {client.user}")
        log.info("🧹 Starting FULL cleanup of ALL deal notifications...\n")
        await cleanup_all_deal_messages(client)
        await client.close()
    
    client.run(DISCORD_TOKEN)
