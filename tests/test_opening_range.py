import unittest
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from nsl_iqoption.models import Candle, CandleSeries, Product, Symbol
from nsl_iqoption.opening_range import FRAME, OpeningRangeStrategy, USOpenSession
from nsl_iqoption.plan_store import PlanStore
from nsl_iqoption.replay import ReplayStatus
from nsl_iqoption.replay_data import MarketRecording, ReplayDataset
from nsl_iqoption.replay_workspace import ReplaySelection, ReplayWorkspace

DAY = date(2026, 12, 2)


def us_open_fixture(*, bearish=False):
    name = "USDJPY" if bearish else "EURUSD"
    active = "42" if bearish else "76"
    session = USOpenSession.for_date(DAY, name)

    def candle(start, prices):
        opening, high, low, close = map(Decimal, prices.split())
        if bearish:
            opening, high, low, close = 200 - opening, 200 - low, 200 - high, 200 - close
        return Candle(start, start + FRAME, opening, high, low, close)

    warmup = tuple(
        candle(at, "100 101 99 100")
        for at in range(session.warmup_start, session.warmup_end, FRAME)
    )
    prices = [
        "100 101 99 100",
        "100 101 99 100",
        "100 101 99 100.40",
        "100.40 101.60 100.20 101.55",
        "101.55 101.65 100.90 101.20",
        "101.20 102 101.15 101.90",
        "101.90 102 101.60 101.80",
        "101.80 102 101.60 101.75",
        "101.75 102 101.60 101.70",
        *(["101.70 102 101.60 101.70"] * 15),
    ]
    bars = tuple(candle(session.start + FRAME * i, p) for i, p in enumerate(prices))
    symbol = Symbol(
        active,
        name,
        name,
        Product.BINARY,
        False,
        True,
        False,
        ((session.warmup_start, session.warmup_end), (session.start, session.end)),
        (900,),
        300,
        Decimal(90),
        Decimal(30),
        None,
    )
    series = CandleSeries(active, FRAME, warmup + bars, session.end)
    quotes = {bars[index].end: bars[index].close for index in (3, 5, 8)}
    market = MarketRecording(active, name, Product.BINARY, (symbol,))
    fixture = ReplayDataset(
        f"us-open-fixture-{name}",
        "US Open test candles",
        True,
        {(active, FRAME): series},
        (market,),
        {active: quotes},
        session.warmup_start,
        session.end,
        (),
    )
    return fixture, symbol, session, bars


class USOpenReplayTests(unittest.IsolatedAsyncioTestCase):
    async def compare(self, dataset, symbol, *, broker=False):
        folder = self.enterContext(TemporaryDirectory())
        path = Path(folder) / "replay.sqlite3"
        selection = ReplaySelection(
            (symbol.active_id, symbol.symbol, symbol.product), None, broker, us_date=DAY
        )
        store = PlanStore(path)
        try:
            workspace = ReplayWorkspace(store, dataset)
            progress = []
            view = await workspace.run_selection(
                selection, dataset, lambda n, _: progress.append(n)
            )
            self.assertEqual(progress[-1], 100)
            self.assertEqual(progress, sorted(progress))
        finally:
            store.close()
        reopened = PlanStore(path)
        self.addCleanup(reopened.close)
        workspace = ReplayWorkspace(reopened, dataset)
        self.assertEqual(len(view.reports), 2)
        self.assertIsNotNone(view.reports[0].comparison_id)
        self.assertEqual(view.reports[0].comparison_id, view.reports[1].comparison_id)
        return {r.strategy: workspace.report_chart(r.run_id) for r in view.reports}

    async def test_us_open_compares_same_candles_and_exact_entries_with_both_directions(self):
        for bearish in (False, True):
            with self.subTest(bearish=bearish):
                dataset, symbol, session, bars = us_open_fixture(bearish=bearish)
                reports = await self.compare(dataset, symbol)
                for strategy, entry_index, exit_index, pnl in (
                    (OpeningRangeStrategy.BREAKOUT, 3, 5, Decimal("0.90")),
                    (OpeningRangeStrategy.PULLBACK, 5, 8, Decimal("-1.00")),
                ):
                    result = reports[strategy]
                    report = result.report
                    self.assertEqual(result.candles.candles, bars)
                    self.assertEqual(
                        (report.window.start, report.window.end), (session.start, session.end)
                    )
                    self.assertEqual(report.opening_range.ready_at, session.range_end)
                    self.assertEqual(
                        (report.opening_range.low, report.opening_range.high), (99, 101)
                    )
                    entry = next(e for e in report.events if e.action in ("CALL", "PUT"))
                    close = next(e for e in report.events if e.code == "SETTLED")
                    self.assertEqual(entry.action, "PUT" if bearish else "CALL")
                    self.assertEqual(
                        (entry.at, entry.price), (bars[entry_index].end, bars[entry_index].close)
                    )
                    self.assertEqual(
                        (close.at, close.price), (bars[exit_index].end, bars[exit_index].close)
                    )
                    self.assertEqual((entry.expiry_at, close.pnl), (close.at, pnl))
                    self.assertEqual((report.metrics.settled, report.metrics.net_pnl), (1, pnl))
                    self.assertEqual(report.metrics.estimated_settlements, 0)
                    self.assertIs(report.status, ReplayStatus.INSUFFICIENT)

    async def test_us_open_candle_proxy_evidence_and_news_calendar(self):
        dataset, symbol, _, bars = us_open_fixture()
        proxy = await self.compare(
            replace(dataset, quotes={}, news_events=None), symbol, broker=True
        )
        for result in proxy.values():
            self.assertEqual(result.report.metrics.estimated_settlements, 1)
            self.assertIn("CALENDAR_UNAVAILABLE", {e.code for e in result.report.events})
            self.assertIn("Diagnostic results only", result.report.reason)
        blocked = await self.compare(replace(dataset, news_events=(bars[5].end,)), symbol)
        for result in blocked.values():
            self.assertEqual(result.report.metrics.settled, 0)
            self.assertIn("NEWS_WINDOW", {e.code for e in result.report.events})

    async def test_us_open_gap_blocks_setup_instead_of_building_range_from_later_bars(self):
        dataset, symbol, _, bars = us_open_fixture()
        key = symbol.active_id, FRAME
        series = dataset.series[key]
        incomplete = replace(series, candles=tuple(c for c in series.candles if c != bars[1]))
        reports = await self.compare(replace(dataset, series={key: incomplete}), symbol)
        for result in reports.values():
            self.assertIsNone(result.report.opening_range)
            self.assertEqual(result.report.metrics.signals, 0)
            self.assertIn("OR_INCOMPLETE", {e.code for e in result.report.events})

    def test_us_open_calendar_handles_dst_holidays_weekends_and_early_close_warmup(self):
        bangkok = ZoneInfo("Asia/Bangkok")
        for day, expected in ((date(2026, 3, 6), "21:30"), (date(2026, 3, 9), "20:30")):
            session = USOpenSession.for_date(day, "SPY")
            self.assertEqual(
                datetime.fromtimestamp(session.start, bangkok).strftime("%H:%M"), expected
            )
            self.assertEqual(session.end - session.start, 7200)
        for day in (date(2026, 11, 26), date(2026, 11, 28)):
            with self.assertRaisesRegex(ValueError, "trading day"):
                USOpenSession.for_date(day, "SPY")
        self.assertTrue(USOpenSession.for_date(date(2026, 11, 26), "EURUSD").fx)
        monday = USOpenSession.for_date(date(2026, 11, 30), "SPY")
        self.assertEqual(
            datetime.fromtimestamp(monday.warmup_end, bangkok).strftime("%H:%M"), "01:00"
        )
