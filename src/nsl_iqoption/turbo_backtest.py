"""US-open portfolio replays for short-expiry IQ Option contracts."""

from bisect import bisect_left
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, localcontext
from hashlib import sha256
from time import time
from typing import TYPE_CHECKING

from .models import Candle, CandleSeries, Product, Symbol
from .opening_range import FRAME, NEW_YORK, USOpenSession
from .plans import PlanSettings, RiskLimits, Strategy
from .replay_data import MarketRecording, ReplayDataset
from .risk import RiskSnapshot, check_risk
from .technical import BOLLINGER_WARMUP, Direction, FocusStrategy, Signal, bollinger_rsi, evaluate
from .watch_ml import ML_SEED_DAYS, WatchMLRanker
from .watch_rank import RankedCandidate, WatchRanker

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
WATCH_SEED_MINUTES = 20


@dataclass(frozen=True)
class ReplayRisk:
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
    watch: bool = False
    minimum_win_percent: Decimal = Decimal(0)
    max_recovery_steps: int | None = None
    session_hours: int = 2
    every_bar: bool = False
    machine_learning: bool = False
    focus: FocusStrategy | None = None

    def __post_init__(self):
        if self.end < self.start:
            raise ValueError("The end date must be on or after the start date.")
        if not self.symbols or len(set(self.symbols)) != len(self.symbols):
            raise ValueError("Choose one or more distinct symbols in priority order.")
        if self.watch and (len(self.symbols) != 5 or not self.martingale):
            raise ValueError("The one-minute watch needs five distinct FX symbols and Martingale.")
        if self.focus is not None and (
            self.symbols != ("EURUSD",) or self.watch or self.martingale
        ):
            raise ValueError("EURUSD Focus uses only EURUSD and a fixed $1 stake.")
        if self.machine_learning and not self.watch:
            raise ValueError("Online ML ranking requires the five-pair Watch plan.")
        if self.session_hours not in (2, 3):
            raise ValueError("Choose a US Open window of two or three hours.")
        if self.every_bar and (not self.watch or self.minimum_win_percent):
            raise ValueError("Every-candle entry requires the Watch plan with no score floor.")
        if (
            not self.minimum_win_percent.is_finite()
            or not 0 <= self.minimum_win_percent <= 100
            or (self.minimum_win_percent and not self.watch)
        ):
            raise ValueError("Set a minimum win percentage from 0 to 100 for the watch plan.")
        if self.max_recovery_steps is not None and (
            not self.martingale
            or type(self.max_recovery_steps) is not int
            or self.max_recovery_steps < 0
        ):
            raise ValueError("Set a nonnegative number of recovery steps for Martingale.")
        if not self.payout.is_finite() or not 1 <= self.payout <= 100:
            raise ValueError("The assumed payout must be between 1% and 100%.")
        if (
            not self.starting_funds.is_finite()
            or self.starting_funds < BASE_STAKE
            or self.starting_funds % CENT
        ):
            raise ValueError("Enter a starting bankroll of at least $1 in whole cents.")

    @property
    def frame(self) -> int:
        return 60 if self.watch or self.focus is not None else FRAME

    @property
    def uses_ml(self) -> bool:
        return self.machine_learning or self.focus is FocusStrategy.ML

    @property
    def includes_opening_minute(self) -> bool:
        return self.every_bar or self.focus is not None


def recovery_stake(debt: Decimal, payout: Decimal) -> Decimal:
    """Use the smallest stake in cents that meets the rounded win target."""
    if not debt:
        return BASE_STAKE
    target = debt + RECOVERY_TARGET
    threshold = target - CENT / 2
    return (threshold * 100 / payout).quantize(CENT, rounding=ROUND_CEILING)


def capital_after_losses(losses: int, payout: Decimal) -> tuple[Decimal, Decimal]:
    """Return the loss sum and next stake for a fresh sequence."""
    with localcontext() as context:
        context.prec = max(context.prec, losses * 2 + 16)
        spent = Decimal(0)
        for _ in range(losses):
            spent += recovery_stake(spent, payout)
        return spent, recovery_stake(spent, payout)


@dataclass
class RecoveryState:
    debt: Decimal = Decimal(0)
    reserved: Decimal = Decimal(0)
    step: int = 0

    def settle(self, pnl: Decimal, limit: int | None) -> bool:
        if pnl == 0:
            return False
        limit_hit = pnl < 0 and self.step == limit
        if pnl > 0 or limit_hit:
            self.debt = Decimal(0)
            self.step = 0
        else:
            self.debt -= pnl
            self.step += 1
        return limit_hit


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
    ranking: tuple[RankedCandidate, ...] = ()
    ranked_outcome: str = ""
    recovery_step: int = 0
    recovery_limit_hit: bool = False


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
    peak_pnl: Decimal


@dataclass(frozen=True)
class BacktestReport:
    request: BacktestRequest
    sources: tuple[tuple[str, str], ...]
    decisions: tuple[Decision, ...]
    coverage: tuple[DailyCoverage, ...]
    unfinished: tuple[date, ...]
    news_available: bool
    recovery_debt: Decimal = Decimal(0)
    ml_seed_labels: int = 0
    ml_seed_sessions: int = 0

    def metrics(
        self, *, symbol: str | None = None, since: date | None = None, until: date | None = None
    ) -> Metrics:
        records = tuple(
            row
            for row in self.decisions
            if (symbol is None or row.symbol == symbol)
            and (since is None or row.day >= since)
            and (until is None or row.day <= until)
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
            peak,
        )


class MarketTape:
    def __init__(self, symbol: str, dataset: ReplayDataset, frame: int):
        markets = [
            market
            for market in dataset.markets
            if market.symbol == symbol
            and market.product is Product.TURBO
            and not any(window.otc for window in market.windows)
            and not symbol.upper().endswith("-OTC")
            and (market.active_id, frame) in dataset.series
        ]
        if len(markets) != 1:
            raise ValueError(
                f"{symbol} needs one regular Turbo recording with {frame // 60}m candles."
            )
        market = markets[0]
        self.frame = frame
        series = dataset.series[market.active_id, frame]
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
            (frame,),
            30,
            None,
            None,
            None,
        )

    def history(self, at: int) -> tuple[Candle, ...]:
        bars = (
            self.candles.get(ts) for ts in range(at - self.frame * BOLLINGER_WARMUP, at, self.frame)
        )
        return tuple(bar for bar in bars if bar is not None)

    def entry(self, at: int) -> tuple[Decimal | None, bool]:
        if at in self.quotes:
            return self.quotes[at], False
        bar = self.candles.get(at)
        return (bar.open if bar else None), True

    def settlement(self, at: int) -> tuple[Decimal | None, bool]:
        if at in self.quotes:
            return self.quotes[at], False
        bar = self.candles.get(at - self.frame)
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
    history_start = (
        request.start - timedelta(days=ML_SEED_DAYS) if request.uses_ml else request.start
    )
    for symbol in request.symbols:
        if symbol not in markets:
            raise ValueError(f"{symbol} is absent from the regular Turbo catalog.")
        sessions = [
            session
            for _, session in USOpenSession.between(
                history_start, request.end, symbol, hours=request.session_hours
            )
            if session.end <= now
        ]
        if not sessions or not sessions[0].fx:
            raise ValueError("Select regular FX symbols and a range with a finished session.")
        selection.append((markets[symbol], sessions))

    datasets = []
    frame = request.frame
    warmup_bars = BOLLINGER_WARMUP + (WATCH_SEED_MINUTES if request.every_bar else 0)
    for ordinal, (market, sessions) in enumerate(selection):
        wanted = {
            at
            for session in sessions
            for at in range(session.start - frame * warmup_bars, session.end, frame)
        }
        start, end = min(wanted), sessions[-1].end
        candles = {}
        if frame == 60:
            if frame not in market.expiration_seconds:
                raise ValueError(f"{market.symbol} has no advertised one-minute Turbo expiry.")
            for idx, session in enumerate(reversed(sessions), 1):
                page = await client.get_candles(
                    market.active_id,
                    frame,
                    count=warmup_bars + (session.end - session.start) // frame + 1,
                    end_at=session.end,
                )
                floor = session.start - frame * warmup_bars
                candles.update(
                    (bar.start, bar) for bar in page.candles if floor <= bar.start < session.end
                )
                if progress:
                    progress(
                        int(100 * (ordinal + idx / len(sessions)) / len(selection)), market.symbol
                    )
        else:
            cursor = end
            while cursor > start:
                floor = max(start, cursor - 28 * 86_400)
                page = await client.get_candles_between(market.active_id, frame, floor, cursor)
                candles.update((bar.start, bar) for bar in page.candles if bar.start in wanted)
                cursor = floor
                if progress:
                    fraction = (end - cursor) / (end - start)
                    progress(int(100 * (ordinal + fraction) / len(selection)), market.symbol)
        series = CandleSeries(
            market.active_id, frame, tuple(candles[at] for at in sorted(candles)), end
        )
        name = f"{market.symbol} · IQ Option {frame // 60}m OHLC"
        if len(series.candles) >= 2:
            data = replace(ReplayDataset.from_broker(series, market), name=name)
        else:
            digest = sha256(repr(series).encode()).hexdigest()
            data = ReplayDataset(
                digest,
                name,
                False,
                {(market.active_id, frame): series},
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
    sessions = USOpenSession.between(
        request.start, request.end, request.symbols[0], hours=request.session_hours
    )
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
        tapes[symbol] = MarketTape(symbol, candidates[0], request.frame)
    news_available = all(data.news_events is not None for data in inputs.values())
    news = sorted({at for data in inputs.values() for at in (data.news_events or ())})
    if request.every_bar:
        news = []
    decisions = []
    coverage = []
    unfinished = []
    net = Decimal(0)
    recovery = RecoveryState() if request.martingale else None
    ranker = WatchRanker() if request.watch else None
    ml_seed_labels = ml_seed_sessions = 0
    if request.uses_ml:
        ranker = WatchMLRanker(request.symbols)
        seed_start = request.start - timedelta(days=ML_SEED_DAYS)
        seed_end = request.start - timedelta(days=1)
        seed_sessions = USOpenSession.between(
            seed_start, seed_end, request.symbols[0], hours=request.session_hours
        )
        for _, session in seed_sessions:
            if session.end > cutoff:
                continue
            previous_labels = ranker.labels
            for at in range(session.start, session.end + request.frame, request.frame):
                ranker.advance(tapes, at)
                if at < session.end:
                    ranker.rank(tapes, at)
            ml_seed_sessions += ranker.labels > previous_labels
        ml_seed_labels = ranker.labels
    for index, (day, session) in enumerate(sessions, 1):
        if session.end > cutoff:
            unfinished.append(day)
            continue
        rows, daily = _run_session(
            day, session, request, tapes, news, request.starting_funds + net, recovery, ranker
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
        ml_seed_labels,
        ml_seed_sessions,
    )


def _run_session(day, session, request, tapes, news, funds, recovery, ranker):
    rows = []
    ready = Counter()
    candidates = Counter()
    last_settlement = {}
    net = Decimal(0)
    consecutive_losses = accepted = 0
    pending = None
    reserved = recovery.reserved if recovery else Decimal(0)
    limits = replace(
        LIMITS,
        minimum_payout=request.payout,
        daily_loss=funds + BASE_STAKE
        if recovery or request.focus is not None
        else LIMITS.daily_loss,
    )
    terms = {
        symbol: replace(
            tape.market, schedule=((session.start, session.end),), payout_percent=request.payout
        )
        for symbol, tape in tapes.items()
    }
    frame = request.frame
    minimum_probability = (
        0.55 if request.focus is FocusStrategy.ML else float(request.minimum_win_percent / 100)
    )
    trend = None
    if request.focus in (FocusStrategy.SMA_BREAKOUT, FocusStrategy.SMA_PULLBACK):
        tape = tapes["EURUSD"]
        style = Strategy.TREND if request.focus is FocusStrategy.SMA_BREAKOUT else Strategy.PULLBACK
        trend = PlanSettings(tape.market.active_id, "EURUSD", Product.TURBO, frame, 1, style)
    if request.every_bar and not ranker.ready:
        for at in range(session.start - WATCH_SEED_MINUTES * frame, session.start, frame):
            ranker.advance(tapes, at)
            ranker.rank(tapes, at)
    first = session.start if request.includes_opening_minute else session.start + frame
    for at in range(first, session.end + frame, frame):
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
                limit_hit = recovery.settle(pnl, request.max_recovery_steps) if recovery else False
                consecutive_losses = consecutive_losses + 1 if pnl < 0 else 0
                last_settlement[pending.symbol] = at
                rows.append(
                    replace(
                        pending,
                        exit=price,
                        pnl=pnl,
                        proxy=proxy or pending.proxy,
                        recovery_limit_hit=limit_hit,
                    )
                )
            pending = None
        ranking = ()
        if ranker is not None:
            ranker.advance(tapes, at)
        if at == session.end:
            break
        if ranker is not None:
            ranking, ready_symbols = ranker.rank(tapes, at)
            ready.update(ready_symbols)
            if not ranking:
                continue
            pick = ranking[0]
            signals = (
                (
                    pick.symbol,
                    Signal(
                        pick.direction,
                        "ML_TOP_RANKED" if request.uses_ml else "WATCH_TOP_RANKED",
                        f"Estimated win probability {pick.probability:.1%}.",
                    ),
                ),
            )
        elif trend is not None:
            signals = (("EURUSD", evaluate(trend, tapes["EURUSD"].history(at), at)),)
            ready.update(symbol for symbol, signal in signals if signal.ready)
        else:
            signals = tuple(
                (symbol, bollinger_rsi(tape.history(at))) for symbol, tape in tapes.items()
            )
            ready.update(symbol for symbol, signal in signals if signal.ready)
        for symbol, signal in signals:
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
                ranking=ranking,
                recovery_step=recovery.step if recovery else 0,
            )
            if ranking and ranking[0].probability < minimum_probability:
                rows.append(replace(row, code="SCORE_BELOW_MIN"))
                continue
            exposure = pending.stake if pending else reserved
            account = RiskSnapshot(
                funds + net - exposure,
                exposure,
                int(bool(exposure)),
                net,
                unresolved=bool(reserved),
            )
            settings = ReplayRisk(replace(limits, stake=stake, max_exposure=stake), frame // 60)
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
                frame=frame,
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
            price, proxy = tapes[symbol].entry(at)
            if price is None:
                rows.append(replace(row, code="ENTRY_MISSING", expiry=expiry))
                continue
            pending = replace(row, expiry=expiry, entry=price, proxy=proxy)
            accepted += 1
    if ranker is not None:
        rows = [
            replace(row, ranked_outcome=_ranked_outcome(row, tapes[row.symbol], frame))
            for row in rows
        ]
    bar_count = (session.end - session.start) // frame
    coverage = [
        DailyCoverage(
            day,
            symbol,
            bar_count,
            sum(at in tape.candles for at in range(session.start, session.end, frame)),
            ready[symbol],
            candidates[symbol],
        )
        for symbol, tape in tapes.items()
    ]
    return rows, coverage


def _ranked_outcome(row: Decision, tape: MarketTape, frame: int) -> str:
    entry, _ = tape.entry(row.at)
    close, _ = tape.settlement(row.at + frame)
    if entry is None or close is None:
        return "UNKNOWN"
    if entry == close:
        return "DRAW"
    return "WIN" if (close > entry) == (row.direction is Direction.CALL) else "LOSS"


def _session_guard(
    at, expiry, accepted, loss_streak, net, last_settlement, news, *, martingale, frame
):
    if expiry != at + frame:
        return "WRONG_EXPIRY"
    if frame == FRAME:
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
