import os

# Try to load from .env file first
try:
    from dotenv import load_dotenv
    load_dotenv()
    print("✅ Loaded .env file")
except ImportError:
    print("⚠️ python-dotenv not installed, using environment variables only")

# -----------------------------
# 🔑 API CREDENTIALS
# -----------------------------
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
ITAD_KEY = os.getenv("ITAD_KEY")

# Validate credentials
if not DISCORD_TOKEN or not ITAD_KEY:
    print("\n" + "="*60)
    print("❌ Missing credentials!")
    print("="*60)
    print("\nCreate a file named '.env' in the same folder with:")
    print("DISCORD_TOKEN=your_discord_token_here")
    print("ITAD_KEY=your_itad_key_here")
    print("\nOr set environment variables in PowerShell:")
    print('$env:DISCORD_TOKEN="your_token"')
    print('$env:ITAD_KEY="your_key"')
    print("="*60 + "\n")
    raise ValueError("Missing DISCORD_TOKEN or ITAD_KEY!")

# -----------------------------
# 🔔 DISCORD IDS
# -----------------------------
FORUM_CHANNEL_ID = 1335236748220829756  # Forum channel with game threads
NOTIFICATION_CHANNEL_ID = 1442585334180348058  # Channel to post deal notifications

# Role to ping for notifications
NOTIFICATION_ROLE_ID = 1442593737741172910  # Promotion Alert role

# Subscription emoji - users react with this to subscribe to game alerts
SUBSCRIPTION_EMOJI = "🦉"

# -----------------------------
# 🏷️ TAG CONFIGURATION
# -----------------------------
TAG_IDS = {
    "Free": 1349393529595760740,
    "Under 5€": 1422266223550398464,
    "Under 10€": 1422266240625541300,
    "Under 15€": 1422268782222643271,
    "Under 20€": 1422268703487164517,
    "Under 25€": 1422266263001894984,
    "Under 30€": 1423377431569367221,
    "Under 35€": 1423377455783219241,
    "Under 40€": 1423377474628091955,
    "Under 45€": 1423377495599878317,
    "Under 50€": 1422266290281779200,
    "Under 55€": 1433925718756298862,
    "Under 60€": 1433925742936461463,
    "Under 65€": 1433925865418395658,
    "Under 70€": 1433925845206175784,
    "Under 80€": 1436714321274077314,
    "Promotion": 1335236825887014993,
    "Historical Low": 1425234555228655709,
    # Platform tags
    "Windows": 1470127638738767996,
    "Linux": 1470127619231055995,
}

# -----------------------------
# 🎯 NOTIFICATION CRITERIA
# -----------------------------
# Only notify for deals that meet these criteria

## General Notifications (to notification channel)
MIN_DISCOUNT_PERCENT = 50  # Minimum discount % to trigger notification
NOTIFY_ON_HISTORICAL_LOW = True  # Always notify if it's a historical low
NOTIFY_ON_FREE = True  # Always notify if game becomes free

## Subscription Notifications (DMs to users who reacted)
# Tiered system - notify if ANY of these conditions are met:

# Tier 1: Always notify (🔥 Amazing deals)
TIER1_MIN_DISCOUNT = 75  # 75%+ discount
TIER1_MAX_PRICE = 5.0    # OR final price under €5
TIER1_ALWAYS_HISTORICAL_LOW = True  # OR historical low (any price/discount)

# Tier 2: Good deals (⭐ Worth attention)
TIER2_MIN_DISCOUNT = 50   # 50%+ discount
TIER2_MAX_PRICE = 15.0    # AND final price under €15
TIER2_ALT_DISCOUNT = 60   # OR 60%+ discount
TIER2_ALT_MAX_PRICE = 25.0  # AND final price under €25

# Tier 3: Super cheap (💎 Impulse buy territory)
TIER3_MAX_PRICE = 3.0  # Final price under €3 (regardless of discount)
