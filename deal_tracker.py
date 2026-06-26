"""
deal_tracker.py - Polls ITAD for active deals and determines what's new.

Responsibilities:
  - Fetch all threads from the forum
  - Resolve each thread's game ID via game_resolver (cache-first)
  - Batch fetch current prices from ITAD
  - Compare against deal history to determine which deals are genuinely new
  - Return a structured dict of new deals for deal_notifier and subscriber_notifier to consume

A deal is considered new when:
  - It has never been seen before (first time), OR
  - The bucketed price or discount changed from what was last recorded, OR
  - The previous deal expired and a new one appeared

Price bucketing (€0.50 rounding) prevents ±€0.01 ITAD currency noise from
triggering duplicate notifications.

Hard floor: deals below 50% discount are skipped unless Free or Historical Low.

History is stored in data/deal_history.json — one file, shared by both notifiers.
"""

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from itad_api import fetch_prices_batch
from game_cache import get_cached_game
from game_resolver import resolve_thread
from logger import setup_logger

log = setup_logger("deal_tracker")

DATA_DIR          = Path("data")
DATA_DIR.mkdir(exist_ok=True)
DEAL_HISTORY_FILE = DATA_DIR / "deal_history.json"

BATCH_SIZE = 20
PRICE_BUCKET_SIZE = 0.50
DISCOUNT_NOISE_TOLERANCE = 1
MIN_NOTIFY_DISCOUNT = 50


# ---------------------------------------------------------------------------
# JSON helpers (imported by subscriber_notifier and old_deal_remover)
# ---------------------------------------------------------------------------

def load_json(filepath: Path) -> dict:
    if filepath.exists():
        try:
            with open(filepath, "r") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_json(filepath: Path, data: dict):
    try:
        with open(filepath, "w") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        log.error(f"Error saving {filepath}: {e}")


# ---------------------------------------------------------------------------
# Expiry helper (imported by old_deal_remover)
# ---------------------------------------------------------------------------

def is_expired(expiry_str: str | None) -> bool:
    """Return True if expiry_str is in the past. Returns False if None/unparseable."""
    if not expiry_str:
        return False
    try:
        dt = datetime.fromisoformat(expiry_str.replace("Z", "+00:00"))
        return datetime.now(timezone.utc) > dt
    except Exception:
        return False


# ---------------------------------------------------------------------------
# ITAD price fetching
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Price bucketing — absorbs ±€0.01 currency rounding noise from ITAD
# ---------------------------------------------------------------------------

def _bucket_price(price: float) -> float:
    """
    Round price to nearest €0.50 bucket.

    Prevents minor ITAD price fluctuations (e.g. €8.99 vs €9.00) from
    being treated as a new deal and triggering duplicate notifications.
    Examples: €8.98 → €9.00, €4.74 → €4.50, €0.00 → €0.00
    """
    if price == 0:
        return 0.0
    return round(round(price / PRICE_BUCKET_SIZE) * PRICE_BUCKET_SIZE, 2)


def is_deal_historical_low(game_data: dict, price: float) -> bool:
    """Return True when the given price is at or below ITAD's historical low."""
    hl = game_data.get("historyLow", {}).get("all", {})
    return bool(hl and hl.get("amount") is not None and price <= hl["amount"])


def get_best_current_deal(game_data: dict) -> dict | None:
    """
    Return the best real active deal from ITAD data.

    ITAD price responses can include regular store prices. Those are useful for
    base price tags, but they should not trigger promo notifications or keep a
    thread open as an active deal.
    """
    active_deals = []
    for deal in game_data.get("deals", []) or []:
        price = deal.get("price", {}).get("amount")
        regular = deal.get("regular", {}).get("amount")
        discount = deal.get("cut", 0) or 0

        if price is None:
            continue

        if regular == 0 and price == 0:
            continue

        if price == 0 or discount > 0 or (regular is not None and price < regular):
            active_deals.append(deal)

    if not active_deals:
        return None

    return min(active_deals, key=lambda x: x.get("price", {}).get("amount", float("inf")))


def deal_qualifies_for_notification(game_data: dict, deal: dict) -> bool:
    """Apply the bot's hard floor: 50%+, free promo, or historical low."""
    price = deal.get("price", {}).get("amount", 0)
    regular = deal.get("regular", {}).get("amount", 0)
    discount = deal.get("cut", 0) or 0

    if price == 0 and regular == 0:
        return False

    is_free = price == 0 and regular > 0
    return is_free or is_deal_historical_low(game_data, price) or discount >= MIN_NOTIFY_DISCOUNT


def is_materially_better(current: dict, new_price: float, new_discount: int) -> bool:
    """Compare deals while ignoring cent-level price and 1% discount noise."""
    current_price = current.get("price", float("inf"))
    current_discount = current.get("discount", 0) or 0

    return (
        _bucket_price(new_price) < _bucket_price(current_price)
        or new_discount > current_discount + DISCOUNT_NOISE_TOLERANCE
    )


# ---------------------------------------------------------------------------
# Deal comparison — is this genuinely a new deal?
# ---------------------------------------------------------------------------

def is_new_deal(thread_key: str, price: float, discount: int,
                expiry: str | None, history: dict) -> tuple[bool, str]:
    """
    Decide whether a deal should be treated as new and trigger notifications.

    A deal is new when:
      1. Thread has never been seen before
      2. Bucketed price or discount changed from last recorded values
      3. Previous deal expired and a new one appeared

    Returns:
        (should_fire: bool, reason: str)
    """
    bucketed_price = _bucket_price(price)

    if thread_key not in history:
        return True, "first time seeing this thread"

    prev          = history[thread_key]
    prev_price    = prev.get("price")
    prev_bucketed = _bucket_price(prev_price) if prev_price is not None else None
    prev_discount = prev.get("discount")
    prev_expiry   = prev.get("expiry")

    price_changed = bucketed_price != prev_bucketed
    discount_changed = (
        prev_discount is None
        or abs(discount - prev_discount) > DISCOUNT_NOISE_TOLERANCE
    )

    if price_changed or discount_changed:
        better_discount = (
            prev_discount is not None
            and discount > prev_discount + DISCOUNT_NOISE_TOLERANCE
        )
        if is_expired(prev_expiry) or prev_bucketed is None or bucketed_price < prev_bucketed or better_discount:
            return True, f"deal changed (€{prev_price}/-{prev_discount}% → €{price}/-{discount}%)"
        return False, f"deal changed but previous still active and not better (€{price}/-{discount}%)"

    if is_expired(prev_expiry):
        return True, f"same deal re-appeared after previous expired (€{price}/-{discount}%)"

    return False, f"same deal still active, no change (€{price}/-{discount}%)"


def record_deal(thread_key: str, game_id: str, game_title: str,
                shop: str, price: float, discount: int,
                expiry: str | None, history: dict) -> dict:
    """Write a deal into the history dict. Call immediately after deciding a deal is new."""
    history[thread_key] = {
        "game_id":    game_id,
        "game_title": game_title,
        "shop":       shop,
        "price":      price,
        "discount":   discount,
        "expiry":     expiry,
        "last_seen":  datetime.now(timezone.utc).isoformat(),
    }
    return history


def record_deals_seen(new_deals: dict):
    """Persist deal history after the notification pipeline has run."""
    if not new_deals:
        return

    history = load_json(DEAL_HISTORY_FILE)
    for thread_key, deal in new_deals.items():
        history = record_deal(
            thread_key,
            deal["game_id"],
            deal["game_title"],
            deal["shop"],
            deal["price"],
            deal["discount"],
            deal.get("expiry"),
            history,
        )
    save_json(DEAL_HISTORY_FILE, history)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

async def check_for_new_deals(forum) -> dict:
    """
    Poll ITAD for all threads and return a dict of new deals.

    Called from main.py every 15 minutes. The returned dict is consumed
    directly by deal_notifier.py and subscriber_notifier.py.

    Hard floor: deals below 50% discount are skipped unless Free or Historical Low.

    Returns:
        Dict keyed by thread_id (str) → deal info dict. Empty if nothing new.
    """
    history = load_json(DEAL_HISTORY_FILE)

    # ── Gather all threads ────────────────────────────────────────────────
    threads = list(forum.threads)
    log.info("Fetching archived threads...")
    try:
        async for archived_thread in forum.archived_threads(limit=None):
            threads.append(archived_thread)
    except Exception as e:
        log.warning(f"Error fetching archived threads: {e}")

    log.info(f"Checking {len(threads)} total threads (active + archived)\n")

    # ── Resolve game IDs via game_resolver ────────────────────────────────
    thread_map   = {}
    cache_hits   = 0
    cache_misses = 0

    for i, thread in enumerate(threads, 1):
        log.info(f"[{i}/{len(threads)}] Resolving: {thread.name}")

        is_cached = get_cached_game(thread.id) is not None
        if is_cached:
            cache_hits += 1
        else:
            cache_misses += 1

        try:
            result = await resolve_thread(thread)
        except Exception as e:
            log.error(f"  ❌ Exception resolving {thread.name}: {e}", exc_info=True)
            result = None
        if result:
            thread_map[thread.id] = {
                "thread":     thread,
                "game_id":    result["game_id"],
                "game_title": result["game_title"],
            }
        else:
            log.warning(f"  ⚠️ Could not resolve: {thread.name}")

        if not is_cached:
            await asyncio.sleep(0.3)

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
        prices = await fetch_prices_batch(batch)
        if prices:
            all_prices.extend(prices)
        await asyncio.sleep(0.5)

    price_lookup = {p["id"]: p for p in all_prices}
    log.info(f"✓ Got prices for {len(price_lookup)} games\n")

    # ── Determine new deals ───────────────────────────────────────────────
    new_deals = {}

    for thread_id, data in thread_map.items():
        thread     = data["thread"]
        game_id    = data["game_id"]
        game_title = data["game_title"]
        thread_key = str(thread_id)

        game_data = price_lookup.get(game_id)
        if not game_data:
            log.warning(f"  ⚠️ No price data for {game_title}")
            continue

        best = get_best_current_deal(game_data)
        if not best:
            log.info(f"  ℹ️ No active deals for {game_title}")
            continue

        price    = best.get("price",   {}).get("amount", 0)
        regular  = best.get("regular", {}).get("amount", 0)
        discount = best.get("cut", 0)
        shop     = best.get("shop", {}).get("name", "Unknown") if isinstance(best.get("shop"), dict) else "Unknown"
        expiry   = best.get("expiry")

        # Skip permanently free games
        if price == 0 and regular == 0:
            log.info(f"  🎮 {game_title} is permanently free — skipping")
            continue

        is_free           = (price == 0 and regular > 0)
        is_historical_low = is_deal_historical_low(game_data, price)

        # ── Hard floor: 50% minimum discount ─────────────────────────────
        if not deal_qualifies_for_notification(game_data, best):
            log.info(f"  ⏭️ {game_title}: -{discount}% is below 50% hard floor — skipping")
            continue

        log.info(f"  💰 {game_title}: €{price:.2f} (-{discount}%) at {shop}"
                 f"{' 🔥HL' if is_historical_low else ''}"
                 f"{' 🎁FREE' if is_free else ''}")

        # ── Dedup check ───────────────────────────────────────────────────
        fire, reason = is_new_deal(thread_key, price, discount, expiry, history)
        log.info(f"  {'✅ New deal' if fire else '⏭️ Skipping'}: {reason}")

        if not fire:
            continue

        thread_url = f"https://discord.com/channels/{thread.guild.id}/{thread_id}"

        new_deals[thread_key] = {
            "thread":            thread,
            "game_id":           game_id,
            "game_title":        game_title,
            "shop":              shop,
            "price":             price,
            "regular":           regular,
            "discount":          discount,
            "expiry":            expiry,
            "is_free":           is_free,
            "is_historical_low": is_historical_low,
            "thread_url":        thread_url,
            "game_data":         game_data,
        }

    log.info(f"\n📊 Deal check complete — {len(new_deals)} new deal(s) found\n")
    return new_deals
