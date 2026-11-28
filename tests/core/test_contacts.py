from mailmgr.core.contacts import (
    SignatureFields,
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
