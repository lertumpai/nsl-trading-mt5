"""Compare a Practice round with broker history and export sanitized Markdown."""

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from html import escape
from typing import TYPE_CHECKING

from .models import Order, OrderState, Product
from .plans import Strategy
from .protocol import binary_position_details

if TYPE_CHECKING:
    from .practice import PracticeView


@dataclass(frozen=True)
class HistoryCheck:
    missing: tuple[str, ...] = ()
    different: tuple[str, ...] = ()

    @property
    def matches(self) -> bool:
        return not (self.missing or self.different)

    def description(self) -> str:
        if self.matches:
            return "Matched"
        notes = []
        if self.missing:
            notes.append("Unverified " + ", ".join(self.missing))
        if self.different:
            notes.append("Mismatch " + ", ".join(self.different))
        return "; ".join(notes)


def _field(row: dict, *names: str):
    return next(
        (
            source[name]
            for source in (row, binary_position_details(row))
            for name in names
            if source.get(name) is not None
        ),
        None,
    )


def _number(value) -> Decimal | None:
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except InvalidOperation:
        return None


def compare_history(order: Order, rows: tuple[dict, ...]) -> HistoryCheck:
    if order.state is not OrderState.SETTLED or not order.broker_id:
        return HistoryCheck(("settled journal record with broker ID",))
    matched = [
        row
        for row in rows
        if isinstance(row, dict) and str(row.get("external_id")) == order.broker_id
    ]
    if not matched:
        return HistoryCheck(("exact broker order ID in history",))
    if any(row != matched[0] for row in matched[1:]):
        return HistoryCheck(("unambiguous broker history",))
    row = matched[0]
    expiration = _number(
        _field(row, "expired", "expiration", "expiration_time", "instrument_expiration")
    )
    if expiration is not None and expiration >= 10_000_000_000:
        expiration /= 1000
    direction = _field(row, "direction", "instrument_dir")
    active_id = _field(row, "active_id", "instrument_active_id")
    ticker = _field(row, "ticker", "instrument_underlying")
    market_actual, market_expected = (
        (str(active_id), order.active_id)
        if active_id is not None
        else (
            str(ticker).casefold() if ticker is not None else None,
            order.symbol.casefold(),
        )
    )
    checks = (
        ("Practice balance", row.get("user_balance_id"), order.balance_id),
        ("market", market_actual, market_expected),
        ("product", row.get("instrument_type"), order.product.instrument_type),
        ("direction", str(direction).lower() if direction is not None else None, order.direction),
        ("stake", _number(_field(row, "invest", "price")), order.amount),
        ("expiry", expiration, Decimal(order.expiration)),
        ("net P/L", _number(row.get("pnl")), order.net_profit),
    )
    missing = [label for label, actual, expected in checks if actual is None or expected is None]
    different = [
        label
        for label, actual, expected in checks
        if actual is not None
        and expected is not None
        and str(actual) != str(expected)
        and actual != expected
    ]
    if row.get("status") not in ("closed", "settled"):
        different.append("broker settlement")
    if order.acknowledged_at is None:
        missing.append("acknowledgement timestamp")
    return HistoryCheck(tuple(missing), tuple(different))


def _cell(value) -> str:
    if value is None:
        return "—"
    return escape(str(value), quote=False).translate(
        str.maketrans({"|": "\\|", "[": "\\[", "]": "\\]", "\r": " ", "\n": " "})
    )


def _table_row(*values) -> str:
    return "| " + " | ".join(map(_cell, values)) + " |"


def _utc(at) -> str:
    return (
        datetime.fromtimestamp(at, UTC).isoformat(timespec="milliseconds")
        if at is not None
        else "—"
    )


def render_practice_report(
    view: "PracticeView",
    orders: tuple[Order, ...],
    histories: dict[Product, tuple[dict, ...]],
    strategies: dict[str, str],
    *,
    limits: dict,
    deadline: float,
    checked_at: float,
    history_errors: dict[Product, str],
    observe_skips: Counter,
) -> str:
    """Use only whitelisted evidence. Never serialize raw broker history or login data."""
    evidence = [
        (order, compare_history(order, histories.get(order.product, ()))) for order in orders
    ]
    matched_orders = [order for order, result in evidence if result.matches]
    matched_pairs = {order.active_id for order in matched_orders}
    matched_strategies = {
        strategies.get(order.auto.plan_id) or strategies.get(order.auto.replay_id)
        for order in matched_orders
    }
    required_strategies = {str(Strategy.PULLBACK), str(Strategy.TREND)}
    verified = (
        view.status in ("Stopped", "Finished")
        and not view.pending
        and len(matched_pairs) >= 2
        and required_strategies.issubset(matched_strategies)
        and len(matched_orders) == len(orders)
        and all(o.sent_at is not None and o.sent_at < o.auto.cutoff_at for o in orders)
    )
    result = "Verified for this round" if verified else "Insufficient evidence"
    lines = [
        "# IQ Option Practice Auto report",
        "",
        f"- Result **{result}**",
        f"- Round `{view.round_id}` · status **{view.status}**",
        f"- Review window {_utc(deadline - limits['minutes'] * 60)} to {_utc(deadline)} (UTC)",
        f"- Report generated {_utc(checked_at)} (UTC)",
        f"- Journal submissions {view.sent}/{view.max_orders} · pending {view.pending} · unknown {view.unknown}",
        f"- Matched settled pairs {len(matched_pairs)} · recorded net P/L {view.net_pnl:+f} {view.currency}",
        (
            f"- Total stake limit {limits['stake_budget']} {view.currency} · max open {limits['max_open']}"
            f" · exposure limit {limits['max_exposure']} · daily loss limit {limits['daily_loss']}"
        ),
        "- Per-pair submissions "
        + ("one" if limits.get("one_per_market") else "shared round limit"),
    ]
    if view.reason:
        lines.append(f"- Round note {_cell(view.reason)}")
    if history_errors:
        lines.append(
            "- History unavailable for "
            + ", ".join(f"{product.title()} ({code})" for product, code in history_errors.items())
        )
    lines.extend(
        (
            "",
            "## Reviewed plans",
            "",
            "| Plan | Version | Strategy | Replay | Observe |",
            "| --- | --- | --- | --- | --- |",
        )
    )
    for plan_id, version, name, replay_id, observe_id in view.targets:
        lines.append(
            _table_row(
                name,
                version,
                strategies.get(plan_id) or strategies.get(replay_id),
                replay_id or None,
                observe_id or None,
            )
        )
    lines.extend(
        (
            "",
            "## Orders compared with broker history",
            "",
            "| Market | Product | Side | Stake | Expiry (UTC) | Journal state | Broker order ID | Net P/L | History |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        )
    )
    for order, check in evidence:
        lines.append(
            _table_row(
                order.symbol,
                order.product.title(),
                order.direction.upper(),
                order.amount,
                _utc(order.expiration),
                order.state,
                order.broker_id,
                order.net_profit,
                check.description(),
            )
        )
    if not orders:
        lines.append("\nNo order recorded for this round. There is no broker order to compare.")
    lines.extend(
        (
            "",
            "## Signal and order timing (UTC)",
            "",
            "| Market | Signal | Candle received | Decision | Send | Cutoff | Ack | Settlement |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        )
    )
    for order in orders:
        auto = order.auto
        lines.append(
            _table_row(
                order.symbol,
                auto.signal_id,
                _utc(auto.received_at),
                _utc(auto.decided_at),
                _utc(order.sent_at),
                _utc(auto.cutoff_at),
                _utc(order.acknowledged_at),
                _utc(order.settled_at),
            )
        )
    lines.extend(("", "## Observe and Practice decisions", ""))
    lines.append(
        "- Observe skips (recent 500 decisions) "
        + (", ".join(f"{code} ({count})" for code, count in sorted(observe_skips.items())) or "—")
    )
    auto_skips = Counter(
        code for _, _, _, code, _ in view.events if code not in ("QUEUED", "ACCEPTED", "SETTLED")
    )
    lines.append(
        "- Practice decision codes (recent 100) "
        + (", ".join(f"{code} ({count})" for code, count in sorted(auto_skips.items())) or "—")
    )
    return "\n".join(lines) + "\n"
