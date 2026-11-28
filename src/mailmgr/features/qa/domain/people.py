"""사람 찾기의 후보 합치기와 결과 한 줄. 저장소를 모르는 순수 함수다(설계: address-book-design.md 5절)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

# 이보다 먼 벡터 후보는 버린다(코사인 거리). 평가 DB 탐침(KURE): 관련 0.54~0.72, 무관 0.78 이상.
PERSON_MAX_DISTANCE = 0.75
RRF_K = 60


@dataclass(frozen=True)
class ContactRecord:
    """주소록 한 사람. 칸은 대상 메일의 자기 서명에서 칸마다 가장 최근 값, evidence는 칸 → 그 메일 번호."""

    address: str
    name: str
    org: str = ""
    dept: str = ""
    title: str = ""
    evidence: Mapping[str, int] = field(default_factory=dict)
    recent_thread: tuple[int, str] | None = None  # 직접 보낸 스레드 중 가장 최근
    busiest_thread: tuple[int, str] | None = None  # 보낸 메일이 가장 많은 스레드(최근 것과 다르게)
    previous: Mapping[str, str] = field(default_factory=dict)  # 바뀐 칸 → 바로 앞 값


def query_tokens(query: str) -> list[str]:
    return list(dict.fromkeys(query.casefold().split()))


def merge_candidates(
    keyword: Sequence[str],
    vector: Sequence[tuple[str, float]],
    exact: Sequence[str],
    *,
    max_distance: float = PERSON_MAX_DISTANCE,
    k: int = RRF_K,
) -> list[str]:
    """정확히 맞은 주소를 앞에, 나머지는 키워드·벡터 순위의 RRF 합 순. 먼 벡터 후보는 버린다."""
    scores: dict[str, float] = {}
    near = [address for address, distance in vector if distance <= max_distance]
    for ranked in (keyword, near):
        for rank, address in enumerate(dict.fromkeys(ranked), 1):
            scores[address] = scores.get(address, 0.0) + 1 / (k + rank)
    first = list(dict.fromkeys(exact))
    # 합이 같으면 키워드 순위가 앞선 쪽(이름·칸 글자가 직접 맞음), 그다음 벡터 순위.
    order = {address: i for i, address in enumerate(dict.fromkeys([*keyword, *near]))}
    rest = sorted((a for a in scores if a not in first), key=lambda a: (-scores[a], order[a]))
    return [*first, *rest]
