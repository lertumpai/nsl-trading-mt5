import asyncio
import unittest
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

from support import FakeBroker

from nsl_iqoption.auth import AuthClient
from nsl_iqoption.client import IQOptionClient
from nsl_iqoption.errors import BrokerError
from nsl_iqoption.market_data import MarketSnapshot, PriceStatus
from nsl_iqoption.models import AutoOrigin, OrderInput, OrderState, Product
from nsl_iqoption.observe import ObserveStore
from nsl_iqoption.plan_store import PlanStore
from nsl_iqoption.practice import PracticeAuto, PracticeLimits
from nsl_iqoption.replay_data import ReplayDataset
from nsl_iqoption.replay_workspace import ReplayWorkspace
from nsl_iqoption.transport import WebSocketTransport


class FixtureFeed:
    def __init__(self, recording):
        self.recording = recording

    def snapshot(self, key, now):
        candles = tuple(c for c in self.recording.series[key].candles if c.end <= now)
        return MarketSnapshot(
            PriceStatus.READY, "", closed_candles=candles, confirmed_monotonic=monotonic()
        )


class PracticeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.database = Path(directory) / "orders.sqlite3"
        self.broker = FakeBroker()
        self.addAsyncCleanup(self.broker.close)
        self.dataset = ReplayDataset.load()
        self.candle_close = self.dataset.start + 45 * 60
        self.at = self.candle_close - 58
        self.broker.server_time_ms = self.at * 1000
        # Both strategies signal on the same recorded bar, with distinct cutoff priorities.
        actives = self.broker.catalog["turbo"]["actives"]
        actives["77"] = deepcopy(actives["76"])
        actives["77"].update(id=77, name="front.GBPUSD", ticker="GBPUSD")
        actives["77"]["option"]["deadtime"] = 35
        await self.broker.start()
        self.client = IQOptionClient(
            self.database,
            auth=AuthClient(
                login_url=self.broker.http_url + "/login",
                logout_url=self.broker.http_url + "/logout",
            ),
            transport=WebSocketTransport(url=self.broker.ws_url, request_timeout=0.4),
        )
        self.addAsyncCleanup(self.client.close)
        await self.client.login("fixture@example.invalid", "fixture")
        self.client.transport.clock.now = lambda: self.at
        await self.client.list_symbols(refresh=True)
        self.plans = self.enterContext(_store(PlanStore, self.database))
        self.observations = self.enterContext(_store(ObserveStore, self.database))
        workspace = ReplayWorkspace(self.plans, self.dataset)
        demo = workspace.add_demo_plans()
        self.targets = tuple(p for p in demo.plans if p.settings.active_id in ("76", "77"))
        self.ids = tuple(p.plan_id for p in self.targets)
        self.auto = PracticeAuto(
            self.database,
            self.client,
            self.plans,
            self.observations,
            lambda: self.client.transport.clock.now(),
            lambda: None,
        )
        self.addAsyncCleanup(self.auto.close)
        self.feed = FixtureFeed(self.dataset)

    def arm(self, limits=None):
        review = self.auto.review(self.ids, limits or PracticeLimits())
        return self.auto.start(review.token)

    def price_update(self, *, advance=True):
        if advance:
            self.at = self.candle_close + 2
        self.auto.prices({("76", 60), ("77", 60)}, self.feed, self.at, self.client.cached_symbols())
        return self.auto._drain_task

    async def wait_until(self, condition):
        async with asyncio.timeout(3):
            while not condition():
                await asyncio.sleep(0.005)

    async def test_binary_auto_uses_closed_signal_and_broker_minimum(self):
        self.broker.catalog["binary"]["actives"]["76"]["minimal_bet"] = "30"
        await self.client.list_symbols(refresh=True)
        fixture_plan = next(p for p in self.targets if p.settings.active_id == "76")
        settings = replace(
            fixture_plan.settings,
            product=Product.BINARY,
            expiry_minutes=15,
            risk=replace(fixture_plan.settings.risk, stake=Decimal(30), max_exposure=Decimal(60)),
        )
        plan = self.plans.save_plan("Binary Pullback", settings)
        limits = replace(
            PracticeLimits(), max_orders=1, stake_budget=Decimal(30), max_exposure=Decimal(30)
        )
        self.auto.start(self.auto.review((plan.plan_id,), limits).token)
        await self.price_update()
        (order,) = self.client.list_orders()
        self.assertEqual(
            (order.state, order.product, order.amount),
            (OrderState.ACCEPTED, Product.BINARY, Decimal(30)),
        )
        (wire,) = self.broker.orders
        self.assertEqual(wire["msg"]["body"]["option_type_id"], 1)
        self.assertEqual(wire["msg"]["body"]["direction"], "call")

    async def test_two_pairs_submit_in_cutoff_order_and_settle_with_evidence(self):
        round_id = self.arm()
        await self.price_update()
        orders = self.client.list_orders()
        self.assertEqual({o.state for o in orders}, {OrderState.ACCEPTED})
        self.assertEqual(len(orders), 2)
        messages = [e["msg"]["body"] for e in self.broker.orders]
        self.assertEqual([e["active_id"] for e in messages], [77, 76])
        self.assertEqual([e["direction"] for e in messages], ["put", "call"])
        self.assertEqual({e["user_balance_id"] for e in messages}, {10})
        self.assertEqual({o.expiration for o in orders}, {self.candle_close + 60})
        self.assertEqual({o.auto.round_id for o in orders}, {round_id})
        self.assertEqual(len({o.auto.signal_id for o in orders}), 2)
        self.assertTrue(all(o.sent_at < o.auto.cutoff_at and o.acknowledged_at for o in orders))
        await self.price_update(advance=False)
        self.assertEqual(len(self.broker.orders), 2)
        self.at += 60
        for wire, order in zip(self.broker.orders, reversed(orders), strict=True):
            position = self.broker.position(wire, order.broker_id)
            self.broker.history.append(position)
            settled = await self.client.get_order(order.local_id)
            self.assertEqual(
                (settled.state, settled.net_profit), (OrderState.SETTLED, Decimal("0.85"))
            )
            self.assertIsNotNone(settled.settled_at)
        view = self.auto.view(self.at, self.client.list_orders())
        self.assertEqual((view.settled_pairs, view.pending, view.remaining_stake), (2, 0, 4))
        self.auto.stop("Stopped by user", "Stopped")
        self.broker.history[0]["raw_event"] = {"session_token": "synthetic-export-secret"}
        report = await self.auto.report(round_id)
        self.assertIn("Verified for this round", report)
        self.assertIn("Matched settled pairs 2", report)
        self.assertIn("10001", report)
        self.assertIn("10002", report)
        self.assertNotIn("synthetic-export-secret", report)
        self.assertNotIn("user_balance_id", report)
        self.assertEqual(len(self.broker.orders), 2)
        self.broker.history[0]["invest"] = "3.00"
        self.broker.history[1].pop("expiration_time")
        report = await self.auto.report(round_id)
        self.assertIn("Insufficient evidence", report)
        self.assertIn("Mismatch stake", report)
        self.assertIn("Unverified expiry", report)
        self.assertEqual(len(self.broker.orders), 2)

    async def test_two_pairs_share_one_exposure_slot(self):
        self.arm(replace(PracticeLimits(), max_open=1))
        await self.price_update()
        self.assertEqual(len(self.broker.orders), 1)
        view = self.auto.view(self.at, self.client.list_orders())
        self.assertIn("EXPOSURE_LIMIT", [e[3] for e in view.events])

    async def test_one_submission_per_pair_leaves_other_pair_enabled(self):
        round_id = self.arm(replace(PracticeLimits(), one_per_market=True))
        existing = await self.client.prepare_order(
            OrderInput("76", Product.TURBO, "call", Decimal(1), 1)
        )
        plan = next(p for p in self.targets if p.settings.active_id == "76")
        at = self.candle_close - 60
        origin = AutoOrigin(
            round_id, plan.plan_id, plan.version, "prior-close", at, at, at, at + 30, "", ""
        )
        self.client.journal.save(
            replace(existing, auto=origin, state=OrderState.SETTLED, net_profit=Decimal(0))
        )
        await self.price_update()
        self.assertEqual([e["msg"]["body"]["active_id"] for e in self.broker.orders], [77])
        view = self.auto.view(self.at, self.client.list_orders())
        self.assertIn("ROUND_MARKET_LIMIT", [event[3] for event in view.events])

    async def test_pausing_one_plan_during_refresh_leaves_other_pair_active(self):
        self.arm()
        paused = next(p.plan_id for p in self.targets if p.settings.active_id == "77")
        entered, release = asyncio.Event(), asyncio.Event()
        refresh = self.client._load_balances

        async def delayed_refresh():
            entered.set()
            await release.wait()
            return await refresh()

        with patch.object(self.client, "_load_balances", delayed_refresh):
            task = self.price_update()
            await entered.wait()
            self.auto.set_plan_paused(paused, True)
            release.set()
            await task
        self.assertEqual([e["msg"]["body"]["active_id"] for e in self.broker.orders], [76])
        orders = self.client.list_orders()
        self.assertEqual(self.auto.view(self.at, orders).paused_plans, (paused,))
        self.auto.set_plan_paused(paused, False)
        await self.price_update(advance=False)
        self.assertEqual(len(self.broker.orders), 1)

    async def test_early_and_duplicate_settlement_cannot_regress_auto_state(self):
        self.broker.order_action = "settle_first"
        self.arm()
        await self.price_update()
        orders = self.client.list_orders()
        self.assertEqual(len(orders), 2)
        self.assertTrue(all(o.state is OrderState.SETTLED and o.acknowledged_at for o in orders))
        for wire, order in zip(self.broker.orders, reversed(orders), strict=True):
            position = self.broker.position(wire, order.broker_id, closed=False)
            self.client._on_event({"name": "position-changed", "msg": position})
        self.assertEqual(self.client.list_orders(), orders)

    async def test_missing_realized_pnl_pauses_the_practice_account(self):
        self.arm()
        manual = await self.client.prepare_order(
            OrderInput("76", Product.TURBO, "call", Decimal(1), 1)
        )
        self.client.journal.save(replace(manual, state=OrderState.SETTLED, net_profit=None))
        self.auto.maintain(self.at, self.client.list_orders())
        self.assertEqual(self.auto.view(self.at, self.client.list_orders()).status, "Paused")
        self.assertIn("no verified net P/L", self.auto.view(self.at, ()).reason)
        self.assertEqual(self.broker.orders, [])

    async def test_manual_orders_share_exposure_with_auto(self):
        manual = await self.client.prepare_order(
            OrderInput("76", Product.TURBO, "call", Decimal(1), 1)
        )
        self.arm(replace(PracticeLimits(), max_open=1))
        await self.client.submit_order(manual.local_id)
        await self.price_update()
        self.assertEqual(len(self.broker.orders), 1)
        orders = self.client.list_orders()
        self.assertEqual(orders[0].local_id, manual.local_id)
        self.assertIsNone(orders[0].auto)

    async def test_stop_while_waiting_for_refresh_blocks_all_wire_sends(self):
        self.arm()
        entered, release = asyncio.Event(), asyncio.Event()
        refresh = self.client._load_balances

        async def delayed_refresh():
            entered.set()
            await release.wait()
            return await refresh()

        with patch.object(self.client, "_load_balances", delayed_refresh):
            task = self.price_update()
            await entered.wait()
            self.auto.stop("Stopped by user", "Stopped")
            release.set()
            await task
        self.assertEqual(self.broker.orders, [])
        self.assertEqual(self.client.list_orders(), [])
        self.assertEqual(self.auto.view(self.at, ()).status, "Stopped")

    async def test_stop_during_ack_wait_preserves_dispatched_order_and_blocks_next_pair(self):
        self.broker.order_action = "late"
        self.arm()
        task = self.price_update()
        await self.wait_until(lambda: len(self.broker.orders) == 1)
        self.auto.stop("Stopped by user", "Stopped")
        await task
        self.assertEqual(len(self.broker.orders), 1)
        self.assertEqual(self.client.list_orders()[0].state, OrderState.ACCEPTED)

    async def test_cutoff_passes_while_waiting_for_refresh(self):
        self.arm()
        refresh = self.client._load_balances

        async def delayed_refresh():
            self.at = self.candle_close + 31
            return await refresh()

        with patch.object(self.client, "_load_balances", delayed_refresh):
            await self.price_update()
        self.assertEqual(self.broker.orders, [])
        view = self.auto.view(self.at, ())
        self.assertTrue(any(e[3] == "PURCHASE_WINDOW_CLOSED" for e in view.events))

    async def test_feed_must_stay_fresh_until_order_dispatch(self):
        self.arm()
        refresh = self.client._load_balances
        original_snapshot = self.feed.snapshot

        async def stale_refresh():
            self.feed.snapshot = lambda key, at: replace(
                original_snapshot(key, at), status=PriceStatus.STALE
            )
            return await refresh()

        with patch.object(self.client, "_load_balances", stale_refresh):
            await self.price_update()
        self.assertEqual(self.broker.orders, [])
        self.assertEqual(self.client.list_orders(), [])
        self.assertIn("PRICE_STALE", [event[3] for event in self.auto.view(self.at, ()).events])

    async def test_ambiguous_submission_pauses_and_only_history_can_reconcile(self):
        self.broker.order_action = "timeout"
        self.arm()
        await self.price_update()
        (order,) = self.client.list_orders()
        self.assertEqual(order.state, OrderState.UNKNOWN)
        self.assertEqual(self.auto.view(self.at, (order,)).status, "Paused")
        with self.assertRaises(BrokerError):
            self.auto.review((), PracticeLimits(), resume=True)
        self.broker.history = [self.broker.position(self.broker.orders[0], "10501")]
        resolved = await self.client.get_order(order.local_id)
        self.assertEqual(resolved.state, OrderState.SETTLED)
        self.assertEqual(resolved.broker_id, "10501")
        resume = self.auto.review((), PracticeLimits(), resume=True)
        self.assertEqual(self.auto.start(resume.token), order.auto.round_id)
        self.assertEqual(self.auto.view(self.at, (resolved,)).remaining_stake, 5)
        self.price_update(advance=False)
        self.assertEqual(len(self.broker.orders), 1)

    async def test_wrong_balance_can_neither_confirm_review_nor_use_adapter_directly(self):
        reviewed = self.auto.review(self.ids, PracticeLimits())
        self.client.select_balance("20", enable_real=True)
        with self.assertRaisesRegex(BrokerError, "select a Practice balance"):
            self.auto.start(reviewed.token)
        with self.assertRaisesRegex(BrokerError, "select a Practice balance"):
            self.auto.review(self.ids, PracticeLimits())
        self.client.select_balance("10")
        self.arm()
        refresh = self.client._load_balances

        async def switched():
            self.client.select_balance("20", enable_real=True)
            return await refresh()

        with patch.object(self.client, "_load_balances", switched):
            await self.price_update()
        self.assertEqual(self.broker.orders, [])
        self.assertIsNone(self.auto.running)

    async def test_review_token_and_current_version_are_required(self):
        with self.assertRaises(BrokerError) as error:
            self.auto.start("no-review")
        self.assertEqual(error.exception.code, "AUTO_REVIEW")
        review = self.auto.review(self.ids, PracticeLimits())
        plan = self.targets[0]
        settings = replace(plan.settings, parameters=replace(plan.settings.parameters, fast=6))
        self.plans.save_plan(
            plan.name, settings, plan_id=plan.plan_id, expected_version=plan.version
        )
        with self.assertRaises(BrokerError) as error:
            self.auto.start(review.token)
        self.assertEqual(error.exception.code, "AUTO_REVIEW")
        self.assertEqual(self.broker.orders, [])

    async def test_plans_run_without_replay_observe_or_watch_and_restart_never_rearms(self):
        self.arm()
        restored = PracticeAuto(
            self.database,
            self.client,
            self.plans,
            self.observations,
            lambda: self.at,
            lambda: None,
        )
        self.addAsyncCleanup(restored.close)
        self.assertEqual(restored.view(self.at, ()).status, "Paused")
        self.assertFalse(restored.targets)
        self.assertEqual(self.plans.recent_runs(), ())
        self.assertEqual(self.observations.view("123").runs, ())
        await self.price_update()
        self.assertEqual(len(self.broker.orders), 2)

    async def test_passed_round_max_orders_and_time_stop_further_signals(self):
        self.arm(replace(PracticeLimits(), max_orders=1))
        await self.price_update()
        self.assertEqual(len(self.broker.orders), 1)
        self.assertEqual(self.auto.view(self.at, self.client.list_orders()).status, "Finished")
        self.arm(replace(PracticeLimits(), minutes=1))
        self.at += 61
        self.auto.maintain(self.at, self.client.list_orders())
        self.assertIn("time limit", self.auto.view(self.at, ()).reason)
        self.assertEqual(len(self.broker.orders), 1)


@contextmanager
def _store(factory, database):
    store = factory(database)
    try:
        yield store
    finally:
        store.close()
