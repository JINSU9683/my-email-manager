from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from mailmgr.features.qa.domain.ledger import MAX_SAVED_OBSERVED, Ledger


def test_observed_mails_survive_dump_and_load():
    first = Ledger()
    first.observe_mails([5, 7])
    data = first.dump()
    assert data["observed"] == [5, 7]
    second = Ledger.load(data)
    assert second.seen_mails(50) == (7, 5)
    assert not second.current_mail_ids and second.mails_since((0, 1, 1)) == []


def test_load_without_observed_key():
    assert Ledger.load({"evidence": [], "images": []}).seen_mails(50) == ()


def test_restrict_hides_observed_mails():
    first = Ledger()
    first.observe_mails([5, 7])
    second = Ledger.load(first.dump())
    second.restrict([5])
    assert second.seen_mails(50) == (5,)
    assert second.mail_ids == {5}


def test_seen_mails_order_and_limit():
    first = Ledger()
    first.add_meta(6, {})
    first.observe_mails([1])
    second = Ledger.load(first.dump())
    second.add_meta(3, {})
    second.observe_mails([4, 2])
    assert second.seen_mails(3) == (2, 4, 3)
    assert second.seen_mails(50) == (2, 4, 3, 1, 6)
    assert second.seen_mails(0) == ()


def test_dump_caps_observed_mails_and_preserves_latest_occurrence():
    ledger = Ledger.load({"observed": [1, 2]})
    ledger.observe_mails([*range(3, MAX_SAVED_OBSERVED + 2), 1])
    assert ledger.dump()["observed"] == [*range(3, MAX_SAVED_OBSERVED + 2), 1]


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


def test_add_passage_stores_source_line_when_quote_drops_table_marks() -> None:
    ledger = Ledger()
    source = "| 항목 | 내용 |\n|---|---|\n| 문서 번호 | DOC-TEST-2026-0001 |"
    n = ledger.add_passage(1, source, "문서 번호 DOC-TEST-2026-0001")
    assert n is not None
    assert ledger.get(n).text == "| 문서 번호 | DOC-TEST-2026-0001 |"


def test_absorb_renumbers_in_child_order_and_reuses_chunks() -> None:
    main = Ledger()
    text = "본문 A" + "가" * 2400
    seen = main.add_chunk(1, text, header={"subject": "가"})
    a, b = main.child(), main.child()
    a_seen = a.add_chunk(1, text, header={"subject": "가"})
    a_new = a.add_passage(2, "납품일은 11월 20일입니다", "납품일은 11월 20일입니다")
    b_img = b.add_image(3, "h" * 64, "그래프")
    b_meta = b.add_meta(3, {"subject": "다"})
    b_calc = b.add_calculation("1+2", "3", [b_meta])
    ma = main.absorb(a)
    mb = main.absorb(b)
    assert ma.evidence == {a_seen: seen, a_new: 2}
    assert mb.evidence == {b_meta: 3, b_calc: 4}
    assert mb.images == {b_img: 1}
    assert main.get(2).text == "납품일은 11월 20일입니다"
    assert main.get(3).kind == "meta"
    assert main.get(4).sources == (3,)
    assert main.image(1).description == "그래프"


def test_absorb_carries_searched_and_observed_mails() -> None:
    main = Ledger()
    child = main.child()
    child.record_search({"tool": "semantic_search", "query": "q"})
    child.observe_mails([7])
    main.absorb(child)
    assert main.searched == [{"tool": "semantic_search", "query": "q"}]
    assert 7 in main.mail_ids


def test_child_research_counts_all_uses_across_threads() -> None:
    main = Ledger()
    kids = [main.child() for _ in range(3)]
    ready = Barrier(3, timeout=5)

    def count(ledger: Ledger) -> None:
        ready.wait()
        for _ in range(2):
            assert ledger.use_research() is None

    with ThreadPoolExecutor(3) as pool:
        list(pool.map(count, kids))
    assert main.research_used == 6
    assert all(k.research_used == 6 for k in kids)
