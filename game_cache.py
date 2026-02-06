import json
from pathlib import Path
from datetime import datetime

DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)
GAME_CACHE_FILE = DATA_DIR / "game_cache.json"

def load_game_cache():
    """Load game ID cache from file"""
    if GAME_CACHE_FILE.exists():
        try:
            with open(GAME_CACHE_FILE, 'r') as f:
                return json.load(f)
        except:
            return {}
    return {}

def save_game_cache(cache):
    """Save game ID cache to file"""
    try:
        with open(GAME_CACHE_FILE, 'w') as f:
            json.dump(cache, indent=2, fp=f)
    except Exception as e:
        print(f"Error saving game cache: {e}")

def get_cached_game(thread_id: int):
    """
    Get cached game data for a thread.
    
    Returns:
        dict with game_id and game_title, or None if not cached
    """
    cache = load_game_cache()
    thread_key = str(thread_id)
    return cache.get(thread_key)

def cache_game(thread_id: int, game_id: str, game_title: str, itad_slug: str = None):
    """
    Cache game data for a thread.
    
    Args:
        thread_id: Discord thread ID
        game_id: ITAD game ID
        game_title: Game title
        itad_slug: Optional ITAD slug for reference
    """
    cache = load_game_cache()
    thread_key = str(thread_id)
    
    cache[thread_key] = {
        "game_id": game_id,
        "game_title": game_title,
        "itad_slug": itad_slug,
        "cached_at": datetime.now().isoformat()
    }
    
    save_game_cache(cache)

def clear_cache():
    """Clear entire game cache"""
    if GAME_CACHE_FILE.exists():
        GAME_CACHE_FILE.unlink()

def get_cache_stats():
    """Get statistics about the game cache"""
    cache = load_game_cache()
    return {
        "total_games": len(cache),
        "cache_file": str(GAME_CACHE_FILE),
        "exists": GAME_CACHE_FILE.exists()
    }