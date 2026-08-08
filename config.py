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
    "Under 15€":  1422268782222643271,
    "Under 20€":  1422268703487164517,
    "Under 25€":  1422266263001894984,
    "Under 30€":  1423377431569367221,
    "Under 35€":  1423377455783219241,
    "Under 40€":  1423377474628091955,
    "Under 45€":  1423377495599878317,
    "Under 50€":  1422266290281779200,
    "Under 55€":  1433925718756298862,
    "Under 60€":  1433925742936461463,
    "Under 65€":  1433925865418395658,
    "Under 70€":  1433925845206175784,
    "Under 80€":  1436714321274077314,
    # Promo tags
    "Promotion":      1335236825887014993,
    "Historical Low": 1425234555228655709,
    # Platform tags
    "Windows": 1470127638738767996,
    "Linux":   1470127619231055995,
}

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
