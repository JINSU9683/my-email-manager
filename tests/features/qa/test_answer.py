import pytest

from mailmgr.features.qa.domain.answer import annotate, compose, kept_markdown, neighbor_units, parse_draft
from mailmgr.features.qa.domain.ledger import Ledger

MD = (
    "납품은 5월입니다. [1]\n\n값은 3,100만 원입니다.\n\n- 항목 A [1]\n- 항목 B\n\n"
    "| 팀 | 값 |\n|---|---|\n| 충전 | 3,100만 |"
)


def test_unsourced_spans_and_annotate_round_trip() -> None:
    draft = parse_draft(MD, known=[1, 2, 3])
    assert draft.unsourced == ("값은 3,100만 원입니다.", "항목 B", "충전 | 3,100만")
    assert tuple(MD[start:end] for start, end in draft.spans) == draft.unsourced
    parsed = parse_draft(annotate(MD, draft, {0: (2,), 1: (1,), 2: (3,)}, drop=()), known=[1, 2, 3])
    assert parsed.unsourced == ()
    assert [unit.evidence for unit in parsed.units] == [(1,), (2,), (1,), (1,), (3,)]


def test_annotate_drop_removes_whole_list_line() -> None:
    draft = parse_draft(MD, known=[1, 2, 3])
    out = annotate(MD, draft, {}, drop={1})
    assert "- 항목 B" not in out and "- \n" not in out and not out.rstrip().endswith("-")
    assert parse_draft(out, known=[1, 2, 3]).unsourced == ("값은 3,100만 원입니다.", "충전 | 3,100만")


def test_structure_lines_are_not_unsourced() -> None:
    md = '**부탁 내용**\n- 자료 보내기 [1]\n\n---\n\nnot_found: ["명단"]\n\n**'
    draft = parse_draft(md, known=[1])
    assert draft.unsourced == () and draft.dropped_lines == 4
    assert kept_markdown(draft, [0]).startswith("**부탁 내용**")
    assert kept_markdown(draft, []) == ""


@pytest.mark.parametrize(
    "line",
    [
        '앞 글 <parameter name="기한">',
        "글 </parameter> 끝",
        "<tool_call>도구",
        "글 </tool_call>",
        "<|tool_call>도구",
        "**list_unreplied(2일 이내 미회신 문의) 조회 결과**",
        "  `count_mails` 조회 결과 19건",
    ],
)
def test_tool_call_remnants_are_not_unsourced(line: str) -> None:
    draft = parse_draft(f"확인된 사실 [1]\n{line}\n확인한 다음 사실 [1]", known=[1])
    assert draft.unsourced == () and draft.dropped_lines == 1
    assert len(draft.units) == 2 and line.strip() not in kept_markdown(draft, [0, 1])


@pytest.mark.parametrize("following", ["- 자료 보냄 [1]", "| 항목 |\n| --- |\n| 자료 보냄 [1] |"])
def test_short_title_is_kept_only_with_list_or_table(following: str) -> None:
    draft = parse_draft(f"확인했습니다. [1]\n세부 (내용)\n\n{following}", known=[1])
    assert draft.unsourced == () and draft.dropped_lines == 1
    assert "세부 (내용)" in kept_markdown(draft, [1])
    assert "세부 (내용)" not in kept_markdown(draft, [0])


def test_short_fact_before_list_is_not_a_title() -> None:
    claim = "샘(누수)은 발생하지 않았습니다."
    draft = parse_draft(f"{claim}\n- 자료 보냄 [1]", known=[1])
    assert draft.unsourced == (claim,) and draft.dropped_lines == 0


def test_neighbor_units_stop_at_blank_line() -> None:
    draft = parse_draft("가는 다. [1]\n나는 라.\n\n마는 바.", known=[1])
    assert neighbor_units(draft, 0) == (0,)
    assert neighbor_units(draft, 1) == ()


@pytest.mark.parametrize("separator", ["## 제목", "**제목**", "---"])
def test_neighbor_units_do_not_cross_section_lines(separator: str) -> None:
    draft = parse_draft(f"- 앞 사실 [1]\n{separator}\n- 뒷 사실", known=[1])
    assert draft.unsourced == ("뒷 사실",)
    assert neighbor_units(draft, 0) == ()


def test_neighbor_units_stay_in_same_list_or_paragraph() -> None:
    draft = parse_draft("앞 문단 [1]\n- 목록 하나\n- 목록 둘 [2]\n뒷 문단", known=[1, 2])
    assert draft.unsourced == ("목록 하나", "뒷 문단")
    assert neighbor_units(draft, 0) == (1,)
    assert neighbor_units(draft, 1) == ()


def test_spans_preserve_crlf_offsets_and_drop_numbered_item() -> None:
    md = "요약 [1]\r\n\r\n1. 지울 내용\r\n2. 남길 내용\r\n   계속되는 내용"
    draft = parse_draft(md, known=[1])
    assert md[slice(*draft.spans[1])] == "남길 내용\r\n   계속되는 내용"
    assert annotate(md, draft, {1: (1,)}, drop={0}) == (
        "요약 [1]\r\n\r\n2. 남길 내용\r\n   계속되는 내용 [1]"
    )


def test_annotate_with_unknown_marker_before_punctuation() -> None:
    md = "사실입니다 [99]."
    draft = parse_draft(md, known=[1])
    annotated = annotate(md, draft, {0: (1,)}, drop=())
    assert annotated == "사실입니다 [99]. [1]"
    parsed = parse_draft(annotated, known=[1])
    assert parsed.unsourced == () and parsed.units[0].evidence == (1,)
    assert parsed.units[0].text == draft.unsourced[0]
    assert parsed.units[0].suffix == "."


def test_paragraph_units_split_at_markers() -> None:
    draft = parse_draft("A다. B다. [1] C다. [2][3] D다.", known={1, 2, 3})
    assert [(u.text, u.evidence) for u in draft.units] == [("A다. B다.", (1,)), ("C다.", (2, 3))]
    assert draft.unsourced == ("D다.",)


@pytest.mark.parametrize("marker", ["[3]", "[3][5]", "[3, 5]"])
def test_marker_forms(marker: str) -> None:
    draft = parse_draft("사실 " + marker, known={3, 5})
    assert draft.units[0].text == "사실"
    assert draft.units[0].evidence == ((3,) if marker == "[3]" else (3, 5))


def test_unknown_evidence_number_is_ignored() -> None:
    draft = parse_draft("사실 [3, 99] 다른 주장 [99]", known={3})
    assert draft.units[0].evidence == (3,)
    assert draft.unsourced == ("다른 주장",)


def test_list_and_nested_items() -> None:
    draft = parse_draft("- 일정\n  - 월요일 [1]\n  - 화요일 [2]\n- 금요일 [1]", known={1, 2})
    assert [u.text for u in draft.units] == ["월요일", "화요일", "금요일"]
    assert draft.unsourced == ()


def test_multiline_list_item_is_one_unit() -> None:
    draft = parse_draft("- 월요일 납품이고\n  화요일 검수입니다. [1]", known={1})
    assert len(draft.units) == 1 and draft.unsourced == ()
    assert draft.units[0].text == "월요일 납품이고\n  화요일 검수입니다."


def test_single_column_table() -> None:
    draft = parse_draft("| 일정 |\n| --- |\n| 월요일 [1] |", known={1})
    assert len(draft.units) == 1 and draft.unsourced == ()
    assert draft.units[0].text == "월요일"


def test_table_rows_are_units_header_is_not() -> None:
    draft = parse_draft(
        "| 일자 | 상태 |\n| --- | --- |\n| 월요일 | 확정 [1] |\n| 화요일 | 예정 [2] |", known={1, 2}
    )
    assert len(draft.units) == 2
    assert draft.unsourced == ()
    ledger = Ledger()
    ledger.add_meta(10, {})
    ledger.add_meta(20, {})
    result = compose(draft, ledger, keep=(1,))
    assert "| 일자 | 상태 |" in result.answer_md and "화요일" in result.answer_md
    assert "월요일" not in result.answer_md


def test_heading_is_not_a_unit() -> None:
    draft = parse_draft("## 일정\n\n확정 [1]", known={1})
    assert len(draft.units) == 1 and draft.unsourced == ()


def test_lead_in_line_kept_only_with_following_units() -> None:
    ledger = Ledger()
    ledger.add_meta(10, {})
    ledger.add_meta(20, {})
    draft = parse_draft("일정:\n- 확정 [1]\n\n사람:\n- 담당 [2]", known=ledger.numbers)
    result = compose(draft, ledger, keep=(1,))
    assert "일정:" not in result.answer_md
    assert "사람:" in result.answer_md


def _two_mail_ledger() -> Ledger:
    ledger = Ledger()
    ledger.add_meta(10, {})
    ledger.add_meta(20, {})
    return ledger


@pytest.mark.parametrize("tail", [".", "。", ",", ";", ":", "!", "?", ")", "]", '"', "'", "…", ").", '."'])
def test_punctuation_after_marker_is_not_a_unit(tail: str) -> None:
    draft = parse_draft(f"A다 [1]{tail} B다 [2]{tail}", known={1, 2})
    assert [u.text for u in draft.units] == ["A다", "B다"]
    assert draft.unsourced == ()
    result = compose(draft, _two_mail_ledger())
    assert result.removed_count == 0 and result.outcome == "answered"


def test_punctuation_after_marker_in_list_item() -> None:
    draft = parse_draft("- 확정 [1].\n- 담당 [2] .", known={1, 2})
    assert [u.text for u in draft.units] == ["확정", "담당"] and draft.unsourced == ()
    assert compose(draft, _two_mail_ledger()).answer_md == "- 확정 [1](#cite-1).\n- 담당 [2](#cite-2)."


def test_compose_keeps_sentence_punctuation_and_paragraph() -> None:
    ledger = _two_mail_ledger()
    draft = parse_draft("A다 [1]. B다 [2].\n\n다음 문단 [1].", known=ledger.numbers)
    result = compose(draft, ledger)
    assert result.answer_md == "A다 [1](#cite-1). B다 [2](#cite-2).\n\n다음 문단 [1](#cite-1)."
    assert compose(draft, ledger, keep=(1, 2)).answer_md == "B다 [1](#cite-1).\n\n다음 문단 [2](#cite-2)."
    # 원문 문단 안의 줄바꿈은 그대로 둔다.
    lines = compose(parse_draft("A다 [1].\nB다 [2].", known=ledger.numbers), ledger).answer_md
    assert lines == "A다 [1](#cite-1).\nB다 [2](#cite-2)."


@pytest.mark.parametrize("lead", ["자료 정보는 다음과 같습니다:", "자료 정보는 다음과 같습니다."])
def test_lead_in_before_list_after_blank_line_is_kept(lead: str) -> None:
    ledger = _two_mail_ledger()
    draft = parse_draft(f"{lead}\n\n- 표본 수: 30 [1]\n- 평균: 3.2 V [2]", known=ledger.numbers)
    assert draft.unsourced == ()
    result = compose(draft, ledger)
    assert lead in result.answer_md and result.removed_count == 0 and result.outcome == "answered"
    assert lead not in compose(draft, ledger, keep=()).answer_md


def test_lead_in_length_limit_is_120_chars() -> None:
    ledger = _two_mail_ledger()
    kept = "가" * 99 + ":"
    draft = parse_draft(f"{kept}\n\n- 표본 수: 30 [1]\n- 평균: 3.2 V [2]", known=ledger.numbers)
    assert len(kept) == 100 and draft.unsourced == ()
    assert kept in compose(draft, ledger).answer_md
    long = "나" * 129 + ":"
    draft = parse_draft(f"{long}\n\n- 표본 수: 30 [1]\n- 평균: 3.2 V [2]", known=ledger.numbers)
    assert len(long) == 130 and draft.unsourced == (long,)


def test_lead_in_before_table_is_kept() -> None:
    ledger = _two_mail_ledger()
    markdown = (
        "측정 결과는 아래 표와 같습니다.\n\n"
        "| 항목 | 값 |\n| --- | --- |\n| 표본 | 30 [1] |\n| 평균 | 3.2 [2] |"
    )
    draft = parse_draft(markdown, known=ledger.numbers)
    assert draft.unsourced == ()
    result = compose(draft, ledger, keep=(1,))
    assert "측정 결과는" in result.answer_md and "| 평균 | 3.2 [1](#cite-1) |" in result.answer_md
    assert result.removed_count == 1
    assert "측정 결과는" not in compose(draft, ledger, keep=()).answer_md


def test_lead_in_without_following_list_stays_unsourced() -> None:
    draft = parse_draft("출처 없는 주장입니다.\n\n확정 [1]", known={1})
    assert draft.unsourced == ("출처 없는 주장입니다.",)
    draft = parse_draft("출처 없는 주장입니다.\n이어지는 줄입니다.\n\n- 확정 [1]", known={1})
    assert draft.unsourced == ("출처 없는 주장입니다.\n이어지는 줄입니다.",)
    draft = parse_draft("출처 없는 주장 42\n\n- 확정 [1]", known={1})
    assert draft.unsourced == ("출처 없는 주장 42",)


def test_code_block_follows_previous_unit() -> None:
    ledger = Ledger()
    ledger.add_meta(10, {})
    ledger.add_meta(20, {})
    draft = parse_draft("확정 [1]\n```python\nvalue = 1\n```\n\n담당 [2]", known=ledger.numbers)
    assert "value = 1" in compose(draft, ledger).answer_md
    assert "value = 1" not in compose(draft, ledger, keep=(1,)).answer_md
    assert parse_draft("```\norphan\n```", known={1}).units == ()


def test_compose_renumbers_by_mail_and_links() -> None:
    ledger = Ledger()
    source = "월요일에 납품합니다. 화요일에 검수합니다."
    ledger.add_passage(10, source, "월요일에 납품합니다.")
    ledger.add_passage(10, source, "화요일에 검수합니다.")
    ledger.add_meta(20, {})
    result = compose(parse_draft("납품 [1]\n\n검수 [2]\n\n담당 [3]", known=ledger.numbers), ledger)
    assert "[1](#cite-1-0)" in result.answer_md and "[1](#cite-1-1)" in result.answer_md
    assert "[2](#cite-2)" in result.answer_md
    assert result.mail_ids == (10, 20)
    assert [e.text for e in result.citations[0].excerpts] == ["월요일에 납품합니다.", "화요일에 검수합니다."]


def test_compose_same_mail_twice_in_unit_single_marker() -> None:
    ledger = Ledger()
    ledger.add_meta(10, {})
    ledger.add_meta(10, {})
    result = compose(parse_draft("사실 [1][2]", known=ledger.numbers), ledger)
    assert result.answer_md.count("#cite-") == 1


def test_compose_query_citation_has_own_number() -> None:
    ledger = Ledger()
    ledger.add_meta(10, {})
    ledger.add_query("count_mails", {}, 1, mail_ids=(10,))
    result = compose(parse_draft("메일 [1] 총 1통 [2]", known=ledger.numbers), ledger)
    assert [c.kind for c in result.citations] == ["mail", "query"]
    assert result.citations[1].query["count"] == 1


def test_compose_images_only_from_cited_mails() -> None:
    ledger = Ledger()
    ledger.add_meta(10, {})
    ledger.add_image(10, "a" * 64, "일정")
    ledger.add_image(20, "b" * 64, "기타")
    draft = parse_draft("확정 ![일정](img:1) ![기타](img:2) ![없음](img:99) [1]", known=ledger.numbers)
    result = compose(draft, ledger)
    assert "/api/mails/10/images/" + "a" * 64 in result.answer_md
    assert (
        "img:" not in result.answer_md and "기타" not in result.answer_md and "없음" not in result.answer_md
    )


def test_compose_drops_removed_units_and_orphan_lead_in() -> None:
    ledger = Ledger()
    ledger.add_meta(10, {})
    ledger.add_meta(20, {})
    draft = parse_draft("- 일정\n  - 월요일 [1]\n- 담당 [2]", known=ledger.numbers)
    result = compose(draft, ledger, keep=(1,))
    assert "일정" not in result.answer_md and "월요일" not in result.answer_md
    assert result.mail_ids == (10, 20)  # 빠진 단위도 개인정보 삭제 대상이다.
    assert result.removed_count == 1 and result.outcome == "partial"


def test_outcome_answered_partial_unknown() -> None:
    ledger = Ledger()
    ledger.add_meta(10, {})
    draft = parse_draft("확정 [1]", known={1})
    assert compose(draft, ledger).outcome == "answered"
    assert compose(draft, ledger, not_found=("가격",)).outcome == "partial"
    assert compose(draft, ledger, keep=()).outcome == "unknown"
    assert compose(parse_draft("출처 없음", known={1}), ledger).outcome == "unknown"


def test_image_answer_excerpt_keeps_part_and_label() -> None:
    ledger = Ledger()
    assert ledger.add_image_answer(1, "h1", "  ", question="색은?") is None
    n = ledger.add_image_answer(1, "h1", "빨간색이다.", question="색은?", header={"mail_id": 1})
    image = ledger.add_image(1, "h1", "그래프")
    answer = compose(parse_draft(f"막대는 빨간색입니다. [{n}]\n\n![그래프](img:{image})", known={n}), ledger)
    excerpt = answer.citations[0].excerpts[0]
    assert (excerpt.owner_kind, excerpt.part, excerpt.blob_hash) == ("image", "image_answer", "h1")
    assert excerpt.text == "빨간색이다." and excerpt.fallback == "이미지 확인: 빨간색이다."
    assert "/api/mails/1/images/h1" in answer.answer_md


def test_chunk_citations_use_preview_and_keep_attachment_location():
    ledger = Ledger()
    ledger.add_chunk(1, "a" * 2400, header={"subject": "Schedule"})
    ledger.add_chunk(
        2,
        "b" * 2400,
        header={"subject": "Attachment"},
        owner_kind="attachment",
        part="attachment_text",
        attachment_id=8,
        blob_hash="c" * 64,
    )
    draft = parse_draft("Schedule [1]\n\nApproval [2]", known=ledger.numbers)
    answer = compose(draft, ledger, keep=[0, 1])
    assert [citation.kind for citation in answer.citations] == ["mail", "mail"]
    body, attached = (citation.excerpts[0] for citation in answer.citations)
    assert body.text == "a" * 300 + "…"
    assert attached.text == "b" * 300 + "…"
    assert (attached.owner_kind, attached.part, attached.attachment_id, attached.blob_hash) == (
        "attachment",
        "attachment_text",
        8,
        "c" * 64,
    )
    assert "[2](#cite-2-0)" in answer.answer_md


def test_marker_inside_a_sentence_does_not_cut_the_unit() -> None:
    # "[1][2]에 포함되어"처럼 문장 중간 출처 표시에서 자르면 "문서는 [1][2]"만 남아 답이 끊겼다
    # (2026-11-26 파일럿 e2e)
    draft = parse_draft(
        "목표 문서는 [1][2]에 포함되어 있습니다. 금액은 [3]에 첨부된 파일에 있습니다.", known={1, 2, 3}
    )
    assert [u.evidence for u in draft.units] == [(1, 2), (3,)]
    assert "포함되어 있습니다" in draft.units[0].text and "첨부된 파일에 있습니다" in draft.units[1].text
    assert draft.unsourced == ()


def test_compose_links_internal_mail_refs_to_viewer() -> None:
    ledger = _two_mail_ledger()
    ledger.observe_mails((30,))
    draft = parse_draft(
        "원본 메일 (mail:10)에 있습니다 [1].\n\n"
        "- `mail:30` 회신 원문입니다 [2].\n"
        "- 출처 (mail:20, mail:99) 확인 [2].\n"
        "- 스레드 thread:7 흐름입니다 [1].",
        known=ledger.numbers,
    )
    result = compose(draft, ledger)
    assert result.answer_md == (
        "원본 메일 ([메일 열기](/mail/10))에 있습니다 [1](#cite-1).\n\n"
        "- [메일 열기](/mail/30) 회신 원문입니다 [2](#cite-2).\n"
        "- 출처 ([메일 열기](/mail/20)) 확인 [2](#cite-2).\n"
        "- 스레드 흐름입니다 [1](#cite-1)."
    )
    # 화면의 조각 나누기가 답 글에서 단위 글을 찾을 수 있게 단위 글도 같이 바꾼다.
    assert [u["text"] for u in result.answer_units] == [
        "원본 메일 ([메일 열기](/mail/10))에 있습니다.",
        "[메일 열기](/mail/30) 회신 원문입니다.",
        "출처 ([메일 열기](/mail/20)) 확인.",
        "스레드 흐름입니다.",
    ]
    assert 30 in result.mail_ids
    assert 99 not in result.mail_ids


def test_compose_without_internal_refs_is_unchanged() -> None:
    ledger = _two_mail_ledger()
    draft = parse_draft("mail 서버와 thread 풀은 그대로 둔다 [1].", known=ledger.numbers)
    assert compose(draft, ledger).answer_md == "mail 서버와 thread 풀은 그대로 둔다 [1](#cite-1)."


def test_compose_links_refs_separated_by_slash() -> None:
    ledger = _two_mail_ledger()
    draft = parse_draft("이 스레드(thread:460 / mail:10)는 1통입니다 [1].", known=ledger.numbers)
    assert compose(draft, ledger).answer_md == "이 스레드([메일 열기](/mail/10))는 1통입니다 [1](#cite-1)."
