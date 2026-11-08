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
