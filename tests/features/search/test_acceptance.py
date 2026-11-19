from __future__ import annotations

import pytest

from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.ingestion.capture import Capturer, Scan
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob
from mailmgr.features.ingestion.sources import unregister_source
from mailmgr.features.search.adapters.kiwi import KiwiTokenizer
from mailmgr.features.triage.service import set_override

from ..ingestion.synth import html_reply, mail, put
from .conftest import FakeEmbedding, add_mail, indexer, run_index


def hits(store: Store, text: str) -> list[int]:
    tokenizer = KiwiTokenizer()
    words = [word for word in tokenizer(text).split() if word]
    clauses = []
    if words:
        clauses.append(
            "{subject body attachments} : ("
            + " AND ".join('"' + word.replace('"', '""') + '"' for word in words)
            + ")"
        )
    clauses.extend(tokenizer.gram_phrases(text))
    if not clauses:
        return []
    return [
        row[0]
        for row in store.writer.execute(
            "SELECT d.mail_id FROM mail_fts JOIN fts_doc d ON d.docid=mail_fts.rowid"
            " WHERE mail_fts MATCH ? AND d.live=1 ORDER BY d.mail_id",
            (" OR ".join(clauses),),
        )
    ]


@pytest.mark.parametrize(
    "query",
    ["측정값", pytest.param("절연저항", marks=pytest.mark.slow)],
)
def test_image_text_keyword_query_returns_each_owning_mail(store: Store, query: str) -> None:
    """첨부 수용 기준: 스크린샷 속 텍스트로 검색하면 이미지를 포함한 메일이 검색된다."""
    key = "b" * 64
    with store.batch() as conn:
        for mid in (1, 2, 3):
            add_mail(conn, mid)
        for mid in (1, 2):
            conn.execute("INSERT INTO body_image VALUES (?,1,?,'cid')", (mid, key))
        conn.execute("INSERT INTO image VALUES (?,'ok',640,480,0)", (key,))
        conn.execute(
            "INSERT INTO image_text(blob_hash,status,text_md,description,created_at)"
            " VALUES (?,'done','절연저항 측정값','합성 스크린샷','now')",
            (key,),
        )
    runner, _ = indexer(store, FakeEmbedding())
    run_index(runner)
    assert hits(store, query) == [1, 2]
    if query == "절연저항":
        phrase = KiwiTokenizer().gram_phrases(query)[0]
        assert [
            row[0]
            for row in store.writer.execute(
                "SELECT d.mail_id FROM mail_fts JOIN fts_doc d ON d.docid=mail_fts.rowid"
                " WHERE mail_fts MATCH ? AND d.live=1 ORDER BY d.mail_id",
                (phrase,),
            )
        ] == [1, 2]


@pytest.mark.slow
@pytest.mark.parametrize(
    ("source_kind", "missing_status"),
    [("pst", "removed_from_mailbox"), ("outlook", "outside_offline_window")],
)
def test_removed_mailbox_copy_and_unregistered_pst_remain_searchable(
    store: Store,
    source_kind: str,
    missing_status: str,
) -> None:
    """메일함 삭제·오프라인 기간 밖·원천 등록 해제 뒤에도 검색되고 다시 임베딩하지 않는다."""
    bag = mail(
        "retained",
        subject="보관",
        sender=("발신", "sender@example.test"),
        to=[("수신", "recipient@example.test")],
        minutes=0,
        html="<p>절연저항 검토 자료입니다.</p>",
    )
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO source(kind,path,display_name) VALUES (?,'synthetic.pst','합성 원천')",
            (source_kind,),
        )
        cap = Capturer(conn, store.blobs)
        folder = cap.folder_id(1, "inbox", "받은 편지함")
        mid = put(cap, Scan(id=1, source_id=1, full=True), folder, bag)
    normalizer = JobRunner(store, {NORMALIZE: NormalizeJob(store.blobs)})
    assert normalizer.run(normalizer.submit(NORMALIZE)) == JobState.DONE
    with store.batch() as conn:
        set_override(conn, mid, "indexed")
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    assert hits(store, "절연저항") == [mid]
    before = len(fake.calls)
    with store.batch() as conn:
        Capturer(conn, store.blobs).finish_scan(Scan(id=2, source_id=1, full=True), [folder])
    run_index(runner)
    assert store.writer.execute("SELECT status FROM mail_copy").fetchone()[0] == missing_status
    assert hits(store, "절연저항") == [mid]
    with store.batch() as conn:
        unregister_source(conn, 1)
    run_index(runner)
    assert hits(store, "절연저항") == [mid] and len(fake.calls) == before
    assert store.writer.execute("SELECT status FROM source").fetchone()[0] == "unregistered"


@pytest.mark.slow
def test_quoted_text_is_indexed_only_for_original_mail(store: Store) -> None:
    """수집 수용 기준: 새 본문만 색인하고 여러 회신의 동일 인용을 중복 색인하지 않는다."""
    sender, recipient = ("발신", "sender@example.test"), ("수신", "recipient@example.test")
    body = "절연저항 검토 자료입니다. 측정 조건과 판정 결과를 함께 확인해 주세요."
    with store.batch() as conn:
        conn.execute("INSERT INTO source(kind,path,display_name) VALUES ('pst','synthetic.pst','합성 PST')")
        cap = Capturer(conn, store.blobs)
        folder = cap.folder_id(1, "inbox", "받은 편지함")
        scan = Scan(id=1, source_id=1, full=True)
        original = put(
            cap,
            scan,
            folder,
            mail(
                "original",
                subject="검토 요청",
                sender=sender,
                to=[recipient],
                minutes=0,
                html=f"<p>{body}</p>",
            ),
        )
        replies = [
            put(
                cap,
                scan,
                folder,
                mail(
                    f"reply{n}",
                    subject="Re: 검토 요청",
                    sender=recipient,
                    to=[sender],
                    minutes=n,
                    in_reply_to="original",
                    html=html_reply(
                        f"승인완료 {n}",
                        [
                            (
                                sender[0],
                                sender[1],
                                "2026년 3월 2일 월요일 오전 9:00",
                                f"검토 요청\n{body}",
                            )
                        ],
                    ),
                ),
            )
            for n in (1, 2)
        ]
    normalizer = JobRunner(store, {NORMALIZE: NormalizeJob(store.blobs)})
    assert normalizer.run(normalizer.submit(NORMALIZE)) == JobState.DONE
    with store.batch() as conn:
        for mid in (original, *replies):
            set_override(conn, mid, "indexed")
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    assert hits(store, "절연저항") == [original]
    assert hits(store, "승인완료") == replies
    assert sum(text.count("절연저항") for call in fake.calls for text in call) == 1
