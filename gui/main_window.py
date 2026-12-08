import sqlite3
import re
import signal
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QDateTime, QTime, QTimer, Qt, Slot
from PySide6.QtGui import QColor, QCloseEvent, QPalette
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDateTimeEdit, QFileDialog, QFormLayout,
    QFrame, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMainWindow,
    QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QVBoxLayout, QWidget,
    QTableWidget, QTableWidgetItem, QHeaderView,
)

from core.browser import BrowserError, validate_url
from core.form_detector import FIELD_NAMES, question_name, question_names
from core.profiles import Profile, ProfileStore, phone_length_hint
from core.qr import read_qr_url
from core.scheduler import target_time
from gui.worker import Task, TaskThread


STYLE = """
QMainWindow, QScrollArea, QWidget#body { background: white; }
QWidget { font-family: "Microsoft YaHei UI"; font-size: 14px; }
QLabel#title { font-size: 26px; font-weight: 700; }
QGroupBox { background: white; border: 1px solid #cfd8d6; border-radius: 8px;
            margin-top: 12px; padding: 15px 10px 7px; font-weight: 600; }
QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 6px; }
QLineEdit, QComboBox, QDateTimeEdit, QPlainTextEdit {
    background: white; border: 1px solid #b8c5c3; border-radius: 4px; padding: 5px;
}
QLineEdit:focus, QComboBox:focus, QDateTimeEdit:focus, QPlainTextEdit:focus { border-color: #287365; }
QLineEdit:disabled, QComboBox:disabled, QDateTimeEdit:disabled { background: #f5f7f7; }
QLabel#phone_hint { color: #74440d; }
QTableWidget { background: white; border: 1px solid #cfd8d6; gridline-color: #dce3e1; }
QTableWidget QHeaderView::section {
    background: #f2f6f5; color: #233532; border: none;
    border-right: 1px solid #dce3e1; border-bottom: 1px solid #dce3e1;
    padding: 4px 6px;
}
QPushButton { background: white; border: 1px solid #abbdb9; border-radius: 5px; padding: 6px 12px; }
QPushButton:hover { background: #edf6f3; }
QPushButton#start { background: #e1f3ed; color: #125548; border-color: #539382; font-weight: 700; }
QPushButton#start:hover { background: #d1ebe2; }
QPushButton:disabled, QPushButton#start:disabled { background: #f3f5f5; color: #5c6a67; border-color: #d8dfdd; }
"""


def apply_light_theme(app: QApplication) -> None:
    app.styleHints().setColorScheme(Qt.ColorScheme.Light)
    app.setStyle("Fusion")
    palette = app.style().standardPalette()
    role = QPalette.ColorRole
    colors = {
        role.Window: "#ffffff",
        role.Base: "#ffffff",
        role.AlternateBase: "#f2f6f5",
        role.Button: "#ffffff",
        role.WindowText: "#233532",
        role.Text: "#233532",
        role.ButtonText: "#233532",
        role.PlaceholderText: "#526662",
        role.Highlight: "#d6ece5",
        role.HighlightedText: "#163c32",
        role.ToolTipBase: "#ffffff",
        role.ToolTipText: "#233532",
    }
    for color_role, value in colors.items():
        palette.setColor(color_role, QColor(value))
    for color_role in (role.WindowText, role.Text, role.ButtonText, role.PlaceholderText):
        palette.setColor(QPalette.ColorGroup.Disabled, color_role, QColor("#5c6a67"))
    app.setPalette(palette)


def split_names(text: str) -> list[str]:
    return list(dict.fromkeys(s.strip() for s in re.split("[，,、]", text) if s.strip()))


class MainWindow(QMainWindow):
    def __init__(self, store=None, worker_factory=TaskThread):
        super().__init__()
        self.store = store if store is not None else ProfileStore()
        self.worker_factory = worker_factory
        self.worker = None
        self.pending_action = ""
        self.phase = "空闲"
        self.closing = False
        self.setWindowTitle("网页表单助手")
        self.resize(940, 720)
        self.setStyleSheet(STYLE)
        body = QWidget(objectName="body")
        layout = QVBoxLayout(body)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        layout.addWidget(QLabel("网页表单助手", objectName="title"))
        columns = QHBoxLayout()
        self.personal = self.profile_box()
        self.settings = self.task_box()
        columns.addWidget(self.personal, 2)
        columns.addWidget(self.settings, 3)
        layout.addLayout(columns)
        self.start = QPushButton("开始任务", objectName="start")
        self.pause = QPushButton("暂停")
        self.stop = QPushButton("停止")
        self.submit = QPushButton("手动提交")
        self.resume_page = QPushButton("人工步骤已完成")
        controls = QHBoxLayout()
        for button, slot in [(self.start, self.start_task), (self.pause, self.toggle_pause),
                             (self.stop, self.stop_task), (self.submit, self.confirm),
                             (self.resume_page, self.confirm)]:
            controls.addWidget(button)
            button.clicked.connect(slot)
        controls.addStretch()
        layout.addLayout(controls)
        group = QGroupBox("运行状态")
        grid = QGridLayout(group)
        self.state, self.page, self.fields, self.result = [QLabel("—") for _ in range(4)]
        for i, (label, value) in enumerate([("任务", self.state), ("网页", self.page),
                                            ("表单识别", self.fields), ("提交", self.result)]):
            grid.addWidget(QLabel(label), i // 2, (i % 2) * 2)
            grid.addWidget(value, i // 2, (i % 2) * 2 + 1)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        self.state.setText("空闲")
        layout.addWidget(group)
        layout.addWidget(QLabel("运行日志"))
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(500)
        self.log.setMinimumHeight(105)
        layout.addWidget(self.log, 1)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setWidget(body)
        self.setCentralWidget(scroll)
        self.update_controls()
        try:
            self.alias.addItems(self.store.names())
            self.load_profile()
        except (OSError, sqlite3.Error, ValueError):
            self.note("个人方案读取失败，请检查本地配置。")

    def profile_box(self):
        box = QGroupBox("个人信息")
        form = QFormLayout(box)
        self.alias = QComboBox()
        self.alias.setEditable(True)
        self.alias.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.alias.setPlaceholderText("方案名称")
        self.name, self.phone, self.student = QLineEdit(), QLineEdit(), QLineEdit()
        form.addRow("方案", self.alias)
        self.builtin_names = {}
        for key, widget in [("name", self.name), ("phone", self.phone), ("student_id", self.student)]:
            widget.setPlaceholderText("按需填写")
            row = QHBoxLayout()
            row.addWidget(widget, 3)
            names = QLineEdit()
            names.setPlaceholderText("其他叫法")
            names.setToolTip("可选，多个题目名用逗号分隔")
            row.addWidget(names, 2)
            self.builtin_names[key] = names
            form.addRow(FIELD_NAMES[key], row)
            if key == "phone":
                self.phone_hint = QLabel(objectName="phone_hint")
                self.phone_hint.setWordWrap(True)
                self.phone_hint.hide()
                self.phone.textChanged.connect(self.update_phone_hint)
                form.addRow("", self.phone_hint)
        self.extra = QTableWidget(0, 3)
        self.extra.setHorizontalHeaderLabels(["表单题目", "填写内容", "其他叫法"])
        self.extra.horizontalHeaderItem(2).setToolTip("可选，多个题目名用逗号分隔")
        self.extra.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.extra.verticalHeader().hide()
        self.extra.setFixedHeight(116)
        form.addRow(self.extra)
        edits = QHBoxLayout()
        for label, slot in [("添加题目", lambda: self.add_answer()), ("删除选中题目", self.remove_answer)]:
            button = QPushButton(label)
            button.clicked.connect(slot)
            edits.addWidget(button)
        form.addRow(edits)
        actions = QHBoxLayout()
        for label, slot in [("新建方案", self.new_profile), ("保存信息", self.save_profile)]:
            button = QPushButton(label)
            button.clicked.connect(slot)
            actions.addWidget(button)
        form.addRow(actions)
        self.alias.currentTextChanged.connect(self.load_profile)
        return box

    def task_box(self):
        box = QGroupBox("任务配置")
        form = QFormLayout(box)
        self.url = QLineEdit()
        self.url.setPlaceholderText("输入网页地址，或从二维码图片读取")
        row = QHBoxLayout()
        row.addWidget(self.url)
        qr = QPushButton("选二维码")
        qr.clicked.connect(self.pick_qr)
        row.addWidget(qr)
        form.addRow("目标网页", row)
        read_fields = QPushButton("从网页读取题目")
        read_fields.clicked.connect(lambda: self.start_task(read_only=True))
        form.addRow("", read_fields)
        self.mapping = QLineEdit()
        self.mapping.setPlaceholderText("可选，默认自动识别字段")
        self.mapping.setToolTip("映射 JSON 保存本表单的题目与输入框定位。首次使用、题目尚未公开时可留空。")
        row = QHBoxLayout()
        row.addWidget(self.mapping)
        browse = QPushButton("浏览")
        browse.clicked.connect(self.pick_mapping)
        row.addWidget(browse)
        form.addRow("映射文件", row)
        self.timed = QCheckBox("定时（本机时间）")
        self.timed.setChecked(True)
        self.target = QDateTimeEdit(QDateTime.currentDateTime().addSecs(300))
        self.target.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.target.setCalendarPopup(True)
        self.timed.toggled.connect(self.target.setEnabled)
        form.addRow(self.timed, self.target)
        self.auto_fill = QCheckBox("自动填写")
        self.auto_fill.setChecked(True)
        self.auto_submit = QCheckBox("自动提交一次")
        row = QHBoxLayout()
        row.addWidget(self.auto_fill)
        row.addWidget(self.auto_submit)
        form.addRow("执行方式", row)
        return box

    def new_profile(self):
        self.alias.setCurrentIndex(-1)
        self.alias.setEditText("")
        for widget in (self.name, self.phone, self.student):
            widget.clear()
        self.alias.setFocus()
        self.extra.setRowCount(0)
        for edit in self.builtin_names.values():
            edit.clear()

    def add_answer(self, key="", value="", names=()):
        row = self.extra.rowCount()
        self.extra.insertRow(row)
        self.extra.setItem(row, 0, QTableWidgetItem(key))
        self.extra.setItem(row, 1, QTableWidgetItem(value))
        self.extra.setItem(row, 2, QTableWidgetItem("，".join(names)))
        self.extra.setCurrentCell(row, 0)

    def remove_answer(self):
        if self.extra.currentRow() >= 0:
            self.extra.removeRow(self.extra.currentRow())

    @Slot(list)
    def import_questions(self, questions):
        existing = set()
        for key, edit in self.builtin_names.items():
            existing.update(question_names(key, split_names(edit.text())))
        for row in range(self.extra.rowCount()):
            existing.update(question_names(self.extra.item(row, 0).text(), split_names(self.extra.item(row, 2).text())))
        count = 0
        for question in questions:
            key = question_name(question)
            if key not in existing:
                self.add_answer(question)
                existing.update(question_names(question))
                count += 1
        self.note(f"已添加 {count} 个自定义题目。请填写需要的答案。")

    def load_profile(self):
        if self.alias.findText(self.alias.currentText()) < 0:
            return
        try:
            saved = self.store.get(self.alias.currentText())
            if saved:
                self.name.setText(saved.name)
                self.phone.setText(saved.phone)
                self.student.setText(saved.student_id)
                for key, edit in self.builtin_names.items():
                    edit.setText("，".join(saved.other_names.get(key, ())))
                self.extra.setRowCount(0)
                for key, value in saved.extra.items():
                    self.add_answer(key, value, saved.other_names.get(key, ()))
        except (OSError, sqlite3.Error, ValueError):
            self.warn("无法读取所选方案。")

    def profile(self):
        extra = {}
        other_names = {k: split_names(edit.text()) for k, edit in self.builtin_names.items() if edit.text().strip()}
        for row in range(self.extra.rowCount()):
            key = self.extra.item(row, 0).text().strip()
            value = self.extra.item(row, 1).text().strip()
            if value:
                if not key or key in extra:
                    raise ValueError("请为每个答案设置不同的题目名称。")
                extra[key] = value
                if names := split_names(self.extra.item(row, 2).text()):
                    other_names[key] = names
        return Profile(self.name.text().strip(), self.phone.text().strip(), self.student.text().strip(),
                       extra, self.alias.currentText().strip(), other_names)

    def update_phone_hint(self, phone):
        hint = phone_length_hint(phone)
        self.phone_hint.setText(hint)
        self.phone_hint.setVisible(bool(hint))

    def save_profile(self):
        alias = self.alias.currentText().strip()
        try:
            self.store.save(alias, self.profile())
        except ValueError as exc:
            return self.warn(str(exc))
        except (OSError, sqlite3.Error):
            return self.warn("保存失败，请检查本地数据库。")
        if self.alias.findText(alias) < 0:
            self.alias.addItem(alias)
        self.alias.setCurrentText(alias)
        self.note("个人信息方案已保存。")

    def pick_qr(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择二维码图片", "", "图片 (*.png *.jpg *.jpeg *.webp *.bmp)",
            options=QFileDialog.Option.DontUseNativeDialog,
        )
        if path:
            try:
                self.url.setText(read_qr_url(Path(path)))
            except (BrowserError, ValueError) as exc:
                self.warn(str(exc))

    def pick_mapping(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择字段映射", "", "JSON (*.json)", options=QFileDialog.Option.DontUseNativeDialog,
        )
        if path:
            self.mapping.setText(path)

    def warn(self, message):
        QMessageBox.warning(self, "网页表单助手", message)

    def note(self, message):
        self.log.appendPlainText(QTime.currentTime().toString("HH:mm:ss") + "  " + message)

    def start_task(self, *, read_only=False):
        if self.worker:
            return
        try:
            url = self.url.text().strip()
            validate_url(url)
            target = (target_time(self.target.dateTime().toString(Qt.DateFormat.ISODate))
                      if self.timed.isChecked() and not read_only else datetime.now().astimezone())
            path = self.mapping.text().strip()
            task = Task(url, target, None if read_only else self.profile(), self.auto_fill.isChecked(),
                        self.auto_submit.isChecked(), Path(path) if path else None)
        except (BrowserError, ValueError) as exc:
            return self.warn(str(exc))
        self.worker = self.worker_factory(task)
        self.worker.page_status.connect(self.page.setText)
        self.worker.fields_status.connect(self.fields.setText)
        self.worker.questions.connect(self.import_questions)
        self.worker.status.connect(self.update_state)
        self.worker.action.connect(self.update_action)
        self.worker.finished.connect(self.done)
        self.result.setText("未提交")
        self.fields.setText("待识别")
        self.phase = "正在启动"
        self.update_controls()
        self.worker.start()

    @Slot(str, str)
    def update_state(self, state, detail):
        self.phase = state
        if state in {"正在提交", "提交成功", "提交失败", "结果待核对"}:
            self.result.setText(state)
        self.note((state + "  " + detail).rstrip())
        self.update_controls()

    @Slot(str)
    def update_action(self, kind):
        self.pending_action = kind
        self.update_controls()

    def confirm(self):
        if self.worker and self.pending_action:
            self.worker.confirmed.set()
            self.update_action("")

    def toggle_pause(self):
        if self.worker.paused.is_set():
            self.worker.paused.clear()
            self.note("继续执行。")
        else:
            self.worker.paused.set()
            self.note("已请求暂停，将在当前浏览器操作后等待。")
        self.update_controls()

    def stop_task(self):
        self.worker.cancelled.set()
        self.note("正在停止并关闭浏览器。")
        self.update_controls()

    def update_controls(self):
        running = self.worker is not None
        active = running and not self.worker.cancelled.is_set()
        paused = active and self.worker.paused.is_set()
        self.state.setText("暂停中" if paused else self.phase)
        self.personal.setEnabled(not running)
        self.settings.setEnabled(not running)
        self.start.setEnabled(not running)
        self.stop.setEnabled(active)
        self.pause.setEnabled(active and (paused or self.result.text() == "未提交"))
        self.pause.setText("继续" if paused else "暂停")
        self.submit.setEnabled(active and not paused and self.pending_action == "submit")
        self.resume_page.setEnabled(active and not paused and self.pending_action == "human")

    @Slot()
    def done(self):
        self.worker.deleteLater()
        self.worker = None
        self.update_action("")
        if self.closing:
            self.close()

    def closeEvent(self, event: QCloseEvent):
        if self.worker:
            self.closing = True
            self.stop_task()
            event.ignore()
        else:
            event.accept()


def run_gui() -> int:
    app = QApplication([])
    apply_light_theme(app)
    window = MainWindow()
    window.show()

    close_requested = False

    def request_close(_signum, _frame):
        nonlocal close_requested
        close_requested = True

    def check_close():
        if close_requested and not window.closing:
            window.close()

    previous_handler = signal.signal(signal.SIGINT, request_close)
    timer = QTimer(window)
    timer.timeout.connect(check_close)
    timer.start(150)
    try:
        return app.exec()
    finally:
        timer.stop()
        signal.signal(signal.SIGINT, previous_handler)
