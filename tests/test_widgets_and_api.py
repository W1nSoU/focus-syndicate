from __future__ import annotations

import gzip
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from aiogram.types import Update

from bot.admin_handlers import create_admin_router
from bot.handlers import create_player_router, create_widget_query_handler
from bot.sync import GameSyncHub
from bot.templates import PLAYER_WIDGET_HTML, build_player_chat_data, get_widget_zlib_size
from config import Settings
from db.sqlite import Database
from engine.game import GameEngine
from engine.market import MarketEngine
from web.app import WebSocketManager, create_web_app


def test_widget_html_and_chat_data_limits() -> None:
    raw = PLAYER_WIDGET_HTML.encode("utf-8")
    gz = gzip.compress(raw)
    assert len(raw) <= 32 * 1024
    assert len(gz) <= 4 * 1024
    assert get_widget_zlib_size() <= 4 * 1024

    lower = PLAYER_WIDGET_HTML.lower()
    for forbidden in ("<input", "<textarea", "<select", "fetch(", "xmlhttprequest", "localstorage"):
        assert forbidden not in lower

    for phase in ("LOBBY", "PRE_MARKET_LOCK", "TRADING", "SYNERGY", "DUEL", "FINALE"):
        payload = build_player_chat_data(
            phase=phase,
            player={"tg_id": 1, "wallet": 1_000_000, "role": "CEO"},
            syndicate={
                "name": "Синдикат Назва Дуже Довга Для Тесту",
                "code_4": "4821",
                "leader_tg_id": 1,
                "total_capital": 5_000_000,
                "resource_name": "Виробництво",
                "members": [
                    {"tg_id": 1, "full_name": "Гравець Один Довге Ім'я", "role": "CEO", "wallet": 1_000_000},
                    {"tg_id": 2, "full_name": "Гравець Два", "role": "DIPLOMAT", "wallet": 1_000_000},
                ],
            },
            pitch={"status": "RUNNING", "current_price": 1.234, "syndicate_id": 2, "syndicate_name": "Test Team", "speaker_name": "Олег"},
            open_pos={"side": "LONG", "margin": 250_000, "leverage": 5, "entry_price": 1.0, "liq_price": 0.8},
            live_pnl=125_000,
            duel={"syndicate_a": 1, "syndicate_b": 2, "name_a": "Alpha", "name_b": "Beta", "choice_a": None, "choice_b": None, "status": "OPEN", "pot": 3_000_000},
        )
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        assert len(encoded) <= 1024


@pytest.mark.asyncio
async def test_web_pages_and_admin_endpoints(tmp_path) -> None:
    db = Database(str(tmp_path / "web.db"))
    await db.init()
    game = GameEngine(db, initial_balance=1_000_000)
    market = MarketEngine(db)
    settings = Settings(
        bot_token="",
        bot_username="focus_test_bot",
        admin_tg_ids={999},
        host="127.0.0.1",
        port=8000,
        db_path=str(tmp_path / "web.db"),
        initial_balance=1_000_000,
    )

    await game.ensure_player(101, "Максим")
    await game.ensure_player(102, "Ірина")
    sa = await game.create_syndicate(101, "BullTeam")
    sb = await game.create_syndicate(102, "BearTeam")

    app = create_web_app(settings, game, market, sync=None, ws_manager=WebSocketManager())

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for route in ("/screen", "/admin", "/board"):
            resp = await client.get(route)
            assert resp.status_code == 200
            assert "FOCUS SYNDICATE" in resp.text

        # Ensure /screen strictly renders only the chart without trading buttons
        screen_html = (await client.get("/screen")).text
        assert "lightweight-charts.js" in screen_html
        assert "/api/admin" not in screen_html

        qr = await client.get("/api/qr/join.png")
        assert qr.status_code == 200
        assert qr.headers["content-type"] == "image/png"

        # Phase -> Lock -> Pitch Start -> Pause -> Margin Call -> Close
        r = await client.post("/api/admin/phase", json={"phase": "PRE_MARKET_LOCK", "board_mode": "LOCK"})
        assert r.status_code == 200
        assert r.json()["state"]["phase"] == "PRE_MARKET_LOCK"

        r = await client.post(
            "/api/admin/pitch/start",
            json={"syndicate_id": sa["id"], "speaker_tg_id": 101, "case_title": "Булка", "require_deposit": True},
        )
        assert r.status_code == 200
        assert r.json()["pitch"]["start_price"] == pytest.approx(1.0)

        assert (await client.post("/api/admin/pitch/pause", json={"paused": True})).json()["pitch"]["status"] == "PAUSED"
        assert (await client.post("/api/admin/pitch/pause", json={"paused": False})).json()["pitch"]["status"] == "RUNNING"

        r = await client.post("/api/admin/pitch/margin-call", json={"direction": "UP"})
        assert r.status_code == 200

        r = await client.post("/api/admin/pitch/close", json={"winner_side": "LONG"})
        assert r.status_code == 200

        # Headhunting: buy Максим (101) from BullTeam into BearTeam? Make sure player exists in target flow
        await game.ensure_player(103, "Новачок")
        await game.join_syndicate_by_code(103, sa["code_4"], enforce_lobby=False)
        r = await client.post(
            "/api/admin/headhunt",
            json={"from_syndicate_id": sa["id"], "target_tg_id": 103, "to_syndicate_id": sb["id"], "fee": 500_000},
        )
        assert r.status_code == 200
        assert (await game.get_player(103))["syndicate_id"] == sb["id"]

        # Test balance adjustment and equalize endpoints
        r_bal = await client.post(
            "/api/admin/syndicate/balance",
            json={"syndicate_id": sb["id"], "delta": -500_000},
        )
        assert r_bal.status_code == 200
        assert r_bal.json()["applied_delta"] == -500_000

        r_eq = await client.post(
            "/api/admin/syndicates/equalize",
            json={"mode": "CUSTOM", "target_capital": 2_000_000},
        )
        assert r_eq.status_code == 200
        assert r_eq.json()["target_capital"] == 2_000_000

        # Test "Завершити гру" (/api/admin/reset) -> clears players/teams and starts a fresh new game (LOBBY + QR)
        r_rst = await client.post("/api/admin/reset", json={"start_new": True})
        assert r_rst.status_code == 200
        rst_data = r_rst.json()
        assert rst_data["started_new"] is True
        assert rst_data["state"]["is_active"] == 1
        assert rst_data["state"]["phase"] == "LOBBY"
        assert rst_data["state"]["board_mode"] == "QR"
        assert await game.get_all_players() == []
        assert await game.list_syndicates_with_totals() == []


@pytest.mark.asyncio
async def test_admin_start_routing_and_widget_query_lock_guard(tmp_path) -> None:
    db = Database(str(tmp_path / "bot.db"))
    await db.init()
    game = GameEngine(db, initial_balance=1_000_000)
    market = MarketEngine(db)
    settings = Settings(
        bot_token="",
        bot_username="focus_test_bot",
        admin_tg_ids={777},
        host="127.0.0.1",
        port=8000,
        db_path=str(tmp_path / "bot.db"),
        initial_balance=1_000_000,
    )

    mock_bot = AsyncMock()
    mock_bot.send_message = AsyncMock()
    mock_bot.send_photo = AsyncMock()

    mock_widgets = MagicMock()
    mock_widgets.send_widget = AsyncMock(return_value={"message_id": 55, "chat": {"id": 888}})
    mock_widgets.edit_message_widget_data = AsyncMock(return_value=True)
    mock_widgets.answer_widget_query = AsyncMock(return_value=True)

    ws_broadcast = AsyncMock()
    sync = GameSyncHub(mock_bot, mock_widgets, game, market, ws_broadcast)
    pending_input: dict[int, str] = {}

    from aiogram import Dispatcher
    dp = Dispatcher()
    dp.include_router(create_admin_router(settings, game, market, sync))
    dp.include_router(create_player_router(settings, game, market, sync, pending_input))
    wq_handler = create_widget_query_handler(settings, mock_bot, game, market, sync, pending_input)

    # Admin sends /start -> opens Admin Panel with "Гра" and "Налаштування" inline buttons
    admin_upd = Update.model_validate({
        "update_id": 1,
        "message": {
            "message_id": 10,
            "date": 1700000000,
            "chat": {"id": 777, "type": "private"},
            "from": {"id": 777, "is_bot": False, "first_name": "Admin"},
            "text": "/start",
        },
    })
    await dp.feed_update(mock_bot, admin_upd)
    mock_bot.assert_called()
    # Admin must NOT be registered as a trading player on /start
    assert await game.get_player(777) is None

    # Regular player sends /start -> receives Inline Menu & registers
    await game.start_game()
    player_upd = Update.model_validate({
        "update_id": 2,
        "message": {
            "message_id": 11,
            "date": 1700000001,
            "chat": {"id": 888, "type": "private"},
            "from": {"id": 888, "is_bot": False, "first_name": "Player"},
            "text": "/start",
        },
    })
    await dp.feed_update(mock_bot, player_upd)
    assert await game.get_player(888) is not None

    # Create syndicate, start pitch, open & close trade via inline callbacks
    syn = await game.create_syndicate(888, "Rocket")
    await game.ensure_player(889, "Trader2")
    await market.start_pitch(syn["id"], 888, require_deposit=False)

    open_cb = Update.model_validate({
        "update_id": 3,
        "callback_query": {
            "id": "cb1",
            "from": {"id": 889, "is_bot": False, "first_name": "Trader2"},
            "chat_instance": "1",
            "message": {"message_id": 20, "date": 1700000002, "chat": {"id": 889, "type": "private"}, "text": "Trade"},
            "data": "pl:open:L:250000:5",
        },
    })
    await dp.feed_update(mock_bot, open_cb)
    p2 = await game.get_player(889)
    assert p2["wallet"] == 1_000_000 - 250_000

    # Immediate close < 3s is blocked by anti-spam hold cooldown -> position stays OPEN
    close_cb = Update.model_validate({
        "update_id": 4,
        "callback_query": {
            "id": "cb2",
            "from": {"id": 889, "is_bot": False, "first_name": "Trader2"},
            "chat_instance": "1",
            "message": {"message_id": 20, "date": 1700000003, "chat": {"id": 889, "type": "private"}, "text": "Trade"},
            "data": "pl:close",
        },
    })
    await dp.feed_update(mock_bot, close_cb)
    assert (await game.get_player(889))["wallet"] == 750_000

    # Once hold cooldown elapses, closing solo across MM spread closes cleanly with negative PnL (no self-pump!)
    market.min_hold_seconds = 0.0
    close_cb_ok = Update.model_validate({
        "update_id": 5,
        "callback_query": {
            "id": "cb3",
            "from": {"id": 889, "is_bot": False, "first_name": "Trader2"},
            "chat_instance": "1",
            "message": {"message_id": 20, "date": 1700000007, "chat": {"id": 889, "type": "private"}, "text": "Trade"},
            "data": "pl:close",
        },
    })
    await dp.feed_update(mock_bot, close_cb_ok)
    w_after = (await game.get_player(889))["wallet"]
    assert 750_000 < w_after < 1_000_000

    # Idempotent test fixture creation
    test_syn1 = await game.ensure_test_fixture()
    test_syn2 = await game.ensure_test_fixture()
    assert test_syn1["id"] == test_syn2["id"]
    assert test_syn1["name"] == "Тест"
    assert test_syn1["code_4"] == "0000"
    details = await game.get_syndicate_details(test_syn1["id"])
    assert any(m["full_name"] == "Спікер Тест" for m in details["members"])
