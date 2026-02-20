"""
Cleanup script - Remove all expired deal notifications from threads.
Can be run manually or called as a scheduled task from main.py.
"""
import discord
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from config import DISCORD_TOKEN, FORUM_CHANNEL_ID
from logger import setup_logger
from deal_tracker import load_json, save_json, is_expired, MESSAGES_FILE

log = setup_logger("cleanup")

IGNORED_THREAD_IDS = [1455562757557457100]


async def _ensure_unarchived(thread) -> bool:
    """
    Unarchive thread if needed.
    Returns True if it was already unarchived (caller should NOT re-archive).
    Returns False if we unarchived it (caller SHOULD re-archive when done).
    """
    if thread.archived:
        try:
            await thread.edit(archived=False)
            await asyncio.sleep(0.5)
            return False  # We unarchived it → re-archive when done
        except Exception as e:
            log.warning(f"  ⚠️ Could not unarchive thread: {e}")
    return True  # Was already unarchived → leave it alone


async def cleanup_thread_deals(thread, thread_messages: list) -> tuple[int, list]:
    """Delete expired deal notification messages from a thread."""
    if not thread_messages:
        return 0, []

    # Check upfront if there's anything to do
    expired = [m for m in thread_messages if is_expired(m.get("expiry"))]
    if not expired:
        return 0, thread_messages

    # Unarchive before touching messages
    was_already_unarchived = await _ensure_unarchived(thread)

    deleted_count    = 0
    messages_to_keep = []

    for msg_data in thread_messages:
        message_id = msg_data.get("message_id")
        expiry     = msg_data.get("expiry")

        if is_expired(expiry):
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
                messages_to_keep.append(msg_data)
            except Exception as e:
                log.warning(f"    ⚠️ Failed to delete message {message_id}: {e}")
                messages_to_keep.append(msg_data)
        else:
            messages_to_keep.append(msg_data)
            log.debug(f"    ✓ Keeping active deal (€{msg_data.get('price', 0):.2f})")

    # Re-archive if it was archived before we touched it
    if not was_already_unarchived:
        try:
            await thread.edit(archived=True)
            log.debug(f"  📁 Re-archived thread after cleanup")
        except Exception as e:
            log.warning(f"  ⚠️ Could not re-archive thread: {e}")

    return deleted_count, messages_to_keep


async def cleanup_all_threads(client):
    """Clean up expired deal notifications from all threads."""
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

    deal_messages  = load_json(MESSAGES_FILE)
    total_deleted  = 0
    threads_cleaned = 0

    for i, thread in enumerate(threads, 1):
        if thread.id in IGNORED_THREAD_IDS:
            log.info(f"[{i}/{len(threads)}] ⏭️ Skipping: {thread.name} (ignored)")
            continue

        thread_key = str(thread.id)

        if thread_key not in deal_messages or not deal_messages[thread_key]:
            log.debug(f"[{i}/{len(threads)}] ⏭️ {thread.name} - No tracked messages")
            continue

        log.info(f"[{i}/{len(threads)}] Cleaning: {thread.name}")
        log.info(f"  📋 {len(deal_messages[thread_key])} tracked message(s)")

        try:
            deleted, remaining = await cleanup_thread_deals(thread, deal_messages[thread_key])

            if deleted > 0:
                total_deleted   += deleted
                threads_cleaned += 1
                log.info(f"  ✅ Deleted {deleted} expired deal(s), {len(remaining)} remaining")
            else:
                log.info(f"  ✓ No expired deals to clean")

            if remaining:
                deal_messages[thread_key] = remaining
            else:
                del deal_messages[thread_key]

            await asyncio.sleep(0.5)

        except Exception as e:
            log.error(f"  ❌ Error cleaning thread: {e}", exc_info=True)

    save_json(MESSAGES_FILE, deal_messages)

    log.info(f"\n{'='*50}")
    log.info(f"📊 CLEANUP SUMMARY")
    log.info(f"{'='*50}")
    log.info(f"🔍 Threads checked:  {len(threads)}")
    log.info(f"🧹 Threads cleaned:  {threads_cleaned}")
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