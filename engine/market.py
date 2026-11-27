from __future__ import annotations

import math
import random
import time
from typing import Any, Literal, Optional

from db.sqlite import Database, fetchall_dicts, fetchone_dict
from engine.orderbook import MIN_PRICE, START_PRICE, OrderBookEngine

ALLOWED_LEVERAGES = (1, 3, 5)
ALLOWED_MARGINS = (100_000, 250_000, 500_000)
PITCH_DEPOSIT = 500_000
FOUNDER_BONUS = 1_000_000
ROYALTY_RATE = 0.02

MIN_HOLD_SECONDS = 3.0
MAX_ORDER_MARGIN = 5_000_000
MAX_WALLET_CAP = 10_000_000_000


def _clamp_wallet_add(current_wallet: int, delta: int) -> int:
    """Prevents integer runaway/overflow by capping wallet additions at MAX_WALLET_CAP."""
    if delta <= 0:
        return 0
    room = max(0, MAX_WALLET_CAP - int(current_wallet))
    return min(int(delta), room)


def compute_liquidation_price(side: str, entry_price: float, leverage: int) -> float:
    """Computes isolated margin liquidation price (100% net margin loss threshold)."""
    if leverage <= 1 and side == "LONG":
        return 0.0
    if side == "LONG":
        return round(max(0.0001, entry_price * (1.0 - 1.0 / leverage)), 4)
    return round(entry_price * (1.0 + 1.0 / leverage), 4)


def compute_pnl(side: str, margin: int, leverage: int, entry_price: float, current_price: float) -> int:
    """Calculates unrealized/realized PnL in FD for an isolated margin position."""
    if entry_price <= 0:
        return 0
    if side == "LONG":
        ratio = (current_price - entry_price) / entry_price
    else:
        ratio = (entry_price - current_price) / entry_price
    return int(round(margin * leverage * ratio))


def is_liquidated(
    side: str,
    entry_price: float,
    mark_price: float,
    liq_price: float,
    margin: int,
    leverage: int,
) -> bool:
    """Checks whether isolated margin loss has reached 100% against opposite book touch."""
    if side == "LONG":
        if liq_price > 0 and mark_price <= liq_price:
            return True
    elif side == "SHORT":
        if mark_price >= liq_price:
            return True
    return compute_pnl(side, margin, leverage, entry_price, mark_price) <= -margin


def _allocate_proportional_int(pool: int, weights: list[int]) -> list[int]:
    """Distributes integer `pool` across `weights` using Largest Remainder Method (exact sum == pool)."""
    n = len(weights)
    if n == 0 or pool <= 0:
        return [0] * n
    total_w = sum(max(0, int(w)) for w in weights)
    if total_w <= 0:
        base, rem = divmod(pool, n)
        return [base + (1 if i < rem else 0) for i in range(n)]

    exact = [(pool * max(0, int(w))) / total_w for w in weights]
    floors = [int(math.floor(x)) for x in exact]
    rem = pool - sum(floors)
    if rem > 0:
        order = sorted(range(n), key=lambda i: (exact[i] - floors[i], weights[i]), reverse=True)
        for idx in order[:rem]:
            floors[idx] += 1
    return floors


async def distribute_to_syndicate(
    db: Any,
    syndicate_id: int,
    total_amount: int,
    reason: str,
    ref_id: str = "",
    preferred_tg_id: Optional[int] = None,
) -> list[int]:
    """Credits total_amount across current members of syndicate_id equally (respecting MAX_WALLET_CAP)."""
    if total_amount <= 0:
        return []
    members = await fetchall_dicts(
        db,
        "SELECT tg_id, role, wallet FROM players WHERE syndicate_id = ? ORDER BY created_at ASC, tg_id ASC",
        (syndicate_id,),
    )
    if not members:
        return []
    n = len(members)
    share, rem = divmod(total_amount, n)
    now = time.time()
    affected: list[int] = []
    rem_recipient = preferred_tg_id if preferred_tg_id in {m["tg_id"] for m in members} else None
    if rem_recipient is None:
        ceos = [m["tg_id"] for m in members if m["role"] == "CEO"]
        rem_recipient = ceos[0] if ceos else members[0]["tg_id"]

    for m in members:
        raw_delta = share + (rem if m["tg_id"] == rem_recipient else 0)
        delta = _clamp_wallet_add(int(m["wallet"]), raw_delta)
        if delta <= 0:
            continue
        await db.execute("UPDATE players SET wallet = wallet + ? WHERE tg_id = ?", (delta, m["tg_id"]))
        await db.execute(
            "INSERT INTO ledger (tg_id, syndicate_id, amount, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (m["tg_id"], syndicate_id, delta, reason, ref_id, now),
        )
        affected.append(m["tg_id"])
    return affected


async def deduct_from_syndicate(
    db: Any,
    syndicate_id: int,
    total_amount: int,
    reason: str,
    ref_id: str = "",
    strict: bool = True,
) -> tuple[int, list[int]]:
    """Deducts total_amount proportionally from members' wallets (never dropping below 0)."""
    if total_amount <= 0:
        return 0, []
    members = await fetchall_dicts(
        db,
        "SELECT tg_id, wallet FROM players WHERE syndicate_id = ? ORDER BY wallet DESC, tg_id ASC",
        (syndicate_id,),
    )
    total_avail = sum(int(m["wallet"]) for m in members)
    if strict and total_avail < total_amount:
        raise ValueError(f"Недостатньо коштів у синдикату ({total_avail:,} < {total_amount:,} FD)")

    target = min(total_amount, total_avail)
    if target <= 0 or total_avail <= 0:
        return 0, []

    remaining = target
    now = time.time()
    affected: list[int] = []
    for idx, m in enumerate(members):
        w = int(m["wallet"])
        if w <= 0 or remaining <= 0:
            continue
        if idx == len(members) - 1:
            take = min(w, remaining)
        else:
            take = min(w, remaining, int(round(target * (w / total_avail))))
        if take > 0:
            await db.execute("UPDATE players SET wallet = wallet - ? WHERE tg_id = ?", (take, m["tg_id"]))
            await db.execute(
                "INSERT INTO ledger (tg_id, syndicate_id, amount, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (m["tg_id"], syndicate_id, -take, reason, ref_id, now),
            )
            remaining -= take
            affected.append(m["tg_id"])

    if remaining > 0:
        for m in members:
            row = await fetchone_dict(db, "SELECT wallet FROM players WHERE tg_id = ?", (m["tg_id"],))
            w = int(row["wallet"]) if row else 0
            if w > 0 and remaining > 0:
                take = min(w, remaining)
                await db.execute("UPDATE players SET wallet = wallet - ? WHERE tg_id = ?", (take, m["tg_id"]))
                await db.execute(
                    "INSERT INTO ledger (tg_id, syndicate_id, amount, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (m["tg_id"], syndicate_id, -take, reason, ref_id, now),
                )
                remaining -= take
                if m["tg_id"] not in affected:
                    affected.append(m["tg_id"])

    return target - remaining, affected


class MarketEngine:
    """Manages Limit Order Book + Market Maker, strict Zero-Sum escrow pool, liquidations & candles."""

    def __init__(
        self,
        db: Database,
        admin_tg_ids: Optional[set[int]] = None,
        min_hold_seconds: float = MIN_HOLD_SECONDS,
    ) -> None:
        self.db = db
        self.admin_tg_ids: set[int] = set(admin_tg_ids or set())
        self.min_hold_seconds: float = float(min_hold_seconds)
        self._books: dict[int, OrderBookEngine] = {}

    def clear_runtime_state(self) -> None:
        self._books.clear()

    async def _get_or_rebuild_book(self, db: Any, pitch: dict[str, Any]) -> OrderBookEngine:
        pid = int(pitch["id"])
        if pid in self._books:
            return self._books[pid]

        book = OrderBookEngine(start_price=float(pitch.get("start_price") or START_PRICE))
        rows = await fetchall_dicts(
            db,
            "SELECT * FROM positions WHERE pitch_id = ? ORDER BY opened_at ASC, id ASC",
            (pid,),
        )
        events: list[tuple[float, int, str, float]] = []
        for idx, r in enumerate(rows):
            net_m = float(r.get("net_margin") or r["margin"] or 0)
            notional = net_m * float(r["leverage"])
            open_act = "BUY" if r["side"] == "LONG" else "SELL"
            events.append((float(r["opened_at"]), idx * 2, open_act, notional))
            if r["status"] in ("CLOSED", "LIQUIDATED") and r.get("closed_at"):
                close_act = "SELL" if r["side"] == "LONG" else "BUY"
                events.append((float(r["closed_at"]), idx * 2 + 1, close_act, notional))

        events.sort(key=lambda x: (x[0], x[1]))
        for _, _, act, vol in events:
            book.execute_market_order(act, vol)  # type: ignore[arg-type]

        self._books[pid] = book
        return book

    async def _fetch_pitch(self, db: Any, pitch_id: int) -> Optional[dict[str, Any]]:
        return await fetchone_dict(
            db,
            """
            SELECT p.*, s.name AS syndicate_name, pl.full_name AS speaker_name, pl.username AS speaker_username
            FROM pitch_sessions p
            JOIN syndicates s ON s.id = p.syndicate_id
            JOIN players pl ON pl.tg_id = p.speaker_tg_id
            WHERE p.id = ?
            """,
            (pitch_id,),
        )

    async def get_active_pitch(self) -> Optional[dict[str, Any]]:
        async with self.db.connect() as db:
            gs = await fetchone_dict(db, "SELECT * FROM game_state WHERE id = 1")
            if not gs or not gs["active_pitch_id"]:
                return None
            return await self._fetch_pitch(db, int(gs["active_pitch_id"]))

    async def get_pitch_candles(self, pitch_id: int, limit: int = 300) -> list[dict[str, Any]]:
        async with self.db.connect() as db:
            rows = await fetchall_dicts(
                db,
                "SELECT ts AS time, open, high, low, close, volume FROM candles WHERE pitch_id = ? ORDER BY ts DESC LIMIT ?",
                (pitch_id, limit),
            )
            rows.reverse()
            return rows

    async def get_active_orderbook_snapshot(self) -> Optional[dict[str, Any]]:
        async with self.db.connect() as db:
            gs = await fetchone_dict(db, "SELECT active_pitch_id FROM game_state WHERE id = 1")
            if not gs or not gs["active_pitch_id"]:
                return None
            pitch = await fetchone_dict(db, "SELECT * FROM pitch_sessions WHERE id = ?", (gs["active_pitch_id"],))
            if not pitch:
                return None
            book = await self._get_or_rebuild_book(db, pitch)
            open_rows = await fetchall_dicts(
                db, "SELECT * FROM positions WHERE pitch_id = ? AND status = 'OPEN'", (pitch["id"],)
            )
            snap = book.get_snapshot(open_rows)
            snap["escrow_pool"] = int(pitch.get("escrow_pool") or 0)
            snap["pitch_id"] = int(pitch["id"])
            return snap

    async def estimate_position_live(
        self,
        pitch: dict[str, Any],
        pos: dict[str, Any],
    ) -> tuple[int, float]:
        """Returns truthful (live_pnl_fd, estimated_exit_price) if closed right now into the Order Book."""
        async with self.db.connect() as db:
            book = await self._get_or_rebuild_book(db, pitch)
            margin = int(pos["margin"])
            net_m = int(pos.get("net_margin") or margin)
            lev = int(pos["leverage"])
            est_exit = book.simulate_market_exit(pos["side"], net_m * lev)
            raw_pnl = compute_pnl(pos["side"], net_m, lev, float(pos["entry_price"]), est_exit)
            desired_payout = max(0, net_m + raw_pnl)
            escrow = max(0, int(pitch.get("escrow_pool") or desired_payout))
            payout = min(desired_payout, escrow)
            return payout - margin, est_exit

    async def prepare_pitch(
        self,
        syndicate_id: int,
        speaker_tg_id: int,
        case_title: str = "",
        stage: int = 1,
        deposit_amount: Optional[int] = None,
        duration_sec: int = 120,
        is_duel: bool = False,
        ticker_override: Optional[str] = None,
    ) -> dict[str, Any]:
        """Step 1 of pitch launch: deducts deposit and resets Order Book & chart to 1.000 in PAUSED state."""
        now = time.time()
        ts = int(now)
        async with self.db.tx() as db:
            syn = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (syndicate_id,))
            speaker = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (speaker_tg_id,))
            if not syn or not speaker:
                raise ValueError("Команду або спікера не знайдено")
            if not is_duel and speaker["syndicate_id"] != syndicate_id:
                raise ValueError("Обраний спікер не належить до цієї команди")

            gs = await fetchone_dict(db, "SELECT * FROM game_state WHERE id = 1")
            if gs and gs["active_pitch_id"]:
                old = await fetchone_dict(db, "SELECT status FROM pitch_sessions WHERE id = ?", (gs["active_pitch_id"],))
                if old and old["status"] == "RUNNING":
                    raise ValueError("Спочатку завершіть поточний активний спітч")

            if deposit_amount is None:
                deposit_amount = 0 if is_duel else int((gs or {}).get("pitch_deposit") or PITCH_DEPOSIT)

            deposit = 0
            if deposit_amount > 0 and not is_duel:
                deposit, _ = await deduct_from_syndicate(
                    db, syndicate_id, int(deposit_amount), "pitch_deposit", strict=False
                )

            effective_case = (case_title or "").strip() or (gs or {}).get("case_text", "")
            cur = await db.execute(
                """
                INSERT INTO pitch_sessions
                (syndicate_id, speaker_tg_id, case_title, stage, duration_sec, is_duel, status, start_price, current_price, deposit_amount, escrow_pool, net_margin_in, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'PAUSED', ?, ?, ?, 0, 0, ?)
                """,
                (
                    syndicate_id,
                    speaker_tg_id,
                    effective_case,
                    stage,
                    duration_sec,
                    1 if is_duel else 0,
                    START_PRICE,
                    START_PRICE,
                    deposit,
                    now,
                ),
            )
            pitch_id = int(cur.lastrowid)
            self._books[pitch_id] = OrderBookEngine(start_price=START_PRICE)

            await db.execute(
                "INSERT INTO candles (pitch_id, ts, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, 0)",
                (pitch_id, ts, START_PRICE, START_PRICE, START_PRICE, START_PRICE),
            )
            await db.execute(
                "UPDATE game_state SET active_pitch_id = ?, board_mode = 'CHART', updated_at = ? WHERE id = 1",
                (pitch_id, now),
            )
            pitch = await self._fetch_pitch(db, pitch_id)
            if ticker_override and pitch:
                pitch["syndicate_name"] = ticker_override
            return pitch  # type: ignore[return-value]

    async def confirm_pitch(self, pitch_id: Optional[int] = None) -> dict[str, Any]:
        """Step 2 of pitch launch: activates RUNNING chart & TRADING phase."""
        now = time.time()
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT active_pitch_id FROM game_state WHERE id = 1")
            target_id = pitch_id or (gs["active_pitch_id"] if gs else None)
            if not target_id:
                raise ValueError("Немає підготовленого спітчу")
            pitch = await fetchone_dict(db, "SELECT * FROM pitch_sessions WHERE id = ?", (target_id,))
            if not pitch:
                raise ValueError("Спітч не знайдено")
            await db.execute(
                "UPDATE pitch_sessions SET status = 'RUNNING', started_at = ? WHERE id = ?",
                (now, target_id),
            )
            await db.execute(
                "UPDATE game_state SET phase = 'TRADING', active_pitch_id = ?, board_mode = 'CHART', updated_at = ? WHERE id = 1",
                (target_id, now),
            )
            return await self._fetch_pitch(db, int(target_id))  # type: ignore[return-value]

    async def start_pitch(
        self,
        syndicate_id: int,
        speaker_tg_id: int,
        case_title: str = "",
        require_deposit: bool = True,
        stage: int = 1,
        duration_sec: int = 120,
    ) -> dict[str, Any]:
        """Single-step helper: prepares and immediately confirms pitch."""
        dep = None if require_deposit else 0
        pitch = await self.prepare_pitch(
            syndicate_id=syndicate_id,
            speaker_tg_id=speaker_tg_id,
            case_title=case_title,
            stage=stage,
            deposit_amount=dep,
            duration_sec=duration_sec,
        )
        return await self.confirm_pitch(int(pitch["id"]))

    async def set_pitch_paused(self, paused: bool) -> Optional[dict[str, Any]]:
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT active_pitch_id FROM game_state WHERE id = 1")
            if not gs or not gs["active_pitch_id"]:
                return None
            pitch = await fetchone_dict(db, "SELECT * FROM pitch_sessions WHERE id = ?", (gs["active_pitch_id"],))
            if not pitch or pitch["status"] not in ("RUNNING", "PAUSED"):
                return None
            new_status = "PAUSED" if paused else "RUNNING"
            await db.execute("UPDATE pitch_sessions SET status = ? WHERE id = ?", (new_status, pitch["id"]))
            return await self._fetch_pitch(db, int(pitch["id"]))

    async def _liquidate_crossed_positions(
        self,
        db: Any,
        pitch_id: int,
        book: OrderBookEngine,
        now: float,
        skip_pos_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Executes cascading forced liquidations into the Order Book; forfeited margin stays in escrow_pool."""
        liquidated: list[dict[str, Any]] = []
        while True:
            open_rows = await fetchall_dicts(
                db, "SELECT * FROM positions WHERE pitch_id = ? AND status = 'OPEN'", (pitch_id,)
            )
            triggered_in_pass = False
            for pos in open_rows:
                if skip_pos_id is not None and int(pos["id"]) == int(skip_pos_id):
                    continue
                side = pos["side"]
                mark_p = book.best_bid if side == "LONG" else book.best_ask
                net_m = int(pos.get("net_margin") or pos["margin"])
                lev = int(pos["leverage"])
                if is_liquidated(side, float(pos["entry_price"]), mark_p, float(pos["liq_price"]), net_m, lev):
                    forced_act = "SELL" if side == "LONG" else "BUY"
                    fill = book.execute_market_order(forced_act, net_m * lev)
                    loss = -int(pos["margin"])
                    await db.execute(
                        """
                        UPDATE positions
                        SET status = 'LIQUIDATED', exit_price = ?, pnl = ?, closed_at = ?
                        WHERE id = ?
                        """,
                        (fill.exec_price, loss, now, pos["id"]),
                    )
                    pos_copy = dict(pos)
                    pos_copy["status"] = "LIQUIDATED"
                    pos_copy["exit_price"] = fill.exec_price
                    pos_copy["pnl"] = loss
                    liquidated.append(pos_copy)
                    triggered_in_pass = True

            if not triggered_in_pass:
                break

        return liquidated

    async def _append_candle(
        self,
        db: Any,
        pitch_id: int,
        open_p: float,
        close_p: float,
        vol_fd: float,
        extra_extreme: Optional[float] = None,
        wick_scale: float = 0.002,
    ) -> dict[str, Any]:
        last = await fetchone_dict(
            db, "SELECT ts FROM candles WHERE pitch_id = ? ORDER BY ts DESC LIMIT 1", (pitch_id,)
        )
        now_ts = int(time.time())
        ts = max(now_ts, (last["ts"] + 1) if last else now_ts)
        pts = [open_p, close_p]
        if extra_extreme is not None:
            pts.append(extra_extreme)
        wiggle = current_wiggle(open_p, close_p, wick_scale)
        hi = round(max(pts) + wiggle, 4)
        lo = round(max(MIN_PRICE, min(pts) - wiggle), 4)
        await db.execute(
            "INSERT INTO candles (pitch_id, ts, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (pitch_id, ts, open_p, hi, lo, close_p, round(vol_fd / 1000.0, 2)),
        )
        return {
            "time": ts,
            "open": open_p,
            "high": hi,
            "low": lo,
            "close": close_p,
            "volume": round(vol_fd / 1000.0, 2),
        }

    async def tick_second(self) -> Optional[dict[str, Any]]:
        """Advances chart by 1s strictly inside [best_bid .. best_ask] spread without moving true book price."""
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT phase, active_pitch_id FROM game_state WHERE id = 1")
            if not gs or gs["phase"] != "TRADING" or not gs["active_pitch_id"]:
                return None
            pitch = await fetchone_dict(db, "SELECT * FROM pitch_sessions WHERE id = ?", (gs["active_pitch_id"],))
            if not pitch or pitch["status"] != "RUNNING":
                return None

            book = await self._get_or_rebuild_book(db, pitch)
            mid = book.mid_price
            half_sp = max(0.0005, (book.best_ask - book.best_bid) * 0.35)
            vis_open = round(mid + random.uniform(-half_sp * 0.5, half_sp * 0.5), 4)
            vis_close = round(mid + random.uniform(-half_sp * 0.5, half_sp * 0.5), 4)
            hi = round(min(book.best_ask, max(vis_open, vis_close) + half_sp * 0.3), 4)
            lo = round(max(book.best_bid, min(vis_open, vis_close) - half_sp * 0.3), 4)

            last = await fetchone_dict(
                db, "SELECT ts FROM candles WHERE pitch_id = ? ORDER BY ts DESC LIMIT 1", (pitch["id"],)
            )
            now_ts = int(time.time())
            ts = max(now_ts, (last["ts"] + 1) if last else now_ts)
            await db.execute(
                "INSERT INTO candles (pitch_id, ts, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, 0)",
                (pitch["id"], ts, vis_open, hi, lo, vis_close),
            )
            candle = {"time": ts, "open": vis_open, "high": hi, "low": lo, "close": vis_close, "volume": 0.0}
            return {
                "pitch_id": pitch["id"],
                "price": mid,
                "candle": candle,
                "liquidated": [],
            }

    async def open_position(
        self,
        tg_id: int,
        side: Literal["LONG", "SHORT"],
        margin_spec: Any,
        leverage: int,
    ) -> dict[str, Any]:
        if tg_id in self.admin_tg_ids:
            raise ValueError("Адміністратор не бере участі в торгах")
        if side not in ("LONG", "SHORT"):
            raise ValueError("Невірний напрямок угоди")
        if leverage not in ALLOWED_LEVERAGES:
            raise ValueError("Дозволені плечі: x1, x3, x5")

        now = time.time()
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT phase, active_pitch_id, active_duel_id FROM game_state WHERE id = 1")
            if not gs or gs["phase"] != "TRADING" or not gs["active_pitch_id"]:
                raise ValueError("Зараз торги не активні")
            pitch = await fetchone_dict(db, "SELECT * FROM pitch_sessions WHERE id = ?", (gs["active_pitch_id"],))
            if not pitch or pitch["status"] != "RUNNING":
                raise ValueError("Графік на паузі або закритий")

            player = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (tg_id,))
            if not player:
                raise ValueError("Гравця не знайдено")

            if pitch["is_duel"]:
                if gs["active_duel_id"]:
                    duel = await fetchone_dict(db, "SELECT syndicate_a, syndicate_b FROM duel_sessions WHERE id = ?", (gs["active_duel_id"],))
                    if duel and player["syndicate_id"] in (duel["syndicate_a"], duel["syndicate_b"]):
                        raise ValueError("Команди-учасниці дуелі не ставлять на власну дуель")
            elif player["syndicate_id"] is not None and player["syndicate_id"] == pitch["syndicate_id"]:
                raise ValueError("Не можна торгувати на виступ власного Синдикату")

            existing = await fetchone_dict(
                db,
                "SELECT id FROM positions WHERE pitch_id = ? AND tg_id = ? AND status = 'OPEN'",
                (pitch["id"], tg_id),
            )
            if existing:
                raise ValueError("У вас вже є відкрита угода! Спочатку закрийте її.")

            wallet = int(player["wallet"])
            if margin_spec == "ALL_IN":
                margin = min(wallet, MAX_ORDER_MARGIN)
            else:
                margin = min(int(margin_spec), MAX_ORDER_MARGIN)
            if margin <= 0 or wallet < margin:
                raise ValueError("Недостатньо коштів на балансі")

            prior_trade = await fetchone_dict(
                db,
                "SELECT 1 FROM positions WHERE pitch_id = ? AND tg_id = ? LIMIT 1",
                (pitch["id"], tg_id),
            )

            # 2% royalty is deducted FROM player's margin (zero-sum taker fee), only once per player per pitch
            royalty = 0
            if not pitch["is_duel"] and not prior_trade:
                royalty = int(round(margin * ROYALTY_RATE))
                if royalty > 0:
                    await distribute_to_syndicate(
                        db,
                        pitch["syndicate_id"],
                        royalty,
                        "pitch_royalty_2pct",
                        ref_id=str(pitch["id"]),
                        preferred_tg_id=pitch["speaker_tg_id"],
                    )

            net_margin = max(1, margin - royalty)
            book = await self._get_or_rebuild_book(db, pitch)
            order_act: Literal["BUY", "SELL"] = "BUY" if side == "LONG" else "SELL"
            fill = book.execute_market_order(order_act, net_margin * leverage)

            entry_price = fill.exec_price
            liq_price = compute_liquidation_price(side, entry_price, leverage)

            await db.execute("UPDATE players SET wallet = wallet - ? WHERE tg_id = ?", (margin, tg_id))
            await db.execute(
                "INSERT INTO ledger (tg_id, syndicate_id, amount, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (tg_id, player["syndicate_id"], -margin, f"open_{side.lower()}", str(pitch["id"]), now),
            )
            cur = await db.execute(
                """
                INSERT INTO positions
                (pitch_id, tg_id, side, margin, net_margin, leverage, entry_price, liq_price, status, opened_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                """,
                (pitch["id"], tg_id, side, margin, net_margin, leverage, entry_price, liq_price, now),
            )
            pos_id = int(cur.lastrowid)

            liquidated = await self._liquidate_crossed_positions(
                db, int(pitch["id"]), book, now, skip_pos_id=pos_id
            )
            new_mid = book.mid_price
            await db.execute(
                """
                UPDATE pitch_sessions
                SET current_price = ?,
                    escrow_pool = escrow_pool + ?,
                    net_margin_in = net_margin_in + ?,
                    total_volume = total_volume + ?,
                    royalty_paid = royalty_paid + ?
                WHERE id = ?
                """,
                (new_mid, net_margin, net_margin, margin * leverage, royalty, pitch["id"]),
            )
            candle = await self._append_candle(
                db,
                pitch["id"],
                fill.prev_mid_price,
                new_mid,
                vol_fd=margin * leverage,
                extra_extreme=entry_price,
            )

            pos = await fetchone_dict(db, "SELECT * FROM positions WHERE id = ?", (pos_id,))
            return {
                "position": pos,
                "player_name": player["full_name"],
                "price": new_mid,
                "candle": candle,
                "liquidated": liquidated,
            }

    async def close_position(self, tg_id: int, enforce_hold: bool = True) -> dict[str, Any]:
        if tg_id in self.admin_tg_ids:
            raise ValueError("Адміністратор не бере участі в торгах")
        now = time.time()
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT phase, active_pitch_id FROM game_state WHERE id = 1")
            if not gs or not gs["active_pitch_id"]:
                raise ValueError("Немає активного раунду торгів")
            pitch = await fetchone_dict(db, "SELECT * FROM pitch_sessions WHERE id = ?", (gs["active_pitch_id"],))
            if not pitch or pitch["status"] not in ("RUNNING", "PAUSED"):
                raise ValueError("Пітч вже завершено")

            pos = await fetchone_dict(
                db,
                "SELECT * FROM positions WHERE pitch_id = ? AND tg_id = ? AND status = 'OPEN'",
                (pitch["id"], tg_id),
            )
            if not pos:
                raise ValueError("У вас немає відкритої угоди")

            held = now - float(pos["opened_at"])
            if enforce_hold and held < self.min_hold_seconds:
                rem = max(0.1, self.min_hold_seconds - held)
                raise ValueError(f"⏳ Утримуйте позицію мін. {int(self.min_hold_seconds)} сек (ще {rem:.1f} с)")

            player = await fetchone_dict(db, "SELECT full_name, syndicate_id, wallet FROM players WHERE tg_id = ?", (tg_id,))
            book = await self._get_or_rebuild_book(db, pitch)

            margin = int(pos["margin"])
            net_m = int(pos.get("net_margin") or margin)
            lev = int(pos["leverage"])
            close_act: Literal["BUY", "SELL"] = "SELL" if pos["side"] == "LONG" else "BUY"
            fill = book.execute_market_order(close_act, net_m * lev)

            exit_price = fill.exec_price
            raw_pnl = compute_pnl(pos["side"], net_m, lev, float(pos["entry_price"]), exit_price)
            desired_payout = max(0, net_m + raw_pnl)

            escrow_avail = max(0, int(pitch.get("escrow_pool") or 0))
            payout = min(desired_payout, escrow_avail)
            actual_pnl = payout - margin

            await db.execute(
                "UPDATE positions SET status = 'CLOSED', exit_price = ?, pnl = ?, closed_at = ? WHERE id = ?",
                (exit_price, actual_pnl, now, pos["id"]),
            )
            if payout > 0 and player:
                credited = _clamp_wallet_add(int(player["wallet"]), payout)
                if credited > 0:
                    await db.execute("UPDATE players SET wallet = wallet + ? WHERE tg_id = ?", (credited, tg_id))
                    await db.execute(
                        "INSERT INTO ledger (tg_id, syndicate_id, amount, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (tg_id, player["syndicate_id"], credited, "close_position", str(pos["id"]), now),
                    )

            liquidated = await self._liquidate_crossed_positions(db, int(pitch["id"]), book, now)
            new_mid = book.mid_price
            await db.execute(
                "UPDATE pitch_sessions SET current_price = ?, escrow_pool = MAX(0, escrow_pool - ?) WHERE id = ?",
                (new_mid, payout, pitch["id"]),
            )
            candle = await self._append_candle(
                db,
                pitch["id"],
                fill.prev_mid_price,
                new_mid,
                vol_fd=margin * lev,
                extra_extreme=exit_price,
            )

            return {
                "closed_position": await fetchone_dict(db, "SELECT * FROM positions WHERE id = ?", (pos["id"],)),
                "player_name": player["full_name"] if player else f"Гравець {tg_id}",
                "pnl": actual_pnl,
                "payout": payout,
                "price": new_mid,
                "candle": candle,
                "liquidated": liquidated,
            }

    async def trigger_margin_call(self, direction: Literal["UP", "DOWN"], pct: float = 0.07) -> dict[str, Any]:
        """Admin market impulse: shifts book by ±pct (default ±7% per click) and liquidates crossed positions."""
        if direction not in ("UP", "DOWN"):
            raise ValueError("Напрям має бути UP або DOWN")
        step = max(0.01, min(0.80, float(pct)))
        now = time.time()
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT active_pitch_id FROM game_state WHERE id = 1")
            if not gs or not gs["active_pitch_id"]:
                raise ValueError("Немає активного пітчу")
            pitch = await fetchone_dict(db, "SELECT * FROM pitch_sessions WHERE id = ?", (gs["active_pitch_id"],))
            if not pitch or pitch["status"] not in ("RUNNING", "PAUSED"):
                raise ValueError("Пітч вже закрито")

            book = await self._get_or_rebuild_book(db, pitch)
            prev = book.mid_price
            factor = (1.0 + step) if direction == "UP" else max(0.1, 1.0 - step)
            book.force_price_jump(factor)
            liquidated = await self._liquidate_crossed_positions(db, int(pitch["id"]), book, now)
            nxt = book.mid_price
            await db.execute("UPDATE pitch_sessions SET current_price = ? WHERE id = ?", (nxt, pitch["id"]))
            candle = await self._append_candle(db, pitch["id"], prev, nxt, vol_fd=500_000, wick_scale=0.005)
            return {
                "direction": direction,
                "price": nxt,
                "candle": candle,
                "liquidated": liquidated,
                "liquidated_count": len(liquidated),
            }

    async def stop_pitch_trading(self, pitch_id: Optional[int] = None, force_final_status: Optional[str] = None) -> dict[str, Any]:
        """Freezes trading and performs strict Zero-Sum escrow clearing across all OPEN positions."""
        now = time.time()
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT active_pitch_id, stage FROM game_state WHERE id = 1")
            target_id = pitch_id or (gs["active_pitch_id"] if gs else None)
            if not target_id:
                raise ValueError("Немає активного пітчу")
            pitch = await self._fetch_pitch(db, int(target_id))
            if not pitch:
                raise ValueError("Пітч не знайдено")
            if pitch["status"] not in ("RUNNING", "PAUSED"):
                raise ValueError("Торги за цим пітчем уже зупинено")

            book = await self._get_or_rebuild_book(db, pitch)
            cur_price = book.mid_price
            escrow_avail = max(0, int(pitch.get("escrow_pool") or 0))
            open_rows = await fetchall_dicts(
                db, "SELECT * FROM positions WHERE pitch_id = ? AND status = 'OPEN' ORDER BY opened_at ASC, id ASC", (pitch["id"],)
            )

            settled: list[dict[str, Any]] = []
            if open_rows:
                clearing_p = book.simulate_clearing_price(open_rows)
                claims: list[int] = []
                for pos in open_rows:
                    net_m = int(pos.get("net_margin") or pos["margin"])
                    lev = int(pos["leverage"])
                    # Mark against mid_price so early entries have higher claim than late high-entries
                    mark_pnl = compute_pnl(pos["side"], net_m, lev, float(pos["entry_price"]), cur_price)
                    claims.append(max(0, net_m + mark_pnl))

                total_claims = sum(claims)
                if total_claims == 0:
                    payouts = _allocate_proportional_int(
                        escrow_avail, [int(p.get("net_margin") or p["margin"]) for p in open_rows]
                    )
                elif total_claims <= escrow_avail:
                    payouts = claims
                else:
                    # Strict Zero-Sum Exit Liquidity scaling: early entries win from late crowd entries
                    payouts = _allocate_proportional_int(escrow_avail, claims)

                for pos, payout in zip(open_rows, payouts):
                    margin = int(pos["margin"])
                    actual_pnl = payout - margin
                    await db.execute(
                        "UPDATE positions SET status = 'SETTLED', exit_price = ?, pnl = ?, closed_at = ? WHERE id = ?",
                        (clearing_p, actual_pnl, now, pos["id"]),
                    )
                    if payout > 0:
                        p = await fetchone_dict(
                            db, "SELECT syndicate_id, wallet FROM players WHERE tg_id = ?", (pos["tg_id"],)
                        )
                        if p:
                            credited = _clamp_wallet_add(int(p["wallet"]), payout)
                            if credited > 0:
                                await db.execute(
                                    "UPDATE players SET wallet = wallet + ? WHERE tg_id = ?", (credited, pos["tg_id"])
                                )
                                await db.execute(
                                    "INSERT INTO ledger (tg_id, syndicate_id, amount, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                                    (pos["tg_id"], p["syndicate_id"], credited, "pitch_settle", str(pos["id"]), now),
                                )
                    settled.append({"tg_id": pos["tg_id"], "pnl": actual_pnl, "payout": payout})

            all_pos = await fetchall_dicts(
                db, "SELECT tg_id, pnl FROM positions WHERE pitch_id = ?", (pitch["id"],)
            )
            pnl_by_player: dict[int, int] = {}
            for r in all_pos:
                tid = int(r["tg_id"])
                pnl_by_player[tid] = pnl_by_player.get(tid, 0) + int(r["pnl"])

            all_players = await fetchall_dicts(db, "SELECT tg_id, wallet, is_test FROM players WHERE is_test = 0")
            player_summaries = [
                {
                    "tg_id": int(pl["tg_id"]),
                    "round_pnl": pnl_by_player.get(int(pl["tg_id"]), 0),
                    "wallet": int(pl["wallet"]),
                }
                for pl in all_players
                if int(pl["tg_id"]) not in self.admin_tg_ids
            ]

            new_status = force_final_status or "AWAITING_DEPOSIT_DECISION"
            stage_num = int(pitch.get("stage") or (gs["stage"] if gs else 1))
            next_phase = f"STAGE_{stage_num}"
            next_board_mode = "DUEL" if pitch.get("is_duel") else "LEADERBOARD"
            await db.execute(
                "UPDATE pitch_sessions SET status = ?, escrow_pool = 0, closed_at = ? WHERE id = ?",
                (new_status, now, pitch["id"]),
            )
            await db.execute(
                "UPDATE game_state SET phase = ?, board_mode = ?, updated_at = ? WHERE id = 1",
                (next_phase, next_board_mode, now),
            )
            self._books.pop(int(pitch["id"]), None)
            pitch["status"] = new_status
            return {
                "pitch_id": pitch["id"],
                "pitch": pitch,
                "final_price": cur_price,
                "settled": settled,
                "deposit": int(pitch["deposit_amount"]),
                "player_summaries": player_summaries,
            }

    async def resolve_pitch_deposit(self, pitch_id: int, return_deposit: bool) -> dict[str, Any]:
        """Admin decides whether speaker deposit returns (+1M founder bonus) or burns (splits to shorts)."""
        now = time.time()
        async with self.db.tx() as db:
            pitch = await fetchone_dict(db, "SELECT * FROM pitch_sessions WHERE id = ?", (pitch_id,))
            if not pitch:
                raise ValueError("Пітч не знайдено")
            if pitch["status"] in ("CLOSED_LONG", "CLOSED_SHORT"):
                raise ValueError("Рішення по заставі вже прийнято")

            deposit = int(pitch["deposit_amount"])
            bonus_paid = 0
            if return_deposit:
                total_credit = deposit + FOUNDER_BONUS
                bonus_paid = total_credit
                await distribute_to_syndicate(
                    db,
                    pitch["syndicate_id"],
                    total_credit,
                    "pitch_long_win_bonus",
                    ref_id=str(pitch["id"]),
                    preferred_tg_id=pitch["speaker_tg_id"],
                )
                new_status = "CLOSED_LONG"
                winner_side = "LONG"
            else:
                short_rows = await fetchall_dicts(
                    db,
                    "SELECT tg_id, margin, pnl FROM positions WHERE pitch_id = ? AND side = 'SHORT' AND status IN ('CLOSED', 'SETTLED')",
                    (pitch["id"],),
                )
                eligible = [r for r in short_rows if int(r["pnl"]) > 0] or short_rows
                if eligible and deposit > 0:
                    shares = _allocate_proportional_int(deposit, [int(r["margin"]) for r in eligible])
                    for r, share in zip(eligible, shares):
                        if share > 0:
                            p = await fetchone_dict(
                                db, "SELECT syndicate_id, wallet FROM players WHERE tg_id = ?", (r["tg_id"],)
                            )
                            if p:
                                credited = _clamp_wallet_add(int(p["wallet"]), share)
                                if credited > 0:
                                    await db.execute(
                                        "UPDATE players SET wallet = wallet + ? WHERE tg_id = ?", (credited, r["tg_id"])
                                    )
                                    await db.execute(
                                        "INSERT INTO ledger (tg_id, syndicate_id, amount, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                                        (r["tg_id"], p["syndicate_id"], credited, "pitch_short_deposit_pool", str(pitch["id"]), now),
                                    )
                new_status = "CLOSED_SHORT"
                winner_side = "SHORT"

            await db.execute(
                "UPDATE pitch_sessions SET status = ?, closed_at = COALESCE(closed_at, ?) WHERE id = ?",
                (new_status, now, pitch["id"]),
            )
            return {
                "pitch_id": pitch["id"],
                "return_deposit": return_deposit,
                "winner_side": winner_side,
                "deposit": deposit,
                "bonus_paid": bonus_paid,
                "royalty_paid": int(pitch["royalty_paid"]),
            }

    async def close_pitch(self, winner_side: Literal["LONG", "SHORT"]) -> dict[str, Any]:
        """Backward-compatible single-call close (stops trading and resolves deposit)."""
        if winner_side not in ("LONG", "SHORT"):
            raise ValueError("winner_side має бути LONG або SHORT")
        stop_res = await self.stop_pitch_trading()
        dep_res = await self.resolve_pitch_deposit(int(stop_res["pitch_id"]), return_deposit=(winner_side == "LONG"))
        return {
            "pitch_id": stop_res["pitch_id"],
            "winner_side": winner_side,
            "final_price": stop_res["final_price"],
            "settled": stop_res["settled"],
            "deposit": stop_res["deposit"],
            "player_summaries": stop_res["player_summaries"],
            "bonus_paid": dep_res["bonus_paid"],
        }


def current_wiggle(open_p: float, close_p: float, wick_scale: float) -> float:
    span = abs(close_p - open_p)
    base = max(open_p, close_p) * wick_scale
    return max(base * random.uniform(0.15, 0.7), span * random.uniform(0.05, 0.2))
