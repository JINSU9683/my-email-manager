"""다시 정규화한 결과가 처음 가져오기와 같아야 한다(수집 설계 "다시 정규화와 처음 가져오기의 일관성")."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta, timezone
from pathlib import Path

import pytest

from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.ingestion.capture import Capturer, Scan
from mailmgr.features.ingestion.domain.props import PR_TRANSPORT_HEADERS, MessageBag, Prop
from mailmgr.features.ingestion.normalize import NORMALIZE, NORMALIZER_VERSION, NormalizeJob, Normalizer
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS

from .synth import ci_child, ci_root, html_reply, mail, put

KST = timezone(timedelta(hours=9))
CHOI = ("최민재", "minjae@example.test")
PARK = ("박지훈", "park@example.test")
KIM = ("김도윤", "kim@example.test")
LEE = ("이수연", "lee@example.test")
SUBJECT = "모터 권선 공급 일정 확인"


def _header(who: tuple[str, str], date: str, to: tuple[str, str], subject: str) -> str:
    return (
        '<div style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0cm 0cm 0cm">'
        f"<p><b>보낸 사람:</b> {who[0]} &lt;{who[1]}&gt;<br><b>보낸 날짜:</b> {date}<br>"
        f"<b>받는 사람:</b> {to[0]} &lt;{to[1]}&gt;<br><b>제목:</b> {subject}</p></div>"
    )


def _forward_html() -> str:
    """메일함에 원본이 없는 세 단계 인용(새 것부터): 김도윤 ← 박지훈 ← 최민재."""
    return (
        "<html><body><div class=WordSection1><p>참고로 전달드립니다.</p>"
        + _header(KIM, "2026년 8월 11일 화요일 오후 4:50", LEE, f"RE: {SUBJECT}")
        + "<p>김도윤입니다. 출하 일정은 다음 주로 확정됐습니다.</p>"
        + _header(PARK, "2026년 8월 11일 화요일 오전 11:40", KIM, f"RE: {SUBJECT}")
        + "<p>박지훈입니다. 권선 공급은 8월 셋째 주에 가능합니다.</p>"
        + _header(CHOI, "2026년 8월 10일 월요일 오후 1:20", PARK, SUBJECT)
        + "<p>최민재입니다. 권선 공급 일정을 확인 부탁드립니다.</p>"
        + "</div></body></html>"
    )


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path)
    s.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS])
    s.writer.execute(
        "INSERT INTO source (kind, path, store_record_key, display_name) VALUES ('pst', 'a.pst', 'aa', 'a')"
    )
    yield s
    s.close()


def _chain(store: Store, mail_id: int) -> list[tuple[str, str | None]]:
    """인용 순서대로 (복원 메일 보낸 사람, 스레드 부모의 보낸 사람)."""
    rows = store.writer.execute(
        "SELECT q.sender_address, p.sender_address FROM body_block b JOIN mail q ON q.id=b.quoted_mail_id"
        " JOIN thread_member tm ON tm.mail_id=q.id LEFT JOIN mail p ON p.id=tm.parent_mail_id"
        " WHERE b.mail_id=? AND b.kind='quote' ORDER BY b.seq",
        (mail_id,),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def test_renormalization_keeps_restored_parents_when_an_older_restoration_is_replaced(store: Store) -> None:
    """예전 규칙으로 만든 복원 메일(옛 키)이 다시 정규화로 새 복원 메일로 바뀌어도, 그 복원 메일을 부모로
    두던 다른 복원 메일의 부모는 새 복원 메일로 이어진다. 처음 가져오기와 같은 사슬이어야 한다."""
    cap = Capturer(store.writer, store.blobs)
    folder = cap.folder_id(1, "inbox", "받은 편지함")
    fwd = put(
        cap,
        Scan(id=1, source_id=1, full=False),
        folder,
        mail("fwd", subject=f"FW: {SUBJECT}", sender=LEE, to=[CHOI], minutes=230_000, html=_forward_html()),
    )
    norm = Normalizer(store.writer, store.blobs, local_tz=KST)
    norm.normalize(fwd)
    first = _chain(store, fwd)
    assert first == [
        (KIM[1], PARK[1]),
        (PARK[1], CHOI[1]),
        (CHOI[1], None),
    ]

    # 판 올림 전 규칙이 맨 아래 인용(최민재)을 다른 시각·키로 복원해 두었다고 친다
    store.writer.execute(
        "UPDATE mail SET restored_key='old-rule', sent_at='2026-08-10T03:20:00Z'"
        " WHERE is_restored=1 AND sender_address=?",
        (CHOI[1],),
    )
    old = store.writer.execute("SELECT id FROM mail WHERE restored_key='old-rule'").fetchone()[0]

    Normalizer(store.writer, store.blobs, local_tz=KST).normalize(fwd)
    assert store.writer.execute("SELECT 1 FROM mail WHERE id=?", (old,)).fetchone() is None
    assert _chain(store, fwd) == first


@pytest.mark.parametrize("short_first", [True, False], ids=["short-first", "long-first"])
def test_restored_chain_does_not_depend_on_which_quote_came_first(store: Store, short_first: bool) -> None:
    """같은 대화의 짧은 인용(박지훈까지)과 긴 인용(최민재까지)이 어느 순서로 들어와도 박지훈 복원 메일의
    부모는 같다."""
    cap = Capturer(store.writer, store.blobs)
    folder = cap.folder_id(1, "inbox", "받은 편지함")
    scan = Scan(id=1, source_id=1, full=False)
    short_html = (
        "<html><body><div class=WordSection1><p>확인했습니다.</p>"
        + _header(PARK, "2026년 8월 11일 화요일 오전 11:40", KIM, f"RE: {SUBJECT}")
        + "<p>박지훈입니다. 권선 공급은 8월 셋째 주에 가능합니다.</p></div></body></html>"
    )
    short = put(
        cap,
        scan,
        folder,
        mail(
            "short",
            subject=f"RE: {SUBJECT}",
            sender=KIM,
            to=[PARK],
            minutes=229_000,
            html=short_html,
            ci=ci_child(ci_root("conv"), 1),
        ),
    )
    long = put(
        cap,
        scan,
        folder,
        mail(
            "fwd",
            subject=f"FW: {SUBJECT}",
            sender=LEE,
            to=[CHOI],
            minutes=230_000,
            html=_forward_html(),
            ci=ci_child(ci_root("conv"), 2),
        ),
    )
    norm = Normalizer(store.writer, store.blobs, local_tz=KST)
    for mid in [short, long] if short_first else [long, short]:
        norm.normalize(mid)
    assert _chain(store, long) == [(KIM[1], PARK[1]), (PARK[1], CHOI[1]), (CHOI[1], None)]


# ── 인용한 사람의 시간대: 머리 시각 앞뒤 근거(2026-12-09 사용자 결정) ─────────────────────────
MARTIN = ("Martin Vogel", "martin@example.test")
_SCHEDULE = "열충격 시험 일정을 3월 9일로 확정했습니다. 시료는 다음 주에 보내겠습니다."
PC_TIME = "2026-03-01T17:00:00Z"  # 머리 "3월 2일 오전 2:00"을 PC 시간대(KST)로
CET_TIME = "2026-03-02T01:00:00Z"  # 같은 머리를 Martin의 +01:00으로


def _with_date(bag: MessageBag, date: str) -> MessageBag:
    bag.props[PR_TRANSPORT_HEADERS] = Prop(
        0x001F, f"Received: from relay\r\nDate: {date}\r\n".encode("utf-16-le")
    )
    return bag


# Martin이 메일함에 남긴 메일(전송 헤더 Date): 머리(3월 2일) 앞 2월 25일, 뒤 3월 4일, 한참 뒤 3월 20일
EVIDENCE = {
    "feb25": (-5 * 1440, "Wed, 25 Feb 2026 10:00:00"),
    "mar04": (2 * 1440, "Wed, 4 Mar 2026 10:00:00"),
    "mar20": (18 * 1440, "Fri, 20 Mar 2026 10:00:00"),
}


def _evidence(cap: Capturer, scan: Scan, folder: int, name: str, offset: str) -> int:
    minutes, date = EVIDENCE[name]
    bag = mail(
        f"ev-{name}", subject=f"건 {name}", sender=MARTIN, to=[LEE], minutes=minutes, html="<p>다른 건</p>"
    )
    return put(cap, scan, folder, _with_date(bag, f"{date} {offset}"))


def _reply(cap: Capturer, scan: Scan, folder: int) -> int:
    """Martin의 회신(전송 헤더 없음): 박지훈의 메일(메일함에 없음)을 Martin 프로그램 시간대로 인용했다."""
    return put(
        cap,
        scan,
        folder,
        mail(
            "reply",
            subject="RE: 시험 일정",
            sender=MARTIN,
            to=[PARK],
            minutes=1020,
            html=html_reply(
                "Thanks, noted.",
                [
                    (
                        "박지훈",
                        "park@example.test",
                        "2026년 3월 2일 월요일 오전 2:00",
                        f"시험 일정\n{_SCHEDULE}",
                    )
                ],
            ),
        ),
    )


def _restored_time(store: Store, mail_id: int) -> str:
    row = store.writer.execute(
        "SELECT m.sent_at FROM body_block b JOIN mail m ON m.id = b.quoted_mail_id"
        " WHERE b.mail_id = ? AND b.kind = 'quote' AND m.is_restored = 1",
        (mail_id,),
    ).fetchone()
    return str(row[0])


@pytest.mark.parametrize(
    ("evidence", "sent"),
    [
        # 출장: 머리 앞뒤(2/25·3/4)는 +01:00, 한참 뒤(3/20)는 한국 출장 중 +09:00 → 앞뒤 근거로 +01:00
        ({"feb25": "+0100", "mar04": "+0100", "mar20": "+0900"}, CET_TIME),
        ({"feb25": "+0100", "mar04": "+0900"}, PC_TIME),  # 바로 앞뒤가 엇갈리면 PC 시간대
        ({"feb25": "+0100"}, CET_TIME),  # 앞에만 근거: 가장 가까운 앞 근거로
        ({"mar04": "+0100", "mar20": "+0900"}, CET_TIME),  # 뒤에만 근거: 가장 가까운 뒤 근거로
    ],
    ids=["travel-later", "bracket-conflict", "before-only", "after-only"],
)
def test_restored_time_uses_quoter_evidence_nearest_the_header(
    store: Store, evidence: dict[str, str], sent: str
) -> None:
    cap = Capturer(store.writer, store.blobs)
    folder = cap.folder_id(1, "inbox", "받은 편지함")
    scan = Scan(id=1, source_id=1, full=False)
    ids = [_evidence(cap, scan, folder, name, offset) for name, offset in evidence.items()]
    reply = _reply(cap, scan, folder)
    norm = Normalizer(store.writer, store.blobs, local_tz=KST)
    for mid in [*ids, reply]:
        norm.normalize(mid)
    assert _restored_time(store, reply) == sent


def _run(store: Store) -> None:
    store.writer.commit()
    runner = JobRunner(store, {NORMALIZE: NormalizeJob(store.blobs, local_tz=KST)})
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE


@pytest.mark.parametrize(
    ("early", "late", "sent"),
    [
        # 李伟 꼴: 처음엔 앞뒤 +01:00만, 뒤 PST로 한참 뒤 +09:00이 들어와도 판단은 그대로
        ({"feb25": "+0100", "mar04": "+0100"}, {"mar20": "+0900"}, CET_TIME),
        # 늦게 들어온 근거가 바로 뒤 근거가 되어 앞뒤가 엇갈림 → PC 시간대로 바뀐다
        ({"feb25": "+0100"}, {"mar04": "+0900"}, PC_TIME),
        # 늦게 들어온 근거가 처음 근거
        ({}, {"mar04": "+0100"}, CET_TIME),
        # 처음 근거 두 통이 함께 늦게 들어온다(서로를 이미 있던 근거로 보면 둘 다 표시를 건너뛴다)
        ({}, {"mar04": "+0100", "mar20": "+0100"}, CET_TIME),
    ],
    ids=["late-far-evidence", "late-conflicting-evidence", "late-first-evidence", "late-two-together"],
)
def test_late_quoter_evidence_matches_renormalization(
    store: Store, early: dict[str, str], late: dict[str, str], sent: str
) -> None:
    """여러 PST로 나눠 가져와 근거가 늦게 들어와도, 처음 가져오기 결과가 다시 정규화 결과와 같다."""
    cap = Capturer(store.writer, store.blobs)
    folder = cap.folder_id(1, "inbox", "받은 편지함")
    scan = Scan(id=1, source_id=1, full=False)
    for name, offset in early.items():
        _evidence(cap, scan, folder, name, offset)
    reply = _reply(cap, scan, folder)
    _run(store)
    for name, offset in late.items():
        _evidence(cap, scan, folder, name, offset)
    _run(store)
    first_import = _restored_time(store, reply)

    store.writer.execute(
        "UPDATE mail_body SET normalizer_version = ?"
        " WHERE mail_id IN (SELECT id FROM mail WHERE is_restored = 0)",
        (NORMALIZER_VERSION - 1,),
    )
    _run(store)
    assert first_import == _restored_time(store, reply) == sent


def test_renormalizing_a_quoter_whose_old_thread_is_dropped_keeps_its_restored_chain(store: Store) -> None:
    """다시 정규화하는 메일의 예전 스레드가 이번 계산에서 쓰이지 않게 되면, 그 스레드의 복원 메일은
    (이 메일의 인용 조각을 지운 채라) 따라갈 인용 메일을 찾지 못한다. 그래도 실패하지 않고, 인용 조각을
    다시 읽은 뒤 처음 가져오기와 같은 사슬로 이 메일의 스레드에 다시 자리 잡는다(2026-12-09 v1.4.0
    다시 가져오기 메일 11 `thread_member.thread_id` NOT NULL 실패)."""
    cap = Capturer(store.writer, store.blobs)
    folder = cap.folder_id(1, "inbox", "받은 편지함")
    scan = Scan(id=1, source_id=1, full=False)
    root = put(
        cap,
        scan,
        folder,
        mail(
            "root",
            subject=SUBJECT,
            sender=LEE,
            to=[CHOI],
            minutes=220_000,
            html="<p>일정 공유합니다.</p>",
            ci=ci_root("conv"),
        ),
    )
    fwd = put(
        cap,
        scan,
        folder,
        mail(
            "fwd",
            subject=f"FW: {SUBJECT}",
            sender=LEE,
            to=[CHOI],
            minutes=230_000,
            html=_forward_html(),
            ci=ci_child(ci_root("conv"), 1),
        ),
    )
    norm = Normalizer(store.writer, store.blobs, local_tz=KST)
    norm.normalize(root)
    norm.normalize(fwd)
    first = _chain(store, fwd)
    assert first == [(KIM[1], PARK[1]), (PARK[1], CHOI[1]), (CHOI[1], None)]
    shared = store.writer.execute("SELECT thread_id FROM thread_member WHERE mail_id=?", (root,)).fetchone()[
        0
    ]

    # 예전 판이 이 메일과 그 복원 메일을 따로 스레드로 두었다고 친다
    apart = store.writer.execute("INSERT INTO thread (conversation_key) VALUES (NULL)").lastrowid
    store.writer.execute(
        "UPDATE thread_member SET thread_id=? WHERE mail_id=? OR mail_id IN"
        " (SELECT quoted_mail_id FROM body_block WHERE mail_id=? AND quoted_mail_id IS NOT NULL)",
        (apart, fwd, fwd),
    )
    store.writer.execute("UPDATE thread_origin SET thread_id=? WHERE mail_id=?", (apart, fwd))

    Normalizer(store.writer, store.blobs, local_tz=KST).normalize(fwd)
    assert _chain(store, fwd) == first
    threads = {
        r[0]
        for r in store.writer.execute(
            "SELECT tm.thread_id FROM thread_member tm WHERE tm.mail_id=? OR tm.mail_id IN"
            " (SELECT quoted_mail_id FROM body_block WHERE mail_id=?)",
            (fwd, fwd),
        )
    }
    assert threads == {shared}
    assert store.writer.execute("SELECT 1 FROM thread WHERE id=?", (apart,)).fetchone() is None


def test_a_late_root_keeps_the_thread_number_its_replies_already_had(store: Store) -> None:
    """회신이 먼저 들어와 스레드를 받은 뒤 그 대화의 원본(뿌리)이 늦게 들어와도 스레드 번호는 그대로다.
    시작 메일에 예전 번호가 없으면 구성원이 속했던 번호를 이어 쓴다. 번호가 바뀌면 그 번호를 대표로 둔
    스레드 합치기가 빈 번호를 가리켜 갈린다(설계 "원래 소속과 관리용 소속", 2026-12-09 v1.4.0 G2)."""
    cap = Capturer(store.writer, store.blobs)
    folder = cap.folder_id(1, "inbox", "받은 편지함")
    scan = Scan(id=1, source_id=1, full=False)
    norm = Normalizer(store.writer, store.blobs, local_tz=KST)
    reply = put(
        cap,
        scan,
        folder,
        mail(
            "reply",
            subject=f"RE: {SUBJECT}",
            sender=PARK,
            to=[CHOI],
            minutes=1500,
            html="<p>권선 공급은 8월 셋째 주에 가능합니다.</p>",
            ci=ci_child(ci_root("late"), 1),
        ),
    )
    norm.normalize(reply)
    before = store.writer.execute("SELECT thread_id FROM thread_member WHERE mail_id=?", (reply,)).fetchone()[
        0
    ]

    root = put(
        cap,
        scan,
        folder,
        mail(
            "root",
            subject=SUBJECT,
            sender=CHOI,
            to=[PARK],
            minutes=1000,
            html="<p>권선 공급 일정을 확인 부탁드립니다.</p>",
            ci=ci_root("late"),
        ),
    )
    norm.normalize(root)
    rows = store.writer.execute(
        "SELECT tm.mail_id, tm.thread_id, o.thread_id FROM thread_member tm"
        " JOIN thread_origin o ON o.mail_id = tm.mail_id WHERE tm.mail_id IN (?, ?)",
        (reply, root),
    ).fetchall()
    assert {(r[0], r[1], r[2]) for r in rows} == {(reply, before, before), (root, before, before)}


JEON = ("전혜수", "hyesu@example.test")
_ORIGINAL_TEXT = "법인 차량 다섯 대에서 충전이 중간에 끊기는 현상이 반복됩니다. 점검 일정을 알려 주세요."


@pytest.mark.parametrize("original_first", [True, False], ids=["original-first", "original-late"])
def test_late_original_replaces_a_restoration_from_a_header_without_subject(
    store: Store, original_first: bool
) -> None:
    """제목 없는 인용 머리(Gmail "…님이 작성:")로 복원한 메일은 인용한 메일의 제목을 빌려 쓴다. 원본이 늦게
    들어와도 제목이 아니라 머리가 가진 보낸 사람·시각으로 원본을 알아보고 복원 메일을 원본으로 바꾼다. 원본이
    먼저 있을 때와 같은 결과여야 한다(2026-12-10 v1.4.0 다시 가져오기 V12-I04-M05)."""
    cap = Capturer(store.writer, store.blobs)
    folder = cap.folder_id(1, "inbox", "받은 편지함")
    scan = Scan(id=1, source_id=1, full=False)
    norm = Normalizer(store.writer, store.blobs, local_tz=KST)

    def original() -> int:
        bag = mail(
            "jeon-original",
            subject="[긴급] 법인 차량 충전 끊김 현상 문의",
            sender=JEON,
            to=[PARK],
            minutes=60,  # 2026-03-02 01:00Z = 3월 2일 (월) 오전 10:00 KST
            html=f"<p>{_ORIGINAL_TEXT}</p>",
        )
        return put(cap, scan, folder, bag)

    first = original() if original_first else None
    reply = put(
        cap,
        scan,
        folder,
        mail(
            "park-reply",
            subject="충전 중단 차량 추가 발생 (완충 실패 7대)",
            sender=PARK,
            to=[JEON],
            minutes=2000,
            html=(
                "<div>추가로 일곱 대가 완충에 실패했습니다.</div><div class=gmail_quote>"
                "<div class=gmail_attr>2026년 3월 2일 (월) 오전 10:00, "
                "전혜수 &lt;hyesu@example.test&gt;님이 작성:"
                f"<br></div><blockquote class=gmail_quote><div>{_ORIGINAL_TEXT}</div></blockquote></div>"
            ),
        ),
    )
    if first is not None:
        norm.normalize(first)
    norm.normalize(reply)
    late = first if first is not None else original()
    if first is None:
        norm.normalize(late)
    quoted = store.writer.execute(
        "SELECT quoted_mail_id FROM body_block WHERE mail_id=? AND kind='quote'", (reply,)
    ).fetchall()
    assert [r[0] for r in quoted] == [late]
    assert store.writer.execute("SELECT COUNT(*) FROM mail WHERE is_restored=1").fetchone()[0] == 0
