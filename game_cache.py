"""
game_cache.py - In-memory cache for thread → ITAD game ID mappings.

Loads game_cache.json once at import time into a module-level dict.
All reads are served from memory. Writes update memory first, then
flush to disk only when something actually changed.

Cache entries never expire — matches are permanent unless manually cleared.

Storage (data/game_cache.json):
  {
    "<thread_id>": {
      "game_id":    "itad-game-id",
      "game_title": "Game Name",
      "itad_slug":  "game-slug",
      "cached_at":  "2026-02-28T12:00:00"
    }
  }
"""

import json
from datetime import datetime
from pathlib import Path

DATA_DIR        = Path("data")
DATA_DIR.mkdir(exist_ok=True)
GAME_CACHE_FILE = DATA_DIR / "game_cache.json"


# ---------------------------------------------------------------------------
# Module-level in-memory cache — loaded once at import
# ---------------------------------------------------------------------------

def _load() -> dict:
    if GAME_CACHE_FILE.exists():
        try:
            with open(GAME_CACHE_FILE, "r") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


_cache: dict = _load()


def _flush():
    """Write the in-memory cache to disk."""
    try:
        with open(GAME_CACHE_FILE, "w") as f:
            json.dump(_cache, f, indent=2)
    except Exception as e:
        print(f"Error saving game cache: {e}")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get_cached_game(thread_id: int) -> dict | None:
    """
    Return cached game data for a thread, or None if not cached.

    Returns dict with keys: game_id, game_title, itad_slug, cached_at
    """
    return _cache.get(str(thread_id))


def cache_game(thread_id: int, game_id: str, game_title: str, itad_slug: str | None = None):
    """
    Store game data for a thread in memory and flush to disk.

    Args:
        thread_id:  Discord thread ID
        game_id:    ITAD game ID
        game_title: Game title
        itad_slug:  ITAD slug from the game's URL (optional)
    """
    _cache[str(thread_id)] = {
        "game_id":    game_id,
        "game_title": game_title,
        "itad_slug":  itad_slug,
        "cached_at":  datetime.now().isoformat(),
    }
    _flush()


def clear_cache():
    """Wipe the entire cache from memory and disk."""
    _cache.clear()
    if GAME_CACHE_FILE.exists():
        GAME_CACHE_FILE.unlink()


def get_cache_stats() -> dict:
    """Return basic stats about the current cache."""
    return {
        "total_games": len(_cache),
        "cache_file":  str(GAME_CACHE_FILE),
        "exists":      GAME_CACHE_FILE.exists(),
    }
