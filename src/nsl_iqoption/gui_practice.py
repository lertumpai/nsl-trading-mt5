"""Practice round limits, review, decisions and links to broker order evidence."""

from decimal import Decimal

from PySide6.QtCore import (
    QIODevice,
    QItemSelectionModel,
    QSaveFile,
    QSignalBlocker,
    Qt,
    Signal,
    Slot,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QPlainTextEdit,
    QSpinBox,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .gui_state import DesktopSnapshot
from .gui_widgets import button, card, label, local_time, table
from .practice import PracticeLimits, PracticeReview


class PracticePage(QWidget):
    orders_requested = Signal(str)

    def __init__(self, worker):
        super().__init__()
        self.worker = worker
        self.snapshot = DesktopSnapshot()
        self.plans = None
        self.pending = ""
        self._target_rows = ()
        self._events = ()
        self.review_dialog = None
        layout = QVBoxLayout(self)
        frame, controls = card()
        row = QHBoxLayout()
        limits = QFormLayout()
        self.limits_panel = QWidget()
        self.limits_panel.setLayout(limits)
        defaults = PracticeLimits()
        self.minutes = self._integer(defaults.minutes)
        self.max_orders = self._integer(defaults.max_orders)
        self.max_open = self._integer(defaults.max_open)
        self.stake_budget = self._money(defaults.stake_budget)
        self.max_exposure = self._money(defaults.max_exposure)
        self.daily_loss = self._money(defaults.daily_loss)
        self._edited_limits = set()
        for field in (self.stake_budget, self.max_exposure, self.daily_loss):
            field.valueChanged.connect(lambda _value, field=field: self._edited_limits.add(field))
        self.one_per_market = QCheckBox("One submission per pair")
        for title, widget in (
            ("Round duration (min)", self.minutes),
            ("Max submissions", self.max_orders),
            ("Total round stake", self.stake_budget),
            ("Max open orders", self.max_open),
            ("Max open stake", self.max_exposure),
            ("Daily loss limit", self.daily_loss),
        ):
            limits.addRow(title, widget)
        limits.addRow(self.one_per_market)
        self.targets = table(["PLAN", "MARKET", "STATUS"])
        self.targets.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.targets.setMinimumHeight(135)
        self.targets.itemSelectionChanged.connect(self._controls)
        row.addWidget(self.targets, 3)
        row.addWidget(self.limits_panel, 2)
        self.limits_panel.hide()
        controls.addLayout(row)
        actions = QHBoxLayout()
        self.review_button = button("Review & Start Practice", primary=True)
        self.resume_button = button("Review & Resume")
        self.pause_button = button("Pause round")
        self.stop_button = button("Stop Auto")
        expand_limits = button("Round limits")
        expand_limits.setCheckable(True)
        expand_limits.toggled.connect(self.limits_panel.setVisible)
        self.plan_pause_button = button("Pause selected plan")
        self.orders_button = button("Open Orders")
        self.report_button = button("Export report…")
        self.review_button.clicked.connect(lambda: self._request_review(False))
        self.resume_button.clicked.connect(lambda: self._request_review(True))
        self.pause_button.clicked.connect(lambda: self.worker.request("practice_pause"))
        self.stop_button.clicked.connect(lambda: self.worker.request("practice_stop"))
        self.plan_pause_button.clicked.connect(self._toggle_plan)
        self.orders_button.clicked.connect(self._open_orders)
        self.report_button.clicked.connect(self._request_report)
        for widget in (
            self.review_button,
            self.resume_button,
            self.pause_button,
            self.stop_button,
            self.plan_pause_button,
            self.orders_button,
            self.report_button,
            expand_limits,
        ):
            actions.addWidget(widget)
        actions.addStretch()
        controls.addLayout(actions)
        self.status = label("", "muted", wrap=True)
        self.feedback = label("", "muted", wrap=True)
        controls.addWidget(self.status)
        controls.addWidget(self.feedback)
        layout.addWidget(frame)
        self.decisions = table(["TIME", "PAIR", "DECISION", "REASON"])
        self.decisions.itemDoubleClicked.connect(lambda _: self._open_orders())
        layout.addWidget(self.decisions, 1)
        worker.completed.connect(self._completed)
        self._controls()

    @staticmethod
    def _integer(value):
        field = QSpinBox()
        field.setRange(1, 100)
        field.setValue(value)
        return field

    @staticmethod
    def _money(value):
        field = QDoubleSpinBox()
        field.setDecimals(4)
        field.setRange(0.0001, 1000000)
        field.setValue(float(value))
        return field

    def set_plans(self, view):
        self.plans = view
        self._render_targets()

    def select_plan(self, plan_id: str) -> None:
        for row in range(self.targets.rowCount()):
            item = self.targets.item(row, 0)
            if (
                item.data(Qt.ItemDataRole.UserRole) == plan_id
                and item.flags() & Qt.ItemFlag.ItemIsSelectable
            ):
                self.targets.selectRow(row)
                break

    def set_snapshot(self, snapshot: DesktopSnapshot) -> None:
        self.snapshot = snapshot
        view = snapshot.practice
        if view.round_id:
            self.status.setText(
                f"{view.status} · Practice balance {view.balance_id} · Round {view.round_id}\n"
                f"{view.sent}/{view.max_orders} submitted · {view.pending} pending ({view.unknown} UNKNOWN)"
                f" · {view.settled_pairs} pair(s) settled · {view.remaining_seconds}s remaining"
                f" · stake left {view.remaining_stake:f} {view.currency}"
                f" · recorded net P/L {view.net_pnl:+f} {view.currency}"
                + (f"\n{view.reason}" if view.reason else "")
            )
        else:
            self.status.setText("Select one or more plans to run on Practice.")
        if view.events != self._events:
            self._events = view.events
            self.decisions.setRowCount(len(view.events))
            for row, (at, symbol, signal_id, code, reason) in enumerate(view.events):
                for col, value in enumerate((local_time(at), symbol, code, reason)):
                    cell = QTableWidgetItem(value)
                    cell.setToolTip(f"{reason}\nSignal {signal_id}")
                    self.decisions.setItem(row, col, cell)
        self._render_targets()

    def _selected(self):
        return tuple(
            self.targets.item(index.row(), 0).data(Qt.ItemDataRole.UserRole)
            for index in sorted(
                self.targets.selectionModel().selectedRows(), key=lambda index: index.row()
            )
        )

    def _render_targets(self) -> None:
        rows = []
        view = self.snapshot.practice
        armed = {target[0]: target for target in view.targets}
        for plan in self.plans.plans if self.plans else ():
            settings = plan.settings
            matches = [
                market
                for market in self.snapshot.symbols
                if market.product is settings.product
                and market.symbol.casefold() == settings.symbol.casefold()
            ]
            market = next((item for item in matches if item.active_id == settings.active_id), None)
            if market is None and len(matches) == 1:
                market = matches[0]
            eligible = market is not None
            evidence = "Available for review" if eligible else "Unavailable in current catalog"
            if view.running and plan.plan_id in armed:
                evidence = (
                    "Paused" if plan.plan_id in view.paused_plans else "Armed · waiting for signal"
                )
                eligible = True
            rows.append(
                (
                    plan.plan_id,
                    f"{plan.name} v{plan.version}",
                    f"{settings.symbol} · {settings.product.title()}",
                    evidence,
                    eligible,
                    armed.get(plan.plan_id),
                )
            )
        if tuple(rows) != self._target_rows:
            selected = set(self._selected())
            self._target_rows = tuple(rows)
            with QSignalBlocker(self.targets):
                self.targets.setRowCount(len(rows))
                for row, (plan_id, name, market, evidence, eligible, target) in enumerate(rows):
                    for col, value in enumerate((name, market, evidence)):
                        cell = QTableWidgetItem(value)
                        cell.setData(Qt.ItemDataRole.UserRole, plan_id)
                        if target:
                            cell.setToolTip(f"Reviewed plan v{target[1]}\nPractice {view.round_id}")
                        if not eligible:
                            cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsSelectable)
                        self.targets.setItem(row, col, cell)
                    if eligible and plan_id in selected:
                        self.targets.selectionModel().select(
                            self.targets.model().index(row, 0),
                            QItemSelectionModel.SelectionFlag.Select
                            | QItemSelectionModel.SelectionFlag.Rows,
                        )
        self._controls()

    def _controls(self) -> None:
        balance = self.snapshot.selected_balance()
        view = self.snapshot.practice
        ready = (
            self.snapshot.now() is not None and balance is not None and balance.mode == "practice"
        )
        can_review = (
            ready and not self.snapshot.catalog_stale and not view.running and not self.pending
        )
        self._suggest_round_limits()
        self.review_button.setEnabled(bool(can_review and self._selected()))
        self.resume_button.setEnabled(
            bool(can_review and view.status == "Paused" and view.remaining_seconds)
        )
        self.pause_button.setEnabled(view.running)
        self.stop_button.setEnabled(
            view.running or bool(view.status == "Paused" and view.remaining_seconds)
        )
        self.report_button.setEnabled(bool(view.round_id and not self.pending))
        target = self._selected_round_plan()
        self.plan_pause_button.setText(
            "Resume selected plan" if target in view.paused_plans else "Pause selected plan"
        )
        self.plan_pause_button.setEnabled(bool(view.running and target and not self.pending))
        self.review_button.setToolTip(
            "Connect and select a Practice balance."
            if not ready
            else "Refresh Markets."
            if self.snapshot.catalog_stale
            else "Select one or more eligible plans. Use Shift or Command/Ctrl to select multiple."
        )

    def _suggest_round_limits(self) -> None:
        if self.plans is None:
            return
        selected = set(self._selected())
        stake = sum(
            (p.settings.risk.stake for p in self.plans.plans if p.plan_id in selected), Decimal(0)
        )
        defaults = PracticeLimits()
        for field, base in (
            (self.stake_budget, defaults.stake_budget),
            (self.max_exposure, defaults.max_exposure),
            (self.daily_loss, defaults.daily_loss),
        ):
            if field not in self._edited_limits:
                with QSignalBlocker(field):
                    field.setValue(float(max(base, stake)))

    def _selected_round_plan(self) -> str | None:
        selected = self._selected()
        approved = {target[0] for target in self.snapshot.practice.targets}
        return selected[0] if len(selected) == 1 and selected[0] in approved else None

    def _toggle_plan(self) -> None:
        plan_id = self._selected_round_plan()
        if plan_id:
            operation = (
                "practice_plan_resume"
                if plan_id in self.snapshot.practice.paused_plans
                else "practice_plan_pause"
            )
            self._request(operation, plan_id=plan_id)

    def _request_review(self, resume: bool) -> None:
        limits = PracticeLimits(
            self.minutes.value(),
            self.max_orders.value(),
            Decimal(str(self.stake_budget.value())),
            self.max_open.value(),
            Decimal(str(self.max_exposure.value())),
            Decimal(str(self.daily_loss.value())),
            self.one_per_market.isChecked(),
        )
        self._request("practice_review", plan_ids=self._selected(), limits=limits, resume=resume)

    def _request(self, operation, **payload):
        if self.worker.request(operation, **payload):
            self.pending = operation
            self.feedback.clear()
            self._controls()
        else:
            self.feedback.setText("The desktop worker is unavailable.")

    def _open_orders(self) -> None:
        row = self.decisions.currentRow()
        signal_id = self._events[row][2] if 0 <= row < len(self._events) else ""
        self.orders_requested.emit(signal_id)

    def _request_report(self) -> None:
        self._request("practice_report", round_id=self.snapshot.practice.round_id)

    def _save_report(self, content: str) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Practice report", "practice-report.md", "Markdown (*.md)"
        )
        if not path:
            return
        target = QSaveFile(path)
        payload = content.encode("utf-8")
        if (
            target.open(QIODevice.OpenModeFlag.WriteOnly)
            and target.write(payload) == len(payload)
            and target.commit()
        ):
            self.feedback.setText("Practice report exported.")
        else:
            self.feedback.setText("Could not save the Practice report.")

    @Slot(str, object, object)
    def _completed(self, operation, value, error):
        if not operation.startswith("practice_"):
            return
        if self.pending == operation:
            self.pending = ""
        self._controls()
        if error:
            self.feedback.setText(f"{error[1]} ({error[0]})")
        elif isinstance(value, PracticeReview):
            self._show_review(value)
        elif operation == "practice_start":
            self.feedback.setText(f"Practice round {value} started.")
        elif operation == "practice_report" and isinstance(value, str):
            self._save_report(value)

    def _show_review(self, review: PracticeReview) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("Review Practice Auto")
        dialog.resize(690, 480)
        layout = QVBoxLayout(dialog)
        detail = QPlainTextEdit()
        detail.setReadOnly(True)
        limits = review.limits
        lines = [
            f"Account {review.user_id} · PRACTICE balance {review.balance_id} · {review.currency}",
            f"{'Resume' if review.resume_round_id else 'Start'} · {limits.minutes} min · {limits.max_orders} submissions",
            f"Total stake {limits.stake_budget} · Max open {limits.max_open} · Max exposure {limits.max_exposure} · Daily loss {limits.daily_loss}",
            "Per-pair submissions · one"
            if limits.one_per_market
            else "Per-pair submissions · shared round limit",
            "",
        ]
        for target in review.targets:
            plan = target.plan
            settings = plan.settings
            risk = settings.risk
            lines.extend(
                (
                    f"{plan.name} v{plan.version} · {settings.strategy} · {settings.symbol} / {settings.product.title()}",
                    f"Stake {risk.stake} · Candle {settings.timeframe}s · Expiry {settings.expiry_minutes}m · Minimum payout {risk.minimum_payout}%",
                    f"Plan limits: {risk.max_open} open · exposure {risk.max_exposure} · daily loss {risk.daily_loss} · cooldown {risk.cooldown_seconds}s",
                    "",
                )
            )
        detail.setPlainText("\n".join(lines))
        layout.addWidget(detail, 1)
        consent = QCheckBox("My account allows automation. I approve these Practice limits.")
        layout.addWidget(consent)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        confirm = buttons.button(QDialogButtonBox.StandardButton.Ok)
        confirm.setText("Confirm Practice Auto")
        confirm.setEnabled(False)
        consent.toggled.connect(confirm.setEnabled)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        self.review_dialog = dialog
        dialog.accepted.connect(lambda: self._request("practice_start", token=review.token))
        dialog.rejected.connect(
            lambda: self.worker.request("practice_review_cancel", token=review.token)
        )
        dialog.finished.connect(lambda _: self._review_finished())
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.open()

    def _review_finished(self) -> None:
        self.review_dialog = None
