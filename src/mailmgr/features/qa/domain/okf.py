"""직접 탐색의 원본 문서 주소와 이름 맞추기 규칙."""

import posixpath
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

MAIL_DOCUMENT = re.compile(r"m-(\d+)(?:\.a([1-9]\d*)(?:\.z([1-9]\d*))?)?\.md", re.ASCII)
THREAD_DOCUMENT = re.compile(r"t-(\d+)\.md", re.ASCII)


def safe_okf_path(path: str) -> str | None:
    """원본 층의 Markdown 주소만 허용한다."""
    normalized = path.replace("\\", "/")
    relative = PurePosixPath(normalized)
    if (
        len(path) > 1000
        or relative.is_absolute()
        or relative.suffix != ".md"
        or ":" in normalized
        or "\x00" in normalized
        or ".." in relative.parts
        or any(p.casefold() in {"ai", "files"} for p in relative.parts)
    ):
        return None
    if relative.as_posix() == "index.md" or relative.parts[0].casefold() in {"mails", "threads"}:
        return relative.as_posix()
    return None


def thread_path(thread_id: int | None) -> str | None:
    return f"threads/t-{thread_id:06d}.md" if thread_id is not None else None


def mail_document_parts(path: str) -> tuple[int, int | None, int | None] | None:
    """검증한 OKF 경로의 파일 이름에서 메일 번호, 첨부 순서, 압축 안 순서를 읽는다."""
    relative = PurePosixPath(path)
    if not relative.parts or relative.parts[0].casefold() != "mails":
        return None
    match = MAIL_DOCUMENT.fullmatch(relative.name)
    if match is None:
        return None
    mid = int(match[1])
    if not 1 <= mid < 2**63:
        return None
    return (mid, int(match[2]) if match[2] else None, int(match[3]) if match[3] else None)


def mail_document(path: str) -> tuple[int, int | None] | None:
    """검증한 OKF 경로의 파일 이름에서 메일 번호와 첨부 순서를 읽는다."""
    parts = mail_document_parts(path)
    if parts is None:
        return None
    return parts[0], parts[1]


def okf_link(path: str, target: str) -> str:
    return posixpath.normpath(posixpath.join(posixpath.dirname(path), target))


@dataclass(frozen=True)
class OkfName:
    path: str
    type: str
    title: str
    date: str | None
    mail_id: int | None = None
    thread_path: str | None = None
    summary: str | None = None
