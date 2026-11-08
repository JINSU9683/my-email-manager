from __future__ import annotations

import io
from pathlib import Path

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from PIL import Image

from mailmgr.app.assembly import open_store
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
from mailmgr.core.store import now_utc
from mailmgr.features.interpretation.service import FILES, MAILS, FilesJob, MailsJob


def test_file_retry_resolves_failures_and_leaves_successful_files_untouched(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    stream = io.BytesIO()
    Image.new("RGB", (100, 100), "blue").save(stream, format="PNG")
    blob = store.blobs.put(stream.getvalue())
    with store.batch() as conn:
        conn.execute("INSERT INTO mail(subject,created_at) VALUES ('그림',?)", (now_utc(),))
        conn.execute("INSERT INTO body_image(mail_id,seq,blob_hash,origin) VALUES (1,0,?,'cid')", (blob,))
        conn.execute("INSERT INTO image VALUES (?,'ok',100,100,0)", (blob,))
    replies = iter([AIMessage("no image")] * 3 + [AIMessage("그림 속 글자\n설명: 파란 그림")])
    model = GenericFakeChatModel(messages=replies)
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda *_: model)
    job = FilesJob(store.blobs, lambda *_: "indexed", gw)
    runner = JobRunner(store, {FILES: job})
    assert runner.run(runner.submit(FILES)) == JobState.DONE
    assert store.writer.execute("SELECT status FROM image_text").fetchone()[0] == "refused"
    assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 1
    assert runner.run(runner.submit(FILES, {"retry_failed": True})) == JobState.DONE
    assert store.writer.execute("SELECT status FROM image_text").fetchone()[0] == "done"
    assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 0
    runs = store.writer.execute("SELECT COUNT(*) FROM ai_run").fetchone()[0]
    assert runner.run(runner.submit(FILES, {"retry_failed": True})) == JobState.DONE
    assert store.writer.execute("SELECT COUNT(*) FROM ai_run").fetchone()[0] == runs == 4
    store.close()


def test_mail_retry_failed_again_terminates_and_can_later_succeed(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    with store.batch() as conn:
        conn.execute("INSERT INTO mail(subject,created_at) VALUES ('긴 메일',?)", (now_utc(),))
        conn.execute(
            "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
            " VALUES (1,'plain',?,1)",
            ("업무 자료 " * 50,),
        )
    replies = iter([AIMessage("invalid")] * 6 + [AIMessage('{"summary":"요약","relations":[]}')])
    model = GenericFakeChatModel(messages=replies)
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda *_: model)
    runner = JobRunner(store, {MAILS: MailsJob(tmp_path / "okf", lambda *_: "indexed", gw)})
    first = runner.submit(MAILS)
    assert runner.run(first) == JobState.DONE
    retry = runner.submit(MAILS, {"retry_failed": True})
    assert runner.run(retry) == JobState.DONE
    assert store.writer.execute("SELECT progress_done FROM job WHERE id=?", (retry,)).fetchone()[0] == 1
    assert store.writer.execute("SELECT status FROM mail_interpretation").fetchone()[0] == "failed"
    assert runner.run(runner.submit(MAILS, {"retry_failed": True})) == JobState.DONE
    assert (
        store.writer.execute("SELECT status,summary FROM mail_interpretation").fetchone()["summary"] == "요약"
    )
    assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 0
    store.close()
