"""
subscription_manager.py - Manages user subscriptions to game threads via reactions.

How it works:
  - Users react with SUBSCRIPTION_EMOJI (🦉) on a thread's starter message to subscribe
  - On reaction add  → add user as thread member + record in subscriptions.json
  - On reaction remove → remove user from thread + clean from subscriptions.json
  - On bot startup → full sync pass to catch any changes missed while bot was offline

Storage (data/subscriptions.json):
  {
    "<thread_id>": [user_id, user_id, ...]
  }

This file exposes:
  - on_reaction_add(reaction, user)    → call from main.py's on_raw_reaction_add
  - on_reaction_remove(reaction, user) → call from main.py's on_raw_reaction_remove
  - sync_on_startup(client)            → call once from main.py's on_ready
"""

import asyncio
import json
import discord
from pathlib import Path
from config import FORUM_CHANNEL_ID, SUBSCRIPTION_EMOJI
from logger import setup_logger

log = setup_logger("subscription_manager")

DATA_DIR           = Path("data")
DATA_DIR.mkdir(exist_ok=True)
SUBSCRIPTIONS_FILE = DATA_DIR / "subscriptions.json"


async def _get_thread_from_payload(payload: discord.RawReactionActionEvent,
                                   client: discord.Client) -> discord.Thread | None:
    channel = client.get_channel(payload.channel_id)
    if channel is None:
        try:
            channel = await client.fetch_channel(payload.channel_id)
        except Exception as e:
            log.warning(f"Could not fetch reaction channel {payload.channel_id}: {e}")
            return None
    return channel if isinstance(channel, discord.Thread) else None


# ---------------------------------------------------------------------------
# Storage helpers
# ---------------------------------------------------------------------------

def load_subscriptions() -> dict:
    if SUBSCRIPTIONS_FILE.exists():
        try:
            with open(SUBSCRIPTIONS_FILE, "r") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_subscriptions(data: dict):
    try:
        with open(SUBSCRIPTIONS_FILE, "w") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        log.error(f"Error saving subscriptions: {e}")


def add_subscriber(thread_id: int, user_id: int):
    """Add a user to the local subscriptions record for a thread."""
    subs      = load_subscriptions()
    key       = str(thread_id)
    if key not in subs:
        subs[key] = []
    if user_id not in subs[key]:
        subs[key].append(user_id)
        save_subscriptions(subs)


def remove_subscriber(thread_id: int, user_id: int):
    """Remove a user from the local subscriptions record for a thread."""
    subs = load_subscriptions()
    key  = str(thread_id)
    if key in subs and user_id in subs[key]:
        subs[key].remove(user_id)
        if not subs[key]:
            del subs[key]
        save_subscriptions(subs)


def get_subscribers(thread_id: int) -> list[int]:
    """Return list of subscribed user IDs for a thread."""
    subs = load_subscriptions()
    return subs.get(str(thread_id), [])


# ---------------------------------------------------------------------------
# Thread membership helpers
# ---------------------------------------------------------------------------

async def _add_to_thread(thread: discord.Thread, user: discord.User | discord.Member):
    """Add a user as a thread member. Logs outcome."""
    try:
        await thread.add_user(user)
        log.info(f"  ➕ Added {user.name} to {thread.name}")
    except discord.HTTPException as e:
        if e.code in [40060, 50001, 50013]:
            log.debug(f"  ✓ {user.name} already a member of {thread.name}")
        else:
            log.warning(f"  ⚠️ Could not add {user.name} to {thread.name}: {e.code} - {e.text}")
    except Exception as e:
        log.warning(f"  ⚠️ Unexpected error adding {user.name} to {thread.name}: {e}")


async def _remove_from_thread(thread: discord.Thread, user: discord.User | discord.Member):
    """Remove a user from a thread. Logs outcome."""
    try:
        await thread.remove_user(user)
        log.info(f"  ➖ Removed {user.name} from {thread.name}")
    except discord.HTTPException as e:
        if e.code in [50001, 50013]:
            log.debug(f"  ✓ {user.name} was not a member of {thread.name}")
        else:
            log.warning(f"  ⚠️ Could not remove {user.name} from {thread.name}: {e.code} - {e.text}")
    except Exception as e:
        log.warning(f"  ⚠️ Unexpected error removing {user.name} from {thread.name}: {e}")


# ---------------------------------------------------------------------------
# Real-time event handlers
# ---------------------------------------------------------------------------

async def on_reaction_add(payload: discord.RawReactionActionEvent, client: discord.Client):
    """
    Handle a reaction being added to a message.
    Only acts on SUBSCRIPTION_EMOJI reactions on starter messages inside the forum.
    """
    if str(payload.emoji) != SUBSCRIPTION_EMOJI:
        return

    channel = await _get_thread_from_payload(payload, client)
    if not channel:
        return

    # Only care about reactions on the starter message (thread_id == message_id for starters)
    if payload.message_id != payload.channel_id:
        return

    # Use parent_id (always available) instead of channel.parent (may not be cached after restart)
    if channel.parent_id != FORUM_CHANNEL_ID:
        return

    user = client.get_user(payload.user_id) or await client.fetch_user(payload.user_id)
    if user.bot:
        return

    log.info(f"🦉 {user.name} subscribed to: {channel.name}")
    await _add_to_thread(channel, user)
    add_subscriber(channel.id, user.id)


async def on_reaction_remove(payload: discord.RawReactionActionEvent, client: discord.Client):
    """
    Handle a reaction being removed from a message.
    Only acts on SUBSCRIPTION_EMOJI reactions on starter messages inside the forum.
    """
    if str(payload.emoji) != SUBSCRIPTION_EMOJI:
        return

    channel = await _get_thread_from_payload(payload, client)
    if not channel:
        return

    if payload.message_id != payload.channel_id:
        return

    # Use parent_id (always available) instead of channel.parent (may not be cached after restart)
    if channel.parent_id != FORUM_CHANNEL_ID:
        return

    user = client.get_user(payload.user_id) or await client.fetch_user(payload.user_id)
    if user.bot:
        return

    log.info(f"🦉 {user.name} unsubscribed from: {channel.name}")
    await _remove_from_thread(channel, user)
    remove_subscriber(channel.id, user.id)


# ---------------------------------------------------------------------------
# Startup sync
# ---------------------------------------------------------------------------

async def sync_on_startup(client: discord.Client):
    """
    Full sync pass run once on bot startup.

    Catches any reactions added or removed while the bot was offline by
    comparing current Discord reactions against local subscriptions.json
    and reconciling any differences.
    """
    try:
        forum = await client.fetch_channel(FORUM_CHANNEL_ID)
    except Exception as e:
        log.error(f"Failed to fetch forum channel: {e}")
        return

    threads = list(forum.threads)
    log.info("Fetching archived threads for startup sync...")
    try:
        async for archived_thread in forum.archived_threads(limit=None):
            threads.append(archived_thread)
    except Exception as e:
        log.warning(f"Error fetching archived threads: {e}")

    log.info(f"Syncing subscriptions for {len(threads)} thread(s)...\n")

    subs          = load_subscriptions()
    total_added   = 0
    total_removed = 0

    for i, thread in enumerate(threads, 1):
        log.info(f"[{i}/{len(threads)}] Syncing: {thread.name}")

        try:
            starter_msg = await thread.fetch_message(thread.id)

            # Collect current reactors from Discord
            discord_reactors = set()
            for reaction in starter_msg.reactions:
                if str(reaction.emoji) == SUBSCRIPTION_EMOJI:
                    async for user in reaction.users():
                        if not user.bot:
                            discord_reactors.add(user.id)
                    break

            # Collect locally tracked subscribers
            thread_key        = str(thread.id)
            local_subscribers = set(subs.get(thread_key, []))

            # Users who reacted but aren't tracked locally → add
            to_add = discord_reactors - local_subscribers
            # Users tracked locally but no longer reacted → remove
            to_remove = local_subscribers - discord_reactors

            for user_id in to_add:
                try:
                    user = client.get_user(user_id) or await client.fetch_user(user_id)
                    await _add_to_thread(thread, user)
                    add_subscriber(thread.id, user_id)
                    total_added += 1
                    await asyncio.sleep(0.3)
                except Exception as e:
                    log.warning(f"  ⚠️ Could not add user {user_id}: {e}")

            for user_id in to_remove:
                try:
                    user = client.get_user(user_id) or await client.fetch_user(user_id)
                    await _remove_from_thread(thread, user)
                    remove_subscriber(thread.id, user_id)
                    total_removed += 1
                    await asyncio.sleep(0.3)
                except Exception as e:
                    log.warning(f"  ⚠️ Could not remove user {user_id}: {e}")

            if not to_add and not to_remove:
                log.info(f"  ✓ Already in sync ({len(discord_reactors)} subscriber(s))")

        except discord.NotFound:
            log.warning(f"  ⚠️ Starter message not found for {thread.name}")
        except Exception as e:
            log.error(f"  ❌ Error syncing {thread.name}: {e}", exc_info=True)

        await asyncio.sleep(0.5)

    log.info(f"\n{'='*50}")
    log.info(f"📊 STARTUP SYNC SUMMARY")
    log.info(f"{'='*50}")
    log.info(f"🔍 Threads checked: {len(threads)}")
    log.info(f"➕ Users added:     {total_added}")
    log.info(f"➖ Users removed:   {total_removed}")
    log.info(f"{'='*50}\n")
