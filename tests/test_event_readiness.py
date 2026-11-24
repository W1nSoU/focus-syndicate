from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.sync import GameSyncHub, build_player_main_keyboard, build_trade_keyboard, format_trade_text
from config import Settings
from db.sqlite import Database
from engine.game import GameEngine, ROLE_LABELS_UA, VALID_ROLES
from engine.market import MarketEngine
from web.app import build_full_snapshot


@pytest.fixture
async def env(tmp_path):
    db = Database(str(tmp_path / "test_focus.db"))
    await db.init(initial_balance=1_000_000)
    admin_ids = {999}
    game = GameEngine(db, initial_balance=1_000_000)
    market = MarketEngine(db, admin_tg_ids=admin_ids)
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=42))
    bot.edit_message_text = AsyncMock()
    widgets = MagicMock()
    ws_broadcast = AsyncMock()
    sync = GameSyncHub(bot, widgets, game, market, ws_broadcast, admin_tg_ids=admin_ids)
    return db, game, market, sync, bot, admin_ids


@pytest.mark.asyncio
async def test_new_roles_assistant_diplomat_and_accountant(env):
    _, game, market, _, _, _ = env
    assert "DIPLOMAT_ASSISTANT" in VALID_ROLES
    assert "ACCOUNTANT" in VALID_ROLES
    assert "Помічник дипломата" in ROLE_LABELS_UA["DIPLOMAT_ASSISTANT"]
    assert "Бухгалтер" in ROLE_LABELS_UA["ACCOUNTANT"]

    await game.start_game()
    await game.ensure_player(1, "CEO A")
    await game.ensure_player(2, "Asst A")
    await game.ensure_player(3, "Acc A")
    await game.ensure_player(4, "CEO B")
    syn_a = await game.create_syndicate(1, "Alpha")
    await game.join_syndicate_by_code(2, syn_a["code_4"])
    await game.join_syndicate_by_code(3, syn_a["code_4"])
    syn_b = await game.create_syndicate(4, "Beta")

    await game.assign_role(1, 2, "DIPLOMAT_ASSISTANT")
    await game.assign_role(1, 3, "ACCOUNTANT")

    # Stage 1 speaker fallback picks DIPLOMAT_ASSISTANT when no DIPLOMAT is assigned
    speakers = await game.get_eligible_speakers(stage=1)
    alpha_sp = next(s for s in speakers if int(s["syndicate_id"]) == int(syn_a["id"]))
    assert int(alpha_sp["tg_id"]) == 2

    # Stage 2: DIPLOMAT_ASSISTANT can scan/request Synergy QR
    await game.set_stage(2)
    req = await game.request_synergy(2, syn_b["synergy_token"])
    assert req["completed"] is False
    # Both CEOs confirm -> +1M synergy bonus
    await game.confirm_synergy_by_ceo(1, req["req_id"])
    fin = await game.confirm_synergy_by_ceo(4, req["req_id"])
    assert fin["completed"] is True

    # Accountant ledger summary aggregates initial + synergy
    ledger_sum = await game.get_syndicate_ledger_summary(int(syn_a["id"]))
    assert ledger_sum is not None
    assert ledger_sum["categories"]["initial"] == 3_000_000
    assert ledger_sum["categories"]["synergy"] == 1_000_000
    assert ledger_sum["syndicate"]["total_capital"] == 4_000_000


@pytest.mark.asyncio
async def test_admin_excluded_from_trading_and_broadcasts(env):
    _, game, market, sync, bot, admin_ids = env
    await game.start_game()
    await game.ensure_player(999, "Admin User")  # even if admin existed in players table
    await game.ensure_player(10, "CEO Alpha")
    await game.ensure_player(20, "Trader Beta")
    syn_a = await game.create_syndicate(10, "Alpha")
    await game.create_syndicate(20, "Beta")

    await market.start_pitch(syn_a["id"], 10, require_deposit=False)

    # Admin strictly blocked from trading
    with pytest.raises(ValueError, match="Адміністратор не бере участі"):
        await market.open_position(999, "LONG", 100_000, 5)
    with pytest.raises(ValueError, match="Адміністратор не бере участі"):
        await market.close_position(999)

    # Trading start broadcast skips admin 999
    await sync.broadcast_trading_started()
    sent_chat_ids = {call.args[0] for call in bot.send_message.await_args_list}
    assert 999 not in sent_chat_ids
    assert 20 in sent_chat_ids

    # Web snapshot excludes admin from players_count and top_players
    snap = await build_full_snapshot(game, market, exclude_tg_ids=admin_ids)
    assert all(int(p["tg_id"]) != 999 for p in snap["players"])
    assert snap["players_count"] == 2


@pytest.mark.asyncio
async def test_split_or_steal_uses_live_ceo_skips_trade_spam_and_menu_fallback(env):
    _, game, market, sync, bot, _ = env
    await game.start_game()
    await game.ensure_player(10, "Founder A")
    await game.ensure_player(11, "New CEO A")
    await game.ensure_player(20, "CEO B")
    await game.ensure_player(30, "Spectator C")

    syn_a = await game.create_syndicate(10, "Alpha")
    await game.join_syndicate_by_code(11, syn_a["code_4"])
    await game.assign_role(10, 11, "CEO")  # Transfer CEO role to 11
    syn_b = await game.create_syndicate(20, "Beta")
    await game.create_syndicate(30, "Gamma")

    duel_prep = await game.prepare_duel(syn_a["id"], syn_b["id"], market=market)
    duel = await game.confirm_start_duel(int(duel_prep["id"]), market=market)
    assert duel["ceo_a_tg_id"] == 11
    assert duel["ceo_b_tg_id"] == 20

    # Active duel menu fallback button appears for both CEOs
    assert await game.get_active_duel_for_ceo(11) is not None
    assert await game.get_active_duel_for_ceo(20) is not None
    assert await game.get_active_duel_for_ceo(30) is None
    kb_ceo = build_player_main_keyboard(stage=3, has_syndicate=True, role="CEO", is_active=True, pending_duel_id=duel["id"])
    flat_cbs = [btn.callback_data for row in kb_ceo.inline_keyboard for btn in row]
    assert f"pl:duel_open:{duel['id']}" in flat_cbs

    # Trading broadcast for duel pitch skips dueling CEOs (11 and 20) so their Split/Steal buttons aren't buried
    bot.send_message.reset_mock()
    await sync.broadcast_trading_started()
    sent_chat_ids = {call.args[0] for call in bot.send_message.await_args_list}
    assert 11 not in sent_chat_ids
    assert 20 not in sent_chat_ids
    assert 30 in sent_chat_ids

    # After both submit, resolve + broadcast_duel_result notifies everyone
    await game.submit_duel_choice(11, "SPLIT")
    await game.submit_duel_choice(20, "STEAL")
    res = await game.resolve_duel(market=market)
    assert res["outcome"] == "B_STEALS"
    assert await game.get_active_duel_for_ceo(11) is None

    bot.send_message.reset_mock()
    await sync.broadcast_duel_result(res)
    result_recipients = {call.args[0] for call in bot.send_message.await_args_list}
    assert {10, 11, 20, 30}.issubset(result_recipients)


@pytest.mark.asyncio
async def test_full_game_reset_wipes_all_data_and_sequences(env):
    _, game, _, sync, _, _ = env
    await game.start_game()
    await game.ensure_player(10, "Alice")
    s1 = await game.create_syndicate(10, "Alpha")
    assert s1["id"] == 1
    sync._selected_stake[10] = "500000"
    sync._selected_leverage[10] = 3

    await game.stop_game()
    sync.clear_runtime_state()

    st = await game.get_state()
    assert st["is_active"] == 0
    assert st["phase"] == "OFFLINE"
    assert st["board_mode"] == "OFFLINE"
    assert await game.get_all_players() == []
    assert await game.list_syndicates_with_totals() == []
    assert sync._selected_stake == {}
    assert sync._selected_leverage == {}

    # Next syndicate after full reset starts cleanly at id=1 again
    await game.start_game()
    await game.ensure_player(50, "New Player")
    s_new = await game.create_syndicate(50, "Fresh Team")
    assert s_new["id"] == 1


@pytest.mark.asyncio
async def test_anti_royalty_farming_once_per_player_per_pitch(env):
    _, game, market, _, _, _ = env
    await game.start_game()
    await game.ensure_player(10, "Speaker")
    await game.ensure_player(20, "Farmer")
    syn_a = await game.create_syndicate(10, "Alpha")
    await game.create_syndicate(20, "Beta")

    await market.start_pitch(syn_a["id"], 10, require_deposit=False)

    # First open -> 2% of 500,000 = +10,000 FD royalty
    await market.open_position(20, "LONG", 500_000, 1)
    p1 = await market.get_active_pitch()
    assert int(p1["royalty_paid"]) == 10_000

    # Close and reopen on the SAME pitch -> NO extra royalty printed
    await market.close_position(20, enforce_hold=False)
    await market.open_position(20, "LONG", 200_000, 1)
    p2 = await market.get_active_pitch()
    assert int(p2["royalty_paid"]) == 10_000


def test_leverage_selector_and_frozen_settings_replace():
    pitch = {"status": "RUNNING", "current_price": 1.0, "case_title": "Test"}
    kb = build_trade_keyboard(pitch, None, is_own_team=False, selected_stake="250000", selected_leverage=3)
    assert kb is not None
    flat = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert "pl:lev:1" in flat and "pl:lev:3" in flat and "pl:lev:5" in flat

    txt = format_trade_text({"wallet": 1_000_000}, pitch, None, 0, False, "Alpha", selected_leverage=3)
    assert "x3" in txt

    s = Settings(
        bot_token="tok",
        bot_username="",
        admin_tg_ids={1},
        host="0.0.0.0",
        port=8000,
        db_path="test.db",
        initial_balance=1_000_000,
    )
    s2 = replace(s, bot_username="focus_bot")
    assert s2.bot_username == "focus_bot"
