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
