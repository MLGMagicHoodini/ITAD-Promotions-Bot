"""
legacy_tag.py - TEMPORARY helper: tags game posts that haven't been ported to the bot embed yet.

A post counts as "ported" when the bot has sent a game embed in the thread (starter message
or any later bot message). Anything else — your original text post, or a plain-text bot
message — gets LEGACY_TAG_ID so you can filter the forum by it.
The tag is removed automatically once a post is ported (e.g. after /gamemigrate).

────────────────────────────────────────────────────────────────────────────
HOW TO REMOVE THIS FEATURE once every post is ported:
  1. Delete this file (legacy_tag.py)
  2. main.py   → delete the two lines marked  "LEGACY-TAG"
  3. config.py → delete the block marked      "LEGACY-TAG"
  4. (optional) delete data/legacy_scan.json on the Fly volume
  Nothing else depends on it.
────────────────────────────────────────────────────────────────────────────

Cost: ported threads are remembered in data/legacy_scan.json and never scanned again,
so only still-unported threads cost a Discord call or two per run.
"""

import asyncio
import json
from pathlib import Path

import discord
from discord.ext import tasks

from config import FORUM_CHANNEL_ID, LEGACY_TAG_ID, LEGACY_SCAN_INTERVAL_HOURS
from logger import setup_logger
from post_audit import is_game_embed

log = setup_logger("legacy_tag")

DATA_DIR   = Path("data")
STATE_FILE = DATA_DIR / "legacy_scan.json"
MAX_FORUM_TAGS = 5


def _load_ported() -> set[int]:
    try:
        return set(json.loads(STATE_FILE.read_text(encoding="utf-8")).get("ported", []))
    except Exception:
        return set()


def _save_ported(ported: set[int]) -> None:
    try:
        DATA_DIR.mkdir(exist_ok=True)
        STATE_FILE.write_text(json.dumps({"ported": sorted(ported)}), encoding="utf-8")
    except Exception as e:
        log.warning(f"Couldn't save legacy scan state: {e}")


def _is_bot_game_embed(msg: discord.Message, bot_id: int) -> bool:
    return msg.author.id == bot_id and any(is_game_embed(e) for e in msg.embeds)


async def _is_ported(thread: discord.Thread, bot_id: int) -> bool:
    """True if the bot has posted a game embed anywhere near the top of the thread."""
    try:
        if _is_bot_game_embed(await thread.fetch_message(thread.id), bot_id):
            return True
    except discord.NotFound:
        pass
    async for msg in thread.history(limit=50, oldest_first=True):
        if _is_bot_game_embed(msg, bot_id):
            return True
    return False


async def scan_legacy_posts(client: discord.Client) -> None:
    forum = await client.fetch_channel(FORUM_CHANNEL_ID)
    tag   = forum.get_tag(LEGACY_TAG_ID)
    if tag is None:
        log.warning(f"Legacy tag {LEGACY_TAG_ID} not found on forum '{forum.name}' — skipping scan")
        return

    threads = list(forum.threads)
    try:
        async for t in forum.archived_threads(limit=None):
            threads.append(t)
    except Exception as e:
        log.warning(f"Error fetching archived threads: {e}")

    ported = _load_ported()
    bot_id = client.user.id
    added = removed = skipped = errors = 0
    log.info(f"🔎 Legacy scan: {len(threads)} thread(s), {len(ported)} already known as ported")

    for thread in threads:
        try:
            has_tag = any(t.id == tag.id for t in (thread.applied_tags or []))

            if thread.id in ported and not has_tag:
                skipped += 1
                continue

            is_ported = thread.id in ported or await _is_ported(thread, bot_id)
            if is_ported:
                ported.add(thread.id)

            current  = list(thread.applied_tags or [])
            new_tags = None
            if not is_ported and not has_tag:
                if len(current) >= MAX_FORUM_TAGS:
                    log.warning(f"'{thread.name}' already has {MAX_FORUM_TAGS} tags — can't add legacy tag")
                else:
                    new_tags = current + [tag]
            elif is_ported and has_tag:
                new_tags = [t for t in current if t.id != tag.id]

            if new_tags is not None:
                was_archived = thread.archived
                if was_archived:
                    await thread.edit(archived=False)
                    await asyncio.sleep(0.5)
                try:
                    await thread.edit(applied_tags=new_tags)
                finally:
                    if was_archived:
                        await thread.edit(archived=True)
                if is_ported:
                    removed += 1
                    log.info(f"✅ '{thread.name}' is ported — legacy tag removed")
                else:
                    added += 1
                    log.info(f"📄 '{thread.name}' still uses the old text post — legacy tag added")
            else:
                skipped += 1
        except discord.Forbidden:
            log.warning(f"⚠️ No permission to edit {thread.name}")
            errors += 1
        except Exception as e:
            log.error(f"❌ Legacy scan failed for {thread.name}: {e}", exc_info=True)
            errors += 1
        await asyncio.sleep(0.5)

    _save_ported(ported)
    still_legacy = len(threads) - len(ported & {t.id for t in threads})
    log.info(f"📊 Legacy scan done — tagged {added}, untagged {removed}, unchanged {skipped}, "
             f"errors {errors}. Posts still on the old format: {still_legacy}")


def start_legacy_tag_scanner(client: discord.Client, lock: asyncio.Lock) -> None:
    """Create and start the scheduled scan. Called once from main.py's setup_hook."""

    @tasks.loop(hours=LEGACY_SCAN_INTERVAL_HOURS)
    async def legacy_scan_task():
        try:
            async with lock:
                await scan_legacy_posts(client)
        except Exception as e:
            log.error(f"❌ Error in legacy scan: {e}", exc_info=True)

    @legacy_scan_task.before_loop
    async def _before():
        await client.wait_until_ready()
        log.info("⏰ Legacy-tag scan ready — first run in 45 minutes")
        await asyncio.sleep(45 * 60)

    client._legacy_scan_task = legacy_scan_task   # keep a reference
    legacy_scan_task.start()
