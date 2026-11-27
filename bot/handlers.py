from __future__ import annotations

import html
import io
import logging
from typing import Any, Callable, Coroutine, Optional

import qrcode
from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.admin_handlers import ADMIN_DUEL_MONITORS, send_admin_dashboard
from bot.sync import GameSyncHub
from bot.widgets_api import extract_widget_query_fields
from config import Settings, is_test_tg_id
from engine.game import GameEngine, ROLE_LABELS_UA, VALID_ROLES
from engine.market import MarketEngine

logger = logging.getLogger("focus.handlers")


def make_qr_input_file(url: str, filename: str = "qr.png") -> BufferedInputFile:
    img = qrcode.make(url)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return BufferedInputFile(buf.getvalue(), filename=filename)


def make_deep_link(bot_username: str, payload: str) -> str:
    clean_user = bot_username.lstrip("@").strip()
    if clean_user:
        return f"https://t.me/{clean_user}?start={payload}"
    return payload


async def notify_liquidations(bot: Bot, liquidated: list[dict[str, Any]]) -> None:
    for item in liquidated:
        tg_id = item.get("tg_id")
        if not tg_id or is_test_tg_id(tg_id):
            continue
        side = item.get("side", "")
        lev = item.get("leverage", 1)
        margin = int(item.get("margin", 0))
        try:
            await bot.send_message(
                int(tg_id),
                f"💥 <b>ЛІКВІДАЦІЯ!</b>\nВаша ізольована позиція <b>{side} x{lev}</b> "
                f"(маржа {margin:,} FD) обнулилась.",
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.debug("Liquidation DM failed for %s: %s", tg_id, exc)


async def send_syndicate_qr(bot: Bot, settings: Settings, game: GameEngine, tg_id: int, force_synergy: bool = False) -> None:
    player = await game.get_player(tg_id)
    if not player or not player.get("syndicate_id"):
        await bot.send_message(tg_id, "Ви ще не в команді. Створіть або приєднайтесь спочатку.")
        return

    syn = await game.get_syndicate_details(int(player["syndicate_id"]))
    state = await game.get_state()
    if not syn:
        return

    bot_username = settings.bot_username
    if not bot_username:
        try:
            me = await bot.get_me()
            bot_username = me.username or ""
        except Exception:
            bot_username = ""

    if force_synergy or int(state.get("stage", 0)) == 2 or state.get("phase") == "SYNERGY":
        token = syn["synergy_token"]
        link = make_deep_link(bot_username, f"ally_{token}")
        caption = (
            f"⚡ <b>QR Синергії: {html.escape(syn['name'])}</b>\n"
            f"Ваш ресурс: <b>{html.escape(syn.get('resource_name') or '—')}</b>\n"
            f"Код синергії: <code>{token}</code>\n\n"
            f"Покажіть цей QR партнеру. Синергія зарахується після натискання <b>«Підтвердити»</b> обома СЕО!"
        )
        qr_file = make_qr_input_file(link, filename=f"ally_{token}.png")
    else:
        code_4 = syn["code_4"]
        link = make_deep_link(bot_username, f"syn_{code_4}")
        caption = (
            f"🏢 <b>QR Команди «{html.escape(syn['name'])}»</b>\n"
            f"Код для входу: <code>{code_4}</code>\n"
            f"Учасники можуть відсканувати QR або ввести код у боті."
        )
        qr_file = make_qr_input_file(link, filename=f"syn_{code_4}.png")

    await bot.send_photo(tg_id, photo=qr_file, caption=caption, parse_mode="HTML")


async def _notify_synergy_step(
    bot: Bot,
    game: GameEngine,
    sync: GameSyncHub,
    res: dict[str, Any],
) -> None:
    sa = res["syndicate_a"]
    sb = res["syndicate_b"]
    req_id = int(res["req_id"])

    if res.get("completed"):
        # Notify ALL members of both teams with special celebration message
        det_a = await game.get_syndicate_details(int(sa["id"]))
        det_b = await game.get_syndicate_details(int(sb["id"]))
        for det, partner in ((det_a, sb), (det_b, sa)):
            if not det:
                continue
            for m in det["members"]:
                tid = int(m["tg_id"])
                if is_test_tg_id(tid):
                    continue
                try:
                    await bot.send_message(
                        tid,
                        f"🎉 <b>СИНЕРГІЯ УСПІШНА!</b>\n\n"
                        f"Ваша команда <b>«{html.escape(det['name'])}»</b> уклала альянс із командою "
                        f"<b>«{html.escape(partner['name'])}»</b> ({html.escape(partner.get('resource_name') or '—')})!\n"
                        f"💰 Обидві команди отримали по <b>+{int(res['bonus']):,} FD</b>!",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
        await sync.broadcast_all_menus(force_new=False)
        await sync.broadcast_web_snapshot("synergy_connected")
        return

    # Send mutual confirmation prompts to unconfirmed CEOs
    conf_a = res.get("confirmed_a", False)
    conf_b = res.get("confirmed_b", False)
    ceo_a = await _get_ceo_id(game, sa)
    ceo_b = await _get_ceo_id(game, sb)

    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="✅ Підтвердити Синергію", callback_data=f"pl:syn_conf:{req_id}")]]
    )
    if not conf_a and not is_test_tg_id(ceo_a):
        try:
            await bot.send_message(
                ceo_a,
                f"🤝 <b>Запит на Синергію!</b>\n"
                f"Команда <b>«{html.escape(sb['name'])}»</b> ({html.escape(sb.get('resource_name') or '—')}) "
                f"пропонує об'єднатися з вашою командою <b>«{html.escape(sa['name'])}»</b> (+1,000,000 FD кожному).\n"
                f"Натисніть <b>«Підтвердити»</b>:",
                reply_markup=kb,
                parse_mode="HTML",
            )
        except Exception:
            pass
    if not conf_b and not is_test_tg_id(ceo_b):
        try:
            await bot.send_message(
                ceo_b,
                f"🤝 <b>Запит на Синергію!</b>\n"
                f"Команда <b>«{html.escape(sa['name'])}»</b> ({html.escape(sa.get('resource_name') or '—')}) "
                f"пропонує об'єднатися з вашою командою <b>«{html.escape(sb['name'])}»</b> (+1,000,000 FD кожному).\n"
                f"Натисніть <b>«Підтвердити»</b>:",
                reply_markup=kb,
                parse_mode="HTML",
            )
        except Exception:
            pass


async def _get_ceo_id(game: GameEngine, syn: dict[str, Any]) -> int:
    det = await game.get_syndicate_details(int(syn["id"]))
    if det:
        for m in det["members"]:
            if m["role"] == "CEO":
                return int(m["tg_id"])
    return int(syn["leader_tg_id"])


async def _handle_trade_open(
    tg_id: int,
    parts: list[str],
    bot: Bot,
    market: MarketEngine,
    sync: GameSyncHub,
) -> tuple[bool, str]:
    if len(parts) != 4:
        return False, "Невірний формат ордера"
    side = "LONG" if parts[1] == "L" else "SHORT"
    margin_spec: str | int = parts[2] if parts[2] == "ALL_IN" else int(parts[2])
    leverage = int(parts[3])

    res = await market.open_position(tg_id, side=side, margin_spec=margin_spec, leverage=leverage)
    await notify_liquidations(bot, res.get("liquidated") or [])
    await sync.send_or_update_trade_message(tg_id)
    await sync.broadcast_web_snapshot(
        "trade_event",
        extra={
            "event": {
                "kind": "open",
                "player": res["player_name"],
                "side": side,
                "margin": res["position"]["margin"],
                "leverage": leverage,
                "price": res["price"],
            }
        },
    )
    return True, f"Відкрито {side} x{leverage} ({int(res['position']['margin']):,} FD)"


async def _handle_trade_close(
    tg_id: int,
    bot: Bot,
    market: MarketEngine,
    sync: GameSyncHub,
) -> tuple[bool, str]:
    res = await market.close_position(tg_id)
    await notify_liquidations(bot, res.get("liquidated") or [])
    await sync.send_or_update_trade_message(tg_id)
    pnl = int(res["pnl"])
    await sync.broadcast_web_snapshot(
        "trade_event",
        extra={
            "event": {
                "kind": "close",
                "player": res["player_name"],
                "side": res["closed_position"]["side"],
                "pnl": pnl,
                "price": res["price"],
            }
        },
    )
    return True, f"Закрито угоду! PNL: {pnl:+,} FD"


def create_widget_query_handler(
    settings: Settings,
    bot: Bot,
    game: GameEngine,
    market: MarketEngine,
    sync: GameSyncHub,
    pending_input: dict[int, str],
) -> Callable[[dict[str, Any]], Coroutine[Any, Any, None]]:
    """Kept for test/legacy fallback compatibility with Bot API 10.4 widget queries."""

    async def handle_widget_query(wq: dict[str, Any]) -> None:
        query_id, from_user, _chat_id, _message_id, cmd = extract_widget_query_fields(wq)
        tg_id = int(from_user.get("id", 0))
        if not tg_id:
            await sync.widgets.answer_widget_query(query_id, "Користувача не розпізнано")
            return
        full_name = " ".join(x for x in [from_user.get("first_name", ""), from_user.get("last_name", "")] if x).strip() or f"Гравець {tg_id}"
        await game.ensure_player(tg_id, full_name, str(from_user.get("username") or ""))
        try:
            if cmd.startswith("open:"):
                _, msg = await _handle_trade_open(tg_id, cmd.split(":"), bot, market, sync)
                await sync.widgets.answer_widget_query(query_id, msg)
            elif cmd == "close":
                _, msg = await _handle_trade_close(tg_id, bot, market, sync)
                await sync.widgets.answer_widget_query(query_id, msg)
            else:
                await sync.send_player_main_menu(tg_id)
                await sync.widgets.answer_widget_query(query_id, "Оновлено")
        except Exception as exc:
            await sync.widgets.answer_widget_query(query_id, f"⚠️ {exc}")

    return handle_widget_query


def create_player_router(
    settings: Settings,
    game: GameEngine,
    market: MarketEngine,
    sync: GameSyncHub,
    pending_input: dict[int, str],
) -> Router:
    """Aiogram router for players: /start, deep-link QR, Profile, Team, Synergy, Split/Steal, Trading, Headhunt Requests."""
    router = Router(name="player")

    async def _edit_or_send(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
        if cb.message:
            try:
                await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
                return
            except Exception:
                await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")

    # =========================================================================
    # /start & Deep-links
    # =========================================================================
    @router.message(CommandStart())
    async def cmd_start(message: Message) -> None:
        if not message.from_user:
            return
        tg_id = message.from_user.id
        pending_input.pop(tg_id, None)

        parts = (message.text or "").split(maxsplit=1)
        payload = parts[1].strip() if len(parts) > 1 else ""
        full_name = message.from_user.full_name or f"Гравець {tg_id}"
        username = message.from_user.username or ""

        if settings.is_admin_user(tg_id, username) and not payload.startswith(("syn_", "ally_")):
            market.admin_tg_ids.add(int(tg_id))
            sync.admin_tg_ids.add(int(tg_id))
            await send_admin_dashboard(message, game, market, edit=False)
            return

        await game.ensure_player(tg_id, full_name, username)

        feedback: Optional[str] = None
        if payload.startswith("syn_"):
            code_4 = payload[4:].strip()
            try:
                syn = await game.join_syndicate_by_code(tg_id, code_4)
                feedback = f"✅ Ви приєдналися до команди <b>«{html.escape(syn['name'])}»</b>!"
                await sync.broadcast_web_snapshot("player_joined")
            except Exception as exc:
                feedback = f"⚠️ Не вдалося приєднатись: {exc}"
        elif payload.startswith("ally_"):
            token = payload[5:].strip()
            try:
                res = await game.request_synergy(tg_id, token)
                await _notify_synergy_step(message.bot, game, sync, res)
                if res["completed"]:
                    feedback = "⚡ Синергія успішно активована!"
                else:
                    feedback = "🤝 Запит на Синергію створено! Очікується натискання <b>«Підтвердити»</b> обома СЕО."
            except Exception as exc:
                feedback = f"⚠️ Помилка синергії: {exc}"

        if feedback:
            await message.answer(feedback, parse_mode="HTML")
        await sync.send_player_main_menu(tg_id, force_new_message=True)
        if payload:
            await sync.broadcast_web_snapshot("lobby_update")

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message) -> None:
        if not message.from_user:
            return
        pending_input.pop(message.from_user.id, None)
        await sync.send_player_main_menu(message.from_user.id, force_new_message=True)

    # =========================================================================
    # MAIN MENU / PROFILE / TEAM / ROLES
    # =========================================================================
    @router.callback_query(F.data == "pl:menu")
    async def cb_player_menu(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        tg_id = cb.from_user.id
        pending_input.pop(tg_id, None)
        await game.ensure_player(tg_id, cb.from_user.full_name, cb.from_user.username or "")
        msg_id = cb.message.message_id if cb.message else None
        await sync.send_player_main_menu(tg_id, force_new_message=False, edit_message_id=msg_id)
        await cb.answer()

    @router.callback_query(F.data == "pl:profile")
    async def cb_profile(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        tg_id = cb.from_user.id
        player = await game.get_player(tg_id)
        if not player:
            player, _ = await game.ensure_player(tg_id, cb.from_user.full_name, cb.from_user.username or "")
        syn = await game.get_syndicate_details(int(player["syndicate_id"])) if player.get("syndicate_id") else None
        role_ua = ROLE_LABELS_UA.get(player.get("role", "MEMBER"), "👤 Учасник")
        team_name = html.escape(syn["name"]) if syn else "<i>Одинак (без команди)</i>"
        tag = f"@{player['username']}" if player.get("username") else "немає"

        text = (
            "👤 <b>ВАШ ПРОФІЛЬ</b>\n\n"
            f"• Гравець: <b>{html.escape(player['full_name'])}</b> ({html.escape(tag)})\n"
            f"• Роль: <b>{role_ua}</b>\n"
            f"• Команда: <b>{team_name}</b>\n"
            f"• Кількість FD: <b>{int(player['wallet']):,} FD</b>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="pl:menu")]])
        await _edit_or_send(cb, text, kb)
        await cb.answer()

    async def _render_team_view(cb: CallbackQuery, tg_id: int) -> None:
        player = await game.get_player(tg_id)
        state = await game.get_state()
        if not player or not player.get("syndicate_id"):
            rows = []
            if int(state.get("stage", 0)) == 0:
                rows.append([
                    InlineKeyboardButton(text="➕ Створення команди", callback_data="pl:syn_new"),
                    InlineKeyboardButton(text="🔑 Увійти за кодом", callback_data="pl:syn_join"),
                ])
            rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="pl:menu")])
            await _edit_or_send(
                cb,
                "🏢 <b>ВАША КОМАНДА</b>\n\nВи зараз <b>Одинак</b> (не входите до жодної команди).",
                InlineKeyboardMarkup(inline_keyboard=rows),
            )
            return

        syn_id = int(player["syndicate_id"])
        syn = await game.get_syndicate_details(syn_id)
        if not syn:
            return

        partner = await game.get_syndicate_synergy_partner(syn_id)
        lines = [
            f"🏢 <b>КОМАНДА «{html.escape(syn['name'])}»</b>",
            f"🔑 Код для входу: <code>{syn['code_4']}</code>",
            f"💰 Загальний капітал: <b>{int(syn['total_capital']):,} FD</b>",
        ]
        if syn.get("resource_name"):
            lines.append(f"📦 Ресурс: <b>{html.escape(syn['resource_name'])}</b>")
        if partner:
            # Only displayed after successful synergy!
            lines.append(
                f"🤝 Синергія з командою: <b>«{html.escape(partner['partner_name'])}»</b> "
                f"({html.escape(partner.get('partner_resource') or '—')})"
            )

        lines.append("\n<b>Склад команди та ролі:</b>")
        for m in syn["members"]:
            r_lbl = ROLE_LABELS_UA.get(m["role"], m["role"])
            lines.append(f"• {html.escape(m['full_name'])} — {r_lbl} ({int(m['wallet']):,} FD)")

        rows = []
        is_ceo = player.get("role") == "CEO" or int(syn["leader_tg_id"]) == tg_id
        is_accountant = player.get("role") == "ACCOUNTANT"
        if is_ceo:
            rows.append([
                InlineKeyboardButton(text="🎭 Призначити ролі", callback_data="pl:roles"),
                InlineKeyboardButton(text="📷 QR-код команди", callback_data="pl:myqr"),
            ])
        else:
            rows.append([InlineKeyboardButton(text="📷 QR-код команди", callback_data="pl:myqr")])
        if is_accountant or is_ceo:
            rows.append([InlineKeyboardButton(text="🧮 Фінансовий звіт команди", callback_data="pl:ledger")])
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="pl:menu")])
        await _edit_or_send(cb, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data == "pl:team")
    async def cb_team(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        await _render_team_view(cb, cb.from_user.id)
        await cb.answer()

    @router.callback_query(F.data == "pl:ledger")
    async def cb_team_ledger(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        player = await game.get_player(cb.from_user.id)
        if not player or not player.get("syndicate_id"):
            await cb.answer("Ви не в команді", show_alert=True)
            return
        syn_id = int(player["syndicate_id"])
        syn = await game.get_syndicate_details(syn_id)
        if not syn:
            await cb.answer("Команду не знайдено", show_alert=True)
            return
        if player.get("role") not in ("ACCOUNTANT", "CEO") and int(syn["leader_tg_id"]) != cb.from_user.id:
            await cb.answer("Фінансовий звіт доступний лише Бухгалтеру або СЕО команди", show_alert=True)
            return

        summary = await game.get_syndicate_ledger_summary(syn_id, limit=12)
        if not summary:
            await cb.answer("Дані не знайдено", show_alert=True)
            return

        cats = summary["categories"]
        reason_labels = {
            "initial_capital": "Старт",
            "open_long": "Вхід LONG",
            "open_short": "Вхід SHORT",
            "close_position": "Закриття угоди",
            "pitch_settle": "Розрахунок торгів",
            "pitch_royalty_2pct": "Роялті 2%",
            "pitch_deposit": "Застава пітчу",
            "pitch_long_win_bonus": "Повернення застави + бонус",
            "pitch_short_deposit_pool": "Частка згорілої застави",
            "synergy_bonus": "Бонус Синергії",
            "synergy_inactivity_penalty": "Штраф Синергії",
            "duel_deposit": "Депозит Split/Steal",
            "duel_split_50_50": "Split 50/50",
            "duel_steal_win": "Виграш Steal",
            "headhunt_buyout": "Викуп гравця",
            "headhunt_donor_30pct": "Компенсація 30%",
        }
        lines = [
            f"🧮 <b>ФІНАНСОВИЙ ЗВІТ: «{html.escape(syn['name'])}»</b>",
            f"💰 Поточний капітал: <b>{int(syn['total_capital']):,} FD</b>",
            f"🧾 Всього операцій: <b>{summary['total_transactions']}</b>\n",
            "<b>Підсумки за статтями:</b>",
            f"• Стартовий капітал: <b>{cats['initial']:+,} FD</b>",
            f"• Торги (LONG/SHORT): <b>{cats['trading']:+,} FD</b>",
            f"• Роялті 2% з пітчів: <b>{cats['royalty']:+,} FD</b>",
            f"• Застави / премії спікера: <b>{cats['pitch_bonus']:+,} FD</b>",
            f"• Синергія (бонус/штраф): <b>{cats['synergy']:+,} FD</b>",
            f"• Split or Steal: <b>{cats['duel']:+,} FD</b>",
            f"• Headhunting: <b>{cats['headhunt']:+,} FD</b>",
        ]
        recent = summary["recent"]
        if recent:
            lines.append("\n<b>Останні операції:</b>")
            for r in recent[:10]:
                amt = int(r["amount"])
                if amt == 0:
                    continue
                who = html.escape(str(r.get("player_name") or "Команда"))[:16]
                lbl = reason_labels.get(str(r.get("reason") or ""), str(r.get("reason") or ""))
                lines.append(f"• {who}: <b>{amt:+,} FD</b> ({lbl})")

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Оновити звіт", callback_data="pl:ledger")],
                [InlineKeyboardButton(text="⬅️ До команди", callback_data="pl:team")],
            ]
        )
        await _edit_or_send(cb, "\n".join(lines), kb)
        await cb.answer()

    @router.callback_query(F.data == "pl:myqr")
    async def cb_my_qr(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        await send_syndicate_qr(cb.bot, settings, game, cb.from_user.id, force_synergy=False)
        await cb.answer("QR-код надіслано!")

    @router.callback_query(F.data == "pl:roles")
    async def cb_roles_list(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        player = await game.get_player(cb.from_user.id)
        if not player or not player.get("syndicate_id"):
            return
        syn = await game.get_syndicate_details(int(player["syndicate_id"]))
        if not syn or (player["role"] != "CEO" and int(syn["leader_tg_id"]) != cb.from_user.id):
            await cb.answer("Лише СЕО може призначати ролі", show_alert=True)
            return
        rows = []
        for m in syn["members"]:
            r_lbl = ROLE_LABELS_UA.get(m["role"], m["role"])
            rows.append([InlineKeyboardButton(text=f"{m['full_name']} ({r_lbl})", callback_data=f"pl:rp:{m['tg_id']}")])
        rows.append([InlineKeyboardButton(text="⬅️ До команди", callback_data="pl:team")])
        await _edit_or_send(cb, "🎭 <b>Оберіть учасника для зміни ролі:</b>", InlineKeyboardMarkup(inline_keyboard=rows))
        await cb.answer()

    @router.callback_query(F.data.startswith("pl:rp:"))
    async def cb_role_pick(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        target_s = cb.data.split(":")[2]
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="🕊 Дипломат", callback_data=f"pl:sr:{target_s}:DIPLOMAT"),
                    InlineKeyboardButton(text="🤝 Помічник дипломата", callback_data=f"pl:sr:{target_s}:DIPLOMAT_ASSISTANT"),
                ],
                [
                    InlineKeyboardButton(text="📊 Аналітик", callback_data=f"pl:sr:{target_s}:ANALYST"),
                    InlineKeyboardButton(text="🧮 Бухгалтер", callback_data=f"pl:sr:{target_s}:ACCOUNTANT"),
                ],
                [
                    InlineKeyboardButton(text="👤 Учасник", callback_data=f"pl:sr:{target_s}:MEMBER"),
                    InlineKeyboardButton(text="👑 Передати СЕО", callback_data=f"pl:sr:{target_s}:CEO"),
                ],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="pl:roles")],
            ]
        )
        await _edit_or_send(cb, "🎭 <b>Оберіть нову роль:</b>", kb)
        await cb.answer()

    @router.callback_query(F.data.startswith("pl:sr:"))
    async def cb_set_role(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        _, _, target_s, role = cb.data.split(":")
        try:
            await game.assign_role(cb.from_user.id, int(target_s), role)
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return
        await sync.broadcast_web_snapshot("role_updated")
        await _render_team_view(cb, cb.from_user.id)
        await cb.answer(f"Роль {ROLE_LABELS_UA.get(role, role)} призначено!")

    # =========================================================================
    # STAGE 0: TEAM CREATE & JOIN
    # =========================================================================
    @router.callback_query(F.data == "pl:syn_new")
    async def cb_syn_new(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        pending_input[cb.from_user.id] = "pl:syndicate_name"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Скасувати", callback_data="pl:menu")]])
        await _edit_or_send(cb, "🏢 <b>Створення команди</b>\n\nНадішліть у чат назву нового Синдикату (2–32 символи):", kb)
        await cb.answer()

    @router.callback_query(F.data == "pl:syn_join")
    async def cb_syn_join(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        pending_input[cb.from_user.id] = "pl:join_code"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Скасувати", callback_data="pl:menu")]])
        await _edit_or_send(cb, "🔑 <b>Вхід у команду</b>\n\nНадішліть у чат 4-значний код команди:", kb)
        await cb.answer()

    # =========================================================================
    # STAGE 2: CRISIS & SYNERGY
    # =========================================================================
    @router.callback_query(F.data == "pl:crisis")
    async def cb_crisis_view(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        state = await game.get_state()
        crisis = state.get("crisis_text") or "Очікуйте оголошення кризи від ведучого."
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="pl:menu")]])
        await _edit_or_send(cb, f"⚡ <b>ПОТОЧНА КРИЗА</b>\n\n<i>{html.escape(crisis)}</i>", kb)
        await cb.answer()

    @router.callback_query(F.data == "pl:synergy")
    async def cb_synergy_view(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        player = await game.get_player(cb.from_user.id)
        if not player or not player.get("syndicate_id"):
            await cb.answer("Ви не в команді", show_alert=True)
            return
        syn = await game.get_syndicate_details(int(player["syndicate_id"]))
        partner = await game.get_syndicate_synergy_partner(int(player["syndicate_id"]))
        if partner:
            text = (
                f"🤝 <b>СИНЕРГІЯ АКТИВНА!</b>\n\n"
                f"• Ваш ресурс: <b>{html.escape(syn.get('resource_name') or '—')}</b>\n"
                f"• Партнер: <b>«{html.escape(partner['partner_name'])}»</b> ({html.escape(partner.get('partner_resource') or '—')})\n\n"
                "<i>Максимум 1 партнер на команду. Обидві команди отримали +1,000,000 FD!</i>"
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="pl:menu")]])
        else:
            can_scan = player.get("role") in ("CEO", "DIPLOMAT", "DIPLOMAT_ASSISTANT") or int(syn["leader_tg_id"]) == cb.from_user.id
            text = (
                f"⚡ <b>РАУНД СИНЕРГІЯ</b>\n\n"
                f"• Ваша команда: <b>«{html.escape(syn['name'])}»</b>\n"
                f"• Ваш ресурс: <b>{html.escape(syn.get('resource_name') or '—')}</b>\n"
            )
            if can_scan:
                text += (
                    f"• Код синергії: <code>{syn['synergy_token']}</code>\n\n"
                    "Натисніть <b>«📷 QR-код»</b>, щоб показати свій QR партнеру, або відскануйте QR іншої команди. "
                    "Після сканування обидва СЕО мають натиснути <b>«Підтвердити»</b> (+1,000,000 FD). "
                    "Без пари при переході на 3 етап — штраф 200,000 FD!"
                )
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="📷 QR-код", callback_data="pl:syn_qr")],
                        [InlineKeyboardButton(text="🔑 Ввести код синергії", callback_data="pl:ally_ask")],
                        [InlineKeyboardButton(text="⬅️ Назад", callback_data="pl:menu")],
                    ]
                )
            else:
                text += (
                    "\n<i>Показувати та сканувати QR-код Синергії можуть лише <b>СЕО</b>, <b>Дипломат</b> або <b>Помічник дипломата</b> вашої команди. "
                    "Допомагайте команді шукати вигідного партнера!</i>"
                )
                kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="pl:menu")]])
        await _edit_or_send(cb, text, kb)
        await cb.answer()

    @router.callback_query(F.data == "pl:syn_qr")
    async def cb_synergy_qr(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        player = await game.get_player(cb.from_user.id)
        if not player or not player.get("syndicate_id"):
            await cb.answer("Ви не в команді", show_alert=True)
            return
        syn = await game.get_syndicate_details(int(player["syndicate_id"]))
        if player.get("role") not in ("CEO", "DIPLOMAT", "DIPLOMAT_ASSISTANT") and (not syn or int(syn["leader_tg_id"]) != cb.from_user.id):
            await cb.answer("Лише СЕО, Дипломат або Помічник дипломата можуть відкривати QR Синергії", show_alert=True)
            return
        await send_syndicate_qr(cb.bot, settings, game, cb.from_user.id, force_synergy=True)
        await cb.answer("QR-код Синергії надіслано!")

    @router.callback_query(F.data == "pl:ally_ask")
    async def cb_ally_ask(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        pending_input[cb.from_user.id] = "pl:ally_code"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="pl:synergy")]])
        await _edit_or_send(cb, "🔑 <b>Надішліть у чат код синергії іншої команди:</b>", kb)
        await cb.answer()

    @router.callback_query(F.data.startswith("pl:syn_conf:"))
    async def cb_synergy_ceo_confirm(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        req_id = int(cb.data.split(":")[2])
        try:
            res = await game.confirm_synergy_by_ceo(cb.from_user.id, req_id)
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return

        if cb.message:
            try:
                await cb.message.edit_text(
                    "✅ <b>Ваше підтвердження прийнято!</b>"
                    + (" Синергія активована!" if res["completed"] else " Очікуємо натискання «Підтвердити» від СЕО іншої команди."),
                    parse_mode="HTML",
                )
            except Exception:
                pass
        if res["completed"]:
            await _notify_synergy_step(cb.bot, game, sync, res)
            await cb.answer("🎉 Синергія активована (+1,000,000 FD)!")
        else:
            await cb.answer("✅ Підтверджено! Чекаємо другого СЕО.")

    # =========================================================================
    # STAGE 3: SPLIT OR STEAL CEO SECRET CHOICE
    # =========================================================================
    @router.callback_query(F.data.startswith("pl:duel_open:"))
    async def cb_duel_open_from_menu(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        duel = await game.get_active_duel_for_ceo(cb.from_user.id)
        if not duel:
            await cb.answer("Активний вибір Split or Steal не знайдено або вже зроблено.", show_alert=True)
            return
        duel_id = int(duel["id"])
        team_name = duel["name_a"] if int(duel["ceo_a_tg_id"]) == cb.from_user.id else duel["name_b"]
        duel_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="🤝 Поділити", callback_data=f"pl:duel:{duel_id}:SPLIT"),
                    InlineKeyboardButton(text="🥷 Забрати все", callback_data=f"pl:duel:{duel_id}:STEAL"),
                ],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="pl:menu")],
            ]
        )
        await _edit_or_send(
            cb,
            f"⚖️ <b>SPLIT OR STEAL — ЧАС РІШЕННЯ!</b>\n"
            f"Команда: <b>«{html.escape(team_name)}»</b>\n"
            f"Банк: <b>{int(duel['pot']):,} FD</b>\n\n"
            "Оберіть таємно вашу дію:",
            duel_kb,
        )
        await cb.answer()

    @router.callback_query(F.data.startswith("pl:duel:"))
    async def cb_duel_choice(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        _, _, duel_id_s, choice = cb.data.split(":")
        duel_id = int(duel_id_s)
        try:
            duel = await game.submit_duel_choice(cb.from_user.id, choice, market=market)  # type: ignore[arg-type]
        except ValueError as exc:
            await cb.answer(str(exc), show_alert=True)
            return

        choice_ua = "🤝 Поділити" if choice == "SPLIT" else "🥷 Забрати все"
        if cb.message:
            try:
                await cb.message.edit_text(f"✅ Ваш вибір: <b>{choice_ua}</b> зафіксовано!", parse_mode="HTML")
            except Exception:
                pass

        # Update admin monitor & resolve immediately if BOTH CEOs have pressed their button!
        mon = ADMIN_DUEL_MONITORS.get(duel_id)
        if duel.get("choice_a") and duel.get("choice_b"):
            res = await game.resolve_duel(market=market)
            if res.get("pitch_summary"):
                await sync.broadcast_trading_closed(res["pitch_summary"])
            await sync.broadcast_duel_result(res)
            await sync.broadcast_all_menus(force_new=False)
            await sync.broadcast_web_snapshot("duel_resolved", {"duel_result": res})

            outcome_map = {
                "BOTH_SPLIT": f"🤝 Обидві команди поділили! Кожна отримала по +1,500,000 FD.",
                "A_STEALS": f"🥷 «{html.escape(res['name_a'])}» ЗАБРАЛИ ВСІ 3,000,000 FD!",
                "B_STEALS": f"🥷 «{html.escape(res['name_b'])}» ЗАБРАЛИ ВСІ 3,000,000 FD!",
                "BOTH_STEAL": "💥 Обидві команди спробували вкрасти — весь банк 3,000,000 FD згорів!",
            }
            outcome_txt = outcome_map.get(res["outcome"], res["outcome"])
            if mon:
                rem_teams = await game.get_eligible_duel_syndicates()
                next_btns = (
                    [[InlineKeyboardButton(text="➡️ Наступна дуель", callback_data="adm:s3:duel_pick")]]
                    if len(rem_teams) >= 2
                    else [[InlineKeyboardButton(text="✅ Всі дуелі завершено → Етап 4", callback_data="adm:s4:start")]]
                )
                next_btns.append([InlineKeyboardButton(text="⬅️ Меню Етапу 3", callback_data="adm:s3")])
                try:
                    await cb.bot.edit_message_text(
                        chat_id=mon[0],
                        message_id=mon[1],
                        text=(
                            f"🎭 <b>ДУЕЛЬ ЗАВЕРШЕНА! Всі позиції зали примусово закрито.</b>\n\n"
                            f"{outcome_txt}\n"
                            f"• {html.escape(res['name_a'])}: <b>{res['choice_a']}</b>\n"
                            f"• {html.escape(res['name_b'])}: <b>{res['choice_b']}</b>"
                        ),
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=next_btns),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
        else:
            if mon:
                try:
                    sa = await game.get_syndicate_details(int(duel["syndicate_a"]))
                    sb = await game.get_syndicate_details(int(duel["syndicate_b"]))
                    na = html.escape(sa["name"] if sa else "Команда А")
                    nb = html.escape(sb["name"] if sb else "Команда Б")
                    ca_lbl = "✅ зробив вибір" if duel.get("choice_a") else "⏳ очікується"
                    cb_lbl = "✅ зробив вибір" if duel.get("choice_b") else "⏳ очікується"
                    await cb.bot.edit_message_text(
                        chat_id=mon[0],
                        message_id=mon[1],
                        text=(
                            f"🎭 <b>ДУЕЛЬ: {na} vs {nb}</b>\n\n"
                            f"• Вибір {na}: {ca_lbl}\n"
                            f"• Вибір {nb}: {cb_lbl}"
                        ),
                        reply_markup=InlineKeyboardMarkup(
                            inline_keyboard=[
                                [InlineKeyboardButton(text="🎭 Розкрити примусово", callback_data=f"adm:s3:duel_force:{duel_id}")],
                                [InlineKeyboardButton(text="⬅️ Меню Етапу 3", callback_data="adm:s3")],
                            ]
                        ),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
        await cb.answer(f"Вибір {choice_ua} зафіксовано!")

    # =========================================================================
    # STAGE 4: CEO HEADHUNT REQUEST -> NOTIFIES ADMIN
    # =========================================================================
    @router.callback_query(F.data == "pl:hh_ask")
    async def cb_hh_ask_team(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        player = await game.get_player(cb.from_user.id)
        if not player or not player.get("syndicate_id"):
            return
        my_syn_id = int(player["syndicate_id"])
        if not await game.is_syndicate_eligible_for_headhunt(my_syn_id):
            await cb.answer("Купівля доступна лише командам поза Топ-3!", show_alert=True)
            return
        syns = await game.list_syndicates_with_totals()
        rows = []
        for s in syns:
            if int(s["id"]) == my_syn_id:
                continue
            buyable = [m for m in (s.get("members") or []) if m.get("role") != "CEO"]
            if buyable:
                rows.append([InlineKeyboardButton(text=f"🏢 {s['name']} ({len(buyable)} доступн.)", callback_data=f"pl:hh_t:{s['id']}")])
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="pl:menu")])
        await _edit_or_send(cb, "💸 <b>ЗАПИТ НА КУПІВЛЮ ГРАВЦЯ (1/2)</b>\nЗ якої команди хочете викупити гравця (окрім СЕО)?", InlineKeyboardMarkup(inline_keyboard=rows))
        await cb.answer()

    @router.callback_query(F.data.startswith("pl:hh_t:"))
    async def cb_hh_ask_player(cb: CallbackQuery) -> None:
        if not cb.from_user:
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
        rows = [[InlineKeyboardButton(text=f"👤 {m['full_name']} ({ROLE_LABELS_UA.get(m['role'], m['role'])} · {int(m['wallet']):,} FD)", callback_data=f"pl:hh_send:{from_id}:{m['tg_id']}")] for m in buyable]
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="pl:hh_ask")])
        await _edit_or_send(cb, f"💸 <b>ЗАПИТ НА КУПІВЛЮ (2/2)</b>\nОберіть гравця з «{html.escape(syn['name'])}»:", InlineKeyboardMarkup(inline_keyboard=rows))
        await cb.answer()

    @router.callback_query(F.data.startswith("pl:hh_send:"))
    async def cb_hh_send_admin(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        _, _, from_s, target_s = cb.data.split(":")
        buyer = await game.get_player(cb.from_user.id)
        target = await game.get_player(int(target_s))
        if not buyer or not buyer.get("syndicate_id") or not target:
            await cb.answer("Помилка", show_alert=True)
            return
        buyer_syn = await game.get_syndicate_details(int(buyer["syndicate_id"]))
        donor_syn = await game.get_syndicate_details(int(from_s))
        if not buyer_syn or not donor_syn:
            return

        admin_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="💸 Провести купівлю (обрати суму)", callback_data=f"adm:hh_amt:{from_s}:{target_s}:{buyer_syn['id']}")]
            ]
        )
        for adm_id in settings.admin_tg_ids:
            try:
                await cb.bot.send_message(
                    adm_id,
                    f"🔔 <b>ЗАПИТ НА КУПІВЛЮ ГРАВЦЯ (Headhunting)!</b>\n\n"
                    f"• Хто купує: <b>«{html.escape(buyer_syn['name'])}»</b> (СЕО {html.escape(buyer['full_name'])})\n"
                    f"• Кого хочуть купити: <b>{html.escape(target['full_name'])}</b>\n"
                    f"• З команди: <b>«{html.escape(donor_syn['name'])}»</b>\n\n"
                    "Оголосіть торги та проведіть трансфер:",
                    reply_markup=admin_kb,
                    parse_mode="HTML",
                )
            except Exception:
                pass

        await _edit_or_send(
            cb,
            f"✅ <b>Запит на купівлю {html.escape(target['full_name'])} надіслано ведучому!</b> Очікуйте оголошення торгів.",
            InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🏠 В головне меню", callback_data="pl:menu")]]),
        )
        await cb.answer("Запит надіслано адміністратору!")

    # =========================================================================
    # TRADING CALLBACKS (STAKE + LEVERAGE SELECTOR + LONG / SHORT / CLOSE)
    # =========================================================================
    @router.callback_query(F.data.startswith("pl:stake:"))
    async def cb_trade_stake(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        if cb.from_user.id in settings.admin_tg_ids:
            await cb.answer("⛔️ Адміністратор не бере участі в торгах", show_alert=True)
            return
        val = cb.data.split(":")[2]
        sync._selected_stake[cb.from_user.id] = val
        await sync.send_or_update_trade_message(cb.from_user.id)
        lbl = "ALL-IN" if val == "ALL_IN" else f"{int(val) // 1000}k"
        await cb.answer(f"✅ Обрано ставку: {lbl}")

    @router.callback_query(F.data.startswith("pl:lev:"))
    async def cb_trade_leverage(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        if cb.from_user.id in settings.admin_tg_ids:
            await cb.answer("⛔️ Адміністратор не бере участі в торгах", show_alert=True)
            return
        try:
            lv = int(cb.data.split(":")[2])
        except ValueError:
            await cb.answer("Невірне плече", show_alert=True)
            return
        if lv not in (1, 3, 5):
            await cb.answer("Доступні плечі: x1, x3, x5", show_alert=True)
            return
        sync._selected_leverage[cb.from_user.id] = lv
        await sync.send_or_update_trade_message(cb.from_user.id)
        await cb.answer(f"⚡ Обрано плече: x{lv}")

    @router.callback_query(F.data.startswith("pl:open_sel:"))
    async def cb_trade_open_selected(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        tg_id = cb.from_user.id
        if tg_id in settings.admin_tg_ids:
            await cb.answer("⛔️ Адміністратор не бере участі в торгах", show_alert=True)
            return
        sd = cb.data.split(":")[2]
        stake = sync._selected_stake.get(tg_id, "250000")
        lev = str(sync._selected_leverage.get(tg_id, 5))
        try:
            _, msg = await _handle_trade_open(tg_id, ["open", sd, stake, lev], cb.bot, market, sync)
            await cb.answer(msg)
        except Exception as exc:
            await cb.answer(f"⚠️ {exc}", show_alert=True)

    @router.callback_query(F.data.startswith("pl:open:"))
    async def cb_trade_open(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        tg_id = cb.from_user.id
        if tg_id in settings.admin_tg_ids:
            await cb.answer("⛔️ Адміністратор не бере участі в торгах", show_alert=True)
            return
        parts = cb.data.split(":")[1:]  # ["open", side, margin, lev]
        try:
            _, msg = await _handle_trade_open(tg_id, parts, cb.bot, market, sync)
            await cb.answer(msg)
        except Exception as exc:
            await cb.answer(f"⚠️ {exc}", show_alert=True)

    @router.callback_query(F.data == "pl:close")
    async def cb_trade_close(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        if cb.from_user.id in settings.admin_tg_ids:
            await cb.answer("⛔️ Адміністратор не бере участі в торгах", show_alert=True)
            return
        try:
            _, msg = await _handle_trade_close(cb.from_user.id, cb.bot, market, sync)
            await cb.answer(msg, show_alert=True)
        except Exception as exc:
            await cb.answer(f"⚠️ {exc}", show_alert=True)

    # =========================================================================
    # LEGACY CALLBACKS (kept safe)
    # =========================================================================
    @router.callback_query(F.data == "noop")
    async def cb_noop(cb: CallbackQuery) -> None:
        await cb.answer("⏳ Скоро почнуться торги!", show_alert=False)

    # =========================================================================
    # PLAYER TEXT INPUTS (Team name, Join code, Synergy code)
    # =========================================================================
    @router.message(F.text & ~F.text.startswith("/"))
    async def handle_pending_text(message: Message) -> None:
        if not message.from_user or not message.text:
            return
        tg_id = message.from_user.id
        mode = pending_input.get(tg_id)
        if not mode or mode.startswith("adm:"):
            return

        text = message.text.strip()
        try:
            if mode in ("pl:syndicate_name", "syndicate_name"):
                syn = await game.create_syndicate(tg_id, text)
                pending_input.pop(tg_id, None)
                await message.answer(
                    f"✅ Команду <b>«{html.escape(syn['name'])}»</b> створено! Ви — 👑 СЕО.\n"
                    f"Код для команди: <code>{syn['code_4']}</code>",
                    parse_mode="HTML",
                )
                await send_syndicate_qr(message.bot, settings, game, tg_id)
                await sync.send_player_main_menu(tg_id, force_new_message=True)
                await sync.broadcast_web_snapshot("syndicate_created")

            elif mode in ("pl:join_code", "join_code"):
                syn = await game.join_syndicate_by_code(tg_id, text)
                pending_input.pop(tg_id, None)
                await message.answer(f"✅ Ви увійшли до команди <b>«{html.escape(syn['name'])}»</b>!", parse_mode="HTML")
                await sync.send_player_main_menu(tg_id, force_new_message=True)
                await sync.broadcast_web_snapshot("player_joined")

            elif mode in ("pl:ally_code", "ally_code"):
                res = await game.request_synergy(tg_id, text)
                pending_input.pop(tg_id, None)
                await _notify_synergy_step(message.bot, game, sync, res)
                if res["completed"]:
                    await message.answer("🎉 Синергія успішно активована!")
                else:
                    await message.answer(
                        "🤝 Запит на Синергію створено! Очікується натискання <b>«Підтвердити»</b> обома СЕО.",
                        parse_mode="HTML",
                    )

            elif mode.startswith("custom_trade:"):
                _, sd, lv = mode.split(":", 2)
                clean_num = text.replace(" ", "").replace(",", "")
                if not clean_num.isdigit() or int(clean_num) <= 0:
                    raise ValueError("Введіть додатне ціле число (наприклад 150000)")
                _, msg = await _handle_trade_open(tg_id, ["open", sd, clean_num, lv], message.bot, market, sync)
                pending_input.pop(tg_id, None)
                await message.answer(f"✅ {msg}")
        except Exception as exc:
            await message.answer(f"⚠️ {exc}\nСпробуйте ще раз або /cancel для скасування.")

    return router
