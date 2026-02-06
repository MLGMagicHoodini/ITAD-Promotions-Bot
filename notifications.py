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

log = setup_logger("notifications")

DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)

HISTORY_FILE = DATA_DIR / "notification_history.json"
IGNORED_THREAD_IDS = [1455562757557457100]

def load_history():
    if HISTORY_FILE.exists():
        with open(HISTORY_FILE, 'r') as f:
            return json.load(f)
    return {}

def save_history(history):
    with open(HISTORY_FILE, 'w') as f:
        json.dump(history, f, indent=2)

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
    """Convert ISO timestamp to Discord relative timestamp format"""
    if not expiry_str:
        return None
    try:
        dt = datetime.fromisoformat(expiry_str.replace('Z', '+00:00'))
        unix_timestamp = int(dt.timestamp())
        return f"<t:{unix_timestamp}:R>"
    except Exception as e:
        log.warning(f"Error parsing timestamp: {e}")
        return None

def should_notify_channel(price, discount, is_historical_low, is_free):
    """Check if deal should be posted to notification channel"""
    if is_free and NOTIFY_ON_FREE:
        return True
    if is_historical_low and NOTIFY_ON_HISTORICAL_LOW:
        return True
    if discount >= MIN_DISCOUNT_PERCENT:
        return True
    return False

def is_better_deal(thread_id, price, discount, expiry, history):
    """Check if this is a new or better deal for this specific thread"""
    thread_key = str(thread_id)
    if thread_key not in history:
        return True  # First time = always post
    
    last_notified = history[thread_key].get("updated")
    last_expiry = history[thread_key].get("expiry")
    
    # Check if old deal expired
    if last_expiry:
        try:
            expiry_dt = datetime.fromisoformat(last_expiry.replace('Z', '+00:00'))
            if datetime.now(expiry_dt.tzinfo) > expiry_dt:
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
    
    # Better if: lower price OR higher discount
    is_better = price < last_price or discount > last_discount
    if not is_better:
        log.info(f"  ⏭ Not better than previous: €{last_price:.2f} @ -{last_discount}%")
    return is_better

async def check_deals_with_client(client):
    """Check deals using an existing client"""
    try:
        forum = await client.fetch_channel(FORUM_CHANNEL_ID)
        notif_channel = await client.fetch_channel(NOTIFICATION_CHANNEL_ID)
    except Exception as e:
        log.error(f"Failed to fetch channels: {e}")
        return

    history = load_history()
    
    # GET ALL THREADS (active + archived)
    threads = list(forum.threads)
    
    log.info("Fetching archived threads...")
    try:
        async for archived_thread in forum.archived_threads(limit=None):
            threads.append(archived_thread)
    except Exception as e:
        log.warning(f"Error fetching archived threads: {e}")
    
    log.info(f"Checking {len(threads)} total threads (active + archived)\n")
    
    channel_deals = []  # For notification channel only
    cache_hits = 0
    cache_misses = 0
    
    for i, thread in enumerate(threads, 1):
        # Skip ignored threads
        if thread.id in IGNORED_THREAD_IDS:
            log.info(f"[{i}/{len(threads)}] ⏭️ Skipping: {thread.name} (ignored)")
            continue
        
        log.info(f"[{i}/{len(threads)}] Checking: {thread.name}")
        
        try:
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
                starter_msg = await thread.fetch_message(thread.id)
                itad_slug = extract_itad_slug(starter_msg.content)
                
                # Search game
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
            
            # Check if deals exist
            deals = game_data.get("deals")
            if not deals or len(deals) == 0:
                log.info(f"  ℹ️ No deals available")
                continue
            
            # Get best deal
            best = min(deals, key=lambda x: x.get("price", {}).get("amount", float('inf')))
            
            # Extract price data safely
            price = best.get("price", {}).get("amount", 0)
            regular = best.get("regular", {}).get("amount", 0)
            discount = best.get("cut", 0)
            shop_data = best.get("shop", {})
            shop = shop_data.get("name", "Unknown") if isinstance(shop_data, dict) else "Unknown"
            expiry = best.get("expiry")
            
            # Detect permanently free games (skip these)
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
            
            # Check if this qualifies for notification channel
            qualifies_for_channel = should_notify_channel(price, discount, is_historical_low, is_free)
            
            if not qualifies_for_channel:
                log.info(f"  ⏭ Doesn't meet notification criteria")
                continue
            
            # Check if this is a better deal than before
            if not is_better_deal(thread.id, price, discount, expiry, history):
                continue
            
            # Update history
            history[str(thread.id)] = {
                "game_id": game_id,
                "price": price,
                "discount": discount,
                "expiry": expiry,
                "updated": datetime.now().isoformat()
            }
            
            thread_url = f"https://discord.com/channels/{forum.guild.id}/{thread.id}"
            
            # Add to channel notifications
            channel_deals.append({
                "title": game_title,
                "price": price,
                "regular": regular,
                "discount": discount,
                "is_hl": is_historical_low,
                "is_free": is_free,
                "shop": shop,
                "url": thread_url,
                "expiry": expiry
            })
            log.info(f"  ✅ Added to channel notifications")
            
            await asyncio.sleep(0.5)
            
        except Exception as e:
            log.error(f"  ❌ Error: {e}", exc_info=True)
    
    # Calculate cache stats
    total_cache = cache_hits + cache_misses
    if total_cache > 0:
        hit_rate = (cache_hits / total_cache) * 100
        log.info(f"\n📊 Cache Stats: {cache_hits} hits, {cache_misses} misses ({hit_rate:.1f}% hit rate)\n")
    else:
        log.info(f"\n📊 Cache Stats: No cache activity\n")
    
    save_history(history)
    
    # Send channel notifications
    if channel_deals:
        log.info(f"\n{'='*50}")
        log.info(f"📤 Sending {len(channel_deals)} deals to notification channel")
        log.info(f"{'='*50}\n")
        
        header = f"🎮 **Daily Deal Alert** • {datetime.now().strftime('%B %d, %Y at %I:%M %p')}"
        if NOTIFICATION_ROLE_ID:
            header = f"<@&{NOTIFICATION_ROLE_ID}>\n{header}"
        await notif_channel.send(header)
        
        # Send in batches of 10 embeds
        for i in range(0, len(channel_deals), 10):
            embeds = []
            for deal in channel_deals[i:i+10]:
                # Choose color and emoji
                if deal["is_free"]:
                    color = 0x00FF00  # Green
                    emoji = "🎁"
                elif deal["is_hl"]:
                    color = 0xFF4500  # Orange-red
                    emoji = "🔥"
                elif deal["discount"] >= 75:
                    color = 0xFF0000  # Red
                    emoji = "⚡"
                else:
                    color = 0x0099FF  # Blue
                    emoji = "💎"
                
                embed = discord.Embed(title=f"{emoji} {deal['title']}", url=deal["url"], color=color)
                
                # Price field
                if deal["is_free"]:
                    price_text = "**FREE!** 🎉"
                else:
                    price_text = f"~~€{deal['regular']:.2f}~~ → **€{deal['price']:.2f}**"
                
                embed.add_field(name="💰 Price", value=price_text, inline=True)
                embed.add_field(name="📊 Discount", value=f"**-{deal['discount']}%**", inline=True)
                embed.add_field(name="🏪 Store", value=deal["shop"], inline=True)
                
                # Special badges
                badges = []
                if deal["is_hl"]:
                    badges.append("🔥 Historical Low")
                if deal["is_free"]:
                    badges.append("🎁 Limited Time Free")
                if badges:
                    embed.add_field(name="✨ Special", value=" • ".join(badges), inline=False)
                
                # Expiry countdown
                if deal.get("expiry"):
                    timestamp = format_discord_timestamp(deal["expiry"])
                    if timestamp:
                        embed.add_field(name="⏰ Ends", value=timestamp, inline=False)
                
                embeds.append(embed)
            
            await notif_channel.send(embeds=embeds)
            await asyncio.sleep(1)
        
        log.info(f"✅ Sent {len(channel_deals)} notifications!\n")
    else:
        log.info(f"\n📊 No new deals to notify\n")
    
    log.info("\n✅ Done!")

# Standalone mode for manual runs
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