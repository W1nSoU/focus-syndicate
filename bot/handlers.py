from __future__ import annotations

import io
import logging
from typing import Any, Callable, Coroutine, Optional

import qrcode
from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from bot.admin_handlers import send_admin_dashboard
from bot.sync import GameSyncHub
from bot.widgets_api import extract_widget_query_fields
from config import Settings
from engine.game import GameEngine, VALID_ROLES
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
        if not tg_id:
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


async def send_syndicate_qr(bot: Bot, settings: Settings, game: GameEngine, tg_id: int) -> None:
    player = await game.get_player(tg_id)
    if not player or not player.get("syndicate_id"):
        await bot.send_message(tg_id, "Ви ще не в синдикаті. Створіть або приєднайтесь спочатку.")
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

    if state["phase"] == "SYNERGY":
        token = syn["synergy_token"]
        link = make_deep_link(bot_username, f"ally_{token}")
        caption = (
            f"⚡ <b>QR Синергії: {syn['name']}</b>\n"
            f"Ваш ресурс: <b>{syn['resource_name']}</b>\n"
            f"Код синергії: <code>{token}</code>\n"
            f"Покажіть цей QR іншому синдикату для +1,000,000 FD кожному!"
        )
        qr_file = make_qr_input_file(link, filename=f"ally_{token}.png")
    else:
        code_4 = syn["code_4"]
        link = make_deep_link(bot_username, f"syn_{code_4}")
        caption = (
            f"🏢 <b>QR Синдикату «{syn['name']}»</b>\n"
            f"Код для входу: <code>{code_4}</code>\n"
            f"Гості можуть відсканувати QR або ввести код у боті."
        )
        qr_file = make_qr_input_file(link, filename=f"syn_{code_4}.png")

    await bot.send_photo(tg_id, photo=qr_file, caption=caption, parse_mode="HTML")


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
    await sync.send_or_refresh_widget(tg_id)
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
    await sync.send_or_refresh_widget(tg_id)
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
    return True, f"Закрито угоду! PnL: {pnl:+,} FD"


def create_widget_query_handler(
    settings: Settings,
    bot: Bot,
    game: GameEngine,
    market: MarketEngine,
    sync: GameSyncHub,
    pending_input: dict[int, str],
) -> Callable[[dict[str, Any]], Coroutine[Any, Any, None]]:
    """Handles Bot API 10.4 widget_query updates triggered by TelegramWidget.request(...)."""

    async def handle_widget_query(wq: dict[str, Any]) -> None:
        query_id, from_user, _chat_id, _message_id, cmd = extract_widget_query_fields(wq)
        tg_id = int(from_user.get("id", 0))
        if not tg_id:
            await sync.widgets.answer_widget_query(query_id, "Користувача не розпізнано")
            return

        full_name = " ".join(
            x for x in [from_user.get("first_name", ""), from_user.get("last_name", "")] if x
        ).strip() or f"Гравець {tg_id}"
        username = str(from_user.get("username") or "")
        await game.ensure_player(tg_id, full_name, username)

        state = await game.get_state()
        if state["phase"] == "PRE_MARKET_LOCK" and cmd != "refresh":
            await sync.send_or_refresh_widget(tg_id)
            await sync.widgets.answer_widget_query(query_id, "⏳ Скоро почнуться торги — дії заблоковано")
            return

        try:
            if cmd == "refresh":
                await sync.send_or_refresh_widget(tg_id)
                await sync.widgets.answer_widget_query(query_id, "Оновлено")
                return

            if cmd == "syn_new":
                if state["phase"] != "LOBBY":
                    raise ValueError("Створювати синдикат можна лише в лобі")
                pending_input[tg_id] = "syndicate_name"
                await bot.send_message(tg_id, "🏢 Надішліть у чат назву нового синдикату (2–32 символи):")
                await sync.widgets.answer_widget_query(query_id, "Введіть назву в чаті")
                return

            if cmd == "syn_join":
                if state["phase"] != "LOBBY":
                    raise ValueError("Приєднуватись можна лише в лобі")
                pending_input[tg_id] = "join_code"
                await bot.send_message(tg_id, "🔑 Надішліть у чат 4-значний код синдикату:")
                await sync.widgets.answer_widget_query(query_id, "Введіть код в чаті")
                return

            if cmd == "myqr":
                await send_syndicate_qr(bot, settings, game, tg_id)
                await sync.widgets.answer_widget_query(query_id, "QR надіслано в чат")
                return

            if cmd.startswith("role:"):
                _, target_str, role = cmd.split(":", 2)
                if role not in VALID_ROLES:
                    raise ValueError("Невідома роль")
                await game.assign_role(tg_id, int(target_str), role)
                await sync.broadcast_all_widgets()
                await sync.broadcast_web_snapshot("role_updated")
                await sync.widgets.answer_widget_query(query_id, f"Роль {role} призначено")
                return

            if cmd.startswith("open:"):
                _, msg = await _handle_trade_open(tg_id, cmd.split(":"), bot, market, sync)
                await sync.widgets.answer_widget_query(query_id, msg)
                return

            if cmd.startswith("ask_amt:"):
                _, sd, lv = cmd.split(":", 2)
                pending_input[tg_id] = f"custom_trade:{sd}:{lv}"
                side_lbl = "LONG" if sd == "L" else "SHORT"
                await bot.send_message(
                    tg_id,
                    f"💵 Введіть у чат суму маржі в FD для <b>{side_lbl} x{lv}</b> (наприклад <code>150000</code>):",
                    parse_mode="HTML",
                )
                await sync.widgets.answer_widget_query(query_id, "Введіть суму в чаті")
                return

            if cmd == "close":
                _, msg = await _handle_trade_close(tg_id, bot, market, sync)
                await sync.widgets.answer_widget_query(query_id, msg)
                return

            if cmd == "ally_ask":
                if state["phase"] != "SYNERGY":
                    raise ValueError("Синергія зараз закрита")
                pending_input[tg_id] = "ally_code"
                await bot.send_message(tg_id, "⚡ Надішліть код синергії іншого синдикату (наприклад AB12CD):")
                await sync.widgets.answer_widget_query(query_id, "Введіть код синергії в чаті")
                return

            if cmd.startswith("duel:"):
                _, choice = cmd.split(":", 1)
                await game.submit_duel_choice(tg_id, choice)
                await sync.broadcast_all_widgets()
                await sync.broadcast_web_snapshot("duel_choice")
                await sync.widgets.answer_widget_query(query_id, f"Вибір «{choice}» прийнято")
                return

            if cmd.startswith("pbet:"):
                _, pred, amount_str = cmd.split(":", 2)
                await game.place_duel_bet(tg_id, pred, int(amount_str))
                await sync.send_or_refresh_widget(tg_id)
                await sync.broadcast_web_snapshot("duel_bet")
                await sync.widgets.answer_widget_query(query_id, "Ставку прийнято!")
                return

            await sync.widgets.answer_widget_query(query_id, "Невідома команда")
        except Exception as exc:
            await sync.send_or_refresh_widget(tg_id)
            await sync.widgets.answer_widget_query(query_id, f"⚠️ {exc}")

    return handle_widget_query


def create_player_router(
    settings: Settings,
    game: GameEngine,
    market: MarketEngine,
    sync: GameSyncHub,
    pending_input: dict[int, str],
) -> Router:
    """Aiogram router for player /start, deep-link QR joins, text prompts, and legacy inline fallback."""
    router = Router(name="player")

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

        # Admin gets the Admin Panel immediately on /start plus their test player widget
        if tg_id in settings.admin_tg_ids and not payload.startswith(("syn_", "ally_")):
            await send_admin_dashboard(message, game, market, edit=False)
            await game.ensure_player(tg_id, full_name, username)
            await sync.send_or_refresh_widget(tg_id, force_new_message=True)
            return

        await game.ensure_player(tg_id, full_name, username)

        # Handle deep links from QR codes
        feedback: Optional[str] = None
        if payload.startswith("syn_"):
            code_4 = payload[4:].strip()
            try:
                syn = await game.join_syndicate_by_code(tg_id, code_4)
                feedback = f"✅ Ви приєдналися до синдикату «{syn['name']}»!"
                await sync.broadcast_web_snapshot("player_joined")
            except Exception as exc:
                feedback = f"⚠️ Не вдалося приєднатись: {exc}"
        elif payload.startswith("ally_"):
            token = payload[5:].strip()
            try:
                res = await game.connect_synergy(tg_id, token)
                feedback = (
                    f"⚡ Синергія з «{res['partner_syndicate']}» активована! "
                    f"+{res['bonus']:,} FD кожному синдикату."
                )
                await sync.broadcast_all_widgets()
                await sync.broadcast_web_snapshot("synergy_connected")
            except Exception as exc:
                feedback = f"⚠️ Помилка синергії: {exc}"

        if feedback:
            await message.answer(feedback)
        await sync.send_or_refresh_widget(tg_id, force_new_message=True)
        if payload:
            await sync.broadcast_web_snapshot("lobby_update")

    @router.message(Command("legacy"))
    async def cmd_legacy(message: Message) -> None:
        if not message.from_user:
            return
        tg_id = message.from_user.id
        await game.ensure_player(tg_id, message.from_user.full_name or f"Гравець {tg_id}", message.from_user.username or "")
        await game.set_legacy_mode(tg_id, True)
        await sync.send_or_refresh_widget(tg_id, force_new_message=True)

    @router.message(Command("widget"))
    async def cmd_widget(message: Message) -> None:
        if not message.from_user:
            return
        tg_id = message.from_user.id
        await game.ensure_player(tg_id, message.from_user.full_name or f"Гравець {tg_id}", message.from_user.username or "")
        await game.set_legacy_mode(tg_id, False)
        await sync.send_or_refresh_widget(tg_id, force_new_message=True)

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message) -> None:
        if not message.from_user:
            return
        pending_input.pop(message.from_user.id, None)
        await message.answer("Скасовано.")

    @router.callback_query(F.data == "noop")
    async def cb_noop(cb: CallbackQuery) -> None:
        await cb.answer("⏳ Скоро почнуться торги!", show_alert=False)

    @router.callback_query(F.data.startswith("leg:"))
    async def cb_legacy(cb: CallbackQuery) -> None:
        if not cb.from_user:
            return
        tg_id = cb.from_user.id
        data = cb.data or ""
        action = data[4:]
        state = await game.get_state()
        if state["phase"] == "PRE_MARKET_LOCK" and action != "refresh":
            await cb.answer("⏳ Скоро почнуться торги — дії заблоковано", show_alert=True)
            await sync.send_or_refresh_widget(tg_id)
            return

        try:
            if action == "refresh":
                await sync.send_or_refresh_widget(tg_id)
                await cb.answer("Оновлено")
            elif action == "syn_new":
                pending_input[tg_id] = "syndicate_name"
                await cb.message.answer("🏢 Надішліть у чат назву нового синдикату (2–32 символи):")
                await cb.answer()
            elif action == "syn_join":
                pending_input[tg_id] = "join_code"
                await cb.message.answer("🔑 Надішліть у чат 4-значний код синдикату:")
                await cb.answer()
            elif action == "myqr":
                await send_syndicate_qr(cb.bot, settings, game, tg_id)
                await cb.answer()
            elif action == "close":
                _, msg = await _handle_trade_close(tg_id, cb.bot, market, sync)
                await cb.answer(msg, show_alert=True)
            elif action.startswith("open:"):
                _, msg = await _handle_trade_open(tg_id, action.split(":"), cb.bot, market, sync)
                await cb.answer(msg)
        except Exception as exc:
            await cb.answer(f"⚠️ {exc}", show_alert=True)

    @router.message(F.text & ~F.text.startswith("/"))
    async def handle_pending_text(message: Message) -> None:
        if not message.from_user or not message.text:
            return
        tg_id = message.from_user.id
        mode = pending_input.get(tg_id)
        if not mode:
            return

        state = await game.get_state()
        if state["phase"] == "PRE_MARKET_LOCK":
            pending_input.pop(tg_id, None)
            await message.answer("⏳ Скоро почнуться торги — введення скасовано.")
            await sync.send_or_refresh_widget(tg_id)
            return

        text = message.text.strip()
        try:
            if mode == "syndicate_name":
                syn = await game.create_syndicate(tg_id, text)
                pending_input.pop(tg_id, None)
                await message.answer(
                    f"✅ Синдикат <b>«{syn['name']}»</b> створено! Ви — CEO.\n"
                    f"Код для команди: <code>{syn['code_4']}</code>",
                    parse_mode="HTML",
                )
                await send_syndicate_qr(message.bot, settings, game, tg_id)
                await sync.send_or_refresh_widget(tg_id)
                await sync.broadcast_web_snapshot("syndicate_created")

            elif mode == "join_code":
                syn = await game.join_syndicate_by_code(tg_id, text)
                pending_input.pop(tg_id, None)
                await message.answer(f"✅ Ви увійшли в синдикат <b>«{syn['name']}»</b>!", parse_mode="HTML")
                await sync.broadcast_all_widgets()
                await sync.broadcast_web_snapshot("player_joined")

            elif mode == "ally_code":
                res = await game.connect_synergy(tg_id, text)
                pending_input.pop(tg_id, None)
                await message.answer(
                    f"⚡ Синергія з <b>«{res['partner_syndicate']}»</b> успішна! "
                    f"+{res['bonus']:,} FD кожному синдикату.",
                    parse_mode="HTML",
                )
                await sync.broadcast_all_widgets()
                await sync.broadcast_web_snapshot("synergy_connected")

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
