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
from .gui_state import DesktopSnapshot, WatchRow
from .market_data import MarketData, PriceKey
from .models import AuthChallenge, Product, Session, SessionState
from .transport import WebSocketTransport
from .watchlist import WatchItem, WatchStore

log = logging.getLogger(__name__)


class BrokerWorker(QThread):
    ready = Signal()
    snapshot = Signal(object)
    completed = Signal(str, object, object)
    chart_updated = Signal(str, int, object, object)
    watchlist_updated = Signal(str, object)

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
        self._chart_key: PriceKey | None = None
        self._market_data: MarketData | None = None
        self._changed_prices: set[PriceKey] = set()
        self._price_flush: asyncio.TimerHandle | None = None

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
        self._market_data.subscribe(
            (*chart_keys, *self._watch_prices),
            connected=self._client.state is SessionState.CONNECTED,
        )

    def _price_updated(self, key: PriceKey) -> None:
        self._changed_prices.add(key)
        if self._price_flush is None:
            self._price_flush = self._loop.call_later(0.05, self._flush_prices)

    def _flush_prices(self) -> None:
        changed = self._changed_prices.copy()
        self._changed_prices.clear()
        self._price_flush = None
        if self._stopping or self._client.state is not SessionState.CONNECTED:
            return
        if self._chart_key in changed:
            series, error = self._market_data.cached(self._chart_key)
            if series is not None or error is not None:
                self.chart_updated.emit(*self._chart_key, series, error)
        if self._watch_user is not None and changed.intersection(self._watch_prices):
            self.watchlist_updated.emit(self._watch_user, self._watch_rows(self._broker_time()))

    def _broker_time(self) -> float | None:
        if self._client.state is not SessionState.CONNECTED:
            return None
        try:
            return self._client.transport.clock.now()
        except BrokerError:
            return None

    def _watch_rows(self, server_time: float | None) -> tuple[WatchRow, ...]:
        return tuple(
            WatchRow(item, self._market_data.snapshot(item.price_key, server_time))
            for item in self._watch_items
        )

    def shutdown(self) -> None:
        self._stopping = True
        if self._loop is not None:
            try:
                self._loop.call_soon_threadsafe(self._stop_in_loop)
            except RuntimeError:
                pass

    def _stop_in_loop(self) -> None:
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
            self._market_data = MarketData(
                self._client.get_candles,
                self._price_updated,
                stream=getattr(self._client, "listen_candles", None),
                request_timeout=self._timeout,
            )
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
            if self._price_flush is not None:
                self._price_flush.cancel()
            if poll is not None:
                poll.cancel()
                await asyncio.gather(poll, return_exceptions=True)
            if self._market_data is not None:
                await self._market_data.close()
            if self._watch_store is not None:
                self._watch_store.close()
            await self._client.close()

    async def _perform(self, operation: str, payload: dict) -> object:
        client = self._client
        if operation == "login":
            login = SavedLogin(payload.pop("identifier"), payload.pop("secret"))
            return await self._sign_in(login, remember=payload.get("remember"))
        if operation == "login_saved":
            return await self._sign_in_from_keychain()
        if operation == "forget_login":
            return await self._forget_keychain_login()
        if operation == "logout":
            return await client.logout()
        if operation == "symbols":
            return await client.list_symbols(refresh=True)
        if operation == "balances":
            return await client.list_balances()
        if operation == "balance":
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
        if self._watch_user != client.user_id:
            self._watch_user = client.user_id
            self._watch_items = self._watch_store.list(client.user_id) if client.user_id else ()
            self._market_data.subscribe((), connected=False)
            self._chart_key = None
            self._changed_prices.clear()
        listed = {(symbol.active_id, symbol.product) for symbol in symbols}
        self._watch_prices = tuple(
            item.price_key for item in self._watch_items if item.key in listed
        )
        self._subscribe_prices()
        server_time = self._broker_time()
        self.snapshot.emit(
            DesktopSnapshot(
                state=client.state,
                user_id=client.user_id,
                selected_balance_id=client.selected_balance_id,
                balances=tuple(client.balances),
                symbols=symbols,
                orders=tuple(client.list_orders()),
                catalog_at=catalog.refreshed_at if catalog else None,
                catalog_stale=catalog.stale if catalog else True,
                server_time=server_time,
                sampled_at=time.monotonic(),
                watchlist=self._watch_rows(server_time),
                saved_identifier=self._saved_identifier,
                keychain_warning=self._keychain_warning,
            )
        )

    async def _poll(self) -> None:
        while True:
            await asyncio.sleep(1)
            self._publish()
