"""확장자보다 컨테이너와 내부 콘텐츠 형식을 우선하는 문서 판별."""

from __future__ import annotations

import bz2
import io
import lzma
import zipfile
import zlib
from pathlib import Path
from xml.etree import ElementTree

OFFICE_EXTS = frozenset({"doc", "docx", "docm", "xls", "xlsx", "xlsm", "ppt", "pptx", "pptm"})
OOXML = frozenset({"docx", "xlsx", "xlsm", "pptx"})
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
SEVENZ_MAGIC = b"7z\xbc\xaf\x27\x1c"
GZIP_MAGIC = b"\x1f\x8b"
BZ2_MAGIC = b"BZh"
XZ_MAGIC = b"\xfd7zXZ\x00"
ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
_PEEK_INPUT = 65536
_TAR_PEEK = 512


def _has_tar_magic(chunk: bytes) -> bool:
    return len(chunk) >= 262 and chunk[257:262] == b"ustar"


def _peek_compressed_is_tar(data: bytes, kind: str) -> bool:
    """압축 스트림 앞 512바이트만 풀어 tar(ustar)인지 확인한다."""
    sample = data[:_PEEK_INPUT]
    try:
        if kind == "gz":
            out = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(sample, _TAR_PEEK)
        elif kind == "bz2":
            out = bz2.BZ2Decompressor().decompress(sample, max_length=_TAR_PEEK)
        elif kind == "xz":
            out = lzma.LZMADecompressor().decompress(sample, max_length=_TAR_PEEK)
        else:
            return False
    except (OSError, EOFError, zlib.error, lzma.LZMAError):
        return False
    return _has_tar_magic(out)


def extension(filename: str | None) -> str:
    return Path(filename or "").suffix.lower().lstrip(".")


def ole_type(paths: list[list[str]]) -> str:
    names = {part for path in paths for part in path}
    if {"FileHeader", "BodyText"} <= names:
        return "hwp"
    if {"EncryptionInfo", "EncryptedPackage"} <= names:
        return "encrypted_ooxml"
    if "WordDocument" in names:
        return "doc"
    if names & {"Workbook", "Book"}:
        return "xls"
    if "PowerPoint Document" in names:
        return "ppt"
    if any(name.startswith("__substg1.0_") for name in names):
        return "msg"
    return "unknown_ole"


def sniff(data: bytes, filename: str | None = None) -> str:
    ext = extension(filename)
    if data.startswith(
        (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"BM", b"II*\x00", b"MM\x00*")
    ) or (data.startswith(b"RIFF") and data[8:12] == b"WEBP"):
        return "image"
    if data.startswith(b"%PDF"):
        return "pdf"
    if data.startswith(OLE_MAGIC):
        import olefile  # type: ignore[import-untyped]

        try:
            with olefile.OleFileIO(io.BytesIO(data)) as ole:
                return ole_type(ole.listdir(streams=True, storages=True))
        except (OSError, ValueError):
            return "unknown_ole"
    if data.startswith(b"PK"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as package:
                info = package.getinfo("[Content_Types].xml")
                if info.file_size > 1024 * 1024:
                    return "unknown"
                root = ElementTree.fromstring(package.read(info))  # noqa: S314 - 크기 제한, 외부 엔티티 없음
                types = {node.get("ContentType", "") for node in root}
                for kind, marker in (
                    ("docx", "wordprocessingml.document.main+xml"),
                    ("docx", "word.document.macroEnabled.main+xml"),
                    ("xlsx", "spreadsheetml.sheet.main+xml"),
                    ("xlsm", "sheet.macroEnabled.main+xml"),
                    ("pptx", "presentationml.presentation.main+xml"),
                    ("pptx", "presentation.macroEnabled.main+xml"),
                ):
                    if any(t.endswith(marker) for t in types):
                        return kind
        except (zipfile.BadZipFile, KeyError, OSError, ElementTree.ParseError):
            pass
    if ext in OFFICE_EXTS:
        return "drm_suspect"
    if data.startswith(ZIP_MAGICS):
        return "zip"
    if data.startswith(SEVENZ_MAGIC):
        return "7z"
    if data.startswith(GZIP_MAGIC):
        return "tar" if _peek_compressed_is_tar(data, "gz") else "gz"
    if data.startswith(BZ2_MAGIC):
        return "tar" if _peek_compressed_is_tar(data, "bz2") else "bz2"
    if data.startswith(XZ_MAGIC):
        return "tar" if _peek_compressed_is_tar(data, "xz") else "xz"
    if _has_tar_magic(data):
        return "tar"
    # 서명이 없는 텍스트 형식만 확장자로 보완한다. MIME은 신뢰하지 않는다.
    if ext in {"html", "htm", "txt", "csv", "md", "eml"}:
        return ext
    return "unknown"
