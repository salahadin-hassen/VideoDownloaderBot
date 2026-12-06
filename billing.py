"""Free limits, Premium paid with Telegram Stars, sponsor channels, ads, and the
settings the admin can change at runtime.

Ported from the Stickerify bot. Settings come from the environment and can be
overridden by the admin (Telegram /set or the web dashboard); overrides live in
the database and are re-read every 30 seconds.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field, replace

import db

log = logging.getLogger("billing")

STARS = "XTR"
YEAR_DAYS = 365
MAX_CHANNELS = 5
RELOAD_EVERY = 30

PLANS = {"premium": "month", "premium_year": "year"}  # invoice payload -> plan


# ---- settings ------------------------------------------------------------

@dataclass(frozen=True)
class Channel:
    """A channel users must join: '@name', or '-100… https://t.me/+invite' if private."""
    chat_id: str
    link: str

    def __str__(self) -> str:
        return self.chat_id if self.chat_id.startswith("@") else f"{self.chat_id} {self.link}"


@dataclass(frozen=True)
class AdButton:
    text: str
    url: str

    def __str__(self) -> str:
        return f"{self.text} | {self.url}"


@dataclass(frozen=True)
class Settings:
    free_daily_limit: int = 10            # downloads/day for free users, 0 = unlimited
    price_stars: int = 100                # Premium price for `premium_days`
    premium_days: int = 30
    yearly_price_stars: int = 600         # 0 = no yearly plan
    ad_text: str | None = None            # sponsored message after each free download
    ad_photo: str | None = None           # URL or Telegram file_id
    ad_button: AdButton | None = None
    channels: tuple[Channel, ...] = ()    # must be joined by free users
    support: str = "@Sahelyon"            # who to contact about payments
    maintenance: str | None = None        # message shown to non-admins; None = bot is open
    lifetime_users: frozenset[int] = field(default_factory=frozenset)  # PREMIUM_USERS env


class Invalid(ValueError):
    pass


def _off(v: str | None) -> bool:
    return v is not None and v.strip().lower() == "off"


def _number(v: str, lo: int, hi: int) -> str:
    try:
        n = int(v.strip())
    except ValueError:
        raise Invalid("Use a whole number.") from None
    if not lo <= n <= hi:
        raise Invalid(f"Use a number from {lo} to {hi}.")
    return str(n)


def parse_channels(value: str) -> tuple[Channel, ...]:
    entries = [e.strip() for e in re.split(r"[,\n]+", value) if e.strip()]
    if not 1 <= len(entries) <= MAX_CHANNELS:
        raise Invalid(f"List from 1 to {MAX_CHANNELS} channels, separated by commas.")
    out = []
    for e in entries:
        parts = e.split()
        if len(parts) == 1 and re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,31}", parts[0]):
            out.append(Channel(parts[0], f"https://t.me/{parts[0][1:]}"))
        elif (len(parts) == 2 and re.fullmatch(r"-100\d{5,20}", parts[0])
              and re.fullmatch(r"https://t\.me/\S+", parts[1])):
            out.append(Channel(parts[0], parts[1]))
        else:
            raise Invalid("Write public channels as @name, and private ones as -100… "
                          f"followed by the invite link: {e}")
    return tuple(out)


def parse_button(value: str) -> AdButton:
    text, _, url = value.partition("|")
    text, url = text.strip(), url.strip()
    if not text or len(text) > 64 or not re.fullmatch(r"(https?|tg)://\S+", url, re.I):
        raise Invalid("Write the button as: Text | https://link")
    return AdButton(text, url)


# name -> (description, validator returning the normalized string)
SETTINGS: dict[str, tuple[str, object]] = {
    "price": ("Premium price in Stars", lambda v: _number(v, 1, 100_000)),
    "days": ("Days one Premium payment buys", lambda v: _number(v, 1, 3650)),
    "yearly": ("Yearly Premium price in Stars (0 hides it)", lambda v: _number(v, 0, 1_000_000)),
    "limit": ("Free downloads per day (0 = unlimited)", lambda v: _number(v, 0, 10_000)),
    "ad": ("Sponsored message text", None),
    "ad_photo": ("Sponsored message picture (URL or file_id)", None),
    "ad_button": ("Sponsored message button: Text | https://link", lambda v: str(parse_button(v))),
    "channels": ("Channels free users must join", lambda v: ", ".join(str(c) for c in parse_channels(v))),
    "support": ("Contact for payment problems", None),
    "maintenance": ("Maintenance message (off = bot open)", None),
}


def validate(name: str, value: str) -> str:
    if name not in SETTINGS:
        raise Invalid(f"Unknown setting. Use one of: {', '.join(SETTINGS)}")
    v = value.strip()
    if _off(v) and name not in ("price", "days", "yearly", "limit", "support"):
        return "off"
    check = SETTINGS[name][1]
    if check:
        return check(v)
    if not v or len(v) > 1000:
        raise Invalid("Use between 1 and 1000 characters.")
    return v


def _ids(value: str) -> frozenset[int]:
    return frozenset(int(x) for x in re.split(r"[,\s]+", value or "") if x.isdigit())


def env_settings() -> Settings:
    import os

    def env(name: str) -> str | None:
        v = os.getenv(name, "").strip()
        return v or None

    def num(name: str, default: int) -> int:
        try:
            return int(env(name) or default)
        except ValueError:
            return default

    button = env("AD_BUTTON")
    channels = env("SPONSOR_CHANNELS")
    try:
        button_v = parse_button(button) if button else None
    except Invalid:
        button_v = None
    try:
        channels_v = parse_channels(channels) if channels else ()
    except Invalid:
        channels_v = ()
    return Settings(
        free_daily_limit=num("FREE_DAILY_LIMIT", 10),
        price_stars=num("PREMIUM_PRICE_STARS", 100),
        premium_days=num("PREMIUM_DAYS", 30),
        yearly_price_stars=num("PREMIUM_YEAR_PRICE_STARS", 600),
        ad_text=env("AD_TEXT"),
        ad_photo=env("AD_PHOTO"),
        ad_button=button_v,
        channels=channels_v,
        support=env("SUPPORT_CONTACT") or "@Sahelyon",
        maintenance=None,
        lifetime_users=_ids(env("PREMIUM_USERS") or ""),
    )


def apply(base: Settings, o: dict[str, str]) -> Settings:
    def text(key: str, fallback: str | None) -> str | None:
        v = o.get(key, fallback)
        return None if v is None or _off(v) else v

    s = base
    if "price" in o:
        s = replace(s, price_stars=int(o["price"]))
    if "days" in o:
        s = replace(s, premium_days=int(o["days"]))
    if "yearly" in o:
        s = replace(s, yearly_price_stars=int(o["yearly"]))
    if "limit" in o:
        s = replace(s, free_daily_limit=int(o["limit"]))
    if "ad_button" in o:
        s = replace(s, ad_button=None if _off(o["ad_button"]) else parse_button(o["ad_button"]))
    if "channels" in o:
        s = replace(s, channels=() if _off(o["channels"]) else parse_channels(o["channels"]))
    return replace(
        s,
        ad_text=text("ad", base.ad_text),
        ad_photo=text("ad_photo", base.ad_photo),
        support=o.get("support", base.support),
        maintenance=text("maintenance", base.maintenance),
    )


_base = env_settings()
_current = _base
_loaded_at = 0.0


async def current() -> Settings:
    """Settings with admin overrides; re-read from the database every 30 s."""
    global _current, _loaded_at
    if time.time() - _loaded_at > RELOAD_EVERY:
        _loaded_at = time.time()
        try:
            _current = apply(_base, await db.settings())
        except Exception:
            pass  # keep the last good settings if the DB is unreachable or a value is bad
    return _current


async def update_setting(name: str, value: str | None) -> Settings:
    """value None = back to the environment's value."""
    global _current, _loaded_at
    await db.save_setting(name, None if value is None else validate(name, value))
    _current = apply(_base, await db.settings())
    _loaded_at = time.time()
    return _current


def setting_value(s: Settings, name: str) -> str:
    return {
        "price": str(s.price_stars), "days": str(s.premium_days),
        "yearly": str(s.yearly_price_stars), "limit": str(s.free_daily_limit),
        "ad": s.ad_text or "", "ad_photo": s.ad_photo or "",
        "ad_button": str(s.ad_button) if s.ad_button else "",
        "channels": ", ".join(str(c) for c in s.channels),
        "support": s.support, "maintenance": s.maintenance or "",
    }[name]


# ---- plans -------------------------------------------------------------

def plan_days(s: Settings, plan: str) -> int:
    return YEAR_DAYS if plan == "year" else s.premium_days


def plan_price(s: Settings, plan: str) -> int:
    return s.yearly_price_stars if plan == "year" else s.price_stars


def plan_payload(plan: str) -> str:
    return "premium_year" if plan == "year" else "premium"


def plans(s: Settings) -> list[str]:
    return ["month", "year"] if s.yearly_price_stars > 0 else ["month"]


def price_summary(s: Settings) -> str:
    month = f"{s.price_stars} ⭐/" + ("mo" if s.premium_days == 30 else f"{s.premium_days}d")
    return f"{month} · {s.yearly_price_stars} ⭐/yr" if s.yearly_price_stars > 0 else month


# ---- premium state -----------------------------------------------------

async def has_lifetime(uid: int) -> bool:
    s = await current()
    if uid in s.lifetime_users:
        return True
    g = await db.get_premium(uid)
    return bool(g) and g["until"] is None


async def is_premium(uid: int) -> bool:
    s = await current()
    if uid in s.lifetime_users:
        return True
    g = await db.get_premium(uid)
    return bool(g) and (g["until"] is None or g["until"] > time.time())


async def premium_until(uid: int) -> int | None:
    """End of time-limited Premium, or None (no Premium, or lifetime)."""
    g = await db.get_premium(uid)
    if g and g["until"] and g["until"] > time.time():
        return int(g["until"])
    return None


async def _extend(uid: int, days: int, start_from: int, source: str) -> int | None:
    g = await db.get_premium(uid)
    if g and g["until"] is None:
        return None  # lifetime already
    start = max(start_from, int(g["until"])) if g and g["until"] else start_from
    until = start + days * 86400
    await db.save_premium(uid, until, source)
    return until


async def grant_from_payment(uid: int, payload: str, charge_id: str, amount: int,
                             paid_at: int) -> int | None:
    """Idempotent: a charge already recorded changes nothing. Returns new expiry or None."""
    s = await current()
    plan = PLANS.get(payload, "month")
    days = plan_days(s, plan)
    if not await db.save_payment(charge_id, uid, amount, days, plan, paid_at):
        return await premium_until(uid)
    return await _extend(uid, days, paid_at, "payment")


async def grant_days(uid: int, days: int) -> int | None:
    return await _extend(uid, days, int(time.time()), "admin")


async def grant_lifetime(uid: int) -> None:
    await db.save_premium(uid, None, "admin")


async def revoke(uid: int) -> None:
    await db.delete_premium(uid)


async def apply_refund(uid: int, charge_id: str) -> bool:
    """Removes the days a refunded payment bought. False if unknown / already refunded."""
    p = await db.refund_payment(charge_id)
    if not p:
        return False
    g = await db.get_premium(uid)
    if g and g["until"]:
        await db.save_premium(uid, int(g["until"]) - int(p["days"]) * 86400, g["source"])
    return True


# ---- free limit --------------------------------------------------------

async def can_download(uid: int) -> bool:
    s = await current()
    if s.free_daily_limit <= 0 or await is_premium(uid):
        return True
    return await db.usage(uid, db.today()) < s.free_daily_limit


async def remaining_today(uid: int) -> int:
    s = await current()
    return max(0, s.free_daily_limit - await db.usage(uid, db.today()))


async def record_download(uid: int) -> None:
    await db.add_usage(uid, db.today())


# ---- restore from Telegram (payments made while offline / DB reset) ----

async def restore(bot) -> int:
    """Replays the bot's Star transactions into the database. Returns payments added."""
    from aiogram.types import TransactionPartnerUser

    txs, offset = [], 0
    while True:
        page = await bot.get_star_transactions(offset=offset, limit=100)
        txs += page.transactions
        if len(page.transactions) < 100:
            break
        offset += 100

    refunded = {t.id: t.receiver.user.id for t in txs
                if isinstance(t.receiver, TransactionPartnerUser)}
    added = 0
    for t in sorted(txs, key=lambda t: t.date):
        src = t.source
        if not isinstance(src, TransactionPartnerUser) or src.invoice_payload not in PLANS:
            continue
        uid = src.user.id
        paid_at = int(t.date.timestamp()) if hasattr(t.date, "timestamp") else int(t.date)
        s = await current()
        plan = PLANS[src.invoice_payload]
        days = plan_days(s, plan)
        if await db.save_payment(t.id, uid, t.amount, days, plan, paid_at):
            added += 1
            if t.id in refunded:
                await db.refund_payment(t.id)
            else:
                await _extend(uid, days, paid_at, "payment")
    for charge_id, uid in refunded.items():
        await apply_refund(uid, charge_id)
    return added


# ---- the bot's own Stars balance ------------------------------------------

WITHDRAW_HELP = ("Stars go straight to the bot's balance; no payment account or token is needed. "
                 "To cash out: @BotFather → /mybots → this bot → Balance → Withdraw. It pays out in "
                 "TON through Fragment (fragment.com) and needs two-step verification on your account. "
                 "Stars can be withdrawn 21 days after each payment, from 1,000 Stars. "
                 "You can also spend them on Telegram Ads.")

_balance: tuple[float, int | None] = (0.0, None)


async def star_balance(bot) -> int | None:
    """Stars the bot holds right now (refreshed at most once a minute), or None if Telegram won't say."""
    global _balance
    if time.time() - _balance[0] < 60:
        return _balance[1]
    try:
        amount = (await bot.get_my_star_balance()).amount
    except Exception as e:
        log.warning("couldn't read the Stars balance: %s", e)
        amount = None
    _balance = (time.time(), amount)
    return amount
