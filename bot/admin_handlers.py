from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import Any, Optional

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.sync import GameSyncHub
from config import Settings, is_test_tg_id
from engine.game import GameEngine, HEADHUNT_FEE, ROLE_LABELS_UA, STAGE_INFO
from engine.market import MarketEngine

logger = logging.getLogger("focus.admin")

# Track running countdown tasks per pitch_id so only one timer controls a pitch
_ACTIVE_TIMERS: dict[int, asyncio.Task] = {}
# Track per-admin in-memory UI state (duel 2-team multi-select & temp crisis text)
_ADMIN_DUEL_PICKS: dict[int, list[int]] = {}
_ADMIN_TEMP_CRISIS: dict[int, str] = {}
# Store last admin duel monitor message so handlers can update it live
ADMIN_DUEL_MONITORS: dict[int, tuple[int, int]] = {}


def cancel_all_admin_timers() -> None:
    for task in list(_ACTIVE_TIMERS.values()):
        task.cancel()
    _ACTIVE_TIMERS.clear()


def _fmt_sec(sec: int) -> str:
    sec = max(0, sec)
    m, s = divmod(sec, 60)
    return f"{m:02d}:{s:02d}"


def build_home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🎮 Гра", callback_data="adm:game"),
                InlineKeyboardButton(text="⚙️ Налаштування", callback_data="adm:settings"),
            ],
            [
                InlineKeyboardButton(text="🧹 Очистити гру", callback_data="adm:reset_ask"),
                InlineKeyboardButton(text="🔄 Оновити", callback_data="adm:home"),
            ],
        ]
    )


async def render_home_text(
    game: GameEngine,
    market: MarketEngine,
    admin_tg_ids: Optional[set[int]] = None,
) -> str:
    state = await game.get_state()
    is_active = bool(state.get("is_active", 0))
    stage = int(state.get("stage", 0))
    syns = await game.list_syndicates_with_totals()
    eff_admins = admin_tg_ids if admin_tg_ids is not None else getattr(market, "admin_tg_ids", set())
    players = await game.get_all_players(exclude_tg_ids=eff_admins)
    pitch = await market.get_active_pitch()

    status_line = "🟢 <b>Гра активна</b>" if is_active else "🔴 <b>Гра не активна</b>"
    stage_title, stage_desc = STAGE_INFO.get(stage, ("Етап 0", ""))

    lines = [
        "🎛 <b>ПУЛЬТ АДМІНІСТРАТОРА — FOCUS SYNDICATE</b>",
        f"• Статус: {status_line}",
        f"• {stage_title}",
        f"• Гравців: <b>{len(players)}</b> | Команд: <b>{len(syns)}</b> | Старт: <b>{int(state.get('initial_balance', 1_000_000)):,} FD</b>",
        "",
        "<i>FOCUS SYNDICATE — інтерактивна бізнес-симуляція капіталів: команди заробляють FD через пітчі, синергії, дуелі довіри та живі торги на біржі.</i>",
    ]
    if is_active:
        lines.append(f"\n📌 <i>{html.escape(stage_desc)}</i>")
    if pitch and pitch["status"] in ("RUNNING", "PAUSED"):
        lines.append(
            f"\n📈 Активний графік: <b>{html.escape(pitch['syndicate_name'])}</b> "
            f"(ціна: <b>{pitch['current_price']:.3f}</b>, {pitch['status']})"
        )
    return "\n".join(lines)


async def send_admin_dashboard(
    target: Message | CallbackQuery,
    game: GameEngine,
    market: MarketEngine,
    edit: bool = False,
) -> None:
    text = await render_home_text(game, market)
    kb = build_home_keyboard()
    if edit and isinstance(target, CallbackQuery) and target.message:
        try:
            await target.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
            return
        except Exception:
            pass
    msg = target.message if isinstance(target, CallbackQuery) else target
    if msg:
        await msg.answer(text, reply_markup=kb, parse_mode="HTML")


async def send_deposit_decision_prompt(
    bot: Bot,
    chat_id: int,
    pitch: dict[str, Any],
    stage: int,
) -> None:
    dep = int(pitch.get("deposit_amount") or 0)
    royalty = int(pitch.get("royalty_paid") or 0)
    text = (
        f"⏹ <b>Спітч команди «{html.escape(pitch['syndicate_name'])}» завершено!</b>\n\n"
        f"• Спікер: <b>{html.escape(pitch['speaker_name'])}</b>\n"
        f"• Фінальна ціна графіка: <b>{float(pitch['current_price']):.3f} FD</b>\n"
        f"• Застава: <b>{dep:,} FD</b>\n"
        f"• Роялті 2% (нараховано команді автоматично): <b>+{royalty:,} FD</b>\n\n"
        f"❓ <b>Чи віддавати заставу команді, чи вона згорає?</b>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Віддати заставу (+1 млн)",
                    callback_data=f"adm:dep:{pitch['id']}:RET:{stage}",
                ),
                InlineKeyboardButton(
                    text="🔥 Застава згорає",
                    callback_data=f"adm:dep:{pitch['id']}:BURN:{stage}",
                ),
            ],
            [InlineKeyboardButton(text="⬅️ В меню етапу", callback_data=f"adm:s{stage}")],
        ]
    )
    try:
        await bot.send_message(chat_id, text, reply_markup=kb, parse_mode="HTML")
    except Exception as exc:
        logger.warning("Failed sending deposit prompt to admin %s: %s", chat_id, exc)


def create_admin_router(
    settings: Settings,
    game: GameEngine,
    market: MarketEngine,
    sync: GameSyncHub,
    pending_input: Optional[dict[int, str]] = None,
) -> Router:
    router = Router(name="admin")
    if pending_input is None:
        pending_input = {}

    def is_admin(user_id: int, username: Optional[str] = None) -> bool:
        ok = settings.is_admin_user(user_id, username)
        if ok:
            market.admin_tg_ids.add(int(user_id))
            sync.admin_tg_ids.add(int(user_id))
        return ok

    @router.message.outer_middleware()
    async def _admin_username_msg_mw(handler, event: Message, data: dict[str, Any]):
        if event.from_user:
            is_admin(event.from_user.id, event.from_user.username)
        return await handler(event, data)

    @router.callback_query.outer_middleware()
    async def _admin_username_cb_mw(handler, event: CallbackQuery, data: dict[str, Any]):
        if event.from_user:
            is_admin(event.from_user.id, event.from_user.username)
        return await handler(event, data)

    async def _edit_or_send(target: CallbackQuery | Message, text: str, kb: InlineKeyboardMarkup) -> Optional[Message]:
        if isinstance(target, CallbackQuery) and target.message:
            try:
                await target.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
                return target.message  # type: ignore[return-value]
            except Exception:
                return await target.message.answer(text, reply_markup=kb, parse_mode="HTML")
        msg = target.message if isinstance(target, CallbackQuery) else target
        if msg:
            return await msg.answer(text, reply_markup=kb, parse_mode="HTML")
        return None

    def _start_speech_timer(bot: Bot, chat_id: int, msg_id: int, pitch_id: int, stage: int, duration_sec: int, team_name: str, speaker_label: str) -> None:
        old = _ACTIVE_TIMERS.pop(pitch_id, None)
        if old:
            old.cancel()

        async def _runner() -> None:
            start_ts = time.time()
            last_drawn = -1
            try:
                while True:
                    elapsed = int(time.time() - start_ts)
                    rem = max(0, duration_sec - elapsed)
                    p_now = await market.get_active_pitch()
                    if not p_now or int(p_now["id"]) != pitch_id or p_now["status"] not in ("RUNNING", "PAUSED"):
                        return

                    # Update every 2 seconds (or last 5 seconds every 1s) to avoid Telegram flood limits
                    should_draw = (rem != last_drawn) and (rem <= 5 or rem % 2 == 0 or last_drawn == -1)
                    if should_draw:
                        last_drawn = rem
                        txt = (
                            f"⏱ <b>Таймер спітчу: {_fmt_sec(rem)}</b>\n\n"
                            f"🎤 На сцені: <b>{html.escape(team_name)}</b> ({html.escape(speaker_label)})\n"
                            f"📈 Курс: <b>{float(p_now['current_price']):.3f} FD</b> ({p_now['status']})\n\n"
                            f"<i>Торги у гравців активні. PNL оновлюється щосекунди.</i>"
                        )
                        kb = InlineKeyboardMarkup(
                            inline_keyboard=[
                                [
                                    InlineKeyboardButton(text="📈 ↑ (+7%)", callback_data=f"adm:mc_pitch:UP:{pitch_id}:{stage}"),
                                    InlineKeyboardButton(text="📉 ↓ (-7%)", callback_data=f"adm:mc_pitch:DOWN:{pitch_id}:{stage}"),
                                ],
                                [InlineKeyboardButton(text="⏹ Завершити спітч", callback_data=f"adm:pitch_stop:{pitch_id}:{stage}")],
                            ]
                        )
                        try:
                            await bot.edit_message_text(chat_id=chat_id, message_id=msg_id, text=txt, reply_markup=kb, parse_mode="HTML")
                        except Exception:
                            pass

                    if rem <= 0:
                        stop_res = await market.stop_pitch_trading(pitch_id)
                        await sync.broadcast_trading_closed(stop_res)
                        await sync.broadcast_web_snapshot("pitch_stopped", extra={"pitch_result": stop_res})
                        try:
                            await bot.edit_message_text(
                                chat_id=chat_id,
                                message_id=msg_id,
                                text=f"⏱ <b>Час вийшов (00:00)!</b> Спітч команди «{html.escape(team_name)}» зупинено.",
                                parse_mode="HTML",
                            )
                        except Exception:
                            pass
                        await send_deposit_decision_prompt(bot, chat_id, stop_res["pitch"], stage)
                        return

                    await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.exception("Speech timer error for pitch %s: %s", pitch_id, exc)
            finally:
                _ACTIVE_TIMERS.pop(pitch_id, None)

        _ACTIVE_TIMERS[pitch_id] = asyncio.create_task(_runner())

    # =========================================================================
    # HOME & /admin
    # =========================================================================
    @router.message(Command("admin"))
    async def cmd_admin(message: Message) -> None:
        if not message.from_user or not is_admin(message.from_user.id):
            await message.answer("⛔️ Доступ лише для адміністратора.")
            return
        pending_input.pop(message.from_user.id, None)
        await send_admin_dashboard(message, game, market)

    @router.callback_query(F.data == "adm:home")
    async def cb_home(cb: CallbackQuery) -> None:
        if not cb.from_user or not is_admin(cb.from_user.id):
            await cb.answer("⛔️", show_alert=True)
            return
        pending_input.pop(cb.from_user.id, None)
        await send_admin_dashboard(cb, game, market, edit=True)
        await cb.answer()

    # =========================================================================
    # SETTINGS MENU (Стоп / Старт / Зміна FD / Тест)
    # =========================================================================
    async def _show_settings(target: CallbackQuery | Message) -> None:
        state = await game.get_state()
        status = "🟢 Активна" if state.get("is_active") else "🔴 Не активна"
        text = (
            "⚙️ <b>НАЛАШТУВАННЯ ГРИ</b>\n\n"
            f"• Статус гри: <b>{status}</b>\n"
            f"• Стартовий баланс FD: <b>{int(state.get('initial_balance', 1_000_000)):,} FD</b>\n\n"
            "• <b>Старт</b> — запускає гру (Етап 0 Welcome + QR)\n"
            "• <b>Стоп</b> — вимикає дашборди та повністю скидає базу до початкового стану"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="▶️ Старт", callback_data="adm:start"),
                    InlineKeyboardButton(text="⏹ Стоп", callback_data="adm:stop_ask"),
                ],
                [InlineKeyboardButton(text="🧹 Очистити всю гру (новий івент)", callback_data="adm:reset_ask")],
                [InlineKeyboardButton(text="💰 Зміна кількості FD", callback_data="adm:set_fd")],
                [InlineKeyboardButton(text="🧪 Тест", callback_data="adm:test_menu")],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:home")],
            ]
        )
        await _edit_or_send(target, text, kb)

    async def _perform_full_reset(start_lobby: bool = False) -> None:
        """Повністю очищує всі команди, гравців, ставки, таймери та RAM-кеші."""
        cancel_all_admin_timers()
        _ADMIN_DUEL_PICKS.clear()
        _ADMIN_TEMP_CRISIS.clear()
        ADMIN_DUEL_MONITORS.clear()
        pending_input.clear()
        sync.clear_runtime_state()
        market.clear_runtime_state()
        await game.stop_game()
        if start_lobby:
            await game.start_game()
            await sync.broadcast_web_snapshot("game_started")
        else:
            await sync.broadcast_web_snapshot("game_stopped")

    @router.callback_query(F.data == "adm:settings")
    async def cb_settings(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        pending_input.pop(cb.from_user.id, None)
        await _show_settings(cb)
        await cb.answer()

    @router.callback_query(F.data == "adm:start")
    async def cb_start_game(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await game.start_game()
        await sync.broadcast_all_menus(force_new=False)
        await sync.broadcast_web_snapshot("game_started")
        await _show_settings(cb)
        await cb.answer("▶️ Гру запущено (Етап 0: Welcome & QR)")

    @router.callback_query(F.data == "adm:reset_ask")
    async def cb_reset_ask(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        syns = await game.list_syndicates_with_totals()
        players = await game.get_all_players(exclude_tg_ids=settings.admin_tg_ids)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🧹 Очистити і чекати на старт", callback_data="adm:reset_confirm:wait")],
                [InlineKeyboardButton(text="🚀 Очистити і одразу відкрити Етап 0 (QR)", callback_data="adm:reset_confirm:start")],
                [InlineKeyboardButton(text="⬅️ Скасувати", callback_data="adm:home")],
            ]
        )
        await _edit_or_send(
            cb,
            "🧹 <b>ОЧИЩЕННЯ ВСІЄЇ ГРИ</b>\n\n"
            f"Зараз у базі: <b>{len(players)}</b> гравців, <b>{len(syns)}</b> команд.\n"
            "Будуть <b>повністю видалені</b> всі гравці, команди, ставки, пітчі, синергії, дуелі та історія транзакцій.\n\n"
            "Оберіть дію:",
            kb,
        )
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:reset_confirm:"))
    async def cb_reset_confirm(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        mode = cb.data.split(":")[2]
        start_lobby = mode == "start"
        await _perform_full_reset(start_lobby=start_lobby)
        await send_admin_dashboard(cb, game, market, edit=True)
        if start_lobby:
            await cb.answer("🚀 Гру очищено! Етап 0 (QR) відкрито для нових гравців.")
        else:
            await cb.answer("🧹 Усю гру очищено! Очікує на старт.")

    @router.callback_query(F.data == "adm:stop_ask")
    async def cb_stop_ask(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="🔴 Так, скинути все та зупинити", callback_data="adm:stop_confirm"),
                ],
                [InlineKeyboardButton(text="⬅️ Скасувати", callback_data="adm:settings")],
            ]
        )
        await _edit_or_send(
            cb,
            "⚠️ <b>Увага! Підтвердіть зупинку гри.</b>\n\n"
            "Локальні дашборди будуть вимкнені, а всі гравці, команди, ставки та збереження будуть <b>повністю скинуті</b> до першочергового стану.",
            kb,
        )
        await cb.answer()

    @router.callback_query(F.data == "adm:stop_confirm")
    async def cb_stop_confirm(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await _perform_full_reset(start_lobby=False)
        await _show_settings(cb)
        await cb.answer("⏹ Гру зупинено. Дашборди вимкнені, база очищена.")

    @router.callback_query(F.data == "adm:set_fd")
    async def cb_set_fd(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        pending_input[cb.from_user.id] = "adm:set_fd"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:settings")]])
        await _edit_or_send(cb, "💰 <b>Введіть нову стартову суму FD</b> (ціле число, наприклад <code>1000000</code>):", kb)
        await cb.answer()

    # --- TEST SUBMENU ---
    async def _show_test_menu(target: CallbackQuery | Message) -> None:
        players = await game.get_all_players()
        syns = await game.list_syndicates_with_totals()
        test_p = sum(1 for p in players if p.get("is_test"))
        test_s = sum(1 for s in syns if s.get("is_test"))
        text = (
            "🧪 <b>ТЕСТОВІ ДАНІ</b>\n\n"
            f"• Тестових гравців: <b>{test_p}</b>\n"
            f"• Тестових команд: <b>{test_s}</b>\n\n"
            "<i>Тестова команда автоматично створюється з СЕО та Дипломатом для повної перевірки всіх етапів.</i>"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="➕ Додати тестового гравця", callback_data="adm:test:add_p"),
                    InlineKeyboardButton(text="➖ Видалити тестового гравця", callback_data="adm:test:del_p"),
                ],
                [
                    InlineKeyboardButton(text="🏢 Тестова команда", callback_data="adm:test:add_t"),
                    InlineKeyboardButton(text="🗑 Видалити тестову команду", callback_data="adm:test:del_t"),
                ],
                [InlineKeyboardButton(text="👤 Мій інтерфейс гравця", callback_data="adm:test:as_player")],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:settings")],
            ]
        )
        await _edit_or_send(target, text, kb)

    @router.callback_query(F.data == "adm:test_menu")
    async def cb_test_menu(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await _show_test_menu(cb)
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:test:"))
    async def cb_test_action(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        act = cb.data.split(":")[2]
        msg_toast = ""
        if act == "add_p":
            p = await game.add_test_player()
            msg_toast = f"✅ Додано: {p['full_name']}"
        elif act == "del_p":
            cnt = await game.remove_test_players()
            msg_toast = f"➖ Видалено тестових гравців (без команди): {cnt}"
        elif act == "add_t":
            s = await game.add_test_syndicate()
            msg_toast = f"✅ Створено команду «{s['name']}» (код {s['code_4']})"
        elif act == "del_t":
            cnt = await game.remove_test_syndicates()
            msg_toast = f"🗑 Видалено тестових команд: {cnt}"
        elif act == "as_player":
            await game.ensure_player(cb.from_user.id, cb.from_user.full_name, cb.from_user.username or "")
            await sync.send_player_main_menu(cb.from_user.id, force_new_message=True)
            await cb.answer("Інтерфейс гравця надіслано!")
            return
        await sync.broadcast_web_snapshot("test_updated")
        await _show_test_menu(cb)
        await cb.answer(msg_toast)

    # =========================================================================
    # GAME MENU (Зміна етапів / Керування торгами / Дашборди / Спікер / Команди / Гравці)
    # =========================================================================
    async def _show_game_menu(target: CallbackQuery | Message) -> None:
        state = await game.get_state()
        stage = int(state.get("stage", 0))
        stage_title, _ = STAGE_INFO.get(stage, ("Етап 0", ""))
        text = (
            "🎮 <b>МЕНЮ ГРИ</b>\n\n"
            f"📍 Поточний етап: <b>{stage_title}</b>\n"
            f"🖥 Режим екрану: <b>{state.get('board_mode', 'OFFLINE')}</b>"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Зміна Етапів", callback_data="adm:stages")],
                [
                    InlineKeyboardButton(text="📈 Керування торгами", callback_data="adm:trading"),
                    InlineKeyboardButton(text="🖥 Дашборди", callback_data="adm:dashboards"),
                ],
                [
                    InlineKeyboardButton(text="🎤 Обрати спікера", callback_data="adm:pick_speaker"),
                    InlineKeyboardButton(text="🏢 Команди", callback_data="adm:teams"),
                ],
                [InlineKeyboardButton(text="👥 Список гравців", callback_data="adm:players:0")],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:home")],
            ]
        )
        await _edit_or_send(target, text, kb)

    @router.callback_query(F.data == "adm:game")
    async def cb_game_menu(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        pending_input.pop(cb.from_user.id, None)
        await _show_game_menu(cb)
        await cb.answer()

    # --- TRADING CONTROL ---
    async def _show_trading_ctrl(target: CallbackQuery | Message) -> None:
        pitch = await market.get_active_pitch()
        if not pitch:
            text = "📈 <b>КЕРУВАННЯ ТОРГАМИ</b>\n\n<i>Наразі немає жодного створеного пітчу. Запустіть спітч у Етапі 1, 3 або 4.</i>"
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:game")]])
            await _edit_or_send(target, text, kb)
            return

        pause_btn = (
            InlineKeyboardButton(text="▶ Відновити графік", callback_data="adm:tr_resume")
            if pitch["status"] == "PAUSED"
            else InlineKeyboardButton(text="⏸ Пауза графіку", callback_data="adm:tr_pause")
        )
        text = (
            "📈 <b>КЕРУВАННЯ ТОРГАМИ</b>\n\n"
            f"• Команда: <b>{html.escape(pitch['syndicate_name'])}</b>\n"
            f"• Спікер: <b>{html.escape(pitch['speaker_name'])}</b>\n"
            f"• Поточна ціна: <b>{float(pitch['current_price']):.3f} FD</b>\n"
            f"• Статус: <b>{pitch['status']}</b>\n"
            f"• Обсяг: <b>{int(pitch.get('total_volume', 0)):,} FD</b> | Роялті: <b>{int(pitch.get('royalty_paid', 0)):,} FD</b>"
        )
        rows = []
        if pitch["status"] in ("RUNNING", "PAUSED"):
            rows.append([
                InlineKeyboardButton(text="📈 Імпульс ↑ (+7%)", callback_data="adm:tr_mc:UP"),
                InlineKeyboardButton(text="📉 Імпульс ↓ (-7%)", callback_data="adm:tr_mc:DOWN"),
            ])
            rows.append([pause_btn])
            rows.append([InlineKeyboardButton(text="⏹ Завершити поточні торги", callback_data=f"adm:pitch_stop:{pitch['id']}:{pitch.get('stage', 1)}")])
        rows.append([InlineKeyboardButton(text="🔄 Оновити", callback_data="adm:trading"), InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:game")])
        await _edit_or_send(target, text, InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data == "adm:tr_emerg")
    async def cb_tr_emerg(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="📈 Margin Call ↑ (+7%)", callback_data="adm:tr_mc:UP"),
                    InlineKeyboardButton(text="📉 Margin Call ↓ (-7%)", callback_data="adm:tr_mc:DOWN"),
                ],
                [InlineKeyboardButton(text="⬅️ Назад до керування торгами", callback_data="adm:trading")],
            ]
        )
        await _edit_or_send(
            cb,
            "⚡ <b>ІМПУЛЬС ГРАФІКА (MARGIN CALL ±7%)</b>\n\n"
            "Кожен клік зсуває ціну стакана на <b>±7%</b> (можна натискати кілька разів підряд):",
            kb,
        )
        await cb.answer()

    @router.callback_query(F.data == "adm:trading")
    async def cb_trading(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await _show_trading_ctrl(cb)
        await cb.answer()

    @router.callback_query(F.data.in_({"adm:tr_pause", "adm:tr_resume"}))
    async def cb_tr_pause_resume(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        paused = cb.data == "adm:tr_pause"
        await market.set_pitch_paused(paused)
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("pitch_paused" if paused else "pitch_resumed")
        await _show_trading_ctrl(cb)
        await cb.answer("⏸ На паузі" if paused else "▶ Відновлено")

    @router.callback_query(F.data.startswith("adm:tr_mc:"))
    async def cb_tr_mc(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        direction = cb.data.split(":")[2]
        try:
            res = await market.trigger_margin_call(direction)  # type: ignore[arg-type]
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("margin_call", {"margin_call": res})
        await _show_trading_ctrl(cb)
        arrow = "↑ +7%" if direction == "UP" else "↓ -7%"
        await cb.answer(f"⚡ {arrow} -> {float(res['price']):.3f} FD (лікв: {res['liquidated_count']})")

    @router.callback_query(F.data.startswith("adm:mc_pitch:"))
    async def cb_mc_pitch(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        _, _, direction, pitch_id_s, stage_s = cb.data.split(":")
        try:
            res = await market.trigger_margin_call(direction)  # type: ignore[arg-type]
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("margin_call", {"margin_call": res})
        arrow = "↑ +7%" if direction == "UP" else "↓ -7%"
        await cb.answer(f"⚡ {arrow} -> {float(res['price']):.3f} FD (лікв: {res['liquidated_count']})")

    # --- DASHBOARDS ---
    async def _show_dashboards(target: CallbackQuery | Message) -> None:
        state = await game.get_state()
        base_url = f"http://localhost:{settings.port}"
        theme = str(state.get("board_theme") or "DARK").upper()
        theme_lbl = "🌑 Темна (Focus)" if theme == "DARK" else "☀️ Світла"
        text = (
            "🖥 <b>ДАШБОРДИ ТА ПРОЕКТОР</b>\n\n"
            f"• Головний екран (авто-режим): <code>{base_url}/board</code>\n"
            f"• Лише графік: <code>{base_url}/screen</code>\n"
            f"• Режим екрану: <b>{state.get('board_mode', 'OFFLINE')}</b> | Тема: <b>{theme_lbl}</b>"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=f"🎨 Змінити тему (зараз: {theme_lbl})", callback_data="adm:theme_toggle")],
                [
                    InlineKeyboardButton(text="📷 QR Вхід", callback_data="adm:bm:QR"),
                    InlineKeyboardButton(text="📈 Графік", callback_data="adm:bm:CHART"),
                ],
                [
                    InlineKeyboardButton(text="🏆 Лідерборд", callback_data="adm:bm:LEADERBOARD"),
                    InlineKeyboardButton(text="⚡ Синергія", callback_data="adm:bm:SYNERGY"),
                ],
                [
                    InlineKeyboardButton(text="🤝 Дуель", callback_data="adm:bm:DUEL"),
                    InlineKeyboardButton(text="⏹ Offline", callback_data="adm:bm:OFFLINE"),
                ],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:game")],
            ]
        )
        await _edit_or_send(target, text, kb)

    @router.callback_query(F.data == "adm:dashboards")
    async def cb_dashboards(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await _show_dashboards(cb)
        await cb.answer()

    @router.callback_query(F.data == "adm:theme_toggle")
    async def cb_theme_toggle(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        nxt = await game.toggle_board_theme()
        await sync.broadcast_web_snapshot("board_theme_changed")
        await _show_dashboards(cb)
        await cb.answer(f"Тему перемкнено на {nxt}")

    @router.callback_query(F.data.startswith("adm:bm:"))
    async def cb_board_mode(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        mode = cb.data.split(":")[2]
        state = await game.get_state()
        await game.set_phase(state["phase"], board_mode=mode)
        await sync.broadcast_web_snapshot("board_mode_changed")
        await _show_dashboards(cb)
        await cb.answer(f"Режим: {mode}")

    # --- PICK SPEAKER DIRECTLY (shows nick + team) ---
    @router.callback_query(F.data == "adm:pick_speaker")
    async def cb_pick_speaker_direct(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        state = await game.get_state()
        stage = int(state.get("stage", 1))
        if stage not in (1, 4):
            stage = 1
        speakers = await game.get_eligible_speakers(stage)
        if not speakers:
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:game")]])
            await _edit_or_send(cb, "🎤 <b>Вільних спікерів для поточного етапу не залишилось (або ще немає команд).</b>", kb)
            await cb.answer()
            return
        rows = []
        for sp in speakers:
            tag = f"@{sp['username']}" if sp.get("username") else sp["full_name"]
            rows.append([
                InlineKeyboardButton(
                    text=f"🎤 {tag} — {sp['syndicate_name']}",
                    callback_data=f"adm:spk_sel:{stage}:{sp['syndicate_id']}:{sp['tg_id']}",
                )
            ])
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:game")])
        await _edit_or_send(
            cb,
            f"🎤 <b>ОБРАТИ СПІКЕРА (Етап {stage})</b>\nНік гравця — Назва команди:",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await cb.answer()

    # --- TEAMS & ROLE / BALANCE ASSIGNMENT ---
    async def _show_teams_list(target: CallbackQuery | Message, banner: str = "") -> None:
        syns = await game.list_syndicates_with_totals()
        if not syns:
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:game")]])
            await _edit_or_send(target, "🏢 <b>Команд ще немає.</b>", kb)
            return
        lines = []
        if banner:
            lines.append(banner + "\n")
        lines.append("🏢 <b>СПИСОК КОМАНД</b>\n")
        rows = [
            [InlineKeyboardButton(text="⚖️ Вирівняти капітали всіх команд", callback_data="adm:teams_eq")]
        ]
        for idx, s in enumerate(syns, 1):
            lines.append(f"{idx}. <b>{html.escape(s['name'])}</b> — {int(s['total_capital']):,} FD ({s['member_count']} ос., код <code>{s['code_4']}</code>)")
            rows.append([
                InlineKeyboardButton(
                    text=f"🏢 {s['name']} — {int(s['total_capital']):,} FD ({s['member_count']} ос.)",
                    callback_data=f"adm:team:{s['id']}",
                )
            ])
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:game")])
        await _edit_or_send(target, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))

    async def _show_team_detail(target: CallbackQuery | Message, syn_id: int, banner: str = "") -> bool:
        syn = await game.get_syndicate_details(syn_id)
        if not syn:
            return False
        partner = await game.get_syndicate_synergy_partner(syn_id)
        lines = []
        if banner:
            lines.append(banner + "\n")
        lines.extend([
            f"🏢 <b>{html.escape(syn['name'])}</b> (код <code>{syn['code_4']}</code>)",
            f"💰 Капітал: <b>{int(syn['total_capital']):,} FD</b> ({len(syn['members'])} ос.)",
            f"📦 Ресурс: <b>{html.escape(syn.get('resource_name') or '—')}</b>",
        ])
        if partner:
            lines.append(f"🤝 Синергія: з <b>«{html.escape(partner['partner_name'])}»</b>")
        lines.append("\n<b>Керування капіталом та ролями учасників:</b>")
        rows = [
            [
                InlineKeyboardButton(text="➖ Зняти FD з команди", callback_data=f"adm:tm_bal:{syn_id}:sub"),
                InlineKeyboardButton(text="➕ Додати FD команді", callback_data=f"adm:tm_bal:{syn_id}:add"),
            ]
        ]
        for m in syn["members"]:
            role_lbl = ROLE_LABELS_UA.get(m["role"], m["role"])
            tag = f"@{m['username']}" if m.get("username") else m["full_name"]
            lines.append(f"• {html.escape(m['full_name'])} ({html.escape(tag)}) — {role_lbl} · {int(m['wallet']):,} FD")
            rows.append([
                InlineKeyboardButton(text=f"Роль: {m['full_name'][:18]}", callback_data=f"adm:tm_role:{syn_id}:{m['tg_id']}"),
            ])
        rows.append([InlineKeyboardButton(text="⬅️ До списку команд", callback_data="adm:teams")])
        await _edit_or_send(target, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))
        return True

    @router.callback_query(F.data == "adm:teams")
    async def cb_teams_list(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        pending_input.pop(cb.from_user.id, None)
        await _show_teams_list(cb)
        await cb.answer()

    @router.callback_query(F.data == "adm:teams_eq")
    async def cb_teams_equalize_menu(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        pending_input[cb.from_user.id] = "adm:teams_eq_custom"
        syns = [s for s in await game.list_syndicates_with_totals() if int(s.get("member_count") or 0) > 0]
        if not syns:
            await cb.answer("Немає команд з учасниками", show_alert=True)
            return
        caps = [int(s["total_capital"]) for s in syns]
        min_cap, max_cap = min(caps), max(caps)
        lines = [
            "⚖️ <b>ВИРІВНЮВАННЯ КАПІТАЛІВ УСІХ КОМАНД</b>\n",
            f"• Активних команд: <b>{len(syns)}</b>",
            f"• Найменший капітал: <b>{min_cap:,} FD</b>",
            f"• Найбільший капітал: <b>{max_cap:,} FD</b>\n",
            "<b>Поточні баланси:</b>",
        ]
        for s in syns:
            lines.append(f"• <b>{html.escape(s['name'])}</b> ({s['member_count']} ос.) — <b>{int(s['total_capital']):,} FD</b>")
        lines.append(
            "\nОберіть автоматичне вирівнювання або <b>напишіть у чат єдину суму в FD</b> (наприклад <code>5000000</code>), яку отримає кожна команда:"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=f"📉 По найменшій команді ({min_cap:,} FD)", callback_data="adm:teams_eq_go:MIN")],
                [InlineKeyboardButton(text=f"📈 По найбільшій команді ({max_cap:,} FD)", callback_data="adm:teams_eq_go:MAX")],
                [InlineKeyboardButton(text="⬅️ Назад до списку команд", callback_data="adm:teams")],
            ]
        )
        await _edit_or_send(cb, "\n".join(lines), kb)
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:teams_eq_go:"))
    async def cb_teams_equalize_go(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        mode = cb.data.split(":")[2]
        pending_input.pop(cb.from_user.id, None)
        try:
            res = await game.equalize_all_syndicates(mode=mode)  # type: ignore[arg-type]
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("balance_adjusted", {"equalized": res})
        target_cap = int(res["target_capital"])
        banner = f"✅ <b>Усі команди вирівняно до {target_cap:,} FD!</b> (змінено команд: {res['adjusted_count']})"
        await _show_teams_list(cb, banner=banner)
        await cb.answer(f"Вирівняно до {target_cap:,} FD")

    @router.callback_query(F.data.startswith("adm:team:"))
    async def cb_team_detail(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        pending_input.pop(cb.from_user.id, None)
        syn_id = int(cb.data.split(":")[2])
        ok = await _show_team_detail(cb, syn_id)
        if not ok:
            await cb.answer("Команду не знайдено", show_alert=True)
            return
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:tm_bal:"))
    async def cb_team_balance_prompt(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        _, _, syn_id_s, op = cb.data.split(":")
        syn_id = int(syn_id_s)
        syn = await game.get_syndicate_details(syn_id)
        if not syn:
            await cb.answer("Команду не знайдено", show_alert=True)
            return
        pending_input[cb.from_user.id] = f"adm:tm_bal:{syn_id}:{op}"
        action_title = "➖ ЗНЯТИ КОШТИ З КОМАНДИ" if op == "sub" else "➕ ДОДАТИ КОШТИ КОМАНДІ"
        sign = "-" if op == "sub" else "+"
        desc = (
            "Сума спишеться пропорційно з усіх учасників команди."
            if op == "sub"
            else "Сума розподілиться порівну між усіма учасниками команди."
        )
        text = (
            f"💰 <b>{action_title}</b>\n\n"
            f"• Команда: <b>{html.escape(syn['name'])}</b> ({len(syn['members'])} ос.)\n"
            f"• Поточний капітал: <b>{int(syn['total_capital']):,} FD</b>\n\n"
            f"<i>{desc}</i>\n"
            "Оберіть швидку суму кнопкою або <b>надішліть будь-яке число в FD повідомленням у чат</b>:"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text=f"{sign}100,000 FD", callback_data=f"adm:tm_bal_go:{syn_id}:{op}:100000"),
                    InlineKeyboardButton(text=f"{sign}250,000 FD", callback_data=f"adm:tm_bal_go:{syn_id}:{op}:250000"),
                ],
                [
                    InlineKeyboardButton(text=f"{sign}500,000 FD", callback_data=f"adm:tm_bal_go:{syn_id}:{op}:500000"),
                    InlineKeyboardButton(text=f"{sign}1,000,000 FD", callback_data=f"adm:tm_bal_go:{syn_id}:{op}:1000000"),
                ],
                [
                    InlineKeyboardButton(text=f"{sign}2,000,000 FD", callback_data=f"adm:tm_bal_go:{syn_id}:{op}:2000000"),
                ],
                [InlineKeyboardButton(text="⬅️ Назад до команди", callback_data=f"adm:team:{syn_id}")],
            ]
        )
        await _edit_or_send(cb, text, kb)
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:tm_bal_go:"))
    async def cb_team_balance_execute(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        _, _, syn_id_s, op, amt_s = cb.data.split(":")
        syn_id = int(syn_id_s)
        amount = int(amt_s)
        delta = -amount if op == "sub" else amount
        pending_input.pop(cb.from_user.id, None)
        try:
            res = await game.adjust_syndicate_balance(syn_id, delta)
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("balance_adjusted", {"adjustment": res})
        applied = int(res["applied_delta"])
        sign_str = f"+{applied:,}" if applied > 0 else f"{applied:,}"
        banner = (
            f"✅ <b>Баланс «{html.escape(res['name'])}» змінено на {sign_str} FD!</b> "
            f"({int(res['old_capital']):,} ➡️ <b>{int(res['new_capital']):,} FD</b>)"
        )
        await _show_team_detail(cb, syn_id, banner=banner)
        await cb.answer(f"Баланс змінено: {sign_str} FD")

    @router.callback_query(F.data.startswith("adm:tm_role:"))
    async def cb_team_member_role(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        _, _, syn_id_s, target_s = cb.data.split(":")
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="👑 СЕО", callback_data=f"adm:set_role:{syn_id_s}:{target_s}:CEO"),
                    InlineKeyboardButton(text="🕊 Дипломат", callback_data=f"adm:set_role:{syn_id_s}:{target_s}:DIPLOMAT"),
                ],
                [
                    InlineKeyboardButton(text="🤝 Помічник дипломата", callback_data=f"adm:set_role:{syn_id_s}:{target_s}:DIPLOMAT_ASSISTANT"),
                    InlineKeyboardButton(text="📊 Аналітик", callback_data=f"adm:set_role:{syn_id_s}:{target_s}:ANALYST"),
                ],
                [
                    InlineKeyboardButton(text="🧮 Бухгалтер", callback_data=f"adm:set_role:{syn_id_s}:{target_s}:ACCOUNTANT"),
                    InlineKeyboardButton(text="👤 Учасник", callback_data=f"adm:set_role:{syn_id_s}:{target_s}:MEMBER"),
                ],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm:team:{syn_id_s}")],
            ]
        )
        await _edit_or_send(cb, "🎭 <b>Оберіть нову роль для учасника:</b>", kb)
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:set_role:"))
    async def cb_set_role_confirm(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        _, _, syn_id_s, target_s, role = cb.data.split(":")
        try:
            await game.assign_role(cb.from_user.id, int(target_s), role, admin_override=True)
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("role_updated")
        banner = f"✅ Роль оновлено на <b>{ROLE_LABELS_UA.get(role, role)}</b>."
        await _show_team_detail(cb, int(syn_id_s), banner=banner)
        await cb.answer("Роль призначено")

    # --- PAGINATED PLAYERS LIST ---
    @router.callback_query(F.data.startswith("adm:players:"))
    async def cb_players_paginated(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        page = int(cb.data.split(":")[2])
        items, cur_page, total_pages = await game.get_players_paginated(
            page=page, per_page=10, exclude_tg_ids=settings.admin_tg_ids
        )
        if not items:
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:game")]])
            await _edit_or_send(cb, "👥 <b>Гравців ще немає.</b>", kb)
            await cb.answer()
            return

        lines = [f"👥 <b>СПИСОК ГРАВЦІВ</b> (стор. {cur_page + 1}/{total_pages})\n"]
        start_num = cur_page * 10 + 1
        for idx, p in enumerate(items, start_num):
            tag = f"@{p['username']}" if p.get("username") else "без тегу"
            team = html.escape(p["syndicate_name"]) if p.get("syndicate_name") else "<i>Одинак</i>"
            lines.append(f"{idx}. <b>{html.escape(p['full_name'])}</b> ({html.escape(tag)}) — {team} · {int(p['wallet']):,} FD")

        nav_row = []
        if cur_page > 0:
            nav_row.append(InlineKeyboardButton(text="⬅️ Попередня", callback_data=f"adm:players:{cur_page - 1}"))
        if cur_page + 1 < total_pages:
            nav_row.append(InlineKeyboardButton(text="Наступна ➡️", callback_data=f"adm:players:{cur_page + 1}"))

        rows = []
        if nav_row:
            rows.append(nav_row)
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:game")])
        await _edit_or_send(cb, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))
        await cb.answer()

    # =========================================================================
    # STAGES OVERVIEW (Зміна етапів)
    # =========================================================================
    async def _show_stages_menu(target: CallbackQuery | Message) -> None:
        state = await game.get_state()
        cur_stage = int(state.get("stage", 0))
        title, desc = STAGE_INFO.get(cur_stage, ("Етап 0", ""))
        text = (
            "🔄 <b>ЗМІНА ЕТАПІВ</b>\n\n"
            f"📍 Поточний етап: <b>{title}</b>\n"
            f"<i>{html.escape(desc)}</i>\n\n"
            "Оберіть етап для переходу або налаштування:"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="0️⃣ Етап 0: Welcome & Реєстрація", callback_data="adm:s0")],
                [InlineKeyboardButton(text="1️⃣ Етап 1: Shark Tank", callback_data="adm:s1")],
                [InlineKeyboardButton(text="2️⃣ Етап 2: Синергія", callback_data="adm:s2")],
                [InlineKeyboardButton(text="3️⃣ Етап 3: Split or Steal", callback_data="adm:s3")],
                [InlineKeyboardButton(text="4️⃣ Етап 4: Headhunting & Ва-банк", callback_data="adm:s4")],
                [InlineKeyboardButton(text="🏆 Етап 5: Фінальні підсумки", callback_data="adm:s5")],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:game")],
            ]
        )
        await _edit_or_send(target, text, kb)

    @router.callback_query(F.data == "adm:stages")
    async def cb_stages(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        pending_input.pop(cb.from_user.id, None)
        await _show_stages_menu(cb)
        await cb.answer()

    @router.callback_query(F.data == "adm:s0")
    async def cb_stage0(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await game.set_stage(0)
        await sync.broadcast_all_menus(force_new=False)
        await sync.broadcast_web_snapshot("phase_changed")
        await _show_stages_menu(cb)
        await cb.answer("🟢 Активовано Етап 0: Welcome & QR")

    # =========================================================================
    # STAGE 1: SHARK TANK
    # =========================================================================
    async def _show_stage1_menu(target: CallbackQuery | Message) -> None:
        state = await game.get_state()
        title, desc = STAGE_INFO[1]
        is_cur = int(state.get("stage", 0)) == 1
        text = (
            f"🦈 <b>{title}</b> {'(АКТИВНИЙ ✅)' if is_cur else ''}\n\n"
            f"<i>{html.escape(desc)}</i>\n\n"
            f"📋 Кейс: <i>{html.escape(state.get('case_text') or '')}</i>\n"
            f"💰 Поточна застава: <b>{int(state.get('pitch_deposit', 500_000)):,} FD</b>"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🚀 Почати етап", callback_data="adm:s1:start")],
                [
                    InlineKeyboardButton(text="📋 Кейс", callback_data="adm:s1:case"),
                    InlineKeyboardButton(text="🎤 Спітч", callback_data="adm:s1:speech"),
                ],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:stages")],
            ]
        )
        await _edit_or_send(target, text, kb)

    @router.callback_query(F.data == "adm:s1")
    async def cb_s1(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        pending_input.pop(cb.from_user.id, None)
        await _show_stage1_menu(cb)
        await cb.answer()

    @router.callback_query(F.data == "adm:s1:start")
    async def cb_s1_start(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await game.set_stage(1)
        await sync.broadcast_all_menus(force_new=False)
        await sync.broadcast_web_snapshot("phase_changed")
        await _show_stage1_menu(cb)
        await cb.answer("🦈 Етап 1 (Shark Tank) розпочато!")

    @router.callback_query(F.data == "adm:s1:case")
    async def cb_s1_case(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        state = await game.get_state()
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✏️ Змінити кейс", callback_data="adm:s1:edit_case")],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:s1")],
            ]
        )
        await _edit_or_send(cb, f"📋 <b>Поточний кейс Етапу 1:</b>\n\n<i>{html.escape(state.get('case_text') or '')}</i>", kb)
        await cb.answer()

    @router.callback_query(F.data == "adm:s1:edit_case")
    async def cb_s1_edit_case(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        pending_input[cb.from_user.id] = "adm:s1:case_text"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:s1:case")]])
        await _edit_or_send(cb, "✏️ <b>Надішліть новий текст кейсу у чат:</b>", kb)
        await cb.answer()

    async def _show_speech_menu(target: CallbackQuery | Message, stage: int) -> None:
        state = await game.get_state()
        dep = int(state.get("pitch_deposit", 500_000))
        dur = "2 хв" if stage == 1 else "1 хв"
        role_lbl = "Дипломат" if stage == 1 else "СЕО"
        eligible = await game.get_eligible_speakers(stage)
        text = (
            f"🎤 <b>МЕНЮ СПІТЧУ — Етап {stage}</b>\n\n"
            f"• Роль спікера: <b>{role_lbl}</b>\n"
            f"• Тривалість таймера: <b>{dur}</b>\n"
            f"• Застава: <b>{dep:,} FD</b>\n"
            f"• Залишилось команд у черзі: <b>{len(eligible)}</b>"
        )
        rows = [
            [InlineKeyboardButton(text="▶️ Почати спітч", callback_data=f"adm:sp_pick:{stage}")],
            [InlineKeyboardButton(text="💰 Змінити заставу", callback_data=f"adm:sp_dep:{stage}")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm:s{stage}")],
        ]
        await _edit_or_send(target, text, InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data == "adm:s1:speech")
    async def cb_s1_speech(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await _show_speech_menu(cb, stage=1)
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:sp_dep:"))
    async def cb_sp_dep(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        stage = int(cb.data.split(":")[2])
        pending_input[cb.from_user.id] = f"adm:set_dep:{stage}"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm:s{stage}:speech")]])
        await _edit_or_send(cb, "💰 <b>Введіть нову суму застави в FD</b> (наприклад <code>500000</code>):", kb)
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:sp_pick:"))
    async def cb_sp_pick(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        stage = int(cb.data.split(":")[2])
        speakers = await game.get_eligible_speakers(stage)
        if not speakers:
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm:s{stage}:speech")]])
            await _edit_or_send(cb, f"✅ <b>Усі спікери Етапу {stage} уже виступили!</b>", kb)
            await cb.answer()
            return
        rows = []
        for sp in speakers:
            tag = f"@{sp['username']}" if sp.get("username") else sp["full_name"]
            rows.append([
                InlineKeyboardButton(
                    text=f"{sp['syndicate_name']} — {tag} ({sp['full_name'][:14]})",
                    callback_data=f"adm:spk_sel:{stage}:{sp['syndicate_id']}:{sp['tg_id']}",
                )
            ])
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm:s{stage}:speech")])
        role_lbl = "Дипломатом" if stage == 1 else "СЕО"
        await _edit_or_send(
            cb,
            f"🎤 <b>Оберіть учасника з роллю «{role_lbl}» (Етап {stage}):</b>\n<i>Хто вже виступав — приховані зі списку.</i>",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:spk_sel:"))
    async def cb_spk_selected(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        _, _, stage_s, syn_id_s, sp_id_s = cb.data.split(":")
        stage = int(stage_s)
        syn = await game.get_syndicate_details(int(syn_id_s))
        sp = await game.get_player(int(sp_id_s))
        state = await game.get_state()
        if not syn or not sp:
            await cb.answer("Команду або спікера не знайдено", show_alert=True)
            return
        tag = f"@{sp['username']}" if sp.get("username") else sp["full_name"]
        dep = int(state.get("pitch_deposit", 500_000))
        dur = "2 хв" if stage == 1 else "1 хв"
        text = (
            f"🎤 <b>ПІДГОТОВКА ДО СПІТЧУ (Етап {stage})</b>\n\n"
            f"• Команда: <b>{html.escape(syn['name'])}</b> (капітал {int(syn['total_capital']):,} FD)\n"
            f"• Спікер: <b>{html.escape(sp['full_name'])}</b> ({html.escape(tag)})\n"
            f"• Застава до списання: <b>{dep:,} FD</b>\n"
            f"• Таймер: <b>{dur}</b>\n\n"
            "Натисніть <b>«Почати спітч»</b>, щоб списати заставу і підготувати (скинути) графік на проекторі."
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🚀 Почати спітч", callback_data=f"adm:pitch_prep:{stage}:{syn_id_s}:{sp_id_s}")],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm:sp_pick:{stage}")],
            ]
        )
        await _edit_or_send(cb, text, kb)
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:pitch_prep:"))
    async def cb_pitch_prep(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        _, _, stage_s, syn_id_s, sp_id_s = cb.data.split(":")
        stage = int(stage_s)
        duration_sec = 120 if stage == 1 else 60
        try:
            pitch = await market.prepare_pitch(
                syndicate_id=int(syn_id_s),
                speaker_tg_id=int(sp_id_s),
                stage=stage,
                duration_sec=duration_sec,
            )
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return

        await sync.broadcast_web_snapshot("pitch_started")
        tag = f"@{pitch['speaker_username']}" if pitch.get("speaker_username") else pitch["speaker_name"]
        text = (
            f"⏳ <b>ГРАФІК СКИНУТО НА 1.000 — ПІДТВЕРДЖЕННЯ</b>\n\n"
            f"• Команда (Тікер): <b>{html.escape(pitch['syndicate_name'])}</b>\n"
            f"• Спікер: <b>{html.escape(pitch['speaker_name'])}</b> ({html.escape(tag)})\n"
            f"• Застава списана: <b>{int(pitch['deposit_amount']):,} FD</b>\n"
            f"• На проекторі виведено тікер <b>«{html.escape(pitch['syndicate_name'])}»</b> на курсі 1.000.\n\n"
            f"Натисніть <b>«✅ Підтвердити»</b>, щоб запустити таймер ({_fmt_sec(duration_sec)}) і відкрити торги гравцям!"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✅ Підтвердити", callback_data=f"adm:pitch_go:{pitch['id']}:{stage}")],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm:s{stage}:speech")],
            ]
        )
        await _edit_or_send(cb, text, kb)
        await cb.answer("Заставу списано! Графік скинуто на 1.000.")

    @router.callback_query(F.data.startswith("adm:pitch_go:"))
    async def cb_pitch_confirm_go(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id) or not cb.message:
            return
        _, _, pitch_id_s, stage_s = cb.data.split(":")
        pitch_id = int(pitch_id_s)
        stage = int(stage_s)
        try:
            pitch = await market.confirm_pitch(pitch_id)
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return

        await sync.broadcast_web_snapshot("pitch_resumed")
        await sync.broadcast_trading_started(pitch)

        dur = int(pitch.get("duration_sec") or (120 if stage == 1 else 60))
        tag = f"@{pitch['speaker_username']}" if pitch.get("speaker_username") else pitch["speaker_name"]
        _start_speech_timer(
            cb.bot,
            cb.message.chat.id,
            cb.message.message_id,
            pitch_id,
            stage,
            dur,
            pitch["syndicate_name"],
            tag,
        )
        await cb.answer("🚀 Графік ожив! Торги та таймер запущено!")

    @router.callback_query(F.data.startswith("adm:pitch_stop:"))
    async def cb_pitch_stop(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id) or not cb.message:
            return
        _, _, pitch_id_s, stage_s = cb.data.split(":")
        pitch_id = int(pitch_id_s)
        stage = int(stage_s)
        t = _ACTIVE_TIMERS.pop(pitch_id, None)
        if t:
            t.cancel()
        try:
            stop_res = await market.stop_pitch_trading(pitch_id)
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return

        await sync.broadcast_trading_closed(stop_res)
        await sync.broadcast_web_snapshot("pitch_stopped", extra={"pitch_result": stop_res})
        try:
            await cb.message.edit_text(
                f"⏹ <b>Торги по команді «{html.escape(stop_res['pitch']['syndicate_name'])}» завершено адміністратором.</b>",
                parse_mode="HTML",
            )
        except Exception:
            pass
        await send_deposit_decision_prompt(cb.bot, cb.message.chat.id, stop_res["pitch"], stage)
        await cb.answer("Торги зупинено, позиції закрито!")

    @router.callback_query(F.data.startswith("adm:dep:"))
    async def cb_deposit_resolve(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        _, _, pitch_id_s, action, stage_s = cb.data.split(":")
        pitch_id = int(pitch_id_s)
        stage = int(stage_s)
        ret = action == "RET"
        try:
            res = await market.resolve_pitch_deposit(pitch_id, return_deposit=ret)
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return

        await sync.broadcast_all_menus(force_new=False)
        await sync.broadcast_web_snapshot("pitch_closed", extra={"pitch_result": res})

        outcome_txt = (
            f"✅ <b>Заставу повернуто + премія!</b> Команда отримала <b>+{res['bonus_paid']:,} FD</b>."
            if ret
            else f"🔥 <b>Застава ({res['deposit']:,} FD) згоріла</b> та розподілена між гравцями SHORT."
        )
        await _edit_or_send(
            cb,
            f"{outcome_txt}\nРоялті 2% (<b>{res['royalty_paid']:,} FD</b>) збережено за командою спікера.",
            InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text=f"⬅️ До меню Етапу {stage}", callback_data=f"adm:s{stage}:speech")]]
            ),
        )

        # In Stage 4: check if ALL CEOs have finished -> offer Finale summary dialog!
        if stage == 4:
            remaining = await game.get_eligible_speakers(4)
            if not remaining and cb.message:
                await cb.message.answer(
                    "🏁 <b>Всі СЕО вже провели свої спітчі на Етапі 4!</b>\n\n"
                    "Закрити Етап 4 та підбити фінальні підсумки (лідерборд + «Найкращі за думкою глядачів»)?",
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [InlineKeyboardButton(text="🏆 Закрити Етап 4 і підсумки", callback_data="adm:s5")],
                            [InlineKeyboardButton(text="⏳ Залишитись в Етапі 4", callback_data="adm:s4")],
                        ]
                    ),
                    parse_mode="HTML",
                )
        await cb.answer("Заставу оброблено!")

    # =========================================================================
    # STAGE 2: СИНЕРГІЯ
    # =========================================================================
    async def _show_stage2_menu(target: CallbackQuery | Message) -> None:
        state = await game.get_state()
        is_cur = int(state.get("stage", 0)) == 2
        crisis = state.get("crisis_text") or "— не задана —"
        alliances = await game.list_synergy_alliances()
        text = (
            f"⚡ <b>ЕТАП 2: СИНЕРГІЯ</b> {'(АКТИВНИЙ ✅)' if is_cur else ''}\n\n"
            f"• Поточна криза: <i>{html.escape(crisis)}</i>\n"
            f"• Укладено альянсів: <b>{len(alliances)}</b>\n"
            "• При старті кожна команда отримує 1 випадковий ресурс. Взаємне підтвердження обома СЕО дає +1,000,000 FD!"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🚀 Почати етап Синергії", callback_data="adm:s2:start")],
                [
                    InlineKeyboardButton(text="✏️ Змінити кризу", callback_data="adm:s2:edit_crisis"),
                    InlineKeyboardButton(text="📦 Список ресурсів", callback_data="adm:s2:resources"),
                ],
                [InlineKeyboardButton(text="🤝 Список синергії", callback_data="adm:s2:alliances")],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:stages")],
            ]
        )
        await _edit_or_send(target, text, kb)

    @router.callback_query(F.data == "adm:s2")
    async def cb_s2(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        state = await game.get_state()
        if not state.get("crisis_confirmed") or not (state.get("crisis_text") or "").strip():
            pending_input[cb.from_user.id] = "adm:s2:crisis"
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:stages")]])
            await _edit_or_send(
                cb,
                "⚡ <b>Етап 2: Синергія</b>\n\n"
                "Напишіть у чат текст <b>кризи</b> для поточного раунду (наприклад: <i>Блекаут + колапс логістики. Виживуть тільки альянси!</i>):",
                kb,
            )
            await cb.answer()
            return
        await _show_stage2_menu(cb)
        await cb.answer()

    @router.callback_query(F.data == "adm:s2:edit_crisis")
    async def cb_s2_edit_crisis(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        pending_input[cb.from_user.id] = "adm:s2:crisis"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:stages")]])
        await _edit_or_send(cb, "✏️ <b>Введіть новий текст кризи у чат:</b>", kb)
        await cb.answer()

    @router.callback_query(F.data == "adm:s2:crisis_ok")
    async def cb_s2_crisis_ok(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        txt = _ADMIN_TEMP_CRISIS.pop(cb.from_user.id, "")
        if txt:
            await game.set_crisis(txt, confirmed=True)
        await _show_stage2_menu(cb)
        await cb.answer("✅ Кризу підтверджено!")

    @router.callback_query(F.data == "adm:s2:start")
    async def cb_s2_start(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await game.set_stage(2)
        await sync.broadcast_all_menus(force_new=False)
        await sync.broadcast_web_snapshot("synergy_started")
        await _show_stage2_menu(cb)
        await cb.answer("⚡ Етап 2 Синергії розпочато! Ресурси роздані випадково.")

    @router.callback_query(F.data == "adm:s2:resources")
    async def cb_s2_resources(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        resources = await game.get_synergy_resources()
        tpl = "\n".join(resources)
        text = (
            "📦 <b>СПИСОК РЕСУРСІВ (1 команда = 1 ресурс)</b>\n\n"
            f"<b>Темплейт для копіювання (натисніть щоб скопіювати):</b>\n<pre><code>{html.escape(tpl)}</code></pre>"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✏️ Змінити список", callback_data="adm:s2:edit_res")],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:s2")],
            ]
        )
        await _edit_or_send(cb, text, kb)
        await cb.answer()

    @router.callback_query(F.data == "adm:s2:edit_res")
    async def cb_s2_edit_res(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        resources = await game.get_synergy_resources()
        tpl = "\n".join(resources)
        pending_input[cb.from_user.id] = "adm:s2:res_list"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:s2:resources")]])
        await _edit_or_send(
            cb,
            "✏️ <b>Скопіюйте темплейт, відредагуйте (1 рядок = 1 ресурс) та надішліть у чат:</b>\n\n"
            f"<pre><code>{html.escape(tpl)}</code></pre>",
            kb,
        )
        await cb.answer()

    @router.callback_query(F.data == "adm:s2:alliances")
    async def cb_s2_alliances(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        alliances = await game.list_synergy_alliances()
        if not alliances:
            body = "<i>Ще жодна пара команд не уклала Синергію.</i>"
        else:
            lines = []
            for idx, al in enumerate(alliances, 1):
                ra = html.escape(al.get("resource_a") or "—")
                rb = html.escape(al.get("resource_b") or "—")
                lines.append(f"{idx}. <b>{html.escape(al['name_a'])}</b> ({ra}) + <b>{html.escape(al['name_b'])}</b> ({rb})")
            body = "\n".join(lines)
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:s2")]])
        await _edit_or_send(cb, f"🤝 <b>СПИСОК СИНЕРГІЙ</b>\n\n{body}", kb)
        await cb.answer()

    # =========================================================================
    # STAGE 3: SPLIT OR STEAL
    # =========================================================================
    async def _send_with_retry(
        bot: Bot,
        chat_id: int,
        text: str,
        reply_markup: Optional[InlineKeyboardMarkup] = None,
    ) -> tuple[bool, str]:
        if is_test_tg_id(chat_id):
            return True, "🧪 тест-акаунт"
        last_err = ""
        for attempt in range(2):
            try:
                await bot.send_message(
                    int(chat_id),
                    text,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
                return True, "✅ надіслано"
            except TelegramRetryAfter as exc:
                wait_s = min(5.0, float(exc.retry_after) + 0.3)
                last_err = f"FloodWait {wait_s:.1f}s"
                if attempt == 0:
                    await asyncio.sleep(wait_s)
                    continue
            except Exception as exc:
                last_err = str(exc)
                logger.warning("Duel DM failed for %s (attempt %s): %s", chat_id, attempt + 1, exc)
                if attempt == 0:
                    await asyncio.sleep(0.4)
                    continue
        return False, f"⚠️ помилка ({last_err[:55]})"

    async def _deliver_duel_buttons(bot: Bot, duel: dict[str, Any]) -> tuple[str, str]:
        """Надійно надсилає таємні кнопки Split or Steal актуальним СЕО обох команд."""
        duel_id = int(duel["id"])
        duel_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="🤝 Поділити", callback_data=f"pl:duel:{duel_id}:SPLIT"),
                    InlineKeyboardButton(text="🥷 Забрати все", callback_data=f"pl:duel:{duel_id}:STEAL"),
                ]
            ]
        )
        ceo_a = int(duel.get("ceo_a_tg_id") or duel["leader_a"])
        ceo_b = int(duel.get("ceo_b_tg_id") or duel["leader_b"])
        pot = int(duel.get("pot") or (int(duel["deposit_each"]) + int(duel["system_bonus"])))

        st_a = "✅ вже зробив вибір"
        if not duel.get("choice_a"):
            _, st_a = await _send_with_retry(
                bot,
                ceo_a,
                f"⚖️ <b>SPLIT OR STEAL — ЧАС РІШЕННЯ!</b>\n"
                f"Команда: <b>«{html.escape(duel['name_a'])}»</b>\n"
                f"Банк: <b>{pot:,} FD</b>\n\n"
                "Оберіть таємно вашу дію:",
                reply_markup=duel_kb,
            )

        st_b = "✅ вже зробив вибір"
        if not duel.get("choice_b"):
            _, st_b = await _send_with_retry(
                bot,
                ceo_b,
                f"⚖️ <b>SPLIT OR STEAL — ЧАС РІШЕННЯ!</b>\n"
                f"Команда: <b>«{html.escape(duel['name_b'])}»</b>\n"
                f"Банк: <b>{pot:,} FD</b>\n\n"
                "Оберіть таємно вашу дію:",
                reply_markup=duel_kb,
            )
        return st_a, st_b

    async def _render_duel_monitor(
        target: CallbackQuery | Message,
        duel: dict[str, Any],
        delivery_a: Optional[str] = None,
        delivery_b: Optional[str] = None,
    ) -> Optional[Message]:
        duel_id = int(duel["id"])
        ca_lbl = "✅ зробив вибір" if duel.get("choice_a") else "⏳ очікується"
        cb_lbl = "✅ зробив вибір" if duel.get("choice_b") else "⏳ очікується"
        del_a = f" ({delivery_a})" if delivery_a else ""
        del_b = f" ({delivery_b})" if delivery_b else ""
        monitor_msg = await _edit_or_send(
            target,
            f"🎭 <b>ДУЕЛЬ ЗАПУЩЕНА: {html.escape(duel['name_a'])} vs {html.escape(duel['name_b'])}</b>\n\n"
            f"• Зала торгує на графіку (LONG = Поділять, SHORT = Забрати).\n"
            f"• Вибір {html.escape(duel['name_a'])}: {ca_lbl}{del_a}\n"
            f"• Вибір {html.escape(duel['name_b'])}: {cb_lbl}{del_b}\n\n"
            "<i>Щойно другий СЕО натисне кнопку, позиції автоматично закриються! "
            "Якщо хтось не бачить кнопок — натисніть «🔁 Надіслати кнопки ще раз» або СЕО може відкрити вибір у головному меню.</i>",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🔁 Надіслати кнопки СЕО ще раз", callback_data=f"adm:s3:duel_resend:{duel_id}")],
                    [InlineKeyboardButton(text="🎭 Розкрити примусово", callback_data=f"adm:s3:duel_force:{duel_id}")],
                    [InlineKeyboardButton(text="⬅️ Меню Етапу 3", callback_data="adm:s3")],
                ]
            ),
        )
        if monitor_msg:
            ADMIN_DUEL_MONITORS[duel_id] = (monitor_msg.chat.id, monitor_msg.message_id)
        return monitor_msg

    async def _show_stage3_menu(target: CallbackQuery | Message) -> None:
        state = await game.get_state()
        is_cur = int(state.get("stage", 0)) == 3
        active_duel = await game.get_active_duel_details()
        text = (
            f"🤝 <b>ЕТАП 3: SPLIT OR STEAL</b> {'(АКТИВНИЙ ✅)' if is_cur else ''}\n\n"
            "• При вході на етап 3 команди без синергії отримують штраф <b>-200,000 FD</b>.\n"
            "• Дві обрані команди вносять по <b>1,000,000 FD</b> + 1,000,000 FD бонусу системи (банк <b>3,000,000 FD</b>).\n"
            "• Натисніть <b>«Почати етап»</b> або перейдіть у <b>«Гра в Довіру»</b> для вибору двох команд."
        )
        rows = [
            [InlineKeyboardButton(text="🚀 Почати етап (і штрафи за синергію)", callback_data="adm:s3:start")],
            [InlineKeyboardButton(text="🤝 Гра в Довіру (обрати команди)", callback_data="adm:s3:duel_pick")],
        ]
        if active_duel:
            rows.append([
                InlineKeyboardButton(
                    text=f"🎭 Активна дуель: {active_duel['name_a'][:12]} vs {active_duel['name_b'][:12]}",
                    callback_data="adm:s3:duel_mon",
                )
            ])
        rows.extend([
            [InlineKeyboardButton(text="🏢 Список Команд", callback_data="adm:teams")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:stages")],
        ])
        await _edit_or_send(target, text, InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data == "adm:s3")
    async def cb_s3(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await _show_stage3_menu(cb)
        await cb.answer()

    async def _show_duel_picker(target: CallbackQuery | Message, admin_id: int) -> None:
        syns = await game.get_eligible_duel_syndicates()
        if len(syns) < 2:
            rows = [
                [InlineKeyboardButton(text="🎯 Перейти до Етапу 4", callback_data="adm:s4:start")],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:s3")],
            ]
            await _edit_or_send(
                target,
                "🤝 <b>ГРА В ДОВІРУ (Split or Steal)</b>\n\n✅ <b>Усі команди вже зіграли свої дуелі!</b> Залишилось менше 2 доступних команд.",
                InlineKeyboardMarkup(inline_keyboard=rows),
            )
            return
        valid_ids = {int(s["id"]) for s in syns}
        picks = [pid for pid in _ADMIN_DUEL_PICKS.get(admin_id, []) if pid in valid_ids]
        _ADMIN_DUEL_PICKS[admin_id] = picks
        rows = []
        for s in syns:
            sid = int(s["id"])
            mark = "✅" if sid in picks else "☑️"
            rows.append([
                InlineKeyboardButton(
                    text=f"{mark} {s['name']} ({int(s['total_capital']):,} FD)",
                    callback_data=f"adm:s3:tog:{sid}",
                )
            ])
        if len(picks) == 2:
            rows.append([InlineKeyboardButton(text="➡️ Далі", callback_data="adm:s3:duel_next")])
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:s3")])
        await _edit_or_send(
            target,
            f"🤝 <b>ГРА В ДОВІРУ: ОБЕРІТЬ 2 КОМАНДИ (СЕО)</b>\nДоступно команд: <b>{len(syns)}</b> · Обрано: <b>{len(picks)} / 2</b>",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data == "adm:s3:start")
    async def cb_s3_start(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        res = await game.set_stage(3)
        penalized = res.get("penalized") or []
        await sync.broadcast_all_menus(force_new=False)
        await sync.broadcast_web_snapshot("synergy_closed", extra={"penalties": penalized})
        if penalized and cb.message:
            await cb.message.answer(
                f"📉 <b>Штраф -200,000 FD за відсутність синергії отримали:</b>\n" + ", ".join(html.escape(n) for n in penalized),
                parse_mode="HTML",
            )
        _ADMIN_DUEL_PICKS[cb.from_user.id] = []
        await _show_duel_picker(cb, cb.from_user.id)
        await cb.answer("🤝 Етап 3 розпочато! Оберіть 2 команди для Гри в Довіру.")

    @router.callback_query(F.data == "adm:s3:duel_pick")
    async def cb_s3_duel_pick(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        if cb.from_user.id not in _ADMIN_DUEL_PICKS:
            _ADMIN_DUEL_PICKS[cb.from_user.id] = []
        await _show_duel_picker(cb, cb.from_user.id)
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:s3:tog:"))
    async def cb_s3_toggle(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        sid = int(cb.data.split(":")[3])
        picks = _ADMIN_DUEL_PICKS.setdefault(cb.from_user.id, [])
        if sid in picks:
            picks.remove(sid)
        elif len(picks) < 2:
            picks.append(sid)
        else:
            picks.pop(0)
            picks.append(sid)
        await _show_duel_picker(cb, cb.from_user.id)
        await cb.answer()

    @router.callback_query(F.data == "adm:s3:duel_next")
    async def cb_s3_duel_next(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        picks = _ADMIN_DUEL_PICKS.get(cb.from_user.id, [])
        if len(picks) != 2:
            await cb.answer("Оберіть рівно 2 команди!", show_alert=True)
            return
        try:
            duel = await game.prepare_duel(picks[0], picks[1], market=market)
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return

        # Notify both CEOs that they are invited to Split or Steal (with retry & logging)
        for ceo_id, opp_name in ((duel["ceo_a_tg_id"], duel["name_b"]), (duel["ceo_b_tg_id"], duel["name_a"])):
            await _send_with_retry(
                cb.bot,
                int(ceo_id),
                f"🎭 <b>Ви запрошені на гру «Split or Steal»!</b>\n"
                f"Суперник: <b>«{html.escape(opp_name)}»</b>\n"
                f"З кожної команди внесено заставу 1,000,000 FD. Банк гри: <b>{int(duel['pot']):,} FD</b>.\n"
                f"Очікуйте старт переговорів та кнопки вибору!",
            )

        await sync.broadcast_web_snapshot("pitch_started")
        text = (
            f"🤝 <b>ПІДГОТОВКА ДУЕЛІ: {html.escape(duel['name_a'])} vs {html.escape(duel['name_b'])}</b>\n\n"
            f"• З кожної команди списано депозит по 1,000,000 FD.\n"
            f"• Загальний банк: <b>{int(duel['pot']):,} FD</b>\n"
            f"• Графік скинуто на <b>1.000</b> з питанням <i>«Чи поділять гроші порівну?»</i>.\n\n"
            "Натисніть <b>«✅ Підтвердити»</b>, щоб запустити графік, відкрити торги глядачам і надіслати кнопки вибору обом СЕО!"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✅ Підтвердити", callback_data=f"adm:s3:duel_go:{duel['id']}")],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:s3:duel_pick")],
            ]
        )
        await _edit_or_send(cb, text, kb)
        await cb.answer("Графік скинуто, запрошення надіслані СЕО!")

    @router.callback_query(F.data == "adm:s3:duel_mon")
    async def cb_s3_duel_monitor_open(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        duel = await game.get_active_duel_details()
        if not duel:
            await cb.answer("Активної дуелі немає", show_alert=True)
            await _show_stage3_menu(cb)
            return
        await _render_duel_monitor(cb, duel)
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:s3:duel_resend:"))
    async def cb_s3_duel_resend(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        duel_id = int(cb.data.split(":")[3])
        duel = await game.get_duel_details(duel_id)
        if not duel or duel.get("status") != "BETTING":
            await cb.answer("Дуель вже завершена або не знайдена", show_alert=True)
            return
        st_a, st_b = await _deliver_duel_buttons(cb.bot, duel)
        await _render_duel_monitor(cb, duel, delivery_a=st_a, delivery_b=st_b)
        await cb.answer("🔁 Кнопки Split or Steal надіслано повторно!")

    @router.callback_query(F.data.startswith("adm:s3:duel_go:"))
    async def cb_s3_duel_confirm(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id) or not cb.message:
            return
        duel_id = int(cb.data.split(":")[3])
        try:
            duel = await game.confirm_start_duel(duel_id, market=market)
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return

        # Deliver Split/Steal secret buttons to ACTUAL current CEOs (with retries & status)
        st_a, st_b = await _deliver_duel_buttons(cb.bot, duel)

        # Broadcast trading to the room (excluding the 2 dueling CEOs & admins so we never bury their buttons)
        await sync.broadcast_trading_started(
            exclude_tg_ids={int(duel["ceo_a_tg_id"]), int(duel["ceo_b_tg_id"])}
        )
        await sync.broadcast_web_snapshot("duel_started")

        await _render_duel_monitor(cb, duel, delivery_a=st_a, delivery_b=st_b)
        await cb.answer("🤝 Дуель та торги запущено!")

    @router.callback_query(F.data.startswith("adm:s3:duel_force:"))
    async def cb_s3_duel_force_resolve(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        try:
            res = await game.resolve_duel(market=market)
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        if res.get("pitch_summary"):
            await sync.broadcast_trading_closed(res["pitch_summary"])
        await sync.broadcast_duel_result(res)
        await sync.broadcast_all_menus(force_new=False)
        await sync.broadcast_web_snapshot("duel_resolved", {"duel_result": res})
        await _edit_or_send(
            cb,
            f"🎭 <b>РЕЗУЛЬТАТ ДУЕЛІ: {res['outcome']}</b>\n"
            f"• {html.escape(res['name_a'])}: <b>{res['choice_a']}</b>\n"
            f"• {html.escape(res['name_b'])}: <b>{res['choice_b']}</b>",
            InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Меню Етапу 3", callback_data="adm:s3")]]),
        )
        await cb.answer("Дуель розкрито!")

    # =========================================================================
    # STAGE 4: HEADHUNTING & ВА-БАНК
    # =========================================================================
    async def _show_stage4_menu(target: CallbackQuery | Message) -> None:
        state = await game.get_state()
        is_cur = int(state.get("stage", 0)) == 4
        remaining = await game.get_eligible_speakers(4)
        text = (
            f"🎯 <b>ЕТАП 4: HEADHUNTING & ВА-БАНК</b> {'(АКТИВНИЙ ✅)' if is_cur else ''}\n\n"
            f"• Залишилось СЕО для фінального спітчу (по 1 хв): <b>{len(remaining)}</b>\n"
            "• <b>Купівля гравця</b>: 100% суми списується з покупця, <b>30% отримує команда-донор</b>, 70% згорає."
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🚀 Почати етап", callback_data="adm:s4:start")],
                [
                    InlineKeyboardButton(text="💸 Купівля гравця", callback_data="adm:s4:hh"),
                    InlineKeyboardButton(text="🎤 Спітч (СЕО · 1 хв)", callback_data="adm:s4:speech"),
                ],
                [InlineKeyboardButton(text="🏆 Найкращий спітч", callback_data="adm:s4:best")],
                [InlineKeyboardButton(text="🏁 Завершити Етап 4 та підсумки", callback_data="adm:s5")],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:stages")],
            ]
        )
        await _edit_or_send(target, text, kb)

    @router.callback_query(F.data == "adm:s4")
    async def cb_s4(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await _show_stage4_menu(cb)
        await cb.answer()

    @router.callback_query(F.data == "adm:s4:start")
    async def cb_s4_start(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await game.set_stage(4)
        await sync.broadcast_all_menus(force_new=False)
        await sync.broadcast_web_snapshot("phase_changed")
        await _show_stage4_menu(cb)
        await cb.answer("🎯 Етап 4 (Headhunting & Ва-банк) розпочато!")

    @router.callback_query(F.data == "adm:s4:speech")
    async def cb_s4_speech(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await _show_speech_menu(cb, stage=4)
        await cb.answer()

    @router.callback_query(F.data == "adm:s4:best")
    async def cb_s4_best_speech(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        rankings = await game.get_stage4_speech_rankings()
        if not rankings:
            body = "<i>На Етапі 4 ще не проведено жодного спітчу.</i>"
        else:
            lines = []
            for idx, r in enumerate(rankings, 1):
                tag = f"@{r['speaker_username']}" if r.get("speaker_username") else r["speaker_name"]
                crown = "🥇" if idx == 1 else (f"{idx}.")
                lines.append(f"{crown} <b>{html.escape(r['syndicate_name'])}</b> ({html.escape(tag)}) — <b>{float(r['current_price']):.3f} FD</b>")
            body = "\n".join(lines)
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:s4")]])
        await _edit_or_send(cb, f"🏆 <b>НАЙКРАЩИЙ СПІТЧ ЕТАПУ 4 (за ціною графіка)</b>\n\n{body}", kb)
        await cb.answer()

    # --- HEADHUNTING (100% deducted from buyer, 30% to donor, 70% burned) ---
    @router.callback_query(F.data == "adm:s4:hh")
    async def cb_s4_hh_from(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        syns = await game.list_syndicates_with_totals()
        rows = [[InlineKeyboardButton(text=f"{s['name']} ({s['member_count']} ос.)", callback_data=f"adm:hh_p:{s['id']}")] for s in syns if s["member_count"] > 0]
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:s4")])
        await _edit_or_send(cb, "💸 <b>КУПІВЛЯ ГРАВЦЯ (1/4)</b>\nОберіть команду, з якої купуємо гравця:", InlineKeyboardMarkup(inline_keyboard=rows))
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:hh_p:"))
    async def cb_s4_hh_player(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        from_id = int(cb.data.split(":")[2])
        syn = await game.get_syndicate_details(from_id)
        if not syn:
            await cb.answer("Команду не знайдено", show_alert=True)
            return
        buyable = [m for m in syn["members"] if m.get("role") != "CEO" and int(m["tg_id"]) != int(syn["leader_tg_id"])]
        if not buyable:
            await cb.answer("У команді немає гравців доступних для викупу (СЕО не купується)", show_alert=True)
            return
        rows = [[InlineKeyboardButton(text=f"👤 {m['full_name']} ({ROLE_LABELS_UA.get(m['role'], m['role'])} · {int(m['wallet']):,} FD)", callback_data=f"adm:hh_to:{from_id}:{m['tg_id']}")] for m in buyable]
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:s4:hh")])
        await _edit_or_send(cb, f"💸 <b>КУПІВЛЯ ГРАВЦЯ (2/4)</b>\nКого купуємо з «{html.escape(syn['name'])}» (окрім СЕО)?", InlineKeyboardMarkup(inline_keyboard=rows))
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:hh_to:"))
    async def cb_s4_hh_to(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        _, _, from_s, tg_s = cb.data.split(":")
        from_id = int(from_s)
        syns = await game.list_syndicates_with_totals()
        cutoff = 3 if len(syns) > 3 else 1
        top_ids = {int(s["id"]) for s in syns[:cutoff]}
        rows = []
        for s in syns:
            if int(s["id"]) == from_id:
                continue
            badge = "🔒 Топ-3" if int(s["id"]) in top_ids else "✅"
            rows.append([
                InlineKeyboardButton(
                    text=f"{badge} {s['name']} ({int(s['total_capital']):,} FD)",
                    callback_data=f"adm:hh_amt:{from_id}:{tg_s}:{s['id']}",
                )
            ])
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm:hh_p:{from_id}")])
        await _edit_or_send(
            cb,
            "💸 <b>КУПІВЛЯ ГРАВЦЯ (3/4)</b>\nЯка команда купує цього гравця?\n<i>За правилами право викупу мають команди поза Топ-3 (✅).</i>",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:hh_amt:"))
    async def cb_s4_hh_amt(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        _, _, from_s, tg_s, to_s = cb.data.split(":")
        pending_input[cb.from_user.id] = f"adm:hh_fee:{from_s}:{tg_s}:{to_s}"
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="💰 1,500,000 FD", callback_data=f"adm:hh_go:{from_s}:{tg_s}:{to_s}:1500000"),
                    InlineKeyboardButton(text="💰 2,000,000 FD", callback_data=f"adm:hh_go:{from_s}:{tg_s}:{to_s}:2000000"),
                ],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm:hh_to:{from_s}:{tg_s}")],
            ]
        )
        await _edit_or_send(
            cb,
            "💸 <b>КУПІВЛЯ ГРАВЦЯ (4/4)</b>\n"
            "Оберіть фіксовану ставку або <b>надішліть у чат суму торгів в FD</b>:\n"
            "<i>(Команда-донор отримає 30%, решта 70% згорає).</i>",
            kb,
        )
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:hh_go:"))
    async def cb_s4_hh_go(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        _, _, f_s, p_s, t_s, fee_s = cb.data.split(":")
        pending_input.pop(cb.from_user.id, None)
        try:
            res = await game.buy_player(int(f_s), int(p_s), int(t_s), fee=int(fee_s))
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        await sync.broadcast_all_menus(force_new=False)
        await sync.broadcast_web_snapshot("headhunt_done", {"headhunt": res})
        await _edit_or_send(
            cb,
            f"✅ <b>ТРАНСФЕР ЗАВЕРШЕНО!</b>\n\n"
            f"• Гравець: <b>{html.escape(res['player_name'])}</b> ({int(res['player_wallet']):,} FD)\n"
            f"• Перейшов: <b>{html.escape(res['from_syndicate'])}</b> ➡️ <b>{html.escape(res['to_syndicate'])}</b>\n"
            f"• Списано з покупця: <b>{int(res['fee']):,} FD</b>\n"
            f"• Компенсація донору (30%): <b>+{int(res['donor_payout']):,} FD</b>",
            InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Меню Етапу 4", callback_data="adm:s4")]]),
        )
        await cb.answer(f"✅ {res['player_name']} перейшов!")

    # =========================================================================
    # STAGE 5: FINALE LEADERBOARD & AUDIENCE CHOICE AWARD
    # =========================================================================
    @router.callback_query(F.data == "adm:s5")
    async def cb_finale(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await game.set_stage(5)
        syns = await game.list_syndicates_with_totals()
        aud_winner = await game.get_audience_choice_winner()
        aud_syn_id = int(aud_winner["syndicate_id"]) if aud_winner else None

        await sync.broadcast_all_menus(force_new=False)
        await sync.broadcast_web_snapshot("phase_changed")

        lines = ["🏆 <b>ФІНАЛЬНИЙ ЛІДЕРБОРД — FOCUS SYNDICATE</b>\n"]
        for idx, s in enumerate(syns, 1):
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(idx, f"{idx}.")
            badge = " ⭐ <b>Найкращі за думкою глядачів</b>" if aud_syn_id == int(s["id"]) else ""
            lines.append(f"{medal} <b>{html.escape(s['name'])}</b> — <b>{int(s['total_capital']):,} FD</b> ({s['member_count']} ос.){badge}")
        if not syns:
            lines.append("<i>Команд немає.</i>")

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ Назад до Етапів", callback_data="adm:stages")],
                [InlineKeyboardButton(text="🏠 Головне меню адміна", callback_data="adm:home")],
            ]
        )
        await _edit_or_send(cb, "\n".join(lines), kb)
        await cb.answer("🏆 Фінал активовано!")

    # =========================================================================
    # ADMIN PENDING TEXT INPUT HANDLER
    # =========================================================================
    @router.message(F.text & ~F.text.startswith("/"), lambda m: m.from_user is not None and m.from_user.id in settings.admin_tg_ids and str(pending_input.get(m.from_user.id, "")).startswith("adm:"))
    async def handle_admin_text(message: Message) -> None:
        if not message.from_user or not message.text:
            return
        uid = message.from_user.id
        mode = pending_input.get(uid, "")
        txt = message.text.strip()

        try:
            if mode == "adm:set_fd":
                clean_num = txt.replace(" ", "").replace(",", "")
                if not clean_num.isdigit() or int(clean_num) <= 0:
                    raise ValueError("Введіть додатне ціле число (наприклад 1000000)")
                await game.set_initial_balance(int(clean_num))
                pending_input.pop(uid, None)
                await message.answer(f"✅ Стартову суму змінено на <b>{int(clean_num):,} FD</b>.", parse_mode="HTML")
                await _show_settings(message)

            elif mode == "adm:s1:case_text":
                await game.set_case_text(txt)
                pending_input.pop(uid, None)
                await message.answer("✅ Текст кейсу оновлено.")
                await _show_stage1_menu(message)

            elif mode.startswith("adm:set_dep:"):
                stage = int(mode.split(":")[2])
                clean_num = txt.replace(" ", "").replace(",", "")
                if not clean_num.isdigit() or int(clean_num) < 0:
                    raise ValueError("Введіть невід'ємне ціле число (наприклад 500000)")
                await game.set_pitch_deposit(int(clean_num))
                pending_input.pop(uid, None)
                await message.answer(f"✅ Заставу змінено на <b>{int(clean_num):,} FD</b>.", parse_mode="HTML")
                await _show_speech_menu(message, stage=stage)

            elif mode == "adm:s2:crisis":
                _ADMIN_TEMP_CRISIS[uid] = txt
                pending_input.pop(uid, None)
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(text="✅ Підтвердити кризу", callback_data="adm:s2:crisis_ok"),
                            InlineKeyboardButton(text="✏️ Змінити", callback_data="adm:s2:edit_crisis"),
                        ]
                    ]
                )
                await message.answer(
                    f"⚡ <b>Підтверджуєте текст кризи?</b>\n\n<i>{html.escape(txt)}</i>",
                    reply_markup=kb,
                    parse_mode="HTML",
                )

            elif mode == "adm:s2:res_list":
                lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
                updated = await game.set_synergy_resources(lines)
                pending_input.pop(uid, None)
                await message.answer(
                    f"✅ Список ресурсів оновлено ({len(updated)} позицій):\n" + "\n".join(f"• {html.escape(r)}" for r in updated),
                    parse_mode="HTML",
                )
                await _show_stage2_menu(message)

            elif mode.startswith("adm:hh_fee:"):
                _, _, f_s, p_s, t_s = mode.split(":")
                clean_num = txt.replace(" ", "").replace(",", "")
                if not clean_num.isdigit() or int(clean_num) <= 0:
                    raise ValueError("Введіть ціле число в FD (наприклад 1500000)")
                res = await game.buy_player(int(f_s), int(p_s), int(t_s), fee=int(clean_num))
                pending_input.pop(uid, None)
                await sync.broadcast_all_menus(force_new=False)
                await sync.broadcast_web_snapshot("headhunt_done", {"headhunt": res})
                await message.answer(
                    f"✅ <b>ТРАНСФЕР ЗАВЕРШЕНО!</b>\n"
                    f"• {html.escape(res['player_name'])}: <b>{html.escape(res['from_syndicate'])}</b> ➡️ <b>{html.escape(res['to_syndicate'])}</b>\n"
                    f"• Списано: <b>{int(res['fee']):,} FD</b> | Донору (30%): <b>+{int(res['donor_payout']):,} FD</b>",
                    parse_mode="HTML",
                )
                await _show_stage4_menu(message)

            elif mode.startswith("adm:tm_bal:"):
                _, _, syn_id_s, op = mode.split(":")
                syn_id = int(syn_id_s)
                clean_num = txt.replace(" ", "").replace(",", "").lstrip("+-")
                if not clean_num.isdigit() or int(clean_num) <= 0:
                    raise ValueError("Введіть додатне ціле число в FD (наприклад 1000000)")
                amount = int(clean_num)
                delta = -amount if op == "sub" else amount
                res = await game.adjust_syndicate_balance(syn_id, delta)
                pending_input.pop(uid, None)
                await sync.broadcast_all_widgets()
                await sync.broadcast_web_snapshot("balance_adjusted", {"adjustment": res})
                applied = int(res["applied_delta"])
                sign_str = f"+{applied:,}" if applied > 0 else f"{applied:,}"
                banner = (
                    f"✅ <b>Баланс «{html.escape(res['name'])}» змінено на {sign_str} FD!</b> "
                    f"({int(res['old_capital']):,} ➡️ <b>{int(res['new_capital']):,} FD</b>)"
                )
                await _show_team_detail(message, syn_id, banner=banner)

            elif mode == "adm:teams_eq_custom":
                clean_num = txt.replace(" ", "").replace(",", "")
                if not clean_num.isdigit() or int(clean_num) <= 0:
                    raise ValueError("Введіть додатне ціле число в FD (наприклад 5000000)")
                target_cap = int(clean_num)
                res = await game.equalize_all_syndicates(mode="CUSTOM", target_capital=target_cap)
                pending_input.pop(uid, None)
                await sync.broadcast_all_widgets()
                await sync.broadcast_web_snapshot("balance_adjusted", {"equalized": res})
                banner = f"✅ <b>Усі команди вирівняно до {target_cap:,} FD!</b> (змінено команд: {res['adjusted_count']})"
                await _show_teams_list(message, banner=banner)
        except Exception as exc:
            await message.answer(f"⚠️ {exc}\nСпробуйте ще раз або натисніть /admin.")

    return router
