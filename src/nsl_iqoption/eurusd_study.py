"""Compare four fixed one-minute EUR/USD entry rules on two chronological periods."""

import argparse
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from random import Random

from .errors import BrokerError
from .replay_data import ReplayDataset
from .technical import FocusStrategy
from .turbo_backtest import BacktestReport, BacktestRequest, Metrics, run_backtest
from .turbo_report import write_report

PAYOUT = Decimal(83)
BANKROLL = Decimal("2189.96")
MIN_SELECTION_TRADES = 100


def _expectancy(metrics: Metrics) -> Decimal:
    return metrics.net / metrics.trades if metrics.trades else Decimal("-Infinity")


def _daily_interval(
    report: BacktestReport, start: date, trials: int = 2000
) -> tuple[float, float] | None:
    daily_pnl = defaultdict(float)
    daily_count = defaultdict(int)
    for row in report.decisions:
        if row.day >= start and row.pnl is not None:
            daily_pnl[row.day] += float(row.pnl)
            daily_count[row.day] += 1
    if not daily_count:
        return None
    days = sorted({row.day for row in report.coverage if row.day >= start})
    totals = [(daily_pnl[day], daily_count[day]) for day in days]
    generator = Random(20261203)
    averages = []
    for _ in range(trials):
        sample = generator.choices(totals, k=len(totals))
        count = sum(trades for _, trades in sample)
        if count:
            averages.append(sum(net for net, _ in sample) / count)
    if not averages:
        return None
    averages.sort()
    return averages[int(len(averages) * 0.025)], averages[int(len(averages) * 0.975) - 1]


def _cell(metrics: Metrics) -> str:
    if not metrics.trades:
        return "0 ไม้"
    return f"{metrics.trades:,} ไม้ · {metrics.net:+.2f} USD · {_expectancy(metrics):+.3f}/ไม้"


def summarize_study(reports: tuple[BacktestReport, ...], holdout: date) -> str:
    initial_end = holdout - timedelta(days=1)
    request = reports[0].request
    earlier = {case.request.focus: case.metrics(until=initial_end) for case in reports}
    later = {case.request.focus: case.metrics(since=holdout) for case in reports}
    eligible = [
        case
        for case in reports
        if (
            earlier[case.request.focus].wins + earlier[case.request.focus].losses
            >= MIN_SELECTION_TRADES
        )
    ]
    selected = max(
        eligible,
        key=lambda case: (
            _expectancy(earlier[case.request.focus]),
            earlier[case.request.focus].trades,
        ),
        default=None,
    )
    breakeven = 100 / (Decimal(1) + request.payout / 100)
    lines = [
        "# EUR/USD · เปรียบเทียบเทคนิค 1 นาที",
        "",
        (
            f"ทดสอบ {request.start}–{request.end} เวลา New York เฉพาะ EUR/USD แบบ non-OTC "
            "ช่วงเปิดตลาดสหรัฐฯ 09:30–11:30 ET ใช้แท่งปิด 1 นาทีและจำลองหมดอายุ 60 วินาที"
        ),
        (
            f"ลง $1 คงที่ พอร์ตจำลอง $2,189.96 และ payout สมมติ {request.payout}% "
            f"จุดคุ้มทุน {breakeven:.2f}% เมื่อเทียบเฉพาะผลแพ้และชนะ ข้าม ±10 นาทีรอบข่าวที่บันทึกไว้"
        ),
        "",
        (
            f"เลือกจากกำไรสุทธิต่อไม้ในช่วงถึง {initial_end} โดยกำหนดอย่างน้อย {MIN_SELECTION_TRADES} ไม้"
            f"ที่แพ้หรือชนะ จากนั้นใช้ข้อมูลตั้งแต่ {holdout} ตรวจผลของกติกาที่เลือกไว้"
        ),
        "",
        "| เทคนิค | ช่วงเลือกเทคนิค | ช่วงทดสอบ |",
        "| --- | --- | --- |",
    ]
    lines.extend(
        f"| {strategy} | {_cell(earlier[strategy])} | {_cell(later[strategy])} |"
        for strategy in earlier
    )
    if selected is not None:
        strategy = selected.request.focus
        result = later[strategy]
        lines += [
            "",
            (
                f"**เทคนิคที่ได้คะแนนสูงสุดในช่วงเลือกคือ {strategy}** ได้ {result.wins} ชนะ "
                f"{result.losses} แพ้ และ {result.draws} เสมอในช่วงทดสอบที่กันไว้ "
                f"({result.net:+.2f} USD ตาม payout ที่ใช้)"
            ),
        ]
        interval = _daily_interval(selected, holdout)
        if interval:
            low, high = interval
            lines.append(
                f"ช่วงความไม่แน่นอน 95% ของกำไรเฉลี่ยต่อไม้จากการสุ่มซ้ำเป็นวันอยู่ที่ **{low:+.3f} ถึง {high:+.3f} USD**"
            )
        worth_85 = result.net + (Decimal(85) - request.payout) * result.wins / 100
        lines.append(f"ถ้าคิด payout 85% กับไม้ชุดเดิม ผลช่วงทดสอบจะเป็น {worth_85:+.2f} USD")
    if all(result.net <= 0 for result in later.values()):
        lines.extend(("", "**ช่วงทดสอบไม่พบเทคนิคที่มีกำไรสุทธิในชุดนี้**"))
    lines.extend(
        (
            "",
            "## กติกาที่ใช้",
            "",
            "- Bollinger + RSI รอแท่ง setup ปิดนอกกรอบ Bollinger (20, 2.5) พร้อม RSI(4) ตัด 20 หรือ 80 จากนั้นใช้แท่งถัดไปยืนยันกลับเข้ากรอบก่อนเข้า CALL หรือ PUT ตามทิศกลับตัว [ตัวอย่างจาก IQ Option](https://blog.iqoption.com/en/how-to-trade-binary-options-an-a-z-guide-from-iq-option/)",
            "- SMA trend breakout ใช้ SMA 5/12 กรองทิศและรอราคาปิดผ่านจุดสูงสุดหรือต่ำสุดของ 3 แท่งก่อนหน้า",
            "- SMA trend pullback ใช้ SMA 5/12 กรองทิศ รอย่อโดยยังอยู่ด้านเดิมของ SMA 12 แล้วรอแท่งยืนยันผ่านจุดสูงสุดหรือต่ำสุดของแท่งย่อ [แนวคิดตามเทรนด์กับกลับตัว](https://blog.iqoption.com/en/trend-following-vs-mean-reversion/)",
            "- Online ML ฝึกจากข้อมูลก่อนช่วงทดสอบ จากนั้นปรับหลังรู้ผลแต่ละนาที เลือก CALL/PUT ที่มีคะแนนชนะอย่างน้อย 55%",
            "",
            "ราคาเข้าและราคาเมื่อหมดอายุประมาณจาก OHLC ที่ขอบนาที แหล่งราคาและข้อมูลก่อนเริ่มสำหรับฝึก ML ระบุในผลแต่ละรอบ",
            "",
        )
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare four one-minute EUR/USD techniques.")
    parser.add_argument("--recording", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--from", dest="start", type=date.fromisoformat, default=date(2026, 1, 1))
    parser.add_argument("--to", dest="end", type=date.fromisoformat, default=date(2026, 12, 2))
    parser.add_argument("--holdout", type=date.fromisoformat, default=date(2026, 9, 1))
    args = parser.parse_args()
    try:
        if not args.start < args.holdout <= args.end:
            raise ValueError("The holdout must begin after the start and on or before the end.")
        source = ReplayDataset.load(args.recording)
        reports = tuple(
            run_backtest(
                BacktestRequest(
                    args.start,
                    args.end,
                    ("EURUSD",),
                    PAYOUT,
                    starting_funds=BANKROLL,
                    focus=strategy,
                ),
                (source,),
            )
            for strategy in FocusStrategy
        )
        paths = write_report(args.output, reports)
        details = paths[0].read_text(encoding="utf-8")
        first_round = details.index("## รอบ ")
        paths[0].write_text(
            summarize_study(reports, args.holdout) + "\n" + details[first_round:], encoding="utf-8"
        )
        for path in paths:
            print(path)
    except (BrokerError, OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(1, f"EUR/USD study failed: {error}\n")


if __name__ == "__main__":
    main()
