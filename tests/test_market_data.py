import asyncio
import unittest
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

from nsl_iqoption.errors import broker_failure
from nsl_iqoption.journal import OrderJournal
from nsl_iqoption.market_data import MarketData, PriceStatus, RecordedCandleSource
from nsl_iqoption.models import CandleUpdate, Product
from nsl_iqoption.watchlist import WatchItem, WatchStore

RECORDING = Path(__file__).parent / "fixtures" / "watch_candles.json"
PRICE_KEYS = tuple((str(active_id), 60) for active_id in range(76, 81))
BROKER_TIME = 2_000_000_001


class MarketDataTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.recorded = RecordedCandleSource(RECORDING)
        self.updates = asyncio.Queue()

    def start(self, source, keys=PRICE_KEYS, **options):
        market = MarketData(source, self.updates.put_nowait, **options)
        market.subscribe(keys, connected=True)
        self.addAsyncCleanup(market.close)
        return market

    async def next_update(self):
        return await asyncio.wait_for(self.updates.get(), timeout=2)

    async def test_shared_price_keys_and_closed_bars_across_five_pairs(self):
        calls = Counter()

        async def source(*key):
            calls[key] += 1
            series = await self.recorded(*key)
            return replace(series, candles=tuple(reversed(series.candles)))

        market = self.start(source, (*PRICE_KEYS, PRICE_KEYS[0]))
        for _ in PRICE_KEYS:
            await self.next_update()
        self.assertEqual(calls, Counter({key: 1 for key in PRICE_KEYS}))
        for key in PRICE_KEYS:
            price = market.snapshot(key, BROKER_TIME)
            self.assertIs(price.status, PriceStatus.READY)
            self.assertEqual(len(price.closed_candles), 2)
            self.assertEqual(price.closed_candles[-1].end, 1_999_999_980)
            self.assertEqual(len(price.series.candles), 3)
            self.assertIsNotNone(price.received_at)
        self.assertEqual(
            market.snapshot(PRICE_KEYS[0], BROKER_TIME).series.candles[-1].close, Decimal("1.1025")
        )
        self.assertIs(market.snapshot(PRICE_KEYS[0], BROKER_TIME + 60).status, PriceStatus.STALE)
        self.assertIs(market.snapshot(PRICE_KEYS[0], None).status, PriceStatus.STALE)

    async def test_gap_and_warmup_are_distinct(self):
        async def source(*key):
            series = await self.recorded(*key)
            first, latest_closed, current = series.candles
            if key == PRICE_KEYS[0]:
                earlier = replace(first, start=first.start - 60, end=first.end - 60)
                return replace(series, candles=(earlier, latest_closed, current))
            return replace(series, candles=(latest_closed, current))

        market = self.start(source, PRICE_KEYS[:2])
        await self.next_update()
        await self.next_update()
        gap = market.snapshot(PRICE_KEYS[0], BROKER_TIME)
        self.assertIs(gap.status, PriceStatus.STALE)
        self.assertIn("gap", gap.reason)
        self.assertEqual(len(gap.closed_candles), 1)
        self.assertIs(market.snapshot(PRICE_KEYS[1], BROKER_TIME).status, PriceStatus.WARMING_UP)

    async def test_push_precedes_slow_history_and_falls_back_to_newer_polling(self):
        key = PRICE_KEYS[0]
        series = await self.recorded(*key)
        history_ready = asyncio.Event()
        subscribed = asyncio.Event()
        events = asyncio.Queue()
        calls = 0

        async def source(*requested):
            nonlocal calls
            self.assertEqual(requested, key)
            calls += 1
            await history_ready.wait()
            sampled_at = BROKER_TIME if calls == 1 else BROKER_TIME + 4
            return replace(series, server_time=sampled_at)

        async def stream(active_id, timeframe, receive):
            self.assertEqual((active_id, timeframe), key)
            subscribed.set()
            while True:
                receive(await events.get())

        market = self.start(source, (key,), stream=stream, interval=0.2)
        await asyncio.wait_for(subscribed.wait(), timeout=2)
        candle = replace(series.candles[-1], close=Decimal("1.1026"))
        new = CandleUpdate(candle, (BROKER_TIME + 2) * 1_000_000_000)
        events.put_nowait(new)
        self.assertEqual(await self.next_update(), key)
        first = market.snapshot(key, BROKER_TIME + 2)
        self.assertTrue(first.streaming)
        self.assertEqual(first.series.candles, (candle,))
        self.assertEqual(first.closed_candles, ())
        older = replace(new, candle=series.candles[-1], at_ns=new.at_ns - 1)
        events.put_nowait(older)
        history_ready.set()
        self.assertEqual(await self.next_update(), key)
        merged = market.snapshot(key, BROKER_TIME + 2)
        self.assertTrue(merged.streaming)
        self.assertEqual(merged.series.candles[-1], candle)
        self.assertEqual(merged.closed_candles, series.candles[:-1])
        with patch("nsl_iqoption.market_data.monotonic", return_value=monotonic() + 6):
            stale = market.snapshot(key, BROKER_TIME + 8)
            self.assertIs(stale.status, PriceStatus.STALE)
            self.assertFalse(stale.streaming)
            self.assertEqual(stale.series.candles[-1], candle)
        self.assertEqual(await self.next_update(), key)
        polled = market.snapshot(key, BROKER_TIME + 4)
        self.assertFalse(polled.streaming)
        self.assertEqual(polled.series.candles[-1], series.candles[-1])

    async def test_duplicate_batch_keeps_last_price_and_marks_it_stale(self):
        calls = 0

        async def source(*key):
            nonlocal calls
            calls += 1
            series = await self.recorded(*key)
            return replace(series, candles=series.candles * 2) if calls > 1 else series

        market = self.start(source, PRICE_KEYS[:1], interval=0.01)
        await self.next_update()
        good = market.snapshot(PRICE_KEYS[0], BROKER_TIME)
        key = await self.next_update()
        _, error = market.cached(key)
        self.assertIn("duplicate", error[1])
        stale = market.snapshot(PRICE_KEYS[0], BROKER_TIME)
        self.assertIs(stale.status, PriceStatus.STALE)
        self.assertIs(stale.series, good.series)
        self.assertEqual(stale.received_at, good.received_at)

    async def test_slow_and_rate_limited_prices_do_not_block_other_pairs(self):
        calls = Counter()
        slow = asyncio.Event()
        active = peak = 0

        async def source(*key):
            nonlocal active, peak
            calls[key] += 1
            active += 1
            peak = max(peak, active)
            try:
                if key == PRICE_KEYS[0]:
                    await slow.wait()
                elif key == PRICE_KEYS[1]:
                    raise broker_failure({"status": "error", "code": 429})
                else:
                    await asyncio.sleep(0.002)
                return await self.recorded(*key)
            finally:
                active -= 1

        market = self.start(source, interval=0.01, max_requests=2, request_timeout=0.5)
        while not all(calls[key] >= 2 for key in PRICE_KEYS[2:]):
            await self.next_update()
        self.assertEqual(calls[PRICE_KEYS[1]], 1)
        self.assertTrue(all(calls[key] >= 2 for key in PRICE_KEYS[2:]))
        self.assertEqual(peak, 2)
        self.assertIn("rate limited", market.snapshot(PRICE_KEYS[1], BROKER_TIME).reason)
        market.subscribe(PRICE_KEYS[1:], connected=True)
        await asyncio.sleep(0)
        self.assertEqual(calls[PRICE_KEYS[0]], 1)
        self.assertEqual(market.cached(PRICE_KEYS[0]), (None, None))


class WatchStoreTests(unittest.TestCase):
    def test_watchlist_reopens_and_does_not_leak_between_users(self):
        directory = self.enterContext(TemporaryDirectory())
        path = Path(directory) / "orders.sqlite3"
        journal = OrderJournal(path)
        self.addCleanup(journal.close)
        binary = WatchItem("76", Product.BINARY, "EURUSD-OTC")
        turbo = WatchItem("76", Product.TURBO, "EURUSD-OTC")
        store = WatchStore(path)
        try:
            store.add("one", binary)
            store.add("one", turbo)
            store.add("one", turbo)
            store.add("two", turbo)
            store.remove("one", binary.key)
        finally:
            store.close()
        reopened = WatchStore(path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.list("one"), (turbo,))
        self.assertEqual(reopened.list("two"), (turbo,))
        self.assertEqual(reopened.list("unknown"), ())
        self.assertEqual(binary.price_key, turbo.price_key)
        self.assertEqual(journal.list(), [])
