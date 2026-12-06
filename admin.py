"""The owner's control panel inside Telegram (ported from Stickerify and extended).

/admin opens a dashboard message with sections; commands act on users, Premium,
settings and broadcasts. Only ADMIN_IDS can use any of it; for everyone else
these commands fall through to the normal user handlers.
"""
from __future__ import annotations

import asyncio
import html
import logging
import time

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import billing
import config
import db
import mgram
import monetize

log = logging.getLogger("admin")
router = Router(name="admin")
router.message.filter(F.from_user.id.in_(config.ADMIN_IDS))
router.callback_query.filter(F.from_user.id.in_(config.ADMIN_IDS))

E = html.escape


def date(ts) -> str:
    return time.strftime("%-d %b %Y", time.gmtime(ts))


def date_time(ts) -> str:
    return time.strftime("%-d %b %H:%M", time.gmtime(ts))


def name(uid: int, username: str | None) -> str:
    return (f"@{E(username)} " if username else "") + f"<code>{uid}</code>"


# ---- broadcast engine (shared with the web dashboard) ---------------------

class Broadcast:
    def __init__(self):
        self.running = False
        self.total = self.done = self.ok = self.blocked = self.failed = 0
        self.started = self.finished = 0.0
        self.audience = ""

    def snapshot(self) -> dict:
        return dict(running=self.running, total=self.total, done=self.done, ok=self.ok,
                    blocked=self.blocked, failed=self.failed, started=self.started,
                    finished=self.finished, audience=self.audience)


broadcast = Broadcast()


async def run_broadcast(bot: Bot, audience: str, send, on_progress=None) -> dict:
    """send(uid) -> awaitable sending one message. Paced under Telegram's ~30 msg/s."""
    if broadcast.running:
        raise RuntimeError("A broadcast is already running.")
    targets = await db.broadcast_targets(audience)
    b = broadcast
    b.running, b.total, b.done, b.ok, b.blocked, b.failed = True, len(targets), 0, 0, 0, 0
    b.started, b.finished, b.audience = time.time(), 0.0, audience
    try:
        for uid in targets:
            for _ in range(3):
                try:
                    await send(uid)
                    b.ok += 1
                    break
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                except TelegramForbiddenError:
                    await db.mark_blocked(uid)
                    b.blocked += 1
                    break
                except TelegramAPIError:
                    b.failed += 1
                    break
            b.done += 1
            await asyncio.sleep(0.05)
            if on_progress and b.done % 200 == 0:
                await on_progress(b)
    finally:
        b.running, b.finished = False, time.time()
    return b.snapshot()


# ---- panel sections --------------------------------------------------------

def keyboard() -> InlineKeyboardMarkup:
    def b(text, section):
        return InlineKeyboardButton(text=text, callback_data=f"adm:{section}")
    return InlineKeyboardMarkup(inline_keyboard=[
        [b("📊 Stats", "stats"), b("👥 Users", "users")],
        [b("⭐ Premium", "premium"), b("💰 Sales", "sales")],
        [b("⚠️ Failures", "failures"), b("⚙️ Settings", "settings")],
        [b("🌐 Web dashboard", "web"), b("❓ Commands", "help")],
    ])


async def section_stats() -> str:
    s = await db.stats()
    plats = " · ".join(f"{p} {n}" for p, n in s["by_platform_7d"]) or "none"
    kinds = " · ".join(f"{k} {n}" for k, n in s["by_kind_7d"]) or "none"
    gate = (f"{monetize.gate_shown} asked · {monetize.gate_passed} joined (since restart)"
            if (await billing.current()).channels or mgram.client else "off")
    return (
        "<b>📊 Stats</b>\n\n"
        f"👥 Users: <b>{s['users']}</b> (+{s['new_24h']} today, +{s['new_7d']} this week)\n"
        f"🔥 Active: {s['active_24h']} today · {s['active_7d']} this week\n"
        f"🚫 Blocked the bot: {s['blocked']} · banned: {s['banned']}\n\n"
        f"📥 Downloads: {s['dl_24h']} today · {s['dl_7d']} this week · <b>{s['dl_total']}</b> total\n"
        f"   from cache today: {s['cached_24h']} · failed today: {s['failed_24h']}\n"
        f"   7d by platform: {plats}\n   7d by type: {kinds}\n\n"
        f"⭐ Premium: {s['premium_active']} paid · {s['premium_lifetime']} lifetime\n"
        f"💰 Revenue: <b>{s['stars_total']} Stars</b> total · {s['stars_30d']} in 30 days\n"
        f"🧾 Payments: {s['payments']} · refunds: {s['refunds']}\n"
        f"📢 Join step: {gate}"
    )


async def section_users() -> str:
    rows, total = await db.search_users(limit=15)
    if not rows:
        return "<b>👥 Recent users</b>\n\nNo users yet."
    now = time.time()
    lines = []
    for u in rows:
        star = " ⭐" if u["premium_source"] and (u["premium_until"] is None or u["premium_until"] > now) else ""
        flag = " 🚫" if u["banned"] else ""
        lines.append(f"{name(u['id'], u['username'])}{star}{flag} · {u['downloads']} dl · {date_time(u['last_seen'])}")
    return f"<b>👥 Recent users</b> ({total} total)\n\n" + "\n".join(lines) + "\n\nUse <code>/user ID</code> for details."


async def section_premium() -> str:
    rows = await db.premium_users(int(time.time()))
    env = (await billing.current()).lifetime_users
    if not rows and not env:
        return "<b>⭐ Premium users</b>\n\nNobody has Premium yet."
    lines = [f"{name(r['user_id'], r['username'])} · "
             f"{'lifetime' if r['until'] is None else 'until ' + date(r['until'])} · {r['source']}"
             for r in rows]
    lines += [f"<code>{i}</code> · lifetime (PREMIUM_USERS)" for i in env]
    return "<b>⭐ Premium users</b>\n\n" + "\n".join(lines)


async def section_sales(bot: Bot | None = None) -> str:
    rows = await db.payments(limit=15)
    bal = await billing.star_balance(bot) if bot else None
    head = ("<b>💰 Sales</b>\n\n" + (f"Bot balance: <b>{bal:,} ⭐</b>\n" if bal is not None else "")
            + f"<i>{E(billing.WITHDRAW_HELP)}</i>\n\n")
    if not rows:
        return head + "No payments yet."
    lines = [f"{date_time(p['paid_at'])} · {p['amount']} ⭐ · "
             f"{'1 year' if p['days'] >= billing.YEAR_DAYS else str(p['days']) + ' days'} · "
             f"{name(p['user_id'], p['username'])}{' · <i>refunded</i>' if p['refunded'] else ''}"
             for p in rows]
    return head + "<b>Recent</b>\n" + "\n".join(lines) + "\n\nRefund: <code>/refund CHARGE_ID</code> (charge ids are on the web dashboard)."


async def section_failures() -> str:
    s = await db.stats()
    rows = await db.recent_log(limit=10, failures_only=True)
    reasons = "\n".join(f"  • {E(r)}: {n}" for r, n in s["fail_reasons_24h"]) or "  none 🎉"
    recent = "\n".join(f"{date_time(r['ts'])} · {r['platform']} · {r['kind']} · {E(r['reason'] or '?')} · "
                       f"{name(r['user_id'], r['username'])}" for r in rows) or "none"
    return f"<b>⚠️ Failures</b>\n\nLast 24h by reason:\n{reasons}\n\nMost recent:\n{recent}"


async def section_settings() -> str:
    s = await billing.current()
    v = lambda n: E(billing.setting_value(s, n)) or "<i>none</i>"  # noqa: E731
    return (
        "<b>⚙️ Settings</b>\n\n"
        f"Premium: <b>{s.price_stars} Stars</b> for <b>{s.premium_days} days</b> · yearly: "
        f"{f'<b>{s.yearly_price_stars} Stars</b>' if s.yearly_price_stars else '<i>off</i>'}\n"
        f"Free limit: <b>{f'{s.free_daily_limit} downloads a day' if s.free_daily_limit else 'unlimited'}</b>\n"
        f"Channels to join: {v('channels')}\n"
        f"Ad text: {v('ad')}\nAd picture: {'set' if s.ad_photo else '<i>none</i>'} · button: {v('ad_button')}\n"
        f"Support contact: {v('support')}\n"
        f"Maintenance: {E(s.maintenance) if s.maintenance else '<i>off</i>'}\n"
        f"Ad network: {'MGRAM connected ✅' if mgram.client else '<i>not connected</i> (set MGRAM_API_KEY)'}\n\n"
        "<code>/set price 100</code> · <code>/set days 30</code> · <code>/set yearly 600</code> (0 hides it)\n"
        "<code>/set limit 10</code> (0 = unlimited)\n"
        "<code>/set channels @one, @two</code> (private: <code>-100… https://t.me/+invite</code>)\n"
        "<code>/set ad Your text</code> · <code>/set ad_button Open | https://t.me/x</code>\n"
        "Send a <b>photo</b> with the caption <code>/ad Your text</code> for a picture ad; <code>/ad</code> previews it.\n"
        "<code>/set support @name</code> · <code>/set maintenance Back in 10 minutes</code>\n\n"
        "<code>off</code> removes a value · <code>/set NAME reset</code> goes back to the Render value."
    )


COMMANDS = (
    "<b>❓ Admin commands</b>\n\n"
    "<code>/admin</code> — this panel · <code>/dashboard</code> — web dashboard login\n"
    "<code>/user ID</code> — details of a user\n"
    "<code>/grant ID 30</code> — give 30 days of Premium · <code>/grant ID lifetime</code>\n"
    "<code>/revoke ID</code> — remove Premium\n"
    "<code>/refund CHARGE_ID</code> — refund a Stars payment\n"
    "<code>/ban ID</code> · <code>/unban ID</code>\n"
    "<code>/set NAME VALUE</code> — prices, limit, channels, ad, support, maintenance\n"
    "<code>/ad</code> — preview the ad · <code>/ad off</code> — remove it\n"
    "Photo with caption <code>/ad TEXT</code> — picture ad\n"
    "Reply to any message with <code>/broadcast</code> — send it to users\n\n"
    "Users find their ID with /myid."
)

SECTIONS = {"stats": section_stats, "users": section_users, "premium": section_premium,
            "sales": section_sales, "failures": section_failures, "settings": section_settings}


async def home() -> str:
    body = (await section_stats()).split("\n", 2)[2]
    return f"<b>🎛 Admin</b>\n\n{body}\n\nPick a section below."


@router.message(Command("admin", "stats"))
async def cmd_admin(message: Message) -> None:
    await message.answer(await home(), reply_markup=keyboard(), disable_web_page_preview=True)


@router.callback_query(F.data.startswith("adm:"))
async def on_section(cb: CallbackQuery, bot: Bot) -> None:
    section = cb.data.split(":", 1)[1]
    await cb.answer()
    if section == "web":
        await send_dashboard_link(bot, cb.from_user.id)
        return
    if section == "help":
        text = COMMANDS
    elif section == "sales":
        text = await section_sales(bot)
    elif section in SECTIONS:
        text = await SECTIONS[section]()
    else:
        text = await home()
    try:
        await cb.message.edit_text(text, reply_markup=keyboard(), disable_web_page_preview=True)
    except TelegramBadRequest as e:
        if "not modified" not in e.message:
            raise


async def send_dashboard_link(bot: Bot, uid: int) -> None:
    import web_admin
    url = web_admin.login_link(uid)
    if not url:
        await bot.send_message(uid, "The web dashboard needs a public URL: it runs on Render "
                               "automatically, or set <code>PUBLIC_URL</code> and <code>PORT</code>.")
        return
    await bot.send_message(
        uid, "🌐 <b>Web dashboard</b>\n\nThis one-time login link works for 10 minutes. "
        "Don't forward it.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Open dashboard", url=url)]]))


@router.message(Command("dashboard"))
async def cmd_dashboard(message: Message, bot: Bot) -> None:
    await send_dashboard_link(bot, message.from_user.id)


# ---- user / premium commands ------------------------------------------------

def _uid(args: str | None) -> int | None:
    a = (args or "").split()
    return int(a[0]) if a and a[0].lstrip("-").isdigit() else None


async def user_card(uid: int) -> str | None:
    u = await db.get_user(uid)
    if not u:
        return None
    if await billing.has_lifetime(uid):
        prem = "lifetime"
    else:
        until = await billing.premium_until(uid)
        prem = f"until {date(until)}" if until else "no"
    flags = " · 🚫 banned" if u["banned"] else ""
    flags += " · blocked the bot" if u["blocked_bot"] else ""
    first = f" ({E(u['first_name'])})" if u["first_name"] else ""
    return (f"<b>{name(uid, u['username'])}</b>{first}{flags}\n"
            f"First seen: {date_time(u['joined_at'])}\nLast seen: {date_time(u['last_seen'])}\n"
            f"Downloads: {u['downloads']} total, {await db.usage(uid, db.today())} today\n"
            f"Premium: {prem}")


@router.message(Command("user"))
async def cmd_user(message: Message, command: CommandObject) -> None:
    uid = _uid(command.args)
    if uid is None:
        await message.answer("Use <code>/user ID</code>.")
        return
    card = await user_card(uid)
    await message.answer(card or f"No user with ID <code>{uid}</code> has used the bot yet.")


@router.message(Command("grant"))
async def cmd_grant(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split()
    uid = _uid(command.args)
    if uid is None or len(parts) < 2:
        await message.answer("Use <code>/grant ID 30</code> or <code>/grant ID lifetime</code>.")
        return
    u = await db.get_user(uid)
    who = name(uid, u["username"] if u else None)
    if parts[1].lower() == "lifetime":
        await billing.grant_lifetime(uid)
        await message.answer(f"✅ {who} now has <b>lifetime Premium</b>.")
        return
    days = int(parts[1]) if parts[1].isdigit() else 0
    if not 1 <= days <= 3650:
        await message.answer("Days must be from 1 to 3650, or <code>lifetime</code>.")
        return
    until = await billing.grant_days(uid, days)
    await message.answer(f"ℹ️ {who} already has lifetime Premium." if until is None
                         else f"✅ {who} has Premium until <b>{date(until)}</b>.")


@router.message(Command("revoke"))
async def cmd_revoke(message: Message, command: CommandObject) -> None:
    uid = _uid(command.args)
    if uid is None:
        await message.answer("Use <code>/revoke ID</code>.")
        return
    await billing.revoke(uid)
    note = ("\nThey're in PREMIUM_USERS on Render, so they keep lifetime Premium until you remove them there."
            if uid in (await billing.current()).lifetime_users else "")
    await message.answer(f"✅ Premium removed from <code>{uid}</code>.{note}")


async def do_refund(bot: Bot, charge_id: str) -> str:
    p = await db.get_payment(charge_id)
    if not p:
        return "No payment with that charge ID."
    if p["refunded"]:
        return "That payment was already refunded."
    try:
        await bot.refund_star_payment(user_id=p["user_id"], telegram_payment_charge_id=charge_id)
    except TelegramAPIError as e:
        return f"Telegram refused the refund: {E(str(e))}"
    await billing.apply_refund(p["user_id"], charge_id)
    return f"✅ Refunded {p['amount']} Stars to <code>{p['user_id']}</code> and removed the days it bought."


@router.message(Command("refund"))
async def cmd_refund(message: Message, command: CommandObject, bot: Bot) -> None:
    charge = (command.args or "").strip()
    if not charge:
        await message.answer("Use <code>/refund CHARGE_ID</code>.")
        return
    await message.answer(await do_refund(bot, charge))


@router.message(Command("ban", "unban"))
async def cmd_ban(message: Message, command: CommandObject) -> None:
    uid = _uid(command.args)
    if uid is None:
        await message.answer(f"Usage: /{command.command} &lt;user_id&gt;")
        return
    ban = command.command == "ban"
    if await db.set_banned(uid, ban):
        await message.answer(f"{'🚫 Banned' if ban else '✅ Unbanned'} <code>{uid}</code>.")
    else:
        await message.answer("I haven't seen that user.")


# ---- settings & ads -----------------------------------------------------------

async def channel_warnings(bot: Bot, admin_id: int) -> str:
    out = ""
    for ch in (await billing.current()).channels:
        try:
            await bot.get_chat_member(ch.chat_id, admin_id)
        except TelegramAPIError:
            out += (f"\n⚠️ I can't see the members of {E(ch.chat_id)}: add me to the channel as an "
                    "admin, or users won't be asked to join it.")
    return out


@router.message(Command("set"))
async def cmd_set(message: Message, command: CommandObject, bot: Bot) -> None:
    parts = (command.args or "").split(None, 1)
    if len(parts) < 2 or parts[0].lower() not in billing.SETTINGS:
        await message.answer(await section_settings(), disable_web_page_preview=True)
        return
    key, value = parts[0].lower(), parts[1].strip()
    try:
        await billing.update_setting(key, None if value.lower() == "reset" else value)
    except billing.Invalid as e:
        await message.answer(f"⚠️ {E(str(e))}")
        return
    warn = await channel_warnings(bot, message.from_user.id) if key == "channels" else ""
    await message.answer(f"✅ Saved.{warn}\n\n{await section_settings()}", disable_web_page_preview=True)


@router.message(Command("ad"))
async def cmd_ad(message: Message, command: CommandObject, bot: Bot) -> None:
    if (command.args or "").strip().lower() == "off":
        for k in ("ad", "ad_photo", "ad_button"):
            await billing.update_setting(k, "off")
        await message.answer("✅ Ad removed.")
        return
    s = await billing.current()
    if not s.ad_text and not s.ad_photo:
        await message.answer("No ad is set. Send a photo with the caption <code>/ad Your text</code>, "
                             "or use <code>/set ad Your text</code>.")
        return
    await monetize.send_ad(bot, message.chat.id)


@router.message(F.photo, F.caption.regexp(r"^/ad(@\w+)?(\s|$)"))
async def on_ad_photo(message: Message, bot: Bot) -> None:
    text = message.caption.split(None, 1)
    try:
        await billing.update_setting("ad_photo", message.photo[-1].file_id)
        if len(text) > 1 and text[1].strip():
            await billing.update_setting("ad", text[1].strip())
    except billing.Invalid as e:
        await message.answer(f"⚠️ {E(str(e))}")
        return
    await message.answer("✅ Ad saved. This is what free users see after each download:")
    await monetize.send_ad(bot, message.chat.id)


# ---- broadcast (copy any message, with audience choice) ---------------------

_pending: dict[int, tuple[int, int]] = {}


@router.message(Command("broadcast"))
async def cmd_broadcast(message: Message) -> None:
    src = message.reply_to_message
    if not src:
        await message.answer("Reply to the message you want to send with /broadcast.\n"
                             "It is copied as-is (text, photo, video, buttons).")
        return
    if broadcast.running:
        await message.answer("A broadcast is already running.")
        return
    _pending[message.from_user.id] = (src.chat.id, src.message_id)
    counts = {a: len(await db.broadcast_targets(a)) for a in ("all", "free", "premium")}
    await message.answer(
        "Who should get it?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"Everyone ({counts['all']})", callback_data="bc:all")],
            [InlineKeyboardButton(text=f"Free users ({counts['free']})", callback_data="bc:free"),
             InlineKeyboardButton(text=f"Premium ({counts['premium']})", callback_data="bc:premium")],
            [InlineKeyboardButton(text="✖️ Cancel", callback_data="bc:no")],
        ]))


@router.callback_query(F.data.startswith("bc:"))
async def on_broadcast_choice(cb: CallbackQuery, bot: Bot) -> None:
    choice = cb.data.split(":", 1)[1]
    src = _pending.pop(cb.from_user.id, None)
    if choice == "no" or not src:
        await cb.answer("Cancelled" if src else "Nothing pending")
        await cb.message.edit_text("Broadcast cancelled.")
        return
    if broadcast.running:
        await cb.answer("Already running", show_alert=True)
        return
    await cb.answer()
    status = cb.message
    await status.edit_text("📣 Broadcasting…")

    async def progress(b: Broadcast) -> None:
        try:
            await status.edit_text(f"📣 Broadcasting… {b.done}/{b.total}")
        except TelegramBadRequest:
            pass

    async def run() -> None:
        try:
            r = await run_broadcast(bot, choice, lambda uid: bot.copy_message(uid, *src), progress)
            await status.edit_text(f"📣 Broadcast done.\n✅ Delivered: {r['ok']}\n"
                                   f"🚫 Blocked the bot: {r['blocked']}\n⚠️ Failed: {r['failed']}")
        except Exception:
            log.exception("broadcast crashed")

    asyncio.create_task(run())
