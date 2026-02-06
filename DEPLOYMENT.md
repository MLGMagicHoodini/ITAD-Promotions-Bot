# ITAD Discord Bot - Deployment Guide

## 🚀 Deploy to fly.io

### 1. Prerequisites
- Install flyctl: `powershell -Command "iwr https://fly.io/install.ps1 -useb | iex"`
- Sign up/login: `fly auth signup` or `fly auth login`

### 2. Launch the app
From the bot directory:
```bash
fly launch --no-deploy
```
- When prompted, choose **Madrid (mad)** region (closest to Portugal)
- Say **yes** to copy configuration
- Say **no** to deploying now (we need to set secrets first)

### 3. Set your secrets
```bash
fly secrets set DISCORD_TOKEN="your_discord_token_here"
fly secrets set ITAD_KEY="your_itad_key_here"
```

### 4. Deploy
```bash
fly deploy
```

### 5. Check status
```bash
fly status
fly logs
```

## 📊 Monitoring

View logs in real-time:
```bash
fly logs -a itad-discord-bot
```

Check if bot is running:
```bash
fly status
```

## 🔧 Updates

After making code changes:
1. Commit to GitHub
2. Run `fly deploy`

## 💰 Cost
- Free tier: 3 shared VMs with 256MB RAM each
- This bot uses ~50-150MB RAM
- Completely free!

## ⏰ Task Schedule
- 🏷️  Tag updates: Every 6 hours
- 👥 Subscription checks: Every 1 hour
- 📢 Notifications: Every 2 hours

## 🛠️ Local Testing

Run locally:
```bash
python main.py
```

## 📝 Notes
- The bot runs 24/7 without needing your PC on
- Data (JSON files) persists in the container
- Logs are available via `fly logs`
