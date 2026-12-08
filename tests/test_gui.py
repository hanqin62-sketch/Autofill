import os
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QDateTime
from PySide6.QtWidgets import QApplication

from core.profiles import ProfileStore
from core.form_filler import fill_form
from core.scheduler import wait_until
from gui.main_window import MainWindow
from gui.worker import TaskThread


class LocalForm(BaseHTTPRequestHandler):
    def do_GET(self):
        html = """<meta charset=utf-8><form method=post>
          <input name=student_id required><button type=submit>提交</button></form>"""
        if self.path == "/manual":
            html = html.replace("name=student_id", 'name=student_id value="00018"')
        if self.path == "/unannounced":
            if not self.server.previewed.is_set():
                html = "<meta charset=utf-8>表单尚未开放"
                self.server.previewed.set()
            else:
                html = """<meta charset=utf-8><form method=post>
                    <label>1. 请填写您的所在学院（必填）<input name=q1 required></label>
                    <label>培养方向<input name=q2 required></label>
                    <label>校园身份编号<input name=q3 required></label>
                    <label>紧急联系人电话<input name=phone placeholder="手机号"></label>
                    <button type=submit>提交</button></form>"""
        if self.path == "/different":
            html = """<meta charset=utf-8><form method=post>
              <label>学院<select name=dept required><option value="">请选择</option>
                <option value="cs">计算机学院</option></select></label>
              <input type=email name=mail placeholder="联系邮箱" required>
              <button type=submit>提交</button></form>"""
        if self.path == "/reordered":
            html = """<meta charset=utf-8><form method=post>
                <label>1. 电子邮件地址<input type=email name=mail required></label>
                <label>2. 所学专业<input name=major required></label>
                <button type=submit>提交</button></form>
                <script>
                  const form = document.querySelector('form');
                  const order = [];
                  form.addEventListener('input', e => order.push(e.target.name));
                  form.addEventListener('submit', e => {
                    if (order.join(',') !== 'mail,major') {
                      e.preventDefault();
                      document.body.append(document.createElement('p'));
                      document.querySelector('p').textContent = '提交失败';
                    }
                  });
                </script>"""
        if self.path == "/consent":
            html = html.replace("</form>", '<input type="checkbox" required></form>')
        if self.path == "/login" and not self.server.verified.is_set():
            html = """<meta charset=utf-8>请先登录<script>
                setInterval(async () => {
                    if (await (await fetch('/verified')).text() === 'yes') location.reload()
                }, 500)</script>"""
        if self.path == "/login" and self.server.verified.is_set():
            self.server.login_ready.set()
        if self.path == "/verified":
            html = "yes" if self.server.verified.is_set() else "no"
        if self.path == "/session-visible":
            self.server.login_ready.set()
        self.reply(html)

    def do_POST(self):
        self.server.receipts.append(self.rfile.read(int(self.headers["Content-Length"])))
        self.reply("<meta charset=utf-8><p>报名成功</p>")

    def reply(self, text):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(text.encode())

    def log_message(self, *args):
        pass


class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), LocalForm)
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.server.shutdown)
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.server.receipts = []
        self.server.verified = threading.Event()
        self.server.login_ready = threading.Event()
        self.server.previewed = threading.Event()
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "attempts.sqlite3"
        self.window = MainWindow(ProfileStore(Path(tmp.name) / "profiles.sqlite3"),
                                 lambda task: TaskThread(task, history=self.db, headless=True))
        self.addCleanup(self.close_window)
        self.window.show()
        self.window.alias.setEditText("本机测试")
        self.window.name.setText("测试甲")
        self.window.phone.setText("13800000000")
        self.window.student.setText("00018")
        self.window.save_profile()
        self.window.url.setText(f"http://127.0.0.1:{self.server.server_port}/form")
        self.window.timed.setChecked(False)

    def wait_for(self, predicate, timeout=30):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(0.02)
        self.fail("等待界面状态超时：" + self.window.log.toPlainText())

    def close_window(self):
        self.window.close()
        self.wait_for(lambda: self.window.worker is None)

    def test_ctrl_c_closes_desktop_without_keyboard_interrupt(self):
        script = """
import signal
import sys
from pathlib import Path
from PySide6.QtCore import QTimer
from core.profiles import ProfileStore
from gui import main_window

class TestWindow(main_window.MainWindow):
    def __init__(self):
        super().__init__(ProfileStore(Path(sys.argv[1])))
        QTimer.singleShot(60, lambda: signal.raise_signal(signal.SIGINT))

main_window.MainWindow = TestWindow
sys.exit(main_window.run_gui())
"""
        result = subprocess.run([sys.executable, "-c", script, str(self.db.parent / "signal.sqlite3")],
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertNotIn(b"KeyboardInterrupt", result.stderr)

    def test_manual_submit_pause_and_profile(self):
        w = self.window
        self.assertEqual(w.store.get("本机测试").student_id, "00018")
        w.start.click()
        self.wait_for(w.submit.isEnabled)
        w.pause.click()
        self.assertFalse(w.submit.isEnabled())
        self.assertFalse(self.server.receipts)
        w.pause.click()
        w.submit.click()
        self.wait_for(lambda: w.worker is None)
        self.assertEqual(self.server.receipts, [b"student_id=00018"])
        self.assertEqual(w.result.text(), "提交成功")
        self.assertNotIn("00018", w.log.toPlainText())
        self.assertNotIn("13800000000", w.log.toPlainText())

    def test_read_questions_then_fill_custom_only(self):
        w = self.window
        w.url.setText(w.url.text().replace("/form", "/different"))
        w.new_profile()
        w.alias.setEditText("学院报名")
        w.start_task(read_only=True)
        self.wait_for(lambda: w.worker is None)
        self.assertFalse(self.server.receipts)
        self.assertFalse(self.db.exists())
        answers = {"学院": "计算机学院", "联系邮箱": "demo@example.org"}
        self.assertEqual(w.extra.rowCount(), len(answers))
        for row in range(w.extra.rowCount()):
            w.extra.item(row, 1).setText(answers[w.extra.item(row, 0).text()])
        w.save_profile()
        self.assertEqual(w.store.get("学院报名").answers, answers)
        w.auto_submit.setChecked(True)
        w.start.click()
        self.wait_for(lambda: w.worker is None)
        self.assertEqual(w.result.text(), "提交成功", w.log.toPlainText())
        self.assertEqual(self.server.receipts, [b"dept=cs&mail=demo%40example.org"])

    def test_reordered_form_only_fills_two_matching_answers(self):
        w = self.window
        w.url.setText(w.url.text().replace("/form", "/reordered"))
        w.add_answer("专业", "Robotics")
        w.add_answer("学院", "Engineering")
        w.add_answer("邮箱", "demo@example.org")
        w.add_answer("班级", "10")
        w.auto_submit.setChecked(True)
        w.start.click()
        self.wait_for(lambda: w.worker is None)
        self.assertEqual(w.result.text(), "提交成功", w.log.toPlainText())
        self.assertEqual(self.server.receipts, [b"mail=demo%40example.org&major=Robotics"])

    def test_close_stops_waiting_task(self):
        w = self.window
        w.timed.setChecked(True)
        w.auto_submit.setChecked(True)
        w.start.click()
        self.wait_for(lambda: w.state.text() == "等待提交")
        w.pause.click()
        w.close()
        self.wait_for(lambda: w.worker is None)
        self.assertFalse(self.server.receipts)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT state FROM attempts").fetchone()[0], "已停止")

    def test_edge_closes_while_waiting(self):
        w = self.window
        w.timed.setChecked(True)
        w.auto_submit.setChecked(True)

        def close_edge(page, target, checkpoint):
            page.context.browser.close()
            wait_until(page, target, checkpoint)

        with patch("core.submitter.wait_until", side_effect=close_edge):
            w.start.click()
            self.wait_for(lambda: w.worker is None)
        self.assertEqual(w.result.text(), "未提交")
        self.assertIn("浏览器页面已关闭", w.log.toPlainText())
        self.assertFalse(self.server.receipts)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT state, reserved FROM attempts").fetchone(), ("任务中止", None))

    def test_login_handoff_at_deadline(self):
        w = self.window
        w.timed.setChecked(True)
        w.target.setDateTime(QDateTime.currentDateTime().addSecs(5))
        w.auto_submit.setChecked(True)

        def expire_session(page, target, checkpoint):
            wait_until(page, target, checkpoint)
            page.evaluate("""() => {
                const hint = document.createElement('p');
                hint.textContent = '请先登录';
                document.body.prepend(hint);
                const timer = setInterval(async () => {
                    if (await (await fetch('/verified')).text() !== 'yes') return;
                    clearInterval(timer);
                    hint.remove();
                    fetch('/session-visible');
                }, 100);
            }""")

        with patch("core.submitter.wait_until", side_effect=expire_session):
            w.start.click()
            self.wait_for(w.resume_page.isEnabled)
            self.assertFalse(self.server.receipts)
            self.server.verified.set()
            self.wait_for(self.server.login_ready.is_set)
            w.resume_page.click()
            self.wait_for(lambda: w.worker is None)
        self.assertEqual(w.result.text(), "提交成功", w.log.toPlainText())
        self.assertEqual(self.server.receipts, [b"student_id=00018"])

    def test_phone_length_hint_does_not_change_saved_number(self):
        w = self.window
        w.phone.setText("138000000000")
        self.assertIn("12 位", w.phone_hint.text())
        self.assertNotIn(w.phone.text(), w.phone_hint.text())
        w.save_profile()
        self.assertEqual(w.store.get("本机测试").phone, "138000000000")
        for valid in ("13800000000", "+86 13800000000", "+1 202-555-0100", ""):
            w.phone.setText(valid)
            self.assertEqual(w.phone_hint.text(), "")

    def test_prepare_answers_before_questions_open(self):
        w = self.window
        w.url.setText(w.url.text().replace("/form", "/unannounced"))
        w.builtin_names["student_id"].setText("校园身份编号")
        w.add_answer("学院", "Engineering")
        w.add_answer("研究方向", "Robotics", ["培养方向", "课题方向"])
        w.add_answer("年级", "2026")
        w.save_profile()
        w.new_profile()
        w.alias.setCurrentText("本机测试")
        self.assertEqual(w.profile().other_names,
                         {"student_id": ["校园身份编号"], "研究方向": ["培养方向", "课题方向"]})
        w.timed.setChecked(True)
        w.target.setDateTime(QDateTime.currentDateTime().addSecs(5))
        w.auto_submit.setChecked(True)
        w.start.click()
        self.wait_for(lambda: w.worker is None)
        self.assertEqual(w.result.text(), "提交成功", w.log.toPlainText())
        self.assertEqual(self.server.receipts, [b"q1=Engineering&q2=Robotics&q3=00018&phone="])

    def test_auto_submit_manual_fill(self):
        w = self.window
        w.auto_fill.setChecked(False)
        w.auto_submit.setChecked(True)
        w.url.setText(w.url.text().replace("/form", "/manual"))
        w.start.click()
        self.wait_for(w.resume_page.isEnabled)
        w.resume_page.click()
        self.wait_for(lambda: w.worker is None)
        self.assertEqual(w.result.text(), "提交成功")
        self.assertEqual(self.server.receipts, [b"student_id=00018"])

    def test_login_handoff_then_stop(self):
        w = self.window
        w.url.setText(w.url.text().replace("/form", "/login"))
        w.start.click()
        self.wait_for(w.resume_page.isEnabled)
        self.assertFalse(w.submit.isEnabled())
        self.server.verified.set()
        self.wait_for(lambda: self.server.login_ready.is_set())
        w.resume_page.click()
        self.wait_for(w.submit.isEnabled)
        w.stop.click()
        self.wait_for(lambda: w.worker is None)
        self.assertFalse(self.server.receipts)

    def test_stop_during_final_validation(self):
        w = self.window
        w.auto_submit.setChecked(True)
        checking = threading.Event()
        release = threading.Event()

        def delayed_check(*args, **kwargs):
            count = fill_form(*args, **kwargs)
            if kwargs.get("verify_only"):
                checking.set()
                if not release.wait(10):
                    raise RuntimeError("test timed out")
            return count

        with patch("core.submitter.fill_form", delayed_check):
            w.start.click()
            try:
                self.wait_for(checking.is_set)
                w.stop.click()
            finally:
                release.set()
            self.wait_for(lambda: w.worker is None)
        self.assertEqual(w.state.text(), "已停止")
        self.assertFalse(self.server.receipts)

    def test_manual_review_can_open_with_missing_consent(self):
        w = self.window
        w.url.setText(w.url.text().replace("/form", "/consent"))
        w.start.click()
        self.wait_for(w.submit.isEnabled)
        w.submit.click()
        self.wait_for(lambda: w.worker is None)
        self.assertIn("必填项", w.log.toPlainText())
        self.assertFalse(self.server.receipts)
