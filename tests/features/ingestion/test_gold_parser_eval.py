"""적재 정답 v3 `parser_cases` 채점: 인용 수·새 본문·첫 인용 머리 항목을 합성 사례로 확인한다."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from mailmgr.features.ingestion.domain.gold_eval import AppMail, AppQuote, compare, evaluate

NEW = "검사 조장의 최종 결재 내용도 전달합니다."
QUOTED = "눈금기 검사 절차를 승인합니다. 결재 번호는 AP-1001입니다."
HEADER = (
    "보낸 사람: 민새론 <saeron@example.test>\n"
    "보낸 날짜: 2026년 8월 18일 화요일 오전 9:27\n"
    "받는 사람: 지한솔\n"
    "제목: 눈금기 검사 절차 결재"
)


def _case(case_id: str = "R01", **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": case_id,
        "structure": 1,
        "message_id": f"<{case_id}@example.test>",
        "expected_boundary": True,
        "depth": 1,
        "previous_body_contains": [NEW],
        "quote_body_contains": "결재 번호는 AP-1001",
        "expected_header": {
            "sender": {"status": "present", "value": [{"name": "민새론", "address": "saeron@example.test"}]},
            "sent": {"status": "present", "value": "2026-08-18T09:27:00+09:00"},
            "to": {"status": "present", "value": [{"name": "지한솔", "address": None}]},
            "cc": {"status": "absent_in_source", "value": None},
            "subject": {"status": "present", "value": "눈금기 검사 절차 결재"},
        },
    }
    base.update(extra)
    return base


def _mail(mid: int, case_id: str = "R01", header: str | None = HEADER, **extra: Any) -> AppMail:
    base: dict[str, Any] = {
        "id": mid,
        "message_id": f"<{case_id}@example.test>",
        "is_restored": False,
        "subject": "RE: 눈금기 검사 절차 결재",
        "sender_name": "지한솔",
        "sender_address": "hansol@example.test",
        "sent_at": datetime(2026, 8, 18, 3, 0, tzinfo=UTC),
        "new_body_md": NEW,
        "quotes": (AppQuote(QUOTED, None, header),),
    }
    base.update(extra)
    return AppMail(**base)


def _gold(*cases: dict[str, Any]) -> dict[str, Any]:
    return {"schema_version": "ingest_gold_v3", "originals": [], "threads": [], "parser_cases": list(cases)}


def _item(gold: dict[str, Any], mails: list[AppMail]) -> dict[str, Any]:
    return evaluate(gold, mails)["items"]["parser_cases"]


def test_matching_case_passes_and_section_is_scored() -> None:
    report = evaluate(_gold(_case()), [_mail(1)])

    assert report["items"]["parser_cases"]["correct"] == 1
    assert "parser_cases" not in report["unscored_sections"]


def test_first_failing_check_names_the_failure() -> None:
    item = _item(
        _gold(_case("A"), _case("B"), _case("C"), _case("D")),
        [
            _mail(1, "A", quotes=()),  # 인용을 못 나눔
            _mail(2, "B", header=HEADER.replace("오전 9:27", "오전 10:27")),  # 시각을 다르게 읽음
            _mail(3, "C", new_body_md="다른 글"),  # 새 본문에 앞 조각 글이 없음
        ],
    )

    kinds = {f["oid"]: f["kind"] for f in item["failures"]}
    assert kinds == {"A": "quote_count", "B": "header_sent", "C": "new_body", "D": "mail_missing"}
    assert all(set(f) == {"oid", "mail_id", "kind"} for f in item["failures"])  # 메일 글은 남기지 않는다.


def test_absent_in_source_field_must_stay_empty() -> None:
    with_cc = HEADER.replace("받는 사람: 지한솔", "받는 사람: 지한솔\n참조: 오다림")
    item = _item(_gold(_case()), [_mail(1, header=with_cc)])

    assert item["failure_kinds"] == {"header_cc": 1}


def test_same_address_accepts_other_display_name() -> None:
    english = HEADER.replace("민새론 <", "Saeron Min <")
    assert _item(_gold(_case()), [_mail(1, header=english)])["correct"] == 1


def test_no_boundary_case_expects_no_quote() -> None:
    case = _case(expected_boundary=False, depth=None, quote_body_contains=None, expected_header=None)

    assert _item(_gold(case), [_mail(1, quotes=())])["correct"] == 1
    assert _item(_gold(case), [_mail(1)])["failure_kinds"] == {"quote_count": 1}


def test_v130_case_uses_source_original_as_expected_header() -> None:
    case = {
        "id": "sender_plain",
        "message_id": "<R01@example.test>",
        "source": "O-1",
        "depth": 1,
        "body_contains": NEW,
        "quote_contains": QUOTED,
    }
    gold = _gold(case)
    gold["originals"] = [
        {
            "oid": "O-1",
            "from": {"name": "민새론", "address": "saeron@example.test"},
            "sent_at": "2026-08-18T09:27:00+09:00",
            "subject": "눈금기 검사 절차 결재",
        }
    ]

    item = _item(gold, [_mail(1)])
    assert item["correct"] == 1
    assert item["by_structure"] == {"v1.3.0": {"total": 1, "correct": 1, "rate": 1.0}}


def test_compare_reports_parser_case_changes() -> None:
    base = evaluate(_gold(_case()), [_mail(1, quotes=())])
    new = evaluate(_gold(_case()), [_mail(1)])

    assert compare(base, new)["parser_cases"]["fixed"] == ["R01"]
