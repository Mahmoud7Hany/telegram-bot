# Personal Telegram bot
- `worker/`: Cloudflare Worker (webhook, menu, reminders on D1, client section, owner lock). Secrets: BOT_TOKEN, WEBHOOK_SECRET, DL_SECRET. Webhook path: /tg
- `downloader/`: Docker service for Render free (yt-dlp + ffmpeg). Env: BOT_TOKEN, DL_SECRET, OWNER_ID.
No secrets in this repo.
