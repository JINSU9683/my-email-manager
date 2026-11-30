"""진행 화면의 남은 시간(초기 구축 설계 "지금 단계와 남은 시간")."""

from __future__ import annotations

import pytest

from mailmgr.app.build.eta import LiveRate, ready_seconds

WAVE = ("ingestion.normalize", "triage.classify", "search.index")


def test_live_rate_measures_recent_progress_only() -> None:
    now = [0.0]
    rate = LiveRate(clock=lambda: now[0])
    assert rate.observe(1, 0, running=True) is None
    now[0] = 1.0
    assert rate.observe(1, 5, running=True) is None  # 2초 미만은 재지 않는다
    now[0] = 4.0
    assert rate.observe(1, 20, running=True) == pytest.approx(0.2)
    # 멈춘 동안의 시간은 속도에 섞이지 않는다.
    assert rate.observe(1, 20, running=False) is None
    now[0] = 1000.0
    assert rate.observe(1, 20, running=True) is None
    now[0] = 1010.0
    assert rate.observe(1, 30, running=True) == pytest.approx(1.0)


def test_live_rate_drops_samples_older_than_window() -> None:
    now = [0.0]
    rate = LiveRate(clock=lambda: now[0])
    rate.observe(1, 0, running=True)
    now[0] = 100.0
    rate.observe(1, 100, running=True)
    now[0] = 200.0
    # 0초 표본은 창(120초) 밖이라 100초~200초 사이(10통)로 잰다.
    assert rate.observe(1, 110, running=True) == pytest.approx(10.0)


def test_ready_during_first_batch_adds_whole_wave() -> None:
    shares = dict.fromkeys(WAVE, 1 / 3)
    common = dict(wave_kinds=WAVE, mails=200, seconds_per_mail=2.0, shares=shares)
    assert ready_seconds(
        phase="first_batch",
        current_kind="ingestion.first_batch",
        current_eta=30.0,
        current_fraction_left=None,
        **common,  # type: ignore[arg-type]
    ) == pytest.approx(430.0)


def test_ready_during_wave_uses_live_eta_then_later_shares() -> None:
    shares = {"ingestion.normalize": 0.1, "triage.classify": 0.8, "search.index": 0.1}
    common = dict(wave_kinds=WAVE, mails=100, seconds_per_mail=2.0, shares=shares)
    live = ready_seconds(
        phase="wave",
        current_kind="triage.classify",
        current_eta=50.0,
        current_fraction_left=0.5,
        **common,  # type: ignore[arg-type]
    )
    assert live == pytest.approx(50.0 + 0.1 * 200)
    guessed = ready_seconds(
        phase="wave",
        current_kind="triage.classify",
        current_eta=None,
        current_fraction_left=0.5,
        **common,  # type: ignore[arg-type]
    )
    assert guessed == pytest.approx(0.8 * 200 * 0.5 + 0.1 * 200)
    assert (
        ready_seconds(
            phase="rest",
            current_kind=None,
            current_eta=None,
            current_fraction_left=None,
            **common,  # type: ignore[arg-type]
        )
        is None
    )
