from __future__ import annotations

import argparse
import asyncio
from dataclasses import replace
import logging
import os
from typing import Optional

import uvicorn
from aiogram import Bot, Dispatcher
from aiogram.types import Update

from bot.admin_handlers import create_admin_router
from bot.handlers import (
    create_player_router,
    create_widget_query_handler,
    notify_liquidations,
)
from bot.sync import GameSyncHub
from bot.widgets_api import BotWidgetsClient
from config import Settings, load_settings
from db.sqlite import Database
from engine.game import GameEngine
from engine.market import MarketEngine
from web.app import WebSocketManager, create_web_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("focus.main")


async def market_tick_loop(
    market: MarketEngine,
    ws_manager: WebSocketManager,
    bot: Optional[Bot],
    sync: Optional[GameSyncHub],
    stop_event: asyncio.Event,
) -> None:
    while not stop_event.is_set():
        try:
            tick = await market.tick_second()
            if tick:
                await ws_manager.broadcast("candle_tick", tick)
                liquidated = tick.get("liquidated") or []
                if liquidated and bot is not None:
                    asyncio.create_task(notify_liquidations(bot, liquidated))
                if sync is not None:
                    await sync.push_open_positions_pnl()
                    if liquidated:
                        await sync.broadcast_all_widgets()
                        await sync.broadcast_web_snapshot("liquidation")
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.exception("Error in market_tick_loop: %s", exc)
        await asyncio.sleep(1.0)


async def raw_updates_loop(
    bot: Bot,
    dp: Dispatcher,
    widgets: BotWidgetsClient,
    handle_widget_query,
    stop_event: asyncio.Event,
) -> None:
    offset = 0
    while not stop_event.is_set():
        try:
            updates = await widgets.get_updates(
                offset=offset,
                timeout=20,
                allowed_updates=["message", "callback_query", "widget_query"],
            )
            for raw_upd in updates:
                upd_id = int(raw_upd.get("update_id", 0))
                if upd_id >= offset:
                    offset = upd_id + 1
                if "widget_query" in raw_upd:
                    asyncio.create_task(_safe_run(handle_widget_query(raw_upd["widget_query"])))
                else:
                    try:
                        parsed = Update.model_validate(raw_upd)
                        asyncio.create_task(_safe_run(dp.feed_update(bot, parsed)))
                    except Exception as exc:
                        logger.warning("Skipping unparsed update %s: %s", upd_id, exc)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Polling error: %s", exc)
            await asyncio.sleep(2.0)


async def _safe_run(coro) -> None:
    try:
        await coro
    except Exception as exc:
        logger.exception("Async update handler error: %s", exc)


async def run_app(settings: Settings, web_only: bool = False) -> None:
    db = Database(settings.db_path)
    await db.init(initial_balance=settings.initial_balance)

    game = GameEngine(db, initial_balance=settings.initial_balance)
    market = MarketEngine(db, admin_tg_ids=settings.admin_tg_ids)
    ws_manager = WebSocketManager()
    stop_event = asyncio.Event()

    bot: Optional[Bot] = None
    widgets: Optional[BotWidgetsClient] = None
    sync: Optional[GameSyncHub] = None
    dp: Optional[Dispatcher] = None

    if not web_only:
        if not settings.bot_token:
            raise RuntimeError(
                "BOT_TOKEN is missing. Copy .env.example to .env and set BOT_TOKEN & ADMIN_TG_IDS "
                "(or run with --web-only to inspect the web UI without Telegram)."
            )
        bot = Bot(token=settings.bot_token)
        widgets = BotWidgetsClient(settings.bot_token)
        if not settings.bot_username:
            try:
                me = await bot.get_me()
                settings = replace(settings, bot_username=me.username or "")
            except Exception as exc:
                logger.warning("Could not fetch bot username: %s", exc)
        try:
            await bot.delete_webhook(drop_pending_updates=False)
        except Exception as exc:
            logger.warning("delete_webhook failed: %s", exc)

        sync = GameSyncHub(bot, widgets, game, market, ws_manager.broadcast, admin_tg_ids=settings.admin_tg_ids)
        dp = Dispatcher()
        pending_input: dict[int, str] = {}
        dp.include_router(create_admin_router(settings, game, market, sync, pending_input))
        dp.include_router(create_player_router(settings, game, market, sync, pending_input))
        handle_widget_query = create_widget_query_handler(
            settings, bot, game, market, sync, pending_input
        )

    app = create_web_app(settings, game, market, sync=sync, ws_manager=ws_manager)
    uvi_config = uvicorn.Config(app, host=settings.host, port=settings.port, log_level="info")
    server = uvicorn.Server(uvi_config)

    tasks = [
        asyncio.create_task(market_tick_loop(market, ws_manager, bot, sync, stop_event)),
        asyncio.create_task(server.serve()),
    ]
    if not web_only and bot and dp and widgets:
        tasks.append(
            asyncio.create_task(raw_updates_loop(bot, dp, widgets, handle_widget_query, stop_event))
        )

    logger.info("FOCUS SYNDICATE started on http://localhost:%s", settings.port)
    logger.info("  /admin  -> Director Console")
    logger.info("  /screen -> Fullscreen TradingView 1s Chart")
    logger.info("  /board  -> Projector Scoreboard & QR")

    try:
        await asyncio.gather(*tasks)
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        stop_event.set()
        server.should_exit = True
        for t in tasks:
            t.cancel()
        if widgets:
            await widgets.close()
        if bot:
            await bot.session.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="FOCUS SYNDICATE event server & Telegram bot")
    parser.add_argument("--web-only", action="store_true", help="Run FastAPI UI without Telegram bot polling")
    parser.add_argument("--port", type=int, default=0, help="Override PORT from env")
    parser.add_argument("--db", type=str, default="", help="Override DB_PATH from env")
    parser.add_argument("--env-file", type=str, default="", help="Path to custom .env file for multi-city instances")
    args = parser.parse_args()

    settings = load_settings(env_file=args.env_file or None)
    if args.port:
        os.environ["PORT"] = str(args.port)
        settings = replace(settings, port=int(args.port))
    if args.db:
        os.environ["DB_PATH"] = args.db
        settings = replace(settings, db_path=args.db)

    try:
        asyncio.run(run_app(settings, web_only=args.web_only))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
