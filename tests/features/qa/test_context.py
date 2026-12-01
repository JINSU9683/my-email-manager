from mailmgr.features.qa.domain.context import history_text


def turn(seq: int, text: str = "가" * 200) -> dict[str, object]:
    return {"seq": seq, "status": "done", "outcome": "answered", "question": "질문", "answer_md": text}


def test_history_strips_cite_links_and_skips_failed_turns() -> None:
    turns = [
        turn(1, "확정 [1](#cite-1-0)"),
        {**turn(2, "비밀"), "status": "failed"},
        {**turn(3), "status": "stopped"},
        {**turn(4, "숨길 답"), "outcome": "unknown"},
    ]
    turns[0]["citations"] = [{"number": 1, "mail_id": 42, "header": {"subject": "일정"}}]
    text = history_text(turns)
    assert "확정 [1]" in text and "#cite-" not in text
    assert "42" in text and "일정" in text
    assert "비밀" not in text and "숨길 답" not in text
    assert "근거를 찾지 못함" in text


def test_history_keeps_source_descriptors_without_excerpt_or_process() -> None:
    item = turn(1)
    item["citations"] = [
        {
            "number": 1,
            "mail_id": 10,
            "header": {"subject": "일정"},
            "excerpts": [{"text": "긴 원문 조각"}],
            "mail_ids": [],
        }
    ]
    item["process"] = {"removed": ["제거된 문구"]}
    text = history_text([item], summary="메일 8의 이전 요약", summary_upto_seq=0)
    assert "일정" in text and "10" in text and "메일 8의 이전 요약" in text
    assert "긴 원문 조각" not in text and "제거된 문구" not in text
    assert history_text([item], summary="요약", summary_upto_seq=1) == "요약"
