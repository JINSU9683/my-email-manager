"""실제 Outlook 통합 시험(수동): `MAILMGR_TEST_OUTLOOK=1`일 때만 돈다.

샘플 PST의 사본만 Outlook에 잠시 연결해 읽고, 끝나면 연결을 끊는다. 사용자 메일함은 읽지 않는다.
앱이 띄운 Outlook이면 끝난 뒤 닫는다(ADR-0004).
"""

from __future__ import annotations

import os
import shutil
import sys
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.attachments.schema import ATTACHMENTS_MIGRATIONS
from mailmgr.features.ingestion.domain.gold_eval import message_key
from mailmgr.features.ingestion.gold_read import read_app_mails
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob

from .sample_gold import GOLD_RELEASE, assert_matches_baseline, copy_release, ingest_pst

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("MAILMGR_TEST_OUTLOOK") != "1",
    reason="실제 Outlook 시험은 MAILMGR_TEST_OUTLOOK=1일 때만",
)


@pytest.mark.timing
def test_com_capture_merges_with_pst(store: Store, tmp_path: Path) -> None:
    from mailmgr.core.outlook import OutlookSession, com_retry, outlook_running
    from mailmgr.features.ingestion.adapters.outlook_com import ComFolder, OutlookMailbox
    from mailmgr.features.ingestion.com_job import COM_CAPTURE, ComCaptureJob, register_outlook

    gold, psts = copy_release(GOLD_RELEASE, tmp_path)
    inbox_name = "받은 편지함"
    expected_copies = Counter(
        message_key(original["message_id"])
        for original in gold["originals"]
        if original["in_pst"]
        for copy in original["copies"]
        if copy["pst"] == "recent" and copy["folder"] == inbox_name
    )
    assert expected_copies
    work = tmp_path / "attached.pst"
    shutil.copyfile(psts[-1], work)

    session = OutlookSession.launch()
    started_by_us = session.started_by_us
    ns = session.namespace
    com_retry(lambda: ns.AddStore(str(work)))
    try:
        st = next(s for s in ns.Stores if (s.FilePath or "").lower() == str(work).lower())
        inbox = st.GetRootFolder().Folders[inbox_name]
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
        job = runner.submit(
            COM_CAPTURE,
            {"source_id": source_id, "mode": "full", "fetch_limit": sum(expected_copies.values()) + 1},
        )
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
    assert q("SELECT COUNT(*) FROM mail").fetchone()[0] == len(expected_copies)
    assert q("SELECT COUNT(*) FROM mail_copy").fetchone()[0] == sum(expected_copies.values())
    assert q("SELECT COUNT(*) FROM raw_object WHERE format = 'msg'").fetchone()[0] == sum(
        expected_copies.values()
    )
    assert (
        q("SELECT COUNT(*) FROM mail WHERE search_key IS NULL OR conversation_index IS NULL").fetchone()[0]
        == 0
    )
    for pst in psts:
        ingest_pst(store, pst)
    assert q("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0
    store.migrate(ATTACHMENTS_MIGRATIONS)
    # 같은 발송의 COM·PST 사본은 합쳐지고 .msg가 대표 원본으로 남는다.
    app_copies = dict(
        q(
            "SELECT mail_id, COUNT(*) FROM mail_copy WHERE source_id = ? AND status = 'present'"
            " GROUP BY mail_id",
            (source_id,),
        )
    )
    mails = read_app_mails(store.writer)
    wanted_ids = {
        mail.id: expected_copies[key]
        for mail in mails
        if (key := message_key(mail.message_id)) in expected_copies
    }
    assert len(wanted_ids) == len(expected_copies)
    assert app_copies == wanted_ids
    msg_ids = {
        mid
        for (mid,) in q(
            "SELECT m.id FROM mail m JOIN raw_object r ON r.id = m.canonical_raw_id WHERE r.format = 'msg'"
        )
    }
    assert msg_ids == set(wanted_ids)
    # 기준선은 PST 사본만 센다. COM 사본 수는 위에서 대조했다.
    assert_matches_baseline(
        gold, [replace(mail, copies=mail.copies - app_copies.get(mail.id, 0)) for mail in mails]
    )
    print(f"\nCOM 전체 목록+.msg 저장 {len(expected_copies)}통: {seconds:.1f}초")
    if started_by_us:  # 시험 전부터 켜져 있던 Outlook은 그대로 둔다
        deadline = time.time() + 30
        while outlook_running() and time.time() < deadline:
            time.sleep(1)
        assert not outlook_running(), "앱이 띄운 Outlook이 남아 있다"
