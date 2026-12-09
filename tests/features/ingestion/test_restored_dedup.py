"""인용 모양만 다른 같은 발송은 복원 메일 하나로 둔다(스레드 합치기 설계 "v1.4.0 진단 뒤 사용자 결정" 4)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta, timezone
from itertools import permutations
from pathlib import Path

import pytest

from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.ingestion.capture import Capturer, Scan
from mailmgr.features.ingestion.normalize import Normalizer
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS

from .synth import mail, put

KST = timezone(timedelta(hours=9))
CHOI = ("최민재", "minjae@example.test")
PARK = ("박지훈", "park@example.test")
KIM = ("김도윤", "kim@example.test")
LEE = ("이수연", "lee@example.test")
SUBJECT = "[YK4] 커넥터 핀 배열 검토"
LINES = [
    "PE에 필요한 핀 배열은 첨부 위치와 함께 보시면 됩니다.",
    "각 커넥터 번호가 맞는지 확인 부탁드립니다.",
]
SIGNATURE = ["최민재 책임연구원", "볼트모빌리티 | 파워트레인개발실", "T. 031-000-2423 | minjae@example.test"]


def _header(name: str, addr: str, date: str, subject: str, *, bold: bool) -> str:
    def label(text: str) -> str:
        return f"<b>{text}</b>" if bold else text

    who = f"{name} &lt;{addr}&gt;" if addr else name
    return (
        '<div style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0cm 0cm 0cm">'
        f"<p>{label('보낸 사람:')} {who}<br>{label('보낸 날짜:')} {date}<br>"
        f"{label('받는 사람:')} 누군가 &lt;x@example.test&gt;<br>{label('제목:')} {subject}</p></div>"
    )


def _quote(
    new: str,
    *,
    shape: str,
    date: str = "2026년 8월 19일 수요일 오전 8:25",
    lines: list[str] = LINES,
    sender: tuple[str, str] = CHOI,
) -> str:
    """같은 발송을 프로그램마다 다르게 인용한 회신 HTML."""
    head = _header(sender[0], sender[1], date, SUBJECT, bold=shape != "plain")
    if shape == "table":  # 서명이 두 칸 표
        body = "".join(f"<p>{x}</p>" for x in lines)
        body += "<table>" + "".join(f"<tr><td>▶</td><td>{x}</td></tr>" for x in SIGNATURE) + "</table>"
    elif shape == "lines":  # 단락 사이 빈 줄 없이 한 단락, 서명은 줄글
        body = "<p>" + "<br>".join([*lines, *SIGNATURE]) + "</p>"
    else:  # 머리 굵게 없음, 서명을 뺀 인용
        body = "".join(f"<p>{x}</p>" for x in lines)
    return f"<html><body><div class=WordSection1><p>{new}</p>{head}{body}</div></body></html>"


@pytest.fixture
def env(tmp_path: Path) -> Iterator[tuple[Store, Capturer, Scan, int]]:
    store = Store(tmp_path)
    store.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS])
    conn = store.writer
    conn.execute(
        "INSERT INTO source (kind, path, store_record_key, display_name) VALUES ('pst', 'a.pst', 'aa', 'a')"
    )
    cap = Capturer(conn, store.blobs)
    folder = cap.folder_id(1, "inbox", "받은 편지함")
    yield store, cap, Scan(id=1, source_id=1, full=False), folder
    store.close()


def _three_quoters(env: tuple[Store, Capturer, Scan, int]) -> list[int]:
    """같은 발송(최민재, 2026-08-18T23:25Z)을 세 사람이 각자 다른 모양으로 인용했다. 앞선 회신부터."""
    _, cap, scan, f = env
    return [
        put(
            cap,
            scan,
            f,
            mail(
                f"q-{shape}",
                subject=f"RE: {SUBJECT}",
                sender=who,
                to=[CHOI],
                minutes=minutes,
                html=_quote(f"{who[0]} 회신입니다.", shape=shape),
            ),
        )
        for shape, who, minutes in (
            ("table", PARK, 240_000),
            ("lines", KIM, 240_060),
            ("plain", LEE, 240_120),
        )
    ]


def _restored(store: Store) -> list[tuple[int, str, str, str]]:
    return [
        (int(r[0]), r[1], r[2], r[3])
        for r in store.writer.execute(
            "SELECT m.id, m.sent_at, m.subject, b.new_body_md FROM mail m JOIN mail_body b ON b.mail_id=m.id"
            " WHERE m.is_restored=1 ORDER BY m.id"
        )
    ]


def _targets(store: Store, quoters: list[int]) -> set[int | None]:
    marks = ",".join("?" * len(quoters))
    return {
        r[0]
        for r in store.writer.execute(
            f"SELECT quoted_mail_id FROM body_block WHERE kind='quote' AND mail_id IN ({marks})",  # noqa: S608
            quoters,
        )
    }


def _norm(store: Store, ids: list[int]) -> Normalizer:
    n = Normalizer(store.writer, store.blobs, local_tz=KST)
    for i in ids:
        n.normalize(i)
    return n


def test_three_quote_shapes_of_one_send_restore_one_mail(env: tuple[Store, Capturer, Scan, int]) -> None:
    store = env[0]
    quoters = _three_quoters(env)
    _norm(store, quoters)
    restored = _restored(store)
    assert len(restored) == 1, restored
    assert _targets(store, quoters) == {restored[0][0]}
    assert restored[0][1] == "2026-08-18T23:25:00Z"


@pytest.mark.parametrize("order", list(permutations(range(3))), ids=lambda o: "".join(map(str, o)))
def test_restoration_does_not_depend_on_processing_order(
    env: tuple[Store, Capturer, Scan, int], order: tuple[int, ...]
) -> None:
    store = env[0]
    quoters = _three_quoters(env)
    _norm(store, [quoters[i] for i in order])
    restored = _restored(store)
    assert len(restored) == 1
    assert _targets(store, quoters) == {restored[0][0]}
    # 대표 본문은 가장 먼저 인용한 메일(표 서명 모양)의 것이다
    _, sent, subject, body = restored[0]
    assert (sent, subject) == ("2026-08-18T23:25:00Z", SUBJECT)
    assert "| ▶ | 최민재 책임연구원 |" in body
    # 같은 자료를 다시 읽어도 대표가 바뀌지 않는다
    _norm(store, [quoters[i] for i in reversed(order)])
    assert _restored(store) == restored


def test_existing_duplicate_restorations_collapse_on_renormalization(
    env: tuple[Store, Capturer, Scan, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 판 29까지는 인용 원문으로 키를 만들어 같은 발송이 복원 메일 셋이 됐다(v1.4.0 측정 DB)
    store = env[0]
    quoters = _three_quoters(env)
    monkeypatch.setattr(Normalizer, "_same_send_restorations", lambda *a, **k: [])
    _norm(store, quoters)
    before = [r[0] for r in _restored(store)]
    assert len(before) == 3
    monkeypatch.undo()
    _norm(store, [quoters[2], quoters[0], quoters[1]])
    restored = _restored(store)
    assert [r[0] for r in restored] == [min(before)]  # 근거가 같으면 작은 ID가 대표
    assert _targets(store, quoters) == {min(before)}


@pytest.mark.parametrize(
    ("date", "lines"),
    [
        ("2026년 8월 19일 수요일 오전 8:26", LINES),  # 1분 뒤 다른 발송
        ("2026년 8월 19일 수요일 오전 8:25", [*LINES[:1], "각 커넥터 번호는 다음 주에 다시 보내겠습니다."]),
    ],
    ids=["other-time", "other-body"],
)
def test_other_send_with_same_sender_and_subject_stays_separate(
    env: tuple[Store, Capturer, Scan, int], date: str, lines: list[str]
) -> None:
    store, cap, scan, f = env
    first = put(
        cap,
        scan,
        f,
        mail(
            "a",
            subject=f"RE: {SUBJECT}",
            sender=PARK,
            to=[CHOI],
            minutes=240_000,
            html=_quote("1", shape="table"),
        ),
    )
    second = put(
        cap,
        scan,
        f,
        mail(
            "b",
            subject=f"RE: {SUBJECT}",
            sender=KIM,
            to=[CHOI],
            minutes=240_060,
            html=_quote("2", shape="lines", date=date, lines=lines),
        ),
    )
    _norm(store, [first, second])
    assert len(_restored(store)) == 2
    assert len(_targets(store, [first, second])) == 2


def test_other_sender_at_same_time_stays_separate(env: tuple[Store, Capturer, Scan, int]) -> None:
    store, cap, scan, f = env
    first = put(
        cap,
        scan,
        f,
        mail(
            "a",
            subject=f"RE: {SUBJECT}",
            sender=PARK,
            to=[CHOI],
            minutes=240_000,
            html=_quote("1", shape="table"),
        ),
    )
    second = put(
        cap,
        scan,
        f,
        mail(
            "b",
            subject=f"RE: {SUBJECT}",
            sender=KIM,
            to=[CHOI],
            minutes=240_060,
            html=_quote("2", shape="plain", sender=("최민수", "minsu@example.test")),
        ),
    )
    _norm(store, [first, second])
    assert len(_restored(store)) == 2


def test_merge_alias_of_one_shape_serves_the_other_shapes(env: tuple[Store, Capturer, Scan, int]) -> None:
    # 스레드 합치기가 한 모양의 복원본을 원본으로 바꿨다. 다른 모양의 인용도 그 원본을 가리킨다.
    store, cap, scan, f = env
    quoters = _three_quoters(env)
    keeper = put(
        cap,
        scan,
        f,
        mail("keep", subject="대표 메일", sender=CHOI, to=[PARK], minutes=10, html="<p>대표</p>"),
    )
    n = _norm(store, [keeper, quoters[0]])
    ((rid, *_),) = _restored(store)
    conn = store.writer
    conn.execute(
        "INSERT INTO thread_merge (id, source_id, representative_id, state, basis, changed_at)"
        " VALUES (1, 900, 901, 'approved', 'same_send', '2026-08-20T00:00:00Z')"
    )
    from mailmgr.features.ingestion.merge import _archive

    _archive(conn, 1, rid, keeper, n._replace_restored)
    assert _restored(store) == []
    _norm(store, quoters[1:])
    assert _restored(store) == []
    assert _targets(store, quoters) == {keeper}


@pytest.mark.parametrize("named_first", [True, False], ids=["name-first", "address-first"])
def test_address_from_any_quote_fills_the_representative(
    env: tuple[Store, Capturer, Scan, int], named_first: bool
) -> None:
    store, cap, scan, f = env
    named = put(
        cap,
        scan,
        f,
        mail(
            "named",
            subject=f"RE: {SUBJECT}",
            sender=PARK,
            to=[CHOI],
            minutes=240_000,
            html=_quote("1", shape="plain", sender=(CHOI[0], "")),
        ),
    )
    addressed = put(
        cap,
        scan,
        f,
        mail(
            "addr",
            subject=f"RE: {SUBJECT}",
            sender=KIM,
            to=[CHOI],
            minutes=240_060,
            html=_quote("2", shape="plain"),
        ),
    )
    _norm(store, [named, addressed] if named_first else [addressed, named])
    rows = store.writer.execute("SELECT sender_name, sender_address FROM mail WHERE is_restored=1").fetchall()
    assert [tuple(r) for r in rows] == [CHOI]
