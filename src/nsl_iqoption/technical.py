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


@dataclass(frozen=True)
class Signal:
    direction: Direction
    code: str
    detail: str
    ready: bool = True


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
