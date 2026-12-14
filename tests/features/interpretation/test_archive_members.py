from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.core.config import ConfigStore
from mailmgr.core.events import MAIL_TRIAGED, publish
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
from mailmgr.core.store import Store, now_utc
from mailmgr.features.attachments.adapters.extract import EXTRACTOR_VERSION
from mailmgr.features.attachments.service import EXTRACT, ExtractJob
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
    thread_input,
)
from mailmgr.features.triage.service import current_state

from ..attachments.archive_fixtures import make_zip


def _seed_mail(store: Store, mid: int, zbytes: bytes, *, filename: str = "자료.zip") -> str:
    now = now_utc()
    h_zip = store.blobs.put(zbytes)
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO mail (id, subject, sender_name, sender_address, sent_at, received_at, created_at)"
            " VALUES (?, ?, '홍길동', 'hong@example.test', ?, ?, ?)",
            (mid, f"메일-{mid}", now, now, now),
        )
        conn.execute(
            "INSERT INTO mail_body (mail_id, body_source, new_body_md, signature_md, normalizer_version)"
            " VALUES (?, 'plain', ?, '', 1)",
            (mid, "압축 첨부를 검토해 주세요. 일정과 세부 내역을 확인 부탁드립니다. " * 6),
        )
        conn.execute(
            "INSERT INTO triage_result (mail_id, state, decided_by, decided_at)"
            " VALUES (?, 'indexed', 'rule', ?)",
            (mid, now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO thread (id, title, first_at, last_at) VALUES (?, ?, ?, ?)",
            (mid, f"스레드-{mid}", now, now),
        )
        conn.execute(
            "INSERT INTO thread_member (mail_id, thread_id, link_basis, depth) VALUES (?, ?, 'new', 0)",
            (mid, mid),
        )
        conn.execute(
            "INSERT INTO attachment (mail_id, ordinal, filename, mime, size, blob_hash, method, is_inline)"
            " VALUES (?, 0, ?, 'application/zip', ?, ?, 'file', 0)",
            (mid, filename, len(zbytes), h_zip),
        )
        publish(conn, MAIL_TRIAGED, {"mail_id": mid})
    return h_zip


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
                        if "INNER_MARKER_777" in str(payload):
                            return AIMessage("안파일설명_INNER777")
                        return AIMessage("압축목록설명")
                    if st.stage == VISION_STAGE:
                        return AIMessage("표\n설명: 그림")
                    if st.stage == MAIL_STAGE:
                        data = json.loads(payload)
                        return AIMessage(
                            json.dumps(
                                {
                                    "summary": f"요약:{data['title']}",
                                    "relations": [{"id": f["id"], "relation": "참고"} for f in data["files"]],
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
                                    "lines": [{"n": 1, "line": "공유함", "role": "info"}],
                                    "items": [],
                                }
                            )
                        )
                    return AIMessage("한 줄 요약")

            return _Fake(messages=iter([]))

        return LlmGateway(MemoryCredentialStore(), factory, config=config)


def test_member_interpreted_before_mail(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path / "config")
    store = Store(tmp_path / "data", config=config)
    store.migrate(MIGRATIONS)
    try:
        zbytes = make_zip([("sub/report.txt", b"INNER_MARKER_777 details", {})])
        _seed_mail(store, 1, zbytes)
        JobRunner(store, {EXTRACT: ExtractJob(store.blobs, current_state)}).run(
            JobRunner(store, {EXTRACT: ExtractJob(store.blobs, current_state)}).submit(EXTRACT)
        )
        rec = _Recorder()
        recent = RecentJob(
            store.blobs,
            tmp_path / "data/okf",
            current_state,
            rec.gateway(config),
            window=InterpretationWindow("00:00", "23:59"),
            clock=lambda: datetime(2026, 12, 14, 3, 0),
        )
        runner = JobRunner(store, {RECENT: recent})
        assert runner.run(runner.submit(RECENT)) == JobState.DONE

        stages = [stage for stage, _ in rec.calls]
        assert DESCRIPTION_STAGE in stages
        assert THREAD_STAGE in stages
        assert MAIL_STAGE in stages
        # 안 파일 설명이 카드와 메일 요약보다 먼저 실행된다.
        inner_idx = next(
            i
            for i, (st, p) in enumerate(rec.calls)
            if st == DESCRIPTION_STAGE and "INNER_MARKER_777" in str(p)
        )
        assert inner_idx < stages.index(THREAD_STAGE)
        assert inner_idx < stages.index(MAIL_STAGE)

        # 메일 요약 입력에 압축 안 파일 이름과 설명이 들어간다.
        mail_payload = json.loads(next(p for st, p in rec.calls if st == MAIL_STAGE))
        assert any(
            f["name"] == "자료.zip/sub/report.txt" and "안파일설명_INNER777" in f["content"]
            for f in mail_payload["files"]
        )
    finally:
        store.close()


def test_mail_not_waiting_on_unopened_members(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path / "config")
    store = Store(tmp_path / "data", config=config)
    store.migrate(MIGRATIONS)
    try:
        # 암호 파일 1개 + 6개(마지막 1개는 not_selected)
        entries = [("locked.txt", b"enc", {"encrypted": True})] + [
            (f"doc{i}.txt", f"body-{i}".encode(), {}) for i in range(6)
        ]
        zbytes = make_zip(entries)
        _seed_mail(store, 1, zbytes)
        ext_runner = JobRunner(store, {EXTRACT: ExtractJob(store.blobs, current_state)})
        assert ext_runner.run(ext_runner.submit(EXTRACT)) == JobState.DONE

        rec = _Recorder()
        recent = RecentJob(
            store.blobs,
            tmp_path / "data/okf",
            current_state,
            rec.gateway(config),
            window=InterpretationWindow("00:00", "23:59"),
            clock=lambda: datetime(2026, 12, 14, 3, 0),
        )
        runner = JobRunner(store, {RECENT: recent})
        assert runner.run(runner.submit(RECENT)) == JobState.DONE

        assert (
            store.writer.execute("SELECT status FROM mail_interpretation WHERE mail_id=1").fetchone()[0]
            == "done"
        )
        # not_selected 파일(doc5.txt)은 해석되지 않는다.
        not_sel_hash = store.writer.execute(
            "SELECT member_hash FROM archive_member WHERE status='not_selected'"
        ).fetchone()[0]
        assert (
            store.writer.execute(
                "SELECT 1 FROM attachment_interpretation WHERE blob_hash=?", (not_sel_hash,)
            ).fetchone()
            is None
        )
    finally:
        store.close()


def test_member_fingerprint_untouched(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path / "config")
    store = Store(tmp_path / "data", config=config)
    store.migrate(MIGRATIONS)
    try:
        zbytes = make_zip([("inside.txt", b"INNER_MARKER_777", {})])
        h_zip = _seed_mail(store, 1, zbytes)
        now = now_utc()
        # 압축 열기 전(master) 상태: zip은 unsupported, 이미 해석 완료된 메일·카드
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO attachment_text"
                " (blob_hash, status, text_md, extractor, extractor_version, created_at, detected_type)"
                " VALUES (?, 'unsupported', '', 'none', ?, ?, 'unknown')",
                (h_zip, EXTRACTOR_VERSION, now),
            )
            last_ev = conn.execute("SELECT COALESCE(MAX(id), 0) FROM event").fetchone()[0]
            conn.execute("INSERT OR REPLACE INTO event_cursor VALUES ('attachments', ?)", (last_ev,))

        rec = _Recorder()
        gw = rec.gateway(config)
        interp_runner = JobRunner(
            store,
            {
                FILES: FilesJob(store.blobs, current_state, gw),
                CARDS: ThreadCardsJob(tmp_path / "data/okf", current_state, gw),
                MAILS: MailsJob(tmp_path / "data/okf", current_state, gw),
            },
        )
        assert interp_runner.run(interp_runner.submit(FILES)) == JobState.DONE
        assert interp_runner.run(interp_runner.submit(CARDS)) == JobState.DONE
        assert interp_runner.run(interp_runner.submit(MAILS)) == JobState.DONE

        mail_before = mail_input(store.writer, 1, "indexed")
        card_before = thread_input(store.writer, 1, current_state, ())
        assert mail_before is not None and card_before is not None

        # 압축을 열어 안 파일(archive_member)이 생겨도 이미 해석된 메일·카드의 지문은 바뀌지 않는다.
        # (zip 자체의 attachment_text가 바뀌더라도 mail_files의 text_document 여부 변화만 확인하기 위해
        #  여기서는 archive/archive_member 행 추가에 따른 지문 불변을 검증한다)
        m_hash = store.blobs.put(b"INNER_MARKER_777")
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO archive"
                " (blob_hash, kind, status, depth, member_count, opener_version, created_at)"
                " VALUES (?, 'zip', 'ok', 0, 1, 1, ?)",
                (h_zip, now),
            )
            conn.execute(
                "INSERT INTO archive_member (archive_hash, ordinal, path, member_hash, size, status)"
                " VALUES (?, 0, 'inside.txt', ?, 16, 'ok')",
                (h_zip, m_hash),
            )
            conn.execute(
                "INSERT INTO attachment_text"
                " (blob_hash, status, text_md, extractor, extractor_version, created_at)"
                " VALUES (?, 'done', 'INNER_MARKER_777', 'text', 1, ?)",
                (m_hash, now),
            )
            conn.execute(
                "INSERT INTO attachment_interpretation (blob_hash, status, description, created_at)"
                " VALUES (?, 'done', '안파일설명_INNER777', ?)",
                (m_hash, now),
            )

        mail_after = mail_input(store.writer, 1, "indexed")
        card_after = thread_input(store.writer, 1, current_state, ())
        assert mail_after is not None and card_after is not None
        assert mail_after.input_hash == mail_before.input_hash
        assert card_after.input_hash == card_before.input_hash
        assert pending_work(store.writer, current_state, ()) == []
    finally:
        store.close()
