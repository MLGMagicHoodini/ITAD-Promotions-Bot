@echo off
echo.
echo ========================================
echo   Updating GitHub and Deploying
echo ========================================
echo.

echo [1/4] Adding files to git...
git add .

echo [2/4] Committing changes...
git commit -m "Make bot more proactive - check every 15 minutes"

echo [3/4] Pushing to GitHub...
git push

echo [4/4] Deploying to fly.io...
fly deploy

echo.
echo ========================================
echo   ✅ Done! Bot updated and deployed!
echo ========================================
echo.
echo Check logs with: fly logs
echo.
pause
