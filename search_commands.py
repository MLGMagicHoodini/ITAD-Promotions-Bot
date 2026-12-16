"""
search_commands.py - Community-facing commands (usable by everyone):

  /search name:[title] category:[all|games|movies & shows|mods]
      Lists every matching post in the forums, with a link to each.
      Staff (Manage Messages) also see ⚠️ next to possible duplicate posts.

  /suggest title:[name] type:[Game|Movie/Show|Mod|Other] notes:[optional]
      Posts a suggestion embed (with 👍/👎 votes) in SUGGESTIONS_CHANNEL_ID.
      Refuses if the title already has a post, or was already suggested.

How /search stays cheap and fast: forum thread titles are kept in an in-memory index that a
background task rebuilds every SEARCH_INDEX_REFRESH_MINUTES (a few API calls). Searching never
touches the Discord API, so it answers instantly. New posts show up within one refresh.
"""

import asyncio
import re
import time
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

import discord
from discord import app_commands
from discord.ext import tasks

from config import (
    FORUM_CHANNEL_ID, MEDIA_FORUM_CHANNEL_ID, MOD_FORUM_CHANNEL_ID,
    SUGGESTIONS_CHANNEL_ID, SEARCH_INDEX_REFRESH_MINUTES,
)
from logger import setup_logger

log = setup_logger("search")

# key → (label, forum id)
_FORUMS: dict[str, tuple[str, int]] = {
    "games": ("🎮 Games",          FORUM_CHANNEL_ID),
    "media": ("🎬 Movies & Shows", MEDIA_FORUM_CHANNEL_ID),
    "mods":  ("🧩 Mods",           MOD_FORUM_CHANNEL_ID),
}
_TYPE_TO_FORUM = {"game": "games", "media": "media", "mod": "mods"}

MAX_RESULTS      = 25
DUPLICATE_RATIO  = 0.92
FUZZY_THRESHOLD  = 0.75


# ---------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Entry:
    thread_id: int
    name:      str
    forum:     str      # key in _FORUMS
    url:       str
    compact:   str      # lowercase letters+digits only
    norm:      str      # lowercase words separated by single spaces


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _make_entry(thread_id: int, name: str, forum: str, url: str) -> Entry:
    norm = _normalize(name)
    return Entry(thread_id, name, forum, url, norm.replace(" ", ""), norm)


_index: list[Entry] = []
_built_at: float = 0.0
_build_lock: asyncio.Lock | None = None


async def build_index(client: discord.Client) -> None:
    """Rebuild the title index from all configured forums (active + archived threads)."""
    global _index, _built_at, _build_lock
    if _build_lock is None:
        _build_lock = asyncio.Lock()
    async with _build_lock:
        entries: list[Entry] = []
        kept_old: set[str] = set()
        for key, (_label, forum_id) in _FORUMS.items():
            if not forum_id:
                continue
            try:
                forum = client.get_channel(forum_id) or await client.fetch_channel(forum_id)
                threads = list(forum.threads)
                async for t in forum.archived_threads(limit=None):
                    threads.append(t)
                seen = set()
                for t in threads:
                    if t.id in seen:
                        continue
                    seen.add(t.id)
                    entries.append(_make_entry(t.id, t.name, key, t.jump_url))
            except Exception as e:
                log.warning(f"Index: couldn't read {key} forum ({e}) — keeping previous entries")
                kept_old.add(key)
        entries += [e for e in _index if e.forum in kept_old]
        _index, _built_at = entries, time.time()
        log.info(f"🔎 Search index built: {len(entries)} post(s)")


async def _ensure_index(client: discord.Client) -> None:
    if not _index or time.time() - _built_at > SEARCH_INDEX_REFRESH_MINUTES * 60 * 3:
        await build_index(client)


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def _score(query_norm: str, entry: Entry) -> int:
    """0 = no match. Higher is better."""
    q_compact = query_norm.replace(" ", "")
    if not q_compact:
        return 0
    if entry.compact == q_compact:
        return 100
    if entry.norm.startswith(query_norm) or entry.compact.startswith(q_compact):
        return 90
    tokens = query_norm.split()
    if q_compact in entry.compact or all(tok in entry.compact for tok in tokens):
        return 80
    # typo tolerance: whole title, or any single word of it
    ratio = SequenceMatcher(None, q_compact, entry.compact).ratio()
    for word in entry.norm.split():
        ratio = max(ratio, SequenceMatcher(None, q_compact, word).ratio())
    return int(ratio * 70) if ratio >= FUZZY_THRESHOLD else 0


def search_entries(query: str, category: str = "all", limit: int | None = None) -> list[Entry]:
    q = _normalize(query)
    scored = []
    for e in _index:
        if category != "all" and e.forum != category:
            continue
        s = _score(q, e)
        if s:
            scored.append((s, e))
    scored.sort(key=lambda x: (-x[0], len(x[1].compact), x[1].name.lower()))
    results = [e for _, e in scored]
    return results[:limit] if limit else results


def find_duplicates(entries: list[Entry]) -> set[int]:
    """Thread IDs whose title is (nearly) identical to another post's in the same forum."""
    dupes: set[int] = set()
    for i, a in enumerate(entries):
        for b in entries[i + 1:]:
            if a.forum != b.forum or not a.compact or not b.compact:
                continue
            if a.compact == b.compact or SequenceMatcher(None, a.compact, b.compact).ratio() >= DUPLICATE_RATIO:
                dupes.update((a.thread_id, b.thread_id))
    return dupes


def _link(entry: Entry) -> str:
    safe = discord.utils.escape_markdown(entry.name).replace("[", "\\[").replace("]", "\\]")
    return f"[{safe}]({entry.url})"


# ---------------------------------------------------------------------------
# Background refresher
# ---------------------------------------------------------------------------

def start_search_index(client: discord.Client) -> None:
    """Keep the index fresh. Called once from main.py's setup_hook."""

    @tasks.loop(minutes=SEARCH_INDEX_REFRESH_MINUTES)
    async def _refresh():
        try:
            await build_index(client)
        except Exception as e:
            log.error(f"❌ Search index refresh failed: {e}", exc_info=True)

    @_refresh.before_loop
    async def _before():
        await client.wait_until_ready()

    client._search_index_task = _refresh   # keep a reference
    _refresh.start()


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def setup_search_commands(tree: app_commands.CommandTree, guild: discord.Object | None = None) -> None:
    kw = {"guild": guild} if guild else {}

    # ── /search ───────────────────────────────────────────────────────────
    @tree.command(name="search", description="Find a game, movie/show or mod post by name", **kw)
    @app_commands.guild_only()
    @app_commands.describe(name="Part of the title, e.g. payday", category="Where to look (default: everywhere)")
    @app_commands.choices(category=[
        app_commands.Choice(name="Everything",       value="all"),
        app_commands.Choice(name="Games",            value="games"),
        app_commands.Choice(name="Movies & Shows",   value="media"),
        app_commands.Choice(name="Mods",             value="mods"),
    ])
    async def search(interaction: discord.Interaction, name: str, category: str = "all"):
        await interaction.response.defer(ephemeral=True)
        await _ensure_index(interaction.client)

        results = search_entries(name, category)
        is_staff = bool(getattr(interaction.user, "guild_permissions", None)
                        and interaction.user.guild_permissions.manage_messages)

        if not results:
            hint = "\nTry fewer or shorter words."
            if SUGGESTIONS_CHANNEL_ID:
                hint += " Can't find it? Use `/suggest` to request it!"
            await interaction.followup.send(f"🔎 No posts found for **{discord.utils.escape_markdown(name)}**.{hint}", ephemeral=True)
            return

        shown  = results[:MAX_RESULTS]
        dupes  = find_duplicates(shown) if is_staff else set()
        lines  = []
        for e in shown:
            flag = "⚠️ " if e.thread_id in dupes else ""
            lines.append(f"{flag}{_link(e)} — {_FORUMS[e.forum][0]}")
        desc = "\n".join(lines)
        if len(results) > len(shown):
            desc += f"\n\n…and **{len(results) - len(shown)}** more. Add more of the title to narrow it down."

        embed = discord.Embed(
            title=f"🔎 {len(results)} result{'s' if len(results) != 1 else ''} for “{name[:80]}”",
            description=desc[:4000],
            color=discord.Color.blurple(),
        )
        if dupes:
            embed.set_footer(text=f"⚠️ {len(dupes)} posts look like duplicates of each other")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @search.autocomplete("name")
    async def search_autocomplete(interaction: discord.Interaction, current: str):
        if not current.strip() or not _index:
            return []
        category = getattr(interaction.namespace, "category", None) or "all"
        return [
            app_commands.Choice(name=f"{_FORUMS[e.forum][0].split()[0]} {e.name}"[:100], value=e.name[:100])
            for e in search_entries(current, category, limit=25)
        ]

    # ── /suggest ──────────────────────────────────────────────────────────
    @tree.command(name="suggest", description="Suggest a game, movie/show or mod to be added", **kw)
    @app_commands.guild_only()
    @app_commands.describe(
        title="Name of the game / movie / show / mod",
        type="What kind of thing is it?",
        notes="Optional: a link or a short reason (max 300 characters)",
    )
    @app_commands.choices(type=[
        app_commands.Choice(name="Game",         value="game"),
        app_commands.Choice(name="Movie / Show", value="media"),
        app_commands.Choice(name="Mod",          value="mod"),
        app_commands.Choice(name="Other",        value="other"),
    ])
    @app_commands.checks.cooldown(1, 60.0, key=lambda i: i.user.id)
    async def suggest(
        interaction: discord.Interaction,
        title: app_commands.Range[str, 2, 100],
        type:  str = "game",
        notes: app_commands.Range[str, 0, 300] = "",
    ):
        if not SUGGESTIONS_CHANNEL_ID:
            await interaction.response.send_message("❌ Suggestions aren't set up yet.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await _ensure_index(interaction.client)

        # 1) Already has a post?
        forum_key = _TYPE_TO_FORUM.get(type, "all")
        q = _normalize(title)
        existing = [
            e for e in search_entries(title, forum_key)
            if e.compact == q.replace(" ", "")
            or SequenceMatcher(None, e.compact, q.replace(" ", "")).ratio() >= DUPLICATE_RATIO
        ]
        if existing:
            links = "\n".join(f"• {_link(e)} — {_FORUMS[e.forum][0]}" for e in existing[:5])
            await interaction.followup.send(f"✅ That one already has a post:\n{links}", ephemeral=True)
            return

        channel = interaction.client.get_channel(SUGGESTIONS_CHANNEL_ID)
        try:
            channel = channel or await interaction.client.fetch_channel(SUGGESTIONS_CHANNEL_ID)
        except Exception as e:
            log.error(f"Suggestions channel unavailable: {e}")
            await interaction.followup.send("❌ Couldn't reach the suggestions channel. Please tell a mod.", ephemeral=True)
            return

        # 2) Already suggested recently?
        bot_id = interaction.client.user.id
        try:
            async for msg in channel.history(limit=100):
                if msg.author.id == bot_id and msg.embeds and msg.embeds[0].fields:
                    if _normalize(msg.embeds[0].fields[0].value).replace(" ", "") == q.replace(" ", ""):
                        await interaction.followup.send(
                            f"👍 Someone already suggested that — go vote on it: {msg.jump_url}", ephemeral=True)
                        return
        except discord.Forbidden:
            pass

        # 3) Post it
        type_label = {"game": "🎮 Game", "media": "🎬 Movie / Show", "mod": "🧩 Mod", "other": "✨ Other"}.get(type, "✨ Other")
        embed = discord.Embed(title="💡 New suggestion", color=discord.Color.gold())
        embed.add_field(name="Title", value=discord.utils.escape_markdown(title), inline=False)
        embed.add_field(name="Type",  value=type_label, inline=True)
        if notes.strip():
            embed.add_field(name="Notes", value=notes.strip(), inline=False)
        embed.set_footer(text=f"Suggested by {interaction.user.display_name}",
                         icon_url=interaction.user.display_avatar.url)
        try:
            sent = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            for emoji in ("👍", "👎"):
                await sent.add_reaction(emoji)
        except discord.Forbidden:
            log.error("Missing permission to post in the suggestions channel")
            await interaction.followup.send("❌ I can't post in the suggestions channel. Please tell a mod.", ephemeral=True)
            return
        await interaction.followup.send(f"✅ Thanks! Your suggestion was posted: {sent.jump_url}", ephemeral=True)

    @suggest.error
    async def suggest_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
        if isinstance(error, app_commands.CommandOnCooldown):
            await interaction.response.send_message(
                f"⏳ Easy there — you can suggest again in {int(error.retry_after) + 1}s.", ephemeral=True)
        else:
            log.error(f"/suggest error: {error}", exc_info=error)
            if not interaction.response.is_done():
                await interaction.response.send_message("❌ Something went wrong.", ephemeral=True)
