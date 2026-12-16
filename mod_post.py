"""
mod_post.py — Slash commands for Minecraft mod embeds in the mods forum.

  /modpost title:<name> [source:<url>]   Create a new forum thread with a mod embed
  /modedit                               Edit the embed of an existing thread (run inside it)

Both require Manage Messages.

Auto-fill sources (all optional):
  Modrinth API   → description, author, version, dates, MC versions, loaders, side,
                   categories, dependencies, downloads, followers, icon, banner, links
                   (no key needed)
  CurseForge API → same, via CURSEFORGE_API_KEY (free key at console.curseforge.com).
                   Download counts from both platforms are added together.

The wizard mirrors /gamepost and /mediapost: section buttons that turn green when filled,
dropdowns for loader / side / categories, an Auto-Fill modal that reports exactly what it
filled / refreshed / skipped, Preview, and a Publish that tags incomplete posts.
"""

import re
import os
import json
import asyncio
import aiohttp
import discord
from typing import Optional
from difflib import SequenceMatcher
from datetime import datetime as _dt
from discord import app_commands, ui
from dataclasses import dataclass, field as _dc_field
from config import (
    MOD_FORUM_CHANNEL_ID, MOD_INCOMPLETE_TAG_ID, MOD_REQUIRED_FIELDS,
)
from post_audit import sync_incomplete_tag
from logger import setup_logger
from ratings import RatingView, apply_rating_field

log = setup_logger("mod_post")

EMBED_COLOR = 0x1BD96A   # Modrinth green
SEP         = "  ·  "
SPACER      = "\u200b"

_CURSEFORGE_API_KEY: str = os.getenv("CURSEFORGE_API_KEY", "")

_MR = "https://api.modrinth.com/v2"
_CF = "https://api.curseforge.com/v1"
_MR_HEADERS = {"User-Agent": "ITAD-Promotions-Bot/1.0 (Discord mod embeds)"}

# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------

MOD_PLATFORM_SERVICES: dict[str, tuple[str, str]] = {
    "modrinth":   ("🟢", "Modrinth"),
    "curseforge": ("🔥", "CurseForge"),
}

OTHER_LINK_ICONS: dict[str, str] = {
    "github":    "🐙",
    "issues":    "🐞",
    "wiki":      "📖",
    "docs":      "📚",
    "discord":   "💬",
    "website":   "🌐",
    "site":      "🌐",
    "youtube":   "📺",
    "trailer":   "🎬",
    "reddit":    "🟠",
    "twitter":   "🐦",
    "x":         "🐦",
    "twitch":    "💜",
    "kofi":      "☕",
    "patreon":   "🎁",
}

_LINK_VERBS: dict[str, str] = {
    "wiki":    "Read ↗",
    "docs":    "Read ↗",
    "discord": "Join ↗",
    "reddit":  "Visit ↗",
    "website": "Visit ↗",
    "site":    "Visit ↗",
    "youtube": "Watch ↗",
    "trailer": "Watch ↗",
}

# Short guild-emoji names tried before the generic key/KEY/Key fallbacks (same idea as game_post)
_EMOJI_ALIASES: dict[str, tuple[str, ...]] = {
    "youtube": ("YT",),
    "twitter": ("X",),
    "github":  ("GH",),
}

# Canonical loader names (this order is also the display order)
_LOADERS: list[tuple[str, str, str]] = [
    ("Forge",      "🔨", "Classic Java mod loader"),
    ("Fabric",     "🪢", "Lightweight, fast-updating loader"),
    ("NeoForge",   "🔩", "Community fork of Forge"),
    ("Quilt",      "🧵", "Fork of Fabric with extra features"),
    ("LiteLoader", "💡", "Minimal legacy loader"),
]
LOADER_EMOJI: dict[str, str] = {n: e for n, e, _ in _LOADERS}
_LOADER_CANON: dict[str, str] = {n.lower(): n for n, _, _ in _LOADERS}
_LOADER_RE = re.compile(r"NeoForge|Forge|Fabric|Quilt|LiteLoader", re.I)

# (Modrinth slug, display label, emoji)
_CATEGORIES: list[tuple[str, str, str]] = [
    ("adventure",      "Adventure",        "🗺️"),
    ("cursed",         "Cursed",           "💀"),
    ("decoration",     "Decoration",       "🪑"),
    ("economy",        "Economy",          "💰"),
    ("equipment",      "Equipment",        "⚔️"),
    ("food",           "Food",             "🍖"),
    ("game-mechanics", "Game Mechanics",   "⚙️"),
    ("library",        "Library",          "📚"),
    ("magic",          "Magic",            "🔮"),
    ("management",     "Management",       "🗂️"),
    ("minigame",       "Minigame",         "🎲"),
    ("mobs",           "Mobs",             "🐺"),
    ("optimization",   "Optimization",     "⚡"),
    ("social",         "Social",           "💬"),
    ("storage",        "Storage",          "📦"),
    ("technology",     "Technology",       "🔧"),
    ("transportation", "Transportation",   "🚂"),
    ("utility",        "Utility",          "🧰"),
    ("worldgen",       "World Generation", "🌍"),
]
_CAT_SLUG_TO_LABEL = {s: l for s, l, _ in _CATEGORIES}
_CAT_LABEL_EMOJI   = {l.lower(): e for _, l, e in _CATEGORIES}

_CF_LOADER_IDS = {1: "Forge", 3: "LiteLoader", 4: "Fabric", 5: "Quilt", 6: "NeoForge"}

_PRETTY_MISSING = {
    "description": "Description", "author": "Author", "mod_version": "Version",
    "mc_versions": "MC versions", "mod_loader": "Mod loader", "side": "Side",
    "license": "License", "link": "Modrinth / CurseForge link", "image": "Icon",
    "categories": "Categories", "downloads": "Downloads", "banner": "Banner",
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _emoji(guild: "discord.Guild | None", *names: str, fallback: str = "") -> str:
    """Return the first matching guild custom emoji, or `fallback`."""
    if guild is None:
        return fallback
    for name in names:
        found = discord.utils.find(lambda e, n=name.lower(): e.name.lower() == n, guild.emojis)
        if found:
            return str(found)
    return fallback


def _icon_for(guild: "discord.Guild | None", key: str, fallback: str) -> str:
    extra = _EMOJI_ALIASES.get(key, ())
    return _emoji(guild, *extra, key, key.upper(), key.title(), fallback=fallback)


def _spacer(embed: discord.Embed) -> None:
    embed.add_field(name=SPACER, value=SPACER, inline=False)


def _parse_kv(text: str) -> dict[str, str]:
    """Parse 'key: value' lines into a dict (keys lowercased, spaces/dashes removed)."""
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


def _fmt_date(raw: str) -> str:
    """Parse common date formats → 'Month DD, YYYY'. Unknown → unchanged."""
    s          = raw.strip()
    normalised = s.replace(".", "-").replace("/", "-")
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%m-%d-%Y", "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y"):
        for src in (normalised, s):
            try:
                return _dt.strptime(src, fmt).strftime("%B %d, %Y")
            except ValueError:
                pass
    return s


def _parse_fmt_date(s: str) -> "_dt | None":
    try:
        return _dt.strptime(s, "%B %d, %Y")
    except (ValueError, TypeError):
        return None


def _fmt_count(n: int) -> str:
    """12345 → '12.3K', 4_200_000 → '4.2M'."""
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f}B".replace(".0B", "B")
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    if n >= 10_000:
        return f"{n / 1_000:.0f}K"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K".replace(".0K", "K")
    return str(n)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def _match_score(query: str, name: str) -> int:
    """0 = not a plausible match … 4 = exact. Stops 'Sodium' matching 'Continuity'."""
    q, n = _norm(query), _norm(name)
    if not q or not n:
        return 0
    if q == n:
        return 4
    if n.startswith(q) or q.startswith(n):
        return 3
    if q in n or n in q:
        return 2
    if SequenceMatcher(None, q, n).ratio() >= 0.8:
        return 1
    return 0


def _pick_best(query: str, items: list[dict], name_key: str, pop_key: str) -> "dict | None":
    """Best name match; ties broken by popularity."""
    scored = [(_match_score(query, it.get(name_key, "")), it.get(pop_key, 0) or 0, it) for it in items]
    scored = [t for t in scored if t[0] > 0]
    if not scored:
        return None
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return scored[0][2]


def _fmt_loaders(loaders_str: str) -> str:
    """'Forge, Fabric' → '🔨 Forge  ·  🪢 Fabric'"""
    parts: list[str] = []
    for raw in loaders_str.split(","):
        raw = raw.strip()
        if not raw:
            continue
        name  = _LOADER_CANON.get(raw.lower(), raw)
        emoji = LOADER_EMOJI.get(name, "")
        parts.append(f"{emoji} {name}".strip())
    return SEP.join(parts)


def _fmt_categories(cats: str) -> str:
    parts: list[str] = []
    for c in cats.split(","):
        c = c.strip()
        if not c:
            continue
        e = _CAT_LABEL_EMOJI.get(c.lower(), "")
        parts.append(f"{e} {c}".strip())
    return SEP.join(parts)


def _canon_loaders(items: list[str]) -> list[str]:
    """Canonicalise + order loader names; unknown names are kept at the end."""
    known = {_LOADER_CANON[i.strip().lower()] for i in items if i.strip().lower() in _LOADER_CANON}
    extra = [i.strip() for i in items if i.strip() and i.strip().lower() not in _LOADER_CANON]
    return [n for n, _, _ in _LOADERS if n in known] + extra


# ── Minecraft version handling ────────────────────────────────────────────

def _mc_sort_key(v: str) -> tuple:
    try:
        return tuple(int(p) for p in v.split("."))
    except ValueError:
        return (0,)


def _is_mc_version(v: str) -> bool:
    """True only for real MC release versions (1.x or 1.x.y) — rejects Forge builds, Java, snapshots."""
    parts = v.split(".")
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        return False
    major, minor = int(parts[0]), int(parts[1])
    if major != 1 or minor > 30:
        return False
    if len(parts) == 3 and int(parts[2]) >= 10:
        return False
    return True


def _mc_series(v: str) -> tuple:
    return _mc_sort_key(v)[:2]


def _compress_mc(versions: list[str], max_groups: int = 8) -> str:
    """
    Compact, honest version list. Contiguous patches collapse to a range, gaps are listed:
      1.21, 1.21.1, 1.21.2, 1.21.3, 1.20.1, 1.20.4, 1.19.2  →  1.21–1.21.3 · 1.20.1, 1.20.4 · 1.19.2
    """
    groups: dict[tuple, list[str]] = {}
    for v in set(versions):
        groups.setdefault(_mc_series(v), []).append(v)

    parts: list[str] = []
    for key in sorted(groups, reverse=True):
        vs = sorted(groups[key], key=_mc_sort_key)
        patches = [(_mc_sort_key(v)[2] if len(_mc_sort_key(v)) > 2 else 0) for v in vs]
        contiguous = patches == list(range(patches[0], patches[0] + len(patches)))
        if len(vs) == 1:
            parts.append(vs[0])
        elif contiguous and len(vs) > 2:
            parts.append(f"{vs[0]}–{vs[-1]}")
        else:
            parts.append(", ".join(vs))
    if len(parts) > max_groups:
        hidden = len(parts) - max_groups
        parts = parts[:max_groups] + [f"+{hidden} older"]
    return SEP.join(parts)


# ── Link reference parsing ────────────────────────────────────────────────

def _parse_modrinth_ref(text: str) -> str:
    """Modrinth URL / slug / project id → slug-or-id ('' if unusable)."""
    text = (text or "").strip()
    if not text:
        return ""
    m = re.search(r"modrinth\.com/(?:mod|plugin|datapack|shader|resourcepack|modpack)/([^/?#\s]+)", text)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_!@$()`.+,\"'\-]{3,64}", text):
        return text
    return ""


def _parse_cf_ref(text: str) -> tuple[str, str]:
    """CurseForge URL / numeric id → ('slug'|'id', value) or ('', '')."""
    text = (text or "").strip()
    if not text:
        return ("", "")
    m = re.search(r"curseforge\.com/minecraft/mc-mods/([^/?#\s]+)", text)
    if m:
        return ("slug", m.group(1))
    if text.isdigit():
        return ("id", text)
    return ("", "")


def _route_source(source: str) -> tuple[str, str]:
    """/modpost source:<url> → (modrinth_ref, curseforge_ref)."""
    if "curseforge" in source.lower():
        return ("", source)
    return (source, "")


# ---------------------------------------------------------------------------
# Auto-fill — Modrinth (primary, no key) and CurseForge (secondary, key req.)
# ---------------------------------------------------------------------------

def _clean_license_id(raw_id: str) -> str:
    """LicenseRef-Polyform-Shield-1.0.0 → Polyform Shield 1.0.0"""
    return re.sub(r"^LicenseRef-", "", raw_id).replace("-", " ").strip()


async def _get_json(
    session: aiohttp.ClientSession, url: str, *,
    params: "dict | None" = None, headers: "dict | None" = None,
):
    """GET → parsed JSON, or None on any failure (logged)."""
    try:
        async with session.get(url, params=params, headers=headers) as resp:
            if resp.status != 200:
                log.warning(f"GET {url} → HTTP {resp.status}")
                return None
            return await resp.json()
    except Exception as e:
        log.warning(f"GET {url} failed: {e}")
        return None


async def _fetch_modrinth(name: str, ref: str, session: aiohttp.ClientSession) -> dict:
    """
    Modrinth lookup by explicit URL/slug first, otherwise a name search that must
    actually resemble the query. Returns fillable fields (+ '_name' / '_id' / '_downloads_raw').
    """
    RECENT_FALLBACK = 15
    try:
        proj = None
        if ref:
            proj = await _get_json(session, f"{_MR}/project/{ref}", headers=_MR_HEADERS)
            if not isinstance(proj, dict):
                proj = None
                log.info(f"Modrinth: '{ref}' not found as slug/id — falling back to name search")

        if proj is None:
            data = await _get_json(
                session, f"{_MR}/search", headers=_MR_HEADERS,
                params={"query": name, "limit": "8", "facets": '[["project_type:mod"]]'},
            )
            hits = data.get("hits", []) if isinstance(data, dict) else []
            best = _pick_best(name, hits, "title", "downloads")
            if not best:
                log.info(f"Modrinth: no plausible match for '{name}' (got {[h.get('title') for h in hits]})")
                return {}
            proj = await _get_json(session, f"{_MR}/project/{best['project_id']}", headers=_MR_HEADERS)
            if not isinstance(proj, dict):
                return {}

        pid  = proj["id"]
        slug = proj.get("slug", pid)
        log.info(f"Modrinth: matched '{proj.get('title')}' (id={pid}) for '{name}'")

        versions_raw, members = await asyncio.gather(
            _get_json(session, f"{_MR}/project/{pid}/version",
                      params={"include_changelog": "false"}, headers=_MR_HEADERS),
            _get_json(session, f"{_MR}/project/{pid}/members", headers=_MR_HEADERS),
        )
        versions: list[dict] = versions_raw if isinstance(versions_raw, list) else []

        out: dict = {"_name": proj.get("title", ""), "_id": pid}

        if desc := proj.get("description"):
            out["description"] = desc.strip()[:480]

        if isinstance(members, list):
            owners = [m["user"]["username"] for m in members if m.get("role") == "Owner"]
            others = [m["user"]["username"] for m in members if m.get("role") != "Owner"]
            if names := (owners + others)[:3]:
                out["author"] = ", ".join(names)

        if lic := proj.get("license"):
            raw_name = (lic.get("name") or "").strip()
            raw_id   = (lic.get("id")   or "").strip()
            out["license"] = raw_name or _clean_license_id(raw_id)

        cats: list[str] = []
        for slug_c in (proj.get("categories") or []) + (proj.get("additional_categories") or []):
            if slug_c == "featured":
                continue
            label = _CAT_SLUG_TO_LABEL.get(slug_c, slug_c.replace("-", " ").title())
            if label not in cats:
                cats.append(label)
        if cats:
            out["categories"] = ", ".join(cats[:5])

        dl = int(proj.get("downloads") or 0)
        if dl:
            out["downloads"] = _fmt_count(dl)
            out["_downloads_raw"] = dl
        if fol := int(proj.get("followers") or 0):
            out["followers"] = _fmt_count(fol)

        # ── Versions → MC versions, loaders, latest version, dates ─────────
        if versions:
            mc_all: set[str] = {g for v in versions for g in v.get("game_versions", []) if _is_mc_version(g)}
            newest_series = max((_mc_series(g) for g in mc_all), default=None)

            def _in_newest(v: dict) -> bool:
                return newest_series is not None and any(
                    _is_mc_version(g) and _mc_series(g) == newest_series for g in v.get("game_versions", [])
                )

            current = [v for v in versions if _in_newest(v)]

            # Loaders that support the newest MC series (drops long-dead historical loaders)
            loader_pool = current or versions[:RECENT_FALLBACK]
            loaders = {_LOADER_CANON[l.lower()] for v in loader_pool for l in v.get("loaders", [])
                       if l.lower() in _LOADER_CANON}
            if not loaders:
                loaders = {_LOADER_CANON[l.lower()] for l in proj.get("loaders", []) if l.lower() in _LOADER_CANON}
            if loaders:
                out["mod_loader"] = ", ".join(_canon_loaders(list(loaders)))

            if mc_all:
                out["mc_versions"] = _compress_mc(sorted(mc_all, key=_mc_sort_key, reverse=True))

            # Latest = newest *release* for the newest MC series (not a beta/alpha)
            latest = next((v for v in current if v.get("version_type") == "release"), None) \
                or next((v for v in versions if v.get("version_type") == "release"), None) \
                or versions[0]
            out["version"] = latest.get("version_number", "")

            if newest_pub := versions[0].get("date_published", ""):
                out["last_update"] = _fmt_date(newest_pub[:10])
            if oldest_pub := versions[-1].get("date_published", ""):
                out["created"] = _fmt_date(oldest_pub[:10])

            # Required dependencies → one batched name lookup
            req_ids: list[str] = []
            for d in latest.get("dependencies", []):
                if d.get("dependency_type") == "required" and d.get("project_id") and d["project_id"] not in req_ids:
                    req_ids.append(d["project_id"])
            req_ids = req_ids[:6]
            if req_ids:
                deps = await _get_json(session, f"{_MR}/projects",
                                       params={"ids": json.dumps(req_ids)}, headers=_MR_HEADERS)
                if isinstance(deps, list):
                    titles = [d.get("title") for d in deps if isinstance(d, dict) and d.get("title")]
                    if titles:
                        out["dependencies"] = ", ".join(titles)
        else:
            log.warning(f"Modrinth: no versions for {pid} — using project-level fields")
            if pub := proj.get("published"):
                out["created"] = _fmt_date(pub[:10])
            if upd := proj.get("updated"):
                out["last_update"] = _fmt_date(upd[:10])
            if lds := [_LOADER_CANON[l.lower()] for l in proj.get("loaders", []) if l.lower() in _LOADER_CANON]:
                out["mod_loader"] = ", ".join(_canon_loaders(lds))
            if gv := [v for v in proj.get("game_versions", []) if _is_mc_version(v)]:
                out["mc_versions"] = _compress_mc(sorted(gv, key=_mc_sort_key, reverse=True))

        # ── Side ───────────────────────────────────────────────────────────
        cs, ss = proj.get("client_side", ""), proj.get("server_side", "")
        if cs == "unsupported" and ss != "unsupported":
            out["side"] = "Server"
        elif ss == "unsupported" and cs != "unsupported":
            out["side"] = "Client"
        elif cs in ("required", "optional") and ss in ("required", "optional"):
            out["side"] = "Both"

        # ── Images ─────────────────────────────────────────────────────────
        if icon := proj.get("icon_url"):
            out["image_url"] = icon
        for g in proj.get("gallery") or []:
            if g.get("featured") and g.get("url"):
                out["banner_url"] = g["url"]
                break

        # ── Links ──────────────────────────────────────────────────────────
        out["modrinth_url"] = f"https://modrinth.com/{proj.get('project_type', 'mod')}/{slug}"
        if (src := proj.get("source_url")) and "github.com" in src:
            out["github_url"] = src
        if v := proj.get("wiki_url"):    out["wiki_url"]    = v
        if v := proj.get("discord_url"): out["discord_url"] = v
        if v := proj.get("issues_url"):  out["issues_url"]  = v
        for don in proj.get("donation_urls") or []:
            if "curseforge" in (don.get("url") or "").lower():
                out["curseforge_url"] = don["url"]
                break

        log.info(f"Modrinth: {len([k for k in out if not k.startswith('_')])} fields for '{name}'")
        return out

    except Exception as e:
        log.warning(f"Modrinth auto-fill failed for '{name}': {e}", exc_info=True)
        return {}


async def _fetch_curseforge(name: str, ref: tuple[str, str], session: aiohttp.ClientSession) -> dict:
    """CurseForge lookup (needs CURSEFORGE_API_KEY). classId=6 keeps it to Mods only."""
    if not _CURSEFORGE_API_KEY:
        return {}
    headers = {"x-api-key": _CURSEFORGE_API_KEY, "Accept": "application/json"}
    try:
        mod = None
        kind, value = ref
        if kind == "id":
            d = await _get_json(session, f"{_CF}/mods/{value}", headers=headers)
            mod = d.get("data") if isinstance(d, dict) else None
        elif kind == "slug":
            d = await _get_json(session, f"{_CF}/mods/search", headers=headers,
                                params={"gameId": "432", "classId": "6", "slug": value})
            lst = d.get("data", []) if isinstance(d, dict) else []
            mod = lst[0] if lst else None

        if mod is None:
            d = await _get_json(session, f"{_CF}/mods/search", headers=headers, params={
                "gameId": "432", "classId": "6", "searchFilter": name,
                "sortField": "2", "sortOrder": "desc", "pageSize": "10",
            })
            lst = d.get("data", []) if isinstance(d, dict) else []
            mod = _pick_best(name, lst, "name", "downloadCount")
            if mod is None:
                log.info(f"CurseForge: no plausible match for '{name}' (got {[m.get('name') for m in lst]})")
                return {}

        log.info(f"CurseForge: matched '{mod.get('name')}' (id={mod.get('id')}) for '{name}'")
        out: dict = {"_name": mod.get("name", ""), "_id": str(mod.get("id", ""))}

        if s := mod.get("summary"):
            out["description"] = s.strip()[:480]
        if authors := mod.get("authors"):
            out["author"] = ", ".join(a["name"] for a in authors[:3])
        if cats := [c.get("name") for c in mod.get("categories", []) if c.get("name")]:
            out["categories"] = ", ".join(cats[:5])
        if dl := int(mod.get("downloadCount") or 0):
            out["downloads"] = _fmt_count(dl)
            out["_downloads_raw"] = dl

        # latestFilesIndexes: one row per (MC version, loader) — the complete picture
        idx = mod.get("latestFilesIndexes") or []
        mc_all = {i["gameVersion"] for i in idx if _is_mc_version(i.get("gameVersion", ""))}
        if not mc_all:   # fallback: latestFiles' gameVersions strings
            for lf in mod.get("latestFiles", []):
                mc_all |= {v for v in lf.get("gameVersions", []) if _is_mc_version(v)}
        if mc_all:
            out["mc_versions"] = _compress_mc(sorted(mc_all, key=_mc_sort_key, reverse=True))
            newest = max(_mc_series(v) for v in mc_all)
            loaders = {_CF_LOADER_IDS[i["modLoader"]] for i in idx
                       if i.get("modLoader") in _CF_LOADER_IDS and _is_mc_version(i.get("gameVersion", ""))
                       and _mc_series(i["gameVersion"]) == newest}
            if not loaders:
                for lf in mod.get("latestFiles", []):
                    loaders |= {_LOADER_CANON[v.lower()] for v in lf.get("gameVersions", []) if v.lower() in _LOADER_CANON}
            if loaders:
                out["mod_loader"] = ", ".join(_canon_loaders(list(loaders)))

        files = sorted(mod.get("latestFiles", []), key=lambda f: f.get("fileDate", ""), reverse=True)
        if files and (dn := files[0].get("displayName")):
            out["version"] = dn.removesuffix(".jar")

        if v := mod.get("dateCreated"):  out["created"] = _fmt_date(v[:10])
        if v := mod.get("dateReleased") or mod.get("dateModified"):
            out["last_update"] = _fmt_date(v[:10])
        if (logo := mod.get("logo")) and logo.get("url"):
            out["image_url"] = logo["url"]
        shots = mod.get("screenshots") or []
        if shots and shots[0].get("url"):
            out["banner_url"] = shots[0]["url"]

        links = mod.get("links") or {}
        if v := links.get("websiteUrl"): out["curseforge_url"] = v
        if (v := links.get("sourceUrl")) and "github.com" in v: out["github_url"] = v
        if v := links.get("wikiUrl"):    out["wiki_url"]   = v
        if v := links.get("issuesUrl"):  out["issues_url"] = v

        log.info(f"CurseForge: {len([k for k in out if not k.startswith('_')])} fields for '{name}'")
        return out

    except Exception as e:
        log.warning(f"CurseForge auto-fill failed for '{name}': {e}", exc_info=True)
        return {}


async def autofill_mod(name: str, modrinth_ref: str = "", curseforge_ref: str = "") -> dict:
    """
    Fetch from Modrinth + CurseForge in parallel and merge.
    Modrinth wins on most fields; exceptions:
      created      → earliest of the two     last_update → latest of the two
      downloads    → summed across platforms (total reach)
      banner       → Modrinth's featured gallery image, else CurseForge's first screenshot
    Returns '' for nothing found; otherwise a dict that may contain '_modrinth' / '_curseforge'
    sub-dicts with the raw per-source results (used for the match line / debug dump).
    """
    mr_ref = _parse_modrinth_ref(modrinth_ref)
    cf_ref = _parse_cf_ref(curseforge_ref)

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        mr, cf = await asyncio.gather(
            _fetch_modrinth(name, mr_ref, session),
            _fetch_curseforge(name, cf_ref, session),
            return_exceptions=True,
        )
        mr = mr if isinstance(mr, dict) else {}
        cf = cf if isinstance(cf, dict) else {}

        # Cross-match: if one platform missed, retry it with the other's official name
        if mr and not cf and _CURSEFORGE_API_KEY and not cf_ref[0] \
                and _norm(mr.get("_name", "")) != _norm(name):
            cf = await _fetch_curseforge(mr["_name"], ("", ""), session)
        elif cf and not mr and not mr_ref and _norm(cf.get("_name", "")) != _norm(name):
            mr = await _fetch_modrinth(cf["_name"], "", session)

    if not mr and not cf:
        return {}

    result = {**cf, **mr}
    result.pop("_name", None); result.pop("_id", None); result.pop("_downloads_raw", None)

    # created: earliest
    dates = [d for d in (_parse_fmt_date(cf.get("created", "")), _parse_fmt_date(mr.get("created", ""))) if d]
    if dates:
        result["created"] = min(dates).strftime("%B %d, %Y")
    # last_update: latest
    dates = [d for d in (_parse_fmt_date(cf.get("last_update", "")), _parse_fmt_date(mr.get("last_update", ""))) if d]
    if dates:
        result["last_update"] = max(dates).strftime("%B %d, %Y")
    # downloads: sum
    total = (mr.get("_downloads_raw") or 0) + (cf.get("_downloads_raw") or 0)
    if total:
        result["downloads"] = _fmt_count(total)
    # cross-links
    if not result.get("curseforge_url") and cf.get("curseforge_url"):
        result["curseforge_url"] = cf["curseforge_url"]

    result["_modrinth"]   = mr
    result["_curseforge"] = cf
    return result


# ---------------------------------------------------------------------------
# Embed builder
# ---------------------------------------------------------------------------

def build_mod_embed(
    state: "ModWizardState",
    guild: "discord.Guild | None" = None,
    title: "str | None"           = None,
) -> discord.Embed:
    """
    Same visual language as the game / media embeds: inline info fields, a spacer, then
    one inline field per link.

      [Thumbnail: mod icon]   [Image: banner]
      [Title] = mod name      [Description] = blurb

      Row 0: 👤 Author       | 🔢 Version      | 🖥️ Side
      Row 1: ⚙️ Mod Loader   | 📜 License      | 📥 Downloads
      Row 2: 🔄 Last Update  | 📅 Created      | ❤️ Followers
      Full:  🏷️ Categories
      Full:  🧱 MC Versions
      Full:  📦 Requires
      ·····  spacer
      Row:   🟢 Modrinth | 🔥 CurseForge | 🐙 GitHub | …other links
      [Footer] = 🧩 Minecraft Mod
    """
    embed = discord.Embed(title=title, description=state.description.strip() or None, color=EMBED_COLOR)

    def _f(name: str, value: "str | None", inline: bool = True) -> None:
        if value and len(embed.fields) < 25:
            embed.add_field(name=name, value=value[:1024], inline=inline)

    _f("👤 Author",  state.author)
    _f("🔢 Version", state.mod_version)
    _f("🖥️ Side",   state.side)

    _f("⚙️ Mod Loader", _fmt_loaders(state.mod_loader) if state.mod_loader else None)
    _f("📜 License",    state.license)
    if state.downloads:
        dl = state.downloads.strip()
        _f("📥 Downloads", _fmt_count(int(dl)) if dl.isdigit() else dl)

    _f("🔄 Last Update", state.last_update)
    _f("📅 Created",     state.created)
    if state.followers:
        fl = state.followers.strip()
        _f("❤️ Followers", _fmt_count(int(fl)) if fl.isdigit() else fl)

    _f("🏷️ Categories",  _fmt_categories(state.categories) if state.categories else None, inline=False)
    _f("🧱 MC Versions", state.mc_versions, inline=False)
    _f("📦 Requires",    state.dependencies, inline=False)

    # ── Links ─────────────────────────────────────────────────────────────
    links: list[tuple[str, str, str, str]] = []   # (key, icon, label, url)
    for key, (fallback_icon, label) in MOD_PLATFORM_SERVICES.items():
        url = getattr(state, f"{key}_url", "")
        if url.startswith("http"):
            links.append((key, _icon_for(guild, key, fallback_icon), label, url))
    if state.github_url.startswith("http"):
        links.append(("github", _icon_for(guild, "github", "🐙"), "GitHub", state.github_url))
    for key, url in _parse_kv(state.other_links_raw).items():
        if not url.startswith("http") or key in ("image", "banner", "thumbnail"):
            continue
        links.append((key, _icon_for(guild, key, OTHER_LINK_ICONS.get(key, "🔗")), key.title(), url))

    if links:
        _spacer(embed)
        for key, icon, label, url in links:
            verb = _LINK_VERBS.get(key, "Open ↗")
            _f(f"{icon} {label}", f"[{verb}]({url})")

    embed.set_footer(text="🧩  Minecraft Mod")
    if state.image_url:
        embed.set_thumbnail(url=state.image_url)
    if state.banner_url:
        embed.set_image(url=state.banner_url)
    return embed


# ---------------------------------------------------------------------------
# Completeness audit (mirrors post_audit.find_missing for games)
# ---------------------------------------------------------------------------

def find_missing_mod(state: "ModWizardState") -> list[str]:
    """Return the MOD_REQUIRED_FIELDS keys that are empty on this state."""
    present = {
        "description": bool(state.description.strip()),
        "author":      bool(state.author),
        "mod_version": bool(state.mod_version),
        "mc_versions": bool(state.mc_versions),
        "mod_loader":  bool(state.mod_loader),
        "side":        bool(state.side),
        "license":     bool(state.license),
        "categories":  bool(state.categories),
        "downloads":   bool(state.downloads),
        "link":        bool(state.modrinth_url or state.curseforge_url),
        "image":       bool(state.image_url),
        "banner":      bool(state.banner_url),
    }
    missing: list[str] = []
    for key in MOD_REQUIRED_FIELDS:
        if key not in present:
            log.warning(f"Unknown MOD_REQUIRED_FIELDS entry ignored: {key!r}")
        elif not present[key]:
            missing.append(key)
    return missing


def describe_missing_mod(keys: list[str]) -> str:
    return ", ".join(_PRETTY_MISSING.get(k, k.replace("_", " ").title()) for k in keys)


# ---------------------------------------------------------------------------
# Wizard — state
# ---------------------------------------------------------------------------

def _field_label(name: str) -> str:
    """'🖥️ Side' / '<:ITAD:123> IsThereAnyDeal' → 'side' / 'isthereanydeal'."""
    name = re.sub(r"<a?:\w+:\d+>", "", name)
    return re.sub(r"^[^\w]+", "", name).strip().lower()


_LABEL_TO_ATTR = {
    "author": "author", "version": "mod_version", "side": "side", "license": "license",
    "downloads": "downloads", "followers": "followers", "last update": "last_update",
    "created": "created", "categories": "categories", "mc versions": "mc_versions",
    "requires": "dependencies",
}
_URL_RE = re.compile(r"\((https?://[^)\s]+)\)")
_MDLINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")


@dataclass
class ModWizardState:
    """All data collected across wizard steps for /modpost and /modedit."""
    mod_title: str
    origin:    discord.Interaction
    thread:    "discord.Thread | None"
    forum:     "discord.ForumChannel | None"

    description: str = ""
    # ── Mod info ──
    author:      str = ""
    mod_version: str = ""
    created:     str = ""
    last_update: str = ""
    license:     str = ""
    downloads:   str = ""   # "12.4M" — auto-filled, preserved on edit
    followers:   str = ""
    # ── Compatibility ──
    mc_versions:  str = ""
    mod_loader:   str = ""   # "Forge, Fabric" (dropdown)
    side:         str = ""   # Client / Server / Both (dropdown)
    categories:   str = ""   # "Optimization, Utility" (dropdown)
    dependencies: str = ""
    # ── Links & images ──
    modrinth_url:    str = ""
    curseforge_url:  str = ""
    github_url:      str = ""
    image_url:       str = ""   # icon → embed thumbnail
    banner_url:      str = ""   # → embed image
    other_links_raw: str = ""   # "Wiki: url\nDiscord: url"

    filled: set[str] = _dc_field(default_factory=set)

    # ── Section bookkeeping ───────────────────────────────────────────────
    def recompute_filled(self) -> None:
        checks = {
            "description": [self.description],
            "info":        [self.author, self.mod_version, self.created, self.last_update, self.license],
            "compat":      [self.mc_versions, self.mod_loader, self.side, self.categories, self.dependencies],
            "links":       [self.modrinth_url, self.curseforge_url, self.github_url,
                            self.image_url, self.banner_url, self.other_links_raw],
        }
        for key, vals in checks.items():
            (self.filled.add if any(v.strip() for v in vals) else self.filled.discard)(key)

    def status_text(self) -> str:
        def s(k: str) -> str:
            return "🟢" if k in self.filled else "⬜"
        mode = "📝 New Post" if self.thread is None else "✏️ Editing"
        return (
            f"## 🧩 {self.mod_title}  ·  {mode}\n\n"
            f"{s('description')} **Description**  *(required)*\n"
            f"{s('info')}        **Mod Info**  *(author, version, dates, license)*\n"
            f"{s('compat')}      **Compatibility**  *(MC versions, loader, side, categories, deps)*\n"
            f"{s('links')}       **Links & Images**  *(Modrinth, CurseForge, GitHub, icon, banner…)*\n\n"
            f"-# Click a section to fill it in, or hit Auto-Fill. Green = saved."
        )

    # ── Edit pre-population ───────────────────────────────────────────────
    @classmethod
    def from_embed(
        cls, embed: discord.Embed, mod_title: str,
        origin: discord.Interaction, thread: discord.Thread,
    ) -> "ModWizardState":
        """Reconstruct wizard state from an existing embed (new layout *and* legacy ones)."""
        state = cls(mod_title=mod_title, origin=origin, thread=thread, forum=None)
        state.description = (embed.description or "").strip()

        def _add_link(label: str, url: str) -> None:
            # Label decides first (a GitHub *issues* link must not replace the repo link);
            # Modrinth / CurseForge hosts are unambiguous so they also match on host.
            host = url.lower()
            if label == "modrinth" or "modrinth.com" in host:         state.modrinth_url   = url
            elif label == "curseforge" or "curseforge.com" in host:   state.curseforge_url = url
            elif label in ("github", "gh"):                           state.github_url     = url
            else:
                line = f"{label.title()}: {url}"
                state.other_links_raw = f"{state.other_links_raw}\n{line}".strip()

        seen_spacer = False
        for fld in embed.fields:
            name, value = fld.name or "", fld.value or ""
            if name == SPACER:
                seen_spacer = True
                continue
            label = _field_label(name)

            if label == "links":                     # legacy single-field links row
                for m in _MDLINK_RE.finditer(value):
                    _add_link(_field_label(m.group(1)), m.group(2))
                continue
            if seen_spacer:
                if m := _URL_RE.search(value):
                    _add_link(label, m.group(1))
                continue
            if label == "mod loader":
                state.mod_loader = ", ".join(_canon_loaders(_LOADER_RE.findall(value)))
                continue
            if label == "categories":
                items = [re.sub(r"^[^\w]+", "", p).strip() for p in re.split(r"[·,]", value)]
                state.categories = ", ".join(i for i in items if i)
                continue
            if attr := _LABEL_TO_ATTR.get(label):
                setattr(state, attr, value.strip())

        if embed.thumbnail and embed.thumbnail.url:
            state.image_url = embed.thumbnail.url
        if embed.image and embed.image.url:
            state.banner_url = embed.image.url

        # Legacy footer: "📅 Created  Jan 01, 2020  ·  Updated  Jan 01, 2024"
        if embed.footer and embed.footer.text:
            if not state.created and (m := re.search(r"Created\s+([^·]+)", embed.footer.text)):
                state.created = m.group(1).strip()
            if not state.last_update and (m := re.search(r"Updated\s+([^·]+)", embed.footer.text)):
                state.last_update = m.group(1).strip()

        state.recompute_filled()
        return state


# ---------------------------------------------------------------------------
# Auto-fill → state
# ---------------------------------------------------------------------------

# (state attr, data key, label) — order = order shown in the summary
_FIELD_SPEC: list[tuple[str, str, str]] = [
    ("description",    "description",    "📝 Description"),
    ("author",         "author",         "👤 Author"),
    ("mod_version",    "version",        "🔢 Version"),
    ("created",        "created",        "📅 Created"),
    ("last_update",    "last_update",    "🔄 Last update"),
    ("license",        "license",        "📜 License"),
    ("downloads",      "downloads",      "📥 Downloads"),
    ("followers",      "followers",      "❤️ Followers"),
    ("mc_versions",    "mc_versions",    "🧱 MC versions"),
    ("mod_loader",     "mod_loader",     "⚙️ Loader"),
    ("side",           "side",           "🖥️ Side"),
    ("categories",     "categories",     "🏷️ Categories"),
    ("dependencies",   "dependencies",   "📦 Requires"),
    ("image_url",      "image_url",      "🖼️ Icon"),
    ("banner_url",     "banner_url",     "🎞️ Banner"),
    ("modrinth_url",   "modrinth_url",   "🟢 Modrinth link"),
    ("curseforge_url", "curseforge_url", "🔥 CurseForge link"),
    ("github_url",     "github_url",     "🐙 GitHub link"),
]
# These change over time, so re-running Auto-Fill on /modedit refreshes them.
_VOLATILE = {"mod_version", "last_update", "downloads", "followers", "mc_versions", "mod_loader", "dependencies"}
_LABEL_ONLY = {"description", "image_url", "banner_url", "modrinth_url", "curseforge_url", "github_url"}


def _apply_autofill(state: ModWizardState, data: dict) -> tuple[list[str], list[str], list[str]]:
    """Apply fetched data. Returns (filled, refreshed, skipped) label lists."""
    filled: list[str] = []
    refreshed: list[str] = []
    skipped: list[str] = []

    for attr, key, label in _FIELD_SPEC:
        new = data.get(key)
        if not new:
            continue
        old = getattr(state, attr)
        shown = label if attr in _LABEL_ONLY else f"{label}: **{new}**"
        if not old:
            setattr(state, attr, new)
            filled.append(shown)
        elif attr in _VOLATILE and old != new:
            setattr(state, attr, new)
            refreshed.append(shown)
        else:
            skipped.append(label)

    # wiki / discord / issues → "Other links" (only when not already listed)
    extra: list[str] = []
    have = _parse_kv(state.other_links_raw)
    for key, label in (("wiki_url", "Wiki"), ("discord_url", "Discord"), ("issues_url", "Issues")):
        if data.get(key) and label.lower() not in have:
            extra.append(f"{label}: {data[key]}")
            filled.append(f"🔗 {label} link")
    if extra:
        state.other_links_raw = (state.other_links_raw + "\n" + "\n".join(extra)).strip()

    state.recompute_filled()
    return filled, refreshed, skipped


def _autofill_summary(
    data: dict, filled: list[str], refreshed: list[str], skipped: list[str], query: str,
) -> str:
    lines: list[str] = []
    mr, cf = data.get("_modrinth") or {}, data.get("_curseforge") or {}
    matched = []
    if mr: matched.append(f"Modrinth — **{mr.get('_name')}** (`{mr.get('_id')}`)")
    if cf: matched.append(f"CurseForge — **{cf.get('_name')}** (`{cf.get('_id')}`)")
    if matched:
        lines.append("🔎 Matched on " + "  ·  ".join(matched)
                     + "\n-# Wrong mod? Re-run Auto-Fill with the project URL.\n")
    if filled:
        lines.append("✅ **Auto-filled:**")
        lines.extend(f"  · {f}" for f in filled)
    if refreshed:
        lines.append("\n🔄 **Refreshed** *(changed since last time)*:")
        lines.extend(f"  · {r}" for r in refreshed)
    if skipped:
        lines.append("\n⏭️ **Skipped** *(already set)*:")
        lines.extend(f"  · {s}" for s in skipped)
    if not (filled or refreshed or skipped):
        lines.append("⚠️ Nothing found — try refining the name or paste the project URL.")
    if not _CURSEFORGE_API_KEY:
        lines.append("\n-# ℹ️ CurseForge isn't configured — Modrinth only (no CurseForge download count/links).")

    if os.getenv("MOD_AUTOFILL_DEBUG"):
        lines.append("\n-# **Raw API results:**")
        for label, d in (("Modrinth", mr), ("CurseForge", cf)):
            if not d:
                lines.append(f"-# ❌ {label}: no data")
            else:
                lines.append(f"-# ✅ {label}: " + ", ".join(
                    f"{k}={str(v)[:40]!r}" for k, v in d.items()))
    text = "\n".join(lines)
    return text if len(text) <= 1990 else text[:1985] + "…"


async def _run_autofill(
    state: ModWizardState, name: str, mr_ref: str, cf_ref: str, interaction: discord.Interaction,
) -> None:
    try:
        data = await autofill_mod(name, mr_ref, cf_ref)
        if not data:
            await interaction.followup.send(
                f"⚠️ Nothing found for **{name}** on Modrinth"
                + (" or CurseForge" if _CURSEFORGE_API_KEY else "")
                + " — paste the project URL in the Auto-Fill box and try again.",
                ephemeral=True,
            )
            return
        filled, refreshed, skipped = _apply_autofill(state, data)
        await interaction.followup.send(
            _autofill_summary(data, filled, refreshed, skipped, name), ephemeral=True
        )
        await state.origin.edit_original_response(content=state.status_text(), view=WizardView(state))
    except Exception as e:
        log.error(f"Mod auto-fill error: {e}", exc_info=True)
        await interaction.followup.send(f"❌ Auto-fill error: `{e}`", ephemeral=True)


# ---------------------------------------------------------------------------
# Section modals
# ---------------------------------------------------------------------------

class _WizardSectionModal(ui.Modal):
    def __init__(self, state: ModWizardState):
        super().__init__()
        self._state = state

    async def _wizard_refresh(self, interaction: discord.Interaction) -> None:
        self._state.recompute_filled()
        await interaction.response.defer()
        await self._state.origin.edit_original_response(
            content=self._state.status_text(), view=WizardView(self._state),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error(f"{self.__class__.__name__} error: {error}", exc_info=True)
        try:
            await interaction.response.send_message(f"❌ `{error}`", ephemeral=True)
        except Exception:
            pass


class DescriptionModal(_WizardSectionModal, title="📝 Description"):
    text = ui.TextInput(
        label="Mod Description", style=discord.TextStyle.paragraph,
        placeholder="A short description of what this mod does.",
        required=True, max_length=1000,
    )

    def __init__(self, state: ModWizardState):
        super().__init__(state)
        if state.description:
            self.text.default = state.description

    async def on_submit(self, interaction: discord.Interaction):
        self._state.description = self.text.value.strip()
        await self._wizard_refresh(interaction)


class InfoModal(_WizardSectionModal, title="📋 Mod Info"):
    author      = ui.TextInput(label="Author(s)",       placeholder="e.g. JourneyMap Team", required=False, max_length=100)
    mod_version = ui.TextInput(label="Current Version", placeholder="e.g. 1.20.1-5.9.9", required=False, max_length=60)
    created     = ui.TextInput(label="Created Date",    placeholder="Any format — 2021-01-15 · Jan 15 2021", required=False, max_length=50)
    last_update = ui.TextInput(label="Last Update",     placeholder="Any format — auto-filled by Auto-Fill", required=False, max_length=50)
    license     = ui.TextInput(label="License",         placeholder="e.g. MIT · ARR · LGPLv2.1 · CC BY-NC", required=False, max_length=60)

    def __init__(self, state: ModWizardState):
        super().__init__(state)
        if state.author:      self.author.default      = state.author
        if state.mod_version: self.mod_version.default = state.mod_version
        if state.created:     self.created.default     = state.created
        if state.last_update: self.last_update.default = state.last_update
        if state.license:     self.license.default     = state.license

    async def on_submit(self, interaction: discord.Interaction):
        s = self._state
        s.author      = self.author.value.strip()
        s.mod_version = self.mod_version.value.strip()
        s.created     = _fmt_date(self.created.value)     if self.created.value.strip()     else ""
        s.last_update = _fmt_date(self.last_update.value) if self.last_update.value.strip() else ""
        s.license     = self.license.value.strip()
        await self._wizard_refresh(interaction)


class CompatModal(_WizardSectionModal, title="⚙️ Versions & Dependencies"):
    mc_versions = ui.TextInput(
        label="Minecraft Version(s)",
        placeholder="e.g. 1.20.1, 1.21  —  or  1.16.5–1.21.4",
        required=False, max_length=300,
    )
    dependencies = ui.TextInput(
        label="Required Dependencies",
        placeholder="e.g. GeckoLib, Patchouli, Cloth Config",
        required=False, max_length=300,
    )

    def __init__(self, state: ModWizardState):
        super().__init__(state)
        if state.mc_versions:  self.mc_versions.default  = state.mc_versions
        if state.dependencies: self.dependencies.default = state.dependencies

    async def on_submit(self, interaction: discord.Interaction):
        self._state.mc_versions  = self.mc_versions.value.strip()
        self._state.dependencies = self.dependencies.value.strip()
        await self._wizard_refresh(interaction)


class LinksModal(_WizardSectionModal, title="🔗 Links & Images"):
    modrinth_url = ui.TextInput(
        label="Modrinth URL", placeholder="https://modrinth.com/mod/...",
        required=False, max_length=200,
    )
    curseforge_url = ui.TextInput(
        label="CurseForge URL", placeholder="https://www.curseforge.com/minecraft/mc-mods/...",
        required=False, max_length=200,
    )
    github_url = ui.TextInput(
        label="GitHub URL", placeholder="https://github.com/...",
        required=False, max_length=200,
    )
    image_url = ui.TextInput(
        label="Mod Icon URL  (embed thumbnail)",
        placeholder="https://...  (also the thread preview in the forum list)",
        required=False, max_length=500,
    )
    other_links_raw = ui.TextInput(
        label="Other Links  (Name: URL per line)",
        style=discord.TextStyle.paragraph,
        placeholder="Banner: https://...  (big image)\nWiki: https://...\nDiscord: https://...",
        required=False, max_length=600,
    )

    def __init__(self, state: ModWizardState):
        super().__init__(state)
        if state.modrinth_url:   self.modrinth_url.default   = state.modrinth_url
        if state.curseforge_url: self.curseforge_url.default = state.curseforge_url
        if state.github_url:     self.github_url.default     = state.github_url
        if state.image_url:      self.image_url.default      = state.image_url
        lines = ([f"Banner: {state.banner_url}"] if state.banner_url else []) \
            + ([state.other_links_raw] if state.other_links_raw else [])
        if lines:
            self.other_links_raw.default = "\n".join(lines)[:600]

    async def on_submit(self, interaction: discord.Interaction):
        s = self._state
        s.modrinth_url   = self.modrinth_url.value.strip()
        s.curseforge_url = self.curseforge_url.value.strip()
        s.github_url     = self.github_url.value.strip()
        s.image_url      = self.image_url.value.strip()

        # Pull the banner out of the free-form box (same trick /gamepost uses for "image")
        banner, kept = "", []
        for line in self.other_links_raw.value.strip().splitlines():
            key, _, url = line.partition(":")
            if key.strip().lower() in ("banner", "image") and url.strip().startswith(("http", "//")):
                banner = line.partition(":")[2].strip()
            elif line.strip():
                kept.append(line.strip())
        s.banner_url      = banner
        s.other_links_raw = "\n".join(kept)
        await self._wizard_refresh(interaction)


class AutoFillModal(_WizardSectionModal, title="🔍 Auto-Fill from Web"):
    query = ui.TextInput(
        label="Mod name", placeholder="Used to search Modrinth (and CurseForge)",
        required=True, max_length=100,
    )
    modrinth_ref = ui.TextInput(
        label="Modrinth URL or slug  (optional)",
        placeholder="Leave blank to search by name", required=False, max_length=200,
    )
    curseforge_ref = ui.TextInput(
        label="CurseForge URL  (optional)",
        placeholder="Leave blank to search by name", required=False, max_length=200,
    )

    def __init__(self, state: ModWizardState):
        super().__init__(state)
        self.query.default = state.mod_title
        if state.modrinth_url:   self.modrinth_ref.default   = state.modrinth_url
        if state.curseforge_url: self.curseforge_ref.default = state.curseforge_url

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await _run_autofill(
            self._state,
            name=self.query.value.strip(),
            mr_ref=self.modrinth_ref.value.strip(),
            cf_ref=self.curseforge_ref.value.strip(),
            interaction=interaction,
        )


# ---------------------------------------------------------------------------
# Dropdown selects
# ---------------------------------------------------------------------------

async def _select_callback(interaction: discord.Interaction, state: ModWizardState) -> None:
    state.recompute_filled()
    await interaction.response.defer()
    await state.origin.edit_original_response(content=state.status_text(), view=WizardView(state))


class _ModLoaderSelect(discord.ui.Select):
    def __init__(self, state: ModWizardState, row: int = 2):
        cur = {_LOADER_CANON.get(l.strip().lower(), l.strip()) for l in state.mod_loader.split(",") if l.strip()}
        super().__init__(
            placeholder="⚙️ Mod Loader  (pick all that apply)",
            options=[discord.SelectOption(label=n, value=n, emoji=e, description=d, default=n in cur)
                     for n, e, d in _LOADERS],
            min_values=0, max_values=len(_LOADERS), row=row,
        )
        self._state = state

    async def callback(self, interaction: discord.Interaction):
        # Keep any loader the dropdown doesn't know about (e.g. typed by hand)
        extra = [l.strip() for l in self._state.mod_loader.split(",")
                 if l.strip() and l.strip().lower() not in _LOADER_CANON]
        self._state.mod_loader = ", ".join(_canon_loaders(list(self.values) + extra))
        await _select_callback(interaction, self._state)


class _SideSelect(discord.ui.Select):
    _OPTS = [
        ("Client", "Runs only on the client (minimap, shaders, HUD)"),
        ("Server", "Runs only on the server (world gen, economy)"),
        ("Both",   "Needs to be installed on client and server"),
    ]

    def __init__(self, state: ModWizardState, row: int = 3):
        super().__init__(
            placeholder="🖥️ Side — Client / Server / Both",
            options=[discord.SelectOption(label=l, value=l, description=d, default=state.side == l)
                     for l, d in self._OPTS],
            row=row,
        )
        self._state = state

    async def callback(self, interaction: discord.Interaction):
        self._state.side = self.values[0]
        await _select_callback(interaction, self._state)


class _CategoriesSelect(discord.ui.Select):
    def __init__(self, state: ModWizardState, row: int = 4):
        cur = {c.strip().lower() for c in state.categories.split(",") if c.strip()}
        super().__init__(
            placeholder="🏷️ Categories  (pick up to 5)",
            options=[discord.SelectOption(label=l, value=l, emoji=e, default=l.lower() in cur)
                     for _, l, e in _CATEGORIES],
            min_values=0, max_values=5, row=row,
        )
        self._state = state

    async def callback(self, interaction: discord.Interaction):
        known = {l.lower() for _, l, _ in _CATEGORIES}
        extra = [c.strip() for c in self._state.categories.split(",")
                 if c.strip() and c.strip().lower() not in known]
        merged = (list(self.values) + extra)[:5]
        self._state.categories = ", ".join(merged)
        await _select_callback(interaction, self._state)


# ---------------------------------------------------------------------------
# Wizard view
# ---------------------------------------------------------------------------

class WizardView(discord.ui.View):
    """Main control panel — section buttons, dropdowns, Auto-Fill / Preview / Publish."""

    def __init__(self, state: ModWizardState):
        super().__init__(timeout=600)
        self._state = state
        _f = state.filled
        if "description" in _f: self.btn_description.style = discord.ButtonStyle.success
        if "info"        in _f: self.btn_info.style        = discord.ButtonStyle.success
        if "compat"      in _f: self.btn_compat.style      = discord.ButtonStyle.success
        if "links"       in _f: self.btn_links.style       = discord.ButtonStyle.success
        self.add_item(_ModLoaderSelect(state,  row=2))
        self.add_item(_SideSelect(state,       row=3))
        self.add_item(_CategoriesSelect(state, row=4))

    # ── Row 0: section buttons ────────────────────────────────────────────
    @discord.ui.button(label="📝 Description", style=discord.ButtonStyle.secondary, row=0)
    async def btn_description(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(DescriptionModal(self._state))

    @discord.ui.button(label="📋 Mod Info", style=discord.ButtonStyle.secondary, row=0)
    async def btn_info(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(InfoModal(self._state))

    @discord.ui.button(label="🧱 Versions & Deps", style=discord.ButtonStyle.secondary, row=0)
    async def btn_compat(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(CompatModal(self._state))

    @discord.ui.button(label="🔗 Links & Images", style=discord.ButtonStyle.secondary, row=0)
    async def btn_links(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(LinksModal(self._state))

    # ── Row 1: actions ────────────────────────────────────────────────────
    @discord.ui.button(label="🔍 Auto-Fill", style=discord.ButtonStyle.primary, row=1)
    async def btn_autofill(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(AutoFillModal(self._state))

    @discord.ui.button(label="👁️ Preview", style=discord.ButtonStyle.secondary, row=1)
    async def btn_preview(self, interaction: discord.Interaction, _: discord.ui.Button):
        if not self._state.description:
            await interaction.response.send_message("❌ Fill in **Description** first.", ephemeral=True)
            return
        embed = build_mod_embed(self._state, guild=interaction.guild, title=self._state.mod_title)
        missing = find_missing_mod(self._state)
        note = f"-# ⚠️ Would be tagged incomplete — missing: {describe_missing_mod(missing)}" if missing else None
        await interaction.response.send_message(content=note, embed=embed, ephemeral=True)

    @discord.ui.button(label="✅ Publish", style=discord.ButtonStyle.success, row=1)
    async def btn_publish(self, interaction: discord.Interaction, _: discord.ui.Button):
        state = self._state
        if not state.description:
            await interaction.response.send_message("❌ Fill in **Description** first.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            embed   = build_mod_embed(state, guild=interaction.guild, title=state.mod_title)
            missing = find_missing_mod(state)

            if state.thread is not None:
                # /modedit — locate and update the bot's embed message
                bot_id = interaction.client.user.id  # type: ignore[union-attr]
                target: discord.Message | None = None
                async for msg in state.thread.history(limit=50, oldest_first=True):
                    if msg.author.id == bot_id and msg.embeds:
                        target = msg
                        break
                if target is None:
                    try:
                        target = await state.thread.fetch_message(state.thread.id)
                    except discord.NotFound:
                        await interaction.followup.send(
                            "❌ Couldn't find the embed. Use `/modpost` first.", ephemeral=True)
                        return
                apply_rating_field(embed, state.thread.id)
                await target.edit(embed=embed, attachments=[], view=RatingView())

                note = ""
                if MOD_INCOMPLETE_TAG_ID:
                    try:
                        forum = state.thread.parent or await interaction.client.fetch_channel(MOD_FORUM_CHANNEL_ID)
                        await sync_incomplete_tag(state.thread, forum, missing, tag_id=MOD_INCOMPLETE_TAG_ID)
                    except Exception as e:
                        log.warning(f"Mod incomplete-tag sync failed: {e}")
                if missing:
                    note = f"\n🏷️ Still incomplete — missing: {describe_missing_mod(missing)}"
                await interaction.followup.send("✅ Mod post updated!" + note, ephemeral=True)
                log.info(f"Mod thread '{state.mod_title}' updated by {interaction.user}")

            else:
                # /modpost — create the new forum thread
                assert state.forum is not None
                kwargs: dict = {}
                if missing and MOD_INCOMPLETE_TAG_ID:
                    if tag := state.forum.get_tag(MOD_INCOMPLETE_TAG_ID):
                        kwargs["applied_tags"] = [tag]
                apply_rating_field(embed)
                thread = await state.forum.create_thread(name=state.mod_title, embed=embed, view=RatingView(), **kwargs)
                note = f"\n🏷️ Incomplete — missing: {describe_missing_mod(missing)}" if missing else ""
                await interaction.followup.send(
                    f"✅ Mod post created: {thread.thread.mention}" + note, ephemeral=True)
                log.info(f"Mod thread '{state.mod_title}' created by {interaction.user}")

            self.stop()
            for child in self.children:
                child.disabled = True  # type: ignore[union-attr]
            await state.origin.edit_original_response(
                content=f"✅ **{state.mod_title}** — published.", view=self)

        except discord.Forbidden:
            await interaction.followup.send("❌ Permission error — couldn't post/edit there.", ephemeral=True)
        except Exception as e:
            log.error(f"Mod wizard publish error: {e}", exc_info=True)
            await interaction.followup.send(f"❌ Something went wrong: `{e}`", ephemeral=True)

    async def on_timeout(self) -> None:
        try:
            self.stop()
            for child in self.children:
                child.disabled = True  # type: ignore[union-attr]
            await self._state.origin.edit_original_response(
                content="⏱️ Wizard timed out — run the command again to continue.", view=self)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Command registration
# ---------------------------------------------------------------------------

async def _find_embed_message(channel: discord.Thread, bot_id: int) -> "discord.Message | None":
    async for msg in channel.history(limit=50, oldest_first=True):
        if msg.author.id == bot_id and msg.embeds:
            return msg
    return None


def setup_mod_post_command(
    tree:  app_commands.CommandTree,
    guild: "discord.Object | None" = None,
) -> None:
    kwargs = {"guild": guild} if guild else {}

    @tree.command(name="modpost", description="Create a new mod post in the mods forum", **kwargs)
    @app_commands.describe(
        title="Mod name — becomes the forum thread name and embed title",
        source="Optional Modrinth or CurseForge URL — auto-fills the wizard straight away",
    )
    async def modpost(interaction: discord.Interaction, title: str, source: Optional[str] = None):
        if not interaction.user.guild_permissions.manage_messages:  # type: ignore[union-attr]
            await interaction.response.send_message("❌ You need **Manage Messages** permission.", ephemeral=True)
            return
        forum = interaction.client.get_channel(MOD_FORUM_CHANNEL_ID)
        if forum is None:
            try:
                forum = await interaction.client.fetch_channel(MOD_FORUM_CHANNEL_ID)
            except Exception as e:
                await interaction.response.send_message(f"❌ Couldn't find the mod forum: `{e}`", ephemeral=True)
                return
        if not isinstance(forum, discord.ForumChannel):
            await interaction.response.send_message("❌ `MOD_FORUM_CHANNEL_ID` isn't a Forum channel.", ephemeral=True)
            return

        state = ModWizardState(mod_title=title, origin=interaction, thread=None, forum=forum)

        if not source:
            await interaction.response.send_message(
                content=state.status_text(), view=WizardView(state), ephemeral=True)
            return

        # source given → run Auto-Fill before showing the wizard
        await interaction.response.defer(ephemeral=True)
        mr_ref, cf_ref = _route_source(source)
        data = await autofill_mod(title, mr_ref, cf_ref)
        extra = ""
        if data:
            filled, refreshed, skipped = _apply_autofill(state, data)
            extra = f"\n\n✅ Auto-filled **{len(filled)}** field(s) from the link — review below."
        else:
            extra = "\n\n⚠️ Couldn't auto-fill from that link — fill the sections in manually or retry Auto-Fill."
        await interaction.edit_original_response(
            content=(state.status_text() + extra)[:1990], view=WizardView(state))

    @tree.command(
        name="modedit",
        description="Update the embed on an existing mod post — run inside the thread",
        **kwargs,
    )
    async def modedit(interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_messages:  # type: ignore[union-attr]
            await interaction.response.send_message("❌ You need **Manage Messages** permission.", ephemeral=True)
            return
        channel = interaction.channel
        if not isinstance(channel, discord.Thread) or channel.parent_id != MOD_FORUM_CHANNEL_ID:
            await interaction.response.send_message("❌ Run `/modedit` inside a mod forum thread.", ephemeral=True)
            return
        target = await _find_embed_message(channel, interaction.client.user.id)  # type: ignore[union-attr]
        if target and target.embeds:
            state = ModWizardState.from_embed(target.embeds[0], channel.name, interaction, channel)
        else:
            state = ModWizardState(mod_title=channel.name, origin=interaction, thread=channel, forum=None)
        await interaction.response.send_message(
            content=state.status_text(), view=WizardView(state), ephemeral=True)

    log.info("✅ /modpost and /modedit registered")
