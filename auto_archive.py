"""
auto_archive.py - Keeps thread open/closed state in sync with active deals.

Rules:
  - Thread has NO entry in deal_messages.json  → archive it (no active deal)
  - Thread HAS an entry in deal_messages.json  → unarchive it (deal is active)

This file does NOT check ITAD directly — it trusts deal_messages.json as the
source of truth. old_deal_remover.py is responsible for keeping that file clean.

Called from main.py on a schedule (every 2 hours, after old_deal_remover runs).
"""

import asyncio
import discord
from pathlib import Path
from config import FORUM_CHANNEL_ID, DISCORD_TOKEN
from deal_tracker import load_json
from logger import setup_logger

log = setup_logger("auto_archive")

DATA_DIR      = Path("data")
MESSAGES_FILE = DATA_DIR / "deal_messages.json"


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

async def sync_thread_archive_state(client):
    """
    Sync open/closed state for all threads based on deal_messages.json.

    - Threads with an active tracked deal  → ensure unarchived (open)
    - Threads with no tracked deal         → ensure archived (closed)
    """
    try:
        forum = await client.fetch_channel(FORUM_CHANNEL_ID)
    except Exception as e:
        log.error(f"Failed to fetch forum channel: {e}")
        return

    deal_messages = load_json(MESSAGES_FILE)
    active_thread_ids = set(deal_messages.keys())  # thread IDs with active deals

    # Gather all threads
    threads = list(forum.threads)
    log.info("Fetching archived threads...")
    try:
        async for archived_thread in forum.archived_threads(limit=None):
            threads.append(archived_thread)
    except Exception as e:
        log.warning(f"Error fetching archived threads: {e}")

    log.info(f"Syncing archive state for {len(threads)} thread(s)...\n")

    archived   = 0
    unarchived = 0
    skipped    = 0
    errors     = 0

    for i, thread in enumerate(threads, 1):
        thread_key = str(thread.id)
        has_deal   = thread_key in active_thread_ids

        try:
            if has_deal and thread.archived:
                # Thread has an active deal but is archived — open it
                log.info(f"[{i}/{len(threads)}] 📂 Unarchiving (active deal): {thread.name}")
                await thread.edit(archived=False)
                unarchived += 1
                await asyncio.sleep(0.3)

            elif not has_deal and not thread.archived:
                # Thread has no active deal but is open — close it
                log.info(f"[{i}/{len(threads)}] 📁 Archiving (no active deal): {thread.name}")
                await thread.edit(archived=True)
                archived += 1
                await asyncio.sleep(0.3)

            else:
                # Already in the correct state
                state = "open" if not thread.archived else "archived"
                log.debug(f"[{i}/{len(threads)}] ✓ Already correct ({state}): {thread.name}")
                skipped += 1

        except discord.Forbidden:
            log.warning(f"[{i}/{len(threads)}] ⚠️ No permission to edit: {thread.name}")
            errors += 1
        except Exception as e:
            log.error(f"[{i}/{len(threads)}] ❌ Error syncing {thread.name}: {e}", exc_info=True)
            errors += 1

    log.info(f"\n{'='*50}")
    log.info(f"📊 ARCHIVE SYNC SUMMARY")
    log.info(f"{'='*50}")
    log.info(f"📂 Unarchived:  {unarchived}")
    log.info(f"📁 Archived:    {archived}")
    log.info(f"✓  No change:   {skipped}")
    log.info(f"❌ Errors:      {errors}")
    log.info(f"🔍 Total:       {len(threads)}")
    log.info(f"{'='*50}")


# ---------------------------------------------------------------------------
# Standalone mode
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)

    @client.event
    async def on_ready():
        log.info(f"Logged in as {client.user}")
        log.info("🗂️ Syncing thread archive states...\n")
        await sync_thread_archive_state(client)
        log.info("✅ Archive sync complete!")
        await client.close()

    client.run(DISCORD_TOKEN)
