"""
post_audit.py - Detects missing fields on game embeds and manages the "incomplete" forum tag.

  find_missing(embed)                         → list of missing REQUIRED_FIELDS keys
  describe_missing(keys)                      → human-readable list for messages/logs
  is_game_embed(embed)                        → True for embeds built by build_game_embed
  incomplete_tag_change(thread, forum, miss)  → new tag list for thread.edit(), or None if no change
  sync_incomplete_tag(thread, forum, miss)    → apply the above immediately (handles archived threads)

The tag is NOT in config.TAG_IDS, so auto_tag.py leaves it alone.
"""

import asyncio
import discord
from config import INCOMPLETE_TAG_ID, REQUIRED_FIELDS
from logger import setup_logger

log = setup_logger("post_audit")

MAX_FORUM_TAGS = 5   # Discord's hard limit of applied tags per forum post
SPACER = "\u200b"

# key → (kind, label)
#   info  = inline info field above the spacer, matched on the label at the end of the field name
#   link  = store/other-link field below the spacer (must contain a URL)
_FIELD_LABELS: dict[str, tuple[str, str]] = {
    "genres":        ("info", "Genres"),
    "developer":     ("info", "Developer"),
    "publisher":     ("info", "Publisher"),
    "age_rating":    ("info", "Age Rating"),
    "metacritic":    ("info", "Metacritic"),
    "steam_reviews": ("info", "Steam Reviews"),
    "last_update":   ("info", "Last Update"),
    "players":       ("info", "Players"),
    "disk":          ("info", "Disk Space"),
    "modes":         ("info", "Modes"),
    "crossplay":     ("info", "Crossplay"),
    "anticheat":     ("info", "Anti-Cheat"),
    "controller":    ("info", "Controller"),
    "vr":            ("info", "VR"),
    "mods":          ("info", "Mods"),
    "linux":         ("info", "ProtonDB"),      # "🐧 Linux / ProtonDB" (also matches the legacy label)
    "steam":         ("link", "Steam"),
    "gog":           ("link", "GOG"),
    "itad":          ("link", "IsThereAnyDeal"),
    "trailer":       ("link", "Trailer"),
    "website":       ("link", "Website"),
}

_PRETTY = {
    "description": "Description", "release": "Release date", "image": "Image",
    "age_rating": "Age rating", "last_update": "Last update", "steam_reviews": "Steam reviews",
    "anticheat": "Anti-cheat", "itad": "ITAD link", "steam": "Steam link", "gog": "GOG link",
    "trailer": "Trailer", "website": "Website", "linux": "Linux / ProtonDB",
}


def describe_missing(keys: list[str]) -> str:
    return ", ".join(_PRETTY.get(k, k.replace("_", " ").title()) for k in keys)


def is_game_embed(embed: discord.Embed) -> bool:
    """Game embeds always contain the invisible spacer field between info and links."""
    return any(f.name == SPACER for f in embed.fields)


def _split_fields(embed: discord.Embed):
    info, links, seen_spacer = [], [], False
    for f in embed.fields:
        if f.name == SPACER:
            seen_spacer = True
            continue
        (links if seen_spacer else info).append(f)
    return info, links


def find_missing(embed: discord.Embed) -> list[str]:
    """Return the REQUIRED_FIELDS keys that are absent/empty on this game embed."""
    info, links = _split_fields(embed)
    desc = embed.description or ""
    blurb = desc.split("\n\n📅", 1)[0].strip()

    missing: list[str] = []
    for key in REQUIRED_FIELDS:
        if key == "description":
            ok = bool(blurb)
        elif key == "release":
            ok = "📅" in desc
        elif key == "image":
            ok = bool((embed.thumbnail and embed.thumbnail.url) or (embed.image and embed.image.url))
        elif key in _FIELD_LABELS:
            kind, label = _FIELD_LABELS[key]
            pool = info if kind == "info" else links
            ok = any(
                (f.name or "").strip().endswith(label)
                and (f.value or "").strip()
                and (kind == "info" or "http" in f.value)
                for f in pool
            )
        else:
            log.warning(f"Unknown REQUIRED_FIELDS entry ignored: {key!r}")
            continue
        if not ok:
            missing.append(key)
    return missing


def incomplete_tag_change(
    thread: discord.Thread,
    forum:  discord.ForumChannel,
    missing: list[str],
    tag_id: int | None = None,
) -> list[discord.ForumTag] | None:
    """
    Work out the thread's new tag list so the incomplete tag matches `missing`.
    Returns None when nothing needs to change (or the change isn't possible).
    """
    tag_id = tag_id or INCOMPLETE_TAG_ID
    tag = forum.get_tag(tag_id)
    if tag is None:
        log.warning(f"Incomplete tag {tag_id} not found on forum '{forum.name}' — skipping")
        return None
    if thread.parent is None:
        log.warning(f"Parent forum not cached for '{thread.name}' — skipping tag sync")
        return None

    current = list(thread.applied_tags or [])
    has_tag = any(t.id == tag.id for t in current)

    if missing and not has_tag:
        if len(current) >= MAX_FORUM_TAGS:
            log.warning(f"'{thread.name}' already has {MAX_FORUM_TAGS} tags — can't add incomplete tag")
            return None
        return current + [tag]
    if not missing and has_tag:
        return [t for t in current if t.id != tag.id]
    return None


async def sync_incomplete_tag(
    thread: discord.Thread,
    forum:  discord.ForumChannel,
    missing: list[str],
    tag_id: int | None = None,
) -> bool:
    """Apply the incomplete tag change right now. Returns True if the thread was edited."""
    new_tags = incomplete_tag_change(thread, forum, missing, tag_id)
    if new_tags is None:
        return False

    was_archived = thread.archived
    if was_archived:
        await thread.edit(archived=False)
        await asyncio.sleep(0.5)
    try:
        await thread.edit(applied_tags=new_tags)
    finally:
        if was_archived:
            await thread.edit(archived=True)
    log.info(f"🏷️ '{thread.name}': incomplete tag {'added' if missing else 'removed'}"
             + (f" (missing: {describe_missing(missing)})" if missing else ""))
    return True
