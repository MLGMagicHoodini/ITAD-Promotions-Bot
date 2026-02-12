import discord
import asyncio
from config import DISCORD_TOKEN, FORUM_CHANNEL_ID, SUBSCRIPTION_EMOJI
from logger import setup_logger

log = setup_logger("sync_subscribers")

IGNORED_THREAD_IDS = [1455562757557457100]

async def sync_all_subscribers(client):
    """
    Sync 🦉 reactions to thread followers.
    This function can be called from main.py or run standalone.
    """
    try:
        forum = await client.fetch_channel(FORUM_CHANNEL_ID)
        log.info(f"Found forum: {forum.name}")
    except Exception as e:
        log.error(f"Failed to fetch forum: {e}")
        return
    
    # GET ALL THREADS (active + archived)
    threads = list(forum.threads)
    
    log.info("Fetching archived threads...")
    try:
        async for archived_thread in forum.archived_threads(limit=None):
            threads.append(archived_thread)
    except Exception as e:
        log.warning(f"Error fetching archived threads: {e}")
    
    log.info(f"Syncing {len(threads)} total threads (active + archived)\n")
    
    total_added = 0
    threads_synced = 0
    total_already_following = 0
    
    for i, thread in enumerate(threads, 1):
        # Skip ignored threads
        if thread.id in IGNORED_THREAD_IDS:
            log.info(f"[{i}/{len(threads)}] ⭐️ Skipping: {thread.name} (ignored)")
            continue
        
        log.info(f"[{i}/{len(threads)}] Syncing: {thread.name}")
        
        try:
            # Get starter message
            starter_msg = await thread.fetch_message(thread.id)
            
            # Get users who reacted with 🦉
            reactors = set()
            for reaction in starter_msg.reactions:
                if str(reaction.emoji) == SUBSCRIPTION_EMOJI:
                    async for user in reaction.users():
                        if not user.bot:
                            reactors.add(user.id)
                    break
            
            if not reactors:
                log.info(f"  ✓ No reactors")
                continue
            
            log.info(f"  👥 Found {len(reactors)} reactor(s)")
            
            added = 0
            already_following = 0
            errors = 0
            
            # Try to add each reactor
            for user_id in reactors:
                try:
                    user = await client.fetch_user(user_id)
                    await thread.add_user(user)
                    # If we reach here without exception, user was added
                    log.info(f"    ➕ Added {user.name}")
                    added += 1
                    total_added += 1
                    await asyncio.sleep(0.3)
                except discord.HTTPException as e:
                    # Catch ALL HTTP errors that indicate already following
                    if e.code in [40060, 50001, 50013]:  # Multiple possible codes
                        already_following += 1
                        log.debug(f"    ✓ User {user_id} already following (code: {e.code})")
                    else:
                        log.warning(f"    ⚠️ HTTP error for user {user_id}: {e.code} - {e.text}")
                        errors += 1
                except discord.Forbidden as e:
                    log.warning(f"    ⚠️ Forbidden: Cannot add user {user_id}")
                    already_following += 1  # Likely already following or permissions issue
                except Exception as e:
                    log.warning(f"    ⚠️ Unexpected error for user {user_id}: {type(e).__name__} - {e}")
                    errors += 1
            
            total_already_following += already_following
            
            if added > 0:
                threads_synced += 1
                log.info(f"  📊 Added: {added} | Already: {already_following} | Errors: {errors}")
            elif already_following > 0:
                log.info(f"  ✓ All {already_following} user(s) already following")
            else:
                log.info(f"  ✓ No changes needed")
            
            await asyncio.sleep(0.5)
            
        except discord.NotFound:
            log.warning(f"  ⚠️ Starter message not found")
        except Exception as e:
            log.error(f"  ❌ Error syncing thread: {e}")
    
    # Summary
    log.info(f"\n{'='*60}")
    log.info("📊 SYNC SUMMARY")
    log.info(f"{'='*60}")
    log.info(f"📂 Total threads checked: {len(threads)}")
    log.info(f"🎮 Threads with changes: {threads_synced}")
    log.info(f"➕ Users added: {total_added}")
    log.info(f"✅ Already following: {total_already_following}")
    log.info(f"{'='*60}")

# Standalone mode for manual runs
if __name__ == "__main__":
    intents = discord.Intents.default()
    intents.message_content = True
    intents.reactions = True
    intents.members = True
    client = discord.Client(intents=intents)
    
    @client.event
    async def on_ready():
        log.info(f"Logged in as {client.user}")
        log.info("Syncing reactions to thread followers...")
        await sync_all_subscribers(client)
        log.info("Sync complete!")
        await client.close()
    
    try:
        client.run(DISCORD_TOKEN)
    except Exception as e:
        log.critical(f"Failed to run sync: {e}", exc_info=True)
