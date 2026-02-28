"""
deal_notifier.py - Posts deal alerts to the notification channel.

Responsibilities:
  - Receive new deals from deal_tracker.check_for_new_deals()
  - Determine display tier for each deal (emoji/colour)
  - Post one header message (with role ping) followed by batched embeds
  - Crosspost messages if the channel is an Announcement channel

Note: deal_tracker already enforces a 50% minimum discount hard floor
(except Free and Historical Low). No additional discount filtering needed here.

Message structure:
  1. Header message — role ping + date/time  (crossposted if Announcement)
  2. Batched embed messages (up to 10 embeds per message, Discord limit)
     Each embed links back to the game's thread.
"""

import asyncio
import discord
from datetime import datetime
from config import (
    NOTIFICATION_CHANNEL_ID, NOTIFICATION_ROLE_ID,
    TIER1_MIN_DISCOUNT, TIER1_MAX_PRICE, TIER1_ALWAYS_HISTORICAL_LOW,
    TIER2_MIN_DISCOUNT, TIER2_MAX_PRICE, TIER2_ALT_DISCOUNT, TIER2_ALT_MAX_PRICE,
    TIER3_MAX_PRICE,
)
from logger import setup_logger

log = setup_logger("deal_notifier")

_MAX_EMBEDS_PER_MESSAGE = 10


# ---------------------------------------------------------------------------
# Tier qualification
# ---------------------------------------------------------------------------

def _get_deal_tier(price: float, discount: int,
                   is_historical_low: bool,
                   is_free: bool) -> tuple[str, str]:
    """
    Return (tier_label, emoji) for display purposes.

    All deals reaching this function have already passed deal_tracker's
    50% hard floor — this determines style only, not whether to post.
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

    return "default", "✅"


# ---------------------------------------------------------------------------
# Embed builder
# ---------------------------------------------------------------------------

def _format_timestamp(expiry_str: str) -> str | None:
    if not expiry_str:
        return None
    try:
        dt = datetime.fromisoformat(expiry_str.replace("Z", "+00:00"))
        return f"<t:{int(dt.timestamp())}:R>"
    except Exception:
        return None


def _build_embed(deal: dict, tier_emoji: str) -> discord.Embed:
    """Build a deal embed for the notification channel."""
    is_free           = deal["is_free"]
    is_historical_low = deal["is_historical_low"]
    price             = deal["price"]
    regular           = deal["regular"]
    discount          = deal["discount"]
    shop              = deal["shop"]
    game_title        = deal["game_title"]
    thread_url        = deal["thread_url"]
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

    embed = discord.Embed(
        title=f"{tier_emoji} {game_title}",
        url=thread_url,
        color=color,
    )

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
        ts = _format_timestamp(expiry)
        if ts:
            embed.add_field(name="⏰ Ends", value=ts, inline=False)

    return embed


# ---------------------------------------------------------------------------
# Crosspost helper
# ---------------------------------------------------------------------------

async def _try_crosspost(message: discord.Message):
    """Publish a message if the channel supports it. Silently skips if not."""
    try:
        await message.publish()
        log.info("  📣 Message crossposted")
    except discord.HTTPException as e:
        if e.code == 40033:
            log.debug("  ℹ️ Not an Announcement channel — skipping crosspost")
        else:
            log.warning(f"  ⚠️ Could not crosspost: {e}")
    except Exception as e:
        log.warning(f"  ⚠️ Unexpected crosspost error: {e}")


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

async def notify_channel(client: discord.Client, new_deals: dict):
    """
    Post qualifying new deals to the notification channel.

    Called from main.py after deal_tracker.check_for_new_deals() returns.
    All deals have already passed the 50% hard floor in deal_tracker.

    Args:
        client:    The Discord client
        new_deals: Dict returned by deal_tracker.check_for_new_deals()
    """
    if not new_deals:
        log.info("📭 No new deals to post to notification channel")
        return

    # Assign display tier to each deal
    qualifying = [
        (deal, _get_deal_tier(deal["price"], deal["discount"],
                               deal["is_historical_low"], deal["is_free"]))
        for deal in new_deals.values()
    ]

    log.info(f"📤 Posting {len(qualifying)} deal(s) to notification channel...")

    try:
        channel = await client.fetch_channel(NOTIFICATION_CHANNEL_ID)
    except Exception as e:
        log.error(f"❌ Failed to fetch notification channel: {e}")
        return

    # ── Header message with role ping ─────────────────────────────────────
    timestamp = datetime.now().strftime("%B %d, %Y at %I:%M %p")
    header    = f"🎮 **Deal Alert** • {timestamp}"
    if NOTIFICATION_ROLE_ID:
        header = f"<@&{NOTIFICATION_ROLE_ID}>\n{header}"

    try:
        header_msg = await channel.send(header)
        await _try_crosspost(header_msg)
    except Exception as e:
        log.error(f"❌ Failed to send header message: {e}")
        return

    # ── Batched embeds (max 10 per message) ───────────────────────────────
    posted = 0
    errors = 0

    for batch_start in range(0, len(qualifying), _MAX_EMBEDS_PER_MESSAGE):
        batch  = qualifying[batch_start:batch_start + _MAX_EMBEDS_PER_MESSAGE]
        embeds = []

        for deal, (tier, tier_emoji) in batch:
            try:
                embeds.append(_build_embed(deal, tier_emoji))
                posted += 1
            except Exception as e:
                log.error(f"  ❌ Failed to build embed for {deal['game_title']}: {e}")
                errors += 1

        if not embeds:
            continue

        try:
            batch_msg = await channel.send(embeds=embeds)
            await _try_crosspost(batch_msg)
            log.info(f"  ✅ Posted batch of {len(embeds)} embed(s)")
        except Exception as e:
            log.error(f"  ❌ Failed to send embed batch: {e}", exc_info=True)
            errors  += len(embeds)
            posted  -= len(embeds)

        await asyncio.sleep(1)

    log.info(f"\n{'='*50}")
    log.info(f"📊 DEAL NOTIFIER SUMMARY")
    log.info(f"{'='*50}")
    log.info(f"✅ Posted:  {posted}")
    log.info(f"❌ Errors:  {errors}")
    log.info(f"🔍 Total:   {len(new_deals)}")
    log.info(f"{'='*50}")
