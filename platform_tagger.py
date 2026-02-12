"""
Platform Tagger - Automatically tags threads with Windows/Linux based on starter message
Reads the starter message for:
  • Windows: ✔️ / ⚠️ / ❌
  • Linux: ✔️ / ⚠️ / ❌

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

# Platform tag IDs from config
WINDOWS_TAG_ID = 1470127638738767996
LINUX_TAG_ID = 1470127619231055995

IGNORED_THREAD_IDS = [1455562757557457100]

def parse_platform_support(content: str) -> dict:
    """
    Parse starter message for platform support indicators
    
    Returns:
        dict: {"windows": bool, "linux": bool}
    """
    result = {"windows": False, "linux": False}
    
    if not content:
        return result
    
    # Look for platform markers (case insensitive, flexible spacing)
    # Matches: "Windows: ✔️", "• Windows: ✔️", "Windows:✔️", etc.
    windows_pattern = r'[•\-\*]?\s*windows\s*:\s*([✔️⚠️❌])'
    linux_pattern = r'[•\-\*]?\s*linux\s*:\s*([✔️⚠️❌])'
    
    windows_match = re.search(windows_pattern, content, re.IGNORECASE)
    linux_match = re.search(linux_pattern, content, re.IGNORECASE)
    
    # ✔️ or ⚠️ = supported (add tag)
    # ❌ = not supported (no tag)
    if windows_match:
        status = windows_match.group(1)
        result["windows"] = status in ['✔️', '⚠️']
        log.debug(f"    Windows: {status} → {'Tag' if result['windows'] else 'No tag'}")
    
    if linux_match:
        status = linux_match.group(1)
        result["linux"] = status in ['✔️', '⚠️']
        log.debug(f"    Linux: {status} → {'Tag' if result['linux'] else 'No tag'}")
    
    return result

async def update_platform_tags(client, channel):
    """Update platform tags for all threads based on starter messages"""
    # Get all threads (active + archived)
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
    errors = 0
    
    for i, thread in enumerate(threads, 1):
        # Skip ignored threads
        if thread.id in IGNORED_THREAD_IDS:
            log.info(f"[{i}/{len(threads)}] ⏭️ Skipping: {thread.name} (ignored)")
            continue
        
        log.info(f"[{i}/{len(threads)}] Checking: {thread.name}")
        
        try:
            # Get starter message
            starter_msg = await thread.fetch_message(thread.id)
            
            # Parse platform support from content
            support = parse_platform_support(starter_msg.content)
            
            # Determine which platform tags should be applied
            new_tag_ids = set()
            
            if support["windows"]:
                new_tag_ids.add(WINDOWS_TAG_ID)
            if support["linux"]:
                new_tag_ids.add(LINUX_TAG_ID)
            
            # Get current platform tags (Windows/Linux only)
            current_platform_tags = {t.id for t in thread.applied_tags if t.id in [WINDOWS_TAG_ID, LINUX_TAG_ID]} if thread.applied_tags else set()
            
            # Check if tags need updating
            if current_platform_tags == new_tag_ids:
                skipped += 1
                platform_str = ", ".join([
                    "Windows" if WINDOWS_TAG_ID in new_tag_ids else "",
                    "Linux" if LINUX_TAG_ID in new_tag_ids else ""
                ]).strip(", ") or "None"
                log.info(f"  ✓ Already correct: {platform_str}")
                continue
            
            # Build new tag list (keep all non-platform tags + new platform tags)
            other_tags = [t for t in (thread.applied_tags or []) if t.id not in [WINDOWS_TAG_ID, LINUX_TAG_ID]]
            platform_tags = [t for t in channel.available_tags if t.id in new_tag_ids]
            new_tags = other_tags + platform_tags
            
            # Unarchive if needed
            if thread.archived:
                log.info(f"  📂 Unarchiving thread...")
                await thread.edit(archived=False)
                await asyncio.sleep(0.5)
            
            # Update tags
            await thread.edit(applied_tags=new_tags)
            updated += 1
            
            platform_str = ", ".join([
                "Windows" if WINDOWS_TAG_ID in new_tag_ids else "",
                "Linux" if LINUX_TAG_ID in new_tag_ids else ""
            ]).strip(", ") or "None"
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
    log.info(f"✅ Updated: {updated}")
    log.info(f"⭐ Already correct: {skipped}")
    log.info(f"❌ Errors: {errors}")
    log.info(f"🔍 Total: {len(threads)}")
    log.info(f"{'='*50}")

# Standalone mode for manual runs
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
