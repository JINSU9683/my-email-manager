"""인용한 사람의 시간대: 머리 시각 앞뒤 근거(수집 설계 "인용한 사람의 시간대 후보", 2026-12-09 사용자 결정).

사람의 메일 프로그램 시간대는 출장·서머타임으로 시기마다 달라진다. 그래서 그 사람의 근거(전송 헤더 Date,
그 사람이 쓴 시간대 있는 인용 머리) 전체가 아니라, 머리 시각 바로 앞·바로 뒤의 근거만 본다.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

from mailmgr.features.ingestion.domain.quotes import QuoteHeader, Segment, header_writers


@dataclass(frozen=True)
class TzPoint:
    """시간대 근거 하나: 그 시각(UTC)에 그 사람이 쓴 시간대(UTC에서 동쪽으로 분)."""

    at: datetime
    offset: int
    transport: bool = False  # 전송 헤더 Date 근거(아니면 그 사람이 쓴 인용 머리)
    mail_id: int | None = None  # 근거가 나온 메일


def nearest(points: Iterable[TzPoint], at: datetime) -> list[TzPoint]:
    """`at` 바로 앞(같거나 이른 것 중 가장 늦은 시각)과 바로 뒤(늦은 것 중 가장 이른 시각)의 근거.

    같은 시각의 근거는 모두 넣는다.
    """
    pts = list(points)
    before = [p for p in pts if p.at <= at]
    after = [p for p in pts if p.at > at]
    out: list[TzPoint] = []
    if before:
        last = max(p.at for p in before)
        out += [p for p in before if p.at == last]
    if after:
        first = min(p.at for p in after)
        out += [p for p in after if p.at == first]
    return out


def agreed_offset(near: list[TzPoint], *, need_transport: bool = False) -> int | None:
    """앞뒤 근거의 시간대가 하나일 때 그 시간대. `need_transport`면 전송 헤더 근거가 하나 이상 있어야 한다."""
    offsets = {p.offset for p in near}
    if len(offsets) != 1:
        return None
    if need_transport and not any(p.transport for p in near):
        return None
    return next(iter(offsets))


def changes_decisions(others: list[TzPoint], new: TzPoint, pc_offset: int) -> bool:
    """새 근거가 그 앞뒤 구간 머리의 판단(잇기 후보 시간대, 복원 시각 시간대)을 바꿀 수 있는가.

    새 근거 바로 앞 구간과 바로 뒤 구간의 머리마다, 새 근거가 없을 때와 있을 때의 앞뒤 근거로 판단을 견준다.
    PC 시간대와 같은 시간대는 근거 없음과 같은 판단이다.
    """
    same = [p for p in others if p.at == new.at]
    lo = _group([p for p in others if p.at < new.at], latest=True)
    hi = _group([p for p in others if p.at > new.at], latest=False)

    def decide(pts: list[TzPoint]) -> tuple[int | None, int | None]:
        def plain(x: int | None) -> int | None:
            return None if x == pc_offset else x

        return plain(agreed_offset(pts)), plain(agreed_offset(pts, need_transport=True))

    without = [lo + same, same + hi] if same else [lo + hi, lo + hi]
    with_new = [[*lo, *same, new], [*same, new, *hi]]
    return any(decide(a) != decide(b) for a, b in zip(without, with_new, strict=True))


def _group(points: list[TzPoint], *, latest: bool) -> list[TzPoint]:
    if not points:
        return []
    edge = max(p.at for p in points) if latest else min(p.at for p in points)
    return [p for p in points if p.at == edge]


def affected_span(others: list[TzPoint], new: TzPoint) -> tuple[datetime | None, datetime | None]:
    """새 근거로 판단이 바뀔 수 있는 머리 시각 구간: 새 근거 바로 앞 근거 ~ 바로 뒤 근거(없으면 끝까지)."""
    before = [p.at for p in others if p.at < new.at]
    after = [p.at for p in others if p.at > new.at]
    return (max(before) if before else None, min(after) if after else None)


def header_point(header: QuoteHeader, mail_id: int | None = None) -> TzPoint | None:
    """시간대가 적힌 머리 하나를 근거로: 그 머리의 시각과 시간대."""
    if header.sent_local is None or header.sent_offset is None:
        return None
    zone = timezone(timedelta(minutes=header.sent_offset))
    return TzPoint(header.sent_local.replace(tzinfo=zone).astimezone(UTC), header.sent_offset, False, mail_id)


def written_points(
    sender: str | None, segments: list[Segment], mail_id: int | None = None
) -> dict[str, list[TzPoint]]:
    """사람(주소)마다 그 사람이 이 메일 안에서 쓴 시간대 있는 인용 머리(근거)."""
    out: dict[str, list[TzPoint]] = {}
    for seg, writer in zip(segments, header_writers(sender, segments), strict=True):
        if writer and seg.header is not None and (point := header_point(seg.header, mail_id)) is not None:
            out.setdefault(writer, []).append(point)
    return out
