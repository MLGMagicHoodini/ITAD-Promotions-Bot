"""
game_post.py — Slash commands for game info embeds in the forum.

  /gamepost title:<name>   Create a new forum thread with a game embed
  /gameedit                Edit the embed of an existing thread (run inside it)
  /gamemigrate             Parse an old plain-text post and replace it with an embed

All three require Manage Messages.
"""

import re
import discord
from discord import app_commands, ui
from config import FORUM_CHANNEL_ID
from logger import setup_logger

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
}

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

    # ── Description: blurb + rating/score line ────────────────────────────
    score_parts: list[str] = []
    if v := info.get("release") or info.get("releasedate"):
        score_parts.append(f"📅 **{v}**")
    if v := info.get("rating") or info.get("agerating"):
        score_parts.append(f"🔞 **{v}**")
    if v := info.get("metacritic"):
        score_parts.append(f"⭐ **{v}**")

    full_desc = description.strip()
    if score_parts:
        full_desc += "\n\n" + SEP.join(score_parts)

    embed = discord.Embed(title=title, description=full_desc, color=EMBED_COLOR)

    # Helper — add a field only if value is non-empty; respects the 25-field cap
    def _f(name: str, value: str | None, inline: bool = True):
        if value and len(embed.fields) < 25:
            embed.add_field(name=name, value=value, inline=inline)

    # ── Row 1: Players | Disk | Modes ─────────────────────────────────────
    _f("👥 Players",    info.get("players")  or info.get("playercount"))
    _f("💿 Disk Space", info.get("disk")     or info.get("diskspace"))
    _f("🌐 Modes",      info.get("modes"))

    # ── Row 2: Crossplay | Anti-Cheat | Controller ────────────────────────
    _f("↔️ Crossplay",   info.get("crossplay"))
    _f("🛡️ Anti-Cheat", plat.get("anticheat") or plat.get("ac"))
    _f("🎮 Controller",  plat.get("controller"))

    # ── Row 3: VR | Mods ─────────────────────────────────────────────────
    _f("🥽 VR",   plat.get("vr"))
    _f("🧩 Mods", plat.get("mods") or plat.get("modsupport"))

    # ── Linux — full width (value can include ProtonDB tier + emoji) ───────
    if linux_val := plat.get("linux") or plat.get("linuxprotondb"):
        _f("🐧 Linux / ProtonDB", linux_val, inline=False)

    # ── Spacer before links ────────────────────────────────────────────────
    _spacer(embed)

    # ── Store Links — one inline field per store ───────────────────────────
    if store_links.strip():
        for key, url in _parse_kv(store_links).items():
            if not url.startswith("http") or len(embed.fields) >= 25:
                continue
            fallback_icon, label = STORE_SERVICES.get(key, ("🔗", key.title()))
            icon = _emoji(guild, key, key.upper(), key.title(), fallback=fallback_icon)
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
            icon  = _emoji(guild, key, key.upper(), key.title(), fallback=fallback_icon)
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
# Modal base
# ---------------------------------------------------------------------------

class _GameModalBase(ui.Modal, title="🎮 Game Post"):

    description: ui.TextInput = ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        placeholder="One-liner description of the game.",
        required=True,
        max_length=500,
    )
    game_info: ui.TextInput = ui.TextInput(
        label="Game Info + Multiplayer  (Key: Value)",
        style=discord.TextStyle.paragraph,
        placeholder="Release: 2024\nRating: PEGI 18\nMetacritic: 82/100\nPlayers: 1-4\nDisk: 50 GB\nModes: Co-op",
        required=True,
    )
    platform: ui.TextInput = ui.TextInput(
        label="Platform & Compatibility  (optional)",
        style=discord.TextStyle.paragraph,
        placeholder="Linux: Gold (ProtonDB)\nAnti-Cheat: None\nController: Full\nVR: No VR\nMods: Workshop",
        required=False,
    )
    store_links: ui.TextInput = ui.TextInput(
        label="Store Links  (Name: URL per line)",
        style=discord.TextStyle.paragraph,
        placeholder="Steam: https://...\nGOG: https://...\nITAD: https://...\nHumble: https://...",
        required=False,
    )
    other_links: ui.TextInput = ui.TextInput(
        label="Other Links  (Name: URL per line)",
        style=discord.TextStyle.paragraph,
        placeholder="Trailer: https://...\nWebsite: https://...\nReddit: https://...\nThumbnail: https://...",
        required=False,
    )

    def _build_embed(self, guild: discord.Guild | None, title: str | None = None) -> discord.Embed:
        return build_game_embed(
            description=self.description.value,
            game_info=self.game_info.value,
            platform=self.platform.value,
            store_links=self.store_links.value,
            other_links=self.other_links.value,
            guild=guild,
            title=title,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        log.error(f"{self.__class__.__name__} error: {error}", exc_info=True)
        msg = f"❌ Error: `{error}`"
        if not interaction.response.is_done():
            await interaction.response.send_message(msg, ephemeral=True)
        else:
            await interaction.followup.send(msg, ephemeral=True)


# ---------------------------------------------------------------------------
# /gamepost modal
# ---------------------------------------------------------------------------

class GamePostModal(_GameModalBase, title="🎮 Create Game Post"):
    def __init__(self, game_title: str, forum: discord.ForumChannel):
        super().__init__()
        self._game_title = game_title
        self._forum      = forum

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            embed  = self._build_embed(interaction.guild, title=self._game_title)
            thread = await self._forum.create_thread(name=self._game_title, embed=embed)
            await interaction.followup.send(f"✅ Game post created: {thread.mention}", ephemeral=True)
            log.info(f"Forum thread '{self._game_title}' created by {interaction.user}")
        except Exception as e:
            log.error(f"Error creating forum thread: {e}", exc_info=True)
            await interaction.followup.send(f"❌ Something went wrong: `{e}`", ephemeral=True)


# ---------------------------------------------------------------------------
# /gameedit modal
# ---------------------------------------------------------------------------

class GameEditModal(_GameModalBase, title="🎮 Edit Game Post"):
    def __init__(self, thread: discord.Thread):
        super().__init__()
        self._thread = thread

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            embed   = self._build_embed(interaction.guild, title=self._thread.name)
            starter = await self._thread.fetch_message(self._thread.id)
            await starter.edit(embed=embed)
            await interaction.followup.send("✅ Game post updated!", ephemeral=True)
            log.info(f"Thread '{self._thread.name}' updated by {interaction.user}")
        except discord.NotFound:
            await interaction.followup.send("❌ Couldn't find the starter message. Was it deleted?", ephemeral=True)
        except Exception as e:
            log.error(f"Error editing thread embed: {e}", exc_info=True)
            await interaction.followup.send(f"❌ Something went wrong: `{e}`", ephemeral=True)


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
        await interaction.response.send_modal(GamePostModal(game_title=title, forum=forum))

    @tree.command(name="gameedit", description="Update the embed on an existing game post — run inside the thread", **kwargs)
    async def gameedit(interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_messages:  # type: ignore[union-attr]
            await interaction.response.send_message("❌ You need **Manage Messages** permission.", ephemeral=True)
            return
        channel = interaction.channel
        if (
            not isinstance(channel, discord.Thread)
            or not isinstance(channel.parent, discord.ForumChannel)
            or channel.parent_id != FORUM_CHANNEL_ID
        ):
            await interaction.response.send_message("❌ Run `/gameedit` inside a game forum thread.", ephemeral=True)
            return
        await interaction.response.send_modal(GameEditModal(thread=channel))

    @tree.command(name="gamemigrate", description="Convert an old plain-text game post to an embed — run inside the thread", **kwargs)
    async def gamemigrate(interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_messages:  # type: ignore[union-attr]
            await interaction.response.send_message("❌ You need **Manage Messages** permission.", ephemeral=True)
            return
        channel = interaction.channel
        if (
            not isinstance(channel, discord.Thread)
            or not isinstance(channel.parent, discord.ForumChannel)
            or channel.parent_id != FORUM_CHANNEL_ID
        ):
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

        embed      = build_game_embed(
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
