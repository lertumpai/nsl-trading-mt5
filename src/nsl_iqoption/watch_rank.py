"""Walk-forward estimates for ranking one-minute FX candidates."""

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from itertools import pairwise
from math import sqrt
from typing import Protocol

from .models import Candle
from .technical import BOLLINGER_WARMUP, Direction

WATCH_SYMBOLS = ("EURUSD", "GBPUSD", "USDJPY", "USDCHF", "USDCAD")
MIN_LABELS = 100
PRIOR_WEIGHT = 30
Bucket = tuple[int, int]


class PriceTape(Protocol):
    def history(self, at: int) -> tuple[Candle, ...]: ...
    def entry(self, at: int) -> tuple[Decimal | None, bool]: ...
    def settlement(self, at: int) -> tuple[Decimal | None, bool]: ...


@dataclass
class Outcomes:
    total: int = 0
    up: int = 0
    down: int = 0

    def add(self, change: Decimal) -> None:
        self.total += 1
        self.up += change > 0
        self.down += change < 0

    def probabilities(self, prior: tuple[float, float], weight: int) -> tuple[float, float]:
        total = self.total + weight
        return (self.up + prior[0] * weight) / total, (self.down + prior[1] * weight) / total


@dataclass(frozen=True)
class RankedCandidate:
    symbol: str
    direction: Direction
    probability: float


class WatchRanker:
    def __init__(self) -> None:
        self.overall = Outcomes()
        self.pooled = defaultdict(Outcomes)
        self.per_symbol = defaultdict(Outcomes)
        self.previous: dict[str, tuple[Bucket, Decimal]] = {}

    @property
    def ready(self) -> bool:
        return self.overall.total >= MIN_LABELS

    def advance(self, tapes: Mapping[str, PriceTape], at: int) -> None:
        for symbol, (bucket, entry) in self.previous.items():
            price, _ = tapes[symbol].settlement(at)
            if price is not None:
                change = price - entry
                self.overall.add(change)
                self.pooled[bucket].add(change)
                self.per_symbol[symbol, bucket].add(change)
        self.previous.clear()

    def rank(
        self, tapes: Mapping[str, PriceTape], at: int
    ) -> tuple[tuple[RankedCandidate, ...], frozenset[str]]:
        observed = {}
        for symbol, tape in tapes.items():
            bucket = _bucket(tape.history(at))
            entry, _ = tape.entry(at)
            if bucket is not None and entry is not None:
                observed[symbol] = bucket, entry
        self.previous = observed
        ready = frozenset(observed)
        if len(observed) != len(tapes) or not self.ready:
            return (), ready

        global_prior = self.overall.probabilities((1 / 3, 1 / 3), 3)
        ranking = []
        for symbol, (bucket, _) in observed.items():
            bucket_prior = self.pooled[bucket].probabilities(global_prior, PRIOR_WEIGHT)
            up, down = self.per_symbol[symbol, bucket].probabilities(bucket_prior, PRIOR_WEIGHT)
            rank = RankedCandidate(
                symbol, Direction.CALL if up >= down else Direction.PUT, max(up, down)
            )
            ranking.append(rank)
        return tuple(sorted(ranking, key=lambda item: item.probability, reverse=True)), ready


def _bucket(bars: Sequence[Candle]) -> Bucket | None:
    values = watch_candle_stats(bars)
    if values is None:
        return None
    _, z_score, rsi = values
    return bisect_right((-2, -1, 1, 2), z_score), bisect_right((20, 40, 60, 80), rsi)


def watch_candle_stats(bars: Sequence[Candle]) -> tuple[list[float], float, float] | None:
    if len(bars) < BOLLINGER_WARMUP or any(a.end != b.start for a, b in pairwise(bars)):
        return None
    closes = [float(bar.close) for bar in bars]
    recent = closes[-20:]
    average = sum(recent) / len(recent)
    sigma = sqrt(sum((price - average) ** 2 for price in recent) / len(recent))
    z_score = (closes[-1] - average) / sigma if sigma else 0

    changes = [current - previous for previous, current in pairwise(closes)]
    period = 4
    gain = sum(max(change, 0) for change in changes[:period]) / period
    loss = sum(max(-change, 0) for change in changes[:period]) / period
    for change in changes[period:]:
        gain = (gain * (period - 1) + max(change, 0)) / period
        loss = (loss * (period - 1) + max(-change, 0)) / period
    rsi = 100 * gain / (gain + loss) if gain + loss else 50
    return closes, z_score, rsi
