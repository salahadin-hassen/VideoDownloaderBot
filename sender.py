"""Sending media to Telegram: singles, albums, fallbacks, and file_id capture."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Awaitable, Callable, TypeVar

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import (
    FSInputFile,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    ReplyParameters,
)

from downloader import Media

log = logging.getLogger("sender")
T = TypeVar("T")

PHOTO_MAX_BYTES = 10 * 1024 * 1024  # Telegram's limit for sendPhoto uploads


@dataclass
class Out:
    """One thing to send: a local file (first upload) or a cached file_id."""
    kind: str  # video | photo | audio | doc | anim
    file: FSInputFile | str
    width: int | None = None
    height: int | None = None
    duration: int | None = None

    @classmethod
    def from_media(cls, m: Media) -> "Out":
        kind = m.kind
        if kind == "photo" and m.path.stat().st_size > PHOTO_MAX_BYTES:
            kind = "doc"
        return cls(kind, FSInputFile(m.path), m.width, m.height, m.duration)


@dataclass
class Target:
    chat_id: int
    reply_to: int | None = None
    thread_id: int | None = None

    @classmethod
    def of(cls, message: Message) -> "Target":
        return cls(
            message.chat.id,
            message.message_id,
            message.message_thread_id if message.is_topic_message else None,
        )

    def kw(self) -> dict:
        kw: dict = {"chat_id": self.chat_id}
        if self.reply_to:
            kw["reply_parameters"] = ReplyParameters(
                message_id=self.reply_to, allow_sending_without_reply=True)
        if self.thread_id:
            kw["message_thread_id"] = self.thread_id
        return kw


async def retrying(call: Callable[[], Awaitable[T]], attempts: int = 3) -> T:
    """Run a Telegram call, sleeping through flood-wait errors."""
    for _ in range(attempts - 1):
        try:
            return await call()
        except TelegramRetryAfter as e:
            log.warning("flood wait %ss", e.retry_after)
            await asyncio.sleep(e.retry_after + 1)
    return await call()


def file_ref(msg: Message) -> dict | None:
    """What to store in the cache so this message can be re-sent by file_id."""
    if msg.video:
        return {"t": "video", "id": msg.video.file_id, "d": msg.video.duration}
    if msg.animation:
        return {"t": "anim", "id": msg.animation.file_id}
    if msg.photo:
        return {"t": "photo", "id": msg.photo[-1].file_id}
    if msg.audio:
        return {"t": "audio", "id": msg.audio.file_id}
    if msg.document:
        return {"t": "doc", "id": msg.document.file_id}
    return None


async def _single(bot: Bot, t: Target, o: Out, caption: str | None,
                  markup: InlineKeyboardMarkup | None, audio_meta: dict | None = None) -> Message:
    kw = t.kw() | {"caption": caption, "reply_markup": markup}
    if o.kind == "video":
        return await retrying(lambda: bot.send_video(
            video=o.file, width=o.width, height=o.height, duration=o.duration,
            supports_streaming=True, **kw))
    if o.kind == "anim":
        return await retrying(lambda: bot.send_animation(
            animation=o.file, width=o.width, height=o.height, duration=o.duration, **kw))
    if o.kind == "photo":
        try:
            return await retrying(lambda: bot.send_photo(photo=o.file, **kw))
        except TelegramBadRequest as e:
            # Odd dimensions / size: send the original as a file instead.
            if isinstance(o.file, str):
                raise
            log.info("photo rejected (%s), sending as document", e.message)
            return await retrying(lambda: bot.send_document(document=o.file, **kw))
    if o.kind == "audio":
        meta = audio_meta or {}
        return await retrying(lambda: bot.send_audio(
            audio=o.file, duration=o.duration, title=meta.get("title"),
            performer=meta.get("performer"), **kw))
    return await retrying(lambda: bot.send_document(document=o.file, **kw))


async def send_all(bot: Bot, t: Target, outs: list[Out], caption: str | None,
                   markup: InlineKeyboardMarkup | None = None,
                   audio_meta: dict | None = None) -> list[dict]:
    """Send everything; returns cache refs. Photos/videos go as albums of ≤10."""
    visual = [o for o in outs if o.kind != "audio"]
    audios = [o for o in outs if o.kind == "audio"]
    sent: list[Message] = []

    if len(visual) == 1:
        sent.append(await _single(bot, t, visual[0], caption, markup))
    elif visual:
        albumable = all(o.kind in ("photo", "video") for o in visual)
        for start in range(0, len(visual), 10):
            chunk = visual[start:start + 10]
            cap = caption if start == 0 else None
            if albumable and len(chunk) > 1:
                media = [
                    InputMediaVideo(media=o.file, caption=cap if i == 0 else None,
                                    width=o.width, height=o.height, duration=o.duration,
                                    supports_streaming=True)
                    if o.kind == "video" else
                    InputMediaPhoto(media=o.file, caption=cap if i == 0 else None)
                    for i, o in enumerate(chunk)
                ]
                try:
                    sent += await retrying(lambda: bot.send_media_group(media=media, **t.kw()))
                    continue
                except TelegramBadRequest as e:
                    log.info("album rejected (%s), sending one by one", e.message)
            for i, o in enumerate(chunk):
                sent.append(await _single(bot, t, o, cap if i == 0 else None, None))

    for i, o in enumerate(audios):
        cap = caption if not visual and i == 0 else None
        sent.append(await _single(bot, t, o, cap, markup if not visual else None, audio_meta))

    return [r for r in (file_ref(m) for m in sent) if r]


def outs_from_cache(refs: list[dict]) -> list[Out]:
    return [Out(r["t"], r["id"]) for r in refs]
