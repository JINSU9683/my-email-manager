"""메일·스레드 번호 표기(mail:1096, thread:475)와 인자 풀기."""

import pytest

from mailmgr.features.qa.domain.refs import Ref, mail_ref, parse_ref, thread_ref


def test_refs_are_written_with_their_kind():
    assert mail_ref(1096) == "mail:1096"
    assert thread_ref(475) == "thread:475"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("mail:1096", Ref("mail", 1096)),
        (" thread:475 ", Ref("thread", 475)),
        ("Mail:7", Ref("mail", 7)),
        # 예전 꼴: 숫자, 숫자 글자, 목록 줄의 #번호는 메일 번호로 받는다.
        (1096, Ref("mail", 1096)),
        ("1096", Ref("mail", 1096)),
        ("#1096", Ref("mail", 1096)),
    ],
)
def test_parse_ref_accepts_kinds_and_old_forms(value, expected):
    assert parse_ref(value) == expected


@pytest.mark.parametrize("value", ["mail:0", "mail:x", "person:3", "thread:", "", True, 0, -3, 1.5, "EG250A"])
def test_parse_ref_rejects_other_values(value):
    with pytest.raises(ValueError):
        parse_ref(value)
