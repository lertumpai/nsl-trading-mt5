"""Local plan versions and replay results kept alongside the desktop journal."""

import sqlite3
from collections.abc import Sequence
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from .models import Candle, CandleSeries, Product
from .opening_range import OpeningRange
from .plans import PlanSettings, RiskLimits, Strategy, StrategyParameters, TradePlan
from .protocol import dumps, loads
from .replay import (
    ReplayCriteria,
    ReplayEvent,
    ReplayMetrics,
    ReplayReport,
    ReplayStatus,
    ReplayWindow,
)


class PlanStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, timeout=10)
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS trade_plans (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, version INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS trade_plan_versions (
                plan_id TEXT NOT NULL REFERENCES trade_plans(id), version INTEGER NOT NULL,
                settings TEXT NOT NULL, PRIMARY KEY (plan_id, version)
            );
            CREATE TABLE IF NOT EXISTS archived_trade_plans (
                plan_id TEXT PRIMARY KEY REFERENCES trade_plans(id)
            );
            CREATE TABLE IF NOT EXISTS replay_runs (
                id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, version INTEGER NOT NULL,
                summary TEXT NOT NULL, events TEXT NOT NULL,
                FOREIGN KEY (plan_id, version) REFERENCES trade_plan_versions(plan_id, version)
            );
            CREATE TABLE IF NOT EXISTS replay_trials (
                id TEXT PRIMARY KEY, summary TEXT NOT NULL, events TEXT NOT NULL, candles TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS replay_favorites (
                symbol TEXT NOT NULL, product TEXT NOT NULL, PRIMARY KEY (symbol, product)
            );
        """)

    def plans(self) -> tuple[TradePlan, ...]:
        rows = self._db.execute("""
            SELECT p.id, p.name, p.version, v.settings FROM trade_plans p
            JOIN trade_plan_versions v ON p.id=v.plan_id AND p.version=v.version
            WHERE p.id NOT IN (SELECT plan_id FROM archived_trade_plans)
            ORDER BY p.rowid
        """)
        return tuple(
            TradePlan(plan_id, name, version, _settings(settings))
            for plan_id, name, version, settings in rows
        )

    def save_plan(
        self,
        name: str,
        settings: PlanSettings,
        *,
        plan_id: str | None = None,
        expected_version: int | None = None,
    ) -> TradePlan:
        name = name.strip()
        if not name or len(name) > 80:
            raise ValueError("Enter a plan name of 1–80 characters.")
        plan_id = plan_id or uuid4().hex
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                """
                SELECT p.version, v.settings FROM trade_plans p JOIN trade_plan_versions v
                    ON p.id=v.plan_id AND p.version=v.version WHERE p.id=?
            """,
                (plan_id,),
            ).fetchone()
            if row is None:
                if expected_version is not None:
                    raise ValueError("The plan no longer exists. Refresh the list.")
                version = 1
                self._db.execute(
                    "INSERT INTO trade_plans VALUES (?, ?, ?)", (plan_id, name, version)
                )
                self._add_version(plan_id, version, settings)
            else:
                version, old_settings = row
                if self._db.execute(
                    "SELECT 1 FROM archived_trade_plans WHERE plan_id=?", (plan_id,)
                ).fetchone():
                    raise ValueError(
                        "This plan was deleted. Create a new plan to use these settings."
                    )
                if version != expected_version:
                    raise ValueError(
                        "The plan has been updated. Select its current version and retry."
                    )
                if settings != _settings(old_settings):
                    version += 1
                    self._add_version(plan_id, version, settings)
                self._db.execute(
                    "UPDATE trade_plans SET name=?, version=? WHERE id=?", (name, version, plan_id)
                )
        return TradePlan(plan_id, name, version, settings)

    def archive_plan(self, plan_id: str, expected_version: int) -> None:
        """Remove a plan from the workspace while retaining its historical versions."""
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT version FROM trade_plans WHERE id=?", (plan_id,)
            ).fetchone()
            if row is None or row[0] != expected_version:
                raise ValueError("The plan changed. Select its current version before deleting.")
            self._db.execute("INSERT OR IGNORE INTO archived_trade_plans VALUES (?)", (plan_id,))

    def plan_ids(self) -> set[str]:
        return {row[0] for row in self._db.execute("SELECT id FROM trade_plans")}

    def version_settings(self, plan_id: str, version: int) -> PlanSettings | None:
        row = self._db.execute(
            "SELECT settings FROM trade_plan_versions WHERE plan_id=? AND version=?",
            (plan_id, version),
        ).fetchone()
        return _settings(row[0]) if row else None

    def favorites(self) -> frozenset[tuple[str, Product]]:
        return frozenset(
            (symbol, Product(product))
            for symbol, product in self._db.execute("SELECT symbol, product FROM replay_favorites")
        )

    def set_favorite(self, market: tuple[str, str, Product], enabled: bool) -> None:
        _, symbol, product = market
        key = symbol.casefold(), product
        with self._db:
            if enabled:
                self._db.execute("INSERT OR IGNORE INTO replay_favorites VALUES (?, ?)", key)
            else:
                self._db.execute("DELETE FROM replay_favorites WHERE symbol=? AND product=?", key)

    def _add_version(self, plan_id: str, version: int, settings: PlanSettings) -> None:
        self._db.execute(
            "INSERT INTO trade_plan_versions VALUES (?, ?, ?)",
            (plan_id, version, dumps(asdict(settings))),
        )

    def save_run(self, report: ReplayReport) -> None:
        values = asdict(report)
        events = values.pop("events")
        with self._db:
            self._db.execute(
                "INSERT INTO replay_runs VALUES (?, ?, ?, ?, ?)",
                (report.run_id, report.plan_id, report.plan_version, dumps(values), dumps(events)),
            )

    def recent_runs(self) -> tuple[ReplayReport, ...]:
        rows = self._db.execute("""
            SELECT summary FROM replay_trials ORDER BY rowid DESC
        """)
        reports = [_report(raw) for (raw,) in rows]
        reports.extend(
            _report(raw)
            for (raw,) in self._db.execute("SELECT summary FROM replay_runs ORDER BY rowid DESC")
        )
        return tuple(sorted(reports, key=lambda report: report.created_at, reverse=True))

    def save_trial(self, report: ReplayReport, candles: CandleSeries) -> None:
        self.save_trials((report,), candles)

    def save_trials(self, reports: Sequence[ReplayReport], candles: CandleSeries) -> None:
        chart = dumps(asdict(candles))
        with self._db:
            for report in reports:
                values = asdict(report)
                events = values.pop("events")
                self._db.execute(
                    "INSERT INTO replay_trials VALUES (?, ?, ?, ?)",
                    (report.run_id, dumps(values), dumps(events), chart),
                )

    def trial_candles(self, run_id: str) -> CandleSeries | None:
        row = self._db.execute("SELECT candles FROM replay_trials WHERE id=?", (run_id,)).fetchone()
        if row is None:
            return None
        data = loads(row[0])
        return CandleSeries(
            data["active_id"],
            data["timeframe"],
            tuple(
                Candle(**_decimals(bar, "open", "high", "low", "close", "volume"))
                for bar in data["candles"]
            ),
            float(data["server_time"]),
        )

    def read_run(self, run_id: str) -> ReplayReport:
        row = self._db.execute(
            """SELECT summary, events FROM replay_trials WHERE id=?
               UNION ALL SELECT summary, events FROM replay_runs WHERE id=?""",
            (run_id, run_id),
        ).fetchone()
        if row is None:
            raise ValueError("The saved replay was not found.")
        summary, raw_events = row
        events = tuple(
            ReplayEvent(**_decimals(event, "payout", "pnl", "price")) for event in loads(raw_events)
        )
        return _report(summary, events)

    def close(self) -> None:
        self._db.close()


def _decimals(values: dict, *keys: str) -> dict:
    return {**values, **{key: Decimal(values[key]) for key in keys if values.get(key) is not None}}


def _settings(raw: str) -> PlanSettings:
    data = loads(raw)
    data["product"] = Product(data["product"])
    data["strategy"] = Strategy(data["strategy"])
    data["parameters"] = StrategyParameters(**_decimals(data["parameters"], "trend_bps"))
    data["risk"] = RiskLimits(
        **_decimals(data["risk"], "stake", "minimum_payout", "max_exposure", "daily_loss")
    )
    return PlanSettings(**data)


def _report(raw: str, events: tuple[ReplayEvent, ...] = ()) -> ReplayReport:
    data = loads(raw)
    data["status"] = ReplayStatus(data["status"])
    data["window"] = ReplayWindow(**data["window"])
    data["criteria"] = ReplayCriteria(
        **_decimals(
            data["criteria"], "starting_funds", "min_coverage", "min_net_pnl", "max_drawdown"
        )
    )
    data["metrics"] = ReplayMetrics(**_decimals(data["metrics"], "coverage", "net_pnl", "drawdown"))
    if data.get("opening_range") is not None:
        data["opening_range"] = OpeningRange(**_decimals(data["opening_range"], "low", "high"))
    return ReplayReport(**data, events=events)
