import re
import time
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from playwright.sync_api import Error, Page, TimeoutError

from core.browser import BrowserError


FIELD_NAMES = {"name": "姓名", "phone": "手机号", "student_id": "学号"}
ALIASES = {
    "name": {"姓名", "你的姓名", "真实姓名", "name", "fullname", "realname"},
    "phone": {"手机号", "你的手机号", "手机号码", "联系电话", "电话", "手机", "phone",
              "phonenumber", "mobile", "mobilephone", "tel"},
    "student_id": {"学号", "你的学号", "学生学号", "studentid", "studentnumber", "studentno"},
}

# Whole question names only. In particular, an emergency contact is a different person.
QUESTION_GROUPS = (
    {"姓名", "本人姓名", "学生姓名", "报名人姓名", "报名者姓名"},
    {"手机号", "本人手机号", "本人手机号码", "联系手机", "联系手机号", "移动电话号码"},
    {"学号", "学生编号", "学生学号"},
    {"学院", "所在学院", "所属学院", "就读学院", "学院名称"},
    {"专业", "所学专业", "就读专业", "所属专业", "专业名称", "major"},
    {"班级", "所在班级", "所属班级", "班级名称", "行政班级"},
    {"年级", "就读年级", "所在年级", "所属年级"},
    {"邮箱", "电子邮箱", "联系邮箱", "电子邮件", "电子邮件地址", "邮箱地址", "email"},
)

PAGE_BARRIER = r"""wps => {
    const text = document.body?.innerText || "";
    if (wps && /需要登录才能填写|请登录后填写|登录后继续填写/.test(text)) return "WPS 要求登录";
    const challenge = [...document.querySelectorAll(
        'input[autocomplete="one-time-code"],iframe[title*="captcha" i],iframe[title*="验证"]'
    )].some(e => !!e.getClientRects().length && getComputedStyle(e).visibility === "visible");
    if (challenge || /请输入验证码|请完成.{0,6}验证|正在排队|请先登录/.test(text))
        return "页面要求人工验证、登录或排队";
    if (/尚未开放|未到开始时间|尚未开始收集|未开始收集|暂未开放|表单未开放|表单已截止|已停止收集|将于.{1,50}开始收集/.test(text))
        return "页面提示表单尚未开放或已停止收集";
    return null;
}"""

SNAPSHOT = r"""
overrides => {
    const wps = /(^|\.)wps\.cn$/i.test(location.hostname);
    const controlSelector =
        "input, textarea, select, [role=textbox], [contenteditable=true]";
    const excluded = new Set([
        "hidden", "button", "submit", "reset", "image", "checkbox", "radio",
        "file", "password", "range", "color"
    ]);
    const visible = element => !element.closest("[aria-hidden=true]") &&
        !!(element.offsetWidth || element.offsetHeight || element.getClientRects().length) &&
        getComputedStyle(element).visibility === "visible";
    const disabled = element => element.matches(":disabled") ||
        !!element.closest("[aria-disabled=true], [inert]");
    const references = element => (element.getAttribute("aria-labelledby") || "")
        .split(/\s+/).filter(Boolean).map(id => document.getElementById(id)?.textContent || "");
    const text = value => (value || "").replace(/\s+/g, " ").trim().slice(0, 160);
    const labelText = label => {
        const copy = label.cloneNode(true);
        copy.querySelectorAll('input, select, textarea, [contenteditable=true]').forEach(e => e.remove());
        return copy.textContent;
    };
    const idSelector = id => id && "#" + CSS.escape(id);
    const attrSelector = (element, attr) => {
        const value = element.getAttribute(attr);
        return value && element.localName + "[" + attr + "=" + CSS.escape(value) + "]";
    };
    const uniqueSelector = (element, candidates) => candidates.find(candidate => {
        if (!candidate) return false;
        const matches = document.querySelectorAll(candidate);
        return matches.length === 1 && matches[0] === element;
    }) || null;

    const elements = [...document.querySelectorAll(controlSelector)].filter(element =>
        visible(element) && !excluded.has(element.type)
    );
    const fields = elements.map(element => {
        const question = wps ? element.closest(".ksapc-questions-write-container") : null;
        const questionTitle = question?.querySelector(":scope > .ksapc-question-title");
        const labels = [
            ...references(element), element.getAttribute("aria-label"),
            ...Array.from(element.labels || [], labelText),
            questionTitle?.innerText
        ].map(text).filter(Boolean);
        const placeholder = text(element.getAttribute("placeholder"));
        const identifier = text(element.getAttribute("name") || element.id);
        const selector = uniqueSelector(element, [
            idSelector(element.id), attrSelector(element, "name"),
            question?.id && idSelector(question.id) + " " + element.localName,
            attrSelector(element, "aria-label"), attrSelector(element, "placeholder")
        ]);
        return {
            label: labels[0] || placeholder || identifier || "",
            titles: labels,
            placeholder,
            hints: [...labels, placeholder, element.name, element.id, element.autocomplete].filter(Boolean),
            kind: element.localName === "input" ? element.type : element.localName,
            required: !!(element.required || element.getAttribute("aria-required") === "true" ||
                questionTitle?.classList.contains("ksapc-question-title-required")),
            disabled: disabled(element),
            read_only: !!(element.readOnly || element.getAttribute("aria-readonly") === "true"),
            selector
        };
    });
    const buttons = [...document.querySelectorAll("button, input[type=submit], [role=button]")]
        .filter(visible).map(element => {
            const label = text(references(element).join(" ") || element.getAttribute("aria-label") ||
                (element.localName === "input" ? element.defaultValue : element.innerText));
            return {
                label,
                disabled: disabled(element),
                submit: (element.type === "submit" && (element.form || element.hasAttribute("type"))) ||
                    /^(提交|确认提交|submit)$/i.test(label.replace(/\s/g, ""))
            };
        }).filter(button => button.submit).map(({label, disabled}) => ({label, disabled}));
    const barrier = (PAGE_BARRIER)(wps);
    const overrides_found = {};
    for (const [key, selector] of Object.entries(overrides)) {
        try {
            const matches = document.querySelectorAll(selector);
            overrides_found[key] = matches.length === 1 ? elements.indexOf(matches[0]) : -1;
        } catch {
            overrides_found[key] = -1;
        }
    }
    return {url: location.href, fields, buttons, barrier, overrides_found};
}
""".replace("PAGE_BARRIER", PAGE_BARRIER)
READY_SNAPSHOT = f"""overrides => {{
    const snapshot = ({SNAPSHOT})(overrides);
    return snapshot.fields.length || snapshot.buttons.length || snapshot.barrier ? snapshot : false;
}}"""


@dataclass(frozen=True)
class Field:
    label: str
    hints: list[str]
    kind: str
    required: bool
    disabled: bool
    read_only: bool
    selector: str | None
    titles: list[str]
    placeholder: str


@dataclass(frozen=True)
class SubmitButton:
    label: str
    disabled: bool


@dataclass(frozen=True)
class FormInspection:
    fields: list[Field]
    buttons: list[SubmitButton]
    login_required: bool
    mapping: dict[str, int]
    ambiguous: set[str]
    barrier: str | None
    url: str


def read_snapshot(page: Page, overrides: dict[str, str]) -> dict:
    deadline = time.monotonic() + 10
    ready = True
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BrowserError("网页未能及时返回表单控件。请在 Edge 中检查页面是否已打开。")
            try:
                timeout = min(remaining * 1000, 7000 if ready else 1800)
                handle = page.wait_for_function(
                    READY_SNAPSHOT if ready else SNAPSHOT, arg=overrides, polling=200, timeout=timeout,
                )
                # Read the controls and their document URL together. Frame URL events can lag behind.
                try:
                    return handle.json_value()
                finally:
                    handle.dispose()
            except TimeoutError:
                if not ready:
                    raise BrowserError("网页已打开，但长时间未响应表单读取。请在 Edge 中检查页面。") from None
                ready = False
            except Error as exc:
                if not any(reason in str(exc) for reason in (
                    "Execution context was destroyed", "Cannot find context with specified id",
                    "Inspected target navigated"
                )):
                    raise
                page.wait_for_timeout(150)
    except Error as exc:
        if page.is_closed():
            raise BrowserError("浏览器页面已关闭，无法读取表单。") from exc
        raise BrowserError("页面已打开，但无法读取表单控件。请检查浏览器中显示的页面。") from exc


def normalized_hint(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold().strip()
    value = re.sub(r"^\s*\d+\s*[.、)]\s*", "", value)
    value = re.sub(r"^[*＊\s]*(请(?:输入|填写))?", "", value)
    return re.sub(r"[\W_]+", "", value)


def field_label(key: str) -> str:
    return FIELD_NAMES.get(key, key)


def question_name(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).strip()
    text = re.sub(r"(?:\(\s*必填(?:项)?\s*\)|\*+)\s*$", "", text)
    text = re.sub(r"^[*\s]*(?:\d+\s*[.、)]\s*)?", "", text)
    text = re.sub(r"^(?:请问|请输入|请填写|请选择|请填入)\s*", "", text)
    text = re.sub(r"^(?:您|你)的", "", text)
    text = re.sub(r"(?:是什么|是哪一个|是哪个|是哪所)[？?。!\s]*$", "", text)
    return normalized_hint(text)


def question_names(key: str, alternatives: Iterable[str] = ()) -> set[str]:
    names = {question_name(s) for s in [key, *ALIASES.get(key, ()), *alternatives]}
    names.discard("")
    return names | set().union(*(group for group in QUESTION_GROUPS if names & group))


def validate_custom_key(key: str) -> str:
    hint = normalized_hint(key)
    if not hint or any(hint in aliases for aliases in ALIASES.values()):
        raise ValueError("自定义题目名称为空或与已有个人信息字段重复。")
    if re.search(r"密码|口令|验证码|password|passcode|onetimecode|^otp$", hint):
        raise ValueError("登录密码和验证码应在浏览器中手动输入。")
    return hint


def inspect_form(page: Page, overrides: dict[str, str], keys: Iterable[str] | None = None,
                 other_names: dict[str, list[str]] | None = None) -> FormInspection:
    active_keys = set(keys) if keys is not None else set(FIELD_NAMES) | overrides.keys()
    if overrides.keys() - active_keys:
        raise ValueError("映射文件包含当前方案未设置的字段，请核对配置。")
    alternatives = other_names or {}
    aliases_by_key = {k: question_names(k, alternatives.get(k, ())) for k in active_keys}
    result = read_snapshot(page, overrides)

    fields = [Field(**field) for field in result["fields"]]
    mapping = result["overrides_found"]
    for key, index in mapping.items():
        if index < 0:
            raise ValueError(f"{field_label(key)}的选择器必须唯一匹配一个可见输入控件。")
    used = set(mapping.values())
    if len(used) != len(mapping):
        raise ValueError("每个手动映射必须指向不同的输入控件。")

    candidates = {key: [] for key in sorted(active_keys) if key not in mapping}
    ambiguous = set()
    for index, field in enumerate(fields):
        if index in used:
            continue
        # An explicit title such as 紧急联系人电话 takes precedence over generic phone metadata.
        titles = {question_name(s) for s in field.titles} - {""}
        placeholder = question_name(field.placeholder)
        hints = titles or ({placeholder} if placeholder else {question_name(s) for s in field.hints})
        matched = [key for key, aliases in aliases_by_key.items() if hints & aliases]
        if len(matched) > 1:
            ambiguous.update(key for key in matched if key in candidates)
        elif matched and matched[0] in candidates:
            candidates[matched[0]].append(index)
    for key, indices in candidates.items():
        if len(indices) > 1:
            ambiguous.add(key)
        elif len(indices) == 1 and key not in ambiguous:
            mapping[key] = indices[0]

    return FormInspection(
        fields, [SubmitButton(**button) for button in result["buttons"]],
        result["barrier"] == "WPS 要求登录", mapping, ambiguous, result["barrier"], result["url"],
    )
