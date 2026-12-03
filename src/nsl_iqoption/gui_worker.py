"""All broker and SQLite access stays on one background asyncio thread."""

import asyncio
import logging
import time
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from .client import IQOptionClient
from .credentials import CredentialStore, CredentialStoreError, SavedLogin
from .errors import BrokerError
from .gui_state import DesktopSnapshot, WatchRow, estimate_open_order
from .market_data import MarketData, PriceKey
from .models import AuthChallenge, Balance, Order, OrderState, Product, Session, SessionState
from .observe import ObserveCriteria, Observer, ObserveStore, account_risk, resolve_market
from .plan_store import PlanStore
from .practice import PracticeAuto
from .replay import ReplayStatus
from .replay_data import ReplayDataset
from .replay_workspace import ReplayRequest, ReplaySelection, ReplayWorkspace, load_us_open_history
from .technical import history_length
from .transport import WebSocketTransport
from .turbo_backtest import BacktestRequest, load_iq_recordings, run_backtest
from .watchlist import WatchItem, WatchStore

log = logging.getLogger(__name__)


class BrokerWorker(QThread):
    ready = Signal()
    snapshot = Signal(object)
    completed = Signal(str, object, object)
    chart_updated = Signal(str, int, object, object)
    watchlist_updated = Signal(str, object)
    position_results_updated = Signal(str, object)
    replay_progress = Signal(int, str)
    observe_updated = Signal(object)

    def __init__(
        self,
        journal_path: Path,
        *,
        auth_style: str = "modern",
        timeout: float = 10,
        client_factory: Callable[[], IQOptionClient] | None = None,
        credential_store: CredentialStore | None = None,
    ):
        super().__init__()
        self._factory = client_factory or (
            lambda: IQOptionClient(
                journal_path,
                transport=WebSocketTransport(auth_style=auth_style, request_timeout=timeout),
            )
        )
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue | None = None
        self._active: asyncio.Task | None = None
        self._stopping = False
        self._client: IQOptionClient | None = None
        self._journal_path = journal_path
        self._timeout = timeout
        self._credential_store = credential_store
        self._saved_identifier: str | None = None
        self._keychain_warning: str | None = None
        self._watch_store: WatchStore | None = None
        self._watch_user: str | None = None
        self._watch_items: tuple[WatchItem, ...] = ()
        self._watch_prices: tuple[PriceKey, ...] = ()
        self._open_orders: tuple[Order, ...] = ()
        self._chart_key: PriceKey | None = None
        self._market_data: MarketData | None = None
        self._changed_prices: set[PriceKey] = set()
        self._price_flush: asyncio.TimerHandle | None = None
        self._balance_publish: asyncio.Handle | None = None
        self._replay_workspace: ReplayWorkspace | None = None
        self._replay_task: asyncio.Task | None = None
        self._observer: Observer | None = None
        self._practice: PracticeAuto | None = None
        self._plan_store: PlanStore | None = None

    @property
    def can_remember_login(self) -> bool:
        return self._credential_store is not None

    def request(self, operation: str, **payload: object) -> bool:
        if self._loop is None or self._stopping:
            return False
        try:
            self._loop.call_soon_threadsafe(self._enqueue, operation, payload)
        except RuntimeError:
            payload.clear()
            return False
        return True

    def _enqueue(self, operation: str, payload: dict) -> None:
        if self._stopping:
            payload.clear()
            return
        if operation == "plans_replay_cancel":
            if self._replay_task is not None:
                self._replay_task.cancel()
            return
        if operation in ("practice_pause", "practice_stop"):
            stopping = operation == "practice_stop"
            self._practice.stop(
                "Stopped by user" if stopping else "Paused by user",
                "Stopped" if stopping else "Paused",
            )
            self._publish()
            self.completed.emit(operation, None, None)
            return
        if operation == "practice_plan_pause":
            try:
                self._practice.set_plan_paused(payload.get("plan_id"), True)
                self._publish()
                self.completed.emit(operation, None, None)
            except BrokerError as error:
                self.completed.emit(operation, None, (error.code, error.message))
            return
        if operation == "practice_review_cancel":
            self._practice.cancel_review(payload.get("token"))
            return
        if operation == "chart":
            active_id = payload.get("active_id")
            self._chart_key = (active_id, payload["timeframe"]) if active_id is not None else None
            self._subscribe_prices()
            if self._chart_key is not None:
                series, error = self._market_data.cached(self._chart_key)
                if self._client.state is SessionState.CONNECTED and (
                    series is not None or error is not None
                ):
                    self.chart_updated.emit(*self._chart_key, series, error)
            payload.clear()
            return
        self._queue.put_nowait((operation, payload))

    def _subscribe_prices(self) -> None:
        chart_keys = (self._chart_key,) if self._chart_key is not None else ()
        observe_keys = tuple(item.price_key for item in self._observer.active.values())
        observe_watch = tuple(item.price_key for item in self._observe_watch_items())
        auto_keys = tuple(target.price_key for target in self._practice.targets)
        open_keys = tuple((order.active_id, 60) for order in self._open_orders)
        self._market_data.subscribe(
            (
                *chart_keys,
                *self._watch_prices,
                *observe_keys,
                *observe_watch,
                *auto_keys,
                *open_keys,
            ),
            connected=self._client.state is SessionState.CONNECTED,
        )

    async def _load_prices(self, active_id: str, timeframe: int):
        depth = max(
            (
                history_length(item.plan.settings) + 1
                for item in (*self._observer.active.values(), *self._practice.targets)
                if item.price_key == (active_id, timeframe)
            ),
            default=120,
        )
        if depth > 120:
            return await self._client.get_candles(active_id, timeframe, count=depth)
        return await self._client.get_candles(active_id, timeframe)

    def _price_updated(self, key: PriceKey) -> None:
        self._changed_prices.add(key)
        if self._price_flush is None:
            self._price_flush = self._loop.call_later(0.05, self._flush_prices)

    def _balances_updated(self) -> None:
        if not self._stopping and self._balance_publish is None:
            self._balance_publish = self._loop.call_soon(self._flush_balance)

    def _flush_balance(self) -> None:
        self._balance_publish = None
        if not self._stopping:
            self._publish()

    def _flush_prices(self) -> None:
        changed = self._changed_prices.copy()
        self._changed_prices.clear()
        self._price_flush = None
        if self._stopping or self._client.state is not SessionState.CONNECTED:
            return
        if self._client.user_id is not None and any(
            (order.active_id, 60) in changed for order in self._open_orders
        ):
            self.position_results_updated.emit(
                self._client.user_id, self._position_results(self._broker_time())
            )
        if self._chart_key in changed:
            series, error = self._market_data.cached(self._chart_key)
            if series is not None or error is not None:
                self.chart_updated.emit(*self._chart_key, series, error)
        observe_watch = {item.price_key for item in self._observe_watch_items()}
        if self._watch_user is not None and changed.intersection(
            (*self._watch_prices, *observe_watch)
        ):
            self.watchlist_updated.emit(self._watch_user, self._watch_rows(self._broker_time()))
        self._observe_prices(changed)
        self._practice.prices(
            changed, self._market_data, self._broker_time(), self._client.cached_symbols()
        )

    def _broker_time(self) -> float | None:
        if self._client.state is not SessionState.CONNECTED:
            return None
        try:
            return self._client.transport.clock.now()
        except BrokerError:
            return None

    def _watch_rows(self, server_time: float | None) -> tuple[WatchRow, ...]:
        observing = {item.key: item for item in self._observe_watch_items()}
        items = {item.key: item for item in self._watch_items}
        watched = set(items)
        items.update(observing)
        return tuple(
            WatchRow(
                item,
                self._market_data.snapshot(item.price_key, server_time),
                item.key in observing,
                item.key in watched,
            )
            for item in items.values()
        )

    def _observe_watch_items(self) -> tuple[WatchItem, ...]:
        return tuple(
            WatchItem(item.run.active_id, Product(item.run.product), item.run.symbol)
            for item in self._observer.active.values()
        )

    def _observe_balance(self) -> Balance | None:
        client = self._client
        if client.state is SessionState.CONNECTED and client.user_id:
            return next((b for b in client.balances if b.id == client.selected_balance_id), None)
        return None

    def _sync_observe(self) -> Balance | None:
        balance = self._observe_balance()
        scope = (self._client.user_id, balance.id) if balance else None
        if self._observer.sync(scope):
            self._subscribe_prices()
            self._publish_observe()
        return balance

    def _publish_observe(self, *, samples=(), notice: str = "") -> None:
        self.observe_updated.emit(
            self._observer.view(self._client.user_id, samples=samples, notice=notice)
        )

    def _observe_prices(self, changed: set[PriceKey]) -> None:
        if not any(item.price_key in changed for item in self._observer.active.values()):
            return
        balance = self._sync_observe()
        if balance is None:
            return
        observer = self._observer
        now = self._broker_time()
        catalog = self._client.cached_symbols()
        markets = (
            {(s.active_id, s.product, s.symbol): s for s in catalog.symbols} if catalog else {}
        )
        notified = False
        samples = []
        orders = None

        def read_risk(market):
            nonlocal orders
            if orders is None:
                orders = tuple(self._client.list_orders())
            return account_risk(balance, orders, market, now)

        for item in observer.active.values():
            if item.price_key not in changed:
                continue
            price = self._market_data.snapshot(item.price_key, now)
            market = markets.get((item.run.active_id, item.run.product, item.run.symbol))
            saved, sample = observer.price(
                item,
                price,
                market,
                lambda m=market: read_risk(m),
                now,
                catalog_stale=catalog is None or catalog.stale,
            )
            notified |= saved
            if sample:
                samples.append(sample)
        if notified:
            self._publish_observe(samples=samples)

    def shutdown(self) -> None:
        self._stopping = True
        if self._loop is not None:
            try:
                self._loop.call_soon_threadsafe(self._stop_in_loop)
            except RuntimeError:
                pass

    def _stop_in_loop(self) -> None:
        if self._practice is not None:
            self._practice.stop("App closed")
        while not self._queue.empty():
            _, payload = self._queue.get_nowait()
            payload.clear()
        self._queue.put_nowait(("shutdown", {}))
        if self._active is not None:
            self._active.cancel()

    def run(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as error:  # noqa: BLE001 - Do not expose secrets in boundary tracebacks.
            log.error("Desktop worker stopped: type=%s", type(error).__name__)
            self.completed.emit(
                "startup",
                None,
                (
                    "INTERNAL_ERROR",
                    "The broker worker could not start. Check that the order journal is writable.",
                ),
            )
        finally:
            self._loop = None

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue()
        self._client = self._factory()
        poll = None
        try:
            if self._stopping:
                return
            self._watch_store = WatchStore(self._journal_path)
            self._observer = Observer(ObserveStore(self._journal_path))
            self._plan_store = PlanStore(self._journal_path)
            self._practice = PracticeAuto(
                self._journal_path,
                self._client,
                self._plan_store,
                self._observer.store,
                self._broker_time,
                self._publish,
            )
            self._market_data = MarketData(
                self._load_prices,
                self._price_updated,
                stream=getattr(self._client, "listen_candles", None),
                request_timeout=self._timeout,
            )
            if isinstance(self._client, IQOptionClient):
                self._client.on_balances_changed = self._balances_updated
            self._publish()
            self.ready.emit()
            poll = asyncio.create_task(self._poll())
            while not self._stopping:
                operation, payload = await self._queue.get()
                if operation == "shutdown":
                    break
                self._active = asyncio.create_task(self._perform(operation, payload))
                try:
                    value = await self._active
                    self._publish()
                    self.completed.emit(operation, value, None)
                except asyncio.CancelledError:
                    if self._stopping:
                        break
                    self.completed.emit(operation, None, ("CANCELED", "Operation canceled."))
                except BrokerError as error:
                    self._publish()
                    self.completed.emit(operation, None, (error.code, error.message))
                except Exception as error:  # noqa: BLE001 - Sanitize errors crossing into the UI.
                    log.error(
                        "Desktop operation failed: operation=%s type=%s",
                        operation,
                        type(error).__name__,
                    )
                    self._publish()
                    self.completed.emit(
                        operation,
                        None,
                        (
                            "INTERNAL_ERROR",
                            "The operation could not complete. Reconnect and check the order's recorded status before retrying.",
                        ),
                    )
                finally:
                    payload.clear()
                    self._active = None
        finally:
            if self._balance_publish is not None:
                self._balance_publish.cancel()
            if self._price_flush is not None:
                self._price_flush.cancel()
            if poll is not None:
                poll.cancel()
                await asyncio.gather(poll, return_exceptions=True)
            if self._replay_task is not None and not self._replay_task.done():
                if not self._replay_task.cancelling():
                    self._replay_task.cancel()
                await asyncio.gather(self._replay_task, return_exceptions=True)
            if self._practice is not None:
                await self._practice.close()
            if self._plan_store is not None:
                self._plan_store.close()
            if self._observer is not None:
                self._observer.pause(None, "App closed")
                self._observer.store.close()
            if self._market_data is not None:
                await self._market_data.close()
            if self._watch_store is not None:
                self._watch_store.close()
            await self._client.close()

    async def _perform(self, operation: str, payload: dict) -> object:
        client = self._client
        if operation.startswith("plans_"):
            return await self._plans_operation(operation, payload)
        if operation.startswith("observe_"):
            return await self._observe_operation(operation, payload)
        if operation == "practice_review":
            return self._practice.review(**payload)
        if operation == "practice_start":
            return self._practice.start(payload["token"])
        if operation == "practice_plan_resume":
            return self._practice.set_plan_paused(payload["plan_id"], False)
        if operation == "practice_report":
            return await self._practice.report(payload["round_id"])
        if operation == "login":
            login = SavedLogin(payload.pop("identifier"), payload.pop("secret"))
            return await self._sign_in(login, remember=payload.get("remember"))
        if operation == "login_saved":
            return await self._sign_in_from_keychain()
        if operation == "forget_login":
            return await self._forget_keychain_login()
        if operation == "logout":
            self._practice.stop("Logged out")
            if self._observer.pause(None, "Logged out"):
                self._subscribe_prices()
                self._publish_observe()
            return await client.logout()
        if operation == "symbols":
            return await client.list_symbols(refresh=True)
        if operation == "balances":
            return await client.list_balances()
        if operation == "balance":
            if payload["balance_id"] != client.selected_balance_id:
                self._practice.stop("Account balance changed")
            return client.select_balance(payload["balance_id"], enable_real=payload["enable_real"])
        if operation == "prepare":
            return await client.prepare_order(
                payload["order_input"], acknowledge_unknown=payload["acknowledge_unknown"]
            )
        if operation == "submit":
            return await client.submit_order(
                payload["local_id"], acknowledge_unknown=payload["acknowledge_unknown"]
            )
        if operation == "reconcile":
            return await client.get_order(payload["local_id"])
        if operation in ("watch_add", "watch_remove"):
            return self._change_watch(operation, payload)
        raise BrokerError("INVALID_INPUT", "Unknown desktop operation.")

    async def _plans_operation(self, operation: str, payload: dict) -> object:
        try:
            workspace = await self._workspace()
            if operation == "plans_open":
                return workspace.view()
            if operation == "plans_dataset":
                return await workspace.load(payload["path"])
            if operation == "plans_save":
                view = workspace.save_plan(**payload)
                active = self._observer.active.get(view.saved_plan_id)
                if active is not None and any(
                    p.plan_id == view.saved_plan_id and p.version != active.plan.version
                    for p in view.plans
                ):
                    self._observer.pause(view.saved_plan_id, "Plan version changed")
                    self._publish_observe()
                return view
            if operation == "plans_demo":
                return workspace.add_demo_plans()
            if operation == "plans_archive":
                plan_id = payload["plan_id"]
                review = self._practice.running
                workspace.store.archive_plan(plan_id, payload["expected_version"])
                if review and any(target.plan.plan_id == plan_id for target in review.targets):
                    self._practice.set_plan_paused(plan_id, True)
                    if not self._practice.targets:
                        self._practice.stop("The last active plan was deleted.", "Stopped")
                if self._observer.pause(plan_id, "Plan deleted"):
                    self._publish_observe()
                return workspace.view()
            if operation == "plans_favorite":
                workspace.store.set_favorite(payload["market"], payload["enabled"])
                return workspace.view()
            if operation == "plans_report":
                return workspace.report_chart(payload["run_id"])
            if operation == "plans_replay_start":
                if self._replay_task is not None and not self._replay_task.done():
                    raise ValueError("A replay is already running.")
                request = payload["request"]
                self._replay_task = asyncio.create_task(
                    self._run_replay(request, payload.get("recordings", ()))
                )
                return None
        except (OSError, ValueError, KeyError, TypeError) as error:
            message = (
                str(error)
                if isinstance(error, ValueError)
                else "Could not read the recording or plan."
            )
            raise BrokerError("REPLAY_INPUT", message) from None
        raise BrokerError("INVALID_INPUT", "Unknown plans operation.")

    async def _workspace(self) -> ReplayWorkspace:
        if self._replay_workspace is None:
            dataset = await asyncio.to_thread(ReplayDataset.load)
            self._replay_workspace = ReplayWorkspace(self._plan_store, dataset)
        return self._replay_workspace

    async def _observe_operation(self, operation: str, payload: dict) -> object:
        if operation == "observe_detail":
            try:
                signal_id = payload["signal_id"]
                return signal_id, self._observer.store.detail(self._client.user_id, signal_id)
            except ValueError as error:
                raise BrokerError("OBSERVE_INPUT", str(error)) from None
        if operation == "observe_pause":
            self._observer.pause(payload["plan_id"], "Paused by user")
            self._publish_observe(notice="Observe paused.")
            return None
        if operation != "observe_start":
            raise BrokerError("INVALID_INPUT", "Unknown Observe operation.")

        workspace = await self._workspace()
        now = self._broker_time()
        catalog = self._client.cached_symbols()
        if self._sync_observe() is None:
            raise BrokerError(
                "OBSERVE_ACCOUNT", "Connect to IQ Option and select an account balance."
            )
        if now is None or catalog is None or catalog.stale:
            raise BrokerError("OBSERVE_CATALOG", "Refresh Markets and wait for fresh broker time.")
        selected, criteria = payload["plan_ids"], payload["criteria"]
        if not selected or not isinstance(criteria, ObserveCriteria):
            raise BrokerError("OBSERVE_INPUT", "Select saved plans and Observe criteria.")
        plans = {plan.plan_id: plan for plan in workspace.store.plans()}
        reports = {}
        for report in workspace.store.recent_runs():
            if report.status is ReplayStatus.PASSED:
                reports.setdefault((report.plan_id, report.plan_version), report)
        started, skipped = 0, []
        for identifier in dict.fromkeys(selected):
            plan = plans.get(identifier)
            replay = reports.get((plan.plan_id, plan.version)) if plan else None
            if not plan or not replay:
                skipped.append(
                    f"{plan.name if plan else 'Unknown plan'}: current version needs a passed Replay."
                )
                continue
            market = resolve_market(plan, replay, catalog.symbols)
            if market is None:
                skipped.append(f"{plan.name}: no matching symbol and product in this account.")
                continue
            if self._observer.start(plan, replay, market, criteria, now):
                started += 1
            else:
                skipped.append(f"{plan.name}: this market and product are already being observed.")
        if not started:
            raise BrokerError("OBSERVE_INPUT", " ".join(skipped))
        self._publish_observe(
            notice=f"Started Observe for {started} plan(s). {' '.join(skipped)}".strip()
        )
        return started

    async def _run_replay(
        self, request: ReplayRequest | ReplaySelection | BacktestRequest, recordings=()
    ) -> None:
        workspace = self._replay_workspace
        try:
            if isinstance(request, BacktestRequest):
                progress = self.replay_progress.emit
                if recordings:
                    datasets = await asyncio.to_thread(
                        lambda: tuple(ReplayDataset.load(path) for path in recordings)
                    )
                else:
                    datasets = await load_iq_recordings(
                        self._client, request, lambda percent, name: progress(percent // 2, name)
                    )
                view = await asyncio.to_thread(run_backtest, request, datasets)
                progress(100, "Report")
            elif isinstance(request, ReplaySelection):
                dataset = workspace.dataset
                if request.broker_history:
                    catalog = self._client.cached_symbols()
                    market = (
                        next(
                            (
                                symbol
                                for symbol in catalog.symbols
                                if (symbol.active_id, symbol.symbol, symbol.product)
                                == request.market
                            ),
                            None,
                        )
                        if catalog is not None
                        else None
                    )
                    if market is None:
                        raise BrokerError(
                            "REPLAY_MARKET", "Connect and select an IQ Option market."
                        )
                    session = request.us_session()
                    if session is not None:
                        dataset = await load_us_open_history(self._client, market, session)
                    elif request.from_at is not None and request.to_at is not None:
                        candles = await self._client.get_candles_between(
                            market.active_id, 60, request.from_at, request.to_at, warmup_bars=32
                        )
                        dataset = ReplayDataset.from_broker(candles, market)
                    else:
                        candles = await self._client.get_candles(market.active_id, 60, count=500)
                        dataset = ReplayDataset.from_broker(candles, market)
                view = await workspace.run_selection(request, dataset, self.replay_progress.emit)
            else:
                plans = workspace.replay_targets(request)
                view = await workspace.replay(plans, request, self.replay_progress.emit)
        except asyncio.CancelledError:
            self.completed.emit("plans_replay_done", workspace.view(), None)
        except BrokerError as error:
            self.completed.emit("plans_replay_done", None, (error.code, error.message))
        except ValueError as error:
            self.completed.emit("plans_replay_done", workspace.view(), ("REPLAY_INPUT", str(error)))
        except Exception as error:  # noqa: BLE001 - Sanitize errors crossing into the UI.
            log.error("Replay failed: type=%s", type(error).__name__)
            self.completed.emit(
                "plans_replay_done", None, ("REPLAY_FAILED", "Could not complete the replay.")
            )
        else:
            self.completed.emit("plans_replay_done", view, None)

    async def _sign_in(
        self, login: SavedLogin, *, remember: bool | None
    ) -> Session | AuthChallenge:
        result = await self._client.login(login.identifier, login.secret)
        store = self._credential_store
        if isinstance(result, Session) and store is not None:
            try:
                if remember is True:
                    await asyncio.to_thread(store.save, login)
                    self._saved_identifier = login.identifier
                    self._keychain_warning = None
                elif remember is False and self._saved_identifier is not None:
                    await self._forget_keychain_login()
            except CredentialStoreError as error:
                self._keychain_warning = str(error)
        return result

    async def _sign_in_from_keychain(self) -> Session | AuthChallenge | None:
        store = self._credential_store
        if store is None:
            return None
        try:
            login = await asyncio.to_thread(store.load)
        except CredentialStoreError as error:
            self._keychain_warning = str(error)
            raise BrokerError("KEYCHAIN_UNAVAILABLE", str(error)) from None
        self._keychain_warning = None
        self._saved_identifier = login.identifier if login else None
        if login is not None:
            return await self._sign_in(login, remember=None)
        return None

    async def _forget_keychain_login(self) -> bool:
        if self._credential_store is None:
            return False
        try:
            await asyncio.to_thread(self._credential_store.forget)
        except CredentialStoreError as error:
            self._keychain_warning = str(error)
            return False
        self._saved_identifier = None
        self._keychain_warning = None
        return True

    def _change_watch(self, operation: str, payload: dict) -> None:
        client = self._client
        user_id = client.user_id
        if user_id is None or user_id != payload["user_id"]:
            raise BrokerError("ACCOUNT_UNAVAILABLE", "Connect the account to change its watchlist.")
        key = (payload["active_id"], Product(payload["product"]))
        if operation == "watch_add":
            if client.state is not SessionState.CONNECTED:
                raise BrokerError("SESSION_EXPIRED", "Connect the account to watch new markets.")
            catalog = client.cached_symbols()
            symbols = catalog.symbols if catalog else ()
            symbol = next((s for s in symbols if (s.active_id, s.product) == key), None)
            if symbol is None:
                raise BrokerError("SYMBOL_UNAVAILABLE", "Select a listed market to watch.")
            self._watch_store.add(user_id, WatchItem(*key, symbol.symbol))
        else:
            self._watch_store.remove(user_id, key)
        self._watch_items = self._watch_store.list(user_id)

    def _publish(self) -> None:
        client = self._client
        catalog = client.cached_symbols()
        symbols = catalog.symbols if catalog else ()
        user_changed = self._watch_user != client.user_id
        if user_changed:
            self._watch_user = client.user_id
            self._watch_items = self._watch_store.list(client.user_id) if client.user_id else ()
            self._market_data.subscribe((), connected=False)
            self._chart_key = None
            self._changed_prices.clear()
        listed = {(symbol.active_id, symbol.product) for symbol in symbols}
        self._watch_prices = tuple(
            item.price_key for item in self._watch_items if item.key in listed
        )
        self._sync_observe()
        server_time = self._broker_time()
        orders = tuple(client.list_orders())
        self._open_orders = tuple(order for order in orders if order.state is OrderState.ACCEPTED)
        self._practice.maintain(server_time, orders)
        self._subscribe_prices()
        if user_changed:
            self._publish_observe()
        self.snapshot.emit(
            DesktopSnapshot(
                state=client.state,
                user_id=client.user_id,
                selected_balance_id=client.selected_balance_id,
                balances=tuple(client.balances),
                symbols=symbols,
                orders=orders,
                catalog_at=catalog.refreshed_at if catalog else None,
                catalog_stale=catalog.stale if catalog else True,
                server_time=server_time,
                sampled_at=time.monotonic(),
                watchlist=self._watch_rows(server_time),
                saved_identifier=self._saved_identifier,
                keychain_warning=self._keychain_warning,
                practice=self._practice.view(server_time, orders),
                live_results=self._position_results(server_time),
            )
        )

    def _position_results(self, server_time: float | None):
        results = []
        for order in self._open_orders:
            price = self._market_data.snapshot((order.active_id, 60), server_time)
            result = estimate_open_order(order, price, server_time)
            if result is not None:
                results.append(result)
        return tuple(results)

    async def _poll(self) -> None:
        while True:
            await asyncio.sleep(1)
            self._publish()
