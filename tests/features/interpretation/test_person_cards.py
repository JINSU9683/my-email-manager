"""상세 인물 카드 LLM 작업(interpretation.person_cards). 가짜 모델만 쓴다."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from mailmgr.app.assembly import open_store
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
from mailmgr.core.store import Store
from mailmgr.features.ingestion.contacts import refresh_contacts
from mailmgr.features.ingestion.normalize import NORMALIZER_VERSION
from mailmgr.features.interpretation.domain.window import InterpretationWindow
from mailmgr.features.interpretation.person_cards import (
    PERSON_CARDS,
    PERSON_STAGE,
    PersonCardsJob,
    person_input,
)

ME = ("me@x.example",)


class Clock:
    def __init__(self, now: datetime | None = None) -> None:
        self.now = now or datetime(2026, 11, 9, 3, 0)

    def __call__(self) -> datetime:
        return self.now


class FakeModels:
    def __init__(self, responder: Callable[[str], str]) -> None:
        self.responder = responder
        self.prompts: list[str] = []

    def __call__(self, ep: Any, st: Any, key: Any) -> GenericFakeChatModel:
        owner = self

        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                assert st.stage == PERSON_STAGE
                prompt = str(input[-1].content)
                owner.prompts.append(prompt)
                return AIMessage(owner.responder(prompt))

        return Model(messages=iter([]))


def _seed_mail(
    conn: sqlite3.Connection,
    mid: int,
    *,
    sender: tuple[str, str],
    to: tuple[tuple[str, str], ...] = (("나", "me@x.example"),),
    thread_id: int,
    thread_title: str = "",
    date: str = "2026-08-01T09:00:00Z",
    summary: str | None = "시험 조건 확인과 일정 조율 요청",
    state: str = "indexed",
) -> None:
    conn.execute(
        "INSERT INTO mail(id,subject,sender_name,sender_address,sent_at,received_at,is_restored,created_at)"
        " VALUES (?,?,?,?,?,?,0,?)",
        (mid, thread_title or f"제목 {mid}", sender[0], sender[1], date, date, date),
    )
    conn.execute(
        "INSERT INTO mail_body(mail_id,body_source,new_body_md,signature_md,normalizer_version)"
        " VALUES (?,'plain','본문 원문 절대 전송 금지','',?)",
        (mid, NORMALIZER_VERSION),
    )
    for seq, (name, addr) in enumerate(to):
        conn.execute(
            "INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES (?,?,'to',?,?)",
            (mid, seq, name, addr),
        )
    conn.execute(
        "INSERT INTO triage_result(mail_id,state,decided_by,decided_at) VALUES (?,?,?,?)",
        (mid, state, "rule", date),
    )
    conn.execute(
        "INSERT OR IGNORE INTO thread(id,title,first_at,last_at) VALUES (?,?,?,?)",
        (thread_id, thread_title or f"스레드 {thread_id}", date, date),
    )
    conn.execute(
        "INSERT INTO thread_member(mail_id,thread_id,link_basis,depth) VALUES (?,?,'new',0)",
        (mid, thread_id),
    )
    if summary is not None:
        conn.execute(
            "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
            " VALUES (?,'done',?,'llm','h')",
            (mid, summary),
        )
    refresh_contacts(conn, mid)


def _runner(
    store: Store,
    models: FakeModels,
    *,
    min_direct: int = 5,
    input_chars: int = 12000,
    clock: Clock | None = None,
) -> JobRunner:
    gateway = LlmGateway(MemoryCredentialStore(), models, config=store.config)
    job = PersonCardsJob(
        gateway,
        owners=lambda: ME,
        min_direct=lambda: min_direct,
        input_chars=lambda: input_chars,
        window=InterpretationWindow(),
        clock=clock or Clock(),
    )
    return JobRunner(store, {PERSON_CARDS: job})


def _echo_reply(prompt: str) -> str:
    # 입력에 포함된 thread:번호만 뽑아 역할을 채운다.
    import re

    tids = dict.fromkeys(re.findall(r"thread:(\d+)", prompt))
    roles = {tid: f"스레드 {tid} 진행 담당" for tid in tids}
    return json.dumps(
        {
            "summary": ["협력 업무를 담당한다", "최근: 스레드 일정 조율"],
            "roles": roles,
        },
        ensure_ascii=False,
    )


def test_first_build_one_call_per_person(tmp_path: Path) -> None:
    store = open_store(tmp_path / "data", tmp_path / "cfg")
    try:
        with store.batch() as conn:
            mid = 1
            for p_idx, (name, addr) in enumerate(
                [("가나다", "a@x.example"), ("라마바", "b@x.example"), ("사아자", "c@x.example")], 1
            ):
                for k in range(5):
                    _seed_mail(
                        conn,
                        mid,
                        sender=(name, addr),
                        thread_id=p_idx * 100 + k,
                        date=f"2026-08-0{k + 1}T09:00:00Z",
                    )
                    mid += 1
        models = FakeModels(_echo_reply)
        runner = _runner(store, models)
        assert runner.run(runner.submit(PERSON_CARDS)) == JobState.DONE
        assert len(models.prompts) == 3
        # 메일 원문은 절대 포함되지 않는다.
        assert all("본문 원문 절대 전송 금지" not in p for p in models.prompts)
        cards = store.writer.execute("SELECT address, status, hidden FROM person_card").fetchall()
        assert len(cards) == 3
        assert all(r["status"] == "done" and r["hidden"] == 0 for r in cards)
    finally:
        store.close()


def test_over_budget_split_and_continue(tmp_path: Path) -> None:
    store = open_store(tmp_path / "data", tmp_path / "cfg")
    try:
        with store.batch() as conn:
            # 200개 스레드 × 약 140자 ≈ 28,000자(상한 12,000자 → 3묶음).
            for i in range(1, 201):
                day = f"2026-{(i - 1) // 28 + 1:02d}-{(i - 1) % 28 + 1:02d}T09:00:00Z"
                _seed_mail(
                    conn,
                    i,
                    sender=("홍길동", "hong@x.example"),
                    thread_id=i,
                    thread_title=f"장기 프로젝트 검토 안건 번호 {i:03d}",
                    date=day,
                    summary="설계 변경 사항과 시험 일정 조율 결과를 공유하고 확인을 요청함 " + ("가" * 60),
                )

        step = [0]

        def reply(prompt: str) -> str:
            step[0] += 1
            import re

            tids = dict.fromkeys(re.findall(r"thread:(\d+)", prompt))
            return json.dumps(
                {
                    "summary": [f"묶음 {step[0]}까지의 업무 요약", "최근: 후속 일정 확인"],
                    "roles": {tid: f"단계 {step[0]} 역할" for tid in tids},
                },
                ensure_ascii=False,
            )

        models = FakeModels(reply)
        runner = _runner(store, models, input_chars=12000)
        assert runner.run(runner.submit(PERSON_CARDS)) == JobState.DONE
        assert len(models.prompts) == 3
        assert all(len(p) <= 12000 for p in models.prompts)
        # 두 번째·세 번째 호출에는 앞 묶음의 요약(앞 카드)이 들어간다.
        assert "묶음 1까지의 업무 요약" in models.prompts[1]
        assert "묶음 2까지의 업무 요약" in models.prompts[2]
        role_count = int(
            store.writer.execute(
                "SELECT COUNT(*) FROM person_card_role WHERE address='hong@x.example'"
            ).fetchone()[0]
        )
        assert role_count == 200
    finally:
        store.close()


def test_update_sends_only_new_mails_and_keeps_other_roles(tmp_path: Path) -> None:
    store = open_store(tmp_path / "data", tmp_path / "cfg")
    try:
        with store.batch() as conn:
            for tid in range(1, 6):
                _seed_mail(
                    conn,
                    tid,
                    sender=("홍길동", "hong@x.example"),
                    thread_id=tid,
                    thread_title=f"초기 스레드 {tid}",
                    date=f"2026-08-0{tid}T09:00:00Z",
                    summary=f"초기 요약 {tid}",
                )

        first_models = FakeModels(
            lambda _: json.dumps(
                {
                    "summary": ["초기 업무 담당", "최근: 초기 스레드 5"],
                    "roles": {str(tid): f"원래 역할 {tid}" for tid in range(1, 6)},
                },
                ensure_ascii=False,
            )
        )
        assert (
            _runner(store, first_models).run(_runner(store, first_models).submit(PERSON_CARDS))
            == JobState.DONE
        )

        # 스레드 3에만 새 메일 1통 추가.
        with store.batch() as conn:
            _seed_mail(
                conn,
                10,
                sender=("홍길동", "hong@x.example"),
                thread_id=3,
                thread_title="초기 스레드 3",
                date="2026-09-01T09:00:00Z",
                summary="스레드 3 최종 결과 보고",
            )

        # 모델이 엉뚱하게 스레드 1 역할도 바꿔 돌려줘도 코드가 스레드 3만 반영해야 한다.
        update_models = FakeModels(
            lambda _: json.dumps(
                {
                    "summary": ["갱신된 업무 담당", "최근: 스레드 3 결과 보고"],
                    "roles": {"3": "바뀐 역할 3", "1": "덮어쓰면 안 되는 역할 1"},
                },
                ensure_ascii=False,
            )
        )
        r2 = _runner(store, update_models)
        assert r2.run(r2.submit(PERSON_CARDS)) == JobState.DONE
        assert len(update_models.prompts) == 1
        # 새 메일이 있는 스레드 3만 새 메일 구역에 들어간다(스레드 1·2·4·5의 초기 요약 없음).
        assert "스레드 3 최종 결과 보고" in update_models.prompts[0]
        assert "초기 요약 1" not in update_models.prompts[0]
        assert "초기 요약 5" not in update_models.prompts[0]

        roles = {
            int(r["thread_id"]): str(r["role"])
            for r in store.writer.execute(
                "SELECT thread_id, role FROM person_card_role WHERE address='hong@x.example'"
            )
        }
        assert roles[3] == "바뀐 역할 3"
        assert roles[1] == "원래 역할 1"
        assert roles[2] == "원래 역할 2"
        assert roles[4] == "원래 역할 4"
        assert roles[5] == "원래 역할 5"
    finally:
        store.close()


def test_waits_for_mail_summaries(tmp_path: Path) -> None:
    store = open_store(tmp_path / "data", tmp_path / "cfg")
    try:
        with store.batch() as conn:
            for i in range(1, 5):
                _seed_mail(
                    conn,
                    i,
                    sender=("홍길동", "hong@x.example"),
                    thread_id=i,
                    date=f"2026-08-0{i}T09:00:00Z",
                    summary=f"요약 {i}",
                )
            # 5번째 메일은 아직 요약이 없다.
            _seed_mail(
                conn,
                5,
                sender=("홍길동", "hong@x.example"),
                thread_id=5,
                date="2026-08-05T09:00:00Z",
                summary=None,
            )

        models = FakeModels(_echo_reply)
        r = _runner(store, models)
        assert r.run(r.submit(PERSON_CARDS)) == JobState.DONE
        assert len(models.prompts) == 0
        assert store.writer.execute("SELECT COUNT(*) FROM person_card").fetchone()[0] == 0

        # 이제 5번째 메일 요약이 끝나면 생성된다.
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
                " VALUES (5,'done','요약 5','llm','h')"
            )
        r2 = _runner(store, models)
        assert r2.run(r2.submit(PERSON_CARDS)) == JobState.DONE
        assert len(models.prompts) == 1
        assert store.writer.execute("SELECT status FROM person_card").fetchone()[0] == "done"
    finally:
        store.close()


def test_rejects_unknown_threads_and_empty_summary(tmp_path: Path) -> None:
    store = open_store(tmp_path / "data", tmp_path / "cfg")
    try:
        with store.batch() as conn:
            for i in range(1, 6):
                _seed_mail(
                    conn,
                    i,
                    sender=("홍길동", "hong@x.example"),
                    thread_id=i,
                    date=f"2026-08-0{i}T09:00:00Z",
                )

        # 첫 응답: 빈 요약 → 형식 오류 재시도. 두 번째 응답: 정상 요약 + 모르는 thread:999 포함.
        replies = [
            json.dumps({"summary": [], "roles": {"1": "역할"}}, ensure_ascii=False),
            json.dumps(
                {
                    "summary": ["정상 업무 요약"],
                    "roles": {"1": "스레드 1 역할", "999": "없는 스레드 역할"},
                },
                ensure_ascii=False,
            ),
        ]
        models = FakeModels(lambda _: replies.pop(0))
        r = _runner(store, models)
        assert r.run(r.submit(PERSON_CARDS)) == JobState.DONE
        assert len(models.prompts) == 2
        roles = {
            int(row["thread_id"]): str(row["role"])
            for row in store.writer.execute(
                "SELECT thread_id, role FROM person_card_role WHERE address='hong@x.example'"
            )
        }
        assert roles == {1: "스레드 1 역할"}
        assert 999 not in roles
    finally:
        store.close()


def test_automatic_and_below_threshold_get_no_call(tmp_path: Path) -> None:
    store = open_store(tmp_path / "data", tmp_path / "cfg")
    try:
        with store.batch() as conn:
            # 4통(기준 5 미만)
            for i in range(1, 5):
                _seed_mail(conn, i, sender=("소량", "few@x.example"), thread_id=i)
            # 자동 발신(모두 record_only, 10통)
            for i in range(10, 20):
                _seed_mail(
                    conn,
                    i,
                    sender=("결재알림", "approval@x.example"),
                    thread_id=i,
                    state="record_only",
                )
            # noreply(indexed, 10통)
            for i in range(30, 40):
                _seed_mail(conn, i, sender=("시스템", "noreply@x.example"), thread_id=i)

        models = FakeModels(_echo_reply)
        r = _runner(store, models)
        assert r.run(r.submit(PERSON_CARDS)) == JobState.DONE
        assert len(models.prompts) == 0
        assert store.writer.execute("SELECT COUNT(*) FROM person_card").fetchone()[0] == 0
    finally:
        store.close()


def test_daily_person_updates_not_more_than_thread_card_updates(tmp_path: Path) -> None:
    store = open_store(tmp_path / "data", tmp_path / "cfg")
    try:
        # 상세 대상 2명(각 5통)의 초기 카드 생성
        with store.batch() as conn:
            mid = 1
            for p_idx, (name, addr) in enumerate([("가나다", "a@x.example"), ("라마바", "b@x.example")], 1):
                for k in range(5):
                    _seed_mail(
                        conn,
                        mid,
                        sender=(name, addr),
                        thread_id=p_idx * 10 + k,
                        date=f"2026-08-0{k + 1}T09:00:00Z",
                    )
                    mid += 1
        models1 = FakeModels(_echo_reply)
        r1 = _runner(store, models1)
        assert r1.run(r1.submit(PERSON_CARDS)) == JobState.DONE

        # 하루 새 메일 6통: a가 3개 스레드에 3통, b가 2개 스레드에 2통, 일반 사람 c가 1개 스레드에 1통
        # → 그날 고친 스레드 카드 수 = 6, 다시 만든 인물 카드 수 = 2 (2 ≤ 6)
        touched_threads: set[int] = set()
        with store.batch() as conn:
            daily = [
                (101, ("가나다", "a@x.example"), 10),
                (102, ("가나다", "a@x.example"), 11),
                (103, ("가나다", "a@x.example"), 12),
                (104, ("라마바", "b@x.example"), 20),
                (105, ("라마바", "b@x.example"), 21),
                (106, ("비상세", "c@x.example"), 99),
            ]
            for mid, sender, tid in daily:
                touched_threads.add(tid)
                _seed_mail(conn, mid, sender=sender, thread_id=tid, date="2026-09-02T09:00:00Z")

        models2 = FakeModels(_echo_reply)
        r2 = _runner(store, models2)
        assert r2.run(r2.submit(PERSON_CARDS)) == JobState.DONE
        assert len(models2.prompts) == 2
        assert len(models2.prompts) <= len(touched_threads)
    finally:
        store.close()


def test_window_and_stop_respected(tmp_path: Path) -> None:
    store = open_store(tmp_path / "data", tmp_path / "cfg")
    try:
        with store.batch() as conn:
            for i in range(1, 6):
                _seed_mail(conn, i, sender=("홍길동", "hong@x.example"), thread_id=i)

        # 시간대(02:00~07:00) 밖인 낮 14:00에는 미루고 호출하지 않는다.
        day_models = FakeModels(_echo_reply)
        day_runner = _runner(store, day_models, clock=Clock(datetime(2026, 11, 9, 14, 0)))
        assert day_runner.run(day_runner.submit(PERSON_CARDS)) == JobState.DONE
        assert len(day_models.prompts) == 0

        # stop_at이 이미 지났으면 시간대 안이어도 호출하지 않는다.
        stop_models = FakeModels(_echo_reply)
        stop_runner = _runner(store, stop_models, clock=Clock(datetime(2026, 11, 9, 3, 0)))
        stop_at = datetime(2026, 11, 9, 2, 30).astimezone().isoformat()
        assert stop_runner.run(stop_runner.submit(PERSON_CARDS, {"stop_at": stop_at})) == JobState.DONE
        assert len(stop_models.prompts) == 0

        # ignore_window=True면 시간대 밖이어도 실행한다.
        now_models = FakeModels(_echo_reply)
        now_runner = _runner(store, now_models, clock=Clock(datetime(2026, 11, 9, 14, 0)))
        assert now_runner.run(now_runner.submit(PERSON_CARDS, {"ignore_window": True})) == JobState.DONE
        assert len(now_models.prompts) == 1

        # person_input 직접 호출도 동작한다.
        chunks = person_input(store.writer, "hong@x.example", since_mail_id=None, budget=12000)
        assert len(chunks) == 1
        assert chunks[0].thread_ids == (1, 2, 3, 4, 5)
    finally:
        store.close()
