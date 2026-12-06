"""Storage: users, the Telegram file_id cache, and a download log.

Two backends behind one async API:
- DATABASE_URL set (postgres://…)  -> Postgres, survives restarts (needed on Render)
- otherwise                         -> local SQLite file (fine on a VPS)

Queries run in a worker thread so a slow network database never blocks the bot.
SQL is written once with `?` placeholders and ON CONFLICT clauses both understand.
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
"""
LINKS_SQLITE = "CREATE TABLE IF NOT EXISTS links (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL UNIQUE);"
LINKS_PG = "CREATE TABLE IF NOT EXISTS links (id BIGSERIAL PRIMARY KEY, url TEXT NOT NULL UNIQUE);"


class _Backend:
    def query(self, sql: str, params: tuple = (), fetch: str | None = None) -> Any: ...


class _Sqlite(_Backend):
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA_COMMON + LINKS_SQLITE)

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
    if database_url:
        _backend = _Postgres(database_url)
        return "postgres"
    _backend = _Sqlite(sqlite_path)
    return "sqlite"


async def _q(sql: str, params: tuple = (), fetch: str | None = None) -> Any:
    assert _backend is not None, "db.init() not called"
    return await asyncio.to_thread(_backend.query, sql, params, fetch)


async def _scalar(sql: str, *params) -> int:
    row = await _q(sql, params, "one")
    return next(iter(row.values())) if row else 0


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


async def set_banned(user_id: int, banned: bool) -> bool:
    return (await _q("UPDATE users SET banned=? WHERE id=?", (int(banned), user_id))) > 0


async def mark_blocked(user_id: int) -> None:
    await _q("UPDATE users SET blocked_bot=1 WHERE id=?", (user_id,))


async def broadcast_targets() -> list[int]:
    rows = await _q("SELECT id FROM users WHERE blocked_bot=0 AND banned=0", (), "all")
    return [r["id"] for r in rows]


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


# ---- short ids for callback buttons (callback_data max 64 bytes) -------

async def link_id(url: str) -> int:
    await _q("INSERT INTO links (url) VALUES (?) ON CONFLICT(url) DO NOTHING", (url,))
    return (await _q("SELECT id FROM links WHERE url=?", (url,), "one"))["id"]


async def link_url(link: int) -> str | None:
    row = await _q("SELECT url FROM links WHERE id=?", (link,), "one")
    return row["url"] if row else None


# ---- log / stats -------------------------------------------------------

async def log(user_id: int, platform: str, status: str) -> None:
    await _q("INSERT INTO log (ts, user_id, platform, status) VALUES (?, ?, ?, ?)",
             (int(time.time()), user_id, platform, status))
    if status in ("ok", "cached"):
        await _q("UPDATE users SET downloads=downloads+1 WHERE id=?", (user_id,))


async def stats() -> dict:
    now = int(time.time())
    day, week = now - 86400, now - 7 * 86400
    rows = await _q(
        """SELECT platform, COUNT(*) AS n FROM log WHERE ts>=? AND status!='failed'
           GROUP BY platform ORDER BY n DESC""", (week,), "all")
    s = _scalar
    return {
        "users": await s("SELECT COUNT(*) FROM users"),
        "active_24h": await s("SELECT COUNT(*) FROM users WHERE last_seen>=?", day),
        "active_7d": await s("SELECT COUNT(*) FROM users WHERE last_seen>=?", week),
        "new_24h": await s("SELECT COUNT(*) FROM users WHERE joined_at>=?", day),
        "blocked": await s("SELECT COUNT(*) FROM users WHERE blocked_bot=1"),
        "banned": await s("SELECT COUNT(*) FROM users WHERE banned=1"),
        "dl_total": await s("SELECT COUNT(*) FROM log WHERE status!='failed'"),
        "dl_24h": await s("SELECT COUNT(*) FROM log WHERE ts>=? AND status!='failed'", day),
        "cached_24h": await s("SELECT COUNT(*) FROM log WHERE ts>=? AND status='cached'", day),
        "failed_24h": await s("SELECT COUNT(*) FROM log WHERE ts>=? AND status='failed'", day),
        "cache_entries": await s("SELECT COUNT(*) FROM cache"),
        "by_platform_7d": [(r["platform"], r["n"]) for r in rows],
    }
