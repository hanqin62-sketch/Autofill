import argparse
import sqlite3
import sys
from email.utils import parsedate_to_datetime
from pathlib import Path

from core.browser import BrowserError, opened_page, wps_form_address
from core.attempts import Attempt, recent_attempts
from core.form_detector import FIELD_NAMES, FormInspection, inspect_form, field_label, validate_custom_key
from core.form_filler import fill_form
from core.form_mapping import load_mapping, parse_override, save_mapping
from core.profiles import Profile, ProfileStore, phone_length_hint
from core.qr import read_qr_url
from core.scheduler import target_time
from core.submitter import form_address, inspect_ready, scheduled_submit


def print_inspection(inspection: FormInspection) -> None:
    if inspection.login_required:
        print("表单状态：WPS 要求登录。")
    print(f"可见输入控件：{len(inspection.fields)}")
    for index, field in enumerate(inspection.fields, 1):
        flags = []
        if field.required:
            flags.append("必填")
        if field.disabled:
            flags.append("禁用")
        if field.read_only:
            flags.append("只读")
        details = "，".join([field.kind, *flags])
        selector = f"  CSS {field.selector}" if field.selector else ""
        print(f"  {index}. {field.label or '无标签'}（{details}）{selector}")
    for key in sorted(FIELD_NAMES.keys() | inspection.mapping.keys() | inspection.ambiguous):
        label = field_label(key)
        if key in inspection.mapping:
            print(f"  {label} → 控件 {inspection.mapping[key] + 1}")
        elif key in inspection.ambiguous:
            print(f"  {label} → 有多个候选，请用 --map 指定")
        else:
            print(f"  {label} → 未识别")
    print(f"提交按钮候选：{len(inspection.buttons)}")
    for button in inspection.buttons:
        status = "禁用" if button.disabled else "未禁用"
        print(f"  {button.label or '无标签'}（{status}）")


def edit_profile(store: ProfileStore, alias: str, custom_keys: list[str]) -> None:
    current = store.get(alias)
    if current:
        print("修改已有方案。直接按回车可保留该项。")
    values = {}
    for key, label in FIELD_NAMES.items():
        value = input(f"{label}：").strip()
        values[key] = getattr(current, key) if current and not value else value
        if key == "phone" and (hint := phone_length_hint(values[key])):
            print(hint)
    extra = dict(current.extra) if current else {}
    for key in custom_keys:
        validate_custom_key(key)
        value = input(f"{key}（留空移除此项）：").strip()
        if value:
            extra[key] = value
        else:
            extra.pop(key, None)
    other_names = {k: names for k, names in current.other_names.items()
                   if k in extra or values.get(k)} if current else {}
    store.save(alias, Profile(**values, extra=extra, other_names=other_names))
    print("个人信息方案已保存。")


def main() -> int:
    parser = argparse.ArgumentParser(description="打开指定网页，可读取表单控件和字段映射。")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--gui", action="store_true", help="打开桌面界面")
    target.add_argument("url", nargs="?", help="目标网页的 HTTP 或 HTTPS 地址")
    target.add_argument("--qr", type=Path, help="包含报名二维码的本地图片路径")
    target.add_argument("--edit-profile", metavar="ALIAS", help="创建或修改本地个人信息方案")
    target.add_argument("--list-profiles", action="store_true", help="列出本地方案名称")
    target.add_argument("--history", action="store_true", help="查看最近 20 次定时任务记录")
    parser.add_argument("--fill", metavar="ALIAS", help="使用指定方案填写并校验")
    parser.add_argument("--field", action="append", default=[], metavar="题目名", help="编辑方案的自定义题目，可重复")
    parser.add_argument("--submit-at", metavar="DATETIME", help="在指定时间执行一次提交，需配合 --fill")
    parser.add_argument("--browser", choices=("msedge", "chrome", "chromium"), default="msedge")
    parser.add_argument("--headless", action="store_true", help="在后台运行浏览器")
    parser.add_argument("--hold", type=int, default=0, metavar="SECONDS", help="加载后保留窗口的秒数")
    parser.add_argument("--inspect", action="store_true", help="只读识别表单控件和提交按钮")
    parser.add_argument("--map", action="append", default=[], metavar="FIELD=CSS", help="手动指定字段选择器，可重复")
    parser.add_argument("--mapping", type=Path, help="读取已保存的表单字段映射")
    parser.add_argument("--save-mapping", type=Path, help="将识别结果保存到新的映射文件")
    args = parser.parse_args()
    if args.field and args.edit_profile is None:
        parser.error("--field 配合 --edit-profile 使用")
    if args.gui:
        from gui.main_window import run_gui
        return run_gui()
    if not 0 <= args.hold <= 3600:
        parser.error("--hold 应在 0 到 3600 秒之间")
    if (args.edit_profile is not None or args.list_profiles or args.history) and args.fill is not None:
        parser.error("--fill 需要指定目标链接或二维码")
    if args.submit_at is not None and not args.fill:
        parser.error("--submit-at 需要指定 --fill 方案")
    attempt = None
    finished = False
    try:
        target = target_time(args.submit_at) if args.submit_at is not None else None
        store = ProfileStore()
        if args.history:
            rows = recent_attempts()
            for task, scheduled, updated, state, detail in rows:
                print(f"{task}  目标 {scheduled}  更新 {updated}  {state} {detail}".rstrip())
            if not rows:
                print("暂无定时任务记录。")
            return 0
        if args.edit_profile is not None:
            edit_profile(store, args.edit_profile, args.field)
            return 0
        if args.list_profiles:
            print("\n".join(store.names()) or "暂无个人信息方案。")
            return 0
        profile = store.get(args.fill) if args.fill is not None else None
        if args.fill is not None and profile is None:
            raise ValueError("找不到指定的个人信息方案，请先使用 --edit-profile 创建。")
        if profile and (hint := phone_length_hint(profile.phone)):
            print(hint, flush=True)
        url = read_qr_url(args.qr) if args.qr else args.url
        overrides = load_mapping(args.mapping, url) if args.mapping else {}
        manual = dict(parse_override(value) for value in args.map)
        if len(manual) != len(args.map):
            raise ValueError("同一个字段只需提供一次 --map。")
        overrides.update(manual)
        if target:
            attempt = Attempt(target)
            print(f"任务 {attempt.id}，本机目标时间 {target.isoformat()}。", flush=True)
        with opened_page(url, channel=args.browser, headless=args.headless,
                         on_server_date=show_server_date if target else None) as page:
            print("页面加载完成。", flush=True)
            if target:
                if args.inspect or args.save_mapping:
                    inspection = inspect_form(page, overrides, profile.answers, profile.other_names)
                    print_inspection(inspection)
                    if args.save_mapping:
                        save_mapping(args.save_mapping, url, inspection, overrides)
                human = manual_step if not args.headless and sys.stdin.isatty() else None
                success = scheduled_submit(page, url, target, profile, overrides, attempt, human)
                finished = True
                if args.hold:
                    page.wait_for_timeout(args.hold * 1000)
                return 0 if success else 1
            if args.inspect or args.mapping or args.save_mapping or args.map or profile:
                if profile:
                    form_url = wps_form_address(url) or form_address(page.url)
                    human = manual_step if not args.headless and sys.stdin.isatty() else None
                    inspection, _ = inspect_ready(page, overrides, human, profile, form_url)
                else:
                    inspection = inspect_form(page, overrides)
                if args.inspect or not profile:
                    print_inspection(inspection)
                if args.save_mapping:
                    save_mapping(args.save_mapping, url, inspection, overrides)
                    print("字段映射已保存。")
                if profile:
                    try:
                        count = fill_form(page, inspection, overrides, profile)
                    except ValueError:
                        if args.hold:
                            print("填写未通过校验，保留页面供检查。", flush=True)
                            page.wait_for_timeout(args.hold * 1000)
                        raise
                    print(f"已填写并校验 {count} 个个人信息字段。", flush=True)
            if args.hold:
                page.wait_for_timeout(args.hold * 1000)
    except (sqlite3.Error, OSError):
        print("无法访问本地文件，请检查路径、权限和可用空间。", file=sys.stderr)
        return 1
    except EOFError:
        if attempt and not finished:
            attempt.record("结果待核对" if attempt.reserved else "任务已取消")
        print("输入已结束，操作已取消。", file=sys.stderr)
        return 1
    except (BrowserError, ValueError) as exc:
        if attempt and not finished:
            if attempt.reserved:
                attempt.record("结果待核对", str(exc))
            else:
                state = "需要人工验证" if str(exc).startswith("需要人工验证") else "未提交"
                attempt.record(state, str(exc))
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if attempt and not finished:
            attempt.record("结果待核对" if attempt.reserved else "任务已取消")
        print("任务已取消。", file=sys.stderr)
        return 130
    print("浏览器已关闭。")
    return 0


def manual_step(reason: str) -> None:
    print(reason, flush=True)
    input("请在浏览器中完成人工步骤，回到打开原报名表单的 Edge 标签页后按回车。")


def show_server_date(value: str | None) -> None:
    try:
        sample = parsedate_to_datetime(value).isoformat()
    except (TypeError, ValueError, OverflowError):
        sample = "无可用时间"
    print(f"页面 HTTP Date（仅供参考）：{sample}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
