"""이슈 카드 모델 호출(도구 없는 한 번 / LangGraph 갱신 에이전트)을 가짜 모델로 검증한다."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from mailmgr.app.assembly import open_store
from mailmgr.core.config import ConfigStore
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
from mailmgr.features.interpretation.domain.issue_card import (
    Evidence,
    History,
    Issue,
    IssueCard,
    IssueItem,
)
from mailmgr.features.interpretation.domain.thread_card import Member
from mailmgr.features.interpretation.issue_agent import (
    LOOKUP_LIMIT,
    StepInput,
    data_budget,
    run_agent,
    run_once,
)


def _member(n: int, body: str) -> Member:
    return Member(
        n=n,
        mail_id=n * 10,
        when=f"2026-09-0{min(n, 9)}(화) 09:00",
        sender="이하늘 <sky@example.test>",
        recipients=("박가람 <river@example.test>",),
        mine=False,
        parent_n=None if n == 1 else n - 1,
        restored=False,
        body=body,
        source=body,
        files=(),
        at=f"2026-09-0{min(n, 9)}T09:00:00Z",
        file_hash="fh",
    )


class ScriptedChat:
    def __init__(self, replies: list[AIMessage], *, on_invoke: Any = None) -> None:
        self.replies = list(replies)
        self.calls: list[list[BaseMessage]] = []
        self.bound_tools: list[list[str]] = []
        self.on_invoke = on_invoke

    def factory(self, ep: Any, st: Any, key: Any) -> Any:
        owner = self

        class Model(GenericFakeChatModel):
            def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
                names = [t["function"]["name"] for t in tools]
                owner.bound_tools.append(names)
                return self

            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                if owner.on_invoke is not None:
                    owner.on_invoke()
                idx = len(owner.calls)
                owner.calls.append(list(input))
                return owner.replies[min(idx, len(owner.replies) - 1)]

        return Model(messages=iter([]))


def _gateway(tmp_path: Path, scripted: ScriptedChat) -> LlmGateway:
    return LlmGateway(MemoryCredentialStore(), scripted.factory, config=ConfigStore(tmp_path / "cfg"))


def test_run_once_returns_simulated_card(tmp_path: Path) -> None:
    members = tuple(_member(i, f"교육장 대관 {i}번째 메일 본문입니다.") for i in (1, 2, 3))
    reply = json.dumps(
        {
            "summary": "교육장 대관 일정을 논의했다.",
            "mails": [{"n": i, "line": f"메일 {i} 정리", "role": "report"} for i in (1, 2, 3)],
            "changes": [
                {
                    "op": "add_issue",
                    "ref": "new_1",
                    "title": "교육장 대관",
                    "status": "open",
                    "judgment": "견적 비교 중이다.",
                    "mail": 1,
                    "quote": "교육장 대관 1번째 메일 본문입니다.",
                }
            ],
        },
        ensure_ascii=False,
    )
    scripted = ScriptedChat([AIMessage(reply)])
    gw = _gateway(tmp_path, scripted)
    step = StepInput(
        thread_id=1,
        title="교육장 대관",
        people=("이하늘 <sky@example.test>",),
        card=IssueCard("", (), frozenset()),
        lines=(),
        visible=members,
        new=members,
        use_tools=False,
        data_budget=data_budget(gw, tools=False),
    )
    out = run_once(gw, step)
    assert out.payload is not None and out.simulation is not None
    assert out.simulation.errors == ()
    assert len(out.simulation.card.issues) == 1
    assert len(scripted.calls) == 1
    assert len(out.runs) == 1
    assert out.returned is False


def test_agent_lookup_limit_forces_submit_only(tmp_path: Path) -> None:
    members = tuple(_member(i, f"사무용품 구매 {i}번째 메일 본문입니다.") for i in range(1, 4))
    submit_args = {
        "summary": "사무용품 구매를 확인했다.",
        "mails": [{"n": 3, "line": "세 번째 메일 정리", "role": "report"}],
        "changes": [],
    }
    replies = [
        AIMessage(content="", tool_calls=[{"name": "read_mail", "args": {"n": 1}, "id": f"c{i}"}])
        for i in range(LOOKUP_LIMIT)
    ] + [
        AIMessage(content="", tool_calls=[{"name": "submit_changes", "args": submit_args, "id": "sub"}]),
    ]
    scripted = ScriptedChat(replies)
    gw = _gateway(tmp_path, scripted)
    existing_ev = Evidence(1, "사무용품 구매 1번째 메일 본문입니다.")
    existing_issue = Issue(
        no=1,
        title="사무용품 구매",
        status="open",
        judgment="진행 중",
        evidence=existing_ev,
        opened_n=1,
        history=(History("open", "진행 중", existing_ev, "2026-09-01T09:00:00Z"),),
        items=(),
    )
    step = StepInput(
        thread_id=1,
        title="사무용품 구매",
        people=("이하늘",),
        card=IssueCard("이전 요약", (existing_issue,), frozenset()),
        lines=((1, "report", "첫 줄"), (2, "report", "둘째 줄")),
        visible=members,
        new=(members[2],),
        use_tools=True,
        data_budget=20_000,
    )
    out = run_agent(gw, step)
    assert out.payload is not None and out.simulation is not None
    assert out.lookups == LOOKUP_LIMIT
    assert len(scripted.bound_tools) == LOOKUP_LIMIT + 1
    assert scripted.bound_tools[-1] == ["submit_changes"]


def test_agent_context_stop_forces_submit_only(tmp_path: Path) -> None:
    big = "교육장 대관 세부 확인 내용입니다. " * 40
    members = (_member(1, big), _member(2, "두 번째 메일 본문입니다."))
    submit_args = {
        "summary": "교육장 대관 진행 중",
        "mails": [{"n": 2, "line": "두 번째 메일", "role": "report"}],
        "changes": [],
    }
    replies = [
        AIMessage(content="", tool_calls=[{"name": "read_mail", "args": {"n": 1}, "id": "c1"}]),
        AIMessage(content="", tool_calls=[{"name": "submit_changes", "args": submit_args, "id": "sub"}]),
    ]
    scripted = ScriptedChat(replies)
    gw = _gateway(tmp_path, scripted)
    existing_ev = Evidence(1, "교육장 대관 세부 확인 내용입니다.")
    existing_issue = Issue(
        no=1,
        title="교육장 대관",
        status="open",
        judgment="진행 중",
        evidence=existing_ev,
        opened_n=1,
        history=(History("open", "진행 중", existing_ev, "2026-09-01T09:00:00Z"),),
        items=(),
    )
    step = StepInput(
        thread_id=1,
        title="교육장 대관",
        people=("이하늘",),
        card=IssueCard("이전 요약", (existing_issue,), frozenset()),
        lines=((1, "report", "첫 줄"),),
        visible=members,
        new=(members[1],),
        use_tools=True,
        data_budget=1200,
    )
    out = run_agent(gw, step)
    assert out.payload is not None
    assert len(scripted.bound_tools) == 2
    assert "read_mail" in scripted.bound_tools[0]
    assert scripted.bound_tools[1] == ["submit_changes"]


def test_tools_do_not_see_future_mails(tmp_path: Path) -> None:
    visible = tuple(_member(i, f"과거 메일 {i} 본문입니다.") for i in range(1, 6))
    submit_args = {
        "summary": "과거 메일만 확인했다.",
        "mails": [{"n": 5, "line": "5번 메일", "role": "report"}],
        "changes": [],
    }
    replies = [
        AIMessage(content="", tool_calls=[{"name": "read_mail", "args": {"n": 6}, "id": "c1"}]),
        AIMessage(content="", tool_calls=[{"name": "submit_changes", "args": submit_args, "id": "sub"}]),
    ]
    scripted = ScriptedChat(replies)
    gw = _gateway(tmp_path, scripted)
    step = StepInput(
        thread_id=1,
        title="합성 스레드",
        people=("이하늘",),
        card=IssueCard("이전 요약", (), frozenset()),
        lines=(),
        visible=visible,
        new=(visible[4],),
        use_tools=True,
        data_budget=20_000,
    )
    run_agent(gw, step)
    tool_msgs = [m for m in scripted.calls[1] if isinstance(m, ToolMessage)]
    assert tool_msgs and "없는 메일" in tool_msgs[0].text
    assert "과거 메일 5" not in tool_msgs[0].text


def test_tool_result_is_capped(tmp_path: Path) -> None:
    long_body = "긴내용" * 2000  # 6,000자
    members = (_member(1, long_body), _member(2, "두 번째 메일 본문입니다."))
    submit_args = {
        "summary": "요약입니다.",
        "mails": [{"n": 2, "line": "둘째 줄", "role": "report"}],
        "changes": [],
    }
    replies = [
        AIMessage(content="", tool_calls=[{"name": "read_mail", "args": {"n": 1}, "id": "c1"}]),
        AIMessage(content="", tool_calls=[{"name": "submit_changes", "args": submit_args, "id": "sub"}]),
    ]
    scripted = ScriptedChat(replies)
    gw = _gateway(tmp_path, scripted)
    step = StepInput(
        thread_id=1,
        title="합성 스레드",
        people=("이하늘",),
        card=IssueCard("이전 요약", (), frozenset()),
        lines=(),
        visible=members,
        new=(members[1],),
        use_tools=True,
        data_budget=20_000,
    )
    run_agent(gw, step)
    tool_msgs = [m for m in scripted.calls[1] if isinstance(m, ToolMessage)]
    assert tool_msgs
    assert len(tool_msgs[0].text) <= 3000 + len("(잘림)")
    assert "(잘림)" in tool_msgs[0].text


def test_plain_text_json_is_accepted_as_submission(tmp_path: Path) -> None:
    members = (_member(1, "사무용품 발주를 요청합니다."),)
    plain_json = json.dumps(
        {
            "summary": "사무용품 발주 요청이 들어왔다.",
            "mails": [{"n": 1, "line": "발주 공유", "role": "report"}],
            "changes": [
                {
                    "op": "add_issue",
                    "title": "사무용품 발주",
                    "status": "open",
                    "judgment": "발주 요청 상태다.",
                    "mail": 1,
                    "quote": "사무용품 발주를 요청합니다.",
                }
            ],
        },
        ensure_ascii=False,
    )
    scripted = ScriptedChat([AIMessage(content=plain_json)])
    gw = _gateway(tmp_path, scripted)
    step = StepInput(
        thread_id=1,
        title="사무용품 발주",
        people=("이하늘",),
        card=IssueCard("", (), frozenset()),
        lines=(),
        visible=members,
        new=members,
        use_tools=True,
        data_budget=20_000,
    )
    out = run_agent(gw, step)
    assert out.payload is not None and out.simulation is not None
    assert len(out.simulation.card.issues) == 1
    assert out.simulation.errors == ()


def test_return_once_then_drop(tmp_path: Path) -> None:
    members = (_member(1, "교육장 대관 견적을 비교 검토합니다."),)
    bad_first = {
        "summary": "1차 요약입니다.",
        "mails": [{"n": 1, "line": "견적 비교 요청", "role": "request"}],
        "changes": [
            {
                "op": "add_issue",
                "title": "교육장 대관",
                "status": "open",
                "judgment": "견적 검토 중이다.",
                "mail": 1,
                "quote": "원문에 없는 거짓 인용 문장입니다.",
            }
        ],
    }
    bad_second = {
        "summary": "2차 요약입니다.",
        "changes": [
            {
                "op": "add_issue",
                "title": "교육장 대관",
                "status": "open",
                "judgment": "여전히 틀린 인용.",
                "mail": 1,
                "quote": "여전히 원문에 없는 거짓 인용입니다.",
            }
        ],
    }
    replies = [
        AIMessage(content="", tool_calls=[{"name": "submit_changes", "args": bad_first, "id": "s1"}]),
        AIMessage(content="", tool_calls=[{"name": "submit_changes", "args": bad_second, "id": "s2"}]),
    ]
    scripted = ScriptedChat(replies)
    gw = _gateway(tmp_path, scripted)
    step = StepInput(
        thread_id=1,
        title="교육장 대관",
        people=("이하늘",),
        card=IssueCard("", (), frozenset()),
        lines=(),
        visible=members,
        new=members,
        use_tools=True,
        data_budget=20_000,
    )
    out = run_agent(gw, step)
    assert out.returned is True
    assert out.simulation is not None
    assert len(out.simulation.card.issues) == 0
    assert len(out.simulation.errors) == 1
    assert len(scripted.calls) == 2
    assert scripted.bound_tools[1] == ["submit_changes"]


def test_broken_return_keeps_first_valid_changes(tmp_path: Path) -> None:
    members = (_member(1, "교육장 대관 견적을 비교 검토합니다."),)
    first_args = {
        "summary": "1차 유효 요약입니다.",
        "mails": [{"n": 1, "line": "견적 비교", "role": "request"}],
        "changes": [
            {
                "op": "add_issue",
                "title": "교육장 대관",
                "status": "open",
                "judgment": "견적 비교 중이다.",
                "mail": 1,
                "quote": "교육장 대관 견적을 비교 검토합니다.",
            },
            {
                "op": "add_issue",
                "title": "틀린 이슈",
                "status": "open",
                "judgment": "틀린 인용",
                "mail": 1,
                "quote": "원문에 없는 거짓 인용 문장입니다.",
            },
        ],
    }
    replies = [
        AIMessage(content="", tool_calls=[{"name": "submit_changes", "args": first_args, "id": "s1"}]),
        AIMessage(content="깨진 응답입니다."),
    ]
    scripted = ScriptedChat(replies)
    gw = _gateway(tmp_path, scripted)
    step = StepInput(
        thread_id=1,
        title="교육장 대관",
        people=("이하늘",),
        card=IssueCard("", (), frozenset()),
        lines=(),
        visible=members,
        new=members,
        use_tools=True,
        data_budget=20_000,
    )
    out = run_agent(gw, step)
    assert out.returned is True
    assert out.payload is not None and out.simulation is not None
    assert out.simulation.card.summary == "1차 유효 요약입니다."
    assert len(out.simulation.card.issues) == 1
    assert out.simulation.card.issues[0].title == "교육장 대관"


def test_agent_runs_outside_transaction(tmp_path: Path) -> None:
    store = open_store(tmp_path / "data")
    try:
        members = (_member(1, "교육장 대관 견적을 비교 검토합니다."),)
        submit_args = {
            "summary": "트랜잭션 밖에서 실행되었다.",
            "mails": [{"n": 1, "line": "견적 비교", "role": "report"}],
            "changes": [
                {
                    "op": "add_issue",
                    "title": "교육장 대관",
                    "status": "open",
                    "judgment": "견적 비교 중",
                    "mail": 1,
                    "quote": "교육장 대관 견적을 비교 검토합니다.",
                }
            ],
        }

        def check_not_in_tx() -> None:
            assert not store.writer.in_transaction

        scripted = ScriptedChat(
            [AIMessage(content="", tool_calls=[{"name": "submit_changes", "args": submit_args, "id": "s1"}])],
            on_invoke=check_not_in_tx,
        )
        gw = _gateway(tmp_path, scripted)
        step = StepInput(
            thread_id=1,
            title="교육장 대관",
            people=("이하늘",),
            card=IssueCard("", (), frozenset()),
            lines=(),
            visible=members,
            new=members,
            use_tools=True,
            data_budget=20_000,
        )
        out = run_agent(gw, step)
        assert out.payload is not None
        assert len(scripted.calls) == 1
    finally:
        store.close()


def test_retry_prompt_groups_dependents_and_shows_op_mail_quote(tmp_path: Path) -> None:
    members = (
        _member(1, "교육장 대관 견적을 비교 검토합니다."),
        _member(2, "견적 비교 결과를 내일까지 정리해 주세요."),
    )
    first_args = {
        "summary": "견적 검토 중이다.",
        "mails": [
            {"n": 1, "line": "견적 비교 시작", "role": "request"},
            {"n": 2, "line": "정리 요청", "role": "request"},
        ],
        "changes": [
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "교육장 대관",
                "status": "open",
                "judgment": "견적 비교",
                "mail": 1,
                "quote": "본문에 전혀 없는 틀린 인용 문장입니다.",
            },
            {
                "op": "add_item",
                "issue": "new_1",
                "kind": "action",
                "text": "담당자가 견적 비교 결과를 정리한다.",
                "mail": 2,
                "quote": "견적 비교 결과를 내일까지 정리해 주세요.",
            },
        ],
    }
    second_args = {"summary": "견적 검토 중이다.", "changes": []}
    for use_tools in (False, True):
        if use_tools:
            replies = [
                AIMessage(
                    content="", tool_calls=[{"name": "submit_changes", "args": first_args, "id": "s1"}]
                ),
                AIMessage(
                    content="", tool_calls=[{"name": "submit_changes", "args": second_args, "id": "s2"}]
                ),
            ]
        else:
            replies = [
                AIMessage(json.dumps(first_args, ensure_ascii=False)),
                AIMessage(json.dumps(second_args, ensure_ascii=False)),
            ]
        scripted = ScriptedChat(replies)
        gw = _gateway(tmp_path, scripted)
        step = StepInput(
            thread_id=1,
            title="교육장 대관",
            people=("이하늘",),
            card=IssueCard("", (), frozenset()),
            lines=(),
            visible=members,
            new=members,
            use_tools=use_tools,
            data_budget=20_000,
        )
        out = run_agent(gw, step) if use_tools else run_once(gw, step)
        assert out.returned is True
        retry_text = str(scripted.calls[1][-1].content)
        assert "add_issue" in retry_text
        assert "mail=1" in retry_text
        assert "본문에 전혀 없는 틀린 인용 문장입니다." in retry_text
        assert "changes[0]를 고치면 함께 다시 보내야 하는 변경" in retry_text
        assert "changes[1]" in retry_text
        assert "add_item" in retry_text


def test_retry_prompt_closed_issue_and_missing_ref_hints(tmp_path: Path) -> None:
    ev1 = Evidence(1, "교육장 대관 일정을 최종 확정했습니다.")
    item1 = IssueItem(1, "action", "담당자가 계약서를 제출한다.", ev1, state="open")
    item2 = IssueItem(2, "decision", "교육장 대관 일정을 확정했다.", ev1)
    closed_issue = Issue(
        no=1,
        title="교육장 대관",
        status="resolved",
        judgment="대관이 확정되었다.",
        evidence=ev1,
        opened_n=1,
        history=(History("resolved", "확정", ev1, "2026-09-01T09:00:00Z"),),
        items=(item1, item2),
    )
    open_issue = Issue(
        no=2,
        title="참석자 명단",
        status="open",
        judgment="명단 취합 중",
        evidence=ev1,
        opened_n=1,
        history=(History("open", "취합 중", ev1, "2026-09-01T09:00:00Z"),),
        items=(IssueItem(1, "fact", "참석자는 20명이다.", ev1),),
    )
    members = (
        _member(1, "교육장 대관 일정을 최종 확정했습니다."),
        _member(2, "추가 좌석 확보와 명단 마감을 요청합니다."),
    )
    first_args = {
        "summary": "추가 요청이 들어왔다.",
        "mails": [{"n": 2, "line": "추가 요청", "role": "request"}],
        "changes": [
            {
                "op": "add_item",
                "issue": "I1",
                "kind": "action",
                "text": "담당자가 추가 좌석을 확보한다.",
                "mail": 2,
                "quote": "추가 좌석 확보와 명단 마감을 요청합니다.",
            },
            {
                "op": "set_item_status",
                "item": "I1-99",
                "status": "done",
                "mail": 2,
                "quote": "추가 좌석 확보와 명단 마감을 요청합니다.",
            },
            {
                "op": "set_issue_status",
                "issue": "I9",
                "status": "resolved",
                "judgment": "없는 이슈",
                "mail": 2,
                "quote": "추가 좌석 확보와 명단 마감을 요청합니다.",
            },
        ],
    }
    second_args = {"summary": "추가 요청이 들어왔다.", "changes": []}
    scripted = ScriptedChat(
        [
            AIMessage(content="", tool_calls=[{"name": "submit_changes", "args": first_args, "id": "s1"}]),
            AIMessage(content="", tool_calls=[{"name": "submit_changes", "args": second_args, "id": "s2"}]),
        ]
    )
    gw = _gateway(tmp_path, scripted)
    step = StepInput(
        thread_id=1,
        title="교육장 대관",
        people=("이하늘",),
        card=IssueCard("기존 요약", (closed_issue, open_issue), frozenset()),
        lines=((1, "확정 안내", "decision"),),
        visible=members,
        new=(members[1],),
        use_tools=True,
        data_budget=20_000,
    )
    run_agent(gw, step)
    retry_text = str(scripted.calls[1][-1].content)
    assert "resolved" in retry_text
    assert "같은 목록에서 먼저 open으로 다시 열거나 새 이슈로" in retry_text
    assert "I1-1" in retry_text and "I1-2" in retry_text
    assert "I1" in retry_text and "I2" in retry_text


def test_retry_temp_ref_mapping_and_redefinition_in_both_paths(tmp_path: Path) -> None:
    members = (
        _member(1, "사무용품 발주 품목을 이번 주까지 취합해 주세요."),
        _member(2, "교육장 대관 견적을 다음 주까지 비교해 주세요."),
        _member(3, "사무용품 품목 취합을 방금 완료했습니다."),
    )
    first_args = {
        "summary": "두 안건을 정리 중이다.",
        "mails": [
            {"n": 1, "line": "사무용품 취합 요청", "role": "request"},
            {"n": 2, "line": "교육장 견적 비교 요청", "role": "request"},
            {"n": 3, "line": "사무용품 취합 완료", "role": "report"},
        ],
        "changes": [
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "사무용품 발주",
                "status": "open",
                "judgment": "취합 요청",
                "mail": 1,
                "quote": "사무용품 발주 품목을 이번 주까지 취합해 주세요.",
                "items": [
                    {
                        "ref": "new_2",
                        "kind": "action",
                        "text": "담당자가 사무용품 품목을 취합한다.",
                        "mail": 1,
                        "quote": "사무용품 발주 품목을 이번 주까지 취합해 주세요.",
                    }
                ],
            },
            {
                "op": "add_issue",
                "ref": "new_3",
                "title": "교육장 대관",
                "status": "open",
                "judgment": "실패할 인용",
                "mail": 2,
                "quote": "원문에 존재하지 않는 잘못된 인용입니다.",
            },
        ],
    }
    second_args = {
        "summary": "사무용품 취합이 완료되었고 교육장 대관 견적을 비교 중이다.",
        "changes": [
            {
                "op": "set_item_status",
                "item": "new_2",
                "status": "done",
                "mail": 3,
                "quote": "사무용품 품목 취합을 방금 완료했습니다.",
            },
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "교육장 대관",
                "status": "open",
                "judgment": "견적 비교 요청",
                "mail": 2,
                "quote": "교육장 대관 견적을 다음 주까지 비교해 주세요.",
            },
            {
                "op": "add_item",
                "issue": "new_1",
                "kind": "action",
                "text": "담당자가 교육장 대관 견적을 비교한다.",
                "mail": 2,
                "quote": "교육장 대관 견적을 다음 주까지 비교해 주세요.",
            },
        ],
    }
    for use_tools in (False, True):
        if use_tools:
            replies = [
                AIMessage(
                    content="", tool_calls=[{"name": "submit_changes", "args": first_args, "id": "s1"}]
                ),
                AIMessage(
                    content="", tool_calls=[{"name": "submit_changes", "args": second_args, "id": "s2"}]
                ),
            ]
        else:
            replies = [
                AIMessage(json.dumps(first_args, ensure_ascii=False)),
                AIMessage(json.dumps(second_args, ensure_ascii=False)),
            ]
        scripted = ScriptedChat(replies)
        gw = _gateway(tmp_path, scripted)
        step = StepInput(
            thread_id=1,
            title="사무용품 및 대관",
            people=("이하늘",),
            card=IssueCard("", (), frozenset()),
            lines=(),
            visible=members,
            new=members,
            use_tools=use_tools,
            data_budget=20_000,
        )
        out = run_agent(gw, step) if use_tools else run_once(gw, step)
        assert out.returned is True
        assert out.simulation is not None
        assert out.simulation.errors == ()
        retry_text = str(scripted.calls[1][-1].content)
        assert "new_1=I1" in retry_text and "new_2=I1-1" in retry_text
        assert len(out.simulation.card.issues) == 2
        assert out.simulation.card.issues[0].items[0].state == "done"
        assert len(out.simulation.card.issues[1].items) == 1


def test_unreflected_events_trigger_single_retry_with_guidance_in_both_paths(tmp_path: Path) -> None:
    members = (_member(1, "사무용품 발주 품목을 금요일까지 제출해 주세요. 예산은 100만원입니다."),)
    first_args = {
        "mails": [
            {
                "n": 1,
                "line": "발주 품목 제출 요청과 예산 공유",
                "role": "request",
                "events": [
                    {
                        "id": "1-1",
                        "type": "fact",
                        "text": "사무용품 발주 예산은 100만원이다.",
                        "quote": "예산은 100만원입니다.",
                    },
                    {
                        "id": "1-2",
                        "type": "request",
                        "text": "담당자가 발주 품목을 금요일까지 제출한다.",
                        "quote": "사무용품 발주 품목을 금요일까지 제출해 주세요.",
                    },
                    {
                        "id": "1-3",
                        "type": "decision",
                        "text": "원문에 없는 거짓 사건이다.",
                        "quote": "본문에 전혀 없는 거짓 문장입니다.",
                    },
                ],
            }
        ],
        "changes": [
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "사무용품 발주",
                "status": "open",
                "judgment": "발주 요청이 접수되었다.",
                "mail": 1,
                "quote": "사무용품 발주 품목을 금요일까지 제출해 주세요.",
                "items": [
                    {
                        "kind": "fact",
                        "text": "사무용품 발주 예산은 100만원이다.",
                        "mail": 1,
                        "quote": "예산은 100만원입니다.",
                        "src": ["1-1"],
                    }
                ],
            }
        ],
        "summary": "사무용품 발주 요청이 들어왔다.",
    }
    add_action_second = {
        "summary": "사무용품 발주 요청이 들어왔다.",
        "changes": [
            {
                "op": "add_item",
                "issue": "new_1",
                "kind": "action",
                "text": "담당자가 사무용품 발주 품목을 금요일까지 제출한다.",
                "mail": 1,
                "quote": "사무용품 발주 품목을 금요일까지 제출해 주세요.",
                "src": ["1-2"],
            }
        ],
    }
    existing_second = {
        "summary": "기존 항목으로 이미 반영되어 있다.",
        "changes": [],
        "existing": {"1-2": "I1-1"},
    }
    empty_second = {"summary": "기존 항목 독촉 메일이다.", "changes": []}

    for use_tools in (False, True):
        # 1) 2차 응답이 src로 반영하면 미반영 0, 거짓 인용 사건(1-3)은 대조 제외·버림 0
        replies_fill = (
            [
                AIMessage(
                    content="", tool_calls=[{"name": "submit_changes", "args": first_args, "id": "s1"}]
                ),
                AIMessage(
                    content="", tool_calls=[{"name": "submit_changes", "args": add_action_second, "id": "s2"}]
                ),
            ]
            if use_tools
            else [
                AIMessage(json.dumps(first_args, ensure_ascii=False)),
                AIMessage(json.dumps(add_action_second, ensure_ascii=False)),
            ]
        )
        scripted_fill = ScriptedChat(replies_fill)
        gw_fill = _gateway(tmp_path, scripted_fill)
        step = StepInput(
            thread_id=1,
            title="사무용품 발주",
            people=("이하늘",),
            card=IssueCard("", (), frozenset()),
            lines=(),
            visible=members,
            new=members,
            use_tools=use_tools,
            data_budget=20_000,
        )
        out_fill = run_agent(gw_fill, step) if use_tools else run_once(gw_fill, step)
        assert out_fill.returned is True
        assert len(scripted_fill.calls) == 2
        retry_text = str(scripted_fill.calls[1][-1].content)
        # 이미 반영된 1-1과 거짓 인용 1-3은 안내에 나오지 않고, 빠진 1-2만 나온다.
        assert "[1-2]" in retry_text
        assert "사무용품 발주 품목을 금요일까지 제출해 주세요." in retry_text
        assert "[1-1]" not in retry_text
        assert "[1-3]" not in retry_text
        assert (
            "이 사건을 반영하는 변경을 src와 함께 내거나, 기존 카드에 이미 있으면 existing을 알려라"
        ) in retry_text
        assert "이미 이행된 요청도 action을 만들고 이행 사건으로 상태를 바꾼다" in retry_text
        assert out_fill.events_total == 2
        assert out_fill.bad_event_quotes == 1
        assert [u.event.id for u in out_fill.first_unreflected_events] == ["1-2"]
        assert out_fill.unreflected_events == ()
        assert out_fill.simulation is not None and out_fill.simulation.errors == ()

        # 2) 2차 응답이 existing으로 기존 항목을 가리켜도 해소된다.
        replies_existing = (
            [
                AIMessage(
                    content="", tool_calls=[{"name": "submit_changes", "args": first_args, "id": "s1"}]
                ),
                AIMessage(
                    content="", tool_calls=[{"name": "submit_changes", "args": existing_second, "id": "s2"}]
                ),
            ]
            if use_tools
            else [
                AIMessage(json.dumps(first_args, ensure_ascii=False)),
                AIMessage(json.dumps(existing_second, ensure_ascii=False)),
            ]
        )
        scripted_ex = ScriptedChat(replies_existing)
        gw_ex = _gateway(tmp_path, scripted_ex)
        out_ex = run_agent(gw_ex, step) if use_tools else run_once(gw_ex, step)
        assert out_ex.unreflected_events == ()

        # 3) 2차 응답이 빈 changes를 내면 버리지 않고 미반영만 기록한다(추가 호출 없음).
        replies_keep = (
            [
                AIMessage(
                    content="", tool_calls=[{"name": "submit_changes", "args": first_args, "id": "s1"}]
                ),
                AIMessage(
                    content="", tool_calls=[{"name": "submit_changes", "args": empty_second, "id": "s2"}]
                ),
            ]
            if use_tools
            else [
                AIMessage(json.dumps(first_args, ensure_ascii=False)),
                AIMessage(json.dumps(empty_second, ensure_ascii=False)),
            ]
        )
        scripted_keep = ScriptedChat(replies_keep)
        gw_keep = _gateway(tmp_path, scripted_keep)
        out_keep = run_agent(gw_keep, step) if use_tools else run_once(gw_keep, step)
        assert out_keep.returned is True
        assert len(scripted_keep.calls) == 2
        assert out_keep.simulation is not None and out_keep.simulation.errors == ()
        assert [u.event.id for u in out_keep.first_unreflected_events] == ["1-2"]
        assert [u.event.id for u in out_keep.unreflected_events] == ["1-2"]


def test_unreflected_event_shares_single_retry_with_closed_open_items_guidance(tmp_path: Path) -> None:
    ev1 = Evidence(1, "교육장 대관 견적을 요청했습니다.")
    open_issue = Issue(
        no=1,
        title="교육장 대관",
        status="open",
        judgment="견적 대기 중",
        evidence=ev1,
        opened_n=1,
        history=(History("open", "견적 대기 중", ev1, "2026-09-01T09:00:00Z"),),
        items=(IssueItem(1, "action", "담당자가 견적을 보낸다.", ev1, state="open"),),
    )
    members = (
        _member(1, "교육장 대관 견적을 요청했습니다."),
        _member(2, "견적을 보내드렸으며 안건은 마무리하겠습니다."),
    )
    first_args = {
        "mails": [
            {
                "n": 2,
                "line": "견적 발송 및 확인 요청",
                "role": "request",
                "events": [
                    {
                        "id": "2-1",
                        "type": "decision",
                        "text": "교육장 대관 안건을 마무리하기로 했다.",
                        "quote": "견적을 보내드렸으며 안건은 마무리하겠습니다.",
                    }
                ],
            }
        ],
        "changes": [
            {
                "op": "set_issue_status",
                "issue": "I1",
                "status": "resolved",
                "judgment": "마무리",
                "mail": 2,
                "quote": "견적을 보내드렸으며 안건은 마무리하겠습니다.",
            }
        ],
        "summary": "견적을 보내고 안건을 마무리했다.",
    }
    second_args = {
        "summary": "견적을 보내고 안건을 마무리했다.",
        "changes": [
            {
                "op": "set_item_status",
                "item": "I1-1",
                "status": "done",
                "mail": 2,
                "quote": "견적을 보내드렸으며 안건은 마무리하겠습니다.",
            }
        ],
    }
    scripted = ScriptedChat(
        [
            AIMessage(content="", tool_calls=[{"name": "submit_changes", "args": first_args, "id": "s1"}]),
            AIMessage(content="", tool_calls=[{"name": "submit_changes", "args": second_args, "id": "s2"}]),
        ]
    )
    gw = _gateway(tmp_path, scripted)
    step = StepInput(
        thread_id=1,
        title="교육장 대관",
        people=("이하늘",),
        card=IssueCard("기존 요약", (open_issue,), frozenset()),
        lines=((1, "견적 요청", "request"),),
        visible=members,
        new=(members[1],),
        use_tools=True,
        data_budget=20_000,
    )
    out = run_agent(gw, step)
    assert out.returned is True
    assert len(scripted.calls) == 2
    retry_text = str(scripted.calls[1][-1].content)
    assert (
        "I1을 resolved로 닫았지만 열린 항목 I1-1가 남았다."
        " 메일에 이행·취소 근거가 있으면 그 항목의 상태를 바꾸고,"
        " 정말 아직 남은 일이면 이슈를 open으로 되돌린다."
    ) in retry_text
    assert "[2-1]" in retry_text
    assert out.simulation is not None and out.simulation.errors == ()
    assert out.simulation.card.issues[0].status == "resolved"
    assert out.simulation.card.issues[0].items[0].state == "done"
    assert len(out.first_closed_open_items) == 1
    assert out.closed_open_items == ()
    assert [u.event.id for u in out.first_unreflected_events] == ["2-1"]
    assert [u.event.id for u in out.unreflected_events] == ["2-1"]


def test_empty_first_card_triggers_retry_but_non_empty_card_does_not(tmp_path: Path) -> None:
    members = (_member(1, "하반기 교육장 대관 일정을 논의합니다."),)
    empty_first = {
        "summary": "대관 일정을 논의했다.",
        "mails": [{"n": 1, "line": "대관 논의", "role": "report"}],
        "changes": [],
    }
    empty_second = {"summary": "대관 일정을 논의했다.", "changes": []}

    for use_tools in (False, True):
        replies = (
            [
                AIMessage(
                    content="", tool_calls=[{"name": "submit_changes", "args": empty_first, "id": "s1"}]
                ),
                AIMessage(
                    content="", tool_calls=[{"name": "submit_changes", "args": empty_second, "id": "s2"}]
                ),
            ]
            if use_tools
            else [
                AIMessage(json.dumps(empty_first, ensure_ascii=False)),
                AIMessage(json.dumps(empty_second, ensure_ascii=False)),
            ]
        )
        scripted = ScriptedChat(replies)
        gw = _gateway(tmp_path, scripted)
        step = StepInput(
            thread_id=1,
            title="교육장 대관",
            people=("이하늘",),
            card=IssueCard("", (), frozenset()),
            lines=(),
            visible=members,
            new=members,
            use_tools=use_tools,
            data_budget=20_000,
        )
        out = run_agent(gw, step) if use_tools else run_once(gw, step)
        assert out.returned is True
        assert len(scripted.calls) == 2
        retry_text = str(scripted.calls[1][-1].content)
        assert "기존 카드가 비어 있다. 이번 메일들에서 안건을 add_issue로 만든다." in retry_text
        assert out.first_empty_first_card is True
        assert out.empty_first_card is True

    # 기존 이슈가 이미 있으면 빈 changes는 되돌림을 일으키지 않는다.
    ev1 = Evidence(1, "하반기 교육장 대관 일정을 논의합니다.")
    existing = Issue(
        no=1,
        title="교육장 대관",
        status="open",
        judgment="논의 중",
        evidence=ev1,
        opened_n=1,
        history=(History("open", "논의 중", ev1, "2026-09-01T09:00:00Z"),),
        items=(),
    )
    m2 = _member(2, "단순 확인했습니다. 참고하겠습니다.")
    no_change = {
        "summary": "기존 안건을 확인했다.",
        "mails": [{"n": 2, "line": "단순 확인", "role": "ack"}],
        "changes": [],
    }
    scripted_ok = ScriptedChat([AIMessage(json.dumps(no_change, ensure_ascii=False))])
    gw_ok = _gateway(tmp_path, scripted_ok)
    step_existing = StepInput(
        thread_id=1,
        title="교육장 대관",
        people=("이하늘",),
        card=IssueCard("기존 요약", (existing,), frozenset()),
        lines=((1, "대관 논의", "report"),),
        visible=(members[0], m2),
        new=(m2,),
        use_tools=False,
        data_budget=20_000,
    )
    out_existing = run_once(gw_ok, step_existing)
    assert out_existing.returned is False
    assert len(scripted_ok.calls) == 1
    assert out_existing.empty_first_card is False


def test_nested_item_error_survives_parent_and_retry_deduplicates(tmp_path: Path) -> None:
    members = (
        _member(1, "사무용품 발주 품목을 금요일까지 취합해 주세요."),
        _member(2, "사무용품 품목 취합을 완료했습니다."),
    )
    first_args = {
        "summary": "사무용품 품목을 취합했다.",
        "mails": [
            {"n": 1, "line": "품목 취합 요청", "role": "request"},
            {"n": 2, "line": "품목 취합 완료", "role": "report"},
        ],
        "changes": [
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "사무용품 발주",
                "status": "open",
                "judgment": "취합 요청 접수",
                "mail": 1,
                "quote": "사무용품 발주 품목을 금요일까지 취합해 주세요.",
                "items": [
                    {
                        "ref": "ok_1",
                        "kind": "fact",
                        "text": "품목 취합이 시작되었다.",
                        "mail": 1,
                        "quote": "사무용품 발주 품목을 금요일까지 취합해 주세요.",
                    },
                    {
                        "ref": "bad_1",
                        "kind": "report",
                        "text": "담당자가 품목을 취합한다.",
                        "mail": 1,
                        "quote": "사무용품 발주 품목을 금요일까지 취합해 주세요.",
                    },
                ],
            },
            {
                "op": "set_item_status",
                "item": "bad_1",
                "status": "done",
                "mail": 2,
                "quote": "사무용품 품목 취합을 완료했습니다.",
            },
        ],
    }
    second_args = {
        "summary": "사무용품 품목 취합이 완료되었다.",
        "changes": [
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "사무용품 발주",
                "status": "open",
                "judgment": "중복 재전송",
                "mail": 1,
                "quote": "사무용품 발주 품목을 금요일까지 취합해 주세요.",
                "items": [
                    {
                        "kind": "fact",
                        "text": "품목 취합이 시작되었다.",
                        "mail": 1,
                        "quote": "사무용품 발주 품목을 금요일까지 취합해 주세요.",
                    }
                ],
            },
            {
                "op": "add_item",
                "issue": "new_1",
                "ref": "fixed_1",
                "kind": "action",
                "text": "담당자가 품목을 취합한다.",
                "mail": 1,
                "quote": "사무용품 발주 품목을 금요일까지 취합해 주세요.",
            },
            {
                "op": "set_item_status",
                "item": "fixed_1",
                "status": "done",
                "mail": 2,
                "quote": "사무용품 품목 취합을 완료했습니다.",
            },
        ],
    }
    scripted = ScriptedChat(
        [
            AIMessage(json.dumps(first_args, ensure_ascii=False)),
            AIMessage(json.dumps(second_args, ensure_ascii=False)),
        ]
    )
    gw = _gateway(tmp_path, scripted)
    step = StepInput(
        thread_id=1,
        title="사무용품 발주",
        people=("이하늘",),
        card=IssueCard("", (), frozenset()),
        lines=(),
        visible=members,
        new=members,
        use_tools=False,
        data_budget=20_000,
    )
    out = run_once(gw, step)
    assert out.returned is True
    retry_text = str(scripted.calls[1][-1].content)
    assert "changes[0].items[1]" in retry_text
    assert "changes[0].items[1]를 고치면 함께 다시 보내야 하는 변경" in retry_text
    assert out.simulation is not None
    assert out.simulation.errors == ()
    assert out.simulation.duplicate_ignored == 2
    assert len(out.simulation.card.issues) == 1
    assert len(out.simulation.card.issues[0].items) == 2
    assert out.simulation.card.issues[0].items[1].state == "done"


def test_auto_complete_direction_override_and_fact_cap_in_once_and_agent(tmp_path: Path) -> None:
    m1 = Member(
        n=1,
        mail_id=10,
        when="2026-09-01(화) 09:00",
        sender="박지훈(개발1팀) <jh.park@example.test>",
        recipients=("김하늘 <sky@example.test>",),
        mine=True,
        parent_n=None,
        restored=False,
        body="김하늘님 사무용품 품목을 금요일까지 취합해 주세요. 예산은 100만원이고 수량은 20박스입니다.",
        source="김하늘님 사무용품 품목을 금요일까지 취합해 주세요. 예산은 100만원이고 수량은 20박스입니다.",
        files=(),
        at="2026-09-01T09:00:00+09:00",
    )
    m2 = Member(
        n=2,
        mail_id=20,
        when="2026-09-02(수) 09:00",
        sender="김하늘 <sky@example.test>",
        recipients=("박지훈(개발1팀) <jh.park@example.test>",),
        mine=False,
        parent_n=1,
        restored=False,
        body="요청하신 품목 견적을 취합해 회신드립니다.",
        source="요청하신 품목 견적을 취합해 회신드립니다.",
        files=(),
        at="2026-09-02T09:00:00+09:00",
    )
    # 1번 메일은 짧아 fact 상한 1: fact 사건 2건 중 1건 제외, fact 항목 2건 중 1건 무시
    # 2번 메일의 done 사건(target=1-1)은 모델이 set_item_status를 빼도 코드가 자동 완료 → 되돌림 없음!
    # action의 direction("others")은 코드가 "waiting"으로 덮어씀
    first_args = {
        "mails": [
            {
                "n": 1,
                "line": "품목 취합 요청과 예산 안내",
                "role": "request",
                "events": [
                    {
                        "id": "1-1",
                        "type": "request",
                        "text": "김하늘에게 사무용품 품목 취합을 요청했다.",
                        "quote": "김하늘님 사무용품 품목을 금요일까지 취합해 주세요.",
                        "owner": "김하늘",
                    },
                    {
                        "id": "1-2",
                        "type": "fact",
                        "text": "예산은 100만원이다.",
                        "quote": "예산은 100만원이고 수량은 20박스입니다.",
                    },
                    {
                        "id": "1-3",
                        "type": "fact",
                        "text": "수량은 20박스이다.",
                        "quote": "예산은 100만원이고 수량은 20박스입니다.",
                    },
                ],
            },
            {
                "n": 2,
                "line": "견적 취합 회신",
                "role": "answer",
                "events": [
                    {
                        "id": "2-1",
                        "type": "done",
                        "target": "1-1",
                        "text": "김하늘이 품목 견적을 취합해 회신했다.",
                        "quote": "요청하신 품목 견적을 취합해 회신드립니다.",
                    }
                ],
            },
        ],
        "changes": [
            {
                "op": "add_issue",
                "ref": "new_1",
                "title": "사무용품 품목 취합",
                "status": "resolved",
                "judgment": "요청한 품목 견적이 회신되어 완료되었다.",
                "mail": 2,
                "quote": "요청하신 품목 견적을 취합해 회신드립니다.",
                "items": [
                    {
                        "kind": "action",
                        "text": "김하늘이 사무용품 품목을 금요일까지 취합한다.",
                        "mail": 1,
                        "quote": "김하늘님 사무용품 품목을 금요일까지 취합해 주세요.",
                        "owner": "김하늘",
                        "direction": "others",
                        "src": ["1-1"],
                    },
                    {
                        "kind": "fact",
                        "text": "예산은 100만원이다.",
                        "mail": 1,
                        "quote": "예산은 100만원이고 수량은 20박스입니다.",
                        "src": ["1-2"],
                    },
                    {
                        "kind": "fact",
                        "text": "수량은 20박스이다.",
                        "mail": 1,
                        "quote": "예산은 100만원이고 수량은 20박스입니다.",
                        "src": ["1-3"],
                    },
                ],
            }
        ],
        "summary": "사무용품 품목 취합이 완료되었다.",
    }

    for use_tools in (False, True):
        reply = (
            AIMessage(content="", tool_calls=[{"name": "submit_changes", "args": first_args, "id": "s1"}])
            if use_tools
            else AIMessage(json.dumps(first_args, ensure_ascii=False))
        )
        scripted = ScriptedChat([reply])
        gw = _gateway(tmp_path, scripted)
        step = StepInput(
            thread_id=1,
            title="사무용품 품목 취합",
            people=("박지훈", "김하늘"),
            card=IssueCard("", (), frozenset()),
            lines=(),
            visible=(m1, m2),
            new=(m1, m2),
            use_tools=use_tools,
            data_budget=20_000,
            owners=("jh.park@example.test",),
            owner_names=("박지훈",),
        )
        out = run_agent(gw, step) if use_tools else run_once(gw, step)
        assert out.returned is False
        assert len(scripted.calls) == 1
        assert "(사실 최대 1)" in str(scripted.calls[0][-1].content)
        assert out.simulation is not None
        assert out.simulation.errors == ()
        assert out.simulation.auto_completed == 1
        assert out.simulation.direction_overrides == 1
        assert out.simulation.fact_cap_ignored == 1
        assert out.simulation.ignored == 1
        assert out.fact_capped_events == 1
        assert out.unreflected_events == ()
        assert out.closed_open_items == ()
        items = out.simulation.card.issues[0].items
        assert len(items) == 2
        assert items[0].kind == "action"
        assert items[0].direction == "waiting"
        assert items[0].state == "done"
        assert items[0].state_evidence == Evidence(2, "요청하신 품목 견적을 취합해 회신드립니다.")
        assert items[1].kind == "fact"


def test_close_reordering_works_across_retry_and_keeps_original_error_index(tmp_path: Path) -> None:
    ev1 = Evidence(1, "교육장 대관 견적을 요청합니다.")
    open_issue = Issue(
        no=1,
        title="교육장 대관",
        status="open",
        judgment="견적 요청 단계",
        evidence=ev1,
        opened_n=1,
        history=(History("open", "견적 요청 단계", ev1, "2026-09-01T09:00:00Z"),),
        items=(),
    )
    members = (
        _member(1, "교육장 대관 견적을 요청합니다."),
        _member(2, "강남 교육장으로 최종 확정되었고 대관을 마무리합니다."),
    )
    # 1차에서 I1을 먼저 닫고 decision 사건(2-1) 반영을 누락 + 거짓 인용 닫기를 0번으로 넣지 않고
    # 1차 통과한 set_issue_status(resolved) 뒤에 2차 되돌림이 add_item(I1)을 붙이는 시나리오
    first_args = {
        "mails": [
            {
                "n": 2,
                "line": "강남 교육장 확정 및 마무리",
                "role": "decision",
                "events": [
                    {
                        "id": "2-1",
                        "type": "decision",
                        "text": "강남 교육장으로 최종 확정했다.",
                        "quote": "강남 교육장으로 최종 확정되었고 대관을 마무리합니다.",
                    }
                ],
            }
        ],
        "changes": [
            {
                "op": "set_issue_status",
                "issue": "I1",
                "status": "resolved",
                "judgment": "대관 마무리",
                "mail": 2,
                "quote": "강남 교육장으로 최종 확정되었고 대관을 마무리합니다.",
            }
        ],
        "summary": "강남 교육장으로 확정되어 마무리되었다.",
    }
    second_args = {
        "summary": "강남 교육장으로 확정되어 마무리되었다.",
        "changes": [
            {
                "op": "add_item",
                "issue": "I1",
                "kind": "decision",
                "text": "강남 교육장으로 최종 확정했다.",
                "mail": 2,
                "quote": "강남 교육장으로 최종 확정되었고 대관을 마무리합니다.",
                "src": ["2-1"],
            }
        ],
    }

    for use_tools in (False, True):
        replies = (
            [
                AIMessage(
                    content="", tool_calls=[{"name": "submit_changes", "args": first_args, "id": "s1"}]
                ),
                AIMessage(
                    content="", tool_calls=[{"name": "submit_changes", "args": second_args, "id": "s2"}]
                ),
            ]
            if use_tools
            else [
                AIMessage(json.dumps(first_args, ensure_ascii=False)),
                AIMessage(json.dumps(second_args, ensure_ascii=False)),
            ]
        )
        scripted = ScriptedChat(replies)
        gw = _gateway(tmp_path, scripted)
        step = StepInput(
            thread_id=1,
            title="교육장 대관",
            people=("이하늘",),
            card=IssueCard("기존 요약", (open_issue,), frozenset()),
            lines=((1, "견적 요청", "request"),),
            visible=members,
            new=(members[1],),
            use_tools=use_tools,
            data_budget=20_000,
        )
        out = run_agent(gw, step) if use_tools else run_once(gw, step)
        assert out.returned is True
        assert out.simulation is not None
        assert out.simulation.errors == ()
        assert out.simulation.close_reordered == 1
        assert out.simulation.card.issues[0].status == "resolved"
        assert len(out.simulation.card.issues[0].items) == 1
        assert out.unreflected_events == ()
