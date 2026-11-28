from mailmgr.core.contacts import (
    SignatureFields,
    contact_fields,
    display_name_fields,
    field_changes,
    is_own_signature,
    merge_fields,
    signature_hash,
    signature_lines,
    split_signature_rule,
)


def test_other_persons_closing_line_is_not_own_signature():
    sig = "김도윤 드림\n\n볼트모빌리티㈜ 파워트레인시험팀"  # 평가 DB 999번(최민재의 FW)
    assert not is_own_signature(sig, ["최민재"])
    assert is_own_signature(sig, ["김도윤"])
    assert is_own_signature("볼트모빌리티㈜ 품질보증팀", ["김서연"])


def test_closing_line_with_title_after_name_counts_as_that_name():
    assert is_own_signature("이수연 책임 드림\nPE팀", ["이수연"])
    assert not is_own_signature("이수연 책임 드림\nPE팀", ["최민재"])


def test_rule_split_reads_org_dept_title():
    got = split_signature_rule("팀장 / 볼트모빌리티㈜ | 파워트레인개발실 PE팀", ["이수연"])
    assert got == SignatureFields("볼트모빌리티㈜", "파워트레인개발실 PE팀", "팀장")


def test_rule_split_reads_org_and_dept_on_one_line():
    got = split_signature_rule("볼트모빌리티㈜ 품질보증팀", ["김서연"])
    assert got == SignatureFields("볼트모빌리티㈜", "품질보증팀", "")


def test_rule_split_leaves_unknown_lines_out():
    got = split_signature_rule("Jane Doe\nT. 031-000-1234\njane@x.example\nSeoul, Korea", ["Jane Doe"])
    assert got == SignatureFields()


def test_merge_takes_latest_non_empty_value_per_field():
    newest = (SignatureFields("볼트모빌리티㈜", "파워트레인개발실 PE팀", ""), "2026-09-01T00:00:00Z", 1096)
    older = (SignatureFields("볼트모빌리티㈜", "파워트레인개발실 PE팀", "팀장"), "2026-08-11T00:00:00Z", 900)
    fields, evidence = merge_fields([older, newest])
    assert fields == SignatureFields("볼트모빌리티㈜", "파워트레인개발실 PE팀", "팀장")
    assert evidence == {"org": 1096, "dept": 1096, "title": 900}


def test_merge_of_nothing_is_empty():
    assert merge_fields([]) == (SignatureFields(), {})


def test_signature_hash_ignores_outer_and_line_spaces():
    assert signature_hash(" A팀 \n B ") == signature_hash("A팀\nB")
    assert signature_hash("A팀") != signature_hash("B팀")


def test_signature_lines_drop_phone_address_and_name():
    lines = signature_lines(
        "이수연 드림\n팀장 / 볼트모빌리티㈜\nT. 031-000-1234\nsuyeon@x.example", ["이수연"]
    )
    assert lines == ["팀장 / 볼트모빌리티㈜"]


def test_display_name_fields_read_title_and_dept_after_the_name():
    # 평가 DB 동명이인: 자기 서명이 없는 박지훈(jihoon.park2)의 표시 이름.
    assert display_name_fields(["박지훈", "박지훈 책임매니저 (생산기술팀)"]) == SignatureFields(
        "", "생산기술팀", "책임매니저"
    )
    assert display_name_fields(["김도윤/파워트레인시험팀/책임"]) == SignatureFields(
        "", "파워트레인시험팀", "책임"
    )
    assert display_name_fields(["안성범 차장 [한결파워텍㈜ 품질보증팀]"]) == SignatureFields(
        "한결파워텍㈜", "품질보증팀", "차장"
    )


def test_display_name_fields_skip_lists_and_plain_names():
    assert display_name_fields(["PE팀 전체"]) == SignatureFields()
    assert display_name_fields(["Lukas Brenner (Nordwave)", "이수연"]) == SignatureFields()


def test_contact_fields_prefer_signature_and_fill_gaps_from_display_name():
    entries = [(SignatureFields("볼트모빌리티㈜", "", "팀장"), "2026-09-01", 5)]
    fields, evidence = contact_fields(entries, ["이수연 책임 (PE팀)"])
    assert fields == SignatureFields("볼트모빌리티㈜", "PE팀", "팀장")
    assert evidence == {"org": 5, "title": 5}


def _sig(org: str = "", dept: str = "", title: str = "", at: str = "", mid: int = 0):
    return (SignatureFields(org, dept, title), at, mid)


def test_field_changes_show_the_value_before_the_current_one():
    # 평가 DB 김도윤: 선임연구원(06-16, 07-13) → 책임연구원(08-14부터).
    entries = [
        _sig("볼트㈜", "PE팀", "선임연구원", "2026-06-16", 1),
        _sig("볼트㈜", "PE팀", "선임연구원", "2026-07-13", 2),
        _sig("볼트㈜", "차량개발PM팀", "책임연구원", "2026-08-14", 3),
        _sig("볼트㈜", "", "", "2026-09-03", 4),  # 짧은 회신 서명: 빈 칸은 바뀐 것이 아니다
    ]
    assert field_changes(entries) == {"dept": "PE팀", "title": "선임연구원"}


def test_alternating_signatures_are_not_a_change():
    # 평가 DB Lukas: Senior FAE(05-21) · Field Application Engineering(08-13) · Senior FAE(08-14, 08-26).
    entries = [
        _sig(title="Senior FAE", at="2026-05-21", mid=1),
        _sig(title="Field Application Engineering", at="2026-08-13", mid=2),
        _sig(title="Senior FAE", at="2026-08-26", mid=3),
    ]
    assert field_changes(entries) == {}


def test_spelling_variants_and_translations_are_not_a_change():
    entries = [
        _sig(dept="차량EMC시험실", title="책임연구원", at="2026-04-28", mid=1),
        _sig(
            dept="모빌리티EMC시험센터 차량EMC시험실", title="Senior Research Engineer", at="2026-05-04", mid=2
        ),
    ]
    assert field_changes(entries) == {}
    assert (
        field_changes([_sig(title="Quality Engineer", at="1"), _sig(title="Quality Engineering", at="2")])
        == {}
    )
