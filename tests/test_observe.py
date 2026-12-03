import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from nsl_iqoption.market_data import MarketSnapshot, PriceStatus
from nsl_iqoption.models import Candle
from nsl_iqoption.observe import ObserveCriteria, Observer, ObserveStore, resolve_market
from nsl_iqoption.plans import PlanSettings, Strategy, TradePlan
from nsl_iqoption.replay import ReplayCriteria, ReplayStatus, ReplayWindow, run_replay
from nsl_iqoption.replay_data import ReplayDataset
from nsl_iqoption.risk import RiskSnapshot
from nsl_iqoption.technical import evaluate


class ObserveTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store = ObserveStore(Path(directory) / "observe.sqlite3")
        self.addCleanup(self.store.close)
        self.observer = Observer(self.store)
        self.observer.sync(("123", "10"))
        dataset = ReplayDataset.load()
        fixture = dataset.markets[0]
        self.plan = TradePlan(
            "test-plan", "Replay-passed", 1, PlanSettings(*fixture.key, 60, 1, Strategy.PULLBACK)
        )
        self.report = await run_replay(
            self.plan,
            dataset,
            ReplayWindow(dataset.start, dataset.start + 1_800, dataset.end),
            ReplayCriteria(),
        )
        self.assertIs(self.report.status, ReplayStatus.PASSED)
        self.close = dataset.start + 45 * 60
        self.market = replace(fixture.at(self.close), active_id="999")
        series = dataset.series[fixture.active_id, 60]
        self.candles = tuple(c for c in series.candles if c.end <= self.close)
        self.price = MarketSnapshot(
            PriceStatus.READY,
            "Fresh candles",
            closed_candles=self.candles,
            confirmed_monotonic=monotonic(),
        )
        self.account = RiskSnapshot(Decimal(100), Decimal(0), 0, Decimal(0))

    def start(self):
        self.assertTrue(
            self.observer.start(
                self.plan, self.report, self.market, ObserveCriteria(), self.close - 1
            )
        )
        return self.observer.active[self.plan.plan_id]

    def evaluate(self, activity, *, now, price=None, catalog_stale=False):
        return self.observer.price(
            activity,
            price or self.price,
            self.market,
            lambda: self.account,
            now,
            catalog_stale=catalog_stale,
        )

    def test_replay_gate_and_unambiguous_synthetic_binding(self):
        self.assertIs(resolve_market(self.plan, self.report, (self.market,)), self.market)
        self.assertIsNone(
            resolve_market(self.plan, replace(self.report, synthetic=False), (self.market,))
        )
        self.assertIsNone(
            resolve_market(
                self.plan, self.report, (self.market, replace(self.market, active_id="998"))
            )
        )
        self.assertFalse(
            self.observer.start(
                replace(self.plan, version=2),
                self.report,
                self.market,
                ObserveCriteria(),
                self.close - 1,
            )
        )

    def test_once_per_closed_bar_and_evidence_matches_the_replay_strategy(self):
        activity = self.start()
        saved, sample = self.evaluate(activity, now=self.close + 1)
        self.assertTrue(saved)
        event = self.observer.view("123").events[0]
        self.assertEqual(sample[0], event.signal_id)
        self.assertEqual((event.action, event.direction), ("Would enter", "CALL"))
        self.assertEqual(event.cutoff_at, self.close + 30)
        evidence = self.store.detail("123", event.signal_id)
        indicator = evaluate(
            self.plan.settings, [Candle(**row) for row in evidence["candles"]], event.candle_close
        )
        self.assertEqual(indicator.code, evidence["signal"]["code"])
        self.assertEqual(indicator.direction, event.direction)
        self.assertFalse(self.evaluate(activity, now=self.close + 2)[0])
        with self.assertRaises(ValueError):
            self.store.detail("other", event.signal_id)
        self.assertEqual(self.observer.view("other").events, ())

    def test_late_bar_does_not_roll_to_the_next_expiry(self):
        activity = self.start()
        self.evaluate(activity, now=self.close + 31)
        event = self.observer.view("123").events[0]
        self.assertEqual((event.action, event.reason), ("Skip", "PURCHASE_WINDOW_CLOSED"))
        self.assertEqual(event.expiry_at, self.close + 60)
        self.assertEqual(event.cutoff_at, self.close + 30)
        self.assertEqual(activity.run.timely, 0)

    def test_stale_updates_are_deduplicated_and_connection_change_pauses(self):
        activity = self.start()
        price = replace(self.price, status=PriceStatus.STALE, reason="Broker price timed out.")
        self.assertTrue(self.evaluate(activity, now=self.close + 1, price=price)[0])
        self.assertFalse(self.evaluate(activity, now=self.close + 2, price=price)[0])
        self.assertEqual(self.observer.view("123").events[0].reason, "PRICE_STALE")
        self.assertTrue(self.observer.sync(None))
        self.assertEqual(self.observer.active, {})
        self.observer.sync(("123", "10"))
        stopped = self.observer.view("123").runs[0]
        self.assertIsNotNone(stopped.ended_at)
        self.assertEqual(stopped.result(stopped.ended_at), "Insufficient evidence")
        resumed = self.start()
        self.assertFalse(self.evaluate(resumed, now=self.close + 2)[0])
