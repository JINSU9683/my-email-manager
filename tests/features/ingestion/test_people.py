"""사람 해석기 하나(일반화 3단계): `[mailto:]` 주소와 대리 발송(On Behalf Of)을 읽는다.

수집 설계 "4. 인용 분리".
"""

from __future__ import annotations

from datetime import datetime

import pytest

from mailmgr.features.ingestion.domain.people import Person, parse_people, parse_person, parse_sender
from mailmgr.features.ingestion.domain.quotes import parse_header


@pytest.mark.parametrize(
    ("value", "name", "address"),
    [
        ("가상인 <sender@example.test>", "가상인", "sender@example.test"),
        ('"가상인 책임" <Sender@Example.test>', "가상인 책임", "sender@example.test"),
        ("가상인 < sender@example.test >", "가상인", "sender@example.test"),
        ("sender@example.test", None, "sender@example.test"),
        ("가상인 책임연구원 가상팀", "가상인 책임연구원 가상팀", None),
        # Outlook 평문 회신의 주소 표기
        ("가상인 [mailto:sender@example.test]", "가상인", "sender@example.test"),
        ("Doe, Jane [mailto:jane@example.test]", "Doe, Jane", "jane@example.test"),
        ("가상인 <mailto:sender@example.test>", "가상인", "sender@example.test"),
        ("sender@example.test [mailto:sender@example.test]", None, "sender@example.test"),
    ],
)
def test_parse_person(value: str, name: str | None, address: str | None) -> None:
    assert parse_person(value) == Person(name, address)


def test_parse_people_splits_after_mailto_brackets() -> None:
    people = parse_people("가상인 [mailto:a@example.test], 둘째 [mailto:b@example.test]")
    assert [p.address for p in people] == ["a@example.test", "b@example.test"]
    assert [p.name for p in parse_people("가상인; Doe, Jane")] == ["가상인", "Doe, Jane"]


@pytest.mark.parametrize(
    ("value", "sender", "representing"),
    [
        (
            "가상인 책임연구원 가상팀 On Behalf Of Doe, Jane",
            Person("가상인 책임연구원 가상팀", None),
            Person("Doe, Jane", None),
        ),
        (
            "가상인 <sender@example.test> on behalf of 담당자 <owner@example.test>",
            Person("가상인", "sender@example.test"),
            Person("담당자", "owner@example.test"),
        ),
        (
            "가상인 [mailto:sender@example.test] On Behalf Of 담당자 [mailto:owner@example.test]",
            Person("가상인", "sender@example.test"),
            Person("담당자", "owner@example.test"),
        ),
    ],
)
def test_on_behalf_of_splits_sender_and_representing(
    value: str, sender: Person, representing: Person
) -> None:
    parsed = parse_sender(value)
    assert (parsed.person, parsed.representing) == (sender, representing)


def test_sender_parenthesized_timestamp_goes_to_date_parser() -> None:
    parsed = parse_sender('"가상인 책임연구원 가상팀" <sender@example.test> (2026-01-05 오전 9:30)')
    assert parsed.person == Person("가상인 책임연구원 가상팀", "sender@example.test")
    assert parsed.when is not None and parsed.when.local == datetime(2026, 1, 5, 9, 30)


def test_header_keeps_representing_name_apart_from_sender() -> None:
    header = parse_header(
        "From: 가상인 책임연구원 가상팀 On Behalf Of Doe, Jane\n"
        "Sent: 없음\n"
        "To: 독자 연구원 가상팀\n"
        "Subject: FW: Virtual status meeting"
    )
    assert header.sender_name == "가상인 책임연구원 가상팀"
    assert header.sender_representing == Person("Doe, Jane", None)
    assert header.sent_absent


def test_header_reads_mailto_people() -> None:
    header = parse_header(
        "From: 가상인 [mailto:sender@example.test]\n"
        "Sent: Monday, November 9, 2026 3:38 PM\n"
        "To: 독자 [mailto:reader@example.test]; 둘째 [mailto:second@example.test]\n"
        "Subject: 견적 요청"
    )
    assert (header.sender_name, header.sender_address) == ("가상인", "sender@example.test")
    assert [p.address for p in header.to] == ["reader@example.test", "second@example.test"]
