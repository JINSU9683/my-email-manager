from __future__ import annotations

import json
import os
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from mailmgr.app.assembly import open_store
from mailmgr.app.build.api import build_status
from mailmgr.app.build.worker import PIPELINE, WAVE_PIPELINE, enqueue
from mailmgr.core.jobs import BatchContext, JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.attachments.lineage import LINEAGE, LineageJob
from mailmgr.features.attachments.qa_read import doc_versions


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with closing(open_store(tmp_path)) as value:
        yield value


def add(
    store: Store,
    mid: int,
    digest: str,
    name: str | None = "검토.docx",
    *,
    thread: int = 1,
    sent: str | None = None,
    sender: str = "one@example.test",
    inline: bool = False,
    mime: str | None = None,
    body: bool = False,
    text: str | None = None,
) -> None:
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO mail(id,sent_at,sender_address,created_at) VALUES (?,?,?,'now')",
            (mid, sent or f"2026-01-{mid:02}", sender),
        )
        conn.execute("INSERT OR IGNORE INTO thread(id) VALUES (?)", (thread,))
        conn.execute(
            "INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES (?,?,'new')", (mid, thread)
        )
        conn.execute(
            "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method,is_inline,mime)"
            " VALUES (?,0,?,?,'file',?,?)",
            (mid, name, digest, inline, mime),
        )
        if body:
            conn.execute(
                "INSERT INTO body_image(mail_id,seq,blob_hash,origin) VALUES (?,0,?,'cid')", (mid, digest)
            )
        if text is not None:
            conn.execute(
                "INSERT OR IGNORE INTO attachment_text"
                "(blob_hash,status,text_md,extractor,extractor_version,created_at)"
                " VALUES (?,'done',?,'text',1,'now')",
                (digest, text),
            )


def run(store: Store, states: dict[int, str] | None = None) -> None:
    states = states or {}
    job = LineageJob(lambda _conn, mid: states.get(mid, "indexed"))
    runner = JobRunner(store, {LINEAGE: job})
    jid = runner.submit(LINEAGE)
    assert runner.run(jid) == JobState.DONE, runner._load(jid)["error"]
    assert runner._load(jid)["progress_done"] == runner._load(jid)["progress_total"]


def test_job_uses_indexed_and_record_only_mails_and_skips_images_and_body_images(store: Store) -> None:
    add(store, 1, "a", "검토_v1.docx")
    add(store, 2, "b", "검토_v2.docx")
    add(store, 3, "excluded", "검토_v3.docx")
    add(store, 4, "pending", "검토_v4.docx")
    add(store, 5, "image1", "그림_v1.PNG")
    add(store, 6, "image2", "그림_v2.PNG")
    add(store, 7, "mime1", "화상_v1.bin", mime="image/svg+xml")
    add(store, 8, "mime2", "화상_v2.bin", mime="image/svg+xml")
    add(store, 9, "body1", "본문_v1.docx", body=True)
    add(store, 10, "body2", "본문_v2.docx", body=True)
    add(store, 11, "inline1", "숨김_v1.docx", inline=True)
    add(store, 12, "inline2", "숨김_v2.docx", inline=True)
    add(store, 13, "nameless1", None)
    add(store, 14, "nameless2", " ")
    run(store, {2: "record_only", 3: "excluded", 4: "pending"})
    assert [tuple(r) for r in store.writer.execute("SELECT stem,ext_group,name FROM doc_family")] == [
        ("검토", "doc", "검토_v2.docx"),
    ]
    assert [r[0] for r in store.writer.execute("SELECT blob_hash FROM doc_version ORDER BY ordinal")] == [
        "a",
        "b",
    ]
    assert (
        store.writer.execute("SELECT COUNT(*) FROM job_mail_done WHERE stage=?", (LINEAGE,)).fetchone()[0]
        == 0
    )


def test_job_is_idempotent_and_writes_only_changed_rows(store: Store) -> None:
    add(store, 1, "a", "검토_v1.docx")
    add(store, 2, "b", "검토_v2.docx")
    add(store, 3, "x", "도면_v1.pdf")
    add(store, 4, "y", "도면_v2.pdf")
    run(store)
    conn = store.writer
    before = [tuple(r) for r in conn.execute("SELECT * FROM doc_family ORDER BY id")]
    # 실행기의 진행 기록과 분리해 계보 표에 실제 쓰기가 일어났는지 감시한다.
    conn.executescript("""
        CREATE TEMP TABLE lineage_changes(kind TEXT, digest TEXT);
        CREATE TEMP TRIGGER version_update AFTER UPDATE ON main.doc_version BEGIN
          INSERT INTO lineage_changes VALUES('update',new.blob_hash); END;
        CREATE TEMP TRIGGER version_insert AFTER INSERT ON main.doc_version BEGIN
          INSERT INTO lineage_changes VALUES('insert',new.blob_hash); END;
        CREATE TEMP TRIGGER version_delete AFTER DELETE ON main.doc_version BEGIN
          INSERT INTO lineage_changes VALUES('delete',old.blob_hash); END;
        CREATE TEMP TRIGGER family_update AFTER UPDATE ON main.doc_family BEGIN
          INSERT INTO lineage_changes VALUES('family_update',new.name); END;
        CREATE TEMP TRIGGER family_insert AFTER INSERT ON main.doc_family BEGIN
          INSERT INTO lineage_changes VALUES('family_insert',new.name); END;
        CREATE TEMP TRIGGER family_delete AFTER DELETE ON main.doc_family BEGIN
          INSERT INTO lineage_changes VALUES('family_delete',old.name); END;
    """)
    run(store)
    assert conn.execute("SELECT COUNT(*) FROM lineage_changes").fetchone()[0] == 0
    assert [tuple(r) for r in conn.execute("SELECT * FROM doc_family ORDER BY id")] == before
    add(store, 5, "c", "검토_v3.docx")
    run(store)
    assert sorted(tuple(r) for r in conn.execute("SELECT * FROM lineage_changes")) == [
        ("family_update", "검토_v3.docx"),
        ("insert", "c"),
        ("update", "b"),
    ]
    assert conn.execute("SELECT family_id FROM doc_version WHERE blob_hash='a'").fetchone()[0] == before[0][0]


def test_job_reads_text_only_for_candidate_groups(store: Store) -> None:
    add(store, 1, "a", text="a b")
    add(store, 2, "b", thread=2, text="a b c")
    add(store, 3, "singleton", "단독.txt", text="private")
    add(store, 4, "other_group", "검토.pdf", text="private")
    add(store, 5, "only_excluded", "단독_v2.txt", text="private")
    statements: list[str] = []
    store.writer.set_trace_callback(statements.append)
    try:
        run(store, {5: "excluded"})
    finally:
        store.writer.set_trace_callback(None)
    reads = [s.lower() for s in statements if "select" in s.lower() and "text_md" in s.lower()]
    assert reads
    assert all("where" in s and "blob_hash" in s for s in reads)
    assert not any("singleton" in s or "other_group" in s or "only_excluded" in s for s in reads)
    assert [r["blob_hash"] for r in doc_versions(store.writer, "a")] == ["a", "b"]


def test_first_mail_is_earliest_eligible_mail(store: Store) -> None:
    add(store, 1, "a", "검토_v1.docx", sender="excluded@example.test")
    add(store, 2, "a", "검토_v1.docx", thread=2, sent="2026-01-04")
    add(store, 3, "a", "검토_v1.docx", thread=3, sent="2026-01-02")
    add(store, 4, "b", "검토_v2.docx", thread=4)
    run(store, {1: "excluded", 3: "record_only"})
    versions = doc_versions(store.writer, "a")
    assert versions[0]["first_mail_id"] == 3
    assert versions[0]["first_sent_at"] == "2026-01-02"
    # 상태가 바뀌면 처음 보낸 사람도 다시 계산하므로 다른 스레드의 판과 끊어진다.
    run(store, {2: "excluded", 3: "excluded"})
    assert doc_versions(store.writer, "a") == []


def test_family_removed_when_versions_drop_below_two(store: Store) -> None:
    add(store, 1, "a")
    add(store, 2, "b")
    run(store)
    assert len(doc_versions(store.writer, "a")) == 2
    run(store, {2: "excluded"})
    assert store.writer.execute("SELECT COUNT(*) FROM doc_family").fetchone()[0] == 0
    assert store.writer.execute("SELECT COUNT(*) FROM doc_version").fetchone()[0] == 0
    run(store)
    assert len(doc_versions(store.writer, "a")) == 2
    with store.batch() as conn:
        conn.execute("DELETE FROM attachment WHERE mail_id=2")
    run(store)
    assert doc_versions(store.writer, "a") == []


def test_pipeline_runs_lineage_after_office_and_build_table_shows_it(store: Store) -> None:
    assert PIPELINE.index(LINEAGE) == PIPELINE.index("attachments.office") + 1
    assert WAVE_PIPELINE.index(LINEAGE) == WAVE_PIPELINE.index("attachments.office") + 1
    bid = enqueue(store, "sync")
    kinds = [s["kind"] for s in build_status(store, bid)["steps"]]
    assert LINEAGE in kinds
    # 물결별 제한이 있어도 계보는 저장소 전체를 읽는다.
    add(store, 1, "a")
    add(store, 2, "b")
    with store.batch() as conn:
        result = LineageJob(lambda *_: "indexed").run_batch(BatchContext(conn, 0, {"mail_ids": [1]}), None)
    assert result.done and result.remaining == 0
    assert len(doc_versions(store.writer, "a")) == 2


def test_doc_versions_returns_ordered_versions_or_empty(store: Store) -> None:
    add(store, 1, "a", "검토_v2.docx")
    add(store, 2, "b", "검토_v1.docx")
    run(store)
    rows = doc_versions(store.writer, "b")
    assert all(isinstance(r, sqlite3.Row) for r in rows)
    assert [tuple(r) for r in rows] == [
        ("b", "v1", 1, 2, "2026-01-02", 0),
        ("a", "v2", 2, 1, "2026-01-01", 1),
    ]
    assert doc_versions(store.writer, "missing") == []


def test_lineage_matches_gold(tmp_path: Path) -> None:
    sample = os.environ.get("MAILMGR_LINEAGE_SAMPLE")
    gold = Path(os.environ.get("MAILMGR_LINEAGE_GOLD", "pst_sample/2026-11-08_v1.0.0/lineage_gold_v1.json"))
    if not sample or not (Path(sample) / "mail.db").is_file() or not gold.is_file():
        pytest.skip("구축된 샘플 데이터 폴더와 계보 정답이 있을 때만 실행")
    from mailmgr.features.triage.service import current_state

    copied = tmp_path / "sample"
    shutil.copytree(sample, copied)
    with closing(open_store(copied)) as store:
        job = LineageJob(current_state)
        runner = JobRunner(store, {LINEAGE: job})
        assert runner.run(runner.submit(LINEAGE)) == JobState.DONE
        actual = [
            tuple(
                r[0]
                for r in store.writer.execute(
                    "SELECT blob_hash FROM doc_version WHERE family_id=? ORDER BY ordinal",
                    (f[0],),
                )
            )
            for f in store.writer.execute("SELECT id FROM doc_family")
        ]
    expected = [tuple(f["versions"]) for f in json.loads(gold.read_text(encoding="utf-8"))["families"]]
    actual_sets = {frozenset(f): f for f in actual}
    expected_sets = {frozenset(f): f for f in expected}
    extra = len(actual_sets.keys() - expected_sets.keys())
    missing = len(expected_sets.keys() - actual_sets.keys())
    mixed = sum(any(s & e for e in expected_sets) for s in actual_sets if s not in expected_sets)
    order = sum(actual_sets[s] != expected_sets[s] for s in actual_sets.keys() & expected_sets.keys())
    print(f"extra={extra} missing={missing} mixed={mixed} order={order}")
    assert (extra, missing, mixed, order) == (0, 0, 0, 0)
