"""Desktop replay operations independent of the broker session."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from .models import CandleSeries, Product, Symbol
from .opening_range import (
    EXPIRY_MINUTES,
    FRAME,
    MIN_PAYOUT,
    OpeningRangeSignals,
    OpeningRangeStrategy,
    USOpenSession,
)
from .plan_store import PlanStore
from .plans import PlanSettings, RiskLimits, Strategy, TradePlan
from .replay import ReplayCriteria, ReplayReport, ReplayStatus, ReplayWindow, run_replay
from .replay_data import ReplayDataset


@dataclass(frozen=True)
class RecordingMarket:
    key: tuple[str, str, Product]
    timeframes: tuple[int, ...]
    expiries: tuple[int, ...]
    start: int | None = None
    end: int | None = None
    otc: bool = False


@dataclass(frozen=True)
class ReplayView:
    dataset_id: str
    dataset_name: str
    synthetic: bool
    start: int
    end: int
    markets: tuple[RecordingMarket, ...]
    plans: tuple[TradePlan, ...]
    reports: tuple[ReplayReport, ...]
    saved_plan_id: str | None = None
    favorites: frozenset[tuple[str, Product]] = frozenset()


@dataclass(frozen=True)
class ReplayRequest:
    plan_ids: tuple[str, ...]
    window: ReplayWindow
    criteria: ReplayCriteria


@dataclass(frozen=True)
class ReplaySelection:
    market: tuple[str, str, Product]
    strategy: Strategy | OpeningRangeStrategy | None
    broker_history: bool
    from_at: int | None = None
    to_at: int | None = None
    us_date: date | None = None

    def us_session(self) -> USOpenSession | None:
        return USOpenSession.for_date(self.us_date, self.market[1]) if self.us_date else None


@dataclass(frozen=True)
class ReplayChartResult:
    report: ReplayReport
    candles: CandleSeries | None


class ReplayWorkspace:
    def __init__(self, store: PlanStore, dataset: ReplayDataset):
        self.store = store
        self.dataset = dataset

    def view(self, saved_plan_id: str | None = None) -> ReplayView:
        data = self.dataset
        markets = []
        for market in data.markets:
            frames = tuple(
                sorted(size for active, size in data.series if active == market.active_id)
            )
            prices = data.series[market.active_id, frames[0]]
            closed = tuple(candle for candle in prices.candles if candle.end <= prices.server_time)
            markets.append(
                RecordingMarket(
                    market.key,
                    frames,
                    market.expiries,
                    closed[0].start if closed else None,
                    closed[-1].end if closed else None,
                    any(window.otc for window in market.windows),
                )
            )
        return ReplayView(
            data.dataset_id,
            data.name,
            data.synthetic,
            data.start,
            data.end,
            tuple(markets),
            self.store.plans(),
            self.store.recent_runs(),
            saved_plan_id,
            self.store.favorites(),
        )

    async def load(self, path: str | None) -> ReplayView:
        self.dataset = await asyncio.to_thread(ReplayDataset.load, Path(path) if path else None)
        return self.view()

    def save_plan(self, **values) -> ReplayView:
        plan = self.store.save_plan(**values)
        return self.view(plan.plan_id)

    async def run_selection(self, selection, dataset, progress) -> ReplayView:
        market = next((item for item in dataset.markets if item.key == selection.market), None)
        if market is None:
            raise ValueError("Choose a market available in the selected price source.")
        session = selection.us_session()
        if session is not None:
            return await self._run_us_open(selection, dataset, market, session, progress)
        if selection.strategy not in tuple(Strategy):
            raise ValueError("Choose a strategy for the selected Replay window.")
        timeframe = min(size for active, size in dataset.series if active == market.active_id)
        expiry = min(market.expiries, default=1 if market.product is Product.TURBO else 15)
        settings = PlanSettings(*market.key, timeframe, expiry, selection.strategy)
        trial_key = uuid5(
            NAMESPACE_URL, f"nsl:replay:{dataset.dataset_id}:{market.key}:{selection.strategy}"
        ).hex
        plan = TradePlan(trial_key, f"{market.symbol} {selection.strategy}", 1, settings)
        candles = dataset.series[market.active_id, timeframe]
        closed = tuple(candle for candle in candles.candles if candle.end <= candles.server_time)
        if not closed:
            raise ValueError("No closed candles were returned for this market.")
        start = selection.from_at
        end = selection.to_at
        if start is None or end is None:
            start = closed[0].end + (closed[-1].end - closed[0].end) // 4
            end = closed[-1].end
        if not start < end:
            raise ValueError("Select an end time after the start time.")
        if not selection.broker_history and (start < closed[0].start or end > closed[-1].end):
            raise ValueError("The selected time range falls outside this local recording.")
        chart = tuple(candle for candle in closed if start <= candle.end <= end)
        if not chart:
            raise ValueError("No closed candles were found inside the selected time range.")
        window = ReplayWindow(min(start, closed[0].start), start, end)
        dataset = replace(
            dataset, start=min(dataset.start, window.calibration_start), end=max(dataset.end, end)
        )
        report = await run_replay(
            plan,
            dataset,
            window,
            ReplayCriteria(allow_candle_proxies=selection.broker_history),
            lambda step, count: progress(int(100 * step / count), plan.name),
        )
        self.store.save_trial(report, replace(candles, candles=chart))
        return self.view()

    async def _run_us_open(self, selection, dataset, market, session, progress) -> ReplayView:
        if market.product is not Product.BINARY or any(window.otc for window in market.windows):
            raise ValueError("US Open requires a regular Binary symbol.")
        if EXPIRY_MINUTES not in market.expiries:
            raise ValueError("This symbol has no recorded 15-minute Binary contract.")
        candles = dataset.series.get((market.active_id, FRAME))
        if candles is None:
            raise ValueError("US Open requires closed 5-minute candles.")
        chart = tuple(
            bar
            for bar in candles.candles
            if session.start <= bar.start < bar.end <= min(session.end, candles.server_time)
        )
        if not chart:
            raise ValueError("No closed candles were returned for this New York date.")

        if selection.strategy is None:
            strategies = tuple(OpeningRangeStrategy)
        elif isinstance(selection.strategy, OpeningRangeStrategy):
            strategies = (selection.strategy,)
        else:
            raise ValueError("Select an Opening Range strategy for US Open.")
        comparison_id = uuid4().hex if len(strategies) > 1 else None
        window = ReplayWindow(session.warmup_start, session.start, session.end)
        dataset = replace(
            dataset,
            start=min(dataset.start, window.calibration_start),
            end=max(dataset.end, session.end),
        )
        criteria = ReplayCriteria(
            min_settled=100,
            min_coverage=Decimal(95),
            min_net_pnl=Decimal(0),
            allow_candle_proxies=selection.broker_history,
        )
        settings = PlanSettings(
            *market.key,
            FRAME,
            EXPIRY_MINUTES,
            Strategy.PULLBACK,
            risk=RiskLimits(
                minimum_payout=MIN_PAYOUT,
                max_open=1,
                max_exposure=Decimal(1),
                daily_loss=Decimal(2),
            ),
        )
        warmup = tuple(bar for bar in candles.candles if bar.end <= candles.server_time)
        reports = []
        for index, strategy in enumerate(strategies):
            trial_key = uuid5(NAMESPACE_URL, f"nsl:us-open:{market.key}:{strategy}").hex
            plan = TradePlan(trial_key, f"{market.symbol} {strategy}", 1, settings)

            def notify(step, total, *, ordinal=index, name=plan.name):
                progress(int(100 * (ordinal + step / total) / len(strategies)), name)

            report = await run_replay(
                plan,
                dataset,
                window,
                criteria,
                notify,
                opening=OpeningRangeSignals(strategy, session, warmup),
            )
            reports.append(replace(report, comparison_id=comparison_id))
            if report.status is ReplayStatus.CANCELLED:
                break
        self.store.save_trials(reports, replace(candles, candles=chart))
        return self.view()

    def report_chart(self, run_id: str) -> ReplayChartResult:
        report = self.store.read_run(run_id)
        candles = self.store.trial_candles(run_id)
        if candles is None and report.dataset_id == self.dataset.dataset_id:
            settings = self.store.version_settings(report.plan_id, report.plan_version)
            if settings is not None:
                candles = self.dataset.series.get((settings.active_id, settings.timeframe))
        return ReplayChartResult(report, candles)

    def add_demo_plans(self) -> ReplayView:
        data = self.dataset
        if not data.synthetic:
            raise ValueError("Select the demo recording to create sample plans.")
        existing = self.store.plan_ids()
        markets = [
            m
            for m in data.markets
            if m.product is Product.TURBO and (m.active_id, 60) in data.series and 1 in m.expiries
        ]
        for index, market in enumerate(markets):
            strategy = Strategy.PULLBACK if index % 2 == 0 else Strategy.TREND
            plan_id = f"demo-{data.dataset_id[:12]}-{market.active_id}"
            if plan_id not in existing:
                config = PlanSettings(*market.key, 60, 1, strategy)
                self.store.save_plan(f"{market.symbol} {strategy.value}", config, plan_id=plan_id)
        return self.view()

    def replay_targets(self, request: ReplayRequest) -> tuple[TradePlan, ...]:
        wanted = set(request.plan_ids)
        candidates = tuple(plan for plan in self.store.plans() if plan.plan_id in wanted)
        if not candidates or len(candidates) != len(wanted):
            raise ValueError("Select one or more saved plans.")
        if any(not self.dataset.supports(plan.settings) for plan in candidates):
            raise ValueError(
                "A selected plan has no matching market or timeframe in this recording."
            )
        return candidates

    async def replay(
        self,
        plans: tuple[TradePlan, ...],
        request: ReplayRequest,
        progress: Callable[[int, str], None],
    ) -> ReplayView:
        dataset = self.dataset
        for index, plan in enumerate(plans):

            def report_progress(step: int, total: int, *, ordinal=index, name=plan.name) -> None:
                progress(int(100 * (ordinal + step / total) / len(plans)), name)

            report = await run_replay(
                plan, dataset, request.window, request.criteria, report_progress
            )
            self.store.save_run(report)
            if report.status is ReplayStatus.CANCELLED:
                break
        return self.view()


async def load_us_open_history(client, symbol: Symbol, session: USOpenSession) -> ReplayDataset:
    if symbol.product is not Product.BINARY or symbol.otc:
        raise ValueError("US Open requires a regular Binary symbol.")
    if EXPIRY_MINUTES * 60 not in symbol.expiration_seconds:
        raise ValueError("This symbol has no 15-minute Binary contract.")
    series = await client.get_candles_between(symbol.active_id, FRAME, session.start, session.end)
    if not series.candles:
        raise ValueError("IQ Option returned no candles for this New York date.")
    if session.warmup_start < session.warmup_end:
        warmup = await client.get_candles_between(
            symbol.active_id, FRAME, session.warmup_start, session.warmup_end
        )
        series = replace(series, candles=(*warmup.candles, *series.candles))
    return ReplayDataset.from_broker(series, symbol, contiguous_schedule=True)
