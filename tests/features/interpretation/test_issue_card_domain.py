"""이슈 카드 도메인 모델·변경 목록 해석·시험 적용·스레드 상태 계산을 검증한다."""

from __future__ import annotations

import pytest

from mailmgr.features.interpretation.domain.issue_card import (
    ClosedOpenItems,
    Correction,
    Evidence,
    History,
    Issue,
    IssueCard,
    IssueItem,
    MailEvent,
    auto_complete_done_events,
    cap_fact_events,
    check_events,
    closed_issues_with_open_items,
    fact_cap,
    filter_valid_changes,
    filter_valid_events,
    missing_request_mails,
    parse_payload,
    rename_duplicate_refs,
    reorder_issue_closes,
    simulate,
    thread_state,
)
from mailmgr.features.interpretation.domain.thread_card import Line, Member


def _member(n: int, body: str, *, at: str = "") -> Member:
    stamp = at or f"2026-09-0{n}T09:00:00+09:00"
    return Member(
        n=n,
        mail_id=n * 10,
        when=f"2026-09-0{n}(화) 09:00",
        sender="이하늘 <sky@example.test>",
        recipients=("박가람 <river@example.test>",),
        mine=False,
        parent_n=None if n == 1 else n - 1,
        restored=False,
        body=body,
        source=body,
        files=(),
        at=stamp,
    )


def _issue_one(*, status: str = "open", items: tuple[IssueItem, ...] = ()) -> Issue:
    ev = Evidence(1, "교육장 대관 견적을 비교 검토합니다.")
    return Issue(
        no=1,
        title="교육장 대관 선정",
        status=status,
        judgment="견적 검토 중이다.",
        evidence=ev,
        opened_n=1,
        history=(History(status, "견적 검토 중이다.", ev, "2026-09-01T09:00:00+09:00"),),
        items=items,
    )


def test_add_issue_with_nested_items_and_temp_refs() -> None:
    m1 = _member(1, "교육장 대관 견적을 비교 검토합니다.")
    m2 = _member(2, "사무용품 발주 품목을 9월 10일까지 취합해 주세요.")
    card = IssueCard("요약", (_issue_one(),), frozenset())
    changes = [
        {
            "op": "add_issue",
            "ref": "new_1",
            "title": "사무용품 발주",
            "status": "open",
            "judgment": "발주 품목 취합 요청이 들어왔다.",
            "mail": 2,
            "quote": "사무용품 발주 품목을 9월 10일까지 취합해 주세요.",
            "items": [
                {
                    "ref": "new_2",
                    "kind": "action",
                    "text": "박가람이 사무용품 발주 품목을 9월 10일까지 취합한다.",
                    "mail": 2,
                    "quote": "사무용품 발주 품목을 9월 10일까지 취합해 주세요.",
                    "owner": "박가람",
                    "due": "9월 10일까지",
                    "direction": "waiting",
                }
            ],
        },
        {"op": "link_issues", "a": "I1", "b": "new_1"},
    ]
    sim = simulate(card, changes, {1: m1, 2: m2}, {1, 2})
    assert sim.errors == ()
    assert sim.applied == 2
    assert len(sim.card.issues) == 2
    assert sim.card.issues[1].no == 2
    assert len(sim.card.issues[1].items) == 1
    assert sim.card.issues[1].items[0].no == 1
    assert sim.card.issues[1].items[0].direction == "waiting"
    assert sim.card.links == frozenset({(1, 2)})


def test_change_citing_future_mail_is_rejected() -> None:
    m1 = _member(1, "교육장 대관 견적을 비교 검토합니다.")
    m2 = _member(2, "두 번째 메일 본문입니다. 일정 논의를 이어갑니다.")
    m3 = _member(3, "미래 메일에서 대관을 확정했습니다.")
    card = IssueCard("요약", (_issue_one(),), frozenset())
    changes = [
        {
            "op": "set_issue_status",
            "issue": "I1",
            "status": "resolved",
            "judgment": "확정됨",
            "mail": 3,
            "quote": "미래 메일에서 대관을 확정했습니다.",
        }
    ]
    sim = simulate(card, changes, {1: m1, 2: m2, 3: m3}, {1, 2})
    assert len(sim.errors) == 1
    assert sim.errors[0].index == 0
    assert sim.applied == 0
    assert sim.card == card


def test_dependent_change_fails_with_parent() -> None:
    m1 = _member(1, "교육장 대관 견적을 비교 검토합니다.")
    card = IssueCard("요약", (), frozenset())
    changes = [
        {
            "op": "add_issue",
            "ref": "new_1",
            "title": "잘못된 이슈",
            "status": "open",
            "judgment": "근거가 틀리다.",
            "mail": 1,
            "quote": "원문에 존재하지 않는 인용 문장입니다.",
        },
        {
            "op": "add_item",
            "issue": "new_1",
            "kind": "fact",
            "text": "대관 견적을 비교 검토한다.",
            "mail": 1,
            "quote": "교육장 대관 견적을 비교 검토합니다.",
        },
    ]
    sim = simulate(card, changes, {1: m1}, {1})
    assert [e.index for e in sim.errors] == [0, 1]
    assert "앞 변경 실패" in sim.errors[1].reason
    assert sim.applied == 0


def test_closed_issue_needs_reopen_before_add_item() -> None:
    m1 = _member(1, "교육장 대관 견적을 비교 검토합니다.")
    m2 = _member(2, "교육장 대관 조건에 추가 검토가 필요합니다.")
    closed = IssueCard("요약", (_issue_one(status="resolved"),), frozenset())

    sim_fail = simulate(
        closed,
        [
            {
                "op": "add_item",
                "issue": "I1",
                "kind": "open_point",
                "text": "추가 검토 조건을 확인해야 한다.",
                "mail": 2,
                "quote": "교육장 대관 조건에 추가 검토가 필요합니다.",
            }
        ],
        {1: m1, 2: m2},
        {1, 2},
    )
    assert len(sim_fail.errors) == 1
    assert sim_fail.applied == 0

    sim_ok = simulate(
        closed,
        [
            {
                "op": "set_issue_status",
                "issue": "I1",
                "status": "open",
                "judgment": "추가 검토가 생겨 다시 열었다.",
                "mail": 2,
                "quote": "교육장 대관 조건에 추가 검토가 필요합니다.",
            },
            {
                "op": "add_item",
                "issue": "I1",
                "kind": "open_point",
                "text": "추가 검토 조건을 확인해야 한다.",
                "mail": 2,
                "quote": "교육장 대관 조건에 추가 검토가 필요합니다.",
            },
        ],
        {1: m1, 2: m2},
        {1, 2},
    )
    assert sim_ok.errors == ()
    assert sim_ok.applied == 2
    assert sim_ok.card.issues[0].status == "open"
    assert len(sim_ok.card.issues[0].history) == 2
    assert len(sim_ok.card.issues[0].items) == 1


def test_replaces_marks_superseded_any_kind_even_in_closed_issue() -> None:
    m1 = _member(1, "교육장 대관 견적을 비교 검토합니다.")
    m2 = _member(2, "견적 제출 기한을 9월 15일로 변경해 진행합니다.")
    old_action = IssueItem(
        no=1,
        kind="action",
        text="박가람이 견적을 9월 10일까지 제출한다.",
        evidence=Evidence(1, "교육장 대관 견적을 비교 검토합니다."),
        owner="박가람",
        due="9월 10일",
        direction="waiting",
        state="open",
    )
    i1 = _issue_one(status="resolved", items=(old_action,))
    i2 = Issue(
        no=2,
        title="일정 조정",
        status="open",
        judgment="일정 조정 중",
        evidence=Evidence(2, "견적 제출 기한을 9월 15일로 변경해 진행합니다."),
        opened_n=2,
        history=(
            History(
                "open",
                "일정 조정 중",
                Evidence(2, "견적 제출 기한을 9월 15일로 변경해 진행합니다."),
                m2.at,
            ),
        ),
        items=(),
    )
    card = IssueCard("요약", (i1, i2), frozenset())

    sim = simulate(
        card,
        [
            {
                "op": "add_item",
                "issue": "I2",
                "kind": "action",
                "text": "박가람이 견적을 9월 15일까지 제출한다.",
                "mail": 2,
                "quote": "견적 제출 기한을 9월 15일로 변경해 진행합니다.",
                "owner": "박가람",
                "due": "9월 15일",
                "direction": "waiting",
                "replaces": "I1-1",
            }
        ],
        {1: m1, 2: m2},
        {1, 2},
    )
    assert sim.errors == ()
    assert sim.card.issues[0].status == "resolved"
    assert sim.card.issues[0].items[0].state == "superseded"
    assert sim.card.issues[1].items[0].replaces == (1, 1)

    sim_mismatch = simulate(
        card,
        [
            {
                "op": "add_item",
                "issue": "I2",
                "kind": "decision",
                "text": "기한을 9월 15일로 확정했다.",
                "mail": 2,
                "quote": "견적 제출 기한을 9월 15일로 변경해 진행합니다.",
                "replaces": "I1-1",
            }
        ],
        {1: m1, 2: m2},
        {1, 2},
    )
    assert len(sim_mismatch.errors) == 1
    assert sim_mismatch.applied == 0


def test_finished_item_cannot_reopen() -> None:
    m1 = _member(1, "교육장 대관 견적을 비교 검토합니다.")
    m2 = _member(2, "다시 확인이 필요해 재진행을 요청합니다.")
    done_action = IssueItem(
        no=1,
        kind="action",
        text="박가람이 견적을 제출한다.",
        evidence=Evidence(1, "교육장 대관 견적을 비교 검토합니다."),
        state="done",
        state_evidence=Evidence(1, "교육장 대관 견적을 비교 검토합니다."),
    )
    card = IssueCard("요약", (_issue_one(items=(done_action,)),), frozenset())
    sim = simulate(
        card,
        [
            {
                "op": "set_item_status",
                "item": "I1-1",
                "status": "open",
                "mail": 2,
                "quote": "다시 확인이 필요해 재진행을 요청합니다.",
            }
        ],
        {1: m1, 2: m2},
        {1, 2},
    )
    assert len(sim.errors) == 1
    assert sim.applied == 0


def test_short_reply_quote_closes_issue() -> None:
    m1 = _member(1, "교육장 대관 견적을 비교 검토합니다.")
    m2 = _member(2, "승인합니다.")
    card = IssueCard("요약", (_issue_one(),), frozenset())
    sim = simulate(
        card,
        [
            {
                "op": "set_issue_status",
                "issue": "I1",
                "status": "resolved",
                "judgment": "승인 회신으로 해결되었다.",
                "mail": 2,
                "quote": "승인합니다.",
            }
        ],
        {1: m1, 2: m2},
        {1, 2},
    )
    assert sim.errors == ()
    assert sim.card.issues[0].status == "resolved"


def test_thread_state_deferred_counts_open() -> None:
    assert thread_state(IssueCard("요약", (_issue_one(status="deferred"),), frozenset())) == "open"
    assert (
        thread_state(
            IssueCard(
                "요약",
                (_issue_one(status="resolved"), _issue_one(status="cancelled")),
                frozenset(),
            )
        )
        == "resolved"
    )
    assert thread_state(IssueCard("요약", (), frozenset())) == "unknown"


def test_parse_payload_requires_every_new_mail_line() -> None:
    with pytest.raises(ValueError):
        parse_payload(
            {
                "summary": "요약입니다.",
                "mails": [{"n": 3, "line": "세 번째 메일 한 줄", "role": "report"}],
                "changes": [],
            },
            {3, 4},
        )
    ok = parse_payload(
        {
            "summary": "요약입니다.",
            "mails": [
                {"n": 3, "line": "세 번째 메일 한 줄", "role": "report"},
                {"n": 4, "line": "네 번째 메일 한 줄", "role": "unknown_role"},
            ],
            "changes": [],
        },
        {3, 4},
    )
    assert [line.n for line in ok.mails] == [3, 4]
    assert ok.mails[1].role == "other"


def test_history_time_is_evidence_mail_time() -> None:
    m1 = _member(1, "교육장 대관 견적을 비교 검토합니다.", at="2026-08-20T01:23:45Z")
    m2 = _member(2, "대관 승인이 완료되어 일정을 확정합니다.", at="2026-08-25T06:07:08Z")
    card = IssueCard("요약", (), frozenset())
    sim = simulate(
        card,
        [
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "교육장 대관",
                "status": "open",
                "judgment": "견적 검토 시작",
                "mail": 1,
                "quote": "교육장 대관 견적을 비교 검토합니다.",
            },
            {
                "op": "set_issue_status",
                "issue": "new_1",
                "status": "resolved",
                "judgment": "승인 완료",
                "mail": 2,
                "quote": "대관 승인이 완료되어 일정을 확정합니다.",
            },
        ],
        {1: m1, 2: m2},
        {1, 2},
    )
    assert sim.errors == ()
    assert [h.at for h in sim.card.issues[0].history] == [m1.at, m2.at]


def test_optional_action_fields_accept_null() -> None:
    m1 = _member(1, "교육장 대관 견적을 비교 검토합니다.")
    card = IssueCard("요약", (), frozenset())
    sim = simulate(
        card,
        [
            {
                "op": "add_issue",
                "title": "교육장 대관",
                "status": "open",
                "judgment": "견적 검토 중이다.",
                "mail": 1,
                "quote": "교육장 대관 견적을 비교 검토합니다.",
                "items": [
                    {
                        "kind": "action",
                        "text": "담당자가 견적을 비교 검토한다.",
                        "mail": 1,
                        "quote": "교육장 대관 견적을 비교 검토합니다.",
                        "owner": None,
                        "due": None,
                        "direction": None,
                        "status": None,
                    }
                ],
            }
        ],
        {1: m1},
        {1},
    )
    assert sim.errors == ()
    assert len(sim.card.issues) == 1
    item = sim.card.issues[0].items[0]
    assert (item.owner, item.due, item.direction, item.state) == ("", "", "", "open")


def test_quote_line_correction_accepts_matched_source_line() -> None:
    line = "| 1차 | 9월 10일 | 강남 교육장 | 120만원 | 확정 |"
    m1 = _member(1, f"대관 일정 표입니다.\n{line}\n참고 바랍니다.")
    card = IssueCard("요약", (), frozenset())
    sim = simulate(
        card,
        [
            {
                "op": "add_issue",
                "title": "교육장 대관 확정",
                "status": "open",
                "judgment": "1차 일정이 표에 기록되었다.",
                "mail": 1,
                "quote": "1차 9월 10일 120만원 확정",
            }
        ],
        {1: m1},
        {1},
    )
    assert sim.errors == ()
    assert sim.applied == 1
    assert sim.corrections == (Correction(0, "line"),)
    assert sim.card.issues[0].evidence == Evidence(1, line)


def test_quote_line_correction_rejects_line_over_200_chars() -> None:
    long_line = "| 1차 일정 | " + ("세부 조건 안내 " * 26) + "| 120만원 확정 |"
    assert len(long_line) > 200
    m1 = _member(1, long_line)
    card = IssueCard("요약", (), frozenset())
    sim = simulate(
        card,
        [
            {
                "op": "add_issue",
                "title": "교육장 대관 확정",
                "status": "open",
                "judgment": "1차 일정이 표에 기록되었다.",
                "mail": 1,
                "quote": "1차 일정 120만원 확정",
            }
        ],
        {1: m1},
        {1},
    )
    assert len(sim.errors) == 1
    assert sim.applied == 0
    assert sim.corrections == ()


def test_quote_mail_correction_fixes_unique_matching_mail() -> None:
    m1 = _member(1, "교육장 견적 비교표를 첨부해 드립니다.", at="2026-09-01T09:00:00Z")
    m2 = _member(2, "재무팀 검토 결과 대관 비용을 최종 승인합니다.", at="2026-09-02T14:30:00Z")
    m3 = _member(3, "미래 메일에만 있는 확정 문장입니다.", at="2026-09-03T10:00:00Z")
    card = IssueCard("요약", (_issue_one(),), frozenset())
    sim = simulate(
        card,
        [
            {
                "op": "set_issue_status",
                "issue": "I1",
                "status": "resolved",
                "judgment": "재무팀이 대관 비용을 승인했다.",
                "mail": 1,
                "quote": "재무팀 검토 결과 대관 비용을 최종 승인합니다.",
            },
            {
                "op": "set_judgment",
                "issue": "I1",
                "judgment": "미래 메일 인용은 보정하지 않는다.",
                "mail": 1,
                "quote": "미래 메일에만 있는 확정 문장입니다.",
            },
        ],
        {1: m1, 2: m2, 3: m3},
        {1, 2},
    )
    assert sim.applied == 1
    assert sim.corrections == (Correction(0, "mail"),)
    assert sim.card.issues[0].evidence == Evidence(2, "재무팀 검토 결과 대관 비용을 최종 승인합니다.")
    assert sim.card.issues[0].history[-1].at == m2.at
    assert len(sim.errors) == 1
    assert sim.errors[0].index == 1


def test_quote_mail_correction_rejects_ambiguous_multiple_mails() -> None:
    shared = "교육장 대관 일정을 9월 15일로 확정합니다."
    m1 = _member(1, "첫 번째 안건 안내 메일입니다.")
    m2 = _member(2, shared)
    m3 = _member(3, shared)
    card = IssueCard("요약", (), frozenset())
    sim = simulate(
        card,
        [
            {
                "op": "add_issue",
                "title": "교육장 일정",
                "status": "open",
                "judgment": "일정 확정",
                "mail": 1,
                "quote": shared,
            }
        ],
        {1: m1, 2: m2, 3: m3},
        {1, 2, 3},
    )
    assert len(sim.errors) == 1
    assert sim.applied == 0
    assert sim.corrections == ()


def test_failed_change_discards_tentative_corrections() -> None:
    line = "| 1차 | 9월 10일 | 강남 교육장 | 120만원 | 확정 |"
    m1 = _member(1, f"표:\n{line}")
    card = IssueCard("요약", (), frozenset())
    sim = simulate(
        card,
        [
            {
                "op": "add_issue",
                "title": "교육장 대관",
                "status": "open",
                "judgment": "1차 일정 확정",
                "mail": 1,
                "quote": "1차 9월 10일 120만원 확정",
                "links": ["I99"],
            }
        ],
        {1: m1},
        {1},
    )
    assert len(sim.errors) == 1
    assert sim.applied == 0
    assert sim.corrections == ()


def test_simulation_records_cause_index_and_temp_refs() -> None:
    m1 = _member(1, "사무용품 발주 품목을 9월 10일까지 취합해 주세요.")
    card = IssueCard("요약", (), frozenset())
    sim = simulate(
        card,
        [
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "사무용품 발주",
                "status": "open",
                "judgment": "품목 취합 요청",
                "mail": 1,
                "quote": "사무용품 발주 품목을 9월 10일까지 취합해 주세요.",
                "items": [
                    {
                        "ref": "new_2",
                        "kind": "action",
                        "text": "박가람이 사무용품 품목을 취합한다.",
                        "mail": 1,
                        "quote": "사무용품 발주 품목을 9월 10일까지 취합해 주세요.",
                    }
                ],
            },
            {
                "op": "add_issue",
                "ref": "new_3",
                "title": "실패할 이슈",
                "status": "open",
                "judgment": "근거 불일치",
                "mail": 1,
                "quote": "본문에 전혀 없는 문장입니다.",
            },
            {
                "op": "add_item",
                "issue": "new_3",
                "ref": "new_4",
                "kind": "fact",
                "text": "연쇄 실패 항목",
                "mail": 1,
                "quote": "사무용품 발주 품목을 9월 10일까지 취합해 주세요.",
            },
            {
                "op": "set_item_status",
                "item": "new_4",
                "status": "done",
                "mail": 1,
                "quote": "사무용품 발주 품목을 9월 10일까지 취합해 주세요.",
            },
        ],
        {1: m1},
        {1},
    )
    assert sim.temp_refs == (("new_1", "I1"), ("new_2", "I1-1"))
    assert [(e.index, e.cause_index) for e in sim.errors] == [(1, None), (2, 1), (3, 1)]


def test_rename_duplicate_refs_rewrites_redefined_and_keeps_inherited() -> None:
    m1 = _member(1, "사무용품 발주 품목을 9월 10일까지 취합해 주세요.")
    m2 = _member(2, "교육장 대관 견적도 함께 정리해 주세요.")
    m3 = _member(3, "사무용품 품목 취합을 완료했습니다.")
    valid1 = [
        {
            "op": "add_issue",
            "ref": "new_1",
            "title": "사무용품 발주",
            "status": "open",
            "judgment": "취합 요청",
            "mail": 1,
            "quote": "사무용품 발주 품목을 9월 10일까지 취합해 주세요.",
            "items": [
                {
                    "ref": "new_2",
                    "kind": "action",
                    "text": "박가람이 사무용품 품목을 취합한다.",
                    "mail": 1,
                    "quote": "사무용품 발주 품목을 9월 10일까지 취합해 주세요.",
                }
            ],
        }
    ]
    changes2 = [
        {
            "op": "set_item_status",
            "item": "new_2",
            "status": "done",
            "mail": 3,
            "quote": "사무용품 품목 취합을 완료했습니다.",
        },
        {
            "op": "add_issue",
            "ref": "new_1",
            "title": "교육장 대관",
            "status": "open",
            "judgment": "견적 정리 요청",
            "mail": 2,
            "quote": "교육장 대관 견적도 함께 정리해 주세요.",
            "links": ["new_1"],
        },
        {
            "op": "add_item",
            "issue": "new_1",
            "kind": "fact",
            "text": "교육장 견적 정리 요청이 들어왔다.",
            "mail": 2,
            "quote": "교육장 대관 견적도 함께 정리해 주세요.",
        },
    ]
    rewritten = rename_duplicate_refs(changes2, {"new_1", "new_2"})
    assert rewritten[0]["item"] == "new_2"
    assert rewritten[1]["ref"] != "new_1"
    assert rewritten[1]["links"] == ["new_1"]
    assert rewritten[2]["issue"] == rewritten[1]["ref"]

    sim = simulate(
        IssueCard("요약", (), frozenset()), (*valid1, *rewritten), {1: m1, 2: m2, 3: m3}, {1, 2, 3}
    )
    assert sim.errors == ()
    assert sim.applied == 4
    assert len(sim.card.issues) == 2
    assert sim.card.issues[0].items[0].state == "done"
    assert len(sim.card.issues[1].items) == 1
    assert sim.card.links == frozenset({(1, 2)})


def test_same_status_item_and_issue_are_ignored_without_history() -> None:
    m1 = _member(1, "교육장 대관 견적을 비교 검토합니다.")
    m2 = _member(2, "견적 검토가 완료되었습니다.")
    done_action = IssueItem(
        no=1,
        kind="action",
        text="담당자가 견적을 검토한다.",
        evidence=Evidence(1, "교육장 대관 견적을 비교 검토합니다."),
        state="done",
        state_evidence=Evidence(2, "견적 검토가 완료되었습니다."),
    )
    issue1 = _issue_one(status="open", items=(done_action,))
    card = IssueCard("요약", (issue1,), frozenset())
    sim = simulate(
        card,
        [
            {
                "op": "set_item_status",
                "item": "I1-1",
                "status": "done",
                "mail": 2,
                "quote": "견적 검토가 완료되었습니다.",
            },
            {
                "op": "set_issue_status",
                "issue": "I1",
                "status": "open",
                "judgment": "여전히 열려 있다.",
                "mail": 2,
                "quote": "견적 검토가 완료되었습니다.",
            },
        ],
        {1: m1, 2: m2},
        {1, 2},
    )
    assert sim.errors == ()
    assert sim.applied == 0
    assert sim.ignored == 2
    assert len(sim.card.issues[0].history) == len(issue1.history)


def test_close_with_open_items_applies_and_reports_closed_open_items() -> None:
    m1 = _member(1, "교육장 대관 견적을 비교 검토합니다.")
    m2 = _member(2, "대관 건을 마무리합니다.")
    a1 = IssueItem(1, "action", "담당자가 견적을 제출한다.", Evidence(1, m1.source), state="open")
    p2 = IssueItem(2, "open_point", "주차 지원 여부가 미정이다.", Evidence(1, m1.source), state="open")
    u3 = IssueItem(3, "action", "타 부서 확인 여부 불명.", Evidence(1, m1.source), state="unknown")
    card = IssueCard("요약", (_issue_one(status="open", items=(a1, p2, u3)),), frozenset())
    sim = simulate(
        card,
        [
            {
                "op": "set_issue_status",
                "issue": "I1",
                "status": "resolved",
                "judgment": "해결 처리",
                "mail": 2,
                "quote": m2.source,
            },
            {
                "op": "add_issue",
                "title": "다과 주문",
                "status": "cancelled",
                "judgment": "취소로 생성",
                "mail": 2,
                "quote": m2.source,
                "items": [
                    {
                        "kind": "action",
                        "text": "담당자가 다과를 주문한다.",
                        "mail": 2,
                        "quote": m2.source,
                    }
                ],
            },
        ],
        {1: m1, 2: m2},
        {1, 2},
    )
    assert sim.errors == ()
    assert sim.applied == 2
    assert sim.card.issues[0].status == "resolved"
    assert sim.card.issues[1].status == "cancelled"
    assert closed_issues_with_open_items(sim.card, sim.closed_issues) == (
        ClosedOpenItems(1, "resolved", ("I1-1", "I1-2")),
        ClosedOpenItems(2, "cancelled", ("I2-1",)),
    )


def test_closed_in_same_list_allows_finishing_open_items_only() -> None:
    m1 = _member(1, "교육장 대관 견적을 비교 검토합니다.")
    m2 = _member(2, "견적 제출을 완료했고 대관 건을 종결합니다.")
    pre_closed = Issue(
        no=2,
        title="이전 닫힌 안건",
        status="resolved",
        judgment="이미 닫힘",
        evidence=Evidence(1, m1.source),
        opened_n=1,
        history=(History("resolved", "이미 닫힘", Evidence(1, m1.source), m1.at),),
        items=(IssueItem(1, "action", "옛 열린 할 일", Evidence(1, m1.source), state="open"),),
    )
    card = IssueCard("요약", (pre_closed,), frozenset())
    sim = simulate(
        card,
        [
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "교육장 대관 선정",
                "status": "resolved",
                "judgment": "종결",
                "mail": 2,
                "quote": m2.source,
                "items": [
                    {
                        "ref": "new_2",
                        "kind": "action",
                        "text": "담당자가 견적을 제출한다.",
                        "mail": 1,
                        "quote": m1.source,
                    }
                ],
            },
            {
                "op": "set_item_status",
                "item": "new_2",
                "status": "done",
                "mail": 2,
                "quote": m2.source,
            },
            {
                "op": "add_item",
                "issue": "new_1",
                "kind": "fact",
                "text": "닫힌 이슈에 새 항목 추가는 여전히 금지",
                "mail": 2,
                "quote": m2.source,
            },
            {
                "op": "set_item_status",
                "item": "I2-1",
                "status": "done",
                "mail": 2,
                "quote": m2.source,
            },
        ],
        {1: m1, 2: m2},
        {1, 2},
    )
    assert sim.applied == 2
    created = next(i for i in sim.card.issues if i.no == 3)
    assert created.status == "resolved"
    assert created.items[0].state == "done"
    assert closed_issues_with_open_items(sim.card, sim.closed_issues) == ()
    assert [e.index for e in sim.errors] == [2, 3]
    assert "닫힌 이슈에는 항목을 추가할 수 없다" in sim.errors[0].reason
    assert "닫힌 이슈의 항목 상태는 바꿀 수 없다" in sim.errors[1].reason


def test_retry_duplicate_add_item_ignored_and_links_temp_ref() -> None:
    m1 = _member(1, "사무용품 발주 품목을 금요일까지 취합해 주세요.")
    m2 = _member(2, "사무용품 품목 취합을 완료했습니다.")
    valid1 = [
        {
            "op": "add_issue",
            "ref": "new_1",
            "title": "사무용품 발주",
            "status": "open",
            "judgment": "취합 요청",
            "mail": 1,
            "quote": m1.source,
            "items": [
                {
                    "kind": "action",
                    "text": "담당자가 품목을 취합한다.",
                    "mail": 1,
                    "quote": m1.source,
                }
            ],
        }
    ]
    retry = [
        {
            "op": "add_item",
            "issue": "I1",
            "ref": "dup_item",
            "kind": "action",
            "text": "담당자가 품목을 다시 취합한다.",
            "mail": 1,
            "quote": "사무용품 발주 품목을  금요일까지 취합해 주세요.",
        },
        {
            "op": "set_item_status",
            "item": "dup_item",
            "status": "done",
            "mail": 2,
            "quote": m2.source,
        },
    ]
    sim = simulate(
        IssueCard("요약", (), frozenset()),
        (*valid1, *retry),
        {1: m1, 2: m2},
        {1, 2},
        dedup_from=len(valid1),
    )
    assert sim.errors == ()
    assert sim.applied == 2
    assert sim.ignored == 1
    assert sim.duplicate_ignored == 1
    assert len(sim.card.issues[0].items) == 1
    assert sim.card.issues[0].items[0].state == "done"


def test_retry_duplicate_add_issue_ignored_and_links_temp_ref() -> None:
    m1 = _member(1, "사무용품 발주 품목을 금요일까지 취합해 주세요.")
    m2 = _member(2, "사무용품 품목 취합을 완료했습니다.")
    valid1 = [
        {
            "op": "add_issue",
            "ref": "new_1",
            "title": "사무용품 발주",
            "status": "open",
            "judgment": "취합 요청",
            "mail": 1,
            "quote": m1.source,
            "items": [
                {
                    "kind": "action",
                    "text": "담당자가 품목을 취합한다.",
                    "mail": 1,
                    "quote": m1.source,
                }
            ],
        }
    ]
    retry = [
        {
            "op": "add_issue",
            "ref": "dup_issue",
            "title": "사무용품 발주",
            "status": "open",
            "judgment": "중복 추가 시도",
            "mail": 1,
            "quote": m1.source,
            "items": [
                {
                    "ref": "dup_nested",
                    "kind": "action",
                    "text": "중복 항목",
                    "mail": 1,
                    "quote": m1.source,
                }
            ],
        },
        {
            "op": "set_item_status",
            "item": "dup_nested",
            "status": "done",
            "mail": 2,
            "quote": m2.source,
        },
        {
            "op": "add_item",
            "issue": "dup_issue",
            "kind": "fact",
            "text": "품목 취합이 완료되었다.",
            "mail": 2,
            "quote": m2.source,
        },
    ]
    sim = simulate(
        IssueCard("요약", (), frozenset()),
        (*valid1, *retry),
        {1: m1, 2: m2},
        {1, 2},
        dedup_from=len(valid1),
    )
    assert sim.errors == ()
    assert len(sim.card.issues) == 1
    assert sim.duplicate_ignored == 2
    assert sim.ignored == 2
    assert sim.card.issues[0].items[0].state == "done"
    assert len(sim.card.issues[0].items) == 2


def test_nested_item_error_keeps_parent_issue_and_cascades_item_ref() -> None:
    m1 = _member(1, "사무용품 발주 품목을 금요일까지 취합해 주세요.")
    m2 = _member(2, "사무용품 품목 취합을 완료했습니다.")
    changes = [
        {
            "op": "add_issue",
            "ref": "new_1",
            "title": "사무용품 발주",
            "status": "open",
            "judgment": "취합 요청",
            "mail": 1,
            "quote": m1.source,
            "items": [
                {
                    "ref": "ok_1",
                    "kind": "fact",
                    "text": "품목 취합이 요청되었다.",
                    "mail": 1,
                    "quote": m1.source,
                },
                {
                    "ref": "bad_1",
                    "kind": "report",
                    "text": "잘못된 종류를 쓴 항목",
                    "mail": 1,
                    "quote": m1.source,
                },
                {
                    "ref": "ok_2",
                    "kind": "action",
                    "text": "담당자가 품목을 취합한다.",
                    "mail": 1,
                    "quote": m1.source,
                },
            ],
        },
        {
            "op": "set_item_status",
            "item": "bad_1",
            "status": "done",
            "mail": 2,
            "quote": m2.source,
        },
        {
            "op": "set_item_status",
            "item": "ok_2",
            "status": "done",
            "mail": 2,
            "quote": m2.source,
        },
    ]
    sim = simulate(IssueCard("요약", (), frozenset()), changes, {1: m1, 2: m2}, {1, 2})
    assert sim.applied == 2
    assert len(sim.card.issues) == 1
    assert len(sim.card.issues[0].items) == 2
    assert sim.card.issues[0].items[1].state == "done"
    assert len(sim.errors) == 2
    assert sim.errors[0].location == "changes[0].items[1]"
    assert sim.errors[0].item_index == 1
    assert sim.errors[1].index == 1
    assert sim.errors[1].cause_index == 0
    assert sim.errors[1].cause_item_index == 1
    assert "앞 변경 실패" in sim.errors[1].reason

    filtered = filter_valid_changes(changes, sim.errors)
    assert len(filtered) == 2
    assert len(filtered[0]["items"]) == 2
    sim_clean = simulate(IssueCard("요약", (), frozenset()), filtered, {1: m1, 2: m2}, {1, 2})
    assert sim_clean.errors == ()
    assert sim_clean.applied == 2


def test_missing_request_mails_checks_action_and_open_point_only() -> None:
    ev1 = Evidence(1, "요청 1 근거 문장입니다.")
    ev2 = Evidence(2, "요청 2 근거 문장입니다.")
    ev3 = Evidence(3, "요청 3 근거 문장입니다.")
    issue = Issue(
        no=1,
        title="안건",
        status="open",
        judgment="진행 중",
        evidence=ev1,
        opened_n=1,
        history=(History("open", "진행 중", ev1, "2026-09-01T09:00:00Z"),),
        items=(
            IssueItem(1, "action", "요청 1 할 일", ev1, state="done"),
            IssueItem(2, "open_point", "요청 2 미결", ev2, state="open"),
            IssueItem(3, "fact", "요청 3 사실만 기록", ev3),
        ),
    )
    mails = (
        Line(1, "첫 요청", "request"),
        Line(2, "둘째 요청", "request"),
        Line(3, "셋째 요청", "request"),
        Line(4, "일반 보고", "report"),
    )
    assert missing_request_mails(IssueCard("요약", (issue,), frozenset()), mails) == (3,)


def test_parse_payload_reads_events_and_existing_with_backwards_compat() -> None:
    plain = parse_payload(
        {
            "summary": "기존 형식 요약입니다.",
            "mails": [{"n": 1, "line": "요청 한 줄", "role": "request"}],
            "changes": [],
        },
        {1},
    )
    assert plain.events == ()
    assert plain.existing_updates == ()

    with_events = parse_payload(
        {
            "mails": [
                {
                    "n": 1,
                    "line": "품목 취합 요청",
                    "role": "request",
                    "events": [
                        {
                            "id": "1-1",
                            "type": "request",
                            "text": "이도윤이 품목을 취합한다.",
                            "quote": "품목을 금요일까지 취합해 주세요.",
                            "owner": "이도윤",
                            "due": "금요일까지",
                        },
                        {
                            "id": "1-2",
                            "type": "fact",
                            "text": "이미 반영된 사실",
                            "quote": "예산은 100만원입니다.",
                            "existing": "I1-1",
                        },
                    ],
                }
            ],
            "changes": [],
            "summary": "요약입니다.",
        },
        {1},
    )
    assert len(with_events.events) == 2
    assert with_events.events[0] == MailEvent(
        id="1-1",
        mail_n=1,
        type="request",
        text="이도윤이 품목을 취합한다.",
        quote="품목을 금요일까지 취합해 주세요.",
        owner="이도윤",
        due="금요일까지",
    )
    assert with_events.events[1].existing == "I1-1"

    retry_payload = parse_payload(
        {"summary": "되돌림 요약", "changes": [], "existing": {"1-1": "I1-2"}},
        (),
    )
    assert retry_payload.existing_updates == (("1-1", "I1-2"),)


def test_filter_valid_events_uses_quote_matches_and_line_correction() -> None:
    line = "| 1차 | 9월 10일 | 강남 교육장 | 120만원 | 확정 |"
    m1 = _member(1, f"교육장 대관 견적을 요청합니다.\n{line}")
    events = (
        MailEvent("1-1", 1, "request", "견적 요청", "교육장 대관 견적을 요청합니다."),
        MailEvent("1-2", 1, "fact", "표 보정 사실", "1차 9월 10일 120만원 확정"),
        MailEvent("1-3", 1, "decision", "거짓 인용 사건", "본문에 전혀 없는 거짓 문장입니다."),
    )
    valid, bad = filter_valid_events(events, {1: m1})
    assert [e.id for e in valid] == ["1-1", "1-2"]
    assert valid[1].quote == line
    assert [e.id for e in bad] == ["1-3"]


def test_check_events_type_matching_and_existing_validation() -> None:
    m1 = _member(1, "하반기 사무용품 구매 품목을 금요일까지 취합해 주세요.")
    m2 = _member(2, "견적을 취합해 올립니다. 배송일은 9월 12일, 수량은 50박스입니다.")
    events = (
        MailEvent("1-1", 1, "request", "품목 취합 요청", m1.source),
        MailEvent("2-1", 2, "done", "견적 취합 완료", "견적을 취합해 올립니다."),
        MailEvent("2-2", 2, "decision", "배송일 확정", "배송일은 9월 12일, 수량은 50박스입니다."),
        MailEvent("2-3", 2, "fact", "수량 50박스", "배송일은 9월 12일, 수량은 50박스입니다."),
        MailEvent("2-4", 2, "fact", "기존 항목", "견적을 취합해 올립니다.", existing="I1-1"),
        MailEvent("2-5", 2, "fact", "없는 기존 번호", "견적을 취합해 올립니다.", existing="I9-9"),
    )
    # 1) done을 set_issue_status에만 붙이고 set_item_status·decision·existing 누락
    sim_missing = simulate(
        IssueCard("요약", (), frozenset()),
        [
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "사무용품 구매",
                "status": "open",
                "judgment": "요청 접수",
                "mail": 1,
                "quote": m1.source,
                "items": [
                    {
                        "ref": "new_2",
                        "kind": "action",
                        "text": "품목을 취합한다.",
                        "mail": 1,
                        "quote": m1.source,
                        "src": ["1-1"],
                    },
                    {
                        "kind": "fact",
                        "text": "배송일과 수량 50박스가 안내되었다.",
                        "mail": 2,
                        "quote": "배송일은 9월 12일, 수량은 50박스입니다.",
                        "src": ["2-3"],
                    },
                ],
            },
            {
                "op": "set_issue_status",
                "issue": "new_1",
                "status": "resolved",
                "judgment": "취합 완료",
                "mail": 2,
                "quote": "견적을 취합해 올립니다.",
                "src": ["2-1"],
            },
        ],
        {1: m1, 2: m2},
        {1, 2},
    )
    unref1 = check_events(sim_missing.card, events, sim_missing.applied_srcs)
    assert [u.event.id for u in unref1] == ["1-1", "2-2", "2-5"]

    # 2) request의 action을 set_item_status로 닫고, decision 생성에 fact(2-3) src를 함께 포함하면 모두 통과
    sim_ok = simulate(
        IssueCard("요약", (), frozenset()),
        [
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "사무용품 구매",
                "status": "open",
                "judgment": "요청 접수",
                "mail": 1,
                "quote": m1.source,
                "items": [
                    {
                        "ref": "new_2",
                        "kind": "action",
                        "text": "품목을 취합한다.",
                        "mail": 1,
                        "quote": m1.source,
                        "src": ["1-1"],
                    },
                    {
                        "kind": "decision",
                        "text": "배송일 9월 12일과 수량 50박스를 확정했다.",
                        "mail": 2,
                        "quote": "배송일은 9월 12일, 수량은 50박스입니다.",
                        "src": ["2-2", "2-3"],
                    },
                ],
            },
            {
                "op": "set_item_status",
                "item": "new_2",
                "status": "done",
                "mail": 2,
                "quote": "견적을 취합해 올립니다.",
                "src": ["2-1"],
            },
        ],
        {1: m1, 2: m2},
        {1, 2},
    )
    unref2 = check_events(sim_ok.card, events[:5], sim_ok.applied_srcs)
    assert unref2 == ()


def test_parse_payload_parses_done_target_and_result() -> None:
    raw = {
        "mails": [
            {
                "n": 1,
                "line": "견적 회신 및 취소 안내",
                "role": "answer",
                "events": [
                    {
                        "id": "1-1",
                        "type": "done",
                        "target": "I1-3",
                        "text": "견적을 회신했다.",
                        "quote": "견적서를 첨부해 회신드립니다.",
                    },
                    {
                        "id": "1-2",
                        "type": "done",
                        "target": "I1-4",
                        "result": "cancelled",
                        "text": "출장 예약을 취소했다.",
                        "quote": "출장 일정은 취소되었습니다.",
                    },
                ],
            }
        ],
        "changes": [],
        "summary": "견적 회신과 일정 취소 안내다.",
    }
    payload = parse_payload(raw, [1])
    assert len(payload.events) == 2
    assert payload.events[0].target == "I1-3"
    assert payload.events[0].result == "done"
    assert payload.events[1].target == "I1-4"
    assert payload.events[1].result == "cancelled"


def test_auto_complete_done_events_resolves_request_id_and_existing_item() -> None:
    m1 = _member(1, "품목 견적을 금요일까지 취합해 주세요.")
    m2 = _member(2, "견적을 취합해 올립니다. 기존 주차 확인은 취소되었습니다.")
    existing_open = IssueItem(
        no=1,
        kind="open_point",
        text="주차 가능 여부를 확인한다.",
        evidence=Evidence(1, "품목 견적을 금요일까지 취합해 주세요."),
        state="open",
    )
    card = IssueCard("요약", (_issue_one(items=(existing_open,)),), frozenset())
    changes = [
        {
            "op": "add_item",
            "issue": "I1",
            "kind": "action",
            "text": "이도윤이 품목 견적을 취합한다.",
            "mail": 1,
            "quote": "품목 견적을 금요일까지 취합해 주세요.",
            "owner": "이도윤",
            "src": ["1-1"],
        }
    ]
    sim = simulate(card, changes, {1: m1, 2: m2}, {1, 2})
    events = (
        MailEvent("1-1", 1, "request", "견적 취합 요청", "품목 견적을 금요일까지 취합해 주세요."),
        MailEvent(
            "2-1",
            2,
            "done",
            "견적 취합 완료",
            "견적을 취합해 올립니다.",
            target="1-1",
            result="done",
        ),
        MailEvent(
            "2-2",
            2,
            "done",
            "주차 확인 취소",
            "기존 주차 확인은 취소되었습니다.",
            target="I1-1",
            result="cancelled",
        ),
    )
    auto_sim = auto_complete_done_events(sim, events)
    assert auto_sim.auto_completed == 2
    assert auto_sim.applied == sim.applied + 2
    items = {it.no: it for it in auto_sim.card.issues[0].items}
    assert items[1].state == "cancelled"
    assert items[1].state_evidence == Evidence(2, "기존 주차 확인은 취소되었습니다.")
    assert items[2].state == "done"
    assert items[2].state_evidence == Evidence(2, "견적을 취합해 올립니다.")
    assert check_events(auto_sim.card, events, auto_sim.applied_srcs) == ()


def test_auto_complete_skips_already_changed_and_respects_closed_issue_exception() -> None:
    m1 = _member(1, "품목 취합 요청합니다.")
    m2 = _member(2, "취합 완료해 공유합니다.")
    # 1) 이번 목록에서 닫힌 이슈의 열린 항목은 자동 완료 허용 (조정 3차 예외 유지)
    sim_closed_now = simulate(
        IssueCard("요약", (), frozenset()),
        [
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "품목 취합",
                "status": "resolved",
                "judgment": "취합 완료",
                "mail": 2,
                "quote": "취합 완료해 공유합니다.",
                "items": [
                    {
                        "kind": "open_point",
                        "text": "품목 취합을 마친다.",
                        "mail": 1,
                        "quote": "품목 취합 요청합니다.",
                        "src": ["1-1"],
                    }
                ],
            }
        ],
        {1: m1, 2: m2},
        {1, 2},
    )
    ev_done = MailEvent("2-1", 2, "done", "완료", "취합 완료해 공유합니다.", target="1-1", result="done")
    auto_now = auto_complete_done_events(sim_closed_now, (ev_done,))
    assert auto_now.auto_completed == 1
    assert auto_now.card.issues[0].items[0].state == "resolved"
    assert closed_issues_with_open_items(auto_now.card, auto_now.closed_issues) == ()

    # 2) 이미 이전 묶음에서 닫힌 이슈의 항목은 자동 완료하지 않고 미반영 대조로 폴백
    prev_closed = _issue_one(
        status="resolved",
        items=(
            IssueItem(
                no=1,
                kind="action",
                text="이전 항목",
                evidence=Evidence(1, "품목 취합 요청합니다."),
                state="open",
            ),
        ),
    )
    sim_prev = simulate(IssueCard("요약", (prev_closed,), frozenset()), [], {1: m1, 2: m2}, {1, 2})
    ev_prev = MailEvent("2-1", 2, "done", "완료", "취합 완료해 공유합니다.", target="I1-1", result="done")
    auto_prev = auto_complete_done_events(sim_prev, (ev_prev,))
    assert auto_prev.auto_completed == 0
    assert auto_prev.card.issues[0].items[0].state == "open"
    assert [u.event.id for u in check_events(auto_prev.card, (ev_prev,), auto_prev.applied_srcs)] == ["2-1"]

    # 3) 모델이 이미 done으로 바꾼 항목은 자동 완료로 중복 적용하지 않는다
    sim_manual = simulate(
        IssueCard("요약", (), frozenset()),
        [
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "품목 취합",
                "status": "open",
                "judgment": "진행",
                "mail": 1,
                "quote": "품목 취합 요청합니다.",
                "items": [
                    {
                        "ref": "new_2",
                        "kind": "action",
                        "text": "품목 취합",
                        "mail": 1,
                        "quote": "품목 취합 요청합니다.",
                        "src": ["1-1"],
                    }
                ],
            },
            {
                "op": "set_item_status",
                "item": "new_2",
                "status": "done",
                "mail": 2,
                "quote": "취합 완료해 공유합니다.",
            },
        ],
        {1: m1, 2: m2},
        {1, 2},
    )
    auto_manual = auto_complete_done_events(sim_manual, (ev_done,))
    assert auto_manual.auto_completed == 0
    assert check_events(auto_manual.card, (ev_done,), auto_manual.applied_srcs) == ()


def test_direction_overridden_by_code_with_name_normalization() -> None:
    m1 = Member(
        n=1,
        mail_id=10,
        when="2026-09-01(화) 09:00",
        sender="박지훈(개발1팀) <jh.park@example.test>",
        recipients=("김하늘 <sky@example.test>", "이도윤 <dy@example.test>"),
        mine=True,
        parent_n=None,
        restored=False,
        body="김하늘님 견적 공유 부탁드립니다. 이도윤님은 일정 확인 부탁드립니다.",
        source="김하늘님 견적 공유 부탁드립니다. 이도윤님은 일정 확인 부탁드립니다.",
        files=(),
        at="2026-09-01T09:00:00+09:00",
    )
    m2 = Member(
        n=2,
        mail_id=20,
        when="2026-09-02(수) 09:00",
        sender="김하늘 <sky@example.test>",
        recipients=("박지훈(개발1팀) <jh.park@example.test>", "이도윤 <dy@example.test>"),
        mine=False,
        parent_n=1,
        restored=False,
        body="박지훈 책임님 승인 검토 부탁드립니다. 이도윤 과장님은 회신 부탁드립니다.",
        source="박지훈 책임님 승인 검토 부탁드립니다. 이도윤 과장님은 회신 부탁드립니다.",
        files=(),
        at="2026-09-02T09:00:00+09:00",
    )
    changes = [
        {
            "op": "add_issue",
            "title": "견적 검토",
            "status": "open",
            "judgment": "요청이 오갔다.",
            "mail": 1,
            "quote": "김하늘님 견적 공유 부탁드립니다.",
            "items": [
                {
                    "kind": "action",
                    "text": "박지훈이 승인 검토를 진행한다.",
                    "mail": 2,
                    "quote": "박지훈 책임님 승인 검토 부탁드립니다.",
                    "owner": "박지훈 책임",
                    "direction": "others",
                },
                {
                    "kind": "action",
                    "text": "김하늘이 견적을 공유한다.",
                    "mail": 1,
                    "quote": "김하늘님 견적 공유 부탁드립니다.",
                    "owner": "김하늘",
                    "direction": "others",
                },
                {
                    "kind": "action",
                    "text": "이도윤이 회신한다.",
                    "mail": 2,
                    "quote": "이도윤 과장님은 회신 부탁드립니다.",
                    "owner": "이도윤 과장",
                    "direction": "waiting",
                },
                {
                    "kind": "action",
                    "text": "담당 미정 업무를 확인한다.",
                    "mail": 2,
                    "quote": "이도윤 과장님은 회신 부탁드립니다.",
                    "owner": "",
                    "direction": "waiting",
                },
            ],
        }
    ]
    sim = simulate(
        IssueCard("요약", (), frozenset()),
        changes,
        {1: m1, 2: m2},
        {1, 2},
        owner_names=("박지훈",),
        owner_addresses=("jh.park@example.test",),
    )
    assert sim.errors == ()
    items = sim.card.issues[0].items
    assert [it.direction for it in items] == ["mine", "waiting", "others", "waiting"]
    assert sim.direction_overrides == 3


def test_fact_cap_calculation_and_enforcement_in_events_and_simulate() -> None:
    short_m = _member(1, "짧은 본문입니다.\n![표](img:abc123)\n공백   포함")
    medium_m = _member(2, ("가" * 301) + "\n![그림](https://example.test/a.png)")
    huge_m = _member(3, "나" * 2000)
    assert fact_cap(short_m) == 1
    assert fact_cap(medium_m) == 2
    assert fact_cap(huge_m) == 5

    # 사건 상한: 짧은 메일(cap=1)에서 fact 2건이면 1건만 대조 대상에 남기고 1건 제외
    events = (
        MailEvent("1-1", 1, "fact", "사실1", "짧은 본문입니다."),
        MailEvent("1-2", 1, "fact", "사실2", "짧은 본문입니다."),
        MailEvent("1-3", 1, "request", "요청1", "짧은 본문입니다."),
    )
    kept, capped = cap_fact_events(events, {1: short_m})
    assert [ev.id for ev in kept] == ["1-1", "1-3"]
    assert [ev.id for ev in capped] == ["1-2"]

    # simulate: 짧은 메일(cap=1)에서 fact 2건 생성 시 두 번째는 오류가 아니라 fact_cap_ignored로 무시
    sim = simulate(
        IssueCard("요약", (), frozenset()),
        [
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "사실 확인",
                "status": "open",
                "judgment": "사실이 보고되었다.",
                "mail": 1,
                "quote": "짧은 본문입니다.",
                "items": [
                    {
                        "kind": "fact",
                        "text": "첫 번째 사실이다.",
                        "mail": 1,
                        "quote": "짧은 본문입니다.",
                        "src": ["1-1"],
                    },
                    {
                        "kind": "fact",
                        "text": "두 번째 사실은 상한 초과다.",
                        "mail": 1,
                        "quote": "짧은 본문입니다.",
                        "src": ["1-2"],
                    },
                ],
            },
            {
                "op": "add_item",
                "issue": "new_1",
                "kind": "fact",
                "text": "세 번째 사실도 상한 초과다.",
                "mail": 1,
                "quote": "짧은 본문입니다.",
            },
        ],
        {1: short_m},
        {1},
    )
    assert sim.errors == ()
    assert len(sim.card.issues[0].items) == 1
    assert sim.card.issues[0].items[0].text == "첫 번째 사실이다."
    assert sim.fact_cap_ignored == 2
    assert sim.ignored == 2
    assert check_events(sim.card, kept[:1], sim.applied_srcs) == ()


def test_reorder_issue_closes_defers_close_and_keeps_other_issues_order() -> None:
    m1 = _member(1, "교육장 대관 견적을 비교 검토합니다.")
    m2 = _member(2, "견적을 확정하고 대관과 주차 일정을 마무리했습니다. A안과 B안을 순서대로 기록합니다.")
    i1 = _issue_one(
        items=(
            IssueItem(
                no=1,
                kind="action",
                text="담당자가 견적을 확정한다.",
                evidence=Evidence(1, "교육장 대관 견적을 비교 검토합니다."),
                state="open",
            ),
        )
    )
    i2 = Issue(
        no=2,
        title="주차 안내",
        status="open",
        judgment="안내 준비 중",
        evidence=Evidence(1, "교육장 대관 견적을 비교 검토합니다."),
        opened_n=1,
        history=(History("open", "안내 준비 중", Evidence(1, "교육장 대관 견적을 비교 검토합니다."), m1.at),),
        items=(),
    )
    card = IssueCard("요약", (i1, i2), frozenset())
    changes = [
        {
            "op": "set_issue_status",
            "issue": "I1",
            "status": "resolved",
            "judgment": "견적 확정 완료",
            "mail": 2,
            "quote": "견적을 확정하고 대관과 주차 일정을 마무리했습니다.",
        },
        {
            "op": "add_item",
            "issue": "I2",
            "kind": "decision",
            "text": "주차 A안을 먼저 기록한다.",
            "mail": 2,
            "quote": "A안과 B안을 순서대로 기록합니다.",
        },
        {
            "op": "add_item",
            "issue": "I1",
            "kind": "decision",
            "text": "교육장 견적을 확정했다.",
            "mail": 2,
            "quote": "견적을 확정하고 대관과 주차 일정을 마무리했습니다.",
        },
        {
            "op": "set_item_status",
            "item": "I1-1",
            "status": "done",
            "mail": 2,
            "quote": "견적을 확정하고 대관과 주차 일정을 마무리했습니다.",
        },
        {
            "op": "add_item",
            "issue": "I2",
            "kind": "decision",
            "text": "주차 B안을 뒤에 기록한다.",
            "mail": 2,
            "quote": "A안과 B안을 순서대로 기록합니다.",
        },
    ]
    sim = simulate(card, changes, {1: m1, 2: m2}, {1, 2})
    assert sim.errors == ()
    assert sim.applied == 5
    assert sim.close_reordered == 1
    out_i1, out_i2 = sim.card.issues
    assert out_i1.status == "resolved"
    assert [it.kind for it in out_i1.items] == ["action", "decision"]
    assert out_i1.items[0].state == "done"
    assert [it.text for it in out_i2.items] == [
        "주차 A안을 먼저 기록한다.",
        "주차 B안을 뒤에 기록한다.",
    ]


def test_reorder_issue_closes_handles_temp_ref_and_reopen_guard_and_error_indices() -> None:
    m1 = _member(1, "품목 구매를 요청합니다. 이후 진행은 취소되었습니다.")
    m2 = _member(2, "다시 검토하기로 하여 이슈를 열었습니다. 수정 견적을 추가합니다.")

    # 1) temp ref(new_1) 이슈 닫기 뒤에 같은 이슈 add_item·set_item_status가 오면 모두 적용
    sim_temp = simulate(
        IssueCard("요약", (), frozenset()),
        [
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "품목 구매",
                "status": "open",
                "judgment": "요청 접수",
                "mail": 1,
                "quote": "품목 구매를 요청합니다.",
            },
            {
                "op": "set_issue_status",
                "issue": "new_1",
                "status": "cancelled",
                "judgment": "구매 취소",
                "mail": 1,
                "quote": "이후 진행은 취소되었습니다.",
            },
            {
                "op": "add_item",
                "issue": "new_1",
                "ref": "new_2",
                "kind": "action",
                "text": "담당자가 품목 구매를 진행한다.",
                "mail": 1,
                "quote": "품목 구매를 요청합니다.",
            },
            {
                "op": "set_item_status",
                "item": "new_2",
                "status": "cancelled",
                "mail": 1,
                "quote": "이후 진행은 취소되었습니다.",
            },
        ],
        {1: m1, 2: m2},
        {1, 2},
    )
    assert sim_temp.errors == ()
    assert sim_temp.close_reordered == 1
    assert sim_temp.card.issues[0].status == "cancelled"
    assert sim_temp.card.issues[0].items[0].state == "cancelled"

    # 2) 닫기 뒤에 같은 이슈를 다시 open으로 바꾸는 변경이 있으면 옮기지 않는다
    card_open = IssueCard("요약", (_issue_one(),), frozenset())
    changes_reopen = [
        {
            "op": "set_issue_status",
            "issue": "I1",
            "status": "cancelled",
            "judgment": "일단 취소",
            "mail": 1,
            "quote": "이후 진행은 취소되었습니다.",
        },
        {
            "op": "set_issue_status",
            "issue": "I1",
            "status": "open",
            "judgment": "재검토로 다시 열림",
            "mail": 2,
            "quote": "다시 검토하기로 하여 이슈를 열었습니다.",
        },
        {
            "op": "add_item",
            "issue": "I1",
            "kind": "fact",
            "text": "수정 견적을 추가했다.",
            "mail": 2,
            "quote": "수정 견적을 추가합니다.",
        },
    ]
    ordered, moved = reorder_issue_closes(changes_reopen, existing_issue_nos={1})
    assert moved == 0
    assert [idx for idx, _ in ordered] == [0, 1, 2]
    sim_reopen = simulate(card_open, changes_reopen, {1: m1, 2: m2}, {1, 2})
    assert sim_reopen.errors == ()
    assert sim_reopen.close_reordered == 0
    assert sim_reopen.card.issues[0].status == "open"
    assert len(sim_reopen.card.issues[0].items) == 1

    # 3) 순서를 바꾼 뒤 오류가 나도 ChangeError.index는 모델의 원래 번호(0, 2)를 유지한다
    changes_err = [
        {
            "op": "set_issue_status",
            "issue": "I1",
            "status": "resolved",
            "judgment": "거짓 인용으로 닫기",
            "mail": 1,
            "quote": "원문에 전혀 없는 거짓 닫기 인용입니다.",
        },
        {
            "op": "add_item",
            "issue": "I1",
            "kind": "fact",
            "text": "정상 추가 항목이다.",
            "mail": 2,
            "quote": "수정 견적을 추가합니다.",
        },
        {
            "op": "add_item",
            "issue": "I1",
            "kind": "fact",
            "text": "틀린 인용 항목이다.",
            "mail": 2,
            "quote": "원문에 전혀 없는 거짓 항목 인용입니다.",
        },
    ]
    sim_err = simulate(card_open, changes_err, {1: m1, 2: m2}, {1, 2})
    assert sim_err.close_reordered == 1
    assert sim_err.applied == 1
    assert [err.index for err in sim_err.errors] == [0, 2]
