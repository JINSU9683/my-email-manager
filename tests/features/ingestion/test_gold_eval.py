"""적재 정답 채점(`mailmgr ingest eval`)의 짝짓기·항목 판정을 합성 정답으로 확인한다."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from io import BytesIO, TextIOWrapper
from pathlib import Path
from typing import Any

import pytest

from mailmgr.app.ingest_eval_cli import ingest_eval_command
from mailmgr.core.store import Store
from mailmgr.features.attachments.schema import ATTACHMENTS_MIGRATIONS
from mailmgr.features.ingestion.domain.gold_eval import (
    AppMail,
    AppQuote,
    compare,
    evaluate,
    gold_cells,
    markdown_tables,
)
from mailmgr.features.ingestion.gold_read import read_app_mails

SIG = "김하나 드림\n가상전자 설계팀"
ROOT_TEXT = "다음 주 화요일 시험 일정을 공유드립니다. 시료는 두 개를 준비해 주세요."
REPLY_TEXT = "확인했습니다. 시료 두 개를 월요일까지 보내겠습니다."
QUOTED_TEXT = "지난번 회의에서 정한 시험 조건을 정리해 보냅니다. 온도는 85도로 합니다."


def _original(oid: str, **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "oid": oid,
        "in_pst": True,
        "message_id": f"<{oid}@example.test>",
        "copies": [{"pst": "base"}],
        "subject": "시험 일정",
        "from": {"name": "김하나", "address": "hana@example.test"},
        "sent_at": "2026-08-01T09:00:00+09:00",
        "thread": "T1",
        "parent": None,
        "body": {"new_text": ROOT_TEXT, "inline_replies": [], "signature": {"text": SIG, "format": "text"}},
        "quote_blocks": [],
        "quoted_in": [],
        "attachments": [],
        "images": [],
        "tables": [],
    }
    base.update(extra)
    return base


def _header(subject: str = "시험 조건", sent: str = "2026년 7월 30일 오후 2:00") -> dict[str, str]:
    return {
        "style": "outlook_ko_html",
        "from_text": "박둘 <dul@example.test>",
        "sent_text": sent,
        "subject_text": subject,
    }


def _gold(**extra: Any) -> dict[str, Any]:
    quoted_only = _original(
        "QO-1",
        in_pst=False,
        message_id=None,
        copies=[],
        subject="시험 조건",
        **{"from": {"name": "박둘", "address": "dul@example.test"}},
        sent_at="2026-07-30T14:00:00+09:00",
        body={"new_text": QUOTED_TEXT, "inline_replies": [], "signature": {"text": "", "format": "none"}},
        quoted_in=[{"oid": "M2", "depth": 1}],
    )
    reply = _original(
        "M2",
        subject="RE: 시험 일정",
        parent="M1",
        sent_at="2026-08-01T10:00:00+09:00",
        body={
            "new_text": f"{REPLY_TEXT}\n항목 값\n온도 85",
            "inline_replies": [],
            "signature": {"text": SIG, "format": "text"},
        },
        quote_blocks=[{"depth": 1, "original": "QO-1", "header": _header()}],
        attachments=[{"filename": "조건.xlsx", "sha256": "aa"}],
        images=[{"sha256": "logo", "section": "new", "depth": 0, "role": "signature", "external": False}],
        tables=[{"section": "new", "depth": 0, "role": "content", "cells": [["항목", "값"], ["온도", "85"]]}],
    )
    gold: dict[str, Any] = {
        "schema_version": "ingest_gold_v2",
        "release": "test_v0",
        "originals": [_original("M1"), reply, quoted_only],
        "threads": [
            {"thread": "T1", "root": "M1", "members": ["M1", "M2", "QO-1"], "subject_changed": False}
        ],
        "duplicates": [{"oid": "M1", "copies": 2, "reason": "multi_folder"}],
        "resends": [],
    }
    gold.update(extra)
    return gold


def _mail(mid: int, **extra: Any) -> AppMail:
    base: dict[str, Any] = {
        "id": mid,
        "message_id": None,
        "is_restored": False,
        "subject": "시험 일정",
        "sender_name": "김하나",
        "sender_address": "hana@example.test",
        "sent_at": datetime(2026, 8, 1, 0, 0, tzinfo=UTC),
        "new_body_md": f"{ROOT_TEXT}\n\n{SIG}",
        "signature_md": SIG,
        "thread_id": 1,
        "parent_id": None,
        "copies": 1,
    }
    base.update(extra)
    return AppMail(**base)


def _perfect() -> list[AppMail]:
    return [
        _mail(1, message_id="<M1@example.test>", copies=2),
        _mail(
            2,
            message_id="<m2@EXAMPLE.test>",
            subject="RE: 시험 일정",
            sent_at=datetime(2026, 8, 1, 1, 0, tzinfo=UTC),
            new_body_md=f"{REPLY_TEXT}\n\n| 항목 | 값 |\n|---|---|\n| 온도 | 85 |\n\n{SIG}",
            parent_id=1,
            quotes=(AppQuote(QUOTED_TEXT, 3),),
            attachments=(("조건.xlsx", "aa"),),
            images=(("logo", True),),
        ),
        _mail(
            3,
            is_restored=True,
            subject="시험 조건",
            sender_name="박둘",
            sender_address="dul@example.test",
            sent_at=datetime(2026, 7, 30, 5, 0, 30, tzinfo=UTC),
            new_body_md=QUOTED_TEXT,
            signature_md="",
            parent_id=None,
        ),
    ]


def _rates(report: dict[str, Any]) -> dict[str, float | None]:
    return {name: item["rate"] for name, item in report["items"].items()}


def test_matching_app_scores_every_item_fully() -> None:
    report = evaluate(_gold(), _perfect())

    assert report["unmatched"] == {"missing_mails": [], "extra_mails": []}
    assert set(_rates(report).values()) == {1.0}
    assert report["items"]["restore"]["total"] == 1
    assert report["items"]["thread"]["parent_rate"] == 1.0
    assert report["unscored_sections"] == []


def test_images_of_excluded_mails_are_counted_apart() -> None:
    # 분류에서 제외된 메일은 설계상 그림을 분석하지 않는다. 역할 판정 실패로 세지 않는다.
    mails = _perfect()
    mails[1] = replace(mails[1], images=(("logo", None),), excluded=True)

    image = evaluate(_gold(), mails)["items"]["image"]

    assert image["total"] == 0
    assert image["excluded_mail_images"] == 1


def test_failures_keep_numbers_and_kinds_only() -> None:
    mails = _perfect()
    mails[0] = _mail(1, message_id="<M1@example.test>", copies=1, signature_md="")  # 서명 못 뗌
    mails[1] = _mail(
        2,
        message_id="<M2@example.test>",
        subject="RE: 시험 일정",
        new_body_md=REPLY_TEXT,
        signature_md="",
        parent_id=1,
        thread_id=2,
        quotes=(AppQuote(QUOTED_TEXT, None),),
    )
    report = evaluate(_gold(), mails)
    items = report["items"]

    assert items["signature"]["failure_kinds"] == {"missed": 2}
    assert items["new_body"]["failure_kinds"] == {"signature_left": 1, "text": 1}  # 2번은 표를 잃음
    assert items["quote_link"]["failure_kinds"] == {"empty_link": 1}
    assert items["thread"]["failure_kinds"] == {"split": 1}
    assert items["duplicate"]["failure_kinds"] == {"copies": 1}
    assert items["table"]["failure_kinds"] == {"count": 1}
    failure = items["signature"]["failures"][0]
    assert set(failure) == {"oid", "mail_id", "kind"}
    assert QUOTED_TEXT not in json.dumps(report, ensure_ascii=False)


def test_restore_split_and_wrong_time_are_named() -> None:
    mails = _perfect()
    twin = _mail(
        4,
        is_restored=True,
        subject="시험 조건",
        sender_name="박둘",
        sender_address=None,
        sent_at=datetime(2026, 7, 30, 5, 1, tzinfo=UTC),
        new_body_md=QUOTED_TEXT,
        signature_md="",
    )
    split = evaluate(_gold(), [*mails, twin])["items"]["restore"]
    assert split["failure_kinds"] == {"split": 1}
    assert split["split_extra"] == 1

    shifted = [
        *mails[:2],
        _mail(
            3,
            is_restored=True,
            subject="시험 조건",
            sender_name="박둘",
            sender_address="dul@example.test",
            sent_at=datetime(2026, 7, 30, 6, 0, tzinfo=UTC),  # 머리 시간대를 잘못 읽어 한 시간 어긋남
            new_body_md=QUOTED_TEXT,
            signature_md="",
        ),
    ]
    report = evaluate(_gold(), shifted)
    assert report["items"]["restore"]["failure_kinds"] == {"wrong_time": 1}
    assert report["items"]["restore"]["extra_restored"] == [3]
    assert report["items"]["quote_link"]["failure_kinds"] == {"target_unmatched": 1}


def test_unrecoverable_quote_must_stay_unlinked() -> None:
    gold = _gold()
    reply = gold["originals"][1]
    reply["quote_blocks"] = [
        {"depth": 1, "original": "QO-1", "header": {"style": "none", "from_text": "", "sent_text": ""}}
    ]
    mails = _perfect()[:2]

    report = evaluate(gold, mails)

    assert report["items"]["quote_link"]["failure_kinds"] == {"wrong_link": 1}
    assert report["items"]["restore"]["total"] == 0
    # 복원할 수 없는 원래 메일은 스레드 구성원에서 뺀다.
    assert report["items"]["thread"]["rate"] == 1.0


def test_resend_merged_into_one_app_mail_is_wrong() -> None:
    gold = _gold(duplicates=[], resends=[{"oids": ["M1", "M2"], "reason": "resend"}])
    mails = _perfect()
    mails[1] = _mail(2, message_id="<M1@example.test>")

    report = evaluate(gold, mails)

    assert report["unmatched"]["missing_mails"] == ["M2"]
    assert report["items"]["duplicate"]["failure_kinds"] == {"merged": 1}


def _forward_case(fmt: str, guid2: str = "same") -> dict[str, Any]:
    """M10·G5 모양의 전달 사례. old: 파생 그룹(derived_from_message_id)과 expected_threads 2(옛 해석),
    new: 정답지를 설계 결정 1로 다시 만든 모양(한 그룹, 한 스레드)."""
    member = [{"oid": "M1", "message_id": "<M1@example.test>"}]
    fw = [{"oid": "M2", "message_id": "<M2@example.test>"}]
    threads: list[dict[str, Any]]
    if fmt == "old":
        threads = [
            {"members": member, "conversation_guid": "same", "root_message_id": "<M1@example.test>"},
            {
                "members": fw,
                "root_message_id": "<M2@example.test>",
                "derived_from_message_id": "<M1@example.test>",
                "conversation_guid": guid2,
            },
        ]
    else:
        threads = [
            {"members": member + fw, "conversation_guid": "same", "root_message_id": "<M1@example.test>"}
        ]
    return {
        "id": "G5",
        "kind": "forward",
        "expected_thread_action": "keep_separate",
        "threads": threads,
        "steps": [
            {
                "comparison_available": True,
                "expected_threads": 2 if fmt == "old" else 1,
                "expected_sends": 2,
                "quote_targets": [{"message_id": "<M2@example.test>", "depth": 1, "send_id": "M1"}],
            }
        ],
    }


def _forward_mails(**change: Any) -> list[AppMail]:
    original = _mail(1, message_id="<M1@example.test>", source_thread_id=1)
    forwarded = _mail(
        2,
        message_id="<M2@example.test>",
        source_thread_id=1,
        parent_id=1,
        quotes=(AppQuote(ROOT_TEXT, 1),),
    )
    return [original, replace(forwarded, **change)]


@pytest.mark.parametrize("fmt", ["old", "new"])
@pytest.mark.parametrize(
    ("change", "kind"),
    [
        ({}, ""),
        ({"thread_id": 2}, "split"),
        ({"source_thread_id": 2, "derived_from_mail_id": 1}, "missing_source_group"),
    ],
)
def test_same_key_forward_case_is_one_source_and_one_managed_thread(
    fmt: str, change: dict[str, Any], kind: str
) -> None:
    # 설계 결정 1(2026-12-09): 같은 대화 키의 전달은 원래 분류 1·관리 1. 옛 형식과 새 형식이 같은 판정
    report = evaluate(_gold(thread_merge_cases=[_forward_case(fmt)]), _forward_mails(**change))

    item = report["items"]["thread_merge_cases"]
    assert item["failure_kinds"] == ({kind: 1} if kind else {})


def test_same_key_forward_case_checks_mail_parent_of_forward() -> None:
    report = evaluate(_gold(thread_merge_cases=[_forward_case("old")]), _forward_mails(parent_id=None))

    assert report["items"]["thread_merge_cases"]["failure_kinds"] == {"missing_derivation": 1}


def test_forward_case_with_different_keys_keeps_expected_threads() -> None:
    case = _forward_case("old", guid2="other")
    separate = [
        _mail(1, message_id="<M1@example.test>"),
        *_forward_mails(thread_id=2, source_thread_id=2)[1:],
    ]

    assert evaluate(_gold(thread_merge_cases=[case]), separate)["items"]["thread_merge_cases"]["correct"] == 1
    joined = evaluate(_gold(thread_merge_cases=[case]), _forward_mails())
    assert joined["items"]["thread_merge_cases"]["failure_kinds"] == {"merged": 1}


def test_v3_sections_are_listed_as_unscored() -> None:
    report = evaluate(
        _gold(schema_version="ingest_gold_v3", complex_threads=[], parser_commit_matrix=[]),
        _perfect(),
    )

    assert report["unscored_sections"] == ["parser_commit_matrix"]


def _complex_case() -> tuple[dict[str, Any], list[AppMail]]:
    case = {
        "id": "C01",
        "root": "M1",
        "members": ["M1", "M2", "M3"],
        "derived": {"root": "M4", "parent": "M3", "members": ["M4"]},
        "messages": [
            {
                "oid": f"M{i}",
                "message_id": f"<M{i}@example.test>",
                "parent_message_id": f"<M{i - 1}@example.test>" if i > 1 else None,
                "pst": "base" if i < 3 else "recent",
            }
            for i in range(1, 5)
        ],
        "steps": [{"main": 2, "derived": 0}, {"main": 3, "derived": 1}],
    }
    mails = [
        _mail(
            i,
            message_id=f"<m{i}@example.test>",
            parent_id=i - 1 if i > 1 else None,
            sent_at=datetime(2026, 8, 1, i, tzinfo=UTC),
            source_thread_id=2 if i == 4 else 1,
            derived_from_mail_id=3 if i == 4 else None,
        )
        for i in range(1, 5)
    ]
    return case, mails


def test_complex_thread_matches_original_groups_even_after_management_merge() -> None:
    case, mails = _complex_case()
    report = evaluate(_gold(complex_threads=[case]), mails)

    item = report["items"]["complex_threads"]
    assert item["correct"] == item["total"] == 1
    assert item["by_structure"] == {"derived": {"total": 1, "correct": 1, "rate": 1.0}}
    baseline = evaluate(_gold(), mails)
    assert compare(baseline, report)["complex_threads"]["only_one_side"] == ["C01"]


@pytest.mark.parametrize(
    ("index", "change", "kind"),
    [
        (0, {"message_id": None}, "missing_member"),
        (1, {"source_thread_id": 3}, "split"),
        (3, {"source_thread_id": 1}, "merged"),
        (0, {"parent_id": 2}, "wrong_root"),
        (3, {"derived_from_mail_id": 2}, "missing_derivation"),
        (2, {"parent_id": 1}, "wrong_parent"),
        (2, {"sent_at": datetime(2026, 8, 1, 0, tzinfo=UTC)}, "wrong_order"),
    ],
)
def test_complex_thread_reports_first_failed_check(index: int, change: dict[str, Any], kind: str) -> None:
    case, mails = _complex_case()
    gold = _gold(complex_threads=[case])
    baseline = evaluate(gold, mails)
    mails[index] = replace(mails[index], **change)

    report = evaluate(gold, mails)

    assert report["items"]["complex_threads"]["failures"] == [{"oid": "C01", "mail_id": None, "kind": kind}]
    assert compare(baseline, report)["complex_threads"]["broken"] == ["C01"]


def test_complex_thread_rejects_extra_members_in_source_group() -> None:
    case, mails = _complex_case()
    mails.append(_mail(5, message_id="<extra@example.test>"))

    report = evaluate(_gold(complex_threads=[case]), mails)

    assert report["items"]["complex_threads"]["failure_kinds"] == {"wrong_member_count": 1}


def _long_case(fmt: str) -> tuple[dict[str, Any], list[AppMail]]:
    """L1 모양: 부모 없는 구성원이 둘(M1, M3: 대화를 다시 연 메일)이고, M4는 같은 대화 키로 M2를 전달했다.
    old: 옛 형식(derived에 M4·M5), new: 결정 1로 다시 만든 형식(derived 빈 객체, main에 시각 순).
    M3은 전달 가지보다 늦게 보냈다: 옛 형식의 두 목록을 이어 붙이면 시각 순서가 아니다."""
    parents = {1: None, 2: 1, 3: None, 4: 2, 5: 4}
    hours = {1: 1, 2: 2, 3: 9, 4: 3, 5: 4}
    case: dict[str, Any] = {
        "id": "L1",
        "root": "M1",
        "messages": [
            {
                "oid": f"M{i}",
                "message_id": f"<M{i}@example.test>",
                "parent_message_id": f"<M{p}@example.test>" if p else None,
                "pst": "base",
            }
            for i, p in parents.items()
        ],
    }
    if fmt == "old":
        case |= {
            "members": ["M1", "M2", "M3"],
            "derived": {"root": "M4", "parent": "M2", "members": ["M4", "M5"]},
            "steps": [{"main": 3, "derived": 2}],
        }
    else:
        case |= {
            "members": ["M1", "M2", "M4", "M5", "M3"],
            "derived": {"root": None, "parent": None, "members": []},
            "steps": [{"main": 5, "derived": 0}],
        }
    mails = [
        _mail(
            i,
            message_id=f"<M{i}@example.test>",
            parent_id=p,
            sent_at=datetime(2026, 8, 1, hours[i], tzinfo=UTC),
            source_thread_id=1,
            conversation_key="k1",
        )
        for i, p in parents.items()
    ]
    return case, mails


@pytest.mark.parametrize("fmt", ["old", "new"])
@pytest.mark.parametrize(
    ("index", "change", "kind"),
    [
        (None, {}, ""),
        (2, {"parent_id": 1}, "wrong_root"),
        (0, {"parent_id": 3}, "wrong_root"),
        (3, {"source_thread_id": 2, "derived_from_mail_id": 2}, "split"),
        (4, {"derived_from_mail_id": 2}, "missing_derivation"),
        (3, {"parent_id": 1}, "wrong_parent"),
        (4, {"sent_at": datetime(2026, 8, 1, 0, tzinfo=UTC)}, "wrong_order"),
    ],
)
def test_complex_thread_with_several_heads_and_same_key_forward(
    fmt: str, index: int | None, change: dict[str, Any], kind: str
) -> None:
    case, mails = _long_case(fmt)
    if index is not None:
        mails[index] = replace(mails[index], **change)

    item = evaluate(_gold(complex_threads=[case]), mails)["items"]["complex_threads"]

    assert item["failure_kinds"] == ({kind: 1} if kind else {})
    assert item["by_structure"] == {"main": {"total": 1, "correct": int(not kind), "rate": float(not kind)}}


def test_complex_thread_empty_derived_object_is_no_branch() -> None:
    case, mails = _complex_case()
    case["members"] = ["M1", "M2", "M3", "M4"]
    case["derived"] = {"root": None, "parent": None, "members": []}
    case["steps"] = [{"main": 4, "derived": 0}]
    mails = [replace(m, source_thread_id=1, derived_from_mail_id=None) for m in mails]

    item = evaluate(_gold(complex_threads=[case]), mails)["items"]["complex_threads"]

    assert item["correct"] == item["total"] == 1


def test_compare_names_fixed_and_broken_ids() -> None:
    base = {
        "items": {
            "signature": {
                "rate": 0.5,
                "failures": [{"oid": "M1"}, {"oid": "M2"}, {"oid": "Q9"}],
                "judged": ["M1", "M2", "M3", "Q9"],
            }
        }
    }
    new = {
        "items": {
            "signature": {
                "rate": 0.5,
                "failures": [{"oid": "M2"}, {"oid": "M3"}],
                "judged": ["M1", "M2", "M3"],
            }
        }
    }

    result = compare(base, new)["signature"]

    # Q9는 새 쪽에서 짝을 잃어 판정되지 않았다. 맞게 바뀐 것으로 세지 않는다.
    assert result == {"base": 0.5, "new": 0.5, "fixed": ["M1"], "broken": ["M3"], "only_one_side": ["Q9"]}


def test_markdown_tables_reads_cells_without_separator() -> None:
    text = "앞 글\n| 항목 | 값 |\n|:--|--:|\n| 온도 | 85 |\n\n뒤 글\n| 하나 |\n"

    assert markdown_tables(text) == [[["항목", "값"], ["온도", "85"]], [["하나"]]]


def test_gold_cells_fill_merged_cells_like_the_app() -> None:
    # 앱은 Markdown 표에 병합을 못 쓰므로 병합된 모든 칸에 같은 값을 넣는다(수집 설계 "병합 칸 채우기").
    table = {
        "cells": [["항목", "구분", "금액"], ["RE", "수직", "800"], ["", "수평", "800"], ["합계", "", "1600"]],
        "merged": [
            {"row": 1, "col": 0, "rowspan": 2, "colspan": 1},
            {"row": 3, "col": 0, "rowspan": 1, "colspan": 2},
        ],
    }

    assert gold_cells(table) == [
        ["항목", "구분", "금액"],
        ["RE", "수직", "800"],
        ["RE", "수평", "800"],
        ["합계", "합계", "1600"],
    ]
    assert gold_cells({"cells": [["a"]], "merged": [{"row": 5, "col": 0, "rowspan": 2, "colspan": 1}]}) == [
        ["a"]
    ]


def _insert(store: Store) -> None:
    store.migrate(ATTACHMENTS_MIGRATIONS)  # 본문 그림의 장식 판정(image)은 첨부 기능 표다.
    q = store.writer.execute
    rows = [
        (1, "<M1@example.test>", 0, "시험 일정", "김하나", "hana@example.test", "2026-08-01T00:00:00Z"),
        (2, "<M2@example.test>", 0, "RE: 시험 일정", "김하나", "hana@example.test", "2026-08-01T01:00:00Z"),
        (3, None, 1, "시험 조건", "박둘", "dul@example.test", "2026-07-30T05:00:30Z"),
    ]
    q("INSERT INTO thread(id, conversation_key) VALUES (1, 'k')")
    for mid, message_id, restored, subject, name, address, sent in rows:
        q(
            "INSERT INTO mail(id, internet_message_id, is_restored, subject, sender_name, sender_address,"
            " sent_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, '2026-08-01')",
            (mid, message_id, restored, subject, name, address, sent),
        )
        q("INSERT INTO thread_member VALUES (?, 1, ?, 'root', 0)", (mid, 1 if mid == 2 else None))
    bodies = {
        1: (f"{ROOT_TEXT}\n\n{SIG}", SIG),
        2: (f"{REPLY_TEXT}\n\n| 항목 | 값 |\n|---|---|\n| 온도 | 85 |\n\n{SIG}", SIG),
        3: (QUOTED_TEXT, ""),
    }
    for mid, (body, sig) in bodies.items():
        q(
            "INSERT INTO mail_body(mail_id, body_source, new_body_md, signature_md, normalizer_version)"
            " VALUES (?, 'plain', ?, ?, 20)",
            (mid, body, sig),
        )
    q(
        "INSERT INTO body_block(mail_id, seq, kind, text_md, quoted_mail_id) VALUES (2, 1, 'quote', ?, 3)",
        (QUOTED_TEXT,),
    )
    q(
        "INSERT INTO attachment(mail_id, ordinal, filename, blob_hash, method, is_inline)"
        " VALUES (2, 0, '조건.xlsx', 'aa', 'file', 0)"
    )
    q("INSERT INTO image(blob_hash, status, is_decorative) VALUES ('logo', 'ok', 1)")
    q("INSERT INTO body_image(mail_id, seq, blob_hash, origin) VALUES (2, 0, 'logo', 'cid')")


def test_gold_reader_preserves_origin_without_derivation_after_merge(store: Store) -> None:
    _insert(store)
    q = store.writer.execute
    q("INSERT INTO thread(id, conversation_key) VALUES (2, 'derived')")
    q("UPDATE thread SET derived_from_mail_id = 2 WHERE id = 1")
    q("INSERT INTO thread_origin VALUES (2, 2, NULL)")

    mail = next(mail for mail in read_app_mails(store.writer) if mail.id == 2)

    assert mail.source_thread_id == 2
    assert mail.derived_from_mail_id is None


def test_gold_reader_counts_mail_signature_images_as_decorative(store: Store) -> None:
    """크기로는 내용 그림이어도 그 메일의 서명 그림이면 앱은 장식처럼 해석·검색에서 뺀다."""
    _insert(store)
    q = store.writer.execute
    q("INSERT INTO image(blob_hash, status, is_decorative) VALUES ('banner', 'ok', 0)")
    q("INSERT INTO body_image(mail_id, seq, blob_hash, origin) VALUES (1, 0, 'banner', 'cid')")
    q("INSERT INTO body_image(mail_id, seq, blob_hash, origin) VALUES (2, 1, 'banner', 'cid')")
    q("INSERT INTO signature_image(mail_id, blob_hash) VALUES (1, 'banner')")

    images = {mail.id: dict(mail.images) for mail in read_app_mails(store.writer)}

    assert images[1]["banner"] is True
    assert images[2] == {"logo": True, "banner": False}


def test_command_reads_database_and_writes_report(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _insert(store)
    release = tmp_path / "release"
    release.mkdir()
    gold = _gold(duplicates=[])
    (release / "ingest_gold_v2.json").write_text(json.dumps(gold, ensure_ascii=False), "utf-8")
    report_path = tmp_path / "report.json"

    code = ingest_eval_command(store.data_dir, release, report_path, None)

    assert code == 0
    report = json.loads(report_path.read_text("utf-8"))
    assert report["gold_file"] == "ingest_gold_v2.json"
    assert report["normalizer_versions"] == {"20": 3}
    assert {k: v for k, v in _rates(report).items() if k != "duplicate"} == dict.fromkeys(
        [
            "signature",
            "new_body",
            "quote_link",
            "restore",
            "subject",
            "thread",
            "attachment",
            "image",
            "table",
        ],
        1.0,
    )
    # Windows 콘솔의 CP949 출력에서도 비교까지 끝난다.
    with TextIOWrapper(BytesIO(), encoding="cp949") as output, monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", output)
        assert ingest_eval_command(store.data_dir, release, None, report_path) == 0


def test_command_without_gold_stops(store: Store, tmp_path: Path) -> None:
    assert ingest_eval_command(store.data_dir, tmp_path, None, None) == 2
