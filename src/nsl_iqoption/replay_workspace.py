"""Desktop replay operations independent of the broker session."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from .models import CandleSeries, Product
from .plan_store import PlanStore
from .plans import PlanSettings, Strategy, TradePlan
from .replay import ReplayCriteria, ReplayReport, ReplayStatus, ReplayWindow, run_replay
from .replay_data import ReplayDataset


@dataclass(frozen=True)
class RecordingMarket:
    key: tuple[str, str, Product]
    timeframes: tuple[int, ...]
    expiries: tuple[int, ...]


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


@dataclass(frozen=True)
class ReplayRequest:
    plan_ids: tuple[str, ...]
    window: ReplayWindow
    criteria: ReplayCriteria


@dataclass(frozen=True)
class ReplaySelection:
    market: tuple[str, str, Product]
    strategy: Strategy
    broker_history: bool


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
        markets = tuple(
            RecordingMarket(
                market.key,
                tuple(sorted(size for active, size in data.series if active == market.active_id)),
                market.expiries,
            )
            for market in data.markets
        )
        return ReplayView(
            data.dataset_id,
            data.name,
            data.synthetic,
            data.start,
            data.end,
            markets,
            self.store.plans(),
            self.store.recent_runs(),
            saved_plan_id,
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
        timeframe = min(size for active, size in dataset.series if active == market.active_id)
        expiry = min(market.expiries, default=1 if market.product is Product.TURBO else 15)
        settings = PlanSettings(*market.key, timeframe, expiry, selection.strategy)
        trial_key = uuid5(
            NAMESPACE_URL, f"nsl:replay:{dataset.dataset_id}:{market.key}:{selection.strategy}"
        ).hex
        plan = TradePlan(trial_key, f"{market.symbol} {selection.strategy}", 1, settings)
        candles = dataset.series[market.active_id, timeframe]
        window = ReplayWindow(
            dataset.start, dataset.start + (dataset.end - dataset.start) // 4, dataset.end
        )
        report = await run_replay(
            plan,
            dataset,
            window,
            ReplayCriteria(allow_candle_proxies=selection.broker_history),
            lambda step, count: progress(int(100 * step / count), plan.name),
        )
        self.store.save_trial(report, candles)
        return self.view()

    def report_chart(self, run_id: str) -> ReplayChartResult:
        report = self.store.read_run(run_id)
        candles = self.store.trial_candles(run_id)
        if candles is None and report.dataset_id == self.dataset.dataset_id:
            plan = next(
                (
                    p
                    for p in self.store.plans()
                    if p.plan_id == report.plan_id and p.version == report.plan_version
                ),
                None,
            )
            if plan is not None:
                candles = self.dataset.series.get(
                    (plan.settings.active_id, plan.settings.timeframe)
                )
        return ReplayChartResult(report, candles)

    def add_demo_plans(self) -> ReplayView:
        data = self.dataset
        if not data.synthetic:
            raise ValueError("Select the demo recording to create sample plans.")
        existing = {plan.plan_id for plan in self.store.plans()}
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
