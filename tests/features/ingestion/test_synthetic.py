"""합성 메일로 사본 통합·스레드·인용 규칙을 시험한다(수집 설계 문서 "검증 기준")."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta, timezone
from pathlib import Path

import pytest

from mailmgr.core.jobs import BatchContext, JobRunner, JobState
from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.ingestion.capture import Capturer, Scan
from mailmgr.features.ingestion.domain.props import PR_ATTACH_CONTENT_ID, PR_BODY, PR_HTML, AttachmentBag
from mailmgr.features.ingestion.normalize import NORMALIZE, NORMALIZER_VERSION, NormalizeJob, Normalizer
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS

from .synth import ci_child, ci_root, embedded_attachment, html_reply, mail, put, u

KST = timezone(timedelta(hours=9))
PARK = ("박지훈", "park@example.test")
KIM = ("김도윤", "kim@example.test")
LEE = ("이수연", "lee@example.test")


@pytest.fixture
def env(tmp_path: Path) -> Iterator[tuple[Store, Capturer, Scan, int]]:
    store = Store(tmp_path)
    store.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS])
    conn = store.writer
    conn.execute(
        "INSERT INTO source (kind, path, store_record_key, display_name) VALUES ('pst', 'a.pst', 'aa', 'a')"
    )
    conn.execute(
        "INSERT INTO source (kind, path, store_record_key, display_name) VALUES ('pst', 'b.pst', 'bb', 'b')"
    )
    cap = Capturer(conn, store.blobs)
    folder = cap.folder_id(1, "inbox", "받은 편지함")
    yield store, cap, Scan(id=1, source_id=1, full=False), folder
    store.close()


def _norm(store: Store, *ids: int) -> Normalizer:
    n = Normalizer(store.writer, store.blobs, local_tz=KST)
    for i in ids:
        n.normalize(i)
    return n


def _thread(store: Store, mail_id: int) -> tuple[int, int | None, str]:
    r = store.writer.execute(
        "SELECT thread_id, parent_mail_id, link_basis FROM thread_member WHERE mail_id = ?", (mail_id,)
    ).fetchone()
    return int(r[0]), r[1], r[2]


def test_normalization_keeps_signature_images_in_raw_body_and_marks_their_use(env) -> None:
    store, cap, scan, folder = env
    own = store.blobs.put(b"own signature logo")
    quoted = store.blobs.put(b"quoted signature logo")
    mixed = store.blobs.put(b"content diagram and signature logo")
    html = html_reply(
        '자료를 확인해 주세요.<img src="cid:mixed"><br>가상인 드림<br>'
        '<img src="cid:own"><img src="cid:mixed">',
        [
            (
                PARK[0],
                PARK[1],
                "2026년 3월 2일 오전 9:06",
                '예시 제목\n자료 원본입니다.\n다른이 드림\n<img src="cid:quoted">',
            )
        ],
    )
    mid = put(
        cap,
        scan,
        folder,
        mail(
            "signature-images",
            subject="예시 제목",
            sender=KIM,
            to=[PARK],
            minutes=45,
            html=html,
            attachments=[
                AttachmentBag({PR_ATTACH_CONTENT_ID: u(cid)}, blob_hash=digest)
                for cid, digest in (("own", own), ("quoted", quoted), ("mixed", mixed))
            ],
        ),
    )
    conn = store.writer
    for _ in range(2):
        with store.batch():
            _norm(store, mid)
        assert {
            r[0] for r in conn.execute("SELECT blob_hash FROM signature_image WHERE mail_id=?", (mid,))
        } == {own, quoted}
        assert [
            r[0]
            for r in conn.execute("SELECT blob_hash FROM body_image WHERE mail_id=? ORDER BY seq", (mid,))
        ] == [mixed, own, mixed, quoted]


def _signoff_mail(cap, scan, folder, key, sender, minutes, text, cids, html_body=None) -> int:
    images = "".join(f'<img src="cid:{cid}">' for cid in cids)
    html = html_body or f"<html><body><p>{text}</p><p>감사합니다.</p><p>{images}</p></body></html>"
    return put(
        cap,
        scan,
        folder,
        mail(
            key,
            subject=key,
            sender=sender,
            to=[LEE],
            minutes=minutes,
            html=html,
            attachments=[
                AttachmentBag({PR_ATTACH_CONTENT_ID: u(cid)}, blob_hash=d) for cid, d in cids.items()
            ],
        ),
    )


def test_image_after_closing_in_different_mails_of_one_sender_is_signature_image(env) -> None:
    """글자 서명 없이 맺음말 뒤에 배너 그림만 두는 그림 서명(같은 사람, 서로 다른 글에서 반복)."""
    store, cap, scan, folder = env
    banner = store.blobs.put(b"large banner signature")
    chart = store.blobs.put(b"content chart")
    first = _signoff_mail(
        cap,
        scan,
        folder,
        "banner-1",
        KIM,
        10,
        "시료 접수를 확인했습니다. 접수번호는 따로 안내드립니다.",
        {"banner": banner},
    )
    resend = _signoff_mail(
        cap,
        scan,
        folder,
        "chart-1",
        PARK,
        20,
        "이번 주 측정 결과 그래프를 아래에 붙입니다.",
        {"chart": chart},
    )
    resend_again = _signoff_mail(
        cap,
        scan,
        folder,
        "chart-2",
        PARK,
        30,
        "[재송부] 이번 주 측정 결과 그래프를 아래에 붙입니다.",
        {"chart": chart},
    )
    second = _signoff_mail(
        cap,
        scan,
        folder,
        "banner-2",
        KIM,
        40,
        "성적서가 발급되었습니다. 원본은 우편으로 보내드립니다.",
        {"banner": banner},
    )
    quoting = put(
        cap,
        scan,
        folder,
        mail(
            "banner-quote",
            subject="RE: banner-1",
            sender=LEE,
            to=[KIM],
            minutes=50,
            html=html_reply(
                "확인했습니다.",
                [
                    (
                        KIM[0],
                        KIM[1],
                        "2026년 3월 2일 오전 9:10",
                        'banner-1\n시료 접수를 확인했습니다.\n<img src="cid:b">',
                    )
                ],
            ),
            attachments=[AttachmentBag({PR_ATTACH_CONTENT_ID: u("b")}, blob_hash=banner)],
        ),
    )
    conn = store.writer
    with store.batch():
        _norm(store, first, resend, resend_again, second, quoting)

    marked = {(r[0], r[1]) for r in conn.execute("SELECT mail_id, blob_hash FROM signature_image")}
    assert marked == {(first, banner), (second, banner), (quoting, banner)}


def test_plain_reply_turns_quoted_tab_table_into_markdown_table(env) -> None:
    """HTML 메일에 평문으로 회신하면 인용한 표가 탭 줄로 남는다(Outlook 평문 변환)."""
    store, cap, scan, folder = env
    bag = mail(
        "plain-tab-table",
        subject="RE: 볼륨 경고",
        sender=KIM,
        to=[PARK],
        minutes=30,
        html="",
    )
    del bag.props[PR_HTML]
    bag.props[PR_BODY] = u(
        "정리 마쳤습니다.\n\n"
        "-----Original Message-----\n"
        "From: 박지훈 <park@example.test>\n"
        "Sent: Monday, March 2, 2026 9:06 AM\n"
        "To: 김도윤 <kim@example.test>\n"
        "Subject: 볼륨 경고\n\n"
        "임계치를 넘은 볼륨입니다.\n"
        "항목\t내용\n"
        "장비명\tNAS-01\n"
        "사용량\t91%\n"
    )
    mid = put(cap, scan, folder, bag)
    with store.batch():
        _norm(store, mid)

    quoted = store.writer.execute(
        "SELECT text_md FROM body_block WHERE mail_id=? AND kind='quote'", (mid,)
    ).fetchone()[0]
    assert "| 항목 | 내용 |\n|---|---|\n| 장비명 | NAS-01 |\n| 사용량 | 91% |" in quoted


def test_late_original_merges_in_a_new_wave_and_can_be_undone(env) -> None:
    store, cap, scan, folder = env
    body = "내일 발송하는 시료 세트의 가공과 측정 일정을 확인해 주세요."
    title = "시료 측정 일정"
    reply = put(
        cap,
        scan,
        folder,
        mail(
            "merge-reply",
            subject=title,
            sender=KIM,
            to=[PARK],
            minutes=45,
            html=html_reply(
                "측정 일정을 확인했습니다.",
                [(PARK[0], PARK[1], "2026년 3월 2일 오전 9:06", f"{title}\n{body}")],
            ),
            ci=ci_root("merge-reply"),
        ),
    )
    conn = store.writer
    quote = "SELECT quoted_mail_id FROM body_block WHERE mail_id=? AND kind='quote'"
    runner = JobRunner(store, {NORMALIZE: NormalizeJob(store.blobs, local_tz=KST)})
    assert runner.run(runner.submit(NORMALIZE, {"wave_limit": 1})) == JobState.DONE
    restored = conn.execute(quote, (reply,)).fetchone()[0]
    assert restored is not None

    original = put(
        cap,
        scan,
        folder,
        mail(
            "merge-original",
            subject=title,
            sender=PARK,
            to=[KIM],
            minutes=0,
            html=f"<p>{body}</p>",
            ci=ci_root("merge-original"),
        ),
    )
    assert runner.run(runner.submit(NORMALIZE, {"wave_limit": 1})) == JobState.DONE
    assert _thread(store, original)[0] == _thread(store, reply)[0]
    assert conn.execute(quote, (reply,)).fetchone()[0] == original
    decision = conn.execute("SELECT id FROM thread_merge WHERE state='approved'").fetchone()[0]

    normalizer = Normalizer(conn, store.blobs, local_tz=KST)
    normalizer.decide_merge(decision, "undone")
    normalizer.reconcile_merges()
    assert _thread(store, original)[0] != _thread(store, reply)[0]
    assert conn.execute(quote, (reply,)).fetchone()[0] == restored


@pytest.mark.parametrize("action", ["approved", "rejected"])
def test_review_of_one_shared_restoration_is_persistent(env, action: str) -> None:
    store, cap, scan, folder = env
    title = "시료 일정 확인"
    text = "측정이 끝날 때까지 시험실에 보관할 시료 다섯 세트를 확인해 주세요."
    ids = [
        put(
            cap,
            scan,
            folder,
            mail(
                key,
                subject=title,
                sender=KIM,
                to=[PARK],
                minutes=30 + minute,
                html=html_reply(
                    "확인했습니다.",
                    [(PARK[0], PARK[1], f"2026년 3월 2일 오전 9:{minute:02d}", f"{title}\n{text}")],
                ),
                ci=ci_root(key),
            ),
        )
        for key, minute in (("decision-left", 0), ("decision-right", 4))
    ]
    normalizer = _norm(store, *ids)
    normalizer.reconcile_merges()
    conn = store.writer
    decision = conn.execute("SELECT id,state FROM thread_merge").fetchone()
    assert decision["state"] == "pending"

    normalizer.decide_merge(decision["id"], action)
    normalizer.reconcile_merges()
    assert conn.execute("SELECT state FROM thread_merge").fetchone()[0] == action
    assert (_thread(store, ids[0])[0] == _thread(store, ids[1])[0]) == (action == "approved")
    assert conn.execute("SELECT count(*) FROM mail WHERE is_restored=1").fetchone()[0] == (
        1 if action == "approved" else 2
    )


def test_old_normalization_is_rebuilt_without_new_capture_event(
    env: tuple[Store, Capturer, Scan, int],
) -> None:
    store, cap, scan, folder = env
    mid = put(
        cap,
        scan,
        folder,
        mail(
            "old",
            subject="재정규화",
            sender=PARK,
            to=[KIM],
            minutes=0,
            html="<p>내용</p><p>박지훈 드림<br>회사 PE팀</p>",
        ),
    )
    store.writer.commit()
    runner = JobRunner(store, {NORMALIZE: NormalizeJob(store.blobs, batch_size=1)})
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    with store.batch() as conn:
        conn.execute(
            "UPDATE mail_body SET new_body_md = 'old result', signature_md = '', normalizer_version = ?"
            " WHERE mail_id = ?",
            (NORMALIZER_VERSION - 1, mid),
        )
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    body, signature, version = store.writer.execute(
        "SELECT new_body_md, signature_md, normalizer_version FROM mail_body WHERE mail_id = ?", (mid,)
    ).fetchone()
    assert "내용" in body and "박지훈 드림" in body
    assert signature == "박지훈 드림\n회사 PE팀"
    assert version == NORMALIZER_VERSION


def test_signature_anchor_settings_apply_to_normalization(
    env: tuple[Store, Capturer, Scan, int],
) -> None:
    from mailmgr.app.assembly import MIGRATIONS, handlers
    from mailmgr.app.config import Settings

    store, cap, scan, folder = env
    store.migrate(MIGRATIONS)
    config = store.config
    config.config_dir.mkdir(parents=True, exist_ok=True)
    config.path("settings.yaml").write_text(
        "version: 1\ningestion:\n  signature_anchors:\n    - Example Electronics\n", encoding="utf-8"
    )
    mid = put(
        cap,
        scan,
        folder,
        mail(
            "custom-signature",
            subject="서명 규칙 시험",
            sender=PARK,
            to=[KIM],
            minutes=0,
            html="<p>내용입니다.</p><p>Example Electronics</p>",
        ),
    )
    store.writer.commit()

    settings = Settings(data_dir=store.data_dir, config_dir=config.config_dir)
    job = handlers(store, settings, None)[NORMALIZE]
    runner = JobRunner(store, {NORMALIZE: job})
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    body, signature = store.writer.execute(
        "SELECT new_body_md, signature_md FROM mail_body WHERE mail_id = ?", (mid,)
    ).fetchone()
    assert body.endswith("Example Electronics")
    assert signature == "Example Electronics"
    assert config.errors() == []


def test_signature_migration_preserves_existing_body(tmp_path: Path) -> None:
    store = Store(tmp_path / "old")
    try:
        store.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS[:2]])
        with store.batch() as conn:
            conn.execute("INSERT INTO mail (id, created_at) VALUES (1, '2026-11-08')")
            conn.execute("INSERT INTO mail_body VALUES (1, 'plain', '기존 본문', 1)")
        store.migrate(INGESTION_MIGRATIONS)
        assert tuple(
            store.writer.execute(
                "SELECT new_body_md, normalizer_version, signature_md FROM mail_body"
            ).fetchone()
        ) == ("기존 본문", 1, "")
    finally:
        store.close()


def test_same_subject_without_reply_relation_is_different_thread(
    env: tuple[Store, Capturer, Scan, int],
) -> None:
    store, cap, scan, f = env
    a = put(
        cap,
        scan,
        f,
        mail(
            "a", subject="주간 보고", sender=PARK, to=[KIM], minutes=0, html="<p>1주차</p>", ci=ci_root("a")
        ),
    )
    b = put(
        cap,
        scan,
        f,
        mail(
            "b",
            subject="주간 보고",
            sender=PARK,
            to=[KIM],
            minutes=60 * 24 * 7,
            html="<p>2주차</p>",
            ci=ci_root("b"),
        ),
    )
    _norm(store, a, b)
    assert _thread(store, a)[0] != _thread(store, b)[0]


def test_subject_change_stays_in_thread_and_late_parent_is_adopted(
    env: tuple[Store, Capturer, Scan, int],
) -> None:
    store, cap, scan, f = env
    root = ci_root("c")
    child = put(
        cap,
        scan,
        f,
        mail(
            "c2",
            subject="RE: 일정 변경(장소 확정)",
            sender=KIM,
            to=[PARK],
            minutes=30,
            html="<p>장소 확정</p>",
            ci=ci_child(root, 1),
            in_reply_to="c1",
        ),
    )
    _norm(store, child)  # 부모보다 자식이 먼저 들어옴
    parent = put(
        cap,
        scan,
        f,
        mail(
            "c1", subject="일정 변경", sender=PARK, to=[KIM], minutes=0, html="<p>일정 바꿉시다</p>", ci=root
        ),
    )
    _norm(store, parent)
    t_child, p_child, basis = _thread(store, child)
    assert (p_child, basis) == (parent, "conversation_index")
    assert _thread(store, parent)[0] == t_child
    assert _thread(store, parent)[1] is None
    assert store.writer.execute("SELECT COUNT(*) FROM thread").fetchone()[0] == 1


def test_in_reply_to_without_conversation_index(env: tuple[Store, Capturer, Scan, int]) -> None:
    store, cap, scan, f = env
    a = put(cap, scan, f, mail("x1", subject="질문", sender=LEE, to=[PARK], minutes=0, html="<p>질문</p>"))
    b = put(
        cap,
        scan,
        f,
        mail("x2", subject="Re: 질문", sender=PARK, to=[LEE], minutes=5, html="<p>답</p>", in_reply_to="x1"),
    )
    _norm(store, b, a)
    assert _thread(store, b)[1:] == (a, "in_reply_to")


def _forward_chain(env: tuple[Store, Capturer, Scan, int], *, same_key: bool) -> tuple[int, int, int]:
    """설계 검토 → 새 사람(이수연)에게 전달 → 그 전달의 회신. 같은 키이거나 새 대화 키(회신 헤더만 이어짐)."""
    _store, cap, scan, f = env
    root = ci_root("d")
    fw_ci = ci_child(root, 1) if same_key else ci_root("d-fw")
    a = put(
        cap,
        scan,
        f,
        mail("d1", subject="설계 검토", sender=KIM, to=[PARK], minutes=0, html="<p>검토</p>", ci=root),
    )
    fw = put(
        cap,
        scan,
        f,
        mail(
            "d2",
            subject="FW: 설계 검토",
            sender=PARK,
            to=[LEE],
            minutes=10,
            html="<p>참고</p>",
            ci=fw_ci,
            in_reply_to="d1",
        ),
    )
    re_fw = put(
        cap,
        scan,
        f,
        mail(
            "d3",
            subject="RE: FW: 설계 검토",
            sender=LEE,
            to=[PARK],
            minutes=20,
            html="<p>확인</p>",
            ci=ci_child(fw_ci, 2),
            in_reply_to="d2",
        ),
    )
    return a, fw, re_fw


def test_same_key_forward_and_its_reply_stay_in_one_thread(env: tuple[Store, Capturer, Scan, int]) -> None:
    # 설계 결정 1(2026-12-09): 같은 대화 키의 전달은 따로 분류하지 않고 메일 단위 부모로 방향만 남긴다
    store = env[0]
    a, fw, re_fw = _forward_chain(env, same_key=True)
    _norm(store, a, fw, re_fw).reconcile_merges()
    t_a, t_fw, t_re = (_thread(store, m)[0] for m in (a, fw, re_fw))
    assert t_a == t_fw == t_re
    assert (_thread(store, fw)[1], _thread(store, re_fw)[1]) == (a, fw)
    conn = store.writer
    assert conn.execute("SELECT COUNT(*) FROM thread").fetchone()[0] == 1
    assert tuple(
        conn.execute("SELECT derived_from_thread_id, derived_from_mail_id FROM thread").fetchone()
    ) == (None, None)
    assert {r[0] for r in conn.execute("SELECT thread_id FROM thread_origin")} == {t_a}
    assert (
        conn.execute("SELECT COUNT(*) FROM thread_origin WHERE derived_from_mail_id IS NOT NULL").fetchone()[
            0
        ]
        == 0
    )
    assert conn.execute("SELECT COUNT(*) FROM thread_merge").fetchone()[0] == 0


def test_forward_with_a_new_conversation_key_starts_derived_thread(
    env: tuple[Store, Capturer, Scan, int],
) -> None:
    store = env[0]
    a, fw, re_fw = _forward_chain(env, same_key=False)
    _norm(store, a, fw, re_fw).reconcile_merges()
    t_a, t_fw, t_re = (_thread(store, m)[0] for m in (a, fw, re_fw))
    assert t_fw != t_a and t_re == t_fw
    row = store.writer.execute(
        "SELECT derived_from_thread_id, derived_from_mail_id FROM thread WHERE id = ?", (t_fw,)
    ).fetchone()
    assert tuple(row) == (t_a, a)
    assert _thread(store, fw)[1] == a
    # 다른 키의 전달은 자동 병합 근거가 아니다
    assert store.writer.execute("SELECT COUNT(*) FROM thread_merge").fetchone()[0] == 0


def test_renormalizing_old_same_key_derivation_restores_one_thread(
    env: tuple[Store, Capturer, Scan, int],
) -> None:
    store = env[0]
    a, fw, re_fw = _forward_chain(env, same_key=True)
    _norm(store, a, fw, re_fw)
    conn = store.writer
    t_a = _thread(store, a)[0]
    # 예전 판의 결과를 만든다: 같은 키 전달이 파생 스레드로 갈리고(원래 분류) 관리 스레드로 묶여 있었다
    derived = int(conn.execute("INSERT INTO thread (conversation_key) VALUES (NULL)").lastrowid or 0)
    conn.execute(
        "UPDATE thread SET conversation_key=(SELECT conversation_key FROM thread WHERE id=?),"
        " derived_from_thread_id=?, derived_from_mail_id=? WHERE id=?",
        (t_a, t_a, a, derived),
    )
    conn.execute(
        "UPDATE thread_origin SET thread_id=?, derived_from_mail_id=? WHERE mail_id IN (?,?)",
        (derived, a, fw, re_fw),
    )
    conn.execute(
        "INSERT INTO thread_merge (source_id, representative_id, state, basis, changed_at)"
        " VALUES (?, ?, 'approved', 'derived', '2026-12-01T00:00:00Z')",
        (derived, t_a),
    )
    other = int(conn.execute("INSERT INTO thread (conversation_key) VALUES (NULL)").lastrowid or 0)
    conn.execute(
        "INSERT INTO thread_merge (source_id, representative_id, state, basis, changed_at)"
        " VALUES (?, ?, 'pending', 'quotes', '2026-12-01T00:00:00Z')",
        (other, derived),
    )
    normalizer = Normalizer(conn, store.blobs, local_tz=KST)
    normalizer.reconcile_merges()  # 재정규화 전: 예전 분류가 남아 있는 동안은 기록대로 한 관리 스레드
    assert {_thread(store, m)[0] for m in (a, fw, re_fw)} == {t_a}
    assert conn.execute("SELECT COUNT(*) FROM thread_merge WHERE basis='derived'").fetchone()[0] == 1

    for mid in (a, fw, re_fw):
        normalizer.normalize(mid)
    normalizer.reconcile_merges()
    assert {_thread(store, m)[0] for m in (a, fw, re_fw)} == {t_a}
    assert (_thread(store, fw)[1], _thread(store, re_fw)[1]) == (a, fw)
    assert {r[0] for r in conn.execute("SELECT thread_id FROM thread_origin")} == {t_a}
    assert (
        conn.execute("SELECT COUNT(*) FROM thread_origin WHERE derived_from_mail_id IS NOT NULL").fetchone()[
            0
        ]
        == 0
    )
    assert conn.execute("SELECT COUNT(*) FROM thread_merge WHERE basis='derived'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM thread WHERE id=?", (derived,)).fetchone()[0] == 0
    assert (
        conn.execute("SELECT representative_id FROM thread_merge WHERE source_id=?", (other,)).fetchone()[0]
        == t_a
    )
    assert conn.execute("SELECT COUNT(*) FROM mail WHERE id IN (?,?,?)", (a, fw, re_fw)).fetchone()[0] == 3


def test_interleaved_answer_moves_to_new_body(env: tuple[Store, Capturer, Scan, int]) -> None:
    store, cap, scan, f = env
    root = ci_root("e")
    orig = put(
        cap,
        scan,
        f,
        mail(
            "e1",
            subject="확인 요청",
            sender=PARK,
            to=[KIM],
            minutes=0,
            ci=root,
            html="<p>1. 데드타임 설정 확인</p><p>2. 예약 가능 여부</p>",
        ),
    )
    # 2026-03-02 00:00 UTC = 한국 시각 오전 9:00
    reply_html = html_reply(
        "아래에 답했습니다.",
        [
            (
                "박지훈",
                "park@example.test",
                "2026년 3월 2일 월요일 오전 9:00",
                "확인 요청\n1. 데드타임 설정 확인\n→ v2.3.1 기준입니다.\n2. 예약 가능 여부\n→ 3월 10일 "
                "가능합니다.",
            ),
        ],
    )
    reply = put(
        cap,
        scan,
        f,
        mail(
            "e2",
            subject="RE: 확인 요청",
            sender=KIM,
            to=[PARK],
            minutes=30,
            ci=ci_child(root, 1),
            html=reply_html,
        ),
    )
    _norm(store, orig, reply)
    body = store.writer.execute("SELECT new_body_md FROM mail_body WHERE mail_id = ?", (reply,)).fetchone()[0]
    assert "v2.3.1 기준입니다" in body and "3월 10일 가능합니다" in body
    quote = store.writer.execute(
        "SELECT text_md, quoted_mail_id FROM body_block WHERE mail_id = ? AND kind = 'quote'", (reply,)
    ).fetchone()
    assert quote[1] == orig
    assert "v2.3.1" not in quote[0] and "데드타임 설정 확인" in quote[0]


def test_restored_mail_is_shared_and_replaced_by_late_original(
    env: tuple[Store, Capturer, Scan, int],
) -> None:
    store, cap, scan, f = env
    quoted = ("이수연", "lee@example.test", "2026년 3월 2일 월요일 오전 8:00", "원 공지\n공지 내용입니다.")
    r1 = put(
        cap,
        scan,
        f,
        mail(
            "r1",
            subject="RE: 원 공지",
            sender=PARK,
            to=[LEE],
            minutes=60,
            html=html_reply("첫 회신", [quoted]),
        ),
    )
    r2 = put(
        cap,
        scan,
        f,
        mail(
            "r2",
            subject="RE: 원 공지",
            sender=KIM,
            to=[LEE],
            minutes=90,
            html=html_reply("둘째 회신", [quoted]),
        ),
    )
    _norm(store, r1, r2)
    restored = store.writer.execute("SELECT id FROM mail WHERE is_restored = 1").fetchall()
    assert len(restored) == 1  # 같은 인용은 복원된 메일 하나
    rid = int(restored[0][0])
    assert (
        store.writer.execute("SELECT COUNT(*) FROM body_block WHERE quoted_mail_id = ?", (rid,)).fetchone()[0]
        == 2
    )
    # 원본이 나중에 들어오면 복원된 메일을 대신한다(2026-03-01 23:00 UTC = 한국 3/2 08:00)
    orig = put(
        cap,
        scan,
        f,
        mail(
            "r0", subject="원 공지", sender=LEE, to=[PARK, KIM], minutes=-60, html="<p>공지 내용입니다.</p>"
        ),
    )
    _norm(store, orig)
    assert store.writer.execute("SELECT COUNT(*) FROM mail WHERE is_restored = 1").fetchone()[0] == 0
    assert (
        store.writer.execute("SELECT COUNT(*) FROM body_block WHERE quoted_mail_id = ?", (orig,)).fetchone()[
            0
        ]
        == 2
    )


def test_copies_merge_move_and_removal(env: tuple[Store, Capturer, Scan, int]) -> None:
    store, cap, _, f = env
    bag = mail("m1", subject="사본", sender=PARK, to=[KIM], minutes=0, html="<p>x</p>")
    full1 = Scan(id=10, source_id=1, full=True)
    a = put(cap, full1, f, bag, copy_key="nid-1")
    cap.finish_scan(full1, [f])
    # 다른 원천(PST)의 같은 메일: 메일 하나, 사본 둘
    fb = cap.folder_id(2, "inbox", "받은 편지함")
    b = put(cap, Scan(id=11, source_id=2, full=True), fb, bag, copy_key="nid-9")
    assert a == b
    # 같은 원천 안에서 폴더 이동: 사본 키가 바뀌어도 사본은 그대로 하나, 폴더만 바뀐다
    archive = cap.folder_id(1, "archive", "보관")
    full2 = Scan(id=12, source_id=1, full=True)
    put(cap, full2, archive, bag, copy_key="nid-2")
    cap.finish_scan(full2, [f, archive])
    rows = store.writer.execute(
        "SELECT source_id, folder_id, copy_key, status FROM mail_copy ORDER BY source_id"
    ).fetchall()
    assert [tuple(r) for r in rows] == [(1, archive, "nid-2", "present"), (2, fb, "nid-9", "present")]
    # 메일함에서 지움: 사본 상태만 바뀌고 메일은 남는다
    full3 = Scan(id=13, source_id=1, full=True)
    cap.finish_scan(full3, [f, archive])
    assert (
        store.writer.execute("SELECT status FROM mail_copy WHERE source_id = 1").fetchone()[0]
        == "removed_from_mailbox"
    )
    assert store.writer.execute("SELECT COUNT(*) FROM mail").fetchone()[0] == 1


def test_simultaneous_folder_and_source_copies_preserve_every_location(
    env: tuple[Store, Capturer, Scan, int],
) -> None:
    """수집 수용 기준: 여러 폴더·수집 경로에 동시에 있는 사본은 메일 하나와 모든 위치로 남는다."""
    store, cap, _, inbox = env
    store.writer.execute("UPDATE source SET kind='outlook' WHERE id=2")
    archive = cap.folder_id(1, "archive", "보관")
    outlook = cap.folder_id(2, "outlook-inbox", "Outlook/받은 편지함")
    bag = mail("shared", subject="동시 사본", sender=PARK, to=[KIM], minutes=0, html="<p>공유 자료</p>")
    locations = [(1, inbox, "pst-inbox"), (1, archive, "pst-archive"), (2, outlook, "com-inbox")]
    mids = set()
    for scan_id, order in ((20, locations), (21, list(reversed(locations)))):
        for source_id, folder_id, key in order:
            mids.add(put(cap, Scan(id=scan_id, source_id=source_id, full=True), folder_id, bag, copy_key=key))
        for source_id, folders in ((1, [inbox, archive]), (2, [outlook])):
            cap.finish_scan(Scan(id=scan_id, source_id=source_id, full=True), folders)
        rows = store.writer.execute(
            "SELECT source_id,folder_id,copy_key,status FROM mail_copy ORDER BY source_id,folder_id"
        ).fetchall()
        assert [tuple(row) for row in rows] == [(*location, "present") for location in locations]
        assert store.writer.execute("SELECT COUNT(*) FROM mail").fetchone()[0] == 1
        assert store.writer.execute("SELECT COUNT(*) FROM raw_object").fetchone()[0] == 1
    assert len(mids) == 1


def test_purged_mail_is_not_captured_again(env: tuple[Store, Capturer, Scan, int]) -> None:
    store, cap, scan, f = env
    bag = mail("p1", subject="지운 메일", sender=PARK, to=[KIM], minutes=0, html="<p>x</p>")
    store.writer.execute(
        "INSERT INTO purge_tombstone (search_key, purged_at) VALUES (?, '2026-01-01T00:00:00Z')",
        (bag.raw(0x300B).hex(),),  # type: ignore[union-attr]
    )
    from mailmgr.features.ingestion.capture import Captured, Outcome, copy_ref_from_bag

    outcome, _ = cap.capture(scan, f, copy_ref_from_bag(bag, "k"), lambda: Captured("pst_props", bag, {}))
    assert outcome == Outcome.SKIPPED
    assert store.writer.execute("SELECT COUNT(*) FROM mail").fetchone()[0] == 0


def test_embedded_message_becomes_mail(env: tuple[Store, Capturer, Scan, int]) -> None:
    store, cap, scan, f = env
    inner = mail(
        "in1", subject="원래 메일", sender=LEE, to=[PARK], minutes=-100, html="<p>첨부된 메일 본문</p>"
    )
    outer = put(
        cap,
        scan,
        f,
        mail(
            "out1",
            subject="FW: 원래 메일(첨부)",
            sender=PARK,
            to=[KIM],
            minutes=0,
            html="<p>첨부 확인</p>",
            attachments=[embedded_attachment(inner)],
        ),
    )
    child = store.writer.execute(
        "SELECT id FROM mail WHERE embedded_in_attachment_id IS NOT NULL"
    ).fetchone()[0]
    _norm(store, outer, child)
    assert store.writer.execute("SELECT new_body_md FROM mail_body WHERE mail_id = ?", (child,)).fetchone()[
        0
    ] == ("첨부된 메일 본문")
    assert store.writer.execute("SELECT method FROM attachment WHERE mail_id = ?", (outer,)).fetchone()[
        0
    ] == ("embedded_msg")


def test_broken_mail_is_isolated(env: tuple[Store, Capturer, Scan, int]) -> None:
    store, cap, scan, f = env
    from mailmgr.features.ingestion.capture import Captured, copy_ref_from_bag

    good = mail("g1", subject="정상", sender=PARK, to=[KIM], minutes=0, html="<p>ok</p>")
    bad = mail("b1", subject="손상", sender=PARK, to=[KIM], minutes=1, html="<p>x</p>")

    def broken() -> Captured:
        raise OSError("손상된 메시지 블록")

    store.writer.execute(
        "INSERT INTO job (kind, params, state, created_at) VALUES ('t', '{}', 'running', 'x')"
    )
    ctx = BatchContext(store.writer, 1, {})
    ctx.isolate("capture", "bad", lambda: cap.capture(scan, f, copy_ref_from_bag(bad, "kb"), broken))
    ctx.isolate("capture", "good", lambda: put(cap, scan, f, good))
    assert store.writer.execute("SELECT COUNT(*) FROM mail").fetchone()[0] == 1
    assert store.writer.execute("SELECT item_ref FROM job_failure").fetchone()[0] == "bad"


# ── 일반화 8단계(v1.3.2 2묶음, 2026-12-06) ───────────────────────────────────
_FOOTER = (
    "<p>예시모빌리티㈜ 경기도 가상시 예시로 77 예시모빌리티 R&amp;D센터 연구동 3층</p>"
    "<p>대표전화 031-000-0000 팩스 031-000-0001 www.example.test</p>"
)


def test_body_similarity_fallback_skips_mails_of_another_sender(
    env: tuple[Store, Capturer, Scan, int],
) -> None:
    # 머리에서 보낸 사람을 읽은 인용은 서명 글이 비슷해도 다른 사람의 메일에 잇지 않는다(8a, V12-P01-M02)
    store, cap, scan, f = env
    root = ci_root("8a")
    orig = put(
        cap,
        scan,
        f,
        mail(
            "a1",
            subject="FW: 압입 사양",
            sender=PARK,
            to=[LEE],
            minutes=0,
            ci=root,
            html=f"<p>참고용으로 전달드립니다.</p>{_FOOTER}",
        ),
    )
    reply_html = (
        "<html><body><p>확인했습니다.</p>"
        '<div style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0cm 0cm 0cm">'
        "<p><b>보낸 사람:</b> 김도윤 &lt;kim@example.test&gt;<br><b>보낸 날짜:</b> 2026년 2월 27일 금요일 "
        "오후 4:50<br><b>받는 사람:</b> 박지훈 &lt;park@example.test&gt;<br><b>제목:</b> 압입 사양</p></div>"
        f"<p>참고용으로 공유드립니다.</p>{_FOOTER}</body></html>"
    )
    reply = put(
        cap,
        scan,
        f,
        mail(
            "a2",
            subject="RE: FW: 압입 사양",
            sender=LEE,
            to=[PARK],
            minutes=60,
            ci=ci_child(root, 1),
            html=reply_html,
        ),
    )
    _norm(store, orig, reply)
    body = store.writer.execute("SELECT new_body_md FROM mail_body WHERE mail_id = ?", (reply,)).fetchone()[0]
    assert "공유드립니다" not in body
    quoted = store.writer.execute(
        "SELECT m.sender_name, m.is_restored FROM body_block b JOIN mail m ON m.id = b.quoted_mail_id"
        " WHERE b.mail_id = ? AND b.kind = 'quote'",
        (reply,),
    ).fetchone()
    assert tuple(quoted) == ("김도윤", 1)


def test_signature_rows_of_a_quote_are_not_interleaved_answers(
    env: tuple[Store, Capturer, Scan, int],
) -> None:
    # 원본은 글 서명, 인용 사본은 주소 행이 더 있는 표 서명이다(8b, V12-K07-M03)
    store, cap, scan, f = env
    root = ci_root("8b")
    orig = put(
        cap,
        scan,
        f,
        mail(
            "b1",
            subject="시험 의뢰",
            sender=PARK,
            to=[KIM],
            minutes=0,
            ci=root,
            html=(
                "<p>열충격 시험을 의뢰드립니다. 시료는 따로 보내겠습니다.</p><p>감사합니다.</p>"
                "<p><b>박지훈 책임연구원</b></p><p>예시모빌리티㈜ | 설계팀</p><p>park@example.test</p>"
            ),
        ),
    )
    reply_html = (
        "<html><body><p>접수번호도 확인했습니다. 잘 부탁드립니다.</p><p>박지훈 드림</p>"
        '<div style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0cm 0cm 0cm">'
        "<p><b>보낸 사람:</b> 박지훈 &lt;park@example.test&gt;<br><b>보낸 날짜:</b> 2026년 3월 2일 월요일 "
        "오전 9:00<br><b>받는 사람:</b> 김도윤 &lt;kim@example.test&gt;<br><b>제목:</b> 시험 의뢰</p></div>"
        "<p>열충격 시험을 의뢰드립니다. 시료는 따로 보내겠습니다.</p><p>감사합니다.</p>"
        "<table><tr><td>박지훈 책임연구원</td></tr><tr><td>예시모빌리티㈜ | 설계팀</td></tr>"
        "<tr><td>park@example.test</td></tr>"
        "<tr><td>경기도 가상시 예시로 77 예시모빌리티 R&amp;D센터</td></tr>"
        "</table></body></html>"
    )
    reply = put(
        cap,
        scan,
        f,
        mail(
            "b2",
            subject="RE: 시험 의뢰",
            sender=PARK,
            to=[KIM],
            minutes=60,
            ci=ci_child(root, 1),
            html=reply_html,
        ),
    )
    _norm(store, orig, reply)
    body = store.writer.execute("SELECT new_body_md FROM mail_body WHERE mail_id = ?", (reply,)).fetchone()[0]
    assert "경기도 가상시" not in body
    quote = store.writer.execute(
        "SELECT text_md, quoted_mail_id FROM body_block WHERE mail_id = ? AND kind = 'quote'", (reply,)
    ).fetchone()
    assert quote[1] == orig and "경기도 가상시" in quote[0]


# ── 인용한 사람의 시간대 후보(quoter_tz, 2026-12-06 사용자 결정) ─────────────────────────
MARTIN = ("Martin Vogel", "martin@example.test")
_SCHEDULE = "열충격 시험 일정을 3월 9일로 확정했습니다. 시료는 다음 주에 보내겠습니다."


def _with_date(bag, date: str):  # type: ignore[no-untyped-def]
    from mailmgr.features.ingestion.domain.props import PR_TRANSPORT_HEADERS, Prop

    bag.props[PR_TRANSPORT_HEADERS] = Prop(
        0x001F, f"Received: from relay\r\nDate: {date}\r\n".encode("utf-16-le")
    )
    return bag


def _schedule_original(cap: Capturer, scan: Scan, f: int, root: str) -> int:
    # 2026-03-02 01:00Z(한국 10:00, 중부 유럽 02:00)에 보낸 원본
    return put(
        cap,
        scan,
        f,
        mail(
            "q0",
            subject="시험 일정",
            sender=PARK,
            to=[MARTIN],
            minutes=60,
            ci=root,
            html=f"<p>{_SCHEDULE}</p>",
        ),
    )


def _quoted(store: Store, mail_id: int) -> list[tuple[int | None, int]]:
    rows = store.writer.execute(
        "SELECT b.quoted_mail_id, m.is_restored FROM body_block b LEFT JOIN mail m ON m.id = b.quoted_mail_id"
        " WHERE b.mail_id = ? AND b.kind = 'quote' ORDER BY b.seq",
        (mail_id,),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


@pytest.mark.parametrize(
    ("date", "body", "linked"),
    [
        ("Mon, 2 Mar 2026 18:00:00 +0100", _SCHEDULE, True),
        (None, _SCHEDULE, False),  # 시간대 근거가 없으면 임의 시간대를 시도하지 않는다
        ("Mon, 2 Mar 2026 18:00:00 +0100", "전혀 다른 내용의 글입니다. 회의실 예약을 바꿨습니다.", False),
        # 원본의 한 문장만 옮긴 발췌: 전체 유사도는 낮지만 인용 글이 원본 안에 그대로 있다(v1.4.0 QO-0105)
        ("Mon, 2 Mar 2026 18:00:00 +0100", "시료는 다음 주에 보내겠습니다.", True),
    ],
    ids=["quoter-offset-known", "no-evidence", "body-differs", "excerpt"],
)
def test_quote_header_in_quoters_time_zone_links_by_quoter_offset(
    env: tuple[Store, Capturer, Scan, int], date: str | None, body: str, linked: bool
) -> None:
    # 머리 시각은 인용한 사람(Martin, 메일 보낸 사람) 프로그램의 시간대(+01:00)로 적혔고 시간대 표시가 없다.
    # 회신에 대화 키가 없어(다른 회사 메일 프로그램) 같은 대화 키의 본문 유사도로는 찾지 못한다.
    store, cap, scan, f = env
    root = ci_root("qtz")
    orig = _schedule_original(cap, scan, f, root)
    bag = mail(
        "q1",
        subject="RE: 시험 일정",
        sender=MARTIN,
        to=[PARK],
        minutes=1020,
        html=html_reply(
            "Thanks, noted.",
            [("박지훈", "park@example.test", "2026년 3월 2일 월요일 오전 2:00", f"시험 일정\n{body}")],
        ),
    )
    reply = put(cap, scan, f, _with_date(bag, date) if date else bag)
    _norm(store, orig, reply)
    quoted = _quoted(store, reply)
    assert len(quoted) == 1
    assert (quoted[0] == (orig, 0)) is linked
    if not linked:
        assert quoted[0][1] == 1  # 원본을 못 찾아 복원(시각은 머리 시각을 PC 시간대로)


def test_excerpt_containment_ignores_image_markers() -> None:
    from mailmgr.features.ingestion.domain.quotes import contained, similarity

    whole = "자료 두 개를 첨부합니다. 문서 교환은 검토 폴더를 써 주세요. 13일 사전 회의에 참석하겠습니다."
    excerpt = "문서 교환은 검토 폴더를 써 주세요.\n\n![이미지](img:8d269942dfe48bf6)"
    assert similarity(excerpt, whole) < 0.6
    assert contained(excerpt, whole) == 1.0  # 인용 아래 붙은 그림은 글이 아니다
    assert contained("회의실 예약을 바꿨습니다.", whole) < 0.5
    assert contained("![이미지](img:ab)", whole) == 0.0


def test_nested_quote_uses_the_outer_quote_senders_offset(env: tuple[Store, Capturer, Scan, int]) -> None:
    # 두 번째 인용 머리는 바로 바깥 인용의 보낸 사람(Martin) 프로그램 시간대로 적혔다. Martin의 시간대는
    # 메일함에 있는 Martin의 다른 메일 전송 헤더로 안다.
    store, cap, scan, f = env
    root = ci_root("qtz2")
    orig = _schedule_original(cap, scan, f, root)
    other = put(
        cap,
        scan,
        f,
        _with_date(
            mail(
                "q-other", subject="다른 건", sender=MARTIN, to=[LEE], minutes=5, html="<p>다른 건입니다.</p>"
            ),
            "Mon, 2 Mar 2026 01:05:00 +0100",
        ),
    )
    html = html_reply(
        "Martin 메일 공유드립니다.",
        [
            (
                "Martin Vogel",
                "martin@example.test",
                "2026년 3월 3일 화요일 오전 2:00",
                "RE: 시험 일정\nThanks, noted.",
            ),
            ("박지훈", "park@example.test", "2026년 3월 2일 월요일 오전 2:00", f"시험 일정\n{_SCHEDULE}"),
        ],
    )
    fwd = put(
        cap,
        scan,
        f,
        mail(
            "q2",
            subject="FW: RE: 시험 일정",
            sender=LEE,
            to=[KIM],
            minutes=2000,
            html=html,
        ),
    )
    _norm(store, orig, other, fwd)
    assert _quoted(store, fwd)[1] == (orig, 0)


def _tz_header_html(new: str, name: str, addr: str, date: str, subject: str, body: str) -> str:
    # 시간대가 적힌 Apple 전달 머리(GMT+1 등)
    return (
        f"<p>{new}</p>"
        f'<div><br><blockquote type="cite"><p>전달된 메일:<br><b>보낸 사람:</b> {name} &lt;{addr}&gt;<br>'
        f"<b>제목:</b> {subject}<br><b>날짜:</b> {date}<br><b>받는 사람:</b> 독자 &lt;r@example.test&gt;</p>"
        f"<p>{body}</p></blockquote></div>"
    )


def _martin_reply(cap: Capturer, scan: Scan, f: int, date: str | None = None) -> int:
    bag = mail(
        "q1",
        subject="RE: 시험 일정",
        sender=MARTIN,
        to=[PARK],
        minutes=1020,
        html=html_reply(
            "Thanks, noted.",
            [("박지훈", "park@example.test", "2026년 3월 2일 월요일 오전 2:00", f"시험 일정\n{_SCHEDULE}")],
        ),
    )
    return put(cap, scan, f, _with_date(bag, date) if date else bag)


@pytest.mark.parametrize(
    ("ev_date", "reply_date", "linked"),
    [
        ("February 20, 2026 at 9:00:00 AM GMT+1", None, True),  # 다른 메일에서 Martin이 쓴 시간대 있는 머리
        ("February 20, 2026 at 9:00:00 AM GMT+2", "Mon, 2 Mar 2026 18:00:00 +0100", False),  # 근거가 엇갈림
    ],
    ids=["header-written-by-quoter", "conflicting-evidence"],
)
def test_quoter_offset_from_headers_the_quoter_wrote(
    env: tuple[Store, Capturer, Scan, int], ev_date: str, reply_date: str | None, linked: bool
) -> None:
    store, cap, scan, f = env
    orig = _schedule_original(cap, scan, f, ci_root("qtz3"))
    evidence = put(
        cap,
        scan,
        f,
        mail(
            "q-ev",
            subject="FW: 부품 목록",
            sender=MARTIN,
            to=[LEE],
            minutes=3,
            html=_tz_header_html(
                "FYI", "Anna Keller", "anna@example.test", ev_date, "부품 목록", "목록입니다."
            ),
        ),
    )
    reply = _martin_reply(cap, scan, f, reply_date)
    _norm(store, orig, evidence, reply)
    assert (_quoted(store, reply)[0] == (orig, 0)) is linked


def test_quoter_offset_from_another_header_in_the_same_mail(env: tuple[Store, Capturer, Scan, int]) -> None:
    # 李伟처럼 한 사슬 안에서 같은 사람이 머리 둘을 썼다: Martin이 쓴 머리 하나(맨 안쪽)에만 시간대가 있다
    store, cap, scan, f = env
    orig = _schedule_original(cap, scan, f, ci_root("qtz4"))
    html = html_reply(
        "Martin 메일 공유드립니다.",
        [
            (
                "Martin Vogel",
                "martin@example.test",
                "2026년 3월 3일 화요일 오전 2:00",
                "RE: 시험 일정\nThanks, noted.",
            ),
            ("박지훈", "park@example.test", "2026년 3월 2일 월요일 오전 2:00", f"시험 일정\n{_SCHEDULE}"),
            (
                "Martin Vogel",
                "martin@example.test",
                "2026년 2월 27일 금요일 오후 6:00",
                "일정 문의\n일정 알려 주세요.",
            ),
        ],
    )
    html = html.replace(
        "</div></body></html>",
        _tz_header_html(
            "", "김도윤", "kim@example.test", "February 26, 2026 at 9:00:00 AM GMT+1", "문의", "확인 부탁"
        )
        + "</div></body></html>",
    )
    fwd = put(
        cap, scan, f, mail("q5", subject="FW: RE: 시험 일정", sender=LEE, to=[KIM], minutes=2000, html=html)
    )
    _norm(store, orig, fwd)
    assert _quoted(store, fwd)[1] == (orig, 0)


# ── 복원 시각에도 인용한 사람의 시간대(2026-12-06 사용자 결정, 판 28) ─────────────────────
def _restored_times(store: Store, mail_id: int) -> list[str]:
    rows = store.writer.execute(
        "SELECT m.sent_at FROM body_block b JOIN mail m ON m.id = b.quoted_mail_id"
        " WHERE b.mail_id = ? AND b.kind = 'quote' AND m.is_restored = 1 ORDER BY b.seq",
        (mail_id,),
    ).fetchall()
    return [r[0] for r in rows]


@pytest.mark.parametrize(
    ("transport", "header_evidence", "sent"),
    [
        ("Mon, 2 Mar 2026 18:00:00 +0100", False, "2026-03-02T01:00:00Z"),  # 근거: 전송 헤더 +01:00
        (None, False, "2026-03-01T17:00:00Z"),  # 근거 없음: PC 시간대(KST)
        (None, True, "2026-03-01T17:00:00Z"),  # 인용 머리 근거만으로는 복원 시각을 바꾸지 않는다
    ],
    ids=["transport-offset", "no-evidence", "header-evidence-only"],
)
def test_restored_mail_time_uses_quoter_transport_offset(
    env: tuple[Store, Capturer, Scan, int], transport: str | None, header_evidence: bool, sent: str
) -> None:
    store, cap, scan, f = env
    ids = []
    if header_evidence:
        ids.append(
            put(
                cap,
                scan,
                f,
                mail(
                    "r-ev",
                    subject="FW: 부품 목록",
                    sender=MARTIN,
                    to=[LEE],
                    minutes=3,
                    html=_tz_header_html(
                        "FYI",
                        "Anna Keller",
                        "anna@example.test",
                        "February 20, 2026 at 9:00:00 AM GMT+1",
                        "부품",
                        "목록",
                    ),
                ),
            )
        )
    reply = _martin_reply(cap, scan, f, transport)  # 원본(박지훈의 메일)은 메일함에 없다
    _norm(store, *ids, reply)
    assert _restored_times(store, reply) == [sent]


def test_same_send_quoted_in_two_time_zones_is_restored_once(env: tuple[Store, Capturer, Scan, int]) -> None:
    # 같은 발송을 Martin(+01:00, 근거 있음)과 이수연(PC 시간대)이 각자 시간대로 인용했다 → 복원 메일 하나
    store, cap, scan, f = env
    martin = _martin_reply(cap, scan, f, "Mon, 2 Mar 2026 18:00:00 +0100")
    lee = put(
        cap,
        scan,
        f,
        mail(
            "r-lee",
            subject="RE: 시험 일정",
            sender=LEE,
            to=[PARK],
            minutes=1100,
            html=html_reply(
                "확인했습니다.",
                [
                    (
                        "박지훈",
                        "park@example.test",
                        "2026년 3월 2일 월요일 오전 10:00",
                        f"시험 일정\n{_SCHEDULE}",
                    )
                ],
            ),
        ),
    )
    _norm(store, martin, lee)
    restored = {
        r[0]
        for r in store.writer.execute(
            "SELECT quoted_mail_id FROM body_block WHERE mail_id IN (?, ?) AND kind = 'quote'", (martin, lee)
        )
    }
    assert len(restored) == 1
    assert _restored_times(store, martin) == _restored_times(store, lee) == ["2026-03-02T01:00:00Z"]


def test_quoter_tz_restoration_still_finds_merge_alias_by_old_key(
    env: tuple[Store, Capturer, Scan, int],
) -> None:
    # 스레드 합치기로 승인된 복원 별칭은 판 28 전 키(PC 시간대 시각)로 저장돼 있다
    import hashlib

    store, cap, scan, f = env
    keeper = put(
        cap,
        scan,
        f,
        mail("r-keep", subject="시험 일정", sender=PARK, to=[MARTIN], minutes=7, html="<p>대표</p>"),
    )
    _norm(store, keeper)
    old_key = hashlib.sha256(
        "\x1f".join(["park@example.test", "2026-03-01T17:00:00Z", "시험 일정", _SCHEDULE]).encode()
    ).hexdigest()
    conn = store.writer
    conn.execute(
        "INSERT INTO thread_merge (id, source_id, representative_id, state, basis, changed_at)"
        " VALUES (1, 900, 901, 'approved', 'same_send', '2026-03-03T00:00:00Z')"
    )
    conn.execute("INSERT INTO merged_restoration VALUES (950, 1, ?, ?, '{}')", (keeper, old_key))
    reply = _martin_reply(cap, scan, f, "Mon, 2 Mar 2026 18:00:00 +0100")
    _norm(store, reply)
    assert _quoted(store, reply) == [(keeper, 0)]


@pytest.mark.parametrize("same_job", [True, False], ids=["same-job", "next-job"])
def test_quoter_evidence_arriving_later_renormalizes_the_quoting_mail(
    env: tuple[Store, Capturer, Scan, int], same_job: bool
) -> None:
    # 여러 PST로 가져올 때 인용한 사람(Martin)의 메일이 그 사람의 머리를 담은 메일보다
    # 늦게 들어온다(v1.3.3 李伟)
    store, cap, scan, f = env
    job = NormalizeJob(store.blobs, local_tz=KST)
    runner = JobRunner(store, {NORMALIZE: job})
    reply = _martin_reply(cap, scan, f)  # 전송 헤더 없음: 이때는 Martin의 시간대 근거가 없다
    store.writer.commit()
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    assert _restored_times(store, reply) == ["2026-03-01T17:00:00Z"]
    put(
        cap,
        scan,
        f,
        _with_date(
            mail(
                "late", subject="다른 건", sender=MARTIN, to=[LEE], minutes=5000, html="<p>다른 건입니다.</p>"
            ),
            "Fri, 6 Mar 2026 10:00:00 +0100",
        ),
    )
    store.writer.commit()
    if not same_job:
        runner = JobRunner(store, {NORMALIZE: NormalizeJob(store.blobs, local_tz=KST)})
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    assert _restored_times(store, reply) == ["2026-03-02T01:00:00Z"]
    assert (
        store.writer.execute("SELECT normalizer_version FROM mail_body WHERE mail_id=?", (reply,)).fetchone()[
            0
        ]
        == NORMALIZER_VERSION
    )


# ── 같은 대화 키 본문 유사도는 서명을 빼고 본다(2026-12-10) ─────────────────────────────
_MARTIN_SIG = (
    "<p>Martin Vogel</p><p>Project Coordinator</p><p>Sample GmbH | Project Management</p>"
    "<p>martin@example.test</p><p>Sample GmbH, Industriestrasse 14, 70565 Stuttgart, Germany</p>"
    "<p>This e-mail and any attachments are confidential and may be legally privileged. If you are not the "
    "intended recipient, please notify the sender and delete it.</p>"
)
_MARTIN_SIG_TEXT = (
    "Martin Vogel\nProject Coordinator\nSample GmbH | Project Management\nmartin@example.test\n"
    "Sample GmbH, Industriestrasse 14, 70565 Stuttgart, Germany\n"
    "This e-mail and any attachments are confidential and may be legally privileged. If you are not the "
    "intended recipient, please notify the sender and delete it."
)


@pytest.mark.parametrize(
    ("quoted_body", "linked"),
    [
        ("We received the files and will start the review on Monday.", True),
        ("The call is confirmed for 8 September at 09:30 Berlin.", False),
    ],
    ids=["same-body", "other-body-same-signature"],
)
def test_conversation_similarity_ignores_the_shared_signature(
    env: tuple[Store, Capturer, Scan, int], quoted_body: str, linked: bool
) -> None:
    # 머리 시각이 맞지 않아 머리로는 원본을 못 찾고 같은 대화 키의 본문 유사도로 찾는다. 같은 사람의 메일은
    # 서명이 같으므로 서명까지 비교하면 짧은 다른 메일도 같은 메일로 이어 버린다
    # (v1.4.0 QO-0110 → Brandt의 다른 메일).
    store, cap, scan, f = env
    root = ci_root("sig-sim")
    other = put(
        cap,
        scan,
        f,
        mail(
            "s0",
            subject="RE: 사전 심사",
            sender=MARTIN,
            to=[PARK],
            minutes=60,
            ci=ci_child(root, 1),
            html="<p>We received the files and will start the review on Monday.</p>" + _MARTIN_SIG,
        ),
    )
    reply = put(
        cap,
        scan,
        f,
        mail(
            "s1",
            subject="FW: 사전 심사",
            sender=PARK,
            to=[LEE],
            minutes=3000,
            ci=ci_child(root, 2),
            html=html_reply(
                "공유드립니다.",
                [
                    (
                        "Martin Vogel",
                        "martin@example.test",
                        "2026년 3월 3일 화요일 오후 5:00",
                        f"RE: 사전 심사\n{quoted_body}\n{_MARTIN_SIG_TEXT}",
                    )
                ],
            ),
        ),
    )
    _norm(store, other, reply)
    quoted = _quoted(store, reply)
    assert len(quoted) == 1
    assert (quoted[0] == (other, 0)) is linked


_HANDOVER_FULL = (
    "송은지 매니저님, 8/21에 대조한 장비별 시간은 계약 기록에도 확정으로 표시했습니다."
    " 온도 지시계는 9/2 10:00, 차압 지시계는 9/3 14:00입니다."
    " 전환일은 9/1이고 류하온 대리에게 같은 계약 기록을 넘깁니다. 감사합니다."
)
_HANDOVER_EXCERPT = "8/21에 대조한 장비별 시간은 계약 기록에도 확정으로 표시했습니다."


def _timeless_quote_html(new: str, sender: tuple[str, str], body: str) -> str:
    """보낸 사람만 있고 보낸 시각이 없는 Outlook 인용 머리."""
    return (
        f"<html><body><div class=WordSection1><p>{new}</p>"
        '<div style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0cm 0cm 0cm">'
        f"<p><b>보낸 사람:</b> {sender[0]} &lt;{sender[1]}&gt;</p></div><p>{body}</p></div></body></html>"
    )


@pytest.mark.parametrize("timeless_first", [True, False])
@pytest.mark.parametrize(("quoted_sender", "joined"), [(("백여운", "baek@example.test"), True), (KIM, False)])
def test_timeless_full_quote_joins_the_excerpt_restoration(
    env: tuple[Store, Capturer, Scan, int], timeless_first: bool, quoted_sender: tuple[str, str], joined: bool
) -> None:
    # 시각 없는 머리로 통째 인용한 메일과, 다른 메일이 시각 있는 머리로 그 한 줄만 옮긴 발췌는 같은 발송이다.
    # 발췌로 만든 복원 메일에 전체 인용을 잇고 복원 본문은 전체 글로 채운다(처리 순서 무관, v1.4.0 V14-M04).
    store, cap, scan, f = env
    root = ci_root("timeless")
    full = put(
        cap,
        scan,
        f,
        mail(
            "t1",
            subject="FW: 이관",
            sender=PARK,
            to=[LEE],
            minutes=60,
            ci=ci_child(root, 1),
            html=_timeless_quote_html("공유드립니다.", quoted_sender, _HANDOVER_FULL),
        ),
    )
    excerpt = put(
        cap,
        scan,
        f,
        mail(
            "t2",
            subject="FW: 이관",
            sender=PARK,
            to=[LEE],
            minutes=3000,
            ci=ci_child(root, 2),
            html=html_reply(
                "다시 공유드립니다.",
                [
                    (
                        "백여운",
                        "baek@example.test",
                        "2026년 3월 1일 일요일 오후 1:52",
                        f"이관\n{_HANDOVER_EXCERPT}",
                    )
                ],
            ),
        ),
    )
    norm = _norm(store, *((full, excerpt) if timeless_first else (excerpt, full)))
    conn = store.writer
    restored = [r[0] for r in conn.execute("SELECT id FROM mail WHERE is_restored=1")]
    assert len(restored) == 1
    rid = restored[0]
    link = conn.execute(
        "SELECT quoted_mail_id FROM body_block WHERE mail_id=? AND kind='quote'", (full,)
    ).fetchone()
    body = conn.execute("SELECT new_body_md FROM mail_body WHERE mail_id=?", (rid,)).fetchone()[0]
    if joined:
        assert link[0] == rid
        assert "전환일은 9/1" in body
        assert _thread(store, rid)[0] == _thread(store, full)[0]
        norm.normalize(excerpt)  # 발췌 인용을 다시 정규화해도 더 긴 본문을 덮지 않는다
        assert conn.execute("SELECT new_body_md FROM mail_body WHERE mail_id=?", (rid,)).fetchone()[0] == body
    else:
        assert link[0] is None  # 보낸 사람이 다른 시각 없는 인용은 잇지 않는다
        assert "전환일은" not in body
