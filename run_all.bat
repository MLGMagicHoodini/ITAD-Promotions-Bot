@echo off
echo ======================================== Running Full Update ========================================

REM Change to the project directory first!
cd /d "C:\Users\saped\Desktop\Projects\ITAD Bot"

echo.
echo [1/4] Syncing subscribers (reactions to followers)...
python sync_subscribers.py
echo.

echo [2/4] Updating forum thread tags...
python itad_discord.py
echo.

echo [3/4] Sending deal notifications...
python notifications.py
echo.

echo [4/4] Checking user subscriptions...
python subscriptions_manager.py
echo.

echo ======================================== All tasks completed! ========================================
pause