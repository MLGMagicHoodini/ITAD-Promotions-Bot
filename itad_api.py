"""
itad_api.py - Shared ITAD API helpers used across the bot.

Centralises all HTTP calls to isthereanydeal.com so that error handling,
timeout tuning, and rate-limit logic only need to be maintained in one place.

Previously, _fetch_itad_prices_batch was duplicated in both deal_tracker.py
and auto_tag.py, and _search_itad in game_resolver.py had no error handling.
All three are unified here.

Exports:
    fetch_prices_batch(game_ids)      → list | None
    search_game(title, results=5)     → list | None
"""

import aiohttp
from config import ITAD_KEY
from logger import setup_logger

log = setup_logger("itad_api")

_COUNTRY = "PT"


async def fetch_prices_batch(game_ids: list) -> list | None:
    """
    Batch-fetch current prices for a list of ITAD game IDs.

    Args:
        game_ids: List of ITAD game ID strings.

    Returns:
        List of price dicts (one per game), or None on any failure.
    """
    if not game_ids:
        return []

    url = "https://api.isthereanydeal.com/games/prices/v3"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                url,
                params={"key": ITAD_KEY, "country": _COUNTRY},
                json=game_ids,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status == 200:
                    return await resp.json()
                log.warning(f"ITAD prices API returned HTTP {resp.status} for {len(game_ids)} game(s)")
                return None
    except aiohttp.ClientError as e:
        log.error(f"Network error fetching ITAD prices: {e}")
        return None
    except Exception as e:
        log.error(f"Unexpected error fetching ITAD prices: {e}", exc_info=True)
        return None


async def search_game(title: str, results: int = 5) -> list | None:
    """
    Search ITAD for a game by title.

    Args:
        title:   Search string (game title or slug converted to title).
        results: Max number of candidates to return (default 5).

    Returns:
        List of search result dicts, or None on any failure.
    """
    url = "https://api.isthereanydeal.com/games/search/v1"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                url,
                params={"key": ITAD_KEY, "title": title, "results": results},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    return await resp.json()
                log.warning(f"ITAD search API returned HTTP {resp.status} for '{title}'")
                return None
    except aiohttp.ClientError as e:
        log.error(f"Network error searching ITAD for '{title}': {e}")
        return None
    except Exception as e:
        log.error(f"Unexpected error searching ITAD for '{title}': {e}", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Lookup + store links (used by /gamepost Auto-Fill)
# ---------------------------------------------------------------------------

# ITAD shop name (lower-case) → STORE_SERVICES key used by the game embed.
# Steam is handled separately; resellers (Fanatical, GMG, ...) are left out on
# purpose. Edit this table to add/remove stores.
SHOP_KEYS: dict[str, str] = {
    "gog":                 "gog",
    "epic game store":     "epic",
    "epic games store":    "epic",
    "humble store":        "humble",
    "microsoft store":     "microsoft",
    "xbox store":          "microsoft",
    "ubisoft store":       "ubisoft",
    "ubisoft connect":     "ubisoft",
    "ea app":              "ea",
    "origin":              "ea",
    "battle.net":          "battlenet",
    "itch.io":             "itch",
    "playstation store":   "playstation",
    "nintendo eshop":      "nintendo",
}


async def lookup_by_steam_appid(app_id: str) -> dict | None:
    """Find the ITAD game ({id, slug, title, ...}) for a Steam App ID, or None."""
    url = "https://api.isthereanydeal.com/games/lookup/v1"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                url,
                params={"key": ITAD_KEY, "appid": app_id},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status != 200:
                    log.warning(f"ITAD lookup HTTP {resp.status} for appid {app_id}")
                    return None
                data = await resp.json()
        return data.get("game") if data.get("found") else None
    except Exception as e:
        log.warning(f"ITAD lookup failed for appid {app_id}: {e}")
        return None


async def fetch_store_links(game_id: str) -> dict[str, str]:
    """
    Current store links for a game, from ITAD's price list.
    Returns {store_key: url} for the stores in SHOP_KEYS (e.g. {"epic": "https://..."}).
    Only stores that currently list the game appear. Empty dict on any failure.
    """
    prices = await fetch_prices_batch([game_id])
    if not prices:
        return {}
    entry = next((p for p in prices if p.get("id") == game_id), prices[0])
    links: dict[str, str] = {}
    for deal in entry.get("deals", []):
        shop = deal.get("shop")
        name = (shop.get("name", "") if isinstance(shop, dict) else "").lower().strip()
        key  = SHOP_KEYS.get(name)
        url  = deal.get("url") or ""
        if key and url.startswith("http") and key not in links:
            links[key] = url
    return links
