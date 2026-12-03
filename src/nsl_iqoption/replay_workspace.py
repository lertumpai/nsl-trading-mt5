"""Desktop replay operations independent of the broker session."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .models import Product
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
        if not self.dataset.supports(values["settings"]):
            raise ValueError("Choose a market and timeframe available in the recording.")
        plan = self.store.save_plan(**values)
        return self.view(plan.plan_id)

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
