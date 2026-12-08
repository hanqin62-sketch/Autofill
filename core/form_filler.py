from operator import itemgetter

from playwright.sync_api import ElementHandle, Error, Page

from core.form_detector import field_label, PAGE_BARRIER, FormInspection
from core.profiles import Profile


FIELD_CHECK = """(element, expected) => {
    if (!element.isConnected) return '控件已被页面替换，请重新识别。';
    const actual = element.localName === 'select' ? element.selectedOptions[0]?.label.trim()
        : element.isContentEditable ? element.innerText : element.value;
    if (!actual) return '回读为空，请核对网页是否清除了填写内容。';
    if (actual !== expected) return '回读与方案不一致，请核对网页是否改写了填写内容。';
    const validity = element.validity;
    if (validity?.tooLong || validity?.tooShort) return '长度不符合表单要求。';
    if (validity?.patternMismatch || validity?.typeMismatch || validity?.badInput)
        return '格式不符合表单要求。';
    if (validity?.rangeOverflow || validity?.rangeUnderflow || validity?.stepMismatch)
        return '数值不符合表单要求。';
    if (validity?.valid === false || element.getAttribute('aria-invalid') === 'true')
        return '未通过网页校验，请在浏览器中查看该项提示。';
    return null;
}"""


def interaction_barrier(page: Page, inspection: FormInspection) -> str | None:
    if inspection.login_required:
        return "WPS 要求登录"
    return page.evaluate(f"() => ({PAGE_BARRIER})(/(^|\\.)wps\\.cn$/i.test(location.hostname))")


REQUIRED_ISSUES = r"""field => {
    const owner = field.form;
    const root = owner || field.closest('form') || document;
    const elements = new Set([
        ...(owner ? owner.elements : []),
        ...root.querySelectorAll('[required], [aria-required=true], .ksapc-question-title-required')
    ]);
    let missing = 0;
    for (const element of elements) {
        if (element.form && owner && element.form !== owner) continue;
        if (element.matches(':disabled') || element.closest('[aria-disabled=true], [aria-hidden=true], [inert]'))
            continue;
        if (element.validity && element.willValidate && !element.validity.valid) {
            missing++;
            continue;
        }
        if (!element.getClientRects().length || getComputedStyle(element).visibility !== 'visible') continue;
        if (element.matches('.ksapc-question-title-required')) {
            const box = element.closest('.ksapc-questions-write-container');
            const inputs = box?.querySelectorAll('input:not([type=hidden]), textarea, select') || [];
            if (inputs.length !== 1 || !String(inputs[0].value || '').trim() ||
                (['checkbox','radio'].includes(inputs[0].type) && !inputs[0].checked)) missing++;
        } else if (element.required || element.getAttribute('aria-required') === 'true') {
            if (element.type === 'radio' && element.required) continue; // Native group validity above.
            if (['checkbox','radio'].includes(element.type)) {
                if (!element.checked) missing++;
            } else if (element.isContentEditable) {
                if (!element.innerText.trim()) missing++;
            } else if (!String(element.value || '').trim()) missing++;
        }
    }
    return missing;
}"""


def fill_form(page: Page, inspection: FormInspection, overrides: dict[str, str], profile: Profile,
              *, skip_unchanged: bool = False, verify_only: bool = False,
              validate_required: bool = True) -> int:
    barrier = interaction_barrier(page, inspection)
    if barrier:
        raise ValueError(barrier)
    if inspection.ambiguous:
        labels = "、".join(field_label(key) for key in sorted(inspection.ambiguous))
        raise ValueError(f"{labels}的映射有歧义，请使用 --map 指定。")
    if not inspection.mapping:
        raise ValueError("未找到可填写的个人信息字段，请检查页面或使用 --map。")

    fields: dict[str, ElementHandle] = {}
    answers = profile.answers
    selected = {}
    try:
        if page.evaluate("location.href") != inspection.url:
            raise ValueError("页面地址已变化，请重新识别。")
        for key, index in sorted(inspection.mapping.items(), key=itemgetter(1)):
            field = inspection.fields[index]
            label = field_label(key)
            if key not in answers:
                raise ValueError(f"{label}缺少配置答案，请检查方案。")
            if field.disabled or field.read_only:
                raise ValueError(f"{label}处于禁用或只读状态。")
            selector = overrides.get(key) or field.selector
            locator = page.locator(selector) if selector else page.get_by_label(field.label, exact=True)
            if locator.count() != 1:
                raise ValueError(f"{label}定位不唯一，请使用 --map 指定。")
            element = locator.element_handle(timeout=2000)
            if not element.is_visible() or not element.is_editable() or not element.evaluate(
                """e => e.localName === 'textarea' || e.isContentEditable ||
                    (e.localName === 'select' && !e.multiple) ||
                    (e.localName === 'input' && ['text','email','url','tel','number','search'].includes(e.type))"""
            ):
                raise ValueError(f"{label}需要人工处理，控件不可填写或类型不受支持。")
            if fields and not element.evaluate(
                "(e, other) => (e.form || e.closest('form')) === (other.form || other.closest('form'))",
                next(iter(fields.values())),
            ):
                raise ValueError("映射的字段分属不同表单，请检查映射。")
            fields[key] = element
            if field.kind == "select":
                matches = element.evaluate("""(e, label) => Array.from(e.options)
                    .filter(o => !o.matches(':disabled') && o.label.trim() === label)
                    .map(o => o.index)""", answers[key])
                if len(matches) != 1:
                    raise ValueError(f"{label}的答案未唯一匹配可用的下拉选项。")
                selected[key] = matches[0]

        for key, element in fields.items():
            if element.evaluate("e => e.isConnected ? e.ownerDocument.URL : null") != inspection.url:
                raise ValueError("页面地址已变化，请重新识别。")
            if verify_only:
                continue
            value = answers[key]
            if key in selected:
                if element.evaluate("e => e.selectedIndex") != selected[key]:
                    element.select_option(index=selected[key], timeout=3000)
                continue
            if not skip_unchanged or not element.evaluate(
                "(e, v) => (e.isContentEditable ? e.innerText : e.value) === v", value
            ):
                element.fill(value, timeout=3000)
                element.evaluate("e => e.blur()")
        for key, element in fields.items():
            issue = element.evaluate(FIELD_CHECK, answers[key])
            if issue:
                raise ValueError(f"{field_label(key)}{issue}")
        first = next(iter(fields.values()))
        if validate_required and first.evaluate(REQUIRED_ISSUES):
            raise ValueError("已填写匹配字段，表单仍有未通过校验的项目，请人工核对必填项和格式。")
        return len(fields)
    except Error as exc:
        raise ValueError("填写或校验中断，页面或控件可能已变化，请重新检查表单。") from exc
