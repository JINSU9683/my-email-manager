from __future__ import annotations

import io
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from PIL import Image

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.core.config import ConfigStore
from mailmgr.core.file_skip import SkipRule
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
from mailmgr.core.store import Store, now_utc
from mailmgr.features.interpretation.domain.window import InterpretationWindow
from mailmgr.features.interpretation.recent import RECENT, RecentJob, pending_work
from mailmgr.features.interpretation.service import (
    DESCRIPTION_STAGE,
    FILES,
    MAIL_STAGE,
    MAILS,
    VISION_STAGE,
    FilesJob,
    MailsJob,
    mail_input,
)
from mailmgr.features.interpretation.thread_cards import (
    CARDS,
    THREAD_STAGE,
    ThreadCardsJob,
    is_pending,
    thread_input,
)
from mailmgr.features.triage.service import current_state


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (300, 300), "blue").save(buf, format="PNG")
    return buf.getvalue()


def _seed_mail(
    store: Store,
    mid: int,
    *,
    thread_id: int | None = None,
    body: str = "프로젝트 일정과 예산 검토를 요청하는 충분히 긴 업무 본문입니다. " * 10,
) -> None:
    now = now_utc()
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO mail (id, subject, sender_name, sender_address, sent_at, received_at, created_at)"
            " VALUES (?, ?, '홍길동', 'hong@example.test', ?, ?, ?)",
            (mid, f"메일-{mid}", now, now, now),
        )
        conn.execute(
            "INSERT INTO mail_body (mail_id, body_source, new_body_md, normalizer_version)"
            " VALUES (?, 'plain', ?, 1)",
            (mid, body),
        )
        conn.execute(
            "INSERT INTO triage_result (mail_id, state, decided_by, decided_at)"
            " VALUES (?, 'indexed', 'rule', ?)",
            (mid, now),
        )
        if thread_id is not None:
            conn.execute(
                "INSERT OR IGNORE INTO thread (id, title, first_at, last_at) VALUES (?, ?, ?, ?)",
                (thread_id, f"스레드-{thread_id}", now, now),
            )
            conn.execute(
                "INSERT INTO thread_member (mail_id, thread_id, link_basis, depth) VALUES (?, ?, 'new', 0)",
                (mid, thread_id),
            )


def _add_attachment(
    store: Store,
    mid: int,
    ordinal: int,
    filename: str,
    data: bytes,
    *,
    text_md: str | None = None,
    is_image: bool = False,
) -> str:
    digest = store.blobs.put(data)
    now = now_utc()
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO attachment (mail_id, ordinal, filename, mime, size, blob_hash, method, is_inline)"
            " VALUES (?, ?, ?, 'application/octet-stream', ?, ?, 'file', 0)",
            (mid, ordinal, filename, len(data), digest),
        )
        if is_image:
            conn.execute(
                "INSERT OR IGNORE INTO image (blob_hash, status, width, height, is_decorative)"
                " VALUES (?, 'ok', 300, 300, 0)",
                (digest,),
            )
        elif text_md is not None:
            conn.execute(
                "INSERT OR IGNORE INTO attachment_text"
                " (blob_hash, status, text_md, extractor, extractor_version, created_at)"
                " VALUES (?, 'done', ?, 'test', 1, ?)",
                (digest, text_md, now),
            )
    return digest


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def gateway(self, config: ConfigStore) -> LlmGateway:
        recorder = self

        def factory(ep: Any, st: Any, key: Any) -> GenericFakeChatModel:
            class _Fake(GenericFakeChatModel):
                def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                    payload = input[-1].content
                    recorder.calls.append((st.stage, payload))
                    if st.stage == DESCRIPTION_STAGE:
                        return AIMessage(f"설명:{payload[:30]}")
                    if st.stage == VISION_STAGE:
                        return AIMessage("표 내용\n설명: 그림 설명")
                    if st.stage == MAIL_STAGE:
                        data = json.loads(payload)
                        return AIMessage(
                            json.dumps(
                                {
                                    "summary": f"요약:{data['title']}",
                                    "relations": [
                                        {"id": f["id"], "relation": "참고 자료"} for f in data["files"]
                                    ],
                                }
                            )
                        )
                    if st.stage == THREAD_STAGE:
                        return AIMessage(
                            json.dumps(
                                {
                                    "summary": "스레드 요약",
                                    "state": "진행 중",
                                    "state_n": 1,
                                    "state_quote": "검토",
                                    "lines": [{"n": 1, "line": "요청함", "role": "request"}],
                                    "items": [],
                                }
                            )
                        )
                    return AIMessage("한 줄 요약")

            return _Fake(messages=iter([]))

        return LlmGateway(MemoryCredentialStore(), factory, config=config)


def test_skipped_file_not_interpreted(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path / "config")
    store = Store(tmp_path / "data", config=config)
    store.migrate(MIGRATIONS)
    try:
        _seed_mail(store, 1)
        h_xlsx = _add_attachment(store, 1, 0, "cost.xlsx", b"xlsx", text_md="비밀 단가표")
        h_txt = _add_attachment(store, 1, 1, "note.txt", b"txt", text_md="일반 메모")
        rec = _Recorder()
        rule = SkipRule(frozenset({"xlsx"}))
        job = FilesJob(store.blobs, current_state, rec.gateway(config), skip=rule)
        runner = JobRunner(store, {FILES: job})
        assert runner.run(runner.submit(FILES)) == JobState.DONE

        assert (
            store.writer.execute(
                "SELECT 1 FROM attachment_interpretation WHERE blob_hash=?", (h_xlsx,)
            ).fetchone()
            is None
        )
        assert (
            store.writer.execute(
                "SELECT status FROM attachment_interpretation WHERE blob_hash=?", (h_txt,)
            ).fetchone()[0]
            == "done"
        )
        assert all("비밀 단가표" not in str(payload) for _, payload in rec.calls)
    finally:
        store.close()


def test_mail_not_waiting_on_skipped_file(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path / "config")
    store = Store(tmp_path / "data", config=config)
    store.migrate(MIGRATIONS)
    try:
        _seed_mail(store, 1, thread_id=1)
        # png를 뺀 상태라 추출(image/attachment_text 행)조차 없는 이미지 첨부 하나뿐인 메일
        _add_attachment(store, 1, 0, "photo.png", _png_bytes())
        rec = _Recorder()
        rule = SkipRule(frozenset({"png"}))
        recent = RecentJob(
            store.blobs,
            tmp_path / "data/okf",
            current_state,
            rec.gateway(config),
            window=InterpretationWindow("00:00", "23:59"),
            clock=lambda: datetime(2026, 12, 14, 3, 0),
            skip=rule,
        )
        runner = JobRunner(store, {RECENT: recent})
        assert runner.run(runner.submit(RECENT)) == JobState.DONE

        row = store.writer.execute("SELECT status FROM mail_interpretation WHERE mail_id=1").fetchone()
        assert row is not None and row[0] == "done"
        assert not any(stage in {VISION_STAGE, DESCRIPTION_STAGE} for stage, _ in rec.calls)
    finally:
        store.close()


def test_skipped_file_left_out_of_input_text(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path / "config")
    store = Store(tmp_path / "data", config=config)
    store.migrate(MIGRATIONS)
    try:
        _seed_mail(store, 1, thread_id=1)
        h_xlsx = _add_attachment(store, 1, 0, "cost.xlsx", b"xlsx", text_md="원가")
        h_txt = _add_attachment(store, 1, 1, "note.txt", b"txt", text_md="메모")
        # 이미 해석 결과가 DB에 있는 상태에서도, 뺀 확장자는 메일·카드 입력 글에서 빠진다.
        now = now_utc()
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO attachment_interpretation (blob_hash, status, description, created_at)"
                " VALUES (?, 'done', 'XLSX_SECRET_DESC', ?)",
                (h_xlsx, now),
            )
            conn.execute(
                "INSERT INTO attachment_interpretation (blob_hash, status, description, created_at)"
                " VALUES (?, 'done', 'TXT_NORMAL_DESC', ?)",
                (h_txt, now),
            )

        rec = _Recorder()
        rule = SkipRule(frozenset({"xlsx"}))
        mails_job = MailsJob(tmp_path / "data/okf", current_state, rec.gateway(config), skip=rule)
        runner = JobRunner(store, {MAILS: mails_job})
        assert runner.run(runner.submit(MAILS)) == JobState.DONE

        mail_calls = [payload for stage, payload in rec.calls if stage == MAIL_STAGE]
        assert len(mail_calls) == 1
        assert "XLSX_SECRET_DESC" not in mail_calls[0]
        assert "TXT_NORMAL_DESC" in mail_calls[0]

        card = thread_input(store.writer, 1, current_state, (), skipped=rule.skipped_hashes(store.writer))
        assert card is not None
        member_files = card.members[0].files
        assert all("XLSX_SECRET_DESC" not in desc for _, desc in member_files)
        assert any("TXT_NORMAL_DESC" in desc for _, desc in member_files)
    finally:
        store.close()


def test_fingerprint_unchanged_by_skip(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path / "config")
    store = Store(tmp_path / "data", config=config)
    store.migrate(MIGRATIONS)
    try:
        _seed_mail(store, 1, thread_id=1)
        _add_attachment(store, 1, 0, "cost.xlsx", b"xlsx", text_md="원가표")
        rec = _Recorder()
        gw = rec.gateway(config)
        # 거르기 없이 파일·카드·메일 해석을 모두 끝낸다.
        runner = JobRunner(
            store,
            {
                FILES: FilesJob(store.blobs, current_state, gw),
                CARDS: ThreadCardsJob(tmp_path / "data/okf", current_state, gw),
                MAILS: MailsJob(tmp_path / "data/okf", current_state, gw),
            },
        )
        assert runner.run(runner.submit(FILES)) == JobState.DONE
        assert runner.run(runner.submit(CARDS)) == JobState.DONE
        assert runner.run(runner.submit(MAILS)) == JobState.DONE

        mail_before = mail_input(store.writer, 1, "indexed")
        card_before = thread_input(store.writer, 1, current_state, ())
        assert mail_before is not None and card_before is not None

        # xlsx를 빼도 이미 해석된 메일·카드의 지문이 그대로이며 다시 해석 대상이 아니다.
        rule = SkipRule(frozenset({"xlsx"}))
        skipped = rule.skipped_hashes(store.writer)
        mail_after = mail_input(store.writer, 1, "indexed", skipped=skipped)
        card_after = thread_input(store.writer, 1, current_state, (), skipped=skipped)
        assert mail_after is not None and card_after is not None
        assert mail_after.input_hash == mail_before.input_hash
        assert card_after.input_hash == card_before.input_hash
        assert is_pending(store.writer, card_after) is False
        assert pending_work(store.writer, current_state, (), skipped=skipped) == []
    finally:
        store.close()


def test_reenable_reinterprets_only_affected_mails(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path / "config")
    store = Store(tmp_path / "data", config=config)
    store.migrate(MIGRATIONS)
    try:
        _seed_mail(store, 1, thread_id=1)
        _seed_mail(store, 2, thread_id=2)
        h_xlsx = _add_attachment(store, 1, 0, "cost.xlsx", b"xlsx", text_md="원가표 내용")
        rec = _Recorder()
        gw = rec.gateway(config)

        # xlsx 뺀 상태로 메일 1(xlsx 있음)·메일 2(없음)를 해석
        rule_skip = SkipRule(frozenset({"xlsx"}))
        runner1 = JobRunner(
            store,
            {
                FILES: FilesJob(store.blobs, current_state, gw, skip=rule_skip),
                MAILS: MailsJob(tmp_path / "data/okf", current_state, gw, skip=rule_skip),
            },
        )
        assert runner1.run(runner1.submit(FILES)) == JobState.DONE
        assert runner1.run(runner1.submit(MAILS)) == JobState.DONE
        rec.calls.clear()

        # xlsx를 다시 켬 → 파일 해석 뒤 메일 1만 다시 해석, 메일 2는 건드리지 않는다.
        runner2 = JobRunner(
            store,
            {
                FILES: FilesJob(store.blobs, current_state, gw),
                MAILS: MailsJob(tmp_path / "data/okf", current_state, gw),
            },
        )
        assert runner2.run(runner2.submit(FILES)) == JobState.DONE
        assert (
            store.writer.execute(
                "SELECT status FROM attachment_interpretation WHERE blob_hash=?", (h_xlsx,)
            ).fetchone()[0]
            == "done"
        )
        assert runner2.run(runner2.submit(MAILS)) == JobState.DONE

        reinterpreted_titles = [
            json.loads(payload)["title"] for stage, payload in rec.calls if stage == MAIL_STAGE
        ]
        assert reinterpreted_titles == ["메일-1"]
    finally:
        store.close()
