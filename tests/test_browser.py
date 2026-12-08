import threading
import unittest
import io
import sys
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import PropertyMock, patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import Error

from core.browser import BrowserError, desktop_form_url, opened_page
from core.form_detector import inspect_form
from core.form_filler import fill_form
from core.form_mapping import load_mapping, save_mapping
from core.profiles import Profile, ProfileStore
from main import main


FORM = """
<!doctype html><meta charset="utf-8"><title>Form</title>
<input type="hidden" name="name">
<textarea aria-hidden="true" aria-label="Name"></textarea>
<form>
  <label for="person">姓名</label><input id="person" required value="private-value">
  <fieldset disabled><input id="mobile" placeholder="手机号"></fieldset>
  <span id="student-label">学号</span><textarea id="student" aria-labelledby="student-label"></textarea>
  <button type="button">Help</button><button type="submit" disabled>提 交</button>
</form>
"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        pages = {"/ready": "<title>Browser ready</title>", "/form": FORM,
                 "/editable": FORM.replace("<fieldset disabled>", "<fieldset>")}
        if self.path not in pages:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(pages[self.path].encode())

    def log_message(self, *args):
        pass


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(server.shutdown)
        cls.base = f"http://127.0.0.1:{server.server_port}"

    def test_page_and_shutdown(self):
        with opened_page(self.base + "/ready", headless=True) as page:
            browser = page.context.browser
            self.assertEqual(page.title(), "Browser ready")
        self.assertFalse(browser.is_connected())

    def test_missing_page(self):
        with self.assertRaisesRegex(BrowserError, "HTTP 404"):
            with opened_page(self.base + "/missing", headless=True):
                self.fail("HTTP error should not yield a page")

    def test_wps_mobile_entry_uses_desktop_route_and_preserves_parameters(self):
        path = "/ksform/h/write/TestForm?source=qr#routePromt"
        self.assertEqual(desktop_form_url("https://f.wps.cn" + path),
                         "https://f.wps.cn/ksform/w/write/TestForm?source=qr#routePromt")
        self.assertEqual(desktop_form_url("https://example.org" + path), "https://example.org" + path)
        self.assertEqual(desktop_form_url("https://f.wps.cn/g/TestForm"), "https://f.wps.cn/g/TestForm")

    def test_inspection_recovers_during_browser_navigation(self):
        with opened_page(self.base + "/ready", headless=True) as page:
            read = page.wait_for_function
            redirected = False

            def read_after_redirect(expression, **kwargs):
                nonlocal redirected
                if not redirected:
                    redirected = True
                    page.goto(self.base + "/editable")
                    raise Error("Execution context was destroyed, most likely because of a navigation")
                return read(expression, **kwargs)

            with patch.object(page, "wait_for_function", side_effect=read_after_redirect):
                result = inspect_form(page, {})
            self.assertEqual(set(result.mapping), {"name", "phone", "student_id"})

    def test_inspection_uses_url_from_document_when_frame_url_is_stale(self):
        url = self.base + "/editable"
        with opened_page(url, headless=True) as page:
            with patch.object(type(page), "url", new_callable=PropertyMock, return_value=url + "#stale"):
                inspection = inspect_form(page, {})
                count = fill_form(page, inspection, {}, Profile("测试甲", "13800000000", "00018"))
            self.assertEqual(inspection.url, url)
            self.assertEqual(count, 3)

    def test_form_mapping_and_saved_config(self):
        url = self.base + "/form"
        with opened_page(url, headless=True) as page, TemporaryDirectory() as tmp:
            inspection = inspect_form(page, {})
            self.assertEqual(inspection.mapping, {"name": 0, "phone": 1, "student_id": 2})
            self.assertTrue(inspection.fields[0].required)
            self.assertTrue(inspection.fields[1].disabled)
            self.assertEqual(len(inspection.buttons), 1)
            self.assertTrue(inspection.buttons[0].disabled)
            self.assertNotIn("private-value", repr(inspection))
            path = Path(tmp) / "mapping.json"
            save_mapping(path, url, inspection, {})
            self.assertEqual(inspect_form(page, load_mapping(path, url)).mapping, inspection.mapping)
            with self.assertRaisesRegex(ValueError, "其他入口地址"):
                load_mapping(path, self.base + "/other")

    def test_ambiguous_fields_need_manual_selection(self):
        with opened_page(self.base + "/ready", headless=True) as page:
            page.set_content("""
                <input id="first" aria-label="姓名">
                <input id="second" placeholder="请输入姓名">
            """)
            inspection = inspect_form(page, {})
            self.assertIn("name", inspection.ambiguous)
            self.assertNotIn("name", inspection.mapping)
            self.assertEqual(inspect_form(page, {"name": "#second"}).mapping, {"name": 1})
            with self.assertRaisesRegex(ValueError, "唯一匹配"):
                inspect_form(page, {"name": "input"})

    def test_cli_edit_and_fill_profile(self):
        with TemporaryDirectory() as tmp:
            store = ProfileStore(Path(tmp) / "profiles.sqlite3")
            output = io.StringIO()
            with patch("main.ProfileStore", return_value=store), redirect_stdout(output), redirect_stderr(output):
                for alias, answers in [
                    ("test", "测试甲\n13800000000\n00017\n"),
                    ("other", "测试乙\n13800000001\n00123\n"),
                    ("test", "\n\n00018\n"),
                ]:
                    with patch.object(sys, "argv", ["main", "--edit-profile", alias]), patch.object(
                        sys, "stdin", io.StringIO(answers)
                    ):
                        self.assertEqual(main(), 0)
                with patch.object(sys, "argv", ["main", self.base + "/editable", "--fill", "test", "--headless"]):
                    self.assertEqual(main(), 0, output.getvalue())
            self.assertIn("已填写并校验 3", output.getvalue())
            saved = ProfileStore(store.path).get("test")
            self.assertEqual((saved.name, saved.phone, saved.student_id), ("测试甲", "13800000000", "00018"))
            self.assertEqual(store.names(), ["other", "test"])
            for value in (saved.name, saved.phone, saved.student_id):
                self.assertNotIn(value, output.getvalue())

    def test_two_prepared_answers_sharing_a_question_are_ambiguous(self):
        with opened_page(self.base + "/ready", headless=True) as page:
            page.set_content('<input id="unit" aria-label="归属单位">')
            inspection = inspect_form(page, {}, ["学院", "实验室"],
                                      {"学院": ["归属单位"], "实验室": ["归属单位"]})
            self.assertEqual(inspection.mapping, {})
            self.assertEqual(inspection.ambiguous, {"学院", "实验室"})

    def test_fill_blockers_and_validation(self):
        profile = Profile("测试甲", "13800000000", "00018")
        with opened_page(self.base + "/form", headless=True) as page:
            def fill():
                return fill_form(page, inspect_form(page, {}), {}, profile)

            with self.assertRaisesRegex(ValueError, "禁用"):
                fill()
            self.assertEqual(page.locator("#person").input_value(), "private-value")
            page.locator("fieldset").evaluate("e => e.disabled = false")
            page.locator("form").evaluate("""e => e.insertAdjacentHTML('beforeend',
                '<input id="consent" type="checkbox" required>')""")
            with self.assertRaisesRegex(ValueError, "必填项"):
                fill()
            page.locator("#consent").check()
            self.assertEqual(fill(), 3)
            self.assertEqual(page.locator("#student").input_value(), "00018")
            page.locator("#student").evaluate("e => e.onblur = () => { e.value = 'changed'; }")
            with self.assertRaisesRegex(ValueError, "学号回读"):
                fill()
            page.set_content('<p>请输入验证码</p><input name="name">')
            with self.assertRaisesRegex(ValueError, "人工验证"):
                fill()
            self.assertEqual(page.locator("input").input_value(), "")

    def test_phone_readback_and_format_failures_have_different_reasons(self):
        profile = Profile("", "138000000000", "")
        with opened_page(self.base + "/ready", headless=True) as page:
            for control, message in [
                ('<input name="phone" maxlength="11">', "手机号回读与方案不一致"),
                ('<input name="phone" pattern="[0-9]{11}">', "手机号格式不符合表单要求"),
                ('<input name="phone" aria-invalid="true">', "手机号未通过网页校验"),
            ]:
                with self.subTest(control=control):
                    page.set_content(control)
                    with self.assertRaisesRegex(ValueError, message) as ctx:
                        fill_form(page, inspect_form(page, {}, profile.answers), {}, profile)
                    self.assertNotIn(profile.phone, str(ctx.exception))
