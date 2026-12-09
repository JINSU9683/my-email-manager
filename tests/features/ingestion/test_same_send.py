from datetime import UTC, datetime, timedelta

import pytest

from mailmgr.features.ingestion.domain.same_send import Send, same_restorations, unique_send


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


_AT = datetime(2026, 8, 18, 23, 25, tzinfo=UTC)
_BODY = "PE에 필요한 핀 배열은 첨부 위치와 함께 보시면 됩니다."
_SIG = "최민재 책임연구원\nT. 031-000-2423"


@pytest.mark.parametrize(
    ("other", "other_signature", "expected"),
    [
        (Send("RE: 핀 배열", "최민재", "minjae@example.test", _AT, f"{_BODY}\n\n{_SIG}"), _SIG, [2]),
        (Send("핀 배열", "최민재", "MINJAE@example.test", _AT, f"**{_BODY}**\n| {_SIG} |"), "", [2]),
        (Send("핀 배열", "최민재", None, _AT, _BODY), "", [2]),  # 이름만: 후보에서 주소가 하나
        (Send("핀 배열", "최민재", "minjae@example.test", _AT + timedelta(minutes=1), _BODY), "", []),
        (Send("핀 배열", "최민재", "minjae@example.test", _AT, _BODY + " 다음 주"), "", []),
        (Send("핀 배열 회의", "최민재", "minjae@example.test", _AT, _BODY), "", []),
        (Send("핀 배열", "최민수", "minsu@example.test", _AT, _BODY), "", []),
    ],
    ids=["signature", "shape", "name-only", "time", "body", "title", "sender"],
)
def test_same_restorations_allow_quote_shape_and_signature_only(other, other_signature, expected):
    send = Send("핀 배열", "최민재", "minjae@example.test", _AT, f"{_BODY}\n{_SIG}")
    assert same_restorations(send, _SIG, [(2, other, other_signature)]) == expected
