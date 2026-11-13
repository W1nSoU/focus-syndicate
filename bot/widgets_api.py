from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Optional

import aiohttp

logger = logging.getLogger("focus.widgets_api")


class BotWidgetsClient:
    """Thin async client for Telegram Bot API 10.4 HTML Widget methods."""

    def __init__(self, token: str) -> None:
        self.token = token
        self.base_url = f"https://api.telegram.org/bot{token}"
        self._session: Optional[aiohttp.ClientSession] = None
        self._rate_sem = asyncio.Semaphore(20)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=25)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        session = await self._get_session()
        async with self._rate_sem:
            async with session.post(f"{self.base_url}/{method}", json=payload) as resp:
                data = await resp.json(content_type=None)
                if not data.get("ok"):
                    desc = str(data.get("description", "Unknown Bot API error"))
                    if "message is not modified" in desc.lower():
                        return data
                    raise RuntimeError(f"Telegram API {method} failed ({data.get('error_code')}): {desc}")
                return data

    async def get_updates(
        self, offset: int = 0, timeout: int = 20, allowed_updates: Optional[list[str]] = None
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "offset": offset,
            "timeout": timeout,
            "allowed_updates": allowed_updates or ["message", "callback_query", "widget_query"],
        }
        session = await self._get_session()
        async with session.post(
            f"{self.base_url}/getUpdates",
            json=payload,
            timeout=aiohttp.ClientTimeout(total=timeout + 10),
        ) as resp:
            data = await resp.json(content_type=None)
            if not data.get("ok"):
                logger.warning("getUpdates error: %s", data)
                return []
            return list(data.get("result") or [])

    async def send_widget(
        self,
        chat_id: int,
        html: str,
        chat_data: dict[str, Any] | str = "",
        width: Optional[int] = None,
        height: Optional[int] = None,
        allow_queries: bool = True,
        caption: str = "",
        parse_mode: str = "HTML",
    ) -> dict[str, Any]:
        serialized = chat_data if isinstance(chat_data, str) else json.dumps(chat_data, ensure_ascii=False, separators=(",", ":"))
        if len(serialized.encode("utf-8")) > 1024:
            raise ValueError("chat_data exceeds 1024-byte Bot API 10.4 limit")
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "html": html,
            "allow_queries": allow_queries,
        }
        if width is not None and width > 0:
            payload["width"] = max(200, int(width))
        if height is not None and height > 0:
            payload["height"] = max(50, min(600, int(height)))
        if caption:
            payload["caption"] = caption[:1024]
            if parse_mode:
                payload["parse_mode"] = parse_mode
        if serialized:
            payload["chat_data"] = serialized
        res = await self.call("sendWidget", payload)
        return res["result"]

    async def edit_message_widget_data(
        self,
        chat_id: int,
        message_id: int,
        chat_data: dict[str, Any] | str,
    ) -> bool:
        serialized = chat_data if isinstance(chat_data, str) else json.dumps(chat_data, ensure_ascii=False, separators=(",", ":"))
        if len(serialized.encode("utf-8")) > 1024:
            serialized = serialized[:1020]
        try:
            await self.call(
                "editMessageWidgetData",
                {"chat_id": chat_id, "message_id": message_id, "chat_data": serialized},
            )
            return True
        except Exception as exc:
            logger.debug("editMessageWidgetData skipped for %s/%s: %s", chat_id, message_id, exc)
            return False

    async def answer_widget_query(self, widget_query_id: str, data: str = "") -> bool:
        payload: dict[str, Any] = {"widget_query_id": widget_query_id}
        if data:
            payload["data"] = data[:1024]
        try:
            await self.call("answerWidgetQuery", payload)
            return True
        except Exception as exc:
            logger.warning("answerWidgetQuery error: %s", exc)
            return False


def extract_widget_query_fields(wq: dict[str, Any]) -> tuple[str, dict[str, Any], Optional[int], Optional[int], str]:
    """Extracts (query_id, from_user, chat_id, message_id, data_str) from a Bot API 10.4 WidgetQuery dict."""
    query_id = str(wq.get("id", ""))
    from_user = wq.get("from") or {}
    msg = wq.get("message") or {}
    chat_id = msg.get("chat", {}).get("id") if isinstance(msg.get("chat"), dict) else None
    message_id = msg.get("message_id")
    raw_data = wq.get("data")
    if isinstance(raw_data, dict):
        data_str = str(raw_data.get("data") or "")
    else:
        data_str = str(raw_data or "")
    return query_id, from_user, chat_id, message_id, data_str
