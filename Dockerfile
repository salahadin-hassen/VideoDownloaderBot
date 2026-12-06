FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 bot

WORKDIR /app
RUN python -m venv /opt/venv && chown -R bot /opt/venv
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=bot . .
RUN mkdir -p data downloads && chown -R bot /app

USER bot
# yt-dlp / gallery-dl ship fixes for site changes constantly: update on every start.
CMD ["sh", "-c", "pip install -q -U --no-cache-dir yt-dlp gallery-dl || true; exec python bot.py"]
