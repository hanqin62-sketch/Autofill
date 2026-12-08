import sqlite3
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Event

from PySide6.QtCore import QThread, Signal
from playwright.sync_api import Page

from core.attempts import Attempt, HISTORY_DB
from core.browser import BrowserError, opened_page
from core.form_detector import inspect_form, validate_custom_key
from core.form_mapping import load_mapping
from core.profiles import Profile
from core.submitter import scheduled_submit


@dataclass(frozen=True, repr=False)
class Task:
    url: str
    target: datetime
    profile: Profile | None
    auto_fill: bool
    auto_submit: bool
    mapping: Path | None


class Cancelled(Exception):
    pass


class TaskThread(QThread):
    status = Signal(str, str)
    page_status = Signal(str)
    fields_status = Signal(str)
    action = Signal(str)
    questions = Signal(list)

    def __init__(self, task: Task, *, history: Path = HISTORY_DB, headless: bool = False):
        super().__init__()
        self.task = task
        self.history = history
        self.headless = headless
        self.paused = Event()
        self.cancelled = Event()
        self.confirmed = Event()

    def run(self):
        attempt = None
        try:
            task = self.task
            overrides = {}
            if task.profile is not None:
                attempt = Attempt(task.target, self.history, self.status.emit)
                overrides = load_mapping(task.mapping, task.url) if task.mapping else {}
                self.status.emit("等待开始", f"任务 {attempt.id}")
            self.page_status.emit("正在加载")
            with opened_page(task.url, headless=self.headless, on_server_date=self.server_date) as page:
                self.page_status.emit("加载完成")
                self.run_task(page, attempt, overrides)
        except Cancelled:
            self.finish_error(attempt, "已停止", "用户停止任务。")
        except (ValueError, BrowserError) as exc:
            self.finish_error(attempt, "任务中止", str(exc))
        except (OSError, sqlite3.Error):
            self.finish_error(attempt, "任务中止", "无法访问本地配置或任务数据库。")
        except Exception as exc:
            self.finish_error(attempt, "任务中止", f"运行异常（{type(exc).__name__}）。")
        finally:
            self.action.emit("")
            self.page_status.emit("浏览器会话已结束")

    def finish_error(self, attempt, state, reason):
        if attempt is not None:
            try:
                if attempt.reserved:
                    state = "结果待核对"
                attempt.record(state, reason)
                return
            except sqlite3.Error:
                reason += " 任务记录写入失败，请核对网站记录。"
        self.status.emit(state, reason)

    def server_date(self, value):
        try:
            date = parsedate_to_datetime(value).isoformat()
        except (ValueError, TypeError, OverflowError):
            date = "不可用"
        self.status.emit("网页响应", f"HTTP Date {date}")

    def run_task(self, page: Page, attempt: Attempt, overrides):
        def checkpoint():
            waited = False
            while True:
                if self.cancelled.is_set():
                    raise Cancelled
                if page.is_closed():
                    raise BrowserError("浏览器页面已关闭。")
                if not self.paused.is_set():
                    return waited
                waited = True
                page.wait_for_timeout(100)

        def await_action(kind, detail):
            self.confirmed.clear()
            notify = attempt.record if attempt else self.status.emit
            notify("等待手动提交" if kind == "submit" else "需要人工操作", detail)
            self.action.emit(kind)
            try:
                while True:
                    checkpoint()
                    if self.confirmed.is_set():
                        return
                    page.wait_for_timeout(100)
            finally:
                self.action.emit("")

        def inspected(snapshot):
            self.fields_status.emit(f"匹配 {len(snapshot.mapping)} 个字段 · "
                                    f"{len(snapshot.buttons)} 个提交按钮候选")

        task = self.task
        if task.profile is None:
            checkpoint()
            snapshot = inspect_form(page, {})
            barrier = snapshot.barrier
            if barrier and not snapshot.fields and "登录" in barrier:
                await_action("human", barrier)
                snapshot = inspect_form(page, {})
            checkpoint()
            questions = []
            for i, field in enumerate(snapshot.fields):
                if i in snapshot.mapping.values() or not field.label:
                    continue
                try:
                    validate_custom_key(field.label)
                except ValueError:
                    continue
                questions.append(field.label)
            self.questions.emit(questions)
            self.fields_status.emit(f"发现 {len(snapshot.fields)} 个输入控件")
            self.status.emit("读取完成", snapshot.barrier or "")
            return
        scheduled_submit(
            page, task.url, task.target, task.profile, overrides, attempt,
            human=lambda reason: await_action(
                "human", f"{reason}。完成后回到打开原报名表单的 Edge 标签页，再点击「人工步骤已完成」。"
            ),
            checkpoint=checkpoint, auto_fill=task.auto_fill, inspected=inspected,
            manual_submit=None if task.auto_submit else lambda: await_action(
                "submit", "到达目标时间，请核对浏览器中的信息，再点击「手动提交」。"
            ),
        )
