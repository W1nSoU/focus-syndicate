from __future__ import annotations

import random
import pytest

from bot.templates import get_widget_zlib_size
from db.sqlite import Database
from engine.game import GameEngine
from engine.market import MAX_ORDER_MARGIN, MAX_WALLET_CAP, MarketEngine
from web.app import build_full_snapshot


@pytest.mark.asyncio
async def test_self_pump_always_negative_pnl(tmp_path) -> None:
    """Opening and immediately closing alone (LONG or SHORT, any stake/leverage) MUST lose money to spread/slippage."""
    for side in ("LONG", "SHORT"):
        for stake in (100_000, 500_000, "ALL_IN"):
            for lev in (1, 3, 5):
                db = Database(str(tmp_path / f"sp_{side}_{stake}_{lev}.db"))
                await db.init(initial_balance=1_000_000)
                game = GameEngine(db, initial_balance=1_000_000)
                market = MarketEngine(db, min_hold_seconds=0.0)

                await game.ensure_player(1, "Speaker")
                await game.ensure_player(2, "Exploiter")
                syn = await game.create_syndicate(1, "StageTeam")
                await market.start_pitch(syn["id"], 1, require_deposit=False)

                before = (await game.get_player(2))["wallet"]
                for _ in range(5):
                    cur_w = (await game.get_player(2))["wallet"]
                    if stake != "ALL_IN" and cur_w < int(stake):
                        break
                    await market.open_position(2, side, stake, lev)
                    res = await market.close_position(2)
                    assert res["pnl"] < 0, f"Self-pump yielded non-negative PnL on {side} {stake} x{lev}: {res}"

                after = (await game.get_player(2))["wallet"]
                assert after < before


@pytest.mark.asyncio
async def test_hold_cooldown_enforced(tmp_path) -> None:
    db = Database(str(tmp_path / "hold.db"))
    await db.init(initial_balance=1_000_000)
    game = GameEngine(db, initial_balance=1_000_000)
    market = MarketEngine(db, min_hold_seconds=3.0)

    await game.ensure_player(1, "Speaker")
    await game.ensure_player(2, "FastClicker")
    syn = await game.create_syndicate(1, "Alpha")
    await market.start_pitch(syn["id"], 1, require_deposit=False)

    await market.open_position(2, "LONG", 250_000, 3)
    with pytest.raises(ValueError, match="Утримуйте позицію"):
        await market.close_position(2, enforce_hold=True)


@pytest.mark.asyncio
async def test_strict_zero_sum_conservation_across_chaotic_pitch(tmp_path) -> None:
    """Across 30 chaotic traders (opens, closes, liquidations, final gong), zero new money is minted by trading."""
    rng = random.Random(42)
    db = Database(str(tmp_path / "zerosum.db"))
    await db.init(initial_balance=1_000_000)
    game = GameEngine(db, initial_balance=1_000_000)
    market = MarketEngine(db, min_hold_seconds=0.0)

    await game.ensure_player(100, "Speaker")
    syn = await game.create_syndicate(100, "HostTeam")

    trader_ids = list(range(1, 31))
    for tid in trader_ids:
        await game.ensure_player(tid, f"Trader_{tid}")

    all_ids = [100] + trader_ids
    total_before = sum([(await game.get_player(uid))["wallet"] for uid in all_ids])
    assert total_before == 31 * 1_000_000

    # Start pitch without founder bonus/deposit so we isolate pure market conservation
    pitch = await market.start_pitch(syn["id"], 100, require_deposit=False)

    for step in range(85):
        tid = rng.choice(trader_ids)
        side = rng.choice(["LONG", "SHORT"])
        lev = rng.choice([1, 3, 5])
        stake = rng.choice([100_000, 250_000, 500_000, "ALL_IN"])
        try:
            await market.open_position(tid, side, stake, lev)
        except ValueError:
            # Already has an open position -> close it
            try:
                await market.close_position(tid)
            except ValueError:
                pass

    await market.stop_pitch_trading(pitch["id"])

    total_after = sum([(await game.get_player(uid))["wallet"] for uid in all_ids])
    # Total money in the universe (traders + speaker royalty) can NEVER exceed initial supply!
    assert total_after <= total_before
    # And any unallocated dust (if all open positions got wiped with 0 winners) is non-negative
    assert (total_before - total_after) >= 0


@pytest.mark.asyncio
async def test_one_sided_crowd_exit_liquidity(tmp_path) -> None:
    """If 15 players all pile into LONG with zero shorts and hold until gong:
    - Early buyers profit
    - Late buyers at the top lose (Exit Liquidity)
    - Total money across all participants + speaker royalty equals initial capital to the exact FD!
    """
    db = Database(str(tmp_path / "crowd.db"))
    await db.init(initial_balance=1_000_000)
    game = GameEngine(db, initial_balance=1_000_000)
    market = MarketEngine(db, min_hold_seconds=0.0)

    await game.ensure_player(99, "Speaker")
    syn = await game.create_syndicate(99, "Pitchers")

    traders = list(range(1, 16))
    for tid in traders:
        await game.ensure_player(tid, f"Bull_{tid}")

    total_before = sum([(await game.get_player(uid))["wallet"] for uid in ([99] + traders)])
    pitch = await market.start_pitch(syn["id"], 99, require_deposit=False)

    for tid in traders:
        await market.open_position(tid, "LONG", 500_000, leverage=3)

    await market.stop_pitch_trading(pitch["id"])

    first_bull = await game.get_player(1)
    last_bull = await game.get_player(15)
    assert first_bull["wallet"] > 1_000_000, "First buyer at bottom must profit from crowd"
    assert last_bull["wallet"] < 1_000_000, "Last buyer at top must serve as exit liquidity"

    total_after = sum([(await game.get_player(uid))["wallet"] for uid in ([99] + traders)])
    assert total_after == total_before


@pytest.mark.asyncio
async def test_liquidation_zones_and_snapshot_and_caps(tmp_path) -> None:
    db = Database(str(tmp_path / "liq_caps.db"))
    await db.init(initial_balance=20_000_000)
    game = GameEngine(db, initial_balance=20_000_000)
    market = MarketEngine(db, min_hold_seconds=0.0)

    await game.ensure_player(1, "Speaker")
    await game.ensure_player(2, "WhaleShort")
    await game.ensure_player(3, "WhaleLong")
    syn = await game.create_syndicate(1, "TeamA")
    await market.start_pitch(syn["id"], 1, require_deposit=False)

    # ALL_IN from 20M wallet must be capped at MAX_ORDER_MARGIN (5,000,000)
    res_s = await market.open_position(2, "SHORT", "ALL_IN", leverage=5)
    assert int(res_s["position"]["margin"]) == MAX_ORDER_MARGIN

    snap = await build_full_snapshot(game, market)
    ob = snap["orderbook"]
    assert ob is not None
    assert len(ob["asks"]) == 8 and len(ob["bids"]) == 8
    # Short x5 liquidation must appear on the Ask side of the order book
    total_ask_liq = sum(int(r["liq_volume"]) for r in ob["asks"])
    assert total_ask_liq > 0

    # Tick second never moves true book mid_price or triggers random liquidations
    mid_before = ob["mid_price"]
    tick = await market.tick_second()
    assert tick is not None
    assert tick["price"] == pytest.approx(mid_before)
    assert tick["liquidated"] == []

    # Widget HTML stays well under 4KB Bot API 10.4 zlib limit
    assert get_widget_zlib_size() < 4096
    assert MAX_WALLET_CAP == 10_000_000_000
