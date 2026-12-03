"""Versioned plan settings shared by replay and future observation."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from .models import CHART_TIMEFRAMES, Product


class Strategy(StrEnum):
    PULLBACK = "Pullback"
    TREND = "Trend Following"


@dataclass(frozen=True)
class StrategyParameters:
    fast: int = 5
    slow: int = 12
    lookback: int = 3
    trend_bps: Decimal = Decimal("0.1")

    def __post_init__(self):
        if not 2 <= self.fast < self.slow <= 200 or not 1 <= self.lookback <= 100:
            raise ValueError("Use 2 ≤ fast < slow ≤ 200 and a lookback of 1–100 bars.")
        if not self.trend_bps.is_finite() or not 0 <= self.trend_bps <= 10_000:
            raise ValueError("Trend strength must be between 0 and 10,000 basis points.")


@dataclass(frozen=True)
class RiskLimits:
    stake: Decimal = Decimal(1)
    minimum_payout: Decimal = Decimal(75)
    max_open: int = 2
    max_exposure: Decimal = Decimal(3)
    daily_loss: Decimal = Decimal(10)
    cooldown_seconds: int = 0

    def __post_init__(self):
        amounts = (self.stake, self.max_exposure, self.daily_loss)
        if any(not amount.is_finite() or amount <= 0 for amount in amounts):
            raise ValueError("Stake, exposure and daily loss limit must be positive.")
        if not self.minimum_payout.is_finite() or not 0 <= self.minimum_payout <= 100:
            raise ValueError("Minimum payout must be between 0% and 100%.")
        if not 1 <= self.max_open <= 100 or not 0 <= self.cooldown_seconds <= 86_400:
            raise ValueError("Use 1–100 open orders and a cooldown of 0–86,400 seconds.")


@dataclass(frozen=True)
class PlanSettings:
    active_id: str
    symbol: str
    product: Product
    timeframe: int
    expiry_minutes: int
    strategy: Strategy
    parameters: StrategyParameters = StrategyParameters()
    risk: RiskLimits = RiskLimits()
    strategy_version: int = 1

    def __post_init__(self):
        if (
            not self.active_id
            or not self.symbol
            or self.timeframe not in dict(CHART_TIMEFRAMES).values()
        ):
            raise ValueError("Select a recorded market and chart timeframe.")
        if self.product is Product.TURBO and not 1 <= self.expiry_minutes <= 5:
            raise ValueError("Turbo expiry must be between 1 and 5 minutes.")
        if self.product is Product.BINARY and (
            self.expiry_minutes <= 0 or self.expiry_minutes % 15
        ):
            raise ValueError("Binary expiry must use a 15-minute step.")

    @property
    def market_key(self) -> tuple[str, str, Product]:
        return self.active_id, self.symbol, self.product


@dataclass(frozen=True)
class TradePlan:
    plan_id: str
    name: str
    version: int
    settings: PlanSettings
