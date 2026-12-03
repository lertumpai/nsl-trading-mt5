"""US cash-open calendar and closed-candle Opening Range signals, version 1."""

from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from zoneinfo import ZoneInfo

from .models import Candle
from .technical import Direction, Signal

NEW_YORK = ZoneInfo("America/New_York")
FRAME = 300
EXPIRY_MINUTES = 15
MIN_PAYOUT = Decimal(85)
STAGE_CODES = {"OR_BREAK_DETECTED": "Breakout", "OR_RETEST": "Retest"}

# Full-day closures published by NYSE. Scheduled early closes are after this preset ends.
# https://www.nyse.com/trade/hours-calendars
_NYSE_CLOSED = {
    2026: (
        "01-01",
        "01-19",
        "02-16",
        "04-03",
        "05-25",
        "06-19",
        "07-03",
        "09-07",
        "11-26",
        "12-25",
    ),
    2027: (
        "01-01",
        "01-18",
        "02-15",
        "03-26",
        "05-31",
        "06-18",
        "07-05",
        "09-06",
        "11-25",
        "12-24",
    ),
    2028: ("01-17", "02-21", "04-14", "05-29", "06-19", "07-04", "09-04", "11-23", "12-25"),
}
_NYSE_EARLY_CLOSE = {2026: ("11-27", "12-24"), 2027: ("11-26",), 2028: ("07-03", "11-24")}
_FX_CURRENCIES = frozenset(("AUD", "CAD", "CHF", "EUR", "GBP", "JPY", "NZD", "USD", "NOK", "SEK"))


class OpeningRangeStrategy(StrEnum):
    PULLBACK = "Opening Range Pullback"
    BREAKOUT = "Opening Range Breakout"


def _at(day: date, hour: int, minute: int) -> int:
    return int(datetime.combine(day, time(hour, minute), NEW_YORK).timestamp())


def _is_fx(symbol: str) -> bool:
    pair = symbol.upper().replace("/", "")
    return pair[:3] in _FX_CURRENCIES and pair[3:] in _FX_CURRENCIES


def _trading_day(day: date, fx: bool) -> bool:
    return day.weekday() < 5 and (fx or day.strftime("%m-%d") not in _NYSE_CLOSED[day.year])


@dataclass(frozen=True)
class USOpenSession:
    start: int
    end: int
    warmup_start: int
    warmup_end: int
    fx: bool

    @classmethod
    def for_date(cls, day: date, symbol: str, *, hours: int = 2) -> "USOpenSession":
        sessions = cls.between(day, day, symbol, hours=hours)
        if not sessions:
            raise ValueError("Select a trading day in New York for this symbol.")
        return sessions[0][1]

    @classmethod
    def between(
        cls, start: date, end: date, symbol: str, *, hours: int = 2
    ) -> tuple[tuple[date, "USOpenSession"], ...]:
        if end < start:
            raise ValueError("Choose an end date on or after the start date.")
        if hours not in (2, 3):
            raise ValueError("Choose a US Open window of two or three hours.")
        fx = _is_fx(symbol)
        if not fx and (start.year not in _NYSE_CLOSED or end.year not in _NYSE_CLOSED):
            raise ValueError("The US equities calendar currently covers 2026–2028.")
        days = (start + timedelta(days=offset) for offset in range((end - start).days + 1))
        return tuple(
            (day, cls._for_trading_day(day, fx, hours)) for day in days if _trading_day(day, fx)
        )

    @classmethod
    def _for_trading_day(cls, day: date, fx: bool, hours: int) -> "USOpenSession":
        first_date = date(min(_NYSE_CLOSED), 1, 1)
        prior = day - timedelta(days=1)
        while (fx or prior >= first_date) and not _trading_day(prior, fx):
            prior -= timedelta(days=1)
        start = _at(day, 9, 30)
        warmup_start, warmup_end = start, start
        if fx or prior >= first_date:
            early = not fx and prior.strftime("%m-%d") in _NYSE_EARLY_CLOSE[prior.year]
            warmup_end = _at(prior, 13 if early else 16, 0)
            warmup_start = warmup_end - 15 * FRAME
        return cls(start, _at(day, 9 + hours, 30), warmup_start, warmup_end, fx)

    @property
    def range_end(self) -> int:
        return self.start + 3 * FRAME


@dataclass(frozen=True)
class OpeningRange:
    start: int
    ready_at: int
    low: Decimal
    high: Decimal


@dataclass(frozen=True)
class PullbackSetup:
    direction: Direction
    edge: Decimal
    band: Decimal
    expires_at: int
    retest: Candle | None = None


class OpeningRangeSignals:
    def __init__(self, strategy: OpeningRangeStrategy, session: USOpenSession, warmup):
        self.strategy = strategy
        self.session = session
        self.opening_range: OpeningRange | None = None
        self.setup: PullbackSetup | None = None
        self._opening: list[Candle] = []
        self._ranges = deque(maxlen=14)
        self._prior: Candle | None = None
        for candle in warmup:
            if session.warmup_start <= candle.start and candle.end <= session.warmup_end:
                self._remember(candle)
        if self._prior and self._prior.end != session.warmup_end:
            self._ranges.clear()
            self._prior = None

    def _remember(self, candle: Candle) -> None:
        prior = self._prior
        span = candle.high - candle.low
        if prior and candle.start != self.session.start:
            if prior.end == candle.start:
                span = max(span, abs(candle.high - prior.close), abs(candle.low - prior.close))
            else:
                self._ranges.clear()
        self._ranges.append(span)
        self._prior = candle

    def evaluate(self, candle: Candle | None, at: int) -> Signal:
        prior = self._prior
        atr = sum(self._ranges) / 14 if len(self._ranges) == 14 else None
        if candle is None:
            self._prior = None
            self._ranges.clear()
            self.setup = None
            return _wait("DATA_GAP", "Missing closed 5-minute candle.", ready=False)
        self._remember(candle)
        if at <= self.session.range_end:
            self._opening.append(candle)
            if at == self.session.range_end and len(self._opening) == 3:
                low = min(bar.low for bar in self._opening)
                high = max(bar.high for bar in self._opening)
                self.opening_range = OpeningRange(self.session.start, at, low, high)
                return _wait("OR_READY", f"Opening range {low} – {high}.")
            return _wait("OR_BUILDING", "Collecting the first three closed candles.")
        if self.opening_range is None:
            return _wait("OR_INCOMPLETE", "Opening range needs all three candles.", ready=False)
        if prior is None or not atr:
            return _wait("OR_ATR_WARMUP", "Need 14 prior closed true ranges.", ready=False)
        if self.strategy is OpeningRangeStrategy.BREAKOUT and at > self.session.start + 45 * 60:
            return _wait("OR_BREAKOUT_WINDOW_CLOSED", "Breakout entries end at 10:15 ET.")
        if self.setup is not None:
            return self._pullback(candle)

        high, low = self.opening_range.high, self.opening_range.low
        buffer = atr * Decimal("0.1")
        if prior.close <= high + buffer < candle.close:
            direction, edge = Direction.CALL, high
        elif prior.close >= low - buffer > candle.close:
            direction, edge = Direction.PUT, low
        else:
            return _wait("OR_NO_BREAK", "No close across the opening range trigger.")
        detail = f"{direction} break. Close {candle.close}, range edge {edge}, ATR {atr:.8g}."
        if self.strategy is OpeningRangeStrategy.BREAKOUT:
            if abs(candle.close - edge) > atr * Decimal("0.6"):
                return _wait("OR_BREAK_EXTENDED", detail)
            return Signal(direction, "OR_BREAKOUT", detail)
        self.setup = PullbackSetup(direction, edge, atr * Decimal("0.2"), at + 4 * FRAME)
        return _wait("OR_BREAK_DETECTED", detail)

    def _pullback(self, candle: Candle) -> Signal:
        setup = self.setup
        sign = 1 if setup.direction is Direction.CALL else -1
        close_from_edge = sign * (candle.close - setup.edge)
        if close_from_edge < -setup.band:
            self.setup = None
            return _wait("OR_RETEST_INVALIDATED", "Price closed back through the range edge.")
        if setup.retest:
            trigger = setup.retest.high if sign == 1 else setup.retest.low
            if sign * (candle.close - trigger) > 0:
                self.setup = None
                return Signal(
                    setup.direction,
                    "OR_PULLBACK",
                    f"Close {candle.close} confirmed retest {trigger}.",
                )
        if candle.end >= setup.expires_at:
            self.setup = None
            return _wait("OR_RETEST_EXPIRED", "No confirmation within four candles of the break.")
        extreme = candle.low if sign == 1 else candle.high
        if abs(extreme - setup.edge) <= setup.band and close_from_edge > 0:
            self.setup = PullbackSetup(
                setup.direction, setup.edge, setup.band, setup.expires_at, candle
            )
            return _wait("OR_RETEST", f"{setup.direction} retest at {extreme}.")
        if setup.retest:
            self.setup = PullbackSetup(setup.direction, setup.edge, setup.band, setup.expires_at)
        return _wait("OR_WAIT_RETEST", "Waiting for a retest and next-bar confirmation.")


def _wait(code: str, detail: str, *, ready: bool = True) -> Signal:
    return Signal(Direction.WAIT, code, detail, ready)
