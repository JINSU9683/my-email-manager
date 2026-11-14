"""모델 준비 기한은 요청끼리 격리하고 예외·중첩 호출 뒤 복원한다."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from mailmgr.core.embedding import readiness


def test_readiness_budget_counts_elapsed_and_restores_after_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    monkeypatch.setattr(readiness, "monotonic", lambda: now)
    assert readiness.query_readiness_remaining() == 2
    assert not readiness.query_readiness_active()
    with pytest.raises(ValueError), readiness.query_readiness_budget():
        assert readiness.query_readiness_active()
        now += 1.5  # Kiwi 준비·질의 분석에 쓴 시간
        assert readiness.query_readiness_remaining() == 0.5
        with readiness.query_readiness_budget(10):
            assert readiness.query_readiness_remaining() == 0.5
        now += 1
        assert readiness.query_readiness_remaining() == 0
        raise ValueError("검색 취소·실패")
    assert readiness.query_readiness_remaining() == 2
    assert not readiness.query_readiness_active()


def test_readiness_budget_is_isolated_between_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100.0
    monkeypatch.setattr(readiness, "monotonic", lambda: now)
    with ThreadPoolExecutor(max_workers=1) as pool, readiness.query_readiness_budget():
        now += 1.75
        assert readiness.query_readiness_remaining() == 0.25
        assert pool.submit(readiness.query_readiness_remaining).result() == 2
    assert readiness.query_readiness_remaining() == 2


def test_extended_budget_is_not_capped_at_default_two_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100.0
    monkeypatch.setattr(readiness, "monotonic", lambda: now)
    with readiness.query_readiness_budget(15):
        now += 5
        assert readiness.query_readiness_remaining() == 10
        assert readiness.query_readiness_remaining(1) == 1
