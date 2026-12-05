from datetime import UTC, datetime, timedelta

import pytest

from mailmgr.features.ingestion.domain.same_send import Send, unique_send


@pytest.mark.parametrize(
    ("seconds", "address", "expected"),
    [
        (360, "hana@example.test", 2),
        (361, "hana@example.test", None),
        (360, "different@example.test", None),
    ],
)
def test_unique_send_requires_body_sender_title_and_window(seconds, address, expected):
    sent_at = datetime(2026, 8, 1, tzinfo=UTC)
    first = Send("시험 일정", "하나", "hana@example.test", sent_at, "시험 순서는 참석 확인 후 공유합니다.")
    second = Send(first.subject, first.name, address, sent_at + timedelta(seconds=seconds), first.body)
    assert unique_send(first, [(2, second)]) == expected


def test_unique_send_requires_one_candidate():
    sent = Send(
        "시험 일정",
        "하나",
        "hana@example.test",
        datetime(2026, 8, 1, tzinfo=UTC),
        "시험 순서는 참석 확인 후 공유합니다.",
    )
    assert unique_send(sent, [(2, sent), (3, sent)]) is None
