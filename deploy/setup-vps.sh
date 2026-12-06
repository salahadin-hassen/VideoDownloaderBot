#!/usr/bin/env bash
# One-shot server setup for Ubuntu 22.04/24.04 (x86 or ARM, e.g. Oracle Cloud Always Free).
# Run from the project folder on the server:   sudo bash deploy/setup-vps.sh
set -euo pipefail
cd "$(dirname "$0")/.."
DIR=$(pwd)

[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }
[ -f .env ] || { echo "Missing .env: copy .env.example to .env and fill it in first"; exit 1; }
grep -q '^BOT_TOKEN=.\+' .env || { echo "BOT_TOKEN is empty in .env"; exit 1; }

echo "==> Installing Docker"
if ! command -v docker >/dev/null; then
  curl -fsSL https://get.docker.com | sh
fi
systemctl enable --now docker

echo "==> Swap (only on small machines)"
RAM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$RAM_MB" -lt 2000 ] && ! swapon --show | grep -q .; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "==> Data folder"
mkdir -p data
chown -R 1000:1000 data           # the container runs as uid 1000
[ -f cookies.txt ] && chown 1000:1000 cookies.txt && chmod 600 cookies.txt
chmod 600 .env

echo "==> Building and starting the bot"
docker compose up -d --build

echo "==> Daily restart at 04:00 (pulls the latest yt-dlp / gallery-dl)"
CRON="0 4 * * * cd $DIR && docker compose restart bot >/dev/null 2>&1"
( crontab -l 2>/dev/null | grep -v 'docker compose restart bot' ; echo "$CRON" ) | crontab -

sleep 8
docker compose ps
docker compose logs --tail 20 bot
echo
echo "Done. The bot restarts by itself after crashes and reboots."
echo "Logs:     cd $DIR && docker compose logs -f bot"
echo "Update:   cd $DIR && docker compose up -d --build"
