"""인물 기본 카드·목록·주고받은 메일 읽기 시험."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.app.people_read import PeopleReader
from mailmgr.core.store import Store
from mailmgr.features.ingestion.contacts import refresh_contacts
from mailmgr.features.ingestion.normalize import NORMALIZER_VERSION
from mailmgr.features.interpretation.person_targets import detail_targets, direct_counts, is_automatic


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path / "data")
    s.migrate(MIGRATIONS)
    yield s
    s.close()


def _seed_mail(
    conn: sqlite3.Connection,
    mid: int,
    *,
    sender: tuple[str, str],
    to: tuple[tuple[str, str], ...] = (),
    cc: tuple[tuple[str, str], ...] = (),
    subject: str = "",
    date: str = "2026-08-01T09:00:00Z",
    thread_id: int | None = None,
    thread_title: str | None = None,
    state: str = "indexed",
    signature: str = "",
    is_restored: int = 0,
    has_card: bool = False,
) -> None:
    conn.execute(
        "INSERT INTO mail(id,subject,sender_name,sender_address,sent_at,received_at,is_restored,created_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (mid, subject or f"제목 {mid}", sender[0], sender[1], date, date, is_restored, date),
    )
    conn.execute(
        "INSERT INTO mail_body(mail_id,body_source,new_body_md,signature_md,normalizer_version)"
        " VALUES (?,'plain',?,?,?)",
        (mid, "본문\n\n" + signature, signature, NORMALIZER_VERSION),
    )
    rows = [*(("to", *p) for p in to), *(("cc", *p) for p in cc)]
    for seq, (kind, name, addr) in enumerate(rows):
        conn.execute(
            "INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES (?,?,?,?,?)",
            (mid, seq, kind, name, addr),
        )
    conn.execute(
        "INSERT INTO triage_result(mail_id,state,decided_by,decided_at) VALUES (?,?,?,?)",
        (mid, state, "rule", date),
    )
    if thread_id is not None:
        conn.execute(
            "INSERT OR IGNORE INTO thread(id,title,first_at,last_at) VALUES (?,?,?,?)",
            (thread_id, thread_title or subject or f"스레드 {thread_id}", date, date),
        )
        conn.execute(
            "INSERT INTO thread_member(mail_id,thread_id,link_basis,depth) VALUES (?,?,'new',0)",
            (mid, thread_id),
        )
        if has_card:
            conn.execute(
                "INSERT OR IGNORE INTO thread_card"
                "(thread_id,status,method,summary,input_hash,created_at)"
                " VALUES (?,'done','llm','요약','h',?)",
                (thread_id, date),
            )
    refresh_contacts(conn, mid)


def test_card_threads_only_sent(store: Store) -> None:
    me = frozenset({"me@x.example"})
    with store.batch() as conn:
        # 김도윤이 보낸 스레드 10 (2026-04 ~ 2026-06)
        _seed_mail(
            conn,
            1,
            sender=("김도윤", "kim@x.example"),
            to=(("나", "me@x.example"),),
            subject="오래된 스레드",
            date="2026-04-10T09:00:00Z",
            thread_id=10,
            has_card=True,
        )
        _seed_mail(
            conn,
            2,
            sender=("김도윤", "kim@x.example"),
            to=(("나", "me@x.example"),),
            subject="오래된 스레드",
            date="2026-06-15T09:00:00Z",
            thread_id=10,
        )
        # 김도윤이 보낸 스레드 20 (2026-09, 최근)
        _seed_mail(
            conn,
            3,
            sender=("김도윤", "kim@x.example"),
            cc=(("나", "me@x.example"),),
            subject="최근 스레드",
            date="2026-09-02T09:00:00Z",
            thread_id=20,
        )
        # 김도윤이 받기만 한 스레드 30 → 함께한 스레드에 들어가면 안 된다.
        _seed_mail(
            conn,
            4,
            sender=("나", "me@x.example"),
            to=(("김도윤", "kim@x.example"),),
            subject="받기만 한 스레드",
            date="2026-09-05T09:00:00Z",
            thread_id=30,
        )
        # 복원 메일 스레드 40 → 보낸 메일에서 제외된다.
        _seed_mail(
            conn,
            5,
            sender=("김도윤", "kim@x.example"),
            to=(("나", "me@x.example"),),
            subject="복원 스레드",
            date="2026-09-06T09:00:00Z",
            thread_id=40,
            is_restored=1,
        )

    reader = PeopleReader(store.writer, me, min_direct=5)
    card = reader.card("kim@x.example")
    assert card is not None
    assert card.first == "2026-04"
    assert card.last == "2026-09"
    assert card.summary.sent == 3
    assert card.summary.direct == 2
    assert card.thread_count == 2
    assert [(t.thread_id, t.start, t.end, t.has_card) for t in card.threads] == [
        (20, "2026-09", "2026-09", False),
        (10, "2026-04", "2026-06", True),
    ]
    # 주고받은 메일은 보낸 메일 + 받은 메일(복원 제외) 모두, 방향 표시 포함.
    mails, nxt = reader.mails("kim@x.example", None)
    assert nxt is None
    assert [(m.id, m.direction) for m in mails] == [
        (4, "received"),
        (3, "sent"),
        (2, "sent"),
        (1, "sent"),
    ]


def test_direct_count_any_of_my_addresses_case_insensitive(store: Store) -> None:
    my = frozenset({"Me.Primary@X.example", "me.alias@x.example"})
    with store.batch() as conn:
        for i in range(1, 4):
            _seed_mail(
                conn,
                i,
                sender=("이수연", "Suyeon@x.example"),
                to=(("나", "me.primary@x.example"),),
                date=f"2026-08-0{i}T09:00:00Z",
                thread_id=i,
            )
        for i in range(4, 6):
            _seed_mail(
                conn,
                i,
                sender=("이수연", "suyeon@x.example"),
                to=(("나", "ME.ALIAS@X.EXAMPLE"),),
                date=f"2026-08-0{i}T09:00:00Z",
                thread_id=i,
            )
        # 참조로만 보낸 메일은 direct에 세지 않는다.
        _seed_mail(
            conn,
            6,
            sender=("이수연", "suyeon@x.example"),
            cc=(("나", "me.primary@x.example"),),
            date="2026-08-06T09:00:00Z",
            thread_id=6,
        )
        # 내 두 주소가 모두 To에 있어도 1통으로 센다.
        _seed_mail(
            conn,
            7,
            sender=("이수연", "suyeon@x.example"),
            to=(("나1", "me.primary@x.example"), ("나2", "me.alias@x.example")),
            date="2026-08-07T09:00:00Z",
            thread_id=7,
        )

    counts = direct_counts(store.writer, my)
    assert counts == {"suyeon@x.example": 6}
    assert detail_targets(store.writer, my, min_direct=5) == ["suyeon@x.example"]
    reader = PeopleReader(store.writer, my, min_direct=5)
    card = reader.card("suyeon@x.example")
    assert card is not None
    assert card.summary.direct == 6
    assert card.summary.sent == 7


def test_no_profile_addresses_means_no_detail(store: Store) -> None:
    with store.batch() as conn:
        for i in range(1, 7):
            _seed_mail(
                conn,
                i,
                sender=("김도윤", "kim@x.example"),
                to=(("누군가", "other@x.example"),),
                date=f"2026-08-0{i}T09:00:00Z",
                thread_id=i,
            )

    assert direct_counts(store.writer, frozenset()) == {}
    assert detail_targets(store.writer, frozenset(), min_direct=5) == []
    reader = PeopleReader(store.writer, frozenset(), min_direct=5)
    items, _ = reader.list("", "direct", None)
    assert len(items) == 1
    assert items[0].address == "kim@x.example"
    assert items[0].direct == 0
    assert items[0].detail is False


def test_excluded_mail_leaves_card(store: Store) -> None:
    me = frozenset({"me@x.example"})
    with store.batch() as conn:
        _seed_mail(
            conn,
            1,
            sender=("김도윤", "kim@x.example"),
            to=(("나", "me@x.example"),),
            date="2026-08-01T09:00:00Z",
            thread_id=10,
        )
        _seed_mail(
            conn,
            2,
            sender=("김도윤", "kim@x.example"),
            to=(("나", "me@x.example"),),
            date="2026-08-02T09:00:00Z",
            thread_id=20,
        )
        # 2번 메일이 나중에 제외로 바뀐다.
        conn.execute(
            "INSERT INTO triage_override(mail_id,state,created_at)"
            " VALUES (2,'excluded','2026-08-03T00:00:00Z')"
        )

    reader = PeopleReader(store.writer, me, min_direct=5)
    card = reader.card("kim@x.example")
    assert card is not None
    assert card.summary.sent == 1
    assert card.summary.direct == 1
    assert [t.thread_id for t in card.threads] == [10]

    # 남은 1번 메일도 제외되면 기본 카드 대상에서 빠진다.
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO triage_override(mail_id,state,created_at)"
            " VALUES (1,'excluded','2026-08-04T00:00:00Z')"
        )
    assert reader.card("kim@x.example") is None
    items, _ = reader.list("", "direct", None)
    assert items == []


def test_automatic_sender_not_detail(store: Store) -> None:
    me = frozenset({"me@x.example"})
    with store.batch() as conn:
        # 결재 알림형 주소: 모두 record_only로 22통
        for i in range(1, 23):
            _seed_mail(
                conn,
                i,
                sender=("전자결재", "approval@x.example"),
                to=(("나", "me@x.example"),),
                date=f"2026-08-{i:02d}T09:00:00Z",
                thread_id=i,
                state="record_only",
            )
        # noreply 주소: indexed여도 자동 발신
        for i in range(101, 108):
            _seed_mail(
                conn,
                i,
                sender=("알림", "no-reply-bot@x.example"),
                to=(("나", "me@x.example"),),
                date=f"2026-08-{i - 100:02d}T09:00:00Z",
                thread_id=i,
                state="indexed",
            )
        # 일반 동료: 5통 direct
        for i in range(201, 206):
            _seed_mail(
                conn,
                i,
                sender=("김도윤", "kim@x.example"),
                to=(("나", "me@x.example"),),
                date=f"2026-08-{i - 200:02d}T09:00:00Z",
                thread_id=i,
                state="indexed",
            )

    assert is_automatic(store.writer, "approval@x.example") is True
    assert is_automatic(store.writer, "no-reply-bot@x.example") is True
    assert is_automatic(store.writer, "kim@x.example") is False
    assert detail_targets(store.writer, me, min_direct=5) == ["kim@x.example"]

    reader = PeopleReader(store.writer, me, min_direct=5)
    approval = reader.card("approval@x.example")
    assert approval is not None
    assert approval.summary.direct == 22
    assert approval.summary.detail is False
    noreply = reader.card("no-reply-bot@x.example")
    assert noreply is not None
    assert noreply.summary.detail is False


def test_card_includes_summary_and_roles_when_detail(store: Store) -> None:
    me = frozenset({"me@x.example"})
    with store.batch() as conn:
        for i in range(1, 6):
            _seed_mail(
                conn,
                i,
                sender=("김도윤", "kim@x.example"),
                to=(("나", "me@x.example"),),
                date=f"2026-08-0{i}T09:00:00Z",
                thread_id=i,
                thread_title=f"스레드 {i}",
            )
        conn.execute(
            "INSERT INTO person_card"
            "(address,status,summary_md,covered_mail_id,input_hash,format,hidden,created_at,updated_at)"
            " VALUES ('kim@x.example','done','- 시험 실행 담당\n- 최근: 조건 확인',5,'h',1,0,"
            "'2026-08-10T00:00:00Z','2026-08-10T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO person_card_role(address,thread_id,role,updated_mail_id)"
            " VALUES ('kim@x.example',5,'최종 조건 확인 요청',5)"
        )

    reader = PeopleReader(store.writer, me, min_direct=5)
    card = reader.card("kim@x.example")
    assert card is not None
    assert card.summary.detail is True
    assert card.work_summary == ["시험 실행 담당", "최근: 조건 확인"]
    by_tid = {t.thread_id: t.role for t in card.threads}
    assert by_tid[5] == "최종 조건 확인 요청"
    assert by_tid[1] is None

    # 메일이 제외되어 스레드 5가 사라지면 역할 줄도 함께 숨는다.
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO triage_override(mail_id,state,created_at)"
            " VALUES (5,'excluded','2026-08-11T00:00:00Z')"
        )
    # 4통으로 기준 아래가 되므로 상세 카드 자체가 숨는다.
    card_after = reader.card("kim@x.example")
    assert card_after is not None
    assert card_after.summary.detail is False
    assert card_after.work_summary is None
    assert all(t.role is None for t in card_after.threads)


def test_hidden_card_not_shown_but_kept(tmp_path: Path) -> None:
    import json
    from datetime import datetime
    from typing import Any

    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    from mailmgr.app.assembly import open_store
    from mailmgr.core.jobs import JobRunner, JobState
    from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
    from mailmgr.features.interpretation.domain.window import InterpretationWindow
    from mailmgr.features.interpretation.person_cards import PERSON_CARDS, PersonCardsJob

    s = open_store(tmp_path / "data", tmp_path / "cfg")
    try:
        me = frozenset({"me@x.example"})
        with s.batch() as conn:
            for i in range(1, 6):
                _seed_mail(
                    conn,
                    i,
                    sender=("김도윤", "kim@x.example"),
                    to=(("나", "me@x.example"),),
                    date=f"2026-08-0{i}T09:00:00Z",
                    thread_id=i,
                )
                conn.execute(
                    "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
                    " VALUES (?,'done','요약','llm','h')",
                    (i,),
                )

        calls = [0]

        def factory(ep: Any, st: Any, key: Any) -> GenericFakeChatModel:
            class M(GenericFakeChatModel):
                def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                    calls[0] += 1
                    return AIMessage(
                        json.dumps(
                            {"summary": ["업무 요약 유지"], "roles": {"5": "역할 5"}}, ensure_ascii=False
                        )
                    )

            return M(messages=iter([]))

        gw = LlmGateway(MemoryCredentialStore(), factory, config=s.config)
        threshold = [5]

        def run_job() -> None:
            job = PersonCardsJob(
                gw,
                owners=lambda: me,
                min_direct=lambda: threshold[0],
                window=InterpretationWindow(),
                clock=lambda: datetime(2026, 11, 9, 3, 0),
            )
            runner = JobRunner(s, {PERSON_CARDS: job})
            assert runner.run(runner.submit(PERSON_CARDS)) == JobState.DONE

        run_job()
        assert calls[0] == 1
        c1 = PeopleReader(s.writer, me, min_direct=5).card("kim@x.example")
        assert c1 is not None and c1.work_summary == ["업무 요약 유지"]

        # 기준을 10으로 올리면 행은 지우지 않고 hidden=1로 숨긴다.
        threshold[0] = 10
        run_job()
        row = s.writer.execute(
            "SELECT hidden, summary_md FROM person_card WHERE address='kim@x.example'"
        ).fetchone()
        assert row is not None and int(row["hidden"]) == 1 and "업무 요약 유지" in str(row["summary_md"])
        c_hidden = PeopleReader(s.writer, me, min_direct=10).card("kim@x.example")
        assert c_hidden is not None and c_hidden.summary.detail is False and c_hidden.work_summary is None

        # 기준을 다시 5로 내리면 추가 LLM 호출 없이 같은 행을 이어 쓴다.
        threshold[0] = 5
        run_job()
        assert calls[0] == 1
        c_back = PeopleReader(s.writer, me, min_direct=5).card("kim@x.example")
        assert c_back is not None and c_back.summary.detail is True
        assert c_back.work_summary == ["업무 요약 유지"]
    finally:
        s.close()


def test_llm_stage_listed(tmp_path: Path) -> None:
    from mailmgr.app.build.api import STAGE_LABELS
    from mailmgr.core.config import config_store
    from mailmgr.core.llm.config import list_stages

    cfg = config_store(tmp_path / "cfg")
    stages = {st.stage: st for st in list_stages(cfg)}
    assert "person_card" in stages
    assert stages["person_card"].endpoint == stages["thread_card"].endpoint
    assert stages["person_card"].model == stages["thread_card"].model
    assert STAGE_LABELS["person_card"] == "인물 카드"


def test_stored_signature_fields_fill_org_dept_title(store: Store) -> None:
    """서명 칸 표(signature_fields)의 회사·팀·직책이 칸 그대로 카드와 목록에 실린다."""
    me = frozenset({"me@x.example"})
    signature = "김도윤 책임연구원\n볼트모빌리티㈜ | 파워트레인시험팀"
    with store.batch() as conn:
        _seed_mail(
            conn,
            1,
            sender=("김도윤", "kim@x.example"),
            to=(("나", "me@x.example"),),
            date="2026-08-01T09:00:00Z",
            thread_id=1,
            signature=signature,
        )
        sig_hash = conn.execute(
            "SELECT sig_hash FROM contact_signature WHERE address='kim@x.example'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO signature_fields(sig_hash,org,dept,title,method,status,updated_at)"
            " VALUES (?,?,?,?,'llm','done','2026-08-02T00:00:00Z')",
            (sig_hash, "볼트모빌리티㈜", "파워트레인시험팀", "책임연구원"),
        )

    reader = PeopleReader(store.writer, me, min_direct=5)
    card = reader.card("kim@x.example")
    assert card is not None
    assert (card.summary.org, card.summary.dept, card.summary.title) == (
        "볼트모빌리티㈜",
        "파워트레인시험팀",
        "책임연구원",
    )
    assert [(h.team, h.title) for h in card.history] == [("볼트모빌리티㈜ 파워트레인시험팀", "책임연구원")]
    items, _ = reader.list("", "direct", None)
    listed = {p.address: p for p in items}
    assert (listed["kim@x.example"].org, listed["kim@x.example"].title) == ("볼트모빌리티㈜", "책임연구원")
