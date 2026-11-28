"""사람 조건 값 읽기: 이름·주소 일부, me, 앞의 !(제외)."""

import pytest

from mailmgr.features.qa.domain.person_filter import PersonFilter, parse_person


@pytest.mark.parametrize(
    "value,expected",
    [
        ("Kim", PersonFilter("kim", me=False, negate=False)),
        (" me ", PersonFilter("", me=True, negate=False)),
        ("ME", PersonFilter("", me=True, negate=False)),
        ("!me", PersonFilter("", me=True, negate=True)),
        ("! @Voltmobility.example", PersonFilter("@voltmobility.example", me=False, negate=True)),
        ("메이", PersonFilter("메이", me=False, negate=False)),
    ],
)
def test_parse_person_reads_text_me_and_negation(value, expected):
    assert parse_person(value) == expected


@pytest.mark.parametrize("value", [None, "", "  ", "!", " ! "])
def test_empty_person_values_are_no_condition(value):
    assert parse_person(value) is None
