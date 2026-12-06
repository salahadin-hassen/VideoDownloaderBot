"""Client of the MGRAM ad network (https://mgram.biz), ported from Stickerify.

MGRAM pays the bot owner for every user who joins a sponsor channel ("tasks")
and for every ad impression ("reply ads", sent by MGRAM itself from the bot).
Every failure is treated as "no ads", so MGRAM problems never block downloads.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass

import aiohttp

log = logging.getLogger("mgram")
BASE_URL = "https://api.mgram.biz"


@dataclass(frozen=True)
class Task:
    id: int
    link: str
    button_text: str


@dataclass(frozen=True)
class Tasks:
    skip: bool
    tasks: tuple[Task, ...] = ()


NONE = Tasks(True)


class Mgram:
    def __init__(self, api_key: str, base_url: str = BASE_URL):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._session: aiohttp.ClientSession | None = None

    @classmethod
    def from_env(cls) -> "Mgram | None":
        key = os.getenv("MGRAM_API_KEY", "").strip()
        return cls(key) if key else None

    async def _post(self, path: str, body: dict) -> dict | None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6))
        try:
            async with self._session.post(
                self.base_url + path, json=body,
                headers={"Authorization": f"Bearer {self.api_key}"},
            ) as r:
                data = await r.json(content_type=None)
                if r.status != 200 or not isinstance(data, dict) or data.get("ok") is not True:
                    log.warning("MGRAM %s failed with HTTP %s: %s", path, r.status, str(data)[:300])
                    return None
                d = data.get("data")
                return d if isinstance(d, dict) else {}
        except Exception as e:  # network, JSON, timeout
            log.warning("MGRAM %s unreachable: %s", path, e)
            return None

    @staticmethod
    def _user(user) -> dict:
        body = {"user_id": user.id, "is_premium": bool(user.is_premium)}
        if user.language_code:
            body["language_code"] = user.language_code
        if user.first_name:
            body["first_name"] = user.first_name
        if user.username:
            body["username"] = user.username
        return body

    @staticmethod
    def _tasks(data: dict | None) -> Tasks:
        if data is None:
            return NONE
        tasks = tuple(
            Task(int(t.get("id") or 0), str(t["link"]), str(t.get("button_text") or "Join"))
            for t in data.get("tasks") or [] if isinstance(t, dict) and t.get("link")
        )
        skip = data.get("skip") is True or data.get("status") != "tasks" or not tasks
        return NONE if skip else Tasks(False, tasks)

    async def tasks(self, user) -> Tasks:
        return self._tasks(await self._post("/tasks", self._user(user)))

    async def check(self, user) -> Tasks:
        body = {"user_id": user.id}
        if user.language_code:
            body["language_code"] = user.language_code
        return self._tasks(await self._post("/tasks/check", body))

    async def show_reply_ad(self, user, message_id: int) -> bool:
        data = await self._post("/reply-ads/show", self._user(user) | {"message_id": message_id})
        if data is None:
            return False
        if data.get("shown") is not True:
            log.debug("MGRAM showed no ad: %s", data.get("reason"))
            return False
        return True

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()


client = Mgram.from_env()
