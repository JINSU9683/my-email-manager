"""진행 화면의 남은 시간(초기 구축 설계 "지금 단계와 남은 시간").

작업 시작 시각에는 일시정지(사용 중 자동 일시중지 포함) 시간이 섞이므로, 지금 단계의 속도는 진행률 조회 때
서버 메모리에 남긴 최근 표본으로 잰다. 아직 시작하지 않은 물결 단계는 이 PC의 물결 처리 속도(통당 초)와
지난 물결에서 단계마다 쓴 시간 비율로 나눈다. 모두 "약"으로 보이는 값이다.
"""

from __future__ import annotations

import sqlite3
from collections import deque
from collections.abc import Callable, Sequence
from threading import Lock
from time import monotonic

WINDOW_SECONDS = 120.0  # 이보다 오래된 표본은 버린다(일시정지 전 속도가 남지 않게)
MIN_SPAN_SECONDS = 2.0


class LiveRate:
    """작업별 (시각, 처리 수) 표본으로 항목당 초를 잰다. 멈춰 있는 동안의 표본은 지운다."""

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self.clock = clock
        self._samples: dict[int, deque[tuple[float, int]]] = {}
        self._guard = Lock()

    def observe(self, job_id: int, done: int, *, running: bool) -> float | None:
        with self._guard:
            if not running:
                self._samples.pop(job_id, None)
                return None
            now = self.clock()
            samples = self._samples.setdefault(job_id, deque())
            if samples and done < samples[-1][1]:
                samples.clear()
            samples.append((now, done))
            while len(samples) > 1 and now - samples[0][0] > WINDOW_SECONDS:
                samples.popleft()
            start_at, start_done = samples[0]
            if done > start_done and now - start_at >= MIN_SPAN_SECONDS:
                return (now - start_at) / (done - start_done)
            return None


def wave_shares(conn: sqlite3.Connection, kinds: Sequence[str]) -> dict[str, float]:
    """끝난 물결 작업에서 단계마다 쓴 시간 비율. 기록이 없는 단계는 남은 몫을 똑같이 나눈다."""
    spent = {
        str(kind): float(seconds or 0)
        for kind, seconds in conn.execute(
            "SELECT j.kind,SUM((julianday(j.finished_at)-julianday(j.started_at))*86400)"
            " FROM build_step s JOIN job j ON j.id=s.job_id"
            " WHERE json_extract(s.params,'$.wave') IS NOT NULL AND j.state='done'"
            " AND j.started_at IS NOT NULL AND j.finished_at IS NOT NULL GROUP BY j.kind"
        )
    }
    total = sum(spent.get(kind, 0.0) for kind in kinds)
    if total <= 0:
        return {kind: 1 / len(kinds) for kind in kinds}
    return {kind: spent.get(kind, 0.0) / total for kind in kinds}


def ready_seconds(
    *,
    phase: str,
    wave_kinds: Sequence[str],
    current_kind: str | None,
    current_eta: float | None,
    current_fraction_left: float | None,
    mails: int,
    seconds_per_mail: float,
    shares: dict[str, float],
) -> float | None:
    """검색 시작(첫 물결 색인 완료)까지 남은 초.

    첫 배치 고르기 중이면 그 단계 남은 시간 + 물결 전체, 물결 중이면 지금 단계 남은 시간 + 뒤 단계 몫이다.
    지금 단계의 실측 속도가 없으면 그 단계 몫에 남은 비율을 곱한다.
    """
    wave = mails * seconds_per_mail
    if phase == "first_batch":
        return (current_eta or 0.0) + wave
    if phase != "wave" or current_kind is None or current_kind not in wave_kinds:
        return None
    index = list(wave_kinds).index(current_kind)
    later = sum(shares.get(kind, 0.0) for kind in wave_kinds[index + 1 :]) * wave
    if current_eta is not None:
        return current_eta + later
    left = 1.0 if current_fraction_left is None else current_fraction_left
    return shares.get(current_kind, 0.0) * wave * left + later
