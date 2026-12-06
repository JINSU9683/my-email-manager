from __future__ import annotations

import io
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from PIL import Image

from mailmgr.app.assembly import open_store
from mailmgr.app.interpretation import load_schedule
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.llm import LlmGateway, LlmUnavailable, MemoryCredentialStore
from mailmgr.core.store import Store
from mailmgr.features.interpretation.domain.window import InterpretationSchedule, InterpretationWindow
from mailmgr.features.interpretation.recent import RECENT, RecentJob, pending_mails
from mailmgr.features.interpretation.service import (
    DESCRIPTION_STAGE,
    IMAGE_SUMMARY_STAGE,
    MAIL_STAGE,
    VISION_STAGE,
)


@pytest.mark.parametrize(
    ("start", "end", "at", "inside", "ending"),
    [
        ("02:00", "07:00", "2026-11-09T01:59:59", False, None),
        ("02:00", "07:00", "2026-11-09T02:00:00", True, "2026-11-09T07:00:00"),
        ("02:00", "07:00", "2026-11-09T06:59:59", True, "2026-11-09T07:00:00"),
        ("02:00", "07:00", "2026-11-09T07:00:00", False, None),
        ("22:00", "05:00", "2026-11-09T22:00:00", True, "2026-11-10T05:00:00"),
        ("22:00", "05:00", "2026-11-10T04:59:59", True, "2026-11-10T05:00:00"),
        ("22:00", "05:00", "2026-11-10T05:00:00", False, None),
        ("22:00", "05:00", "2026-11-09T21:59:59", False, None),
    ],
)
def test_window(start: str, end: str, at: str, inside: bool, ending: str | None) -> None:
    window = InterpretationWindow(start, end)
    now = datetime.fromisoformat(at)
    assert window.contains(now) is inside
    assert window.ends_at(now) == (datetime.fromisoformat(ending) if ending else None)


def test_weekly_window_counts_sunday_to_monday_overlap_once() -> None:
    schedule = InterpretationSchedule(
        weekday=InterpretationWindow("02:00", "07:00"),
        weekend=InterpretationWindow("22:00", "05:00"),
    )
    assert schedule.contains(datetime(2026, 11, 16, 1))
    assert schedule.contains(datetime(2026, 11, 16, 6))
    assert not schedule.contains(datetime(2026, 11, 16, 7))
    assert schedule.weekly_seconds == 36 * 60 * 60


@pytest.mark.parametrize(
    "start,end",
    [
        ("2:00", "07:00"),
        ("24:00", "05:00"),
        ("02:60", "05:00"),
        ("02:00:00", "05:00"),
        ("02:00", "02:00"),
        ("xx", "07:00"),
    ],
)
def test_invalid_window(start: str, end: str) -> None:
    with pytest.raises(ValueError):
        InterpretationWindow(start, end)


def add_mail(
    store: Store, mid: int, received: str | None, *, sent: str | None = None, file: bool = False
) -> str | None:
    with store.batch() as c:
        c.execute(
            "INSERT INTO mail(id,subject,received_at,sent_at,created_at) VALUES (?,?,?,?,?)",
            (mid, str(mid), received, sent, "2026-11-09"),
        )
        c.execute(
            "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
            " VALUES (?,'plain',?,1)",
            (mid, "업무 자료 " * 50),
        )
        if not file:
            return None
        blob = store.blobs.put(str(mid).encode())
        c.execute(
            "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method) VALUES (?,0,?,?,'file')",
            (mid, f"{mid}.txt", blob),
        )
        c.execute(
            "INSERT INTO attachment_text(blob_hash,status,text_md,extractor,extractor_version,created_at)"
            " VALUES (?,'done',?,'test',1,'2026-11-09')",
            (blob, str(mid)),
        )
        return blob


class Clock:
    now = datetime(2026, 11, 9, 3)

    def __call__(self) -> datetime:
        return self.now


class Models:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.calls: list[tuple[str, int]] = []
        self.stop_after: int | None = None

    def __call__(self, ep: Any, st: Any, key: Any) -> GenericFakeChatModel:
        owner = self

        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                if st.stage == DESCRIPTION_STAGE:
                    mid = int(input[-1].content.split("\n")[1])
                    reply = "첨부 설명"
                else:
                    value = json.loads(input[-1].content)
                    mid = int(value["title"])
                    reply = json.dumps(
                        {
                            "summary": "요약",
                            "relations": [
                                {"id": ref["id"], "relation": "관련 자료"} for ref in value["files"]
                            ],
                        }
                    )
                owner.calls.append((st.stage, mid))
                if len(owner.calls) == owner.stop_after:
                    owner.clock.now = datetime(2026, 11, 9, 7)
                return AIMessage(reply)

        return Model(messages=iter([]))


def recent(store: Store, clock: Clock, fake: Models) -> JobRunner:
    gw = LlmGateway(MemoryCredentialStore(), fake)
    return JobRunner(
        store, {RECENT: RecentJob(store.blobs, store.data_dir / "okf", lambda *_: "indexed", gw, clock=clock)}
    )


def stats(store: Store, jid: int) -> dict[str, Any]:
    return json.loads(
        store.writer.execute("SELECT cursor FROM job_checkpoint WHERE job_id=?", (jid,)).fetchone()[0]
    )


@pytest.mark.parametrize(
    ("at", "inside"),
    [
        ("2026-11-13T21:59", False),  # 금요일: 주말 시간대를 앞당기지 않는다.
        ("2026-11-13T22:00", True),
        ("2026-11-14T04:59", True),  # 토요일: 금요일 밤 구간이 이어진다.
        ("2026-11-14T05:00", False),
        ("2026-11-14T09:00", True),  # 토요일: 주말 시간대를 시작한다.
        ("2026-11-15T16:00", False),
        ("2026-11-16T04:59", False),  # 월요일: 일요일에 자정을 넘긴 구간이 없었다.
    ],
)
def test_recent_uses_weekly_schedule(tmp_path: Path, at: str, inside: bool) -> None:
    store = open_store(tmp_path)
    try:
        store.config.set(
            "interpretation.window",
            {"weekday": {"start": "22:00", "end": "05:00"}, "weekend": {"start": "09:00", "end": "16:00"}},
        )
        clock = Clock()
        clock.now = datetime.fromisoformat(at)
        add_mail(store, 1, "2026-11-09")
        fake = Models(clock)
        gateway = LlmGateway(MemoryCredentialStore(), fake)
        job = RecentJob(
            store.blobs,
            tmp_path / "okf",
            lambda *_: "indexed",
            gateway,
            window=load_schedule(store.config),
            clock=clock,
        )
        runner = JobRunner(store, {RECENT: job})
        jid = runner.submit(RECENT)
        assert runner.run(jid) == JobState.DONE
        assert stats(store, jid)["deferred"] is (not inside)
        assert bool(fake.calls) is inside
    finally:
        store.close()


def test_recent_received_then_sent_then_id_and_changed_input(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    try:
        for mid, received, sent in [
            (1, "2026-11-01", None),
            (2, None, "2026-11-08"),
            (3, "2026-11-07", "2026-11-09"),
            (4, "2026-11-08", None),
        ]:
            add_mail(store, mid, received, sent=sent)
        clock = Clock()
        fake = Models(clock)
        runner = recent(store, clock, fake)
        jid = runner.submit(RECENT)
        assert runner.run(jid) == JobState.DONE
        assert fake.calls == [(MAIL_STAGE, m) for m in [4, 2, 3, 1]]
        assert stats(store, jid)["remaining_mails"] == 0
        assert stats(store, jid)["processed_mails"] == 4
        assert runner.run(runner.submit(RECENT)) == JobState.DONE
        assert len(fake.calls) == 4
        store.writer.execute("UPDATE mail_body SET new_body_md=new_body_md || '변경' WHERE mail_id=1")
        assert runner.run(runner.submit(RECENT)) == JobState.DONE
        assert fake.calls[-1] == (MAIL_STAGE, 1) and len(fake.calls) == 5
    finally:
        store.close()


def test_mails_before_start_date_are_not_interpreted(tmp_path: Path) -> None:
    """가져오기 시작일: 기간 밖 메일(이른 메일·날짜 없는 메일)은 해석하지 않고 남은 수에도 세지 않는다."""
    store = open_store(tmp_path)
    try:
        add_mail(store, 1, "2026-11-01T00:00:00Z")
        add_mail(store, 2, "2026-11-08T00:00:00Z")
        add_mail(store, 3, None)
        clock = Clock()
        fake = Models(clock)
        gw = LlmGateway(MemoryCredentialStore(), fake)
        job = RecentJob(
            store.blobs,
            store.data_dir / "okf",
            lambda *_: "indexed",
            gw,
            clock=clock,
            cutoff=lambda: "2026-11-05T00:00:00Z",
        )
        runner = JobRunner(store, {RECENT: job})
        jid = runner.submit(RECENT)
        assert runner.run(jid) == JobState.DONE
        assert fake.calls == [(MAIL_STAGE, 2)]
        assert stats(store, jid)["remaining_mails"] == 0
    finally:
        store.close()


@pytest.mark.slow
def test_batches_files_before_mails_without_touching_next_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.features.interpretation.okf import InterpretationWriter

    store = open_store(tmp_path)
    try:
        for mid in range(1, 52):
            add_mail(store, mid, "2026-11-09", file=True)
        clock = Clock()
        fake = Models(clock)
        runner = recent(store, clock, fake)
        maintenance = []
        for name in ("indexes", "prune"):
            original = getattr(InterpretationWriter, name)

            def counted(writer: Any, _original: Any = original, _name: str = name) -> Any:
                maintenance.append(_name)
                return _original(writer)

            monkeypatch.setattr(InterpretationWriter, name, counted)
        jid = runner.submit(RECENT)
        assert runner.run(jid, max_batches=1) == JobState.RUNNING
        assert {mid for stage, mid in fake.calls[:50] if stage == DESCRIPTION_STAGE} == set(range(2, 52))
        assert fake.calls[50:] == [(MAIL_STAGE, m) for m in range(51, 1, -1)]
        assert pending_mails(store.writer, lambda *_: "indexed") == [1]
        assert maintenance == []
        assert runner.run(jid) == JobState.DONE
        assert fake.calls[-2:] == [(DESCRIPTION_STAGE, 1), (MAIL_STAGE, 1)]
        assert maintenance == ["prune", "indexes"]
    finally:
        store.close()


@pytest.mark.parametrize("stop_after", [0, 1, 3, 4])
def test_window_deferred_and_resumed_without_duplicates(tmp_path: Path, stop_after: int) -> None:
    store = open_store(tmp_path)
    try:
        for mid in range(1, 4):
            add_mail(store, mid, "2026-11-09", file=True)
        clock = Clock()
        fake = Models(clock)
        fake.stop_after = stop_after or None
        if not stop_after:
            clock.now = datetime(2026, 11, 9, 12)
        runner = recent(store, clock, fake)
        first = runner.submit(RECENT)
        assert runner.run(first) == JobState.DONE
        assert len(fake.calls) == stop_after
        assert stats(store, first)["deferred"] is True
        assert stats(store, first)["remaining_mails"] == 3 - max(0, stop_after - 3)
        assert stats(store, first)["processed_mails"] == max(0, stop_after - 3)
        clock.now = datetime(2026, 11, 10, 3)
        assert runner.run(runner.submit(RECENT)) == JobState.DONE
        assert len(fake.calls) == 6
        assert [mid for stage, mid in fake.calls if stage == MAIL_STAGE] == [3, 2, 1]
    finally:
        store.close()


def test_shared_images_vision_before_descriptions_and_mails(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    calls: list[str] = []
    try:
        stream = io.BytesIO()
        Image.new("RGB", (300, 300), "blue").save(stream, format="PNG")
        blob = store.blobs.put(stream.getvalue())
        for mid in (1, 2):
            add_mail(store, mid, "2026-11-09", file=True)
            with store.batch() as c:
                c.execute("UPDATE attachment SET blob_hash=? WHERE mail_id=?", (blob, mid))
                c.execute(
                    "INSERT INTO body_image(mail_id,seq,blob_hash,origin) VALUES (?,0,?,'cid')", (mid, blob)
                )
        store.writer.execute("INSERT INTO image VALUES (?,'ok',300,300,0)", (blob,))
        fake = Models(Clock())

        def models(ep: Any, st: Any, key: Any) -> Any:
            calls.append(st.stage)
            if st.stage == VISION_STAGE:
                return GenericFakeChatModel(messages=iter([AIMessage("글자\n설명: 파란 그림")]))
            if st.stage == DESCRIPTION_STAGE:
                return GenericFakeChatModel(messages=iter([AIMessage("파란 그림 첨부")]))
            if st.stage == IMAGE_SUMMARY_STAGE:
                return GenericFakeChatModel(messages=iter([AIMessage("파란 그림")]))
            return fake(ep, st, key)

        gw = LlmGateway(MemoryCredentialStore(), models)
        job = RecentJob(store.blobs, tmp_path / "okf", lambda *_: "indexed", gw, clock=Clock())
        runner = JobRunner(store, {RECENT: job})
        assert runner.run(runner.submit(RECENT)) == JobState.DONE
        assert calls == [VISION_STAGE, IMAGE_SUMMARY_STAGE, DESCRIPTION_STAGE, MAIL_STAGE, MAIL_STAGE]
        assert store.writer.execute("SELECT COUNT(*) FROM image_text").fetchone()[0] == 1
    finally:
        store.close()


def test_unavailable_is_job_failure_without_item_failure(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    try:
        add_mail(store, 1, "2026-11-09")

        def unavailable(*_: Any) -> Any:
            raise LlmUnavailable("시험 연결 불가")

        gw = LlmGateway(MemoryCredentialStore(), unavailable)
        releases = []
        runner = JobRunner(
            store,
            {
                RECENT: RecentJob(
                    store.blobs,
                    tmp_path / "okf",
                    lambda *_: "indexed",
                    gw,
                    lambda c, stage: releases.append(stage),
                    clock=Clock(),
                )
            },
        )
        assert runner.run(runner.submit(RECENT)) == JobState.FAILED
        assert store.writer.execute("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0
        assert store.writer.execute("SELECT COUNT(*) FROM mail_interpretation").fetchone()[0] == 0
        assert releases == [MAIL_STAGE]
    finally:
        store.close()


@pytest.mark.slow
def test_recent_does_not_revisit_completed_inputs_per_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.features.interpretation import recent as module

    store = open_store(tmp_path)
    try:
        for mid in range(1, 152):
            add_mail(store, mid, "2026-11-09")
        visits = []
        original = module.mail_input

        def counted(*args: Any) -> Any:
            visits.append(args[1])
            return original(*args)

        monkeypatch.setattr(module, "mail_input", counted)
        clock = Clock()
        runner = recent(store, clock, Models(clock))
        assert runner.run(runner.submit(RECENT)) == JobState.DONE
        assert len(visits) <= 151 * 2 + 10
    finally:
        store.close()


@pytest.mark.parametrize("pause_after_scans", [False, True])
def test_scanned_documents_group_vision_before_descriptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pause_after_scans: bool
) -> None:
    from mailmgr.features.interpretation import service

    store = open_store(tmp_path)
    calls = []
    try:
        for mid in (1, 2):
            blob = add_mail(store, mid, "2026-11-09", file=True)
            store.writer.execute(
                "UPDATE attachment_text SET status='no_text_layer',text_md='' WHERE blob_hash=?", (blob,)
            )
        monkeypatch.setattr(service, "scan_pages", lambda _: [b"fake-png"])

        class ScanModels(Models):
            def __call__(self, ep: Any, st: Any, key: Any) -> Any:
                calls.append(st.stage)
                if st.stage == VISION_STAGE:
                    if pause_after_scans and len(calls) == 2:
                        self.clock.now = datetime(2026, 11, 9, 7)
                    return GenericFakeChatModel(messages=iter([AIMessage("문서 글자\n설명: 스캔 문서")]))
                if st.stage == DESCRIPTION_STAGE:
                    return GenericFakeChatModel(messages=iter([AIMessage("첨부 설명")]))
                return super().__call__(ep, st, key)

        clock = Clock()
        runner = recent(store, clock, ScanModels(clock))
        jid = runner.submit(RECENT)
        assert runner.run(jid) == JobState.DONE
        if pause_after_scans:
            assert calls == [VISION_STAGE, VISION_STAGE]
            assert stats(store, jid)["remaining_mails"] == 2
            assert stats(store, jid)["deferred"] is True
            clock.now = datetime(2026, 11, 10, 3)
            assert runner.run(runner.submit(RECENT)) == JobState.DONE
        assert calls == [
            VISION_STAGE,
            VISION_STAGE,
            DESCRIPTION_STAGE,
            DESCRIPTION_STAGE,
            MAIL_STAGE,
            MAIL_STAGE,
        ]
    finally:
        store.close()


def test_failed_scan_retry_releases_failure_and_reuses_successful_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.features.interpretation import service
    from mailmgr.features.interpretation.service import FILES, FilesJob

    store = open_store(tmp_path)
    try:
        blob = add_mail(store, 1, "2026-11-09", file=True)
        store.writer.execute(
            "UPDATE attachment_text SET status='no_text_layer',text_md='' WHERE blob_hash=?", (blob,)
        )
        monkeypatch.setattr(service, "scan_pages", lambda _: [b"fake-png"])
        refused = True
        calls = []

        def models(ep: Any, st: Any, key: Any) -> Any:
            calls.append(st.stage)
            reply = (
                ("no image" if refused else "글자\n설명: 스캔 문서")
                if st.stage == VISION_STAGE
                else "첨부 설명"
            )
            return GenericFakeChatModel(messages=iter([AIMessage(reply)] * 3))

        gw = LlmGateway(MemoryCredentialStore(), models)
        runner = JobRunner(store, {FILES: FilesJob(store.blobs, lambda *_: "indexed", gw)})
        assert runner.run(runner.submit(FILES)) == JobState.DONE
        assert store.writer.execute("SELECT status FROM scan_reading").fetchone()[0] == "refused"
        assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 1
        refused = False
        assert runner.run(runner.submit(FILES, {"retry_failed": True})) == JobState.DONE
        assert store.writer.execute("SELECT status FROM attachment_interpretation").fetchone()[0] == "done"
        assert store.writer.execute("SELECT status FROM scan_reading").fetchone()[0] == "done"
        assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 0
        assert calls == [VISION_STAGE] * 2 + [DESCRIPTION_STAGE]
        assert store.writer.execute("SELECT COUNT(*) FROM ai_run").fetchone()[0] == 5
    finally:
        store.close()


def test_ignore_window_interprets_outside_window(tmp_path: Path) -> None:
    """지금 AI 정리: 시간대 밖이어도 단계 인자 ignore_window면 미루지 않는다(가져오기 초기화 설계 2절)."""
    store = open_store(tmp_path)
    try:
        for mid in range(1, 3):
            add_mail(store, mid, "2026-11-09", file=True)
        clock = Clock()
        clock.now = datetime(2026, 11, 9, 12)  # 기본 시간대 02:00~07:00 밖
        fake = Models(clock)
        runner = recent(store, clock, fake)
        plain = runner.submit(RECENT)
        assert runner.run(plain) == JobState.DONE
        assert fake.calls == [] and stats(store, plain)["deferred"] is True
        now = runner.submit(RECENT, {"ignore_window": True})
        assert runner.run(now) == JobState.DONE
        assert stats(store, now)["deferred"] is False and stats(store, now)["remaining_mails"] == 0
        assert [mid for stage, mid in fake.calls if stage == MAIL_STAGE] == [2, 1]
    finally:
        store.close()
