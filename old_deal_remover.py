"""
old_deal_remover.py - Removes expired or outdated deal messages from game threads.

Responsibilities:
  - Delete deal messages that have expired (expiry timestamp passed)
  - Delete deal messages that have been superseded by a better deal
    (better = lower price OR higher discount %)
  - Enforce one active deal message per thread at all times
  - Does NOT post new deals — that is subscriber_notifier.py's job

Called from:
  - main.py on a schedule (every 2 hours)
  - subscriber_notifier.py directly before posting a new deal

Storage:
  data/deal_messages.json — flat dict, one entry per thread:
  {
    "<thread_id>": {
      "message_id": 123456789,
      "game_title": "Game Name",
      "shop":       "Steam",
      "price":      2.99,
      "discount":   75,
      "expiry":     "2026-03-01T00:00:00+00:00",  # null if no expiry
      "posted_at":  "2026-02-28T12:00:00+00:00"
    }
  }
"""

import asyncio
import discord
from datetime import datetime, timezone
from pathlib import Path
from config import FORUM_CHANNEL_ID, DISCORD_TOKEN
from itad_api import fetch_prices_batch
from deal_tracker import (
    load_json,
    save_json,
    is_expired,
    is_materially_better,
    get_best_current_deal,
    deal_qualifies_for_notification,
)
from logger import setup_logger

log = setup_logger("old_deal_remover")

DATA_DIR      = Path("data")
MESSAGES_FILE = DATA_DIR / "deal_messages.json"
BATCH_SIZE = 20


# ---------------------------------------------------------------------------
# "Better deal" logic
# ---------------------------------------------------------------------------

def is_better_deal(current: dict, new_price: float, new_discount: int) -> bool:
    """
    Return True if the incoming deal is better than the currently tracked one.

    Better means EITHER:
      - Lower price  (e.g. €5.99 → €2.99)
      - Higher discount % (e.g. 19% → 22%)

    Both conditions are checked independently — only one needs to be true.
    """
    return is_materially_better(current, new_price, new_discount)


# ---------------------------------------------------------------------------
# Thread helpers
# ---------------------------------------------------------------------------

async def _ensure_unarchived(thread) -> bool:
    """
    Unarchive a thread if needed.

    Returns:
        True  → was already unarchived (do NOT re-archive after)
        False → we unarchived it (re-archive when done)
    """
    if thread.archived:
        try:
            await thread.edit(archived=False)
            await asyncio.sleep(0.5)
            return False
        except Exception as e:
            log.warning(f"  ⚠️ Could not unarchive thread: {e}")
    return True


async def _delete_message(thread, message_id: int) -> bool:
    """
    Attempt to delete a single message from a thread.

    Returns:
        True  → deleted successfully or already gone (remove from tracking)
        False → failed due to permissions or unexpected error (keep tracking)
    """
    try:
        message = await thread.fetch_message(message_id)
        await message.delete()
        await asyncio.sleep(0.3)
        log.info(f"  🗑️ Deleted message {message_id}")
        return True
    except discord.NotFound:
        log.warning(f"  ⚠️ Message {message_id} not found (already deleted manually) — removing from tracking")
        return True
    except discord.Forbidden:
        log.warning(f"  ⚠️ No permission to delete message {message_id} — keeping in tracking")
        return False
    except Exception as e:
        log.warning(f"  ⚠️ Unexpected error deleting message {message_id}: {e} — keeping in tracking")
        return False


# ---------------------------------------------------------------------------
# Core removal logic
# ---------------------------------------------------------------------------

async def remove_deal_for_thread(thread, reason: str = "expired") -> bool:
    """
    Remove the tracked deal message for a single thread.

    Used by subscriber_notifier.py before posting a new deal, passing
    reason="superseded" so the log is descriptive.

    Returns:
        True  → message removed (or was already gone), tracking cleared
        False → could not remove (permissions issue), tracking kept
    """
    deal_messages = load_json(MESSAGES_FILE)
    thread_key    = str(thread.id)

    if thread_key not in deal_messages:
        return True  # Nothing to remove

    entry      = deal_messages[thread_key]
    message_id = entry.get("message_id")
    game_title = entry.get("game_title", "Unknown")
    price      = entry.get("price", 0)
    discount   = entry.get("discount", 0)

    log.info(f"  🗑️ Removing deal ({reason}): {game_title} — €{price:.2f} (-{discount}%)")

    was_unarchived = await _ensure_unarchived(thread)
    success        = await _delete_message(thread, message_id)

    if success:
        del deal_messages[thread_key]
        save_json(MESSAGES_FILE, deal_messages)

    # Re-archive if we unarchived it and it's a scheduled cleanup (not a replacement)
    # If reason is "superseded", the caller (subscriber_notifier) is about to post
    # a new message, so we leave the thread open for them.
    if not was_unarchived and reason != "superseded":
        try:
            await thread.edit(archived=True)
            log.debug(f"  📁 Re-archived thread after cleanup")
        except Exception as e:
            log.warning(f"  ⚠️ Could not re-archive thread: {e}")

    return success


# ---------------------------------------------------------------------------
# Scheduled cleanup pass
# ---------------------------------------------------------------------------

async def _fetch_tracked_price_lookup(deal_messages: dict) -> dict | None:
    """Fetch ITAD prices only for games with currently tracked alert messages."""
    game_ids = sorted({
        entry.get("game_id")
        for entry in deal_messages.values()
        if entry.get("game_id")
    })
    if not game_ids:
        return {}

    all_prices = []
    for batch_start in range(0, len(game_ids), BATCH_SIZE):
        batch = game_ids[batch_start:batch_start + BATCH_SIZE]
        prices = await fetch_prices_batch(batch)
        if prices is None:
            return None
        all_prices.extend(prices)
        await asyncio.sleep(0.5)

    return {p["id"]: p for p in all_prices}


async def cleanup_all_threads(client):
    """
    Scheduled cleanup pass — removes all expired deal messages across all threads.
    Called every 2 hours from main.py.
    """
    try:
        forum = await client.fetch_channel(FORUM_CHANNEL_ID)
    except Exception as e:
        log.error(f"Failed to fetch forum channel: {e}")
        return

    deal_messages = load_json(MESSAGES_FILE)
    initial_total = len(deal_messages)

    if not deal_messages:
        log.info("📭 No tracked deal messages — nothing to clean up")
        return

    price_lookup = await _fetch_tracked_price_lookup(deal_messages)
    if price_lookup is None:
        log.warning("Could not fetch current ITAD prices; falling back to expiry-only cleanup")

    # Fetch all threads so we can operate on them
    threads = list(forum.threads)
    log.info("Fetching archived threads...")
    try:
        async for archived_thread in forum.archived_threads(limit=None):
            threads.append(archived_thread)
    except Exception as e:
        log.warning(f"Error fetching archived threads: {e}")

    thread_lookup = {str(t.id): t for t in threads}

    log.info(f"Checking {len(deal_messages)} tracked thread(s) for expired deals...\n")

    total_removed   = 0
    total_kept      = 0
    total_not_found = 0

    for thread_key, entry in list(deal_messages.items()):
        expiry     = entry.get("expiry")
        game_title = entry.get("game_title", "Unknown")
        price      = entry.get("price", 0)
        discount   = entry.get("discount", 0)

        removal_reason = None
        if is_expired(expiry):
            removal_reason = "expired"
        elif price_lookup is not None and entry.get("game_id"):
            game_data = price_lookup.get(entry["game_id"])
            if game_data:
                best = get_best_current_deal(game_data)
                if not best or not deal_qualifies_for_notification(game_data, best):
                    removal_reason = "no active qualifying deal"

        if not removal_reason:
            log.debug(f"⏭️ Keeping active deal: {game_title} — €{price:.2f} (-{discount}%)")
            total_kept += 1
            continue

        log.info(f"🕐 Expired deal found: {game_title} — €{price:.2f} (-{discount}%)")

        thread = thread_lookup.get(thread_key)
        if not thread:
            log.warning(f"  ⚠️ Thread {thread_key} not found in forum — removing from tracking")
            del deal_messages[thread_key]
            save_json(MESSAGES_FILE, deal_messages)
            total_not_found += 1
            continue

        removed = await remove_deal_for_thread(thread, reason=removal_reason)
        if removed:
            total_removed += 1
        else:
            total_kept += 1

        await asyncio.sleep(0.5)

    log.info(f"\n{'='*50}")
    log.info(f"📊 CLEANUP SUMMARY")
    log.info(f"{'='*50}")
    log.info(f"🗑️  Removed:        {total_removed}")
    log.info(f"✅ Kept (active):  {total_kept}")
    log.info(f"⚠️  Thread missing: {total_not_found}")
    log.info(f"🔍 Total checked:  {len(deal_messages)}")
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
        log.info("🧹 Starting expired deal cleanup...\n")
        await cleanup_all_threads(client)
        log.info("✅ Cleanup complete!")
        await client.close()

    client.run(DISCORD_TOKEN)
