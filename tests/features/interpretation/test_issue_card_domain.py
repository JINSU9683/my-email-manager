"""이슈 카드 도메인 모델·변경 목록 해석·시험 적용·스레드 상태 계산을 검증한다."""

from __future__ import annotations

import pytest

from mailmgr.features.interpretation.domain.issue_card import (
    Correction,
    Evidence,
    History,
    Issue,
    IssueCard,
    IssueItem,
    parse_payload,
    rename_duplicate_refs,
    simulate,
    thread_state,
)
from mailmgr.features.interpretation.domain.thread_card import Member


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
                "items": [
                    {
                        "kind": "decision",
                        "text": "잘못된 인용 항목",
                        "mail": 1,
                        "quote": "본문에 전혀 없는 문장입니다.",
                    }
                ],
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
