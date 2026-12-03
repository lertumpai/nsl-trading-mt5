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

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QObject, QTimer, Signal
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QLineEdit, QMessageBox

    from nsl_iqoption.desktop import DASHBOARD_PAGE, PLANS_PAGE, TradingWindow
    from nsl_iqoption.gui_widgets import ReviewDialog
    from nsl_iqoption.gui_worker import BrokerWorker

    QT_AVAILABLE = True
except ModuleNotFoundError:
    QT_AVAILABLE = False

from support import FIXTURE

from nsl_iqoption.credentials import CredentialStoreError, SavedLogin
from nsl_iqoption.errors import BrokerError
from nsl_iqoption.gui_state import DesktopSnapshot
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
from nsl_iqoption.observe import ObserveCriteria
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

    def test_offline_plans_replay_five_pairs_and_keep_reports_after_restart(self):
        self.close_window()
        self.open_window(sign_in=False)
        self.window.navigation[PLANS_PAGE].click()
        page = self.window.plans_page
        self.wait_for(lambda: page.demo_plans.isEnabled())
        page.demo_plans.click()
        self.wait_for(lambda: page.plan_table.rowCount() == 5 and page.pending is None)
        page.tabs.setCurrentIndex(1)
        self.assertIn("All matching plans (5)", page.targets.currentText())
        page.run.click()
        self.wait_for(lambda: page.run_history.count() == 5 and page.report is not None)
        self.assertEqual(len({result.instrument for result in page.view.reports}), 5)
        self.assertEqual(
            {result.strategy for result in page.view.reports}, {"Pullback", "Trend Following"}
        )
        self.assertIn("Synthetic recording", page.summary.text())
        self.assertGreater(page.log.rowCount(), 0)
        page.log.selectRow(0)
        self.assertTrue(page.detail.toPlainText())
        self.assertEqual(self.clients[-1].login_attempts, [])
        self.assertEqual(self.clients[-1].submissions, [])
        page.tabs.setCurrentIndex(0)
        page.plan_table.selectRow(0)
        page.fast.setValue(6)
        page.save_plan.click()
        self.wait_for(lambda: page.plan_table.item(0, 2).text() == "2" and page.pending is None)
        self.assertEqual(page.plan_table.item(0, 3).text(), "Pending")
        page.new_plan.click()
        page.plan_name.setText("Custom fixture plan")
        page.save_plan.click()
        self.wait_for(lambda: page.plan_table.rowCount() == 6 and page.pending is None)
        self.assertEqual(page.plan_table.item(5, 0).text(), "Custom fixture plan")
        self.assertEqual(page.plan_table.item(5, 2).text(), "1")
        self.close_window()
        self.open_window(sign_in=False)
        self.window.navigation[PLANS_PAGE].click()
        new_page = self.window.plans_page
        self.wait_for(lambda: new_page.run_history.count() == 5 and new_page.report is not None)
        self.assertEqual(new_page.plan_table.item(0, 2).text(), "2")
        self.assertEqual(new_page.report.plan_version, 1)

    def test_observe_five_pairs_updates_dashboard_and_never_creates_orders(self):
        self.close_window()
        self.open_window(client_type=ObserveFixtureClient)
        self._playback_step("Connected to the fixture broker. Opening Plans.")
        client = self.clients[-1]
        self.window.navigation[PLANS_PAGE].click()
        page = self.window.plans_page
        self.wait_for(lambda: page.demo_plans.isEnabled())
        page.demo_plans.click()
        self.wait_for(lambda: page.plan_table.rowCount() == 5 and page.pending is None)
        self.assertFalse(page.observe.start.isEnabled())
        blocked = (page.view.plans[0].plan_id,)
        self.worker.request("observe_start", plan_ids=blocked, criteria=ObserveCriteria())
        self.wait_for(lambda: "needs a passed Replay" in page.observe.status.text())
        self.assertEqual(page.observe.view.runs, ())
        self._playback_step("Five demo plans added. Observe is blocked until Replay passes.")
        page.tabs.setCurrentIndex(1)
        page.run.click()
        self.wait_for(lambda: page.run_history.count() == 5 and page.report is not None)
        self._playback_step("Five Replay reports saved. Starting Observe.")
        page.tabs.setCurrentWidget(page.observe)
        self.assertTrue(page.observe.start.isEnabled())
        page.observe.start.click()
        decisions = self.window.decisions
        self.wait_for(
            lambda: (
                self.window.dashboard_tabs.currentWidget() is decisions
                and len(decisions.view.runs) == 5
            )
        )
        self.window.dashboard_tabs.setCurrentIndex(0)
        self.window.watchlist.table.selectRow(3)
        self.window.timeframe_buttons[300].click()
        self._playback_step(
            "Five markets are being observed. The selected chart can change independently."
        )
        self.window.dashboard_tabs.setCurrentWidget(decisions)
        new_close = client.replay_data.start + 45 * 60
        self.worker._loop.call_soon_threadsafe(setattr, client, "feed_time", new_close + 2)
        self.wait_for(
            lambda: len([e for e in decisions.view.events if e.candle_close == new_close]) == 5
        )
        events = [e for e in decisions.view.events if e.candle_close == new_close]
        runs = {r.run_id: r for r in decisions.view.runs}
        by_pair = {runs[event.run_id].symbol: event for event in events}
        self.assertEqual(len({e.signal_id for e in events}), 5)
        self.assertEqual(len({runs[e.run_id].symbol for e in events}), 5)
        self.assertTrue(all(r.active_id in client.active_map for r in decisions.view.runs))
        self.assertTrue(any(e.action == "Would enter" for e in events))
        self.assertTrue(any(e.action == "Skip" and e.reason == "PAYOUT_BELOW_MIN" for e in events))
        self.assertEqual(by_pair["EURUSD-OTC"].direction, "CALL")
        self.assertEqual(by_pair["GBPUSD"].reason, "PAYOUT_BELOW_MIN")
        self.assertEqual(len(decisions.latencies), 5)
        self.assertLess(max(decisions.latencies), 2_000)
        self.assertEqual(client.orders, [])
        self.assertEqual(client.submissions, [])
        reject = next(i for i, e in enumerate(decisions.filtered) if e.reason == "PAYOUT_BELOW_MIN")
        decisions.log.selectRow(reject)
        self.wait_for(lambda: "Fast SMA" in decisions.detail.toPlainText())
        self._playback_step(
            "Five decisions received. Inspecting the payout skip. Order intents and submissions: 0."
        )
        self.window.dashboard_tabs.setCurrentIndex(0)
        self.assertEqual(self.window.watchlist.table.rowCount(), 5)
        self.assertTrue(all(row.observing for row in self.window.snapshot.watchlist))
        self.window.navigation[PLANS_PAGE].click()
        page.tabs.setCurrentIndex(0)
        page.plan_table.selectRow(0)
        edited = page.editing.plan_id
        page.fast.setValue(6)
        page.save_plan.click()
        self.wait_for(
            lambda: any(
                run.plan_id == edited and run.end_reason == "Plan version changed"
                for run in decisions.view.runs
            )
        )
        self.assertEqual(page.plan_table.item(0, 3).text(), "Pending")
        page.tabs.setCurrentWidget(page.observe)
        page.observe.pause_all.click()
        self.wait_for(lambda: all(run.ended_at is not None for run in decisions.view.runs))
        self._playback_step("All Observe runs paused. UI playback passed.")
