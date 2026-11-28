"""기간 정리: 첫 문장 원문 고르기와 고르기 응답 읽기."""

import pytest

from mailmgr.features.qa.domain.digest import opening_sentence, parse_rank


@pytest.mark.parametrize(
    "body,expected",
    [
        (
            "박지훈 책임님,\n\n안녕하세요. 표서아입니다.\n\n9월 실 회의 안건을 9월 7일까지 제출해 주세요.",
            "9월 실 회의 안건을 9월 7일까지 제출해 주세요.",
        ),
        (
            "납품은 11월 20일로 확정되었습니다. 검수는 그 다음 주에 진행합니다.",
            "납품은 11월 20일로 확정되었습니다.",
        ),
        ("> 이전 메일 인용\n\n확인했습니다.", "확인했습니다."),
        ("Hi all,\n\nThe proto build moved to Sep 7.", "The proto build moved to Sep 7."),
        ("박 책임님, 안녕하세요.\n\n재시험 일정을 공유드립니다.", "재시험 일정을 공유드립니다."),
        (
            "곽민지 매니저님, 그린로드모빌리티 전혜수입니다. 충전 중단이 재발했습니다.",
            "충전 중단이 재발했습니다.",
        ),
        ("함 책임님, 재시험 일정 확인했습니다.", "재시험 일정 확인했습니다."),
        ("", None),
        ("안녕하세요.\n감사합니다.", None),
    ],
)
def test_opening_sentence_skips_greetings_and_quotes(body, expected):
    assert opening_sentence(body) == expected


def test_opening_sentence_is_a_verbatim_slice_of_at_most_80_chars():
    body = "가" * 200
    sentence = opening_sentence(body)
    assert sentence == "가" * 80 and sentence in body


@pytest.mark.parametrize(
    "text,expected",
    [
        ('{"threads":[3,1,3,9,0,2]}', [3, 1, 2]),
        ('{"threads":[]}', []),
    ],
)
def test_parse_rank_keeps_known_numbers_once_in_order(text, expected):
    assert parse_rank(text, 5) == expected


@pytest.mark.parametrize("text", ["", "[1,2]", '{"threads":"1"}', '{"threads":[true]}'])
def test_parse_rank_rejects_bad_shapes(text):
    with pytest.raises(ValueError):
        parse_rank(text, 5)
