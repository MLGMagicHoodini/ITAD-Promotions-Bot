"""
auto_tag.py - Assigns all tags to game threads.

Handles three tag categories in a single pass per thread:
  - Platform tags  (Windows / Linux)   → parsed from starter message content
  - Price tag      (Under X€ / Free)   → based on Steam regular price, fallback to lowest
  - Promo tags     (Promotion / Historical Low) → only applied when an active deal exists

Schedule (called from main.py):
  - Full pass: every 8 hours
  - Platform tags are re-parsed every pass but only written if something changed

On API failure / game not found:
  - Strip ALL managed tags from the thread and log a warning

On no active deal:
  - Keep platform tags + base price tag (Steam or lowest regular price)
  - Strip Promotion / Historical Low tags
"""

import asyncio
import re
import aiohttp
import discord
from config import FORUM_CHANNEL_ID, ITAD_KEY, TAG_IDS
from logger import setup_logger
from game_cache import get_cached_game, cache_game
from game_resolver import extract_itad_slug, resolve_thread

log = setup_logger("auto_tag")

BATCH_SIZE = 20


# ---------------------------------------------------------------------------
# Platform parsing
# ---------------------------------------------------------------------------

_SUPPORTED     = re.compile(r'[\u2714\u2705\u26a0]')  # ✔ ✅ ⚠
_NOT_SUPPORTED = re.compile(r'[\u274c]')               # ❌


def _find_platform_status(content: str, platform: str) -> str | None:
    """
    Scan content for a platform label and return 'supported', 'unsupported', or None.
    Handles any prefix: ##, -, •, spaces, etc.
    """
    pattern = re.compile(
        r'[-#•*\s]*' + re.escape(platform) + r'\s*:\s*(.{1,10})',
        re.IGNORECASE
    )
    match = pattern.search(content)
    if not match:
        return None
    snippet = match.group(1)
    if _SUPPORTED.search(snippet):
        return 'supported'
    if _NOT_SUPPORTED.search(snippet):
        return 'unsupported'
    return None


def parse_platform_support(content: str) -> dict:
    """
    Parse starter message for Windows / Linux support indicators.

    Returns:
        {"windows": bool, "linux": bool}
    """
    result = {"windows": False, "linux": False}
    if not content:
        return result

    win_status   = _find_platform_status(content, "Windows")
    linux_status = _find_platform_status(content, "Linux")

    if win_status:
        result["windows"] = (win_status == 'supported')
    if linux_status:
        result["linux"] = (linux_status == 'supported')

    return result


# ---------------------------------------------------------------------------
# ITAD price fetching
# ---------------------------------------------------------------------------

async def _fetch_itad_prices_batch(game_ids: list) -> list | None:
    """Fetch current prices for a batch of game IDs. Returns list or None."""
    url = "https://api.isthereanydeal.com/games/prices/v3"
    async with aiohttp.ClientSession() as session:
        async with session.post(
            url,
            params={"key": ITAD_KEY, "country": "PT"},
            json=game_ids,
            timeout=aiohttp.ClientTimeout(total=15)
        ) as resp:
            return await resp.json() if resp.status == 200 else None


# ---------------------------------------------------------------------------
# Tag calculation
# ---------------------------------------------------------------------------

_PRICE_THRESHOLDS = [5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70, 80]


def get_price_tag_id(price: float) -> int | None:
    """
    Return the correct price tag ID for a given price.

    €0.00       → Free tag
    €0.01–€4.99 → Under 5€
    €5.00–€9.99 → Under 10€
    ...
    > €80       → No price tag
    """
    if price == 0:
        return TAG_IDS["Free"]
    for threshold in _PRICE_THRESHOLDS:
        if price < threshold:
            return TAG_IDS.get(f"Under {threshold}€")
    return None


def get_base_price(game_data: dict) -> float | None:
    """
    Determine the base (non-sale) price for a game.

    Priority:
      1. Steam's regular price
      2. Lowest regular price across all stores
      3. None if no price data
    """
    deals = game_data.get("deals", [])
    if not deals:
        return None

    for deal in deals:
        shop      = deal.get("shop", {})
        shop_name = shop.get("name", "") if isinstance(shop, dict) else ""
        if "steam" in shop_name.lower():
            regular = deal.get("regular", {}).get("amount")
            if regular is not None:
                return regular

    regular_prices = [
        d.get("regular", {}).get("amount")
        for d in deals
        if d.get("regular", {}).get("amount") is not None
    ]
    return min(regular_prices) if regular_prices else None


def calculate_tags(game_data: dict) -> list[int]:
    """
    Calculate the full set of price/promo tag IDs for a game.

    Platform tags are handled separately in apply_tags_to_thread().

    Logic:
      - Active deal exists  → price tag (deal price) + Promotion (if ≥50%) + Historical Low (if applicable)
      - No active deal      → price tag (base/regular price only), no promo tags
      - Cannot determine price → empty list (caller strips all managed tags)
    """
    tags  = []
    deals = game_data.get("deals", [])

    if deals:
        best     = min(deals, key=lambda x: x.get("price", {}).get("amount", float("inf")))
        price    = best.get("price",   {}).get("amount", 0)
        regular  = best.get("regular", {}).get("amount", 0)
        discount = best.get("cut", 0)

        # Skip permanently free games
        if price == 0 and regular == 0:
            return []

        price_tag = get_price_tag_id(price)
        if price_tag:
            tags.append(price_tag)

        if discount >= 50:
            tags.append(TAG_IDS["Promotion"])

        hl = game_data.get("historyLow", {}).get("all", {})
        if hl and hl.get("amount") is not None and price <= hl["amount"]:
            tags.append(TAG_IDS["Historical Low"])

    else:
        base_price = get_base_price(game_data)
        if base_price is None:
            return []
        price_tag = get_price_tag_id(base_price)
        if price_tag:
            tags.append(price_tag)

    return tags


# ---------------------------------------------------------------------------
# Tag application
# ---------------------------------------------------------------------------

_MANAGED_TAG_IDS = set(TAG_IDS.values())


async def apply_tags_to_thread(thread, channel, price_promo_tag_ids: list[int], platform_support: dict) -> bool:
    """
    Apply the final computed tag set to a thread.

    Combines price/promo tags with platform tags.
    Only edits the thread if the tag set has actually changed.

    Returns True if tags were changed, False if already correct.
    """
    target_tag_ids = set(price_promo_tag_ids)

    if platform_support["windows"]:
        target_tag_ids.add(TAG_IDS["Windows"])
    if platform_support["linux"]:
        target_tag_ids.add(TAG_IDS["Linux"])

    current_managed = {t.id for t in (thread.applied_tags or []) if t.id in _MANAGED_TAG_IDS}

    if current_managed == target_tag_ids:
        log.info(f"  ✓ Tags already correct, skipping")
        return False

    tag_objects = [t for t in channel.available_tags if t.id in target_tag_ids]

    if thread.archived:
        log.info(f"  📂 Unarchiving thread to apply tags...")
        await thread.edit(archived=False)
        await asyncio.sleep(0.5)

    await thread.edit(applied_tags=tag_objects)
    log.info(f"  ✅ Tags updated → {[t.name for t in tag_objects]}")
    return True


async def strip_all_tags(thread, channel):
    """Remove all managed tags from a thread (used on API failure or no match)."""
    current_managed = {t.id for t in (thread.applied_tags or []) if t.id in _MANAGED_TAG_IDS}
    if not current_managed:
        log.info(f"  ✓ No managed tags to strip")
        return

    unmanaged_tags = [t for t in (thread.applied_tags or []) if t.id not in _MANAGED_TAG_IDS]

    if thread.archived:
        await thread.edit(archived=False)
        await asyncio.sleep(0.5)

    await thread.edit(applied_tags=unmanaged_tags)
    log.warning(f"  ⚠️ All managed tags stripped (API failure or game not found)")


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

async def update_all_tags(client, channel):
    """
    Full tag update pass — called every 8 hours from main.py.

    Steps:
      1. Collect all threads (active + archived)
      2. Resolve game ID for each thread via game_resolver (cache-first)
      3. Batch fetch prices from ITAD
      4. Apply tags (platform + price + promo) to each thread
    """
    # ── Gather all threads ────────────────────────────────────────────────
    threads = list(channel.threads)
    log.info("Fetching archived threads...")
    try:
        async for archived_thread in channel.archived_threads(limit=None):
            threads.append(archived_thread)
    except Exception as e:
        log.warning(f"Error fetching archived threads: {e}")

    log.info(f"Processing {len(threads)} total threads (active + archived)\n")

    # ── Resolve game IDs via game_resolver ────────────────────────────────
    thread_map   = {}
    cache_hits   = 0
    cache_misses = 0

    for i, thread in enumerate(threads, 1):
        log.info(f"[{i}/{len(threads)}] Resolving: {thread.name}")

        try:
            # Parse platform support from starter message regardless of cache
            starter_msg      = await thread.fetch_message(thread.id)
            platform_support = parse_platform_support(starter_msg.content)

            is_cached = get_cached_game(thread.id) is not None
            if is_cached:
                cache_hits += 1
            else:
                cache_misses += 1

            result = await resolve_thread(thread)
            if not result:
                log.warning(f"  ⚠️ Could not resolve — stripping tags")
                await strip_all_tags(thread, channel)
                continue

            log.info(f"  ✓ Resolved: {result['game_title']}")
            thread_map[thread.id] = {
                "thread":           thread,
                "game_id":          result["game_id"],
                "title":            result["game_title"],
                "platform_support": platform_support,
            }

            if not is_cached:
                await asyncio.sleep(0.3)

        except Exception as e:
            log.error(f"  ❌ Error resolving {thread.name}: {e}", exc_info=True)

    total_cache = cache_hits + cache_misses
    if total_cache > 0:
        log.info(f"\n📊 Cache: {cache_hits} hits, {cache_misses} misses ({cache_hits / total_cache * 100:.1f}% hit rate)\n")

    # ── Batch fetch prices ────────────────────────────────────────────────
    game_ids = [data["game_id"] for data in thread_map.values()]
    log.info(f"Fetching prices for {len(game_ids)} games in batches of {BATCH_SIZE}...")

    all_prices = []
    for batch_start in range(0, len(game_ids), BATCH_SIZE):
        batch         = game_ids[batch_start:batch_start + BATCH_SIZE]
        batch_num     = batch_start // BATCH_SIZE + 1
        total_batches = (len(game_ids) - 1) // BATCH_SIZE + 1 if game_ids else 1
        log.info(f"  Batch {batch_num}/{total_batches}: {len(batch)} games")
        prices = await _fetch_itad_prices_batch(batch)
        if prices:
            all_prices.extend(prices)
        await asyncio.sleep(0.5)

    price_lookup = {p["id"]: p for p in all_prices}
    log.info(f"✓ Got prices for {len(price_lookup)} games\n")

    # ── Apply tags ────────────────────────────────────────────────────────
    updated = 0
    skipped = 0
    errors  = 0

    for thread_id, data in thread_map.items():
        thread           = data["thread"]
        game_id          = data["game_id"]
        platform_support = data["platform_support"]

        log.info(f"Tagging: {data['title']}")

        try:
            game_data = price_lookup.get(game_id)

            if not game_data:
                log.warning(f"  ⚠️ No price data returned by API — stripping tags")
                await strip_all_tags(thread, channel)
                errors += 1
                continue

            price_promo_tags = calculate_tags(game_data)
            changed = await apply_tags_to_thread(thread, channel, price_promo_tags, platform_support)

            if changed:
                updated += 1
            else:
                skipped += 1

        except Exception as e:
            log.error(f"  ❌ Error tagging {data['title']}: {e}", exc_info=True)
            errors += 1

    log.info(f"\n{'='*50}")
    log.info(f"📊 TAG UPDATE SUMMARY")
    log.info(f"{'='*50}")
    log.info(f"✅ Updated:  {updated}")
    log.info(f"⭐ Skipped:  {skipped}")
    log.info(f"❌ Errors:   {errors}")
    log.info(f"🔍 Total:    {len(threads)}")
    log.info(f"💾 Cache:    {cache_hits} hits, {cache_misses} misses")
    log.info(f"{'='*50}")
