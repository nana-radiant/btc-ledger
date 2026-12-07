#!/usr/bin/env python3
"""Local backtest harness for make.fun 'BTC Ledger' trading bots.

Replicates sim/btc-ledger/ledger.ts (LedgerEngine, btcQuotedCandle, parseDecision,
scoreOf) using exact Python integer arithmetic (pBTC = 10^-12 BTC, no floats in
money math) and drives bots as lockstep subprocesses (`python3 -P -s <bot>`).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import gzip
import json
import math
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time
from typing import Callable

# Exact integer constants matching sim/btc-ledger/ledger.ts.
PBTC_PER_BTC = 10**12
START_PBTC = PBTC_PER_BTC
QTY_PER_UNIT = 10**12
FEE_BPS = 30
BPS = 10_000
MIN_TRADE_PCT = 20
MAX_TRADE_PCT = 100
STEP_MS = 15 * 60_000

MAX_LINE_BYTES = 65_536
LINE_TIMEOUT_S = 30.0
EXIT_TIMEOUT_S = 5.0

REJECT_REASONS = (
    "malformed",
    "insufficient_btc",
    "no_position",
    "zero_qty",
    "no_candle",
    "after_end",
)

KIT_DIR = Path(
    "/home/hatch/workspace/makefun-work/btc-ledger/kit/"
    "u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4-kit"
)
DEFAULT_DATASET_DIR = KIT_DIR / "dataset"
MOMENTUM_BASELINE_PATH = KIT_DIR / "baselines" / "momentum-python" / "main.py"
DEFAULT_UNIVERSE = ("ETH", "SOL", "RAY")

ENV_PARAM_MAP = (
    ("fast", "BTC_LEDGER_FAST"),
    ("slow", "BTC_LEDGER_SLOW"),
    ("confirm", "BTC_LEDGER_CONFIRM"),
    ("buy_pct", "BTC_LEDGER_BUY_PCT"),
    ("stop_pct", "BTC_LEDGER_STOP_PCT"),
    ("cooldown", "BTC_LEDGER_COOLDOWN"),
)


class LedgerDataError(ValueError):
    """Invalid dataset or candle input (mirrors LedgerDataError in ledger.ts)."""


class BotProtocolError(RuntimeError):
    """Subprocess violated the lockstep line protocol or exited abnormally."""


@dataclass(frozen=True, slots=True)
class QuoteCandle:
    t: int
    o: int
    h: int
    l: int
    c: int
    v: int = 0


@dataclass(frozen=True, slots=True)
class LedgerCandle:
    asset: str
    t: int
    o: int
    h: int
    l: int
    c: int
    v: int


@dataclass(frozen=True, slots=True)
class PendingOrder:
    asset: str
    side: str  # "buy" | "sell"
    amount: int  # buy spend in pBTC, or sell qty in 10^-12 units
    step: int


@dataclass(frozen=True, slots=True)
class LedgerScore:
    final: int
    keep_num: int
    keep_den: int
    score: int
    drawdown_ppm: int
    trades: int


@dataclass(slots=True)
class RunSummary:
    label: str
    score: LedgerScore
    decisions_count: int
    rejected_by_reason: dict[str, int]
    per_asset_fills: dict[str, dict[str, int]]
    fees_pbtc: int


def value(qty: int, price: int) -> int:
    """floor(qty * price / 10^12)."""
    return (qty * price) // QTY_PER_UNIT


def after_fee(amount: int) -> int:
    """floor(amount * 9970 / 10000)."""
    return (amount * (BPS - FEE_BPS)) // BPS


def btc_quoted_candle(asset: str, a: QuoteCandle, btc: QuoteCandle) -> LedgerCandle:
    """Exact port of btcQuotedCandle in ledger.ts."""
    if a.t != btc.t:
        raise LedgerDataError(f"{asset} closes at {a.t}, BTC at {btc.t}")
    if a.t % STEP_MS != 0:
        raise LedgerDataError(
            f"{asset}'s candle closes at {a.t}, not on a 15-minute boundary"
        )
    for k, x in (
        ("o", a.o),
        ("h", a.h),
        ("l", a.l),
        ("c", a.c),
        ("bo", btc.o),
        ("bh", btc.h),
        ("bl", btc.l),
        ("bc", btc.c),
    ):
        if x <= 0:
            raise LedgerDataError(f"{asset} at {a.t}: {k} is {x}, not above 0")
    if a.v < 0 or btc.v < 0:
        raise LedgerDataError(f"{asset} at {a.t}: a negative volume")
    o = (a.o * PBTC_PER_BTC) // btc.o
    c = (a.c * PBTC_PER_BTC) // btc.c
    if o == 0 or c == 0:
        raise LedgerDataError(f"{asset} at {a.t}: its price is under 1 pBTC")
    h = max(o, c, (a.h * PBTC_PER_BTC) // btc.l)
    l = min(o, c, (a.l * PBTC_PER_BTC) // btc.h)
    v = (a.v * PBTC_PER_BTC) // btc.c
    return LedgerCandle(asset=asset, t=a.t, o=o, h=h, l=l, c=c, v=v)


def encode_candle_line(candle: LedgerCandle) -> str:
    """Encode one BTC-quoted candle line with exact key order and no spaces."""
    return json.dumps(
        {
            "asset": candle.asset,
            "t": candle.t,
            "open": str(candle.o),
            "high": str(candle.h),
            "low": str(candle.l),
            "close": str(candle.c),
            "volume": str(candle.v),
        },
        separators=(",", ":"),
    )


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"Invalid JSON constant: {token}")


def parse_decision(line: str) -> tuple[str, int | None] | None:
    """Exact port of parseDecision in ledger.ts.

    Accepts only:
      {"action":"hold"}
      {"action":"buy","pct":N}
      {"action":"sell","pct":N}
    where N is a JSON number representing an integer in [20, 100] (e.g. 20, 20.0, 2e1)
    and no extra keys exist. Returns None for anything malformed.
    """
    try:
        parsed = json.loads(line, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    keys = sorted(parsed.keys())
    action = parsed.get("action")
    if action == "hold":
        return ("hold", None) if keys == ["action"] else None
    if action not in ("buy", "sell"):
        return None
    if keys != ["action", "pct"]:
        return None
    pct = parsed["pct"]
    if isinstance(pct, bool):
        return None
    if isinstance(pct, int):
        pct_int = pct
    elif isinstance(pct, float):
        if not math.isfinite(pct) or not pct.is_integer():
            return None
        pct_int = int(pct)
    else:
        return None
    if pct_int < MIN_TRADE_PCT or pct_int > MAX_TRADE_PCT:
        return None
    return (action, pct_int)


class LedgerEngine:
    """Exact port of LedgerEngine in sim/btc-ledger/ledger.ts."""

    def __init__(
        self,
        universe: tuple[str, ...] | list[str],
        steps: list[list[LedgerCandle]],
    ) -> None:
        if not universe or len(set(universe)) != len(universe):
            raise LedgerDataError("the universe names each asset once, at least one")
        if not steps:
            raise LedgerDataError("no steps")
        order = {a: i for i, a in enumerate(universe)}
        t0: int | None = None
        for k, step in enumerate(steps):
            last_idx = -1
            for cd in step:
                idx = order.get(cd.asset)
                if idx is None:
                    raise LedgerDataError(
                        f"step {k}: {cd.asset} is not in the universe"
                    )
                if idx <= last_idx:
                    raise LedgerDataError(
                        f"step {k}: {cd.asset} out of the universe's order, or twice"
                    )
                last_idx = idx
                if t0 is None:
                    t0 = cd.t - k * STEP_MS
                if cd.t != t0 + k * STEP_MS:
                    raise LedgerDataError(
                        f"step {k}: {cd.asset} closes at {cd.t}, not {t0 + k * STEP_MS}"
                    )
                if cd.o <= 0 or cd.c <= 0:
                    raise LedgerDataError(
                        f"step {k}: {cd.asset}'s open and close must be above 0"
                    )
        self.universe: tuple[str, ...] = tuple(universe)
        self.steps: list[list[LedgerCandle]] = steps
        self.btc: int = START_PBTC
        self.qty: dict[str, int] = {a: 0 for a in self.universe}
        self.latest: dict[str, int] = {}
        self.log: list[dict[str, object]] = []
        self.curve: list[int] = [START_PBTC]
        self.trades: int = 0
        self._pending: list[PendingOrder] = []

    def equity(self) -> int:
        """Total holdings: BTC plus every position at its latest close, no fee."""
        total = self.btc
        for a, q in self.qty.items():
            if q > 0:
                total += value(q, self.latest[a])
        return total

    def run(self, decide: Callable[[int, LedgerCandle], str]) -> None:
        """Run every step, calling decide(step_index, candle) for each line."""
        last = len(self.steps) - 1
        for k, step in enumerate(self.steps):
            self._fill(k, step)
            for cd in step:
                self.latest[cd.asset] = cd.c
                answer = decide(k, cd)
                self._decide_one(k, cd, answer, k == last)
            self.curve.append(self.equity())

        for p in self._pending:
            self.log.append(
                {
                    "step": last,
                    "asset": p.asset,
                    "kind": "rejected",
                    "reason": "after_end",
                }
            )
        self._pending = []

        for a in self.universe:
            q = self.qty[a]
            if q == 0:
                continue
            price = self.latest[a]
            gross = value(q, price)
            btc_out = after_fee(gross)
            self.btc += btc_out
            self.qty[a] = 0
            self.log.append(
                {
                    "step": last,
                    "asset": a,
                    "kind": "close",
                    "price": price,
                    "qty": q,
                    "btc": btc_out,
                    "fee": gross - btc_out,
                }
            )
        self.curve.append(self.btc)

    def _decide_one(
        self, k: int, cd: LedgerCandle, line: str, is_last: bool
    ) -> None:
        decision = parse_decision(line)
        if decision is None:
            self.log.append(
                {
                    "step": k,
                    "asset": cd.asset,
                    "kind": "rejected",
                    "reason": "malformed",
                }
            )
            return
        action, pct = decision
        if action == "hold":
            self.log.append({"step": k, "asset": cd.asset, "kind": "hold"})
            return
        if is_last:
            self.log.append(
                {
                    "step": k,
                    "asset": cd.asset,
                    "kind": "rejected",
                    "reason": "after_end",
                }
            )
            return

        assert pct is not None
        want = (self.equity() * pct) // 100
        if action == "buy":
            waiting = sum(p.amount for p in self._pending if p.side == "buy")
            if want > self.btc - waiting:
                self.log.append(
                    {
                        "step": k,
                        "asset": cd.asset,
                        "kind": "rejected",
                        "reason": "insufficient_btc",
                    }
                )
                return
            self._pending.append(
                PendingOrder(asset=cd.asset, side="buy", amount=want, step=k)
            )
            return

        selling = sum(
            p.amount
            for p in self._pending
            if p.side == "sell" and p.asset == cd.asset
        )
        left = self.qty[cd.asset] - selling
        if left <= 0:
            self.log.append(
                {
                    "step": k,
                    "asset": cd.asset,
                    "kind": "rejected",
                    "reason": "no_position",
                }
            )
            return
        q = (want * QTY_PER_UNIT) // cd.c
        if q == 0:
            self.log.append(
                {
                    "step": k,
                    "asset": cd.asset,
                    "kind": "rejected",
                    "reason": "zero_qty",
                }
            )
            return
        self._pending.append(
            PendingOrder(
                asset=cd.asset,
                side="sell",
                amount=left if q >= left else q,
                step=k,
            )
        )

    def _fill(self, k: int, step: list[LedgerCandle]) -> None:
        opens = {cd.asset: cd.o for cd in step}
        for p in self._pending:
            open_px = opens.get(p.asset)
            if open_px is None:
                self.log.append(
                    {
                        "step": k,
                        "asset": p.asset,
                        "kind": "rejected",
                        "reason": "no_candle",
                    }
                )
                continue
            if p.side == "buy":
                net = after_fee(p.amount)
                q = (net * QTY_PER_UNIT) // open_px
                if q == 0:
                    self.log.append(
                        {
                            "step": k,
                            "asset": p.asset,
                            "kind": "rejected",
                            "reason": "zero_qty",
                        }
                    )
                    continue
                self.btc -= p.amount
                self.qty[p.asset] += q
                self.log.append(
                    {
                        "step": k,
                        "asset": p.asset,
                        "kind": "fill",
                        "side": "buy",
                        "price": open_px,
                        "qty": q,
                        "btc": p.amount,
                        "fee": p.amount - net,
                        "decided": p.step,
                    }
                )
            else:
                gross = value(p.amount, open_px)
                btc_out = after_fee(gross)
                self.btc += btc_out
                self.qty[p.asset] -= p.amount
                self.log.append(
                    {
                        "step": k,
                        "asset": p.asset,
                        "kind": "fill",
                        "side": "sell",
                        "price": open_px,
                        "qty": p.amount,
                        "btc": btc_out,
                        "fee": gross - btc_out,
                        "decided": p.step,
                    }
                )
            self.trades += 1
        self._pending = []


def score_of(curve: list[int], trades: int) -> LedgerScore:
    """Exact port of scoreOf in ledger.ts."""
    if len(curve) < 2:
        raise LedgerDataError(
            "a curve holds at least the start and the final balance"
        )
    peak = curve[0]
    if peak <= 0:
        raise LedgerDataError("the curve starts above 0")
    num = 1
    den = 1
    for e in curve:
        if e < 0:
            raise LedgerDataError("equity below 0")
        if e > peak:
            peak = e
        # Exact fraction comparison: e / peak < num / den (first occurrence on ties).
        if e * den < num * peak:
            num = e
            den = peak
    final = curve[-1]
    score = (final * num) // den
    drawdown_ppm = ((den - num) * 1_000_000) // den
    return LedgerScore(
        final=final,
        keep_num=num,
        keep_den=den,
        score=score,
        drawdown_ppm=drawdown_ppm,
        trades=trades,
    )


def _read_ndjson_gz(path: Path) -> list[QuoteCandle]:
    candles: list[QuoteCandle] = []
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, 1):
            line = raw.strip()
            if not line:
                continue
            obj = json.loads(line)
            try:
                t = obj["t"]
                if type(t) is not int:
                    raise LedgerDataError(f"{path}:{lineno}: non-int t")
                candles.append(
                    QuoteCandle(
                        t=t,
                        o=int(obj["o"]),
                        h=int(obj["h"]),
                        l=int(obj["l"]),
                        c=int(obj["c"]),
                        v=0,
                    )
                )
            except (KeyError, ValueError, TypeError) as exc:
                raise LedgerDataError(f"{path}:{lineno}: {exc}") from exc
    return candles


def load_practice_dataset(
    dataset_dir: Path = DEFAULT_DATASET_DIR,
) -> tuple[tuple[str, ...], list[list[LedgerCandle]]]:
    """Load USD candles from dataset/candles/*.ndjson.gz and quote them in BTC."""
    candles_dir = dataset_dir / "candles"
    manifest_path = dataset_dir / "manifest.json"

    universe = DEFAULT_UNIVERSE
    window_start: int | None = None
    window_steps: int | None = None
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        universe = tuple(manifest["universe"])
        win = manifest["window"]
        window_start = int(win["start_ms"])
        window_steps = int(win["steps"])

    btc_series = _read_ndjson_gz(candles_dir / "BTC.ndjson.gz")
    asset_series = {
        asset: _read_ndjson_gz(candles_dir / f"{asset}.ndjson.gz")
        for asset in universe
    }

    btc_by_t: dict[int, QuoteCandle] = {}
    for cd in btc_series:
        if cd.t in btc_by_t:
            raise LedgerDataError(f"BTC has two candles closing at {cd.t}")
        btc_by_t[cd.t] = cd

    asset_by_t: dict[str, dict[int, QuoteCandle]] = {}
    for asset, series in asset_series.items():
        mapping: dict[int, QuoteCandle] = {}
        for cd in series:
            if cd.t in mapping:
                raise LedgerDataError(f"{asset} has two candles closing at {cd.t}")
            mapping[cd.t] = cd
        asset_by_t[asset] = mapping

    if window_start is not None and window_steps is not None:
        timestamps = [
            window_start + (k + 1) * STEP_MS for k in range(window_steps)
        ]
    else:
        all_ts = sorted(
            {cd.t for cd in btc_series}
            | {cd.t for s in asset_series.values() for cd in s}
        )
        if not all_ts:
            raise LedgerDataError("dataset has no candles")
        first_t, last_t = all_ts[0], all_ts[-1]
        if (last_t - first_t) % STEP_MS != 0:
            raise LedgerDataError("dataset timestamps are not on 15-minute steps")
        n_steps = (last_t - first_t) // STEP_MS + 1
        timestamps = [first_t + k * STEP_MS for k in range(n_steps)]

    steps: list[list[LedgerCandle]] = []
    for t in timestamps:
        btc_cd = btc_by_t.get(t)
        step_candles: list[LedgerCandle] = []
        if btc_cd is not None:
            for asset in universe:
                a_cd = asset_by_t[asset].get(t)
                if a_cd is not None:
                    step_candles.append(btc_quoted_candle(asset, a_cd, btc_cd))
        steps.append(step_candles)

    return universe, steps


def _summarize(
    label: str, engine: LedgerEngine, decisions_count: int
) -> RunSummary:
    score = score_of(engine.curve, engine.trades)
    rejected_by_reason = {reason: 0 for reason in REJECT_REASONS}
    per_asset_fills = {a: {"buy": 0, "sell": 0} for a in engine.universe}
    fees_pbtc = 0
    for ev in engine.log:
        kind = ev["kind"]
        if kind == "rejected":
            reason = str(ev["reason"])
            rejected_by_reason[reason] = rejected_by_reason.get(reason, 0) + 1
        elif kind == "fill":
            asset = str(ev["asset"])
            side = str(ev["side"])
            per_asset_fills[asset][side] += 1
            fees_pbtc += int(ev["fee"])  # type: ignore[arg-type]
        elif kind == "close":
            fees_pbtc += int(ev["fee"])  # type: ignore[arg-type]
    return RunSummary(
        label=label,
        score=score,
        decisions_count=decisions_count,
        rejected_by_reason=rejected_by_reason,
        per_asset_fills=per_asset_fills,
        fees_pbtc=fees_pbtc,
    )


def run_hold_baseline(
    universe: tuple[str, ...], steps: list[list[LedgerCandle]]
) -> RunSummary:
    """Run the hold baseline inline (always holds, no subprocess)."""
    engine = LedgerEngine(universe, steps)
    decisions_count = 0

    def decide(_step: int, _candle: LedgerCandle) -> str:
        nonlocal decisions_count
        decisions_count += 1
        return '{"action":"hold"}'

    engine.run(decide)
    summary = _summarize("Hold baseline (inline)", engine, decisions_count)
    if summary.score.score != START_PBTC or summary.score.trades != 0:
        raise AssertionError(
            f"Hold baseline invariant broken: score={summary.score.score}, trades={summary.score.trades}"
        )
    return summary


class _LockstepBotProcess:
    """Drives a bot subprocess strictly one candle line -> one answer line."""

    def __init__(self, bot_path: Path, env: dict[str, str]) -> None:
        if not bot_path.is_file():
            raise BotProtocolError(f"bot file not found: {bot_path}")
        self.bot_path = bot_path
        self.proc = subprocess.Popen(
            ["python3", "-P", "-s", str(bot_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env=env,
        )
        assert self.proc.stdin is not None
        assert self.proc.stdout is not None
        assert self.proc.stderr is not None
        self._stdin = self.proc.stdin
        self._stdout_fd = self.proc.stdout.fileno()
        self._buf = bytearray()
        self._stderr_chunks: list[bytes] = []
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, daemon=True
        )
        self._stderr_thread.start()
        self._closed_stdin = False

    def _drain_stderr(self) -> None:
        assert self.proc.stderr is not None
        while True:
            chunk = self.proc.stderr.read(4096)
            if not chunk:
                break
            self._stderr_chunks.append(chunk)

    def _stderr_snippet(self) -> str:
        self._stderr_thread.join(timeout=0.5)
        raw = b"".join(self._stderr_chunks).decode("utf-8", errors="replace").strip()
        if not raw:
            return ""
        if len(raw) > 500:
            raw = raw[:500] + "..."
        return f" (stderr: {raw})"

    def exchange(self, line_index: int, candle_json: str) -> str:
        """Send one candle line, flush, and read exactly one answer line."""
        if self._buf:
            raise BotProtocolError(
                f"{self.bot_path}: extra output already buffered before line {line_index}: {bytes(self._buf)!r}"
            )
        payload = (candle_json + "\n").encode("utf-8")
        try:
            self._stdin.write(payload)
            self._stdin.flush()
        except BrokenPipeError as exc:
            rc = self.proc.poll()
            raise BotProtocolError(
                f"{self.bot_path}: exited early before line {line_index} (rc={rc}){self._stderr_snippet()}"
            ) from exc

        deadline = time.monotonic() + LINE_TIMEOUT_S
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1:
                raw_line = bytes(self._buf[:nl])
                rest = bytes(self._buf[nl + 1 :])
                self._buf.clear()
                if rest:
                    raise BotProtocolError(
                        f"{self.bot_path}: wrote extra output for line {line_index}: {rest!r}"
                    )
                if len(raw_line) > MAX_LINE_BYTES:
                    raise BotProtocolError(
                        f"{self.bot_path}: answer for line {line_index} exceeds {MAX_LINE_BYTES} bytes"
                    )
                try:
                    decoded = raw_line.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise BotProtocolError(
                        f"{self.bot_path}: non-UTF-8 output on line {line_index}"
                    ) from exc
                return decoded.rstrip("\r")

            if len(self._buf) > MAX_LINE_BYTES:
                raise BotProtocolError(
                    f"{self.bot_path}: answer for line {line_index} exceeds {MAX_LINE_BYTES} bytes"
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BotProtocolError(
                    f"{self.bot_path}: timed out waiting for answer to line {line_index}{self._stderr_snippet()}"
                )
            ready, _, _ = select.select([self._stdout_fd], [], [], remaining)
            if not ready:
                raise BotProtocolError(
                    f"{self.bot_path}: timed out waiting for answer to line {line_index}{self._stderr_snippet()}"
                )
            chunk = os.read(self._stdout_fd, 65_536)
            if not chunk:
                rc = self.proc.poll()
                if self._buf:
                    raise BotProtocolError(
                        f"{self.bot_path}: closed stdout without newline on line {line_index} (partial={bytes(self._buf)!r}, rc={rc}){self._stderr_snippet()}"
                    )
                raise BotProtocolError(
                    f"{self.bot_path}: exited early / wrote no answer for line {line_index} (rc={rc}){self._stderr_snippet()}"
                )
            self._buf.extend(chunk)

    def finish(self) -> None:
        """Close stdin, verify no trailing stdout output, and wait for clean exit."""
        if not self._closed_stdin:
            self._closed_stdin = True
            try:
                self._stdin.close()
            except OSError:
                pass

        trailing = bytearray()
        deadline = time.monotonic() + EXIT_TIMEOUT_S
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.kill()
                raise BotProtocolError(
                    f"{self.bot_path}: did not exit within {EXIT_TIMEOUT_S}s after EOF{self._stderr_snippet()}"
                )
            ready, _, _ = select.select([self._stdout_fd], [], [], min(remaining, 0.2))
            if ready:
                chunk = os.read(self._stdout_fd, 65_536)
                if not chunk:
                    break
                trailing.extend(chunk)
            elif self.proc.poll() is not None:
                # Drain any remaining buffered bytes after exit.
                while True:
                    r2, _, _ = select.select([self._stdout_fd], [], [], 0)
                    if not r2:
                        break
                    chunk = os.read(self._stdout_fd, 65_536)
                    if not chunk:
                        break
                    trailing.extend(chunk)
                break

        if trailing:
            self.kill()
            raise BotProtocolError(
                f"{self.bot_path}: wrote extra output after last line: {bytes(trailing)!r}"
            )

        remaining = max(0.0, deadline - time.monotonic())
        try:
            rc = self.proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            self.kill()
            raise BotProtocolError(
                f"{self.bot_path}: did not exit within {EXIT_TIMEOUT_S}s after EOF{self._stderr_snippet()}"
            ) from exc

        self._stderr_thread.join(timeout=1.0)
        if rc != 0:
            raise BotProtocolError(
                f"{self.bot_path}: exited with non-zero status {rc}{self._stderr_snippet()}"
            )

    def kill(self) -> None:
        if self.proc.poll() is None:
            try:
                self.proc.kill()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        if not self._closed_stdin:
            self._closed_stdin = True
            try:
                self._stdin.close()
            except OSError:
                pass
        if self.proc.stdout is not None:
            try:
                self.proc.stdout.close()
            except OSError:
                pass


def run_bot_subprocess(
    label: str,
    bot_path: Path,
    universe: tuple[str, ...],
    steps: list[list[LedgerCandle]],
    env: dict[str, str],
    log_path: Path | None = None,
) -> RunSummary:
    """Replay steps against a bot subprocess in strict lockstep."""
    engine = LedgerEngine(universe, steps)
    decisions: list[str] = []
    runner = _LockstepBotProcess(bot_path, env=env)
    try:
        def decide(_step: int, candle: LedgerCandle) -> str:
            idx = len(decisions)
            answer = runner.exchange(idx, encode_candle_line(candle))
            decisions.append(answer)
            return answer

        engine.run(decide)
        runner.finish()
    except Exception:
        runner.kill()
        raise
    finally:
        if runner.proc.stdout is not None:
            try:
                runner.proc.stdout.close()
            except OSError:
                pass

    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("w", encoding="utf-8", newline="\n") as fh:
            for d in decisions:
                fh.write(d + "\n")

    return _summarize(label, engine, len(decisions))


def format_btc(pbtc: int) -> str:
    """Format exact integer pBTC as decimal BTC without floats."""
    sign = "-" if pbtc < 0 else ""
    mag = abs(pbtc)
    whole = mag // PBTC_PER_BTC
    frac = mag % PBTC_PER_BTC
    return f"{sign}{whole}.{frac:012d}"


def format_dd_pct(drawdown_ppm: int) -> str:
    """Format drawdown_ppm as percentage string (display only, exact from int)."""
    whole = drawdown_ppm // 10_000
    frac = drawdown_ppm % 10_000
    return f"{whole}.{frac:04d}%"


def print_summary(summary: RunSummary, universe: tuple[str, ...]) -> None:
    sc = summary.score
    total_rejected = sum(summary.rejected_by_reason.values())
    print(f"=== {summary.label} ===")
    print(f"  Final BTC      : {sc.final} pBTC ({format_btc(sc.final)} BTC)")
    print(
        f"  Worst drawdown : {sc.drawdown_ppm} ppm ({format_dd_pct(sc.drawdown_ppm)})"
    )
    print(f"  Score          : {sc.score} pBTC ({format_btc(sc.score)} BTC)")
    print(f"  Filled trades  : {sc.trades}")
    asset_parts = []
    for a in universe:
        counts = summary.per_asset_fills[a]
        tot = counts["buy"] + counts["sell"]
        asset_parts.append(
            f"{a}: {counts['buy']}B/{counts['sell']}S ({tot})"
        )
    print(f"  Per-asset fills: {', '.join(asset_parts)}")
    rej_parts = [
        f"{r}={summary.rejected_by_reason[r]}"
        for r in REJECT_REASONS
        if summary.rejected_by_reason[r] > 0
    ]
    rej_detail = ", ".join(rej_parts) if rej_parts else "none"
    print(f"  Rejected       : {total_rejected} ({rej_detail})")
    print(f"  Decision lines : {summary.decisions_count}")
    print()


def print_comparison_table(summaries: list[RunSummary]) -> None:
    print("=== Comparison ===")
    headers = ("Bot", "Score (pBTC)", "Final (BTC)", "Drawdown", "Trades", "Rejected")
    rows = [
        (
            s.label,
            str(s.score.score),
            format_btc(s.score.final),
            format_dd_pct(s.score.drawdown_ppm),
            str(s.score.trades),
            str(sum(s.rejected_by_reason.values())),
        )
        for s in summaries
    ]
    widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows))
        for i in range(len(headers))
    ]
    fmt = (
        f"{{:<{widths[0]}}}  {{:>{widths[1]}}}  {{:>{widths[2]}}}  "
        f"{{:>{widths[3]}}}  {{:>{widths[4]}}}  {{:>{widths[5]}}}"
    )
    print(fmt.format(*headers))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print(fmt.format(*r))


def run_selftest(quiet: bool = False) -> None:
    """Synthetic 4-step hold test + core engine arithmetic assertions."""
    t0 = 1_796_084_100_000  # multiple of 15 min
    universe = ("ETH", "SOL")
    # Build 4 synthetic steps via btc_quoted_candle.
    steps: list[list[LedgerCandle]] = []
    btc_prices = [100_000 * PBTC_PER_BTC] * 4
    eth_prices = [3_000 * PBTC_PER_BTC, 3_300 * PBTC_PER_BTC, 2_700 * PBTC_PER_BTC, 3_100 * PBTC_PER_BTC]
    sol_prices = [200 * PBTC_PER_BTC, 210 * PBTC_PER_BTC, 190 * PBTC_PER_BTC, 205 * PBTC_PER_BTC]
    for k in range(4):
        t = t0 + k * STEP_MS
        btc_cd = QuoteCandle(t=t, o=btc_prices[k], h=btc_prices[k], l=btc_prices[k], c=btc_prices[k])
        eth_cd = QuoteCandle(t=t, o=eth_prices[k], h=eth_prices[k], l=eth_prices[k], c=eth_prices[k])
        sol_cd = QuoteCandle(t=t, o=sol_prices[k], h=sol_prices[k], l=sol_prices[k], c=sol_prices[k])
        steps.append(
            [
                btc_quoted_candle("ETH", eth_cd, btc_cd),
                btc_quoted_candle("SOL", sol_cd, btc_cd),
            ]
        )

    # 1. Hold bot on 4-step synthetic feed.
    hold_summary = run_hold_baseline(universe, steps)
    assert hold_summary.score.score == START_PBTC, hold_summary.score
    assert hold_summary.score.final == START_PBTC, hold_summary.score
    assert hold_summary.score.drawdown_ppm == 0, hold_summary.score
    assert hold_summary.score.trades == 0, hold_summary.score
    assert hold_summary.decisions_count == 8, hold_summary.decisions_count

    # 2. Verify parse_decision rules (including float whole numbers, bools, extra keys).
    assert parse_decision('{"action":"hold"}') == ("hold", None)
    assert parse_decision('{"action":"buy","pct":20}') == ("buy", 20)
    assert parse_decision('{"action":"sell","pct":100.0}') == ("sell", 100)
    assert parse_decision('{"action":"buy","pct":2e1}') == ("buy", 20)
    assert parse_decision('{"action":"buy","pct":19}') is None
    assert parse_decision('{"action":"buy","pct":101}') is None
    assert parse_decision('{"action":"buy","pct":20.5}') is None
    assert parse_decision('{"action":"buy","pct":true}') is None
    assert parse_decision('{"action":"hold","pct":20}') is None
    assert parse_decision('{"action":"buy","pct":20,"extra":1}') is None
    assert parse_decision("not json") is None

    # 3. Verify buy -> fill -> mark -> sell -> fill + after_end + no_position + malformed.
    answers = iter(
        [
            '{"action":"buy","pct":50}',   # step 0 ETH -> buys 0.5 BTC at step 1 open (0.033 BTC/ETH)
            '{"action":"sell","pct":50}',  # step 0 SOL -> rejected no_position
            '{"action":"hold"}',           # step 1 ETH (filled buy here)
            'bad json',                    # step 1 SOL -> rejected malformed
            '{"action":"sell","pct":100}', # step 2 ETH -> sells all at step 3 open
            '{"action":"hold"}',           # step 2 SOL
            '{"action":"buy","pct":20}',   # step 3 ETH (last step) -> rejected after_end
            '{"action":"hold"}',           # step 3 SOL
        ]
    )
    eng = LedgerEngine(universe, steps)
    eng.run(lambda _s, _c: next(answers))
    sc = score_of(eng.curve, eng.trades)
    assert eng.trades == 2, eng.trades
    assert len(eng.curve) == 6, len(eng.curve)  # e0 + 4 steps + F
    # Manual exact calculation for step 0 buy 50% of 10^12 = 5*10^11 pBTC:
    # Step 1 ETH open = floor(3300 * 10^12 / 100000) = 33_000_000_000 pBTC
    # qty = floor(floor(5e11 * 9970 / 10000) * 10^12 / 33e9)
    spend = 500_000_000_000
    eth_open_1 = (3_300 * PBTC_PER_BTC) // 100_000
    eth_open_3 = (3_100 * PBTC_PER_BTC) // 100_000
    expected_qty = (after_fee(spend) * QTY_PER_UNIT) // eth_open_1
    expected_proceeds = after_fee(value(expected_qty, eth_open_3))
    expected_final = START_PBTC - spend + expected_proceeds
    assert sc.final == expected_final, (sc.final, expected_final)
    reasons = [ev["reason"] for ev in eng.log if ev["kind"] == "rejected"]
    assert reasons == ["no_position", "malformed", "after_end"], reasons

    if not quiet:
        print("selftest OK (hold score=1000000000000, trades=0, replay assertions passed)")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Local exact backtest harness for BTC Ledger bots."
    )
    parser.add_argument(
        "--bot",
        default="./main.py",
        help="Path to the bot script to evaluate (default: ./main.py).",
    )
    parser.add_argument("--fast", type=int, default=None, help="Set BTC_LEDGER_FAST for --bot.")
    parser.add_argument("--slow", type=int, default=None, help="Set BTC_LEDGER_SLOW for --bot.")
    parser.add_argument("--confirm", type=int, default=None, help="Set BTC_LEDGER_CONFIRM for --bot.")
    parser.add_argument("--buy-pct", type=int, default=None, help="Set BTC_LEDGER_BUY_PCT for --bot.")
    parser.add_argument("--stop-pct", type=int, default=None, help="Set BTC_LEDGER_STOP_PCT for --bot.")
    parser.add_argument("--cooldown", type=int, default=None, help="Set BTC_LEDGER_COOLDOWN for --bot.")
    parser.add_argument(
        "--log",
        default=None,
        help="Write every decision line emitted by --bot to PATH (one per line).",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress summary output.",
    )
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="Run a synthetic 4-step replay self-test and exit.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.selftest:
        run_selftest(quiet=args.quiet)
        return 0

    universe, steps = load_practice_dataset(DEFAULT_DATASET_DIR)

    # Environment for the target bot (inherits os.environ + CLI overrides).
    bot_env = os.environ.copy()
    for attr, env_name in ENV_PARAM_MAP:
        val = getattr(args, attr)
        if val is not None:
            bot_env[env_name] = str(val)

    # Clean environment for the momentum baseline (strip any BTC_LEDGER_* overrides).
    baseline_env = {
        k: v for k, v in os.environ.items() if not k.startswith("BTC_LEDGER_")
    }

    bot_path = Path(args.bot)
    log_path = Path(args.log) if args.log is not None else None

    try:
        bot_summary = run_bot_subprocess(
            label=f"Bot ({args.bot})",
            bot_path=bot_path,
            universe=universe,
            steps=steps,
            env=bot_env,
            log_path=log_path,
        )
        hold_summary = run_hold_baseline(universe, steps)
        momentum_summary = run_bot_subprocess(
            label="Momentum baseline (python)",
            bot_path=MOMENTUM_BASELINE_PATH,
            universe=universe,
            steps=steps,
            env=baseline_env,
            log_path=None,
        )
    except (BotProtocolError, LedgerDataError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if not args.quiet:
        summaries = [bot_summary, hold_summary, momentum_summary]
        for s in summaries:
            print_summary(s, universe)
        print_comparison_table(summaries)

    return 0


if __name__ == "__main__":
    sys.exit(main())
