"""Admin-only commands: /stats, /broadcast, /ban, /unban."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
import db

log = logging.getLogger("admin")
router = Router(name="admin")
router.message.filter(F.from_user.id.in_(config.ADMIN_IDS))
router.callback_query.filter(F.from_user.id.in_(config.ADMIN_IDS))

# admin id -> (chat_id, message_id) of the message waiting for confirmation
_pending: dict[int, tuple[int, int]] = {}
_running = False


@router.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    s = await db.stats()
    plats = "\n".join(f"  • {p}: {n}" for p, n in s["by_platform_7d"]) or "  (none yet)"
    await message.answer(
        "📊 <b>Stats</b>\n\n"
        f"👥 Users: <b>{s['users']}</b> (new 24h: {s['new_24h']})\n"
        f"   active 24h: {s['active_24h']} · 7d: {s['active_7d']}\n"
        f"   blocked the bot: {s['blocked']} · banned: {s['banned']}\n\n"
        f"📥 Downloads: <b>{s['dl_total']}</b> total\n"
        f"   last 24h: {s['dl_24h']} (from cache {s['cached_24h']}) · failed: {s['failed_24h']}\n"
        f"🗂 Cached posts: {s['cache_entries']}\n\n"
        f"By platform, 7d:\n{plats}"
    )


@router.message(Command("ban", "unban"))
async def cmd_ban(message: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip()
    if not arg.lstrip("-").isdigit():
        await message.answer(f"Usage: /{command.command} &lt;user_id&gt;")
        return
    ban = command.command == "ban"
    if await db.set_banned(int(arg), ban):
        await message.answer(f"{'🚫 Banned' if ban else '✅ Unbanned'} {arg}.")
    else:
        await message.answer("I haven't seen that user.")


@router.message(Command("broadcast"))
async def cmd_broadcast(message: Message) -> None:
    src = message.reply_to_message
    if not src:
        await message.answer(
            "Reply to the message you want to send with /broadcast.\n"
            "It is copied as-is (text, photo, video, buttons) to every user.")
        return
    if _running:
        await message.answer("A broadcast is already running.")
        return
    _pending[message.from_user.id] = (src.chat.id, src.message_id)
    n = len(await db.broadcast_targets())
    await message.answer(
        f"Send that message to <b>{n}</b> users?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Send", callback_data="bc:go"),
            InlineKeyboardButton(text="✖️ Cancel", callback_data="bc:no"),
        ]]),
    )


@router.callback_query(F.data.in_({"bc:go", "bc:no"}))
async def on_broadcast_confirm(cb: CallbackQuery, bot: Bot) -> None:
    global _running
    src = _pending.pop(cb.from_user.id, None)
    if cb.data == "bc:no" or not src:
        await cb.answer("Cancelled" if src else "Nothing pending")
        await cb.message.edit_text("Broadcast cancelled.")
        return
    if _running:
        await cb.answer("Already running", show_alert=True)
        return
    _running = True
    await cb.answer()
    await cb.message.edit_text("📣 Broadcasting…")
    asyncio.create_task(_broadcast(bot, cb.message, *src))


async def _broadcast(bot: Bot, status: Message, from_chat: int, msg_id: int) -> None:
    global _running
    targets = await db.broadcast_targets()
    ok = blocked = failed = 0
    try:
        for i, uid in enumerate(targets, 1):
            for _ in range(3):
                try:
                    await bot.copy_message(uid, from_chat, msg_id)
                    ok += 1
                    break
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                except TelegramForbiddenError:
                    await db.mark_blocked(uid)
                    blocked += 1
                    break
                except TelegramBadRequest:
                    failed += 1
                    break
            await asyncio.sleep(0.05)  # stay well under Telegram's ~30 msg/s
            if i % 200 == 0:
                try:
                    await status.edit_text(f"📣 Broadcasting… {i}/{len(targets)}")
                except TelegramBadRequest:
                    pass
    except Exception:
        log.exception("broadcast crashed")
    finally:
        _running = False
    await status.edit_text(
        f"📣 Broadcast done.\n✅ Delivered: {ok}\n🚫 Blocked the bot: {blocked}\n⚠️ Failed: {failed}")
