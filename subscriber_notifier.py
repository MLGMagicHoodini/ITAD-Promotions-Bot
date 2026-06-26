"""
subscriber_notifier.py - Posts deal alerts directly inside game threads.

Responsibilities:
  - Receive new deals from deal_tracker.check_for_new_deals()
  - Filter deals using the tier system to determine notification style
  - Remove any existing deal message via old_deal_remover before posting
  - Post an @everyone embed inside the thread
  - Track the posted message in deal_messages.json for old_deal_remover

Note: deal_tracker already enforces a 50% minimum discount hard floor
(except Free and Historical Low which always pass through). The tier system
here determines the emoji/colour/label only — not whether to post.

Tier system (configured in config.py):
  Free  🎁 — Always notify (bypasses discount floor)
  Tier 1 🔥 — discount >= TIER1_MIN_DISCOUNT, OR price <= TIER1_MAX_PRICE, OR historical low
  Tier 2 ⭐ — (discount >= TIER2_MIN_DISCOUNT AND price <= TIER2_MAX_PRICE)
               OR (discount >= TIER2_ALT_DISCOUNT AND price <= TIER2_ALT_MAX_PRICE)
  Tier 3 💎 — price <= TIER3_MAX_PRICE
  Default ✅ — Any deal that passed the 50% hard floor but meets no specific tier
"""

import asyncio
import discord
from datetime import datetime, timezone
from pathlib import Path
from config import (
    TIER1_MIN_DISCOUNT, TIER1_MAX_PRICE, TIER1_ALWAYS_HISTORICAL_LOW,
    TIER2_MIN_DISCOUNT, TIER2_MAX_PRICE, TIER2_ALT_DISCOUNT, TIER2_ALT_MAX_PRICE,
    TIER3_MAX_PRICE
)
from old_deal_remover import remove_deal_for_thread, is_better_deal
from deal_tracker import load_json, save_json, is_expired
from logger import setup_logger

log = setup_logger("subscriber_notifier")

DATA_DIR      = Path("data")
MESSAGES_FILE = DATA_DIR / "deal_messages.json"


# ---------------------------------------------------------------------------
# Tier qualification
# ---------------------------------------------------------------------------

def get_deal_tier(price: float, discount: int,
                  is_historical_low: bool,
                  is_free: bool) -> tuple[str, str]:
    """
    Determine the display tier of a deal.

    All deals reaching this function have already passed deal_tracker's
    50% hard floor (except Free and Historical Low). Returns a tier label
    and emoji for display purposes.

    Returns:
        (tier_label, emoji) — always returns something, never None
    """
    if is_free:
        return "free", "🎁"

    if (is_historical_low and TIER1_ALWAYS_HISTORICAL_LOW) \
            or discount >= TIER1_MIN_DISCOUNT \
            or price <= TIER1_MAX_PRICE:
        return "tier1", "🔥"

    if (discount >= TIER2_MIN_DISCOUNT and price <= TIER2_MAX_PRICE) \
            or (discount >= TIER2_ALT_DISCOUNT and price <= TIER2_ALT_MAX_PRICE):
        return "tier2", "⭐"

    if price <= TIER3_MAX_PRICE:
        return "tier3", "💎"

    # Passed the 50% floor but no specific tier — still worth posting
    return "default", "✅"


# ---------------------------------------------------------------------------
# Embed builder
# ---------------------------------------------------------------------------

def format_discord_timestamp(expiry_str: str) -> str | None:
    """Convert an ISO expiry string to a Discord relative timestamp."""
    if not expiry_str:
        return None
    try:
        dt = datetime.fromisoformat(expiry_str.replace("Z", "+00:00"))
        return f"<t:{int(dt.timestamp())}:R>"
    except Exception:
        return None


def build_deal_embed(deal: dict, tier_emoji: str) -> discord.Embed:
    """Build the deal alert embed for posting inside a thread."""
    is_free           = deal["is_free"]
    is_historical_low = deal["is_historical_low"]
    price             = deal["price"]
    regular           = deal["regular"]
    discount          = deal["discount"]
    shop              = deal["shop"]
    expiry            = deal.get("expiry")

    if is_free:
        color = 0x00FF00
    elif is_historical_low:
        color = 0xFF4500
    elif discount >= 75:
        color = 0xFF0000
    elif tier_emoji == "💎":
        color = 0x9B59B6
    else:
        color = 0x0099FF

    embed = discord.Embed(title=f"{tier_emoji} Deal Alert!", color=color)

    price_text = "**FREE!** 🎉" if is_free else f"~~€{regular:.2f}~~ → **€{price:.2f}**"
    embed.add_field(name="💰 Price",    value=price_text,          inline=True)
    embed.add_field(name="📊 Discount", value=f"**-{discount}%**", inline=True)
    embed.add_field(name="🏪 Store",    value=shop,                inline=True)

    badges = []
    if is_historical_low: badges.append("🔥 Historical Low")
    if is_free:           badges.append("🎁 Limited Time Free")
    if badges:
        embed.add_field(name="✨ Special", value=" • ".join(badges), inline=False)

    if expiry:
        ts = format_discord_timestamp(expiry)
        if ts:
            embed.add_field(name="⏰ Ends", value=ts, inline=False)

    return embed


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

async def notify_subscribers(new_deals: dict):
    """
    Post deal alerts inside threads for all new deals.

    Called from main.py after deal_tracker.check_for_new_deals() returns.
    All deals in new_deals have already passed the 50% hard floor in
    deal_tracker — no additional discount filtering needed here.

    Args:
        new_deals: Dict returned by deal_tracker.check_for_new_deals()
                   keyed by thread_id (str) → deal info dict
    """
    if not new_deals:
        log.info("📭 No new deals to notify subscribers about")
        return

    deal_messages = load_json(MESSAGES_FILE)

    notified = 0
    skipped  = 0
    errors   = 0

    for thread_key, deal in new_deals.items():
        thread            = deal["thread"]
        game_title        = deal["game_title"]
        price             = deal["price"]
        discount          = deal["discount"]
        is_free           = deal["is_free"]
        is_historical_low = deal["is_historical_low"]
        expiry            = deal.get("expiry")
        shop              = deal["shop"]

        log.info(f"Processing: {game_title} — €{price:.2f} (-{discount}%) at {shop}")

        tier, tier_emoji = get_deal_tier(price, discount, is_historical_low, is_free)
        log.info(f"  📊 Tier: {tier} {tier_emoji}")

        # ── Better deal check ─────────────────────────────────────────────
        existing = deal_messages.get(thread_key)
        existing_expired = bool(existing and is_expired(existing.get("expiry")))
        if existing and not existing_expired and not is_better_deal(existing, price, discount):
            log.info(f"  ⏭️ Existing deal is equal or better — skipping")
            skipped += 1
            continue

        try:
            # Remove old deal message first
            if existing:
                log.info(f"  🗑️ Removing previous deal message before posting new one")
                reason = "expired" if existing_expired else "superseded"
                await remove_deal_for_thread(thread, reason=reason)
                deal_messages.pop(thread_key, None)  # Keep local dict in sync with file

            # Unarchive thread if needed
            if thread.archived:
                log.info(f"  📂 Unarchiving thread...")
                await thread.edit(archived=False)
                await asyncio.sleep(0.5)

            embed   = build_deal_embed(deal, tier_emoji)
            message = await thread.send(content="@everyone", embed=embed)
            notified += 1
            log.info(f"  ✅ Posted deal alert to thread")

            # Track message for old_deal_remover
            deal_messages[thread_key] = {
                "message_id": message.id,
                "game_id":    deal["game_id"],
                "game_title": game_title,
                "shop":       shop,
                "price":      price,
                "discount":   discount,
                "expiry":     expiry,
                "posted_at":  datetime.now(timezone.utc).isoformat(),
            }
            save_json(MESSAGES_FILE, deal_messages)

        except discord.Forbidden:
            log.error(f"  ❌ No permission to post in {thread.name}")
            errors += 1
        except Exception as e:
            log.error(f"  ❌ Failed to post deal in {thread.name}: {e}", exc_info=True)
            errors += 1

        await asyncio.sleep(0.5)

    log.info(f"\n{'='*50}")
    log.info(f"📊 SUBSCRIBER NOTIFIER SUMMARY")
    log.info(f"{'='*50}")
    log.info(f"✅ Notified: {notified}")
    log.info(f"⏭️ Skipped:  {skipped}")
    log.info(f"❌ Errors:   {errors}")
    log.info(f"🔍 Total:    {len(new_deals)}")
    log.info(f"{'='*50}")
