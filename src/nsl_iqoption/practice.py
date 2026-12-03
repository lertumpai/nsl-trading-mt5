"""Reviewed account-scoped Practice rounds and closed-candle execution."""

import asyncio
import logging
import sqlite3
from collections import Counter
from dataclasses import asdict, dataclass
from decimal import Decimal
from heapq import heappop, heappush
from itertools import count
from time import monotonic, time
from uuid import NAMESPACE_URL, uuid4, uuid5

from .errors import BrokerError
from .market_data import PriceStatus
from .models import AutoOrigin, OrderInput, OrderState
from .observe import account_risk
from .plans import Strategy, TradePlan
from .practice_report import render_practice_report
from .protocol import dumps, expiration_for, loads
from .risk import check_risk
from .technical import Direction, evaluate, history_length

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PracticeLimits:
    minutes: int = 15
    max_orders: int = 6
    stake_budget: Decimal = Decimal(6)
    max_open: int = 2
    max_exposure: Decimal = Decimal(3)
    daily_loss: Decimal = Decimal(5)
    one_per_market: bool = False

    def __post_init__(self):
        values = (self.minutes, self.max_orders, self.max_open)
        if any(type(value) is not int or not 1 <= value <= 100 for value in values):
            raise ValueError("Duration, order limit and open limit must be integers from 1 to 100.")
        amounts = (self.stake_budget, self.max_exposure, self.daily_loss)
        if any(not amount.is_finite() or amount <= 0 for amount in amounts):
            raise ValueError("Round stake, exposure and daily loss limits must be positive.")
        if type(self.one_per_market) is not bool:
            raise ValueError("One submission per market must be either enabled or disabled.")


@dataclass(frozen=True)
class PracticeTarget:
    plan: TradePlan
    active_id: str

    @property
    def key(self):
        return self.active_id, self.plan.settings.product

    @property
    def price_key(self):
        return self.active_id, self.plan.settings.timeframe


@dataclass(frozen=True)
class PracticeReview:
    token: str
    user_id: str
    balance_id: str
    currency: str
    limits: PracticeLimits
    targets: tuple[PracticeTarget, ...]
    valid_until: float
    resume_round_id: str | None = None


@dataclass(frozen=True)
class Candidate:
    target: PracticeTarget
    direction: Direction
    expiration: int
    origin: AutoOrigin


@dataclass(frozen=True)
class PracticeView:
    round_id: str = ""
    balance_id: str = ""
    status: str = "Ready"
    reason: str = ""
    targets: tuple[tuple[str, int, str, str, str], ...] = ()
    remaining_seconds: int = 0
    remaining_stake: Decimal = Decimal(0)
    sent: int = 0
    max_orders: int = 0
    pending: int = 0
    unknown: int = 0
    settled_pairs: int = 0
    events: tuple[tuple[float, str, str, str, str], ...] = ()
    paused_plans: tuple[str, ...] = ()
    currency: str = ""
    net_pnl: Decimal = Decimal(0)

    @property
    def running(self) -> bool:
        return self.status == "Running"


class PracticeAuto:
    def __init__(self, path, client, plans, observe_store, broker_time, publish):
        self._db = sqlite3.connect(path, timeout=10)
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS practice_rounds (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, balance_id TEXT NOT NULL,
                deadline REAL NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL,
                snapshot TEXT NOT NULL, lease TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS practice_rounds_account ON practice_rounds(user_id, balance_id);
            CREATE TABLE IF NOT EXISTS practice_events (
                round_id TEXT NOT NULL, at REAL NOT NULL, symbol TEXT NOT NULL,
                signal_id TEXT NOT NULL, code TEXT NOT NULL, detail TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS practice_events_round ON practice_events(round_id);
            CREATE TABLE IF NOT EXISTS practice_plan_pauses (
                round_id TEXT NOT NULL, plan_id TEXT NOT NULL, PRIMARY KEY (round_id, plan_id)
            );
        """)
        self.client = client
        self.plans = plans
        self.observe_store = observe_store
        self.broker_time = broker_time
        self.publish = publish
        self.ticket: PracticeReview | None = None
        self.running: PracticeReview | None = None
        self.round_id = ""
        self.deadline = 0.0
        self._lease = ""
        self._last_close = {}
        self._resumed_after: dict[str, int] = {}
        self._paused: set[str] = set()
        self._queue = []
        self._ordinal = count()
        self._drain_task: asyncio.Task | None = None

    @property
    def targets(self) -> tuple[PracticeTarget, ...]:
        return (
            tuple(t for t in self.running.targets if t.plan.plan_id not in self._paused)
            if self.running
            else ()
        )

    def _scope(self):
        now = self.broker_time()
        balance_id = self.client.selected_balance_id
        balance = next((b for b in self.client.balances if b.id == balance_id), None)
        if now is None or not self.client.user_id or balance is None or balance.mode != "practice":
            raise BrokerError(
                "AUTO_ACCOUNT", "Connect, select a Practice balance and wait for broker time."
            )
        return now, balance

    def _eligible(self, plan_ids, balance, now) -> tuple[PracticeTarget, ...]:
        catalog = self.client.cached_symbols()
        if catalog is None or catalog.stale:
            raise BrokerError("AUTO_CATALOG", "Refresh Markets before reviewing a Practice round.")
        plans = {p.plan_id: p for p in self.plans.plans()}
        orders = tuple(self.client.list_orders())
        targets = []
        for plan_id in dict.fromkeys(plan_ids):
            plan = plans.get(plan_id)
            if plan is None or plan.settings.strategy not in (Strategy.PULLBACK, Strategy.TREND):
                raise BrokerError("AUTO_PLAN", "Select a current Pullback or Trend Following plan.")
            settings = plan.settings
            compatible = [
                market
                for market in catalog.symbols
                if market.product is settings.product
                and market.symbol.casefold() == settings.symbol.casefold()
            ]
            market = next((m for m in compatible if m.active_id == settings.active_id), None)
            if market is None and len(compatible) == 1:
                market = compatible[0]
            if market is None:
                raise BrokerError(
                    "AUTO_MARKET", f"{plan.name}: choose a product listed on this account."
                )
            key = (market.active_id, market.product)
            trigger = check_risk(
                plan.settings,
                market,
                account_risk(balance, orders, market, now),
                now,
            )
            if not trigger.allowed and trigger.code != "COOLDOWN":
                raise BrokerError(trigger.code, f"{plan.name}: {trigger.detail}")
            if any(target.key == key for target in targets):
                raise BrokerError("AUTO_PLAN", f"Review one plan per product for {market.symbol}.")
            targets.append(PracticeTarget(plan, market.active_id))
        if not targets:
            raise BrokerError("AUTO_PLAN", "Select at least one saved plan.")
        return tuple(targets)

    @staticmethod
    def _snapshot(review: PracticeReview) -> dict:
        return {
            "currency": review.currency,
            "limits": asdict(review.limits),
            "strategies": {t.plan.plan_id: t.plan.settings.strategy.value for t in review.targets},
            "markets": {t.plan.plan_id: t.active_id for t in review.targets},
            "targets": [
                [t.plan.plan_id, t.plan.version, t.plan.name, "", ""] for t in review.targets
            ],
        }

    def _latest(self):
        if self.client.user_id is None:
            return None
        return self._db.execute(
            """SELECT id, balance_id, deadline, status, reason, snapshot, lease
               FROM practice_rounds WHERE user_id=? AND balance_id=? ORDER BY rowid DESC LIMIT 1""",
            (self.client.user_id, self.client.selected_balance_id),
        ).fetchone()

    def _validate_review_limits(self, review, balance, now, orders, round_id=None):
        limits = review.limits
        round_orders = [o for o in orders if o.auto and o.auto.round_id == round_id]
        spent = sum((o.amount for o in round_orders), Decimal(0))
        if len(round_orders) >= limits.max_orders or any(
            t.plan.settings.risk.stake > min(limits.stake_budget - spent, limits.max_exposure)
            for t in review.targets
        ):
            raise BrokerError(
                "ROUND_BUDGET", "The remaining round budget cannot cover every selected plan."
            )
        if any(
            o.balance_id == balance.id and o.state in (OrderState.SUBMITTING, OrderState.UNKNOWN)
            for o in orders
        ):
            raise BrokerError(
                "SETTLEMENT_UNRESOLVED", "Reconcile unresolved orders on this Practice balance."
            )
        self._daily_loss_gate(balance.id, now, orders, limits.daily_loss)

    @staticmethod
    def _daily_loss_gate(balance_id, now, orders, limit) -> None:
        pnl = Decimal(0)
        for order in orders:
            if (
                order.balance_id == balance_id
                and order.state is OrderState.SETTLED
                and order.expiration // 86400 == int(now) // 86400
            ):
                if order.net_profit is None:
                    raise BrokerError(
                        "DAILY_PNL_UNKNOWN", "A settled order has no verified net P/L."
                    )
                pnl += order.net_profit
        if pnl <= -limit:
            raise BrokerError(
                "DAILY_LOSS_LIMIT", "The Practice balance reached the round's daily loss limit."
            )

    def review(self, plan_ids, limits: PracticeLimits, *, resume=False) -> PracticeReview:
        self.ticket = None
        if self.running is not None or (self._drain_task and not self._drain_task.done()):
            raise BrokerError(
                "AUTO_ACTIVE", "Stop or pause and wait for the current submission before reviewing."
            )
        if not isinstance(limits, PracticeLimits):
            raise BrokerError("AUTO_LIMITS", "Review a complete set of round limits.")
        now, balance = self._scope()
        row = self._latest() if resume else None
        if resume:
            if row is None or row[3] not in ("Paused", "Running") or now >= row[2]:
                raise BrokerError("AUTO_RESUME", "There is no paused round with time remaining.")
            saved = loads(row[5])
            plan_ids = tuple(t[0] for t in saved["targets"])
            limits = PracticeLimits(
                **{
                    **saved["limits"],
                    **{
                        key: Decimal(saved["limits"][key])
                        for key in ("stake_budget", "max_exposure", "daily_loss")
                    },
                }
            )
        targets = self._eligible(plan_ids, balance, now)
        review = PracticeReview(
            uuid4().hex,
            self.client.user_id,
            balance.id,
            balance.currency,
            limits,
            targets,
            monotonic() + 90,
            row[0] if row else None,
        )
        if row:
            saved_versions = {(target[0], target[1]) for target in saved["targets"]}
            current_versions = {(target.plan.plan_id, target.plan.version) for target in targets}
            if saved_versions != current_versions or any(
                saved.get("markets", {}).get(target.plan.plan_id, target.active_id)
                != target.active_id
                for target in targets
            ):
                raise BrokerError(
                    "AUTO_RESUME", "A reviewed plan version or product changed. Review a new round."
                )
        self._validate_review_limits(
            review, balance, now, self.client.list_orders(), review.resume_round_id
        )
        self.ticket = review
        return review

    def start(self, token: str) -> str:
        ticket, self.ticket = self.ticket, None
        if ticket is None or token != ticket.token or monotonic() >= ticket.valid_until:
            raise BrokerError("AUTO_REVIEW", "Review the round again before confirming.")
        now, balance = self._scope()
        if (ticket.user_id, ticket.balance_id, ticket.currency) != (
            self.client.user_id,
            balance.id,
            balance.currency,
        ):
            raise BrokerError("AUTO_ACCOUNT", "The Practice balance changed before confirmation.")
        if ticket.targets != self._eligible(
            tuple(t.plan.plan_id for t in ticket.targets), balance, now
        ):
            raise BrokerError("AUTO_REVIEW", "Plan eligibility changed. Review again.")
        self._validate_review_limits(
            ticket, balance, now, self.client.list_orders(), ticket.resume_round_id
        )
        lease = uuid4().hex
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if ticket.resume_round_id:
                row = self._latest()
                if (
                    row is None
                    or row[0] != ticket.resume_round_id
                    or row[3] not in ("Paused", "Running")
                    or now >= row[2]
                ):
                    raise BrokerError("AUTO_RESUME", "The paused round changed or expired.")
                round_id, deadline = row[0], row[2]
                self._db.execute(
                    "UPDATE practice_rounds SET status='Running', reason='', lease=? WHERE id=?",
                    (lease, round_id),
                )
            else:
                round_id, deadline = uuid4().hex, now + ticket.limits.minutes * 60
                self._db.execute(
                    """UPDATE practice_rounds SET status='Stopped', reason='Superseded by a reviewed round'
                       WHERE user_id=? AND balance_id=? AND status IN ('Running','Paused')""",
                    (ticket.user_id, ticket.balance_id),
                )
                self._db.execute(
                    "INSERT INTO practice_rounds VALUES (?, ?, ?, ?, 'Running', '', ?, ?)",
                    (
                        round_id,
                        ticket.user_id,
                        ticket.balance_id,
                        deadline,
                        dumps(self._snapshot(ticket)),
                        lease,
                    ),
                )
        self.round_id, self.deadline, self._lease = round_id, deadline, lease
        self.running = ticket
        self._paused = self._paused_plans(round_id)
        self._resumed_after.clear()
        self._last_close = {
            t.plan.plan_id: int(now) // t.plan.settings.timeframe * t.plan.settings.timeframe
            for t in ticket.targets
        }
        return round_id

    def cancel_review(self, token: str) -> None:
        if self.ticket is not None and self.ticket.token == token:
            self.ticket = None

    def _paused_plans(self, round_id: str) -> set[str]:
        return {
            plan_id
            for (plan_id,) in self._db.execute(
                "SELECT plan_id FROM practice_plan_pauses WHERE round_id=?", (round_id,)
            )
        }

    def set_plan_paused(self, plan_id: str, paused: bool) -> None:
        review = self.running
        target = (
            next((t for t in review.targets if t.plan.plan_id == plan_id), None) if review else None
        )
        if target is None:
            raise BrokerError("AUTO_PLAN", "Select an approved plan in the current round.")
        now = self.broker_time()
        if not paused:
            now, balance = self._scope()
            self._check_round(now, tuple(self.client.list_orders()), submitting=True)
            (confirmed,) = self._eligible((plan_id,), balance, now)
            if confirmed != target:
                raise BrokerError("AUTO_REVIEW", "This plan's reviewed evidence changed.")
            size = target.plan.settings.timeframe
            self._resumed_after[plan_id] = self._last_close[plan_id] = int(now) // size * size
        with self._db:
            if paused:
                self._db.execute(
                    "INSERT OR IGNORE INTO practice_plan_pauses VALUES (?, ?)",
                    (self.round_id, plan_id),
                )
            else:
                self._db.execute(
                    "DELETE FROM practice_plan_pauses WHERE round_id=? AND plan_id=?",
                    (self.round_id, plan_id),
                )
        self._paused = self._paused_plans(self.round_id)
        self._event(
            self.round_id,
            now or time(),
            target.plan.settings.symbol,
            "",
            "PLAN_PAUSED" if paused else "PLAN_RESUMED",
            target.plan.name,
        )

    def stop(self, reason: str, status="Paused") -> None:
        self.ticket = None
        if self.running is None:
            if status == "Stopped" and (row := self._latest()) is not None:
                with self._db:
                    self._db.execute(
                        "UPDATE practice_rounds SET status=?, reason=? WHERE id=? AND status IN ('Paused','Running')",
                        (status, reason, row[0]),
                    )
            return
        self.running = None
        with self._db:
            self._db.execute(
                "UPDATE practice_rounds SET status=?, reason=? WHERE id=? AND lease=? AND status='Running'",
                (status, reason, self.round_id, self._lease),
            )
        now = self.broker_time()
        while self._queue:
            _, _, candidate = heappop(self._queue)
            self._event(
                self.round_id,
                now or candidate.origin.decided_at,
                candidate.target.plan.settings.symbol,
                candidate.origin.signal_id,
                "AUTO_STOPPED",
                reason,
            )

    def _check_round(self, now, orders, *, submitting=False) -> PracticeReview:
        review = self.running
        if review is None or now is None:
            raise BrokerError("AUTO_PAUSED", "Practice is paused or broker time is stale.")
        _, balance = self._scope()
        if (self.client.user_id, balance.id, balance.currency) != (
            review.user_id,
            review.balance_id,
            review.currency,
        ):
            raise BrokerError("AUTO_ACCOUNT", "The selected Practice account changed.")
        if now >= self.deadline:
            raise BrokerError("ROUND_TIME", "The round reached its time limit.")
        row = self._latest()
        if row is None or (row[0], row[3], row[6]) != (self.round_id, "Running", self._lease):
            raise BrokerError("AUTO_PAUSED", "Another session changed this round.")
        versions = {p.plan_id: p.version for p in self.plans.plans()}
        if any(versions.get(t.plan.plan_id) != t.plan.version for t in self.targets):
            raise BrokerError("AUTO_PLAN", "An approved plan version changed.")
        if any(
            o.balance_id == review.balance_id
            and (
                o.state is OrderState.UNKNOWN
                or (
                    o.state is OrderState.SUBMITTING
                    and not (submitting and o.auto is not None and o.auto.round_id == self.round_id)
                )
            )
            for o in orders
        ):
            raise BrokerError("SETTLEMENT_UNRESOLVED", "An unresolved order needs reconciliation.")
        self._daily_loss_gate(review.balance_id, now, orders, review.limits.daily_loss)
        round_orders = [o for o in orders if o.auto and o.auto.round_id == self.round_id]
        spent = sum((o.amount for o in round_orders), Decimal(0))
        if len(round_orders) >= review.limits.max_orders or all(
            spent + t.plan.settings.risk.stake > review.limits.stake_budget for t in review.targets
        ):
            raise BrokerError("ROUND_BUDGET", "The round reached its order or stake limit.")
        return review

    def maintain(self, now, orders) -> None:
        if self.running is None:
            return
        try:
            # An in-flight reservation is ours; a failed or uncorrelated send still pauses.
            in_flight = self._drain_task is not None and not self._drain_task.done()
            self._check_round(now, orders, submitting=in_flight)
        except BrokerError as error:
            self._halt(error)

    def _halt(self, error: BrokerError) -> None:
        status = "Finished" if error.code in ("ROUND_TIME", "ROUND_BUDGET") else "Paused"
        self.stop(error.message, status)

    def prices(self, changed, data, now, catalog) -> None:
        if self.running is None or now is None or catalog is None or catalog.stale:
            return
        markets = {(s.active_id, s.product): s for s in catalog.symbols}
        for target in self.targets:
            if target.price_key not in changed:
                continue
            plan = target.plan
            price = data.snapshot(target.price_key, now)
            candles = price.closed_candles
            if not candles or candles[-1].end <= self._last_close[plan.plan_id]:
                continue
            close = candles[-1].end
            self._last_close[plan.plan_id] = close
            signal_id = uuid5(
                NAMESPACE_URL,
                f"nsl:auto:{self.running.user_id}:{self.running.balance_id}:{plan.plan_id}:{plan.version}:{close}",
            ).hex
            if (
                price.status is PriceStatus.STALE
                or not close <= now < close + plan.settings.timeframe
            ):
                self._event(
                    self.round_id,
                    now,
                    plan.settings.symbol,
                    signal_id,
                    "PRICE_STALE",
                    "The closed candle missed its decision window.",
                )
                continue
            signal = evaluate(plan.settings, candles[-history_length(plan.settings) :], close)
            if signal.direction is Direction.WAIT:
                self._event(
                    self.round_id, now, plan.settings.symbol, signal_id, signal.code, signal.detail
                )
                continue
            market = markets.get(target.key)
            try:
                if market is None:
                    raise BrokerError(
                        "MARKET_DATA_MISSING", "Product unavailable in the current catalog."
                    )
                expiration = expiration_for(market, plan.settings.expiry_minutes, close)
            except BrokerError as error:
                self._event(
                    self.round_id, now, plan.settings.symbol, signal_id, error.code, error.message
                )
                continue
            receipt_delay = (
                max(0, monotonic() - price.confirmed_monotonic)
                if price.confirmed_monotonic is not None
                else 0
            )
            cutoff = expiration - market.purchase_cutoff
            origin = AutoOrigin(
                self.round_id,
                plan.plan_id,
                plan.version,
                signal_id,
                close,
                now - receipt_delay,
                now,
                cutoff,
                "",
                "",
            )
            heappush(
                self._queue,
                (
                    cutoff,
                    next(self._ordinal),
                    Candidate(target, signal.direction, expiration, origin),
                ),
            )
            self._event(
                self.round_id,
                now,
                plan.settings.symbol,
                signal_id,
                "QUEUED",
                f"{signal.direction} · {signal.detail}",
            )
        if self._queue and (self._drain_task is None or self._drain_task.done()):
            self._drain_task = asyncio.create_task(self._drain(data))

    async def _drain(self, data) -> None:
        while self._queue and self.running is not None:
            _, _, candidate = heappop(self._queue)
            review = self.running
            target, origin = candidate.target, candidate.origin
            settings = target.plan.settings
            try:
                self._check_round(self.broker_time(), tuple(self.client.list_orders()))
                order = await self.client.submit_auto_order(
                    OrderInput(
                        target.active_id,
                        settings.product,
                        candidate.direction.value.lower(),
                        settings.risk.stake,
                        settings.expiry_minutes,
                    ),
                    user_id=review.user_id,
                    balance_id=review.balance_id,
                    currency=review.currency,
                    expiration=candidate.expiration,
                    origin=origin,
                    gate=lambda balance, market, at, orders, candidate=candidate: self._gate(
                        candidate, data, balance, market, at, orders
                    ),
                )
                code, detail = order.state.value, f"Order {order.local_id}"
                if order.error_code:
                    detail += f" · {order.error_code}"
                if order.state is OrderState.UNKNOWN:
                    self.stop("A Practice submission is UNKNOWN. Reconcile it in Orders.")
            except BrokerError as error:
                code, detail = error.code, error.message
                if code in (
                    "AUTO_ACCOUNT",
                    "AUTO_PAUSED",
                    "AUTO_PLAN",
                    "SETTLEMENT_UNRESOLVED",
                    "ROUND_BUDGET",
                    "ROUND_TIME",
                    "DAILY_LOSS_LIMIT",
                    "DAILY_PNL_UNKNOWN",
                    "SESSION_EXPIRED",
                    "ORDER_STATUS_UNKNOWN",
                ):
                    self._halt(error)
            except Exception as error:  # noqa: BLE001 - Log only the error type at the broker boundary.
                log.error("Practice execution paused: type=%s", type(error).__name__)
                code, detail = "AUTO_ERROR", "Execution paused. Check the recorded order state."
                self.stop(detail)
            self._event(
                origin.round_id,
                self.broker_time() or origin.decided_at,
                settings.symbol,
                origin.signal_id,
                code,
                detail,
            )
            self.publish()

    def _gate(self, candidate, data, balance, market, now, orders) -> None:
        origin, settings = candidate.origin, candidate.target.plan.settings
        review = self._check_round(now, orders)
        if origin.round_id != self.round_id or candidate.target not in review.targets:
            raise BrokerError("AUTO_PAUSED", "The signal belongs to an earlier round.")
        if origin.plan_id in self._paused or origin.candle_close <= self._resumed_after.get(
            origin.plan_id, 0
        ):
            raise BrokerError("PLAN_PAUSED", "This signal was interrupted by a plan pause.")
        if (
            market.active_id,
            market.product,
        ) != candidate.target.key or market.symbol.casefold() != settings.symbol.casefold():
            raise BrokerError("AUTO_SYMBOL", "The reviewed symbol or product changed.")
        if now >= origin.cutoff_at or now >= origin.candle_close + settings.timeframe:
            raise BrokerError(
                "PURCHASE_WINDOW_CLOSED", "The original signal's decision window closed."
            )
        price = data.snapshot(candidate.target.price_key, now)
        if (
            price.status is not PriceStatus.READY
            or not price.closed_candles
            or price.closed_candles[-1].end != origin.candle_close
        ):
            raise BrokerError("PRICE_STALE", "A fresh copy of the signal candle is unavailable.")
        exposure = account_risk(balance, orders, market, now)
        decision = check_risk(settings, market, exposure, now, signal_at=origin.candle_close)
        if not decision.allowed:
            raise BrokerError(decision.code, decision.detail)
        if decision.expiry_at != candidate.expiration:
            raise BrokerError("PURCHASE_WINDOW_CLOSED", "The signal's original expiry changed.")
        spent = sum(
            (o.amount for o in orders if o.auto and o.auto.round_id == origin.round_id), Decimal(0)
        )
        limits, stake = review.limits, settings.risk.stake
        if limits.one_per_market and any(
            order.active_id == market.active_id
            and order.auto is not None
            and order.auto.round_id == origin.round_id
            for order in orders
        ):
            raise BrokerError(
                "ROUND_MARKET_LIMIT", "This round already used this pair's submission."
            )
        if spent + stake > limits.stake_budget:
            raise BrokerError("ROUND_STAKE", "This stake exceeds the remaining round budget.")
        if (
            exposure.open_count >= limits.max_open
            or exposure.exposure + stake > limits.max_exposure
        ):
            raise BrokerError("EXPOSURE_LIMIT", "Open orders share the Practice exposure limit.")

    def _event(self, round_id, at, symbol, signal_id, code, detail) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO practice_events VALUES (?, ?, ?, ?, ?, ?)",
                (round_id, at, symbol, signal_id, code, detail),
            )

    def view(self, now, orders) -> PracticeView:
        row = self._latest()
        if row is None:
            return PracticeView()
        round_id, balance_id, deadline, status, reason, raw, lease = row
        if status == "Running" and (self.running is None or lease != self._lease):
            status, reason = "Paused", "Round inactive in this session. Review before resuming."
        snapshot = loads(raw)
        limits = snapshot["limits"]
        sent = [o for o in orders if o.auto and o.auto.round_id == round_id]
        pending = sum(
            o.state in (OrderState.SUBMITTING, OrderState.ACCEPTED, OrderState.UNKNOWN)
            for o in sent
        )
        unknown = sum(o.state is OrderState.UNKNOWN for o in sent)
        settled = {
            o.active_id for o in sent if o.state is OrderState.SETTLED and o.net_profit is not None
        }
        if status in ("Stopped", "Finished") and not pending and len(settled) < 2:
            reason += " · Insufficient evidence for a two-pair pilot."
        decisions = tuple(
            self._db.execute(
                """SELECT at, symbol, signal_id, code, detail FROM practice_events
                   WHERE round_id=? AND code <> 'SETTLED' ORDER BY rowid DESC LIMIT 100""",
                (round_id,),
            )
        )
        settlements = tuple(
            (
                o.settled_at,
                o.symbol,
                o.auto.signal_id,
                "SETTLED",
                f"Broker ID {o.broker_id} · {o.net_profit:+} {o.currency}"
                if o.net_profit is not None
                else f"Broker ID {o.broker_id} · net P/L unavailable",
            )
            for o in sent
            if o.state is OrderState.SETTLED and o.settled_at is not None
        )
        events = tuple(
            sorted((*decisions, *settlements), key=lambda event: event[0], reverse=True)[:100]
        )
        return PracticeView(
            round_id,
            balance_id,
            status,
            reason,
            tuple(map(tuple, snapshot["targets"])),
            max(0, int(deadline - now)) if now is not None else 0,
            Decimal(limits["stake_budget"]) - sum((o.amount for o in sent), Decimal(0)),
            len(sent),
            limits["max_orders"],
            pending,
            unknown,
            len(settled),
            events,
            tuple(sorted(self._paused_plans(round_id))),
            snapshot["currency"],
            sum(
                (
                    o.net_profit
                    for o in sent
                    if o.state is OrderState.SETTLED and o.net_profit is not None
                ),
                Decimal(0),
            ),
        )

    async def report(self, round_id: str) -> str:
        current = self._latest()
        if current is None or current[0] != round_id:
            raise BrokerError("AUTO_REPORT", "Select the Practice balance for this round.")
        user_id, balance_id = self.client.user_id, current[1]
        orders = tuple(
            o
            for o in self.client.list_orders()
            if o.auto
            and o.auto.round_id == round_id
            and o.mode == "practice"
            and o.balance_id == balance_id
        )
        history, errors = {}, {}
        for product in dict.fromkeys(order.product for order in orders if order.broker_id):
            try:
                history[product] = await self.client.practice_history(balance_id, product)
            except BrokerError as error:
                errors[product] = error.code
        latest = self._latest()
        if self.client.user_id != user_id or latest is None or latest[0] != round_id:
            raise BrokerError("AUTO_REPORT", "The selected round changed while fetching history.")
        now = self.broker_time()
        all_orders = tuple(self.client.list_orders())
        newest_orders = tuple(o for o in all_orders if o.auto and o.auto.round_id == round_id)
        view = self.view(now, all_orders)
        observations = {target[4] for target in view.targets}
        observed_skips = Counter(
            event.reason
            for event in self.observe_store.view(user_id).events
            if event.run_id in observations and event.action == "Skip"
        )
        round_settings = loads(latest[5])
        strategies = {run.run_id: run.strategy for run in self.plans.recent_runs()}
        strategies.update(round_settings.get("strategies", {}))
        return render_practice_report(
            view,
            newest_orders,
            history,
            strategies,
            limits=round_settings["limits"],
            deadline=latest[2],
            checked_at=now or time(),
            history_errors=errors,
            observe_skips=observed_skips,
        )

    async def close(self) -> None:
        self.stop("App closed")
        if self._drain_task is not None and not self._drain_task.done():
            self._drain_task.cancel()
            await asyncio.gather(self._drain_task, return_exceptions=True)
        self._db.close()
