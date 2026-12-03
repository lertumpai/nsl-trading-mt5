"""Markdown summary and reproducible decision/coverage exports for US Open."""

import csv
from collections import Counter
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

from .turbo_backtest import STRATEGY_NAME, BacktestReport, Metrics, new_york_time, recovery_stake


def _summary(label: str, metrics: Metrics, *, martingale: bool) -> str:
    non_draws = metrics.wins + metrics.losses
    win_rate = f"{metrics.wins / non_draws:.1%}" if non_draws else "—"
    expectancy = f"{metrics.net / metrics.trades:+.3f}" if metrics.trades else "—"
    final = f"{metrics.largest_stake:.2f}" if martingale else f"{metrics.haircut_net:+.2f}"
    return (
        f"| {label} | {metrics.signals} | {metrics.trades} |"
        f" {metrics.wins} / {metrics.losses} / {metrics.draws} | {win_rate} | {metrics.net:+.2f} |"
        f" {expectancy} | {metrics.drawdown:.2f} | {final} |"
    )


def _martingale_notes(report: BacktestReport, metrics: Metrics) -> list[str]:
    funds = report.request.starting_funds
    blocked = next((row for row in report.decisions if row.code == "INSUFFICIENT_FUNDS"), None)
    return [
        f"- ทุนตั้งต้น **${funds:,.2f}** ยอดหลังไม้ที่ทราบผล **${funds + metrics.net:,.2f}**",
        (
            "- เริ่มรอบใหม่ไม้ละ $1 หลังแพ้ใช้ไม้เล็กที่สุดถึงหน่วยเซนต์ที่จ่ายกำไรชดเชยยอดเสียสะสมและเหลือ $1 "
            "เมื่อปัดกำไรไม้ชนะเป็นเซนต์แบบ half-up ชนะแล้วกลับไป $1 เสมอคงขนาดไม้และยอดเสียสะสม"
        ),
        (
            "- ใช้สัญญาณถัดไปที่ผ่านเงื่อนไขจากสามคู่เงิน ข้ามวันได้ เปิดครั้งละ 1 ไม้ ไม่เกิน 3 ไม้ต่อ session "
            "พักคู่เดิม 15 นาที และหยุดเมื่อทุนไม่พอหรือมีไม้ที่ยังไม่ทราบผล"
        ),
        (
            f"- แพ้ต่อเนื่องสูงสุด **{metrics.longest_loss_streak} ไม้** ไม้ใหญ่สุด **${metrics.largest_stake:,.2f}** "
            f"Drawdown สูงสุด **${metrics.drawdown:,.2f}**"
        ),
        (
            f"- ไม้แรกที่ติดข้อจำกัดทุน {blocked.day} ต้องใช้ **${blocked.stake:,.2f}** "
            f"มีทุน **${blocked.funds_before:,.2f}**"
            if blocked
            else "- ทุนเพียงพอสำหรับทุกไม้ที่ผ่านเงื่อนไขในช่วงทดสอบ"
        ),
        (
            f"- ยอดเสียสะสมที่ยังรอชดเชย **${report.recovery_debt:,.2f}** "
            f"ขนาดไม้ตามสูตรถัดไป **${recovery_stake(report.recovery_debt, report.request.payout):,.2f}**"
        ),
    ]


def render_report(reports: Sequence[BacktestReport]) -> str:
    lines = [
        "# US Open · 5-minute expiry backtest",
        "",
        "ผลเป็นการจำลองบนสัญญาอายุ 5 นาที พารามิเตอร์และ payout เป็นสมมติฐานของแผน",
        "",
        "## กติกาที่ใช้",
        "",
        (
            f"- **{STRATEGY_NAME}** บนแท่งปิด 5 นาที ใช้ Bollinger Bands (20, 2.5) กับ Wilder RSI (4, 80/20) "
            "ต้องมีแท่งปิดติดกัน 60 แท่งก่อนประเมิน"
        ),
        (
            "- PUT เมื่อแท่ง setup ปิดเหนือขอบบนพร้อม RSI ตัดขึ้นผ่าน 80 แล้วแท่งถัดไปเป็นขาลงและปิดกลับเข้ากรอบ "
            "CALL ใช้ขอบล่าง, RSI ตัดลงผ่าน 20 และแท่งขาขึ้นกลับเข้ากรอบ"
        ),
        (
            "- ประเมินเวลา 09:35–11:25 นิวยอร์กในวันจันทร์–ศุกร์ สัญญาหมดอายุหลังจุดเข้า 300 วินาที "
            "ภายในช่วง 09:30–11:30 นิวยอร์ก ซึ่งตรงกับ 20:30–22:30 เวลาไทยช่วง EDT และ 21:30–23:30 ช่วง EST"
        ),
        (
            "- ใช้ quote ณ เวลานั้นเมื่อมีข้อมูล ถ้าใช้ OHLC ราคาเข้าใช้ open ของแท่งถัดไปและราคาหมดอายุใช้ close "
            "ของแท่งที่จบพอดี ราคาที่เท่ากันคืน stake ไม้ที่ไม่มีราคาหมดอายุคงสถานะ unresolved และบล็อกไม้ใหม่ในวันนั้น"
        ),
        "- ถ้ามีปฏิทินข่าว ข้ามไม้ที่ช่วงถือทับช่วง ±10 นาทีรอบเวลาประกาศ",
        "",
        (
            "กติกายืนยันด้วยแท่งถัดไปและพารามิเตอร์จำลองถูกตรึงก่อนรันผล "
            "[คู่มือ Binary Options ของ IQ Option](https://blog.iqoption.com/en/how-to-trade-binary-options-an-a-z-guide-from-iq-option/)"
        ),
        "",
    ]
    for index, report in enumerate(reports, 1):
        request = report.request
        session_days = sorted({row.day for row in report.coverage})
        holdout = session_days[len(session_days) * 7 // 10]
        metrics = report.metrics()
        breakeven = 100 / (Decimal(1) + request.payout / 100)
        proxy_count = sum(row.proxy and row.pnl is not None for row in report.decisions)
        currency = "USD" if request.martingale else "R"
        sizing = "Martingale" if request.martingale else "Fixed stake"
        extra = "ไม้ใหญ่สุด (USD)" if request.martingale else "Payout −5 จุด (R)**"
        lines += [
            f"## รอบ {index} · {sizing} · {request.start} ถึง {request.end} ET",
            "",
            f"- ลำดับเลือกเมื่อสัญญาณชนกัน **{' → '.join(request.symbols)}**",
            f"- สมมติ payout คงที่ **{request.payout}%** จุดคุ้มทุน **{breakeven:.2f}%** ของไม้ที่มีผลแพ้หรือชนะ",
            (
                f"- ประเมิน {len(session_days)} วันตามปฏิทิน FX วันธรรมดา "
                f"วันสุดท้ายที่จบรอบ {session_days[-1]} และมี {len(report.unfinished)} วันที่ session ยังไม่จบ"
            ),
            f"- ไม้ที่อิงราคา OHLC **{proxy_count}/{metrics.trades}** และ unresolved **{metrics.unresolved}**",
            f"- ปฏิทินข่าวย้อนหลัง {'มีในชุดข้อมูล' if report.news_available else 'ไม่ครบ ให้ตีความผลตามเหตุการณ์ที่แนบมา'}",
        ]
        if request.martingale:
            lines += _martingale_notes(report, metrics)
        else:
            lines += [
                (
                    f"- ใช้ 1R คงที่ เริ่ม {request.starting_funds:g}R เปิดครั้งละ 1 ไม้ ไม่เกิน 3 ไม้ต่อวัน "
                    "พักคู่เดิม 15 นาที หยุดเมื่อแพ้ติดกัน 2 ไม้หรือถ้าแพ้ไม้ใหม่แล้วสุทธิจะต่ำกว่า −2R"
                )
            ]
        lines += [
            "",
            f"| กลุ่ม | สัญญาณ | ทราบผล | ชนะ / แพ้ / เสมอ | อัตราชนะ* | สุทธิ ({currency}) | {currency}/ไม้ | Drawdown ({currency}) | {extra} |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            _summary("พอร์ตรวม", metrics, martingale=request.martingale),
        ]
        lines += [
            _summary(symbol, report.metrics(symbol=symbol), martingale=request.martingale)
            for symbol in request.symbols
        ]
        lines += [
            _summary(
                f"ช่วงท้าย 30% ตั้งแต่ {holdout}",
                report.metrics(since=holdout),
                martingale=request.martingale,
            ),
            "",
            "อัตราชนะ* หารด้วยจำนวนชนะและแพ้ ส่วนกำไรต่อไม้รวมไม้เสมอ"
            if request.martingale
            else (
                "อัตราชนะ* หารด้วยจำนวนชนะและแพ้ ส่วน R/ไม้รวมไม้เสมอ "
                "Payout −5 จุด** ประเมินผลตอบแทนของไม้ชุดเดิมโดยลดกำไรของไม้ชนะ 0.05R ต่อไม้"
            ),
            "",
            "| คู่เงิน | มีครบ / บางส่วน / ขาดทั้งช่วง | Coverage แท่ง | Coverage พร้อมประเมิน | วันแรก–สุดท้ายที่มีแท่ง |",
            "| --- | ---: | ---: | ---: | --- |",
        ]
        for symbol in request.symbols:
            daily = [row for row in report.coverage if row.symbol == symbol]
            counts = Counter(
                "complete"
                if row.candles == row.expected
                else "partial"
                if row.candles
                else "missing"
                for row in daily
            )
            usable = [row.day for row in daily if row.candles]
            candles = sum(row.candles for row in daily) / sum(row.expected for row in daily)
            ready = sum(row.ready for row in daily) / sum(row.expected - 1 for row in daily)
            dates = f"{usable[0]} ถึง {usable[-1]}" if usable else "—"
            lines.append(
                f"| {symbol} | {counts['complete']} / {counts['partial']} / {counts['missing']} "
                f"| {candles:.1%} | {ready:.1%} | {dates} |"
            )
        lines += [
            "",
            "รหัสข้ามสัญญาณ "
            + (
                ", ".join(f"`{code}` {count}" for code, count in metrics.skips.most_common()) or "—"
            ),
            "",
            "ข้อมูลนำเข้า",
            "",
            *(f"- {name} · SHA-256 `{digest}`" for name, digest in report.sources),
            "",
        ]
    return "\n".join(lines)


def write_report(path: Path, reports: Sequence[BacktestReport]) -> tuple[Path, Path, Path]:
    decisions = path.with_name(f"{path.stem}-decisions.csv")
    coverage = path.with_name(f"{path.stem}-coverage.csv")
    path.parent.mkdir(parents=True, exist_ok=True)
    martingale = any(report.request.martingale for report in reports)
    sizing_headers = ("stake_usd", "recovery_debt_usd", "balance_before_usd") if martingale else ()
    with decisions.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            (
                "run",
                "new_york_date",
                "symbol",
                "entry_et",
                "expiry_et",
                "direction",
                "decision",
                "detail",
                "entry_quote",
                "settlement_quote",
                "net_usd" if martingale else "net_r",
                "price_evidence",
                *sizing_headers,
            )
        )
        for run, report in enumerate(reports, 1):
            for row in sorted(report.decisions, key=lambda row: row.at):
                sizing = (row.stake, row.recovery_debt, row.funds_before) if martingale else ()
                writer.writerow(
                    (
                        run,
                        row.day,
                        row.symbol,
                        new_york_time(row.at),
                        new_york_time(row.expiry),
                        row.direction,
                        row.code,
                        row.detail,
                        row.entry,
                        row.exit,
                        row.pnl,
                        ("candle_proxy" if row.proxy else "recorded_quote")
                        if row.entry is not None
                        else "",
                        *sizing,
                    )
                )
    with coverage.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            (
                "run",
                "new_york_date",
                "symbol",
                "expected_bars",
                "closed_bars",
                "ready_decisions",
                "signals",
                "session_status",
            )
        )
        for run, report in enumerate(reports, 1):
            for row in report.coverage:
                status = (
                    "complete"
                    if row.candles == row.expected
                    else "partial"
                    if row.candles
                    else "missing"
                )
                writer.writerow(
                    (
                        run,
                        row.day,
                        row.symbol,
                        row.expected,
                        row.candles,
                        row.ready,
                        row.candidates,
                        status,
                    )
                )
            for day in report.unfinished:
                for symbol in report.request.symbols:
                    writer.writerow((run, day, symbol, "", "", "", "", "unfinished"))
    path.write_text(render_report(reports), encoding="utf-8")
    return path, decisions, coverage
