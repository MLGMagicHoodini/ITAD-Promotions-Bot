import discord
import aiohttp
import re
import asyncio
from config import DISCORD_TOKEN, ITAD_KEY, FORUM_CHANNEL_ID, TAG_IDS
from logger import setup_logger
from smart_matcher import smart_game_match
from game_cache import get_cached_game, cache_game

log = setup_logger("itad_discord")

BATCH_SIZE = 20
IGNORED_THREAD_IDS = [1455562757557457100]  # Information thread

def extract_itad_slug(content: str) -> str:
    match = re.search(r"isthereanydeal\.com/game/([^/\s)>]+)", content)
    return match.group(1) if match else None

async def fetch_itad_search(title: str):
    url = "https://api.isthereanydeal.com/games/search/v1"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, params={"key": ITAD_KEY, "title": title, "results": 5}, timeout=10) as resp:
            return await resp.json() if resp.status == 200 else None

async def fetch_itad_prices_batch(game_ids: list):
    url = "https://api.isthereanydeal.com/games/prices/v3"
    async with aiohttp.ClientSession() as session:
        async with session.post(url, params={"key": ITAD_KEY, "country": "PT"}, json=game_ids, timeout=15) as resp:
            return await resp.json() if resp.status == 200 else None

def calculate_tags(price: float, discount: int, is_hl: bool):
    tags = []
    
    if price == 0:
        tags.append(TAG_IDS["Free"])
    else:
        for threshold in [5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70, 80]:
            if price < threshold:
                tags.append(TAG_IDS[f"Under {threshold}€"])
                break
    
    if discount >= 50:
        tags.append(TAG_IDS["Promotion"])
    if is_hl:
        tags.append(TAG_IDS["Historical Low"])
    
    return tags

async def update_tags_with_client(client, channel):
    """Update tags using an existing client and channel"""
    # GET ALL THREADS (active + archived)
    threads = list(channel.threads)
    
    log.info("Fetching archived threads...")
    try:
        async for archived_thread in channel.archived_threads(limit=None):
            threads.append(archived_thread)
    except Exception as e:
        log.warning(f"Error fetching archived threads: {e}")
    
    log.info(f"Processing {len(threads)} total threads (active + archived)\n")
    
    # Collect game IDs
    thread_map = {}
    cache_hits = 0
    cache_misses = 0
    
    for i, thread in enumerate(threads, 1):
        # Skip ignored threads
        if thread.id in IGNORED_THREAD_IDS:
            log.info(f"[{i}/{len(threads)}] ⭐️ Skipping: {thread.name} (ignored)")
            continue
        
        log.info(f"[{i}/{len(threads)}] Processing: {thread.name}")
        
        try:
            # Check cache first
            cached = get_cached_game(thread.id)
            if cached:
                thread_map[thread.id] = {
                    "thread": thread,
                    "game_id": cached["game_id"],
                    "title": cached["game_title"]
                }
                log.info(f"  💾 Cache hit: {cached['game_title']}")
                cache_hits += 1
                continue
            
            # Cache miss - need to search
            cache_misses += 1
            starter = await thread.fetch_message(thread.id)
            slug = extract_itad_slug(starter.content)
            search_title = slug.replace("-", " ") if slug else thread.name
            
            search_data = await fetch_itad_search(search_title)
            if not search_data:
                log.warning(f"  No search results")
                continue
            
            game = smart_game_match(slug, search_title, search_data, log)
            if game:
                thread_map[thread.id] = {"thread": thread, "game_id": game["id"], "title": game["title"]}
                # Cache the result
                cache_game(thread.id, game["id"], game["title"], slug)
                log.info(f"  ✓ Matched & cached: {game['title']}")
            
            await asyncio.sleep(0.3)
        except Exception as e:
            log.error(f"  Error: {e}")
    
    # Calculate cache stats safely
    total_cache = cache_hits + cache_misses
    if total_cache > 0:
        hit_rate = (cache_hits / total_cache) * 100
        log.info(f"\n📊 Cache Stats: {cache_hits} hits, {cache_misses} misses ({hit_rate:.1f}% hit rate)\n")
    else:
        log.info(f"\n📊 Cache Stats: No cache activity\n")
    
    # Batch fetch prices
    game_ids = [data["game_id"] for data in thread_map.values()]
    log.info(f"Fetching prices for {len(game_ids)} games in batches...")
    
    all_prices = []
    for i in range(0, len(game_ids), BATCH_SIZE):
        batch = game_ids[i:i+BATCH_SIZE]
        log.info(f"  Batch {i//BATCH_SIZE + 1}/{(len(game_ids)-1)//BATCH_SIZE + 1}: {len(batch)} games")
        prices = await fetch_itad_prices_batch(batch)
        if prices:
            all_prices.extend(prices)
        await asyncio.sleep(0.5)
    
    price_lookup = {p["id"]: p for p in all_prices}
    log.info(f"✓ Got prices for {len(price_lookup)} games\n")
    
    # Apply tags
    updated = 0
    skipped = 0
    errors = 0
    
    for thread_id, data in thread_map.items():
        thread = data["thread"]
        game_id = data["game_id"]
        
        try:
            # SAFE: Check if game data exists and has deals
            game_data = price_lookup.get(game_id)
            if not game_data:
                log.warning(f"  No price data for {data['title']}")
                errors += 1
                continue
            
            deals = game_data.get("deals")
            if not deals or len(deals) == 0:
                log.warning(f"  No deals available for {data['title']}")
                errors += 1
                continue
            
            # SAFE: Get best deal
            best = min(deals, key=lambda x: x.get("price", {}).get("amount", float('inf')))
            
            # SAFE: Extract price data with defaults
            price_data = best.get("price", {})
            price = price_data.get("amount", 0)
            
            discount = best.get("cut", 0)
            
            # SAFE: Check historical low
            is_hl = False
            history_low_data = game_data.get("historyLow", {}).get("all", {})
            if history_low_data and history_low_data.get("amount") is not None:
                is_hl = price <= history_low_data["amount"]
            
            new_tags = calculate_tags(price, discount, is_hl)
            tag_objects = [t for t in channel.available_tags if t.id in new_tags]
            
            current_ids = {t.id for t in thread.applied_tags} if thread.applied_tags else set()
            if current_ids != set(new_tags):
                # Unarchive if needed
                if thread.archived:
                    log.info(f"  📂 Unarchiving {data['title']}...")
                    await thread.edit(archived=False)
                    await asyncio.sleep(0.5)
                
                await thread.edit(applied_tags=tag_objects)
                updated += 1
                log.info(f"  ✓ Updated {data['title']}: €{price:.2f} (-{discount}%)")
            else:
                skipped += 1
                log.debug(f"  ⭐ {data['title']} already up-to-date")
        except Exception as e:
            log.error(f"  ❌ Error updating {data['title']}: {e}")
            errors += 1
    
    log.info(f"\n{'='*50}")
    log.info(f"📊 SUMMARY")
    log.info(f"{'='*50}")
    log.info(f"✅ Updated: {updated}")
    log.info(f"⭐ Skipped: {skipped}")
    log.info(f"❌ Errors: {errors}")
    log.info(f"🔍 Total: {len(threads)}")
    log.info(f"💾 Cache: {cache_hits} hits, {cache_misses} misses")

# Keep the standalone version for manual runs
intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)

@client.event
async def on_ready():
    log.info(f"Logged in as {client.user}")
    try:
        channel = await client.fetch_channel(FORUM_CHANNEL_ID)
        await update_tags_with_client(client, channel)
    except Exception as e:
        log.error(f"Failed to update tags: {e}")
    finally:
        await client.close()

if __name__ == "__main__":
    client.run(DISCORD_TOKEN)
