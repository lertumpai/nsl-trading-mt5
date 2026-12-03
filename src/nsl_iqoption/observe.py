"""Read-only live observations and durable decision evidence."""

import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from pathlib import Path
from time import monotonic, time
from uuid import NAMESPACE_URL, uuid4, uuid5

from .market_data import MarketSnapshot, PriceKey, PriceStatus
from .models import Balance, Order, OrderState, Symbol
from .plans import TradePlan
from .protocol import dumps, loads
from .replay import ReplayReport, ReplayStatus
from .risk import RiskSnapshot, check_risk
from .technical import Direction, evaluate, history_length

AccountScope = tuple[str, str]


@dataclass(frozen=True)
class ObserveCriteria:
    min_minutes: int = 15
    min_signals: int = 3
    min_timely: int = 90

    def __post_init__(self):
        if self.min_minutes < 1 or self.min_signals < 1 or not 0 <= self.min_timely <= 100:
            raise ValueError(
                "Choose a positive duration and signal count, with timely signals between 0% and 100%."
            )


@dataclass(frozen=True)
class ObserveRun:
    run_id: str
    user_id: str
    balance_id: str
    plan_id: str
    version: int
    name: str
    symbol: str
    active_id: str
    product: str
    timeframe: int
    replay_id: str
    synthetic_replay: bool
    criteria: ObserveCriteria
    started_at: float
    ended_at: float | None = None
    end_reason: str = ""
    signals: int = 0
    timely: int = 0
    skipped: int = 0

    def result(self, now: float) -> str:
        elapsed = (self.ended_at if self.ended_at is not None else now) - self.started_at
        if (
            elapsed < self.criteria.min_minutes * 60
            or self.signals < self.criteria.min_signals
            or not self.skipped
        ):
            return "Collecting evidence" if self.ended_at is None else "Insufficient evidence"
        if self.timely * 100 < self.signals * self.criteria.min_timely:
            return "Below timing target"
        return "Criteria met"


@dataclass(frozen=True)
class ObserveEvent:
    signal_id: str
    run_id: str
    time: float
    action: str
    reason: str
    detail: str
    candle_close: int | None = None
    direction: str = ""
    expiry_at: int | None = None
    cutoff_at: int | None = None
    payout: Decimal | None = None
    feed_delay_ms: int | None = None


@dataclass(frozen=True)
class ObserveView:
    user_id: str | None
    runs: tuple[ObserveRun, ...] = ()
    events: tuple[ObserveEvent, ...] = ()
    samples: tuple[tuple[str, float], ...] = ()
    notice: str = ""


class ObserveStore:
    def __init__(self, path: Path):
        self._db = sqlite3.connect(path, timeout=10)
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS observe_runs (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, payload TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS observe_runs_user ON observe_runs(user_id);
            CREATE TABLE IF NOT EXISTS observe_events (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES observe_runs(id),
                payload TEXT NOT NULL, evidence TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS observe_events_run ON observe_events(run_id);
        """)

    def save(self, run: ObserveRun) -> None:
        with self._db:
            self._db.execute(
                """
                INSERT INTO observe_runs (id, user_id, payload) VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET payload=excluded.payload
            """,
                (run.run_id, run.user_id, dumps(asdict(run))),
            )

    def record(self, run: ObserveRun, event: ObserveEvent, evidence: dict) -> bool:
        with self._db:
            inserted = self._db.execute(
                "INSERT OR IGNORE INTO observe_events VALUES (?, ?, ?, ?)",
                (event.signal_id, run.run_id, dumps(asdict(event)), dumps(evidence)),
            )
            if not inserted.rowcount:
                return False
            self._db.execute(
                "UPDATE observe_runs SET payload=? WHERE id=?", (dumps(asdict(run)), run.run_id)
            )
            return True

    def view(self, user_id: str) -> ObserveView:
        runs = []
        for (payload,) in self._db.execute(
            "SELECT payload FROM observe_runs WHERE user_id=? ORDER BY rowid DESC", (user_id,)
        ):
            data = loads(payload)
            data["criteria"] = ObserveCriteria(**data["criteria"])
            data["started_at"] = float(data["started_at"])
            if data["ended_at"] is not None:
                data["ended_at"] = float(data["ended_at"])
            runs.append(ObserveRun(**data))
        events = tuple(
            _event(payload)
            for (payload,) in self._db.execute(
                """
            SELECT e.payload FROM observe_events e JOIN observe_runs r ON e.run_id=r.id
            WHERE r.user_id=? ORDER BY e.rowid DESC LIMIT 500
        """,
                (user_id,),
            )
        )
        return ObserveView(user_id, tuple(runs), events)

    def detail(self, user_id: str, signal_id: str) -> dict:
        row = self._db.execute(
            """
            SELECT e.evidence FROM observe_events e JOIN observe_runs r ON e.run_id=r.id
            WHERE r.user_id=? AND e.id=?
        """,
            (user_id, signal_id),
        ).fetchone()
        if row is None:
            raise ValueError("The selected observation is unavailable.")
        return loads(row[0])

    def close(self) -> None:
        self._db.close()


def _event(payload: str) -> ObserveEvent:
    item = loads(payload)
    item["time"] = float(item["time"])
    return ObserveEvent(**item)


@dataclass
class ActiveObserve:
    plan: TradePlan
    run: ObserveRun
    last_close: int
    feed_status: str = ""

    @property
    def price_key(self) -> PriceKey:
        return self.run.active_id, self.run.timeframe


def resolve_market(
    plan: TradePlan, replay: ReplayReport, symbols: tuple[Symbol, ...]
) -> Symbol | None:
    settings = plan.settings
    matches = [
        s
        for s in symbols
        if s.symbol.casefold() == settings.symbol.casefold() and s.product is settings.product
    ]
    exact = next((s for s in matches if s.active_id == settings.active_id), None)
    if exact is not None:
        return exact
    # Synthetic fixture IDs are local. Bind only an unambiguous identical ticker/product.
    return matches[0] if replay.synthetic and len(matches) == 1 else None


def account_risk(
    balance: Balance, orders: tuple[Order, ...], market: Symbol, at: float
) -> RiskSnapshot:
    same_balance = tuple(order for order in orders if order.balance_id == balance.id)
    open_orders = tuple(
        order
        for order in same_balance
        if order.state
        in (
            OrderState.ACCEPTED,
            OrderState.SUBMITTING,
            OrderState.UNKNOWN,
        )
    )
    daily = sum(
        (
            o.net_profit
            for o in same_balance
            if o.state is OrderState.SETTLED
            and o.net_profit is not None
            and o.expiration // 86_400 == int(at) // 86_400
        ),
        Decimal(0),
    )
    entries = [
        int(o.sent_at)
        for o in same_balance
        if o.active_id == market.active_id
        and o.sent_at is not None
        and o.state
        in (OrderState.ACCEPTED, OrderState.SETTLED, OrderState.SUBMITTING, OrderState.UNKNOWN)
    ]
    return RiskSnapshot(
        balance.amount,
        sum((o.amount for o in open_orders), Decimal(0)),
        len(open_orders),
        daily,
        max(entries, default=None),
        any(o.state in (OrderState.SUBMITTING, OrderState.UNKNOWN) for o in open_orders),
    )


class Observer:
    """Evaluate sealed bars with snapshots alone. This class has no order client."""

    def __init__(self, store: ObserveStore):
        self.store = store
        self.active: dict[str, ActiveObserve] = {}
        self.scope: AccountScope | None = None

    def sync(self, scope: AccountScope | None) -> bool:
        if scope == self.scope:
            return False
        changed = self.pause(None, "Connection or account changed")
        self.scope = scope
        return changed

    def start(
        self,
        plan: TradePlan,
        replay: ReplayReport,
        market: Symbol,
        criteria: ObserveCriteria,
        now: float,
    ) -> bool:
        if self.scope is None or plan.plan_id in self.active:
            return False
        if replay.status is not ReplayStatus.PASSED or (replay.plan_id, replay.plan_version) != (
            plan.plan_id,
            plan.version,
        ):
            return False
        if any(
            a.run.active_id == market.active_id and a.run.product == market.product
            for a in self.active.values()
        ):
            return False
        run = ObserveRun(
            uuid4().hex,
            *self.scope,
            plan.plan_id,
            plan.version,
            plan.name,
            market.symbol,
            market.active_id,
            market.product,
            plan.settings.timeframe,
            replay.run_id,
            replay.synthetic,
            criteria,
            time(),
        )
        self.store.save(run)
        activity = ActiveObserve(plan, run, int(now) // run.timeframe * run.timeframe)
        self.active[plan.plan_id] = activity
        self._feed(activity, "State", "OBSERVE_STARTED", "Waiting for the next closed candle.")
        return True

    def pause(self, plan_id: str | None, reason: str) -> bool:
        keys = tuple(self.active) if plan_id is None else (plan_id,)
        changed = False
        for key in keys:
            activity = self.active.pop(key, None)
            if activity is not None:
                activity.run = replace(activity.run, ended_at=time(), end_reason=reason)
                self._feed(activity, "State", "OBSERVE_PAUSED", reason)
                changed = True
        return changed

    def view(self, user_id: str | None, *, samples=(), notice: str = "") -> ObserveView:
        if user_id is None:
            return ObserveView(None, notice=notice)
        view = self.store.view(user_id)
        active_ids = {item.run.run_id for item in self.active.values()}
        # A previous process may have quit before closing the run.
        runs = tuple(
            r
            if r.ended_at is not None or r.run_id in active_ids
            else replace(r, ended_at=r.started_at, end_reason="Interrupted before completion")
            for r in view.runs
        )
        return replace(view, runs=runs, samples=tuple(samples), notice=notice)

    def _feed(self, activity: ActiveObserve, action: str, code: str, detail: str) -> bool:
        if activity.feed_status == code:
            return False
        activity.feed_status = code
        event = ObserveEvent(uuid4().hex, activity.run.run_id, time(), action, code, detail)
        run = replace(activity.run, skipped=activity.run.skipped + (action == "Skip"))
        if self.store.record(run, event, {}):
            activity.run = run
            return True
        return False

    def price(
        self,
        activity: ActiveObserve,
        price: MarketSnapshot,
        market: Symbol | None,
        account: Callable[[], RiskSnapshot],
        now: float | None,
        *,
        catalog_stale: bool,
    ) -> tuple[bool, tuple[str, float] | None]:
        candles = price.closed_candles
        if now is None:
            return self._feed(
                activity, "Skip", "BROKER_TIME_STALE", "Waiting for fresh broker time."
            ), None
        if not candles or candles[-1].end <= activity.last_close:
            if price.status is PriceStatus.STALE:
                return self._feed(activity, "Skip", "PRICE_STALE", price.reason), None
            if price.status is PriceStatus.WARMING_UP:
                return self._feed(activity, "State", "WARMING_UP", price.reason), None
            return False, None

        close = candles[-1].end
        activity.last_close = close
        activity.feed_status = ""
        run, plan = activity.run, activity.plan
        candles = candles[-history_length(plan.settings) :]
        signal = evaluate(plan.settings, candles, close)
        action, code, reason = "Wait", signal.code, signal.detail
        risk, risk_snapshot = None, None
        if price.status is PriceStatus.STALE or now - close >= run.timeframe:
            action, code, reason = (
                "Skip",
                "PRICE_STALE",
                price.reason
                if price.status is PriceStatus.STALE
                else "The closed bar arrived after its timeframe.",
            )
        elif signal.code == "WARMING_UP" and price.has_gap:
            action, code, reason = (
                "Skip",
                "DATA_GAP",
                "Rebuilding the strategy window after a gap in closed candles.",
            )
        elif signal.direction is not Direction.WAIT:
            if catalog_stale or market is None:
                action, code, reason = (
                    "Skip",
                    "CATALOG_STALE",
                    "Fresh market eligibility and payout are required.",
                )
            else:
                risk_snapshot = account()
                risk = check_risk(plan.settings, market, risk_snapshot, now, signal_at=close)
                action = "Would enter" if risk.allowed else "Skip"
                code, reason = risk.code, risk.detail
        expiry = risk.expiry_at if risk else None
        cutoff = expiry - market.purchase_cutoff if expiry is not None else None
        signal_id = uuid5(
            NAMESPACE_URL,
            f"nsl:observe:{run.user_id}:{run.balance_id}:{plan.plan_id}:{plan.version}:{close}",
        ).hex
        elapsed_since_receipt = (
            max(0, monotonic() - price.confirmed_monotonic)
            if price.confirmed_monotonic is not None
            else 0
        )
        event = ObserveEvent(
            signal_id,
            run.run_id,
            now,
            action,
            code,
            reason,
            close,
            signal.direction.value,
            expiry,
            cutoff,
            market.payout_percent if market else None,
            max(0, round((now - elapsed_since_receipt - close) * 1_000)),
        )
        candidate = signal.direction is not Direction.WAIT
        updated = replace(
            run,
            signals=run.signals + candidate,
            timely=run.timely + (candidate and cutoff is not None and now < cutoff),
            skipped=run.skipped + (action == "Skip"),
        )
        evidence = {
            "plan": asdict(plan),
            "candles": [asdict(c) for c in candles],
            "signal": asdict(signal),
            "risk": asdict(risk) if risk else None,
            "account": asdict(risk_snapshot) if risk_snapshot else None,
            "market": asdict(market) if market else None,
            "catalog_stale": catalog_stale,
        }
        if not self.store.record(updated, event, evidence):
            return False, None
        activity.run = updated
        if code == "PRICE_STALE":
            activity.feed_status = code
        return True, (
            (signal_id, price.confirmed_monotonic)
            if price.confirmed_monotonic is not None
            else None
        )
