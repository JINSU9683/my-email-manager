from __future__ import annotations

import io
import struct
import zipfile

import pytest
from pptx import Presentation
from pptx.util import Inches

from mailmgr.features.attachments.adapters.extract import extract
from mailmgr.features.attachments.adapters.sniff import OLE_MAGIC, sniff


def test_pptx_wrong_extension_reads_shapes_table_notes_in_order() -> None:
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    slide.shapes.add_textbox(0, 0, Inches(2), Inches(1)).text = "첫 슬라이드"
    slide.shapes.add_table(1, 2, 0, 0, Inches(3), Inches(1)).table.cell(0, 0).text = "표 값"
    slide.notes_slide.notes_text_frame.text = "발표자 노트"
    prs.slides.add_slide(prs.slide_layouts[6]).shapes.add_textbox(0, 0, 100, 100).text = "두 번째"
    buf = io.BytesIO()
    prs.save(buf)
    got = extract(buf.getvalue(), "wrong.xlsx", None)
    assert got.status == "done"
    assert got.detected_type == "pptx"
    assert got.text.index("첫 슬라이드") < got.text.index("표 값") < got.text.index("발표자 노트")
    assert got.text.index("발표자 노트") < got.text.index("두 번째")


@pytest.mark.parametrize("ext", ["doc", "xls", "ppt", "docx", "xlsx", "pptx"])
def test_drm_wrapper_is_queued(ext: str) -> None:
    got = extract(b"Company DRM wrapper", f"sample.{ext}", None)
    assert got.status == "needs_office"
    assert got.detected_type == "drm_suspect"


def test_broken_ooxml_falls_back_to_office() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "[Content_Types].xml",
            '<Types><Override ContentType="application/vnd.openxmlformats-officedocument.'
            'wordprocessingml.document.main+xml" /></Types>',
        )
    got = extract(buf.getvalue(), "unknown.bin", None)
    assert got.status == "needs_office"
    assert got.detected_type == "docx"


def minimal_ole(names: list[str]) -> bytes:
    """스트림 내용 없이 디렉터리와 FAT만 있는 유효한 CFB v3 샘플."""
    free, end = 0xFFFFFFFF, 0xFFFFFFFE
    header = bytearray(512)
    header[:8] = OLE_MAGIC
    struct.pack_into("<HHHHH", header, 24, 0x3E, 3, 0xFFFE, 9, 6)
    struct.pack_into("<IIIIIIIII", header, 40, 0, 1, 1, 0, 4096, end, 0, end, 0)
    struct.pack_into("<109I", header, 76, 0, *([free] * 108))
    fat = struct.pack("<128I", 0xFFFFFFFD, end, *([free] * 126))
    directory = bytearray(512)
    for index, name in enumerate(["Root Entry", *names]):
        offset = index * 128
        raw = (name + "\0").encode("utf-16le")
        directory[offset : offset + len(raw)] = raw
        struct.pack_into(
            "<HBBIII",
            directory,
            offset + 64,
            len(raw),
            5 if index == 0 else 2,
            1,
            free,
            index + 1 if index and index < len(names) else free,
            1 if index == 0 and names else free,
        )
        struct.pack_into("<I", directory, offset + 116, end)
    return bytes(header) + fat + bytes(directory)


@pytest.mark.parametrize(
    "names,kind",
    [
        (["WordDocument"], "doc"),
        (["Workbook"], "xls"),
        (["Book"], "xls"),
        (["PowerPoint Document"], "ppt"),
        (["EncryptionInfo", "EncryptedPackage"], "encrypted_ooxml"),
        (["__substg1.0_0037001F"], "msg"),
        (["FileHeader", "BodyText"], "hwp"),
        (["Other"], "unknown_ole"),
    ],
)
def test_ole_directory_bytes_override_extension(names: list[str], kind: str) -> None:
    assert sniff(minimal_ole(names), "wrong.docx") == kind


def test_hwp_unsupported_and_unknown_ole_office_only() -> None:
    assert extract(minimal_ole(["FileHeader", "BodyText"]), "wrong.doc", None).extractor == "hwp"
    data = minimal_ole(["Other"])
    assert extract(data, "wrong.xls", None).status == "needs_office"
    assert extract(data, "unknown.bin", None).status == "unsupported"
    assert sniff(b"%PDF-1.7\n", "wrong.doc") == "pdf"
