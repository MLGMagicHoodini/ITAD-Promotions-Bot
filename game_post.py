"""
game_post.py — Slash commands for game info embeds in the forum.

  /gamepost title:<name>   Create a new forum thread with a game embed
  /gameedit                Edit the embed of an existing thread (run inside it)
  /gamemigrate             Parse an old plain-text post and replace it with an embed

All three require Manage Messages.
"""

import re
import os
import time
import asyncio
import discord
import aiohttp
from discord import app_commands, ui
from config import FORUM_CHANNEL_ID, INCOMPLETE_TAG_ID
from post_audit import find_missing, describe_missing, sync_incomplete_tag
from logger import setup_logger
from ratings import RatingView, apply_rating_field
import itad_api
from game_resolver import extract_itad_slug, _best_match

log = setup_logger("game_post")

# ---------------------------------------------------------------------------
# Store / other link tables
# ---------------------------------------------------------------------------

STORE_SERVICES: dict[str, tuple[str, str]] = {
    "steam":          ("🎮", "Steam"),
    "gog":            ("🟣", "GOG"),
    "itad":           ("💰", "IsThereAnyDeal"),
    "humble":         ("🎁", "Humble"),
    "epic":           ("⚡", "Epic Games"),
    "itch":           ("🕹️", "itch.io"),
    "fanatical":      ("🔥", "Fanatical"),
    "gmg":            ("🟢", "Green Man Gaming"),
    "microsoft":      ("🪟", "Microsoft Store"),
    "microsoftstore": ("🪟", "Microsoft Store"),
    "xbox":           ("🟩", "Xbox"),
    "psn":            ("🎯", "PlayStation"),
    "playstation":    ("🎯", "PlayStation"),
    "nintendo":       ("🔴", "Nintendo"),
    "battlenet":      ("🔵", "Battle.net"),
    "ubisoft":        ("🔷", "Ubisoft Connect"),
    "ea":             ("🟠", "EA App"),
}

OTHER_LINK_ICONS: dict[str, str] = {
    "website":   "🌐",
    "site":      "🌐",
    "wiki":      "📖",
    "reddit":    "🟠",
    "discord":   "💬",
    "twitter":   "🐦",
    "x":         "🐦",
    "youtube":   "📺",
    "trailer":   "🎬",
    "twitch":    "💜",
    "facebook":  "📘",
    "tiktok":    "🎵",
    "instagram": "📷",
    "github":    "🐙",
    "steamdb":   "📊",
}

# Guild emoji short-name aliases — tried before the generic key/KEY/Key fallbacks.
# Add entries here when the guild uses a short code (e.g. "YT") instead of the
# full key name (e.g. "youtube") for a custom emoji.
_EMOJI_ALIASES: dict[str, tuple[str, ...]] = {
    "youtube":        ("YT",),
    "facebook":       ("FB",),
    "microsoft":      ("MS",),
    "microsoftstore": ("MS",),
    "tiktok":         ("TT",),
    "instagram":      ("IG",),
}


def _icon_for(guild: discord.Guild | None, key: str, fallback: str) -> str:
    """Resolve a guild custom emoji for a link key, trying short aliases first."""
    extra = _EMOJI_ALIASES.get(key, ())
    return _emoji(guild, *extra, key, key.upper(), key.title(), fallback=fallback)


_STORE_NAME_MAP: dict[str, str] = {
    "isthereanydeal":  "ITAD",
    "steam":           "Steam",
    "gog":             "GOG",
    "humble":          "Humble",
    "epicgames":       "Epic",
    "epicgamesstore":  "Epic",
    "itch.io":         "itch",
    "fanatical":       "Fanatical",
    "greenman":        "GMG",
    "greenman gaming": "GMG",
    "microsoft":       "Microsoft",
    "microsoftstore":  "Microsoft",
    "xbox":            "Xbox",
    "psn":             "PSN",
    "playstation":     "PSN",
    "nintendo":        "Nintendo",
    "battlenet":       "Battlenet",
    "ubisoft":         "Ubisoft",
    "ea":              "EA",
}

_OTHER_NAME_MAP: dict[str, str] = {
    "website":   "Website",
    "wiki":      "Wiki",
    "reddit":    "Reddit",
    "discord":   "Discord",
    "twitter":   "Twitter",
    "x":         "Twitter",
    "youtube":   "YouTube",
    "trailer":   "Trailer",
    "twitch":    "Twitch",
    "facebook":  "Facebook",
    "tiktok":    "TikTok",
    "instagram": "Instagram",
    "github":    "GitHub",
}

EMBED_COLOR = 0x5865F2

# Separator used between items on the same line
SEP = "  ·  "


# ---------------------------------------------------------------------------
# Guild emoji helper
# ---------------------------------------------------------------------------

def _emoji(guild: discord.Guild | None, *names: str, fallback: str = "") -> str:
    """
    Try each name (case-insensitive) against the guild's custom emojis.
    Returns '<:name:id>' for the first match, or `fallback` if none found.
    """
    if guild is None:
        return fallback
    for name in names:
        found = discord.utils.find(
            lambda e, n=name.lower(): e.name.lower() == n,
            guild.emojis,
        )
        if found:
            return str(found)
    return fallback


# ---------------------------------------------------------------------------
# Key-value parser
# ---------------------------------------------------------------------------

def _store_norm(key: str) -> str:
    """Canonical id of a store key, so aliases match: 'epic', 'epicgames' and
    'Epic Games' all become 'epicgames'; 'microsoft' == 'microsoftstore'."""
    key = key.strip().lower().replace("-", "").replace(" ", "")
    if key in STORE_SERVICES:
        return STORE_SERVICES[key][1].lower().replace("-", "").replace(" ", "")
    return key


def _parse_kv(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.strip().splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key   = key.strip().lower().replace("-", "").replace(" ", "")
        value = value.strip()
        if key and value:
            result[key] = value
    return result


# ---------------------------------------------------------------------------
# Legacy post parser
# ---------------------------------------------------------------------------

_LINK_RE  = re.compile(r'\[([^\]]+)\]\(<([^>]+)>\)')
_LINK_RE2 = re.compile(r'\[([^\]]+)\]\((https?://[^)]+)\)')


def _extract_links(text: str) -> list[tuple[str, str]]:
    found = _LINK_RE.findall(text)
    return found if found else _LINK_RE2.findall(text)


def _display_name_to_key(name: str, name_map: dict[str, str], fallback: str | None = None) -> str:
    key = re.sub(r'\W+', '', name.lower())
    for fragment, mapped in name_map.items():
        if fragment in key:
            return mapped
    return fallback or name.title()


def _section_body(content: str, header_pattern: str) -> str:
    m = re.search(header_pattern, content, re.IGNORECASE)
    if not m:
        return ""
    rest = content[m.end():]
    end  = re.search(r'\n#[^#]', rest)
    return rest[: end.start()] if end else rest


def parse_legacy_post(content: str) -> tuple[str, str, str, str, str]:
    game_info:   list[str] = []
    platform:    list[str] = []
    store_links: list[str] = []
    other_links: list[str] = []

    desc_m      = re.search(r'^>\s*(.+)$', content, re.MULTILINE)
    description = desc_m.group(1).strip() if desc_m else ""

    platforms_body = _section_body(content, r'#[^#].*?Platforms?')
    linux_m    = re.search(r'-\s*Linux\s*:\s*([^\n]+)', platforms_body, re.IGNORECASE)
    protondb_m = re.search(r'ProtonDB[^:]*:\s*([^\n]+)', platforms_body, re.IGNORECASE)
    if linux_m or protondb_m:
        status   = linux_m.group(1).strip()    if linux_m    else ""
        protondb = protondb_m.group(1).strip() if protondb_m else ""
        linux_val = (f"{status} {protondb}".strip() if status else protondb) if protondb else status
        platform.append(f"Linux: {linux_val}")

    ac_body = _section_body(content, r'#[^#].*?Anti.?Cheat')
    ac_m = re.search(
        r'(?:System\s*:\s*)?([A-Za-z/ ]+(?:EAC|BattlEye|Vanguard|Custom|None)[A-Za-z/ ]*)',
        ac_body, re.IGNORECASE,
    )
    if ac_m:
        platform.append(f"Anti-Cheat: {ac_m.group(1).strip()}")

    ctrl_body = _section_body(content, r'#[^#].*?Controller')
    ctrl_m    = re.search(r'##\s*-\s*(Full|Partial|None)', ctrl_body, re.IGNORECASE)
    if ctrl_m:
        platform.append(f"Controller: {ctrl_m.group(1).strip()}")

    vr_body = _section_body(content, r'#[^#].*?VR\s+Support')
    vr_m    = re.search(r'##\s*-\s*([^\n]+)', vr_body)
    if vr_m:
        platform.append(f"VR: {vr_m.group(1).strip()}")

    mod_body = _section_body(content, r'#[^#].*?Mod\s+Support')
    mod_m    = re.search(r'##\s*-\s*([^\n]+)', mod_body)
    if mod_m:
        platform.append(f"Mods: {mod_m.group(1).strip()}")

    info_body = _section_body(content, r'#[^#].*?Game\s+Info')
    disk_m    = re.search(r'Disk\s+Space[^:]*:\s*([^\n]+)', info_body, re.IGNORECASE)
    state_m   = re.search(r'Development\s+State\s*:\s*([^\n]+)', info_body, re.IGNORECASE)
    if disk_m:  game_info.append(f"Disk: {disk_m.group(1).strip()}")
    if state_m: game_info.append(f"State: {state_m.group(1).strip()}")

    mp_body     = _section_body(content, r'#[^#].*?Multiplayer')
    modes_m     = re.search(r'Modes\s*:\s*([^\n]+)',     mp_body, re.IGNORECASE)
    crossplay_m = re.search(r'Crossplay\s*:\s*([^\n]+)', mp_body, re.IGNORECASE)
    if modes_m:     game_info.append(f"Modes: {modes_m.group(1).strip()}")
    if crossplay_m: game_info.append(f"Crossplay: {crossplay_m.group(1).strip()}")

    store_body = _section_body(content, r'#[^#].*?Store\s+Links')
    for name, url in _extract_links(store_body):
        store_links.append(f"{_display_name_to_key(name, _STORE_NAME_MAP)}: {url}")

    other_body = _section_body(content, r'#[^#].*?Other\s+Links')
    for name, url in _extract_links(other_body):
        other_links.append(f"{_display_name_to_key(name, _OTHER_NAME_MAP)}: {url}")

    trailer_m = re.search(r'🎬[^\n]*\n?[^\n]*', content)
    if trailer_m:
        for _, url in _extract_links(trailer_m.group(0)):
            other_links.append(f"Trailer: {url}")

    return (
        description,
        "\n".join(game_info),
        "\n".join(platform),
        "\n".join(store_links),
        "\n".join(other_links),
    )


# ---------------------------------------------------------------------------
# Auto-fetch — Steam, ProtonDB, IGDB
# ---------------------------------------------------------------------------
#
# Required env vars (only for IGDB — the rest are key-free):
#   IGDB_CLIENT_ID      — from https://dev.twitch.tv/console
#   IGDB_CLIENT_SECRET  — same place
#
# Steam and ProtonDB work without any credentials.
# ---------------------------------------------------------------------------

_IGDB_CLIENT_ID     = os.getenv("IGDB_CLIENT_ID", "")
_IGDB_CLIENT_SECRET = os.getenv("IGDB_CLIENT_SECRET", "")

# Cached IGDB token: (access_token, unix expiry timestamp)
_igdb_token_cache: tuple[str, float] | None = None


async def _igdb_token(session: aiohttp.ClientSession) -> str:
    """Return a valid Twitch/IGDB OAuth2 token, auto-refreshing when expired."""
    global _igdb_token_cache
    if _igdb_token_cache:
        token, expiry = _igdb_token_cache
        if time.time() < expiry - 60:
            return token
    async with session.post(
        "https://id.twitch.tv/oauth2/token",
        params={
            "client_id":     _IGDB_CLIENT_ID,
            "client_secret": _IGDB_CLIENT_SECRET,
            "grant_type":    "client_credentials",
        },
    ) as resp:
        data = await resp.json()
    token = data["access_token"]
    _igdb_token_cache = (token, time.time() + data.get("expires_in", 3600))
    return token


# ---------------------------------------------------------------------------
# Steam request helper — throttle + retry
#
# Adding several games back to back (a whole series, say) makes Steam answer
# 429 / 403 to appdetails. Those used to be swallowed as "{}", so whole games
# came back with only the fields from other sources. Calls are now spaced out
# and retried with back-off; if Steam still refuses, the failure is reported.
# ---------------------------------------------------------------------------

_steam_lock      = asyncio.Lock()
_steam_last_call = 0.0
_STEAM_MIN_GAP   = 1.2          # seconds between Steam store API calls
_STEAM_BACKOFF   = (3, 8, 15)   # waits before retry 1, 2, 3


async def _steam_get_json(session: aiohttp.ClientSession, url: str) -> tuple[dict | None, str]:
    """GET a Steam JSON endpoint. Returns (data | None, error_text)."""
    global _steam_last_call
    err = ""
    for attempt in range(len(_STEAM_BACKOFF) + 1):
        async with _steam_lock:
            wait = _STEAM_MIN_GAP - (time.monotonic() - _steam_last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            _steam_last_call = time.monotonic()
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status in (403, 429, 500, 502, 503, 504):
                    err = f"HTTP {resp.status}"
                else:
                    return await resp.json(content_type=None), ""
        except Exception as e:
            err = str(e) or e.__class__.__name__
        if attempt < len(_STEAM_BACKOFF):
            await asyncio.sleep(_STEAM_BACKOFF[attempt])
    return None, err


# IGDB age-rating enumerations
_IGDB_ESRB = {1: "RP", 2: "EC", 3: "E", 4: "E10+", 5: "T", 6: "M", 7: "AO"}
_IGDB_PEGI = {1: "3",  2: "7",  3: "12", 4: "16",  5: "18"}


async def _fetch_igdb(title: str, session: aiohttp.ClientSession) -> dict[str, str]:
    """
    Query IGDB for Metacritic score, PEGI, and ESRB rating by game title.
    Returns a dict with any subset of keys: metacritic, pegi, esrb.
    Returns {} when IGDB credentials are not configured or on any error.
    """
    if not (_IGDB_CLIENT_ID and _IGDB_CLIENT_SECRET):
        return {}
    try:
        token = await _igdb_token(session)
        headers = {
            "Client-ID":     _IGDB_CLIENT_ID,
            "Authorization": f"Bearer {token}",
            "Accept":        "application/json",
        }
        # Fetch top 5 results — we scan them all to find the one with age ratings
        safe_title = title.replace("\\", " ").replace('"', " ")
        body = (
            f'search "{safe_title}"; '
            "fields name, aggregated_rating, aggregated_rating_count, "
            "age_ratings.category, age_ratings.rating, videos.video_id, videos.name; "
            "limit 10;"
        )
        async with session.post(
            "https://api.igdb.com/v4/games",
            headers=headers,
            data=body,
        ) as resp:
            games = await resp.json()
        if not games:
            return {}

        result: dict[str, str] = {}

        # Only trust results whose name actually matches the title. Series such
        # as FNAF return several near-identical names, and taking "the first one
        # that has ratings" used to attach another game's data.
        want   = _norm_title(title)
        exact  = [g for g in games if _norm_title(g.get("name", "")) == want]
        if not exact:
            log.debug(f"IGDB: no exact name match for '{title}' — ignoring results")
            return {}
        first_game = exact[0]
        best_with_ratings = next((g for g in exact if g.get("age_ratings")), None)
        rating_source = best_with_ratings or first_game

        # Trailer — IGDB stores YouTube video IDs
        vids = [v for g in exact for v in (g.get("videos") or []) if isinstance(v, dict) and v.get("video_id")]
        if vids:
            pick = next((v for v in vids if "trailer" in (v.get("name") or "").lower()), vids[0])
            result["trailer"] = f"https://www.youtube.com/watch?v={pick['video_id']}"
        log.debug(
            f"IGDB matched '{title}' → '{rating_source.get('name')}' "
            f"(age_ratings={'yes' if rating_source.get('age_ratings') else 'none'})"
        )

        # Metacritic (aggregated_rating from first result — most relevant match)
        if (mc := first_game.get("aggregated_rating")) and \
                first_game.get("aggregated_rating_count", 0) >= 3:
            result["metacritic"] = str(round(mc))

        # ── Age ratings: try inline data first, then dedicated endpoint ───
        inline_ratings = rating_source.get("age_ratings", [])

        # If the inline expansion returned IDs only (list of ints) or was empty,
        # fall back to a direct /age_ratings query using the game's IGDB ID.
        def _has_expanded(ratings: list) -> bool:
            return bool(ratings) and isinstance(ratings[0], dict)

        if not _has_expanded(inline_ratings) and first_game.get("id"):
            game_id = first_game["id"]
            ar_body = f"fields category, rating; where game = {game_id}; limit 10;"
            try:
                async with session.post(
                    "https://api.igdb.com/v4/age_ratings",
                    headers=headers,
                    data=ar_body,
                ) as ar_resp:
                    inline_ratings = await ar_resp.json()
                log.debug(f"IGDB /age_ratings fallback for game {game_id}: {inline_ratings}")
            except Exception as e:
                log.warning(f"IGDB /age_ratings fallback failed: {e}")
                inline_ratings = []

        # Parse whichever source we ended up with
        for ar in inline_ratings:
            if not isinstance(ar, dict):
                continue
            cat = ar.get("category")
            rat = ar.get("rating")
            if cat == 1 and rat in _IGDB_ESRB:   # 1 = ESRB
                result["esrb"] = _IGDB_ESRB[rat]
            elif cat == 2 and rat in _IGDB_PEGI:  # 2 = PEGI
                result["pegi"] = _IGDB_PEGI[rat]

        return result
    except Exception as e:
        log.warning(f"IGDB fetch failed for '{title}': {e}")
        return {}


async def _fetch_steam_page_anticheat(app_id: str, session: aiohttp.ClientSession) -> str | None:
    """
    Last-resort anti-cheat detection: fetch the Steam store page HTML and
    scan the anti-cheat notice section added in Oct 2024.
    Returns a display label (e.g. "EAC") or None.
    """
    _AC_PAGE = [
        (r"[Ee]asy\s*[Aa]nti[-\s]?[Cc]heat", "EAC"),
        (r"[Bb]attle[Ee]ye",                   "BattlEye"),
        (r"[Vv]anguard",                        "Vanguard"),
        (r"FACEIT",                             "FACEIT"),
        (r"[Pp]unk[Bb]uster",                   "PunkBuster"),
        (r"nProtect|GameGuard",                 "nProtect GameGuard"),
        (r"mhyprot",                            "miHoYo AC"),
    ]
    try:
        async with session.get(
            f"https://store.steampowered.com/app/{app_id}/",
            headers={
                "User-Agent":      "Mozilla/5.0 (compatible; gamebot/1.0)",
                "Accept-Language": "en-US,en;q=0.9",
                # Bypass age-gate for Mature games
                "Cookie": "birthtime=0; lastagecheckage=1-0-1990; wants_mature_content=1",
            },
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            if resp.status != 200:
                return None
            html = await resp.text()

        # Only scan text near "Anti-Cheat" / "Kernel Level" context to avoid
        # false positives from user reviews or descriptions mentioning other games
        contexts = re.findall(
            r".{0,300}(?:[Aa]nti[-\s]?[Cc]heat|[Kk]ernel\s*[Ll]evel).{0,300}",
            html,
        )
        if not contexts:
            return None
        ctx = " ".join(contexts)
        for pattern, label in _AC_PAGE:
            if re.search(pattern, ctx):
                return label
        return None
    except Exception as e:
        log.warning(f"Steam page AC scrape failed for app {app_id}: {e}")
        return None


def _clean_blurb(text: str, limit: int = 450) -> str:
    """Strip HTML/entities from a store blurb and trim to `limit` chars on a sentence/word edge."""
    import html as _html
    t = _html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) <= limit:
        return t
    cut = t[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if end >= limit * 0.5:
        return cut[:end + 1]
    return cut.rsplit(" ", 1)[0].rstrip(",;:") + "…"


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]", "", t.lower().replace("™", "").replace("®", ""))


async def _search_steam(title: str, session: aiohttp.ClientSession) -> tuple[str, str] | None:
    """Look a game up by name on the Steam store. Returns (app_id, name) or None."""
    try:
        async with session.get(
            "https://store.steampowered.com/api/storesearch/",
            params={"term": title, "l": "english", "cc": "us"},
        ) as resp:
            data = await resp.json(content_type=None)
        items = [i for i in (data or {}).get("items", []) if i.get("type", "app") == "app"]
        if not items:
            return None
        want = _norm_title(title)
        _JUNK = re.compile(r"soundtrack|\bost\b|\bdlc\b|\bdemo\b|bundle|artbook|art book|season pass|playtest", re.I)
        clean = [i for i in items if not _JUNK.search(i.get("name", "")) or _JUNK.search(title)] or items
        best = next((i for i in clean if _norm_title(i.get("name", "")) == want), clean[0])
        return str(best["id"]), best.get("name", title)
    except Exception as e:
        log.warning(f"Steam store search failed for '{title}': {e}")
        return None


async def _fetch_steam_details(app_id: str, session: aiohttp.ClientSession) -> dict[str, str]:
    """
    Fetch release date, controller support, disk space, VR status, and game modes
    from Steam appdetails.  Returns a dict with any subset of those keys.
    """
    try:
        data, err = await _steam_get_json(
            session, f"https://store.steampowered.com/api/appdetails?appids={app_id}&l=en"
        )
        if data is None:
            log.warning(f"Steam appdetails failed for app {app_id}: {err}")
            return {"_failed": f"Steam refused the request ({err})"}
        info = (data or {}).get(app_id, {})
        if not info.get("success"):
            return {"_failed": "Steam has no store data for this App ID (region-locked, removed or age-gated)"}
        d = info.get("data", {})
        result: dict[str, str] = {}

        # ── Release date ──────────────────────────────────────────────────
        rd = d.get("release_date", {})
        if not rd.get("coming_soon") and (date_str := rd.get("date", "").strip()):
            result["release"] = _fmt_date(date_str)

        # ── Store metadata (used by Auto-Fill, like Media's TMDB step) ────
        if short := _clean_blurb(d.get("short_description", "")):
            result["description"] = short
        if hdr := (d.get("header_image") or "").split("?")[0]:
            result["image"] = hdr
        if site := (d.get("website") or "").strip():
            result["website"] = site
        if devs := [x for x in d.get("developers", []) if x]:
            result["developer"] = ", ".join(devs[:2])
        if pubs := [x for x in d.get("publishers", []) if x]:
            result["publisher"] = ", ".join(pubs[:2])
        if gens := [g.get("description", "") for g in d.get("genres", []) if g.get("description")]:
            result["genres"] = ", ".join(gens[:4])

        # ── Trailer fallback — Steam's own store video (IGDB/YouTube preferred) ─
        for mv in d.get("movies") or []:
            mp4 = mv.get("mp4") or {}
            if vurl := (mp4.get("max") or mp4.get("480") or (mv.get("webm") or {}).get("max") or ""):
                result["trailer"] = vurl
                break

        # ── Categories ────────────────────────────────────────────────────
        cats      = d.get("categories", [])
        cat_ids   = {c["id"]                         for c in cats}
        cat_descs = {c.get("description", "").lower() for c in cats}

        # Controller: id 28 = Full, 18 = Partial
        if 28 in cat_ids:
            result["controller"] = "Full"
        elif 18 in cat_ids:
            result["controller"] = "Partial"

        # VR: any category whose description contains "vr"
        vr_descs = [d for d in cat_descs if "vr" in d]
        if vr_descs:
            if any("only" in d for d in vr_descs):
                result["vr"] = "VR Required"
            else:
                result["vr"] = "Optional VR"
        else:
            result["vr"] = "No VR"   # explicit — user can override manually

        # Game modes from category descriptions
        _MODE_MAP = [
            ("singleplayer",  lambda ds: any("single" in d for d in ds)),
            ("Multiplayer",   lambda ds: any("multi"  in d for d in ds)
                                      or any("pvp"    in d for d in ds)),
            ("Co-op",         lambda ds: any("co-op"  in d or "coop" in d for d in ds)),
            ("Battle Royale", lambda ds: any("battle royale" in d          for d in ds)),
            ("MMO",           lambda ds: any("mmo"    in d                 for d in ds)),
        ]
        modes = [label for label, check in _MODE_MAP if check(cat_descs)]
        if modes:
            # Normalise "singleplayer" capitalisation
            result["modes"] = ", ".join(
                "Singleplayer" if m == "singleplayer" else m for m in modes
            )

        # ── Metacritic — Steam stores the exact score directly ────────────
        mc_data = d.get("metacritic", {})
        if isinstance(mc_data, dict) and (mc_score := mc_data.get("score")):
            result["metacritic"] = str(mc_score)

        # ── Age ratings — Steam's ratings field (authoritative for Steam games) ─
        # Structure: {"pegi": {"rating": "12", ...}, "esrb": {"rating": "t", ...}}
        _ESRB_STEAM = {
            "ec": "EC", "e": "E", "e10": "E10+",
            "t": "T", "m": "M", "ao": "AO", "rp": "RP",
        }
        ratings = d.get("ratings", {})

        pegi_data = ratings.get("pegi", {})
        if pegi_rating := str(pegi_data.get("rating", "")).strip():
            result["pegi"] = pegi_rating   # Already "3", "7", "12", "16", or "18"

        esrb_data = ratings.get("esrb", {})
        if esrb_raw := str(esrb_data.get("rating", "")).strip().lower():
            result["esrb"] = _ESRB_STEAM.get(esrb_raw, esrb_raw.upper())

        # ── Anti-cheat ────────────────────────────────────────────────────
        #
        # Source 1: Category ID 8 = Valve Anti-Cheat (VAC).
        # Source 2: drm_notice — older field, still present for some games.
        # Source 3: legal_notice — the new Oct-2024 kernel-level AC notice
        #           ends up here for many titles (e.g. Smite shows EAC here).
        # Source 4: anticheat_info / anti_cheat / anticheat — probe names
        #           Steam may use in future API versions.
        _AC_NAMES: list[tuple[str, str]] = [
            ("easy anti-cheat",  "EAC"),
            ("easyanticheat",    "EAC"),
            ("battleye",         "BattlEye"),
            ("battle-eye",       "BattlEye"),
            ("vanguard",         "Vanguard"),
            ("faceit",           "FACEIT"),
            ("punkbuster",       "PunkBuster"),
            ("nprotect",         "nProtect GameGuard"),
            ("gameguard",        "nProtect GameGuard"),
            ("mhyprot",          "miHoYo AC"),
        ]

        def _detect_ac(text: str) -> str | None:
            t = text.lower()
            for needle, label in _AC_NAMES:
                if needle in t:
                    return label
            return None

        detected_ac: str | None = None

        if 8 in cat_ids:
            detected_ac = "VAC"

        if not detected_ac:
            detected_ac = _detect_ac(d.get("drm_notice", ""))

        if not detected_ac:
            detected_ac = _detect_ac(d.get("legal_notice", ""))

        if not detected_ac:
            for key in ("anticheat_info", "anti_cheat", "anticheat"):
                raw_ac = d.get(key, "")
                if raw_ac:
                    detected_ac = _detect_ac(raw_ac) or str(raw_ac).strip()
                    break

        # Last resort: scrape the Steam store page HTML for the new AC section
        if not detected_ac:
            detected_ac = await _fetch_steam_page_anticheat(app_id, session)

        if detected_ac:
            result["anticheat"] = detected_ac

        # ── Disk space — parse from minimum PC requirements HTML ──────────
        min_reqs = d.get("pc_requirements", {}).get("minimum", "")
        if min_reqs:
            # Strip tags then look for "Storage: XX GB available space"
            m_disk = re.search(
                r'(?:[Ss]torage|[Hh]ard\s*(?:[Dd]rive|[Dd]isk)(?:\s*[Ss]pace)?|[Dd]isk\s*[Ss]pace|[Ff]ree\s*[Ss]pace)[^:]*:\s*(?:<[^>]+>)*\s*([^<\n]*?(?:\d+(?:\.\d+)?\s*(?:TB|GB|MB))[^<\n]*)',
                min_reqs,
            )
            if m_disk:
                disk_raw = re.sub(r"<[^>]+>", "", m_disk.group(1)).strip()
                # Keep only the size ("250 MB HD space" -> "250 MB")
                m_size = re.search(r"\d+(?:[.,]\d+)?\s*(?:TB|GB|MB)", disk_raw, re.IGNORECASE)
                if m_size:
                    result["disk"] = re.sub(r"\s+", " ", m_size.group(0)).upper().replace("MB", "MB").strip()

        return result
    except Exception as e:
        log.warning(f"Steam appdetails failed for app {app_id}: {e}")
        return {}


async def _fetch_steam_reviews(app_id: str, session: aiohttp.ClientSession) -> dict[str, str]:
    """
    Fetch overall Steam review percentage (all languages, all time).
    Returns {"steam_reviews": "<percent>"} or {}.
    """
    try:
        data, err = await _steam_get_json(
            session,
            f"https://store.steampowered.com/appreviews/{app_id}"
            "?json=1&num_per_page=0&language=all&purchase_type=all",
        )
        if data is None:
            log.warning(f"Steam reviews failed for app {app_id}: {err}")
            return {}
        qs    = data.get("query_summary", {})
        total = qs.get("total_reviews", 0)
        pos   = qs.get("total_positive", 0)
        if total > 0:
            return {"steam_reviews": str(round(pos / total * 100))}
        return {}
    except Exception as e:
        log.warning(f"Steam reviews failed for app {app_id}: {e}")
        return {}


async def _fetch_steam_players(app_id: str, session: aiohttp.ClientSession) -> dict[str, str]:
    """Fetch live concurrent player count from the Steam Web API."""
    try:
        async with session.get(
            f"https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/?appid={app_id}"
        ) as resp:
            data = await resp.json(content_type=None)
        count = data.get("response", {}).get("player_count", 0)
        return {"players": f"{count:,}"} if count else {}
    except Exception as e:
        log.warning(f"Steam players failed for app {app_id}: {e}")
        return {}


async def _fetch_protondb(app_id: str, session: aiohttp.ClientSession) -> dict[str, str]:
    """
    Fetch the ProtonDB Proton compatibility tier for a Steam app.
    Returns {"linux": "Platinum"} (capitalised) or {}.
    """
    try:
        async with session.get(
            f"https://www.protondb.com/api/v1/reports/summaries/{app_id}.json",
            headers={"User-Agent": "gamebot/1.0"},
        ) as resp:
            if resp.status == 404:
                return {}
            data = await resp.json(content_type=None)
        tier = data.get("tier", "").strip()
        return {"linux": tier.capitalize()} if tier and tier != "pending" else {}
    except Exception as e:
        log.warning(f"ProtonDB failed for app {app_id}: {e}")
        return {}


async def _fetch_steamdb_last_update(app_id: str, session: aiohttp.ClientSession) -> dict[str, str]:
    """
    Scrape the SteamDB patchnotes page to find the date of the most recent
    actual game patch / build release.

    SteamDB embeds Unix timestamps as  data-time="<ts>"  on every date cell,
    so we grab the first one we find — that's always the newest entry.

    Returns {"last_update": "January 24, 2026"} or {} on any failure.
    """
    try:
        async with session.get(
            f"https://www.steamdb.info/app/{app_id}/patchnotes/",
            headers={
                "User-Agent":      "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                                   "Chrome/124.0.0.0 Safari/537.36",
                "Accept":          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer":         "https://www.steamdb.info/",
            },
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            if resp.status != 200:
                log.warning(f"SteamDB patchnotes HTTP {resp.status} for app {app_id}")
                return {}
            html = await resp.text()

        # SteamDB renders date cells as:
        #   <td class="timeago" data-time="1737730500">Jan 24, 2026</td>
        # The very first match is the most recent patch.
        m = re.search(r'data-time="(\d+)"', html)
        if not m:
            log.debug(f"SteamDB patchnotes: no data-time found for app {app_id}")
            return {}

        from datetime import datetime as _dt
        ts   = int(m.group(1))
        date = _dt.utcfromtimestamp(ts).strftime("%B %d, %Y")
        return {"last_update": date}

    except Exception as e:
        log.warning(f"SteamDB patchnotes failed for app {app_id}: {e}")
        return {}

async def _fetch_image_file(
    url: str,
    filename_stem: str,
    session: aiohttp.ClientSession,
) -> discord.File | None:
    """
    Download an image URL and return a discord.File ready to attach to a message.
    The file is used as the forum thread's preview image (Discord reads the first
    message's attachment, not the embed image, for the channel-list thumbnail).

    Returns None on any download / size error so the caller can fall back gracefully.
    """
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                log.warning(f"Image fetch HTTP {resp.status} for {url}")
                return None
            # Cap at 8 MB — Discord's file-upload limit for bots is 8 MB (25 MB with Nitro boost)
            content_length = int(resp.headers.get("Content-Length", 0))
            if content_length > 8_000_000:
                log.warning(f"Image too large ({content_length} bytes), skipping attachment")
                return None
            data = await resp.read()
            if len(data) > 8_000_000:
                log.warning(f"Image body too large ({len(data)} bytes), skipping attachment")
                return None

        # Derive a sensible extension from the Content-Type or URL
        ct = resp.headers.get("Content-Type", "")
        ext = (
            ".gif"  if "gif"  in ct or url.lower().endswith(".gif")  else
            ".webp" if "webp" in ct or url.lower().endswith(".webp") else
            ".jpg"  if "jpeg" in ct or url.lower().endswith(".jpg")  else
            ".png"
        )
        # Sanitise the stem so it's a safe filename
        safe_stem = re.sub(r"[^\w\-]", "_", filename_stem)[:60]
        filename  = f"{safe_stem}{ext}"

        return discord.File(fp=__import__("io").BytesIO(data), filename=filename)
    except Exception as e:
        log.warning(f"Image download failed for {url}: {e}")
        return None


# ---------------------------------------------------------------------------
# Embed builder
# ---------------------------------------------------------------------------

def _spacer(embed: discord.Embed):
    """Invisible full-width row for visual breathing room between sections."""
    embed.add_field(name="\u200b", value="\u200b", inline=False)


# Link verbs: what the clickable text says for each link type
_LINK_VERBS: dict[str, str] = {
    "trailer":   "Watch ↗",
    "youtube":   "Watch ↗",
    "twitch":    "Watch ↗",
    "wiki":      "Read ↗",
    "reddit":    "Visit ↗",
    "website":   "Visit ↗",
    "site":      "Visit ↗",
    "discord":   "Join ↗",
}


def _fmt_date(raw: str) -> str:
    """
    Try to parse a common date string and return a pretty human-readable form.

    Handles ISO (2024-01-15), EU slash or dash (15/01/2024, 15-01-2024),
    dot-separated (15.01.2024), US slash (01/15/2024), month-name forms
    (Jan 15 2024, 15 Jan 2024), and year-only ("2024").
    Any unrecognised strings are returned unchanged.
    """
    from datetime import datetime as _dt
    s = raw.strip()
    # Normalise separators so dots/dashes/slashes all parse via the same fmt list.
    # Replace dots with dashes first so "15.01.2024" → "15-01-2024".
    normalised = s.replace(".", "-").replace("/", "-")
    for fmt in (
        "%Y-%m-%d",    # ISO: 2024-01-15
        "%d-%m-%Y",    # EU:  15-01-2024  (and 15.01.2024, 15/01/2024 after norm)
        "%m-%d-%Y",    # US:  01-15-2024
        "%B %d, %Y",   # January 15, 2024
        "%b %d, %Y",   # Jan 15, 2024
        "%d %B %Y",    # 15 January 2024
        "%d %b %Y",    # 15 Jan 2024
    ):
        for src in (normalised, s):
            try:
                return _dt.strptime(src, fmt).strftime("%B %d, %Y")
            except ValueError:
                pass
    return s  # bare year, quarter ("Q3 2024"), or unrecognised — leave as-is


def build_game_embed(
    description: str,
    game_info:   str,
    platform:    str,
    store_links: str,
    other_links: str,
    guild:  discord.Guild | None = None,
    title:  str | None           = None,
) -> discord.Embed:
    """
    Layout — each piece of info gets its own inline field (3 per row),
    styled like the CarlBot role-picker. Up to 25 fields total.

      [Thumbnail top-right]
      [Title] = game name
      [Description] = blurb + "📅 Release · 🔞 Rating · ⭐ Metacritic"

      Row:  👥 Players    |  💿 Disk Space  |  🌐 Modes
      Row:  ↔️ Crossplay  |  🛡️ Anti-Cheat  |  🎮 Controller
      Row:  🥽 VR         |  🧩 Mods        |  (gap if <3)
      Full: 🐧 Linux / ProtonDB   (when present)
      ·····  invisible spacer
      Row:  🎮 Steam  |  🟣 GOG  |  💰 ITAD    ← each store its own field
      Row:  🌐 Website  |  📖 Wiki  |  🟠 Reddit  ← same for other links
      ...
      [Footer] = 🚧 Dev State
      [Image]  = banner (when provided)
    """
    info = _parse_kv(game_info)
    plat = _parse_kv(platform) if platform.strip() else {}

    # ── Description: blurb + release date ────────────────────────────────
    # Ratings and scores are shown as dedicated fields below, not here.
    score_parts: list[str] = []
    if v := info.get("release") or info.get("releasedate"):
        score_parts.append(f"📅 **{_fmt_date(v)}**")

    full_desc = description.strip()
    if score_parts:
        full_desc += "\n\n" + SEP.join(score_parts)

    embed = discord.Embed(title=title, description=full_desc, color=EMBED_COLOR)

    # Helper — add a field only if value is non-empty; respects the 25-field cap
    def _f(name: str, value: str | None, inline: bool = True):
        if value and len(embed.fields) < 25:
            embed.add_field(name=name, value=value, inline=inline)

    # ── Row 0: Genres | Developer | Publisher ─────────────────────────────
    _f("🎭 Genres",    info.get("genres"))
    _f("🏢 Developer", info.get("developer"))
    _f("📦 Publisher", info.get("publisher"))

    # ── Row 1: Age Rating | Metacritic | Steam Reviews ────────────────────
    _f("🔞 Age Rating",    info.get("rating")      or info.get("agerating"))
    _f("⭐ Metacritic",    info.get("metacritic"))
    _f("👍 Steam Reviews", info.get("steamrating") or info.get("steamreviews"))

    # ── Last Update (inline — slots into next available column) ───────────
    _f("🔄 Last Update", info.get("lastupdate") or info.get("last_update"))
    # ── Row 1: Players | Disk | Modes ─────────────────────────────────────
    _f("👥 Players",    info.get("players")  or info.get("playercount") or info.get("maxplayers"))
    _f("💿 Disk Space", info.get("disk")     or info.get("diskspace"))
    _f("🌐 Modes",      info.get("modes"))

    # ── Row 2: Crossplay | Anti-Cheat | Controller ────────────────────────
    _f("↔️ Crossplay",   info.get("crossplay"))
    _f("🛡️ Anti-Cheat", plat.get("anticheat") or plat.get("ac"))
    _f("🎮 Controller",  plat.get("controller"))

    # ── Row 3: VR | Mods ─────────────────────────────────────────────────
    _f("🥽 VR", plat.get("vr"))
    # Mods: collect all "mods*" keys, render "Name: URL" entries as clickable links.
    _link_re_mod = re.compile(r'^(.+?):\s*(https?://\S+)$')
    mod_parts: list[str] = []
    for k, v in plat.items():
        if not (k == "mods" or k.startswith("mods")):
            continue
        m = _link_re_mod.match(v)
        mod_parts.append(f"[{m.group(1).strip()} ↗]({m.group(2)})" if m else v)
    if mod_parts:
        _f("🧩 Mods", "\n".join(mod_parts))

    # ── Linux — full width, tier emoji added here (not stored in value) ────
    if linux_val := plat.get("linux") or plat.get("linuxprotondb"):
        tier = linux_val.split()[0].lower()
        tier_icon = {
            "platinum": "✅",
            "gold":     "🥇",
            "silver":   "⚠️",
            "bronze":   "🟫",
            "borked":   "❌",
        }.get(tier, "")
        display = f"{tier_icon} {linux_val}".strip() if tier_icon else linux_val
        _f("🐧 Linux / ProtonDB", display, inline=False)

    # ── Spacer before links ────────────────────────────────────────────────
    _spacer(embed)

    # ── Store Links — one inline field per store ───────────────────────────
    if store_links.strip():
        _seen_stores: set[str] = set()
        _by_norm = {_store_norm(k): k for k in STORE_SERVICES}
        for key, url in _parse_kv(store_links).items():
            if not url.startswith("http") or len(embed.fields) >= 25:
                continue
            key = _by_norm.get(_store_norm(key), key)      # 'epicgames' -> 'epic'
            if _store_norm(key) in _seen_stores:           # same store listed twice
                continue
            _seen_stores.add(_store_norm(key))
            fallback_icon, label = STORE_SERVICES.get(key, ("🔗", key.title()))
            icon = _icon_for(guild, key, fallback_icon)
            _f(f"{icon} {label}", f"[Open ↗]({url})")

    # ── Other Links — one inline field per link ────────────────────────────
    thumbnail_url: str | None = None
    image_url:     str | None = None
    if other_links.strip():
        for key, url in _parse_kv(other_links).items():
            if not url.startswith("http"):
                continue
            if key == "thumbnail":
                thumbnail_url = url
                continue
            if key == "image":
                image_url = url
                continue
            if len(embed.fields) >= 25:
                continue
            fallback_icon = OTHER_LINK_ICONS.get(key, "🔗")
            icon  = _icon_for(guild, key, fallback_icon)
            verb  = _LINK_VERBS.get(key, "Open ↗")
            _f(f"{icon} {key.title()}", f"[{verb}]({url})")

    # ── Footer: dev state ─────────────────────────────────────────────────
    if v := info.get("state") or info.get("devstate"):
        embed.set_footer(text=f"🚧  {v}")

    # ── Thumbnail / image ─────────────────────────────────────────────────
    if thumbnail_url:
        embed.set_thumbnail(url=thumbnail_url)
    if image_url:
        embed.set_image(url=image_url)

    return embed


# ---------------------------------------------------------------------------
# Wizard — state, section modals, and control view
# ---------------------------------------------------------------------------

from dataclasses import dataclass, field as _dc_field


@dataclass
class WizardState:
    """Accumulated data across all wizard steps for /gamepost and /gameedit."""
    game_title: str
    origin:     discord.Interaction           # original slash-command interaction
    thread:     discord.Thread | None         # None = new post, set = existing thread
    forum:      discord.ForumChannel | None   # set for /gamepost, None for /gameedit

    # ── Description ───────────────────────────────────────────────────────
    description: str = ""
    # ── Details (developer / publisher / genres) ──────────────────────────
    developer: str = ""
    publisher: str = ""
    genres:    str = ""
    # ── Ratings & Release ─────────────────────────────────────────────────
    release:       str = ""
    last_update:   str = ""   # date of last game patch, auto-fetched from SteamDB
    pegi:          str = ""   # just the rating value, e.g. "18"
    esrb:          str = ""   # just the rating value, e.g. "M"
    metacritic:    str = ""   # just the number, e.g. "85" → auto-formatted to "85/100"
    steam_reviews: str = ""   # just the percent, e.g. "94" → auto-formatted to "94% positive"
    # ── Gameplay ──────────────────────────────────────────────────────────
    players:   str = ""
    disk:      str = ""
    modes:     str = ""
    crossplay: str = ""   # set via dropdown
    # ── Compatibility ─────────────────────────────────────────────────────
    linux:      str = ""
    anticheat:  str = ""   # set via dropdown
    controller: str = ""   # set via dropdown
    vr:         str = ""
    mods:       str = ""
    # ── Store Links ───────────────────────────────────────────────────────
    steam_url:    str = ""
    gog_url:      str = ""
    itad_url:     str = ""
    other_stores: str = ""
    # ── Other Links ───────────────────────────────────────────────────────
    trailer_url:     str = ""
    website_url:     str = ""
    image_url:       str = ""   # becomes embed thumbnail; also attached as file on publish
    other_links_raw: str = ""

    filled: set[str] = _dc_field(default_factory=set)

    def status_text(self) -> str:
        def s(k: str) -> str:
            return "🟢" if k in self.filled else "⬜"
        mode = "📝 New Post" if self.thread is None else "✏️ Editing"
        return (
            f"## 🎮 {self.game_title}  ·  {mode}\n\n"
            f"{s('description')} **Description**  *(required)*\n"
            f"{s('details')}     **Dev & Genres**\n"
            f"{s('ratings')}     **Ratings & Release**\n"
            f"{s('gameplay')}    **Gameplay**\n"
            f"{s('compat')}      **Compatibility**\n"
            f"{s('stores')}      **Store Links**\n"
            f"{s('links')}       **Other Links**  *(trailer required)*\n\n"
            f"-# Click a section to fill it in. Green = saved."
        )

    def to_embed_args(self) -> dict[str, str]:
        info: list[str] = []
        if self.release:
            info.append(f"Release: {self.release}")
        if self.last_update:
            info.append(f"Last Update: {self.last_update}")
        # PEGI / ESRB — combine when both present
        # "N/A" never gets a PEGI/ESRB prefix; it is only shown when nothing real is set.
        pegi_real = self.pegi if self.pegi and self.pegi.upper() != "N/A" else ""
        esrb_real = self.esrb if self.esrb and self.esrb.upper() != "N/A" else ""
        pegi_str = f"PEGI {pegi_real}" if pegi_real else ""
        esrb_str = f"ESRB {esrb_real}" if esrb_real else ""
        if not pegi_str and not esrb_str and (self.pegi or self.esrb):
            info.append("Rating: N/A")
        elif pegi_str and esrb_str:
            info.append(f"Rating: {pegi_str} / {esrb_str}")
        elif pegi_str:
            info.append(f"Rating: {pegi_str}")
        elif esrb_str:
            info.append(f"Rating: {esrb_str}")

        # Metacritic — auto-append /100 if user typed just a number
        if self.metacritic:
            mc = self.metacritic.strip()
            info.append(f"Metacritic: {mc}/100" if mc.isdigit() else f"Metacritic: {mc}")

        # Steam Reviews — auto-append "% positive" if user typed just a number
        if self.steam_reviews:
            sr = self.steam_reviews.strip().rstrip("%")
            info.append(f"Steam Rating: {sr}% positive" if sr.isdigit() else f"Steam Rating: {self.steam_reviews}")

        if self.players:   info.append(f"Players: {self.players}")
        if self.disk:      info.append(f"Disk: {self.disk}")
        if self.modes:     info.append(f"Modes: {self.modes}")
        if self.crossplay: info.append(f"Crossplay: {self.crossplay}")
        if self.developer: info.append(f"Developer: {self.developer}")
        if self.publisher: info.append(f"Publisher: {self.publisher}")
        if self.genres:    info.append(f"Genres: {self.genres}")

        plat: list[str] = []
        if self.linux:      plat.append(f"Linux: {self.linux}")
        if self.anticheat:  plat.append(f"Anti-Cheat: {self.anticheat}")
        if self.controller: plat.append(f"Controller: {self.controller}")
        if self.vr:         plat.append(f"VR: {self.vr}")
        # Mods: each line stored as its own key so _parse_kv doesn't swallow newlines.
        # build_game_embed collects all "mods*" keys and renders them together.
        if self.mods:
            for i, ln in enumerate(self.mods.strip().splitlines()):
                ln = ln.strip()
                if ln:
                    plat.append(f"Mods{i if i else ''}: {ln}")

        stores: list[str] = []
        if self.steam_url:    stores.append(f"Steam: {self.steam_url}")
        if self.gog_url:      stores.append(f"GOG: {self.gog_url}")
        if self.itad_url:     stores.append(f"ITAD: {self.itad_url}")
        if self.other_stores: stores.extend(self.other_stores.strip().splitlines())

        links: list[str] = []
        if self.trailer_url:     links.append(f"Trailer: {self.trailer_url}")
        if self.website_url:     links.append(f"Website: {self.website_url}")
        if self.image_url:       links.append(f"thumbnail: {self.image_url}")
        if self.other_links_raw: links.extend(self.other_links_raw.strip().splitlines())

        return {
            "description": self.description,
            "game_info":   "\n".join(info),
            "platform":    "\n".join(plat),
            "store_links": "\n".join(stores),
            "other_links": "\n".join(links),
        }

    @classmethod
    def from_embed(
        cls,
        embed:      discord.Embed,
        game_title: str,
        origin:     discord.Interaction,
        thread:     discord.Thread,
    ) -> "WizardState":
        """Reconstruct a WizardState from an existing embed for /gameedit pre-population."""
        state = cls(game_title=game_title, origin=origin, thread=thread, forum=None)

        raw = embed.description or ""
        if "\n\n📅" in raw:
            blurb, date_tail = raw.split("\n\n📅", 1)
            state.description = blurb.strip()
            state.release     = date_tail.strip().strip("*")
        else:
            state.description = raw.strip()

        _FIELD_MAP: dict[str, str] = {
            "🔄 Last Update":     "last_update",
            "⭐ Metacritic":      "metacritic",
            "🎭 Genres":          "genres",
            "🏢 Developer":       "developer",
            "📦 Publisher":       "publisher",
            "🧩 Mods":            "mods",
            "👍 Steam Reviews":   "steam_reviews",
            "👥 Players":         "players",
            "💿 Disk Space":      "disk",
            "🌐 Modes":           "modes",
            "↔️ Crossplay":       "crossplay",
            "🛡️ Anti-Cheat":      "anticheat",
            "🎮 Controller":      "controller",
            "🥽 VR":              "vr",
            "🐧 Linux / ProtonDB": "linux",
            "Linux / ProtonDB":   "linux",   # legacy label fallback
        }
        # Regex to reverse markdown link "[Name ↗](url)" → "Name: url"
        _link_reverse_re = re.compile(r'\[([^\]]+?) ↗\]\(([^)]+)\)')
        _STORE_LABELS = {label for _, label in STORE_SERVICES.values()}
        _LABEL_KEY    = {label: key for key, (_, label) in STORE_SERVICES.items()}
        _STORE_ATTR   = {"Steam": "steam_url", "GOG": "gog_url", "IsThereAnyDeal": "itad_url"}
        _LINK_ATTR    = {"Trailer": "trailer_url", "Website": "website_url", "Site": "website_url"}

        extra_stores: list[str] = []
        extra_links:  list[str] = []
        in_links = False

        for fld in embed.fields:
            name  = fld.name  or ""
            value = fld.value or ""
            if name == "\u200b":
                in_links = True
                continue
            if not in_links:
                # Age Rating: parse "PEGI 18 / ESRB M" back to separate fields
                if name == "🔞 Age Rating":
                    if value.strip().upper() == "N/A":
                        state.pegi = state.esrb = "N/A"
                        continue
                    for part in value.split("/"):
                        part = part.strip()
                        if part.upper().startswith("PEGI "):
                            state.pegi = part[5:].strip()
                        elif part.upper().startswith("ESRB "):
                            state.esrb = part[5:].strip()
                    continue
                attr = _FIELD_MAP.get(name)
                if attr == "linux":
                    # Strip the tier emoji prefix added by build_game_embed
                    value = re.sub(r'^[✅🥇⚠️🟫❌]\s*', '', value)
                    state.linux = value
                elif attr == "metacritic":
                    # Embed shows "78/100" — store just "78"
                    m2 = re.search(r'\d+', value)
                    state.metacritic = m2.group(0) if m2 else value
                elif attr == "steam_reviews":
                    # Embed shows "79% positive" — store just "79"
                    m2 = re.search(r'\d+', value)
                    state.steam_reviews = m2.group(0) if m2 else value
                elif attr == "mods":
                    # Reverse "Name ↗](url)" links back to "Name: url" per line
                    lines = []
                    for ln in value.splitlines():
                        ln = ln.strip()
                        if not ln:
                            continue
                        m2 = _link_reverse_re.search(ln)
                        lines.append(f"{m2.group(1)}: {m2.group(2)}" if m2 else ln)
                    state.mods = "\n".join(lines)
                elif attr:
                    setattr(state, attr, value)
            else:
                m = re.search(r"\(([^)]+)\)", value)
                if not m:
                    continue
                url   = m.group(1)
                label = name.split(" ", 1)[-1] if " " in name else name
                if label in _STORE_LABELS:
                    attr = _STORE_ATTR.get(label)
                    if attr:
                        setattr(state, attr, url)
                    else:
                        extra_stores.append(f"{_LABEL_KEY.get(label, label)}: {url}")
                else:
                    attr = _LINK_ATTR.get(label)
                    if attr:
                        setattr(state, attr, url)
                    else:
                        extra_links.append(f"{label}: {url}")

        if extra_stores: state.other_stores   = "\n".join(extra_stores)
        if extra_links:  state.other_links_raw = "\n".join(extra_links)

        # Restore image URL from the embed thumbnail/image
        if embed.thumbnail and embed.thumbnail.url:
            state.image_url = embed.thumbnail.url
        elif embed.image and embed.image.url:
            state.image_url = embed.image.url

        if state.description:
            state.filled.add("description")
        if any([state.developer, state.publisher, state.genres]):
            state.filled.add("details")
        if any([state.release, state.last_update, state.pegi, state.esrb,
                state.metacritic, state.steam_reviews]):
            state.filled.add("ratings")
        if any([state.players, state.disk, state.modes, state.crossplay]):
            state.filled.add("gameplay")
        if any([state.linux, state.anticheat, state.controller, state.vr, state.mods]):
            state.filled.add("compat")
        if any([state.steam_url, state.gog_url, state.itad_url, state.other_stores]):
            state.filled.add("stores")
        if any([state.trailer_url, state.website_url, state.image_url, state.other_links_raw]):
            state.filled.add("links")

        return state


# ---------------------------------------------------------------------------
# Section modals
# ---------------------------------------------------------------------------

class _WizardSectionModal(ui.Modal):
    def __init__(self, state: WizardState):
        super().__init__()
        self._state = state

    async def _wizard_refresh(self, interaction: discord.Interaction) -> None:
        """Defer the modal interaction and redraw the wizard message."""
        await interaction.response.defer()
        await self._state.origin.edit_original_response(
            content=self._state.status_text(),
            view=WizardView(self._state),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error(f"{self.__class__.__name__} error: {error}", exc_info=True)
        try:
            await interaction.response.send_message(f"❌ `{error}`", ephemeral=True)
        except Exception:
            pass


class DescriptionModal(_WizardSectionModal, title="📝 Description"):
    text = ui.TextInput(
        label="Game Description",
        style=discord.TextStyle.paragraph,
        placeholder="One-liner description of the game.",
        required=True,
        max_length=500,
    )

    def __init__(self, state: WizardState):
        super().__init__(state)
        if state.description:
            self.text.default = state.description

    async def on_submit(self, interaction: discord.Interaction):
        self._state.description = self.text.value
        self._state.filled.add("description")
        await self._wizard_refresh(interaction)


class RatingsModal(_WizardSectionModal, title="⭐ Ratings & Release"):
    release       = ui.TextInput(
        label="Release Date",
        placeholder="Any format works — 2024-01-15 · 15/01/2024 · 15.01.2024 · Jan 15 2024",
        required=False, max_length=50,
    )
    last_update   = ui.TextInput(
        label="Last Update  (patch date)",
        placeholder="Auto-filled from SteamDB — or enter manually e.g. Jan 24 2026",
        required=False, max_length=50,
    )
    metacritic    = ui.TextInput(label="Metacritic  (score)", placeholder="e.g. 85  →  shown as 85/100", required=False, max_length=20)
    steam_reviews = ui.TextInput(label="Steam Reviews  (%)", placeholder="e.g. 94  →  shown as 94% positive", required=False, max_length=20)

    def __init__(self, state: WizardState):
        super().__init__(state)
        if state.release:       self.release.default       = state.release
        if state.last_update:   self.last_update.default   = state.last_update
        if state.metacritic:    self.metacritic.default    = state.metacritic
        if state.steam_reviews: self.steam_reviews.default = state.steam_reviews

    async def on_submit(self, interaction: discord.Interaction):
        # Normalise dates immediately so they're stored in a clean form.
        raw_date   = self.release.value.strip()
        raw_update = self.last_update.value.strip()
        self._state.release       = _fmt_date(raw_date)   if raw_date   else ""
        self._state.last_update   = _fmt_date(raw_update) if raw_update else ""
        self._state.metacritic    = self.metacritic.value.strip()
        self._state.steam_reviews = self.steam_reviews.value.strip()
        if any([self._state.release, self._state.last_update, self._state.pegi,
                self._state.esrb, self._state.metacritic, self._state.steam_reviews]):
            self._state.filled.add("ratings")
        else:
            self._state.filled.discard("ratings")
        await self._wizard_refresh(interaction)


class GameplayModal(_WizardSectionModal, title="🎮 Gameplay — Players & Disk"):
    players = ui.TextInput(
        label="Concurrent Players",
        placeholder="Type a number, or click 🔍 Auto-Fill in the toolbar to fetch from Steam automatically",
        required=False, max_length=50,
    )
    disk = ui.TextInput(label="Disk Space", placeholder="e.g. 50 GB", required=False, max_length=30)

    def __init__(self, state: WizardState):
        super().__init__(state)
        if state.players: self.players.default = state.players
        if state.disk:    self.disk.default    = state.disk

    async def on_submit(self, interaction: discord.Interaction):
        self._state.players = self.players.value
        self._state.disk    = self.disk.value
        if any([self._state.players, self._state.disk, self._state.modes, self._state.crossplay]):
            self._state.filled.add("gameplay")
        else:
            self._state.filled.discard("gameplay")
        await self._wizard_refresh(interaction)


class StoreLinksModal(_WizardSectionModal, title="🏪 Store Links"):
    steam_url    = ui.TextInput(label="Steam URL",  placeholder="https://store.steampowered.com/app/...", required=False, max_length=200)
    gog_url      = ui.TextInput(label="GOG URL",    placeholder="https://www.gog.com/game/...", required=False, max_length=200)
    itad_url     = ui.TextInput(label="ITAD URL",   placeholder="https://isthereanydeal.com/game/...", required=False, max_length=200)
    other_stores = ui.TextInput(label="Other Stores  (Name: URL per line)", style=discord.TextStyle.paragraph,
                                placeholder="Humble: https://...\nEpic: https://...\nEA: https://...", required=False, max_length=500)

    def __init__(self, state: WizardState):
        super().__init__(state)
        if state.steam_url:    self.steam_url.default    = state.steam_url
        if state.gog_url:      self.gog_url.default      = state.gog_url
        if state.itad_url:     self.itad_url.default     = state.itad_url
        if state.other_stores: self.other_stores.default = state.other_stores

    async def on_submit(self, interaction: discord.Interaction):
        self._state.steam_url    = self.steam_url.value
        self._state.gog_url      = self.gog_url.value
        self._state.itad_url     = self.itad_url.value
        self._state.other_stores = self.other_stores.value
        if any([self._state.steam_url, self._state.gog_url,
                self._state.itad_url, self._state.other_stores]):
            self._state.filled.add("stores")
        else:
            self._state.filled.discard("stores")
        await self._wizard_refresh(interaction)


class OtherLinksModal(_WizardSectionModal, title="🌐 Other Links & Image"):
    image_url = ui.TextInput(
        label="Cover Image URL",
        placeholder="https://... (shown as embed thumbnail and forum post preview)",
        required=False, max_length=500,
    )
    trailer_url = ui.TextInput(label="Trailer URL  (required)",  placeholder="https://youtube.com/watch?v=...", required=True, max_length=300)
    website_url = ui.TextInput(label="Website URL",  placeholder="https://...", required=False, max_length=200)
    mods = ui.TextInput(
        label="Mod Links  (Name: URL per line)",
        style=discord.TextStyle.paragraph,
        placeholder="Nexus Mods: https://nexusmods.com/game/...\nSteam Workshop: https://...",
        required=False, max_length=400,
    )
    other_links_raw = ui.TextInput(
        label="Other Links  (Name: URL per line)",
        style=discord.TextStyle.paragraph,
        placeholder="Reddit: https://...\nDiscord: https://...\nSteamDB: https://...",
        required=False, max_length=400,
    )

    def __init__(self, state: WizardState):
        super().__init__(state)
        if state.image_url:       self.image_url.default       = state.image_url
        if state.trailer_url:     self.trailer_url.default     = state.trailer_url
        if state.website_url:     self.website_url.default     = state.website_url
        if state.mods:            self.mods.default            = state.mods
        if state.other_links_raw: self.other_links_raw.default = state.other_links_raw

    async def on_submit(self, interaction: discord.Interaction):
        self._state.image_url       = self.image_url.value.strip()
        self._state.trailer_url     = self.trailer_url.value.strip()
        self._state.website_url     = self.website_url.value.strip()
        self._state.mods            = self.mods.value.strip()
        self._state.other_links_raw = self.other_links_raw.value.strip()
        if any([self._state.image_url, self._state.trailer_url, self._state.website_url,
                self._state.mods, self._state.other_links_raw]):
            self._state.filled.add("links")
        else:
            self._state.filled.discard("links")
        await self._wizard_refresh(interaction)


class DetailsModal(_WizardSectionModal, title="🏢 Developer, Publisher & Genres"):
    developer = ui.TextInput(label="Developer", placeholder="e.g. FromSoftware", required=False, max_length=100)
    publisher = ui.TextInput(label="Publisher", placeholder="e.g. Bandai Namco", required=False, max_length=100)
    genres    = ui.TextInput(label="Genres  (comma separated)", placeholder="e.g. Action, RPG, Open World", required=False, max_length=100)

    def __init__(self, state: WizardState):
        super().__init__(state)
        if state.developer: self.developer.default = state.developer
        if state.publisher: self.publisher.default = state.publisher
        if state.genres:    self.genres.default    = state.genres

    async def on_submit(self, interaction: discord.Interaction):
        self._state.developer = self.developer.value.strip()
        self._state.publisher = self.publisher.value.strip()
        self._state.genres    = self.genres.value.strip()
        if any([self._state.developer, self._state.publisher, self._state.genres]):
            self._state.filled.add("details")
        else:
            self._state.filled.discard("details")
        await self._wizard_refresh(interaction)


class AutoFillModal(_WizardSectionModal, title="🔍 Auto-Fill from Web"):
    query = ui.TextInput(
        label="Game title",
        placeholder="Used to find the game on Steam (and on IGDB for ratings)",
        required=True, max_length=100,
    )
    steam_ref = ui.TextInput(
        label="Steam URL or App ID  (optional)",
        placeholder="Leave blank to search Steam by title",
        required=False, max_length=200,
    )
    itad_ref = ui.TextInput(
        label="ITAD URL  (optional, adds other stores)",
        placeholder="https://isthereanydeal.com/game/...  (blank = found via Steam / title)",
        required=False, max_length=200,
    )

    def __init__(self, state: WizardState):
        super().__init__(state)
        self.query.default = state.game_title
        if state.steam_url:
            self.steam_ref.default = state.steam_url
        if state.itad_url:
            self.itad_ref.default = state.itad_url

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await _run_autofill(
            self._state,
            title=self.query.value.strip(),
            steam_ref=self.steam_ref.value.strip(),
            itad_ref=self.itad_ref.value.strip(),
            interaction=interaction,
        )


async def _run_autofill(
    state:       WizardState,
    title:       str,
    steam_ref:   str,
    interaction: discord.Interaction,
    itad_ref:    str = "",
) -> None:
    """
    Fetch from Steam (blurb, cover, release, players, reviews, dev/publisher/genres,
    controller, anti-cheat, VR, disk, modes, PEGI/ESRB/Metacritic), ProtonDB (Linux),
    SteamDB (last patch date) and IGDB (fallback for ratings).
    Only empty fields are filled — anything already set is reported as skipped.
    The App ID comes from the URL/ID field, or is looked up on Steam by title.
    """
    filled:  list[str] = []
    skipped: list[str] = []

    def _apply(field: str, value: str, label: str) -> None:
        if not getattr(state, field):
            setattr(state, field, value)
            filled.append(label)
        else:
            skipped.append(label)

    try:
        async with aiohttp.ClientSession() as session:
            # ── Resolve the Steam App ID ───────────────────────────────────
            match_line = ""
            m = re.search(r"/app/(\d+)", steam_ref) or re.fullmatch(r"(\d+)", steam_ref)
            if steam_ref and not m:
                await interaction.followup.send(
                    "❌ Couldn't read a Steam App ID from that — paste a store URL or just the number, "
                    "or clear the field to search by title.", ephemeral=True,
                )
                return
            if m:
                app_id = m.group(1)
            else:
                hit = await _search_steam(title, session)
                if not hit:
                    await interaction.followup.send(
                        f"⚠️ Nothing found on Steam for **{title}** — add the Steam URL and try again.",
                        ephemeral=True,
                    )
                    return
                app_id, steam_name = hit
                match_line = f"🔎 Matched on Steam: **{steam_name}** (`{app_id}`) — wrong game? Re-run with the URL."

            results = await asyncio.gather(
                _fetch_steam_players(app_id, session),
                _fetch_steam_details(app_id, session),
                _fetch_steam_reviews(app_id, session),
                _fetch_protondb(app_id, session),
                _fetch_igdb(title, session),
                _fetch_steamdb_last_update(app_id, session),
                return_exceptions=True,
            )
        players_d, details_d, reviews_d, proton_d, igdb_d, steamdb_d = (
            r if isinstance(r, dict) else {} for r in results
        )
        steam_failed = details_d.get("_failed", "")
        steam_ok     = bool(details_d) and not steam_failed

        # ── ITAD: resolve the game, then pull the store links ──────────────
        itad_note  = ""
        itad_game: dict | None = None
        itad_slug  = extract_itad_slug(itad_ref) if itad_ref else None
        if itad_ref and not itad_slug:
            itad_note = "⚠️ Couldn't read a game slug from that ITAD link — expected `isthereanydeal.com/game/<slug>/`."
        if not itad_slug and state.itad_url:
            itad_slug = extract_itad_slug(state.itad_url)
        try:
            if itad_slug:
                cands = await itad_api.search_game(itad_slug.replace("-", " "))
                itad_game = _best_match(itad_slug, cands or [])
            if not itad_game:
                itad_game = await itad_api.lookup_by_steam_appid(app_id)
            if not itad_game:
                cands = await itad_api.search_game(title)
                want  = _norm_title(title)
                itad_game = next((c for c in (cands or []) if _norm_title(c.get("title", "")) == want), None)
        except Exception as e:
            log.warning(f"ITAD resolve failed for '{title}': {e}")
        itad_stores: dict[str, str] = {}
        if itad_game:
            itad_stores = await itad_api.fetch_store_links(itad_game["id"])
        elif not itad_note:
            itad_note = "⚠️ Couldn't find this game on ITAD — paste its ITAD link in the Auto-Fill form."

        # ── Store link + descriptive fields (Steam) ────────────────────────
        _apply("steam_url", f"https://store.steampowered.com/app/{app_id}/", "🎮 Steam link")
        if v := details_d.get("description"): _apply("description", v, "📝 Description (Steam)")
        if v := details_d.get("image"):       _apply("image_url",   v, "🖼️ Cover image (Steam)")
        if v := details_d.get("website"):     _apply("website_url", v, "🌐 Website")
        if v := details_d.get("developer"):   _apply("developer",   v, f"🏢 Developer: **{v}**")
        if v := details_d.get("publisher"):   _apply("publisher",   v, f"📦 Publisher: **{v}**")
        if v := details_d.get("genres"):      _apply("genres",      v, f"🎭 Genres: **{v}**")

        # ── Gameplay / compat / ratings ────────────────────────────────────
        if v := players_d.get("players"):    _apply("players",    v, f"👥 Players: **{v}**")
        if v := details_d.get("release"):    _apply("release",    v, f"📅 Release: **{v}**")
        if v := details_d.get("controller"): _apply("controller", v, f"🎮 Controller: **{v}**")
        if v := details_d.get("anticheat"):  _apply("anticheat",  v, f"🛡️ Anti-Cheat: **{v}**")
        if v := details_d.get("vr"):         _apply("vr",         v, f"🥽 VR: **{v}**")
        if v := details_d.get("disk"):       _apply("disk",       v, f"💿 Disk: **{v}**")
        if v := details_d.get("modes"):      _apply("modes",      v, f"🌐 Modes: **{v}**")

        # Metacritic / PEGI / ESRB — Steam is authoritative, IGDB is the fallback
        if v := details_d.get("metacritic"): _apply("metacritic", v, f"⭐ Metacritic: **{v}/100** (Steam)")
        if v := details_d.get("pegi"):       _apply("pegi",       v, f"🔞 PEGI: **{v}** (Steam)")
        if v := details_d.get("esrb"):       _apply("esrb",       v, f"🔞 ESRB: **{v}** (Steam)")
        if v := reviews_d.get("steam_reviews"): _apply("steam_reviews", v, f"👍 Steam Reviews: **{v}% positive**")
        if v := proton_d.get("linux"):       _apply("linux",      v, f"🐧 Linux: **{v}**")
        if v := steamdb_d.get("last_update"): _apply("last_update", v, f"🔄 Last Update: **{v}** (SteamDB)")
        if v := igdb_d.get("metacritic"):    _apply("metacritic", v, f"⭐ Metacritic: **{v}/100** (IGDB)")
        if v := igdb_d.get("pegi"):          _apply("pegi",       v, f"🔞 PEGI: **{v}** (IGDB)")
        if v := igdb_d.get("esrb"):          _apply("esrb",       v, f"🔞 ESRB: **{v}** (IGDB)")

        # ── Trailer: IGDB (YouTube) first, Steam store video as fallback ───
        if v := igdb_d.get("trailer") or details_d.get("trailer"):
            _apply("trailer_url", v, "🎬 Trailer")

        # ── ITAD link + other stores ───────────────────────────────────────
        if itad_game:
            slug = itad_game.get("slug") or itad_slug
            if slug:
                _apply("itad_url", f"https://isthereanydeal.com/game/{slug}/info/", "💰 ITAD link")
        if gog := itad_stores.pop("gog", None):
            _apply("gog_url", gog, "🟣 GOG link")
        have = {_store_norm(k) for k in _parse_kv(state.other_stores)}
        for key, url in itad_stores.items():
            label = STORE_SERVICES[key][1]
            if _store_norm(key) in have:
                skipped.append(f"{STORE_SERVICES[key][0]} {label}")
                continue
            # stored as "<key>: url" so build_game_embed finds the right icon/label
            state.other_stores = (state.other_stores.rstrip() + f"\n{key}: {url}").strip()
            filled.append(f"{STORE_SERVICES[key][0]} {label} link (via ITAD)")

        # ── N/A fallback for mandatory fields Steam/IGDB had nothing for ──
        # Only when Steam answered: if Steam itself failed we must not stamp
        # N/A over data that probably exists.
        na_fields: list[str] = []
        if steam_ok:
            def _na(field: str, label: str) -> None:
                if not getattr(state, field):
                    setattr(state, field, "N/A")
                    na_fields.append(label)
            if not state.pegi and not state.esrb:
                state.pegi = state.esrb = "N/A"
                na_fields.append("🔞 Age Rating")
            _na("anticheat",  "🛡️ Anti-Cheat")
            _na("controller", "🎮 Controller")
            _na("linux",      "🐧 Linux / ProtonDB")
            _na("players",    "👥 Players")
            _na("disk",       "💿 Disk Space")
            _na("modes",      "🌐 Modes")
            _na("genres",     "🎭 Genres")
            _na("developer",  "🏢 Developer")
            _na("publisher",  "📦 Publisher")

        # ── Rebuild section indicators ─────────────────────────────────────
        if state.description:
            state.filled.add("description")
        if any([state.developer, state.publisher, state.genres]):
            state.filled.add("details")
        if any([state.players, state.disk, state.modes, state.crossplay]):
            state.filled.add("gameplay")
        if any([state.release, state.last_update, state.pegi, state.esrb,
                state.metacritic, state.steam_reviews]):
            state.filled.add("ratings")
        if _compat_filled(state):
            state.filled.add("compat")
        if any([state.steam_url, state.gog_url, state.itad_url, state.other_stores]):
            state.filled.add("stores")
        if any([state.trailer_url, state.website_url, state.image_url, state.other_links_raw]):
            state.filled.add("links")

        # ── Summary (same shape as /mediapost) ─────────────────────────────
        lines: list[str] = []
        if match_line:
            lines.append(match_line + "\n")
        if filled:
            lines.append("✅ **Auto-filled:**")
            lines.extend(f"  · {f}" for f in filled)
        if skipped:
            lines.append("\n⏭️ **Skipped** *(already set)*:")
            lines.extend(f"  · {f}" for f in skipped)
        if na_fields:
            lines.append("\n🈚 **Set to N/A** *(nothing found — change manually if you know better)*:")
            lines.extend(f"  · {f}" for f in na_fields)
        if steam_failed:
            lines.append(f"\n⚠️ **Steam data missing:** {steam_failed}. Wait a minute and run Auto-Fill again — "
                         "N/A was **not** applied to avoid hiding real data.")
        if itad_note:
            lines.append(f"\n{itad_note}")
        if not state.trailer_url:
            lines.append("\n🎬 **No trailer found** — a trailer link is required; add it under 🌐 Other Links.")
        if not filled and not skipped and not na_fields:
            lines.append("⚠️ Nothing found — try refining the title or filling in manually.")
        if not _IGDB_CLIENT_ID:
            lines.append("\n-# ℹ️ IGDB not configured — only Steam ratings were used (no PEGI/ESRB/Metacritic fallback).")

        # Raw source dump for diagnosing misses — opt-in: set GAME_AUTOFILL_DEBUG=1
        if os.getenv("GAME_AUTOFILL_DEBUG"):
            def _src(label: str, d: dict) -> str:
                return f"❌ {label}: no data" if not d else f"✅ {label}: " + ", ".join(f"{k}={v!r}" for k, v in d.items())
            lines.append("\n-# **Raw API results:**")
            for label, d in (("Steam Players", players_d), ("Steam Details", details_d), ("Steam Reviews", reviews_d),
                             ("ProtonDB", proton_d), ("IGDB", igdb_d), ("SteamDB", steamdb_d),
                             ("ITAD", {"game": (itad_game or {}).get("slug", ""), **itad_stores})):
                lines.append(f"-# {_src(label, d)}")

        await interaction.followup.send("\n".join(lines)[:1990], ephemeral=True)
        await state.origin.edit_original_response(content=state.status_text(), view=WizardView(state))

    except Exception as e:
        log.error(f"Auto-fill error: {e}", exc_info=True)
        await interaction.followup.send(f"❌ Auto-fill error: `{e}`", ephemeral=True)


# ---------------------------------------------------------------------------
# Wizard view — the control panel with section buttons + dropdown selects
# ---------------------------------------------------------------------------

def _compat_filled(state: "WizardState") -> bool:
    return any([state.linux, state.anticheat, state.controller, state.vr])


class WizardView(discord.ui.View):
    def __init__(self, state: WizardState):
        super().__init__(timeout=600)
        self._state = state
        _f = state.filled
        if "description" in _f: self.btn_description.style = discord.ButtonStyle.success
        if "details"     in _f: self.btn_details.style     = discord.ButtonStyle.success
        if "ratings"     in _f: self.btn_ratings.style     = discord.ButtonStyle.success
        if "gameplay"    in _f: self.btn_gameplay.style    = discord.ButtonStyle.success
        if "compat"      in _f: self.btn_compat.style      = discord.ButtonStyle.success
        if "stores"      in _f: self.btn_stores.style      = discord.ButtonStyle.success
        if "links"       in _f: self.btn_links.style       = discord.ButtonStyle.success
        # Rows 2-4: quick-access dropdowns always visible in the main wizard
        self.add_item(_LinuxSelect(state, row=2))
        self.add_item(_CrossplaySelect(state, row=3))
        self.add_item(_ModesSelect(state, row=4))

    # ── Row 0: section buttons ────────────────────────────────────────────
    @discord.ui.button(label="📝 Description", style=discord.ButtonStyle.secondary, row=0)
    async def btn_description(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(DescriptionModal(self._state))

    @discord.ui.button(label="⭐ Ratings", style=discord.ButtonStyle.secondary, row=0)
    async def btn_ratings(self, interaction: discord.Interaction, _: discord.ui.Button):
        """Opens the Ratings sub-view (PEGI/ESRB dropdowns + date/scores modal)."""
        await interaction.response.defer()
        await self._state.origin.edit_original_response(
            content=(
                f"## 🎮 {self._state.game_title}  ·  ⭐ Ratings\n\n"
                "Set PEGI and/or ESRB via the dropdowns below.\n"
                "Click **📝 Date & Scores…** for release date, Metacritic, and Steam reviews.\n"
                "Click **🔙 Back** when done."
            ),
            view=_RatingsView(self._state),
        )

    @discord.ui.button(label="🎮 Gameplay", style=discord.ButtonStyle.secondary, row=0)
    async def btn_gameplay(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(GameplayModal(self._state))

    @discord.ui.button(label="🛡️ Compat", style=discord.ButtonStyle.secondary, row=0)
    async def btn_compat(self, interaction: discord.Interaction, _: discord.ui.Button):
        """Opens the Compat sub-view (VR / Controller / Anti-Cheat dropdowns + mod links)."""
        await interaction.response.defer()
        await self._state.origin.edit_original_response(
            content=(
                f"## 🎮 {self._state.game_title}  ·  🛡️ Compatibility\n\n"
                "Use the dropdowns for VR, Controller, and Anti-Cheat.\n"
                "Use **🌐 Other Links** in the main toolbar to add mod links.\n"
                "Click **🔙 Back** when done."
            ),
            view=_CompatView(self._state),
        )

    @discord.ui.button(label="🏢 Dev & Genres", style=discord.ButtonStyle.secondary, row=0)
    async def btn_details(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(DetailsModal(self._state))

    # ── Row 1: links + actions ────────────────────────────────────────────
    @discord.ui.button(label="🏪 Store Links", style=discord.ButtonStyle.secondary, row=1)
    async def btn_stores(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(StoreLinksModal(self._state))

    @discord.ui.button(label="🌐 Other Links", style=discord.ButtonStyle.secondary, row=1)
    async def btn_links(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(OtherLinksModal(self._state))

    @discord.ui.button(label="🔍 Auto-Fill", style=discord.ButtonStyle.primary, row=1)
    async def btn_autofill(self, interaction: discord.Interaction, _: discord.ui.Button):
        """Opens the Auto-Fill modal — works from a title alone, a Steam URL isn't required."""
        await interaction.response.send_modal(AutoFillModal(self._state))

    @discord.ui.button(label="👁️ Preview", style=discord.ButtonStyle.secondary, row=1)
    async def btn_preview(self, interaction: discord.Interaction, _: discord.ui.Button):
        if not self._state.description:
            await interaction.response.send_message("❌ Fill in **Description** first.", ephemeral=True)
            return
        embed = build_game_embed(
            **self._state.to_embed_args(),
            guild=interaction.guild,
            title=self._state.game_title,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="✅ Publish", style=discord.ButtonStyle.success, row=1)
    async def btn_publish(self, interaction: discord.Interaction, _: discord.ui.Button):
        if not self._state.description:
            await interaction.response.send_message("❌ Fill in **Description** first.", ephemeral=True)
            return
        if not self._state.trailer_url.strip().lower().startswith("http"):
            await interaction.response.send_message(
                "❌ A **Trailer** link is required — add one under **🌐 Other Links** "
                "(🔍 Auto-Fill tries to find it).", ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            embed = build_game_embed(
                **self._state.to_embed_args(),
                guild=interaction.guild,
                title=self._state.game_title,
            )
            if self._state.thread is not None:
                # /gameedit — locate and update the bot's embed message.
                # Pass attachments=[] to clear any old file attachment that
                # would otherwise show as a standalone image alongside the embed.
                bot_id = interaction.client.user.id  # type: ignore[union-attr]
                target: discord.Message | None = None
                async for msg in self._state.thread.history(limit=50, oldest_first=True):
                    if msg.author.id == bot_id and msg.embeds:
                        target = msg
                        break
                if target is None:
                    try:
                        target = await self._state.thread.fetch_message(self._state.thread.id)
                    except discord.NotFound:
                        await interaction.followup.send(
                            "❌ Couldn't find the embed. Use `/gamepost` first.", ephemeral=True
                        )
                        return
                apply_rating_field(embed, self._state.thread.id)
                await target.edit(embed=embed, attachments=[], view=RatingView())
                note = ""
                try:
                    missing = find_missing(embed)
                    forum   = self._state.thread.parent or await interaction.client.fetch_channel(FORUM_CHANNEL_ID)
                    await sync_incomplete_tag(self._state.thread, forum, missing)
                    if missing:
                        note = f"\n🏷️ Still incomplete — missing: {describe_missing(missing)}"
                except Exception as e:
                    log.warning(f"Incomplete-tag sync failed: {e}")
                await interaction.followup.send("✅ Game post updated!" + note, ephemeral=True)
                log.info(f"Thread '{self._state.game_title}' updated by {interaction.user}")
            else:
                # /gamepost — create the new forum thread.
                # The embed's thumbnail URL is enough for Discord to render the
                # image in the embed and use it as the forum channel-list preview.
                # No need to download and re-attach the image as a file.
                assert self._state.forum is not None
                missing  = find_missing(embed)
                tag      = self._state.forum.get_tag(INCOMPLETE_TAG_ID) if missing else None
                kwargs   = {"applied_tags": [tag]} if tag else {}
                apply_rating_field(embed)
                thread = await self._state.forum.create_thread(
                    name=self._state.game_title, embed=embed, view=RatingView(), **kwargs
                )
                note = f"\n🏷️ Tagged incomplete — missing: {describe_missing(missing)}" if missing else ""
                await interaction.followup.send(
                    f"✅ Game post created: {thread.thread.mention}" + note, ephemeral=True
                )
                log.info(f"Forum thread '{self._state.game_title}' created by {interaction.user}")

            # Disable all buttons after a successful publish
            self.stop()
            for child in self.children:
                child.disabled = True  # type: ignore[union-attr]
            await self._state.origin.edit_original_response(
                content=f"✅ **{self._state.game_title}** — published.",
                view=self,
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "❌ Permission error — couldn't edit that message.", ephemeral=True
            )
        except Exception as e:
            log.error(f"Wizard publish error: {e}", exc_info=True)
            await interaction.followup.send(f"❌ Something went wrong: `{e}`", ephemeral=True)

    async def on_timeout(self) -> None:
        try:
            self.stop()
            for child in self.children:
                child.disabled = True  # type: ignore[union-attr]
            await self._state.origin.edit_original_response(
                content="⏱️ Wizard timed out — run the command again to continue.",
                view=self,
            )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Dropdown selects
# ---------------------------------------------------------------------------

# Helper — one shared callback body for all selects that live inside a sub-view.
# The `view_factory` callable returns the view to show after the selection.
async def _select_callback(
    interaction: discord.Interaction,
    state: WizardState,
    view_factory,
) -> None:
    await interaction.response.defer()
    await state.origin.edit_original_response(
        content=state.status_text(), view=view_factory(state)
    )


# ── PEGI ──────────────────────────────────────────────────────────────────────
class _PEGISelect(discord.ui.Select):
    _OPTS = [
        ("3",  "PEGI 3  — Suitable for all ages"),
        ("7",  "PEGI 7  — Mild violence / fear"),
        ("12", "PEGI 12 — Mild swearing / fantasy violence"),
        ("16", "PEGI 16 — Realistic violence / adult themes"),
        ("18", "PEGI 18 — Adults only"),
        ("N/A", "N/A — No PEGI rating"),
    ]

    def __init__(self, state: WizardState, row: int = 0):
        cur = state.pegi
        super().__init__(
            placeholder="🔞 PEGI Rating",
            options=[discord.SelectOption(label=l, value=l.split()[0], description=d, default=cur == l.split()[0]) for l, d in self._OPTS],
            row=row,
        )
        self._state = state

    async def callback(self, interaction: discord.Interaction):
        self._state.pegi = self.values[0]
        if any([self._state.release, self._state.pegi, self._state.esrb,
                self._state.metacritic, self._state.steam_reviews]):
            self._state.filled.add("ratings")
        await _select_callback(interaction, self._state, _RatingsView)


# ── ESRB ──────────────────────────────────────────────────────────────────────
class _ESRBSelect(discord.ui.Select):
    _OPTS = [
        ("E",    "Everyone — All ages"),
        ("E10+", "Everyone 10+ — Mild cartoon violence"),
        ("T",    "Teen — Violence, mild language"),
        ("M",    "Mature 17+ — Intense violence / adult themes"),
        ("AO",   "Adults Only 18+ — Explicit content"),
        ("RP",   "Rating Pending"),
        ("N/A",  "N/A — No ESRB rating"),
    ]

    def __init__(self, state: WizardState, row: int = 1):
        cur = state.esrb
        super().__init__(
            placeholder="🔞 ESRB Rating",
            options=[discord.SelectOption(label=l, value=l, description=d, default=cur == l) for l, d in self._OPTS],
            row=row,
        )
        self._state = state

    async def callback(self, interaction: discord.Interaction):
        self._state.esrb = self.values[0]
        if any([self._state.release, self._state.pegi, self._state.esrb,
                self._state.metacritic, self._state.steam_reviews]):
            self._state.filled.add("ratings")
        await _select_callback(interaction, self._state, _RatingsView)


# ── Linux / ProtonDB ───────────────────────────────────────────────────────────
class _LinuxSelect(discord.ui.Select):
    _OPTS = [
        ("Platinum", "✅ Runs perfectly out of the box"),
        ("Gold",     "🥇 Runs with minor tweaks"),
        ("Silver",   "⚠️  Runs with some issues"),
        ("Bronze",   "🟫 Runs but major issues"),
        ("Borked",   "❌ Does not run"),
        ("Native",   "🐧 Native Linux build"),
        ("N/A",      "No ProtonDB data / not applicable"),
    ]

    def __init__(self, state: WizardState, row: int = 2):
        cur = state.linux
        super().__init__(
            placeholder="🐧 Linux / Proton Rating",
            options=[discord.SelectOption(label=l, value=l, description=d, default=cur == l) for l, d in self._OPTS],
            row=row,
        )
        self._state = state

    async def callback(self, interaction: discord.Interaction):
        self._state.linux = self.values[0]   # store plain label, no emoji
        if _compat_filled(self._state): self._state.filled.add("compat")
        await _select_callback(interaction, self._state, WizardView)


# ── VR Support ────────────────────────────────────────────────────────────────
class _VRSelect(discord.ui.Select):
    _OPTS = [
        ("No VR",       "No VR support"),
        ("Optional VR", "VR is optional — also playable without"),
        ("Standard VR", "Full VR support (standard headsets)"),
        ("Modded VR",   "VR via community mods only"),
        ("VR Required", "VR headset required to play"),
    ]

    def __init__(self, state: WizardState, row: int = 0):
        cur = state.vr
        super().__init__(
            placeholder="🥽 VR Support",
            options=[discord.SelectOption(label=l, value=l, description=d, default=cur == l) for l, d in self._OPTS],
            row=row,
        )
        self._state = state

    async def callback(self, interaction: discord.Interaction):
        self._state.vr = self.values[0]
        if _compat_filled(self._state): self._state.filled.add("compat")
        await _select_callback(interaction, self._state, _CompatView)


# ── Game Modes (multi-select) ─────────────────────────────────────────────────
class _ModesSelect(discord.ui.Select):
    _OPTS = [
        ("Singleplayer",   "Solo campaign / story mode"),
        ("Multiplayer",    "Online or local multiplayer"),
        ("Co-op",          "Cooperative play"),
        ("PvP",            "Player vs Player"),
        ("Battle Royale",  "Last-player-standing format"),
        ("MMO",            "Massively multiplayer online"),
        ("Sandbox",        "Open-ended / sandbox play"),
        ("Roguelike",      "Procedural / permadeath runs"),
    ]

    def __init__(self, state: WizardState, row: int = 2):
        cur_modes = {m.strip() for m in state.modes.split(",")} if state.modes else set()
        super().__init__(
            placeholder="🌐 Game Modes  (pick all that apply)",
            options=[
                discord.SelectOption(label=l, value=l, description=d, default=l in cur_modes)
                for l, d in self._OPTS
            ],
            min_values=0,
            max_values=len(self._OPTS),
            row=row,
        )
        self._state = state

    async def callback(self, interaction: discord.Interaction):
        self._state.modes = ", ".join(self.values) if self.values else ""
        if any([self._state.players, self._state.disk, self._state.modes, self._state.crossplay]):
            self._state.filled.add("gameplay")
        else:
            self._state.filled.discard("gameplay")
        await _select_callback(interaction, self._state, WizardView)


# ── Controller ────────────────────────────────────────────────────────────────
class _ControllerSelect(discord.ui.Select):
    def __init__(self, state: WizardState, row: int = 1):
        cur = state.controller
        super().__init__(
            placeholder="🎮 Controller Support",
            options=[
                discord.SelectOption(label="Full",    value="Full",    description="Full controller support", default=cur == "Full"),
                discord.SelectOption(label="Partial", value="Partial", description="Partial / limited support", default=cur == "Partial"),
                discord.SelectOption(label="None",    value="None",    description="No controller support",   default=cur == "None"),
                discord.SelectOption(label="N/A",     value="N/A",     description="Unknown / not applicable", default=cur == "N/A"),
            ],
            row=row,
        )
        self._state = state

    async def callback(self, interaction: discord.Interaction):
        self._state.controller = self.values[0]
        if _compat_filled(self._state): self._state.filled.add("compat")
        await _select_callback(interaction, self._state, _CompatView)


# ── Anti-Cheat ────────────────────────────────────────────────────────────────
class _AntiCheatSelect(discord.ui.Select):
    _OPTS = [
        ("None",     "No anti-cheat"),
        ("EAC",      "Easy Anti-Cheat"),
        ("BattlEye", "BattlEye"),
        ("Vanguard", "Riot Vanguard"),
        ("VAC",      "Valve Anti-Cheat"),
        ("Other",    "Other / unlisted"),
        ("N/A",      "N/A — Unknown / not applicable"),
    ]

    def __init__(self, state: WizardState, row: int = 2):
        cur = state.anticheat
        super().__init__(
            placeholder="🛡️ Anti-Cheat",
            options=[discord.SelectOption(label=l, value=l, description=d, default=cur == l) for l, d in self._OPTS],
            row=row,
        )
        self._state = state

    async def callback(self, interaction: discord.Interaction):
        self._state.anticheat = self.values[0]
        if _compat_filled(self._state): self._state.filled.add("compat")
        await _select_callback(interaction, self._state, _CompatView)


# ── Crossplay ─────────────────────────────────────────────────────────────────
class _CrossplaySelect(discord.ui.Select):
    _OPTS = [
        ("Yes",       "Full crossplay across all platforms"),
        ("No",        "No crossplay"),
        ("PC Only",   "PC platforms only (Steam/Epic/etc.)"),
        ("Xbox + PC", "Xbox and PC crossplay"),
        ("PS + PC",   "PlayStation and PC crossplay"),
    ]

    def __init__(self, state: WizardState, row: int = 3):
        cur = state.crossplay
        super().__init__(
            placeholder="↔️ Crossplay",
            options=[discord.SelectOption(label=l, value=l, description=d, default=cur == l) for l, d in self._OPTS],
            row=row,
        )
        self._state = state

    async def callback(self, interaction: discord.Interaction):
        self._state.crossplay = self.values[0]
        if any([self._state.players, self._state.disk,
                self._state.modes, self._state.crossplay]):
            self._state.filled.add("gameplay")
        await _select_callback(interaction, self._state, WizardView)


# ---------------------------------------------------------------------------
# Sub-views (Ratings, Compat) — opened from main WizardView section buttons
# ---------------------------------------------------------------------------

class _RatingsView(discord.ui.View):
    """Shown when user clicks ⭐ Ratings — PEGI/ESRB dropdowns + modal for scores/date."""

    def __init__(self, state: WizardState):
        super().__init__(timeout=600)
        self._state = state
        self.add_item(_PEGISelect(state, row=0))
        self.add_item(_ESRBSelect(state, row=1))

    @discord.ui.button(label="📝 Date & Scores…", style=discord.ButtonStyle.secondary, row=2)
    async def btn_modal(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(RatingsModal(self._state))

    @discord.ui.button(label="🔙 Back", style=discord.ButtonStyle.secondary, row=2)
    async def btn_back(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.defer()
        await self._state.origin.edit_original_response(
            content=self._state.status_text(), view=WizardView(self._state)
        )

    async def on_timeout(self) -> None:
        try:
            for child in self.children:
                child.disabled = True  # type: ignore[union-attr]
            await self._state.origin.edit_original_response(view=self)
        except Exception:
            pass


class _CompatView(discord.ui.View):
    """Shown when user clicks 🛡️ Compat — VR / Controller / Anti-Cheat dropdowns."""

    def __init__(self, state: WizardState):
        super().__init__(timeout=600)
        self._state = state
        self.add_item(_VRSelect(state, row=0))
        self.add_item(_ControllerSelect(state, row=1))
        self.add_item(_AntiCheatSelect(state, row=2))

    @discord.ui.button(label="🔙 Back", style=discord.ButtonStyle.secondary, row=3)
    async def btn_back(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.defer()
        await self._state.origin.edit_original_response(
            content=self._state.status_text(), view=WizardView(self._state)
        )

    async def on_timeout(self) -> None:
        try:
            for child in self.children:
                child.disabled = True  # type: ignore[union-attr]
            await self._state.origin.edit_original_response(view=self)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Command registration
# ---------------------------------------------------------------------------

def setup_game_post_command(tree: app_commands.CommandTree, guild: discord.Object | None = None) -> None:
    kwargs = {"guild": guild} if guild else {}

    @tree.command(name="gamepost", description="Create a new game post in the games forum", **kwargs)
    @app_commands.describe(title="Game title — becomes the forum thread name and embed title")
    async def gamepost(interaction: discord.Interaction, title: str):
        if not interaction.user.guild_permissions.manage_messages:  # type: ignore[union-attr]
            await interaction.response.send_message("❌ You need **Manage Messages** permission.", ephemeral=True)
            return
        forum = interaction.client.get_channel(FORUM_CHANNEL_ID)
        if forum is None:
            try:
                forum = await interaction.client.fetch_channel(FORUM_CHANNEL_ID)
            except Exception as e:
                await interaction.response.send_message(f"❌ Couldn't find the forum: `{e}`", ephemeral=True)
                return
        if not isinstance(forum, discord.ForumChannel):
            await interaction.response.send_message("❌ `FORUM_CHANNEL_ID` isn't a Forum channel.", ephemeral=True)
            return
        state = WizardState(game_title=title, origin=interaction, thread=None, forum=forum)
        await interaction.response.send_message(
            content=state.status_text(), view=WizardView(state), ephemeral=True,
        )

    @tree.command(name="gameedit", description="Update the embed on an existing game post — run inside the thread", **kwargs)
    async def gameedit(interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_messages:  # type: ignore[union-attr]
            await interaction.response.send_message("❌ You need **Manage Messages** permission.", ephemeral=True)
            return
        channel = interaction.channel
        # Use parent_id (always available) instead of channel.parent (requires cache).
        if not isinstance(channel, discord.Thread) or channel.parent_id != FORUM_CHANNEL_ID:
            await interaction.response.send_message("❌ Run `/gameedit` inside a game forum thread.", ephemeral=True)
            return
        bot_id = interaction.client.user.id  # type: ignore[union-attr]
        target: discord.Message | None = None
        async for msg in channel.history(limit=50, oldest_first=True):
            if msg.author.id == bot_id and msg.embeds:
                target = msg
                break
        if target and target.embeds:
            state = WizardState.from_embed(target.embeds[0], channel.name, interaction, channel)
        else:
            state = WizardState(game_title=channel.name, origin=interaction, thread=channel, forum=None)
        await interaction.response.send_message(
            content=state.status_text(), view=WizardView(state), ephemeral=True,
        )

    @tree.command(name="gamemigrate", description="Convert an old plain-text game post to an embed — run inside the thread", **kwargs)
    async def gamemigrate(interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_messages:  # type: ignore[union-attr]
            await interaction.response.send_message("❌ You need **Manage Messages** permission.", ephemeral=True)
            return
        channel = interaction.channel
        # Use parent_id (always available) instead of channel.parent (requires cache).
        if not isinstance(channel, discord.Thread) or channel.parent_id != FORUM_CHANNEL_ID:
            await interaction.response.send_message("❌ Run `/gamemigrate` inside a game forum thread.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        target: discord.Message | None = None
        try:
            starter = await channel.fetch_message(channel.id)
            if starter.content and "▬▬▬" in starter.content:
                target = starter
        except discord.NotFound:
            pass
        if target is None:
            async for msg in channel.history(limit=30, oldest_first=True):
                if msg.content and "▬▬▬" in msg.content:
                    target = msg
                    break

        if target is None:
            await interaction.followup.send(
                "❌ Couldn't find an old-format post in this thread.\n"
                "Make sure the message uses the `▬▬▬` dividers from the original template.",
                ephemeral=True,
            )
            return

        desc, game_info, platform, store_links, other_links = parse_legacy_post(target.content)
        if not desc:
            await interaction.followup.send(
                "❌ Found the old post but couldn't parse a description.\n"
                "Use `/gameedit` to fill in the embed manually instead.",
                ephemeral=True,
            )
            return

        # Detect image from the original message:
        # 1. Check link-preview embeds first (external URLs — always stable)
        # 2. For starter messages (not deleted), also check direct attachments
        detected_image: str | None = None
        for emb in target.embeds:
            if emb.image and emb.image.url:
                detected_image = emb.image.url
                break
            if emb.thumbnail and emb.thumbnail.url:
                detected_image = emb.thumbnail.url
                break
        if not detected_image:
            for att in target.attachments:
                if att.content_type and att.content_type.startswith("image/"):
                    detected_image = att.url   # may expire if message is deleted
                    break

        # Append detected image as a thumbnail key so build_game_embed picks it up
        if detected_image:
            other_links = (other_links + f"\nthumbnail: {detected_image}").strip()

        embed = build_game_embed(
            desc, game_info, platform, store_links, other_links,
            guild=interaction.guild,
            title=channel.name,
        )
        is_starter = target.id == channel.id

        if is_starter:
            await channel.send(embed=embed)
            await interaction.followup.send(
                "✅ Embed posted!\n\n"
                "⚠️ The original text post is the thread's starter message — the bot can't delete it "
                "without removing the whole thread. You can delete it manually now.",
                ephemeral=True,
            )
        else:
            try:
                await target.delete()
            except discord.Forbidden:
                log.warning(f"Couldn't delete message {target.id} in '{channel.name}'")
            await channel.send(embed=embed)
            await interaction.followup.send("✅ Old post replaced with embed!", ephemeral=True)

        log.info(f"Legacy post migrated in '{channel.name}' by {interaction.user} (starter={is_starter})")

    log.info("✅ /gamepost, /gameedit, and /gamemigrate registered")
