"""파생 문서의 안전한 경로·텍스트·원자적 출력."""

from __future__ import annotations

import mimetypes
import os
import re
import shutil
import tempfile
from pathlib import Path

from mailmgr.core.store.blobs import BlobStore


def extension(filename: str | None, mime: str | None) -> str:
    ext = (filename or "").replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)
    candidate = ext[-1].lower() if len(ext) == 2 else ""
    if re.fullmatch(r"[a-z0-9]{1,8}", candidate):
        return "." + candidate
    guessed = mimetypes.guess_extension((mime or "").split(";", 1)[0].lower()) or ""
    return guessed if re.fullmatch(r"\.[a-zA-Z0-9]{1,8}", guessed) else ""


def file_rel(blob_hash: str, filename: str | None, mime: str | None) -> str:
    if not re.fullmatch(r"[a-f0-9]{64}", blob_hash):
        raise ValueError("잘못된 원본 해시")
    return f"files/{blob_hash[:2]}/{blob_hash}{extension(filename, mime)}"


def expose(
    root: Path, blobs: BlobStore, blob_hash: str, filename: str | None, mime: str | None
) -> str | None:
    source = blobs.path_for(blob_hash)
    if not source.is_file():
        return None
    rel = file_rel(blob_hash, filename, mime)
    target = root / rel
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            target.hardlink_to(source)
        except OSError:
            fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
            os.close(fd)
            try:
                shutil.copyfile(source, temporary)
                Path(temporary).replace(target)
            finally:
                Path(temporary).unlink(missing_ok=True)
    return rel


def label(text: str) -> str:
    return re.sub(r"[\[\]`\r\n<>]", "", text).replace("|", "\\|")


def clean(text: str, demote: int = 0) -> str:
    """모든 입력 링크는 글자로 바꾸고 생성 코드만 검증된 상대 링크를 추가한다."""
    text = re.sub(r"<https?://[^>]*>", "", text, flags=re.I)
    text = re.sub(r"<!--.*?-->|</?[a-zA-Z][^>]*>", "", text, flags=re.S)
    text = re.sub(r"!?\[([^\]]*)\]\([^\n]*?\)(?:\))?", r"\1", text)
    # 중첩 대괄호·여러 줄 등 첫 패턴 밖의 링크도 주소를 남기지 않는다.
    text = re.sub(r"\]\([^)]*\)", "]", text)
    text = re.sub(r"(?m)^\s*\[[^\]]+\]:\s*\S+.*$", "", text)
    text = re.sub(r"!?\[([^\]]+)\]\[[^\]]*\]", r"\1", text)
    text = re.sub(r"\b(?:https?|ftp|file|javascript|vbscript|data):[^\s<>]+", "", text, flags=re.I)
    if demote:
        text = re.sub(r"(?m)^(#{1,6})\s", lambda m: "#" * min(6, len(m[1]) + demote) + " ", text)
    return text


def write(path: Path, content: str) -> None:
    data = content.encode("utf-8")
    if path.is_file() and path.read_bytes() == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(data)
        Path(tmp).replace(path)
    finally:
        Path(tmp).unlink(missing_ok=True)
