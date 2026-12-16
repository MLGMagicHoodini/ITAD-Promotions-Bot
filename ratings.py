"""
ratings.py - Member ratings for game / media / mod posts.

How it works:
  - Every post (the bot's embed in a forum thread) carries a persistent
    "Rate this…" dropdown (1-5 stars, plus "Remove my rating").
  - A member picks a score → vote stored → the embed's "Member Rating" field
    is rewritten in place (e.g. "⭐ 4.2/5 · 13 votes"). No command needed.
  - Picking again changes that member's vote; nobody can vote twice.
  - Votes are keyed by the forum THREAD ID (same convention as
    subscriptions.json / game_cache.json), read from the interaction's channel
    at click time - so the dropdown's custom_id is static and one registered
    view serves every post, surviving restarts and redeploys.

Storage (data/ratings.json):
  {
    "<thread_id>": { "<user_id>": 1-5, ... }
  }

This file exposes:
  - RatingView                      → pass as view= when posting/editing; register once with client.add_view()
  - apply_rating_field(embed, tid)  → add/refresh the "Member Rating" field on an embed
  - sync_rating_field(embed, tid)   → refresh the rating only if the embed already shows one (used by embed_refresher)
  - setup_rating_commands(tree)     → /ratingsbackfill (adds the dropdown to existing posts)
"""

import asyncio
import json
import os
import discord
from pathlib import Path
from discord import app_commands
from config import FORUM_CHANNEL_ID, MEDIA_FORUM_CHANNEL_ID, MOD_FORUM_CHANNEL_ID
from logger import setup_logger

log = setup_logger("ratings")

DATA_DIR     = Path("data")
DATA_DIR.mkdir(exist_ok=True)
RATINGS_FILE = DATA_DIR / "ratings.json"

FIELD_NAME = "🗳️ Member Rating"      # embed field title - change here to rename everywhere
SPACER     = "\u200b"                 # invisible field between info rows and link rows
SELECT_ID  = "member_rating:select"   # static custom_id → one registered view serves every post
CLEAR      = "clear"
MAX_FIELDS = 25


# ---------------------------------------------------------------------------
# Storage - loaded once, flushed atomically on change (same pattern as game_cache)
# ---------------------------------------------------------------------------

def _load() -> dict:
    if RATINGS_FILE.exists():
        try:
            with open(RATINGS_FILE, "r") as f:
                return json.load(f)
        except Exception as e:
            log.error(f"Could not read {RATINGS_FILE}: {e}")
    return {}


_ratings: dict[str, dict[str, int]] = _load()


def _flush() -> None:
    tmp = RATINGS_FILE.with_suffix(".json.tmp")
    try:
        with open(tmp, "w") as f:
            json.dump(_ratings, f, indent=2)
        os.replace(tmp, RATINGS_FILE)       # atomic - a crash can't leave half a file
    except Exception as e:
        log.error(f"Error saving ratings: {e}")


def set_rating(thread_id: int, user_id: int, score: int) -> None:
    _ratings.setdefault(str(thread_id), {})[str(user_id)] = score
    _flush()


def clear_rating(thread_id: int, user_id: int) -> bool:
    votes = _ratings.get(str(thread_id))
    if not votes or str(user_id) not in votes:
        return False
    del votes[str(user_id)]
    if not votes:
        del _ratings[str(thread_id)]
    _flush()
    return True


def get_stats(thread_id: int) -> tuple[float, int]:
    """(average, vote_count) - (0.0, 0) when nobody has voted."""
    votes = _ratings.get(str(thread_id)) or {}
    if not votes:
        return 0.0, 0
    return sum(votes.values()) / len(votes), len(votes)


# ---------------------------------------------------------------------------
# Embed field
# ---------------------------------------------------------------------------

def format_value(avg: float, count: int) -> str:
    if count == 0:
        return "*No ratings yet*"
    return f"⭐ **{avg:.1f}**/5 · {count} vote{'s' if count != 1 else ''}"


def _find(embed: discord.Embed) -> int | None:
    for i, f in enumerate(embed.fields):
        if f.name == FIELD_NAME:
            return i
    return None


def _author_mode(embed: discord.Embed) -> bool:
    """True when the rating is shown in the author line (fallback for embeds with 25 fields)."""
    return bool(embed.author and (embed.author.name or "").startswith(FIELD_NAME))


def has_rating(embed: discord.Embed) -> bool:
    return _find(embed) is not None or _author_mode(embed)


def apply_rating_field(embed: discord.Embed, thread_id: int | None = None) -> discord.Embed:
    """
    Make sure the embed has a Member Rating field showing the stored stats for
    `thread_id` ("No ratings yet" when thread_id is None, e.g. a brand-new post).
    Goes at the end of the info rows - just above the invisible spacer when the
    embed has one, otherwise at the very end. If the embed is already at
    Discord's 25-field limit there's no room for a field, so the rating is shown
    in the embed's author line (the small text above the title) instead; nothing
    else in the bot uses that line. Mutates and returns the embed.
    """
    avg, count = get_stats(thread_id) if thread_id is not None else (0.0, 0)
    value = format_value(avg, count)

    if (idx := _find(embed)) is not None:
        embed.set_field_at(idx, name=FIELD_NAME, value=value, inline=True)
        if _author_mode(embed):
            embed.remove_author()
        return embed

    if len(embed.fields) >= MAX_FIELDS:
        # No free slot → author line. Plain text only (author names don't render markdown).
        embed.set_author(name=f"{FIELD_NAME}: {value.replace('**', '').replace('*', '')}")
        return embed

    if _author_mode(embed):
        embed.remove_author()           # a slot has freed up - move back to the proper field
    for i, f in enumerate(embed.fields):
        if f.name == SPACER:
            embed.insert_field_at(i, name=FIELD_NAME, value=value, inline=True)
            return embed
    embed.add_field(name=FIELD_NAME, value=value, inline=True)
    return embed


def sync_rating_field(embed: discord.Embed, thread_id: int) -> bool:
    """Refresh the rating from the store, only if the embed already shows one. True if present."""
    if not has_rating(embed):
        return False
    apply_rating_field(embed, thread_id)
    return True


# ---------------------------------------------------------------------------
# Persistent dropdown
# ---------------------------------------------------------------------------

class RatingSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label=f"{i} star{'s' if i != 1 else ''}", value=str(i),
                                 emoji="⭐", description=desc)
            for i, desc in ((5, "Love it"), (4, "Really good"), (3, "Decent"), (2, "Meh"), (1, "Not for me"))
        ]
        options.append(discord.SelectOption(label="Remove my rating", value=CLEAR, emoji="🗑️"))
        super().__init__(placeholder="⭐ Rate this…", options=options,
                         min_values=1, max_values=1, custom_id=SELECT_ID)

    async def callback(self, interaction: discord.Interaction):
        message   = interaction.message
        thread_id = interaction.channel_id
        if message is None or thread_id is None or not message.embeds:
            await interaction.response.send_message("❌ Couldn't find this post's embed.", ephemeral=True)
            return

        choice = self.values[0]
        if choice == CLEAR:
            had = clear_rating(thread_id, interaction.user.id)
            reply = "🗑️ Your rating was removed." if had else "You hadn't rated this yet."
        else:
            set_rating(thread_id, interaction.user.id, int(choice))
            reply = f"✅ You rated this **{choice}/5** — thanks! Pick again anytime to change it."

        embed = message.embeds[0]
        apply_rating_field(embed, thread_id)
        # Answering with edit_message updates the post instantly; components are left untouched.
        await interaction.response.edit_message(embed=embed)
        await interaction.followup.send(reply, ephemeral=True)
        log.info(f"⭐ {interaction.user} → {choice} on thread {thread_id}")


class RatingView(discord.ui.View):
    """Persistent (timeout=None) - register once with client.add_view(RatingView())."""

    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(RatingSelect())


# ---------------------------------------------------------------------------
# Backfill - add the dropdown + field to posts that existed before this feature
# ---------------------------------------------------------------------------

def _has_rating_ui(msg: discord.Message) -> bool:
    has_select = any(getattr(c, "custom_id", None) == SELECT_ID
                     for row in msg.components for c in getattr(row, "children", []))
    return has_select and has_rating(msg.embeds[0])


async def _all_threads(forum: discord.ForumChannel) -> list[discord.Thread]:
    threads = list(forum.threads)
    seen    = {t.id for t in threads}
    async for t in forum.archived_threads(limit=None):
        if t.id not in seen:
            threads.append(t)
    return threads


async def backfill(client: discord.Client) -> dict[str, int]:
    stats = {"updated": 0, "already": 0, "skipped": 0, "errors": 0}
    bot_id = client.user.id  # type: ignore[union-attr]

    for fid in (FORUM_CHANNEL_ID, MEDIA_FORUM_CHANNEL_ID, MOD_FORUM_CHANNEL_ID):
        if not fid:
            continue
        try:
            forum = client.get_channel(fid) or await client.fetch_channel(fid)
        except Exception as e:
            log.warning(f"Backfill: couldn't load forum {fid}: {e}")
            continue
        if not isinstance(forum, discord.ForumChannel):
            continue

        for thread in await _all_threads(forum):
            try:
                msg = await thread.fetch_message(thread.id)         # the starter message
            except discord.NotFound:
                stats["skipped"] += 1
                continue
            if msg.author.id != bot_id or not msg.embeds or not msg.embeds[0].fields:
                stats["skipped"] += 1                                # legacy text post, not an embed post
                continue
            if _has_rating_ui(msg):
                stats["already"] += 1
                continue

            was_archived = thread.archived
            try:
                if was_archived:
                    await thread.edit(archived=False)
                    await asyncio.sleep(0.5)
                embed = apply_rating_field(msg.embeds[0], thread.id)
                await msg.edit(embed=embed, view=RatingView())
                stats["updated"] += 1
            except Exception as e:
                stats["errors"] += 1
                log.warning(f"Backfill failed for '{thread.name}': {e}")
            finally:
                if was_archived:
                    try:
                        await thread.edit(archived=True)
                    except Exception:
                        pass
            await asyncio.sleep(1.0)                                 # stay well inside rate limits
    return stats


def setup_rating_commands(tree: app_commands.CommandTree, guild: "discord.Object | None" = None) -> None:
    kwargs = {"guild": guild} if guild else {}

    @tree.command(name="ratingsbackfill",
                  description="Add the member-rating dropdown to every existing post (safe to re-run)",
                  **kwargs)
    async def ratingsbackfill(interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_guild:  # type: ignore[union-attr]
            await interaction.response.send_message("❌ You need **Manage Server** permission.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        lock = getattr(interaction.client, "_maintenance_lock", None)
        if lock is not None:
            async with lock:        # don't race the tag / archive / embed-refresh jobs
                stats = await backfill(interaction.client)
        else:
            stats = await backfill(interaction.client)
        await interaction.followup.send(
            f"✅ Done — **{stats['updated']}** updated, {stats['already']} already had it, "
            f"{stats['skipped']} skipped (not embed posts), {stats['errors']} errors.",
            ephemeral=True,
        )
