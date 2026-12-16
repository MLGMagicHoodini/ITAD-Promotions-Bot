"""
embed_refresher.py - Keeps published game embeds fresh, cheaply.

Runs once a day (config.EMBED_REFRESH_INTERVAL_HOURS). For every game thread it:

  1. Finds the bot's game embed (starter message, or first bot embed in the thread;
     the message ID is cached in data/embed_refresh.json so this is one cheap GET)
  2. Pulls fresh data from Steam / ProtonDB / SteamDB using the Steam App ID in the embed
  3. Patches ONLY the volatile fields in place, and only when the value really changed
  4. Re-checks for missing fields and syncs the "incomplete" tag

Fields refreshed (hand-written values are never overwritten):
  👥 Players         live concurrent count — only when the current value is a plain number
  👍 Steam Reviews   only moves when it differs by 2+ points
  ⭐ Metacritic      Steam's score
  🔄 Last Update     newer SteamDB patch date only
  🐧 Linux/ProtonDB  only when the current value is a plain ProtonDB tier ("Native", notes etc. are kept)
  🖼️ Image           only when the current image is Steam-hosted (custom images are kept)
  📅 Release         only added when the embed has none yet
Missing Players / Reviews / Metacritic / Last Update / Linux fields are added when Steam has data.

Cost control:
  - Zero Discord writes when nothing changed
  - Archived (dormant) threads are only re-checked every EMBED_REFRESH_ARCHIVED_DAYS
  - SteamDB (scraped) is only hit every EMBED_REFRESH_STEAMDB_DAYS per game
  - Threads that needed an edit while archived are re-archived straight afterwards
"""

import asyncio
import json
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
import discord

from config import (
    FORUM_CHANNEL_ID,
    EMBED_REFRESH_ARCHIVED_DAYS,
    EMBED_REFRESH_STEAMDB_DAYS,
)
from logger import setup_logger
from ratings import sync_rating_field
from post_audit import (
    SPACER, find_missing, describe_missing, is_game_embed, incomplete_tag_change,
)
from game_post import (
    _fetch_steam_players, _fetch_steam_reviews, _fetch_protondb,
    _fetch_steamdb_last_update, _fmt_date,
)

log = setup_logger("embed_refresher")

DATA_DIR   = Path("data")
STATE_FILE = DATA_DIR / "embed_refresh.json"

THREAD_DELAY_SECONDS = 1.0     # pause between threads (Steam + Discord rate limits)
PLAYERS_CHANGE_PCT   = 0.15    # update the player count only when it moved 15%+
REVIEWS_CHANGE_PTS   = 2       # …and the review % only when it moved 2+ points

# Field names — must match build_game_embed()
F_PLAYERS = "👥 Players"
F_REVIEWS = "👍 Steam Reviews"
F_META    = "⭐ Metacritic"
F_UPDATE  = "🔄 Last Update"
F_LINUX   = "🐧 Linux / ProtonDB"

# Canonical order of the info fields (used to slot a newly added field into the right place)
_INFO_ORDER = [
    "Genres", "Developer", "Publisher", "Age Rating", "Metacritic", "Steam Reviews",
    "Last Update", "Players", "Disk Space", "Modes", "Crossplay", "Anti-Cheat",
    "Controller", "VR", "Mods", "ProtonDB",
]
_TIER_ICON = {"platinum": "✅", "gold": "🥇", "silver": "⚠️", "bronze": "🟫", "borked": "❌"}


# ---------------------------------------------------------------------------
# State file
# ---------------------------------------------------------------------------

def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    try:
        DATA_DIR.mkdir(exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(STATE_FILE)
    except Exception as e:
        log.warning(f"Couldn't save refresh state: {e}")


# ---------------------------------------------------------------------------
# Embed helpers
# ---------------------------------------------------------------------------

def _label_rank(name: str) -> int | None:
    for i, label in enumerate(_INFO_ORDER):
        if name.strip().endswith(label):
            return i
    return None


def _find_info(embed: discord.Embed, label: str) -> int | None:
    """Index of an info field (above the spacer) whose name ends with `label`."""
    for i, f in enumerate(embed.fields):
        if f.name == SPACER:
            return None
        if (f.name or "").strip().endswith(label):
            return i
    return None


def _set_info(embed: discord.Embed, name: str, label: str, value: str) -> str | None:
    """Update the field if present, else insert it in canonical position. Returns 'updated'/'added'/None."""
    idx = _find_info(embed, label)
    if idx is not None:
        if embed.fields[idx].value == value:
            return None
        embed.set_field_at(idx, name=embed.fields[idx].name, value=value, inline=embed.fields[idx].inline)
        return "updated"
    if len(embed.fields) >= 25:
        return None

    new_rank  = _label_rank(name)
    insert_at = None
    for i, f in enumerate(embed.fields):
        if f.name == SPACER:
            insert_at = i
            break
        rank = _label_rank(f.name or "")
        if rank is not None and new_rank is not None and rank > new_rank:
            insert_at = i
            break
    if insert_at is None:
        insert_at = len(embed.fields)
    embed.insert_field_at(insert_at, name=name, value=value, inline=(label != "ProtonDB"))
    return "added"


def _steam_app_id(embed: discord.Embed) -> str | None:
    for f in embed.fields:
        m = re.search(r"store\.steampowered\.com/app/(\d+)", f.value or "")
        if m:
            return m.group(1)
    return None


def _to_int(text: str) -> int | None:
    m = re.fullmatch(r"\s*([\d,\.]+)\s*", text or "")
    if not m:
        return None
    try:
        return int(re.sub(r"[,\.]", "", m.group(1)))
    except ValueError:
        return None


def _image_target(embed: discord.Embed) -> tuple[str | None, str]:
    """(current image URL, 'thumbnail'|'image'), preferring the thumbnail like the wizard does."""
    if embed.thumbnail and embed.thumbnail.url:
        return embed.thumbnail.url, "thumbnail"
    if embed.image and embed.image.url:
        return embed.image.url, "image"
    return None, "thumbnail"


def _is_steam_hosted(url: str | None) -> bool:
    return bool(url) and "steam" in (urlparse(url).netloc or "").lower()


def _strip_query(url: str) -> str:
    return url.split("?")[0]


# ---------------------------------------------------------------------------
# Steam data (lean — one appdetails call, no store-page scraping)
# ---------------------------------------------------------------------------

async def _fetch_steam_core(app_id: str, session: aiohttp.ClientSession) -> dict[str, str]:
    """Release date, Metacritic and the header image (with its ?t= cache-buster)."""
    try:
        async with session.get(
            f"https://store.steampowered.com/api/appdetails?appids={app_id}&l=en"
        ) as resp:
            data = await resp.json(content_type=None)
        info = (data or {}).get(app_id, {})
        if not info.get("success"):
            return {}
        d = info.get("data", {})
        out: dict[str, str] = {}
        rd = d.get("release_date", {})
        if not rd.get("coming_soon") and (date_str := (rd.get("date") or "").strip()):
            out["release"] = _fmt_date(date_str)
        mc = d.get("metacritic", {})
        if isinstance(mc, dict) and (score := mc.get("score")):
            out["metacritic"] = f"{score}/100"
        if hdr := (d.get("header_image") or "").strip():
            out["image_full"] = hdr
        return out
    except Exception as e:
        log.warning(f"Steam appdetails failed for app {app_id}: {e}")
        return {}


# ---------------------------------------------------------------------------
# Core: compute the patched embed
# ---------------------------------------------------------------------------

def _patch_embed(embed: discord.Embed, steam: dict, entry: dict) -> tuple[discord.Embed, list[str]]:
    """Return (new_embed, human-readable change list). `embed` is not modified."""
    new = embed.copy()
    changes: list[str] = []

    # ── Players (live concurrent count) ───────────────────────────────────
    if players := steam.get("players"):
        idx = _find_info(new, "Players")
        if idx is None:
            if _set_info(new, F_PLAYERS, "Players", players):
                changes.append(f"players → {players}")
        else:
            if (new.fields[idx].value or "").strip().upper() == "N/A":
                if _set_info(new, F_PLAYERS, "Players", players):
                    changes.append(f"players N/A → {players}")
            old_n, new_n = _to_int(new.fields[idx].value), _to_int(players)
            # Only touch plain numbers — "1-4 co-op" and the like were typed by a human
            if old_n is not None and new_n is not None:
                moved = abs(new_n - old_n) / max(old_n, 1) >= PLAYERS_CHANGE_PCT
                if moved and _set_info(new, F_PLAYERS, "Players", players):
                    changes.append(f"players {old_n:,} → {new_n:,}")

    # ── Steam review % ────────────────────────────────────────────────────
    if (pct := steam.get("steam_reviews")) is not None:
        value = f"{pct}% positive"
        idx = _find_info(new, "Steam Reviews")
        if idx is None:
            if _set_info(new, F_REVIEWS, "Steam Reviews", value):
                changes.append(f"reviews → {value}")
        else:
            m = re.search(r"\d+", new.fields[idx].value or "")
            if m and abs(int(m.group(0)) - int(pct)) >= REVIEWS_CHANGE_PTS:
                if _set_info(new, F_REVIEWS, "Steam Reviews", value):
                    changes.append(f"reviews {m.group(0)}% → {pct}%")
            elif not m:
                _set_info(new, F_REVIEWS, "Steam Reviews", value)
                changes.append(f"reviews → {value}")

    # ── Metacritic ────────────────────────────────────────────────────────
    if mc := steam.get("metacritic"):
        if (res := _set_info(new, F_META, "Metacritic", mc)):
            changes.append(f"metacritic {res} → {mc}")

    # ── Last update (SteamDB) — only ever moves forward ───────────────────
    if lu := steam.get("last_update"):
        idx = _find_info(new, "Last Update")
        if idx is None:
            if _set_info(new, F_UPDATE, "Last Update", lu):
                changes.append(f"last update added → {lu}")
        else:
            try:
                cur = datetime.strptime(new.fields[idx].value.strip(), "%B %d, %Y")
                if datetime.strptime(lu, "%B %d, %Y") > cur:
                    _set_info(new, F_UPDATE, "Last Update", lu)
                    changes.append(f"last update → {lu}")
            except ValueError:
                pass   # hand-typed in some other format — leave it

    # ── ProtonDB tier — only replace a plain tier, keep "Native"/custom notes ──
    if tier := steam.get("linux"):
        display = f"{_TIER_ICON.get(tier.lower(), '')} {tier}".strip()
        idx = _find_info(new, "ProtonDB")
        if idx is None:
            if _set_info(new, F_LINUX, "ProtonDB", display):
                changes.append(f"linux added → {tier}")
        else:
            cur_plain = re.sub(r"^[✅🥇⚠️🟫❌\s]+", "", new.fields[idx].value or "").strip().lower()
            if (cur_plain in _TIER_ICON and cur_plain != tier.lower()) or cur_plain == "n/a":
                _set_info(new, F_LINUX, "ProtonDB", display)
                changes.append(f"linux {cur_plain} → {tier.lower()}")

    # ── Release date — only added when the embed has none ─────────────────
    if rel := steam.get("release"):
        desc = new.description or ""
        if "📅" not in desc:
            new.description = f"{desc.rstrip()}\n\n📅 **{rel}**"
            changes.append(f"release added → {rel}")

    # ── Image — Steam-hosted only; custom banners are left alone ──────────
    if full := steam.get("image_full"):
        cur_url, slot = _image_target(new)
        if cur_url is None:
            new.set_thumbnail(url=full)
            changes.append("image added")
        elif _is_steam_hosted(cur_url):
            changed = _strip_query(cur_url) != _strip_query(full) or (
                entry.get("img") and entry["img"] != full      # same path, new ?t= → image was swapped
            )
            if changed:
                (new.set_thumbnail if slot == "thumbnail" else new.set_image)(url=full)
                changes.append("image changed")
        entry["img"] = full

    return new, changes


# ---------------------------------------------------------------------------
# Per-thread work
# ---------------------------------------------------------------------------

async def _get_game_message(thread: discord.Thread, entry: dict, bot_id: int) -> discord.Message | None:
    """Locate the bot's game-embed message, using the cached message ID when possible."""
    if mid := entry.get("msg"):
        try:
            msg = await thread.fetch_message(mid)
            if msg.author.id == bot_id and any(is_game_embed(e) for e in msg.embeds):
                return msg
        except discord.NotFound:
            pass
        entry.pop("msg", None)

    candidates: list[discord.Message] = []
    try:
        candidates.append(await thread.fetch_message(thread.id))     # starter message
    except discord.NotFound:
        pass
    for msg in candidates:
        if msg.author.id == bot_id and any(is_game_embed(e) for e in msg.embeds):
            entry["msg"] = msg.id
            return msg

    async for msg in thread.history(limit=50, oldest_first=True):
        if msg.author.id == bot_id and any(is_game_embed(e) for e in msg.embeds):
            entry["msg"] = msg.id
            return msg
    return None


async def _refresh_thread(thread, forum, session, state: dict, stats: dict, bot_id: int) -> None:
    now   = time.time()
    entry = state.setdefault(str(thread.id), {})

    # Dormant threads: check rarely
    if thread.archived and now - entry.get("checked", 0) < EMBED_REFRESH_ARCHIVED_DAYS * 86400:
        stats["dormant_skipped"] += 1
        return

    msg = await _get_game_message(thread, entry, bot_id)
    if msg is None:
        stats["no_embed"] += 1        # legacy text post that hasn't been migrated yet
        return
    embed = next(e for e in msg.embeds if is_game_embed(e))

    # ── Fetch fresh data ──────────────────────────────────────────────────
    steam: dict = {}
    if app_id := _steam_app_id(embed):
        want_steamdb = now - entry.get("sdb", 0) >= EMBED_REFRESH_STEAMDB_DAYS * 86400
        tasks = [
            _fetch_steam_core(app_id, session),
            _fetch_steam_players(app_id, session),
            _fetch_steam_reviews(app_id, session),
            _fetch_protondb(app_id, session),
        ]
        if want_steamdb:
            tasks.append(_fetch_steamdb_last_update(app_id, session))
        for r in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(r, dict):
                steam.update(r)
        if want_steamdb:
            entry["sdb"] = now
    else:
        stats["no_steam_link"] += 1

    new_embed, changes = _patch_embed(embed, steam, entry)
    # Re-read the rating from the store so a vote cast during the fetch above isn't overwritten
    sync_rating_field(new_embed, thread.id)
    embed_changed = new_embed.to_dict() != embed.to_dict()

    # ── Missing-field audit → incomplete tag ──────────────────────────────
    missing  = find_missing(new_embed)
    new_tags = incomplete_tag_change(thread, forum, missing)

    # ── Write (only if something actually changed) ────────────────────────
    if embed_changed or new_tags is not None:
        was_archived = thread.archived
        if was_archived:
            await thread.edit(archived=False)
            await asyncio.sleep(0.5)
        try:
            if embed_changed:
                await msg.edit(embed=new_embed)
                stats["embeds_updated"] += 1
                log.info(f"✏️ {thread.name}: " + "; ".join(changes))
            if new_tags is not None:
                await thread.edit(applied_tags=new_tags)
                stats["tags_changed"] += 1
                log.info(f"🏷️ {thread.name}: incomplete tag "
                         + (f"added (missing: {describe_missing(missing)})" if missing else "removed"))
        finally:
            if was_archived:
                await thread.edit(archived=True)
    else:
        stats["unchanged"] += 1

    entry["checked"] = now


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def refresh_all_embeds(client: discord.Client) -> None:
    """Refresh every game embed + sync incomplete tags. Called from main.py on a schedule."""
    forum = await client.fetch_channel(FORUM_CHANNEL_ID)

    threads = list(forum.threads)
    try:
        async for t in forum.archived_threads(limit=None):
            threads.append(t)
    except Exception as e:
        log.warning(f"Error fetching archived threads: {e}")

    log.info(f"🔄 Embed refresh: {len(threads)} thread(s)")

    state  = _load_state()
    bot_id = client.user.id
    stats  = dict(embeds_updated=0, tags_changed=0, unchanged=0, dormant_skipped=0,
                  no_embed=0, no_steam_link=0, errors=0)

    # Drop state for threads that no longer exist
    live_ids = {str(t.id) for t in threads}
    for k in [k for k in state if k not in live_ids]:
        del state[k]

    headers = {"User-Agent": "Mozilla/5.0 (compatible; itad-discord-bot/1.0)"}
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
        for i, thread in enumerate(threads, 1):
            try:
                await _refresh_thread(thread, forum, session, state, stats, bot_id)
            except discord.Forbidden:
                log.warning(f"⚠️ No permission to edit {thread.name}")
                stats["errors"] += 1
            except Exception as e:
                log.error(f"❌ Refresh failed for {thread.name}: {e}", exc_info=True)
                stats["errors"] += 1
            if i % 25 == 0:
                _save_state(state)
            await asyncio.sleep(THREAD_DELAY_SECONDS)

    _save_state(state)
    log.info("=" * 50)
    log.info("📊 EMBED REFRESH SUMMARY")
    log.info(f"✏️  Embeds updated:   {stats['embeds_updated']}")
    log.info(f"🏷️  Tags changed:     {stats['tags_changed']}")
    log.info(f"✓  Unchanged:        {stats['unchanged']}")
    log.info(f"💤 Dormant skipped:  {stats['dormant_skipped']}")
    log.info(f"📄 No embed (legacy): {stats['no_embed']}")
    log.info(f"🔗 No Steam link:    {stats['no_steam_link']}")
    log.info(f"❌ Errors:           {stats['errors']}")
    log.info("=" * 50)
