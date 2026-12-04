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
    assert tokens("5/29, 5월 29일, 2026-05-29").required == {"d:5-29", "y:2026"}
    assert tokens("B-02는 NR4와 EMC").required == {"b-02", "nr4", "emc"}
    assert "충전시스템설계팀" in tokens("충전시스템설계팀의 값").support


def test_decimal_time_date_and_code_tokens_keep_distinct_values():
    assert tokens("1.50억 99.0 -2.50 2026.05.29 09:00 AB-123X").required == {
        "150000000",
        "99",
        "-2.5",
        "d:5-29",
        "y:2026",
        "t:9:00",
        "ab-123x",
    }
    assert tokens("3,100").required != tokens("3,100만").required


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


def test_required_tokens_split_across_evidence_is_not_candidate():
    ledger = Ledger()
    _passage(ledger, 1, "설계 대상은 B-02")
    _passage(ledger, 2, "기준 문서는 T-02")
    draft = parse_draft("B-02는 T-02 기준", known=ledger.numbers)
    result = attribute(draft, ledger, lambda: [])
    assert result.cite == {} and result.unmatched == 1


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
