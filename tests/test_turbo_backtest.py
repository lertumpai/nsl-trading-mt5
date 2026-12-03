import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal

from nsl_iqoption.models import Candle, CandleSeries, Product, Symbol
from nsl_iqoption.opening_range import FRAME, USOpenSession
from nsl_iqoption.replay_data import MarketRecording, ReplayDataset
from nsl_iqoption.technical import Direction
from nsl_iqoption.turbo_backtest import BacktestRequest, run_backtest

DAY = date(2026, 11, 30)
SESSION = USOpenSession.for_date(DAY, "EURUSD")


def recording(symbol, *, reverse=False, missing_expiry=False, news=()):
    def bar(offset):
        opening, close = {
            -1: (100, 110),
            0: (110, 100),
            1: (100, 98),
        }.get(offset, (98, 98) if offset > 1 else (100, 100))
        if reverse:
            opening, close = 200 - opening, 200 - close
        at = SESSION.start + offset * FRAME
        return Candle(
            at,
            at + FRAME,
            Decimal(opening),
            Decimal(max(opening, close)),
            Decimal(min(opening, close)),
            Decimal(close),
        )

    active = "1" if symbol == "EURUSD" else "2"
    key = active, FRAME
    bars = tuple(bar(index) for index in range(-59, 24) if not (missing_expiry and index == 1))
    terms = Symbol(
        active,
        symbol,
        symbol,
        Product.TURBO,
        False,
        True,
        False,
        (),
        (60,),
        30,
        Decimal(83),
        None,
        None,
    )
    quotes = {active: {SESSION.start + FRAME: Decimal(100)}} if missing_expiry else {}
    return ReplayDataset(
        f"test-{symbol}",
        "fixture",
        True,
        {key: CandleSeries(*key, bars, SESSION.end)},
        (MarketRecording(active, symbol, Product.TURBO, (terms,)),),
        quotes,
        bars[0].end,
        SESSION.end,
        news,
    )


class TurboBacktestTests(unittest.TestCase):
    def test_five_minute_contract_and_priority_use_one_shared_exposure_slot(self):
        request = BacktestRequest(DAY, DAY, ("EURUSD", "GBPUSD"))
        result = run_backtest(request, (recording("EURUSD"), recording("GBPUSD", reverse=True)))
        (trade,) = (row for row in result.decisions if row.pnl is not None)
        self.assertEqual((trade.symbol, trade.direction), ("EURUSD", Direction.PUT))
        self.assertEqual(
            (trade.expiry - trade.at, trade.pnl, trade.proxy), (FRAME, Decimal(".85"), True)
        )
        self.assertEqual(result.metrics().skips, {"EXPOSURE_LIMIT": 1})
        self.assertEqual(result.metrics().haircut_net, Decimal(".80"))
        self.assertEqual(result.coverage[0].ready, 23)

    def test_call_is_symmetric_and_recorded_news_blocks_overlapping_expiration(self):
        request = BacktestRequest(DAY, DAY, ("GBPUSD",))
        source = recording("GBPUSD", reverse=True)
        report = run_backtest(request, (source,))
        (trade,) = report.decisions
        self.assertEqual((trade.direction, trade.pnl), (Direction.CALL, Decimal(".85")))
        blocked = run_backtest(request, (replace(source, news_events=(trade.expiry + 600,)),))
        self.assertEqual(
            (blocked.metrics().trades, blocked.metrics().skips), (0, {"NEWS_WINDOW": 1})
        )

    def test_missing_expiry_is_unresolved_and_missing_session_counts_in_coverage(self):
        request = BacktestRequest(date(2026, 11, 27), DAY, ("EURUSD",))
        result = run_backtest(request, (recording("EURUSD", missing_expiry=True),))
        self.assertEqual((result.metrics().trades, result.metrics().unresolved), (0, 1))
        self.assertEqual([row.candles for row in result.coverage], [0, 23])

    def test_martingale_carries_losses_across_sessions_keeps_size_on_draw_and_resets_on_win(self):
        days = tuple(date(2026, 11, n) for n in range(23, 28))
        tape = martingale_recording(days, (102, 102, 100, 98, 98))
        request = BacktestRequest(days[0], days[-1], ("EURUSD",), martingale=True)
        report = run_backtest(request, (tape,))
        self.assertEqual(
            [(row.stake, row.pnl) for row in report.decisions],
            [
                (Decimal(stake), Decimal(pnl))
                for stake, pnl in (
                    ("1", "-1"),
                    ("2.35", "-2.35"),
                    ("5.12", "0"),
                    ("5.12", "4.35"),
                    ("1", ".85"),
                )
            ],
        )
        self.assertEqual(report.metrics().net, Decimal("1.85"))
        self.assertEqual(report.metrics().longest_loss_streak, 2)
        self.assertEqual(report.recovery_debt, 0)

        limited = run_backtest(replace(request, starting_funds=Decimal(5)), (tape,))
        self.assertEqual(limited.metrics().net, Decimal("-3.35"))
        self.assertEqual(limited.metrics().skips, {"INSUFFICIENT_FUNDS": 3})
        self.assertEqual(limited.decisions[-1].stake, Decimal("5.12"))

    def test_martingale_reserves_unresolved_stake_across_sessions(self):
        days = (date(2026, 11, 26), date(2026, 11, 27))
        tape = martingale_recording(days, (None, 98))
        request = BacktestRequest(days[0], days[-1], ("EURUSD",), martingale=True)
        report = run_backtest(request, (tape,))
        self.assertEqual(report.metrics().unresolved, 1)
        self.assertEqual(report.metrics().skips, {"SETTLEMENT_UNRESOLVED": 1})
        self.assertEqual(report.metrics().trades, 0)


def martingale_recording(days, settlement_closes):
    tape = recording("EURUSD")
    (key,) = tape.series
    bars = []
    quotes = {}
    for day, close in zip(days, settlement_closes, strict=True):
        session = USOpenSession.for_date(day, "EURUSD")
        offset = session.start - SESSION.start
        for bar in tape.series[key].candles:
            shifted = replace(bar, start=bar.start + offset, end=bar.end + offset)
            if shifted.end == session.start + 2 * FRAME:
                if close is None:
                    quotes[shifted.start] = bar.open
                    continue
                shifted = replace(shifted, high=max(bar.high, Decimal(close)), close=Decimal(close))
            bars.append(shifted)
    series = replace(tape.series[key], candles=tuple(bars), server_time=bars[-1].end)
    return replace(
        tape, series={key: series}, quotes={key[0]: quotes}, start=bars[0].end, end=bars[-1].end
    )
