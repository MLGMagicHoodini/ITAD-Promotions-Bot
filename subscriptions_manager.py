import discord
import aiohttp
import re
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from config import (
    DISCORD_TOKEN, ITAD_KEY, FORUM_CHANNEL_ID, SUBSCRIPTION_EMOJI,
    TIER1_MIN_DISCOUNT, TIER1_MAX_PRICE, TIER1_ALWAYS_HISTORICAL_LOW,
    TIER2_MIN_DISCOUNT, TIER2_MAX_PRICE, TIER2_ALT_DISCOUNT, TIER2_ALT_MAX_PRICE,
    TIER3_MAX_PRICE
)
from logger import setup_logger
from smart_matcher import smart_game_match
from game_cache import get_cached_game, cache_game
from deal_tracker import (
    load_json, save_json, should_fire, record_fired, is_expired,
    SUB_HISTORY_FILE, MESSAGES_FILE
)

log = setup_logger("subscriptions")

DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)

IGNORED_THREAD_IDS = [1455562757557457100]


def extract_itad_slug(content: str) -> str:
    match = re.search(r"isthereanydeal\.com/game/([^/\s)>]+)", content)
    return match.group(1) if match else None


async def fetch_itad_search(title: str):
    url = "https://api.isthereanydeal.com/games/search/v1"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, params={"key": ITAD_KEY, "title": title, "results": 5}, timeout=10) as resp:
            return await resp.json() if resp.status == 200 else None


async def fetch_itad_prices(game_id: str):
    url = "https://api.isthereanydeal.com/games/prices/v3"
    async with aiohttp.ClientSession() as session:
        async with session.post(url, params={"key": ITAD_KEY, "country": "PT"}, json=[game_id], timeout=10) as resp:
            return await resp.json() if resp.status == 200 else None


def format_discord_timestamp(expiry_str: str) -> str:
    if not expiry_str:
        return None
    try:
        dt = datetime.fromisoformat(expiry_str.replace('Z', '+00:00'))
        return f"<t:{int(dt.timestamp())}:R>"
    except Exception:
        return None


async def _ensure_unarchived(thread) -> bool:
    """Unarchive a thread if needed. Returns True if it was already unarchived (so we should re-archive after)."""
    if thread.archived:
        try:
            await thread.edit(archived=False)
            await asyncio.sleep(0.5)
            return False  # Was archived → caller should re-archive after
        except Exception as e:
            log.warning(f"    ⚠️ Could not unarchive thread: {e}")
    return True  # Was already unarchived → leave it as-is


async def _delete_message_safe(thread, message_id: int) -> bool:
    """Try to delete a single message. Returns True if deleted/gone, False if we should keep tracking it."""
    try:
        message = await thread.fetch_message(message_id)
        await message.delete()
        await asyncio.sleep(0.3)
        return True
    except discord.NotFound:
        return True   # Already gone, no longer needs tracking
    except discord.Forbidden:
        log.warning(f"    ⚠️ No permission to delete message {message_id}")
        return False
    except Exception as e:
        log.warning(f"    ⚠️ Failed to delete message {message_id}: {e}")
        return False


async def delete_stale_deal_messages(thread, thread_messages: list) -> tuple[int, list]:
    """
    Delete deal messages that are expired OR have no expiry (no-expiry deals
    never clean themselves up otherwise).
    Called on every check pass BEFORE deciding whether to post a new deal.
    """
    if not thread_messages:
        return 0, []

    # Only unarchive if there's actually something to delete
    has_stale = any(is_expired(m.get("expiry")) or not m.get("expiry") for m in thread_messages)
    if not has_stale:
        return 0, thread_messages

    was_already_unarchived = await _ensure_unarchived(thread)

    deleted_count    = 0
    messages_to_keep = []

    for msg_data in thread_messages:
        message_id = msg_data.get("message_id")
        expiry     = msg_data.get("expiry")

        should_delete = is_expired(expiry) or not expiry

        if should_delete:
            reason = "expired" if is_expired(expiry) else "no expiry date"
            log.info(f"    🗑️ Deleting stale deal message ({reason}, posted {msg_data.get('posted_at', '?')})")
            if await _delete_message_safe(thread, message_id):
                deleted_count += 1
            else:
                messages_to_keep.append(msg_data)
        else:
            messages_to_keep.append(msg_data)

    # Re-archive if it was archived before we touched it
    if not was_already_unarchived:
        try:
            await thread.edit(archived=True)
            log.debug(f"    📁 Re-archived thread after cleanup")
        except Exception as e:
            log.warning(f"    ⚠️ Could not re-archive thread: {e}")

    return deleted_count, messages_to_keep


async def delete_all_deal_messages(thread, thread_messages: list) -> tuple[int, list]:
    """
    Delete ALL tracked deal messages for a thread.
    Called when a new/better deal is about to be posted, so the old
    message is replaced rather than stacking up.
    Note: caller is about to post a new message so we do NOT re-archive here.
    """
    if not thread_messages:
        return 0, []

    await _ensure_unarchived(thread)

    deleted_count    = 0
    messages_to_keep = []

    for msg_data in thread_messages:
        message_id = msg_data.get("message_id")
        log.info(f"    🗑️ Removing previous deal message before posting new one (id {message_id})")
        if await _delete_message_safe(thread, message_id):
            deleted_count += 1
        else:
            messages_to_keep.append(msg_data)

    return deleted_count, messages_to_keep


def should_notify_subscriber(price: float, discount: int,
                              is_historical_low: bool,
                              is_free: bool) -> tuple[bool, str]:
    if is_free:
        return True, "🎁"
    if (is_historical_low and TIER1_ALWAYS_HISTORICAL_LOW) \
            or discount >= TIER1_MIN_DISCOUNT \
            or price <= TIER1_MAX_PRICE:
        return True, "🔥"
    if (discount >= TIER2_MIN_DISCOUNT and price <= TIER2_MAX_PRICE) \
            or (discount >= TIER2_ALT_DISCOUNT and price <= TIER2_ALT_MAX_PRICE):
        return True, "⭐"
    if price <= TIER3_MAX_PRICE:
        return True, "💎"
    return False, ""


async def check_subscriptions_with_client(client):
    """Check subscriptions and post deal alerts directly in game threads."""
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

    log.info(f"Checking {len(threads)} total threads (active + archived)\n")

    history      = load_json(SUB_HISTORY_FILE)
    deal_messages = load_json(MESSAGES_FILE)

    notified_threads   = 0
    threads_with_subs  = 0
    cache_hits         = 0
    cache_misses       = 0
    total_deleted      = 0

    for i, thread in enumerate(threads, 1):
        if thread.id in IGNORED_THREAD_IDS:
            log.info(f"[{i}/{len(threads)}] ⭐️ Skipping: {thread.name} (ignored)")
            continue

        log.info(f"[{i}/{len(threads)}] Checking: {thread.name}")

        try:
            starter_msg = await thread.fetch_message(thread.id)

            # Count non-bot subscribers
            subscriber_count = 0
            for reaction in starter_msg.reactions:
                if str(reaction.emoji) == SUBSCRIPTION_EMOJI:
                    async for user in reaction.users():
                        if not user.bot:
                            subscriber_count += 1
                    break

            if subscriber_count == 0:
                log.info(f"  ⭐ No subscribers")
                continue

            threads_with_subs += 1
            log.info(f"  👥 {subscriber_count} subscriber(s)")

            # ── Clean up stale deal messages (expired or no-expiry) ───────
            thread_key = str(thread.id)
            if thread_key in deal_messages:
                deleted, remaining = await delete_stale_deal_messages(thread, deal_messages[thread_key])
                if deleted > 0:
                    total_deleted += deleted
                    deal_messages[thread_key] = remaining
                    save_json(MESSAGES_FILE, deal_messages)
                    log.info(f"  🗑️ Cleaned {deleted} stale message(s)")

            # ── Resolve game ID ───────────────────────────────────────────
            cached = get_cached_game(thread.id)
            if cached:
                game_id    = cached["game_id"]
                game_title = cached["game_title"]
                log.info(f"  💾 Cache hit: {game_title}")
                cache_hits += 1
            else:
                cache_misses += 1
                itad_slug    = extract_itad_slug(starter_msg.content)
                search_title = itad_slug.replace("-", " ") if itad_slug else thread.name
                search_data  = await fetch_itad_search(search_title)
                if not search_data:
                    log.warning(f"  No search results")
                    continue
                game_match = smart_game_match(itad_slug, search_title, search_data, log)
                if not game_match:
                    log.warning(f"  No match found")
                    continue
                game_id    = game_match["id"]
                game_title = game_match["title"]
                cache_game(thread.id, game_id, game_title, itad_slug)
                log.info(f"  ✓ Matched & cached: {game_title}")

            # ── Fetch prices ──────────────────────────────────────────────
            price_data = await fetch_itad_prices(game_id)
            if not price_data or not isinstance(price_data, list) or len(price_data) == 0:
                log.warning(f"  No price data")
                continue

            game_data = price_data[0]
            if not game_data or not isinstance(game_data, dict):
                log.warning(f"  Invalid price data")
                continue

            deals = game_data.get("deals")
            if not deals:
                log.info(f"  ℹ️ No deals available")
                continue

            best     = min(deals, key=lambda x: x.get("price", {}).get("amount", float('inf')))
            price    = best.get("price",   {}).get("amount", 0)
            regular  = best.get("regular", {}).get("amount", 0)
            discount = best.get("cut", 0)
            shop     = best.get("shop", {}).get("name", "Unknown") if isinstance(best.get("shop"), dict) else "Unknown"
            expiry   = best.get("expiry")

            # Skip permanently free games
            if price == 0 and regular == 0:
                log.info(f"  🎮 Permanently free (skipping)")
                continue

            is_free           = (price == 0 and regular > 0)
            is_historical_low = False
            hl = game_data.get("historyLow", {}).get("all", {})
            if hl and hl.get("amount") is not None:
                is_historical_low = price <= hl["amount"]

            log.info(f"  💰 €{price:.2f} (-{discount}%) at {shop} {'🔥HL' if is_historical_low else ''} {'🎁FREE' if is_free else ''}")

            # ── Subscriber tier check ─────────────────────────────────────
            should_notify, tier_emoji = should_notify_subscriber(price, discount, is_historical_low, is_free)
            if not should_notify:
                log.info(f"  ⭐ Doesn't meet subscriber criteria")
                continue

            # ── Deal deduplication ────────────────────────────────────────
            fire, reason = should_fire(thread.id, game_id, shop, price, discount, expiry, history)
            log.info(f"  {'✅ Will notify' if fire else '⏭ Skipping'}: {reason}")
            if not fire:
                continue

            # ── Post to thread ────────────────────────────────────────────
            try:
                if thread.archived:
                    log.info(f"  📂 Unarchiving thread...")
                    await thread.edit(archived=False)
                    await asyncio.sleep(0.5)

                # Delete ALL previous deal messages before posting the new one
                # so threads never accumulate stacked deal alerts
                if thread_key in deal_messages and deal_messages[thread_key]:
                    log.info(f"  🧹 Removing {len(deal_messages[thread_key])} old deal message(s) before posting new one...")
                    deleted, remaining = await delete_all_deal_messages(thread, deal_messages[thread_key])
                    total_deleted += deleted
                    deal_messages[thread_key] = remaining
                    save_json(MESSAGES_FILE, deal_messages)

                if is_free:
                    color, emoji = 0x00FF00, "🎁"
                elif is_historical_low:
                    color, emoji = 0xFF4500, "🔥"
                elif discount >= 75:
                    color, emoji = 0xFF0000, "⚡"
                elif tier_emoji == "💎":
                    color, emoji = 0x9B59B6, "💎"
                else:
                    color, emoji = 0x0099FF, tier_emoji

                embed = discord.Embed(title=f"{emoji} Deal Alert!", color=color)
                price_text = "**FREE!** 🎉" if is_free else f"~~€{regular:.2f}~~ → **€{price:.2f}**"
                embed.add_field(name="💰 Price",    value=price_text,             inline=True)
                embed.add_field(name="📊 Discount", value=f"**-{discount}%**",   inline=True)
                embed.add_field(name="🏪 Store",    value=shop,                   inline=True)

                badges = []
                if is_historical_low: badges.append("🔥 Historical Low")
                if is_free:           badges.append("🎁 Limited Time Free")
                if badges:
                    embed.add_field(name="✨ Special", value=" • ".join(badges), inline=False)

                if expiry:
                    ts = format_discord_timestamp(expiry)
                    if ts:
                        embed.add_field(name="⏰ Ends", value=ts, inline=False)

                message = await thread.send(content="@everyone", embed=embed)
                notified_threads += 1
                log.info(f"  ✅ Posted deal alert to thread")

                # Track message for cleanup
                if thread_key not in deal_messages:
                    deal_messages[thread_key] = []
                deal_messages[thread_key].append({
                    "message_id": message.id,
                    "expiry":     expiry,
                    "posted_at":  datetime.now(timezone.utc).isoformat(),
                    "price":      price,
                    "discount":   discount,
                })

                # Record in dedup history
                history = record_fired(thread.id, game_id, shop, price, discount, expiry, history)

                # Save both files immediately
                save_json(SUB_HISTORY_FILE, history)
                save_json(MESSAGES_FILE, deal_messages)

            except Exception as e:
                log.error(f"  ❌ Failed to post: {e}", exc_info=True)

            await asyncio.sleep(0.5)

        except Exception as e:
            log.error(f"  ❌ Error: {e}", exc_info=True)

    # Cache stats
    total_cache = cache_hits + cache_misses
    if total_cache > 0:
        log.info(f"\n📊 Cache: {cache_hits} hits, {cache_misses} misses ({cache_hits/total_cache*100:.1f}%)\n")

    log.info(f"\n{'='*50}")
    log.info(f"📊 SUMMARY")
    log.info(f"{'='*50}")
    log.info(f"🔍 Threads checked:    {len(threads)}")
    log.info(f"👥 With subscribers:   {threads_with_subs}")
    log.info(f"✅ Notified:           {notified_threads}")
    log.info(f"🗑️ Old msgs deleted:   {total_deleted}")
    log.info(f"💾 Cache:              {cache_hits} hits, {cache_misses} misses")
    log.info(f"{'='*50}")


# Standalone mode
if __name__ == "__main__":
    intents = discord.Intents.default()
    intents.message_content = True
    intents.members = True
    client = discord.Client(intents=intents)

    @client.event
    async def on_ready():
        log.info(f"Logged in as {client.user}")
        await check_subscriptions_with_client(client)
        await client.close()

    client.run(DISCORD_TOKEN)