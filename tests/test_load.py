from __future__ import annotations

import asyncio
import pytest

from db.sqlite import Database
from engine.game import GameEngine
from engine.market import MarketEngine


@pytest.mark.asyncio
async def test_40_concurrent_players_trading_wal_integrity(tmp_path) -> None:
    db = Database(str(tmp_path / "load40.db"))
    await db.init()
    game = GameEngine(db, initial_balance=1_000_000)
    market = MarketEngine(db)

    for i in range(1, 41):
        await game.ensure_player(1000 + i, f"Guest_{i}")

    syn = await game.create_syndicate(1001, "MainTable")
    await asyncio.gather(
        *(game.join_syndicate_by_code(1000 + i, syn["code_4"]) for i in range(2, 9))
    )

    await market.start_pitch(syn["id"], 1001, require_deposit=True)

    # 32 concurrent traders (outside MainTable) open positions simultaneously via asyncio.gather
    async def open_one(idx: int) -> dict:
        side = "LONG" if idx % 2 == 0 else "SHORT"
        return await market.open_position(1000 + idx, side, 200_000, leverage=5)

    results = await asyncio.gather(*(open_one(i) for i in range(9, 41)))
    assert len(results) == 32

    # Run several 1-second ticks + Margin Call UP
    for _ in range(5):
        await market.tick_second()

    mc = await market.trigger_margin_call("UP")
    assert mc["price"] > 0

    summary = await market.close_pitch("LONG")
    assert summary["winner_side"] == "LONG"

    # Verify zero negative wallets across all 40 players
    all_players = await game.get_all_players()
    assert len(all_players) == 40
    assert all(int(p["wallet"]) >= 0 for p in all_players)
