import re
import time
from collections.abc import Callable
from datetime import datetime
from urllib.parse import urldefrag, urlsplit

from playwright.sync_api import Error, Page

from core.attempts import Attempt
from core.browser import desktop_form_url, wps_form_address
from core.form_detector import FormInspection, inspect_form
from core.form_filler import fill_form, interaction_barrier
from core.profiles import Profile
from core.scheduler import wait_until


BUTTON = re.compile(r"^\s*(?:提\s*交|确认提交|提交报名|报名提交|Submit)\s*$", re.I)
SIGNALS = """() => {
    const lines = (document.body?.innerText || '').split(/\\n/)
        .map(s => s.trim().replace(/[！!。.]$/, ''));
    const known = ['提交成功','报名成功','已成功提交','已提交成功','填写成功',
        '提交失败','报名失败','名额已满','网络异常','网络错误',
        '请输入验证码','请完成人工验证','请完成验证','正在排队','请先登录'];
    return known.filter(s => lines.includes(s));
}"""
SUCCESS = {"提交成功", "报名成功", "已成功提交", "已提交成功", "填写成功"}
FAILURE = {"提交失败", "报名失败", "名额已满"}
NETWORK = {"网络异常", "网络错误"}
CLOSED = "页面提示表单尚未开放或已停止收集"


def form_address(url: str) -> str:
    return wps_form_address(url) or previous_form_address(url)


def previous_form_address(url: str) -> str:
    # WPS adds a display-only fragment for its login prompt.
    host = urlsplit(url).hostname or ""
    if (host == "wps.cn" or host.endswith(".wps.cn")) and url.endswith("#routePromt"):
        return urldefrag(url).url
    return url


def submit_control(page: Page, inspection: FormInspection, overrides: dict[str, str]):
    buttons = page.get_by_role("button", name=BUTTON)
    if buttons.count() != 1:
        raise ValueError("未找到唯一的提交按钮，请人工核对。")
    button = buttons.element_handle(timeout=1500)
    if not button.is_enabled() or not button.is_visible():
        raise ValueError("提交按钮仍不可用。")
    key = next(iter(inspection.mapping))
    field = inspection.fields[inspection.mapping[key]]
    selector = overrides.get(key) or field.selector
    locator = page.locator(selector) if selector else page.get_by_label(field.label, exact=True)
    if locator.count() != 1 or not button.evaluate(
        "(b, f) => (b.form || b.closest('form')) === (f.form || f.closest('form'))",
        locator.element_handle(timeout=1500),
    ):
        raise ValueError("无法确认提交按钮属于已校验的表单。")
    return button


def inspect_ready(page: Page, overrides: dict[str, str], human: Callable[[str], None] | None,
                  profile: Profile, form_url: str):
    snapshot = inspect_form(page, {}, profile.answers, profile.other_names)
    barrier = snapshot.barrier
    if barrier and barrier != CLOSED:
        if human is None:
            raise ValueError(f"需要人工验证：{barrier}")
        human(barrier)
        snapshot = inspect_form(page, {}, profile.answers, profile.other_names)
        barrier = snapshot.barrier
        if barrier and barrier != CLOSED:
            raise ValueError(f"需要人工验证：{barrier}")
    if form_address(snapshot.url) != form_url:
        raise ValueError("当前标签页未返回原报名表单。请在该 Edge 标签页打开原链接。")
    if overrides and not barrier and snapshot.fields:
        snapshot = inspect_form(page, overrides, profile.answers, profile.other_names)
        if form_address(snapshot.url) != form_url:
            raise ValueError("读取期间离开了原报名表单，请检查当前 Edge 标签页。")
    return snapshot, snapshot.barrier


def scheduled_submit(page: Page, url: str, target: datetime, profile: Profile,
                     overrides: dict[str, str], attempt: Attempt,
                     human: Callable[[str], None] | None = None, result_timeout: float = 12, *,
                     auto_fill: bool = True, checkpoint: Callable[[], bool | None] = lambda: None,
                     manual_submit: Callable[[], None] | None = None,
                     inspected: Callable[[FormInspection], None] | None = None) -> bool:
    checkpoint()
    entry_addresses = {url, page.url}
    form_url = wps_form_address(url) or form_address(page.url)
    snapshot, barrier = inspect_ready(page, overrides, human, profile, form_url)
    if inspected:
        inspected(snapshot)
    checkpoint()
    if set(page.evaluate(SIGNALS)) & SUCCESS:
        raise ValueError("页面已有成功提示，请先核对报名记录。")
    button_locked = len(snapshot.buttons) == 1 and snapshot.buttons[0].disabled
    preclosed = barrier == CLOSED or not snapshot.fields or all(f.disabled for f in snapshot.fields)
    if preclosed:
        attempt.record("等待开始", "表单尚未开放或输入控件不可用。")
    elif auto_fill and snapshot.mapping and time.time() < target.timestamp():
        attempt.record("正在填写")
        fill_form(page, snapshot, overrides, profile, validate_required=manual_submit is None)
    attempt.record("等待提交", target.isoformat())
    wait_until(page, target, checkpoint)
    snapshot, barrier = inspect_ready(page, overrides, human, profile, form_url)
    if set(page.evaluate(SIGNALS)) & SUCCESS:
        raise ValueError("页面已有成功提示，请先核对报名记录。")
    still_closed = barrier == CLOSED or not snapshot.fields or all(f.disabled for f in snapshot.fields)
    still_locked = button_locked and len(snapshot.buttons) == 1 and snapshot.buttons[0].disabled
    if (preclosed and still_closed) or still_locked:
        response = page.goto(desktop_form_url(url), wait_until="load", timeout=30_000)
        if response is None or not response.ok:
            raise ValueError("到点重新打开表单失败，请检查网络或网站响应。")
        snapshot, barrier = inspect_ready(page, overrides, human, profile, form_url)
    if barrier:
        raise ValueError(barrier)
    if inspected:
        inspected(snapshot)
    checkpoint()
    if manual_submit or not auto_fill:
        if auto_fill:
            fill_form(page, snapshot, overrides, profile, skip_unchanged=True, validate_required=False)
        if manual_submit:
            manual_submit()
        elif human:
            human("请在浏览器中填完所需字段，再继续校验。")
        checkpoint()
        snapshot, barrier = inspect_ready(page, overrides, human, profile, form_url)
        if barrier:
            raise ValueError(barrier)
    attempt.record("提交前校验")
    fill_form(page, snapshot, overrides, profile, skip_unchanged=True, verify_only=not auto_fill or bool(manual_submit))
    button = submit_control(page, snapshot, overrides)
    baseline = set(page.evaluate(SIGNALS))
    if baseline & SUCCESS:
        raise ValueError("页面已有成功提示，请先核对报名记录。")
    if interaction_barrier(page, snapshot) or form_address(page.evaluate("location.href")) != form_url:
        raise ValueError("提交前页面状态发生变化。")

    network_issue = False

    def request_failed(request):
        nonlocal network_issue
        if request.resource_type in {"document", "fetch", "xhr"}:
            network_issue = True

    page.on("requestfailed", request_failed)
    try:
        while True:
            checkpoint()
            button.click(trial=True, timeout=2000)
            fill_form(page, snapshot, overrides, profile, verify_only=True)
            if form_address(page.evaluate("location.href")) != form_url:
                raise ValueError("提交前表单地址发生变化。")
            # Revalidate if a pause interrupted the last check.
            if not checkpoint():
                break
        # Commit the unique claim before dispatch, including across process restarts.
        previous_urls = {
            previous_form_address(address) for address in entry_addresses | {snapshot.url}
            if form_address(address) == form_url
        }
        attempt.reserve(form_url, profile.submission_identity, previous_urls=previous_urls)
        button.click(timeout=2000, no_wait_after=True)
        end = time.monotonic() + result_timeout
        while True:
            checkpoint()
            try:
                signals = set(page.evaluate(SIGNALS)) - baseline
            except Error as exc:
                if "Execution context was destroyed" not in str(exc) or time.monotonic() >= end:
                    raise
                page.wait_for_timeout(100)
                continue
            failure = signals & FAILURE
            success = signals & SUCCESS
            if failure and not success:
                attempt.record("提交失败", sorted(failure)[0])
                return False
            if success and not (signals - SUCCESS):
                attempt.record("提交成功", sorted(success)[0])
                return True
            if signals & NETWORK:
                attempt.record("结果待核对", "页面出现网络异常。")
                return False
            challenge = signals - FAILURE - SUCCESS - NETWORK
            if challenge:
                if human is None:
                    attempt.record("需要人工验证", "已尝试提交，请到网站核对结果。")
                    return False
                human("提交后页面要求人工验证")
                human = None
                end = time.monotonic() + result_timeout
            if time.monotonic() >= end:
                reason = "页面请求出现网络异常。" if network_issue else "未检测到明确的提交回执。"
                attempt.record("结果待核对", reason)
                return False
            page.wait_for_timeout(150)
    except Error:
        if not attempt.reserved:
            raise ValueError("提交按钮无法正常操作。") from None
        attempt.record("结果待核对", "点击或读取回执时页面中断。")
        return False
    finally:
        page.remove_listener("requestfailed", request_failed)
