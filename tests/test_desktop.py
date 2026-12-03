import asyncio
import os
import threading
import time
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QDate, QDateTime, QItemSelectionModel, QObject, Qt, QTimer, Signal
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QFileDialog, QLineEdit, QMessageBox

    from nsl_iqoption.desktop import DASHBOARD_PAGE, PLANS_PAGE, TradingWindow
    from nsl_iqoption.gui_widgets import ReviewDialog
    from nsl_iqoption.gui_worker import BrokerWorker

    QT_AVAILABLE = True
except ModuleNotFoundError:
    QT_AVAILABLE = False

from support import FIXTURE
from test_opening_range import DAY, us_open_fixture

from nsl_iqoption.credentials import CredentialStoreError, SavedLogin
from nsl_iqoption.errors import BrokerError
from nsl_iqoption.gui_state import DesktopSnapshot, LiveOrderResult
from nsl_iqoption.journal import OrderJournal
from nsl_iqoption.market_data import PriceStatus, RecordedCandleSource
from nsl_iqoption.models import (
    AuthChallenge,
    Balance,
    Candle,
    CandleSeries,
    CandleUpdate,
    Order,
    OrderState,
    Product,
    Session,
    SessionState,
    SymbolCatalog,
)
from nsl_iqoption.opening_range import OpeningRangeStrategy
from nsl_iqoption.protocol import expiration_for, parse_symbols
from nsl_iqoption.replay_data import ReplayDataset

if QT_AVAILABLE:

    class FakeWorker(QObject):
        can_remember_login = False
        ready = Signal()
        snapshot = Signal(object)
        completed = Signal(str, object, object)
        chart_updated = Signal(str, int, object, object)
        watchlist_updated = Signal(str, object)
        position_results_updated = Signal(str, object)
        replay_progress = Signal(int, str)
        observe_updated = Signal(object)
        finished = Signal()

        def __init__(self):
            super().__init__()
            self.requests = []
            self.chart_requests = []

        def request(self, operation, **payload):
            if operation == "chart":
                self.chart_requests.append(payload)
                return True
            self.requests.append((operation, payload))
            return True

        def isRunning(self):
            return False


def app():
    instance = QApplication.instance() or QApplication([])
    instance.setStyle("Fusion")
    return instance


@unittest.skipUnless(QT_AVAILABLE, "Install the gui extra to run Qt desktop tests")
class DesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = app()

    def setUp(self):
        self.worker = FakeWorker()
        self.window = TradingWindow(self.worker)
        self.window.show()
        self.worker.ready.emit()
        self.connected = DesktopSnapshot(
            state=SessionState.CONNECTED,
            user_id="123",
            selected_balance_id="10",
            balances=(
                Balance("10", "practice", "USD", Decimal(100), 2),
                Balance("20", "real", "USD", Decimal(50), 2),
            ),
            symbols=parse_symbols(FIXTURE),
            server_time=2_000_000_000,
            sampled_at=time.monotonic(),
            catalog_at=time.time(),
            catalog_stale=False,
        )
        self.order = Order(
            "local-1",
            "123",
            "10",
            "practice",
            "USD",
            "76",
            "EURUSD-OTC",
            Product.TURBO,
            "call",
            Decimal("1.00"),
            1,
            2_000_000_040,
            2_000_000_000,
        )
        self.app.processEvents()

    def tearDown(self):
        self.window.close()
        self.app.processEvents()

    def connect(self):
        self.worker.snapshot.emit(self.connected)
        self.app.processEvents()

    def ticket(self):
        self.connect()
        self.window.market_table.selectRow(1)
        self.window.call_button.click()
        self.window.amount.setText("1.00")
        self.app.processEvents()

    def test_initial_state_cannot_prepare_or_submit(self):
        self.assertFalse(self.window.review_button.isEnabled())
        self.assertFalse(self.window.refresh_markets.isEnabled())
        self.assertEqual(self.worker.requests, [])

    def test_login_masks_and_clears_password(self):
        self.assertEqual(self.window.password.echoMode(), QLineEdit.EchoMode.Password)
        self.window.identifier.setText("synthetic@example.invalid")
        self.window.password.setText("synthetic-password")
        self.window.login_button.click()
        self.assertEqual(self.window.password.text(), "")
        self.assertEqual(self.worker.requests[0][0], "login")
        self.assertNotIn("synthetic-password", self.window.notice.text())

    def test_product_selection_uses_separate_binary_turbo_metadata(self):
        self.connect()
        self.window.market_table.selectRow(0)
        self.assertEqual(self.window._selected_symbol().product, Product.BINARY)
        self.assertEqual(
            [self.window.duration.itemData(i) for i in range(self.window.duration.count())],
            [1, 2, 5, 15, 30],
        )
        self.assertEqual(self.window._ticket_symbol().product, Product.TURBO)
        self.window.duration.setCurrentIndex(self.window.duration.findData(15))
        self.assertEqual(self.window._ticket_symbol().product, Product.BINARY)
        self.window.market_table.selectRow(1)
        self.assertEqual(self.window._selected_symbol().product, Product.TURBO)
        self.assertEqual(self.window.duration.itemData(0), 1)

    def test_one_minute_from_binary_row_routes_to_turbo(self):
        self.connect()
        self.window.market_table.selectRow(0)
        self.window.call_button.click()
        self.window.amount.setText("1.00")
        self.window.review_button.click()
        order_input = self.worker.requests[-1][1]["order_input"]
        self.assertEqual((order_input.duration_minutes, order_input.product), (1, Product.TURBO))

    def test_chart_timeframes_do_not_change_trade_expiry(self):
        self.ticket()
        for seconds in (60, 300, 900, 3600, 86400):
            self.window.timeframe_buttons[seconds].click()
            self.assertEqual(
                self.worker.chart_requests[-1], {"active_id": "76", "timeframe": seconds}
            )
            self.assertEqual(self.window.duration.currentData(), 1)
            self.assertEqual(self.window._ticket_symbol().product, Product.TURBO)
        self.assertEqual(self.worker.requests, [])

    def test_old_chart_reply_is_ignored_and_disconnect_clears_data(self):
        self.ticket()
        series = CandleSeries(
            "76",
            60,
            (Candle(1_999_999_920, 1_999_999_980, Decimal(1), Decimal(2), Decimal(1), Decimal(2)),),
            2_000_000_000,
        )
        self.worker.chart_updated.emit("76", 60, series, None)
        self.assertIs(self.window.chart.series, series)
        self.window.timeframe_buttons[300].click()
        self.worker.chart_updated.emit("76", 60, series, None)
        self.assertIsNone(self.window.chart.series)
        self.worker.snapshot.emit(replace(self.connected, state=SessionState.RECONNECTING))
        self.assertIsNone(self.window.chart.series)
        self.assertEqual(self.worker.chart_requests[-1], {"active_id": None})

    def test_chart_error_does_not_disable_trading_or_release_trade_request(self):
        self.ticket()
        self.window._busy = True
        self.worker.chart_updated.emit("76", 60, None, ("NETWORK_TIMEOUT", "Timed out."))
        self.assertTrue(self.window._busy)
        self.assertIn("Timed out", self.window.chart_status.text())
        self.window._busy = False
        self.window._controls()
        self.assertTrue(self.window.review_button.isEnabled())

    def test_payout_and_amount_shortcuts_use_product_and_currency(self):
        self.connect()
        symbols = tuple(
            replace(s, payout_percent=Decimal(85) if s.product is Product.TURBO else Decimal(70))
            for s in self.connected.symbols
        )
        self.worker.snapshot.emit(replace(self.connected, symbols=symbols))
        self.window.market_table.selectRow(0)
        self.window.amount.setText("1.00")
        self.assertIn("0.85 USD", self.window.profit_hint.text())
        self.window.duration.setCurrentIndex(self.window.duration.findData(15))
        self.assertIn("0.70 USD", self.window.profit_hint.text())
        self.window._adjust_amount("double")
        self.assertEqual(self.window.amount.text(), "2.00")
        self.worker.snapshot.emit(replace(self.connected, catalog_stale=True))
        self.assertEqual(self.window.profit_hint.text(), "Profit if successful: —")

    def test_amount_shortcuts_round_inside_broker_limits(self):
        self.ticket()
        symbols = tuple(
            replace(s, min_stake=Decimal("1.001"), max_stake=Decimal("4.999"))
            for s in self.connected.symbols
        )
        self.worker.snapshot.emit(replace(self.connected, symbols=symbols))
        self.window._adjust_amount("half")
        self.assertEqual(self.window.amount.text(), "1.01")
        self.window.amount.setText("4.99")
        self.window._adjust_amount("double")
        self.assertEqual(self.window.amount.text(), "4.99")

    def test_search_and_otc_filters_do_not_change_broker_data(self):
        self.connect()
        self.window.search.setText("EURUSD-OTC")
        self.assertEqual(self.window.market_table.rowCount(), 2)
        self.window.otc_filter.setCurrentIndex(2)
        self.assertEqual(self.window.market_table.rowCount(), 0)
        self.assertEqual(len(self.window.snapshot.symbols), 3)

    def test_search_replaces_same_row_in_chart_and_order_ticket(self):
        binary = self.connected.symbols[0]
        previous = replace(
            binary, active_id="200", symbol="ASML.AS", display_name="ASML", otc=False
        )
        wanted = replace(binary, active_id="201", symbol="EURUSD", display_name="EURUSD", otc=False)
        self.worker.snapshot.emit(replace(self.connected, symbols=(previous, wanted)))
        self.app.processEvents()
        markets = self.window.market_table
        markets.selectRow(0)
        self.assertEqual(self.window._ticket_symbol().symbol, "ASML.AS")
        self.window.search.setText("eurusd")
        self.assertEqual(markets.rowCount(), 1)
        self.assertEqual(self.window._ticket_symbol().symbol, "EURUSD")
        cell = markets.visualItemRect(markets.item(0, 0)).center()
        QTest.mouseClick(markets.viewport(), Qt.MouseButton.LeftButton, pos=cell)
        self.assertEqual(self.window.chart_title.text(), "EURUSD · 1m")
        self.assertEqual(self.window.market_name.text(), "EURUSD")
        self.assertEqual(self.worker.chart_requests[-1], {"active_id": "201", "timeframe": 60})
        self.window.call_button.click()
        self.window.amount.setText("1.00")
        self.window.review_button.click()
        self.assertEqual(self.worker.requests[-1][1]["order_input"].symbol, "201")
        self.window.search.setText("no results")
        self.assertIsNone(self.window._ticket_symbol())
        self.assertFalse(self.window.review_button.isEnabled())

    def test_live_result_repaints_open_order_then_uses_broker_pnl(self):
        order = replace(
            self.order,
            state=OrderState.ACCEPTED,
            entry_price=Decimal("1.11"),
            payout_percent=Decimal(85),
        )
        snapshot = replace(self.connected, orders=(order,))
        self.worker.snapshot.emit(snapshot)
        self.app.processEvents()
        self.window.market_table.selectRow(1)
        self.window.order_table.selectRow(0)
        self.worker.position_results_updated.emit(
            "123",
            (LiveOrderResult(order.local_id, Decimal("1.12"), Decimal("0.01"), Decimal("0.85")),),
        )
        self.app.processEvents()
        self.assertEqual(self.window.order_table.item(0, 6).text(), "≈ +0.85 USD")
        self.assertIn("≈ +0.85 USD", self.window.positions_hint.text())
        self.assertIn("Entry 1.11 · Latest 1.12", self.window.order_detail.toPlainText())
        self.worker.position_results_updated.emit(
            "123",
            (LiveOrderResult(order.local_id, Decimal("1.10"), Decimal("-0.01"), Decimal(-1)),),
        )
        self.app.processEvents()
        self.assertEqual(self.window.order_table.item(0, 6).text(), "≈ -1.00 USD")
        self.worker.snapshot.emit(
            replace(
                snapshot,
                orders=(replace(order, state=OrderState.SETTLED, net_profit=Decimal("0.85")),),
            )
        )
        self.app.processEvents()
        self.assertEqual(self.window.order_table.item(0, 6).text(), "+0.85 USD")

    def test_closed_product_cannot_prepare(self):
        self.connect()
        self.window.market_table.selectRow(2)
        self.assertFalse(self.window.review_button.isEnabled())
        self.assertFalse(self.window.amount.isEnabled())

    def test_ticket_prepares_but_does_not_submit(self):
        self.ticket()
        self.assertTrue(self.window.review_button.isEnabled())
        self.window.review_button.click()
        self.assertEqual([name for name, _ in self.worker.requests], ["prepare"])
        order_input = self.worker.requests[0][1]["order_input"]
        self.assertEqual(order_input.product, Product.TURBO)
        self.assertEqual(order_input.amount, Decimal("1.00"))

    def test_cancel_review_sends_no_order(self):
        self.connect()
        QTimer.singleShot(0, lambda: self.window._review.cancel_button.click())
        self.window._completed("prepare", self.order, None)
        self.assertEqual(self.worker.requests, [])

    def test_confirm_review_submits_exact_intent_once(self):
        self.connect()
        QTimer.singleShot(0, lambda: self.window._review.submit_button.click())
        self.window._completed("prepare", self.order, None)
        self.assertEqual(
            self.worker.requests,
            [("submit", {"local_id": "local-1", "acknowledge_unknown": False})],
        )
        self.assertTrue(self.window._busy)
        self.assertFalse(self.window.review_button.isEnabled())

    def test_expired_review_disables_submission(self):
        self.connect()
        dialog = ReviewDialog(
            replace(self.order, expiration=2_000_000_020),
            30,
            lambda: self.window.snapshot,
            self.window,
        )
        self.assertFalse(dialog.submit_button.isEnabled())
        dialog.close()

    def test_real_balance_requires_explicit_enable(self):
        self.connect()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            self.window.balance_combo.setCurrentIndex(1)
        self.assertEqual(self.worker.requests, [])
        self.assertEqual(self.window.balance_combo.currentData(), "10")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.window.balance_combo.setCurrentIndex(1)
        self.assertEqual(
            self.worker.requests, [("balance", {"balance_id": "20", "enable_real": True})]
        )

    def test_unknown_order_gate_survives_tab_changes(self):
        self.ticket()
        self.window._navigate(1)
        unknown = replace(self.order, state=OrderState.UNKNOWN)
        self.worker.snapshot.emit(replace(self.connected, orders=(unknown,)))
        self.window._navigate(0)
        self.assertFalse(self.window.review_button.isEnabled())
        self.window.ack_unknown.setChecked(True)
        self.assertTrue(self.window.review_button.isEnabled())

    def test_disconnect_disables_ticket(self):
        self.ticket()
        self.worker.snapshot.emit(replace(self.connected, state=SessionState.RECONNECTING))
        self.assertFalse(self.window.review_button.isEnabled())
        self.assertFalse(self.window.refresh_markets.isEnabled())

    def test_errors_are_visible_and_controls_are_released(self):
        self.window._busy = True
        self.window._completed("login", None, ("INVALID_CREDENTIALS", "Login failed."))
        self.assertFalse(self.window._busy)
        self.assertIn("Login failed", self.window.notice.text())
        self.assertTrue(self.window.login_button.isEnabled())

    def test_failed_balance_selection_restores_actual_account(self):
        self.connect()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.window.balance_combo.setCurrentIndex(1)
        self.window._completed("balance", None, ("ACCOUNT_UNAVAILABLE", "Balance unavailable."))
        self.assertEqual(self.window.balance_combo.currentData(), "10")

    def test_unknown_acknowledgement_cannot_cross_balances(self):
        self.connect()
        frozen_real_order = replace(self.order, balance_id="20", mode="real")
        QTimer.singleShot(0, lambda: self.window._review.submit_button.click())
        self.window._show_review(frozen_real_order, acknowledge_unknown=True)
        self.assertFalse(self.worker.requests[0][1]["acknowledge_unknown"])


class ThreadBoundClient:
    """Fails if the GUI touches broker models/journal from its own thread."""

    def __init__(self):
        self.owner = threading.get_ident()
        self.state = SessionState.DISCONNECTED
        self.user_id = None
        self.selected_balance_id = None
        self.balances = []
        self.transport = SimpleNamespace(clock=SimpleNamespace(now=lambda: 2_000_000_000))
        self.closed = False
        self.chart_calls = []
        self.canceled_charts = []

    def check_thread(self):
        if threading.get_ident() != self.owner:
            raise RuntimeError("Broker accessed from UI thread")

    def cached_symbols(self):
        self.check_thread()

    def list_orders(self):
        self.check_thread()
        return []

    async def login(self, identifier, secret):
        self.check_thread()
        await asyncio.sleep(30 if secret == "slow" else 0.01)
        if secret == "invalid":
            raise BrokerError("INVALID_CREDENTIALS", "Login failed.")
        self.state = SessionState.CONNECTED
        self.user_id = "123"
        return Session("123", None, self.state)

    async def get_candles(self, active_id, timeframe):
        self.check_thread()
        self.chart_calls.append((active_id, timeframe))
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.canceled_charts.append((active_id, timeframe))
            raise

    async def close(self):
        self.check_thread()
        self.closed = True


@unittest.skipUnless(QT_AVAILABLE, "Install the gui extra to run Qt worker tests")
class WorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = app()

    def setUp(self):
        self.clients = []

        def factory():
            client = ThreadBoundClient()
            self.clients.append(client)
            return client

        directory = self.enterContext(TemporaryDirectory())
        self.worker = BrokerWorker(Path(directory) / "orders.sqlite3", client_factory=factory)
        self.ready = False
        self.results = []
        self.worker.ready.connect(self.mark_ready)
        self.worker.completed.connect(lambda *values: self.results.append(values))
        self.worker.start()
        self.wait_until(lambda: self.ready)

    def mark_ready(self):
        self.ready = True

    def wait_until(self, condition):
        deadline = time.monotonic() + 3
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.002)
        self.assertTrue(condition())

    def tearDown(self):
        self.worker.shutdown()
        self.worker.wait(3000)
        self.assertFalse(self.worker.isRunning())
        self.assertTrue(self.clients[0].closed)

    def test_login_runs_on_worker_thread(self):
        self.worker.request("login", identifier="synthetic", secret="synthetic")
        self.wait_until(lambda: bool(self.results))
        self.assertNotEqual(self.clients[0].owner, threading.get_ident())
        self.assertIsNone(self.results[0][2])

    def test_errors_cross_thread_as_sanitized_values(self):
        self.worker.request("login", identifier="synthetic", secret="invalid")
        self.wait_until(lambda: bool(self.results))
        self.assertEqual(self.results[0][2], ("INVALID_CREDENTIALS", "Login failed."))
        self.assertNotIn("invalid", repr(self.results[0][1]))

    def test_shutdown_cancels_pending_request_and_closes_client(self):
        self.worker.request("login", identifier="synthetic", secret="slow")
        self.wait_until(lambda: self.worker._active is not None)
        self.worker.shutdown()
        self.worker.wait(3000)
        self.assertFalse(self.worker.isRunning())
        self.assertTrue(self.clients[0].closed)

    def test_slow_chart_does_not_block_commands_and_latest_watch_cancels_previous(self):
        self.worker.request("login", identifier="synthetic", secret="synthetic")
        self.wait_until(lambda: len(self.results) == 1)
        self.worker.request("chart", active_id="76", timeframe=60)
        self.wait_until(lambda: bool(self.clients[0].chart_calls))
        self.worker.request("login", identifier="synthetic", secret="synthetic")
        self.wait_until(lambda: len(self.results) == 2)
        self.worker.request("chart", active_id="76", timeframe=300)
        self.wait_until(lambda: len(self.clients[0].chart_calls) == 2)
        self.assertEqual(self.clients[0].canceled_charts, [("76", 60)])
        self.worker.request("chart", active_id=None)
        self.wait_until(lambda: len(self.clients[0].canceled_charts) == 2)
        self.assertEqual(self.clients[0].canceled_charts[-1], ("76", 300))

    def test_shutdown_cancels_chart_before_closing_broker(self):
        self.worker.request("login", identifier="synthetic", secret="synthetic")
        self.wait_until(lambda: bool(self.results))
        self.worker.request("chart", active_id="76", timeframe=60)
        self.wait_until(lambda: bool(self.clients[0].chart_calls))
        self.worker.shutdown()
        self.worker.wait(3000)
        self.assertFalse(self.worker.isRunning())
        self.assertEqual(self.clients[0].canceled_charts, [("76", 60)])


class WatchFixtureClient(ThreadBoundClient):
    def __init__(self):
        super().__init__()
        self.source = RecordedCandleSource(
            Path(__file__).parent / "fixtures" / "watch_candles.json"
        )
        binary, turbo, _ = parse_symbols(FIXTURE)
        extra = tuple(
            replace(turbo, active_id=active_id, symbol=pair, display_name=pair, otc=False)
            for active_id, pair in (
                ("77", "GBPUSD"),
                ("78", "USDJPY"),
                ("79", "AUDUSD"),
                ("80", "USDCAD"),
            )
        )
        self.catalog = SymbolCatalog(
            (replace(binary, payout_percent=Decimal(75)), turbo, *extra), 2_000_000_001, False
        )
        self.orders = []
        self.submissions = []
        self.price_listeners = {}
        self.login_attempts = []

    def cached_symbols(self):
        self.check_thread()
        return self.catalog if self.state is SessionState.CONNECTED else None

    async def login(self, identifier, secret):
        self.login_attempts.append(SavedLogin(identifier, secret))
        if secret == "verification":
            self.state = SessionState.CHALLENGE_REQUIRED
            return AuthChallenge("fixture-otp", "otp", "Account verification required.")
        await super().login(identifier, secret)
        self.balances = [Balance("10", "practice", "USD", Decimal(100), 2)]
        self.selected_balance_id = "10"
        return Session(self.user_id, self.selected_balance_id, self.state)

    async def list_symbols(self, *, refresh):
        self.check_thread()
        return self.catalog

    async def get_candles(self, active_id, timeframe):
        self.check_thread()
        self.chart_calls.append((active_id, timeframe))
        await asyncio.sleep(0.02)
        return await self.source(active_id, timeframe)

    async def listen_candles(self, active_id, timeframe, receive):
        self.check_thread()
        key = (active_id, timeframe)
        self.price_listeners[key] = receive
        try:
            await asyncio.Future()
        finally:
            del self.price_listeners[key]

    def push(self, key, *updates):
        self.check_thread()
        for update in updates:
            self.price_listeners[key](update)

    def list_orders(self):
        self.check_thread()
        return self.orders

    async def prepare_order(self, order_input, *, acknowledge_unknown):
        self.check_thread()
        symbol = next(
            s
            for s in self.catalog.symbols
            if s.active_id == order_input.symbol and s.product is order_input.product
        )
        now = self.transport.clock.now()
        order = Order(
            "fixture-order",
            self.user_id,
            self.selected_balance_id,
            "practice",
            "USD",
            symbol.active_id,
            symbol.symbol,
            symbol.product,
            order_input.direction,
            order_input.amount,
            order_input.duration_minutes,
            expiration_for(symbol, order_input.duration_minutes, now),
            now,
        )
        self.orders.append(order)
        return order

    async def submit_order(self, local_id, *, acknowledge_unknown):
        self.check_thread()
        self.submissions.append(local_id)
        self.orders[0] = replace(self.orders[0], state=OrderState.ACCEPTED, broker_id="practice-1")
        return self.orders[0]


class MemoryLoginStore:
    def __init__(self, saved=None, *, fail_save=False):
        self.saved = saved
        self.fail_save = fail_save

    def load(self):
        return self.saved

    def save(self, login):
        if self.fail_save:
            raise CredentialStoreError("Could not save the login to macOS Keychain.")
        self.saved = login

    def forget(self):
        self.saved = None


class ObserveFixtureClient(WatchFixtureClient):
    def __init__(self):
        super().__init__()
        self.replay_data = ReplayDataset.load()
        self.feed_time = self.replay_data.start + 44 * 60 + 2
        self.transport.clock.now = lambda: self.feed_time
        self.active_map = {}
        symbols = []
        for old in self.catalog.symbols:
            active = str(int(old.active_id) + 900)
            self.active_map[active] = old.active_id
            payout = Decimal(60) if old.symbol == "GBPUSD" else old.payout_percent
            symbols.append(replace(old, active_id=active, payout_percent=payout))
        self.catalog = replace(self.catalog, symbols=tuple(symbols), refreshed_at=self.feed_time)
        self.confirmed = []
        self.replay_ranges = []

    async def get_candles(self, active_id, timeframe, *, count=120):
        self.check_thread()
        self.chart_calls.append((active_id, timeframe))
        capture = self.feed_time
        origin = self.active_map[active_id]
        await asyncio.sleep(0.015 * (81 - int(origin)))
        recorded = self.replay_data.series[origin, timeframe]
        closed = tuple(c for c in recorded.candles if c.end <= capture)
        self.confirmed.append((active_id, capture))
        return CandleSeries(active_id, timeframe, closed[-count:], capture)

    async def get_candles_between(self, active_id, timeframe, start_at, end_at, *, warmup_bars=0):
        self.check_thread()
        self.replay_ranges.append((active_id, timeframe, start_at, end_at))
        floor = start_at - timeframe * warmup_bars
        recorded = self.replay_data.series[self.active_map[active_id], timeframe]
        closed = tuple(c for c in recorded.candles if floor <= c.start and c.end <= end_at)
        return CandleSeries(active_id, timeframe, closed, end_at)


class PracticeFixtureClient(ObserveFixtureClient):
    def __init__(self, database):
        super().__init__()
        self.journal = OrderJournal(database)
        self.catalog = replace(
            self.catalog,
            symbols=tuple(
                replace(s, payout_percent=Decimal(85)) if s.symbol == "GBPUSD" else s
                for s in self.catalog.symbols
            ),
        )

    def list_orders(self):
        self.check_thread()
        return self.journal.list(self.user_id) if self.user_id else []

    async def practice_history(self, balance_id, product):
        self.check_thread()
        return tuple(
            {
                "external_id": o.broker_id,
                "user_balance_id": o.balance_id,
                "active_id": o.active_id,
                "instrument_type": product.instrument_type,
                "invest": o.amount,
                "direction": o.direction,
                "expiration": o.expiration,
                "pnl": o.net_profit,
                "status": "closed",
            }
            for o in self.list_orders()
            if o.product is product and o.balance_id == balance_id and o.state is OrderState.SETTLED
        )

    async def submit_auto_order(
        self, order_input, *, user_id, balance_id, currency, expiration, origin, gate
    ):
        self.check_thread()
        now = self.transport.clock.now()
        market = next(
            s
            for s in self.catalog.symbols
            if (s.active_id, s.product) == (order_input.symbol, order_input.product)
        )
        order = Order(
            uuid4().hex,
            user_id,
            balance_id,
            "practice",
            currency,
            market.active_id,
            market.symbol,
            market.product,
            order_input.direction,
            order_input.amount,
            order_input.duration_minutes,
            expiration,
            now,
            auto=origin,
        )
        order = self.journal.reserve_auto(
            order, uuid4().hex, now, lambda orders: gate(self.balances[0], market, now, orders)
        )
        self.submissions.append(order.local_id)
        return self.journal.save(
            replace(
                order,
                state=OrderState.ACCEPTED,
                broker_id=str(10000 + len(self.submissions)),
                acknowledged_at=now,
            )
        )

    async def get_order(self, local_id):
        order = self.journal.get(local_id)
        return self.journal.save(
            replace(
                order,
                state=OrderState.SETTLED,
                net_profit=Decimal("0.85"),
                settled_at=self.transport.clock.now(),
            )
        )

    async def close(self):
        self.journal.close()
        await super().close()


@unittest.skipUnless(QT_AVAILABLE, "Install the gui extra to run Qt watchlist tests")
class WatchlistDesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = app()

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.database = Path(directory) / "orders.sqlite3"
        self.clients = []
        self.addCleanup(self.close_window)
        self.open_window()

    def open_window(self, *, credential_store=None, sign_in=True, client_type=WatchFixtureClient):
        def factory():
            client = client_type()
            self.clients.append(client)
            return client

        self.worker = BrokerWorker(
            self.database, client_factory=factory, credential_store=credential_store
        )
        self.window = TradingWindow(self.worker)
        self.window.show()
        self.worker.start()
        self.wait_for(lambda: self.window._ready and not self.window._busy)
        if sign_in:
            self.sign_in()

    def sign_in(self, *, remember=False):
        self.window.identifier.setText("fixture@example.invalid")
        self.window.password.setText("fixture")
        self.window.remember_login.setChecked(remember)
        self.window.login_button.click()
        self.wait_for(lambda: self.window.market_table.rowCount() == 6 and not self.window._busy)

    def close_window(self):
        self.window.close()
        self.assertTrue(self.worker.wait(3000))
        self.app.processEvents()

    def wait_for(self, condition):
        deadline = time.monotonic() + 6
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.002)
        self.assertTrue(condition())

    @staticmethod
    def _playback_step(message: str) -> None:
        delay = int(os.environ.get("NSL_UI_STEP_MS", "0"))
        if delay > 0:
            print(f"\n{message}", flush=True)
            QTest.qWait(delay)

    def add_watch(self, row, total):
        self.window.market_table.selectRow(row)
        self.assertTrue(self.window.watch_add_button.isEnabled())
        self.window.watch_add_button.click()
        self.wait_for(
            lambda: self.window.watchlist.table.rowCount() == total and not self.window._busy
        )

    def test_watches_five_pairs_switches_chart_and_reopens_saved_rows(self):
        self._playback_step("Watching five markets and switching the Dashboard chart.")
        for row in range(6):
            self.add_watch(row, row + 1)
        view = self.window.watchlist.table
        self.window.resize(1280, 820)
        self.window.navigation[DASHBOARD_PAGE].click()
        self.wait_for(
            lambda: all(
                row.price.status is PriceStatus.READY for row in self.window.snapshot.watchlist
            )
        )
        self.assertEqual(
            {view.item(row, 0).text() for row in range(view.rowCount())},
            {
                "EURUSD-OTC",
                "GBPUSD",
                "USDJPY",
                "AUDUSD",
                "USDCAD",
            },
        )
        self.assertEqual(view.item(0, 2).text(), view.item(1, 2).text())
        self.assertLessEqual(
            view.rowViewportPosition(5) + view.rowHeight(5), view.viewport().height()
        )
        self.assertLess(
            self.window.chart.geometry().bottom(), self.window.chart_status.geometry().top()
        )
        self.assertEqual((view.item(0, 5).text(), view.item(1, 5).text()), ("75%", "85%"))
        self.assertEqual(
            (view.item(0, 6).text(), view.item(1, 6).text()), ("15m, 30m", "1m, 2m, 5m")
        )
        view.selectRow(2)
        self.window.timeframe_buttons[300].click()
        self.wait_for(
            lambda: (
                self.window.chart.series is not None
                and (self.window.chart.series.active_id, self.window.chart.series.timeframe)
                == ("77", 300)
            )
        )
        self.window.navigation[1].click()
        self.assertEqual(self.window.heading.text(), "Orders")
        self.window.navigation[DASHBOARD_PAGE].click()
        self.window.timeframe_buttons[60].click()
        for remaining in (5, 4):
            view.selectRow(0)
            self.window.watchlist.remove_button.click()
            self.wait_for(
                lambda count=remaining: view.rowCount() == count and not self.window._busy
            )
        calls = self.clients[-1].chart_calls
        removed = calls.count(("76", 60))
        still_watched = calls.count(("80", 60))
        self.wait_for(lambda: calls.count(("80", 60)) > still_watched)
        self.assertEqual(calls.count(("76", 60)), removed)
        self.assertEqual(self.clients[-1].submissions, [])
        self.close_window()
        self.open_window()
        self.wait_for(lambda: self.window.watchlist.table.rowCount() == 4)
        self.assertEqual(self.window.watchlist.table.item(0, 0).text(), "GBPUSD")

    def test_manual_order_still_reviews_and_submits_while_watching(self):
        self._playback_step("Submitting one manual order through its review.")
        self.add_watch(0, 1)
        self.add_watch(1, 2)
        self.window.navigation[DASHBOARD_PAGE].click()
        self.window.navigation[0].click()
        self.window.market_table.selectRow(0)
        self.window.call_button.click()
        self.window.amount.setText("1.00")
        self.assertTrue(self.window.review_button.isEnabled())
        timer = QTimer(self.window)

        def confirm_review():
            if self.window._review is not None:
                timer.stop()
                if self.window._review.submit_button.isEnabled():
                    self.window._review.submit_button.click()
                else:
                    self.window._review.reject()

        timer.timeout.connect(confirm_review)
        timer.start(10)
        self.window.review_button.click()
        self.wait_for(lambda: self.window.heading.text() == "Orders" and not self.window._busy)
        self.assertEqual(self.clients[-1].submissions, ["fixture-order"])
        self.assertEqual(self.window.snapshot.orders[0].product, Product.TURBO)
        self.assertIs(self.window.snapshot.orders[0].state, OrderState.ACCEPTED)
        self.assertEqual(self.window.watchlist.table.rowCount(), 2)

    def test_chart_and_watchlist_receive_the_same_push_burst(self):
        self.add_watch(0, 1)
        self.add_watch(1, 2)
        self.window.navigation[DASHBOARD_PAGE].click()
        client = self.clients[-1]
        key = ("76", 60)
        self.wait_for(
            lambda: self.window.chart.series is not None and key in client.price_listeners
        )
        price = self.window.chart.series.candles[-1]
        updates = []
        self.worker.watchlist_updated.connect(lambda _, rows: updates.append(rows))
        first = CandleUpdate(replace(price, close=Decimal("1.1026")), 2_000_000_002_000_000_000)
        latest = replace(
            first, candle=replace(price, close=Decimal("1.1027")), at_ns=first.at_ns + 1
        )
        self.worker._loop.call_soon_threadsafe(client.push, key, first, latest, first)
        view = self.window.watchlist.table
        self.wait_for(lambda: view.item(0, 2).text() == "1.1027" and bool(updates))
        self.assertEqual(view.item(1, 2).text(), "1.1027")
        self.assertEqual(view.item(0, 8).text(), "Streaming")
        self.assertEqual(self.window.chart.series.candles[-1].close, Decimal("1.1027"))
        streamed = [rows for rows in updates if any(row.price.streaming for row in rows)]
        self.assertEqual(len(streamed), 1)
        self.assertEqual(client.chart_calls.count(key), 1)

    def test_remembered_login_connects_on_reopen_and_forget_stops_it(self):
        self._playback_step(
            "Testing remembered login and reopening with the fixture credential store."
        )
        self.close_window()
        store = MemoryLoginStore()
        self.open_window(credential_store=store, sign_in=False)
        self.assertEqual(self.clients[-1].login_attempts, [])
        self.assertFalse(self.window.remember_login.isChecked())
        self.sign_in(remember=True)
        saved = SavedLogin("fixture@example.invalid", "fixture")
        self.assertEqual(store.saved, saved)
        self.close_window()
        self.open_window(credential_store=store, sign_in=False)
        self.assertEqual(self.clients[-1].login_attempts, [saved])
        self.assertEqual(self.window.identifier.text(), saved.identifier)
        self.assertEqual(self.window.password.text(), "")
        self.assertIs(self.window.snapshot.state, SessionState.CONNECTED)
        self.window.forget_login.click()
        self.wait_for(lambda: store.saved is None and not self.window._busy)
        self.assertFalse(self.window.remember_login.isChecked())
        self.assertIs(self.window.snapshot.state, SessionState.CONNECTED)
        self.close_window()
        self.open_window(credential_store=store, sign_in=False)
        self.assertEqual(self.clients[-1].login_attempts, [])

    def test_saved_login_verification_opens_account_without_retrying(self):
        self.close_window()
        saved = SavedLogin("fixture@example.invalid", "verification")
        store = MemoryLoginStore(saved)
        self.open_window(credential_store=store, sign_in=False)
        self.assertEqual(self.window.heading.text(), "Account")
        self.assertIn("verification", self.window.notice.text())
        self.assertEqual(self.window.password.text(), "")
        self.assertEqual(self.clients[-1].login_attempts, [saved])
        self.assertEqual(store.saved, saved)

    def test_keychain_write_failure_keeps_the_successful_session(self):
        self.close_window()
        store = MemoryLoginStore(fail_save=True)
        self.open_window(credential_store=store, sign_in=False)
        self.sign_in(remember=True)
        self.assertIs(self.window.snapshot.state, SessionState.CONNECTED)
        self.assertIsNone(store.saved)
        self.assertIn("Could not save", self.window.keychain_status.text())

    def test_open_position_stream_updates_result_on_orders_without_chart_or_watch(self):
        self.window.navigation[1].click()
        client = self.clients[-1]
        order = Order(
            "live-pnl-fixture",
            "123",
            "10",
            "practice",
            "USD",
            "79",
            "AUDUSD",
            Product.TURBO,
            "call",
            Decimal(10),
            1,
            2_000_000_040,
            2_000_000_000,
            state=OrderState.ACCEPTED,
            entry_price=Decimal("0.6580"),
            payout_percent=Decimal(87),
        )
        self.worker._loop.call_soon_threadsafe(client.orders.append, order)
        key = ("79", 60)
        self.wait_for(
            lambda: key in client.price_listeners and bool(self.window.snapshot.live_results)
        )
        self.assertEqual(self.window.snapshot.watchlist, ())
        self.assertEqual(self.window.order_table.item(0, 6).text(), "≈ 0.00 USD")
        candle = Candle(
            1_999_999_980,
            2_000_000_040,
            Decimal("0.6582"),
            Decimal("0.6583"),
            Decimal("0.6579"),
            Decimal("0.6583"),
        )
        favorable = CandleUpdate(candle, 2_000_000_002_000_000_000)
        unfavorable = CandleUpdate(replace(candle, close=Decimal("0.6579")), favorable.at_ns + 1)
        self.worker._loop.call_soon_threadsafe(client.push, key, favorable)
        self.wait_for(lambda: self.window.order_table.item(0, 6).text() == "≈ +8.70 USD")
        self.worker._loop.call_soon_threadsafe(client.push, key, unfavorable)
        self.wait_for(lambda: self.window.order_table.item(0, 6).text() == "≈ -10.00 USD")
        settled = replace(order, state=OrderState.SETTLED, net_profit=Decimal(-10))
        self.worker._loop.call_soon_threadsafe(client.orders.__setitem__, 0, settled)
        self.wait_for(lambda: self.window.order_table.item(0, 6).text() == "-10.00 USD")

    def test_replay_search_favorites_binary_filter_and_window_persist(self):
        self.close_window()
        self.open_window(sign_in=False)
        self.window.navigation[PLANS_PAGE].click()
        page = self.window.plans_page
        self.wait_for(lambda: page.targets.count() == 1)
        self.assertEqual(
            tuple(page.tabs.tabText(i) for i in range(page.tabs.count())),
            ("Plans", "Replay", "5m Backtest"),
        )
        page.tabs.setCurrentIndex(1)
        self.assertEqual(page.plan_table.rowCount(), 0)
        self.assertIs(page.targets.currentData()[2], Product.BINARY)
        page.symbol_search.setText("GBPUSD")
        self.assertEqual(page.targets.count(), 0)
        self.assertFalse(page.run.isEnabled())
        page.symbol_search.setText("eurusd")
        self.assertEqual(page.targets.count(), 1)
        page.favorites_only.click()
        self.assertEqual(page.targets.count(), 0)
        page.favorites_only.click()
        page.favorite.click()
        self.wait_for(lambda: page.favorite.text() == "Remove favorite" and page.pending is None)
        page.favorites_only.click()
        self.assertEqual(page.targets.count(), 1)
        self.assertTrue(page.targets.currentText().startswith("★"))
        start = page.replay_from.dateTime().toSecsSinceEpoch() + 20 * 60
        end = start + 45 * 60
        page.replay_from.setDateTime(QDateTime.fromSecsSinceEpoch(start, page._replay_zone))
        page.replay_to.setDateTime(QDateTime.fromSecsSinceEpoch(end, page._replay_zone))
        page.replay_strategy.setCurrentText("Trend Following")
        page.run.click()
        self.wait_for(lambda: page.report is not None and page.pending is None)
        self.assertEqual((page.report.window.start, page.report.window.end), (start, end))
        self.assertEqual(page.report.strategy, "Trend Following")
        self.assertEqual(page.plan_table.rowCount(), 0)
        self.assertIn("Synthetic recording", page.summary.text())
        self.assertEqual(page.replay_chart.series.candles[0].end, start)
        self.assertEqual(page.replay_chart.series.candles[-1].end, end)
        self._playback_step(
            "Filtered to Binary favorites, then replayed a selected date and time window."
        )
        original_length = page.playhead.maximum()
        page.play.click()
        self.wait_for(lambda: page.playhead.value() < original_length)
        page.play.click()
        page.playhead.setValue(original_length)
        page.log.selectRow(0)
        self.assertTrue(page.detail.toPlainText())
        self.assertIsNotNone(page.replay_chart.replay_focus)
        self.assertEqual(self.clients[-1].submissions, [])

        self.close_window()
        self.open_window(sign_in=False)
        self.window.navigation[PLANS_PAGE].click()
        new_page = self.window.plans_page
        self.wait_for(lambda: new_page.report is not None and new_page.pending is None)
        self.assertEqual(len(new_page.replay_chart.series.candles), original_length)
        self.assertEqual((new_page.report.window.start, new_page.report.window.end), (start, end))
        self.assertTrue(new_page.targets.currentText().startswith("★"))
        new_page.favorites_only.click()
        new_page.favorite.click()
        self.wait_for(lambda: new_page.targets.count() == 0 and new_page.pending is None)
        new_page.favorites_only.click()
        self.assertEqual(new_page.targets.count(), 1)
        self.assertFalse(new_page.targets.currentText().startswith("★"))

    def test_delete_plan_requires_confirmation_and_stays_deleted_after_restart(self):
        self.window.navigation[PLANS_PAGE].click()
        page = self.window.plans_page
        self.wait_for(page.demo_plans.isEnabled)
        page.demo_plans.click()
        self.wait_for(lambda: page.plan_table.rowCount() == 5 and page.pending is None)
        page.plan_table.selectRow(0)
        plan_id = page.editing.plan_id
        self.assertTrue(page.delete_plan.isEnabled())
        page.delete_plan.click()
        self.wait_for(lambda: page.delete_dialog is not None)
        page.delete_dialog.button(QMessageBox.StandardButton.Cancel).click()
        self.wait_for(lambda: page.delete_dialog is None)
        self.assertEqual(page.plan_table.rowCount(), 5)
        page.delete_plan.click()
        self.wait_for(lambda: page.delete_dialog is not None)
        page.delete_dialog.button(QMessageBox.StandardButton.Yes).click()
        self.wait_for(lambda: page.plan_table.rowCount() == 4 and page.pending is None)
        self.assertIsNone(page.editing)
        self.assertFalse(page.delete_plan.isEnabled())
        self.close_window()
        self.open_window()
        self.window.navigation[PLANS_PAGE].click()
        new_page = self.window.plans_page
        self.wait_for(lambda: new_page.plan_table.rowCount() == 4 and new_page.pending is None)
        self.assertNotIn(plan_id, {plan.plan_id for plan in new_page.view.plans})
        new_page.demo_plans.click()
        self.wait_for(lambda: new_page.pending is None)
        self.assertEqual(new_page.plan_table.rowCount(), 4)

    def test_new_live_plan_and_round_suggest_broker_minimum(self):
        class MinimumFixtureClient(ObserveFixtureClient):
            def __init__(self):
                super().__init__()
                self.catalog = replace(
                    self.catalog,
                    symbols=tuple(
                        replace(symbol, min_stake=Decimal(30), payout_percent=Decimal(85))
                        if symbol.product is Product.BINARY
                        else symbol
                        for symbol in self.catalog.symbols
                    ),
                )

        self.close_window()
        self.open_window(client_type=MinimumFixtureClient)
        self.window.navigation[PLANS_PAGE].click()
        page = self.window.plans_page
        self.wait_for(page.new_plan.isEnabled)
        market_row = next(
            index
            for index in range(page.market.count())
            if page.market.itemData(index).key == ("976", "EURUSD-OTC", Product.BINARY)
        )
        page.market.setCurrentIndex(market_row)
        page.plan_name.setText("Broker minimum")
        self.assertEqual(page.stake.value(), 30)
        self.assertGreaterEqual(page.exposure.value(), 30)
        page.save_plan.click()
        self.wait_for(lambda: page.plan_table.rowCount() == 1 and page.pending is None)
        page.open_run()
        practice = page.practice
        self.assertEqual(practice.stake_budget.value(), 30)
        self.assertEqual(practice.max_exposure.value(), 30)
        practice.review_button.click()
        self.wait_for(lambda: practice.review_dialog is not None)
        practice.review_dialog.reject()
        self.assertEqual(self.clients[-1].submissions, [])

    def test_replay_uses_broker_candles_and_never_creates_orders(self):
        self.close_window()
        self.open_window(client_type=ObserveFixtureClient)
        client = self.clients[-1]
        self.window.navigation[PLANS_PAGE].click()
        page = self.window.plans_page
        self.wait_for(lambda: page.targets.count() > 0 and page.pending is None)
        page.new_plan.click()
        market_row = next(
            index
            for index in range(page.market.count())
            if page.market.itemData(index).key == ("977", "GBPUSD", Product.TURBO)
        )
        page.market.setCurrentIndex(market_row)
        page.plan_name.setText("GBPUSD broker plan")
        page.save_plan.click()
        self.wait_for(lambda: page.plan_table.rowCount() == 1 and page.pending is None)
        self.assertEqual(page.view.plans[0].settings.active_id, "977")
        page.tabs.setCurrentIndex(1)
        self.assertIs(page.source.currentData(), True)
        self.assertTrue(
            all(page.targets.itemData(i)[2] is Product.BINARY for i in range(page.targets.count()))
        )
        index = next(
            i for i in range(page.targets.count()) if page.targets.itemData(i)[1] == "EURUSD-OTC"
        )
        page.targets.setCurrentIndex(index)
        start = client.replay_data.start + 18 * 60
        end = client.replay_data.start + 41 * 60
        page.replay_from.setDateTime(QDateTime.fromSecsSinceEpoch(start, page._replay_zone))
        page.replay_to.setDateTime(QDateTime.fromSecsSinceEpoch(end, page._replay_zone))
        page.replay_strategy.setCurrentText("Trend Following")
        page.run.click()
        self.wait_for(lambda: page.report is not None and page.pending is None)
        chart = page.replay_chart.series
        self.assertEqual(chart.active_id, "976")
        self.assertEqual(page.report.instrument, "EURUSD-OTC")
        self.assertEqual(page.report.strategy, "Trend Following")
        self.assertEqual(client.replay_ranges, [("976", 60, start, end)])
        self.assertTrue(page.report.criteria.allow_candle_proxies)
        self.assertIn("IQ Option candles", page.summary.text())
        self.assertEqual(
            chart.candles,
            tuple(
                candle
                for candle in client.replay_data.series["76", 60].candles
                if start <= candle.end <= end
            ),
        )
        self.assertEqual(client.orders, [])
        self.assertEqual(client.submissions, [])
        self.assertEqual(page.view.plans[0].name, "GBPUSD broker plan")
        self._playback_step(
            "Replay plotted the broker fixture's actual OHLC values without placing orders."
        )

    def test_us_open_replay_selects_new_york_date_compares_and_plots_trade_prices(self):
        dataset, symbol, session, bars = us_open_fixture()

        class USOpenFixtureClient(ObserveFixtureClient):
            def __init__(self):
                super().__init__()
                self.feed_time = session.end + 60
                self.replay_data = replace(
                    self.replay_data, series={**self.replay_data.series, **dataset.series}
                )
                mapped = next(
                    key for key, original in self.active_map.items() if original == symbol.active_id
                )
                self.catalog = replace(
                    self.catalog, symbols=(*self.catalog.symbols, replace(symbol, active_id=mapped))
                )

        self.close_window()
        self.open_window(client_type=USOpenFixtureClient, sign_in=False)
        self.window.identifier.setText("fixture@example.invalid")
        self.window.password.setText("fixture")
        self.window.login_button.click()
        self.wait_for(lambda: self.window.snapshot.state is SessionState.CONNECTED)
        client = self.clients[-1]
        self.window.navigation[PLANS_PAGE].click()
        page = self.window.plans_page
        self.wait_for(lambda: page.targets.count() > 0 and page.pending is None)
        page.tabs.setCurrentIndex(1)
        page.replay_period.setCurrentText("US Open · 2h")
        page.symbol_search.setText("eurusd")
        self.assertEqual(page.targets.count(), 1)
        self.assertEqual(page.targets.currentData()[1], "EURUSD")
        page.us_date.setDate(QDate(DAY.year, DAY.month, DAY.day))
        self.assertIn("21:30–23:30 ICT", page.session_hint.text())
        self.assertEqual(page.replay_strategy.currentText(), "Compare both")
        page.run.click()
        self.wait_for(lambda: page.report is not None and page.pending is None)
        self.assertEqual(page.comparison.rowCount(), 2)
        self.assertEqual(page.comparison.item(0, 4).text(), "-1.00")
        self.assertEqual(page.comparison.item(1, 4).text(), "+0.90")
        self.assertEqual(page.replay_chart.series.candles, bars)
        self.assertEqual(page.replay_chart.opening_range.high, Decimal(101))
        markers = page.replay_chart.replay_markers
        self.assertEqual(markers[bars[3].end][0].price, Decimal("101.55"))
        self.assertEqual(markers[bars[5].end][0].action, "Win")
        QTest.mouseClick(
            page.comparison.viewport(),
            Qt.MouseButton.LeftButton,
            pos=page.comparison.visualItemRect(page.comparison.item(0, 0)).center(),
        )
        self.wait_for(
            lambda: page.report.strategy == OpeningRangeStrategy.PULLBACK and page.pending is None
        )
        self.assertEqual(page.replay_chart.replay_markers[bars[4].end][0].action, "Retest")
        self.assertEqual(page.replay_chart.replay_markers[bars[8].end][0].price, Decimal("101.70"))
        self.assertEqual(
            client.replay_ranges,
            [
                (page.targets.currentData()[0], 300, session.start, session.end),
                (page.targets.currentData()[0], 300, session.warmup_start, session.warmup_end),
            ],
        )
        self.assertEqual(client.submissions, [])
        self._playback_step(
            "Compared US Open strategies on the same chart with priced entry and expiry markers."
        )

    def test_practice_auto_reviews_two_pairs_and_reconciles_after_stop(self):
        self.close_window()

        def factory():
            return PracticeFixtureClient(self.database)

        self.open_window(client_type=factory)
        used = {"EURUSD-OTC", "GBPUSD"}
        self.window.navigation[PLANS_PAGE].click()
        page = self.window.plans_page
        self.wait_for(lambda: page.demo_plans.isEnabled())
        page.demo_plans.click()
        self.wait_for(lambda: page.plan_table.rowCount() == 5 and page.pending is None)
        self.assertEqual(page.view.reports, ())
        self.assertEqual(self.window.snapshot.watchlist, ())
        page.open_run()
        practice = page.practice
        eligible = [
            row
            for row in range(practice.targets.rowCount())
            if any(pair in practice.targets.item(row, 1).text() for pair in used)
            and practice.targets.item(row, 2).text() == "Available for review"
        ]
        self.assertEqual(len(eligible), 2)
        for row in eligible:
            practice.targets.selectionModel().select(
                practice.targets.model().index(row, 0),
                QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
            )
        self._playback_step(
            "Two selected plans are ready for Practice review without a Replay prerequisite."
        )
        self.worker.request("practice_start", token="unreviewed-fixture")
        self.wait_for(lambda: "AUTO_REVIEW" in practice.feedback.text())
        self.assertEqual(self.clients[-1].submissions, [])
        self.assertTrue(practice.review_button.isEnabled())
        practice.review_button.click()
        self.wait_for(lambda: practice.review_dialog is not None)
        practice.review_dialog.reject()
        self.assertFalse(self.window.snapshot.practice.running)
        self.assertEqual(self.clients[-1].submissions, [])
        practice.review_button.click()
        self.wait_for(lambda: practice.review_dialog is not None)
        dialog = practice.review_dialog
        from PySide6.QtWidgets import QCheckBox, QDialogButtonBox

        confirm = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
        self.assertFalse(confirm.isEnabled())
        dialog.findChild(QCheckBox).click()
        confirm.click()
        self.wait_for(
            lambda: self.window.snapshot.practice.running and self.window.stop_auto.isVisible()
        )
        practice.targets.selectionModel().select(
            practice.targets.model().index(eligible[0], 0),
            QItemSelectionModel.SelectionFlag.ClearAndSelect
            | QItemSelectionModel.SelectionFlag.Rows,
        )
        practice.plan_pause_button.click()
        self.wait_for(lambda: len(self.window.snapshot.practice.paused_plans) == 1)
        self.assertEqual(practice.plan_pause_button.text(), "Resume selected plan")
        practice.plan_pause_button.click()
        self.wait_for(
            lambda: not self.window.snapshot.practice.paused_plans and not practice.pending
        )
        client = self.clients[-1]
        new_close = client.replay_data.start + 45 * 60
        self.worker._loop.call_soon_threadsafe(setattr, client, "feed_time", new_close + 2)
        self.wait_for(lambda: len(self.window.snapshot.orders) == 2)
        self.assertEqual({o.symbol for o in self.window.snapshot.orders}, used)
        self.assertEqual(self.window.snapshot.practice.pending, 2)
        self.assertTrue(
            all(o.auto and o.state is OrderState.ACCEPTED for o in self.window.snapshot.orders)
        )
        selected = next(p for p in page.view.plans if p.settings.symbol == "EURUSD-OTC")
        self.worker.request(
            "plans_archive", plan_id=selected.plan_id, expected_version=selected.version
        )
        self.wait_for(
            lambda: (
                page.plan_table.rowCount() == 4
                and selected.plan_id in self.window.snapshot.practice.paused_plans
            )
        )
        self.assertTrue(self.window.snapshot.practice.running)
        self.assertEqual(len(self.window.snapshot.orders), 2)
        self._playback_step("Both simulated orders are open. Stopping Auto from the global header.")
        self.window.stop_auto.click()
        self.wait_for(lambda: self.window.snapshot.practice.status == "Stopped")
        self.assertFalse(self.window.stop_auto.isVisible())
        accepted = next(i for i, event in enumerate(practice._events) if event[3] == "ACCEPTED")
        practice.decisions.selectRow(accepted)
        practice.orders_button.click()
        self.assertEqual(self.window.pages.currentIndex(), 1)
        self.assertIn("Signal", self.window.order_detail.toPlainText())
        self.assertEqual(self.window.order_table.item(0, 7).text(), "Practice Auto")
        self.window.reconcile_button.click()
        self.wait_for(
            lambda: any(o.state is OrderState.SETTLED for o in self.window.snapshot.orders)
        )
        self.window.navigation[PLANS_PAGE].click()
        page.open_run()
        report_file = self.database.with_name("practice-report.md")
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(report_file), "")):
            practice.report_button.click()
            self.wait_for(report_file.exists)
        self.assertIn("Insufficient evidence", report_file.read_text(encoding="utf-8"))
        self.assertIn("Matched settled pairs 1", report_file.read_text(encoding="utf-8"))
        self._playback_step("Order evidence and settlement remain available after Stop.")
        self.close_window()
        self.open_window(client_type=factory)
        self.wait_for(lambda: len(self.window.snapshot.orders) == 2)
        self.assertEqual(self.window.snapshot.practice.status, "Stopped")
        self.assertEqual(self.clients[-1].submissions, [])
