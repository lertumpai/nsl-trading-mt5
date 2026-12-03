import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from nsl_iqoption.models import Candle, CandleSeries, Product
from nsl_iqoption.opening_range import USOpenSession
from nsl_iqoption.replay_data import MarketRecording, ReplayDataset
from nsl_iqoption.technical import Direction
from nsl_iqoption.turbo_backtest import BacktestRequest, capital_after_losses, run_backtest
from nsl_iqoption.watch_rank import WATCH_SYMBOLS, RankedCandidate, WatchRanker

DAY = date(2026, 12, 2)
SESSION = USOpenSession.for_date(DAY, "EURUSD")


class WatchRankTests(unittest.TestCase):
    def test_rank_only_uses_labeled_minutes_and_all_five_pairs(self):
        class Tape:
            def __init__(self, close):
                self.close = close
                self.settlement_calls = []

            def history(self, at):
                return tuple(
                    Candle(
                        start, start + 60, Decimal(100), Decimal(100), Decimal(100), Decimal(100)
                    )
                    for start in range(at - 3600, at, 60)
                )

            def entry(self, at):
                return Decimal(100), True

            def settlement(self, at):
                self.settlement_calls.append(at)
                return Decimal(self.close), True

        tapes = dict(
            zip(WATCH_SYMBOLS, (Tape(100), Tape(100), Tape(100), Tape(100), Tape(99)), strict=True)
        )
        ranker = WatchRanker()
        for minute in range(1, 21):
            at = SESSION.start + minute * 60
            ranker.advance(tapes, at)
            ranking, ready = ranker.rank(tapes, at)
            self.assertFalse(ranking)
            self.assertEqual(len(ready), 5)
        at = SESSION.start + 21 * 60
        ranker.advance(tapes, at)
        for tape in tapes.values():
            self.assertEqual(tape.settlement_calls[-1], at)
        ranking, _ = ranker.rank(tapes, at)
        self.assertEqual((ranking[0].symbol, ranking[0].direction), ("USDCAD", Direction.PUT))
        self.assertEqual(len(ranking), len(WATCH_SYMBOLS))
        for tape in tapes.values():
            self.assertEqual(tape.settlement_calls[-1], at)
        tapes["USDCHF"].entry = lambda at: (None, True)
        ranker.advance(tapes, at + 60)
        incomplete, _ = ranker.rank(tapes, at + 60)
        self.assertFalse(incomplete)

    def test_watch_places_at_most_one_order_per_minute_with_no_three_order_cap(self):
        tapes = tuple(
            self._winning_series(symbol, str(index))
            for index, symbol in enumerate(WATCH_SYMBOLS, 1)
        )
        request = BacktestRequest(DAY, DAY, WATCH_SYMBOLS, martingale=True, watch=True)
        report = run_backtest(request, tapes, as_of=SESSION.end)
        trades = [row for row in report.decisions if row.pnl is not None]
        self.assertEqual(len(trades), 99)
        self.assertEqual(len({row.at for row in trades}), len(trades))
        self.assertTrue(all(len(row.ranking) == 5 and row.expiry - row.at == 60 for row in trades))
        self.assertTrue(
            all(row.symbol == "EURUSD" and row.direction is Direction.CALL for row in trades)
        )
        self.assertEqual(report.metrics().net, Decimal("84.15"))

    def test_watch_score_floor_is_inclusive_and_capped_loss_resets_to_base(self):
        tapes = tuple(
            self._winning_series(symbol, str(index))
            for index, symbol in enumerate(WATCH_SYMBOLS, 1)
        )
        request = BacktestRequest(
            DAY,
            DAY,
            WATCH_SYMBOLS,
            martingale=True,
            watch=True,
            minimum_win_percent=Decimal(55),
            max_recovery_steps=3,
        )

        def rank(_tapes, at):
            minute = (at - SESSION.start) // 60
            ready = frozenset(WATCH_SYMBOLS)
            if minute > 6:
                return (), ready
            probability = 0.5499 if minute == 1 else 0.55
            direction = Direction.PUT if minute < 6 else Direction.CALL
            return tuple(
                RankedCandidate(symbol, direction, probability) for symbol in WATCH_SYMBOLS
            ), ready

        with patch("nsl_iqoption.turbo_backtest.WatchRanker") as ranker:
            ranker.return_value.rank.side_effect = rank
            report = run_backtest(request, tapes, as_of=SESSION.end)

        trades = [row for row in report.decisions if row.pnl is not None]
        self.assertEqual(report.metrics().skips, {"SCORE_BELOW_MIN": 1})
        self.assertEqual([row.recovery_step for row in trades], [0, 1, 2, 3, 0])
        self.assertEqual(
            [row.stake for row in trades], list(map(Decimal, ("1", "2.35", "5.12", "11.14", "1")))
        )
        self.assertEqual(
            [row.recovery_limit_hit for row in trades], [False, False, False, True, False]
        )
        self.assertEqual(report.metrics().net, Decimal("-18.76"))
        self.assertEqual(report.recovery_debt, 0)

    def test_two_and_three_hour_every_candle_watch_starts_at_open(self):
        end = SESSION.end + 3600
        tapes = tuple(
            self._winning_series(
                symbol, str(index), warmup_minutes=80, end=end, news=(SESSION.start,)
            )
            for index, symbol in enumerate(WATCH_SYMBOLS, 1)
        )
        for hours in (2, 3):
            with self.subTest(hours=hours):
                request = BacktestRequest(
                    DAY,
                    DAY,
                    WATCH_SYMBOLS,
                    martingale=True,
                    watch=True,
                    session_hours=hours,
                    every_bar=True,
                )
                result = run_backtest(request, tapes, as_of=end)
                self.assertEqual(result.metrics().trades, hours * 60)
                self.assertEqual(result.decisions[0].at, SESSION.start)
                self.assertEqual(result.decisions[-1].expiry, SESSION.start + hours * 3600)

    def test_bankroll_after_eight_and_nine_consecutive_losses_at_85_percent(self):
        for count, spent, stake, total in (
            (8, "461.52", "544.14", "1005.66"),
            (9, "1005.66", "1184.30", "2189.96"),
        ):
            with self.subTest(count=count):
                losses, next_stake = capital_after_losses(count, Decimal(85))
                self.assertEqual((losses, next_stake), (Decimal(spent), Decimal(stake)))
                self.assertEqual(losses + next_stake, Decimal(total))

    @staticmethod
    def _winning_series(symbol, active, *, warmup_minutes=60, end=SESSION.end, news=()):
        bars = tuple(
            Candle(at, at + 60, Decimal(100), Decimal(101), Decimal(100), Decimal(101))
            for at in range(SESSION.start - warmup_minutes * 60, end, 60)
        )
        return ReplayDataset(
            active,
            "fixture",
            True,
            {(active, 60): CandleSeries(active, 60, bars, end)},
            (MarketRecording(active, symbol, Product.TURBO, ()),),
            {},
            bars[0].end,
            end,
            news,
        )
