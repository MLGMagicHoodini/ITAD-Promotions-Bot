"""
media_post.py — Slash commands for movie/show/anime embeds in the media forum.

  /mediapost title:<name>   Create a new forum thread with a media embed
  /mediaedit                Edit the embed of an existing thread (run inside it)

Both require Manage Messages.

Auto-fill sources (all optional — set env vars to enable):
  TMDB_API_KEY  → description, poster, genres, runtime/episodes, release year
  OMDB_API_KEY  → IMDB score, Tomatometer, Metascore, age rating
                   (free tier: https://www.omdbapi.com/apikey.aspx)
  RT search API → Popcornmeter  (no key — scraped)
  Metacritic    → User Score    (no key — scraped, best-effort)
  Jikan/MAL     → MAL score, anime synopsis/episodes  (no key)
"""

import asyncio
import re
import aiohttp
import discord
from discord import app_commands, ui
from dataclasses import dataclass, field as _dc_field
from config import MEDIA_FORUM_CHANNEL_ID, TMDB_API_KEY, OMDB_API_KEY
from logger import setup_logger
from ratings import RatingView, apply_rating_field

log = setup_logger("media_post")

EMBED_COLOR   = 0xE8B84B   # warm gold — distinct from game embed's blurple
SEP           = "  ·  "
TMDB_BASE     = "https://api.themoviedb.org/3"
TMDB_IMG_BASE = "https://image.tmdb.org/t/p/w500"

# ---------------------------------------------------------------------------
# Lookup tables
# ---------------------------------------------------------------------------

# key: (guild_emoji_name, unicode_fallback, display_label)
STREAMING_SERVICES: dict[str, tuple[str, str, str]] = {
    "prime":       ("Prime",    "🎬", "Prime Video"),
    "netflix":     ("Netflix",  "🔴", "Netflix"),
    "hbo":         ("HBO",      "💜", "Max"),
    "disney":      ("Disney",   "✨", "Disney+"),
    "appletv":     ("AppleTV",  "📺", "Apple TV"),
    "sky":         ("Sky",      "🌐", "SkyShowtime"),
    "crunchyroll": ("Crunchy",  "🟠", "Crunchyroll"),
}

GENRE_EMOJI: dict[str, str] = {
    "Action":    "🔥", "Adventure": "🌍", "Animation": "🎨",
    "Biography": "📖", "Comedy":    "😂", "Crime":     "🕵️",
    "Drama":     "🎭", "Family":    "🏡", "Fantasy":   "🧙",
    "Horror":    "👻", "History":   "📜", "Music":     "🎵",
    "Musical":   "🎼", "Mystery":   "🔍", "Romance":   "💕",
    "Sci-Fi":    "🚀", "Sport":     "⚽", "Thriller":  "🔪",
    "War":       "🎖️",
}

# TMDB genre ID → our genre name (None = no equivalent, skip)
TMDB_GENRE_MAP: dict[int, str | None] = {
    28: "Action",    12: "Adventure",  16: "Animation",
    35: "Comedy",    80: "Crime",      18: "Drama",
    10751: "Family", 14: "Fantasy",    36: "History",
    27: "Horror",    10402: "Music",   10403: "Musical",
    9648: "Mystery", 10749: "Romance", 878: "Sci-Fi",
    53: "Thriller",  10752: "War",
    # TV-specific IDs
    10759: "Action",   # Action & Adventure
    10762: "Family",   # Kids
    10765: "Sci-Fi",   # Sci-Fi & Fantasy
    10768: "War",      # War & Politics
    10770: None,       # TV Movie
    99: None,          # Documentary
}

# Jikan genre name → our genre name
JIKAN_GENRE_MAP: dict[str, str] = {
    "Action": "Action", "Adventure": "Adventure", "Comedy": "Comedy",
    "Drama": "Drama",   "Fantasy": "Fantasy",     "Horror": "Horror",
    "Mystery": "Mystery", "Romance": "Romance",   "Sci-Fi": "Sci-Fi",
    "Sports": "Sport",  "Thriller": "Thriller",   "Music": "Music",
    "Historical": "History", "Military": "War",   "Suspense": "Thriller",
    "Ecchi": None,
}

# Link verb override for trailer-type links
_LINK_VERBS: dict[str, str] = {
    "trailer": "Watch ↗", "youtube": "Watch ↗",
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _emoji(guild: discord.Guild | None, *names: str, fallback: str = "") -> str:
    if guild is None:
        return fallback
    for name in names:
        found = discord.utils.find(
            lambda e, n=name.lower(): e.name.lower() == n, guild.emojis
        )
        if found:
            return str(found)
    return fallback


def _spacer(embed: discord.Embed) -> None:
    embed.add_field(name="\u200b", value="\u200b", inline=False)


# ---------------------------------------------------------------------------
# Embed builder
# ---------------------------------------------------------------------------

def build_media_embed(
    state: "MediaWizardState",
    guild: discord.Guild | None = None,
    title: str | None = None,
) -> discord.Embed:
    """
    Field layout:
      Row 0: 🔞 Age Rating  |  ⏱️/📺 Runtime or Episodes  |  (gap)
      Row 1: ⭐ IMDB         |  🍅 Tomatometer              |  🍿 Popcornmeter
      Row 2: 🟡 Metascore    |  👤 User Score               |  🌟 MAL (anime)
      Full:  🎭 Genres
      ·····  spacer
      Inl.:  streaming service links
      Full:  🔄 Sequel / Prequel
    """
    desc = state.description.strip()
    if state.release_year:
        desc += f"\n\n📅 **{state.release_year}**"

    embed = discord.Embed(title=title, description=desc, color=EMBED_COLOR)

    def _f(name: str, value: str | None, inline: bool = True) -> None:
        if value and len(embed.fields) < 25:
            embed.add_field(name=name, value=value, inline=inline)

    # ── Row 0: Age Rating | Runtime/Episodes | Studio ────────────────────
    _f("🔞 Age Rating", state.age_rating)
    if state.runtime_episodes:
        is_series = state.media_type in ("Series", "Anime") or "×" in state.runtime_episodes
        _f("📺 Episodes" if is_series else "⏱️ Runtime", state.runtime_episodes)
    _f("🏢 Studio", state.studio)

    # ── Row 1: IMDB | Tomatometer | Popcornmeter ─────────────────────────
    if state.imdb_score:
        raw = state.imdb_score.strip()
        _f("⭐ IMDB", f"{raw}/10" if raw.replace(".", "").isdigit() else raw)

    if state.rt_tomatometer:
        raw = state.rt_tomatometer.strip().rstrip("%")
        _f("🍅 Tomatometer", f"{raw}%" if raw.isdigit() else state.rt_tomatometer)

    if state.rt_popcornmeter:
        raw = state.rt_popcornmeter.strip().rstrip("%")
        _f("🍿 Popcornmeter", f"{raw}%" if raw.isdigit() else state.rt_popcornmeter)

    # ── Row 2: Metascore | User Score | MAL ──────────────────────────────
    if state.metacritic_metascore:
        raw = state.metacritic_metascore.strip()
        _f("🟡 Metascore", f"{raw}/100" if raw.isdigit() else raw)

    if state.metacritic_user:
        raw = state.metacritic_user.strip()
        _f("👤 User Score", f"{raw}/10" if raw.replace(".", "").isdigit() else raw)

    if state.mal_score:
        _f("🌟 MyAnimeList", state.mal_score)

    # ── Genres — full width ────────────────────────────────────────────────
    if state.genres:
        genre_list = [g.strip() for g in state.genres.split(",") if g.strip()]
        _f("🎭 Genres",
           SEP.join(f"{GENRE_EMOJI.get(g, '🎬')} {g}" for g in genre_list),
           inline=False)

    # ── Cast — full width ──────────────────────────────────────────────────
    _f("🎬 Cast", state.cast, inline=False)

    _spacer(embed)

    # ── Streaming links ───────────────────────────────────────────────────
    url_map = {
        "prime":       state.prime_url,
        "netflix":     state.netflix_url,
        "hbo":         state.hbo_url,
        "disney":      state.disney_url,
        "appletv":     state.appletv_url,
        "sky":         state.sky_url,
        "crunchyroll": state.crunchyroll_url,
    }
    for key, url in url_map.items():
        if not url or not url.startswith("http"):
            continue
        emoji_name, fallback, label = STREAMING_SERVICES[key]
        icon = _emoji(guild, emoji_name, emoji_name.lower(), fallback=fallback)
        _f(f"{icon} {label}", f"[Open ↗]({url})")

    # ── IMDB page ─────────────────────────────────────────────────────────
    if state.imdb_url and state.imdb_url.startswith("http"):
        icon = _emoji(guild, "IMDB", "imdb", fallback="⭐")
        _f(f"{icon} IMDB", f"[Open ↗]({state.imdb_url})")

    # ── Other / flexible links (Name: URL per line) ───────────────────────
    for line in state.other_links.strip().splitlines():
        line = line.strip()
        if not line or ":" not in line or len(embed.fields) >= 25:
            continue
        key, _, url = line.partition(":")
        key = key.strip()
        url = url.strip()
        if not url.startswith("http"):
            continue
        key_lower = key.lower().replace(" ", "")
        verb = _LINK_VERBS.get(key_lower, "Open ↗")
        if key_lower == "donflix":
            icon = _emoji(guild, "pirate_flag", "donflix", fallback="🏴‍☠️")
        elif key_lower in ("trailer", "youtube"):
            icon = "🎬"
        else:
            icon = "🔗"
        _f(f"{icon} {key}", f"[{verb}]({url})")

    # ── Sequel / Prequel — full width ──────────────────────────────────────
    if state.sequel_title:
        seq_val = (f"[{state.sequel_title}]({state.sequel_url})"
                   if state.sequel_url else state.sequel_title)
        _f("🔄 Sequel / Prequel", seq_val, inline=False)

    # ── Footer & thumbnail ─────────────────────────────────────────────────
    _TYPE_ICONS = {"Movie": "🎬", "Series": "📺", "Anime": "🌸"}
    if state.media_type:
        embed.set_footer(text=f"{_TYPE_ICONS.get(state.media_type, '🎬')}  {state.media_type}")
    if state.image_url:
        embed.set_thumbnail(url=state.image_url)

    return embed


# ---------------------------------------------------------------------------
# Wizard state
# ---------------------------------------------------------------------------

@dataclass
class MediaWizardState:
    media_title: str
    origin:      discord.Interaction
    thread:      discord.Thread | None
    forum:       discord.ForumChannel | None

    # Meta
    media_type:          str = ""   # Movie | Series | Anime
    # Description
    description:         str = ""
    # Ratings
    age_rating:          str = ""   # PG-13, R, TV-MA … (dropdown)
    imdb_score:          str = ""   # bare number "8.3"  → 8.3/10
    rt_tomatometer:      str = ""   # critic %  "91"    → 91%
    rt_popcornmeter:     str = ""   # audience %"78"    → 78%
    metacritic_metascore: str = ""  # critic 0-100 "80" → 80/100
    metacritic_user:     str = ""   # user 0-10  "7.4"  → 7.4/10
    mal_score:           str = ""   # MAL score  "8.6"
    # Details
    runtime_episodes:    str = ""   # "2h 14min"  or  "12 × 24min"
    release_year:        str = ""
    sequel_title:        str = ""
    sequel_url:          str = ""
    # Cast & Studio
    studio:              str = ""   # "Pixar, Walt Disney Pictures"
    cast:                str = ""   # "Leonardo DiCaprio, Kate Winslet"
    # Genres
    genres:              str = ""   # "Action, Drama, Thriller"
    # Streaming links
    prime_url:           str = ""
    netflix_url:         str = ""
    hbo_url:             str = ""
    disney_url:          str = ""
    appletv_url:         str = ""
    sky_url:             str = ""
    crunchyroll_url:     str = ""
    # Other links
    imdb_url:            str = ""
    other_links:         str = ""   # free-form "Name: URL" per line
    image_url:           str = ""

    filled: set[str] = _dc_field(default_factory=set)

    def status_text(self) -> str:
        def s(k: str) -> str:
            return "🟢" if k in self.filled else "⬜"
        mode     = "📝 New Post" if self.thread is None else "✏️ Editing"
        type_tag = f"  ·  {self.media_type}" if self.media_type else ""
        return (
            f"## 🎬 {self.media_title}  ·  {mode}{type_tag}\n\n"
            f"{s('description')} **Description**  *(required)*\n"
            f"{s('ratings')}     **Ratings** (IMDB · Tomatometer · Popcornmeter · Metascore · User Score)\n"
            f"{s('details')}     **Details** (runtime · year · MAL · sequel)\n"
            f"{s('genres')}      **Genres**\n"
            f"{s('cast')}        **Cast & Studio** (actors · production company)\n"
            f"{s('streaming')}   **Streaming** (Prime · Netflix · HBO · Disney · Apple TV)\n"
            f"{s('links')}       **Other Links** (SkyShowtime · Crunchyroll · IMDB · Image · …)\n\n"
            f"-# Use the dropdowns below to set Media Type, Age Rating, and Genres.\n"
            f"-# Click a section button to fill it in.  Green = saved."
        )

    @classmethod
    def from_embed(
        cls,
        embed:       discord.Embed,
        media_title: str,
        origin:      discord.Interaction,
        thread:      discord.Thread,
    ) -> "MediaWizardState":
        state = cls(media_title=media_title, origin=origin, thread=thread, forum=None)

        # Description + release year
        raw = embed.description or ""
        if "\n\n📅" in raw:
            blurb, year_tail   = raw.split("\n\n📅", 1)
            state.description  = blurb.strip()
            state.release_year = year_tail.strip().strip("*")
        else:
            state.description = raw.strip()

        # Footer → media type
        if embed.footer and embed.footer.text:
            parts = embed.footer.text.strip().split(None, 1)
            if len(parts) == 2:
                state.media_type = parts[1].strip()

        # Thumbnail → image
        if embed.thumbnail and embed.thumbnail.url:
            state.image_url = embed.thumbnail.url

        _FIELD_MAP: dict[str, str] = {
            "🔞 Age Rating":      "age_rating",
            "⏱️ Runtime":          "runtime_episodes",
            "📺 Episodes":         "runtime_episodes",
            "🌟 MyAnimeList":     "mal_score",
            "🏢 Studio":          "studio",
            "🎬 Cast":            "cast",
        }
        _STREAM_LABEL_MAP: dict[str, str] = {
            "Prime Video":  "prime_url",
            "Netflix":      "netflix_url",
            "Max":          "hbo_url",
            "Disney+":      "disney_url",
            "Apple TV":     "appletv_url",
            "SkyShowtime":  "sky_url",
            "Crunchyroll":  "crunchyroll_url",
        }

        _url_re  = re.compile(r'\(([^)]+)\)')
        in_links = False
        extra:   list[str] = []

        for fld in embed.fields:
            name  = fld.name  or ""
            value = fld.value or ""

            if name == "\u200b":
                in_links = True
                continue

            if name == "🎭 Genres":
                genres = []
                for part in value.split(SEP):
                    words = part.strip().split(" ", 1)
                    genres.append(words[1].strip() if len(words) == 2 else part.strip())
                state.genres = ", ".join(g for g in genres if g)
                state.filled.add("genres")
                continue

            # Score fields — strip formatting suffixes
            _score_parsers: dict[str, tuple[str, str]] = {
                "⭐ IMDB":          ("imdb_score",           r"[\d.]+"),
                "🍅 Tomatometer":   ("rt_tomatometer",       r"\d+"),
                "🍿 Popcornmeter":  ("rt_popcornmeter",      r"\d+"),
                "🟡 Metascore":     ("metacritic_metascore", r"\d+"),
                "👤 User Score":    ("metacritic_user",      r"[\d.]+"),
            }
            if name in _score_parsers:
                attr, pattern = _score_parsers[name]
                m = re.search(pattern, value)
                setattr(state, attr, m.group(0) if m else value)
                continue

            if name == "🔄 Sequel / Prequel":
                m = re.match(r'\[([^\]]+)\]\(([^)]+)\)', value)
                if m:
                    state.sequel_title = m.group(1)
                    state.sequel_url   = m.group(2)
                else:
                    state.sequel_title = value
                continue

            if attr := _FIELD_MAP.get(name):
                setattr(state, attr, value)
                continue

            if in_links:
                m = _url_re.search(value)
                if not m:
                    continue
                url   = m.group(1)
                label = name.split(" ", 1)[-1] if " " in name else name
                if attr := _STREAM_LABEL_MAP.get(label):
                    setattr(state, attr, url)
                elif label == "IMDB":
                    state.imdb_url = url
                else:
                    extra.append(f"{label}: {url}")

        if extra:
            state.other_links = "\n".join(extra)

        # Infer filled sections
        if state.description: state.filled.add("description")
        if any([state.imdb_score, state.rt_tomatometer, state.rt_popcornmeter,
                state.metacritic_metascore, state.metacritic_user, state.mal_score]):
            state.filled.add("ratings")
        if any([state.runtime_episodes, state.release_year, state.sequel_title]):
            state.filled.add("details")
        if any([state.studio, state.cast]):
            state.filled.add("cast")
        if any([state.prime_url, state.netflix_url, state.hbo_url,
                state.disney_url, state.appletv_url]):
            state.filled.add("streaming")
        if any([state.image_url, state.sky_url, state.crunchyroll_url,
                state.imdb_url, state.other_links]):
            state.filled.add("links")

        return state


# ---------------------------------------------------------------------------
# Auto-fill — API fetch helpers
# ---------------------------------------------------------------------------

async def _fetch_tmdb(
    title: str,
    media_type: str,
    session: aiohttp.ClientSession,
    year: str = "",
) -> dict:
    """TMDB: description, poster, genres, runtime/episodes, release year, external IDs."""
    if not TMDB_API_KEY:
        return {}
    try:
        kind = ("movie" if media_type == "Movie"
                else "tv" if media_type in ("Series", "Anime")
                else "multi")
        params: dict = {"api_key": TMDB_API_KEY, "query": title,
                        "language": "en-US", "page": 1}

        # Pass the year hint to TMDB so the result set is narrowed server-side.
        # multi-search doesn't support a year param, so we handle that client-side below.
        if year:
            if kind == "movie":
                params["primary_release_year"] = year
            elif kind == "tv":
                params["first_air_date_year"] = year

        async with session.get(
            f"{TMDB_BASE}/search/{kind}", params=params,
            timeout=aiohttp.ClientTimeout(total=10)
        ) as r:
            if r.status != 200:
                return {}
            results = (await r.json()).get("results", [])
        if not results:
            return {}

        # Pick the best result: prefer an exact year match, fall back to first result.
        def _result_year(item: dict) -> str:
            raw = item.get("release_date") or item.get("first_air_date") or ""
            return raw[:4]

        if year:
            hit = next(
                (r for r in results if _result_year(r) == year),
                results[0],
            )
        else:
            hit = results[0]

        tmdb_id = hit["id"]
        # For multi-search, the result tells us the actual type
        actual = hit.get("media_type", kind)
        detail_path = f"/movie/{tmdb_id}" if actual == "movie" else f"/tv/{tmdb_id}"

        async with session.get(
            f"{TMDB_BASE}{detail_path}",
            params={"api_key": TMDB_API_KEY, "language": "en-US",
                    "append_to_response": "external_ids,credits"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as r:
            if r.status != 200:
                return {}
            d = await r.json()

        out: dict = {}

        if overview := d.get("overview"):
            out["description"] = overview[:500]

        release = d.get("release_date") or d.get("first_air_date", "")
        if release:
            out["release_year"] = release[:4]

        if rt := d.get("runtime"):
            h, m = divmod(int(rt), 60)
            out["runtime_episodes"] = f"{h}h {m:02d}min" if h else f"{m}min"
        elif ep_rts := d.get("episode_run_time"):
            eps = d.get("number_of_episodes", "")
            ep_min = ep_rts[0] if ep_rts else 0
            if eps and ep_min:
                out["runtime_episodes"] = f"{eps} × {ep_min}min"
            elif ep_min:
                out["runtime_episodes"] = f"~{ep_min}min / episode"

        if poster := d.get("poster_path"):
            out["image_url"] = f"{TMDB_IMG_BASE}{poster}"

        genre_ids  = [g["id"] for g in d.get("genres", [])]
        mapped     = [TMDB_GENRE_MAP.get(gid) for gid in genre_ids]
        seen: set[str] = set()
        unique = [g for g in mapped if g and not (g in seen or seen.add(g))]  # type: ignore[arg-type]
        if unique:
            out["genres"] = ", ".join(unique)

        ext = d.get("external_ids", {})
        if imdb_id := ext.get("imdb_id"):
            out["imdb_id"]  = imdb_id
            out["imdb_url"] = f"https://www.imdb.com/title/{imdb_id}/"
        if mc_id := ext.get("metacritic_id"):
            out["metacritic_id"] = mc_id   # URL slug used for scraping

        # Production companies (first 2, skip generic distributors)
        companies = [c["name"] for c in d.get("production_companies", []) if c.get("name")]
        if companies:
            out["studio"] = ", ".join(companies[:2])

        # Top-billed cast (first 4 names by order)
        cast_list = sorted(
            [c for c in (d.get("credits") or {}).get("cast", []) if c.get("name")],
            key=lambda c: c.get("order", 99),
        )
        if cast_list:
            out["cast"] = ", ".join(c["name"] for c in cast_list[:4])

        return out

    except Exception as e:
        log.warning(f"TMDB fetch failed for '{title}': {e}")
        return {}


async def _fetch_omdb(imdb_id: str, session: aiohttp.ClientSession) -> dict:
    """OMDB: IMDB score, Tomatometer (critic %), Metascore, age rating."""
    if not OMDB_API_KEY or not imdb_id:
        return {}
    try:
        async with session.get(
            f"https://www.omdbapi.com/?i={imdb_id}&apikey={OMDB_API_KEY}",
            timeout=aiohttp.ClientTimeout(total=10),
        ) as r:
            if r.status != 200:
                return {}
            d = await r.json()

        if d.get("Response") != "True":
            return {}

        out: dict = {}
        if (score := d.get("imdbRating")) and score != "N/A":
            out["imdb_score"] = score
        if (rated := d.get("Rated")) and rated not in ("N/A", "NOT RATED", "UNRATED"):
            out["age_rating"] = rated
        for rating in d.get("Ratings", []):
            source = rating.get("Source", "")
            value  = rating.get("Value", "")
            if source == "Rotten Tomatoes" and value.endswith("%"):
                out["rt_tomatometer"] = value.rstrip("%")
            elif source == "Metacritic" and "/" in value:
                out["metacritic_metascore"] = value.split("/")[0].strip()

        return out

    except Exception as e:
        log.warning(f"OMDB fetch failed for IMDB id '{imdb_id}': {e}")
        return {}


async def _fetch_rt_audience(
    title: str,
    year: str,
    session: aiohttp.ClientSession,
) -> dict:
    """
    RT private search API → Popcornmeter (audience score).
    Returns {"rt_popcornmeter": "78"} or {}.
    """
    try:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
        }
        async with session.get(
            "https://www.rottentomatoes.com/api/private/v2.0/search",
            params={"q": title, "limit": 8},
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=12),
        ) as r:
            if r.status != 200:
                return {}
            data = await r.json(content_type=None)

        def _best(items: list) -> dict:
            # Prefer the item whose year matches, else take first with an audienceScore
            scored = [i for i in items if i.get("audienceScore") is not None]
            if year:
                for item in scored:
                    if str(item.get("year", "")) == year:
                        return {"rt_popcornmeter": str(item["audienceScore"])}
            return {"rt_popcornmeter": str(scored[0]["audienceScore"])} if scored else {}

        for category in ("movies", "tvSeries"):
            result = _best(data.get(category, []))
            if result:
                return result
        return {}

    except Exception as e:
        log.warning(f"RT audience fetch failed for '{title}': {e}")
        return {}


async def _fetch_metacritic_user(
    metacritic_id: str,
    media_type: str,
    session: aiohttp.ClientSession,
) -> dict:
    """
    Scrape Metacritic for the User Score (best-effort — JS-heavy pages may return nothing).
    metacritic_id is the slug from TMDB external_ids, e.g. "the-dark-knight".
    """
    if not metacritic_id:
        return {}
    try:
        kind = "movie" if media_type == "Movie" else "tv"
        url  = f"https://www.metacritic.com/{kind}/{metacritic_id}/"
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        }
        async with session.get(
            url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)
        ) as r:
            if r.status != 200:
                return {}
            html = await r.text()

        # Metacritic embeds score data in a __NEXT_DATA__ JSON blob
        m = re.search(r'"userscore"\s*:\s*"?([\d.]+)"?', html, re.IGNORECASE)
        if not m:
            # Fallback: look for the user score in the JSON-LD or inline script
            m = re.search(
                r'"aggregateRating"[^}]*?"ratingValue"\s*:\s*([\d.]+)[^}]*?"ratingCount"[^}]*?'
                r'"@type"\s*:\s*"AggregateRating"',
                html,
            )
        if m:
            return {"metacritic_user": m.group(1)}
        return {}

    except Exception as e:
        log.warning(f"Metacritic user score scrape failed for '{metacritic_id}': {e}")
        return {}


async def _fetch_jikan(title: str, session: aiohttp.ClientSession) -> dict:
    """Jikan (unofficial MAL API) — anime synopsis, MAL score, episodes, genres, image."""
    try:
        async with session.get(
            "https://api.jikan.moe/v4/anime",
            params={"q": title, "limit": 1, "sfw": "false"},
            timeout=aiohttp.ClientTimeout(total=12),
        ) as r:
            if r.status != 200:
                return {}
            data = await r.json()

        results = data.get("data", [])
        if not results:
            return {}
        a   = results[0]
        out: dict = {}

        if score := a.get("score"):
            out["mal_score"] = str(score)

        if synopsis := a.get("synopsis"):
            clean = re.sub(r'\n+\[Written by MAL Rewrite\]', '', synopsis)
            clean = re.sub(r'\n+\(Source:[^)]+\)',           '', clean).strip()
            out["description"] = clean[:500]

        eps      = a.get("episodes")
        duration = a.get("duration", "")
        if eps:
            ep_min = re.search(r'(\d+)\s*min', duration)
            out["runtime_episodes"] = (
                f"{eps} × {ep_min.group(1)}min" if ep_min else f"{eps} episodes"
            )

        if aired := (a.get("aired") or {}).get("from"):
            out["release_year"] = aired[:4]

        # Studios
        studios = [s.get("name", "") for s in a.get("studios", []) if s.get("name")]
        if studios:
            out["studio"] = ", ".join(studios[:2])

        if img := (a.get("images") or {}).get("jpg", {}).get("large_image_url"):
            out["image_url"] = img

        jikan_genres = [g.get("name", "") for g in a.get("genres", [])]
        mapped = [JIKAN_GENRE_MAP[g] for g in jikan_genres if g in JIKAN_GENRE_MAP and JIKAN_GENRE_MAP[g]]
        if mapped:
            out["genres"] = ", ".join(dict.fromkeys(mapped))

        return out

    except Exception as e:
        log.warning(f"Jikan fetch failed for '{title}': {e}")
        return {}


async def _run_autofill(
    state:       "MediaWizardState",
    title:       str,
    year:        str,
    interaction: discord.Interaction,
) -> None:
    """
    Run all relevant API fetches, apply results to *state*, and send a followup summary.
    Only fills fields that are currently empty (doesn't overwrite existing values).
    """
    applied:  list[str] = []
    skipped:  list[str] = []

    def _apply(attr: str, value: str, label: str) -> None:
        if not value:
            return
        if getattr(state, attr, ""):
            skipped.append(label)
        else:
            setattr(state, attr, value)
            applied.append(label)

    async with aiohttp.ClientSession() as session:
        if state.media_type == "Anime":
            # ── Anime: Jikan primary, TMDB+OMDB secondary ─────────────────
            jikan_d, tmdb_d = await asyncio.gather(
                _fetch_jikan(title, session),
                _fetch_tmdb(title, state.media_type, session, year=year),
            )
            omdb_d = await _fetch_omdb(tmdb_d.get("imdb_id", ""), session)
            rt_d   = await _fetch_rt_audience(title, year or tmdb_d.get("release_year", ""), session)

            # Jikan takes priority for anime-specific fields
            _apply("description",     jikan_d.get("description", ""),     "📝 Synopsis (Jikan/MAL)")
            _apply("mal_score",       jikan_d.get("mal_score", ""),       f"🌟 MAL: {jikan_d.get('mal_score','')}")
            _apply("runtime_episodes",jikan_d.get("runtime_episodes",""), f"📺 {jikan_d.get('runtime_episodes','')}")
            _apply("release_year",    jikan_d.get("release_year", ""),    f"📅 {jikan_d.get('release_year','')}")
            _apply("image_url",       jikan_d.get("image_url", ""),       "🖼️ Poster (Jikan)")
            _apply("genres",          jikan_d.get("genres", ""),          f"🎭 {jikan_d.get('genres','')}")
            _apply("studio",          jikan_d.get("studio", ""),          f"🏢 {jikan_d.get('studio','')}")
            # OMDB for scores
            _apply("imdb_score",           omdb_d.get("imdb_score", ""),           f"⭐ IMDB: {omdb_d.get('imdb_score','')}")
            _apply("age_rating",           omdb_d.get("age_rating", ""),           f"🔞 {omdb_d.get('age_rating','')}")
            _apply("rt_tomatometer",       omdb_d.get("rt_tomatometer", ""),       f"🍅 Tomatometer: {omdb_d.get('rt_tomatometer','')}%")
            _apply("metacritic_metascore", omdb_d.get("metacritic_metascore", ""), f"🟡 Metascore: {omdb_d.get('metacritic_metascore','')}")
            _apply("imdb_url",             tmdb_d.get("imdb_url", ""),             "🔗 IMDB URL")
            _apply("rt_popcornmeter",      rt_d.get("rt_popcornmeter", ""),        f"🍿 Popcornmeter: {rt_d.get('rt_popcornmeter','')}%")

        else:
            # ── Movie / Series ─────────────────────────────────────────────
            if not TMDB_API_KEY:
                await interaction.followup.send(
                    "❌ `TMDB_API_KEY` is not set — can't auto-fill movies/series.\n"
                    "Get a free key at https://www.themoviedb.org/settings/api",
                    ephemeral=True,
                )
                return

            tmdb_d = await _fetch_tmdb(title, state.media_type, session, year=year)
            imdb_id = tmdb_d.get("imdb_id", "")
            mc_id   = tmdb_d.get("metacritic_id", "")
            af_year = year or tmdb_d.get("release_year", "")

            omdb_d, rt_d, mc_d = await asyncio.gather(
                _fetch_omdb(imdb_id, session),
                _fetch_rt_audience(title, af_year, session),
                _fetch_metacritic_user(mc_id, state.media_type, session),
                return_exceptions=True,
            )
            def _safe(d: object) -> dict:
                return d if isinstance(d, dict) else {}
            omdb_d = _safe(omdb_d)
            rt_d   = _safe(rt_d)
            mc_d   = _safe(mc_d)

            # TMDB
            _apply("description",      tmdb_d.get("description", ""),      "📝 Overview (TMDB)")
            _apply("release_year",     tmdb_d.get("release_year", ""),     f"📅 {tmdb_d.get('release_year','')}")
            _apply("runtime_episodes", tmdb_d.get("runtime_episodes", ""), f"⏱️ {tmdb_d.get('runtime_episodes','')}")
            _apply("image_url",        tmdb_d.get("image_url", ""),        "🖼️ Poster (TMDB)")
            _apply("genres",           tmdb_d.get("genres", ""),           f"🎭 {tmdb_d.get('genres','')}")
            _apply("studio",           tmdb_d.get("studio", ""),           f"🏢 {tmdb_d.get('studio','')}")
            _apply("cast",             tmdb_d.get("cast", ""),             f"🎬 {tmdb_d.get('cast','')}")
            _apply("imdb_url",         tmdb_d.get("imdb_url", ""),         "🔗 IMDB URL")
            # OMDB
            _apply("imdb_score",           omdb_d.get("imdb_score", ""),           f"⭐ IMDB: {omdb_d.get('imdb_score','')}")
            _apply("age_rating",           omdb_d.get("age_rating", ""),           f"🔞 {omdb_d.get('age_rating','')}")
            _apply("rt_tomatometer",       omdb_d.get("rt_tomatometer", ""),       f"🍅 Tomatometer: {omdb_d.get('rt_tomatometer','')}%")
            _apply("metacritic_metascore", omdb_d.get("metacritic_metascore", ""), f"🟡 Metascore: {omdb_d.get('metacritic_metascore','')}")
            # RT audience
            _apply("rt_popcornmeter",  rt_d.get("rt_popcornmeter", ""),  f"🍿 Popcornmeter: {rt_d.get('rt_popcornmeter','')}%")
            # Metacritic user score
            _apply("metacritic_user",  mc_d.get("metacritic_user", ""),  f"👤 MC User: {mc_d.get('metacritic_user','')}/10")

    # Rebuild filled sections
    if state.description: state.filled.add("description")
    if any([state.imdb_score, state.rt_tomatometer, state.rt_popcornmeter,
            state.metacritic_metascore, state.metacritic_user, state.mal_score]):
        state.filled.add("ratings")
    if any([state.runtime_episodes, state.release_year, state.sequel_title]):
        state.filled.add("details")
    if state.genres:  state.filled.add("genres")
    if any([state.studio, state.cast]): state.filled.add("cast")
    if any([state.image_url, state.sky_url, state.crunchyroll_url,
            state.imdb_url, state.other_links]):
        state.filled.add("links")

    # Summary message
    lines: list[str] = []
    if applied:
        lines.append("✅ **Auto-filled:**")
        lines.extend(f"  · {a}" for a in applied if a.split(":")[-1].strip())
    if skipped:
        lines.append("\n⏭️ **Skipped** *(already set)*:")
        lines.extend(f"  · {s}" for s in skipped if s)
    if not applied and not skipped:
        lines.append("⚠️ Nothing found — try refining the title or filling in manually.")

    await interaction.followup.send("\n".join(lines), ephemeral=True)
    await state.origin.edit_original_response(
        content=state.status_text(), view=MediaWizardView(state)
    )


# ---------------------------------------------------------------------------
# Section modals
# ---------------------------------------------------------------------------

class _MediaSectionModal(ui.Modal):
    def __init__(self, state: MediaWizardState):
        super().__init__()
        self._state = state

    async def _wizard_refresh(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self._state.origin.edit_original_response(
            content=self._state.status_text(),
            view=MediaWizardView(self._state),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error(f"{self.__class__.__name__} error: {error}", exc_info=True)
        try:
            await interaction.response.send_message(f"❌ `{error}`", ephemeral=True)
        except Exception:
            pass


class _DescriptionModal(_MediaSectionModal, title="📝 Description"):
    text = ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        placeholder="Brief synopsis — from IMDB or your own words.",
        required=True, max_length=500,
    )

    def __init__(self, state: MediaWizardState):
        super().__init__(state)
        if state.description:
            self.text.default = state.description

    async def on_submit(self, interaction: discord.Interaction):
        self._state.description = self.text.value.strip()
        self._state.filled.add("description")
        await self._wizard_refresh(interaction)


class _RatingsModal(_MediaSectionModal, title="⭐ Ratings"):
    imdb_score           = ui.TextInput(label="IMDB Score",           placeholder="e.g. 8.3  →  8.3/10",      required=False, max_length=10)
    rt_tomatometer       = ui.TextInput(label="🍅 Tomatometer  (critics %)",  placeholder="e.g. 91  →  91%",  required=False, max_length=10)
    rt_popcornmeter      = ui.TextInput(label="🍿 Popcornmeter  (audience %)",placeholder="e.g. 78  →  78%",  required=False, max_length=10)
    metacritic_metascore = ui.TextInput(label="🟡 Metascore  (critics 0-100)",placeholder="e.g. 80  →  80/100",required=False, max_length=10)
    metacritic_user      = ui.TextInput(label="👤 MC User Score  (0-10)",     placeholder="e.g. 7.4  →  7.4/10",required=False, max_length=10)

    def __init__(self, state: MediaWizardState):
        super().__init__(state)
        if state.imdb_score:           self.imdb_score.default           = state.imdb_score
        if state.rt_tomatometer:       self.rt_tomatometer.default       = state.rt_tomatometer
        if state.rt_popcornmeter:      self.rt_popcornmeter.default      = state.rt_popcornmeter
        if state.metacritic_metascore: self.metacritic_metascore.default = state.metacritic_metascore
        if state.metacritic_user:      self.metacritic_user.default      = state.metacritic_user

    async def on_submit(self, interaction: discord.Interaction):
        self._state.imdb_score           = self.imdb_score.value.strip()
        self._state.rt_tomatometer       = self.rt_tomatometer.value.strip()
        self._state.rt_popcornmeter      = self.rt_popcornmeter.value.strip()
        self._state.metacritic_metascore = self.metacritic_metascore.value.strip()
        self._state.metacritic_user      = self.metacritic_user.value.strip()
        if any([self._state.imdb_score, self._state.rt_tomatometer, self._state.rt_popcornmeter,
                self._state.metacritic_metascore, self._state.metacritic_user]):
            self._state.filled.add("ratings")
        else:
            self._state.filled.discard("ratings")
        await self._wizard_refresh(interaction)


class _DetailsModal(_MediaSectionModal, title="📋 Details"):
    runtime_episodes = ui.TextInput(
        label="Runtime / Episodes",
        placeholder="Movie: 2h 14min  ·  Series/Anime: 12 × 24min",
        required=False, max_length=40,
    )
    release_year = ui.TextInput(
        label="Release Year",
        placeholder="e.g. 2024",
        required=False, max_length=10,
    )
    mal_score = ui.TextInput(
        label="MyAnimeList Score  (Anime only)",
        placeholder="e.g. 8.6",
        required=False, max_length=10,
    )
    sequel_title = ui.TextInput(
        label="Sequel / Prequel Title",
        placeholder="e.g. The Dark Knight Rises",
        required=False, max_length=100,
    )
    sequel_url = ui.TextInput(
        label="Sequel / Prequel Link",
        placeholder="https://...",
        required=False, max_length=200,
    )

    def __init__(self, state: MediaWizardState):
        super().__init__(state)
        if state.runtime_episodes: self.runtime_episodes.default = state.runtime_episodes
        if state.release_year:     self.release_year.default     = state.release_year
        if state.mal_score:        self.mal_score.default        = state.mal_score
        if state.sequel_title:     self.sequel_title.default     = state.sequel_title
        if state.sequel_url:       self.sequel_url.default       = state.sequel_url

    async def on_submit(self, interaction: discord.Interaction):
        self._state.runtime_episodes = self.runtime_episodes.value.strip()
        self._state.release_year     = self.release_year.value.strip()
        self._state.mal_score        = self.mal_score.value.strip()
        self._state.sequel_title     = self.sequel_title.value.strip()
        self._state.sequel_url       = self.sequel_url.value.strip()
        if self._state.mal_score:
            self._state.filled.add("ratings")
        if any([self._state.runtime_episodes, self._state.release_year, self._state.sequel_title]):
            self._state.filled.add("details")
        else:
            self._state.filled.discard("details")
        await self._wizard_refresh(interaction)


class _StreamingModal(_MediaSectionModal, title="📺 Streaming Links"):
    prime_url   = ui.TextInput(label="Prime Video URL", placeholder="https://www.primevideo.com/...",  required=False, max_length=300)
    netflix_url = ui.TextInput(label="Netflix URL",     placeholder="https://www.netflix.com/...",    required=False, max_length=300)
    hbo_url     = ui.TextInput(label="Max (HBO) URL",   placeholder="https://www.max.com/...",        required=False, max_length=300)
    disney_url  = ui.TextInput(label="Disney+ URL",     placeholder="https://www.disneyplus.com/...", required=False, max_length=300)
    appletv_url = ui.TextInput(label="Apple TV URL",    placeholder="https://tv.apple.com/...",       required=False, max_length=300)

    def __init__(self, state: MediaWizardState):
        super().__init__(state)
        if state.prime_url:   self.prime_url.default   = state.prime_url
        if state.netflix_url: self.netflix_url.default = state.netflix_url
        if state.hbo_url:     self.hbo_url.default     = state.hbo_url
        if state.disney_url:  self.disney_url.default  = state.disney_url
        if state.appletv_url: self.appletv_url.default = state.appletv_url

    async def on_submit(self, interaction: discord.Interaction):
        self._state.prime_url   = self.prime_url.value.strip()
        self._state.netflix_url = self.netflix_url.value.strip()
        self._state.hbo_url     = self.hbo_url.value.strip()
        self._state.disney_url  = self.disney_url.value.strip()
        self._state.appletv_url = self.appletv_url.value.strip()
        if any([self._state.prime_url, self._state.netflix_url, self._state.hbo_url,
                self._state.disney_url, self._state.appletv_url]):
            self._state.filled.add("streaming")
        else:
            self._state.filled.discard("streaming")
        await self._wizard_refresh(interaction)


class _LinksModal(_MediaSectionModal, title="🔗 Other Links & Image"):
    image_url       = ui.TextInput(label="Cover Image URL",  placeholder="https://... (embed thumbnail + forum preview)", required=False, max_length=500)
    sky_url         = ui.TextInput(label="SkyShowtime URL",  placeholder="https://www.skyshowtime.com/...",               required=False, max_length=300)
    crunchyroll_url = ui.TextInput(label="Crunchyroll URL",  placeholder="https://www.crunchyroll.com/...",               required=False, max_length=300)
    imdb_url        = ui.TextInput(label="IMDB Page URL",    placeholder="https://www.imdb.com/title/...",                required=False, max_length=300)
    other_links     = ui.TextInput(
        label="Other Links  (Name: URL per line)",
        style=discord.TextStyle.paragraph,
        placeholder="DonFlix: https://...\nTrailer: https://youtube.com/watch?v=...",
        required=False, max_length=500,
    )

    def __init__(self, state: MediaWizardState):
        super().__init__(state)
        if state.image_url:       self.image_url.default       = state.image_url
        if state.sky_url:         self.sky_url.default         = state.sky_url
        if state.crunchyroll_url: self.crunchyroll_url.default = state.crunchyroll_url
        if state.imdb_url:        self.imdb_url.default        = state.imdb_url
        if state.other_links:     self.other_links.default     = state.other_links

    async def on_submit(self, interaction: discord.Interaction):
        self._state.image_url       = self.image_url.value.strip()
        self._state.sky_url         = self.sky_url.value.strip()
        self._state.crunchyroll_url = self.crunchyroll_url.value.strip()
        self._state.imdb_url        = self.imdb_url.value.strip()
        self._state.other_links     = self.other_links.value.strip()
        if any([self._state.image_url, self._state.sky_url, self._state.crunchyroll_url,
                self._state.imdb_url, self._state.other_links]):
            self._state.filled.add("links")
        else:
            self._state.filled.discard("links")
        await self._wizard_refresh(interaction)


class _CastStudioModal(_MediaSectionModal, title="🎬 Cast & Studio"):
    studio = ui.TextInput(
        label="Studio / Production Company",
        placeholder="e.g. Pixar, Walt Disney Pictures  ·  or  A24  ·  or  MAPPA",
        required=False, max_length=150,
    )
    cast = ui.TextInput(
        label="Main Cast",
        style=discord.TextStyle.paragraph,
        placeholder="e.g. Leonardo DiCaprio, Kate Winslet, Billy Zane",
        required=False, max_length=300,
    )

    def __init__(self, state: MediaWizardState):
        super().__init__(state)
        if state.studio: self.studio.default = state.studio
        if state.cast:   self.cast.default   = state.cast

    async def on_submit(self, interaction: discord.Interaction):
        self._state.studio = self.studio.value.strip()
        self._state.cast   = self.cast.value.strip()
        if any([self._state.studio, self._state.cast]):
            self._state.filled.add("cast")
        else:
            self._state.filled.discard("cast")
        await self._wizard_refresh(interaction)


class _AutoFillModal(_MediaSectionModal, title="🔍 Auto-Fill from Web"):
    query = ui.TextInput(
        label="Title",
        placeholder="e.g. Interstellar  or  Breaking Bad  or  Attack on Titan",
        required=True, max_length=100,
    )
    year = ui.TextInput(
        label="Release Year  (helps disambiguation)",
        placeholder="e.g. 2014",
        required=False, max_length=4,
    )

    def __init__(self, state: MediaWizardState):
        super().__init__(state)
        self.query.default = state.media_title
        if state.release_year:
            self.year.default = state.release_year

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await _run_autofill(
            self._state,
            title=self.query.value.strip(),
            year=self.year.value.strip(),
            interaction=interaction,
        )


# ---------------------------------------------------------------------------
# Dropdown selects
# ---------------------------------------------------------------------------

async def _select_callback(
    interaction: discord.Interaction,
    state:       MediaWizardState,
) -> None:
    await interaction.response.defer()
    await state.origin.edit_original_response(
        content=state.status_text(), view=MediaWizardView(state)
    )


class _MediaTypeSelect(discord.ui.Select):
    def __init__(self, state: MediaWizardState, row: int = 2):
        cur = state.media_type
        super().__init__(
            placeholder="🎬 Select media type",
            options=[
                discord.SelectOption(label="🎬 Movie",  value="Movie",  description="Theatrical or streaming film",       default=cur == "Movie"),
                discord.SelectOption(label="📺 Series", value="Series", description="TV or streaming series",             default=cur == "Series"),
                discord.SelectOption(label="🌸 Anime",  value="Anime",  description="Japanese animated series or film",   default=cur == "Anime"),
            ],
            row=row,
        )
        self._state = state

    async def callback(self, interaction: discord.Interaction):
        self._state.media_type = self.values[0]
        await _select_callback(interaction, self._state)


class _AgeRatingSelect(discord.ui.Select):
    _OPTS = [
        ("G",      "All audiences"),
        ("PG",     "Parental guidance suggested"),
        ("PG-13",  "May be unsuitable for under 13"),
        ("R",      "Restricted — under 17 needs adult"),
        ("NC-17",  "Adults only"),
        ("TV-G",   "TV — General audience"),
        ("TV-PG",  "TV — Parental guidance"),
        ("TV-14",  "TV — Parents strongly cautioned"),
        ("TV-MA",  "TV — Mature audiences only"),
        ("NR",     "Not rated"),
    ]

    def __init__(self, state: MediaWizardState, row: int = 3):
        cur = state.age_rating
        super().__init__(
            placeholder="🔞 Age rating",
            options=[
                discord.SelectOption(label=l, value=l, description=d, default=(cur == l))
                for l, d in self._OPTS
            ],
            row=row,
        )
        self._state = state

    async def callback(self, interaction: discord.Interaction):
        self._state.age_rating = self.values[0]
        self._state.filled.add("ratings")
        await _select_callback(interaction, self._state)


class _GenresSelect(discord.ui.Select):
    _OPTS = [
        ("Action", "🔥"), ("Adventure", "🌍"), ("Animation", "🎨"),
        ("Biography", "📖"), ("Comedy", "😂"), ("Crime", "🕵️"),
        ("Drama", "🎭"), ("Family", "🏡"), ("Fantasy", "🧙"),
        ("Horror", "👻"), ("History", "📜"), ("Music", "🎵"),
        ("Musical", "🎼"), ("Mystery", "🔍"), ("Romance", "💕"),
        ("Sci-Fi", "🚀"), ("Sport", "⚽"), ("Thriller", "🔪"),
        ("War", "🎖️"),
    ]

    def __init__(self, state: MediaWizardState, row: int = 4):
        cur = {g.strip() for g in state.genres.split(",")} if state.genres else set()
        super().__init__(
            placeholder="🎭 Genres  (pick all that apply)",
            options=[
                discord.SelectOption(label=f"{e} {g}", value=g, default=(g in cur))
                for g, e in self._OPTS
            ],
            min_values=0,
            max_values=len(self._OPTS),
            row=row,
        )
        self._state = state

    async def callback(self, interaction: discord.Interaction):
        self._state.genres = ", ".join(self.values) if self.values else ""
        if self._state.genres:
            self._state.filled.add("genres")
        else:
            self._state.filled.discard("genres")
        await _select_callback(interaction, self._state)


# ---------------------------------------------------------------------------
# Wizard view
# ---------------------------------------------------------------------------

class MediaWizardView(discord.ui.View):
    def __init__(self, state: MediaWizardState):
        super().__init__(timeout=600)
        self._state = state
        _f = state.filled
        if "description" in _f: self.btn_description.style = discord.ButtonStyle.success
        if "ratings"     in _f: self.btn_ratings.style     = discord.ButtonStyle.success
        if "details"     in _f: self.btn_details.style     = discord.ButtonStyle.success
        if "cast"        in _f: self.btn_cast.style        = discord.ButtonStyle.success
        if "streaming"   in _f: self.btn_streaming.style   = discord.ButtonStyle.success
        if "links"       in _f: self.btn_links.style       = discord.ButtonStyle.success
        self.add_item(_MediaTypeSelect(state, row=2))
        self.add_item(_AgeRatingSelect(state, row=3))
        self.add_item(_GenresSelect(state,    row=4))

    # ── Row 0: section buttons ────────────────────────────────────────────
    @discord.ui.button(label="📝 Description", style=discord.ButtonStyle.secondary, row=0)
    async def btn_description(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(_DescriptionModal(self._state))

    @discord.ui.button(label="⭐ Ratings", style=discord.ButtonStyle.secondary, row=0)
    async def btn_ratings(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(_RatingsModal(self._state))

    @discord.ui.button(label="📋 Details", style=discord.ButtonStyle.secondary, row=0)
    async def btn_details(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(_DetailsModal(self._state))

    @discord.ui.button(label="🎬 Cast & Studio", style=discord.ButtonStyle.secondary, row=0)
    async def btn_cast(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(_CastStudioModal(self._state))

    # ── Row 1: links + actions ────────────────────────────────────────────
    @discord.ui.button(label="📺 Streaming", style=discord.ButtonStyle.secondary, row=1)
    async def btn_streaming(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(_StreamingModal(self._state))

    @discord.ui.button(label="🔗 Other Links", style=discord.ButtonStyle.secondary, row=1)
    async def btn_links(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(_LinksModal(self._state))

    @discord.ui.button(label="🔍 Auto-Fill", style=discord.ButtonStyle.primary, row=1)
    async def btn_autofill(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(_AutoFillModal(self._state))

    @discord.ui.button(label="👁️ Preview", style=discord.ButtonStyle.secondary, row=1)
    async def btn_preview(self, interaction: discord.Interaction, _: discord.ui.Button):
        if not self._state.description:
            await interaction.response.send_message(
                "❌ Fill in **Description** first.", ephemeral=True
            )
            return
        embed = build_media_embed(
            self._state, guild=interaction.guild, title=self._state.media_title
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="✅ Publish", style=discord.ButtonStyle.success, row=1)
    async def btn_publish(self, interaction: discord.Interaction, _: discord.ui.Button):
        if not self._state.description:
            await interaction.response.send_message(
                "❌ Fill in **Description** first.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            embed = build_media_embed(
                self._state, guild=interaction.guild, title=self._state.media_title
            )
            if self._state.thread is not None:
                # /mediaedit — find and update the bot's existing embed message
                bot_id = interaction.client.user.id  # type: ignore[union-attr]
                target: discord.Message | None = None
                async for msg in self._state.thread.history(limit=50, oldest_first=True):
                    if msg.author.id == bot_id and msg.embeds:
                        target = msg
                        break
                if target is None:
                    await interaction.followup.send(
                        "❌ Couldn't find the embed. Use `/mediapost` first.", ephemeral=True
                    )
                    return
                apply_rating_field(embed, self._state.thread.id)
                await target.edit(embed=embed, attachments=[], view=RatingView())
                await interaction.followup.send("✅ Media post updated!", ephemeral=True)
                log.info(f"Thread '{self._state.media_title}' updated by {interaction.user}")
            else:
                # /mediapost — create the new forum thread
                assert self._state.forum is not None
                apply_rating_field(embed)
                thread = await self._state.forum.create_thread(
                    name=self._state.media_title, embed=embed, view=RatingView()
                )
                await interaction.followup.send(
                    f"✅ Media post created: {thread.thread.mention}", ephemeral=True
                )
                log.info(f"Thread '{self._state.media_title}' created by {interaction.user}")

            self.stop()
            for child in self.children:
                child.disabled = True  # type: ignore[union-attr]
            await self._state.origin.edit_original_response(
                content=f"✅ **{self._state.media_title}** — published.", view=self
            )

        except discord.Forbidden:
            await interaction.followup.send(
                "❌ Permission error — couldn't post to that channel.", ephemeral=True
            )
        except Exception as e:
            log.error(f"Media wizard publish error: {e}", exc_info=True)
            await interaction.followup.send(f"❌ `{e}`", ephemeral=True)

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
# Command registration
# ---------------------------------------------------------------------------

def setup_media_post_command(
    tree:  app_commands.CommandTree,
    guild: discord.Object | None = None,
) -> None:
    kw = {"guild": guild} if guild else {}

    @tree.command(
        name="mediapost",
        description="Create a new movie/show/anime post in the media forum",
        **kw,
    )
    @app_commands.describe(title="Title — becomes the forum thread name and embed title")
    async def mediapost(interaction: discord.Interaction, title: str):
        if not interaction.user.guild_permissions.manage_messages:  # type: ignore[union-attr]
            await interaction.response.send_message(
                "❌ You need **Manage Messages** permission.", ephemeral=True
            )
            return
        forum = interaction.client.get_channel(MEDIA_FORUM_CHANNEL_ID)
        if forum is None:
            try:
                forum = await interaction.client.fetch_channel(MEDIA_FORUM_CHANNEL_ID)
            except Exception as e:
                await interaction.response.send_message(
                    f"❌ Couldn't find the media forum: `{e}`", ephemeral=True
                )
                return
        if not isinstance(forum, discord.ForumChannel):
            await interaction.response.send_message(
                "❌ `MEDIA_FORUM_CHANNEL_ID` isn't a Forum channel.", ephemeral=True
            )
            return
        state = MediaWizardState(
            media_title=title, origin=interaction, thread=None, forum=forum
        )
        await interaction.response.send_message(
            content=state.status_text(), view=MediaWizardView(state), ephemeral=True
        )

    @tree.command(
        name="mediaedit",
        description="Update the embed on an existing media post — run inside the thread",
        **kw,
    )
    async def mediaedit(interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_messages:  # type: ignore[union-attr]
            await interaction.response.send_message(
                "❌ You need **Manage Messages** permission.", ephemeral=True
            )
            return
        channel = interaction.channel
        if not isinstance(channel, discord.Thread) or channel.parent_id != MEDIA_FORUM_CHANNEL_ID:
            await interaction.response.send_message(
                "❌ Run `/mediaedit` inside a media forum thread.", ephemeral=True
            )
            return
        bot_id = interaction.client.user.id  # type: ignore[union-attr]
        target: discord.Message | None = None
        async for msg in channel.history(limit=50, oldest_first=True):
            if msg.author.id == bot_id and msg.embeds:
                target = msg
                break
        state = (
            MediaWizardState.from_embed(target.embeds[0], channel.name, interaction, channel)
            if target and target.embeds
            else MediaWizardState(
                media_title=channel.name, origin=interaction, thread=channel, forum=None
            )
        )
        await interaction.response.send_message(
            content=state.status_text(), view=MediaWizardView(state), ephemeral=True
        )

    log.info("✅ /mediapost and /mediaedit registered")
