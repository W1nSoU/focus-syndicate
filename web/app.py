from __future__ import annotations

import asyncio
import io
import logging
from pathlib import Path
from typing import Any, Optional

import qrcode
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from bot.handlers import make_deep_link, notify_liquidations
from bot.sync import GameSyncHub
from config import Settings
from db.sqlite import fetchall_dicts, fetchone_dict
from engine.game import GameEngine
from engine.market import MarketEngine

logger = logging.getLogger("focus.web")
STATIC_DIR = Path(__file__).resolve().parent / "static"


class PhaseReq(BaseModel):
    phase: str
    board_mode: Optional[str] = None


class BoardModeReq(BaseModel):
    board_mode: str


class PitchStartReq(BaseModel):
    syndicate_id: int
    speaker_tg_id: int
    case_title: str = ""
    require_deposit: bool = True


class PitchPauseReq(BaseModel):
    paused: bool


class MarginCallReq(BaseModel):
    direction: str


class PitchCloseReq(BaseModel):
    winner_side: str


class HeadhuntReq(BaseModel):
    from_syndicate_id: int
    target_tg_id: int
    to_syndicate_id: int
    fee: int = 1_500_000


class SynergyStartReq(BaseModel):
    crisis_text: str = ""


class DuelStartReq(BaseModel):
    syndicate_a: int
    syndicate_b: int


class ResetReq(BaseModel):
    start_new: bool = True


class SyndicateBalanceReq(BaseModel):
    syndicate_id: int
    delta: int


class SyndicatesEqualizeReq(BaseModel):
    mode: str = "MIN"
    target_capital: Optional[int] = None


class WebSocketManager:
    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self.clients.discard(ws)

    async def broadcast(self, event_type: str, payload: dict[str, Any]) -> None:
        if not self.clients:
            return
        message = {"type": event_type, **payload}
        stale: list[WebSocket] = []

        async def _send(client: WebSocket) -> None:
            try:
                await client.send_json(message)
            except Exception:
                stale.append(client)

        await asyncio.gather(*(_send(c) for c in list(self.clients)), return_exceptions=True)
        for c in stale:
            self.clients.discard(c)


async def build_full_snapshot(
    game: GameEngine,
    market: MarketEngine,
    exclude_tg_ids: Optional[set[int]] = None,
) -> dict[str, Any]:
    state = await game.get_state()
    pitch = await market.get_active_pitch()
    candles = await market.get_pitch_candles(pitch["id"]) if pitch else []
    orderbook = await market.get_active_orderbook_snapshot() if pitch else None
    syndicates = await game.list_syndicates_with_totals()
    eff_exclude = exclude_tg_ids if exclude_tg_ids is not None else getattr(market, "admin_tg_ids", set())
    players = await game.get_all_players(exclude_tg_ids=eff_exclude)

    open_stats = {"open_count": 0, "long_margin": 0, "short_margin": 0}
    if pitch:
        async with game.db.connect() as db:
            rows = await fetchall_dicts(
                db,
                "SELECT side, COALESCE(SUM(margin), 0) AS total_margin, COUNT(*) AS cnt "
                "FROM positions WHERE pitch_id = ? AND status = 'OPEN' GROUP BY side",
                (pitch["id"],),
            )
            for row in rows:
                open_stats["open_count"] += int(row["cnt"])
                if row["side"] == "LONG":
                    open_stats["long_margin"] = int(row["total_margin"])
                elif row["side"] == "SHORT":
                    open_stats["short_margin"] = int(row["total_margin"])

    duel = None
    if state.get("active_duel_id"):
        async with game.db.connect() as db:
            duel = await fetchone_dict(
                db,
                """
                SELECT d.*, sa.name AS name_a, sb.name AS name_b
                FROM duel_sessions d
                JOIN syndicates sa ON sa.id = d.syndicate_a
                JOIN syndicates sb ON sb.id = d.syndicate_b
                WHERE d.id = ?
                """,
                (state["active_duel_id"],),
            )
        if duel and pitch and pitch.get("is_duel"):
            pitch["syndicate_name"] = f"{duel['name_a']} vs {duel['name_b']}"

    audience_winner = await game.get_audience_choice_winner()
    alliances = await game.list_synergy_alliances()

    return {
        "type": "state_sync",
        "state": state,
        "pitch": pitch,
        "candles": candles,
        "orderbook": orderbook,
        "open_stats": open_stats,
        "syndicates": syndicates,
        "players": players,
        "players_count": len(players),
        "top_players": players[:10],
        "duel": duel,
        "audience_winner": audience_winner,
        "alliances": alliances,
    }


def create_web_app(
    settings: Settings,
    game: GameEngine,
    market: MarketEngine,
    sync: Optional[GameSyncHub] = None,
    ws_manager: Optional[WebSocketManager] = None,
) -> FastAPI:
    app = FastAPI(title="FOCUS SYNDICATE")
    app.add_middleware(GZipMiddleware, minimum_size=500)
    ws_hub = ws_manager or WebSocketManager()
    app.state.ws_manager = ws_hub

    async def _sync_all(event_type: str, extra: Optional[dict[str, Any]] = None) -> None:
        if sync is not None:
            await sync.broadcast_all_widgets()
            await sync.broadcast_web_snapshot(event_type, extra=extra)
        else:
            snap = await build_full_snapshot(game, market)
            if extra:
                snap.update(extra)
            await ws_hub.broadcast(event_type, snap)

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/admin")

    @app.get("/screen")
    async def screen_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "screen.html")

    @app.get("/admin")
    async def admin_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "admin.html")

    @app.get("/board")
    async def board_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "board.html")

    @app.get("/api/qr/join.png")
    async def join_qr_png() -> Response:
        url = make_deep_link(settings.bot_username, "join")
        if url == "join":
            url = "https://t.me/"
        img = qrcode.make(url)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return Response(content=buf.getvalue(), media_type="image/png")

    @app.get("/api/state")
    async def api_state() -> dict[str, Any]:
        return await build_full_snapshot(game, market, exclude_tg_ids=settings.admin_tg_ids)

    @app.post("/api/admin/reset")
    async def api_admin_reset(req: Optional[ResetReq] = None) -> dict[str, Any]:
        from bot.admin_handlers import ADMIN_DUEL_MONITORS, cancel_all_admin_timers
        cancel_all_admin_timers()
        ADMIN_DUEL_MONITORS.clear()
        if sync is not None:
            sync.clear_runtime_state()
        market.clear_runtime_state()
        await game.stop_game()
        start_new = True if req is None else bool(req.start_new)
        if start_new:
            state = await game.start_game()
            await _sync_all("game_started")
        else:
            state = await game.get_state()
            await _sync_all("game_stopped")
        return {"ok": True, "state": state, "started_new": start_new}

    @app.post("/api/admin/syndicate/balance")
    async def api_syndicate_balance(req: SyndicateBalanceReq) -> dict[str, Any]:
        try:
            res = await game.adjust_syndicate_balance(req.syndicate_id, req.delta)
            await _sync_all("balance_adjusted", extra={"adjustment": res})
            return {"ok": True, **res}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/admin/syndicates/equalize")
    async def api_syndicates_equalize(req: SyndicatesEqualizeReq) -> dict[str, Any]:
        try:
            mode = (req.mode or "MIN").upper()
            res = await game.equalize_all_syndicates(mode=mode, target_capital=req.target_capital)  # type: ignore[arg-type]
            await _sync_all("balance_adjusted", extra={"equalized": res})
            return {"ok": True, **res}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/admin/phase")
    async def api_phase(req: PhaseReq) -> dict[str, Any]:
        try:
            state = await game.set_phase(req.phase, board_mode=req.board_mode)
            await _sync_all("phase_changed")
            return {"ok": True, "state": state}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/admin/board-mode")
    async def api_board_mode(req: BoardModeReq) -> dict[str, Any]:
        state = await game.get_state()
        updated = await game.set_phase(state["phase"], board_mode=req.board_mode)
        await _sync_all("board_mode_changed")
        return {"ok": True, "state": updated}

    @app.post("/api/admin/seed-test")
    async def api_seed_test() -> dict[str, Any]:
        syn = await game.ensure_test_fixture()
        await _sync_all("test_seeded")
        return {"ok": True, "syndicate": syn}

    @app.post("/api/admin/pitch/start")
    async def api_pitch_start(req: PitchStartReq) -> dict[str, Any]:
        try:
            pitch = await market.start_pitch(
                syndicate_id=req.syndicate_id,
                speaker_tg_id=req.speaker_tg_id,
                case_title=req.case_title,
                require_deposit=req.require_deposit,
            )
            await _sync_all("pitch_started")
            return {"ok": True, "pitch": pitch}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/admin/pitch/pause")
    async def api_pitch_pause(req: PitchPauseReq) -> dict[str, Any]:
        pitch = await market.set_pitch_paused(req.paused)
        if not pitch:
            raise HTTPException(status_code=400, detail="Немає активного пітчу")
        await _sync_all("pitch_paused")
        return {"ok": True, "pitch": pitch}

    @app.post("/api/admin/pitch/margin-call")
    async def api_margin_call(req: MarginCallReq) -> dict[str, Any]:
        try:
            res = await market.trigger_margin_call(req.direction)
            if sync is not None and sync.bot is not None:
                await notify_liquidations(sync.bot, res.get("liquidated") or [])
            await _sync_all("margin_call", extra={"margin_call": res})
            return {"ok": True, **res}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/admin/pitch/close")
    async def api_pitch_close(req: PitchCloseReq) -> dict[str, Any]:
        try:
            res = await market.close_pitch(req.winner_side)
            if sync is not None and sync.bot is not None:
                await notify_liquidations(sync.bot, res.get("liquidated") or [])
            await _sync_all("pitch_closed", extra={"pitch_result": res})
            return {"ok": True, **res}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/admin/headhunt")
    async def api_headhunt(req: HeadhuntReq) -> dict[str, Any]:
        try:
            res = await game.buy_player(
                from_syndicate_id=req.from_syndicate_id,
                target_tg_id=req.target_tg_id,
                to_syndicate_id=req.to_syndicate_id,
                fee=req.fee,
            )
            await _sync_all("headhunt_done", extra={"headhunt": res})
            return {"ok": True, **res}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/admin/synergy/start")
    async def api_synergy_start(req: SynergyStartReq) -> dict[str, Any]:
        state = await game.start_synergy_round(req.crisis_text)
        await _sync_all("synergy_started")
        return {"ok": True, "state": state}

    @app.post("/api/admin/synergy/close")
    async def api_synergy_close() -> dict[str, Any]:
        penalties = await game.close_synergy_round()
        await _sync_all("synergy_closed", extra={"penalties": penalties})
        return {"ok": True, "penalties": penalties}

    @app.post("/api/admin/duel/start")
    async def api_duel_start(req: DuelStartReq) -> dict[str, Any]:
        try:
            duel = await game.start_duel(req.syndicate_a, req.syndicate_b)
            await _sync_all("duel_started")
            return {"ok": True, "duel": duel}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/admin/duel/resolve")
    async def api_duel_resolve() -> dict[str, Any]:
        try:
            res = await game.resolve_duel()
            await _sync_all("duel_resolved", extra={"duel_result": res})
            return {"ok": True, **res}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket) -> None:
        await ws_hub.connect(ws)
        try:
            snap = await build_full_snapshot(game, market)
            await ws.send_json(snap)
            while True:
                # Keep connection alive; ignore client pings/messages
                await ws.receive_text()
        except WebSocketDisconnect:
            ws_hub.disconnect(ws)
        except Exception:
            ws_hub.disconnect(ws)

    return app
