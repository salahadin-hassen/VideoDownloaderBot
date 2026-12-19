# TG Video Downloader

Telegram bot: users send a TikTok, Instagram or X/Twitter link and get the media back without a watermark.

## What users get

- **TikTok:** videos and photo slideshows. Slideshows arrive as an album plus the music.
- **Instagram:** reels, posts and carousels with mixed photos and videos.
- **X/Twitter:** videos, GIFs, photos and multi-media tweets. fxtwitter/vxtwitter links work too.
- **🎵 Audio** button under every video, which sends the sound as an MP3.
- **🎞 GIF** button under videos up to 60 seconds (`GIF_MAX_SECONDS`). It sends a Telegram GIF: a silent MP4 that users can save to their GIF panel. H.264 videos are converted without re-encoding, so it's instant even on a tiny CPU. Telegram albums can't have buttons, so for posts with several videos the bot sends a message after the album with one GIF button per video.
- A link that was already downloaded is sent again instantly, from Telegram's own copy of the file.
- A queue with "N ahead" status, and lower quality when a video would go over the size limit.
- It works in groups and forum topics, and replies to each link in its thread.

## Making money (same model as Stickerify)

- **Premium with Telegram Stars:** `/premium` offers a monthly plan (100 ⭐ / 30 days) and a yearly plan (600 ⭐). Payments stack days, a refund removes exactly the days it bought, and on startup the bot replays its Star transaction history, so no payment is ever lost. Premium means unlimited downloads, no ads and no channels to join.
- **Free daily limit:** 10 downloads a day by default. When it runs out, the user gets the Premium offer.
- **Join-channels step:** free users must join your sponsor channels before downloading. A ✅ Check & Continue button then sends the video they were waiting for. The bot must be an admin of each channel.
- **Sponsored message:** text, an optional picture and a button, shown after each free download. It includes a 💎 Remove ads button that opens the Premium offer.
- **MGRAM ad network:** set `MGRAM_API_KEY` and MGRAM pays for every user who joins a sponsor channel and for each ad shown.
- **Required commands:** `/paysupport`, `/terms` and `/myid`. Telegram requires the first two for bots that take payments.

Everything above can be changed live from `/admin` → Settings or from the web dashboard, with no redeploy.

## What admins get (set `ADMIN_IDS`)

**In Telegram:** `/admin` opens a panel with buttons for Stats, Users, Premium, Sales, Failures, Settings and the web dashboard. Commands: `/user`, `/grant ID 30|lifetime`, `/revoke`, `/refund CHARGE_ID`, `/ban`, `/unban`, `/set NAME VALUE`, `/ad` (send a photo with the caption `/ad text` to set a picture ad), and `/broadcast` (reply to any message, then pick everyone, free or Premium).

**On the web:** `/dashboard` sends you a one-time sign-in link, valid for 10 minutes. The session lasts 7 days, and there's no password to leak. Pages:
- **Overview:** key numbers, 30-day charts of downloads vs failures, new users and Stars, platform mix, and failure reasons.
- **Users:** search, filters, a page per user with Premium/ban actions and direct messages, and CSV export.
- **Payments:** every Stars payment, one-click refunds, and CSV export.
- **Activity:** every request, with a failures-only view and an explanation of each failure reason.
- **Settings:** every setting above, as a form.
- **Broadcast:** HTML message, optional button, audience choice, a preview sent to you first, and live progress.
- **System:** webhook health, queue, versions, cookies, ffmpeg, disk, and clearing the cache.

The dashboard uses no JavaScript, and its security policy blocks scripts. Every form is protected against cross-site request forgery.

### Older admin command reference

| Command | What it does |
|---|---|
| `/stats` | Users (total, new, active), downloads, cache hits, failures, top platforms |
| `/broadcast` | Reply to any message with this. You get a confirmation, then it is copied to every user, staying under Telegram's flood limits |
| `/ban <id>` / `/unban <id>` | Banned users are silently ignored |

## Deploy free: Render + UptimeRobot

Render's free web service sleeps after 15 minutes without traffic and wipes its disk on every restart. The bot handles both:
- **Webhook mode:** Telegram pushes each message to the bot, and that request also wakes a sleeping service. Render's URL is detected automatically.
- **Postgres:** users, stats and the cache are stored in a free external database instead of on Render's disk.

1. **Database:** create a free Postgres at [neon.tech](https://neon.tech) or [supabase.com](https://supabase.com) and copy the connection string (`postgresql://…`). Render's own free Postgres is deleted after 30 days.
2. **Render:** Dashboard → **New → Blueprint** → pick this repo. It reads `render.yaml` and asks for:
   - `BOT_TOKEN`: from @BotFather
   - `ADMIN_IDS`: your Telegram id
   - `DATABASE_URL`: the string from step 1
3. **Instagram (optional):** in the service, go to **Environment → Secret Files** and add `cookies.txt` with your exported cookies.
4. **UptimeRobot:** add a new HTTP(s) monitor for `https://<your-service>.onrender.com/health` every 5 minutes. This keeps the bot awake, so there's no ~1 minute cold start. Even without it, a message wakes the bot.
5. Send `/start` to your bot. Logs are in the Render dashboard.

Free plan limits: 512 MB RAM and a slow CPU, so `MAX_CONCURRENT` is 2. Render may suspend free services with very high traffic. If the bot outgrows Render, move it to the VPS setup below. It's the same code, just remove `WEBHOOK_URL` and `DATABASE_URL`, or keep the database.

## Run it on a VPS or your PC

### Docker (recommended for a server)

```bash
cp .env.example .env       # fill in BOT_TOKEN and ADMIN_IDS
docker compose up -d --build
docker compose logs -f bot
```

The container updates yt-dlp and gallery-dl every time it starts. If a site breaks, run `docker compose restart bot`.

### Without Docker

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env       # fill in BOT_TOKEN and ADMIN_IDS
.venv/bin/python bot.py
```

`ffmpeg` must be on PATH. A systemd unit is in [deploy/](deploy/tg-video-downloader.service). It updates the downloaders before each start and restarts once a day.

## Setup checklist (BotFather)

1. `/newbot` gives you the token for `BOT_TOKEN`.
2. `/setprivacy` → **Disable**. Without this, the bot can't see links posted in groups.
3. Optional: `/setdescription`, `/setabouttext` and `/setuserpic` set the description, about text and profile picture.
4. Message your bot `/start` once. This lets it show you the admin command menu.

## Instagram needs cookies

Instagram blocks most anonymous downloads. To make Instagram links work:

1. Log into Instagram in a browser. Use a spare account, because heavy downloading can get an account flagged.
2. Export `cookies.txt` with an extension like *Get cookies.txt LOCALLY*.
3. Put the file next to the bot and set `COOKIES_FILE=cookies.txt`. With Docker, also uncomment the volume line in `docker-compose.yml` and use `COOKIES_FILE=/app/cookies.txt`.

Cookies expire. If Instagram links start failing with "private / login", export them again.

## Files over 50 MB

The standard Bot API limits bot uploads to 50 MB. Running Telegram's own Bot API server raises the limit to 2 GB:

1. Get `api_id` / `api_hash` at <https://my.telegram.org>.
2. Add `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` and `BOT_API_URL=http://telegram-bot-api:8081` to `.env`.
3. Run `docker compose --profile bigfiles up -d`.

If the bot was used with the normal API before, first call `https://api.telegram.org/bot<TOKEN>/logOut` once.

## How it works

| File | Role |
|---|---|
| `bot.py` | Handlers, queue, per-user rate limit, audio button, and startup in polling or webhook mode with `/health` |
| `downloader.py` | yt-dlp for videos (H.264 MP4, 1080p or lower, retries at 480p if too big). Falls back to gallery-dl for photos, slideshows and carousels. Maps each failure to a clear reason |
| `sender.py` | Sends singles and albums of up to 10. Falls back to sending a file when a photo is rejected, handles flood waits, and captures file_ids for the cache |
| `db.py` | Users, file_id cache and download log, stored in SQLite or Postgres (`DATABASE_URL`) |
| `admin.py` | `/stats`, `/broadcast`, `/ban`, `/unban` |
| `config.py` | All settings come from `.env` (see `.env.example`) |

Downloads run in worker threads (`MAX_CONCURRENT` at once, one per user). Temp files are deleted after each upload and wiped on startup.
