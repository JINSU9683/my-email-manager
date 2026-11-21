import pytest

from mailmgr.features.qa.domain.ledger import Ledger


def test_numbers_start_at_one_across_kinds() -> None:
    ledger = Ledger()
    p = ledger.add_passage(10, "납품 일자는 다음 주 월요일입니다.", "납품 일자는 다음 주 월요일입니다.")
    m = ledger.add_meta(11, {"subject": "제목", "sender": "홍길동"})
    q = ledger.add_query("count_mails", {"sender": "홍길동"}, 2, mail_ids=(10, 11))
    assert (p, m, q) == (1, 2, 3)
    assert ledger.get(1).mail_id == 10
    assert ledger.get(3).count == 2
    assert ledger.numbers == frozenset({1, 2, 3})
    with pytest.raises(KeyError):
        ledger.get(4)


def test_add_passage_rejects_text_not_in_source() -> None:
    ledger = Ledger()
    assert ledger.add_passage(1, "납품 일자는 다음 주 월요일입니다.", "납품 일자는 금요일입니다.") is None
    assert ledger.add_meta(1, {}) == 1


def test_chunks_with_equal_text_and_location_reuse_number() -> None:
    ledger = Ledger()
    text = "A" * 2400 + "B"
    location = dict(owner_kind="attachment", part="attachment_text", attachment_id=3, blob_hash="hash")
    assert ledger.add_chunk(1, text, header={"subject": "Original"}, **location) == 1
    assert ledger.add_chunk(1, text, header={"subject": "New title"}, **location) == 1
    assert ledger.add_chunk(2, text, header={}, **location) == 2
    assert ledger.add_chunk(1, text + "C", header={}, **location) == 3
    for n, (field, value) in enumerate(
        (("owner_kind", "image"), ("part", "quote"), ("attachment_id", 4), ("blob_hash", "other")),
        4,
    ):
        assert ledger.add_chunk(1, text, header={}, **{**location, field: value}) == n
    assert ledger.get(1).text == text[:2400]


def test_meta_never_registers_model_summary_as_evidence() -> None:
    ledger = Ledger()
    number = ledger.add_meta(1, {"subject": "일정", "summary": "모델이 만든 안내 문구"})
    assert ledger.get(number).header == {"subject": "일정"}


def test_location_fallback_images_and_search_history() -> None:
    ledger = Ledger()
    source = "납품 일자는 다음 주 월요일입니다." + "가" * 300
    n = ledger.add_passage(1, source, source[:20], owner_kind="attachment", attachment_id=3, part="text")
    assert n is not None
    assert ledger.get(n).fallback == source[:200]
    assert ledger.get(n).attachment_id == 3
    image = ledger.add_image(1, "a" * 64, "일정표")
    assert ledger.image(image).description == "일정표"
    ledger.record_search({"query": "일정", "date_from": "2026-01-01"})
    assert ledger.searched == [{"query": "일정", "date_from": "2026-01-01"}]
    assert ledger.use_research() and ledger.use_research()
    assert not ledger.use_research()
    assert ledger.research_used == 2


def test_add_passage_stores_source_line_when_quote_drops_table_marks() -> None:
    ledger = Ledger()
    source = "| 항목 | 내용 |\n|---|---|\n| 문서 번호 | DOC-TEST-2026-0001 |"
    n = ledger.add_passage(1, source, "문서 번호 DOC-TEST-2026-0001")
    assert n is not None
    assert ledger.get(n).text == "| 문서 번호 | DOC-TEST-2026-0001 |"
