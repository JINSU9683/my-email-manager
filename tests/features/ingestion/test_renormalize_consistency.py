"""다시 정규화한 결과가 처음 가져오기와 같아야 한다(수집 설계 "다시 정규화와 처음 가져오기의 일관성")."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta, timezone
from pathlib import Path

import pytest

from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.ingestion.capture import Capturer, Scan
from mailmgr.features.ingestion.normalize import Normalizer
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS

from .synth import ci_child, ci_root, mail, put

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
