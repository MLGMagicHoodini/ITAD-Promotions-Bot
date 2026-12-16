import os

# Try to load from .env file first
try:
    from dotenv import load_dotenv
    load_dotenv()
    print("✅ Loaded .env file")
except ImportError:
    print("⚠️ python-dotenv not installed, using environment variables only")

# ---------------------------------------------------------------------------
# API Credentials
# ---------------------------------------------------------------------------

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
ITAD_KEY      = os.getenv("ITAD_KEY")

if not DISCORD_TOKEN or not ITAD_KEY:
    print()
    print("=" * 60)
    print("❌ Missing credentials!")
    print("=" * 60)
    print()
    print("Create a .env file in the bot's root folder with:")
    print("  DISCORD_TOKEN=your_discord_token_here")
    print("  ITAD_KEY=your_itad_key_here")
    print()
    print("Or set them as environment variables:")
    print('  $env:DISCORD_TOKEN="your_token"   # PowerShell')
    print('  export DISCORD_TOKEN="your_token"  # Linux/macOS')
    print()
    raise ValueError("Missing DISCORD_TOKEN or ITAD_KEY")

# ---------------------------------------------------------------------------
# Discord IDs
# ---------------------------------------------------------------------------

# Your server's guild ID — used to sync slash commands instantly.
# Find it by enabling Developer Mode in Discord, then right-clicking your server.
# Leave as None to sync globally (takes up to 1 hour to propagate).
GUILD_ID = int(os.getenv("GUILD_ID")) if os.getenv("GUILD_ID") else None

# Forum channel where game threads live
FORUM_CHANNEL_ID = 1335236748220829756

# Forum channel where movie/show/anime threads live
MEDIA_FORUM_CHANNEL_ID = int(os.getenv("MEDIA_FORUM_CHANNEL_ID", "0")) or 0

# Forum channel where Minecraft mod threads live
MOD_FORUM_CHANNEL_ID = int(os.getenv("MOD_FORUM_CHANNEL_ID", "0")) or 0

# ── Media auto-fill API keys ───────────────────────────────────────────────
# TMDB (The Movie Database) — free at https://www.themoviedb.org/settings/api
TMDB_API_KEY: str = os.getenv("TMDB_API_KEY", "")
# OMDB — free tier (1 000 req/day) at https://www.omdbapi.com/apikey.aspx
OMDB_API_KEY: str = os.getenv("OMDB_API_KEY", "")

# CurseForge — free at https://console.curseforge.com/
# Optional: enables CurseForge auto-fill in /modpost. Modrinth works without it.
CURSEFORGE_API_KEY: str = os.getenv("CURSEFORGE_API_KEY", "")

# Incomplete-post tag for the MODS forum (forum tags are per-forum, so this is NOT the game
# forum's INCOMPLETE_TAG_ID). Create a tag in the mods forum, copy its ID, and set
# MOD_INCOMPLETE_TAG_ID via `fly secrets set`. Leave unset to disable mod tagging.
MOD_INCOMPLETE_TAG_ID = int(os.getenv("MOD_INCOMPLETE_TAG_ID", "0")) or 0

# Fields a mod post must have to count as complete.
# Valid names: description, author, mod_version, mc_versions, mod_loader, side,
#   license, categories, downloads, link (Modrinth or CurseForge), image (icon), banner
MOD_REQUIRED_FIELDS = [
    "description", "author", "mod_version", "mc_versions", "mod_loader",
    "side", "license", "link", "image",
]

# Channel where /suggest posts community suggestions (games / movies / mods).
# Leave unset and /suggest politely says it isn't set up yet.
SUGGESTIONS_CHANNEL_ID = int(os.getenv("SUGGESTIONS_CHANNEL_ID", "0")) or 0

# How often the /search title index is rebuilt (minutes)
SEARCH_INDEX_REFRESH_MINUTES = float(os.getenv("SEARCH_INDEX_REFRESH_MINUTES", "15"))

# Channel where deal notifications are posted
NOTIFICATION_CHANNEL_ID = 1442585334180348058

# Role pinged in deal notification posts
NOTIFICATION_ROLE_ID = 1442593737741172910

# Emoji users react with on a thread's starter message to subscribe
SUBSCRIPTION_EMOJI = "🦉"

# ---------------------------------------------------------------------------
# Schedule intervals
# ---------------------------------------------------------------------------

DEAL_CHECK_INTERVAL_HOURS = float(os.getenv("DEAL_CHECK_INTERVAL_HOURS", "12"))
CLEANUP_INTERVAL_HOURS    = float(os.getenv("CLEANUP_INTERVAL_HOURS", "2"))
TAG_UPDATE_INTERVAL_HOURS = float(os.getenv("TAG_UPDATE_INTERVAL_HOURS", "12"))

# ---------------------------------------------------------------------------
# Forum Tag IDs
# ---------------------------------------------------------------------------

TAG_IDS = {
    # Price tags
    "Free":       1349393529595760740,
    "Under 5€":   1422266223550398464,
    "Under 10€":  1422266240625541300,
    "Under 20€":  1422268703487164517,
    "Under 30€":  1423377431569367221,
    "Under 40€":  1423377474628091955,
    "Under 50€":  1422266290281779200,
    "Under 60€":  1433925742936461463,
    "Under 70€":  1433925845206175784,
    # Promo tags
    "Promotion":      1335236825887014993,
    "Historical Low": 1425234555228655709,
    # Platform tags
    "Windows": 1470127638738767996,
    "Linux":   1470127619231055995,
}

# ---------------------------------------------------------------------------
# Incomplete-post tag
#
# Applied to any game post whose embed is missing one of REQUIRED_FIELDS.
# Deliberately NOT part of TAG_IDS: auto_tag.py treats every TAG_IDS entry as
# "managed" and would strip this tag on its next pass.
# ---------------------------------------------------------------------------

INCOMPLETE_TAG_ID = 1566807841858387978

# Fields that must be present for a post to count as complete.
# Valid names: description, release, genres, developer, publisher, age_rating,
#   metacritic, steam_reviews, last_update, players, disk, modes, crossplay,
#   linux, anticheat, controller, vr, mods, steam, gog, itad, trailer, website, image
# Left out on purpose (many games legitimately lack them): gog, metacritic, vr,
# mods, crossplay, website, steam_reviews, last_update.
# A field filled with "N/A" counts as present. Trailer is mandatory (no N/A).
REQUIRED_FIELDS = [
    "description", "release", "genres", "developer", "publisher", "age_rating",
    "players", "disk", "modes", "linux", "anticheat", "controller",
    "steam", "itad", "image", "trailer",
]

# Tags that yield first when a post would exceed Discord's 5-tag limit (see auto_tag.py)
LOW_PRIORITY_TAG_IDS = {INCOMPLETE_TAG_ID}

# ---------------------------------------------------------------------------
# Embed auto-refresh (embed_refresher.py)
# ---------------------------------------------------------------------------

EMBED_REFRESH_INTERVAL_HOURS = float(os.getenv("EMBED_REFRESH_INTERVAL_HOURS", "24"))
# Archived (dormant) threads are only re-checked this often — keeps Steam/Discord calls low.
EMBED_REFRESH_ARCHIVED_DAYS  = float(os.getenv("EMBED_REFRESH_ARCHIVED_DAYS", "7"))
# SteamDB is scraped, so be gentle: re-check each game's last patch date this often.
EMBED_REFRESH_STEAMDB_DAYS   = float(os.getenv("EMBED_REFRESH_STEAMDB_DAYS", "3"))

# ---------------------------------------------------------------------------
# Subscriber Notification Tiers
#
# Used by both subscriber_notifier.py (in-thread posts) and
# deal_notifier.py (channel posts) to decide which deals are worth notifying.
#
# A deal qualifies if it meets ANY tier's criteria.
# ---------------------------------------------------------------------------

# Tier 1 🔥 — Amazing deals (always notify)
TIER1_MIN_DISCOUNT        = 75    # 75%+ discount
TIER1_MAX_PRICE           = 5.0   # OR final price under €5
TIER1_ALWAYS_HISTORICAL_LOW = True  # OR any historical low

# Tier 2 ⭐ — Good deals
TIER2_MIN_DISCOUNT  = 50    # 50%+ discount AND price under €15
TIER2_MAX_PRICE     = 15.0
TIER2_ALT_DISCOUNT  = 60    # OR 60%+ discount AND price under €25
TIER2_ALT_MAX_PRICE = 25.0

# Tier 3 💎 — Impulse buys (cheap regardless of discount)
TIER3_MAX_PRICE = 3.0  # Final price under €3

# ── LEGACY-TAG (temporary — delete this block + legacy_tag.py + 2 lines in main.py when all posts are ported) ──
# Marks posts that still use the original text message instead of the bot embed.
LEGACY_TAG_ID = 1566929019641794761
LEGACY_SCAN_INTERVAL_HOURS = float(os.getenv("LEGACY_SCAN_INTERVAL_HOURS", "6"))
LOW_PRIORITY_TAG_IDS.add(LEGACY_TAG_ID)
# ── END LEGACY-TAG ──
