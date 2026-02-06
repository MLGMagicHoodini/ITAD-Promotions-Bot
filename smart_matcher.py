import re

def normalize_slug(slug: str) -> str:
    """
    Normalize a slug for comparison by removing special characters,
    extra spaces, and standardizing format.
    
    Examples:
        "the-elder-scrolls-v-skyrim" -> "elderscrollsskyrim"
        "assassins-creed-ii" -> "assassinscreed2"
        "portal-2" -> "portal2"
    """
    if not slug:
        return ""
    
    # Convert to lowercase
    normalized = slug.lower()
    
    # Remove copyright symbols and trademarks
    normalized = re.sub(r'[®™©]', '', normalized)
    
    # Convert Roman numerals to numbers (common in game titles)
    roman_map = {
        'viii': '8', 'vii': '7', 'vi': '6', 'iv': '4', 'v': '5',
        'iii': '3', 'ii': '2', 'ix': '9', 'x': '10'
    }
    for roman, num in roman_map.items():
        # Replace with word boundaries to avoid partial matches
        normalized = re.sub(rf'\b{roman}\b', num, normalized)
    
    # Remove all special characters and punctuation
    normalized = re.sub(r'[^\w\s]', '', normalized)
    
    # Remove extra whitespace and dashes
    normalized = re.sub(r'[\s\-_]+', '', normalized)
    
    return normalized


def calculate_similarity_score(slug1: str, slug2: str) -> int:
    """
    Calculate similarity score between two slugs.
    Higher score = more similar
    
    Returns:
        100 = exact match
        90-99 = normalized match
        50-89 = partial match (one contains the other)
        0-49 = different
    """
    if not slug1 or not slug2:
        return 0
    
    # Exact match (case-insensitive)
    if slug1.lower() == slug2.lower():
        return 100
    
    # Normalized match
    norm1 = normalize_slug(slug1)
    norm2 = normalize_slug(slug2)
    
    if norm1 == norm2:
        return 95
    
    # Check if one is a substring of the other (but not too different in length)
    len1, len2 = len(norm1), len(norm2)
    if len1 == 0 or len2 == 0:
        return 0
    
    # If one contains the other and they're similar length
    length_ratio = min(len1, len2) / max(len1, len2)
    
    if norm1 in norm2 or norm2 in norm1:
        # Penalize if lengths are very different (e.g., "game" vs "game-complete-edition")
        if length_ratio >= 0.7:  # At least 70% similar length
            return int(80 * length_ratio)
        else:
            return int(50 * length_ratio)
    
    # Calculate simple character overlap
    common = sum((min(norm1.count(c), norm2.count(c)) for c in set(norm1)))
    total = max(len1, len2)
    overlap_score = int((common / total) * 50)
    
    return overlap_score


def find_best_match(target_slug: str, candidates: list) -> dict:
    """
    Find the best matching game from a list of candidates.
    
    Args:
        target_slug: The slug we're looking for (from ITAD URL)
        candidates: List of game dicts with 'slug' field from ITAD API
    
    Returns:
        Best matching game dict or None
    """
    if not candidates:
        return None
    
    if not target_slug:
        return candidates[0]  # Fallback to first result
    
    # Calculate scores for each candidate
    scored_candidates = []
    for candidate in candidates:
        candidate_slug = candidate.get("slug", "")
        if not candidate_slug:
            continue
        
        score = calculate_similarity_score(target_slug, candidate_slug)
        scored_candidates.append({
            "game": candidate,
            "score": score,
            "slug": candidate_slug
        })
    
    if not scored_candidates:
        return candidates[0]
    
    # Sort by score (highest first)
    scored_candidates.sort(key=lambda x: x["score"], reverse=True)
    
    best = scored_candidates[0]
    
    # Log matching decision for debugging
    return {
        "game": best["game"],
        "score": best["score"],
        "match_type": get_match_type(best["score"])
    }


def get_match_type(score: int) -> str:
    """Get human-readable match type from score"""
    if score == 100:
        return "exact"
    elif score >= 90:
        return "normalized"
    elif score >= 70:
        return "good"
    elif score >= 50:
        return "partial"
    else:
        return "weak"


def smart_game_match(itad_slug: str, search_title: str, search_results: list, logger=None):
    """
    Smart game matching with fallback strategy.
    
    Strategy:
    1. If we have ITAD slug from URL -> use best match against slug
    2. If no slug -> try exact title match
    3. Fallback to first result
    
    Args:
        itad_slug: Extracted slug from ITAD URL (e.g., "inn-tycoon")
        search_title: Cleaned game title used for search
        search_results: List of game dicts from ITAD search API
        logger: Optional logger for debug info
    
    Returns:
        Matched game dict
    """
    if not search_results:
        return None
    
    # Log search results for debugging
    if logger and itad_slug:
        logger.info(f"  🔍 Search returned {len(search_results)} results for slug '{itad_slug}':")
        for i, r in enumerate(search_results[:5], 1):  # Show top 5
            logger.info(f"      {i}. '{r.get('title')}' (slug: {r.get('slug')})")
    
    # Strategy 1: Match by slug (most reliable)
    if itad_slug:
        match_result = find_best_match(itad_slug, search_results)
        
        if match_result:
            matched_game = match_result["game"]
            score = match_result["score"]
            match_type = match_result["match_type"]
            
            if logger:
                logger.info(f"  🎯 Matched by slug: {matched_game['title']} ({match_type} match, score: {score})")
                logger.debug(f"     Slug comparison: '{itad_slug}' vs '{matched_game.get('slug')}'")
            
            # Only use match if score is good enough (exact or very close)
            # Require score >= 90 for slug-based matches to avoid false positives
            if score >= 90:
                return matched_game
            elif logger:
                logger.warning(f"  ⚠️ Low confidence slug match (score: {score}), trying title match...")
    
    # Strategy 2: Match by title
    title_match = next(
        (r for r in search_results if r["title"].lower() == search_title.lower()),
        None
    )
    
    if title_match:
        if logger:
            logger.info(f"  ✅ Matched by title: {title_match['title']}")
        return title_match
    
    # Strategy 3: Fallback to first result
    if logger:
        logger.warning(f"  ⚠️ Using first result as fallback: {search_results[0]['title']}")
    
    return search_results[0]