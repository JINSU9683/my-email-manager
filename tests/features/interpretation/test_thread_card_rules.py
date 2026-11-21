import json
from dataclasses import replace

import pytest

from mailmgr.features.interpretation.domain import thread_card as rules
from mailmgr.features.interpretation.domain.thread_card import (
    Line,
    Member,
    assemble,
    build_card,
    check_reply,
    fingerprint,
    keep_lines,
    rule_card,
    sanitize,
    wrap,
)


def member(n=1, source="납기는 9월 12일로 확정합니다. 금형 수정은 다음 주에 진행합니다.", **kw):
    return replace(
        Member(
            n, 100 + n, "2025-09-02(화) 09:40", "가상인", ("가상둘",), False, None, False, source, source, ()
        ),
        **kw,
    )


def reply(**kw):
    return dict(
        summary="가상 검토 일정 협의",
        state="unknown",
        mails=[dict(n=1, line="일정 공유", role="report")],
        **kw,
    )


def test_item_without_verbatim_quote_is_dropped_and_counted():
    card = build_card(
        reply(
            decisions=[
                dict(text="납기 9/12 확정", n=1, quote="납기는 9월 12일로 확정합니다"),
                dict(text="단가 인하 합의", n=1, quote="단가는 3% 인하하기로 합의했습니다"),
            ]
        ),
        [member()],
        ["가상인"],
    )
    assert [item.text for item in card.items] == ["납기 9/12 확정"]
    assert card.dropped == 1


def test_check_reply_raises_only_for_retry_reasons():
    for value in [
        "bad",
        "[]",
        json.dumps(reply() | {"summary": ""}),
        json.dumps(reply() | {"summary": "가" * 201}),
        json.dumps(reply() | {"mails": [dict(n=1, line="가" * 101)]}),
        json.dumps(reply() | {"mails": []}),
        json.dumps(reply() | {"decisions": "bad"}),
    ]:
        with pytest.raises(ValueError):
            check_reply(value, 1)
    data = reply(decisions=[dict(n=900, quote="없는 근거 문장입니다")])
    assert check_reply(json.dumps(data), 1) == data
    assert check_reply(json.dumps(reply() | {"mails": [dict(n=n, line="공유") for n in (1, 2)]}), 3)
    with pytest.raises(ValueError):
        check_reply(json.dumps(reply()), 2)
    # 중복·모르는 번호·빈 줄은 구성원 줄 누락 계산에서 제외한다.
    with pytest.raises(ValueError):
        check_reply(json.dumps(reply() | {"mails": [dict(n=99, line="가짜")]}), 1)


@pytest.mark.parametrize(
    ("detail", "expected", "clipped"),
    [
        ("가" * 600, "가" * 600, False),
        ("가" * 601, "가" * 600, True),
        ("확인했습니다. 대상은 2.5mm " + "가" * 600, "확인했습니다.", True),
        ("확인했습니다." + "가" * 600, "확인했습니다.", True),
        ("확인했습니다。다음은 " + "가" * 600, "확인했습니다。", True),
        ("확인했습니다! 결정했습니다.” " + "가" * 600, "확인했습니다! 결정했습니다.”", True),
        ("가" * 599 + ". " + "나" * 10, "가" * 599 + ".", True),
        ("\x00<b>확인</b>\u200b\n [보고서](https://example.test) ![그림](img:x)", "확인 보고서", False),
        ("\ud800정리했습니다.", "정리했습니다.", False),
    ],
)
def test_detail_is_cleaned_and_clipped_without_retry(detail, expected, clipped):
    assert rules.detail_reply(detail) == (expected, clipped)


def test_card_json_detail_does_not_enter_card_output():
    data = check_reply(json.dumps(reply(detail="카드 응답에 실린 상세")), 1)
    assert build_card(data, [member()], []) == build_card(reply(), [member()], [])


def test_open_state_without_verified_basis_becomes_unknown():
    data = reply() | {"state": "open", "state_basis": dict(n=1, quote="없는 근거 문장입니다")}
    assert build_card(data, [member()], []).state == "unknown"
    data["state_basis"]["quote"] = "금형 수정은 다음 주에 진행합니다."
    card = build_card(data, [member()], [])
    assert (card.state, card.state_n, card.state_quote) == ("open", 1, data["state_basis"]["quote"])


def test_resolved_keeps_state_without_basis():
    card = build_card(reply() | {"state": "resolved"}, [member()], [])
    assert (card.state, card.state_n, card.state_quote) == ("resolved", None, "")


def test_done_action_needs_verified_state_quote_else_unknown():
    item = dict(
        text="금형 수정",
        n=1,
        quote="금형 수정은 다음 주에 진행합니다.",
        state="done",
        state_n=2,
        state_quote="금형 수정을 모두 마쳤습니다.",
    )
    assert build_card(reply(action_items=[item]), [member()], []).items[0].state == "unknown"
    card = build_card(reply(action_items=[item]), [member(), member(2, item["state_quote"])], [])
    assert (card.items[0].state, card.items[0].state_n) == ("done", 2)


@pytest.mark.parametrize(
    "owner,expected",
    [("가상인", "가상인"), ("person@demo.invalid", "person@demo.invalid"), ("모르는이", ""), ("", "")],
)
def test_owner_kept_only_when_it_matches_participant(owner, expected):
    data = reply(action_items=[dict(text="수정", n=1, quote=member().source, owner=owner, due="모레")])
    item = build_card(data, [member()], ["가상인 <person@demo.invalid>"]).items[0]
    assert (item.owner, item.due) == (expected, "모레")


def test_lists_capped_at_four_and_quote_length_8_to_200():
    entries = [
        dict(text=f"결정 {i}", n=1, quote="가" * size) for i, size in enumerate([7, 201, 8, 200, 10, 11, 12])
    ]
    card = build_card(
        reply(decisions=entries, changes=entries, results=entries, action_items=entries),
        [member(source="가" * 300)],
        [],
    )
    assert len(card.items) == 16
    assert card.dropped == 12
    assert all(8 <= len(i.quote) <= 200 for i in card.items)


def test_unknown_role_becomes_other_and_missing_extended_fields_are_empty():
    card = build_card(reply() | {"mails": [dict(n=1, line="공유", role="bad")]}, [member()], [])
    assert card.lines[0].role == "other"
    assert card.items == ()
    assert build_card(reply() | {"mails": [dict(n=1, line="공유")]}, [member()], []).lines[0].role == "other"


def test_line_with_unknown_or_duplicate_member_number_is_dropped():
    data = reply() | {"mails": [dict(n=n, line="공유") for n in [1, 1, 2, 99, True]]}
    card = build_card(data, [member(), member(2)], [])
    assert [line.n for line in card.lines] == [1, 2]
    assert card.dropped == 3


def test_sanitize_strips_control_chars_html_and_markdown_links_and_images():
    assert (
        sanitize("안녕\x00\x1b <b>강조</b> [문서](https://demo.invalid) ![그림](x)\n 끝", 100)
        == "안녕 강조 문서 끝"
    )
    assert sanitize("가" * 20, 10) == "가" * 10


def test_quote_is_searched_in_full_stored_body_not_in_truncated_input():
    quote = "후반부에서 일정 변경을 확정했습니다."
    m = member(source="가" * 4000 + quote, body="가" * 3000)
    assert (
        build_card(reply(decisions=[dict(n=1, text="일정 변경", quote=quote)]), [m], []).items[0].quote
        == quote
    )


def test_assemble_header_shows_date_weekday_sender_recipients_mine_parent_restored_files():
    m = member(
        2,
        recipients=("가상둘", "가상셋", "가상넷"),
        mine=True,
        parent_n=1,
        restored=True,
        files=(("검토자료_v1.docx (판 1/2)", "자료 설명"),),
    )
    text, truncated = assemble("제목", [f"사람{i}" for i in range(11)], [m], 10000)
    for part in [
        "스레드 제목: 제목",
        "참여자:",
        "[2] 2025-09-02(화) 09:40 가상인 → 가상둘 외 2명",
        "(내가 보냄)",
        "([1]에 회신)",
        "(복원된 메일)",
        "파일: 검토자료_v1.docx (판 1/2) - 자료 설명",
    ]:
        assert part in text
    assert "사람10" not in text
    assert truncated


def test_assemble_overflow_shrinks_in_design_order_and_flags_truncated():
    members = [member(i, chr(64 + i) * 1500) for i in range(1, 7)]
    full, _ = assemble("제목", [], members, 20000)
    middle, cut = assemble("제목", [], members, len(full) - 1)
    assert cut and "A" * 1500 in middle and "B" * 201 not in middle
    assert "C" * 201 not in middle and "F" * 1500 in middle
    first, _ = assemble("제목", [], members, len(middle) - 1)
    assert "A" * 1001 not in first and "A" * 1000 in first
    omitted, _ = assemble("제목", [], members, len(first) - 1)
    assert "(메일 1통 생략)" in omitted and "[2]" not in omitted
    assert "[3]" in omitted and "F" * 1500 in omitted


def test_assemble_never_exceeds_budget():
    members = [
        member(i, "가" * 20000 if i % 2 else "", files=tuple((f"파일{j}", "나" * 500) for j in range(8)))
        for i in range(1, 101)
    ]
    for budget in [7800, 1000, 50, 0]:
        text, cut = assemble("제목" * 100, ["사람"] * 100, members, budget)
        assert len(text) <= budget and cut


def test_assemble_with_tiny_budget_still_returns_text_and_flags_truncated():
    text, cut = assemble("제목", [], [member()], 1)
    assert isinstance(text, str) and len(text) <= 1 and cut


def test_wrap_puts_format_reminder_after_material():
    assert wrap("본문") == "<자료>\n본문\n</자료>\n" + rules.REMINDER


def test_rule_card_for_single_short_mail_without_files():
    card = rule_card([member(source="짧은 본문")])
    assert card.summary == card.lines[0].line == "짧은 본문"
    assert card.state == "unknown" and card.items == ()


def test_rule_card_is_none_for_long_body_or_files_or_two_members():
    assert rule_card([member(source="가" * 101)]) is None
    assert rule_card([member(files=(("파일", "설명"),))]) is None
    assert rule_card([member(), member(2)]) is None
    assert rule_card([]) is None


def test_keep_lines_freezes_existing_lines_and_takes_new_ones():
    old = Line(1, "옛 줄", "request")
    assert keep_lines([Line(1, "새 줄", "answer"), Line(2, "추가", "report")], {1: old}) == (
        old,
        Line(2, "추가", "report"),
    )
    assert keep_lines([], {1: old}) == (old,)


def test_fingerprint_changes_with_body_files_or_format_only(monkeypatch):
    rows = [(1, "본문", [{"hash": "a", "description": "설명"}])]
    original = fingerprint(rows)
    assert original == fingerprint([(1, "본문", [{"description": "설명", "hash": "a"}])])
    assert original != fingerprint([(1, "다른 본문", rows[0][2])])
    assert original != fingerprint([(1, "본문", [{"hash": "b"}])])
    assert original != fingerprint([(2, "본문", rows[0][2])])
    monkeypatch.setattr(rules, "FORMAT", rules.FORMAT + 1)
    assert original != fingerprint(rows)


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"mails": None, "decisions": [None, {}, {"n": []}]},
        {"summary": [], "state": [], "mails": [None, {"n": []}]},
    ],
)
def test_build_card_filters_malformed_fields_without_raising(data):
    assert build_card(data, [member()], []).state == "unknown"
