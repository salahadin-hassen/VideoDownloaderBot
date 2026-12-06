"""Storage: users, file_id cache, download log, Premium, payments, settings.

Two backends behind one async API:
- DATABASE_URL set (postgres://…)  -> Postgres, survives restarts (needed on Render)
- otherwise                         -> local SQLite file (fine on a VPS)

Queries run in a worker thread so a slow network database never blocks the bot.
SQL is written once with `?` placeholders and ON CONFLICT clauses both understand.
Times are Unix seconds (BIGINT); days are 'YYYY-MM-DD' strings in UTC.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

_backend: "_Backend | None" = None

SCHEMA_COMMON = """
CREATE TABLE IF NOT EXISTS users (
    id          BIGINT PRIMARY KEY,
    username    TEXT,
    first_name  TEXT,
    joined_at   BIGINT NOT NULL,
    last_seen   BIGINT NOT NULL,
    downloads   INTEGER NOT NULL DEFAULT 0,
    banned      INTEGER NOT NULL DEFAULT 0,
    blocked_bot INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cache (
    key        TEXT PRIMARY KEY,
    payload    TEXT NOT NULL,
    caption    TEXT,
    created_at BIGINT NOT NULL,
    hits       INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS log (
    ts       BIGINT NOT NULL,
    user_id  BIGINT NOT NULL,
    platform TEXT NOT NULL,
    status   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS log_ts ON log(ts);
CREATE INDEX IF NOT EXISTS log_user ON log(user_id);
CREATE TABLE IF NOT EXISTS daily_usage (
    user_id BIGINT NOT NULL,
    day     TEXT NOT NULL,
    count   INTEGER NOT NULL,
    PRIMARY KEY (user_id, day)
);
CREATE TABLE IF NOT EXISTS premium (
    user_id BIGINT PRIMARY KEY,
    until   BIGINT,
    source  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
    charge_id TEXT PRIMARY KEY,
    user_id   BIGINT NOT NULL,
    amount    INTEGER NOT NULL,
    days      INTEGER NOT NULL,
    plan      TEXT NOT NULL,
    paid_at   BIGINT NOT NULL,
    refunded  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS payments_paid ON payments(paid_at);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""
LINKS_SQLITE = "CREATE TABLE IF NOT EXISTS links (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL UNIQUE);"
LINKS_PG = "CREATE TABLE IF NOT EXISTS links (id BIGSERIAL PRIMARY KEY, url TEXT NOT NULL UNIQUE);"

# Columns added after the first release: (table, column, definition).
MIGRATIONS = [
    ("log", "kind", "TEXT NOT NULL DEFAULT 'media'"),    # media | audio | gif
    ("log", "reason", "TEXT"),                          # failure reason code
]


class _Backend:
    name = ""
    day_expr = ""  # SQL turning a ts column into 'YYYY-MM-DD'

    def query(self, sql: str, params: tuple = (), fetch: str | None = None) -> Any: ...


class _Sqlite(_Backend):
    name = "sqlite"
    day_expr = "strftime('%Y-%m-%d', {col}, 'unixepoch')"

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA_COMMON + LINKS_SQLITE)
        for table, column, definition in MIGRATIONS:
            cols = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def query(self, sql, params=(), fetch=None):
        with self.lock:
            cur = self.conn.execute(sql, params)
            if fetch == "one":
                r = cur.fetchone()
                return dict(r) if r else None
            if fetch == "all":
                return [dict(r) for r in cur.fetchall()]
            return cur.rowcount


class _Postgres(_Backend):
    name = "postgres"
    day_expr = "to_char(to_timestamp({col}) AT TIME ZONE 'UTC', 'YYYY-MM-DD')"

    def __init__(self, url: str):
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        # check= revalidates connections that a serverless DB closed while idle.
        self.pool = ConnectionPool(
            url, min_size=1, max_size=5, open=True, check=ConnectionPool.check_connection,
            kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": None},
        )
        with self.pool.connection() as c:
            for stmt in (SCHEMA_COMMON + LINKS_PG).split(";"):
                if stmt.strip():
                    c.execute(stmt)
            for table, column, definition in MIGRATIONS:
                c.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {definition}")

    def query(self, sql, params=(), fetch=None):
        with self.pool.connection() as c:
            cur = c.execute(sql.replace("?", "%s"), params)
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return cur.fetchall()
            return cur.rowcount


def init(sqlite_path: Path, database_url: str | None = None) -> str:
    global _backend
    _backend = _Postgres(database_url) if database_url else _Sqlite(sqlite_path)
    return _backend.name


def backend() -> str:
    return _backend.name if _backend else ""


async def _q(sql: str, params: tuple = (), fetch: str | None = None) -> Any:
    assert _backend is not None, "db.init() not called"
    return await asyncio.to_thread(_backend.query, sql, params, fetch)


async def _scalar(sql: str, *params) -> int:
    row = await _q(sql, params, "one")
    return (next(iter(row.values())) or 0) if row else 0


def _day(col: str = "ts") -> str:
    return _backend.day_expr.format(col=col)


def today(now: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now or time.time()))


# ---- users -------------------------------------------------------------

async def touch_user(user_id: int, username: str | None, first_name: str | None) -> dict:
    now = int(time.time())
    await _q(
        """INSERT INTO users (id, username, first_name, joined_at, last_seen)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET username=excluded.username,
               first_name=excluded.first_name, last_seen=excluded.last_seen, blocked_bot=0""",
        (user_id, username, first_name, now, now),
    )
    return await _q("SELECT * FROM users WHERE id=?", (user_id,), "one")


async def get_user(user_id: int) -> dict | None:
    return await _q("SELECT * FROM users WHERE id=?", (user_id,), "one")


async def set_banned(user_id: int, banned: bool) -> bool:
    return (await _q("UPDATE users SET banned=? WHERE id=?", (int(banned), user_id))) > 0


async def mark_blocked(user_id: int) -> None:
    await _q("UPDATE users SET blocked_bot=1 WHERE id=?", (user_id,))


async def broadcast_targets(audience: str = "all") -> list[int]:
    """audience: all | free | premium"""
    now = int(time.time())
    sql = "SELECT id FROM users u WHERE blocked_bot=0 AND banned=0"
    params: tuple = ()
    active_premium = "EXISTS (SELECT 1 FROM premium p WHERE p.user_id=u.id AND (p.until IS NULL OR p.until>?))"
    if audience == "premium":
        sql += f" AND {active_premium}"
        params = (now,)
    elif audience == "free":
        sql += f" AND NOT {active_premium}"
        params = (now,)
    rows = await _q(sql, params, "all")
    return [r["id"] for r in rows]


async def search_users(query: str = "", flt: str = "all", limit: int = 50, offset: int = 0,
                       ) -> tuple[list[dict], int]:
    """flt: all | premium | banned | blocked. Returns (rows, total)."""
    now = int(time.time())
    where, params = ["1=1"], []
    q = query.strip().lstrip("@")
    if q:
        if q.isdigit():
            where.append("u.id=?")
            params.append(int(q))
        else:
            where.append("(LOWER(COALESCE(u.username,'')) LIKE ? OR LOWER(COALESCE(u.first_name,'')) LIKE ?)")
            params += [f"%{q.lower()}%"] * 2
    if flt == "premium":
        where.append("p.user_id IS NOT NULL AND (p.until IS NULL OR p.until>?)")
        params.append(now)
    elif flt == "banned":
        where.append("u.banned=1")
    elif flt == "blocked":
        where.append("u.blocked_bot=1")
    w = " AND ".join(where)
    base = f"FROM users u LEFT JOIN premium p ON p.user_id=u.id WHERE {w}"
    total = await _scalar(f"SELECT COUNT(*) {base}", *params)
    rows = await _q(
        f"""SELECT u.*, p.until AS premium_until, p.source AS premium_source {base}
            ORDER BY u.last_seen DESC LIMIT ? OFFSET ?""",
        tuple(params) + (limit, offset), "all")
    return rows, total


async def user_log(user_id: int, limit: int = 30) -> list[dict]:
    return await _q("SELECT * FROM log WHERE user_id=? ORDER BY ts DESC LIMIT ?",
                    (user_id, limit), "all")


async def all_users() -> list[dict]:
    return await _q(
        """SELECT u.*, p.until AS premium_until, p.source AS premium_source
           FROM users u LEFT JOIN premium p ON p.user_id=u.id ORDER BY u.joined_at""", (), "all")


# ---- daily usage (free limit) ------------------------------------------

async def usage(user_id: int, day: str) -> int:
    return await _scalar("SELECT count FROM daily_usage WHERE user_id=? AND day=?", user_id, day)


async def add_usage(user_id: int, day: str) -> None:
    await _q("""INSERT INTO daily_usage (user_id, day, count) VALUES (?, ?, 1)
                ON CONFLICT(user_id, day) DO UPDATE SET count=daily_usage.count+1""",
             (user_id, day))


# ---- premium -----------------------------------------------------------

async def get_premium(user_id: int) -> dict | None:
    """{'until': unix seconds or None for lifetime, 'source': payment|admin}"""
    return await _q("SELECT until, source FROM premium WHERE user_id=?", (user_id,), "one")


async def save_premium(user_id: int, until: int | None, source: str) -> None:
    await _q("""INSERT INTO premium (user_id, until, source) VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET until=excluded.until, source=excluded.source""",
             (user_id, until, source))


async def delete_premium(user_id: int) -> None:
    await _q("DELETE FROM premium WHERE user_id=?", (user_id,))


async def premium_users(now: int) -> list[dict]:
    return await _q(
        """SELECT p.user_id, p.until, p.source, u.username, u.first_name
           FROM premium p LEFT JOIN users u ON u.id=p.user_id
           WHERE p.until IS NULL OR p.until>? ORDER BY p.until IS NULL DESC, p.until DESC""",
        (now,), "all")


# ---- payments ----------------------------------------------------------

async def save_payment(charge_id: str, user_id: int, amount: int, days: int, plan: str,
                       paid_at: int) -> bool:
    """False if this charge was already recorded (Telegram can deliver twice)."""
    n = await _q("""INSERT INTO payments (charge_id, user_id, amount, days, plan, paid_at)
                    VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(charge_id) DO NOTHING""",
                 (charge_id, user_id, amount, days, plan, paid_at))
    return n > 0


async def refund_payment(charge_id: str) -> dict | None:
    """Marks a payment refunded; returns it, or None if unknown or already refunded."""
    row = await _q("SELECT * FROM payments WHERE charge_id=?", (charge_id,), "one")
    if not row or row["refunded"]:
        return None
    await _q("UPDATE payments SET refunded=1 WHERE charge_id=?", (charge_id,))
    return row


async def get_payment(charge_id: str) -> dict | None:
    return await _q("SELECT * FROM payments WHERE charge_id=?", (charge_id,), "one")


async def payments(limit: int = 50, offset: int = 0, user_id: int | None = None) -> list[dict]:
    where, params = ("WHERE p.user_id=?", (user_id,)) if user_id else ("", ())
    return await _q(
        f"""SELECT p.*, u.username, u.first_name FROM payments p
            LEFT JOIN users u ON u.id=p.user_id {where}
            ORDER BY p.paid_at DESC LIMIT ? OFFSET ?""", params + (limit, offset), "all")


async def payments_count() -> int:
    return await _scalar("SELECT COUNT(*) FROM payments")


# ---- settings (admin overrides of env values) --------------------------

async def settings() -> dict[str, str]:
    rows = await _q("SELECT key, value FROM settings", (), "all")
    return {r["key"]: r["value"] for r in rows}


async def save_setting(key: str, value: str | None) -> None:
    if value is None:
        await _q("DELETE FROM settings WHERE key=?", (key,))
    else:
        await _q("""INSERT INTO settings (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (key, value))


# ---- file_id cache -----------------------------------------------------

async def cache_get(key: str) -> tuple[list[dict], str | None] | None:
    row = await _q("SELECT payload, caption FROM cache WHERE key=?", (key,), "one")
    if not row:
        return None
    await _q("UPDATE cache SET hits=hits+1 WHERE key=?", (key,))
    return json.loads(row["payload"]), row["caption"]


async def cache_put(key: str, items: list[dict], caption: str | None) -> None:
    await _q(
        """INSERT INTO cache (key, payload, caption, created_at) VALUES (?, ?, ?, ?)
           ON CONFLICT(key) DO UPDATE SET payload=excluded.payload,
               caption=excluded.caption, created_at=excluded.created_at""",
        (key, json.dumps(items), caption, int(time.time())),
    )


async def cache_drop(key: str) -> None:
    await _q("DELETE FROM cache WHERE key=?", (key,))


async def cache_clear() -> int:
    return await _q("DELETE FROM cache")


# ---- short ids for callback buttons (callback_data max 64 bytes) -------

async def link_id(url: str) -> int:
    await _q("INSERT INTO links (url) VALUES (?) ON CONFLICT(url) DO NOTHING", (url,))
    return (await _q("SELECT id FROM links WHERE url=?", (url,), "one"))["id"]


async def link_url(link: int) -> str | None:
    row = await _q("SELECT url FROM links WHERE id=?", (link,), "one")
    return row["url"] if row else None


# ---- log / stats -------------------------------------------------------

async def log(user_id: int, platform: str, status: str, kind: str = "media",
              reason: str | None = None) -> None:
    """status: ok | cached | failed. kind: media | audio | gif."""
    await _q("INSERT INTO log (ts, user_id, platform, status, kind, reason) VALUES (?, ?, ?, ?, ?, ?)",
             (int(time.time()), user_id, platform, status, kind, reason))
    if status in ("ok", "cached"):
        await _q("UPDATE users SET downloads=downloads+1 WHERE id=?", (user_id,))


async def recent_log(limit: int = 100, failures_only: bool = False, offset: int = 0) -> list[dict]:
    where = "WHERE l.status='failed'" if failures_only else ""
    return await _q(
        f"""SELECT l.*, u.username FROM log l LEFT JOIN users u ON u.id=l.user_id {where}
            ORDER BY l.ts DESC LIMIT ? OFFSET ?""", (limit, offset), "all")


async def stats() -> dict:
    now = int(time.time())
    day, week, month = now - 86400, now - 7 * 86400, now - 30 * 86400
    s = _scalar
    by_platform = await _q(
        """SELECT platform, COUNT(*) AS n FROM log WHERE ts>=? AND status!='failed'
           GROUP BY platform ORDER BY n DESC""", (week,), "all")
    by_kind = await _q(
        """SELECT kind, COUNT(*) AS n FROM log WHERE ts>=? AND status!='failed'
           GROUP BY kind ORDER BY n DESC""", (week,), "all")
    reasons = await _q(
        """SELECT COALESCE(reason, 'unknown') AS reason, COUNT(*) AS n FROM log
           WHERE ts>=? AND status='failed' GROUP BY COALESCE(reason, 'unknown') ORDER BY n DESC""",
        (day,), "all")
    return {
        "users": await s("SELECT COUNT(*) FROM users"),
        "active_24h": await s("SELECT COUNT(*) FROM users WHERE last_seen>=?", day),
        "active_7d": await s("SELECT COUNT(*) FROM users WHERE last_seen>=?", week),
        "new_24h": await s("SELECT COUNT(*) FROM users WHERE joined_at>=?", day),
        "new_7d": await s("SELECT COUNT(*) FROM users WHERE joined_at>=?", week),
        "blocked": await s("SELECT COUNT(*) FROM users WHERE blocked_bot=1"),
        "banned": await s("SELECT COUNT(*) FROM users WHERE banned=1"),
        "dl_total": await s("SELECT COUNT(*) FROM log WHERE status!='failed'"),
        "dl_24h": await s("SELECT COUNT(*) FROM log WHERE ts>=? AND status!='failed'", day),
        "dl_7d": await s("SELECT COUNT(*) FROM log WHERE ts>=? AND status!='failed'", week),
        "cached_24h": await s("SELECT COUNT(*) FROM log WHERE ts>=? AND status='cached'", day),
        "failed_24h": await s("SELECT COUNT(*) FROM log WHERE ts>=? AND status='failed'", day),
        "cache_entries": await s("SELECT COUNT(*) FROM cache"),
        "premium_active": await s("SELECT COUNT(*) FROM premium WHERE until IS NOT NULL AND until>?", now),
        "premium_lifetime": await s("SELECT COUNT(*) FROM premium WHERE until IS NULL"),
        "stars_total": await s("SELECT COALESCE(SUM(amount),0) FROM payments WHERE refunded=0"),
        "stars_30d": await s("SELECT COALESCE(SUM(amount),0) FROM payments WHERE refunded=0 AND paid_at>=?", month),
        "payments": await s("SELECT COUNT(*) FROM payments"),
        "refunds": await s("SELECT COUNT(*) FROM payments WHERE refunded=1"),
        "by_platform_7d": [(r["platform"], r["n"]) for r in by_platform],
        "by_kind_7d": [(r["kind"], r["n"]) for r in by_kind],
        "fail_reasons_24h": [(r["reason"], r["n"]) for r in reasons],
    }


async def daily_series(days: int = 30) -> dict[str, list[tuple[str, int]]]:
    """Per-day counts for charts: downloads, failures, new users, Stars revenue."""
    since = int(time.time()) - days * 86400
    d = _day("ts")
    downloads = await _q(f"""SELECT {d} AS day, COUNT(*) AS n FROM log
                             WHERE ts>=? AND status!='failed' GROUP BY {d}""", (since,), "all")
    failures = await _q(f"""SELECT {d} AS day, COUNT(*) AS n FROM log
                            WHERE ts>=? AND status='failed' GROUP BY {d}""", (since,), "all")
    dj = _day("joined_at")
    users = await _q(f"""SELECT {dj} AS day, COUNT(*) AS n FROM users
                         WHERE joined_at>=? GROUP BY {dj}""", (since,), "all")
    dp = _day("paid_at")
    stars = await _q(f"""SELECT {dp} AS day, SUM(amount) AS n FROM payments
                         WHERE paid_at>=? AND refunded=0 GROUP BY {dp}""", (since,), "all")

    labels = [time.strftime("%Y-%m-%d", time.gmtime(time.time() - i * 86400))
              for i in range(days - 1, -1, -1)]

    def fill(rows):
        m = {r["day"]: int(r["n"] or 0) for r in rows}
        return [(lbl, m.get(lbl, 0)) for lbl in labels]

    return {"downloads": fill(downloads), "failures": fill(failures),
            "new_users": fill(users), "stars": fill(stars)}
