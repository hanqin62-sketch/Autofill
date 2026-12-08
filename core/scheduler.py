from datetime import datetime
from collections.abc import Callable
import time

from playwright.sync_api import Page


def target_time(value: str) -> datetime:
    try:
        if "T" not in value and " " not in value:
            raise ValueError
        target = datetime.fromisoformat(value).astimezone()
    except (ValueError, OverflowError, OSError):
        raise ValueError("提交时间格式示例：2026-11-23 16:00:00 或 2026-11-23T16:00:00+08:00。") from None
    if target.timestamp() <= time.time():
        raise ValueError("目标提交时间已过，请指定未来时间。")
    return target


def wait_until(page: Page, target: datetime, checkpoint: Callable[[], bool | None] | None = None) -> None:
    while True:
        if checkpoint:
            checkpoint()
        remaining = target.timestamp() - time.time()
        if remaining <= 0:
            return
        page.wait_for_timeout(min(remaining * 1000, 500))
