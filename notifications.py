import discord
import aiohttp
import re
import asyncio
import json
from datetime import datetime
from pathlib import Path
from config import (
    DISCORD_TOKEN, ITAD_KEY, FORUM_CHANNEL_ID, NOTIFICATION_CHANNEL_ID,
    NOTIFICATION_ROLE_ID, MIN_DISCOUNT_PERCENT, NOTIFY_ON_HISTORICAL_LOW, NOTIFY_ON_FREE
)
from logger import setup_logger
from smart_matcher import smart_game_match
from game_cache import get_cached_game, cache_game
from deal_tracker import (
    load_json, save_json, should_fire, record_fired,
    NOTIF_HISTORY_FILE
)

log = setup_logger("notifications")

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
    except Exception as e:
        log.warning(f"Error parsing timestamp: {e}")
        return None


def should_notify_channel(price, discount, is_historical_low, is_free):
    if is_free and NOTIFY_ON_FREE:
        return True
    if is_historical_low and NOTIFY_ON_HISTORICAL_LOW:
        return True
    if discount >= MIN_DISCOUNT_PERCENT:
        return True
    return False


async def try_publish_message(message: discord.Message):
    """Publish (crosspost) a message if the channel is an Announcement channel."""
    try:
        await message.publish()
        log.info(f"  📣 Message published (crossposted)")
    except discord.HTTPException as e:
        if e.code == 40033:
            log.debug(f"  ℹ️ Not an Announcement channel, skipping publish")
        else:
            log.warning(f"  ⚠️ Could not publish message: {e}")
    except Exception as e:
        log.warning(f"  ⚠️ Unexpected publish error: {e}")


async def check_deals_with_client(client):
    """Check deals and send notifications to the notification channel."""
    try:
        forum = await client.fetch_channel(FORUM_CHANNEL_ID)
        notif_channel = await client.fetch_channel(NOTIFICATION_CHANNEL_ID)
    except Exception as e:
        log.error(f"Failed to fetch channels: {e}")
        return

    history = load_json(NOTIF_HISTORY_FILE)

    # GET ALL THREADS (active + archived)
    threads = list(forum.threads)
    log.info("Fetching archived threads...")
    try:
        async for archived_thread in forum.archived_threads(limit=None):
            threads.append(archived_thread)
    except Exception as e:
        log.warning(f"Error fetching archived threads: {e}")

    log.info(f"Checking {len(threads)} total threads (active + archived)\n")

    channel_deals = []
    cache_hits = 0
    cache_misses = 0

    for i, thread in enumerate(threads, 1):
        if thread.id in IGNORED_THREAD_IDS:
            log.info(f"[{i}/{len(threads)}] ⏭️ Skipping: {thread.name} (ignored)")
            continue

        log.info(f"[{i}/{len(threads)}] Checking: {thread.name}")

        try:
            # ── Resolve game ID ──────────────────────────────────────────
            cached = get_cached_game(thread.id)
            if cached:
                game_id    = cached["game_id"]
                game_title = cached["game_title"]
                log.info(f"  💾 Cache hit: {game_title}")
                cache_hits += 1
            else:
                cache_misses += 1
                starter_msg  = await thread.fetch_message(thread.id)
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

            # ── Fetch prices ─────────────────────────────────────────────
            price_data = await fetch_itad_prices(game_id)
            if not price_data or not isinstance(price_data, list) or len(price_data) == 0:
                log.warning(f"  No price data")
                continue

            game_data = price_data[0]
            if not game_data or not isinstance(game_data, dict):
                log.warning(f"  Invalid price data format")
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

            is_free          = (price == 0 and regular > 0)
            is_historical_low = False
            hl = game_data.get("historyLow", {}).get("all", {})
            if hl and hl.get("amount") is not None:
                is_historical_low = price <= hl["amount"]

            log.info(f"  💰 €{price:.2f} (-{discount}%) at {shop} {'🔥HL' if is_historical_low else ''} {'🎁FREE' if is_free else ''}")

            # ── Channel qualification check ───────────────────────────────
            if not should_notify_channel(price, discount, is_historical_low, is_free):
                log.info(f"  ⏭ Doesn't meet notification criteria")
                continue

            # ── Deal deduplication (the important bit) ────────────────────
            fire, reason = should_fire(thread.id, game_id, shop, price, discount, expiry, history)
            log.info(f"  {'✅ Will notify' if fire else '⏭ Skipping'}: {reason}")
            if not fire:
                continue

            # Record immediately so concurrent runs don't double-fire
            history = record_fired(thread.id, game_id, shop, price, discount, expiry, history)
            save_json(NOTIF_HISTORY_FILE, history)

            thread_url = f"https://discord.com/channels/{forum.guild.id}/{thread.id}"
            channel_deals.append({
                "title":    game_title,
                "price":    price,
                "regular":  regular,
                "discount": discount,
                "is_hl":    is_historical_low,
                "is_free":  is_free,
                "shop":     shop,
                "url":      thread_url,
                "expiry":   expiry,
            })

            await asyncio.sleep(0.5)

        except Exception as e:
            log.error(f"  ❌ Error: {e}", exc_info=True)

    # Cache stats
    total_cache = cache_hits + cache_misses
    if total_cache > 0:
        log.info(f"\n📊 Cache: {cache_hits} hits, {cache_misses} misses ({cache_hits/total_cache*100:.1f}% hit rate)\n")

    # ── Send notifications ────────────────────────────────────────────────
    if channel_deals:
        log.info(f"\n{'='*50}")
        log.info(f"📤 Sending {len(channel_deals)} deal(s) to notification channel")
        log.info(f"{'='*50}\n")

        header = f"🎮 **Daily Deal Alert** • {datetime.now().strftime('%B %d, %Y at %I:%M %p')}"
        if NOTIFICATION_ROLE_ID:
            header = f"<@&{NOTIFICATION_ROLE_ID}>\n{header}"
        header_msg = await notif_channel.send(header)
        await try_publish_message(header_msg)

        for i in range(0, len(channel_deals), 10):
            embeds = []
            for deal in channel_deals[i:i+10]:
                if deal["is_free"]:
                    color, emoji = 0x00FF00, "🎁"
                elif deal["is_hl"]:
                    color, emoji = 0xFF4500, "🔥"
                elif deal["discount"] >= 75:
                    color, emoji = 0xFF0000, "⚡"
                else:
                    color, emoji = 0x0099FF, "💎"

                embed = discord.Embed(title=f"{emoji} {deal['title']}", url=deal["url"], color=color)
                price_text = "**FREE!** 🎉" if deal["is_free"] else f"~~€{deal['regular']:.2f}~~ → **€{deal['price']:.2f}**"
                embed.add_field(name="💰 Price",    value=price_text,             inline=True)
                embed.add_field(name="📊 Discount", value=f"**-{deal['discount']}%**", inline=True)
                embed.add_field(name="🏪 Store",    value=deal["shop"],           inline=True)

                badges = []
                if deal["is_hl"]:   badges.append("🔥 Historical Low")
                if deal["is_free"]: badges.append("🎁 Limited Time Free")
                if badges:
                    embed.add_field(name="✨ Special", value=" • ".join(badges), inline=False)

                if deal.get("expiry"):
                    ts = format_discord_timestamp(deal["expiry"])
                    if ts:
                        embed.add_field(name="⏰ Ends", value=ts, inline=False)

                embeds.append(embed)

            batch_msg = await notif_channel.send(embeds=embeds)
            await try_publish_message(batch_msg)
            await asyncio.sleep(1)

        log.info(f"✅ Sent and published {len(channel_deals)} notification(s)!\n")
    else:
        log.info(f"\n📊 No new deals to notify\n")

    log.info("✅ Done!")


# Standalone mode
if __name__ == "__main__":
    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)

    @client.event
    async def on_ready():
        log.info(f"Logged in as {client.user}")
        await check_deals_with_client(client)
        await client.close()

    client.run(DISCORD_TOKEN)