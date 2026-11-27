from __future__ import annotations

import pytest

from db.sqlite import Database
from engine.game import GameEngine
from engine.market import MarketEngine


@pytest.mark.asyncio
async def test_game_lifecycle_reset_and_test_fixtures(tmp_path) -> None:
    db = Database(str(tmp_path / "life.db"))
    await db.init()
    game = GameEngine(db, initial_balance=1_000_000)

    s0 = await game.get_state()
    assert s0["is_active"] == 0

    await game.start_game()
    s1 = await game.get_state()
    assert s1["is_active"] == 1
    assert s1["stage"] == 0
    assert s1["phase"] == "LOBBY"

    await game.set_initial_balance(2_000_000)
    p = await game.add_test_player()
    assert p["wallet"] == 2_000_000
    ts = await game.add_test_syndicate()
    assert ts["is_test"] == 1

    # Remove test fixtures cleanly
    assert await game.remove_test_players() == 1
    assert await game.remove_test_syndicates() == 1

    # Full stop resets state back to OFFLINE and deletes everything
    await game.ensure_player(501, "Real User")
    await game.stop_game()
    s2 = await game.get_state()
    assert s2["is_active"] == 0
    assert s2["phase"] == "OFFLINE"
    assert s2["board_mode"] == "OFFLINE"
    assert await game.get_all_players() == []


@pytest.mark.asyncio
async def test_stage1_two_step_pitch_royalty_and_deposit_burn(tmp_path) -> None:
    db = Database(str(tmp_path / "s1.db"))
    await db.init()
    game = GameEngine(db, initial_balance=1_000_000)
    market = MarketEngine(db)

    await game.start_game()
    await game.ensure_player(1, "CEO_A", "ceo_a")
    await game.ensure_player(2, "Dip_A", "dip_a")
    await game.ensure_player(3, "CEO_B", "ceo_b")
    sa = await game.create_syndicate(1, "Alpha")
    await game.join_syndicate_by_code(2, sa["code_4"])
    await game.assign_role(1, 2, "DIPLOMAT")
    sb = await game.create_syndicate(3, "Beta")

    await game.set_stage(1)
    eligible = await game.get_eligible_speakers(1)
    # Alpha should propose Diplomat (2), Beta falls back to CEO (3)
    assert {e["tg_id"] for e in eligible} == {2, 3}

    # Prepare pitch -> deducts 500k deposit immediately, chart PAUSED at 1.000
    prep = await market.prepare_pitch(sa["id"], 2, stage=1, duration_sec=120)
    assert prep["status"] == "PAUSED"
    assert prep["current_price"] == pytest.approx(1.0)
    assert (await game.get_syndicate_details(sa["id"]))["total_capital"] == 1_500_000

    # Confirm -> RUNNING
    live = await market.confirm_pitch(prep["id"])
    assert live["status"] == "RUNNING"

    # Player 3 shorts 200k x5 -> speaker team gets 2% royalty (4,000 FD) immediately
    await market.open_position(3, "SHORT", 200_000, leverage=5)
    assert (await game.get_syndicate_details(sa["id"]))["total_capital"] == 1_504_000

    # Stop trading & burn deposit -> short trader gets the 500k deposit pool + 2% royalty remains with Alpha!
    stop_res = await market.stop_pitch_trading(prep["id"])
    assert stop_res["pitch"]["status"] == "AWAITING_DEPOSIT_DECISION"
    assert len(stop_res["player_summaries"]) == 3

    dep_res = await market.resolve_pitch_deposit(prep["id"], return_deposit=False)
    assert dep_res["winner_side"] == "SHORT"
    assert (await game.get_syndicate_details(sa["id"]))["total_capital"] == 1_504_000  # royalty stays!
    # Zero-sum: 1,000,000 - 4,000 (2% speaker royalty) + 500,000 (burned deposit) = 1,496,000 FD
    assert (await game.get_player(3))["wallet"] == 1_496_000

    # Diplomat 2 / Alpha should no longer appear in eligible speakers for Stage 1
    eligible_after = await game.get_eligible_speakers(1)
    assert [e["tg_id"] for e in eligible_after] == [3]


@pytest.mark.asyncio
async def test_stage2_synergy_mutual_ceo_confirm_and_stage3_penalties(tmp_path) -> None:
    db = Database(str(tmp_path / "s2.db"))
    await db.init()
    game = GameEngine(db, initial_balance=1_000_000)

    await game.start_game()
    for uid, name in ((1, "CEO_A"), (2, "Mem_A"), (3, "CEO_B"), (4, "CEO_C")):
        await game.ensure_player(uid, name)
    sa = await game.create_syndicate(1, "Alpha")
    await game.join_syndicate_by_code(2, sa["code_4"])
    await game.assign_role(1, 2, "DIPLOMAT")
    sb = await game.create_syndicate(3, "Beta")
    sc = await game.create_syndicate(4, "Gamma")

    await game.set_synergy_resources(["📦 Склад", "📣 Трафік", "💻 IT"])
    await game.set_crisis("Енергокриза!", confirmed=True)
    await game.set_stage(2)

    # Every team got 1 resource randomly
    assert (await game.get_syndicate_details(sa["id"]))["resource_name"] in ("📦 Склад", "📣 Трафік", "💻 IT")

    # Diplomat of Alpha scans Beta's QR -> neither CEO confirmed yet
    req = await game.request_synergy(2, sb["synergy_token"])
    assert req["completed"] is False

    # CEO A confirms -> still pending CEO B
    c1 = await game.confirm_synergy_by_ceo(1, req["req_id"])
    assert c1["completed"] is False

    # CEO B confirms -> COMPLETED! Both get +1,000,000 FD (Alpha has 2 players: 2M + 1M = 3M)
    c2 = await game.confirm_synergy_by_ceo(3, req["req_id"])
    assert c2["completed"] is True
    assert (await game.get_syndicate_details(sa["id"]))["total_capital"] == 3_000_000
    assert (await game.get_syndicate_details(sb["id"]))["total_capital"] == 2_000_000
    assert (await game.get_syndicate_synergy_partner(sa["id"]))["partner_name"] == "Beta"

    # Max 1 partner per team
    with pytest.raises(ValueError):
        await game.request_synergy(1, sc["synergy_token"])

    # Transition to Stage 3 penalizes Gamma -200,000 FD
    s3 = await game.set_stage(3)
    assert s3["penalized"] == ["Gamma"]
    assert (await game.get_player(4))["wallet"] == 800_000


@pytest.mark.asyncio
async def test_stage3_duel_live_chart_and_stage4_headhunt_30pct(tmp_path) -> None:
    db = Database(str(tmp_path / "s34.db"))
    await db.init(initial_balance=2_000_000)
    game = GameEngine(db, initial_balance=2_000_000)
    market = MarketEngine(db)

    await game.start_game()
    for uid in (1, 2, 3, 4, 5):
        await game.ensure_player(uid, f"P{uid}")
    sa = await game.create_syndicate(1, "Titans")
    await game.join_syndicate_by_code(2, sa["code_4"])
    sb = await game.create_syndicate(3, "Vipers")

    # Stage 3 Duel preparation deducts 1M deposit from each team & resets chart
    duel = await game.prepare_duel(sa["id"], sb["id"], market=market)
    assert (await game.get_syndicate_details(sa["id"]))["total_capital"] == 3_000_000  # 4M - 1M
    assert (await game.get_syndicate_details(sb["id"]))["total_capital"] == 1_000_000  # 2M - 1M

    await game.confirm_start_duel(duel["id"], market=market)
    # Spectator 4 bets LONG (thinks they will split), Spectator 5 bets SHORT (thinks steal)
    await market.open_position(4, "LONG", 500_000, leverage=5)
    await market.open_position(5, "SHORT", 500_000, leverage=5)

    # Both CEOs choose SPLIT -> resolve closes audience positions with UP spike (+35%), liquidating SHORT!
    await game.submit_duel_choice(1, "SPLIT", market=market)
    await game.submit_duel_choice(3, "SPLIT", market=market)
    res = await game.resolve_duel(market=market)
    assert res["outcome"] == "BOTH_SPLIT"
    assert res["pitch_summary"] is not None
    # Spectator 4 wins Spectator 5's margin from the zero-sum escrow pool!
    assert (await game.get_player(4))["wallet"] >= 2_450_000
    assert (await game.get_player(5))["wallet"] == 1_500_000

    # Stage 4: Headhunting -> Buyer pays 1,000,000, Donor gets 30% (300,000), 70% burns
    await game.set_stage(4)
    p3_before = (await game.get_syndicate_details(sb["id"]))["total_capital"]
    sa_before = (await game.get_syndicate_details(sa["id"]))["total_capital"]
    hh = await game.buy_player(sa["id"], 2, sb["id"], fee=1_000_000)
    assert hh["donor_payout"] == 300_000

    p2_moved = await game.get_player(2)
    assert p2_moved["syndicate_id"] == sb["id"]
    # Titans lost Player 2's wallet + gained 300k (30% compensation)
    sa_after = (await game.get_syndicate_details(sa["id"]))["total_capital"]
    assert sa_after == sa_before - int(p2_moved["wallet"]) + 300_000
    # Vipers spent 1,000,000 + gained Player 2's wallet
    sb_after = (await game.get_syndicate_details(sb["id"]))["total_capital"]
    assert sb_after == p3_before - 1_000_000 + int(p2_moved["wallet"])

    # Stage 4 Best Speech & Audience Choice Winner
    p_s4 = await market.start_pitch(sb["id"], 3, stage=4, duration_sec=60, require_deposit=False)
    await market.open_position(1, "LONG", 500_000, leverage=5)
    await market.close_pitch("LONG")
    rankings = await game.get_stage4_speech_rankings()
    assert len(rankings) == 1
    assert rankings[0]["syndicate_name"] == "Vipers"
    assert (await game.get_audience_choice_winner())["syndicate_id"] == sb["id"]


@pytest.mark.asyncio
async def test_grill_me_refinements(tmp_path) -> None:
    from bot.sync import build_trade_keyboard

    db = Database(str(tmp_path / "grill.db"))
    await db.init()
    game = GameEngine(db, initial_balance=1_000_000)

    # 1. Board theme defaults to DARK and toggles cleanly
    assert (await game.get_state())["board_theme"] == "DARK"
    assert await game.toggle_board_theme() == "LIGHT"
    assert await game.toggle_board_theme() == "DARK"

    # 2. Stake selector keyboard renders checkmark and LONG/SHORT
    kb = build_trade_keyboard({"status": "RUNNING"}, None, False, selected_stake="500000")
    assert kb is not None
    texts = [btn.text for row in kb.inline_keyboard for btn in row]
    assert "✅ 500k" in texts
    assert "🟢 LONG" in texts and "🔴 SHORT" in texts

    # 3. Synergy scan forbidden for MEMBER, allowed for DIPLOMAT/CEO
    await game.start_game()
    for i in range(1, 7):
        await game.ensure_player(i, f"U{i}")
    s1 = await game.create_syndicate(1, "T1")
    await game.join_syndicate_by_code(2, s1["code_4"])
    s2 = await game.create_syndicate(3, "T2")
    s3 = await game.create_syndicate(4, "T3")
    s4 = await game.create_syndicate(5, "T4")
    await game.join_syndicate_by_code(6, s4["code_4"])
    await game.set_stage(2)

    with pytest.raises(ValueError, match="СЕО, Дипломат або Помічник дипломата"):
        await game.request_synergy(2, s2["synergy_token"])

    # Assign DIPLOMAT to user 2 -> now works
    await game.assign_role(1, 2, "DIPLOMAT")
    req = await game.request_synergy(2, s2["synergy_token"])
    assert req["req_id"] >= 1

    # 4. Stage 3 sequential duels -> resolved teams disappear from eligible list
    duel = await game.start_duel(s1["id"], s2["id"])
    await game.resolve_duel()
    eligible_duelists = await game.get_eligible_duel_syndicates()
    eligible_ids = {s["id"] for s in eligible_duelists}
    assert s1["id"] not in eligible_ids and s2["id"] not in eligible_ids
    assert s3["id"] in eligible_ids and s4["id"] in eligible_ids

    # 5. Stage 4 Headhunt -> Top-3 cannot request, non-Top-3 can, CEO cannot be bought
    # Give T4 extra funds? Right now T1 has 2 members (2M), T4 has 2 members (2M), T2 has 1M, T3 has 1M
    await game.set_stage(4)
    syns_ranked = await game.list_syndicates_with_totals()
    last_syn = syns_ranked[-1]
    assert await game.is_syndicate_eligible_for_headhunt(syns_ranked[0]["id"]) is False
    assert await game.is_syndicate_eligible_for_headhunt(last_syn["id"]) is True

    with pytest.raises(ValueError, match="СЕО"):
        await game.buy_player(s4["id"], 5, s3["id"], fee=100_000)


@pytest.mark.asyncio
async def test_syndicate_balance_deduct_add_and_equalize_unequal_teams(tmp_path) -> None:
    db = Database(str(tmp_path / "bal.db"))
    await db.init(initial_balance=1_000_000)
    game = GameEngine(db, initial_balance=1_000_000)
    await game.start_game()

    # Create 3 teams with unequal member counts:
    # Team A: 6 players -> 6,000,000 FD
    # Team B: 5 players -> 5,000,000 FD
    # Team C: 4 players -> 4,000,000 FD
    for uid in range(1, 16):
        await game.ensure_player(uid, f"Player_{uid}", f"p{uid}")

    sa = await game.create_syndicate(1, "Alpha_6")
    for uid in range(2, 7):
        await game.join_syndicate_by_code(uid, sa["code_4"])

    sb = await game.create_syndicate(7, "Beta_5")
    for uid in range(8, 12):
        await game.join_syndicate_by_code(uid, sb["code_4"])

    sc = await game.create_syndicate(12, "Gamma_4")
    for uid in range(13, 16):
        await game.join_syndicate_by_code(uid, sc["code_4"])

    assert (await game.get_syndicate_details(sa["id"]))["total_capital"] == 6_000_000
    assert (await game.get_syndicate_details(sb["id"]))["total_capital"] == 5_000_000
    assert (await game.get_syndicate_details(sc["id"]))["total_capital"] == 4_000_000

    # 1. Manual deduction: deduct 1,000,000 FD from Alpha_6 -> drops from 6M to 5M proportionally across all 6 members
    res_sub = await game.adjust_syndicate_balance(sa["id"], -1_000_000)
    assert res_sub["old_capital"] == 6_000_000
    assert res_sub["new_capital"] == 5_000_000
    assert res_sub["applied_delta"] == -1_000_000
    alpha_members = (await game.get_syndicate_details(sa["id"]))["members"]
    assert all(m["wallet"] > 800_000 for m in alpha_members)  # nobody zeroed out!

    # 2. Manual credit: add 1,000,000 FD to Gamma_4 -> rises from 4M to 5M (250k per member)
    res_add = await game.adjust_syndicate_balance(sc["id"], 1_000_000)
    assert res_add["old_capital"] == 4_000_000
    assert res_add["new_capital"] == 5_000_000
    gamma_members = (await game.get_syndicate_details(sc["id"]))["members"]
    assert all(m["wallet"] == 1_250_000 for m in gamma_members)

    # 3. Equalize all teams to a custom target (e.g. 6,000,000 FD) and then to MIN
    await game.adjust_syndicate_balance(sa["id"], 1_000_000)  # Alpha back to 6M
    eq_min = await game.equalize_all_syndicates(mode="MIN")
    assert eq_min["target_capital"] == 5_000_000
    for sid in (sa["id"], sb["id"], sc["id"]):
        assert (await game.get_syndicate_details(sid))["total_capital"] == 5_000_000

    eq_custom = await game.equalize_all_syndicates(mode="CUSTOM", target_capital=4_500_000)
    assert eq_custom["target_capital"] == 4_500_000
    for sid in (sa["id"], sb["id"], sc["id"]):
        assert (await game.get_syndicate_details(sid))["total_capital"] == 4_500_000

