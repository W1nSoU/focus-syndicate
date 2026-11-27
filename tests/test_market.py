from __future__ import annotations

import pytest

from db.sqlite import Database
from engine.game import GameEngine
from engine.market import MarketEngine, compute_pnl


@pytest.mark.asyncio
async def test_pitch_starts_at_one_and_resets_for_next_team(tmp_path) -> None:
    db = Database(str(tmp_path / "m1.db"))
    await db.init()
    game = GameEngine(db, initial_balance=1_000_000)
    market = MarketEngine(db)

    await game.ensure_player(1, "Alice")
    await game.ensure_player(2, "Bob")
    await game.ensure_player(3, "Charlie")
    syn1 = await game.create_syndicate(1, "Alpha")
    await game.join_syndicate_by_code(2, syn1["code_4"])
    syn2 = await game.create_syndicate(3, "Beta")

    p1 = await market.start_pitch(syn1["id"], 1, case_title="Case 1", require_deposit=True)
    assert p1["start_price"] == pytest.approx(1.0)
    assert p1["current_price"] == pytest.approx(1.0)

    # Deposit of 500k should reduce combined wallet from 2,000,000 to 1,500,000
    d1 = await game.get_syndicate_details(syn1["id"])
    assert d1["total_capital"] == 1_500_000

    # Simulate price movement and close
    await market.open_position(3, "LONG", 200_000, leverage=5)
    await market.close_pitch("LONG")

    # Next team pitch MUST start cleanly at 1.000
    p2 = await market.start_pitch(syn2["id"], 3, case_title="Case 2", require_deposit=False)
    assert p2["start_price"] == pytest.approx(1.0)
    assert p2["current_price"] == pytest.approx(1.0)
    candles2 = await market.get_pitch_candles(p2["id"])
    assert len(candles2) >= 1
    assert candles2[0]["open"] == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_isolated_margin_pnl_pause_and_liquidation(tmp_path) -> None:
    db = Database(str(tmp_path / "m2.db"))
    await db.init()
    game = GameEngine(db, initial_balance=1_000_000)
    market = MarketEngine(db)

    await game.ensure_player(10, "Speaker")
    await game.ensure_player(11, "Trader")
    await game.ensure_player(12, "Follower")
    syn = await game.create_syndicate(10, "Gamma")
    await market.start_pitch(syn["id"], 10, require_deposit=False)

    # Pause blocks tick_second and open_position
    await market.set_pitch_paused(True)
    assert await market.tick_second() is None
    with pytest.raises(ValueError):
        await market.open_position(11, "LONG", 200_000, leverage=5)

    await market.set_pitch_paused(False)
    tick = await market.tick_second()
    assert tick is not None and tick["pitch_id"] >= 1

    # x10 is rejected; allowed leverages are x1, x3, x5
    with pytest.raises(ValueError):
        await market.open_position(11, "LONG", 200_000, leverage=10)

    # Open position with 200,000 margin and x5 leverage (2% royalty deducted from margin to speaker)
    res = await market.open_position(11, "LONG", 200_000, leverage=5)
    p_after_open = await game.get_player(11)
    assert p_after_open["wallet"] == 1_000_000 - 200_000

    # Check isolated margin math: at 25% drop with x5, pnl <= -margin
    entry = float(res["position"]["entry_price"])
    assert compute_pnl("LONG", 200_000, 5, entry, entry * 0.75) <= -200_000

    # Follower enters LONG after Trader -> pushes book up so Trader can close in profit from Follower's liquidity
    await market.open_position(12, "LONG", 500_000, leverage=5)
    await market.close_position(11, enforce_hold=False)
    p_after_close = await game.get_player(11)
    assert p_after_close["wallet"] > 1_000_000


@pytest.mark.asyncio
async def test_margin_call_spike_liquidates_opposite_and_long_win_bonus(tmp_path) -> None:
    db = Database(str(tmp_path / "m3.db"))
    await db.init()
    game = GameEngine(db, initial_balance=1_000_000)
    market = MarketEngine(db)

    await game.ensure_player(20, "FounderA")
    await game.ensure_player(21, "FounderB")
    await game.ensure_player(22, "ShortGuy")
    await game.ensure_player(23, "LongGuy")
    syn = await game.create_syndicate(20, "Omega")
    await game.join_syndicate_by_code(21, syn["code_4"])
    await market.start_pitch(syn["id"], 20, require_deposit=False)

    await market.open_position(22, "SHORT", 100_000, leverage=5)
    # 1 click of +7% moves organically without instant liquidation; 3 clicks (~22.5%) liquidate x5 SHORT (liq at +20%)
    mc1 = await market.trigger_margin_call("UP")
    assert mc1["direction"] == "UP"
    assert mc1["liquidated_count"] == 0
    await market.trigger_margin_call("UP")
    mc3 = await market.trigger_margin_call("UP")
    assert mc3["liquidated_count"] >= 1

    await market.open_position(23, "LONG", 100_000, leverage=5)
    summary = await market.close_pitch("LONG")
    assert summary["winner_side"] == "LONG"

    # Two founders get +500k each from 1M founder bonus + 2% royalty from each trade
    f_a = await game.get_player(20)
    f_b = await game.get_player(21)
    assert f_a["wallet"] >= 1_500_000
    assert f_b["wallet"] >= 1_500_000
    assert f_a["wallet"] + f_b["wallet"] == 3_004_000
