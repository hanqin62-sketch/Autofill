from pathlib import Path

import zxingcpp
from PIL import Image

from core.browser import validate_url


def read_qr_url(path: Path) -> str:
    try:
        with Image.open(path) as image:
            codes = zxingcpp.read_barcodes(image.convert("RGB"), formats=zxingcpp.BarcodeFormat.QRCode)
    except (OSError, Image.DecompressionBombError, ValueError) as exc:
        raise ValueError("图片读取失败，请检查路径和文件格式。") from exc
    urls = {code.text.strip() for code in codes if code.valid}
    if len(urls) != 1:
        raise ValueError("请提供包含一个清晰报名二维码的图片，可裁剪后重试。")
    url = urls.pop()
    validate_url(url)
    return url
