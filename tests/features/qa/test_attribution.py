from datetime import datetime, timedelta, timezone

import pytest

from mailmgr.features.qa.domain import period
from mailmgr.features.qa.domain.answer import parse_draft
from mailmgr.features.qa.domain.attribution import MailSource, attribute, evidence_text, is_absence, tokens
from mailmgr.features.qa.domain.ledger import Evidence, Ledger


def _passage(ledger: Ledger, mail_id: int, text: str) -> int:
    number = ledger.add_visible_passage(
        mail_id, text, header={}, owner_kind="mail", part="mail_body", attachment_id=None, blob_hash=None
    )
    assert number is not None
    return number


def test_number_normalization():
    assert tokens("값은 3,100만 원").required == {"31000000"}
    assert tokens("31,000,000원").required == {"31000000"}
    assert tokens("3,100건").required == {"3100"}
    dates = tokens("5/29, 5월 29일, 2026-05-29")
    assert dates.required == {"d:5-29"}
    assert "y:2026" in dates.support
    assert tokens("B-02는 NR4와 EMC").required == {"b-02", "nr4", "emc"}
    assert "충전시스템설계팀" in tokens("충전시스템설계팀의 값").support


def test_decimal_time_date_and_code_tokens_keep_distinct_values():
    result = tokens("1.50억 99.0 -2.50 2026.05.29 09:00 AB-123X")
    assert result.required == {
        "150000000",
        "99",
        "-2.5",
        "d:5-29",
        "t:9:00",
        "ab-123x",
    }
    assert "y:2026" in result.support
    assert tokens("3,100").required != tokens("3,100만").required


def test_time_tokens_read_hours_and_minutes_from_clock_with_seconds():
    assert tokens("08:20:00").required == {"t:8:20"}
    assert tokens("8:20:00").required == {"t:8:20"}
    assert tokens("2026-09-03T08:20:00").required == {"d:9-3", "t:8:20"}


@pytest.mark.parametrize("kind", ["meta", "passage", "chunk"])
def test_attribution_matches_local_time_from_evidence_header(monkeypatch, kind):
    class SeoulDatetime(datetime):
        def astimezone(self, tz=None):
            return super().astimezone(timezone(timedelta(hours=9)) if tz is None else tz)

    monkeypatch.setattr(period, "datetime", SeoulDatetime)
    ledger = Ledger()
    stamp = "2026-09-03T08:20:00Z"
    subject = "EG250A 2차 초도품 시험 준비 회의"
    header = {"date": stamp, "subject": subject, "sender_name": "함유진"}
    if kind == "meta":
        number = ledger.add_meta(1, header)
    elif kind == "passage":
        number = ledger.add_passage(1, subject, subject, header=header)
    else:
        number = ledger.add_chunk(1, subject, header=header)
    assert number is not None
    draft = parse_draft(
        "| 날짜 | 제목 | 보낸 사람 | 받는 사람 | 첨부 |\n"
        "| --- | --- | --- | --- | --- |\n"
        f"| 2026-09-03 17:20 | {subject} | 함유진 | — | — |",
        known=ledger.numbers,
    )
    assert attribute(draft, ledger, _unexpected_mail_sources).cite == {0: (number,)}
    assert ledger.get(number).header["date"] == stamp


def test_absence_sentence():
    assert is_absence("첨부 내용은 메일에서 찾지 못했습니다.")
    assert is_absence("반송 사유는 원문에 명시되지 않았습니다.")
    assert not is_absence("보정값은 승인되지 않았습니다.")
    assert not is_absence("자료에서 확인되지 않았지만 담당자가 승인했습니다.")


def test_evidence_text_includes_table_and_calculation_context():
    evidence = Evidence(
        1,
        "calculation",
        header={"subject": "사양 B-02"},
        table_header="| 효율 |",
        label="계산",
        conditions={"expression": "99 + 1", "result": "100"},
    )
    assert tokens(evidence_text(evidence)).required == {"b-02", "99", "1", "100"}
    assert "효율" in tokens(evidence_text(evidence)).support


def test_matches_ledger_passage_with_all_required_tokens():
    ledger = Ledger()
    a = _passage(ledger, 1, "충전시스템설계팀 3,100만 원")
    b = _passage(ledger, 2, "구동팀 3,100만 원, 5월 2일")
    draft = parse_draft("충전시스템설계팀의 값은 3,100만 원입니다.", known=ledger.numbers)
    result = attribute(draft, ledger, lambda: [])
    assert result.cite == {0: (a, b)}
    assert (result.ledger, result.mail, result.unmatched) == (1, 0, 0)


def test_korean_date_with_year_matches_evidence_without_year():
    claim = tokens("2026년 3월 20일(금) 오전")
    assert claim.required == {"d:3-20"}
    assert "y:2026" in claim.support
    assert tokens("2026년").required == set() and tokens("2026년").support == {"y:2026"}
    ledger = Ledger()
    number = _passage(ledger, 1, "반영 희망 3/20(금) 오전")
    same_year = _passage(ledger, 2, "반영 희망 2026년 3월 20일(금) 오전")
    draft = parse_draft("반영 희망 시점은 2026년 3월 20일(금) 오전입니다.", known=ledger.numbers)
    assert attribute(draft, ledger, _unexpected_mail_sources).cite == {0: (same_year, number)}


def test_query_count_and_condition_values_can_be_matched():
    ledger = Ledger()
    number = ledger.add_query(
        "count_mails", {"sender": ["B-02", "EMC"], "date_from": "2026-03-20", "limit": 20}, 19
    )
    query_tokens = tokens(evidence_text(ledger.get(number)))
    assert query_tokens.required == {"19", "20", "d:3-20", "b-02", "emc"}
    assert "y:2026" in query_tokens.support
    draft = parse_draft("총 메일 수: 19통", known=ledger.numbers)
    assert attribute(draft, ledger, _unexpected_mail_sources).cite == {0: (number,)}


def test_required_dates_split_across_three_evidences_are_all_needed():
    ledger = Ledger()
    for text in ("최초 일정 8/14", "변경 일정 8/28", "완료 일정 9/2"):
        _passage(ledger, 1, text)
    draft = parse_draft("최초 8/14 → 변경 8/28 → 완료 9/2", known=ledger.numbers)
    assert attribute(draft, ledger, _unexpected_mail_sources).cite == {0: (1, 2, 3)}
    missing = parse_draft("최초 8/14 → 변경 8/28 → 완료 9/3", known=ledger.numbers)
    assert attribute(missing, ledger, lambda: []).unmatched == 1


def test_combination_never_uses_more_than_three_evidences():
    ledger = Ledger()
    for text in ("최초 일정 8/14", "변경 일정 8/28", "완료 일정 9/2", "검수 일정 9/3"):
        _passage(ledger, 1, text)
    draft = parse_draft("최초 8/14 → 변경 8/28 → 완료 9/2 → 검수 9/3", known=ledger.numbers)
    result = attribute(draft, ledger, lambda: [])
    assert result.cite == {} and result.unmatched == 1


def test_required_tokens_split_across_evidence_with_missing_token_are_not_candidates():
    ledger = Ledger()
    _passage(ledger, 1, "설계 대상은 B-02")
    _passage(ledger, 2, "기준 문서는 T-02")
    draft = parse_draft("B-02는 T-02와 ZX-99 기준", known=ledger.numbers)
    result = attribute(draft, ledger, lambda: [])
    assert result.cite == {} and result.unmatched == 1


def test_full_match_is_preferred_to_combining_partial_matches():
    ledger = Ledger()
    _passage(ledger, 1, "최초 8/14 → 변경 8/28")
    _passage(ledger, 2, "완료 9/2")
    full = _passage(ledger, 3, "8/14에서 8/28로 변경한 뒤 9/2 완료")
    draft = parse_draft("최초 8/14 → 변경 8/28 → 완료 9/2", known=ledger.numbers)
    assert attribute(draft, ledger, _unexpected_mail_sources).cite == {0: (full,)}


def test_combination_ranks_new_coverage_then_support_then_number():
    ledger = Ledger()
    _passage(ledger, 1, "반영 변경 8/14")
    _passage(ledger, 2, "최초 8/14 또는 8/28")
    _passage(ledger, 3, "완료 9/2")
    _passage(ledger, 4, "반영 일정 9/2")
    _passage(ledger, 5, "반영 내역 9/2")
    draft = parse_draft("최초 반영 8/14 → 변경 8/28 → 반영 9/2", known=ledger.numbers)
    assert attribute(draft, ledger, _unexpected_mail_sources).cite == {0: (2, 4)}


def test_combination_within_mail_layer_registers_lines_once():
    ledger = Ledger()
    source = MailSource(9, "최초 일정은 8/14\n변경 일정은 8/28\n완료 일정은 9/2", {})
    draft = parse_draft("최초 8/14 → 변경 8/28 → 완료 9/2\n\n8/14부터 9/2까지", known=())
    result = attribute(draft, ledger, lambda: [source])
    assert result.cite == {0: (1, 2, 3), 1: (1, 3)} and result.mail == 2
    assert [ledger.get(n).text for n in sorted(ledger.numbers)] == source.text.splitlines()


def test_incomplete_mail_combination_keeps_registration_budget_available():
    ledger = Ledger()
    source = MailSource(9, "최초 일정은 8/14\n변경 일정은 8/28", {})
    draft = parse_draft("최초 8/14와 변경 8/28\n\n변경 8/28", known=())
    result = attribute(draft, ledger, lambda: [source], max_new=1)
    assert result.cite == {1: (1,)} and result.unmatched == 1
    assert ledger.get(1).text == "변경 일정은 8/28"


def test_combination_does_not_mix_layers_or_register_incomplete_candidates():
    ledger = Ledger()
    number = _passage(ledger, 1, "최초 8/14로 결정했습니다.")
    source = MailSource(9, "변경 일정은 8/28", {})
    draft = parse_draft("최초 8/14와 변경 8/28", known=ledger.numbers)
    result = attribute(draft, ledger, lambda: [source])
    assert result.cite == {} and result.unmatched == 1 and ledger.numbers == {number}


def test_ranks_by_support_overlap_and_caps_three():
    ledger = Ledger()
    for text in (
        "총합은 2개입니다.",
        "변경 이력은 2건입니다.",
        "제품 수량은 2개입니다.",
        "충전 장치에는 예비 제품 수량 2개가 필요합니다.",
        "예비 제품만 2개이며 따로 보관합니다.",
    ):
        _passage(ledger, 1, text)
    draft = parse_draft("예비 제품 수량은 2", known=ledger.numbers)
    result = attribute(draft, ledger, lambda: [])
    assert result.cite == {0: (4, 3, 5)}


def test_hidden_evidence_is_not_candidate():
    first = Ledger()
    _passage(first, 1, "납품 대상은 B-02")
    ledger = Ledger.load(first.dump())
    ledger.restrict([])
    draft = parse_draft("B-02를 납품합니다.", known=ledger.numbers)
    result = attribute(draft, ledger, lambda: [])
    assert result.cite == {} and result.unmatched == 1


def test_second_layer_registers_mail_line_once():
    ledger = Ledger()
    source = MailSource(9, "머리\nB-02 일정은 T-02 기준으로 확정\n끝", {"subject": "일정"})
    draft = parse_draft("B-02는 T-02 기준입니다.\n\nT-02 기준 B-02 확정.", known=ledger.numbers)
    reads = []

    def mail_sources():
        reads.append(source.mail_id)
        return [source]

    result = attribute(draft, ledger, mail_sources)
    number = result.cite[0][0]
    assert result.cite[1] == (number,) and ledger.get(number).mail_id == 9 and result.mail == 2
    assert ledger.get(number).text == "B-02 일정은 T-02 기준으로 확정"
    assert reads == [9] and result.ledger == 0


def test_unregistrable_mail_line_is_skipped():
    ledger = Ledger()
    source = MailSource(9, "B-02 " + "가" * 297 + "\nB-02", {})
    draft = parse_draft("B-02를 납품합니다.", known=ledger.numbers)
    result = attribute(draft, ledger, lambda: [source])
    assert result.cite == {} and result.unmatched == 1
    assert not ledger.numbers


def test_new_evidence_cap_still_allows_reusing_registered_line():
    ledger = Ledger()
    source = MailSource(9, "B-02 납품 일정 확정\nC-03 검수 일정 확정", {})
    draft = parse_draft("B-02 일정입니다.\n\nC-03 일정입니다.\n\nB-02가 확정됐습니다.", known=())
    result = attribute(draft, ledger, lambda: [source], max_new=1)
    assert result.cite == {0: (1,), 2: (1,)} and result.unmatched == 1


def test_neighbor_fallback_without_required_tokens():
    ledger = Ledger()
    ledger.add_meta(10, {})
    number = ledger.add_meta(20, {})
    draft = parse_draft("일정이 연기되었습니다. [2]\n후속 조치를 논의했습니다.", known=ledger.numbers)
    result = attribute(draft, ledger, _unexpected_mail_sources)
    assert result.cite == {0: (number,)} and result.ledger == 1


def test_absence_is_dropped_not_matched():
    ledger = Ledger()
    draft = parse_draft("첨부 내용은 메일에서 찾지 못했습니다.", known=ledger.numbers)
    result = attribute(draft, ledger, _unexpected_mail_sources)
    assert result.drop == {0} and result.absence == 1 and result.unmatched == 0


def _unexpected_mail_sources():
    raise AssertionError("메일 본문을 읽을 필요가 없습니다.")


@pytest.mark.parametrize("ref", ["mail:43", "`mail:43`", "thread:460", "[메일 열기](/mail/43)"])
def test_internal_refs_are_not_tokens(ref: str) -> None:
    assert tokens(f"EG250A 회의 {ref} 9/3").required == {"eg250a", "d:9-3"}


def test_line_with_internal_ref_matches_evidence() -> None:
    ledger = Ledger()
    number = _passage(ledger, 43, "EG250A 2차 초도품 시험은 9/3에 합니다.")
    draft = parse_draft("원본 메일 (mail:43): EG250A 2차 초도품 시험은 9/3입니다.", known=ledger.numbers)
    assert attribute(draft, ledger, lambda: ()).cite == {0: (number,)}
