"""
Cleanup script - Remove all expired deal notifications from threads
Can be run manually or as a scheduled task
"""
import discord
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from config import DISCORD_TOKEN, FORUM_CHANNEL_ID
from logger import setup_logger

log = setup_logger("cleanup")

DATA_DIR = Path("data")
MESSAGES_FILE = DATA_DIR / "deal_messages.json"
IGNORED_THREAD_IDS = [1455562757557457100]

def load_json(filepath):
    if filepath.exists():
        try:
            with open(filepath, 'r') as f:
                return json.load(f)
        except:
            return {}
    return {}

def save_json(filepath, data):
    try:
        with open(filepath, 'w') as f:
            json.dump(data, indent=2, fp=f)
    except Exception as e:
        log.error(f"Error saving {filepath}: {e}")

def is_deal_expired(expiry_str: str) -> bool:
    """Check if a deal has expired"""
    if not expiry_str:
        return False
    try:
        expiry_dt = datetime.fromisoformat(expiry_str.replace('Z', '+00:00'))
        return datetime.now(timezone.utc) > expiry_dt
    except:
        return False

async def cleanup_thread_deals(thread, thread_messages):
    """Delete expired deal notification messages from a thread"""
    if not thread_messages:
        return 0, []
    
    deleted_count = 0
    messages_to_keep = []
    
    for msg_data in thread_messages:
        message_id = msg_data.get("message_id")
        expiry = msg_data.get("expiry")
        
        # Check if expired
        if is_deal_expired(expiry):
            try:
                message = await thread.fetch_message(message_id)
                await message.delete()
                log.info(f"    🗑️ Deleted expired deal (€{msg_data.get('price', 0):.2f}, expired)")
                deleted_count += 1
                await asyncio.sleep(0.3)
            except discord.NotFound:
                log.debug(f"    ℹ️ Message {message_id} already deleted")
                deleted_count += 1
            except discord.Forbidden:
                log.warning(f"    ⚠️ No permission to delete message {message_id}")
                messages_to_keep.append(msg_data)  # Keep if we can't delete
            except Exception as e:
                log.warning(f"    ⚠️ Failed to delete message {message_id}: {e}")
                messages_to_keep.append(msg_data)  # Keep if we can't delete
        else:
            # Keep active deals
            messages_to_keep.append(msg_data)
            log.debug(f"    ✓ Keeping active deal (€{msg_data.get('price', 0):.2f})")
    
    return deleted_count, messages_to_keep

async def cleanup_all_threads(client):
    """Clean up expired deals from all threads"""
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
    
    log.info(f"Cleaning up {len(threads)} total threads (active + archived)\n")
    
    deal_messages = load_json(MESSAGES_FILE)
    
    total_deleted = 0
    threads_cleaned = 0
    
    for i, thread in enumerate(threads, 1):
        # Skip ignored threads
        if thread.id in IGNORED_THREAD_IDS:
            log.info(f"[{i}/{len(threads)}] ⏭️ Skipping: {thread.name} (ignored)")
            continue
        
        thread_key = str(thread.id)
        
        # Skip if no tracked messages
        if thread_key not in deal_messages or not deal_messages[thread_key]:
            log.debug(f"[{i}/{len(threads)}] ⏭️ {thread.name} - No tracked messages")
            continue
        
        log.info(f"[{i}/{len(threads)}] Cleaning: {thread.name}")
        log.info(f"  📋 {len(deal_messages[thread_key])} tracked message(s)")
        
        try:
            deleted, remaining = await cleanup_thread_deals(thread, deal_messages[thread_key])
            
            if deleted > 0:
                total_deleted += deleted
                threads_cleaned += 1
                log.info(f"  ✅ Deleted {deleted} expired deal(s), {len(remaining)} remaining")
            else:
                log.info(f"  ✓ No expired deals to clean")
            
            # Update tracking
            if remaining:
                deal_messages[thread_key] = remaining
            else:
                # Remove thread key if no messages left
                del deal_messages[thread_key]
            
            await asyncio.sleep(0.5)
            
        except Exception as e:
            log.error(f"  ❌ Error cleaning thread: {e}", exc_info=True)
    
    # Save updated tracking
    save_json(MESSAGES_FILE, deal_messages)
    
    log.info(f"\n{'='*50}")
    log.info(f"📊 CLEANUP SUMMARY")
    log.info(f"{'='*50}")
    log.info(f"🔍 Total threads checked: {len(threads)}")
    log.info(f"🧹 Threads cleaned: {threads_cleaned}")
    log.info(f"🗑️ Messages deleted: {total_deleted}")
    log.info(f"{'='*50}\n")

# Standalone mode
if __name__ == "__main__":
    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)
    
    @client.event
    async def on_ready():
        log.info(f"Logged in as {client.user}")
        log.info("🧹 Starting cleanup of expired deal notifications...\n")
        await cleanup_all_threads(client)
        log.info("✅ Cleanup complete!")
        await client.close()
    
    client.run(DISCORD_TOKEN)
