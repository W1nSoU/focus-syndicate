from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.sync import GameSyncHub
from config import Settings
from engine.game import GameEngine
from engine.market import MarketEngine


def build_admin_keyboard(phase: str, pitch_status: str = "") -> InlineKeyboardMarkup:
    pause_btn = (
        InlineKeyboardButton(text="▶ Відновити графік", callback_data="adm:resume_chart")
        if pitch_status == "PAUSED"
        else InlineKeyboardButton(text="⏸ Стоп графік", callback_data="adm:pause_chart")
    )
    rows = [
        [
            InlineKeyboardButton(text="🟢 Лобі", callback_data="adm:phase:LOBBY"),
            InlineKeyboardButton(text="⏳ Етап 1 (Lock)", callback_data="adm:phase:PRE_MARKET_LOCK"),
        ],
        [InlineKeyboardButton(text="🚀 Обрати спікера і почати торги", callback_data="adm:pitch_pick_team")],
        [pause_btn],
        [
            InlineKeyboardButton(text="📈 Margin Call ↑", callback_data="adm:mc:UP"),
            InlineKeyboardButton(text="📉 Margin Call ↓", callback_data="adm:mc:DOWN"),
        ],
        [
            InlineKeyboardButton(text="🏆 LONG WIN", callback_data="adm:close_pitch:LONG"),
            InlineKeyboardButton(text="💀 SHORT WIN", callback_data="adm:close_pitch:SHORT"),
        ],
        [InlineKeyboardButton(text="💸 Купівля людини", callback_data="adm:hh_from")],
        [
            InlineKeyboardButton(text="⚡ Раунд 2: Синергія", callback_data="adm:synergy_start"),
            InlineKeyboardButton(text="🔒 Закрити Синергію", callback_data="adm:synergy_close"),
        ],
        [
            InlineKeyboardButton(text="🤝 Дуель: Split/Steal", callback_data="adm:duel_pick_a"),
            InlineKeyboardButton(text="🎭 Розкрити Дуель", callback_data="adm:duel_resolve"),
        ],
        [
            InlineKeyboardButton(text="🏆 Фінальний Лідерборд", callback_data="adm:phase:FINALE"),
            InlineKeyboardButton(text="👤 Тест гравця", callback_data="adm:as_player"),
        ],
        [
            InlineKeyboardButton(text="🧪 Додати Тест-синдикат", callback_data="adm:seed_test"),
            InlineKeyboardButton(text="🔄 Оновити статус", callback_data="adm:home"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_admin_dashboard(
    target: Message | CallbackQuery,
    game: GameEngine,
    market: MarketEngine,
    edit: bool = False,
) -> None:
    state = await game.get_state()
    pitch = await market.get_active_pitch()
    syns = await game.list_syndicates_with_totals()
    players = await game.get_all_players()

    lines = [
        "🎛 <b>ПУЛЬТ АДМІНІСТРАТОРА — FOCUS SYNDICATE</b>",
        f"• Етап: <b>{state['phase']}</b>",
        f"• Гравців: <b>{len(players)}</b> | Синдикатів: <b>{len(syns)}</b>",
    ]
    if pitch and pitch["status"] in ("RUNNING", "PAUSED"):
        lines.append(
            f"• Активний пітч: <b>{pitch['syndicate_name']}</b> / {pitch['speaker_name']} "
            f"(ціна: <b>{pitch['current_price']:.3f}</b>, {pitch['status']})"
        )
    if syns:
        lines.append("\n<b>Топ-3 Синдикати:</b>")
        for idx, s in enumerate(syns[:3], 1):
            lines.append(f"{idx}. {s['name']} — <b>{int(s['total_capital']):,} FD</b> ({s['member_count']} ос.)")

    text = "\n".join(lines)
    kb = build_admin_keyboard(state["phase"], pitch["status"] if pitch else "")
    if edit and isinstance(target, CallbackQuery) and target.message:
        try:
            await target.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
            return
        except Exception:
            pass
    msg = target.message if isinstance(target, CallbackQuery) else target
    if msg:
        await msg.answer(text, reply_markup=kb, parse_mode="HTML")


def create_admin_router(
    settings: Settings,
    game: GameEngine,
    market: MarketEngine,
    sync: GameSyncHub,
) -> Router:
    router = Router()

    def is_admin(user_id: int) -> bool:
        return user_id in settings.admin_tg_ids

    @router.message(Command("admin"))
    async def cmd_admin(message: Message) -> None:
        if not message.from_user or not is_admin(message.from_user.id):
            await message.answer("⛔️ Доступ лише для адміністратора.")
            return
        await send_admin_dashboard(message, game, market)

    @router.callback_query(F.data == "adm:home")
    async def cb_home(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            await cb.answer("⛔️", show_alert=True)
            return
        await send_admin_dashboard(cb, game, market, edit=True)
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:phase:"))
    async def cb_phase(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            await cb.answer("⛔️", show_alert=True)
            return
        phase = cb.data.split(":", 2)[2]
        board = "LEADERBOARD" if phase == "FINALE" else ("QR" if phase == "LOBBY" else None)
        await game.set_phase(phase, board_mode=board)
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("phase_changed")
        await send_admin_dashboard(cb, game, market, edit=True)
        await cb.answer(f"Етап: {phase}")

    @router.callback_query(F.data == "adm:pause_chart")
    async def cb_pause(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await market.set_pitch_paused(True)
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("pitch_paused")
        await send_admin_dashboard(cb, game, market, edit=True)
        await cb.answer("⏸ Графік зупинено")

    @router.callback_query(F.data == "adm:resume_chart")
    async def cb_resume(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await market.set_pitch_paused(False)
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("pitch_resumed")
        await send_admin_dashboard(cb, game, market, edit=True)
        await cb.answer("▶ Графік відновлено")

    @router.callback_query(F.data.startswith("adm:mc:"))
    async def cb_margin_call(cb: CallbackQuery) -> None:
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
        await send_admin_dashboard(cb, game, market, edit=True)
        await cb.answer(f"⚡ Margin Call {direction}: ліквідовано {res['liquidated_count']}")

    @router.callback_query(F.data.startswith("adm:close_pitch:"))
    async def cb_close_pitch(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        winner = cb.data.split(":")[2]
        try:
            res = await market.close_pitch(winner)  # type: ignore[arg-type]
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("pitch_closed", {"result": res})
        await send_admin_dashboard(cb, game, market, edit=True)
        await cb.answer(f"Завершено: {winner} WIN")

    @router.callback_query(F.data == "adm:pitch_pick_team")
    async def cb_pick_team(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id) or not cb.message:
            return
        syns = await game.list_syndicates_with_totals()
        if not syns:
            await cb.answer("Ще немає жодного Синдикату", show_alert=True)
            return
        kb = [[InlineKeyboardButton(text=f"{s['name']} ({s['member_count']} ос.)", callback_data=f"adm:pitch_team:{s['id']}")] for s in syns]
        kb.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:home")])
        await cb.message.edit_text("🚀 <b>Оберіть команду для пітчу:</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:pitch_team:"))
    async def cb_pick_speaker(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id) or not cb.message:
            return
        syn_id = int(cb.data.split(":")[2])
        syn = await game.get_syndicate_details(syn_id)
        if not syn or not syn["members"]:
            await cb.answer("У команді немає гравців", show_alert=True)
            return
        kb = [[InlineKeyboardButton(text=f"🎤 {m['full_name']} ({m['role']})", callback_data=f"adm:pitch_go:{syn_id}:{m['tg_id']}")] for m in syn["members"]]
        kb.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:pitch_pick_team")])
        await cb.message.edit_text(f"🎤 <b>Хто пітчить від «{syn['name']}»?</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:pitch_go:"))
    async def cb_pitch_go(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        _, _, syn_id_s, sp_id_s = cb.data.split(":")
        try:
            await market.start_pitch(int(syn_id_s), int(sp_id_s))
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("pitch_started")
        await send_admin_dashboard(cb, game, market, edit=True)
        await cb.answer("🚀 Торги відкрито! Старт з 1.000")

    @router.callback_query(F.data == "adm:hh_from")
    async def cb_hh_from(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id) or not cb.message:
            return
        syns = await game.list_syndicates_with_totals()
        kb = [[InlineKeyboardButton(text=f"{s['name']} ({s['member_count']} ос.)", callback_data=f"adm:hh_p:{s['id']}")] for s in syns if s["member_count"] > 0]
        kb.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:home")])
        await cb.message.edit_text("💸 <b>Купівля людини (1/3)</b>\nОберіть команду, з якої купуємо:", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:hh_p:"))
    async def cb_hh_player(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id) or not cb.message:
            return
        from_id = int(cb.data.split(":")[2])
        syn = await game.get_syndicate_details(from_id)
        if not syn or not syn["members"]:
            await cb.answer("Немає учасників", show_alert=True)
            return
        kb = [[InlineKeyboardButton(text=f"👤 {m['full_name']} ({int(m['wallet']):,} FD)", callback_data=f"adm:hh_to:{from_id}:{m['tg_id']}")] for m in syn["members"]]
        kb.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:hh_from")])
        await cb.message.edit_text(f"💸 <b>Купівля людини (2/3)</b>\nОберіть учасника з «{syn['name']}»:", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:hh_to:"))
    async def cb_hh_to(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id) or not cb.message:
            return
        _, _, from_id_s, target_s = cb.data.split(":")
        from_id = int(from_id_s)
        syns = await game.list_syndicates_with_totals()
        kb = [
            [InlineKeyboardButton(text=f"➡️ {s['name']} ({int(s['total_capital']):,} FD)", callback_data=f"adm:hh_go:{from_id}:{target_s}:{s['id']}")]
            for s in syns if s["id"] != from_id
        ]
        kb.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm:hh_p:{from_id}")])
        await cb.message.edit_text("💸 <b>Купівля людини (3/3)</b>\nКуди перевести (спише 1,500,000 FD):", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:hh_go:"))
    async def cb_hh_go(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        _, _, f_s, p_s, t_s = cb.data.split(":")
        try:
            res = await game.buy_player(int(f_s), int(p_s), int(t_s))
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("headhunt_done", {"headhunt": res})
        await send_admin_dashboard(cb, game, market, edit=True)
        await cb.answer(f"✅ {res['player_name']} → {res['to_syndicate']}")

    @router.callback_query(F.data == "adm:synergy_start")
    async def cb_syn_start(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await game.start_synergy_round()
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("synergy_started")
        await send_admin_dashboard(cb, game, market, edit=True)
        await cb.answer("⚡ Раунд Синергія запущено")

    @router.callback_query(F.data == "adm:synergy_close")
    async def cb_syn_close(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        penalized = await game.close_synergy_round()
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("synergy_closed", {"penalized": penalized})
        await send_admin_dashboard(cb, game, market, edit=True)
        await cb.answer(f"Синергію закрито (штрафів: {len(penalized)})")

    @router.callback_query(F.data == "adm:duel_pick_a")
    async def cb_duel_a(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id) or not cb.message:
            return
        syns = await game.list_syndicates_with_totals()
        kb = [[InlineKeyboardButton(text=s["name"], callback_data=f"adm:duel_pick_b:{s['id']}")] for s in syns]
        kb.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:home")])
        await cb.message.edit_text("🤝 <b>Дуель: оберіть Команду A</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:duel_pick_b:"))
    async def cb_duel_b(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id) or not cb.message:
            return
        a_id = int(cb.data.split(":")[2])
        syns = await game.list_syndicates_with_totals()
        kb = [[InlineKeyboardButton(text=s["name"], callback_data=f"adm:duel_go:{a_id}:{s['id']}")] for s in syns if s["id"] != a_id]
        kb.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:duel_pick_a")])
        await cb.message.edit_text("🤝 <b>Дуель: оберіть Команду B</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb), parse_mode="HTML")
        await cb.answer()

    @router.callback_query(F.data.startswith("adm:duel_go:"))
    async def cb_duel_go(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        _, _, a_s, b_s = cb.data.split(":")
        try:
            await game.start_duel(int(a_s), int(b_s))
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("duel_started")
        await send_admin_dashboard(cb, game, market, edit=True)
        await cb.answer("🤝 Дуель запущено!")

    @router.callback_query(F.data == "adm:duel_resolve")
    async def cb_duel_resolve(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        try:
            res = await game.resolve_duel()
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("duel_resolved", {"duel_result": res})
        await send_admin_dashboard(cb, game, market, edit=True)
        await cb.answer(f"🎭 Результат: {res['outcome']}")

    @router.callback_query(F.data == "adm:seed_test")
    async def cb_seed_test(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await game.ensure_test_fixture()
        await sync.broadcast_all_widgets()
        await sync.broadcast_web_snapshot("test_seeded")
        await send_admin_dashboard(cb, game, market, edit=True)
        await cb.answer("✅ Синдикат «Тест» (0000) і «Спікер Тест» готові")

    @router.callback_query(F.data == "adm:as_player")
    async def cb_as_player(cb: CallbackQuery) -> None:
        if not is_admin(cb.from_user.id):
            return
        await game.ensure_player(cb.from_user.id, cb.from_user.full_name, cb.from_user.username or "")
        await sync.send_or_refresh_widget(cb.from_user.id, force_new_message=True)
        await cb.answer("Віджет гравця надіслано")

    return router
