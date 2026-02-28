"""
game_resolver.py - Resolves Discord threads to ITAD game IDs.

Strategy (in order):
  1. Check cache (data/game_cache.json) — permanent, no expiry
  2. Extract ITAD slug from starter message link (always present)
  3. Search ITAD by slug → score candidates → pick best match
  4. Fallback: search by thread name if slug search yields nothing
  5. No match → log warning, skip thread

Slug matching uses a scoring system:
  100 = exact slug match
  95  = normalized match (ignoring punctuation, roman numerals, etc.)
  70+ = good partial match
  50+ = weak partial match (penalized if lengths differ a lot)
  <50 = rejected, fallback to title match

Exports:
  resolve_thread(thread)         → {game_id, game_title, itad_slug} | None
  resolve_all_threads(threads)   → dict[thread_id] → resolve result
"""

import re
import aiohttp
import asyncio
from config import ITAD_KEY
from game_cache import get_cached_game, cache_game
from logger import setup_logger

log = setup_logger("game_resolver")


# ---------------------------------------------------------------------------
# ITAD API
# ---------------------------------------------------------------------------

async def _search_itad(title: str) -> list | None:
    """Search ITAD for a game by title. Returns list of results or None."""
    url = "https://api.isthereanydeal.com/games/search/v1"
    async with aiohttp.ClientSession() as session:
        async with session.get(
            url,
            params={"key": ITAD_KEY, "title": title, "results": 5},
            timeout=aiohttp.ClientTimeout(total=10)
        ) as resp:
            return await resp.json() if resp.status == 200 else None


# ---------------------------------------------------------------------------
# Slug extraction
# ---------------------------------------------------------------------------

def extract_itad_slug(content: str) -> str | None:
    """Extract ITAD game slug from an isthereanydeal.com/game/ URL in message content."""
    match = re.search(r"isthereanydeal\.com/game/([^/\s)>]+)", content)
    return match.group(1) if match else None


# ---------------------------------------------------------------------------
# Slug normalization and matching
# ---------------------------------------------------------------------------

def _normalize(slug: str) -> str:
    """
    Normalize a slug for comparison.

    - Lowercased
    - Copyright/trademark symbols removed
    - Roman numerals converted to digits (viii→8, vii→7, etc.)
    - All punctuation, spaces, dashes stripped
    """
    s = slug.lower()
    s = re.sub(r'[®™©]', '', s)

    roman_map = {
        'viii': '8', 'vii': '7', 'vi': '6',
        'iv':   '4', 'ix':  '9', 'v':  '5',
        'iii':  '3', 'ii':  '2', 'x':  '10',
    }
    for roman, digit in roman_map.items():
        s = re.sub(rf'\b{roman}\b', digit, s)

    s = re.sub(r'[^\w\s]', '', s)
    s = re.sub(r'[\s\-_]+', '', s)
    return s


def _score(target: str, candidate: str) -> int:
    """
    Score how closely a candidate slug matches a target slug.

    Returns:
        100 = exact match
        95  = normalized match
        70–94 = good partial (one contains the other, similar length)
        50–69 = weak partial
        0–49  = poor match
    """
    if not target or not candidate:
        return 0

    if target.lower() == candidate.lower():
        return 100

    norm_target    = _normalize(target)
    norm_candidate = _normalize(candidate)

    if norm_target == norm_candidate:
        return 95

    if not norm_target or not norm_candidate:
        return 0

    len_t = len(norm_target)
    len_c = len(norm_candidate)
    length_ratio = min(len_t, len_c) / max(len_t, len_c)

    if norm_target in norm_candidate or norm_candidate in norm_target:
        if length_ratio >= 0.7:
            return int(80 * length_ratio)
        return int(50 * length_ratio)

    # Character overlap score
    common = sum(min(norm_target.count(ch), norm_candidate.count(ch)) for ch in set(norm_target))
    overlap = int((common / max(len_t, len_c)) * 50)
    return overlap


def _best_match(target_slug: str, candidates: list) -> dict | None:
    """
    Pick the best matching game from ITAD search results using slug scoring.

    Returns the matched game dict, or None if best score is below threshold.
    Requires score >= 70 to accept a slug-based match.
    """
    if not candidates:
        return None

    scored = []
    for candidate in candidates:
        candidate_slug = candidate.get("slug", "")
        if not candidate_slug:
            continue
        scored.append((candidate, _score(target_slug, candidate_slug)))

    if not scored:
        return None

    scored.sort(key=lambda x: x[1], reverse=True)
    best_game, best_score = scored[0]

    log.debug(f"    Best slug match: '{best_game.get('slug')}' score={best_score}")

    if best_score < 70:
        log.warning(f"    Low confidence match (score={best_score}) — rejecting")
        return None

    return best_game


# ---------------------------------------------------------------------------
# Core resolver
# ---------------------------------------------------------------------------

async def resolve_thread(thread) -> dict | None:
    """
    Resolve a single Discord thread to its ITAD game ID.

    Resolution order:
      1. Permanent cache
      2. ITAD slug from starter message → scored slug match
      3. Fallback: thread name title search → exact title match
      4. None if nothing works

    Returns:
        {"game_id": str, "game_title": str, "itad_slug": str | None}
        or None if unresolvable
    """
    # ── 1. Cache ──────────────────────────────────────────────────────────
    cached = get_cached_game(thread.id)
    if cached:
        log.info(f"  💾 Cache hit: {cached['game_title']}")
        return {
            "game_id":    cached["game_id"],
            "game_title": cached["game_title"],
            "itad_slug":  cached.get("itad_slug"),
        }

    # ── 2. Extract slug from starter message ──────────────────────────────
    try:
        starter_msg = await thread.fetch_message(thread.id)
    except Exception as e:
        log.warning(f"  ⚠️ Could not fetch starter message: {e}")
        return None

    itad_slug    = extract_itad_slug(starter_msg.content)
    search_title = itad_slug.replace("-", " ") if itad_slug else thread.name

    log.info(f"  🔍 Searching ITAD: '{search_title}'" + (f" (slug: {itad_slug})" if itad_slug else " (thread name fallback)"))

    search_results = await _search_itad(search_title)
    if not search_results:
        log.warning(f"  ⚠️ No ITAD search results for '{search_title}' — skipping")
        return None

    # ── 3. Slug-based match ───────────────────────────────────────────────
    if itad_slug:
        game = _best_match(itad_slug, search_results)
        if game:
            log.info(f"  ✓ Matched by slug: {game['title']}")
            cache_game(thread.id, game["id"], game["title"], itad_slug)
            return {"game_id": game["id"], "game_title": game["title"], "itad_slug": itad_slug}

        log.warning(f"  ⚠️ Slug match failed for '{itad_slug}' — skipping")
        return None

    # ── 4. Title fallback (no slug) ───────────────────────────────────────
    title_match = next(
        (r for r in search_results if r["title"].lower() == thread.name.lower()),
        None
    )
    if title_match:
        log.info(f"  ✓ Matched by title: {title_match['title']}")
        cache_game(thread.id, title_match["id"], title_match["title"], None)
        return {"game_id": title_match["id"], "game_title": title_match["title"], "itad_slug": None}

    log.warning(f"  ⚠️ No match found for '{thread.name}' — skipping")
    return None


# ---------------------------------------------------------------------------
# Batch resolver
# ---------------------------------------------------------------------------

async def resolve_all_threads(threads: list) -> dict:
    """
    Resolve a list of threads to their ITAD game IDs.

    Returns:
        Dict keyed by thread.id (int) →
        {
            "thread":     <discord.Thread>,
            "game_id":    str,
            "game_title": str,
            "itad_slug":  str | None,
        }
        Threads that could not be resolved are omitted.
    """
    resolved     = {}
    cache_hits   = 0
    cache_misses = 0

    for i, thread in enumerate(threads, 1):
        log.info(f"[{i}/{len(threads)}] Resolving: {thread.name}")

        # Track cache hit/miss before resolving
        is_cached = get_cached_game(thread.id) is not None
        if is_cached:
            cache_hits += 1
        else:
            cache_misses += 1

        result = await resolve_thread(thread)
        if result:
            resolved[thread.id] = {
                "thread":     thread,
                "game_id":    result["game_id"],
                "game_title": result["game_title"],
                "itad_slug":  result["itad_slug"],
            }
        else:
            log.warning(f"  ⚠️ Could not resolve: {thread.name}")

        if not is_cached:
            await asyncio.sleep(0.3)  # Rate limit only on cache misses (API calls)

    total = cache_hits + cache_misses
    if total > 0:
        log.info(f"\n📊 Resolution: {len(resolved)}/{len(threads)} resolved — "
                 f"cache {cache_hits} hits, {cache_misses} misses "
                 f"({cache_hits / total * 100:.1f}% hit rate)\n")

    return resolved
