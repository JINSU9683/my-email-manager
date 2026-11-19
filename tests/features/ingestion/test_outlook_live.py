"""실제 Outlook 통합 시험(수동): `MAILMGR_TEST_OUTLOOK=1`일 때만 돈다.

샘플 PST의 사본만 Outlook에 잠시 연결해 읽고, 끝나면 연결을 끊는다. 사용자 메일함은 읽지 않는다.
앱이 띄운 Outlook이면 끝난 뒤 닫는다(ADR-0004).
"""

from __future__ import annotations

import os
import shutil
import sys
import time
from pathlib import Path

import pytest

from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob
from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob, register_pst
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS

from .ground_truth import check_ground_truth

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("MAILMGR_TEST_OUTLOOK") != "1",
    reason="실제 Outlook 시험은 MAILMGR_TEST_OUTLOOK=1일 때만",
)


@pytest.mark.timing
def test_com_capture_merges_with_pst(sample_pst: Path, tmp_path: Path) -> None:
    from mailmgr.core.outlook import OutlookSession, com_retry, outlook_running
    from mailmgr.features.ingestion.adapters.outlook_com import ComFolder, OutlookMailbox
    from mailmgr.features.ingestion.com_job import COM_CAPTURE, ComCaptureJob, register_outlook

    work = tmp_path / "attached.pst"
    shutil.copyfile(sample_pst, work)
    store = Store(tmp_path / "data")
    store.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS])

    session = OutlookSession.launch()
    started_by_us = session.started_by_us
    ns = session.namespace
    com_retry(lambda: ns.AddStore(str(work)))
    try:
        st = next(s for s in ns.Stores if (s.FilePath or "").lower() == str(work).lower())
        inbox = st.GetRootFolder().Folders["받은 편지함"]
        folder = ComFolder(str(inbox.EntryID), str(st.StoreID), str(inbox.FolderPath))
        mailbox = OutlookMailbox(session)
        # 임시로 연결한 사본 PST의 항목만 수정한다. GetTable의 범주 열과 UTC 받은 시각을 확인한다.
        item = inbox.Items.GetFirst()
        item.Categories = "mailmgr 시험, 범주 확인"
        com_retry(item.Save)
        category_entry_id, expected_categories = str(item.EntryID), str(item.Categories)
        item = None
        listed = list(mailbox.list_items(folder, None))
        category_ref = next(ref for ref in listed if ref.entry_id == category_entry_id)
        assert category_ref.categories == expected_categories
        assert category_ref.received_at is not None and category_ref.received_at.endswith("Z")
        with store.batch() as conn:
            source_id = register_outlook(conn, mailbox, [folder])
        handler = ComCaptureJob(store.blobs, lambda: (mailbox, lambda: None), pause=0)
        runner = JobRunner(store, {COM_CAPTURE: handler, NORMALIZE: NormalizeJob(store.blobs)})
        started = time.perf_counter()
        job = runner.submit(COM_CAPTURE, {"source_id": source_id, "mode": "full", "fetch_limit": 500})
        assert runner.run(job) == JobState.DONE
        assert (
            store.writer.execute(
                "SELECT categories FROM mail_copy WHERE entry_id=?", (category_entry_id,)
            ).fetchone()[0]
            == expected_categories
        )
        seconds = time.perf_counter() - started
        del inbox, st
    finally:
        attached = next(s for s in ns.Stores if (s.FilePath or "").lower() == str(work).lower())
        root = attached.GetRootFolder()
        com_retry(lambda: ns.RemoveStore(root))
        root = attached = mailbox = handler = None  # COM 참조를 놓아야 Outlook이 종료된다
        ns = None
        session.close()

    q = store.writer.execute
    assert q("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0
    assert q("SELECT COUNT(*) FROM mail").fetchone()[0] == 201
    assert q("SELECT COUNT(*) FROM raw_object WHERE format = 'msg'").fetchone()[0] == 201
    assert (
        q("SELECT COUNT(*) FROM mail WHERE search_key IS NULL OR conversation_index IS NULL").fetchone()[0]
        == 0
    )
    # 같은 메일을 PST로도 읽으면 메일은 그대로이고 사본만 는다
    with store.batch() as conn:
        pst_source = register_pst(conn, sample_pst)
    pst = PstCaptureJob(store.blobs)
    runner2 = JobRunner(store, {PST_CAPTURE: pst, NORMALIZE: NormalizeJob(store.blobs)})
    assert runner2.run(runner2.submit(PST_CAPTURE, {"source_id": pst_source})) == JobState.DONE
    pst.close()
    assert q("SELECT COUNT(*) FROM mail").fetchone()[0] == 296
    assert (
        q(
            "SELECT COUNT(*) FROM mail m WHERE (SELECT COUNT(*) FROM mail_copy c WHERE c.mail_id = m.id) = 2"
        ).fetchone()[0]
        == 201
    )
    assert runner2.run(runner2.submit(NORMALIZE)) == JobState.DONE
    failures = [tuple(r) for r in q("SELECT stage, item_ref, error FROM job_failure")]
    assert failures == []
    assert (
        q(
            "SELECT COUNT(*) FROM thread_member tm JOIN mail m ON m.id = tm.mail_id"
            " WHERE m.is_restored = 0 AND tm.parent_mail_id IS NOT NULL"
        ).fetchone()[0]
        == 200
    )
    # 받은 편지함 201통은 COM .msg가 대표 원본이다. .msg 본문으로도 ground truth와 맞아야 한다.
    assert (
        q(
            "SELECT COUNT(*) FROM mail m JOIN raw_object r ON r.id = m.canonical_raw_id"
            " WHERE r.format = 'msg'"
        ).fetchone()[0]
        == 201
    )
    check_ground_truth(store)
    print(f"\nCOM 전체 목록+.msg 저장 201통: {seconds:.1f}초")
    if started_by_us:  # 시험 전부터 켜져 있던 Outlook은 그대로 둔다
        deadline = time.time() + 30
        while outlook_running() and time.time() < deadline:
            time.sleep(1)
        assert not outlook_running(), "앱이 띄운 Outlook이 남아 있다"
    store.close()
