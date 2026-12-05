import unittest
from datetime import date
from decimal import Decimal

from nsl_iqoption.models import Candle, CandleSeries, Product
from nsl_iqoption.opening_range import USOpenSession
from nsl_iqoption.replay_data import MarketRecording, ReplayDataset
from nsl_iqoption.technical import Direction, FocusStrategy
from nsl_iqoption.turbo_backtest import BacktestRequest, run_backtest

DAY = date(2026, 12, 2)


class EURUSDFocusTests(unittest.TestCase):
    def test_reversal_uses_a_closed_confirmation_and_one_minute_expiry(self):
        session = USOpenSession.for_date(DAY, "EURUSD")
        special = {
            session.start - 120: (100, 110),
            session.start - 60: (110, 100),
            session.start: (100, 99),
        }
        bars = []
        for at in range(session.start - 60 * 60, session.start + 60, 60):
            opening, closing = map(Decimal, special.get(at, (100, 100)))
            bars.append(
                Candle(at, at + 60, opening, max(opening, closing), min(opening, closing), closing)
            )
        recording = ReplayDataset(
            "focus-test",
            "synthetic focus",
            True,
            {("1", 60): CandleSeries("1", 60, tuple(bars), session.end)},
            (MarketRecording("1", "EURUSD", Product.TURBO, ()),),
            {},
            bars[0].end,
            session.end,
            (),
        )
        request = BacktestRequest(
            DAY,
            DAY,
            ("EURUSD",),
            payout=Decimal(83),
            focus=FocusStrategy.BOLLINGER_RSI,
        )
        report = run_backtest(request, (recording,), as_of=session.end)
        (trade,) = report.decisions
        self.assertEqual((trade.at, trade.expiry), (session.start, session.start + 60))
        self.assertEqual(
            (trade.direction, trade.stake, trade.pnl), (Direction.PUT, Decimal(1), Decimal(".83"))
        )
        self.assertEqual(report.metrics(until=DAY).trades, 1)
        self.assertEqual(report.metrics(until=date(2026, 12, 1)).trades, 0)

    def test_focus_rejects_other_symbols_and_martingale(self):
        for symbols, martingale in ((("GBPUSD",), False), (("EURUSD",), True)):
            with (
                self.subTest(symbols=symbols, martingale=martingale),
                self.assertRaisesRegex(ValueError, "EURUSD Focus"),
            ):
                BacktestRequest(DAY, DAY, symbols, martingale=martingale, focus=FocusStrategy.ML)
