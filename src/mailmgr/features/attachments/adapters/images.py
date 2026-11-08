"""이미지 크기 읽기와 비전 모델 입력 준비(Pillow)."""

from __future__ import annotations

import io

MAX_SIDE = 1600  # 비전 모델 입력의 긴 변. 샘플 내용 이미지는 800px 안팎이다


def image_size(data: bytes) -> tuple[int, int] | None:
    """크기를 읽지 못하면(WMF·손상 파일 등) None."""
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(data)) as im:
            return int(im.width), int(im.height)
    except (UnidentifiedImageError, OSError, ValueError):
        return None


def to_png(data: bytes, max_side: int = MAX_SIDE) -> bytes:
    """비전 모델에 보낼 PNG. 긴 변을 줄이고 투명 배경은 흰색으로 채운다."""
    from PIL import Image

    with Image.open(io.BytesIO(data)) as im:
        im.load()
        if im.mode in ("RGBA", "LA", "P"):
            rgba = im.convert("RGBA")
            out = Image.new("RGB", rgba.size, "white")
            out.paste(rgba, mask=rgba.getchannel("A"))
        else:
            out = im.convert("RGB")
    if max(out.size) > max_side:
        out.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()
