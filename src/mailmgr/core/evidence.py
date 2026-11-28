"""찾은 출처가 어떤 정답 번호에 해당하는지 판정한다."""

from collections.abc import Iterable, Mapping, Set

type EvidenceAliases = Mapping[int, Set[int]]


def matched_ids(found: Iterable[int], expected: Set[int], aliases: EvidenceAliases | None = None) -> set[int]:
    ids = set(found)
    matched = ids & expected
    if aliases:
        for mid in ids:
            matched.update(expected.intersection(aliases.get(mid, ())))
    return matched
