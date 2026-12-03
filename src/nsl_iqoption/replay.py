"""Offline replay with separate decision, entry and settlement times."""

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from time import time
from uuid import uuid4

from .opening_range import STAGE_CODES, OpeningRange, OpeningRangeSignals
from .plans import TradePlan
from .replay_data import ReplayDataset
from .risk import RiskSnapshot, check_risk
from .technical import Direction, evaluate, history_length


class ReplayStatus(StrEnum):
    PASSED = "Passed"
    FAILED = "Failed"
    INSUFFICIENT = "Insufficient evidence"
    CANCELLED = "Cancelled"


@dataclass(frozen=True)
class ReplayWindow:
    calibration_start: int
    start: int
    end: int


@dataclass(frozen=True)
class ReplayCriteria:
    starting_funds: Decimal = Decimal(100)
    min_settled: int = 3
    min_coverage: Decimal = Decimal(70)
    min_net_pnl: Decimal = Decimal(-10)
    max_drawdown: Decimal = Decimal(15)
    allow_candle_proxies: bool = False

    def __post_init__(self):
        amounts = (self.starting_funds, self.min_coverage, self.min_net_pnl, self.max_drawdown)
        if any(not amount.is_finite() for amount in amounts) or self.starting_funds <= 0:
            raise ValueError("Use finite replay criteria and positive starting funds.")
        if not 0 <= self.min_coverage <= 100 or self.min_settled < 1 or self.max_drawdown < 0:
            raise ValueError(
                "Set coverage to 0–100%, at least one settlement and a nonnegative drawdown."
            )


@dataclass(frozen=True)
class ReplayEvent:
    at: int
    action: str
    code: str
    detail: str
    expiry_at: int | None = None
    payout: Decimal | None = None
    pnl: Decimal | None = None
    price: Decimal | None = None


@dataclass(frozen=True)
class ReplayMetrics:
    bars: int
    evaluated: int
    signals: int
    skipped: int
    settled: int
    wins: int
    losses: int
    draws: int
    estimated_settlements: int
    unresolved: int
    coverage: Decimal
    net_pnl: Decimal
    drawdown: Decimal


@dataclass(frozen=True)
class ReplayReport:
    run_id: str
    plan_id: str
    plan_version: int
    plan_name: str
    instrument: str
    strategy: str
    dataset_id: str
    dataset_name: str
    synthetic: bool
    created_at: int
    window: ReplayWindow
    criteria: ReplayCriteria
    status: ReplayStatus
    reason: str
    metrics: ReplayMetrics
    events: tuple[ReplayEvent, ...]
    opening_range: OpeningRange | None = None
    comparison_id: str | None = None
    us_open: bool = False


@dataclass(frozen=True)
class SimulatedOrder:
    direction: Direction
    expiry_at: int
    stake: Decimal
    payout: Decimal
    entry: Decimal
    estimated: bool


class Simulation:
    def __init__(self, dataset: ReplayDataset, plan: TradePlan, criteria: ReplayCriteria):
        settings = plan.settings
        series = dataset.series[settings.active_id, settings.timeframe]
        self.bars = tuple(candle for candle in series.candles if candle.end <= series.server_time)
        self._starts = {c.start: c.open for c in self.bars}
        self._ends = {c.end: c.close for c in self.bars}
        self._quotes = dataset.quotes.get(settings.active_id, {})
        self._criteria = criteria
        self.events: list[ReplayEvent] = []
        self.pending: list[SimulatedOrder] = []
        self.daily: dict[int, Decimal] = {}
        self.last_entry_at: int | None = None
        self.last_settlement_at: int | None = None
        self.entries = self.loss_streak = 0
        self.net = self.peak = self.drawdown = self.unsettled_stake = Decimal(0)
        self.evaluated = self.signals = self.skipped = self.estimated = self.unresolved = 0
        self.wins = self.losses = self.draws = 0
        self.missing_evidence = False

    def quote(self, at: int, *, entry: bool) -> tuple[Decimal | None, bool]:
        price = self._quotes.get(at)
        if price is not None or not self._criteria.allow_candle_proxies:
            return price, False
        return (self._starts if entry else self._ends).get(at), True

    def account(self, at: int) -> RiskSnapshot:
        exposure = sum((order.stake for order in self.pending), self.unsettled_stake)
        return RiskSnapshot(
            self._criteria.starting_funds + self.net - exposure,
            exposure,
            len(self.pending) + self.unresolved,
            self.daily.get(at // 86_400, Decimal(0)),
            self.last_entry_at,
            bool(self.unresolved),
        )

    def settle(self, at: int) -> None:
        due = sorted(
            (order for order in self.pending if order.expiry_at <= at),
            key=lambda order: order.expiry_at,
        )
        self.pending = [order for order in self.pending if order.expiry_at > at]
        for order in due:
            exit_price, proxy = self.quote(order.expiry_at, entry=False)
            if exit_price is None:
                self.unresolved += 1
                self.unsettled_stake += order.stake
                self.missing_evidence = True
                self.events.append(
                    ReplayEvent(
                        order.expiry_at,
                        "Unresolved",
                        "SETTLEMENT_QUOTE_MISSING",
                        "No price was recorded at expiry. Stake remains reserved.",
                    )
                )
                continue
            estimated = proxy or order.estimated
            self.estimated += estimated
            change = exit_price - order.entry
            if not change:
                outcome, pnl = "Draw", Decimal(0)
                self.draws += 1
            elif (change > 0) == (order.direction is Direction.CALL):
                outcome, pnl = (
                    "Win",
                    (order.stake * order.payout / 100).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    ),
                )
                self.wins += 1
            else:
                outcome, pnl = "Loss", -order.stake
                self.losses += 1
            self.net += pnl
            self.last_settlement_at = order.expiry_at
            self.loss_streak = self.loss_streak + 1 if pnl < 0 else 0
            day = order.expiry_at // 86_400
            self.daily[day] = self.daily.get(day, Decimal(0)) + pnl
            self.peak = max(self.peak, self.net)
            self.drawdown = max(self.drawdown, self.peak - self.net)
            source = "Candle proxy" if estimated else "Recorded quote"
            self.events.append(
                ReplayEvent(
                    order.expiry_at,
                    outcome,
                    "SETTLED",
                    f"{source}. Entry {order.entry}, expiry price {exit_price}.",
                    order.expiry_at,
                    order.payout,
                    pnl,
                    exit_price,
                )
            )

    def metrics(self, count: int) -> ReplayMetrics:
        coverage = Decimal(self.evaluated) * 100 / count if count else Decimal(0)
        return ReplayMetrics(
            count,
            self.evaluated,
            self.signals,
            self.skipped,
            self.wins + self.losses + self.draws,
            self.wins,
            self.losses,
            self.draws,
            self.estimated,
            self.unresolved + len(self.pending),
            coverage,
            self.net,
            self.drawdown,
        )


def _outcome(
    metrics: ReplayMetrics, criteria: ReplayCriteria, missing: bool
) -> tuple[ReplayStatus, str]:
    if missing or not metrics.bars:
        return (
            ReplayStatus.INSUFFICIENT,
            "Required market data or quotes were missing. Review the decision log.",
        )
    if metrics.settled < criteria.min_settled or metrics.coverage < criteria.min_coverage:
        return (
            ReplayStatus.INSUFFICIENT,
            "The replay did not reach the minimum settlement count or coverage.",
        )
    if metrics.net_pnl < criteria.min_net_pnl or metrics.drawdown > criteria.max_drawdown:
        return (
            ReplayStatus.FAILED,
            "Simulated net P/L or drawdown fell outside the configured limits.",
        )
    return ReplayStatus.PASSED, "All configured replay criteria were met."


async def run_replay(
    plan: TradePlan,
    dataset: ReplayDataset,
    window: ReplayWindow,
    criteria: ReplayCriteria,
    progress: Callable[[int, int], None] | None = None,
    *,
    opening: OpeningRangeSignals | None = None,
) -> ReplayReport:
    """Evaluate one frozen plan with an independent simulated account."""
    if not dataset.supports(plan.settings):
        raise ValueError("The recording does not contain this plan's market and timeframe.")
    if not dataset.start <= window.calibration_start <= window.start < window.end <= dataset.end:
        raise ValueError("Choose a calibration start and an evaluation range within the recording.")
    settings = plan.settings
    frame = settings.timeframe
    first = window.start + frame if opening else ((window.start + frame - 1) // frame) * frame
    ticks = range(first, window.end, frame)
    if len(ticks) > 100_000:
        raise ValueError("Select an evaluation range with at most 100,000 bars.")
    market = next(item for item in dataset.markets if item.key == settings.market_key)
    sim = Simulation(dataset, plan, criteria)
    bars = {c.end: c for c in sim.bars if c.end >= window.calibration_start}
    history = deque(
        (c for c in sim.bars if window.calibration_start <= c.end < window.start),
        maxlen=history_length(settings),
    )
    status = None
    reason = ""
    if opening and dataset.news_events is None:
        sim.events.append(
            ReplayEvent(
                window.start,
                "Info",
                "CALENDAR_UNAVAILABLE",
                "No historical news calendar. The news filter was not applied.",
            )
        )
    try:
        for step, at in enumerate(ticks, start=1):
            sim.settle(at)
            candle = bars.get(at)
            if candle is not None:
                history.append(candle)
            if opening:
                signal = opening.evaluate(candle, at)
                _record_decision(
                    sim,
                    plan,
                    market.at(at),
                    signal,
                    at,
                    window.end,
                    opening=True,
                    price=candle.close if candle else None,
                    news_events=dataset.news_events,
                )
            else:
                _record_decision(
                    sim, plan, market.at(at), evaluate(settings, history, at), at, window.end
                )
            if step == 1 or step % 32 == 0 or step == len(ticks):
                if progress:
                    progress(step, len(ticks))
                await asyncio.sleep(0)
        sim.settle(window.end)
    except asyncio.CancelledError:
        status, reason = ReplayStatus.CANCELLED, "Replay cancelled. Metrics are partial."
    metrics = sim.metrics(len(ticks))
    if status is None:
        status, reason = _outcome(metrics, criteria, sim.missing_evidence)
        if opening and (criteria.allow_candle_proxies or dataset.news_events is None):
            status = ReplayStatus.INSUFFICIENT
            evidence = (
                "Candle-based fills and current broker terms"
                if criteria.allow_candle_proxies
                else "Missing news calendar"
            )
            reason = f"{evidence}. Diagnostic results only. {reason}"
    return ReplayReport(
        uuid4().hex,
        plan.plan_id,
        plan.version,
        plan.name,
        settings.symbol,
        opening.strategy.value if opening else settings.strategy.value,
        dataset.dataset_id,
        dataset.name,
        dataset.synthetic,
        int(time()),
        window,
        criteria,
        status,
        reason,
        metrics,
        tuple(sim.events),
        opening_range=opening.opening_range if opening else None,
        us_open=opening is not None,
    )


def _record_decision(
    sim, plan, market, signal, at: int, end: int, *, opening=False, price=None, news_events=None
) -> None:
    settings = plan.settings
    sim.evaluated += signal.ready
    if signal.direction is Direction.WAIT:
        stage = STAGE_CODES.get(signal.code)
        sim.events.append(
            ReplayEvent(
                at, stage or "Wait", signal.code, signal.detail, price=price if stage else None
            )
        )
        return
    sim.signals += 1
    account = sim.account(at)
    if opening and market is not None:
        # Compare a fixed 1R stake independently of the broker account's currency and minimum.
        market = replace(market, min_stake=None, max_stake=None)
    risk = check_risk(settings, market, account, at)
    detail = f"{signal.code}. {signal.detail} {risk.detail}"
    code = risk.code
    if risk.allowed:
        if risk.expiry_at > end:
            code, detail = "EXPIRY_OUTSIDE_WINDOW", f"{detail} Expiry is beyond the evaluation end."
        elif opening:
            code, detail = _opening_risk(
                sim, market, account, at, risk.expiry_at, news_events, detail
            )
        if code == "RISK_PASSED":
            entry, proxy = sim.quote(at, entry=True)
            if entry is not None:
                sim.pending.append(
                    SimulatedOrder(
                        signal.direction,
                        risk.expiry_at,
                        settings.risk.stake,
                        market.payout_percent,
                        entry,
                        proxy,
                    )
                )
                sim.last_entry_at = at
                sim.entries += 1
                source = "Candle open proxy" if proxy else "Recorded quote"
                sim.events.append(
                    ReplayEvent(
                        at,
                        signal.direction,
                        signal.code,
                        f"{detail} {source} {entry}.",
                        risk.expiry_at,
                        market.payout_percent,
                        price=entry,
                    )
                )
                return
            code, detail = "ENTRY_QUOTE_MISSING", f"{detail} No entry price was recorded."
    sim.skipped += 1
    sim.missing_evidence |= code in (
        "MARKET_DATA_MISSING",
        "PAYOUT_MISSING",
        "EXPIRY_DATA_MISSING",
        "ENTRY_QUOTE_MISSING",
    )
    sim.events.append(
        ReplayEvent(
            at,
            "Skip",
            code,
            f"{signal.direction}. {detail}",
            risk.expiry_at,
            market.payout_percent if market else None,
        )
    )


def _opening_risk(sim, market, account, at, expiry, news_events, detail):
    duration = expiry - at
    if not 9 * 60 <= duration <= 16 * 60 or duration - market.purchase_cutoff < 3:
        return (
            "OR_EXPIRY_WINDOW",
            f"{detail} Holding time {duration // 60}m or cutoff out of range.",
        )
    if news_events is not None and any(
        at <= event + 600 and expiry >= event - 600 for event in news_events
    ):
        return "NEWS_WINDOW", f"{detail} Holding period overlaps a recorded news event."
    if sim.entries >= 3 or sim.loss_streak >= 2 or sim.net - account.exposure - 1 < -2:
        return "OR_SESSION_LIMIT", f"{detail} Session order or loss limit reached."
    if sim.last_settlement_at is not None and at - sim.last_settlement_at < 900:
        return "OR_COOLDOWN", f"{detail} Wait 15 minutes after settlement."
    return "RISK_PASSED", f"{detail} Holding time {duration // 60}m."
