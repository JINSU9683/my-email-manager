from __future__ import annotations

import io

MAX_SIDE = 1600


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


def scan_pages(data: bytes) -> list[bytes]:
    """스캔 PDF의 최대 열 쪽을 비전 입력으로 만든다."""
    import pypdfium2 as pdfium  # type: ignore[import-untyped]

    pdf = pdfium.PdfDocument(data)
    pages = []
    try:
        for i in range(min(10, len(pdf))):
            page = pdf[i]
            bitmap = page.render(scale=2)
            try:
                with bitmap.to_pil() as im:
                    buf = io.BytesIO()
                    im.save(buf, format="PNG")
                    pages.append(to_png(buf.getvalue()))
            finally:
                bitmap.close()
                page.close()
    finally:
        pdf.close()
    return pages
