"""소규모 연산 수 회귀 시험. 벽시계 기준 없이 기본 pytest에서도 실행한다."""

from pathlib import Path

import pytest

from mailmgr.app.assembly import open_store, pin_embedding
from mailmgr.core.jobs import GpuLease, JobRunner, JobState
from mailmgr.features.attachments.service import EXTRACT, ExtractJob
from mailmgr.features.ingestion.com_job import COM_CAPTURE, ComCaptureJob, register_outlook
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob
from mailmgr.features.ingestion.okf import OKF_RENDER, OkfRenderJob, OkfWriter
from mailmgr.features.interpretation import service
from mailmgr.features.interpretation.okf import InterpretationWriter
from mailmgr.features.interpretation.service import MAILS, MailsJob
from mailmgr.features.search.service import IndexJob
from mailmgr.features.triage.service import TRIAGE, TriageJob

from .synthetic import INBOX, SyntheticMailbox
from .test_scale import FakeEmbedding


def test_recent_does_not_reassemble_finished_threads_per_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime

    from mailmgr.features.interpretation import recent, thread_cards

    store = open_store(tmp_path)
    try:
        with store.batch() as conn:
            for mid in range(1, 41):
                conn.execute("INSERT INTO mail(id,created_at) VALUES (?,'2026-01-01')", (mid,))
                conn.execute(
                    "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                    " VALUES (?,'plain','확인했습니다.',1)",
                    (mid,),
                )
                conn.execute("INSERT INTO thread(id) VALUES (?)", (mid,))
                conn.execute("INSERT INTO thread_member VALUES (?, ?, NULL,'root',0)", (mid, mid))
        visits = []
        original = thread_cards.thread_input

        def observe(conn, tid, state, owners):
            visits.append(tid)
            return original(conn, tid, state, owners)

        monkeypatch.setattr(thread_cards, "thread_input", observe)
        monkeypatch.setattr(recent, "thread_input", observe)
        job = recent.RecentJob(
            store.blobs,
            tmp_path / "okf",
            lambda *_: "indexed",
            None,
            batch_size=1,
            clock=lambda: datetime(2026, 1, 1, 3),
        )
        runner = JobRunner(store, {recent.RECENT: job})
        assert runner.run(runner.submit(recent.RECENT)) == JobState.DONE
        assert len(visits) <= 40 * 3
        assert store.writer.execute("SELECT COUNT(*) FROM thread_card").fetchone()[0] == 40
    finally:
        store.close()


def test_synthetic_messages_are_deterministic_and_incremental_filter_is_bounded() -> None:
    first, second = SyntheticMailbox(50000), SyntheticMailbox(50000)
    for number in (0, 1, 2, 3, 4, 123, 49999):
        a, b = first.message(number), second.message(number)
        assert a.bag.to_bytes() == b.bag.to_bytes()
        assert a.attachment_data == b.attachment_data
    assert list(first.list_items(INBOX, first.now)) == []
    before = first.now
    first.count += 50
    assert len(list(first.list_items(INBOX, before))) == 50


def test_normalization_does_not_scan_mail_table_per_message(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    box = SyntheticMailbox(24)
    with store.batch() as conn:
        sid = register_outlook(conn, box, [INBOX])
    runner = JobRunner(
        store,
        {
            COM_CAPTURE: ComCaptureJob(store.blobs, lambda: (box, lambda: None), pause=0),
            NORMALIZE: NormalizeJob(store.blobs, batch_size=3),
        },
    )
    assert runner.run(runner.submit(COM_CAPTURE, {"source_id": sid, "mode": "full"})) == JobState.DONE
    queries = []
    store.writer.set_trace_callback(queries.append)
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    store.writer.set_trace_callback(None)
    # 원본 메타데이터는 작업 시작 때 한 번만 읽고 작은 스레드 묶음 안에서 찾는다.
    scans = [
        q
        for q in queries
        if "substr(conversation_index, 13, 32)" in q or "instr(COALESCE(references_header" in q
    ]
    assert len(scans) <= 2
    okf = JobRunner(store, {OKF_RENDER: OkfRenderJob(tmp_path / "okf", batch_size=3)})
    jid = okf.submit(OKF_RENDER)
    assert okf.run(jid, max_batches=10) == JobState.RUNNING
    # 캐시를 잃는 프로세스 재시작 뒤에도 마지막에 모든 월별 목록을 복구한다.
    okf = JobRunner(store, {OKF_RENDER: OkfRenderJob(tmp_path / "okf", batch_size=3)})
    assert okf.run(jid) == JobState.DONE
    assert (tmp_path / "okf/threads/2024-01.md").is_file()
    assert "2024-01" in (tmp_path / "okf/threads/index.md").read_text("utf-8")
    store.close()


def test_mail_interpretation_visits_each_input_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = open_store(tmp_path)
    with store.batch() as conn:
        for mid in range(1, 26):
            conn.execute("INSERT INTO mail(id,subject,created_at) VALUES (?,'확인','2024-01-01')", (mid,))
            conn.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                " VALUES (?,'plain','확인했습니다.',2)",
                (mid,),
            )
    visits = []
    prunes = []
    original = service.mail_input
    original_prune = InterpretationWriter.prune

    def prune(writer):
        prunes.append(1)
        return original_prune(writer)

    def observe(conn, mid, state):
        visits.append(mid)
        return original(conn, mid, state)

    monkeypatch.setattr(service, "mail_input", observe)
    monkeypatch.setattr(InterpretationWriter, "prune", prune)
    runner = JobRunner(store, {MAILS: MailsJob(tmp_path / "okf", lambda *_: "indexed", None, batch_size=3)})
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    assert visits == list(range(1, 26))
    assert len(prunes) == 1
    store.close()


def test_okf_prunes_files_once_per_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.core.events import MAIL_NORMALIZED, publish

    store = open_store(tmp_path)
    with store.batch() as conn:
        for mid in range(1, 7):
            conn.execute("INSERT INTO mail(id,subject,created_at) VALUES (?,'확인','2024-01-01')", (mid,))
            publish(conn, MAIL_NORMALIZED, {"mail_id": mid})
        for mid in range(1, 7):
            publish(conn, MAIL_NORMALIZED, {"mail_id": mid})
    calls = []
    queries = []
    patterns = []
    original = OkfWriter._prune_files
    original_doc = OkfWriter._mail_doc
    rendered = []

    def document(writer, mid, rel, written):
        rendered.append(mid)
        return original_doc(writer, mid, rel, written)

    original_glob = Path.glob

    def glob(path, pattern, **kwargs):
        patterns.append(pattern)
        return original_glob(path, pattern, **kwargs)

    def observe(writer):
        calls.append(1)
        original(writer)

    monkeypatch.setattr(OkfWriter, "_prune_files", observe)
    monkeypatch.setattr(OkfWriter, "_mail_doc", document)
    monkeypatch.setattr(Path, "glob", glob)
    store.writer.set_trace_callback(queries.append)
    runner = JobRunner(store, {OKF_RENDER: OkfRenderJob(tmp_path / "okf", batch_size=2)})
    assert runner.run(runner.submit(OKF_RENDER)) == JobState.DONE
    assert len(calls) == 1
    assert rendered == list(range(1, 7))
    assert not any(".a*.md" in p for p in patterns)
    assert len([q for q in queries if "FROM body_block WHERE quoted_mail_id =" in q]) <= 1
    store.close()


def test_mail_interpretation_restart_rechecks_changed_earlier_input(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    with store.batch() as conn:
        for mid in (1, 2):
            conn.execute("INSERT INTO mail(id,subject,created_at) VALUES (?,'회신','2024-01-01')", (mid,))
            conn.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                " VALUES (?,'plain','확인했습니다.',2)",
                (mid,),
            )

    def runner():
        return JobRunner(store, {MAILS: MailsJob(tmp_path / "okf", lambda *_: "indexed", None, batch_size=1)})

    first = runner()
    jid = first.submit(MAILS)
    assert first.run(jid, max_batches=1) == JobState.RUNNING
    with store.batch() as conn:
        conn.execute("UPDATE mail_body SET new_body_md='변경했습니다.' WHERE mail_id=1")
    assert runner().run(jid) == JobState.DONE
    row = store.writer.execute("SELECT summary FROM mail_interpretation WHERE mail_id=1").fetchone()
    assert "변경했습니다" in row[0]
    store.close()


def test_triage_reads_owner_addresses_once_per_run(tmp_path: Path) -> None:
    from mailmgr.core.events import MAIL_NORMALIZED, publish

    store = open_store(tmp_path)
    with store.batch() as conn:
        for mid in range(1, 13):
            conn.execute("INSERT INTO mail(id,subject,created_at) VALUES (?,'업무','2024-01-01')", (mid,))
            publish(conn, MAIL_NORMALIZED, {"mail_id": mid})
    queries = []
    store.writer.set_trace_callback(queries.append)
    runner = JobRunner(store, {TRIAGE: TriageJob(None, batch_size=2)})
    assert runner.run(runner.submit(TRIAGE)) == JobState.DONE
    # 자동 감지 표시 이름도 읽으므로 주소 뒤의 열 목록에 결합하지 않는다.
    owner_queries = [q for q in queries if "SELECT DISTINCT m.sender_address" in q]
    assert len(owner_queries) == 1
    store.close()


def test_attachment_notifications_do_not_scan_all_references_per_blob(tmp_path: Path) -> None:
    from mailmgr.core.events import MAIL_TRIAGED, publish

    store = open_store(tmp_path)
    with store.batch() as conn:
        for mid in range(1, 13):
            digest = store.blobs.put(f"점검 기록 {mid}".encode())
            conn.execute("INSERT INTO mail(id,subject,created_at) VALUES (?,'점검','2024-01-01')", (mid,))
            conn.execute(
                "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method)"
                " VALUES (?,0,'점검.txt',?,'file')",
                (mid, digest),
            )
            publish(conn, MAIL_TRIAGED, {"mail_id": mid})
    queries = []
    store.writer.set_trace_callback(queries.append)
    runner = JobRunner(store, {EXTRACT: ExtractJob(store.blobs, lambda *_: "indexed", batch_size=2)})
    assert runner.run(runner.submit(EXTRACT)) == JobState.DONE
    assert len([q for q in queries if "SELECT mail_id FROM body_image WHERE blob_hash =" in q]) <= 1
    store.close()


def test_search_loads_file_names_once(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    with store.batch() as conn:
        for mid in range(1, 13):
            digest = f"{mid:064x}"
            conn.execute("INSERT INTO mail(id,subject,created_at) VALUES (?,'점검','2024-01-01')", (mid,))
            conn.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                " VALUES (?,'plain','설비 정기 점검 결과를 검토하고 회신 부탁드립니다.',2)",
                (mid,),
            )
            conn.execute(
                "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method)"
                " VALUES (?,0,'점검.txt',?,'file')",
                (mid, digest),
            )
            conn.execute(
                "INSERT INTO attachment_text(blob_hash,status,text_md,extractor,extractor_version,created_at)"
                " VALUES (?,'done','점검 기록','text',1,'2024-01-01')",
                (digest,),
            )
    queries = []
    store.writer.set_trace_callback(queries.append)
    job = IndexJob(FakeEmbedding(), lambda *_: "indexed", pin_embedding, GpuLease({}))
    assert len(job.sources(store.writer)) == 24
    assert len([q for q in queries if "SELECT filename FROM attachment WHERE blob_hash=" in q]) <= 1
    store.close()


def test_okf_rerenders_mail_changed_after_job_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """작업 중에 생긴 이벤트(예: 화면에서 바꾼 판정)는 같은 작업에서 이미 렌더한 메일이라도 다시 렌더한다."""
    from mailmgr.core.events import MAIL_NORMALIZED, publish

    store = open_store(tmp_path)
    with store.batch() as conn:
        for mid in range(1, 5):
            conn.execute("INSERT INTO mail(id,subject,created_at) VALUES (?,'확인','2024-01-01')", (mid,))
            publish(conn, MAIL_NORMALIZED, {"mail_id": mid})
        publish(conn, MAIL_NORMALIZED, {"mail_id": 1})  # 작업 전 중복 이벤트는 다시 렌더하지 않는다
    rendered: list[int] = []
    original_doc = OkfWriter._mail_doc

    def document(writer, mid, rel, written):
        rendered.append(mid)
        if rendered == [1, 2]:
            # 첫 묶음 처리 중 다른 쓰기가 메일 1을 바꿨다(렌더는 쓰기 트랜잭션 밖이라 바로 쓸 수 있다)
            with store.batch() as other:
                publish(other, MAIL_NORMALIZED, {"mail_id": 1})
        return original_doc(writer, mid, rel, written)

    monkeypatch.setattr(OkfWriter, "_mail_doc", document)
    runner = JobRunner(store, {OKF_RENDER: OkfRenderJob(tmp_path / "okf", batch_size=2)})
    assert runner.run(runner.submit(OKF_RENDER)) == JobState.DONE
    assert rendered == [1, 2, 3, 4, 1]
    store.close()


def test_okf_pruning_reuses_written_links_and_reads_other_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """재읽기 생략과 기존 문서·외부 변경의 참조 보존을 함께 확인한다."""
    store = open_store(tmp_path)
    root = tmp_path / "okf"
    files = root / "files/aa"
    files.mkdir(parents=True)
    for name in ("written", "existing", "changed", "orphan"):
        (files / name).write_bytes(b"file")
    with store.batch() as conn:
        conn.execute("INSERT INTO mail(id,subject,created_at) VALUES (1,'확인','2024-01-01T12:00:00Z')")
    writer = OkfWriter(store.writer, root)
    # 실제 작성 경로를 통해 링크 기억을 만든다.
    monkeypatch.setattr(writer, "_mail_doc", lambda *_: "[원본](../../files/aa/written)")
    writer.render_mail(1)
    generated = root / "mails/2024-01/m-000001.md"
    existing = root / "existing.md"
    existing.write_text("[원본](files/aa/existing)", encoding="utf-8")
    read = []
    original_read = Path.read_text

    def observe(path, *args, **kwargs):
        read.append(path)
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", observe)
    writer._prune_files()
    assert generated not in read
    assert existing in read
    assert (files / "written").exists() and (files / "existing").exists()
    assert not (files / "orphan").exists()
    # 작성한 뒤 바뀐 문서는 새 링크를 읽어야 한다.
    (files / "changed").write_bytes(b"file")
    generated.write_text("[새 원본](../../files/aa/changed)\n", encoding="utf-8")
    read.clear()
    writer._prune_files()
    assert generated in read
    assert (files / "changed").exists() and (files / "existing").exists()
    assert not (files / "written").exists()
    store.close()
