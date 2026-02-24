"""
Deal Tracker - Shared deduplication logic for notifications and subscriptions.

A "deal ID" is a stable fingerprint for a specific deal:
    {game_id}:{shop_id}:{price_bucket}:{discount_bucket}

• price_bucket  → rounds price to nearest €0.50 so €8.98/€8.99/€9.00 all match
• discount_bucket → rounds discount to nearest 5% so 49%/50%/51% don't all fire

A deal is considered "new" only when its deal ID changes OR the previous deal
has fully expired. Cooldown is still applied on top as a safety net.
"""

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from logger import setup_logger

log = setup_logger("deal_tracker")

DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)

NOTIF_HISTORY_FILE  = DATA_DIR / "notification_history.json"
SUB_HISTORY_FILE    = DATA_DIR / "subscription_notifications.json"
MESSAGES_FILE       = DATA_DIR / "deal_messages.json"

# How many hours must pass before the same deal ID can fire again (safety net)
COOLDOWN_HOURS = 12


# ---------------------------------------------------------------------------
# Deal ID helpers
# ---------------------------------------------------------------------------

def price_bucket(price: float) -> str:
    """Round price to nearest €0.50 bucket → '8.50', '9.00', etc."""
    if price == 0:
        return "0.00"
    bucketed = math.floor(price / 0.50) * 0.50
    return f"{bucketed:.2f}"


def discount_bucket(discount: int) -> str:
    """Round discount to nearest 5% bucket → '50', '75', etc."""
    bucketed = round(discount / 5) * 5
    return str(bucketed)


def make_deal_id(game_id: str, shop: str, price: float, discount: int) -> str:
    """
    Create a stable deal fingerprint.

    Examples that produce the SAME id:
        game123 | Steam | €8.98 | 49%
        game123 | Steam | €8.99 | 50%
        game123 | Steam | €9.00 | 51%
    → "game123:steam:9.00:50"
    """
    shop_key = shop.lower().replace(" ", "").replace(".", "")
    return f"{game_id}:{shop_key}:{price_bucket(price)}:{discount_bucket(discount)}"


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------

def load_json(filepath: Path) -> dict:
    if filepath.exists():
        try:
            with open(filepath, "r") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_json(filepath: Path, data: dict):
    try:
        with open(filepath, "w") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        log.error(f"Error saving {filepath}: {e}")


# ---------------------------------------------------------------------------
# Expiry helpers
# ---------------------------------------------------------------------------

def is_expired(expiry_str: str) -> bool:
    """Return True if expiry_str is in the past (or unparseable)."""
    if not expiry_str:
        return False
    try:
        dt = datetime.fromisoformat(expiry_str.replace("Z", "+00:00"))
        return datetime.now(timezone.utc) > dt
    except Exception:
        return False


def cooldown_active(last_iso: str, hours: float = COOLDOWN_HOURS) -> bool:
    """Return True if last_iso is within the cooldown window."""
    if not last_iso:
        return False
    try:
        last_dt = datetime.fromisoformat(last_iso).replace(tzinfo=None)
        elapsed = (datetime.now() - last_dt).total_seconds() / 3600
        return elapsed < hours
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Core "should we fire?" logic  (used by both notifications + subscriptions)
# ---------------------------------------------------------------------------

def should_fire(thread_id: int, game_id: str, shop: str,
                price: float, discount: int, expiry: str,
                history: dict, label: str = "") -> tuple[bool, str]:
    """
    Decide whether to post a new deal notification.

    A notification fires only when:
      - It's the first time we've seen this thread, OR
      - The deal ID (game+shop+price_bucket+discount_bucket) has changed AND
        the previous deal is confirmed expired, OR
      - The deal ID has changed AND the cooldown window has passed

    Expiry timestamp changes alone do NOT trigger a re-fire — only the
    price/discount changing (new deal ID) or the deal actually ending matters.

    Returns (fire: bool, reason: str)
    """
    key = str(thread_id)
    deal_id = make_deal_id(game_id, shop, price, discount)

    if key not in history:
        return True, f"first-ever deal  [{deal_id}]"

    prev = history[key]
    prev_deal_id  = prev.get("deal_id", "")
    prev_expiry   = prev.get("expiry", "")
    prev_notified = prev.get("notified") or prev.get("updated", "")

    # 1. Same deal ID (same price+discount+shop) → never re-fire regardless of
    #    expiry timestamp changes. Only re-fire if the deal actually expired.
    if prev_deal_id == deal_id:
        if prev_expiry and is_expired(prev_expiry):
            # The deal we recorded has expired → this is a re-run of the same
            # deal after a gap, treat as fresh
            return True, f"same deal re-opened after expiry  [{deal_id}]"
        # Deal is still active (or has no expiry) → do not re-fire
        return False, f"same deal ID, still active (no change)  [{deal_id}]"

    # 2. Different deal ID → price or discount changed, this is a genuinely new deal.
    #    Only hold back if the previous deal is still live AND we're in the cooldown
    #    window (prevents a burst of notifications if ITAD data fluctuates briefly).
    if prev_expiry and not is_expired(prev_expiry) and cooldown_active(prev_notified):
        return False, f"new deal ID but previous still active + cooldown  [{deal_id}]"

    return True, f"new deal ID  [{deal_id}]  (was {prev_deal_id})"


def record_fired(thread_id: int, game_id: str, shop: str,
                 price: float, discount: int, expiry: str,
                 history: dict) -> dict:
    """
    Update history dict in-place and return it.
    Call this immediately after successfully posting a notification.
    """
    key = str(thread_id)
    deal_id = make_deal_id(game_id, shop, price, discount)
    history[key] = {
        "deal_id":  deal_id,
        "game_id":  game_id,
        "price":    price,
        "discount": discount,
        "expiry":   expiry,
        "notified": datetime.now().isoformat(),
        # legacy key kept for backward compat
        "updated":  datetime.now().isoformat(),
    }
    return history