"""Shared candle data for the chart and watchlist, independent of Qt."""

import asyncio
import json
import logging
import math
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from time import monotonic, time

from .errors import BrokerError
from .models import CHART_TIMEFRAMES, Candle, CandleSeries, CandleUpdate
from .protocol import identifier, parse_candles

log = logging.getLogger(__name__)

PriceKey = tuple[str, int]
CandleSource = Callable[[str, int], Awaitable[CandleSeries]]
PriceError = tuple[str, str]
PriceUpdate = Callable[[PriceKey], None]
CandleStream = Callable[[str, int, Callable[[CandleUpdate], None]], Awaitable[None]]
STREAM_MAX_AGE = 5


class PriceStatus(StrEnum):
    WARMING_UP = "WARMING_UP"
    READY = "READY"
    STALE = "STALE"


@dataclass(frozen=True)
class MarketSnapshot:
    status: PriceStatus
    reason: str
    series: CandleSeries | None = None
    closed_candles: tuple[Candle, ...] = ()
    received_at: float | None = None
    streaming: bool = False
    confirmed_monotonic: float | None = None
    has_gap: bool = False


@dataclass(frozen=True)
class LiveCandle:
    update: CandleUpdate
    received_at: float
    received_monotonic: float


class RecordedCandleSource:
    """Read named, timestamped candle windows from a local JSON fixture or recording."""

    def __init__(self, path: Path):
        data = json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)
        self.name = data["source"]
        self._series = recorded_series(data)

    async def __call__(self, active_id: str, timeframe: int) -> CandleSeries:
        try:
            return self._series[active_id, timeframe]
        except KeyError:
            raise BrokerError(
                "PRICE_NOT_RECORDED", "No candles are recorded for this selection."
            ) from None


class MarketData:
    """Merge live updates with polled history, once per subscribed price key."""

    def __init__(
        self,
        source: CandleSource,
        on_update: PriceUpdate,
        *,
        stream: CandleStream | None = None,
        interval: float = 3,
        max_requests: int = 3,
        request_timeout: float = 10,
    ):
        self._source = source
        self._stream = stream
        self._on_update = on_update
        self._interval = interval
        self._request_timeout = request_timeout
        self._limit = asyncio.Semaphore(max_requests)
        self._tasks: dict[PriceKey, asyncio.Task] = {}
        self._wanted: dict[PriceKey, None] = {}
        self._cache: dict[PriceKey, tuple[CandleSeries, float, float]] = {}
        self._live: dict[PriceKey, LiveCandle] = {}
        self._errors: dict[PriceKey, PriceError] = {}

    def subscribe(self, keys: Iterable[PriceKey], *, connected: bool) -> None:
        wanted = dict.fromkeys(keys)
        self._wanted = wanted if connected else {}
        for key, task in self._tasks.items():
            if key not in self._wanted and not task.cancelling():
                task.cancel()
        for cache in (self._cache, self._errors):
            for key in cache.keys() - wanted.keys():
                del cache[key]
        for key in self._live.keys() - wanted.keys():
            del self._live[key]
        for key in self._wanted:
            if key not in self._tasks:
                self._start(key)

    def _start(self, key: PriceKey) -> None:
        task = asyncio.create_task(self._run(key))
        self._tasks[key] = task
        task.add_done_callback(lambda finished: self._finished(key, finished))

    def _finished(self, key: PriceKey, task: asyncio.Task) -> None:
        del self._tasks[key]
        if task.cancelled() and key in self._wanted:
            # Wait for cleanup to unsubscribe before opening the same key again.
            self._start(key)
        elif not task.cancelled() and task.exception() is not None:
            log.warning("Price task stopped: type=%s", type(task.exception()).__name__)

    async def _run(self, key: PriceKey) -> None:
        stream = asyncio.create_task(self._listen(key)) if self._stream is not None else None
        try:
            await self._poll(key)
        finally:
            if stream is not None:
                stream.cancel()
                await asyncio.gather(stream, return_exceptions=True)

    async def _listen(self, key: PriceKey) -> None:
        delay = self._interval
        while True:
            try:
                await self._stream(*key, lambda update: self._receive(key, update))
                delay = self._interval
            except BrokerError as failure:
                delay = min(60, max(10 if failure.code == "RATE_LIMITED" else 0, delay * 2))
            await asyncio.sleep(delay)

    def _receive(self, key: PriceKey, update: CandleUpdate) -> None:
        if key not in self._wanted or self._tasks[key].cancelling():
            return
        last = self._live.get(key)
        if last is not None and update.at_ns <= last.update.at_ns:
            return
        self._live[key] = LiveCandle(update, time(), monotonic())
        self._on_update(key)

    def _display(self, key: PriceKey) -> tuple[CandleSeries | None, float | None, bool]:
        entry = self._cache.get(key)
        series, received_at, _ = entry if entry else (None, None, None)
        live = self._live.get(key)
        if live is None:
            return series, received_at, False
        update = live.update
        if series is not None and (
            update.observed_at < series.server_time
            or (series.candles and update.candle.start < series.candles[-1].start)
        ):
            return series, received_at, False
        history = series.candles if series else ()
        if history and history[-1].start == update.candle.start:
            history = history[:-1]
        pushed = CandleSeries(*key, (*history[-119:], update.candle), update.observed_at)
        streaming = key in self._wanted and monotonic() - live.received_monotonic <= STREAM_MAX_AGE
        return pushed, live.received_at, streaming

    def cached(self, key: PriceKey) -> tuple[CandleSeries | None, PriceError | None]:
        series, _, streaming = self._display(key)
        return series, None if streaming else self._errors.get(key)

    def snapshot(self, key: PriceKey, broker_time: float | None) -> MarketSnapshot:
        entry = self._cache.get(key)
        history = entry[0] if entry else None
        series, received_at, streaming = self._display(key)
        # Exclude the still-forming candle and expose only contiguous closed history
        # confirmed by history polling. Push is used for chart and price display.
        contiguous: list[Candle] = []
        has_gap = False
        if history is not None:
            for candle in reversed(history.candles):
                if candle.end > history.server_time:
                    continue
                if contiguous and candle.end != contiguous[-1].start:
                    has_gap = True
                    break
                contiguous.append(candle)
        status, reason = self._status(key, broker_time, contiguous, has_gap)
        if (
            broker_time is not None
            and series is not None
            and series is not history
            and not streaming
        ):
            status, reason = (
                PriceStatus.STALE,
                "Waiting for a newer price after the stream went quiet.",
            )
        return MarketSnapshot(
            status,
            reason,
            series,
            tuple(reversed(contiguous)),
            received_at,
            streaming,
            entry[2] if entry else None,
            has_gap,
        )

    def _status(
        self,
        key: PriceKey,
        broker_time: float | None,
        newest_first: list[Candle],
        has_gap: bool,
    ) -> tuple[PriceStatus, str]:
        if broker_time is None:
            return PriceStatus.STALE, "Waiting for a connected feed and fresh broker time."
        if error := self._errors.get(key):
            return PriceStatus.STALE, error[1]
        if (
            newest_first
            and not 0 <= broker_time - newest_first[0].end < key[1] + self._interval * 2
        ):
            return PriceStatus.STALE, "The last closed candle is out of date."
        if len(newest_first) < 2:
            if has_gap:
                return PriceStatus.STALE, "There is a gap before the latest closed candle."
            return PriceStatus.WARMING_UP, "Waiting for two consecutive closed candles."
        return PriceStatus.READY, "Closed candles are up to date."

    async def _poll(self, key: PriceKey) -> None:
        delay = self._interval
        while key in self._wanted:
            series = None
            error = None
            try:
                async with self._limit:
                    async with asyncio.timeout(self._request_timeout):
                        result = await self._source(*key)
                if (result.active_id, result.timeframe) != key:
                    raise BrokerError(
                        "INVALID_CANDLES", "Price feed returned a different instrument."
                    )
                candles = tuple(sorted(result.candles, key=lambda candle: candle.start))
                if len({candle.start for candle in candles}) != len(candles):
                    raise BrokerError("INVALID_CANDLES", "Price feed returned duplicate candles.")
                series = replace(result, candles=candles)
                delay = self._interval
            except BrokerError as failure:
                error = (failure.code, failure.message)
            except TimeoutError:
                error = ("NETWORK_TIMEOUT", "The price feed timed out.")
            except Exception as failure:  # noqa: BLE001 - Do not expose broker payloads in the UI.
                log.warning("Price fetch failed: type=%s", type(failure).__name__)
                error = ("PRICE_UNAVAILABLE", "Price history is unavailable.")
            if key not in self._wanted or asyncio.current_task().cancelling():
                return
            if series is not None:
                self._cache[key] = (series, time(), monotonic())
                self._errors.pop(key, None)
            else:
                self._errors[key] = error
                minimum = 10 if error[0] == "RATE_LIMITED" else self._interval * 2
                delay = min(60, max(minimum, delay * 2))
            self._on_update(key)
            await asyncio.sleep(delay)

    async def close(self) -> None:
        self.subscribe((), connected=False)
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)


def recorded_series(data: dict) -> dict[PriceKey, CandleSeries]:
    series = {}
    for record in data["series"]:
        active_id = identifier(record["active_id"])
        timeframe = record["timeframe"]
        sampled_at = float(record["server_time"])
        key = (active_id, timeframe)
        if (
            type(timeframe) is not int
            or timeframe not in dict(CHART_TIMEFRAMES).values()
            or not math.isfinite(sampled_at)
            or sampled_at <= 0
            or key in series
        ):
            raise ValueError("Invalid or repeated candle window in recording.")
        candles = parse_candles(record, timeframe)
        if any(candle.start > sampled_at for candle in candles):
            raise ValueError("Candle starts after its recorded broker time.")
        series[key] = CandleSeries(active_id, timeframe, candles, sampled_at)
    return series
