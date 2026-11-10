"""첨부·이미지 규칙(첨부와 이미지 텍스트화 설계). 입출력 없는 순수 함수다."""

from __future__ import annotations

from mailmgr.core.markdown import md_table as md_table

DECOR_MAX_AREA = 40_000  # 픽셀. 샘플 서명 로고는 240x64(15,360), 가장 작은 내용 이미지는 408x396
DECOR_MIN_SIDE = 48
SCAN_MIN_CHARS_PER_PAGE = 20  # 쪽당 이보다 글자가 적으면 텍스트 층이 없는 스캔본으로 본다

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff"})
DOC_EXTS = frozenset(
    {
        ".doc",
        ".docx",
        ".docm",
        ".xls",
        ".xlsx",
        ".xlsm",
        ".ppt",
        ".pptx",
        ".pptm",
        ".pdf",
        ".html",
        ".htm",
        ".txt",
        ".csv",
        ".md",
        ".eml",
        ".msg",
    }
)


def is_decorative(width: int, height: int) -> bool:
    return width * height < DECOR_MAX_AREA or min(width, height) < DECOR_MIN_SIDE


def kind_of(filename: str | None, mime: str | None) -> str:
    """`image`, `document`, `other`."""
    name = (filename or "").lower()
    ext = name[name.rfind(".") :] if "." in name else ""
    if ext in IMAGE_EXTS or (mime or "").lower().startswith("image/"):
        return "image"
    if ext in DOC_EXTS:
        return "document"
    return "other"


def trim_grid(rows: list[list[str]]) -> list[list[str]]:
    """빈 행과 오른쪽 빈 열을 잘라 낸다."""
    rows = [r for r in rows if any(v.strip() for v in r)]
    if not rows:
        return []
    last = max((max((i for i, v in enumerate(r) if v.strip()), default=-1) for r in rows), default=-1)
    return [r[: last + 1] for r in rows]
