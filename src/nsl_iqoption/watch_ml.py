"""A walk-forward multinomial logistic model for one-minute outcomes."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from math import exp, sqrt

from .models import Candle
from .opening_range import NEW_YORK
from .technical import Direction
from .watch_rank import PriceTape, RankedCandidate, watch_candle_stats

ML_SEED_DAYS = 31
ML_MIN_LABELS = 1_000
LEARNING_RATE = 0.08
L2 = 0.02
MARKET_FEATURES = 9


@dataclass(frozen=True)
class Observation:
    features: tuple[float, ...]
    entry: Decimal
    probabilities: tuple[float, ...]


class WatchMLRanker:
    """Predict up/down/tie, then update only from observed expiry quotes."""

    def __init__(self, symbols: tuple[str, ...]) -> None:
        size = MARKET_FEATURES + len(symbols)
        self.weights = [[0.0] * size for _ in range(3)]
        self.weights[2][0] = -3.0
        self.labels = 0
        self.updates = 0
        self.expires_at = None
        self.previous: dict[str, Observation] = {}
        self.symbol_features = {
            symbol: tuple(float(item == symbol) for item in symbols) for symbol in symbols
        }

    @property
    def ready(self) -> bool:
        return self.labels >= ML_MIN_LABELS

    def _probabilities(self, features: tuple[float, ...]) -> tuple[float, ...]:
        logits = [
            sum(weight * value for weight, value in zip(row, features, strict=True))
            for row in self.weights
        ]
        maximum = max(logits)
        rates = [exp(score - maximum) for score in logits]
        normalizer = sum(rates)
        return tuple(rate / normalizer for rate in rates)

    def advance(self, tapes: Mapping[str, PriceTape], at: int) -> None:
        if at == self.expires_at:
            observations = []
            for symbol, previous in self.previous.items():
                exit_price, _ = tapes[symbol].settlement(at)
                if exit_price is not None:
                    actual = (
                        0
                        if exit_price > previous.entry
                        else 1
                        if exit_price < previous.entry
                        else 2
                    )
                    observations.append((previous, actual))
            if observations:
                self._fit_minute(observations)
        self.previous.clear()
        self.expires_at = None

    def _fit_minute(self, observations: list[tuple[Observation, int]]) -> None:
        gradient = [[0.0] * len(row) for row in self.weights]
        for previous, actual in observations:
            for index, probability in enumerate(previous.probabilities):
                error = probability - (actual == index)
                for column, feature in enumerate(previous.features):
                    gradient[index][column] += error * feature

        rate = LEARNING_RATE / sqrt(1 + self.updates / 90)
        for index, row in enumerate(self.weights):
            for column, weight in enumerate(row):
                penalty = L2 * weight if column else 0.0
                row[column] -= rate * (gradient[index][column] / len(observations) + penalty)
        self.updates += 1
        self.labels += len(observations)

    def rank(
        self, tapes: Mapping[str, PriceTape], at: int
    ) -> tuple[tuple[RankedCandidate, ...], frozenset[str]]:
        clock = datetime.fromtimestamp(at, NEW_YORK)
        offset = (clock.hour * 60 + clock.minute - 570) / 180
        observed = {}
        for symbol, tape in tapes.items():
            features = _market_features(tape.history(at), offset)
            entry, _ = tape.entry(at)
            if features is not None and entry is not None:
                values = features + self.symbol_features[symbol]
                observed[symbol] = Observation(values, entry, self._probabilities(values))
        self.previous = observed
        self.expires_at = at + 60
        ready = frozenset(observed)
        if len(observed) != len(tapes) or not self.ready:
            return (), ready
        ranking = []
        for symbol, observation in observed.items():
            up, down, _ = observation.probabilities
            direction = Direction.CALL if up >= down else Direction.PUT
            ranking.append(RankedCandidate(symbol, direction, max(up, down)))
        return tuple(sorted(ranking, key=lambda item: item.probability, reverse=True)), ready


def _market_features(bars: Sequence[Candle], offset: float) -> tuple[float, ...] | None:
    stats = watch_candle_stats(bars)
    if stats is None:
        return None
    closes, z_score, rsi = stats
    changes = [
        abs(current - previous)
        for previous, current in zip(closes[-21:-1], closes[-20:], strict=True)
    ]
    scale = max(sum(changes) / len(changes), abs(closes[-1]) * 1e-9, 1e-12)
    fast = sum(changes[-5:]) / 5
    last = bars[-1]
    body = float(last.close - last.open)
    return (
        1.0,
        _bound(z_score / 3),
        (rsi - 50) / 50,
        *(
            _bound((closes[-1] - closes[-lookback - 1]) / (3 * scale * sqrt(lookback)))
            for lookback in (1, 3, 10)
        ),
        _bound(body / (3 * scale)),
        (fast - scale) / (fast + scale),
        _bound(offset),
    )


def _bound(value: float) -> float:
    return max(-1.0, min(1.0, value))
