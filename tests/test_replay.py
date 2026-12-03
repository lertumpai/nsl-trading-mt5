import asyncio
import json
import unittest
from dataclasses import replace
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from nsl_iqoption.errors import BrokerError
from nsl_iqoption.models import Product
from nsl_iqoption.plan_store import PlanStore
from nsl_iqoption.plans import PlanSettings, Strategy, TradePlan
from nsl_iqoption.replay import ReplayCriteria, ReplayStatus, ReplayWindow, run_replay
from nsl_iqoption.replay_data import ReplayDataset


class ReplayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.data = ReplayDataset.load()
        self.window = ReplayWindow(self.data.start, self.data.start + 1_800, self.data.end)
        self.criteria = ReplayCriteria()
        self.market = self.data.markets[0]
        self.plan = TradePlan(
            "test-plan",
            "EURUSD Pullback",
            1,
            PlanSettings(*self.market.key, 60, 1, Strategy.PULLBACK),
        )

    async def run_plan(self, data=None, criteria=None):
        return await run_replay(
            self.plan, data or self.data, self.window, criteria or self.criteria
        )

    async def test_both_strategies_replay_five_pairs_deterministically(self):
        signals = set()
        for strategy in Strategy:
            markets = [market for market in self.data.markets if market.product is Product.TURBO]
            self.assertEqual(len(markets), 5)
            for market in markets:
                with self.subTest(strategy=strategy, pair=market.symbol):
                    self.plan = replace(
                        self.plan, settings=PlanSettings(*market.key, 60, 1, strategy)
                    )
                    first = await self.run_plan()
                    second = await self.run_plan()
                    self.assertEqual(first.metrics, second.metrics)
                    self.assertEqual(first.events, second.events)
                    self.assertIs(first.status, ReplayStatus.PASSED)
                    self.assertGreater(first.metrics.settled, 0)
                    self.assertEqual(first.metrics.estimated_settlements, 0)
                    signals.update(e.action for e in first.events)
        self.assertTrue({"CALL", "PUT", "Wait"} <= signals)

    async def test_unclosed_and_future_candles_do_not_change_prior_decisions(self):
        key = (self.market.active_id, 60)
        series = self.data.series[key]
        original = await self.run_plan()
        boundary = self.window.start + 1_800
        changed = tuple(
            candle if candle.end <= boundary else replace(candle, close=candle.high)
            for candle in series.candles
        )
        partial = replace(series, candles=changed, server_time=self.data.end - 90)
        result = await self.run_plan(replace(self.data, series={**self.data.series, key: partial}))
        self.assertEqual(
            [e for e in original.events if e.at <= boundary],
            [e for e in result.events if e.at <= boundary],
        )
        self.assertTrue(
            any(e.code == "DATA_GAP" and e.at > partial.server_time for e in result.events)
        )
        self.assertLess(result.metrics.coverage, original.metrics.coverage)

    async def test_missing_required_inputs_are_reported_and_proxies_marked(self):
        exact = replace(self.data, quotes={})
        missing = await self.run_plan(exact)
        self.assertIs(missing.status, ReplayStatus.INSUFFICIENT)
        self.assertIn("ENTRY_QUOTE_MISSING", {e.code for e in missing.events})
        proxies = await self.run_plan(exact, replace(self.criteria, allow_candle_proxies=True))
        self.assertGreater(proxies.metrics.settled, 0)
        self.assertEqual(proxies.metrics.estimated_settlements, proxies.metrics.settled)
        for field, value, reason in (
            ("payout_percent", None, "PAYOUT_MISSING"),
            ("expiration_seconds", (), "EXPIRY_DATA_MISSING"),
        ):
            market = replace(
                self.market, windows=(replace(self.market.windows[0], **{field: value}),)
            )
            report = await self.run_plan(
                replace(self.data, markets=(market, *self.data.markets[1:]))
            )
            self.assertIs(report.status, ReplayStatus.INSUFFICIENT)
            self.assertIn(reason, {e.code for e in report.events})

    async def test_missing_expiry_quote_keeps_stake_reserved(self):
        report = await self.run_plan()
        first = next(event for event in report.events if event.action == "CALL")
        quotes = {active: prices.copy() for active, prices in self.data.quotes.items()}
        del quotes[self.market.active_id][first.expiry_at]
        incomplete = await self.run_plan(replace(self.data, quotes=quotes))
        self.assertEqual(incomplete.metrics.unresolved, 1)
        self.assertIs(incomplete.status, ReplayStatus.INSUFFICIENT)
        self.assertIn("SETTLEMENT_UNRESOLVED", {e.code for e in incomplete.events})

    async def test_coverage_and_financial_criteria_have_distinct_outcomes(self):
        incomplete = await self.run_plan(criteria=replace(self.criteria, min_settled=999))
        self.assertIs(incomplete.status, ReplayStatus.INSUFFICIENT)
        failed = await self.run_plan(criteria=replace(self.criteria, min_net_pnl=Decimal(99)))
        self.assertIs(failed.status, ReplayStatus.FAILED)

    async def test_fixture_exercises_warmup_invalidation_and_risk_skips(self):
        market = next(market for market in self.data.markets if market.symbol == "USDCAD")
        self.plan = replace(self.plan, settings=PlanSettings(*market.key, 60, 1, Strategy.PULLBACK))
        self.window = ReplayWindow(self.data.start, self.data.start, self.data.end)
        report = await self.run_plan()
        self.assertTrue({"WARMING_UP", "PULLBACK_INVALIDATED"} <= {e.code for e in report.events})
        self.plan = replace(
            self.plan,
            settings=replace(
                self.plan.settings,
                strategy=Strategy.TREND,
                risk=replace(self.plan.settings.risk, cooldown_seconds=300),
            ),
        )
        constrained = await self.run_plan()
        self.assertIn("COOLDOWN", {e.code for e in constrained.events})
        self.assertGreater(constrained.metrics.skipped, 0)

    async def test_cancel_returns_a_partial_report(self):
        def cancel_at_first_bar(step, total):
            self.assertEqual(step, 1)
            asyncio.current_task().cancel()

        report = await asyncio.create_task(
            run_replay(self.plan, self.data, self.window, self.criteria, cancel_at_first_bar)
        )
        self.assertIs(report.status, ReplayStatus.CANCELLED)
        self.assertEqual(len(report.events), 1)

    async def test_reopen_preserves_result_and_plan_revision(self):
        folder = self.enterContext(TemporaryDirectory())
        path = Path(folder) / "application.sqlite3"
        store = PlanStore(path)
        try:
            saved = store.save_plan(self.plan.name, self.plan.settings)
            report = await run_replay(saved, self.data, self.window, self.criteria)
            store.save_run(report)
            renamed = store.save_plan(
                "Renamed", saved.settings, plan_id=saved.plan_id, expected_version=1
            )
            self.assertEqual(renamed.version, 1)
            revised = store.save_plan(
                "Renamed",
                replace(saved.settings, expiry_minutes=2),
                plan_id=saved.plan_id,
                expected_version=1,
            )
            self.assertEqual(revised.version, 2)
            with self.assertRaises(ValueError):
                store.save_plan(
                    "Stale editor", saved.settings, plan_id=saved.plan_id, expected_version=1
                )
        finally:
            store.close()
        reopened = PlanStore(path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.plans(), (revised,))
        self.assertEqual(reopened.read_run(report.run_id), report)
        self.assertEqual(reopened.recent_runs()[0].plan_version, 1)
        with self.assertRaises(ValueError):
            reopened.archive_plan(revised.plan_id, expected_version=1)
        reopened.archive_plan(revised.plan_id, expected_version=2)
        self.assertEqual(reopened.plans(), ())
        self.assertEqual(reopened.read_run(report.run_id), report)
        self.assertEqual(reopened.version_settings(saved.plan_id, 1), saved.settings)
        with self.assertRaises(ValueError):
            reopened.save_plan(
                "Deleted", revised.settings, plan_id=revised.plan_id, expected_version=2
            )

    async def test_duplicate_candles_are_rejected_on_import(self):
        contents = (
            files("nsl_iqoption").joinpath("data", "replay-demo.json").read_text(encoding="utf-8")
        )
        data = json.loads(contents)
        bars = data["series"][0]["candles"]
        bars.append(bars[-1])
        folder = self.enterContext(TemporaryDirectory())
        path = Path(folder) / "duplicate.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(BrokerError, "duplicate candle"):
            ReplayDataset.load(path)
