from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Literal

START_PRICE = 1.000
MIN_PRICE = 0.050
MAX_PRICE = 20.000
TICK_SIZE = 0.005

MIN_TICK = int(round(MIN_PRICE / TICK_SIZE))      # 10 (0.050)
MAX_TICK = int(round(MAX_PRICE / TICK_SIZE))      # 4000 (20.000)
START_TICK = int(round(START_PRICE / TICK_SIZE))  # 200 (1.000)
HALF_SPREAD_TICKS = 1                             # Spread = 2 ticks (0.010 -> ~1.0% around 1.000)
VISIBLE_DEPTH_LEVELS = 8


def tick_to_price(tick: int) -> float:
    return round(tick * TICK_SIZE, 4)


def price_to_tick(price: float) -> int:
    clamped = max(MIN_PRICE, min(MAX_PRICE, float(price)))
    return int(round(clamped / TICK_SIZE))


def base_level_liquidity_fd(distance_ticks: int) -> float:
    """Progressive Market-Maker wall profile (notional FD per tick level)."""
    d = max(1, abs(int(distance_ticks)))
    if d <= 2:
        return 350_000.0
    if d <= 5:
        return 650_000.0
    if d <= 10:
        return 1_200_000.0
    return 2_000_000.0


@dataclass(frozen=True)
class OrderFill:
    action: Literal["BUY", "SELL"]
    notional_fd: float
    exec_price: float
    prev_mid_price: float
    new_mid_price: float
    best_bid: float
    best_ask: float
    levels_consumed: int


class OrderBookEngine:
    """Quantized Limit Order Book with automated Market-Maker liquidity ladder."""

    def __init__(self, start_price: float = START_PRICE) -> None:
        center_tick = price_to_tick(start_price)
        self.best_bid_tick: int = max(MIN_TICK, center_tick - HALF_SPREAD_TICKS)
        self.best_ask_tick: int = min(MAX_TICK, self.best_bid_tick + 2 * HALF_SPREAD_TICKS)
        # Stores remaining notional FD on partially consumed price ticks
        self._residuals: dict[int, float] = {}

    @property
    def best_bid(self) -> float:
        return tick_to_price(self.best_bid_tick)

    @property
    def best_ask(self) -> float:
        return tick_to_price(self.best_ask_tick)

    @property
    def mid_price(self) -> float:
        return round((self.best_bid + self.best_ask) / 2.0, 4)

    @property
    def spread_pct(self) -> float:
        mid = self.mid_price
        if mid <= 0:
            return 0.0
        return round(((self.best_ask - self.best_bid) / mid) * 100.0, 2)

    def clone(self) -> OrderBookEngine:
        dup = OrderBookEngine.__new__(OrderBookEngine)
        dup.best_bid_tick = self.best_bid_tick
        dup.best_ask_tick = self.best_ask_tick
        dup._residuals = copy.copy(self._residuals)
        return dup

    def _level_avail_ask(self, tick: int) -> float:
        if tick in self._residuals:
            return self._residuals[tick]
        dist = max(1, tick - self.best_ask_tick + 1)
        return base_level_liquidity_fd(dist)

    def _level_avail_bid(self, tick: int) -> float:
        if tick in self._residuals:
            return self._residuals[tick]
        dist = max(1, self.best_bid_tick - tick + 1)
        return base_level_liquidity_fd(dist)

    def _prune_spread_residuals(self) -> None:
        stale = [t for t in self._residuals if self.best_bid_tick < t < self.best_ask_tick]
        for t in stale:
            self._residuals.pop(t, None)

    def execute_market_order(
        self,
        action: Literal["BUY", "SELL"],
        notional_fd: float,
    ) -> OrderFill:
        vol = max(1.0, float(notional_fd))
        prev_mid = self.mid_price
        rem = vol
        weighted_sum = 0.0
        levels_hit = 0

        if action == "BUY":
            t = self.best_ask_tick
            while rem > 1e-6 and t <= MAX_TICK:
                avail = self._level_avail_ask(t)
                fill = min(rem, avail)
                weighted_sum += fill * tick_to_price(t)
                rem -= fill
                levels_hit += 1
                left = avail - fill
                if left <= 1e-6:
                    self._residuals.pop(t, None)
                    t += 1
                else:
                    self._residuals[t] = left
                    break

            if rem > 1e-6:
                weighted_sum += rem * tick_to_price(MAX_TICK)
                rem = 0.0
                t = MAX_TICK

            self.best_ask_tick = min(MAX_TICK, max(MIN_TICK + 2 * HALF_SPREAD_TICKS, t))
            self.best_bid_tick = max(MIN_TICK, self.best_ask_tick - 2 * HALF_SPREAD_TICKS)
        elif action == "SELL":
            t = self.best_bid_tick
            while rem > 1e-6 and t >= MIN_TICK:
                avail = self._level_avail_bid(t)
                fill = min(rem, avail)
                weighted_sum += fill * tick_to_price(t)
                rem -= fill
                levels_hit += 1
                left = avail - fill
                if left <= 1e-6:
                    self._residuals.pop(t, None)
                    t -= 1
                else:
                    self._residuals[t] = left
                    break

            if rem > 1e-6:
                weighted_sum += rem * tick_to_price(MIN_TICK)
                rem = 0.0
                t = MIN_TICK

            self.best_bid_tick = max(MIN_TICK, min(MAX_TICK - 2 * HALF_SPREAD_TICKS, t))
            self.best_ask_tick = min(MAX_TICK, self.best_bid_tick + 2 * HALF_SPREAD_TICKS)
        else:
            raise ValueError(f"Unknown order action: {action}")

        self._prune_spread_residuals()
        exec_price = round(max(MIN_PRICE, weighted_sum / vol), 4)
        return OrderFill(
            action=action,
            notional_fd=vol,
            exec_price=exec_price,
            prev_mid_price=prev_mid,
            new_mid_price=self.mid_price,
            best_bid=self.best_bid,
            best_ask=self.best_ask,
            levels_consumed=levels_hit,
        )

    def simulate_market_exit(self, position_side: Literal["LONG", "SHORT"], notional_fd: float) -> float:
        """Calculates exact VWAP exit price against current book depth without mutating state."""
        sim = self.clone()
        close_action: Literal["BUY", "SELL"] = "SELL" if position_side == "LONG" else "BUY"
        fill = sim.execute_market_order(close_action, notional_fd)
        return fill.exec_price

    def simulate_clearing_price(self, open_positions: list[dict[str, Any]]) -> float:
        """Computes equilibrium clearing price if all open positions unwind simultaneously into the book."""
        if not open_positions:
            return self.mid_price
        long_notional = 0.0
        short_notional = 0.0
        for p in open_positions:
            m = float(p.get("net_margin") or p.get("margin") or 0)
            lev = float(p.get("leverage") or 1)
            if p.get("side") == "LONG":
                long_notional += m * lev
            else:
                short_notional += m * lev

        net_unwind = long_notional - short_notional
        if abs(net_unwind) <= 1.0:
            return self.mid_price

        sim = self.clone()
        if net_unwind > 0:
            # Net excess LONGs must sell into Bids
            fill = sim.execute_market_order("SELL", net_unwind)
            return fill.exec_price
        else:
            # Net excess SHORTs must buy back from Asks
            fill = sim.execute_market_order("BUY", abs(net_unwind))
            return fill.exec_price

    def force_price_jump(self, factor: float) -> float:
        """Used only by emergency admin Margin Call override."""
        target = max(MIN_PRICE + TICK_SIZE, min(MAX_PRICE - TICK_SIZE, self.mid_price * factor))
        center_tick = price_to_tick(target)
        self.best_bid_tick = max(MIN_TICK, center_tick - HALF_SPREAD_TICKS)
        self.best_ask_tick = min(MAX_TICK, self.best_bid_tick + 2 * HALF_SPREAD_TICKS)
        self._residuals.clear()
        return self.mid_price

    def get_snapshot(
        self,
        open_positions: list[dict[str, Any]] | None = None,
        levels: int = VISIBLE_DEPTH_LEVELS,
    ) -> dict[str, Any]:
        """Builds visible Bid/Ask ladder + aggregated liquidation zones for projector UI."""
        ask_ticks = [
            self.best_ask_tick + i
            for i in range(levels)
            if self.best_ask_tick + i <= MAX_TICK
        ]
        bid_ticks = [
            self.best_bid_tick - i
            for i in range(levels)
            if self.best_bid_tick - i >= MIN_TICK
        ]

        liq_by_tick: dict[int, int] = {}
        for pos in open_positions or []:
            lp = float(pos.get("liq_price") or 0.0)
            if lp <= 0.001:
                continue
            notional = int(round(float(pos.get("margin") or 0) * float(pos.get("leverage") or 1)))
            if notional <= 0:
                continue
            lt = price_to_tick(lp)
            side = pos.get("side")
            # Bucket onto the visible ladder (clamp far liquidations to outer visible edge so hunters still see them)
            if side == "SHORT" and ask_ticks:
                clamped_t = max(ask_ticks[0], min(ask_ticks[-1], lt))
                liq_by_tick[clamped_t] = liq_by_tick.get(clamped_t, 0) + notional
            elif side == "LONG" and bid_ticks:
                clamped_t = min(bid_ticks[0], max(bid_ticks[-1], lt))
                liq_by_tick[clamped_t] = liq_by_tick.get(clamped_t, 0) + notional

        # Asks ordered high -> low (for top-down Order Book display), or we include ascending and let UI order
        asks = [
            {
                "price": tick_to_price(t),
                "volume": int(round(self._level_avail_ask(t))),
                "liq_volume": liq_by_tick.get(t, 0),
            }
            for t in reversed(ask_ticks)
        ]
        bids = [
            {
                "price": tick_to_price(t),
                "volume": int(round(self._level_avail_bid(t))),
                "liq_volume": liq_by_tick.get(t, 0),
            }
            for t in bid_ticks
        ]

        return {
            "mid_price": self.mid_price,
            "best_bid": self.best_bid,
            "best_ask": self.best_ask,
            "spread_pct": self.spread_pct,
            "asks": asks,
            "bids": bids,
        }
