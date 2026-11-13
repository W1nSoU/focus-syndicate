from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Coroutine, Optional

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.templates import PLAYER_WIDGET_HTML, build_player_chat_data
from bot.widgets_api import BotWidgetsClient
from db.sqlite import fetchall_dicts, fetchone_dict
from engine.game import GameEngine
from engine.market import MarketEngine, compute_pnl

logger = logging.getLogger("focus.sync")


def build_legacy_keyboard(phase: str, has_syndicate: bool, has_open_pos: bool, paused: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if phase == "PRE_MARKET_LOCK":
        rows.append([InlineKeyboardButton(text="⏳ Скоро почнуться торги...", callback_data="noop")])
    elif phase == "TRADING":
        if has_open_pos:
            rows.append([InlineKeyboardButton(text="🔴 Закрити угоду", callback_data="leg:close")])
        elif not paused:
            rows.append([
                InlineKeyboardButton(text="🟢 LONG 250k · x5", callback_data="leg:open:L:250000:5"),
                InlineKeyboardButton(text="🔴 SHORT 250k · x5", callback_data="leg:open:S:250000:5"),
            ])
            rows.append([
                InlineKeyboardButton(text="🟢 LONG ALL-IN · x10", callback_data="leg:open:L:ALL_IN:10"),
                InlineKeyboardButton(text="🔴 SHORT ALL-IN · x10", callback_data="leg:open:S:ALL_IN:10"),
            ])
    elif not has_syndicate:
        rows.append([InlineKeyboardButton(text="➕ Створити синдикат", callback_data="leg:syn_new")])
        rows.append([InlineKeyboardButton(text="📷 Приєднатися за кодом", callback_data="leg:syn_join")])
    else:
        rows.append([InlineKeyboardButton(text="📷 Мій QR лідера", callback_data="leg:myqr")])
    rows.append([InlineKeyboardButton(text="🔄 Оновити", callback_data="leg:refresh")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


class GameSyncHub:
    """Coordinates Bot API 10.4 widget updates, legacy fallback, and WebSocket broadcasts."""

    def __init__(
        self,
        bot: Bot,
        widgets: BotWidgetsClient,
        game: GameEngine,
        market: MarketEngine,
        ws_broadcast: Callable[[str, dict[str, Any]], Coroutine[Any, Any, None]],
    ) -> None:
        self.bot = bot
        self.widgets = widgets
        self.game = game
        self.market = market
        self.ws_broadcast = ws_broadcast
        self._last_pnl_push: float = 0.0

    async def build_payload_for_player(self, tg_id: int) -> tuple[dict[str, Any], dict[str, Any], Optional[dict[str, Any]], Optional[dict[str, Any]]]:
        async with self.game.db.connect() as db:
            gs = await fetchone_dict(db, "SELECT * FROM game_state WHERE id = 1")
            player = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (tg_id,))
            if not player or not gs:
                raise ValueError("Player or state missing")

            syn = None
            if player["syndicate_id"]:
                syn = await self.game.get_syndicate_details(player["syndicate_id"])

            pitch = None
            open_pos = None
            live_pnl = 0
            if gs["active_pitch_id"]:
                pitch = await self.market.get_active_pitch()
                if pitch and pitch["status"] in ("RUNNING", "PAUSED"):
                    open_pos = await fetchone_dict(
                        db,
                        "SELECT * FROM positions WHERE pitch_id = ? AND tg_id = ? AND status = 'OPEN'",
                        (pitch["id"], tg_id),
                    )
                    if open_pos:
                        live_pnl = compute_pnl(
                            open_pos["side"],
                            int(open_pos["margin"]),
                            int(open_pos["leverage"]),
                            float(open_pos["entry_price"]),
                            float(pitch["current_price"]),
                        )

            duel = None
            if gs["phase"] == "DUEL" and gs["active_duel_id"]:
                duel = await fetchone_dict(
                    db,
                    """
                    SELECT d.*, sa.name AS name_a, sb.name AS name_b
                    FROM duel_sessions d
                    JOIN syndicates sa ON sa.id = d.syndicate_a
                    JOIN syndicates sb ON sb.id = d.syndicate_b
                    WHERE d.id = ?
                    """,
                    (gs["active_duel_id"],),
                )

            chat_data = build_player_chat_data(
                phase=gs["phase"],
                player=player,
                syndicate=syn,
                pitch=pitch,
                open_pos=open_pos,
                live_pnl=live_pnl,
                duel=duel,
            )
            return chat_data, player, pitch, open_pos

    async def send_or_refresh_widget(self, tg_id: int, force_new_message: bool = False) -> None:
        chat_data, player, pitch, open_pos = await self.build_payload_for_player(tg_id)
        if not force_new_message and player.get("widget_chat_id") and player.get("widget_message_id") and not player.get("legacy_mode"):
            ok = await self.widgets.edit_message_widget_data(
                int(player["widget_chat_id"]),
                int(player["widget_message_id"]),
                chat_data,
            )
            if ok:
                return

        if not player.get("legacy_mode"):
            try:
                msg = await self.widgets.send_widget(
                    chat_id=tg_id,
                    html=PLAYER_WIDGET_HTML,
                    chat_data=chat_data,
                    allow_queries=True,
                    caption="💼 <b>FOCUS SYNDICATE</b> — інтерактивний термінал (якщо віджет не відображається, оновіть Telegram або введіть /legacy)",
                )
                await self.game.set_player_widget_msg(tg_id, tg_id, int(msg["message_id"]), "terminal")
                return
            except Exception as exc:
                logger.warning("sendWidget failed for %s (%s), switching to legacy inline UI", tg_id, exc)
                await self.game.set_legacy_mode(tg_id, True)

        # Legacy inline fallback if Telegram client does not support Bot API 10.4
        gs = await self.game.get_state()
        paused = bool(pitch and pitch["status"] != "RUNNING")
        kb = build_legacy_keyboard(gs["phase"], bool(player.get("syndicate_id")), bool(open_pos), paused)
        text = (
            f"💼 <b>FOCUS SYNDICATE</b>\n"
            f"Баланс: <b>{int(player['wallet']):,} FD</b>\n"
            f"Етап: <b>{gs['phase']}</b>"
        )
        if open_pos and pitch:
            pnl = compute_pnl(open_pos["side"], int(open_pos["margin"]), int(open_pos["leverage"]), float(open_pos["entry_price"]), float(pitch["current_price"]))
            text += f"\nУгода: <b>{open_pos['side']} x{open_pos['leverage']}</b> | PnL: <b>{pnl:+,} FD</b>"
        await self.bot.send_message(tg_id, text, reply_markup=kb, parse_mode="HTML")

    async def broadcast_all_widgets(self) -> None:
        players = await self.game.get_all_players()
        tasks = []
        for p in players:
            if p.get("widget_chat_id") and p.get("widget_message_id") and not p.get("legacy_mode"):
                tasks.append(self.send_or_refresh_widget(int(p["tg_id"]), force_new_message=False))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def push_open_positions_pnl(self, force: bool = False) -> None:
        now = time.time()
        if not force and (now - self._last_pnl_push) < 2.3:
            return
        self._last_pnl_push = now

        async with self.game.db.connect() as db:
            gs = await fetchone_dict(db, "SELECT phase, active_pitch_id FROM game_state WHERE id = 1")
            if not gs or gs["phase"] != "TRADING" or not gs["active_pitch_id"]:
                return
            rows = await fetchall_dicts(
                db,
                "SELECT DISTINCT tg_id FROM positions WHERE pitch_id = ? AND status = 'OPEN'",
                (gs["active_pitch_id"],),
            )
        if not rows:
            return
        await asyncio.gather(*(self.send_or_refresh_widget(int(r["tg_id"])) for r in rows), return_exceptions=True)

    async def broadcast_web_snapshot(self, event_type: str = "state_sync", extra: Optional[dict[str, Any]] = None) -> None:
        state = await self.game.get_state()
        pitch = await self.market.get_active_pitch()
        candles = await self.market.get_pitch_candles(pitch["id"]) if pitch else []
        syndicates = await self.game.list_syndicates_with_totals()
        players = await self.game.get_all_players()
        duel = None
        if state.get("active_duel_id"):
            async with self.game.db.connect() as db:
                duel = await fetchone_dict(
                    db,
                    """
                    SELECT d.*, sa.name AS name_a, sb.name AS name_b
                    FROM duel_sessions d
                    JOIN syndicates sa ON sa.id = d.syndicate_a
                    JOIN syndicates sb ON sb.id = d.syndicate_b
                    WHERE d.id = ?
                    """,
                    (state["active_duel_id"],),
                )
        payload: dict[str, Any] = {
            "type": event_type,
            "state": state,
            "pitch": pitch,
            "candles": candles,
            "syndicates": syndicates,
            "players_count": len(players),
            "top_players": players[:10],
            "duel": duel,
        }
        if extra:
            payload.update(extra)
        await self.ws_broadcast(event_type, payload)
