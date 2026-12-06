"""Web admin dashboard, served by the bot's own web server at /admin.

Login: an admin sends /dashboard (or taps 🌐 in /admin) and gets a one-time link
valid for 10 minutes. It sets a signed session cookie for 7 days. No passwords.
Pages are server-rendered HTML with inline SVG charts and no JavaScript, so the
Content-Security-Policy forbids scripts entirely.
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import html
import io
import secrets
import shutil
import sys
import time
from urllib.parse import urlencode

from aiohttp import web

import admin
import billing
import config
import db
import mgram
import monetize

E = html.escape
STARTED = time.time()
SESSION_DAYS = 7
PAGE = 50
COOKIE = "dl_admin"

_secret = hashlib.sha256(("dashboard:" + config.BOT_TOKEN).encode()).digest()
_tokens: dict[str, tuple[int, float]] = {}
_bot = None
_jobs = None
_username = ""


# ---- auth -----------------------------------------------------------------

def login_link(uid: int) -> str | None:
    if not config.PUBLIC_URL or uid not in config.ADMIN_IDS:
        return None
    now = time.time()
    for t, (_, exp) in list(_tokens.items()):
        if exp < now:
            _tokens.pop(t, None)
    token = secrets.token_urlsafe(32)
    _tokens[token] = (uid, now + 600)
    return f"{config.PUBLIC_URL}/admin/login?t={token}"


def _sign(msg: str) -> str:
    return hmac.new(_secret, msg.encode(), hashlib.sha256).hexdigest()


def _session_value(uid: int) -> str:
    exp = int(time.time()) + SESSION_DAYS * 86400
    return f"{uid}.{exp}.{_sign(f'{uid}.{exp}')}"


def _session_uid(request: web.Request) -> int | None:
    raw = request.cookies.get(COOKIE, "")
    try:
        uid_s, exp_s, sig = raw.split(".")
        uid, exp = int(uid_s), int(exp_s)
    except ValueError:
        return None
    if not hmac.compare_digest(sig, _sign(f"{uid}.{exp}")) or exp < time.time():
        return None
    return uid if uid in config.ADMIN_IDS else None


def _csrf(request: web.Request) -> str:
    return _sign("csrf:" + request.cookies.get(COOKIE, ""))[:32]


SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data: https:; "
                                "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
}


@web.middleware
async def guard(request: web.Request, handler):
    if not request.path.startswith("/admin"):
        return await handler(request)
    if request.path not in ("/admin/login", "/admin/signed-out"):
        uid = _session_uid(request)
        if uid is None:
            resp = web.Response(text=_signin_page(), content_type="text/html", status=401)
            resp.headers.update(SECURITY_HEADERS)
            return resp
        request["admin_id"] = uid
        if request.method == "POST":
            form = await request.post()
            if not hmac.compare_digest(str(form.get("csrf", "")), _csrf(request)):
                raise web.HTTPForbidden(text="Form expired. Go back, reload, and try again.")
            request["form"] = form
    resp = await handler(request)
    resp.headers.update(SECURITY_HEADERS)
    return resp


async def login(request: web.Request) -> web.Response:
    entry = _tokens.pop(request.query.get("t", ""), None)
    if not entry or entry[1] < time.time() or entry[0] not in config.ADMIN_IDS:
        return web.Response(text=_signin_page("That link has expired or was already used."),
                            content_type="text/html", status=401)
    resp = web.HTTPFound("/admin")
    resp.set_cookie(COOKIE, _session_value(entry[0]), max_age=SESSION_DAYS * 86400, httponly=True,
                    secure=request.url.scheme == "https" or request.headers.get("X-Forwarded-Proto") == "https",
                    samesite="Lax", path="/admin")
    raise resp


async def logout(request: web.Request) -> web.Response:
    resp = web.HTTPFound("/admin/signed-out")
    resp.del_cookie(COOKIE, path="/admin")
    raise resp


async def signed_out(_request: web.Request) -> web.Response:
    return web.Response(text=_signin_page("Signed out."), content_type="text/html")


def _signin_page(note: str = "") -> str:
    return _shell("Sign in", f"""
<main class="signin">
  <h1>Dashboard</h1>
  {f'<p class="note">{E(note)}</p>' if note else ''}
  <p>Open your bot in Telegram and send <code>/dashboard</code>. You'll get a one-time sign-in link.</p>
</main>""", nav=False)


# ---- formatting -------------------------------------------------------------

def dt(ts) -> str:
    return time.strftime("%-d %b %Y, %H:%M", time.gmtime(ts)) if ts else "—"


def d(ts) -> str:
    return time.strftime("%-d %b %Y", time.gmtime(ts)) if ts else "—"


def num(n) -> str:
    return f"{int(n):,}".replace(",", " ")


def ago(ts) -> str:
    s = int(time.time() - ts)
    for unit, sec in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= sec:
            return f"{s // sec}{unit} ago"
    return "just now"


def tag(text: str, kind: str = "") -> str:
    return f'<span class="tag {kind}">{E(text)}</span>'


def who(uid, username) -> str:
    label = f"@{E(username)}" if username else str(uid)
    return f'<a href="/admin/user/{int(uid)}">{label}</a>'


def pager(p: int, pages: int | None, label: str, href) -> str:
    """href(page) -> url. pages None = unknown total (show Older while the page was full)."""
    newer = f'<a href="{href(p - 1)}">← Newer</a>' if p > 1 else ""
    older = f'<a href="{href(p + 1)}">Older →</a>' if (pages is None or p < pages) else ""
    return f'<div class="pager">{newer}<span>{label}</span>{older}</div>'


def csrf_field(request) -> str:
    return f'<input type="hidden" name="csrf" value="{_csrf(request)}">'


def qs(**kw) -> str:
    return "?" + urlencode({k: v for k, v in kw.items() if v not in (None, "", 0)})


# ---- page shell -------------------------------------------------------------

CSS = """
:root{color-scheme:light;--bg:#f6f5f1;--surface:#ffffff;--ink:#191919;--ink-2:#5f5f5f;--ink-3:#8a8a8a;
--rule:#e2e0da;--rule-2:#ecebe6;--accent:#1b64be;--series-1:#257de0;--series-2:#f47230;--bad:#c62f30;--good:#007a14;
--warn-bg:#fff4d6;--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#121212;--surface:#191919;--ink:#efefef;--ink-2:#a8a8a8;
--ink-3:#7c7c7c;--rule:#2c2c2c;--rule-2:#232323;--accent:#6aabf1;--series-1:#338ced;--series-2:#e76624;--bad:#eb6263;
--good:#0aac23;--warn-bg:#3a3010}}
*{box-sizing:border-box}html{background:var(--bg)}
body{margin:0;color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
font-variant-numeric:tabular-nums}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
header{display:flex;align-items:baseline;gap:28px;padding:18px 32px;border-bottom:1px solid var(--rule);background:var(--surface);
position:sticky;top:0;z-index:2;flex-wrap:wrap}
header .brand{font-weight:700;letter-spacing:-.01em}header .brand small{color:var(--ink-3);font-weight:400;margin-left:6px}
header nav{display:flex;gap:18px;flex-wrap:wrap}header nav a{color:var(--ink-2);font-size:14px}
header nav a.on{color:var(--ink);font-weight:600;border-bottom:2px solid var(--ink);padding-bottom:4px}
header form{margin-left:auto}
main{max-width:1180px;margin:0 auto;padding:28px 32px 80px}
h1{font-size:28px;letter-spacing:-.02em;margin:0 0 4px}h2{font-size:13px;text-transform:uppercase;letter-spacing:.08em;
color:var(--ink-2);margin:40px 0 12px;font-weight:600}
.sub{color:var(--ink-2);margin:0 0 24px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));border-top:1px solid var(--ink);
border-bottom:1px solid var(--rule)}
.kpi{padding:16px 18px 18px 0;border-right:1px solid var(--rule-2)}.kpi:last-child{border-right:0}
.kpi .v{font-size:30px;font-weight:650;letter-spacing:-.02em;line-height:1.1}
.kpi .l{color:var(--ink-2);font-size:13px;margin-top:4px}.kpi .x{color:var(--ink-3);font-size:12px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:40px}@media(max-width:860px){.grid2{grid-template-columns:1fr}}
.chart{background:var(--surface);border-top:1px solid var(--rule);padding:14px 0 6px}
.chart h3{font-size:15px;margin:0 14px 2px}.chart .cap{color:var(--ink-2);font-size:13px;margin:0 14px 8px}
.legend{display:flex;gap:16px;font-size:13px;color:var(--ink-2);margin:0 14px 6px}
.sw{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px;vertical-align:-1px}
svg text{fill:var(--ink-3);font-size:11px;font-family:inherit}
svg .grid{stroke:var(--rule);stroke-width:1}svg .base{stroke:var(--ink-3);stroke-width:1}
svg .hit{fill:transparent}svg .hit:hover{fill:var(--rule-2)}
details{margin:2px 14px 8px;font-size:13px;color:var(--ink-2)}details table{margin-top:8px}
.bars{display:grid;grid-template-columns:minmax(90px,max-content) 1fr 64px;gap:8px 12px;align-items:center;font-size:14px}
.bars .track{height:10px}.bars .fill{height:10px;background:var(--series-1);border-radius:0 3px 3px 0;min-width:2px}
.bars .n{text-align:right;color:var(--ink-2)}
table{width:100%;border-collapse:collapse;font-size:14px}
th{text-align:left;font-weight:600;color:var(--ink-2);font-size:12px;text-transform:uppercase;letter-spacing:.06em;
border-bottom:1px solid var(--ink);padding:8px 10px 8px 0}
td{border-bottom:1px solid var(--rule-2);padding:9px 10px 9px 0;vertical-align:top}
td.r,th.r{text-align:right}.mono{font-family:var(--mono);font-size:12.5px}
.tag{font-size:12px;padding:1px 7px;border:1px solid var(--rule);border-radius:999px;color:var(--ink-2);white-space:nowrap}
.tag.good{color:var(--good);border-color:currentColor}.tag.bad{color:var(--bad);border-color:currentColor}
.toolbar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:0 0 16px}
input[type=text],input[type=number],input[type=search],select,textarea{font:inherit;color:var(--ink);background:var(--surface);
border:1px solid var(--rule);border-radius:6px;padding:8px 10px}
textarea{width:100%;min-height:90px}input[type=text]{width:100%}
button,.btn{font:inherit;font-size:14px;border:1px solid var(--ink);background:var(--ink);color:var(--bg);border-radius:6px;
padding:8px 14px;cursor:pointer;display:inline-block}
button.ghost,.btn.ghost{background:transparent;color:var(--ink);border-color:var(--rule)}
button.danger{background:transparent;color:var(--bad);border-color:var(--bad)}
.pager{display:flex;gap:12px;margin-top:16px;color:var(--ink-2);font-size:14px;align-items:center}
.flash{padding:10px 14px;border-left:3px solid var(--good);background:var(--surface);margin:0 0 20px}
.flash.err{border-color:var(--bad)}
.field{display:grid;grid-template-columns:240px 1fr;gap:6px 24px;padding:16px 0;border-bottom:1px solid var(--rule-2)}
.field .lbl{font-weight:600}.field .desc{color:var(--ink-2);font-size:13px}.field .meta{color:var(--ink-3);font-size:12px}
@media(max-width:700px){.field{grid-template-columns:1fr}header{padding:14px 18px}main{padding:20px 18px 60px}}
.actions{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:24px}
.actions form{border-top:1px solid var(--rule);padding-top:12px}.actions h4{margin:0 0 8px;font-size:14px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
dl.kv{display:grid;grid-template-columns:200px 1fr;gap:8px 20px;margin:0}dl.kv dt{color:var(--ink-2)}dl.kv dd{margin:0}
.signin{max-width:460px;padding-top:12vh}.note{color:var(--bad)}
code{font-family:var(--mono);font-size:.92em;background:var(--rule-2);padding:1px 5px;border-radius:4px}
"""

NAV = [("/admin", "Overview"), ("/admin/users", "Users"), ("/admin/payments", "Payments"),
       ("/admin/activity", "Activity"), ("/admin/settings", "Settings"),
       ("/admin/broadcast", "Broadcast"), ("/admin/system", "System")]


def _shell(title: str, body: str, nav: bool = True, active: str = "", request=None, refresh: int = 0) -> str:
    bot_name = E(_bot_username())
    nav_html = ""
    if nav:
        links = "".join(f'<a href="{h}" class="{"on" if h == active else ""}">{t}</a>' for h, t in NAV)
        logout_form = (f'<form method="post" action="/admin/logout">{csrf_field(request)}'
                       '<button class="ghost">Sign out</button></form>') if request else ""
        nav_html = (f'<header><span class="brand">@{bot_name}<small>admin</small></span>'
                    f'<nav>{links}</nav>{logout_form}</header>')
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">{meta}'
            f'<meta name="robots" content="noindex"><title>{E(title)} · @{bot_name}</title>'
            f'<style>{CSS}</style></head><body>{nav_html}{body}</body></html>')


def _bot_username() -> str:
    return _username or "bot"


def page(request, title: str, body: str, active: str, refresh: int = 0) -> web.Response:
    return web.Response(text=_shell(title, f"<main>{body}</main>", active=active, request=request,
                                    refresh=refresh), content_type="text/html")


def flash(request) -> str:
    msg, err = request.query.get("ok"), request.query.get("err")
    if msg:
        return f'<div class="flash">{E(msg)}</div>'
    if err:
        return f'<div class="flash err">{E(err)}</div>'
    return ""


def back(path: str, ok: str = "", err: str = "") -> web.HTTPFound:
    sep = "&" if "?" in path else "?"
    return web.HTTPFound(path + (sep + urlencode({"ok": ok} if ok else {"err": err}) if ok or err else ""))


# ---- charts (inline SVG; hover = native <title> tooltips; table view in <details>) --

def _nice_max(v: int) -> int:
    if v <= 4:
        return 4
    mag = 10 ** (len(str(int(v))) - 1)
    for m in (1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        if v <= m * mag:
            return int(m * mag)
    return v


def bar_chart(title: str, caption: str, series: list[tuple[str, list[tuple[str, int]], str]],
              unit: str, width: int = 1100) -> str:
    """Stacked daily bars. series: (name, [(day, value)], css var). Bottom series first.
    width ≈ the rendered width in px, so axis text stays 11px instead of scaling."""
    W, H, L, R, T, B = width, 200, 44, 8, 10, 24
    days = [day for day, _ in series[0][1]]
    n = len(days)
    totals = [sum(s[1][i][1] for s in series) for i in range(n)]
    ymax = _nice_max(max(totals) if totals else 0)
    pw, ph = W - L - R, H - T - B
    band = pw / n
    bw = max(band - 2, 1)  # 2px surface gap between bars
    y = lambda v: T + ph - (v / ymax) * ph  # noqa: E731

    parts = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="{E(title)}">']
    for frac in (0, .5, 1):
        gv = ymax * frac
        gy = y(gv)
        parts.append(f'<line class="{"base" if frac == 0 else "grid"}" x1="{L}" x2="{W - R}" y1="{gy:.1f}" y2="{gy:.1f}"/>')
        parts.append(f'<text x="{L - 6}" y="{gy + 4:.1f}" text-anchor="end">{num(gv)}</text>')
    for i, day in enumerate(days):
        x = L + i * band + 1
        base = 0
        top_idx = max((k for k, s in enumerate(series) if s[1][i][1] > 0), default=-1)
        for k, (_, pts, color) in enumerate(series):
            v = pts[i][1]
            if v <= 0:
                continue
            y_bottom = y(base) - (2 if base > 0 else 0)  # 2px surface gap between stacked segments
            y_top = min(y(base + v), y_bottom - 1)
            h = y_bottom - y_top
            r = min(4, bw / 2, h) if k == top_idx else 0  # rounded data-end on the top segment only
            if r:
                parts.append(f'<path fill="var({color})" d="M{x:.1f},{y_bottom:.1f}V{y_top + r:.1f}'
                             f'Q{x:.1f},{y_top:.1f} {x + r:.1f},{y_top:.1f}H{x + bw - r:.1f}'
                             f'Q{x + bw:.1f},{y_top:.1f} {x + bw:.1f},{y_top + r:.1f}V{y_bottom:.1f}Z"/>')
            else:
                parts.append(f'<rect fill="var({color})" x="{x:.1f}" y="{y_top:.1f}" '
                             f'width="{bw:.1f}" height="{h:.1f}"/>')
            base += v
        tip = time.strftime("%-d %b", time.strptime(day, "%Y-%m-%d")) + ": " + ", ".join(
            f"{num(s[1][i][1])} {s[0].lower()}" for s in series)
        parts.append(f'<rect class="hit" x="{L + i * band:.1f}" y="{T}" width="{band:.1f}" height="{ph}">'
                     f'<title>{E(tip)}</title></rect>')
    for i in (0, n // 2, n - 1):
        lx = L + i * band + band / 2
        lbl = time.strftime("%-d %b", time.strptime(days[i], "%Y-%m-%d"))
        parts.append(f'<text x="{lx:.1f}" y="{H - 6}" text-anchor="middle">{lbl}</text>')
    parts.append("</svg>")

    legend = ""
    if len(series) > 1:
        legend = '<div class="legend">' + "".join(
            f'<span><span class="sw" style="background:var({c})"></span>{E(nm)}</span>' for nm, _, c in series) + "</div>"
    head = "".join(f'<th class="r">{E(nm)}</th>' for nm, _, _ in series)
    rows = "".join(f"<tr><td>{d}</td>" + "".join(f'<td class="r">{num(s[1][i][1])}</td>' for s in series) + "</tr>"
                   for i, d in enumerate(days) if any(s[1][i][1] for s in series))
    table = (f'<details><summary>Table view</summary><table><tr><th>Day (UTC)</th>{head}</tr>'
             f'{rows or "<tr><td>No data yet</td></tr>"}</table></details>')
    total = sum(totals)
    return (f'<figure class="chart" style="margin:0"><h3>{E(title)}</h3>'
            f'<p class="cap">{E(caption)} · {num(total)} {E(unit)} in 30 days</p>{legend}{"".join(parts)}{table}</figure>')


def hbars(rows: list[tuple[str, int]], empty: str = "Nothing yet.") -> str:
    if not rows:
        return f'<p class="sub">{E(empty)}</p>'
    top = max(n for _, n in rows) or 1
    return '<div class="bars">' + "".join(
        f'<span>{E(str(k))}</span><div class="track"><div class="fill" style="width:{100 * n / top:.1f}%"></div></div>'
        f'<span class="n">{num(n)}</span>' for k, n in rows) + "</div>"


# ---- pages --------------------------------------------------------------------

async def overview(request):
    s = await db.stats()
    series = await db.daily_series(30)
    ok = [(day, v) for day, v in series["downloads"]]
    fail = series["failures"]
    fail_rate = (100 * s["failed_24h"] / (s["dl_24h"] + s["failed_24h"])) if (s["dl_24h"] + s["failed_24h"]) else 0
    cache_rate = (100 * s["cached_24h"] / s["dl_24h"]) if s["dl_24h"] else 0
    st = await billing.current()
    gate = (f"{monetize.gate_shown} asked · {monetize.gate_passed} joined"
            if st.channels or mgram.client else "off")
    kpis = [
        (num(s["users"]), "users", f"+{s['new_24h']} today · +{s['new_7d']} this week"),
        (num(s["active_24h"]), "active today", f"{num(s['active_7d'])} this week"),
        (num(s["dl_24h"]), "downloads today", f"{num(s['dl_7d'])} this week · {num(s['dl_total'])} total"),
        (f"{fail_rate:.1f}%", "failure rate, 24h", f"{s['failed_24h']} failed · {cache_rate:.0f}% from cache"),
        (num(s["stars_total"]), "Stars earned", f"{num(s['stars_30d'])} in the last 30 days"),
        (num(s["premium_active"] + s["premium_lifetime"]), "Premium users",
         f"{s['premium_active']} paid · {s['premium_lifetime']} lifetime"),
    ]
    tiles = "".join(f'<div class="kpi"><div class="v">{v}</div><div class="l">{l}</div><div class="x">{x}</div></div>'
                    for v, l, x in kpis)
    body = f"""
<h1>Overview</h1><p class="sub">Live numbers · all times UTC · join step: {E(gate)}{
        ' · <b>maintenance mode is on</b>' if st.maintenance else ''}</p>
<section class="kpis">{tiles}</section>
<h2>Last 30 days</h2>
{bar_chart("Downloads", "Successful vs failed, per day", [("Successful", ok, "--series-1"), ("Failed", fail, "--series-2")], "downloads")}
<div class="grid2" style="margin-top:28px">
{bar_chart("New users", "First time someone used the bot", [("New users", series["new_users"], "--series-1")], "new users", 540)}
{bar_chart("Revenue", "Stars received, refunds excluded", [("Stars", series["stars"], "--series-1")], "Stars", 540)}
</div>
<div class="grid2">
<section><h2>Platforms · 7 days</h2>{hbars(s["by_platform_7d"])}</section>
<section><h2>What people get · 7 days</h2>{hbars(s["by_kind_7d"])}</section>
</div>
<div class="grid2">
<section><h2>Failure reasons · 24 hours</h2>{hbars(s["fail_reasons_24h"], "No failures in the last 24 hours.")}
<p class="sub" style="margin-top:10px"><a href="/admin/activity?failures=1">See failed requests →</a></p></section>
<section><h2>Audience</h2>{hbars([("Blocked the bot", s["blocked"]), ("Banned", s["banned"]),
                                    ("Cached posts", s["cache_entries"])])}</section>
</div>"""
    return page(request, "Overview", body, "/admin")


async def users(request):
    q = request.query.get("q", "")
    flt = request.query.get("f", "all")
    p = max(int(request.query.get("p", "1") or 1), 1)
    rows, total = await db.search_users(q, flt, PAGE, (p - 1) * PAGE)
    now = time.time()
    opts = "".join(f'<option value="{v}" {"selected" if v == flt else ""}>{t}</option>'
                   for v, t in (("all", "All users"), ("premium", "Premium"), ("banned", "Banned"),
                                ("blocked", "Blocked the bot")))
    trs = ""
    for u in rows:
        prem = ""
        if u["premium_source"] and (u["premium_until"] is None or u["premium_until"] > now):
            prem = '<span class="tag good">lifetime</span>' if u["premium_until"] is None else \
                f'<span class="tag good">until {d(u["premium_until"])}</span>'
        flags = ('<span class="tag bad">banned</span> ' if u["banned"] else "") + \
                ('<span class="tag">blocked bot</span>' if u["blocked_bot"] else "")
        trs += (f'<tr><td>{who(u["id"], u["username"])}<div class="mono">{u["id"]}</div></td>'
                f'<td>{E(u["first_name"] or "")}</td><td class="r">{num(u["downloads"])}</td>'
                f'<td>{prem}</td><td>{flags}</td><td>{d(u["joined_at"])}</td><td>{ago(u["last_seen"])}</td></tr>')
    pages = max((total + PAGE - 1) // PAGE, 1)
    pg = pager(p, pages, f"Page {p} of {pages} · {num(total)} users", lambda n: qs(q=q, f=flt, p=n))
    body = f"""
<h1>Users</h1><p class="sub">Sorted by last activity.</p>
<form class="toolbar" method="get"><input type="search" name="q" value="{E(q)}" placeholder="ID, @username or name" style="min-width:260px">
<select name="f">{opts}</select><button>Search</button>
<a class="btn ghost" href="/admin/export/users.csv">Export CSV</a></form>
<table><tr><th>User</th><th>Name</th><th class="r">Downloads</th><th>Premium</th><th>Status</th><th>Joined</th><th>Last seen</th></tr>
{trs or '<tr><td colspan="7">No users match.</td></tr>'}</table>{pg}"""
    return page(request, "Users", body, "/admin/users")


async def user_detail(request):
    uid = int(request.match_info["uid"])
    u = await db.get_user(uid)
    if not u:
        raise web.HTTPNotFound(text="No such user.")
    lifetime = await billing.has_lifetime(uid)
    until = await billing.premium_until(uid)
    prem = "Lifetime" if lifetime else (f"Until {dt(until)}" if until else "No")
    pays = await db.payments(limit=50, user_id=uid)
    logs = await db.user_log(uid, 30)
    c = csrf_field(request)
    pay_rows = "".join(
        f'<tr><td>{dt(p["paid_at"])}</td><td class="r">{p["amount"]} ⭐</td><td>{p["days"]} days</td>'
        f'<td class="mono">{E(p["charge_id"][:18])}…</td><td>{tag("refunded", "bad") if p["refunded"] else ""}</td></tr>'
        for p in pays) or '<tr><td colspan="5">No payments.</td></tr>'
    log_rows = "".join(
        f'<tr><td>{dt(r["ts"])}</td><td>{E(r["platform"])}</td><td>{E(r["kind"])}</td>'
        f'<td>{tag(r["reason"] or "failed", "bad") if r["status"] == "failed" else E(r["status"])}</td></tr>'
        for r in logs) or '<tr><td colspan="4">No activity.</td></tr>'
    act = f"/admin/user/{uid}/action"
    body = f"""
{flash(request)}
<h1>{"@" + E(u["username"]) if u["username"] else uid}</h1>
<p class="sub">{E(u["first_name"] or "")} · <span class="mono">{uid}</span></p>
<dl class="kv">
<dt>Premium</dt><dd>{prem}</dd>
<dt>Downloads</dt><dd>{num(u["downloads"])} total · {await db.usage(uid, db.today())} today</dd>
<dt>First seen</dt><dd>{dt(u["joined_at"])}</dd><dt>Last seen</dt><dd>{dt(u["last_seen"])} ({ago(u["last_seen"])})</dd>
<dt>Status</dt><dd>{"Banned" if u["banned"] else "OK"}{" · blocked the bot" if u["blocked_bot"] else ""}</dd>
</dl>
<h2>Actions</h2>
<div class="actions">
<form method="post" action="{act}">{c}<input type="hidden" name="do" value="grant"><h4>Give Premium days</h4>
<div class="row"><input type="number" name="days" min="1" max="3650" value="30" style="width:110px"><button>Grant</button></div></form>
<form method="post" action="{act}">{c}<input type="hidden" name="do" value="lifetime"><h4>Lifetime Premium</h4>
<button>Give lifetime</button></form>
<form method="post" action="{act}">{c}<input type="hidden" name="do" value="revoke"><h4>Remove Premium</h4>
<button class="danger">Revoke</button></form>
<form method="post" action="{act}">{c}<input type="hidden" name="do" value="{"unban" if u["banned"] else "ban"}">
<h4>{"Unban" if u["banned"] else "Ban"}</h4><button class="{"" if u["banned"] else "danger"}">{"Unban user" if u["banned"] else "Ban user"}</button></form>
<form method="post" action="{act}" style="grid-column:1/-1">{c}<input type="hidden" name="do" value="message">
<h4>Send a message</h4><textarea name="text" placeholder="Plain text, sent from the bot"></textarea>
<div class="row" style="margin-top:8px"><button>Send</button></div></form>
</div>
<h2>Payments</h2><table><tr><th>Paid</th><th class="r">Amount</th><th>Bought</th><th>Charge</th><th></th></tr>{pay_rows}</table>
<h2>Recent activity</h2><table><tr><th>When</th><th>Platform</th><th>Type</th><th>Result</th></tr>{log_rows}</table>"""
    return page(request, "User", body, "/admin/users")


async def user_action(request):
    uid = int(request.match_info["uid"])
    form = request["form"]
    do = form.get("do")
    path = f"/admin/user/{uid}"
    if do == "grant":
        days = int(form.get("days") or 0)
        if not 1 <= days <= 3650:
            raise back(path, err="Days must be from 1 to 3650.")
        until = await billing.grant_days(uid, days)
        raise back(path, ok="They already have lifetime Premium." if until is None else f"Premium until {dt(until)}.")
    if do == "lifetime":
        await billing.grant_lifetime(uid)
        raise back(path, ok="Lifetime Premium granted.")
    if do == "revoke":
        await billing.revoke(uid)
        raise back(path, ok="Premium removed.")
    if do in ("ban", "unban"):
        await db.set_banned(uid, do == "ban")
        raise back(path, ok="Banned." if do == "ban" else "Unbanned.")
    if do == "message":
        text = str(form.get("text", "")).strip()
        if not text:
            raise back(path, err="Write a message first.")
        try:
            await _bot.send_message(uid, text, parse_mode=None)
        except Exception as e:
            raise back(path, err=f"Telegram refused: {e}") from None
        raise back(path, ok="Message sent.")
    raise back(path, err="Unknown action.")


async def payments_page(request):
    p = max(int(request.query.get("p", "1") or 1), 1)
    rows = await db.payments(PAGE, (p - 1) * PAGE)
    total = await db.payments_count()
    s = await db.stats()
    bal = await billing.star_balance(_bot) if _bot else None
    c = csrf_field(request)
    trs = ""
    for r in rows:
        refund = ('<span class="tag bad">refunded</span>' if r["refunded"] else
                  f'<form method="post" action="/admin/payments/refund">{c}'
                  f'<input type="hidden" name="charge" value="{E(r["charge_id"])}">'
                  f'<label class="row" style="font-size:13px"><input type="checkbox" name="sure" required> sure</label>'
                  f'<button class="danger" style="margin-top:4px">Refund</button></form>')
        trs += (f'<tr><td>{dt(r["paid_at"])}</td><td>{who(r["user_id"], r["username"])}</td>'
                f'<td class="r">{r["amount"]} ⭐</td><td>{"1 year" if r["days"] >= billing.YEAR_DAYS else str(r["days"]) + " days"}</td>'
                f'<td class="mono">{E(r["charge_id"])}</td><td>{refund}</td></tr>')
    pages = max((total + PAGE - 1) // PAGE, 1)
    body = f"""
{flash(request)}<h1>Payments</h1>
<p class="sub">{num(s["stars_total"])} ⭐ received · {num(s["stars_30d"])} ⭐ in 30 days · {s["payments"]} payments · {s["refunds"]} refunds</p>
<section class="kpis"><div class="kpi"><div class="v">{num(bal) if bal is not None else "–"}</div><div class="l">Stars in the bot's balance</div><div class="x">live from Telegram</div></div></section>
<p class="sub">{E(billing.WITHDRAW_HELP)}</p>
<div class="toolbar"><a class="btn ghost" href="/admin/export/payments.csv">Export CSV</a></div>
<table><tr><th>Paid</th><th>User</th><th class="r">Amount</th><th>Bought</th><th>Charge ID</th><th></th></tr>
{trs or '<tr><td colspan="6">No payments yet. Users buy with /premium.</td></tr>'}</table>
{pager(p, pages, f"Page {p} of {pages}", lambda n: qs(p=n))}
<p class="sub" style="margin-top:20px">A refund returns the Stars through Telegram and removes the Premium days the payment bought.</p>"""
    return page(request, "Payments", body, "/admin/payments")


async def refund(request):
    form = request["form"]
    if not form.get("sure"):
        raise back("/admin/payments", err="Tick “sure” to confirm the refund.")
    msg = await admin.do_refund(_bot, str(form.get("charge", "")))
    plain = html.unescape(msg.replace("<code>", "").replace("</code>", ""))
    raise back("/admin/payments", ok=plain) if msg.startswith("✅") else back("/admin/payments", err=plain)


async def activity(request):
    failures = request.query.get("failures") == "1"
    p = max(int(request.query.get("p", "1") or 1), 1)
    rows = await db.recent_log(PAGE, failures, (p - 1) * PAGE)
    trs = "".join(
        f'<tr><td>{dt(r["ts"])}</td><td>{who(r["user_id"], r["username"])}</td><td>{E(r["platform"])}</td>'
        f'<td>{E(r["kind"])}</td><td>{tag(r["reason"] or "failed", "bad") if r["status"] == "failed" else (tag("cache") if r["status"] == "cached" else "ok")}</td></tr>'
        for r in rows)
    tabs = (f'<a class="btn {"ghost" if failures else ""}" href="/admin/activity">Everything</a> '
            f'<a class="btn {"" if failures else "ghost"}" href="/admin/activity?failures=1">Failures only</a>')
    more = f'?{"failures=1&" if failures else ""}p='
    body = f"""
<h1>Activity</h1><p class="sub">Every download, audio and GIF request, newest first. Links themselves aren't stored.</p>
<div class="toolbar">{tabs}</div>
<table><tr><th>When</th><th>User</th><th>Platform</th><th>Type</th><th>Result</th></tr>
{trs or '<tr><td colspan="5">Nothing here yet.</td></tr>'}</table>
{pager(p, None if len(rows) == PAGE else p, f"Page {p}", lambda n: f"{more}{n}")}
<h2>What the failure reasons mean</h2>
<dl class="kv">
<dt>login</dt><dd>Private post, or the site wants a login. For Instagram, add or refresh the cookies file.</dd>
<dt>notfound</dt><dd>The post was deleted or never existed.</dd>
<dt>nomedia</dt><dd>No video or photo in the post (e.g. a text-only tweet).</dd>
<dt>too_large</dt><dd>Over the upload limit even at 480p. A local Bot API server raises the limit to 2 GB.</dd>
<dt>too_long</dt><dd>GIF requested for a clip over the GIF length limit.</dd>
<dt>error / crash</dt><dd>Something unexpected. Check the Render logs; often fixed by restarting (updates yt-dlp).</dd>
<dt>upload</dt><dd>Downloaded, but Telegram rejected the file.</dd>
</dl>"""
    return page(request, "Activity", body, "/admin/activity")


TEXTAREA = {"ad", "channels", "maintenance"}


async def settings_page(request):
    st = await billing.current()
    overrides = await db.settings()
    c = csrf_field(request)
    fields = ""
    for key, (desc, _) in billing.SETTINGS.items():
        val = billing.setting_value(st, key)
        src = "changed here" if key in overrides else "from Render env / default"
        inp = (f'<textarea name="{key}">{E(val)}</textarea>' if key in TEXTAREA else
               f'<input type="text" name="{key}" value="{E(val)}">')
        reset = (f'<label class="meta"><input type="checkbox" name="reset_{key}"> reset to Render value</label>'
                 if key in overrides else "")
        fields += (f'<div class="field"><div><div class="lbl">{key}</div><div class="desc">{E(desc)}</div>'
                   f'<div class="meta">{src}</div></div><div>{inp}{reset}</div></div>')
    body = f"""
{flash(request)}<h1>Settings</h1>
<p class="sub">Changes apply within seconds, no redeploy. Leave a text field empty to turn it off.
Ad picture accepts an image URL; to upload one, send a photo to the bot with the caption <code>/ad Your text</code>.</p>
<form method="post">{c}{fields}<div class="row" style="margin-top:20px"><button>Save changes</button></div></form>"""
    return page(request, "Settings", body, "/admin/settings")


async def settings_save(request):
    form = request["form"]
    st = await billing.current()
    errors, changed = [], []
    for key in billing.SETTINGS:
        try:
            if form.get(f"reset_{key}"):
                await billing.update_setting(key, None)
                changed.append(key)
                continue
            new = str(form.get(key, "")).strip()
            if new == billing.setting_value(st, key):
                continue
            if not new:
                if key in ("price", "days", "yearly", "limit", "support"):
                    errors.append(f"{key}: can't be empty")
                    continue
                new = "off"
            await billing.update_setting(key, new)
            changed.append(key)
        except billing.Invalid as e:
            errors.append(f"{key}: {e}")
    if errors:
        raise back("/admin/settings", err=" · ".join(errors))
    raise back("/admin/settings", ok=f"Saved: {', '.join(changed)}." if changed else "Nothing changed.")


async def broadcast_page(request):
    b = admin.broadcast.snapshot()
    counts = {a: len(await db.broadcast_targets(a)) for a in ("all", "free", "premium")}
    c = csrf_field(request)
    status = ""
    if b["running"]:
        status = (f'<div class="flash">Sending to {b["audience"]} users… {num(b["done"])}/{num(b["total"])} · '
                  f'{num(b["ok"])} delivered · {num(b["blocked"])} blocked the bot · {num(b["failed"])} failed. '
                  'This page refreshes by itself.</div>')
    elif b["finished"]:
        status = (f'<div class="flash">Last broadcast ({dt(b["finished"])}): {num(b["ok"])} delivered, '
                  f'{num(b["blocked"])} blocked the bot, {num(b["failed"])} failed, of {num(b["total"])}.</div>')
    opts = "".join(f'<option value="{a}">{t} ({num(counts[a])})</option>'
                   for a, t in (("all", "Everyone"), ("free", "Free users"), ("premium", "Premium users")))
    body = f"""
{flash(request)}{status}<h1>Broadcast</h1>
<p class="sub">Sent from the bot, about 20 messages a second. People who blocked the bot are skipped and counted.
To send a photo or video, reply to it in Telegram with <code>/broadcast</code>.</p>
<form method="post">{c}
<div class="field"><div><div class="lbl">Message</div><div class="desc">HTML allowed: &lt;b&gt;, &lt;i&gt;, &lt;a href&gt;</div></div>
<div><textarea name="text" required style="min-height:160px"></textarea></div></div>
<div class="field"><div><div class="lbl">Audience</div></div><div><select name="audience">{opts}</select></div></div>
<div class="field"><div><div class="lbl">Button</div><div class="desc">Optional: Text | https://link</div></div>
<div><input type="text" name="button" placeholder="Open channel | https://t.me/yourchannel"></div></div>
<div class="row" style="margin-top:16px"><label class="row"><input type="checkbox" name="sure" required> Send it now</label>
<button {"disabled" if b["running"] else ""}>Send broadcast</button></div></form>
<p class="sub" style="margin-top:14px">You get a preview in Telegram before it goes out; if Telegram rejects the formatting, nothing is sent.</p>"""
    return page(request, "Broadcast", body, "/admin/broadcast", refresh=3 if b["running"] else 0)


async def broadcast_send(request):
    import asyncio
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    form = request["form"]
    text = str(form.get("text", "")).strip()
    audience = str(form.get("audience", "all"))
    if not text or not form.get("sure") or audience not in ("all", "free", "premium"):
        raise back("/admin/broadcast", err="Write a message, pick an audience and tick “Send it now”.")
    if admin.broadcast.running:
        raise back("/admin/broadcast", err="A broadcast is already running.")
    markup = None
    if str(form.get("button", "")).strip():
        try:
            btn = billing.parse_button(str(form["button"]))
        except billing.Invalid as e:
            raise back("/admin/broadcast", err=str(e)) from None
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=btn.text, url=btn.url)]])
    try:  # validate the HTML on the admin first, so a typo doesn't fail 10,000 times
        await _bot.send_message(request["admin_id"], "Preview of your broadcast:\n\n" + text, reply_markup=markup)
    except Exception as e:
        raise back("/admin/broadcast", err=f"Telegram rejected the message: {e}") from None
    asyncio.create_task(admin.run_broadcast(
        _bot, audience, lambda uid: _bot.send_message(uid, text, reply_markup=markup)))
    raise back("/admin/broadcast", ok="Broadcast started. You got a preview in Telegram.")


async def system_page(request):
    import yt_dlp
    try:
        import gallery_dl.version as gv
        gdl = gv.__version__
    except Exception:
        gdl = "?"
    try:
        wh = await _bot.get_webhook_info()
        webhook = (f"{E(wh.url.split('/tg/')[0]) or 'none (polling)'} · pending {wh.pending_update_count}"
                   + (f" · last error: {E(wh.last_error_message)} ({ago(wh.last_error_date.timestamp())})"
                      if wh.last_error_message and wh.last_error_date else ""))
    except Exception as e:
        webhook = f"couldn't read: {E(str(e))}"
    disk = shutil.disk_usage(str(config.DOWNLOAD_DIR))
    up = int(time.time() - STARTED)
    cookies = "present" if config.COOKIES_FILE and __import__("pathlib").Path(config.COOKIES_FILE).is_file() else "not set"
    s = await db.stats()
    rows = [
        ("Bot", f"@{E(_bot_username())}"),
        ("Mode", "webhook" if config.WEBHOOK_URL else "polling"),
        ("Uptime", f"{up // 86400}d {up % 86400 // 3600}h {up % 3600 // 60}m (since {dt(STARTED)})"),
        ("Telegram webhook", webhook),
        ("Database", db.backend()),
        ("Queue", f"{_jobs.waiting} waiting · {config.MAX_CONCURRENT} downloads at once"),
        ("Limits", f"{config.RATE_LIMIT_PER_MIN} links/min per user · {config.MAX_LINKS_PER_MESSAGE} per message · "
                   f"files up to {config.MAX_FILE_MB} MB · GIFs up to {config.GIF_MAX_SECONDS}s"),
        ("Instagram cookies", cookies),
        ("ffmpeg", "installed" if shutil.which("ffmpeg") else "missing"),
        ("yt-dlp / gallery-dl", f"{yt_dlp.version.__version__} / {gdl}"),
        ("MGRAM ad network", "connected" if mgram.client else "not connected (MGRAM_API_KEY)"),
        ("Admins", ", ".join(str(i) for i in sorted(config.ADMIN_IDS))),
        ("Disk (temp folder)", f"{disk.free // 2**20:,} MB free of {disk.total // 2**20:,} MB"),
        ("Python", sys.version.split()[0]),
    ]
    c = csrf_field(request)
    body = f"""
{flash(request)}<h1>System</h1><p class="sub">Health of the running bot.</p>
<dl class="kv">{"".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows)}</dl>
<h2>Maintenance</h2>
<div class="actions">
<form method="post" action="/admin/system/cache">{c}<h4>Clear the download cache</h4>
<p class="sub">{num(s["cache_entries"])} posts cached. Clearing makes every link download fresh again.</p>
<label class="row"><input type="checkbox" name="sure" required> sure</label><button class="danger" style="margin-top:6px">Clear cache</button></form>
</div>
<p class="sub" style="margin-top:28px">Sites changed and downloads fail? Restart the service on Render: it installs the newest yt-dlp and gallery-dl on start.</p>"""
    return page(request, "System", body, "/admin/system")


async def clear_cache(request):
    if not request["form"].get("sure"):
        raise back("/admin/system", err="Tick “sure” to confirm.")
    n = await db.cache_clear()
    raise back("/admin/system", ok=f"Cache cleared ({n} posts).")


def _csv(name: str, header: list[str], rows: list[list]) -> web.Response:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return web.Response(body=buf.getvalue().encode(), content_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})


async def export_users(_request):
    rows = await db.all_users()
    iso = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t)) if t else ""  # noqa: E731
    return _csv("users.csv", ["id", "username", "first_name", "joined_utc", "last_seen_utc", "downloads",
                              "banned", "blocked_bot", "premium_until_utc", "premium_source"],
                [[u["id"], u["username"] or "", u["first_name"] or "", iso(u["joined_at"]), iso(u["last_seen"]),
                  u["downloads"], u["banned"], u["blocked_bot"],
                  "lifetime" if u["premium_source"] and u["premium_until"] is None else iso(u["premium_until"]),
                  u["premium_source"] or ""] for u in rows])


async def export_payments(_request):
    rows = await db.payments(limit=1_000_000)
    return _csv("payments.csv", ["paid_utc", "user_id", "username", "amount_stars", "days", "plan",
                                 "charge_id", "refunded"],
                [[time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(p["paid_at"])), p["user_id"], p["username"] or "",
                  p["amount"], p["days"], p["plan"], p["charge_id"], p["refunded"]] for p in rows])


def setup(app: web.Application, bot, jobs, username: str) -> None:
    global _bot, _jobs, _username
    _bot, _jobs, _username = bot, jobs, username
    app.middlewares.append(guard)
    r = app.router
    r.add_get("/admin/login", login)
    r.add_get("/admin/signed-out", signed_out)
    r.add_post("/admin/logout", logout)
    r.add_get("/admin", overview)
    r.add_get("/admin/users", users)
    r.add_get("/admin/user/{uid:\\d+}", user_detail)
    r.add_post("/admin/user/{uid:\\d+}/action", user_action)
    r.add_get("/admin/payments", payments_page)
    r.add_post("/admin/payments/refund", refund)
    r.add_get("/admin/activity", activity)
    r.add_get("/admin/settings", settings_page)
    r.add_post("/admin/settings", settings_save)
    r.add_get("/admin/broadcast", broadcast_page)
    r.add_post("/admin/broadcast", broadcast_send)
    r.add_get("/admin/system", system_page)
    r.add_post("/admin/system/cache", clear_cache)
    r.add_get("/admin/export/users.csv", export_users)
    r.add_get("/admin/export/payments.csv", export_payments)
