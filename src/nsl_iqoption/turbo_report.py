"""Markdown summary and reproducible decision/coverage exports for US Open."""

import csv
from collections import Counter
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

from .turbo_backtest import (
    STRATEGY_NAME,
    BacktestReport,
    Metrics,
    capital_after_losses,
    new_york_time,
    recovery_stake,
)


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
    entry_rule = (
        "- เลือกอันดับหนึ่งจากห้าคู่ เปิดได้หนึ่งไม้ต่อนาที ยอดทบใช้ร่วมกันข้ามคู่และข้ามวัน "
        "หยุดเข้าเมื่อทุนไม่พอหรือมีไม้ที่ยังไม่ทราบผล"
        if report.request.watch
        else "- ใช้สัญญาณถัดไปที่ผ่านเงื่อนไขจากสามคู่เงิน ข้ามวันได้ เปิดครั้งละ 1 ไม้ ไม่เกิน 3 ไม้ต่อ session "
        "พักคู่เดิม 15 นาที และหยุดเมื่อทุนไม่พอหรือมีไม้ที่ยังไม่ทราบผล"
    )
    limit = report.request.max_recovery_steps
    stopped_cycles = sum(row.recovery_limit_hit for row in report.decisions)
    cap_note = []
    if limit is not None:
        lost, stake = capital_after_losses(limit, report.request.payout)
        cap_note = [
            f"- ทบสูงสุด **{limit} ขั้นหลังไม้แรก** เมื่อแพ้ครบชุดให้จบชุดและกลับไปเริ่ม $1 มี **{stopped_cycles} ชุด** ที่แพ้ถึงเพดาน",
            (
                f"- แพ้ติดกัน {limit} ไม้ใช้ทุน **${lost:,.2f}** ไม้ถัดไป **${stake:,.2f}** "
                f"รวมต้องมี **${lost + stake:,.2f}** ตั้งแต่ต้นชุดเพื่อวางไม้ถัดไปได้"
            ),
        ]
    return [
        f"- ทุนตั้งต้น **${funds:,.2f}** ยอดหลังไม้ที่ทราบผล **${funds + metrics.net:,.2f}** ผลตอบแทน **{metrics.net / funds:+.2%}**",
        (
            "- เริ่มรอบใหม่ไม้ละ $1 หลังแพ้ใช้ไม้เล็กที่สุดถึงหน่วยเซนต์ที่จ่ายกำไรชดเชยยอดเสียสะสมและเหลือ $1 "
            "เมื่อปัดกำไรไม้ชนะเป็นเซนต์แบบ half-up ชนะแล้วกลับไป $1 เสมอคงขนาดไม้และยอดเสียสะสม"
        ),
        entry_rule,
        *cap_note,
        (
            f"- แพ้ต่อเนื่องสูงสุด **{metrics.longest_loss_streak} ไม้** ไม้ใหญ่สุด **${metrics.largest_stake:,.2f}** "
            f"ยอดพอร์ตสูงสุด **${funds + metrics.peak_pnl:,.2f}** และ Drawdown สูงสุด **${metrics.drawdown:,.2f}**"
        ),
        (
            f"- ไม้แรกที่ติดข้อจำกัดทุน {new_york_time(blocked.at)} ต้องใช้ **${blocked.stake:,.2f}** "
            f"มีทุน **${blocked.funds_before:,.2f}**"
            if blocked
            else "- ทุนเพียงพอสำหรับทุกไม้ที่ผ่านเงื่อนไขในช่วงทดสอบ"
        ),
        (
            f"- ยอดเสียสะสมที่ยังรอชดเชย **${report.recovery_debt:,.2f}** "
            f"ขนาดไม้ตามสูตรถัดไป **${recovery_stake(report.recovery_debt, report.request.payout):,.2f}**"
        ),
    ]


def _watch_rules(reports: Sequence[BacktestReport]) -> list[str]:
    report = reports[0]
    metrics = report.metrics()
    last_day = max(row.day for row in report.coverage)
    signed_net = f"{'-' if metrics.net < 0 else '+'}${abs(metrics.net):,.2f}"
    every_bar = report.request.every_bar
    ml = report.request.machine_learning
    return [
        "# US Open · 1-minute ML Watch + Martingale"
        if ml
        else "# US Open · 1-minute Watch + Martingale",
        "",
        (
            f"**ช่วงทดสอบ {report.request.start} ถึง {last_day} ET** ทุนและผลของแต่ละหน้าต่างอยู่ในตารางด้านล่าง"
            if len(reports) > 1
            else f"**ผลจำลอง {report.request.start} ถึง {last_day} ET เป็น {signed_net} "
            f"จาก {metrics.trades:,} ไม้ ที่ payout สมมติ {report.request.payout}%**"
        ),
        "",
        f"**คู่เงินที่เฝ้า** {', '.join(report.request.symbols)}",
        "",
        "## แผนการเล่นและท่าเข้า",
        "",
        (
            "1. เฝ้าห้าคู่ตั้งแต่ 09:30 ET เลือกจบเวลา 11:30 หรือ 12:30 ET ตามรอบที่ตั้ง "
            "ช่วง EDT เริ่ม 20:30 เวลาไทย และช่วง EST เริ่ม 21:30 เวลาไทย [NYSE Trading Hours](https://www.nyse.com/trade/hours-calendars)"
        ),
        (
            "2. ใช้แท่ง 1 นาทีที่ปิดแล้ว 60 แท่ง คำนวณ Bollinger, RSI, การเปลี่ยนราคา 1/3/10 นาที, "
            "ขนาดตัวแท่งและความผันผวน พร้อมรหัสคู่เงินและเวลาจากเปิดตลาด"
            if ml
            else "2. รอแท่ง 1 นาทีปิดต่อเนื่อง 60 แท่งของแต่ละคู่ คำนวณตำแหน่งราคาปิดเทียบกรอบ Bollinger "
            "จาก SMA 20 และส่วนเบี่ยงเบนมาตรฐาน กับ Wilder RSI 4 แล้วจัดกลุ่มตามระดับของทั้งสองตัวชี้วัด"
        ),
        (
            "3. ฝึก multinomial logistic regression จากผลขึ้น ลง และเสมอในช่วงก่อนเริ่มทดสอบ "
            "จากนั้นเรียนแบบออนไลน์เมื่อราคาหมดอายุทราบแล้ว เริ่มจัดอันดับเมื่อมีข้อมูลครบห้าคู่และเรียนอย่างน้อย 1,000 ตัวอย่าง "
            "[การประเมินข้อมูลตามลำดับเวลา](https://scikit-learn.org/stable/modules/generated/sklearn.model_selection.TimeSeriesSplit.html)"
            if ml
            else "3. ประเมินโอกาสจบขึ้นและลงในแท่งถัดไปจากผลที่รู้แล้วของคู่และกลุ่มเดียวกัน "
            "ปรับค่าประมาณเข้าหาสถิติรวมเมื่อข้อมูลน้อย เริ่มจัดอันดับเมื่อมีผลสังเกตอย่างน้อย 100 ตัวอย่างและมีข้อมูลครบห้าคู่"
        ),
        (
            "4. เลือก CALL หรือ PUT ที่ได้คะแนนสูงกว่าของแต่ละคู่ แล้วเลือกคู่คะแนนสูงสุดเพียงหนึ่งคู่ "
            "ถ้าคะแนนเท่ากันใช้ลำดับคู่ด้านล่าง เข้าที่ต้นแท่งถัดไปและหมดอายุที่ปิดแท่งเดียวกัน 60 วินาทีหลังจุดเข้า"
        ),
        (
            "5. โหมดทุกแท่งเริ่มจัดอันดับจากแท่งเวลา 09:30 ET เตรียมคะแนนจากช่วงก่อนเปิดตลาดเมื่อหลักฐานยังไม่ครบ "
            "เข้าตามอันดับหนึ่งรวมช่วงข่าวโดยเปิดครั้งละ 1 ไม้ ราคาเสมอคืนเงินลง"
            if every_bar
            else "5. ข้ามนาทีที่ช่วงถือทับ ±10 นาทีรอบข่าวในชุดข้อมูล ให้ไม้ก่อนหน้าจบก่อนเริ่มไม้ถัดไป "
            "ราคาเสมอคืน stake ไม้แรก $1 ไม้แก้คำนวณจากยอดแพ้สะสมและ payout"
        ),
        "",
        (
            "ราคา OHLC ประมาณราคาเข้าและหมดอายุที่ขอบนาที แบบจำลองถือว่าเข้าได้ตรงเวลา "
            "คะแนนใช้เฉพาะผลในอดีตที่หมดอายุก่อนหรือ ณ เวลาจัดอันดับ [กลไกสัญญา 1 นาทีของ IQ Option](https://blog.iqoption.com/en/how-to-trade-binary-options-an-a-z-guide-from-iq-option/)"
        ),
        "",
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
    if reports and reports[0].request.focus is not None:
        lines = [
            "# EUR/USD · 1-minute Focus backtest",
            "",
            "ทดสอบ EUR/USD แบบ non-OTC ในช่วงเปิดตลาดสหรัฐฯ จากแท่งที่ปิดแล้วและสัญญาจำลอง 60 วินาที ใช้เงินลง $1 คงที่",
            "",
        ]
    elif reports and reports[0].request.watch:
        lines = _watch_rules(reports)
        if len(reports) > 1:
            lines += [
                "| เวลา New York | ทุนตั้งต้น | ไม้ที่ทราบผล | กำไรสุทธิ | ทุนคงเหลือ |",
                "| --- | ---: | ---: | ---: | ---: |",
            ]
            for case in reports:
                totals = case.metrics()
                funds = case.request.starting_funds
                lines.append(
                    f"| 09:30–{9 + case.request.session_hours}:30 | ${funds:,.2f} | {totals.trades:,} "
                    f"| {totals.net:+,.2f} USD | ${funds + totals.net:,.2f} |"
                )
            lines.append("")
    for index, report in enumerate(reports, 1):
        request = report.request
        session_days = sorted({row.day for row in report.coverage})
        holdout = session_days[len(session_days) * 7 // 10]
        metrics = report.metrics()
        breakeven = 100 / (Decimal(1) + request.payout / 100)
        proxy_count = sum(row.proxy and row.pnl is not None for row in report.decisions)
        currency = "USD" if request.martingale or request.focus is not None else "R"
        sizing = request.focus or ("Martingale" if request.martingale else "Fixed stake")
        extra = "ไม้ใหญ่สุด (USD)" if request.martingale else f"Payout −5 จุด ({currency})**"
        lines += [
            f"## รอบ {index} · {sizing} · {request.session_hours} ชั่วโมง · {request.start} ถึง {request.end} ET",
            "",
            f"- คู่เงินที่เฝ้าและลำดับเมื่อคะแนนเท่ากัน **{' → '.join(request.symbols)}**"
            if request.watch
            else f"- ลำดับเลือกเมื่อสัญญาณชนกัน **{' → '.join(request.symbols)}**",
            f"- สมมติ payout คงที่ **{request.payout}%** จุดคุ้มทุน **{breakeven:.2f}%** ของไม้ที่มีผลแพ้หรือชนะ",
            (
                f"- ประเมิน {len(session_days)} วันตามปฏิทิน FX วันธรรมดา "
                f"วันสุดท้ายที่จบรอบ {session_days[-1]} และมี {len(report.unfinished)} วันที่ session ยังไม่จบ"
            ),
            f"- ไม้ที่อิงราคา OHLC **{proxy_count}/{metrics.trades}** และ unresolved **{metrics.unresolved}**",
            "- โหมดทุกแท่งรวมช่วงข่าวในการจำลอง"
            if request.every_bar
            else f"- ปฏิทินข่าวย้อนหลัง {'มีในชุดข้อมูล' if report.news_available else 'ไม่ครบ ให้ตีความผลตามเหตุการณ์ที่แนบมา'}",
        ]
        if request.martingale:
            lines += _martingale_notes(report, metrics)
        elif request.focus is not None:
            lines.append("- ใช้ $1 คงที่ต่อไม้ เปิดพร้อมกันสูงสุด 1 ไม้ ข้ามช่วง ±10 นาทีรอบข่าวที่อยู่ในชุดข้อมูล")
        else:
            lines += [
                (
                    f"- ใช้ 1R คงที่ เริ่ม {request.starting_funds:g}R เปิดครั้งละ 1 ไม้ ไม่เกิน 3 ไม้ต่อวัน "
                    "พักคู่เดิม 15 นาที หยุดเมื่อแพ้ติดกัน 2 ไม้หรือถ้าแพ้ไม้ใหม่แล้วสุทธิจะต่ำกว่า −2R"
                )
            ]
        if request.watch or request.uses_ml:
            ranked = Counter(row.ranked_outcome for row in report.decisions)
            resolved = ranked["WIN"] + ranked["LOSS"]
            rate = f"{ranked['WIN'] / resolved:.2%}" if resolved else "—"
            lines.append(
                f"- คุณภาพการจัดอันดับทุกนาทีที่ประเมินได้ รวมช่วงที่พอร์ตหยุดซื้อขาย "
                f"ชนะ {ranked['WIN']:,} แพ้ {ranked['LOSS']:,} เสมอ {ranked['DRAW']:,} "
                f"ไม่ทราบผล {ranked['UNKNOWN']:,} อัตราชนะเมื่อไม่นับเสมอ **{rate}**"
            )
            if request.uses_ml:
                lines.append(
                    f"- โมเดลเรียนก่อนเริ่มทดสอบ **{report.ml_seed_labels:,} ตัวอย่าง** "
                    f"จาก **{report.ml_seed_sessions} รอบ** แล้วอัปเดตต่อเมื่อผลของแต่ละนาทีทราบแล้ว"
                )
                predictions = [
                    (row.ranking[0].probability, row.ranked_outcome == "WIN")
                    for row in report.decisions
                    if row.ranking and row.ranked_outcome != "UNKNOWN"
                ]
                if predictions:
                    average = sum(score for score, _ in predictions) / len(predictions)
                    observed = sum(win for _, win in predictions) / len(predictions)
                    brier = sum((score - win) ** 2 for score, win in predictions) / len(predictions)
                    lines.append(
                        f"- คะแนนชนะเฉลี่ยของอันดับหนึ่ง **{average:.2%}** อัตราชนะที่สังเกตรวมผลเสมอในตัวหาร "
                        f"**{observed:.2%}** และ Brier score **{brier:.4f}** "
                        "[นิยาม Brier score](https://scikit-learn.org/stable/modules/generated/sklearn.metrics.brier_score_loss.html)"
                    )
            floor = request.minimum_win_percent or (
                Decimal(55) if request.focus and request.uses_ml else Decimal(0)
            )
            if floor:
                rejected = metrics.skips["SCORE_BELOW_MIN"]
                qualified = Counter(
                    row.ranked_outcome for row in report.decisions if row.code != "SCORE_BELOW_MIN"
                )
                rated = qualified["WIN"] + qualified["LOSS"]
                qualified_rate = f"{qualified['WIN'] / rated:.2%}" if rated else "—"
                lines.append(
                    f"- เข้าพิจารณาเมื่อคะแนน **≥ {floor:g}%** "
                    f"ผ่านเกณฑ์ **{metrics.signals - rejected:,} จาก {metrics.signals:,} นาที** "
                    f"อัตราชนะของกลุ่มที่ผ่านเกณฑ์โดยไม่นับเสมอ **{qualified_rate}** ก่อนกรองข่าวและทุน"
                )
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
            "อัตราชนะ* หารด้วยจำนวนชนะและแพ้ กำไรต่อไม้รวมไม้เสมอ และผลของแต่ละคู่เป็นส่วนแบ่งจากพอร์ตที่ใช้ยอดทบร่วมกัน"
            if request.watch
            else "อัตราชนะ* หารด้วยจำนวนชนะและแพ้ ส่วนกำไรต่อไม้รวมไม้เสมอ"
            if request.martingale
            else (
                f"อัตราชนะ* หารด้วยจำนวนชนะและแพ้ ส่วน {currency}/ไม้รวมไม้เสมอ "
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
            ready = sum(row.ready for row in daily) / sum(
                row.expected - (not request.includes_opening_minute) for row in daily
            )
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
    usd = martingale or any(report.request.focus is not None for report in reports)
    watch = any(report.request.watch or report.request.uses_ml for report in reports)
    ranking_label = (
        "five_pair_ranking"
        if any(report.request.watch for report in reports)
        else "candidate_ranking"
    )
    sizing_headers = (
        (
            "stake_usd",
            "recovery_debt_usd",
            "balance_before_usd",
            "recovery_step",
            "recovery_limit_hit",
        )
        if martingale
        else ()
    )
    watch_headers = ("estimated_win_probability", "ranked_outcome", ranking_label) if watch else ()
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
                "net_usd" if usd else "net_r",
                "price_evidence",
                *sizing_headers,
                *watch_headers,
            )
        )
        for run, report in enumerate(reports, 1):
            for row in sorted(report.decisions, key=lambda row: row.at):
                sizing = (
                    (
                        row.stake,
                        row.recovery_debt,
                        row.funds_before,
                        row.recovery_step,
                        row.recovery_limit_hit,
                    )
                    if martingale
                    else ()
                )
                scores = ()
                if watch:
                    ranking = " | ".join(
                        f"{item.symbol} {item.direction} {item.probability:.4f}"
                        for item in row.ranking
                    )
                    probability = f"{row.ranking[0].probability:.6f}" if row.ranking else ""
                    scores = (probability, row.ranked_outcome, ranking)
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
                        *scores,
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
