import unittest
from datetime import date
from decimal import Decimal

from nsl_iqoption.models import Candle, CandleSeries, Product
from nsl_iqoption.opening_range import USOpenSession
from nsl_iqoption.replay_data import MarketRecording, ReplayDataset
from nsl_iqoption.technical import Direction
from nsl_iqoption.turbo_backtest import BacktestRequest, run_backtest
from nsl_iqoption.watch_ml import WatchMLRanker
from nsl_iqoption.watch_rank import WATCH_SYMBOLS

DAY = date(2026, 12, 2)


class WatchMLTests(unittest.TestCase):
    def test_predictions_never_read_an_expiry_until_the_next_minute(self):
        class Tape:
            def __init__(self):
                self.settlements = []

            def history(self, at):
                return winning_bars(at - 3600, at)

            def entry(self, at):
                return Decimal(100), True

            def settlement(self, at):
                self.settlements.append(at)
                return Decimal(101), True

        tapes = {symbol: Tape() for symbol in WATCH_SYMBOLS}
        model = WatchMLRanker(WATCH_SYMBOLS)
        start = USOpenSession.for_date(DAY, WATCH_SYMBOLS[0]).start
        for offset in range(200):
            at = start + offset * 60
            model.advance(tapes, at)
            picks, ready = model.rank(tapes, at)
            self.assertEqual(len(ready), 5)
            self.assertFalse(picks)
            self.assertEqual(model.labels, offset * 5)
        for tape in tapes.values():
            self.assertEqual(tape.settlements[-1], start + 199 * 60)
        at = start + 200 * 60
        model.advance(tapes, at)
        ranking, _ = model.rank(tapes, at)
        self.assertEqual(model.labels, 1000)
        self.assertEqual(len(ranking), 5)
        self.assertTrue(all(pick.direction is Direction.CALL for pick in ranking))
        self.assertTrue(all(tape.settlements[-1] == at for tape in tapes.values()))

    def test_backtest_trains_only_on_the_preceding_sessions_before_first_trade(self):
        prior = date(2026, 11, 30)
        session = USOpenSession.for_date(DAY, WATCH_SYMBOLS[0])
        recordings = []
        for index, symbol in enumerate(WATCH_SYMBOLS, 1):
            active = str(index)
            bars = tuple(
                bar
                for _, window in USOpenSession.between(prior, DAY, symbol)
                for bar in winning_bars(window.start - 3600, window.end)
            )
            recordings.append(
                ReplayDataset(
                    active,
                    "fixture",
                    True,
                    {(active, 60): CandleSeries(active, 60, bars, session.end)},
                    (MarketRecording(active, symbol, Product.TURBO, ()),),
                    {},
                    bars[0].end,
                    session.end,
                )
            )
        request = BacktestRequest(
            DAY,
            DAY,
            WATCH_SYMBOLS,
            martingale=True,
            watch=True,
            every_bar=True,
            machine_learning=True,
        )
        report = run_backtest(request, tuple(recordings), as_of=session.end)
        self.assertEqual((report.ml_seed_sessions, report.ml_seed_labels), (2, 1200))
        self.assertEqual(report.metrics().trades, 120)
        self.assertTrue(all(row.code == "ML_TOP_RANKED" for row in report.decisions))
        self.assertEqual(report.decisions[0].at, session.start)
        self.assertEqual(report.decisions[-1].expiry, session.end)


def winning_bars(start, end):
    return tuple(
        Candle(at, at + 60, Decimal(100), Decimal(101), Decimal(100), Decimal(101))
        for at in range(start, end, 60)
    )
