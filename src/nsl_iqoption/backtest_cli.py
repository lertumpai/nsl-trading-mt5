"""Run a US Open plan from local recordings."""

import argparse
from dataclasses import replace
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .errors import BrokerError
from .replay_data import ReplayDataset
from .technical import FocusStrategy
from .turbo_backtest import DEFAULT_SYMBOLS, PAYOUT, STARTING_FUNDS, BacktestRequest, run_backtest
from .turbo_report import write_report
from .watch_rank import WATCH_SYMBOLS


def main() -> None:
    parser = argparse.ArgumentParser(description="Backtest a US Open plan and export a report.")
    parser.add_argument("--from", dest="start", type=date.fromisoformat, required=True)
    parser.add_argument("--to", dest="end", type=date.fromisoformat, required=True)
    parser.add_argument("--symbol", action="append", help="Repeat in order of entry priority.")
    parser.add_argument(
        "--recording",
        action="append",
        required=True,
        type=Path,
        help="Repeat for each recording JSON.",
    )
    parser.add_argument(
        "--comparison-recording",
        action="append",
        type=Path,
        help="Repeat for each recording in a second run with the same rules.",
    )
    parser.add_argument("--payout", type=Decimal, default=PAYOUT, help="Assumed payout percent.")
    parser.add_argument(
        "--martingale", action="store_true", help="Recover losses plus $1 on a win."
    )
    parser.add_argument(
        "--watch", action="store_true", help="One-minute watch of five FX pairs with Martingale."
    )
    parser.add_argument(
        "--ml", action="store_true", help="Rank Watch trades with online logistic regression."
    )
    parser.add_argument(
        "--eurusd-strategy",
        choices=tuple(item.name.lower().replace("_", "-") for item in FocusStrategy),
        help="Evaluate one named EURUSD one-minute strategy with a fixed stake.",
    )
    parser.add_argument(
        "--every-bar",
        action="store_true",
        help="Watch from the first minute and include news windows.",
    )
    parser.add_argument("--session-hours", choices=(2, 3), type=int, default=2)
    parser.add_argument("--compare-session-hours", choices=(2, 3), type=int)
    parser.add_argument(
        "--min-win-percent",
        type=Decimal,
        default=Decimal(0),
        help="Minimum predicted win percent for Watch.",
    )
    parser.add_argument(
        "--max-recovery-steps", type=int, help="Maximum Martingale stakes after the base stake."
    )
    parser.add_argument(
        "--bankroll", type=Decimal, default=STARTING_FUNDS, help="Starting bankroll."
    )
    parser.add_argument("--output", type=Path, required=True, help="Markdown output path.")
    args = parser.parse_args()
    try:
        watch = args.watch or args.every_bar or args.ml
        focus = (
            FocusStrategy[args.eurusd_strategy.upper().replace("-", "_")]
            if args.eurusd_strategy
            else None
        )
        default_symbols = ("EURUSD",) if focus else WATCH_SYMBOLS if watch else DEFAULT_SYMBOLS
        request = BacktestRequest(
            args.start,
            args.end,
            tuple(args.symbol or default_symbols),
            args.payout,
            martingale=args.martingale or watch,
            starting_funds=args.bankroll,
            watch=watch,
            minimum_win_percent=args.min_win_percent,
            max_recovery_steps=args.max_recovery_steps,
            session_hours=args.session_hours,
            every_bar=args.every_bar,
            machine_learning=args.ml,
            focus=focus,
        )
        groups = [args.recording]
        if args.comparison_recording:
            groups.append(args.comparison_recording)
        requests = (request,)
        if args.compare_session_hours and args.compare_session_hours != request.session_hours:
            requests += (replace(request, session_hours=args.compare_session_hours),)
        reports = []
        for group in groups:
            datasets = tuple(ReplayDataset.load(path) for path in group)
            reports.extend(run_backtest(item, datasets) for item in requests)
        for path in write_report(args.output, reports):
            print(path)
    except (BrokerError, InvalidOperation, KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(1, f"Backtest failed: {error}\n")


if __name__ == "__main__":
    main()
