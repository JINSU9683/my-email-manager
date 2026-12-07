"""mailmgr debug issue-card 명령의 진행 출력과 종료 코드를 검증한다."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from mailmgr.app.assembly import open_store
from mailmgr.app.config import Settings
from mailmgr.app.issue_card_cli import issue_card_command
from mailmgr.core.config import ConfigStore
from mailmgr.core.config.profile import Profile, save_profile
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore


def test_cli_prints_progress(tmp_path: Path, capsys: Any) -> None:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    store = open_store(data_dir, config_dir)
    try:
        with store.batch() as conn:
            conn.execute("INSERT INTO thread(id,title) VALUES (1, '합성 교육장 대관')")
            conn.execute(
                "INSERT INTO mail(id,subject,sent_at,sender_name,sender_address,is_restored,created_at)"
                " VALUES (10,'합성 교육장 대관','2026-09-01T09:00:00Z','이하늘','sky@example.test',0,"
                "'2026-09-01T09:00:00Z')"
            )
            conn.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                " VALUES (10,'plain','비밀본문글자 교육장 대관 견적을 공유합니다.',1)"
            )
            conn.execute("INSERT INTO thread_member VALUES (10,1,NULL,'root',0)")
            conn.execute("INSERT INTO triage_override VALUES (10,'indexed','2026-09-01T09:00:00Z')")
    finally:
        store.close()

    def factory(ep: Any, st: Any, key: Any) -> Any:
        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                return AIMessage(
                    json.dumps(
                        {
                            "summary": "교육장 대관 견적을 공유했다.",
                            "mails": [{"n": 1, "line": "견적 공유", "role": "report"}],
                            "changes": [
                                {
                                    "op": "add_issue",
                                    "title": "교육장 대관",
                                    "status": "open",
                                    "judgment": "견적 공유 단계다.",
                                    "mail": 1,
                                    "quote": "교육장 대관 견적을 공유합니다.",
                                }
                            ],
                        },
                        ensure_ascii=False,
                    )
                )

        return Model(messages=iter([]))

    settings = Settings(data_dir=data_dir, config_dir=config_dir)
    gw = LlmGateway(MemoryCredentialStore(), factory, config=ConfigStore(config_dir))
    code = issue_card_command(settings, thread_id=1, gateway_override=gw)
    out = capsys.readouterr().out
    assert code == 0
    assert "통 반영" in out
    assert "비밀본문글자" not in out


def test_cli_trace_writes_jsonl_and_prints_corrections(tmp_path: Path, capsys: Any) -> None:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    line = "| 1차 | 9월 10일 | 강남 교육장 | 120만원 | 확정 |"
    store = open_store(data_dir, config_dir)
    try:
        with store.batch() as conn:
            conn.execute("INSERT INTO thread(id,title) VALUES (1, '합성 교육장 대관')")
            conn.execute(
                "INSERT INTO mail(id,subject,sent_at,sender_name,sender_address,is_restored,created_at)"
                " VALUES (10,'합성 교육장 대관','2026-09-01T09:00:00Z','이하늘','sky@example.test',0,"
                "'2026-09-01T09:00:00Z')"
            )
            conn.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                " VALUES (10,'plain',?,1)",
                (f"대관 일정 표입니다.\n{line}\n참고 바랍니다.",),
            )
            conn.execute("INSERT INTO thread_member VALUES (10,1,NULL,'root',0)")
            conn.execute("INSERT INTO triage_override VALUES (10,'indexed','2026-09-01T09:00:00Z')")
    finally:
        store.close()

    replies = [
        AIMessage(
            json.dumps(
                {
                    "summary": "1차 일정이 확정되었다.",
                    "mails": [{"n": 1, "line": "대관 일정 표 공유", "role": "report"}],
                    "changes": [
                        {
                            "op": "add_issue",
                            "title": "교육장 대관",
                            "status": "open",
                            "judgment": "표에 1차 일정이 적혀 있다.",
                            "mail": 1,
                            "quote": "1차 9월 10일 120만원 확정",
                        },
                        {
                            "op": "add_issue",
                            "title": "틀린 이슈",
                            "status": "open",
                            "judgment": "틀린 근거",
                            "mail": 1,
                            "quote": "본문에 전혀 없는 거짓 문장입니다.",
                        },
                    ],
                },
                ensure_ascii=False,
            )
        ),
        AIMessage(
            json.dumps(
                {
                    "summary": "1차 일정이 확정되었다.",
                    "changes": [
                        {
                            "op": "add_issue",
                            "title": "여전히 틀린 이슈",
                            "status": "open",
                            "judgment": "틀린 근거",
                            "mail": 1,
                            "quote": "재시도에도 없는 거짓 문장입니다.",
                        }
                    ],
                },
                ensure_ascii=False,
            )
        ),
    ]
    idx = 0

    def factory(ep: Any, st: Any, key: Any) -> Any:
        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                nonlocal idx
                msg = replies[min(idx, len(replies) - 1)]
                idx += 1
                return msg

        return Model(messages=iter([]))

    trace_file = tmp_path / "traces" / "trace.jsonl"
    settings = Settings(data_dir=data_dir, config_dir=config_dir)
    gw = LlmGateway(MemoryCredentialStore(), factory, config=ConfigStore(config_dir))
    code = issue_card_command(settings, thread_id=1, trace_path=trace_file, gateway_override=gw)
    out = capsys.readouterr().out
    assert code == 0
    assert "보정 1" in out
    assert trace_file.is_file()

    rows = [json.loads(raw) for raw in trace_file.read_text(encoding="utf-8").splitlines() if raw.strip()]
    assert len(rows) == 1
    row = rows[0]
    assert row["thread_id"] == 1
    assert row["first_n"] == 1 and row["last_n"] == 1
    assert row["use_tools"] is False
    assert len(row["calls"]) == 2
    assert row["calls"][0]["text"]
    assert row["simulation"]["applied"] == 1
    assert len(row["simulation"]["dropped"]) == 1
    dropped = row["simulation"]["dropped"][0]
    assert dropped["op"] == "add_issue"
    assert dropped["mail"] == 1
    assert dropped["quote"] == "재시도에도 없는 거짓 문장입니다."
    assert dropped["reason"]
    assert row["corrections"] == {
        "line": 1,
        "mail": 0,
        "items": [{"index": 0, "kind": "line"}],
    }


def test_cli_trace_rejects_path_inside_repo(tmp_path: Path, capsys: Any) -> None:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    store = open_store(data_dir, config_dir)
    store.close()
    settings = Settings(data_dir=data_dir, config_dir=config_dir)
    inside = Path(__file__).resolve().parents[1] / "should_not_exist_trace.jsonl"
    code = issue_card_command(settings, thread_id=1, trace_path=inside)
    err = capsys.readouterr().err
    assert code == 1
    assert "저장소" in err
    assert not inside.exists()


def test_cli_reports_ignored_and_unreflected_events_in_stdout_and_trace(tmp_path: Path, capsys: Any) -> None:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    store = open_store(data_dir, config_dir)
    try:
        with store.batch() as conn:
            conn.execute("INSERT INTO thread(id,title) VALUES (1, '합성 사무용품 발주')")
            conn.execute(
                "INSERT INTO mail(id,subject,sent_at,sender_name,sender_address,is_restored,created_at)"
                " VALUES (10,'합성 사무용품 발주','2026-09-01T09:00:00Z','이하늘','sky@example.test',0,"
                "'2026-09-01T09:00:00Z')"
            )
            conn.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                " VALUES (10,'plain','사무용품 발주 품목 확인을 다시 요청드립니다.',1)"
            )
            conn.execute("INSERT INTO thread_member VALUES (10,1,NULL,'root',0)")
            conn.execute("INSERT INTO triage_override VALUES (10,'indexed','2026-09-01T09:00:00Z')")
    finally:
        store.close()

    replies = [
        AIMessage(
            json.dumps(
                {
                    "mails": [
                        {
                            "n": 1,
                            "line": "품목 확인 재요청",
                            "role": "request",
                            "events": [
                                {
                                    "id": "1-1",
                                    "type": "request",
                                    "text": "품목 확인을 다시 요청했다.",
                                    "quote": "사무용품 발주 품목 확인을 다시 요청드립니다.",
                                }
                            ],
                        }
                    ],
                    "changes": [
                        {
                            "op": "add_issue",
                            "ref": "new_1",
                            "title": "사무용품 발주",
                            "status": "open",
                            "judgment": "재요청 접수",
                            "mail": 1,
                            "quote": "사무용품 발주 품목 확인을 다시 요청드립니다.",
                        },
                        {
                            "op": "set_issue_status",
                            "issue": "new_1",
                            "status": "open",
                            "judgment": "같은 상태 무시 확인",
                            "mail": 1,
                            "quote": "사무용품 발주 품목 확인을 다시 요청드립니다.",
                        },
                    ],
                    "summary": "사무용품 발주 품목 확인을 요청했다.",
                },
                ensure_ascii=False,
            )
        ),
        AIMessage(
            json.dumps(
                {"summary": "기존 요청 독촉이라 추가 항목이 없다.", "changes": []},
                ensure_ascii=False,
            )
        ),
    ]
    idx = 0

    def factory(ep: Any, st: Any, key: Any) -> Any:
        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                nonlocal idx
                msg = replies[min(idx, len(replies) - 1)]
                idx += 1
                return msg

        return Model(messages=iter([]))

    trace_file = tmp_path / "traces" / "trace4.jsonl"
    settings = Settings(data_dir=data_dir, config_dir=config_dir)
    gw = LlmGateway(MemoryCredentialStore(), factory, config=ConfigStore(config_dir))
    code = issue_card_command(settings, thread_id=1, trace_path=trace_file, gateway_override=gw)
    out = capsys.readouterr().out
    assert code == 0
    assert "무시 1" in out
    assert "사건 1(미반영 1)" in out

    rows = [json.loads(raw) for raw in trace_file.read_text(encoding="utf-8").splitlines() if raw.strip()]
    assert len(rows) == 1
    row = rows[0]
    assert row["simulation"]["ignored"] == 1
    assert row["events"]["total"] == 1
    assert row["events"]["by_type"] == {"request": 1}
    assert row["events"]["unreflected_count"] == 1
    assert row["first_simulation"]["unreflected_count"] == 1


def test_cli_reports_closed_open_items_and_duplicate_ignored_in_trace(tmp_path: Path, capsys: Any) -> None:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    store = open_store(data_dir, config_dir)
    try:
        with store.batch() as conn:
            conn.execute("INSERT INTO thread(id,title) VALUES (1, '합성 대관 마무리')")
            conn.execute(
                "INSERT INTO mail(id,subject,sent_at,sender_name,sender_address,is_restored,created_at)"
                " VALUES (10,'합성 대관 마무리','2026-09-01T09:00:00Z','이하늘','sky@example.test',0,"
                "'2026-09-01T09:00:00Z')"
            )
            conn.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                " VALUES (10,'plain','교육장 대관을 마감하되 주차 확인은 남았습니다.',1)"
            )
            conn.execute("INSERT INTO thread_member VALUES (10,1,NULL,'root',0)")
            conn.execute("INSERT INTO triage_override VALUES (10,'indexed','2026-09-01T09:00:00Z')")
    finally:
        store.close()

    replies = [
        AIMessage(
            json.dumps(
                {
                    "summary": "대관을 마감했다.",
                    "mails": [{"n": 1, "line": "대관 마감 공유", "role": "report"}],
                    "changes": [
                        {
                            "op": "add_issue",
                            "ref": "new_1",
                            "title": "교육장 대관",
                            "status": "resolved",
                            "judgment": "대관 마감",
                            "mail": 1,
                            "quote": "교육장 대관을 마감하되 주차 확인은 남았습니다.",
                            "items": [
                                {
                                    "kind": "open_point",
                                    "text": "주차 확인이 남아 있다.",
                                    "mail": 1,
                                    "quote": "교육장 대관을 마감하되 주차 확인은 남았습니다.",
                                }
                            ],
                        }
                    ],
                },
                ensure_ascii=False,
            )
        ),
        AIMessage(
            json.dumps(
                {
                    "summary": "대관을 마감했다.",
                    "changes": [
                        {
                            "op": "add_item",
                            "issue": "I1",
                            "kind": "open_point",
                            "text": "중복 추가 시도",
                            "mail": 1,
                            "quote": "교육장 대관을 마감하되 주차 확인은 남았습니다.",
                        }
                    ],
                },
                ensure_ascii=False,
            )
        ),
    ]
    idx = 0

    def factory(ep: Any, st: Any, key: Any) -> Any:
        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                nonlocal idx
                msg = replies[min(idx, len(replies) - 1)]
                idx += 1
                return msg

        return Model(messages=iter([]))

    trace_file = tmp_path / "traces" / "trace3.jsonl"
    settings = Settings(data_dir=data_dir, config_dir=config_dir)
    gw = LlmGateway(MemoryCredentialStore(), factory, config=ConfigStore(config_dir))
    code = issue_card_command(settings, thread_id=1, trace_path=trace_file, gateway_override=gw)
    out = capsys.readouterr().out
    assert code == 0
    assert "중복 1" in out
    assert "닫힌 이슈 열린 항목 1개" in out

    rows = [json.loads(raw) for raw in trace_file.read_text(encoding="utf-8").splitlines() if raw.strip()]
    assert len(rows) == 1
    row = rows[0]
    assert row["simulation"]["duplicate_ignored"] == 1
    assert row["closed_open_count"] == 1
    assert row["first_simulation"]["closed_open_count"] == 1
    assert row["empty_first_card"] is False


def test_cli_reports_auto_complete_direction_override_and_fact_cap_in_stdout_and_trace(
    tmp_path: Path, capsys: Any
) -> None:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    store = open_store(data_dir, config_dir)
    try:
        with store.batch() as conn:
            conn.execute("INSERT INTO thread(id,title) VALUES (1, '합성 사무용품 취합')")
            conn.execute(
                "INSERT INTO mail(id,subject,sent_at,sender_name,sender_address,is_restored,created_at)"
                " VALUES (10,'합성 사무용품 취합','2026-09-01T09:00:00Z','박지훈','jh.park@example.test',0,"
                "'2026-09-01T09:00:00Z')"
            )
            conn.execute(
                "INSERT INTO mail(id,subject,sent_at,sender_name,sender_address,is_restored,created_at)"
                " VALUES (11,'Re: 합성 사무용품 취합','2026-09-02T09:00:00Z','김하늘','sky@example.test',0,"
                "'2026-09-02T09:00:00Z')"
            )
            conn.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                " VALUES (10,'plain',?,1)",
                ("김하늘님 품목 취합 부탁드립니다. 예산은 100만원이고 수량은 20박스입니다.",),
            )
            conn.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                " VALUES (11,'plain','품목 취합 완료해 회신드립니다.',1)"
            )
            conn.execute("INSERT INTO thread_member VALUES (10,1,NULL,'root',0)")
            conn.execute("INSERT INTO thread_member VALUES (11,1,10,'in_reply_to',0)")
            conn.execute("INSERT INTO triage_override VALUES (10,'indexed','2026-09-01T09:00:00Z')")
            conn.execute("INSERT INTO triage_override VALUES (11,'indexed','2026-09-02T09:00:00Z')")
    finally:
        store.close()

    cfg = ConfigStore(config_dir)
    save_profile(cfg, Profile(names=("박지훈",), addresses=("jh.park@example.test",)))

    reply = AIMessage(
        json.dumps(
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
                                "text": "김하늘에게 품목 취합을 요청했다.",
                                "quote": "김하늘님 품목 취합 부탁드립니다.",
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
                        "line": "품목 취합 완료 회신",
                        "role": "answer",
                        "events": [
                            {
                                "id": "2-1",
                                "type": "done",
                                "target": "1-1",
                                "text": "김하늘이 품목 취합을 완료해 회신했다.",
                                "quote": "품목 취합 완료해 회신드립니다.",
                            }
                        ],
                    },
                ],
                "changes": [
                    {
                        "op": "add_issue",
                        "ref": "new_1",
                        "title": "사무용품 취합",
                        "status": "resolved",
                        "judgment": "취합 회신이 완료되었다.",
                        "mail": 2,
                        "quote": "품목 취합 완료해 회신드립니다.",
                        "items": [
                            {
                                "kind": "action",
                                "text": "김하늘이 품목을 취합한다.",
                                "mail": 1,
                                "quote": "김하늘님 품목 취합 부탁드립니다.",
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
            },
            ensure_ascii=False,
        )
    )

    def factory(ep: Any, st: Any, key: Any) -> Any:
        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                return reply

        return Model(messages=iter([]))

    trace_file = tmp_path / "traces" / "trace5.jsonl"
    settings = Settings(data_dir=data_dir, config_dir=config_dir)
    gw = LlmGateway(MemoryCredentialStore(), factory, config=ConfigStore(config_dir))
    code = issue_card_command(settings, thread_id=1, trace_path=trace_file, gateway_override=gw)
    out = capsys.readouterr().out
    assert code == 0
    assert "자동 완료 1" in out
    assert "방향 보정 1" in out
    assert "무시 1(사실 상한 1)" in out

    rows = [json.loads(raw) for raw in trace_file.read_text(encoding="utf-8").splitlines() if raw.strip()]
    assert len(rows) == 1
    row = rows[0]
    assert row["auto_completed"] == 1
    assert row["direction_overrides"] == 1
    assert row["fact_cap_ignored"] == 1
    assert row["simulation"]["auto_completed"] == 1
    assert row["simulation"]["direction_overrides"] == 1
    assert row["simulation"]["fact_cap_ignored"] == 1
    assert row["events"]["fact_capped"] == 1


def test_cli_reports_close_reordered_in_stdout_and_trace(tmp_path: Path, capsys: Any) -> None:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    store = open_store(data_dir, config_dir)
    try:
        with store.batch() as conn:
            conn.execute("INSERT INTO thread(id,title) VALUES (1, '합성 일정 확정')")
            conn.execute(
                "INSERT INTO mail(id,subject,sent_at,sender_name,sender_address,is_restored,created_at)"
                " VALUES (10,'합성 일정 확정','2026-09-01T09:00:00Z','이하늘','sky@example.test',0,"
                "'2026-09-01T09:00:00Z')"
            )
            conn.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                " VALUES (10,'plain','교육장 대관을 9월 15일로 확정하고 마무리합니다.',1)"
            )
            conn.execute("INSERT INTO thread_member VALUES (10,1,NULL,'root',0)")
            conn.execute("INSERT INTO triage_override VALUES (10,'indexed','2026-09-01T09:00:00Z')")
    finally:
        store.close()

    reply = AIMessage(
        json.dumps(
            {
                "mails": [{"n": 1, "line": "일정 확정 및 마무리", "role": "decision"}],
                "changes": [
                    {
                        "op": "add_issue",
                        "ref": "new_1",
                        "title": "교육장 대관",
                        "status": "open",
                        "judgment": "확정 접수",
                        "mail": 1,
                        "quote": "교육장 대관을 9월 15일로 확정하고 마무리합니다.",
                    },
                    {
                        "op": "set_issue_status",
                        "issue": "new_1",
                        "status": "resolved",
                        "judgment": "확정 완료",
                        "mail": 1,
                        "quote": "교육장 대관을 9월 15일로 확정하고 마무리합니다.",
                    },
                    {
                        "op": "add_item",
                        "issue": "new_1",
                        "kind": "decision",
                        "text": "교육장 대관을 9월 15일로 확정했다.",
                        "mail": 1,
                        "quote": "교육장 대관을 9월 15일로 확정하고 마무리합니다.",
                    },
                ],
                "summary": "교육장 대관이 9월 15일로 확정되어 마무리되었다.",
            },
            ensure_ascii=False,
        )
    )

    def factory(ep: Any, st: Any, key: Any) -> Any:
        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                return reply

        return Model(messages=iter([]))

    trace_file = tmp_path / "traces" / "trace6.jsonl"
    settings = Settings(data_dir=data_dir, config_dir=config_dir)
    gw = LlmGateway(MemoryCredentialStore(), factory, config=ConfigStore(config_dir))
    code = issue_card_command(settings, thread_id=1, trace_path=trace_file, gateway_override=gw)
    out = capsys.readouterr().out
    assert code == 0
    assert "닫기 순서 보정 1" in out

    rows = [json.loads(raw) for raw in trace_file.read_text(encoding="utf-8").splitlines() if raw.strip()]
    assert len(rows) == 1
    row = rows[0]
    assert row["close_reordered"] == 1
    assert row["simulation"]["close_reordered"] == 1
    assert row["simulation"]["applied"] == 3
    assert row["simulation"]["dropped"] == []
