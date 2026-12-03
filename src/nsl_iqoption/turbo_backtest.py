"""US-open portfolio replay for a hypothetical five-minute IQ Option contract."""

from bisect import bisect_left
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from hashlib import sha256
from time import time
from typing import TYPE_CHECKING

from .models import Candle, CandleSeries, Product, Symbol
from .opening_range import FRAME, NEW_YORK, USOpenSession
from .plans import RiskLimits
from .replay_data import MarketRecording, ReplayDataset
from .risk import RiskSnapshot, check_risk
from .technical import BOLLINGER_WARMUP, Direction, bollinger_rsi

if TYPE_CHECKING:
    from .client import IQOptionClient

EXPIRY_MINUTES = 5
PAYOUT = Decimal(85)
STARTING_FUNDS = Decimal(200)
LIMITS = RiskLimits(
    minimum_payout=PAYOUT, max_open=1, max_exposure=Decimal(1), daily_loss=Decimal(2)
)
DEFAULT_SYMBOLS = ("EURUSD", "GBPUSD", "USDJPY")
STRATEGY_NAME = "Bollinger Bands + RSI v1"
CENT = Decimal("0.01")
BASE_STAKE = Decimal(1)
RECOVERY_TARGET = Decimal(1)


@dataclass(frozen=True)
class FiveMinuteRisk:
    risk: RiskLimits = LIMITS
    expiry_minutes: int = EXPIRY_MINUTES


@dataclass(frozen=True)
class BacktestRequest:
    start: date
    end: date
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS
    payout: Decimal = PAYOUT
    martingale: bool = False
    starting_funds: Decimal = STARTING_FUNDS

    def __post_init__(self):
        if self.end < self.start:
            raise ValueError("The end date must be on or after the start date.")
        if not self.symbols or len(set(self.symbols)) != len(self.symbols):
            raise ValueError("Choose one or more distinct symbols in priority order.")
        if not self.payout.is_finite() or not PAYOUT <= self.payout <= 100:
            raise ValueError("The assumed payout must be between 85% and 100%.")
        if (
            not self.starting_funds.is_finite()
            or self.starting_funds < BASE_STAKE
            or self.starting_funds % CENT
        ):
            raise ValueError("Enter a starting bankroll of at least $1 in whole cents.")


def recovery_stake(debt: Decimal, payout: Decimal) -> Decimal:
    """Use the smallest stake in cents that meets the rounded win target."""
    if not debt:
        return BASE_STAKE
    target = debt + RECOVERY_TARGET
    threshold = target - CENT / 2
    return (threshold * 100 / payout).quantize(CENT, rounding=ROUND_CEILING)


@dataclass
class RecoveryState:
    debt: Decimal = Decimal(0)
    reserved: Decimal = Decimal(0)


@dataclass(frozen=True)
class Decision:
    day: date
    symbol: str
    at: int
    direction: Direction
    code: str
    detail: str
    expiry: int | None = None
    entry: Decimal | None = None
    exit: Decimal | None = None
    pnl: Decimal | None = None
    proxy: bool = True
    stake: Decimal = BASE_STAKE
    recovery_debt: Decimal = Decimal(0)
    funds_before: Decimal | None = None


@dataclass(frozen=True)
class DailyCoverage:
    day: date
    symbol: str
    expected: int
    candles: int
    ready: int
    candidates: int


@dataclass(frozen=True)
class Metrics:
    signals: int
    trades: int
    wins: int
    losses: int
    draws: int
    unresolved: int
    net: Decimal
    drawdown: Decimal
    haircut_net: Decimal
    skips: Counter
    largest_stake: Decimal
    longest_loss_streak: int


@dataclass(frozen=True)
class BacktestReport:
    request: BacktestRequest
    sources: tuple[tuple[str, str], ...]
    decisions: tuple[Decision, ...]
    coverage: tuple[DailyCoverage, ...]
    unfinished: tuple[date, ...]
    news_available: bool
    recovery_debt: Decimal = Decimal(0)

    def metrics(self, *, symbol: str | None = None, since: date | None = None) -> Metrics:
        records = tuple(
            row
            for row in self.decisions
            if (symbol is None or row.symbol == symbol) and (since is None or row.day >= since)
        )
        trades = sorted((row for row in records if row.pnl is not None), key=lambda row: row.expiry)
        outcomes = Counter(row.pnl.compare(Decimal(0)) for row in trades)
        equity = peak = drawdown = haircut = Decimal(0)
        loss_streak = longest_loss_streak = 0
        for row in trades:
            equity += row.pnl
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
            if row.pnl > 0:
                haircut += row.stake * Decimal("0.05")
            if row.pnl:
                loss_streak = loss_streak + 1 if row.pnl < 0 else 0
                longest_loss_streak = max(longest_loss_streak, loss_streak)
        return Metrics(
            len(records),
            len(trades),
            outcomes[1],
            outcomes[-1],
            outcomes[0],
            sum(row.code == "SETTLEMENT_MISSING" for row in records),
            equity,
            drawdown,
            equity - haircut,
            Counter(row.code for row in records if row.entry is None),
            max((row.stake for row in records if row.entry is not None), default=Decimal(0)),
            longest_loss_streak,
        )


class MarketTape:
    def __init__(self, symbol: str, dataset: ReplayDataset):
        markets = [
            market
            for market in dataset.markets
            if market.symbol == symbol
            and market.product is Product.TURBO
            and not any(window.otc for window in market.windows)
            and not symbol.upper().endswith("-OTC")
            and (market.active_id, FRAME) in dataset.series
        ]
        if len(markets) != 1:
            raise ValueError(f"{symbol} needs one regular Turbo recording with 5m candles.")
        market = markets[0]
        series = dataset.series[market.active_id, FRAME]
        self.candles = {bar.start: bar for bar in series.candles if bar.end <= series.server_time}
        self.quotes = dataset.quotes.get(market.active_id, {})
        self.market = Symbol(
            market.active_id,
            symbol,
            symbol,
            Product.TURBO,
            False,
            True,
            False,
            (),
            (EXPIRY_MINUTES * 60,),
            30,
            None,
            None,
            None,
        )

    def history(self, at: int) -> tuple[Candle, ...]:
        bars = (self.candles.get(ts) for ts in range(at - FRAME * BOLLINGER_WARMUP, at, FRAME))
        return tuple(bar for bar in bars if bar is not None)

    def entry(self, at: int) -> tuple[Decimal | None, bool]:
        if at in self.quotes:
            return self.quotes[at], False
        bar = self.candles.get(at)
        return (bar.open if bar else None), True

    def settlement(self, at: int) -> tuple[Decimal | None, bool]:
        if at in self.quotes:
            return self.quotes[at], False
        bar = self.candles.get(at - FRAME)
        return (bar.close if bar else None), True


async def load_iq_recordings(
    client: "IQOptionClient",
    request: BacktestRequest,
    progress: Callable[[int, str], None] | None = None,
) -> tuple[ReplayDataset, ...]:
    """Read closed FX candles without changing the advertised trading products."""
    catalog = await client.list_symbols(otc=False)
    markets = {item.symbol: item for item in catalog.symbols if item.product is Product.TURBO}
    selection = []
    now = client.transport.clock.now()
    for symbol in request.symbols:
        if symbol not in markets:
            raise ValueError(f"{symbol} is absent from the regular Turbo catalog.")
        sessions = [
            session
            for _, session in USOpenSession.between(request.start, request.end, symbol)
            if session.end <= now
        ]
        if not sessions or not sessions[0].fx:
            raise ValueError("Select regular FX symbols and a range with a finished session.")
        selection.append((markets[symbol], sessions))

    datasets = []
    for ordinal, (market, sessions) in enumerate(selection):
        wanted = {
            at
            for session in sessions
            for at in range(session.start - FRAME * BOLLINGER_WARMUP, session.end, FRAME)
        }
        start, end = min(wanted), sessions[-1].end
        candles = {}
        cursor = end
        while cursor > start:
            floor = max(start, cursor - 28 * 86_400)
            page = await client.get_candles_between(market.active_id, FRAME, floor, cursor)
            candles.update((bar.start, bar) for bar in page.candles if bar.start in wanted)
            cursor = floor
            if progress:
                fraction = (end - cursor) / (end - start)
                progress(int(100 * (ordinal + fraction) / len(selection)), market.symbol)
        series = CandleSeries(
            market.active_id, FRAME, tuple(candles[at] for at in sorted(candles)), end
        )
        name = f"{market.symbol} · IQ Option 5m OHLC"
        if len(series.candles) >= 2:
            data = replace(ReplayDataset.from_broker(series, market), name=name)
        else:
            digest = sha256(repr(series).encode()).hexdigest()
            data = ReplayDataset(
                digest,
                name,
                False,
                {(market.active_id, FRAME): series},
                (MarketRecording(market.active_id, market.symbol, market.product, (market,)),),
                {},
                start,
                end,
            )
        datasets.append(data)
    return tuple(datasets)


def run_backtest(
    request: BacktestRequest,
    recordings: tuple[ReplayDataset, ...],
    progress: Callable[[int, str], None] | None = None,
    *,
    as_of: float | None = None,
) -> BacktestReport:
    cutoff = time() if as_of is None else as_of
    sessions = USOpenSession.between(request.start, request.end, request.symbols[0])
    if not sessions or any(
        not USOpenSession.for_date(sessions[0][0], symbol).fx for symbol in request.symbols
    ):
        raise ValueError("Select regular FX symbols and a date range containing weekdays.")
    tapes = {}
    inputs = {}
    for symbol in request.symbols:
        candidates = [data for data in recordings if any(m.symbol == symbol for m in data.markets)]
        if len(candidates) != 1:
            raise ValueError(f"Supply exactly one recording for {symbol}.")
        inputs[symbol] = candidates[0]
        tapes[symbol] = MarketTape(symbol, candidates[0])
    news_available = all(data.news_events is not None for data in inputs.values())
    news = sorted({at for data in inputs.values() for at in (data.news_events or ())})
    decisions = []
    coverage = []
    unfinished = []
    net = Decimal(0)
    recovery = RecoveryState() if request.martingale else None
    for index, (day, session) in enumerate(sessions, 1):
        if session.end > cutoff:
            unfinished.append(day)
            continue
        rows, daily = _run_session(
            day, session, request, tapes, news, request.starting_funds + net, recovery
        )
        net += sum(row.pnl for row in rows if row.pnl is not None)
        decisions.extend(rows)
        coverage.extend(daily)
        if progress and (index == 1 or index % 10 == 0 or index == len(sessions)):
            progress(index * 100 // len(sessions), str(day))
    if progress:
        progress(100, "Report")
    if not coverage:
        raise ValueError("The date range contains no finished New York sessions.")
    return BacktestReport(
        request,
        tuple(dict.fromkeys((data.name, data.dataset_id) for data in inputs.values())),
        tuple(decisions),
        tuple(coverage),
        tuple(unfinished),
        news_available,
        recovery.debt if recovery else Decimal(0),
    )


def _run_session(day, session, request, tapes, news, funds, recovery):
    rows = []
    ready = Counter()
    candidates = Counter()
    last_settlement = {}
    net = Decimal(0)
    consecutive_losses = accepted = 0
    pending = None
    reserved = recovery.reserved if recovery else Decimal(0)
    limits = replace(LIMITS, daily_loss=funds + BASE_STAKE) if recovery else LIMITS
    terms = {
        symbol: replace(
            tape.market, schedule=((session.start, session.end),), payout_percent=request.payout
        )
        for symbol, tape in tapes.items()
    }
    for at in range(session.start + FRAME, session.end + FRAME, FRAME):
        if pending is not None and pending.expiry == at:
            price, proxy = tapes[pending.symbol].settlement(at)
            if price is None:
                reserved = pending.stake
                if recovery:
                    recovery.reserved = reserved
                rows.append(replace(pending, code="SETTLEMENT_MISSING"))
            else:
                if price == pending.entry:
                    pnl = Decimal(0)
                elif (price > pending.entry) == (pending.direction is Direction.CALL):
                    pnl = pending.stake * request.payout / 100
                    if recovery:
                        pnl = pnl.quantize(CENT, rounding=ROUND_HALF_UP)
                else:
                    pnl = -pending.stake
                net += pnl
                if recovery and pnl:
                    recovery.debt = recovery.debt - pnl if pnl < 0 else Decimal(0)
                consecutive_losses = consecutive_losses + 1 if pnl < 0 else 0
                last_settlement[pending.symbol] = at
                rows.append(replace(pending, exit=price, pnl=pnl, proxy=proxy or pending.proxy))
            pending = None
        if at == session.end:
            break
        for symbol, tape in tapes.items():
            signal = bollinger_rsi(tape.history(at))
            ready[symbol] += signal.ready
            if signal.direction is Direction.WAIT:
                continue
            candidates[symbol] += 1
            debt = recovery.debt if recovery else Decimal(0)
            stake = recovery_stake(debt, request.payout)
            row = Decision(
                day,
                symbol,
                at,
                signal.direction,
                signal.code,
                signal.detail,
                stake=stake,
                recovery_debt=debt,
                funds_before=funds + net,
            )
            exposure = pending.stake if pending else reserved
            account = RiskSnapshot(
                funds + net - exposure,
                exposure,
                int(bool(exposure)),
                net,
                unresolved=bool(reserved),
            )
            settings = FiveMinuteRisk(replace(limits, stake=stake, max_exposure=stake))
            risk = check_risk(settings, terms[symbol], account, at)
            funds_blocked = request.martingale and risk.code == "INSUFFICIENT_FUNDS"
            if not risk.allowed and not funds_blocked:
                rows.append(replace(row, code=risk.code, detail=f"{row.detail} {risk.detail}"))
                continue
            expiry = risk.expiry_at
            code = _session_guard(
                at,
                expiry,
                accepted,
                consecutive_losses,
                net,
                last_settlement.get(symbol),
                news,
                martingale=request.martingale,
            )
            if code:
                rows.append(replace(row, code=code, expiry=expiry))
                continue
            if funds_blocked:
                rows.append(
                    replace(
                        row, code=risk.code, expiry=expiry, detail=f"{row.detail} {risk.detail}"
                    )
                )
                continue
            price, proxy = tape.entry(at)
            if price is None:
                rows.append(replace(row, code="ENTRY_MISSING", expiry=expiry))
                continue
            pending = replace(row, expiry=expiry, entry=price, proxy=proxy)
            accepted += 1
    bar_count = (session.end - session.start) // FRAME
    coverage = [
        DailyCoverage(
            day,
            symbol,
            bar_count,
            sum(at in tape.candles for at in range(session.start, session.end, FRAME)),
            ready[symbol],
            candidates[symbol],
        )
        for symbol, tape in tapes.items()
    ]
    return rows, coverage


def _session_guard(at, expiry, accepted, loss_streak, net, last_settlement, news, *, martingale):
    if expiry != at + EXPIRY_MINUTES * 60:
        return "WRONG_EXPIRY"
    if accepted >= 3 or (not martingale and (loss_streak >= 2 or net - 1 < -2)):
        return "SESSION_LIMIT"
    if last_settlement is not None and at - last_settlement < 15 * 60:
        return "COOLDOWN"
    next_event = bisect_left(news, at - 600)
    if next_event < len(news) and news[next_event] <= expiry + 600:
        return "NEWS_WINDOW"
    return None


def new_york_time(at: int | None) -> str:
    return datetime.fromtimestamp(at, NEW_YORK).isoformat(timespec="seconds") if at else ""
