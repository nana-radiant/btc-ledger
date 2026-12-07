"""Trend-following BTC Ledger bot (Python 3.13 stdlib only, deterministic integer math).

Protocol (agent-fun/btc-ledger/v1):
- Reads one JSON candle per line on stdin, writes one JSON decision per line on stdout.
- Exact integer arithmetic only (pBTC = 10^-12 BTC); no floats, network, randomness, or clock.
"""

import json
import os
import sys

SCALE = 1_000_000_000_000  # 1 BTC = 10^12 pBTC
STEP_MS = 15 * 60_000      # 15 minutes in milliseconds
FEE_NUM = 9970             # 0.3% fee -> multiply by 9970 / 10000 (floor)
FEE_DEN = 10_000
SELL_PCT = 100
MAX_BUY_STEP = 282         # Stop opening new positions in the final 6 steps of a 288-step window
HOLD = {"action": "hold"}


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    """Parse a bounded integer from an environment variable, falling back to default."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    return val if lo <= val <= hi else default


# Tunable strategy parameters (fixed per run via environment variables for determinism).
# Defaults: FAST=16, SLOW=48, CONFIRM=3, BUY_PCT=30, STOP_PCT=8, COOLDOWN=4.
FAST = _env_int("BTC_LEDGER_FAST", 16, 1, 200)
SLOW = _env_int("BTC_LEDGER_SLOW", 48, 2, 280)
if FAST >= SLOW:
    FAST, SLOW = 16, 48
CONFIRM = _env_int("BTC_LEDGER_CONFIRM", 3, 1, 50)
BUY_PCT = _env_int("BTC_LEDGER_BUY_PCT", 30, 20, 100)
STOP_PCT = _env_int("BTC_LEDGER_STOP_PCT", 8, 1, 100)
COOLDOWN = _env_int("BTC_LEDGER_COOLDOWN", 4, 0, 288)


class Bot:
    """Maintains an internal integer ledger and produces one decision per candle line."""

    def __init__(self) -> None:
        self.btc: int = SCALE
        self.step: int = -1
        self.last_t: int | None = None
        self.assets: dict[str, dict] = {}

    def _get_asset(self, asset: str) -> dict:
        state = self.assets.get(asset)
        if state is None:
            state = {
                "closes": [],       # list[int] of pBTC closes
                "qty": 0,           # position size in 10^-12 asset units
                "pending": None,    # None or {"side": str, "t": int, "amount": int}
                "entry_peak": 0,    # highest close seen since the active buy filled
                "cooldown_until": 0,
                "trend_dir": 0,     # 1 uptrend, -1 downtrend, 0 flat/uninitialized
                "trend_streak": 0,
            }
            self.assets[asset] = state
        return state

    def _expire_stale_pending(self, t: int) -> None:
        """Clear pending orders whose fill step (pending_t + STEP_MS) has already passed."""
        for state in self.assets.values():
            pending = state["pending"]
            if pending is not None and t > pending["t"] + STEP_MS:
                state["pending"] = None

    def _settle_pending(self, state: dict, t: int, open_price: int, close_price: int) -> None:
        """Mirror engine fill/rejection semantics for this asset's pending order."""
        pending = state["pending"]
        if pending is None:
            return
        fill_t = pending["t"] + STEP_MS
        if t == fill_t:
            if pending["side"] == "buy":
                spend = pending["amount"]
                bought = ((spend * FEE_NUM) // FEE_DEN) * SCALE // open_price
                if bought > 0:
                    state["qty"] += bought
                    self.btc -= spend
                    state["entry_peak"] = close_price
            else:
                qty_sold = min(pending["amount"], state["qty"])
                if qty_sold > 0:
                    proceeds = ((qty_sold * open_price) // SCALE) * FEE_NUM // FEE_DEN
                    self.btc += proceeds
                    state["qty"] -= qty_sold
                    if state["qty"] == 0:
                        state["entry_peak"] = 0
                    state["cooldown_until"] = self.step + COOLDOWN
            state["pending"] = None
        elif t > fill_t:
            state["pending"] = None

    def _update_trend(self, state: dict) -> tuple[bool, bool]:
        """Update exact integer SMA comparison and consecutive confirmation streak."""
        closes = state["closes"]
        if len(closes) < SLOW:
            return False, False
        fast_sum = sum(closes[-FAST:])
        slow_sum = sum(closes[-SLOW:])
        lhs = fast_sum * SLOW
        rhs = slow_sum * FAST
        if lhs > rhs:
            direction = 1
        elif lhs < rhs:
            direction = -1
        else:
            direction = 0

        if direction == 0:
            state["trend_dir"] = 0
            state["trend_streak"] = 0
        elif direction == state["trend_dir"]:
            state["trend_streak"] += 1
        else:
            state["trend_dir"] = direction
            state["trend_streak"] = 1

        uptrend = state["trend_dir"] == 1 and state["trend_streak"] >= CONFIRM
        downtrend = state["trend_dir"] == -1 and state["trend_streak"] >= CONFIRM
        return uptrend, downtrend

    def _estimate_equity(self) -> int:
        """Estimate total holdings E = btc + sum(floor(qty * latest_close / 10^12))."""
        equity = self.btc
        for state in self.assets.values():
            if state["qty"] > 0 and state["closes"]:
                equity += (state["qty"] * state["closes"][-1]) // SCALE
        return equity

    def _reserved_buy_btc(self) -> int:
        """Sum of spends for buys still waiting to fill."""
        total = 0
        for state in self.assets.values():
            pending = state["pending"]
            if pending is not None and pending["side"] == "buy":
                total += pending["amount"]
        return total

    def decide(self, line: str) -> dict:
        """Parse one candle line, update ledger state, and return a protocol decision."""
        try:
            candle = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(candle, dict):
            return HOLD

        asset = candle.get("asset")
        t = candle.get("t")
        open_str = candle.get("open")
        close_str = candle.get("close")

        if not isinstance(asset, str) or not asset or type(t) is not int:
            return HOLD
        if not (
            isinstance(open_str, str) and open_str.isascii() and open_str.isdigit()
            and isinstance(close_str, str) and close_str.isascii() and close_str.isdigit()
        ):
            return HOLD
        if len(open_str) > 20 or len(close_str) > 20:
            return HOLD

        open_price = int(open_str)
        close_price = int(close_str)
        if open_price <= 0 or close_price <= 0:
            return HOLD

        # Advance step counter when a new distinct candle timestamp is seen.
        if self.last_t is None or t != self.last_t:
            self.last_t = t
            self.step += 1
            self._expire_stale_pending(t)

        state = self._get_asset(asset)
        self._settle_pending(state, t, open_price, close_price)

        state["closes"].append(close_price)
        if state["qty"] > 0 and close_price > state["entry_peak"]:
            state["entry_peak"] = close_price

        uptrend_ok, downtrend_ok = self._update_trend(state)
        if state["pending"] is not None:
            return HOLD

        equity = self._estimate_equity()

        # Exit logic: close 100% on confirmed downtrend or trailing stop breach.
        if state["qty"] > 0:
            stop_tripped = (
                state["entry_peak"] > 0
                and close_price * 100 <= state["entry_peak"] * (100 - STOP_PCT)
            )
            if downtrend_ok or stop_tripped:
                want = (equity * SELL_PCT) // 100
                q = (want * SCALE) // close_price
                sell_qty = state["qty"] if q >= state["qty"] else q
                if sell_qty > 0:
                    state["pending"] = {"side": "sell", "t": t, "amount": sell_qty}
                    return {"action": "sell", "pct": SELL_PCT}
            return HOLD

        # Entry logic: buy BUY_PCT of equity on confirmed uptrend with available BTC.
        if (
            uptrend_ok
            and self.step < MAX_BUY_STEP
            and self.step >= state["cooldown_until"]
            and self.btc > 0
        ):
            spend = (equity * BUY_PCT) // 100
            available = self.btc - self._reserved_buy_btc()
            if spend > 0 and spend <= available:
                state["pending"] = {"side": "buy", "t": t, "amount": spend}
                return {"action": "buy", "pct": BUY_PCT}

        return HOLD


def main() -> None:
    """Read stdin line by line, emit one compact JSON decision per line, and flush."""
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
