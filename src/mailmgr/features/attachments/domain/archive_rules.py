"""압축 파일 열기 규칙·안전 상한·처리할 안 파일 선택(순수 도메인, 외부 입출력 없음)."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

MemberStatus = Literal["ok", "encrypted", "too_large", "failed", "nested"]
StoredMemberStatus = Literal["ok", "encrypted", "too_large", "failed", "nested", "not_selected"]
ListingStatus = Literal["ok", "encrypted", "partial", "too_large", "failed"]


# 설계 3절 "안전 상한" 그대로(올릴 때는 회사 PC 실측 근거와 사용자 승인 필요).
@dataclass(frozen=True)
class ArchiveLimits:
    archive_bytes: int = 30 * 2**20
    members: int = 200
    member_bytes: int = 20 * 2**20
    total_bytes: int = 100 * 2**20
    ratio: int = 50
    ratio_min_bytes: int = 2**20
    seconds: float = 30.0
    selected: int = 5


DEFAULT_LIMITS = ArchiveLimits()

# 설계 3절 "처리할 안 파일 고르기" 우선순위(메일 → 문서 → 웹 문서 → 이미지).
PRIORITY: tuple[frozenset[str], ...] = (
    frozenset({"eml", "msg"}),
    frozenset(
        {"pptx", "ppt", "pptm", "docx", "doc", "docm", "xlsx", "xls", "xlsm", "pdf", "txt", "md", "csv"}
    ),
    frozenset({"html", "htm"}),
    frozenset({"png", "jpg", "jpeg", "gif", "bmp", "tif", "tiff", "webp"}),
)

IGNORED_NAMES: frozenset[str] = frozenset({".ds_store", "thumbs.db"})
IGNORED_DIR = "__MACOSX"

_DRIVE_RE = re.compile(r"^[A-Za-z]:")


@dataclass
class MemberInfo:
    ordinal: int
    path: str
    size: int | None
    status: MemberStatus
    data: bytes | None


@dataclass
class Listing:
    kind: str
    status: ListingStatus
    members: list[MemberInfo]


class SelectableMember(Protocol):
    @property
    def ordinal(self) -> int: ...

    @property
    def path(self) -> str: ...

    @property
    def status(self) -> str: ...


def clean_path(raw: str) -> str:
    """경로 구분자를 `/`로 맞추고 드라이브 문자·앞 `/`·`.`·`..` 조각을 지운다."""
    normalized = _DRIVE_RE.sub("", raw.replace("\\", "/"))
    parts = [part for part in normalized.split("/") if part and part not in {".", ".."}]
    return "/".join(parts)


def is_ignored_path(raw: str) -> bool:
    """폴더·`__MACOSX/`·`.DS_Store`·`Thumbs.db` 여부."""
    cleaned = clean_path(raw)
    if not cleaned:
        return True
    parts = cleaned.split("/")
    if any(part == IGNORED_DIR for part in parts):
        return True
    return parts[-1].lower() in IGNORED_NAMES


def _ext(path: str) -> str:
    base = path.rsplit("/", 1)[-1].strip()
    if not base or "." not in base:
        return ""
    stem, ext = base.rsplit(".", 1)
    if not stem or not ext:
        return ""
    return ext.lower()


def priority_of(path: str) -> int | None:
    """우선순위 번호(0이 최우선). 처리 대상 밖이면 None."""
    ext = _ext(path)
    if not ext:
        return None
    for rank, group in enumerate(PRIORITY):
        if ext in group:
            return rank
    return None


def select_members(
    members: Sequence[SelectableMember],
    skip: Callable[[str], bool],
    limit: int = 5,
    *,
    eligible_statuses: Collection[str] = ("ok",),
) -> set[int]:
    """상태가 `eligible_statuses`이고 우선순위 목록에 들며 거르지 않은 항목 중 순위 → 순서로 `limit`개."""
    if limit <= 0:
        return set()
    ranked: list[tuple[int, int]] = []
    for member in members:
        if member.status not in eligible_statuses:
            continue
        if skip(member.path):
            continue
        rank = priority_of(member.path)
        if rank is None:
            continue
        ranked.append((rank, member.ordinal))
    ranked.sort()
    return {ordinal for _, ordinal in ranked[:limit]}
