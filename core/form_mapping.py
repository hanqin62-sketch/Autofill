import hashlib
import json
from pathlib import Path

from core.form_detector import FIELD_NAMES, FormInspection, field_label, validate_custom_key


def parse_override(value: str) -> tuple[str, str]:
    key, _, selector = value.partition("=")
    key = key.strip()
    if not selector.strip():
        raise ValueError("--map 需要字段名、等号和 CSS 选择器。")
    if key not in FIELD_NAMES:
        validate_custom_key(key)
    return key, selector.strip()


def load_mapping(path: Path, url: str) -> dict[str, str]:
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("无法读取映射配置，请检查文件路径和 JSON 格式。") from exc
    if not isinstance(config, dict) or config.get("version") != 1:
        raise ValueError("映射配置版本无效。")
    if config.get("source_sha256") != hashlib.sha256(url.encode()).hexdigest():
        raise ValueError("映射配置对应其他入口地址，请使用保存配置时的同一链接或二维码。")
    selectors = config.get("selectors")
    if not isinstance(selectors, dict) or not selectors or any(
        not isinstance(value, str) or not value.strip()
        for key, value in selectors.items()
    ):
        raise ValueError("映射配置包含无效的字段或选择器。")
    for key in selectors.keys() - FIELD_NAMES.keys():
        validate_custom_key(key)
    return selectors


def save_mapping(
    path: Path, url: str, inspection: FormInspection, overrides: dict[str, str]
) -> None:
    selectors = {}
    for key, index in inspection.mapping.items():
        selector = overrides.get(key) or inspection.fields[index].selector
        if not selector:
            raise ValueError(f"{field_label(key)}缺少唯一选择器，请使用 --map 指定后再保存。")
        selectors[key] = selector
    if not selectors:
        raise ValueError("当前没有可保存的字段映射。")
    config = {
        "version": 1,
        "source_sha256": hashlib.sha256(url.encode()).hexdigest(),
        "selectors": selectors,
    }
    try:
        with path.open("x", encoding="utf-8") as file:
            file.write(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    except FileExistsError as exc:
        raise ValueError("映射文件已存在，请指定新的保存路径。") from exc
    except OSError as exc:
        raise ValueError("无法保存映射配置，请检查保存路径。") from exc
