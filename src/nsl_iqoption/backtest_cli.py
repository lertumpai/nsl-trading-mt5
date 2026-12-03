"""Run the 5m US Open plan from local recordings."""

import argparse
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .errors import BrokerError
from .replay_data import ReplayDataset
from .turbo_backtest import DEFAULT_SYMBOLS, PAYOUT, STARTING_FUNDS, BacktestRequest, run_backtest
from .turbo_report import write_report


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backtest the 5m US Open plan and export a report."
    )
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
        "--bankroll", type=Decimal, default=STARTING_FUNDS, help="Starting bankroll."
    )
    parser.add_argument("--output", type=Path, required=True, help="Markdown output path.")
    args = parser.parse_args()
    try:
        request = BacktestRequest(
            args.start,
            args.end,
            tuple(args.symbol or DEFAULT_SYMBOLS),
            args.payout,
            martingale=args.martingale,
            starting_funds=args.bankroll,
        )
        groups = [args.recording]
        if args.comparison_recording:
            groups.append(args.comparison_recording)
        reports = tuple(
            run_backtest(request, tuple(ReplayDataset.load(path) for path in group))
            for group in groups
        )
        for path in write_report(args.output, reports):
            print(path)
    except (BrokerError, InvalidOperation, KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(1, f"Backtest failed: {error}\n")


if __name__ == "__main__":
    main()
