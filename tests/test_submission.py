import io
import sqlite3
import sys
import threading
import time
import unittest
from contextlib import closing, redirect_stdout
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.attempts import Attempt, recent_attempts
from core.browser import opened_page
from core.profiles import Profile
from core.scheduler import target_time
from core.submitter import scheduled_submit
from main import main


FORM = """<!doctype html><meta charset=utf-8><form>
<input aria-label="姓名" required><button type="submit">提交</button></form><p id="result"></p>
<script>document.querySelector('form').onsubmit = async e => {
    e.preventDefault();
    const response = await fetch(location.pathname, {method:'POST'});
    document.querySelector('#result').textContent = await response.text();
}</script>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/favicon.ico":
            self.send_error(404)
            return
        self.server.loads.append(self.path)
        html = FORM
        if self.path == "/locked" or (self.path == "/opens" and self.server.loads.count("/opens") == 1):
            html = "<p>尚未开放</p>" + FORM.replace("<input ", "<input disabled ")
        if self.path == "/captcha":
            html = "<p>请输入验证码</p>" + FORM
        if self.path == "/button-opens" and self.server.loads.count(self.path) == 1:
            html = FORM.replace("<button ", "<button disabled ")
        if self.path == "/invalid":
            html = FORM.replace("</form>", '<input type="checkbox" required></form>')
        self.reply(html)

    def do_POST(self):
        self.server.clicks.append((self.path, time.time()))
        if self.path == "/disconnect":
            self.close_connection = True
            return
        self.reply({"/reject": "名额已满", "/unknown": "已处理"}.get(self.path, "报名成功"))

    def reply(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


class SubmissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.clicks = []
        cls.server.loads = []
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.server.shutdown)
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "audit.sqlite3"
        self.profile = Profile("测试甲", "13800000000", "00018")

    def run_page(self, path):
        url = self.base + path
        with opened_page(url, headless=True) as page:
            target = datetime.now().astimezone() + timedelta(milliseconds=300)
            attempt = Attempt(target, self.db)
            ok = scheduled_submit(page, url, target, self.profile, {}, attempt, result_timeout=0.8)
        with closing(sqlite3.connect(self.db)) as db:
            state, = db.execute("SELECT state FROM attempts WHERE id=?", (attempt.id,)).fetchone()
        return ok, state, target.timestamp()

    def test_command_line_single_click_and_restart(self):
        url = self.base + "/normal"
        target = datetime.now().astimezone() + timedelta(seconds=3)
        with patch("main.ProfileStore") as store, patch(
            "main.Attempt", side_effect=lambda t: Attempt(t, self.db)
        ), patch.object(sys, "argv", ["main", url, "--fill", "demo", "--headless",
                                     "--submit-at", target.isoformat()]), redirect_stdout(io.StringIO()) as out:
            store.return_value.get.return_value = self.profile
            self.assertEqual(main(), 0)
        self.assertIn("报名成功", out.getvalue())
        self.assertIn("HTTP Date", out.getvalue())
        with self.assertRaisesRegex(ValueError, "已有提交尝试"):
            self.run_page("/normal")
        times = [ts for path, ts in self.server.clicks if path == "/normal"]
        self.assertEqual(len(times), 1)
        self.assertGreaterEqual(times[0], target.timestamp())

    def test_wps_login_returns_to_same_form_variants_and_rejects_other_form(self):
        link = "https://f.wps.cn/g/TestForm"
        editor = "https://f.wps.cn/ksform/w/write/"
        mobile = "https://f.wps.cn/ksform/h/write/TestForm"
        clicks = []

        def wps(route):
            if route.request.method == "POST":
                clicks.append(route.request.url)
                route.fulfill(content_type="text/plain; charset=utf-8", body="报名成功")
            elif route.request.url in {link, mobile}:
                route.fulfill(content_type="text/html; charset=utf-8", body="<p>此表单需要登录才能填写哦</p>")
            else:
                route.fulfill(content_type="text/html; charset=utf-8", body=FORM)

        with opened_page(self.base + "/normal", headless=True) as page:
            page.route("https://f.wps.cn/**", wps)
            target = datetime.now().astimezone()
            for entry, returned_url, expected in [
                (mobile, editor + "OtherForm", "未返回原报名表单"),
                (mobile, editor + "TestForm?source=login#routePromt", None),
                (link, editor + "TestForm?source=refresh", "已有提交尝试"),
            ]:
                with self.subTest(returned_url=returned_url):
                    page.goto(entry)
                    attempt = Attempt(target, self.db)

                    def human(reason):
                        self.assertEqual(reason, "WPS 要求登录")
                        page.goto(returned_url)

                    if expected:
                        with self.assertRaisesRegex(ValueError, expected):
                            scheduled_submit(page, entry, target, self.profile, {}, attempt, human)
                        self.assertFalse(attempt.reserved)
                    else:
                        self.assertTrue(scheduled_submit(page, entry, target, self.profile, {}, attempt, human))
        self.assertEqual(clicks, [editor + "TestForm"])

    def test_wps_legacy_submission_url_still_blocks_reservation(self):
        target = datetime.now().astimezone()
        current = "https://f.wps.cn/ksform/w/write/TestForm"
        previous = current + "?source=login"
        Attempt(target, self.db).reserve(previous, self.profile.student_id)
        attempt = Attempt(target, self.db)
        with self.assertRaisesRegex(ValueError, "已有提交尝试"):
            attempt.reserve(current, self.profile.student_id, previous_urls=[previous])
        self.assertFalse(attempt.reserved)

    def test_locked_then_open_once(self):
        for path in ["/opens", "/button-opens"]:
            with self.subTest(path=path):
                ok, state, target = self.run_page(path)
                self.assertTrue(ok)
                self.assertEqual(state, "提交成功")
                self.assertEqual(self.server.loads.count(path), 2)
                times = [ts for p, ts in self.server.clicks if p == path]
                self.assertEqual(len(times), 1)
                self.assertGreaterEqual(times[0], target)

    def test_blockers_do_not_click(self):
        for path, reason in [("/locked", "尚未开放"), ("/captcha", "人工验证"), ("/invalid", "必填项")]:
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, reason):
                self.run_page(path)
            self.assertFalse(any(p == path for p, ts in self.server.clicks))

    def test_failure_no_receipt_and_network(self):
        for path, state in [("/reject", "提交失败"), ("/unknown", "结果待核对"), ("/disconnect", "结果待核对")]:
            with self.subTest(path=path):
                ok, actual, _ = self.run_page(path)
                self.assertFalse(ok)
                self.assertEqual(actual, state)
                self.assertEqual(sum(p == path for p, ts in self.server.clicks), 1)
                with self.assertRaisesRegex(ValueError, "已有提交尝试"):
                    self.run_page(path)

    def test_time_validation(self):
        for value in ["2020-01-01 10:00:00", "bad", "2035-01-01"]:
            with self.assertRaises(ValueError):
                target_time(value)
        self.assertEqual(target_time("2099-01-01T08:00:00+08:00").timestamp(),
                         target_time("2099-01-01T00:00:00Z").timestamp())

    def test_concurrent_claims_and_history(self):
        target = datetime.now().astimezone()
        attempts = [Attempt(target, self.db) for _ in range(2)]
        start = threading.Barrier(2)

        def reserve(attempt):
            start.wait(timeout=3)
            try:
                attempt.reserve(self.base, self.profile.student_id)
            except ValueError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(reserve, attempts)), [False, True])
        rows = recent_attempts(self.db)
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(row[3] == "正在提交" for row in rows), 1)

    def test_cancel_before_click(self):
        target = datetime.now().astimezone() + timedelta(minutes=5)
        with patch("main.ProfileStore") as store, patch(
            "main.Attempt", side_effect=lambda t: Attempt(t, self.db)
        ), patch("core.submitter.wait_until", side_effect=KeyboardInterrupt), patch.object(
            sys, "argv", ["main", self.base + "/cancel", "--fill", "demo", "--headless",
                          "--submit-at", target.isoformat()]
        ):
            store.return_value.get.return_value = self.profile
            self.assertEqual(main(), 130)
        self.assertEqual(recent_attempts(self.db)[0][3], "任务已取消")
        self.assertFalse(any(p == "/cancel" for p, ts in self.server.clicks))
