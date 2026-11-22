"""직접 탐색의 원본 문서 주소와 이름 맞추기 규칙."""

import fnmatch
import posixpath
import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from pathlib import PurePosixPath
from typing import Any

MAIL_DOCUMENT = re.compile(r"m-(\d+)(?:\.a([1-9]\d*))?\.md", re.ASCII)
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


def okf_link(path: str, target: str) -> str:
    return posixpath.normpath(posixpath.join(posixpath.dirname(path), target))


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", value).casefold())


def glob_matcher(pattern: str) -> Callable[[str], bool]:
    # fnmatch의 대괄호 구문만 막고, 연속 와일드카드의 역추적을 피하는 변환을 재사용한다.
    match = re.compile(fnmatch.translate(_normalize(pattern).replace("[", "[[]"))).fullmatch
    return lambda value: match(_normalize(value)) is not None


@dataclass(frozen=True)
class OkfName:
    path: str
    type: str
    title: str
    date: str | None
    mail_id: int | None = None
    thread_path: str | None = None


def find_names(
    names: Iterable[OkfName], pattern: str, *, path: str = "*", kind: str = "all"
) -> tuple[int, list[dict[str, Any]]]:
    title_matches = glob_matcher(pattern)
    path_matches = glob_matcher(path.replace("\\", "/"))
    documents = {doc.path: doc for doc in names if safe_okf_path(doc.path)}
    matched = sorted(
        (
            doc
            for doc in documents.values()
            if (kind == "all" or doc.type == kind) and path_matches(doc.path) and title_matches(doc.title)
        ),
        key=lambda doc: (doc.date or "", doc.mail_id or 0, doc.path),
        reverse=True,
    )
    groups: dict[str, list[OkfName]] = defaultdict(list)
    for doc in matched:
        if doc.type == "mail" and doc.thread_path and safe_okf_path(doc.thread_path):
            groups[doc.thread_path].append(doc)

    results = []
    for doc in matched:
        thread_path = doc.thread_path
        group = groups.get(thread_path or "", []) if doc.type == "mail" else []
        if thread_path and len(group) > 1:
            if doc != group[0]:
                continue
            thread = replace(
                doc,
                path=thread_path,
                type="thread",
                title=documents.get(thread_path, doc).title,
                thread_path=None,
            )
            results.append(dict(**asdict(thread), matched_mails=len(group), last_mail_path=doc.path))
        elif doc.type == "thread" and len(groups.get(doc.path, [])) > 1:
            continue
        else:
            results.append(asdict(doc))
        if len(results) == 50:
            break
    return len(matched), results
