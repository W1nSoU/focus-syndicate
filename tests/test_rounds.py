from __future__ import annotations

import pytest

from db.sqlite import Database
from engine.game import GameEngine


@pytest.mark.asyncio
async def test_syndicate_roles_and_headhunting(tmp_path) -> None:
    db = Database(str(tmp_path / "r1.db"))
    await db.init()
    game = GameEngine(db, initial_balance=1_000_000)

    for i in range(1, 5):
        await game.ensure_player(i, f"User {i}")

    syn_a = await game.create_syndicate(1, "Alpha")
    await game.join_syndicate_by_code(2, syn_a["code_4"])
    syn_b = await game.create_syndicate(3, "Beta")
    await game.join_syndicate_by_code(4, syn_b["code_4"])

    # Only CEO can assign roles unless admin_override=True
    with pytest.raises(ValueError):
        await game.assign_role(2, 2, "DIPLOMAT")
    await game.assign_role(1, 2, "DIPLOMAT")
    p2 = await game.get_player(2)
    assert p2["role"] == "DIPLOMAT"

    # Buy User 2 from Alpha into Beta for 1,500,000 FD
    res = await game.buy_player(syn_a["id"], 2, syn_b["id"], fee=1_500_000)
    assert res["player_name"] == "User 2"
    p2_moved = await game.get_player(2)
    assert p2_moved["syndicate_id"] == syn_b["id"]
    assert p2_moved["wallet"] == 1_000_000  # moved player brings own wallet

    # Buyer team (Users 3 & 4) paid 1.5M proportionally -> total 2M - 1.5M + 1M (new member) = 1.5M
    beta = await game.get_syndicate_details(syn_b["id"])
    assert beta["total_capital"] == 1_500_000


@pytest.mark.asyncio
async def test_synergy_round_alliances_and_penalties(tmp_path) -> None:
    db = Database(str(tmp_path / "r2.db"))
    await db.init()
    game = GameEngine(db, initial_balance=1_000_000)

    await game.ensure_player(1, "A")
    await game.ensure_player(2, "B")
    await game.ensure_player(3, "C")
    sa = await game.create_syndicate(1, "A-Team")
    sb = await game.create_syndicate(2, "B-Team")
    sc = await game.create_syndicate(3, "C-Team")

    await game.start_synergy_round("Криза постачання!")
    res = await game.connect_synergy(1, sb["synergy_token"])
    assert res["bonus"] == 1_000_000

    # Double farming same pair is rejected
    with pytest.raises(ValueError):
        await game.connect_synergy(2, sa["synergy_token"])

    # Close synergy applies -200k penalty only to inactive C-Team
    penalties = await game.close_synergy_round()
    assert penalties == ["C-Team"]

    pa = await game.get_player(1)
    pc = await game.get_player(3)
    assert pa["wallet"] == 2_000_000
    assert pc["wallet"] == 800_000


@pytest.mark.asyncio
async def test_duel_split_or_steal_and_polymarket(tmp_path) -> None:
    db = Database(str(tmp_path / "r3.db"))
    await db.init()
    game = GameEngine(db, initial_balance=1_000_000)

    for i in range(1, 5):
        await game.ensure_player(i, f"P{i}")
    sa = await game.create_syndicate(1, "Titans")
    sb = await game.create_syndicate(2, "Vipers")

    await game.start_duel(sa["id"], sb["id"])
    await game.submit_duel_choice(1, "SPLIT")
    await game.submit_duel_choice(2, "STEAL")

    # Audience members 3 and 4 place Polymarket bets
    await game.place_duel_bet(3, "B_STEALS", 200_000)
    await game.place_duel_bet(4, "BOTH_SPLIT", 200_000)

    outcome = await game.resolve_duel()
    assert outcome["outcome"] == "B_STEALS"

    p1 = await game.get_player(1)
    p2 = await game.get_player(2)
    p3 = await game.get_player(3)
    p4 = await game.get_player(4)
    # P1 put 1M deposit and got stolen from -> 0; P2 stole 3M pot -> 3M
    assert p1["wallet"] == 0
    assert p2["wallet"] == 3_000_000
    # P3 won whole 400k parimutuel pool
    assert p3["wallet"] == 1_200_000
    assert p4["wallet"] == 800_000


@pytest.mark.asyncio
async def test_ensure_test_syndicate_and_speaker(tmp_path) -> None:
    db = Database(str(tmp_path / "seed.db"))
    await db.init()
    game = GameEngine(db, initial_balance=1_000_000)

    syn1 = await game.ensure_test_syndicate()
    syn2 = await game.ensure_test_syndicate()
    assert syn1["id"] == syn2["id"]
    assert syn1["name"] == "Тест"
    assert syn1["code_4"] == "0000"

    details = await game.get_syndicate_details(syn1["id"])
    assert details is not None
    assert len(details["members"]) == 1
    assert details["members"][0]["full_name"] == "Тест"
    assert details["members"][0]["tg_id"] == -1

    # Real player can join by 4-digit code '0000'
    await game.ensure_player(501, "Гість")
    joined = await game.join_syndicate_by_code(501, "0000")
    assert joined["id"] == syn1["id"]
