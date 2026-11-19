import os
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

from mailmgr.app.assembly import open_store, viewer_services
from mailmgr.core.config import default_config_store
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore, load_stage, save_stage
from mailmgr.core.ports import MailAttachment, MailBody, MailView
from mailmgr.features.interpretation.recent import RECENT, RecentJob, pending_mails
from mailmgr.features.interpretation.service import FILES, FilesJob
from mailmgr.features.search.query import SearchService
from mailmgr.features.search.service import _file_raw_input
from mailmgr.features.triage.service import current_state

from ..search.conftest import FakeEmbedding, add_mail, indexer, run_index


def test_existing_reading_summarized_next_window_preserves_original_and_indexes(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    digest = "a" * 64
    try:
        with store.batch() as conn:
            add_mail(conn, 1, body="측정 자료를 확인해 주세요.")
            conn.execute("INSERT INTO body_image VALUES(1,0,?,'cid')", (digest,))
            conn.execute("INSERT INTO image VALUES(?,'ok',800,600,0)", (digest,))
            conn.execute(
                "INSERT INTO image_text(blob_hash,status,text_md,description,created_at)"
                " VALUES(?,'done','원문 10kHz','측정 화면','2026-11-01')",
                (digest,),
            )
            conn.execute(
                "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method,mime)"
                " VALUES(1,0,'scope.png',?,'file','image/png')",
                (digest,),
            )
        # 먼저 요약 결과가 없는 상태의 완료 메일도 대기로 골라야 한다.
        from mailmgr.features.interpretation.service import mail_input

        value = mail_input(store.writer, 1, "indexed")
        # 이미지 첨부 설명은 미리 끝난 기존 DB 상태를 재현한다.
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO attachment_interpretation(blob_hash,status,description,created_at)"
                " VALUES(?,'done','첨부 설명','2026-11-01')",
                (digest,),
            )
        value = mail_input(store.writer, 1, "indexed")
        assert value is not None
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
                " VALUES(1,'done','기존 요약','body',?)",
                (value.input_hash,),
            )
        assert pending_mails(store.writer, current_state) == [1]
        gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs")
        gw.chat_factory = lambda ep, st, key: GenericFakeChatModel(
            messages=iter(
                [
                    "10kHz measurement"
                    if st.stage == "image_summary"
                    else '{"summary":"data","relations":[{"id":"img1","relation":"plot"},'
                    '{"id":"att1","relation":"file"}]}'
                ]
            )
        )
        outside = RecentJob(
            store.blobs, tmp_path / "okf", current_state, gw, clock=lambda: datetime(2026, 11, 12, 12)
        )
        runner = JobRunner(store, {RECENT: outside})
        assert runner.run(runner.submit(RECENT)) == JobState.DONE
        assert store.writer.execute("SELECT COUNT(*) FROM image_summary").fetchone()[0] == 0
        inside = RecentJob(
            store.blobs, tmp_path / "okf", current_state, gw, clock=lambda: datetime(2026, 11, 13, 3)
        )
        runner = JobRunner(store, {RECENT: inside})
        assert runner.run(runner.submit(RECENT)) == JobState.DONE
        row = store.writer.execute("SELECT * FROM image_summary").fetchone()
        assert row["status"] == "done" and 0 < len(row["summary"]) <= 100
        assert store.writer.execute("SELECT text_md FROM image_text").fetchone()[0] == "원문 10kHz"
        assert row["summary"] in _file_raw_input(store.writer, "image", digest, "scope.png")[3]
        embedding = FakeEmbedding()
        run_index(indexer(store, embedding)[0])
        result = SearchService(embedding).search(
            store.writer, "measurement", mode="keyword", rewrite=False, rerank=False
        )
        assert result["mail_ids"] == [1]
        assert any(row["summary"] in text for call in embedding.calls for text in call)
        assert pending_mails(store.writer, current_state) == []
        viewer, _, close = viewer_services(store)
        try:
            assert viewer.file_summary(digest) == row["summary"]
            metadata = viewer.metadata(
                MailView(
                    1,
                    "제목",
                    None,
                    None,
                    None,
                    None,
                    False,
                    MailBody("plain", "내용"),
                    attachments=(MailAttachment(1, "scope.png", 10, "image/png", digest, inline=True),),
                )
            )
            assert metadata["attachments"][0]["summary"] == row["summary"]
        finally:
            close()
        run = store.writer.execute("SELECT * FROM ai_run WHERE id=?", (row["ai_run_id"],)).fetchone()
        assert run["stage"] == "image_summary"
        assert run["prompt_version"] == load_stage(default_config_store(), "image_summary").prompt_version
    finally:
        store.close()


@pytest.mark.parametrize("reply", ["가" * 101, "두 줄\n요약", ""])
def test_invalid_image_summary_is_failed_without_overwriting_reading(tmp_path: Path, reply: str) -> None:
    store = open_store(tmp_path)
    try:
        digest = "b" * 64
        with store.batch() as conn:
            add_mail(conn, 1)
            conn.execute("INSERT INTO body_image VALUES(1,0,?,'cid')", (digest,))
            conn.execute("INSERT INTO image VALUES(?,'ok',800,600,0)", (digest,))
            conn.execute(
                "INSERT INTO image_text(blob_hash,status,text_md,description,created_at)"
                " VALUES(?,'done','원문','측정 화면','2026-11-01')",
                (digest,),
            )
        gw = LlmGateway(
            MemoryCredentialStore(),
            tmp_path / "logs",
            lambda *_: GenericFakeChatModel(messages=iter([reply] * 3)),
        )
        runner = JobRunner(store, {FILES: FilesJob(store.blobs, current_state, gw)})
        assert runner.run(runner.submit(FILES)) == JobState.DONE
        row = store.writer.execute("SELECT * FROM image_summary").fetchone()
        assert (row["status"], row["summary"], row["attempts"]) == ("failed", "", 3)
        assert store.writer.execute("SELECT text_md FROM image_text").fetchone()[0] == "원문"
        assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 1
    finally:
        store.close()


@pytest.mark.skipif(os.environ.get("MAILMGR_TEST_LLM") != "1", reason="로컬 LLM 옵트인")
def test_local_smallest_generative_model_image_summary(tmp_path: Path) -> None:
    """설치된 생성 모델 중 가장 작은 deepseek-r1:7b(4.68GB), 합성 자료만 사용한다."""
    store = open_store(tmp_path)
    try:
        digest = "c" * 64
        with store.batch() as conn:
            add_mail(conn, 1)
            conn.execute("INSERT INTO body_image VALUES(1,0,?,'cid')", (digest,))
            conn.execute("INSERT INTO image VALUES(?,'ok',800,600,0)", (digest,))
            conn.execute(
                "INSERT INTO image_text(blob_hash,status,text_md,description,created_at)"
                " VALUES(?,'done','주파수 10kHz, 측정 완료','공진 주파수 측정 차트','2026-11-01')",
                (digest,),
            )
            stage = load_stage(default_config_store(), "image_summary")
            save_stage(
                default_config_store(),
                replace(
                    stage,
                    model="deepseek-r1:7b",
                    num_ctx=4096,  # 출력 최대 토큰은 문맥 길이보다 작아야 한다(단계 검사)
                    max_tokens=2048,
                    timeout=120,
                    retries=0,
                    thinking=True,
                ),
            )
        gateway = LlmGateway(MemoryCredentialStore(), tmp_path / "logs")
        runner = JobRunner(store, {FILES: FilesJob(store.blobs, current_state, gateway)})
        assert runner.run(runner.submit(FILES)) == JobState.DONE
        row = store.writer.execute("SELECT * FROM image_summary").fetchone()
        assert row["status"] == "done" and 0 < len(row["summary"]) <= 100
        assert "10" in row["summary"]
    finally:
        store.close()
