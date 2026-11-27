from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Coroutine, Optional

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.templates import PLAYER_WIDGET_HTML, build_player_chat_data
from bot.widgets_api import BotWidgetsClient
from db.sqlite import fetchall_dicts, fetchone_dict
from engine.game import GameEngine, ROLE_LABELS_UA, STAGE_INFO
from engine.market import MarketEngine, compute_pnl

logger = logging.getLogger("focus.sync")


def build_player_main_keyboard(
    stage: int,
    has_syndicate: bool,
    role: str = "MEMBER",
    is_active: bool = True,
    allow_headhunt: bool = False,
    pending_duel_id: Optional[int] = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if not is_active:
        rows.append([InlineKeyboardButton(text="🔄 Оновити статус", callback_data="pl:menu")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    if pending_duel_id is not None:
        rows.append([
            InlineKeyboardButton(
                text="⚖️ Зробити вибір (Split or Steal)",
                callback_data=f"pl:duel_open:{pending_duel_id}",
            )
        ])

    rows.append([
        InlineKeyboardButton(text="👤 Профіль", callback_data="pl:profile"),
        InlineKeyboardButton(text="🏢 Команда", callback_data="pl:team"),
    ])

    if stage == 0 and not has_syndicate:
        rows.append([
            InlineKeyboardButton(text="➕ Створення команди", callback_data="pl:syn_new"),
            InlineKeyboardButton(text="🔑 Увійти за кодом", callback_data="pl:syn_join"),
        ])
    elif stage == 2 and has_syndicate:
        rows.append([
            InlineKeyboardButton(text="⚡ Криза", callback_data="pl:crisis"),
            InlineKeyboardButton(text="🤝 Синергія", callback_data="pl:synergy"),
        ])
    elif stage == 4 and has_syndicate and role == "CEO" and allow_headhunt:
        rows.append([
            InlineKeyboardButton(text="💸 Запит на купівлю гравця", callback_data="pl:hh_ask"),
        ])

    rows.append([InlineKeyboardButton(text="🔄 Оновити", callback_data="pl:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


STAKE_OPTIONS = [
    ("100000", "100k"),
    ("250000", "250k"),
    ("500000", "500k"),
    ("ALL_IN", "ALL-IN"),
]
LEVERAGE_OPTIONS = (1, 3, 5)


def build_trade_keyboard(
    pitch: Optional[dict[str, Any]],
    open_pos: Optional[dict[str, Any]],
    is_own_team: bool,
    selected_stake: str = "250000",
    selected_leverage: int = 5,
) -> Optional[InlineKeyboardMarkup]:
    if not pitch or pitch["status"] != "RUNNING":
        return InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏠 В головне меню", callback_data="pl:menu")]]
        )
    if is_own_team:
        return InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏠 В головне меню", callback_data="pl:menu")]]
        )
    if open_pos:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="💰 Закрити позицію", callback_data="pl:close")],
            ]
        )
    stake_row = [
        InlineKeyboardButton(
            text=("✅ " + lbl) if val == selected_stake else lbl,
            callback_data=f"pl:stake:{val}",
        )
        for val, lbl in STAKE_OPTIONS
    ]
    lev_row = [
        InlineKeyboardButton(
            text=(f"✅ x{lv}") if lv == selected_leverage else f"x{lv}",
            callback_data=f"pl:lev:{lv}",
        )
        for lv in LEVERAGE_OPTIONS
    ]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            stake_row,
            lev_row,
            [
                InlineKeyboardButton(text="🟢 LONG", callback_data="pl:open_sel:L"),
                InlineKeyboardButton(text="🔴 SHORT", callback_data="pl:open_sel:S"),
            ],
        ]
    )


def format_player_menu_text(state: dict[str, Any], player: dict[str, Any], syndicate: Optional[dict[str, Any]]) -> str:
    import html as _html

    is_active = bool(state.get("is_active", 0))
    stage = int(state.get("stage", 0))
    if not is_active:
        return (
            "💼 <b>FOCUS SYNDICATE</b>\n\n"
            "🔴 <b>Гра ще не розпочалась або зупинена.</b>\n"
            "Зачекайте на старт від ведучого."
        )
    stage_title, stage_desc = STAGE_INFO.get(stage, ("FOCUS SYNDICATE", ""))
    role_ua = ROLE_LABELS_UA.get(player.get("role", "MEMBER"), "👤 Учасник")
    team_lbl = f"«{_html.escape(syndicate['name'])}»" if syndicate else "Одинак (без команди)"
    extra_block = ""
    if stage == 1:
        case_txt = (state.get("case_text") or "").strip()
        if case_txt:
            extra_block = f"\n\n📋 <b>БІЗНЕС-КЕЙС ЕТАПУ 1:</b>\n«<i>{_html.escape(case_txt)}</i>»"
    elif stage == 2:
        crisis_txt = (state.get("crisis_text") or "⚡ Блекаут + колапс логістики! Виживуть тільки альянси.").strip()
        res_txt = _html.escape(str((syndicate or {}).get("resource_name") or "—"))
        extra_block = (
            f"\n\n⚡ <b>КРИЗА РАУНДУ:</b>\n«<i>{_html.escape(crisis_txt)}</i>»"
            + (f"\n📦 <b>Ресурс вашої команди:</b> <b>{res_txt}</b>" if syndicate else "")
        )
    return (
        f"💼 <b>FOCUS SYNDICATE</b>\n"
        f"📍 <b>{stage_title}</b>\n"
        f"<i>{stage_desc}</i>"
        f"{extra_block}\n\n"
        f"💰 Ваш баланс: <b>{int(player['wallet']):,} FD</b>\n"
        f"🏢 Команда: <b>{team_lbl}</b> · {role_ua}"
    )


def format_trade_text(
    player: dict[str, Any],
    pitch: dict[str, Any],
    open_pos: Optional[dict[str, Any]],
    live_pnl: int,
    is_own_team: bool,
    ticker_label: str,
    selected_leverage: int = 5,
    est_exit_price: Optional[float] = None,
) -> str:
    cur_price = float(pitch["current_price"])
    status_icon = "🟢 LIVE" if pitch["status"] == "RUNNING" else "⏸ ПАУЗА"
    header = (
        f"📈 <b>ТОРГИ: {ticker_label}</b> ({status_icon})\n"
        f"📋 Кейс: <i>{pitch.get('case_title') or 'Бізнес-пітч'}</i>\n"
        f"💵 Mid-ціна стакана: <b>{cur_price:.3f} FD</b>\n"
        f"💼 Ваш вільний баланс: <b>{int(player['wallet']):,} FD</b>\n"
    )
    if is_own_team:
        return header + "\n🎤 <i>Виступає ваша команда! Ви не можете торгувати проти своїх, але отримуєте 2% роялті з кожної першої угоди гравця зали.</i>"
    if open_pos:
        sign = "+" if live_pnl >= 0 else ""
        emoji = "📈" if live_pnl >= 0 else "📉"
        exit_lbl = f"{est_exit_price:.3f}" if est_exit_price is not None else f"{cur_price:.3f}"
        return (
            header
            + f"\n🔔 <b>Відкрита позиція:</b> {open_pos['side']} <b>{int(open_pos['margin']):,} FD</b> (x{open_pos['leverage']})\n"
            + f"• Вхід (VWAP): <b>{float(open_pos['entry_price']):.3f}</b> | Вихід у стакан: <b>{exit_lbl}</b>\n"
            + f"• Ліквідація: <b>{float(open_pos['liq_price']):.3f}</b>\n"
            + f"{emoji} <b>Реальний PNL (стакан): {sign}{live_pnl:,} FD</b>"
        )
    return header + f"⚡ Плече: <b>x{selected_leverage}</b>\n\nОберіть ставку, плече та напрямок <b>LONG</b> (успіх) або <b>SHORT</b> (провал):"


class GameSyncHub:
    """Coordinates live Telegram inline UIs, 1-second PnL updates, and WebSocket broadcasts."""

    def __init__(
        self,
        bot: Bot,
        widgets: BotWidgetsClient,
        game: GameEngine,
        market: MarketEngine,
        ws_broadcast: Callable[[str, dict[str, Any]], Coroutine[Any, Any, None]],
        admin_tg_ids: Optional[set[int]] = None,
    ) -> None:
        self.bot = bot
        self.widgets = widgets
        self.game = game
        self.market = market
        self.ws_broadcast = ws_broadcast
        self.admin_tg_ids: set[int] = set(admin_tg_ids or set())
        self._last_pnl_push: float = 0.0
        self._last_trade_render: dict[int, str] = {}
        self._retry_until: dict[int, float] = {}
        self._selected_stake: dict[int, str] = {}
        self._selected_leverage: dict[int, int] = {}
        self._send_sem = asyncio.Semaphore(15)

    def clear_runtime_state(self) -> None:
        """Повністю очищує in-memory кеші рендерингу та вибору ставок (при скиданні гри)."""
        self._last_trade_render.clear()
        self._retry_until.clear()
        self._selected_stake.clear()
        self._selected_leverage.clear()

    async def _run_throttled(self, coros: list[Coroutine[Any, Any, Any]]) -> None:
        if not coros:
            return

        async def _guarded(coro: Coroutine[Any, Any, Any]) -> None:
            async with self._send_sem:
                try:
                    await coro
                except Exception as exc:
                    logger.debug("Throttled broadcast task error: %s", exc)
                await asyncio.sleep(0.04)

        await asyncio.gather(*(_guarded(c) for c in coros), return_exceptions=True)

    async def send_player_main_menu(
        self,
        tg_id: int,
        force_new_message: bool = False,
        edit_message_id: Optional[int] = None,
    ) -> None:
        state = await self.game.get_state()
        player = await self.game.get_player(tg_id)
        if not player or player.get("is_test"):
            return
        syn = await self.game.get_syndicate_details(int(player["syndicate_id"])) if player.get("syndicate_id") else None
        stage = int(state.get("stage", 0))
        allow_hh = False
        if stage == 4 and player.get("syndicate_id") and player.get("role") == "CEO":
            allow_hh = await self.game.is_syndicate_eligible_for_headhunt(int(player["syndicate_id"]))
        pending_duel = await self.game.get_active_duel_for_ceo(tg_id)
        pending_duel_id = int(pending_duel["id"]) if pending_duel else None
        text = format_player_menu_text(state, player, syn)
        kb = build_player_main_keyboard(
            stage=stage,
            has_syndicate=bool(player.get("syndicate_id")),
            role=str(player.get("role", "MEMBER")),
            is_active=bool(state.get("is_active", 0)),
            allow_headhunt=allow_hh,
            pending_duel_id=pending_duel_id,
        )
        msg_id = edit_message_id or player.get("widget_message_id")
        if not force_new_message and msg_id:
            try:
                await self.bot.edit_message_text(
                    chat_id=tg_id,
                    message_id=int(msg_id),
                    text=text,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
                return
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return
            except Exception:
                pass
        try:
            sent = await self.bot.send_message(tg_id, text, reply_markup=kb, parse_mode="HTML")
            if sent and getattr(sent, "message_id", None):
                await self.game.set_player_widget_msg(tg_id, tg_id, int(sent.message_id), "inline_menu")
        except Exception as exc:
            logger.debug("send_player_main_menu failed for %s: %s", tg_id, exc)

    async def _is_player_on_stage(self, tg_id: int, player: dict[str, Any], pitch: dict[str, Any]) -> bool:
        if pitch.get("is_duel"):
            state = await self.game.get_state()
            if state.get("active_duel_id"):
                async with self.game.db.connect() as db:
                    duel = await fetchone_dict(
                        db, "SELECT syndicate_a, syndicate_b FROM duel_sessions WHERE id = ?", (state["active_duel_id"],)
                    )
                if duel and player.get("syndicate_id") in (duel["syndicate_a"], duel["syndicate_b"]):
                    return True
            return False
        return bool(player.get("syndicate_id") is not None and player["syndicate_id"] == pitch["syndicate_id"])

    async def _get_pitch_ticker_label(self, pitch: dict[str, Any]) -> str:
        if pitch.get("is_duel"):
            state = await self.game.get_state()
            if state.get("active_duel_id"):
                async with self.game.db.connect() as db:
                    duel = await fetchone_dict(
                        db,
                        """
                        SELECT sa.name AS name_a, sb.name AS name_b
                        FROM duel_sessions d
                        JOIN syndicates sa ON sa.id = d.syndicate_a
                        JOIN syndicates sb ON sb.id = d.syndicate_b
                        WHERE d.id = ?
                        """,
                        (state["active_duel_id"],),
                    )
                if duel:
                    return f"{duel['name_a']} vs {duel['name_b']}"
        return str(pitch.get("syndicate_name") or "Команда")

    async def send_or_update_trade_message(
        self,
        tg_id: int,
        force_new: bool = False,
        pitch: Optional[dict[str, Any]] = None,
        ticker_label: Optional[str] = None,
    ) -> None:
        if tg_id in self.admin_tg_ids:
            return
        now = time.time()
        if now < self._retry_until.get(tg_id, 0):
            return

        if pitch is None:
            pitch = await self.market.get_active_pitch()
        if not pitch or pitch["status"] not in ("RUNNING", "PAUSED"):
            return

        player = await self.game.get_player(tg_id)
        if not player or player.get("is_test"):
            return

        async with self.game.db.connect() as db:
            open_pos = await fetchone_dict(
                db,
                "SELECT * FROM positions WHERE pitch_id = ? AND tg_id = ? AND status = 'OPEN'",
                (pitch["id"], tg_id),
            )

        live_pnl = 0
        est_exit: Optional[float] = None
        if open_pos:
            live_pnl, est_exit = await self.market.estimate_position_live(pitch, open_pos)

        is_own = await self._is_player_on_stage(tg_id, player, pitch)
        if ticker_label is None:
            ticker_label = await self._get_pitch_ticker_label(pitch)

        selected_stake = self._selected_stake.get(tg_id, "250000")
        selected_leverage = self._selected_leverage.get(tg_id, 5)
        text = format_trade_text(
            player,
            pitch,
            open_pos,
            live_pnl,
            is_own,
            ticker_label,
            selected_leverage=selected_leverage,
            est_exit_price=est_exit,
        )
        kb = build_trade_keyboard(
            pitch,
            open_pos,
            is_own,
            selected_stake=selected_stake,
            selected_leverage=selected_leverage,
        )

        render_sig = f"{text}|{pitch['status']}|{bool(open_pos)}|{is_own}|{selected_stake}|{selected_leverage}"
        msg_id = player.get("trade_message_id")
        if not force_new and msg_id:
            if self._last_trade_render.get(tg_id) == render_sig:
                return
            try:
                await self.bot.edit_message_text(
                    chat_id=tg_id,
                    message_id=int(msg_id),
                    text=text,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
                self._last_trade_render[tg_id] = render_sig
                return
            except TelegramRetryAfter as exc:
                self._retry_until[tg_id] = time.time() + float(exc.retry_after) + 0.5
                return
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    self._last_trade_render[tg_id] = render_sig
                    return
                if "message to edit not found" not in str(exc).lower():
                    return
            except Exception:
                return

        for attempt in range(2):
            try:
                sent = await self.bot.send_message(tg_id, text, reply_markup=kb, parse_mode="HTML")
                if sent and getattr(sent, "message_id", None):
                    await self.game.set_player_trade_msg(tg_id, int(sent.message_id))
                    self._last_trade_render[tg_id] = render_sig
                return
            except TelegramRetryAfter as exc:
                wait_s = min(5.0, float(exc.retry_after) + 0.3)
                self._retry_until[tg_id] = time.time() + wait_s
                if attempt == 0:
                    await asyncio.sleep(wait_s)
                    continue
                return
            except Exception as exc:
                logger.debug("send_or_update_trade_message failed for %s: %s", tg_id, exc)
                return

    async def broadcast_trading_started(
        self,
        pitch: Optional[dict[str, Any]] = None,
        exclude_tg_ids: Optional[set[int]] = None,
    ) -> None:
        if pitch is None:
            pitch = await self.market.get_active_pitch()
        if not pitch:
            return
        self._last_trade_render.clear()
        ticker_label = await self._get_pitch_ticker_label(pitch)
        skip_ids = set(self.admin_tg_ids)
        if exclude_tg_ids:
            skip_ids.update(exclude_tg_ids)
        if pitch.get("is_duel"):
            active_duel = await self.game.get_active_duel_details()
            if active_duel:
                skip_ids.add(int(active_duel["ceo_a_tg_id"]))
                skip_ids.add(int(active_duel["ceo_b_tg_id"]))

        players = await self.game.get_all_players(include_test=False, exclude_tg_ids=skip_ids)
        coros = [
            self.send_or_update_trade_message(
                int(p["tg_id"]), force_new=True, pitch=pitch, ticker_label=ticker_label
            )
            for p in players
        ]
        await self._run_throttled(coros)

    async def broadcast_trading_closed(self, stop_result: dict[str, Any]) -> None:
        """Disables LONG/SHORT buttons and delivers round PnL + total balance to every player."""
        pitch = stop_result.get("pitch") or {}
        ticker_label = await self._get_pitch_ticker_label(pitch) if pitch else "Команда"
        final_price = float(stop_result.get("final_price", 1.0))
        summaries = {int(s["tg_id"]): s for s in (stop_result.get("player_summaries") or [])}
        players = await self.game.get_all_players(include_test=False, exclude_tg_ids=self.admin_tg_ids)
        back_kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏠 В головне меню", callback_data="pl:menu")]]
        )

        async def _notify_one(p: dict[str, Any]) -> None:
            tid = int(p["tg_id"])
            summary = summaries.get(tid, {"round_pnl": 0, "wallet": int(p["wallet"])})
            rpnl = int(summary["round_pnl"])
            wallet = int(summary["wallet"])
            sign = "+" if rpnl >= 0 else ""
            text = (
                f"🏁 <b>Торги по команді «{ticker_label}» завершено!</b>\n\n"
                f"• Підсумковий курс: <b>{final_price:.3f} FD</b>\n"
                f"• Ваш результат за раунд (PNL): <b>{sign}{rpnl:,} FD</b>\n"
                f"• Загальний баланс: <b>{wallet:,} FD</b>\n\n"
                f"<i>Позиції закрито. Кнопки LONG та SHORT деактивовані.</i>"
            )
            msg_id = p.get("trade_message_id")
            if msg_id:
                try:
                    await self.bot.edit_message_text(
                        chat_id=tid,
                        message_id=int(msg_id),
                        text=text,
                        reply_markup=back_kb,
                        parse_mode="HTML",
                    )
                    await self.game.set_player_trade_msg(tid, None)
                    return
                except Exception:
                    pass
            try:
                await self.bot.send_message(tid, text, reply_markup=back_kb, parse_mode="HTML")
            except Exception:
                pass
            await self.game.set_player_trade_msg(tid, None)

        await self._run_throttled([_notify_one(p) for p in players])

    async def broadcast_duel_result(self, duel_res: dict[str, Any]) -> None:
        """Надсилає підсумок дуелі Split or Steal усім гравцям (і дуелянтам, і залу)."""
        import html as _html

        na = _html.escape(str(duel_res.get("name_a") or "Команда А"))
        nb = _html.escape(str(duel_res.get("name_b") or "Команда Б"))
        ca = "🤝 ПОДІЛИТИ" if duel_res.get("choice_a") == "SPLIT" else "🥷 ЗАБРАТИ ВСЕ"
        cb = "🤝 ПОДІЛИТИ" if duel_res.get("choice_b") == "SPLIT" else "🥷 ЗАБРАТИ ВСЕ"
        pot = int(duel_res.get("pot") or 3_000_000)
        half = pot // 2
        outcome_map = {
            "BOTH_SPLIT": f"🤝 <b>Обидві команди поділили!</b> Кожна отримала по <b>+{half:,} FD</b>.",
            "A_STEALS": f"🥷 <b>«{na}» ЗАБРАЛИ ВЕСЬ БАНК ({pot:,} FD)!</b> «{nb}» отримує 0 FD.",
            "B_STEALS": f"🥷 <b>«{nb}» ЗАБРАЛИ ВЕСЬ БАНК ({pot:,} FD)!</b> «{na}» отримує 0 FD.",
            "BOTH_STEAL": f"💥 <b>Обидві команди спробували вкрасти!</b> Весь банк <b>{pot:,} FD</b> згорів!",
        }
        outcome_txt = outcome_map.get(str(duel_res.get("outcome") or ""), "")
        text = (
            f"🎭 <b>РЕЗУЛЬТАТ SPLIT OR STEAL: {na} vs {nb}</b>\n\n"
            f"• {na}: <b>{ca}</b>\n"
            f"• {nb}: <b>{cb}</b>\n\n"
            f"{outcome_txt}"
        )
        players = await self.game.get_all_players(include_test=False, exclude_tg_ids=self.admin_tg_ids)

        async def _send_one(tid: int) -> None:
            try:
                await self.bot.send_message(tid, text, parse_mode="HTML")
            except Exception:
                pass

        await self._run_throttled([_send_one(int(p["tg_id"])) for p in players])

    async def broadcast_stage_announcement(self, text: str) -> None:
        players = await self.game.get_all_players(include_test=False, exclude_tg_ids=self.admin_tg_ids)
        await self._run_throttled([self.send_player_main_menu(int(p["tg_id"]), force_new_message=False) for p in players])

    async def broadcast_all_menus(self, force_new: bool = False) -> None:
        players = await self.game.get_all_players(include_test=False, exclude_tg_ids=self.admin_tg_ids)
        await self._run_throttled(
            [self.send_player_main_menu(int(p["tg_id"]), force_new_message=force_new) for p in players]
        )

    # --- Backward-compatible aliases & WebSocket broadcasts ---
    async def send_or_refresh_widget(self, tg_id: int, force_new_message: bool = False) -> None:
        if tg_id in self.admin_tg_ids:
            return
        state = await self.game.get_state()
        if state.get("phase") == "TRADING":
            await self.send_or_update_trade_message(tg_id, force_new=force_new_message)
        else:
            await self.send_player_main_menu(tg_id, force_new_message=force_new_message)

    async def broadcast_all_widgets(self) -> None:
        state = await self.game.get_state()
        if state.get("phase") == "TRADING":
            pitch = await self.market.get_active_pitch()
            if pitch and pitch["status"] in ("RUNNING", "PAUSED"):
                ticker_label = await self._get_pitch_ticker_label(pitch)
                players = await self.game.get_all_players(include_test=False, exclude_tg_ids=self.admin_tg_ids)
                coros = [
                    self.send_or_update_trade_message(int(p["tg_id"]), pitch=pitch, ticker_label=ticker_label)
                    for p in players if p.get("trade_message_id")
                ]
                await self._run_throttled(coros)
                return
        await self.broadcast_all_menus(force_new=False)

    async def push_open_positions_pnl(self, force: bool = False) -> None:
        """Pushes live 1-second PnL updates to all players with OPEN positions."""
        now = time.time()
        if not force and (now - self._last_pnl_push) < 0.95:
            return
        self._last_pnl_push = now

        async with self.game.db.connect() as db:
            gs = await fetchone_dict(db, "SELECT phase, active_pitch_id FROM game_state WHERE id = 1")
            if not gs or gs["phase"] != "TRADING" or not gs["active_pitch_id"]:
                return
            pitch = await self.market.get_active_pitch()
            if not pitch or pitch["status"] != "RUNNING":
                return
            rows = await fetchall_dicts(
                db,
                """
                SELECT DISTINCT p.tg_id
                FROM positions pos
                JOIN players p ON p.tg_id = pos.tg_id
                WHERE pos.pitch_id = ? AND pos.status = 'OPEN' AND p.is_test = 0 AND p.trade_message_id IS NOT NULL
                """,
                (gs["active_pitch_id"],),
            )
        rows = [r for r in rows if int(r["tg_id"]) not in self.admin_tg_ids]
        if not rows:
            return
        ticker_label = await self._get_pitch_ticker_label(pitch)
        await self._run_throttled(
            [self.send_or_update_trade_message(int(r["tg_id"]), pitch=pitch, ticker_label=ticker_label) for r in rows]
        )

    async def broadcast_web_snapshot(self, event_type: str = "state_sync", extra: Optional[dict[str, Any]] = None) -> None:
        state = await self.game.get_state()
        pitch = await self.market.get_active_pitch()
        if pitch and pitch.get("is_duel"):
            pitch["syndicate_name"] = await self._get_pitch_ticker_label(pitch)
        candles = await self.market.get_pitch_candles(pitch["id"]) if pitch else []
        orderbook = await self.market.get_active_orderbook_snapshot() if pitch else None
        open_stats = {"open_count": 0, "long_margin": 0, "short_margin": 0}
        if pitch:
            async with self.game.db.connect() as db:
                orows = await fetchall_dicts(
                    db,
                    "SELECT side, COALESCE(SUM(margin), 0) AS total_margin, COUNT(*) AS cnt "
                    "FROM positions WHERE pitch_id = ? AND status = 'OPEN' GROUP BY side",
                    (pitch["id"],),
                )
                for row in orows:
                    open_stats["open_count"] += int(row["cnt"])
                    if row["side"] == "LONG":
                        open_stats["long_margin"] = int(row["total_margin"])
                    elif row["side"] == "SHORT":
                        open_stats["short_margin"] = int(row["total_margin"])

        syndicates = await self.game.list_syndicates_with_totals()
        players = await self.game.get_all_players(include_test=False, exclude_tg_ids=self.admin_tg_ids)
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
        audience_winner = await self.game.get_audience_choice_winner()
        alliances = await self.game.list_synergy_alliances()
        payload: dict[str, Any] = {
            "type": event_type,
            "state": state,
            "pitch": pitch,
            "candles": candles,
            "orderbook": orderbook,
            "open_stats": open_stats,
            "syndicates": syndicates,
            "players_count": len(players),
            "top_players": players[:10],
            "duel": duel,
            "audience_winner": audience_winner,
            "alliances": alliances,
        }
        if extra:
            payload.update(extra)
        await self.ws_broadcast(event_type, payload)
