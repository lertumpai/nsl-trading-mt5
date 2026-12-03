"""Run every offline use-case test, or play the desktop tests in a native Qt window."""

import argparse
import os
import sys
import unittest
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--play", action="store_true", help="Open native windows for desktop tests."
    )
    parser.add_argument(
        "--step-ms", type=int, default=700, help="Pause between visible checkpoints."
    )
    parser.add_argument("-k", "--match", help="Only run tests whose full name contains this text.")
    args = parser.parse_args()
    if args.step_ms < 0:
        parser.error("--step-ms must be nonnegative.")

    if args.play:
        platform = {"darwin": "cocoa", "win32": "windows"}.get(sys.platform, "xcb")
        os.environ["QT_QPA_PLATFORM"] = platform
        os.environ["NSL_UI_STEP_MS"] = str(args.step_ms)
    else:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        os.environ["NSL_UI_STEP_MS"] = "0"

    tests = Path(__file__).resolve().parent
    loader = unittest.TestLoader()
    if args.match:
        loader.testNamePatterns = [f"*{args.match}*"]
    suite = loader.discover(
        tests.as_posix(), pattern="test_desktop.py" if args.play else "test_*.py"
    )
    if not suite.countTestCases():
        parser.error("No tests matched.")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.skipped:
        print(
            "Skipped tests make this use-case run incomplete. Install the gui and dev extras.",
            file=sys.stderr,
        )
    return 0 if result.wasSuccessful() and not result.skipped else 1


if __name__ == "__main__":
    raise SystemExit(main())
