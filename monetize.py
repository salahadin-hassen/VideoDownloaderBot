"""User-facing monetization, ported from Stickerify: Premium with Telegram Stars,
the free daily limit, the "join our channels" gate, and sponsored messages."""
from __future__ import annotations

import html
import logging
import time
from typing import Awaitable, Callable

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)

import billing
import mgram

log = logging.getLogger("monetize")
router = Router(name="monetize")

# Set by bot.py: re-runs a held link after the user passes the channel gate.
resume: Callable[[Message, Bot, list[str]], Awaitable[None]] | None = None


def fmt_date(ts: int | float) -> str:
    return time.strftime("%-d %b %Y", time.gmtime(ts))


# ---- texts ---------------------------------------------------------------

LIMIT_REACHED = ("You've used all your <b>{n} free downloads</b> for today. Come back tomorrow, "
                 "or get <b>Premium</b> for unlimited downloads with no ads.")
FREE_FOOTER = "Free downloads left today: <b>{n}</b>. Unlimited and no ads: /premium"
PREMIUM_STATUS = "You have <b>Premium</b> until <b>{d}</b>. Buying again adds more days to it."
PREMIUM_LIFETIME = "You have <b>lifetime Premium</b>: unlimited downloads and no ads. Enjoy!"
PREMIUM_ACTIVATED = ("Thank you for your support! <b>Premium</b> is active until <b>{d}</b>: "
                     "unlimited downloads, no ads and no channels to join.")
PREMIUM_REFUNDED = "Your payment was refunded and the Premium days it bought were removed."
PAY_SUPPORT = ("For problems with a payment or to ask for a refund, contact {c} and include "
               "the date of the payment.\n\nRefunds are issued in Telegram Stars to the account that paid.")
TERMS = (
    "<b>Terms of service</b>\n\n"
    "• Premium is a one-time payment in Telegram Stars, monthly or yearly, that unlocks unlimited "
    "downloads, removes ads and skips joining channels for the period shown at purchase. "
    "It does not renew automatically.\n"
    "• Free users have a daily download limit, see sponsored messages, and must stay in our "
    "channel(s) to download.\n"
    "• Only download content you have the right to use. Respect creators and copyright.\n"
    "• The service is provided as is and may change or stop at any time. For payment issues use /paysupport."
)


# ---- channel gate state (memory; after a restart users are simply checked again) --

# Joining is mandatory for free users: membership is checked again on every download,
# so leaving the channel brings the gate back. A confirmed join is trusted this long.
VERIFIED_FOR = 10 * 60
# How often admins are reminded when the bot can't see a channel's members.
UNCHECKABLE_ALERT_EVERY = 6 * 3600
_pending: dict[int, tuple[Message, list[str]]] = {}
_verified: dict[int, float] = {}
_alerted: dict[str, float] = {}
gate_shown = 0
gate_passed = 0


def _kb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _alert_uncheckable(bot: Bot, chat_id: str, error: str) -> None:
    """The gate can't be enforced for this channel: tell the admins, at most every few hours."""
    if time.time() - _alerted.get(chat_id, 0) < UNCHECKABLE_ALERT_EVERY:
        return
    _alerted[chat_id] = time.time()
    from config import ADMIN_IDS
    text = (f"⚠️ I can't check who joined {html.escape(chat_id)} ({html.escape(error)}), so free "
            "users are NOT being made to join it.\n\nOpen the channel → Administrators → Add Admin → "
            "pick this bot. No permissions are needed. It starts working right away.")
    for admin in ADMIN_IDS:
        try:
            await bot.send_message(admin, text)
        except TelegramAPIError:
            pass


async def _is_member(bot: Bot, chat_id: str, uid: int) -> bool | None:
    """True/False, or None if the bot can't check (not an admin of the channel)."""
    try:
        m = await bot.get_chat_member(chat_id, uid)
    except TelegramAPIError as e:
        log.warning("can't check membership of %s (%s): make the bot an admin there", chat_id, e)
        await _alert_uncheckable(bot, chat_id, str(e).removeprefix("Telegram server says - "))
        return None
    if m.status in ("creator", "administrator", "member"):
        return True
    return m.status == "restricted" and bool(getattr(m, "is_member", False))


async def missing_channels(bot: Bot, uid: int) -> list[billing.Channel]:
    s = await billing.current()
    out = []
    for ch in s.channels:
        if await _is_member(bot, ch.chat_id, uid) is False:
            out.append(ch)
    return out


async def passes_gate(bot: Bot, message: Message, urls: list[str]) -> bool:
    """True if the user may download now; otherwise holds the links and shows the gate."""
    global gate_shown
    user = message.from_user
    s = await billing.current()
    if not s.channels and not mgram.client:
        return True
    if await billing.is_premium(user.id) or time.time() - _verified.get(user.id, 0) < VERIFIED_FOR:
        return True

    missing = await missing_channels(bot, user.id)
    tasks = await mgram.client.tasks(user) if mgram.client else mgram.NONE
    if not missing and tasks.skip:
        _verified[user.id] = time.time()
        return True

    if len(_pending) > 10_000:
        _pending.clear()
    _pending[user.id] = (message, urls)
    gate_shown += 1

    links = [("📢 Join Channel", ch.link) for ch in missing]
    links += [(f"📢 Join Channel · {t.button_text}", t.link) for t in tasks.tasks]
    text = "🔒 <b>Your download is almost ready!</b>\n\n"
    text += "".join(f"{i}. Tap <b>Join Channel</b>, join, then come back here.\n\n"
                    for i in range(1, len(links) + 1))
    text += "Then tap ✅ <b>Check &amp; Continue</b> to get your video."
    rows = [[InlineKeyboardButton(text=f"{i}. {t}", url=u)] for i, (t, u) in enumerate(links, 1)]
    rows.append([InlineKeyboardButton(text="✅ Check & Continue", callback_data="gate:check")])
    rows.append([InlineKeyboardButton(text=f"💎 Skip this · {billing.price_summary(s)}",
                                      callback_data="gate:premium")])
    await message.reply(text, reply_markup=_kb(rows), disable_web_page_preview=True)
    return False


@router.callback_query(F.data == "gate:check")
async def on_gate_check(cb: CallbackQuery, bot: Bot) -> None:
    global gate_passed
    uid = cb.from_user.id
    missing = await missing_channels(bot, uid)
    tasks = await mgram.client.check(cb.from_user) if mgram.client else mgram.NONE
    left = len(missing) + len(tasks.tasks)
    if left:
        await cb.answer(f"Join {'the channel' if left == 1 else f'all {left} channels'} first, "
                        "then tap Check & Continue again.", show_alert=True)
        return
    await cb.answer()
    _verified[uid] = time.time()
    gate_passed += 1
    held = _pending.pop(uid, None)
    if cb.message:
        try:
            await cb.message.edit_text("✅ Thanks for joining! " +
                                       ("Downloading now…" if held else "Send me the link again."))
        except TelegramBadRequest:
            pass
    if held and resume:
        await resume(held[0], bot, held[1])


@router.callback_query(F.data == "gate:premium")
async def on_gate_premium(cb: CallbackQuery, bot: Bot) -> None:
    await cb.answer()
    if cb.message:
        await send_offer(bot, cb.message.chat.id)


# ---- after each download: ad network, own ad, or remaining-count footer --

async def after_download(bot: Bot, message: Message) -> None:
    user = message.from_user
    await billing.record_download(user.id)
    if await billing.is_premium(user.id):
        return
    if mgram.client and await mgram.client.show_reply_ad(user, message.message_id):
        return
    s = await billing.current()
    if s.ad_text or s.ad_photo:
        await send_ad(bot, message.chat.id)
    elif s.free_daily_limit > 0:
        await message.reply(FREE_FOOTER.format(n=await billing.remaining_today(user.id)),
                            disable_notification=True)


async def send_ad(bot: Bot, chat_id: int) -> None:
    s = await billing.current()
    rows = []
    if s.ad_button:
        rows.append([InlineKeyboardButton(text=s.ad_button.text, url=s.ad_button.url)])
    rows.append([InlineKeyboardButton(text="💎 Remove ads", callback_data="gate:premium")])
    text = "<i>Sponsored</i>" + (f"\n\n{html.escape(s.ad_text)}" if s.ad_text else "")
    try:
        if s.ad_photo:
            await bot.send_photo(chat_id, s.ad_photo, caption=text, reply_markup=_kb(rows),
                                 disable_notification=True)
        else:
            await bot.send_message(chat_id, text, reply_markup=_kb(rows),
                                   disable_notification=True, disable_web_page_preview=True)
    except TelegramAPIError as e:
        log.warning("couldn't send the sponsored message: %s", e)


# ---- Premium purchase ----------------------------------------------------

async def send_offer(bot: Bot, chat_id: int) -> None:
    s = await billing.current()
    available = billing.plans(s)
    if len(available) == 1:
        await send_invoice(bot, chat_id, "month")
        return
    per_year = 12 if s.premium_days == 30 else billing.YEAR_DAYS / s.premium_days
    saving = round(100 * (1 - s.yearly_price_stars / (s.price_stars * per_year)))
    month_label = (f"⭐ {'1 month' if s.premium_days == 30 else f'{s.premium_days} days'}"
                   f" · {s.price_stars} Stars")
    year_label = f"⭐ 1 year · {s.yearly_price_stars} Stars" + (f" (save {saving}%)" if saving >= 5 else "")
    await bot.send_message(
        chat_id,
        "💎 <b>Premium</b>: unlimited downloads, no ads and no channels to join.\n\nPick a plan:",
        reply_markup=_kb([[InlineKeyboardButton(text=month_label, callback_data="buy:month")],
                          [InlineKeyboardButton(text=year_label, callback_data="buy:year")]]),
    )


async def send_invoice(bot: Bot, chat_id: int, plan: str) -> None:
    s = await billing.current()
    period = "1 year" if plan == "year" else f"{billing.plan_days(s, plan)} days"
    title = f"Premium · {period}"
    await bot.send_invoice(
        chat_id=chat_id, title=title,
        description=(f"Unlimited downloads, no ads and no channels to join for {period}. "
                     "One-time payment, it does not renew automatically."),
        payload=billing.plan_payload(plan), currency=billing.STARS,
        prices=[LabeledPrice(label=title, amount=billing.plan_price(s, plan))],
    )


@router.message(Command("premium"))
async def cmd_premium(message: Message, bot: Bot) -> None:
    uid = message.from_user.id
    if await billing.has_lifetime(uid):
        await message.answer(PREMIUM_LIFETIME)
        return
    until = await billing.premium_until(uid)
    if until:
        await message.answer(PREMIUM_STATUS.format(d=fmt_date(until)))
    await send_offer(bot, message.chat.id)


@router.callback_query(F.data.startswith("buy:"))
async def on_buy(cb: CallbackQuery, bot: Bot) -> None:
    await cb.answer()
    plan = cb.data.split(":", 1)[1]
    s = await billing.current()
    if plan in billing.plans(s) and cb.message:
        await send_invoice(bot, cb.message.chat.id, plan)


@router.pre_checkout_query()
async def on_pre_checkout(q: PreCheckoutQuery) -> None:
    """Accept only if the plan still exists at the price shown on the invoice."""
    s = await billing.current()
    plan = billing.PLANS.get(q.invoice_payload)
    ok = (plan in billing.plans(s) and q.currency == billing.STARS
          and q.total_amount == billing.plan_price(s, plan))
    if ok:
        await q.answer(ok=True)
    else:
        await q.answer(ok=False, error_message="This offer has changed, please send /premium again.")


@router.message(F.successful_payment)
async def on_paid(message: Message) -> None:
    p = message.successful_payment
    uid = message.from_user.id
    until = await billing.grant_from_payment(
        uid, p.invoice_payload, p.telegram_payment_charge_id, p.total_amount, int(time.time()))
    log.info("payment of %s Stars from %s", p.total_amount, uid)
    await message.answer(PREMIUM_LIFETIME if until is None and await billing.has_lifetime(uid)
                         else PREMIUM_ACTIVATED.format(d=fmt_date(until or time.time())))


@router.message(F.refunded_payment)
async def on_refunded(message: Message) -> None:
    r = message.refunded_payment
    await billing.apply_refund(message.from_user.id, r.telegram_payment_charge_id)
    await message.answer(PREMIUM_REFUNDED)


@router.message(Command("myid"))
async def cmd_myid(message: Message) -> None:
    await message.answer(f"Your Telegram ID is <code>{message.from_user.id}</code>")


@router.message(Command("paysupport"))
async def cmd_paysupport(message: Message) -> None:
    s = await billing.current()
    await message.answer(PAY_SUPPORT.format(c=html.escape(s.support)))


@router.message(Command("terms"))
async def cmd_terms(message: Message) -> None:
    await message.answer(TERMS)


async def limit_reached(bot: Bot, message: Message) -> None:
    s = await billing.current()
    await message.reply(LIMIT_REACHED.format(n=s.free_daily_limit))
    await send_offer(bot, message.chat.id)
