@echo off
echo.
echo ========================================
echo   Committing changes to GitHub
echo ========================================
echo.

git add .
git commit -m "Add fly.io deployment files and 24/7 bot support"
git push

echo.
echo ========================================
echo   ✅ Changes pushed to GitHub!
echo ========================================
echo.
echo Next steps:
echo 1. Install flyctl if you haven't: powershell -Command "iwr https://fly.io/install.ps1 -useb | iex"
echo 2. Run: fly launch --no-deploy
echo 3. Set secrets: fly secrets set DISCORD_TOKEN="your_token"
echo 4. Set secrets: fly secrets set ITAD_KEY="your_key"
echo 5. Deploy: fly deploy
echo.
pause
