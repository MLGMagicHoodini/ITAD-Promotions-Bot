"""
Platform Tagger - Automatically tags threads with Windows/Linux based on starter message.

Reads the starter message for lines like:
  ## - Windows: ✔️ / ⚠️ / ❌
  ## - Linux: ✔️ / ⚠️ / ❌

✔️ = Fully supported (add tag)
⚠️ = Supported with issues (add tag)
❌ = Not supported (no tag)
"""
import discord
import asyncio
import re
from config import DISCORD_TOKEN, FORUM_CHANNEL_ID
from logger import setup_logger

log = setup_logger("platform_tagger")

WINDOWS_TAG_ID = 1470127638738767996
LINUX_TAG_ID   = 1470127619231055995

IGNORED_THREAD_IDS = [1455562757557457100]

# Matches any of: ✔️  ✅  ⚠️  ❌
# after "Windows:" or "Linux:" with any prefix (##, -, •, spaces, etc.)
_SUPPORTED     = re.compile(r'[\u2714\u2705\u26a0]')  # ✔ ✅ ⚠
_NOT_SUPPORTED = re.compile(r'[\u274c]')               # ❌

def _find_platform_status(content: str, platform: str) -> str | None:
    """
    Find the first emoji status character after a platform label.
    Returns 'supported', 'unsupported', or None if not found.
    """
    # Match the platform label anywhere on a line, with any prefix
    # e.g. "## - Windows: ✔️", "- Linux: ❌", "• Windows: ⚠️"
    pattern = re.compile(
        r'[-#•*\s]*' + re.escape(platform) + r'\s*:\s*(.{1,10})',
        re.IGNORECASE
    )
    match = pattern.search(content)
    if not match:
        return None

    snippet = match.group(1)

    if _SUPPORTED.search(snippet):
        return 'supported'
    if _NOT_SUPPORTED.search(snippet):
        return 'unsupported'
    return None


def parse_platform_support(content: str) -> dict:
    """
    Parse starter message for platform support indicators.

    Returns:
        dict: {"windows": bool, "linux": bool}
    """
    result = {"windows": False, "linux": False}

    if not content:
        return result

    windows_status = _find_platform_status(content, "Windows")
    linux_status   = _find_platform_status(content, "Linux")

    if windows_status:
        result["windows"] = (windows_status == 'supported')
        log.debug(f"    Windows: {windows_status} → {'Tag' if result['windows'] else 'No tag'}")

    if linux_status:
        result["linux"] = (linux_status == 'supported')
        log.debug(f"    Linux: {linux_status} → {'Tag' if result['linux'] else 'No tag'}")

    return result


async def update_platform_tags(client, channel):
    """Update platform tags for all threads based on starter messages."""
    threads = list(channel.threads)

    log.info("Fetching archived threads...")
    try:
        async for archived_thread in channel.archived_threads(limit=None):
            threads.append(archived_thread)
    except Exception as e:
        log.warning(f"Error fetching archived threads: {e}")

    log.info(f"Checking platform tags for {len(threads)} threads\n")

    updated = 0
    skipped = 0
    errors  = 0

    for i, thread in enumerate(threads, 1):
        if thread.id in IGNORED_THREAD_IDS:
            log.info(f"[{i}/{len(threads)}] ⏭️ Skipping: {thread.name} (ignored)")
            continue

        log.info(f"[{i}/{len(threads)}] Checking: {thread.name}")

        try:
            starter_msg = await thread.fetch_message(thread.id)
            support     = parse_platform_support(starter_msg.content)

            new_tag_ids = set()
            if support["windows"]:
                new_tag_ids.add(WINDOWS_TAG_ID)
            if support["linux"]:
                new_tag_ids.add(LINUX_TAG_ID)

            current_platform_tags = {
                t.id for t in (thread.applied_tags or [])
                if t.id in [WINDOWS_TAG_ID, LINUX_TAG_ID]
            }

            if current_platform_tags == new_tag_ids:
                skipped += 1
                platform_str = ", ".join(filter(None, [
                    "Windows" if WINDOWS_TAG_ID in new_tag_ids else "",
                    "Linux"   if LINUX_TAG_ID   in new_tag_ids else "",
                ])) or "None"
                log.info(f"  ✓ Already correct: {platform_str}")
                continue

            other_tags    = [t for t in (thread.applied_tags or []) if t.id not in [WINDOWS_TAG_ID, LINUX_TAG_ID]]
            platform_tags = [t for t in channel.available_tags if t.id in new_tag_ids]
            new_tags      = other_tags + platform_tags

            if thread.archived:
                log.info(f"  📂 Unarchiving thread...")
                await thread.edit(archived=False)
                await asyncio.sleep(0.5)

            await thread.edit(applied_tags=new_tags)
            updated += 1

            platform_str = ", ".join(filter(None, [
                "Windows" if WINDOWS_TAG_ID in new_tag_ids else "",
                "Linux"   if LINUX_TAG_ID   in new_tag_ids else "",
            ])) or "None"
            log.info(f"  ✅ Updated tags: {platform_str}")

            await asyncio.sleep(0.3)

        except discord.NotFound:
            log.warning(f"  ⚠️ Starter message not found")
            errors += 1
        except Exception as e:
            log.error(f"  ❌ Error: {e}")
            errors += 1

    log.info(f"\n{'='*50}")
    log.info(f"📊 PLATFORM TAG SUMMARY")
    log.info(f"{'='*50}")
    log.info(f"✅ Updated:         {updated}")
    log.info(f"⭐ Already correct: {skipped}")
    log.info(f"❌ Errors:          {errors}")
    log.info(f"🔍 Total:           {len(threads)}")
    log.info(f"{'='*50}")


# Standalone mode
if __name__ == "__main__":
    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)

    @client.event
    async def on_ready():
        log.info(f"Logged in as {client.user}")
        try:
            channel = await client.fetch_channel(FORUM_CHANNEL_ID)
            await update_platform_tags(client, channel)
        except Exception as e:
            log.error(f"Failed to update platform tags: {e}")
        finally:
            await client.close()

    client.run(DISCORD_TOKEN)