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

log = setup_logger("subscriptions")

DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)

HISTORY_FILE = DATA_DIR / "subscription_notifications.json"
MESSAGES_FILE = DATA_DIR / "deal_messages.json"  # Track message IDs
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
    except:
        return None

def is_deal_expired(expiry_str: str) -> bool:
    """Check if a deal has expired"""
    if not expiry_str:
        return False
    try:
        expiry_dt = datetime.fromisoformat(expiry_str.replace('Z', '+00:00'))
        return datetime.now(timezone.utc) > expiry_dt
    except:
        return False

async def delete_expired_deals(thread, thread_messages):
    """Delete expired deal notification messages from a thread"""
    if not thread_messages:
        return 0
    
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
                log.info(f"    🗑️ Deleted expired deal (posted {msg_data.get('posted_at', 'unknown')})")
                deleted_count += 1
                await asyncio.sleep(0.3)
            except discord.NotFound:
                log.debug(f"    ℹ️ Message {message_id} already deleted")
                deleted_count += 1
            except Exception as e:
                log.warning(f"    ⚠️ Failed to delete message {message_id}: {e}")
                messages_to_keep.append(msg_data)  # Keep if we can't delete
        else:
            messages_to_keep.append(msg_data)
    
    return deleted_count, messages_to_keep

def should_notify_subscriber(price: float, discount: int, is_historical_low: bool, is_free: bool) -> tuple[bool, str]:
    """Check if subscribers should be notified"""
    # Free games always notify
    if is_free:
        return True, "🎁"
    
    # Tier 1: Amazing deals 🔥
    if (is_historical_low and TIER1_ALWAYS_HISTORICAL_LOW) or discount >= TIER1_MIN_DISCOUNT or price <= TIER1_MAX_PRICE:
        return True, "🔥"
    # Tier 2: Good deals ⭐
    if (discount >= TIER2_MIN_DISCOUNT and price <= TIER2_MAX_PRICE) or (discount >= TIER2_ALT_DISCOUNT and price <= TIER2_ALT_MAX_PRICE):
        return True, "⭐"
    # Tier 3: Super cheap 💎
    if price <= TIER3_MAX_PRICE:
        return True, "💎"
    return False, ""

def is_better_deal(thread_id, price, discount, expiry, history):
    """Check if this is a new or better deal for this thread"""
    thread_key = str(thread_id)
    if thread_key not in history:
        return True  # First time = always post
    
    last_notified = history[thread_key].get("notified")
    last_expiry = history[thread_key].get("expiry")
    
    # Check if old deal expired
    if last_expiry:
        try:
            expiry_dt = datetime.fromisoformat(last_expiry.replace('Z', '+00:00'))
            if datetime.now(timezone.utc) > expiry_dt:
                log.info(f"  📅 Old deal expired, posting new one")
                return True
        except:
            pass
    
    # Check cooldown (don't spam within 6 hours)
    if last_notified:
        try:
            last_dt = datetime.fromisoformat(last_notified)
            hours_since = (datetime.now() - last_dt).total_seconds() / 3600
            if hours_since < 6:
                log.info(f"  ⏰ Cooldown active ({hours_since:.1f}h since last post)")
                return False
        except:
            pass
    
    last_price = history[thread_key].get("price", float('inf'))
    last_discount = history[thread_key].get("discount", 0)
    
    # Calculate differences
    price_diff = last_price - price  # Positive = cheaper now
    discount_diff = discount - last_discount  # Positive = better discount now
    
    # Thresholds to avoid spam for currency fluctuations and tiny changes
    MIN_PRICE_IMPROVEMENT = 1.00  # Must be at least €1 cheaper
    MIN_DISCOUNT_IMPROVEMENT = 5   # OR at least 5% more discount
    
    # Special case: If discount is the same, price difference must be significant
    # This handles currency conversion fluctuations (e.g., $3.99 = €3.99 vs €3.98)
    if discount == last_discount:
        # Same discount = likely same deal, just currency fluctuation
        if abs(price_diff) < MIN_PRICE_IMPROVEMENT:
            log.info(f"  ⏭️ Same deal (currency fluctuation): €{price:.2f} vs €{last_price:.2f} (both -{discount}%)")
            return False
    
    # Better deal if:
    # 1. At least €1 cheaper OR
    # 2. At least 5% better discount OR
    # 3. Both price AND discount improved (even if small amounts)
    is_significantly_better = (
        price_diff >= MIN_PRICE_IMPROVEMENT or 
        discount_diff >= MIN_DISCOUNT_IMPROVEMENT or
        (price_diff > 0 and discount_diff > 0)  # Both improved
    )
    
    if not is_significantly_better:
        log.info(f"  ⏭️ Not significantly better: €{price:.2f} vs €{last_price:.2f} (-{discount}% vs -{last_discount}%)")
        return False
    
    log.info(f"  ✅ Better deal: €{price:.2f} (was €{last_price:.2f}), -{discount}% (was -{last_discount}%)")
    return True

async def check_subscriptions_with_client(client):
    """Check subscriptions using an existing client"""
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
    
    history = load_json(HISTORY_FILE)
    deal_messages = load_json(MESSAGES_FILE)  # Track posted messages
    
    notified_threads = 0
    threads_with_subs = 0
    cache_hits = 0
    cache_misses = 0
    total_deleted = 0
    
    for i, thread in enumerate(threads, 1):
        # Skip ignored threads
        if thread.id in IGNORED_THREAD_IDS:
            log.info(f"[{i}/{len(threads)}] ⭐️ Skipping: {thread.name} (ignored)")
            continue
        
        log.info(f"[{i}/{len(threads)}] Checking: {thread.name}")
        
        try:
            # Get starter message
            starter_msg = await thread.fetch_message(thread.id)
            
            # Check for subscribers - count actual non-bot users
            has_subscribers = False
            subscriber_count = 0
            
            for reaction in starter_msg.reactions:
                if str(reaction.emoji) == SUBSCRIPTION_EMOJI:
                    # Count non-bot users who reacted
                    async for user in reaction.users():
                        if not user.bot:
                            subscriber_count += 1
                    
                    if subscriber_count > 0:
                        has_subscribers = True
                    break
            
            if not has_subscribers:
                log.info(f"  ⭐ No subscribers")
                continue
            
            threads_with_subs += 1
            log.info(f"  👥 Has {subscriber_count} subscriber(s)")
            
            # Delete expired deals FIRST (before checking for new ones)
            thread_key = str(thread.id)
            if thread_key in deal_messages:
                deleted, remaining = await delete_expired_deals(thread, deal_messages[thread_key])
                if deleted > 0:
                    total_deleted += deleted
                    deal_messages[thread_key] = remaining
                    log.info(f"  🗑️ Cleaned up {deleted} expired deal(s)")
            
            # Check cache first
            cached = get_cached_game(thread.id)
            if cached:
                game_id = cached["game_id"]
                game_title = cached["game_title"]
                log.info(f"  💾 Cache hit: {game_title}")
                cache_hits += 1
            else:
                # Cache miss - need to search
                cache_misses += 1
                itad_slug = extract_itad_slug(starter_msg.content)
                search_title = itad_slug.replace("-", " ") if itad_slug else thread.name
                
                search_data = await fetch_itad_search(search_title)
                if not search_data:
                    log.warning(f"  No search results")
                    continue
                
                game_match = smart_game_match(itad_slug, search_title, search_data, log)
                if not game_match:
                    log.warning(f"  No match found")
                    continue
                
                game_id = game_match["id"]
                game_title = game_match["title"]
                
                # Cache the result
                cache_game(thread.id, game_id, game_title, itad_slug)
                log.info(f"  ✓ Matched & cached: {game_title}")
            
            # Get prices with proper error handling
            price_data = await fetch_itad_prices(game_id)
            
            # Validate response
            if not price_data or len(price_data) == 0:
                log.warning(f"  No price data (empty response)")
                continue
            
            game_data = price_data[0]
            
            if not game_data or not isinstance(game_data, dict):
                log.warning(f"  Invalid price data format")
                continue
            
            deals = game_data.get("deals")
            if not deals or len(deals) == 0:
                log.info(f"  ℹ️ No deals available")
                continue
            
            best = min(deals, key=lambda x: x.get("price", {}).get("amount", float('inf')))
            
            price = best.get("price", {}).get("amount", 0)
            regular = best.get("regular", {}).get("amount", 0)
            discount = best.get("cut", 0)
            shop_data = best.get("shop", {})
            shop = shop_data.get("name", "Unknown") if isinstance(shop_data, dict) else "Unknown"
            expiry = best.get("expiry")
            
            # Detect permanently free games
            is_permanently_free = (price == 0 and regular == 0)
            if is_permanently_free:
                log.info(f"  🎮 Permanently free game (skipping)")
                continue
            
            # Detect temporary free promotions
            is_free = (price == 0 and regular > 0)
            
            # Check historical low
            is_historical_low = False
            history_low = game_data.get("historyLow", {}).get("all", {})
            if history_low and history_low.get("amount") is not None:
                is_historical_low = price <= history_low["amount"]
            
            log.info(f"  💰 €{price:.2f} (-{discount}%) {'🔥HL' if is_historical_low else ''} {'🎁FREE' if is_free else ''}")
            
            # Check if meets subscriber notification criteria
            should_notify_subs, tier_emoji = should_notify_subscriber(price, discount, is_historical_low, is_free)
            
            if not should_notify_subs:
                log.info(f"  ⭐ Doesn't meet subscriber criteria")
                continue
            
            # Check if better deal (pass expiry for expiry checking)
            if not is_better_deal(thread.id, price, discount, expiry, history):
                continue
            
            # Post notification to thread subscribers ONLY
            try:
                # Unarchive thread if needed (can't post in archived threads)
                if thread.archived:
                    log.info(f"  📂 Unarchiving thread...")
                    await thread.edit(archived=False)
                    await asyncio.sleep(0.5)
                
                # Choose color and emoji for embed
                if is_free:
                    color = 0x00FF00  # Green
                    emoji = "🎁"
                elif is_historical_low:
                    color = 0xFF4500  # Orange-red
                    emoji = "🔥"
                elif discount >= 75:
                    color = 0xFF0000  # Red
                    emoji = "⚡"
                elif tier_emoji == "💎":
                    color = 0x9B59B6  # Purple
                    emoji = "💎"
                else:
                    color = 0x0099FF  # Blue
                    emoji = tier_emoji
                
                # Build embed
                embed = discord.Embed(
                    title=f"{emoji} Deal Alert!",
                    color=color
                )
                
                # Price field
                if is_free:
                    price_text = "**FREE!** 🎉"
                else:
                    price_text = f"~~€{regular:.2f}~~ → **€{price:.2f}**"
                
                embed.add_field(name="💰 Price", value=price_text, inline=True)
                embed.add_field(name="📊 Discount", value=f"**-{discount}%**", inline=True)
                embed.add_field(name="🏪 Store", value=shop, inline=True)
                
                # Special badges
                badges = []
                if is_historical_low:
                    badges.append("🔥 Historical Low")
                if is_free:
                    badges.append("🎁 Limited Time Free")
                if badges:
                    embed.add_field(name="✨ Special", value=" • ".join(badges), inline=False)
                
                # Expiry timestamp
                if expiry:
                    timestamp = format_discord_timestamp(expiry)
                    if timestamp:
                        embed.add_field(name="⏰ Ends", value=timestamp, inline=False)
                
                # Send with @everyone ping + embed to THREAD ONLY
                message = await thread.send(content="@everyone", embed=embed)
                log.info(f"  ✅ Posted to thread")
                notified_threads += 1
                
                # Track the message for future cleanup
                if thread_key not in deal_messages:
                    deal_messages[thread_key] = []
                
                deal_messages[thread_key].append({
                    "message_id": message.id,
                    "expiry": expiry,
                    "posted_at": datetime.now(timezone.utc).isoformat(),
                    "price": price,
                    "discount": discount
                })
                
                # Update history
                history[thread_key] = {
                    "game_id": game_id,
                    "price": price,
                    "discount": discount,
                    "expiry": expiry,
                    "notified": datetime.now().isoformat()
                }
                
                # Save immediately after posting
                save_json(HISTORY_FILE, history)
                save_json(MESSAGES_FILE, deal_messages)
                
            except Exception as e:
                log.error(f"  ❌ Failed to post: {e}", exc_info=True)
            
            await asyncio.sleep(0.5)
            
        except Exception as e:
            log.error(f"  ❌ Error: {e}", exc_info=True)
    
    # Calculate cache stats
    total_cache = cache_hits + cache_misses
    if total_cache > 0:
        hit_rate = (cache_hits / total_cache) * 100
        log.info(f"\n📊 Cache: {cache_hits} hits, {cache_misses} misses ({hit_rate:.1f}% hit rate)\n")
    
    log.info(f"\n{'='*50}")
    log.info(f"📊 SUMMARY")
    log.info(f"{'='*50}")
    log.info(f"🔍 Total threads: {len(threads)}")
    log.info(f"👥 With subscribers: {threads_with_subs}")
    log.info(f"✅ Notified: {notified_threads}")
    log.info(f"🗑️ Deleted expired: {total_deleted}")
    log.info(f"💾 Cache: {cache_hits} hits, {cache_misses} misses")
    log.info(f"{'='*50}")

# Standalone mode for manual runs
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
