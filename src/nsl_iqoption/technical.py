"""Deterministic strategies evaluated from already-closed candles."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from itertools import pairwise

from .models import Candle
from .plans import PlanSettings, Strategy


class Direction(StrEnum):
    CALL = "CALL"
    PUT = "PUT"
    WAIT = "WAIT"


class FocusStrategy(StrEnum):
    BOLLINGER_RSI = "Bollinger + RSI reversal"
    SMA_BREAKOUT = "SMA trend breakout"
    SMA_PULLBACK = "SMA trend pullback"
    ML = "Online ML with 55% floor"


@dataclass(frozen=True)
class Signal:
    direction: Direction
    code: str
    detail: str
    ready: bool = True


BOLLINGER_WARMUP = 60


def bollinger_rsi(candles: Sequence[Candle]) -> Signal:
    """Bollinger (20, 2.5) and Wilder RSI (4, 80/20) with next-bar confirmation."""
    if len(candles) < BOLLINGER_WARMUP or any(a.end != b.start for a, b in pairwise(candles)):
        return Signal(Direction.WAIT, "DATA_GAP", "Need 60 contiguous closed candles.", False)
    closes = [bar.close for bar in candles]
    previous_rsi, setup_rsi = _last_rsi(closes[:-1])
    setup_low, setup_high = _bands(closes[-21:-1])
    low, high = _bands(closes[-20:])
    setup, current = candles[-2:]
    detail = f"Setup RSI {setup_rsi:.2f}, setup close {setup.close}, confirmation {current.close}."
    if low < current.close < high:
        if (
            setup.close > setup_high
            and previous_rsi <= 80 < setup_rsi
            and current.close < current.open
        ):
            return Signal(Direction.PUT, "BOLLINGER_RSI_PUT", detail)
        if (
            setup.close < setup_low
            and previous_rsi >= 20 > setup_rsi
            and current.close > current.open
        ):
            return Signal(Direction.CALL, "BOLLINGER_RSI_CALL", detail)
    return Signal(Direction.WAIT, "NO_BOLLINGER_RSI_REVERSAL", detail)


def _bands(closes: Sequence[Decimal]) -> tuple[Decimal, Decimal]:
    mean = sum(closes) / len(closes)
    deviation = (sum((close - mean) ** 2 for close in closes) / len(closes)).sqrt()
    width = Decimal("2.5") * deviation
    return mean - width, mean + width


def _last_rsi(closes: Sequence[Decimal]) -> tuple[Decimal, Decimal]:
    period = 4
    changes = [current - previous for previous, current in pairwise(closes)]
    gain = sum(max(Decimal(0), change) for change in changes[:period]) / period
    loss = sum(max(Decimal(0), -change) for change in changes[:period]) / period
    values = []
    for change in changes[period:]:
        gain = (gain * (period - 1) + max(Decimal(0), change)) / period
        loss = (loss * (period - 1) + max(Decimal(0), -change)) / period
        values.append(100 * gain / (gain + loss) if gain + loss else Decimal(50))
    return values[-2], values[-1]


def history_length(plan: PlanSettings) -> int:
    params = plan.parameters
    return max(params.slow + 1, params.lookback + 2)


def evaluate(plan: PlanSettings, candles: Sequence[Candle], at: int) -> Signal:
    """Evaluate version 1 on the latest contiguous window known at `at`."""
    if plan.strategy_version != 1:
        return Signal(
            Direction.WAIT, "STRATEGY_VERSION_UNAVAILABLE", "Strategy version unavailable.", False
        )
    params = plan.parameters
    required = history_length(plan)
    closed = tuple(candle for candle in candles if candle.end <= at)[-required:]
    if not closed or at - closed[-1].end >= plan.timeframe:
        return Signal(Direction.WAIT, "DATA_GAP", "No fresh closed candle at this time.", False)
    if any(left.end != right.start for left, right in pairwise(closed)):
        return Signal(
            Direction.WAIT, "DATA_GAP", "The strategy window has missing or repeated bars.", False
        )
    if len(closed) < required:
        return Signal(
            Direction.WAIT, "WARMING_UP", f"Need {required} closed bars, have {len(closed)}.", False
        )

    current = closed[-1]
    prior = closed[:-1]
    fast = sum(c.close for c in prior[-params.fast :]) / params.fast
    slow = sum(c.close for c in prior[-params.slow :]) / params.slow
    spread = (fast - slow) / abs(slow) * 10_000 if slow else Decimal(0)
    strength = f"Fast SMA {fast:.6f}, slow SMA {slow:.6f}, spread {spread:.2f} bps."
    if abs(spread) <= params.trend_bps:
        return Signal(Direction.WAIT, "TREND_TOO_WEAK", strength)

    bullish = spread > 0
    direction = Direction.CALL if bullish else Direction.PUT
    setup = prior[-params.lookback :]
    if plan.strategy is Strategy.TREND:
        level = max(c.high for c in setup) if bullish else min(c.low for c in setup)
        breakout = current.close > level if bullish else current.close < level
        detail = f"{strength} Close {current.close}, breakout level {level}."
        if breakout:
            return Signal(direction, "TREND_BREAKOUT", detail)
        return Signal(Direction.WAIT, "NO_TREND_BREAKOUT", detail)

    anchor = prior[-params.lookback - 1].close
    turn = setup[-1]
    retraced = turn.close < anchor if bullish else turn.close > anchor
    if not retraced:
        return Signal(
            Direction.WAIT, "NO_PULLBACK", f"{strength} Setup {turn.close}, anchor {anchor}."
        )
    invalidated = (
        min(c.low for c in setup) <= slow if bullish else max(c.high for c in setup) >= slow
    )
    if invalidated:
        return Signal(
            Direction.WAIT, "PULLBACK_INVALIDATED", f"{strength} Pullback touched the slow SMA."
        )
    level = turn.high if bullish else turn.low
    confirmed = (
        current.close > max(level, current.open)
        if bullish
        else current.close < min(level, current.open)
    )
    detail = f"{strength} Close {current.close}, confirmation level {level}."
    if confirmed:
        return Signal(direction, "PULLBACK_CONFIRMED", detail)
    return Signal(Direction.WAIT, "PULLBACK_UNCONFIRMED", detail)
