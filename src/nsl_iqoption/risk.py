"""Side-effect-free checks on the market and account known at decision time."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from .errors import BrokerError
from .models import Symbol
from .plans import RiskLimits
from .protocol import expiration_for, validate_expiration


@dataclass(frozen=True)
class RiskSnapshot:
    funds: Decimal
    exposure: Decimal
    open_count: int
    daily_pnl: Decimal
    last_entry_at: int | None = None
    unresolved: bool = False


@dataclass(frozen=True)
class RiskDecision:
    code: str
    detail: str
    expiry_at: int | None = None

    @property
    def allowed(self) -> bool:
        return self.code == "RISK_PASSED"


class RiskSettings(Protocol):
    @property
    def risk(self) -> RiskLimits: ...

    @property
    def expiry_minutes(self) -> int: ...


def check_risk(
    plan: RiskSettings,
    market: Symbol | None,
    account: RiskSnapshot,
    at: float,
    *,
    signal_at: int | None = None,
) -> RiskDecision:
    limits = plan.risk
    if market is None or market.market_status(at) == "unknown":
        return RiskDecision("MARKET_DATA_MISSING", "Market metadata was unavailable at this time.")
    if market.market_status(at) != "open":
        return RiskDecision("MARKET_CLOSED", "The market is closed at decision time.")
    if not market.expiration_seconds:
        return RiskDecision("EXPIRY_DATA_MISSING", "No expiry options were recorded at entry.")
    try:
        expiry = expiration_for(market, plan.expiry_minutes, at if signal_at is None else signal_at)
    except BrokerError as error:
        return RiskDecision(error.code, error.message)
    if at >= expiry - market.purchase_cutoff:
        return RiskDecision(
            "PURCHASE_WINDOW_CLOSED", "The signal's original purchase window has closed.", expiry
        )
    try:
        validate_expiration(market, expiry, at)
    except BrokerError as error:
        return RiskDecision(error.code, error.message, expiry)
    if market.payout_percent is None:
        return RiskDecision("PAYOUT_MISSING", "No payout was available at decision time.", expiry)
    if market.payout_percent < limits.minimum_payout:
        return RiskDecision(
            "PAYOUT_BELOW_MIN",
            f"Payout {market.payout_percent}% < {limits.minimum_payout}%.",
            expiry,
        )
    if account.unresolved:
        return RiskDecision(
            "SETTLEMENT_UNRESOLVED", "A previous settlement still reserves its stake.", expiry
        )
    if (market.min_stake is not None and limits.stake < market.min_stake) or (
        market.max_stake is not None and limits.stake > market.max_stake
    ):
        return RiskDecision(
            "STAKE_OUTSIDE_LIMITS", "The stake is outside the market's known limits.", expiry
        )
    if account.daily_pnl <= -limits.daily_loss:
        return RiskDecision(
            "DAILY_LOSS_LIMIT",
            f"Daily realized P/L {account.daily_pnl} reached the loss limit.",
            expiry,
        )
    if (
        account.open_count >= limits.max_open
        or account.exposure + limits.stake > limits.max_exposure
    ):
        return RiskDecision(
            "EXPOSURE_LIMIT",
            f"{account.open_count} open, {account.exposure} currently reserved.",
            expiry,
        )
    if limits.stake > account.funds:
        return RiskDecision("INSUFFICIENT_FUNDS", f"Available funds {account.funds}.", expiry)
    if account.last_entry_at is not None and at - account.last_entry_at < limits.cooldown_seconds:
        return RiskDecision("COOLDOWN", f"Wait {limits.cooldown_seconds}s between entries.", expiry)
    return RiskDecision(
        "RISK_PASSED", f"Payout {market.payout_percent}%, stake {limits.stake}.", expiry
    )
