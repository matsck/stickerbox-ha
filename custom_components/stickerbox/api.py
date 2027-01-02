"""A small client for Stickerbox's API."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import aiohttp

TIMEOUT = aiohttp.ClientTimeout(total=15)
MAX_BODY = 1 << 20
_PRINT_ID = re.compile(r"^[0-9a-f]{1,64}\Z")


class StickerboxError(Exception):
    """Stickerbox answered with an error worth showing."""


class CannotConnect(StickerboxError):
    """Stickerbox isn't reachable at that address."""


class InvalidAuth(StickerboxError):
    """Stickerbox refused the key."""


class NotStickerbox(StickerboxError):
    """Something answered, but not like Stickerbox."""


class StickerboxClient:
    """Talks to one Stickerbox with an API key."""

    def __init__(self, session: aiohttp.ClientSession, url: str, api_key: str) -> None:
        self._session = session
        self.url = url.rstrip("/")
        self._key = api_key

    async def _request(self, method: str, path: str, json_body: Any = None) -> Any:
        headers = {"Authorization": f"Bearer {self._key}"}
        try:
            async with self._session.request(
                method, f"{self.url}{path}", json=json_body, headers=headers, timeout=TIMEOUT
            ) as resp:
                raw = await resp.content.read(MAX_BODY + 1)
                if len(raw) > MAX_BODY:
                    raise NotStickerbox("answer too large")
                try:
                    data = await asyncio.get_running_loop().run_in_executor(None, _loads, raw)
                except ValueError:
                    data = None
                if resp.status == 401:
                    raise InvalidAuth
                if resp.status >= 400:
                    msg = data.get("error") if isinstance(data, dict) else None
                    if isinstance(msg, str) and msg:
                        raise StickerboxError(msg[:300])
                    raise NotStickerbox(f"HTTP {resp.status}")
                if data is None:
                    raise NotStickerbox("not JSON")
                return data
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            raise CannotConnect(str(err)) from err

    async def status(self) -> dict[str, Any]:
        data = await self._request("GET", "/api/status")
        if not isinstance(data, dict) or "queue" not in data or "online" not in data:
            raise NotStickerbox("no Stickerbox status")
        return data

    async def queue(self) -> dict[str, Any]:
        data = await self._request("GET", "/api/queue")
        if not isinstance(data, dict):
            raise NotStickerbox("no print queue")
        return data

    async def set_queue_paused(self, paused: bool) -> None:
        await self._request("PUT", "/api/queue-paused", {"paused": paused})

    async def cancel_print(self, print_id: str) -> None:
        if not _PRINT_ID.match(print_id):
            raise NotStickerbox("odd print id")
        await self._request("POST", f"/api/queue/{print_id}/cancel")

    async def clear_finished(self) -> None:
        await self._request("POST", "/api/queue-clear")

    async def bridge_status(self) -> dict[str, Any]:
        data = await self._request("GET", "/api/homeassistant")
        if not isinstance(data, dict):
            raise NotStickerbox("no bridge status")
        return data

    async def set_bridge(self, ha_url: str, bridge_key: str, transport: str) -> dict[str, Any]:
        return await self._request(
            "PUT",
            "/api/homeassistant",
            {"url": ha_url, "key": bridge_key, "transport": transport, "set_by": "integration"},
        )

    async def remove_bridge(self) -> dict[str, Any]:
        return await self._request("DELETE", "/api/homeassistant")


def _loads(raw: bytes) -> Any:
    import json

    return json.loads(raw)
