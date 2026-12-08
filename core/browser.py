import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from urllib.parse import urlsplit

from playwright.sync_api import Error, Page, TimeoutError, sync_playwright


WPS_FORM_PATH = re.compile(r"/(?:g|ksform/[hw]/write)/([A-Za-z0-9_-]+)/?")


class BrowserError(RuntimeError):
    """适合直接展示给用户的浏览器错误。"""


def validate_url(url: str) -> None:
    try:
        parts = urlsplit(url)
        valid = (
            parts.scheme in {"http", "https"}
            and bool(parts.hostname)
            and parts.username is None
            and parts.port != 0
            and not any(char.isspace() for char in url)
            and "\\" not in url
        )
    except ValueError:
        valid = False
    if not valid:
        raise BrowserError("请输入完整的 HTTP 或 HTTPS 地址，地址中不能包含账号密码。")


def wps_form_address(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.netloc in {"f.wps.cn", "f.wps.cn:443"}:
        match = WPS_FORM_PATH.fullmatch(parts.path)
        if match:
            return f"https://f.wps.cn/ksform/w/write/{match[1]}"
    return None


def desktop_form_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.path.startswith("/ksform/h/write/") and wps_form_address(url):
        return parts._replace(path=parts.path.replace("/ksform/h/write/", "/ksform/w/write/", 1)).geturl()
    return url


@contextmanager
def opened_page(url: str, *, channel: str = "msedge", headless: bool = False,
                on_server_date: Callable[[str | None], None] | None = None) -> Iterator[Page]:
    validate_url(url)
    stage = "启动浏览器失败，请确认所选浏览器已安装且允许启动。"
    try:
        with sync_playwright() as driver:
            browser = driver.chromium.launch(channel=channel, headless=headless)
            try:
                stage = "创建浏览器页面失败。"
                context = browser.new_context()
                page = context.new_page()
                stage = "页面加载失败，请检查地址、网络及浏览器是否被提前关闭。"
                response = page.goto(desktop_form_url(url), wait_until="load", timeout=30_000)
                if response is None:
                    raise BrowserError("未收到网页响应。")
                if response.status >= 400:
                    raise BrowserError(f"网站返回 HTTP {response.status}。")
                if on_server_date:
                    on_server_date(response.header_value("date"))
                stage = "页面已断开或浏览器被提前关闭。"
                yield page
            finally:
                browser.close()
    except TimeoutError as exc:
        raise BrowserError("浏览器操作超时，未能在限定时间内完成。") from exc
    except Error as exc:
        raise BrowserError(stage) from exc
