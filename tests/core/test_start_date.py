"""가져오기 시작일 설정과 경계(수집 설계 "가져오기 시작일")."""

from __future__ import annotations

from datetime import date, timedelta, timezone
from pathlib import Path

import pytest

from mailmgr.core.config import ConfigStore
from mailmgr.core.config.start_date import (
    cutoff_utc,
    in_range,
    load_cutoff,
    load_start_date,
    save_start_date,
)

KST = timezone(timedelta(hours=9))


def test_unset_means_everything(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    assert load_start_date(config) is None
    assert load_cutoff(config) is None
    assert in_range(None, None)
    assert in_range("2001-01-01T00:00:00Z", None)


def test_save_round_trip_and_clear(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    save_start_date(config, date(2025, 1, 1))
    assert load_start_date(config) == date(2025, 1, 1)
    assert config.get("capture.start_date") == "2025-01-01"
    save_start_date(config, None)
    assert load_start_date(config) is None


def test_cutoff_is_local_midnight_in_utc() -> None:
    # 한국 시각 2025-01-01 00:00은 UTC 2024-12-31 15:00이다.
    assert cutoff_utc(date(2025, 1, 1), KST) == "2024-12-31T15:00:00Z"
    assert cutoff_utc(None, KST) is None


@pytest.mark.parametrize(
    ("stamp", "inside"),
    [
        ("2024-12-31T15:00:00Z", True),  # 경계 그 시각은 포함
        ("2024-12-31T14:59:59Z", False),
        ("2026-11-26T09:00:00Z", True),
        (None, False),  # 시작일이 있으면 날짜 없는 메일은 기간 밖
        ("", False),
    ],
)
def test_in_range_compares_received_then_sent_stamp(stamp: str | None, inside: bool) -> None:
    assert in_range(stamp, "2024-12-31T15:00:00Z") is inside


def test_broken_value_in_file_is_ignored(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    (tmp_path / "settings.yaml").write_text(
        "version: 1\ncapture:\n  start_date: '2025-13-40'\n", encoding="utf-8"
    )
    assert load_start_date(config) is None
