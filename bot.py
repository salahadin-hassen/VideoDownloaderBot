"""Telegram bot: send it a TikTok / X (Twitter) / Instagram link, get the media back."""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import shutil
import signal
import sys
import tempfile
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiohttp import web
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.chat_action import ChatActionSender
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

import admin
import billing
import config
import db
import mgram
import monetize
import web_admin
from downloader import (DownloadFailed, cache_key, fetch, fetch_audio, find_urls, make_gif,
                        platform)
from sender import Out, Target, outs_from_cache, retrying, send_all

log = logging.getLogger("bot")
router = Router(name="user")

# ---- texts ---------------------------------------------------------------

START = (
    "👋 <b>Hi!</b> Send me a link and I'll send the media back, no watermark.\n\n"
    "Works with:\n"
    "• <b>TikTok</b>: videos and photo slideshows\n"
    "• <b>Instagram</b>: reels, posts and carousels\n"
    "• <b>X / Twitter</b>: videos, GIFs and photos\n\n"
    "Under each video: <b>🎵 Audio</b> gets the sound as MP3, "
    "<b>🎞 GIF</b> turns short clips into a GIF.\n"
    "💎 /premium: unlimited downloads, no ads.\n"
    "You can also add me to a group; I'll answer links posted there."
)

HELP = (
    "<b>How to use</b>\n"
    "1. In the app, tap <i>Share → Copy link</i>.\n"
    "2. Paste the link here.\n\n"
    "Up to {links} links per message. Private accounts can't be downloaded.\n"
    "Telegram limits bot uploads to {mb} MB, so longer videos may come in lower quality."
)

ERRORS = {
    "login": "🔒 This post is private, age-restricted, or the site is asking for a login. "
             "I can only download public posts.",
    "notfound": "🤷 That post doesn't exist anymore, or it was deleted.",
    "nomedia": "🖼 I couldn't find any video or photo in that post.",
    "unsupported": "🔗 I don't recognize that link. Copy it with the app's <i>Share</i> button.",
    "too_large": "📦 That video is too big for Telegram (over {mb} MB), even in lower quality.",
    "too_long": "🎞 GIFs work for clips up to {gif} seconds. This video is longer.",
    "error": "⚠️ Something went wrong downloading that. Please try again in a minute.",
}


def err_text(reason: str) -> str:
    return ERRORS.get(reason, ERRORS["error"]).format(mb=config.MAX_FILE_MB,
                                                      gif=config.GIF_MAX_SECONDS)


# ---- rate limiting & job slots -----------------------------------------

class Limiter:
    """Sliding window: at most `per_min` requests per user per minute."""

    def __init__(self, per_min: int):
        self.per_min = per_min
        self.hits: dict[int, deque[float]] = defaultdict(deque)

    def wait_time(self, uid: int) -> int:
        if uid in config.ADMIN_IDS or self.per_min <= 0:
            return 0
        now = time.monotonic()
        q = self.hits[uid]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= self.per_min:
            return int(60 - (now - q[0])) + 1
        q.append(now)
        return 0


class Jobs:
    """Global concurrency cap + one active job per user."""

    def __init__(self, limit: int):
        self.sem = asyncio.Semaphore(limit)
        self.waiting = 0
        self.user_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    @asynccontextmanager
    async def slot(self, uid: int, status: Message | None):
        async with self.user_locks[uid]:
            if self.sem.locked() and status:
                await safe_edit(status, f"⏳ In queue ({self.waiting + 1} ahead)…")
            self.waiting += 1
            try:
                await self.sem.acquire()
            finally:
                self.waiting -= 1
            try:
                if status:
                    await safe_edit(status, "⏳ Downloading…")
                yield
            finally:
                self.sem.release()


limiter = Limiter(config.RATE_LIMIT_PER_MIN)
jobs = Jobs(config.MAX_CONCURRENT)
BOT_USERNAME = ""


async def safe_edit(msg: Message, text: str) -> None:
    try:
        await msg.edit_text(text, disable_web_page_preview=True)
    except TelegramBadRequest:
        pass


async def safe_delete(msg: Message) -> None:
    try:
        await msg.delete()
    except TelegramBadRequest:
        pass


def make_caption(uploader: str | None, url: str) -> str:
    parts = []
    if uploader:
        parts.append(f"👤 {html.escape(uploader)}")
    parts.append(f'<a href="{html.escape(url, quote=True)}">🔗 Source</a>')
    cap = " · ".join(parts)
    if BOT_USERNAME:
        cap += f"\n\n📥 @{BOT_USERNAME}"
    return cap


def gif_possible(duration: int | None) -> bool:
    """GIFs only make sense for short clips; unknown length gets checked on tap."""
    return config.GIF_MAX_SECONDS > 0 and (duration is None or duration <= config.GIF_MAX_SECONDS)


async def video_buttons(url: str, duration: int | None) -> InlineKeyboardMarkup:
    lid = await db.link_id(url)
    row = [InlineKeyboardButton(text="🎵 Audio", callback_data=f"au:{lid}")]
    if gif_possible(duration):
        row.append(InlineKeyboardButton(text="🎞 GIF", callback_data=f"gif:{lid}"))
    return InlineKeyboardMarkup(inline_keyboard=[row])


async def offer_album_gifs(bot: Bot, target: Target, url: str, refs: list[dict]) -> None:
    """Telegram albums can't have buttons: send them in a message after the album.

    One button per short video, numbered by its position in the post."""
    visual = [r for r in refs if r["t"] != "audio"]
    if len(visual) < 2:
        return
    numbers = [n for n, r in enumerate(visual, 1) if r["t"] == "video" and gif_possible(r.get("d"))]
    if not numbers:
        return
    lid = await db.link_id(url)
    buttons = [InlineKeyboardButton(text=f"🎞 GIF {n}", callback_data=f"gif:{lid}:{n}") for n in numbers]
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    try:
        await retrying(lambda: bot.send_message(
            text="🎞 <b>Want a GIF?</b> Pick a video by its place in the post.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), **target.kw()))
    except TelegramForbiddenError:
        raise
    except Exception:
        log.exception("couldn't offer GIFs for %s", url)  # the media itself was delivered


# ---- handlers ------------------------------------------------------------

@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    if message.from_user:
        await db.touch_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
    await message.answer(START, disable_web_page_preview=True)


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP.format(links=config.MAX_LINKS_PER_MESSAGE, mb=config.MAX_FILE_MB))


@router.message(F.text | F.caption)
async def on_message(message: Message, bot: Bot) -> None:
    user = message.from_user
    if not user or user.is_bot:
        return
    urls = find_urls(message.text or message.caption or "")
    private = message.chat.type == "private"
    if not urls:
        if private:
            await db.touch_user(user.id, user.username, user.first_name)
            await message.answer("Send me a TikTok, Instagram or X link 🙂  /help")
        return

    row = await db.touch_user(user.id, user.username, user.first_name)
    if row["banned"]:
        return
    s = await billing.current()
    if s.maintenance and user.id not in config.ADMIN_IDS:
        await message.reply(f"🛠 {html.escape(s.maintenance)}")
        return
    await process_links(message, bot, urls[: config.MAX_LINKS_PER_MESSAGE])


async def process_links(message: Message, bot: Bot, urls: list[str], gate_passed: bool = False) -> None:
    """Free limit -> channel gate -> download -> ads, for each link in a message."""
    user = message.from_user
    for i, url in enumerate(urls):
        wait = limiter.wait_time(user.id)
        if wait:
            await message.reply(f"🐢 Slow down a little. Try again in {wait}s.")
            return
        try:
            if not await billing.can_download(user.id):
                await monetize.limit_reached(bot, message)
                return
            if not gate_passed and not await monetize.passes_gate(bot, message, urls[i:]):
                return  # links are held until the user taps Check & Continue
            if await handle_link(message, bot, url):
                await monetize.after_download(bot, message)
        except TelegramForbiddenError:
            await db.mark_blocked(user.id)
            return


async def resume_after_gate(message: Message, bot: Bot, urls: list[str]) -> None:
    await process_links(message, bot, urls, gate_passed=True)


async def handle_link(message: Message, bot: Bot, url: str) -> bool:
    """Download and send one link. True if the user got their media."""
    uid = message.from_user.id
    key = cache_key(url)
    plat = platform(url)
    target = Target.of(message)

    # Already sent this post before: re-send by file_id, no download.
    hit = await db.cache_get(key)
    if hit:
        refs, caption = hit
        try:
            markup = (await video_buttons(url, refs[0].get("d"))
                      if [r["t"] for r in refs] == ["video"] else None)
            await send_all(bot, target, outs_from_cache(refs), caption, markup)
            await offer_album_gifs(bot, target, url, refs)
            await db.log(uid, plat, "cached")
            return True
        except TelegramBadRequest as e:
            log.info("stale cache for %s (%s)", key, e.message)
            await db.cache_drop(key)

    status = await message.reply("⏳ Starting…", disable_web_page_preview=True)
    result = None
    try:
        async with jobs.slot(uid, status), ChatActionSender.upload_video(
            chat_id=message.chat.id, bot=bot, message_thread_id=target.thread_id
        ):
            try:
                result = await asyncio.to_thread(
                    fetch, url, config.DOWNLOAD_DIR, config.COOKIES_FILE, config.MAX_FILE_BYTES)
            except DownloadFailed as e:
                log.warning("failed %s: %s %s", url, e.reason, e.detail[:300])
                await db.log(uid, plat, "failed", reason=e.reason)
                await safe_edit(status, err_text(e.reason))
                return False
            except Exception:
                log.exception("unexpected download error for %s", url)
                await db.log(uid, plat, "failed", reason="crash")
                await safe_edit(status, err_text("error"))
                return False

            await safe_edit(status, "📤 Uploading…")
            outs = [Out.from_media(m) for m in result.items]
            caption = make_caption(result.uploader, result.webpage_url or url)
            if result.skipped_large:
                caption += f"\n\n⚠️ {result.skipped_large} item(s) skipped: over {config.MAX_FILE_MB} MB."
            single_video = len(outs) == 1 and outs[0].kind == "video"
            markup = await video_buttons(url, outs[0].duration) if single_video else None
            try:
                refs = await send_all(bot, target, outs, caption, markup)
            except TelegramForbiddenError:
                raise
            except Exception:
                log.exception("upload failed for %s", url)
                await db.log(uid, plat, "failed", reason="upload")
                await safe_edit(status, "⚠️ I downloaded it, but Telegram rejected the upload.")
                return False

            if refs:
                await db.cache_put(key, refs, caption)
            await db.log(uid, plat, "ok")
            await safe_delete(status)
            await offer_album_gifs(bot, target, url, refs)
            return True
    finally:
        if result:
            result.cleanup()


async def button_prelude(cb: CallbackQuery) -> tuple[str, Target] | None:
    """Common checks for the buttons under a video: user, expiry, rate limit."""
    user = cb.from_user
    row = await db.touch_user(user.id, user.username, user.first_name)
    if row["banned"] or not cb.message:
        await cb.answer()
        return None
    url = await db.link_url(int(cb.data.split(":")[1]))
    if not url:
        await cb.answer("This button has expired. Send the link again.", show_alert=True)
        return None
    wait = limiter.wait_time(user.id)
    if wait:
        await cb.answer(f"Slow down a little. Try again in {wait}s.", show_alert=True)
        return None
    target = Target(cb.message.chat.id, cb.message.message_id,
                    cb.message.message_thread_id if cb.message.is_topic_message else None)
    return url, target


async def send_cached_reply(cb: CallbackQuery, bot: Bot, target: Target, key: str,
                            plat: str) -> bool:
    hit = await db.cache_get(key)
    if not hit:
        return False
    await cb.answer()
    refs, caption = hit
    try:
        await send_all(bot, target, outs_from_cache(refs), caption)
        await db.log(cb.from_user.id, plat, "cached", kind=key.split(":", 1)[0])
        return True
    except TelegramBadRequest:
        await db.cache_drop(key)
        return False


@router.callback_query(F.data.startswith("au:"))
async def on_audio(cb: CallbackQuery, bot: Bot) -> None:
    pre = await button_prelude(cb)
    if not pre:
        return
    url, target = pre
    user = cb.from_user
    key = "audio:" + cache_key(url)
    plat = platform(url)
    if await send_cached_reply(cb, bot, target, key, plat):
        return
    await cb.answer("🎵 Extracting audio…")

    result = None
    try:
        async with jobs.slot(user.id, None), ChatActionSender.upload_voice(
            chat_id=target.chat_id, bot=bot, message_thread_id=target.thread_id
        ):
            try:
                result = await asyncio.to_thread(
                    fetch_audio, url, config.DOWNLOAD_DIR, config.COOKIES_FILE, config.MAX_FILE_BYTES)
            except DownloadFailed as e:
                log.warning("audio failed %s: %s", url, e.reason)
                await db.log(user.id, plat, "failed", kind="audio", reason=e.reason)
                await bot.send_message(text=err_text(e.reason), **target.kw())
                return
            caption = make_caption(result.uploader, result.webpage_url or url)
            refs = await send_all(
                bot, target, [Out.from_media(m) for m in result.items], caption,
                audio_meta={"title": result.title or "Audio", "performer": result.uploader},
            )
            if refs:
                await db.cache_put(key, refs, caption)
            await db.log(user.id, plat, "ok", kind="audio")
    except TelegramForbiddenError:
        await db.mark_blocked(user.id)
    except Exception:
        log.exception("audio error for %s", url)
    finally:
        if result:
            result.cleanup()


TG_DOWNLOAD_LIMIT = 20 * 1024 * 1024  # getFile limit on the public Bot API


@router.callback_query(F.data.startswith("gif:"))
async def on_gif(cb: CallbackQuery, bot: Bot) -> None:
    pre = await button_prelude(cb)
    if not pre:
        return
    url, target = pre
    user = cb.from_user
    key = "gif:" + cache_key(url)
    plat = platform(url)
    video = cb.message.video
    file_id = video.file_id if video else None
    caption = cb.message.html_text if cb.message.caption else None
    # "gif:<link>:<n>" is the n-th item of an album; "gif:<link>" the video under the button.
    parts = cb.data.split(":")
    number = int(parts[2]) if len(parts) > 2 else None
    if number:
        hit = await db.cache_get(cache_key(url))
        if hit:
            refs, caption = hit
            visual = [r for r in refs if r["t"] != "audio"]
            if number <= len(visual) and visual[number - 1]["t"] == "video":
                file_id = visual[number - 1]["id"]
        key += f":{number}"
    if video and video.duration and not gif_possible(video.duration):
        await cb.answer(err_text("too_long"), show_alert=True)
        return
    if await send_cached_reply(cb, bot, target, key, plat):
        return
    await cb.answer("🎞 Making a GIF…")

    config.DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.TemporaryDirectory(prefix="gif-", dir=config.DOWNLOAD_DIR)
    workdir = Path(tmp.name)
    result = None
    try:
        async with jobs.slot(user.id, None), ChatActionSender.upload_video(
            chat_id=target.chat_id, bot=bot, message_thread_id=target.thread_id
        ):
            # Fastest source: the copy Telegram already has.
            src: Path | None = None
            if file_id and (config.BOT_API_URL or not video or (video.file_size or 0) <= TG_DOWNLOAD_LIMIT):
                try:
                    src = workdir / "src.mp4"
                    await bot.download(file_id, destination=src)
                except Exception as e:
                    log.info("telegram download failed (%s), refetching from source", e)
                    src = None
            try:
                if src is None:
                    result = await asyncio.to_thread(
                        fetch, url, config.DOWNLOAD_DIR, config.COOKIES_FILE, config.MAX_FILE_BYTES)
                    vids = [m for m in result.items if m.kind == "video"]
                    if number:
                        vids = [m for m in result.items if m.kind != "audio"][number - 1:number]
                    if not vids or vids[0].kind != "video":
                        raise DownloadFailed("nomedia")
                    src = vids[0].path
                gif = await asyncio.to_thread(make_gif, src, workdir, config.GIF_MAX_SECONDS)
            except DownloadFailed as e:
                log.warning("gif failed %s: %s %s", url, e.reason, e.detail[:200])
                await db.log(user.id, plat, "failed", kind="gif", reason=e.reason)
                await bot.send_message(text=err_text(e.reason), **target.kw())
                return
            caption = caption or make_caption(None, url)
            refs = await send_all(bot, target, [Out.from_media(gif)], caption)
            if refs:
                await db.cache_put(key, refs, caption)
            await db.log(user.id, plat, "ok", kind="gif")
    except TelegramForbiddenError:
        await db.mark_blocked(user.id)
    except Exception:
        log.exception("gif error for %s", url)
    finally:
        tmp.cleanup()
        if result:
            result.cleanup()


# ---- startup -------------------------------------------------------------

async def set_commands(bot: Bot) -> None:
    user_cmds = [
        BotCommand(command="start", description="What this bot does"),
        BotCommand(command="help", description="How to use it"),
        BotCommand(command="premium", description="Unlimited downloads, no ads"),
        BotCommand(command="myid", description="Your Telegram ID"),
        BotCommand(command="paysupport", description="Help with payments"),
        BotCommand(command="terms", description="Terms of service"),
    ]
    await bot.set_my_commands(user_cmds, scope=BotCommandScopeDefault())
    admin_cmds = user_cmds + [
        BotCommand(command="admin", description="Admin panel"),
        BotCommand(command="dashboard", description="Open the web dashboard"),
        BotCommand(command="user", description="User details: /user <id>"),
        BotCommand(command="grant", description="/grant <id> <days|lifetime>"),
        BotCommand(command="revoke", description="Remove Premium: /revoke <id>"),
        BotCommand(command="set", description="Change a setting: /set <name> <value>"),
        BotCommand(command="ad", description="Preview the ad · /ad off removes it"),
        BotCommand(command="broadcast", description="Reply to a message to send it to all users"),
        BotCommand(command="ban", description="Ban a user: /ban <id>"),
        BotCommand(command="unban", description="Unban a user: /unban <id>"),
    ]
    for aid in config.ADMIN_IDS:
        try:
            await bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(chat_id=aid))
        except TelegramBadRequest:
            log.warning("admin %s hasn't started the bot yet; admin menu not set", aid)


def webhook_secrets() -> tuple[str, str]:
    """(url path, secret token), derived from the bot token unless set explicitly."""
    h = hashlib.sha256(config.BOT_TOKEN.encode()).hexdigest()
    return f"/tg/{h[:24]}", config.WEBHOOK_SECRET or h[24:56]


async def health(_request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "queue": jobs.waiting, "bot": BOT_USERNAME})


async def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    if not config.BOT_TOKEN:
        sys.exit("BOT_TOKEN is not set. Copy .env.example to .env and fill it in.")
    if not shutil.which("ffmpeg"):
        log.warning("ffmpeg not found on PATH: videos with separate audio won't merge")
    if config.COOKIES_FILE and not Path(config.COOKIES_FILE).is_file():
        log.warning("COOKIES_FILE %s does not exist; continuing without cookies",
                    config.COOKIES_FILE)

    backend = await asyncio.to_thread(db.init, config.DB_PATH, config.DATABASE_URL)
    shutil.rmtree(config.DOWNLOAD_DIR, ignore_errors=True)  # leftovers from a crash
    config.DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

    session = AiohttpSession(
        api=TelegramAPIServer.from_base(config.BOT_API_URL, is_local=True),
        timeout=900,
    ) if config.BOT_API_URL else AiohttpSession(timeout=300)
    bot = Bot(config.BOT_TOKEN, session=session,
              default=DefaultBotProperties(parse_mode=ParseMode.HTML))

    global BOT_USERNAME
    me = await bot.get_me()
    BOT_USERNAME = me.username or ""
    await set_commands(bot)

    dp = Dispatcher()
    monetize.resume = resume_after_gate
    dp.include_router(admin.router)  # first, so admin commands win
    dp.include_router(monetize.router)
    dp.include_router(router)

    @dp.errors()
    async def on_error(event) -> bool:
        log.exception("unhandled error: %s", event.exception, exc_info=event.exception)
        return True

    mode = "webhook" if config.WEBHOOK_URL else "polling"
    log.info("@%s running · %s · db=%s · max %s MB · %s parallel · cookies=%s",
             BOT_USERNAME, mode, backend, config.MAX_FILE_MB, config.MAX_CONCURRENT,
             "yes" if config.COOKIES_FILE and Path(config.COOKIES_FILE).is_file() else "no")

    # Web server: health check for uptime pingers / PaaS, plus the webhook endpoint.
    runner = None
    if config.PORT or config.WEBHOOK_URL:
        app = web.Application()
        app.router.add_get("/", health)
        app.router.add_get("/health", health)
        web_admin.setup(app, bot, jobs, BOT_USERNAME)
        if config.WEBHOOK_URL:
            path, secret = webhook_secrets()
            SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=secret).register(app, path=path)
            setup_application(app, dp, bot=bot)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", config.PORT or 8080).start()
        log.info("http server on :%s", config.PORT or 8080)

    async def restore_payments() -> None:
        try:
            added = await billing.restore(bot)
            log.info("star transactions checked: %s missing payment(s) added", added)
        except Exception as e:
            log.warning("couldn't restore payments from Telegram: %s", e)

    asyncio.create_task(restore_payments())

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass

    try:
        if config.WEBHOOK_URL:
            path, secret = webhook_secrets()
            await bot.set_webhook(
                config.WEBHOOK_URL.rstrip("/") + path, secret_token=secret,
                allowed_updates=dp.resolve_used_update_types(), max_connections=40)
            log.info("webhook set")
            await stop.wait()
            # Leave the webhook in place: Telegram's next request wakes a sleeping host.
        else:
            await bot.delete_webhook()
            polling = asyncio.create_task(dp.start_polling(
                bot, allowed_updates=dp.resolve_used_update_types(), handle_signals=False))
            await stop.wait()
            await dp.stop_polling()
            await polling
    finally:
        if runner:
            await runner.cleanup()
        if mgram.client:
            await mgram.client.close()
        await bot.session.close()
        log.info("stopped")


if __name__ == "__main__":
    asyncio.run(main())
