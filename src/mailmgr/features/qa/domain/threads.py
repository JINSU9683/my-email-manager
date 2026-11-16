"""관련 스레드를 고르는 순수 규칙: 제목 낱말 비교와 순위."""

import re
import unicodedata
from collections.abc import Iterable

MAX_RELATED = 5
# 앞에 붙는 회신·전달 표시. 되풀이해 뗀다.
_PREFIX = re.compile(r"^\s*(?:re|fw|fwd|회신|전달|답장)\s*[:：]\s*", re.IGNORECASE)
_BRACKETS = re.compile(r"[\[\]()<>【】]")
# 어느 제목에나 붙어 무관한 스레드를 잇는 흔한 업무 낱말
_COMMON = frozenset({"요청", "검토", "관련", "공유", "송부", "안내", "회신", "전달", "문의", "건"})
# 순위: 대화 키·첨부로 이어진 스레드를 제목 낱말보다 앞에 둔다.
_BASIS_ORDER = {"conversation": 0, "attachment": 0, "subject": 1}


def subject_tokens(subject: str) -> frozenset[str]:
    text = unicodedata.normalize("NFC", subject or "")
    while True:
        stripped = _PREFIX.sub("", text, count=1)
        if stripped == text:
            break
        text = stripped
    words = re.findall(r"\w+", _BRACKETS.sub(" ", text).casefold())
    return frozenset(w for w in words if len(w) >= 2 and w not in _COMMON)


def subjects_related(a: frozenset[str], b: frozenset[str]) -> bool:
    """겹친 낱말이 2개 이상이거나, 1개 이상이면서 짧은 쪽 낱말의 50% 이상이면 관련이다."""
    shared = len(a & b)
    if shared >= 2:
        return True
    shorter = min(len(a), len(b))
    return shared >= 1 and shorter > 0 and shared * 2 >= shorter


def rank_related[T](items: Iterable[tuple[str, str | None, T]], limit: int = MAX_RELATED) -> list[T]:
    """(근거 종류, 마지막 날짜, 값)을 근거 종류 → 마지막 날짜 최근 순으로 줄 세운다."""
    ordered = sorted(items, key=lambda item: item[1] or "", reverse=True)
    ordered.sort(key=lambda item: _BASIS_ORDER.get(item[0], 2))
    return [value for _, _, value in ordered[:limit]]
