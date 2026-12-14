from __future__ import annotations

import io
from pathlib import Path

from openpyxl import Workbook  # type: ignore[import-untyped]

from mailmgr.app.assembly import MIGRATIONS, handlers
from mailmgr.app.build.api import office_pending as api_office_pending
from mailmgr.app.config import Settings
from mailmgr.core.config import ConfigStore
from mailmgr.core.events import MAIL_TRIAGED, publish, unfinished_ids
from mailmgr.core.file_skip import SKIP_SETTING, SkipRule, skip_rule
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store, now_utc
from mailmgr.features.attachments.domain.result import Extracted
from mailmgr.features.attachments.office import OFFICE, OfficeJob, office_pending
from mailmgr.features.attachments.service import EXTRACT, ExtractJob, extraction_pending
from mailmgr.features.triage.service import current_state


def _xlsx_bytes(text: str = "매출합계") -> bytes:
    wb = Workbook()
    ws = wb.active
    ws["A1"] = text
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _seed_mail_with_attachments(
    store: Store,
    mail_id: int,
    attachments: list[tuple[str, bytes, str]],
    *,
    state: str = "indexed",
) -> list[str]:
    now = now_utc()
    hashes: list[str] = []
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO mail (id, subject, received_at, is_restored, created_at) VALUES (?, ?, ?, 0, ?)",
            (mail_id, f"메일 {mail_id}", now, now),
        )
        conn.execute(
            "INSERT INTO triage_result (mail_id, state, decided_by, decided_at) VALUES (?, ?, 'rule', ?)",
            (mail_id, state, now),
        )
        for ordinal, (filename, data, mime) in enumerate(attachments):
            digest = store.blobs.put(data)
            hashes.append(digest)
            conn.execute(
                "INSERT INTO attachment"
                " (mail_id, ordinal, filename, mime, size, blob_hash, method, is_inline)"
                " VALUES (?, ?, ?, ?, ?, ?, 'file', 0)",
                (mail_id, ordinal, filename, mime, len(data), digest),
            )
        publish(conn, MAIL_TRIAGED, {"mail_id": mail_id})
    return hashes


class _FakeOfficeReader:
    def __init__(self) -> None:
        self.calls: list[tuple[Path, str]] = []

    def available(self) -> dict[str, bool]:
        return {"word": True, "excel": True, "powerpoint": True}

    def read(self, path: Path, app: str, timeout: float) -> Extracted:
        self.calls.append((path, app))
        return Extracted("done", "오피스 본문", "office-" + app)


def test_skipped_extension_not_extracted(tmp_path: Path) -> None:
    store = Store(tmp_path / "data")
    store.migrate(MIGRATIONS)
    try:
        h_xlsx, h_txt = _seed_mail_with_attachments(
            store,
            1,
            [
                (
                    "sheet.xlsx",
                    _xlsx_bytes(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                ),
                ("memo.txt", "중요 메모 내용".encode(), "text/plain"),
            ],
        )
        rule = SkipRule(frozenset({"xlsx"}))
        runner = JobRunner(store, {EXTRACT: ExtractJob(store.blobs, current_state, skip=rule)})
        assert runner.run(runner.submit(EXTRACT)) == JobState.DONE

        rows = {
            r["blob_hash"]: r["status"]
            for r in store.writer.execute("SELECT blob_hash, status FROM attachment_text")
        }
        assert h_txt in rows and rows[h_txt] == "done"
        assert h_xlsx not in rows
        assert unfinished_ids(store.writer, extraction_pending(rule, conn=store.writer), [1]) == []
    finally:
        store.close()


def test_reenabled_extension_extracted_next_run(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path / "config")
    config.set(SKIP_SETTING, ["xlsx"])
    settings = Settings(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    store = Store(tmp_path / "data", config=config)
    store.migrate(MIGRATIONS)
    try:
        h_xlsx, h_txt = _seed_mail_with_attachments(
            store,
            1,
            [
                (
                    "sheet.xlsx",
                    _xlsx_bytes(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                ),
                ("memo.txt", "메모".encode(), "text/plain"),
            ],
        )
        jobs1 = handlers(store, settings, None)
        runner1 = JobRunner(store, {EXTRACT: jobs1[EXTRACT]})
        assert runner1.run(runner1.submit(EXTRACT, params={"mail_ids": [1]})) == JobState.DONE
        assert (
            store.writer.execute("SELECT 1 FROM attachment_text WHERE blob_hash=?", (h_xlsx,)).fetchone()
            is None
        )
        assert (
            store.writer.execute("SELECT 1 FROM attachment_text WHERE blob_hash=?", (h_txt,)).fetchone()
            is not None
        )

        # xlsx를 다시 켜고 다음 실행
        config.set(SKIP_SETTING, [])
        jobs2 = handlers(store, settings, None)
        runner2 = JobRunner(store, {EXTRACT: jobs2[EXTRACT]})
        assert runner2.run(runner2.submit(EXTRACT)) == JobState.DONE

        row = store.writer.execute(
            "SELECT status, text_md FROM attachment_text WHERE blob_hash=?", (h_xlsx,)
        ).fetchone()
        assert row is not None
        assert row["status"] == "done"
        assert "매출합계" in row["text_md"]
    finally:
        store.close()


def test_office_pending_excludes_skipped(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path / "config")
    config.set(SKIP_SETTING, ["doc"])
    store = Store(tmp_path / "data", config=config)
    store.migrate(MIGRATIONS)
    try:
        (h_doc,) = _seed_mail_with_attachments(
            store,
            1,
            [("legacy.doc", b"\xd0\xcf\x11\xe0dummy", "application/msword")],
        )
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO attachment_text"
                " (blob_hash, status, text_md, extractor, extractor_version, created_at, detected_type)"
                " VALUES (?, 'needs_office', '', 'ole', 1, ?, 'doc')",
                (h_doc, now_utc()),
            )

        rule = skip_rule(config)
        assert api_office_pending(store) == 0
        assert unfinished_ids(store.writer, office_pending(rule, conn=store.writer), [1]) == []

        reader = _FakeOfficeReader()
        job = OfficeJob(store.blobs, current_state, reader, tmp_path / "data", lambda _c: True, skip=rule)
        runner = JobRunner(store, {OFFICE: job})
        assert runner.run(runner.submit(OFFICE)) == JobState.DONE
        assert reader.calls == []
    finally:
        store.close()


def test_skip_setting_read_once_per_run(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path / "config")
    config.set(SKIP_SETTING, ["xlsx"])
    store = Store(tmp_path / "data", config=config)
    store.migrate(MIGRATIONS)
    try:
        h1, h1_txt = _seed_mail_with_attachments(
            store,
            1,
            [
                (
                    "a.xlsx",
                    _xlsx_bytes("하나"),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                ),
                ("m1.txt", "첫째".encode(), "text/plain"),
            ],
        )
        h2, h2_txt = _seed_mail_with_attachments(
            store,
            2,
            [
                (
                    "b.xlsx",
                    _xlsx_bytes("둘"),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                ),
                ("m2.txt", "둘째".encode(), "text/plain"),
            ],
        )
        calls = 0

        def live_rule() -> SkipRule:
            nonlocal calls
            calls += 1
            return skip_rule(config)

        job = ExtractJob(store.blobs, current_state, batch_size=1, skip=live_rule)

        # 배치 1 뒤 실행 도중 설정을 비워도, 같은 실행의 배치 2는 시작 때 값(xlsx 뺌)을 유지한다.
        orig_run_batch = job.run_batch
        batch_num = 0

        def hooked_run_batch(ctx, cursor):  # type: ignore[no-untyped-def]
            nonlocal batch_num
            batch_num += 1
            res = orig_run_batch(ctx, cursor)
            if batch_num == 1:
                config.set(SKIP_SETTING, [])
            return res

        job.run_batch = hooked_run_batch  # type: ignore[method-assign]
        runner = JobRunner(store, {EXTRACT: job})
        assert runner.run(runner.submit(EXTRACT, params={"mail_ids": [1, 2]})) == JobState.DONE
        assert batch_num == 2
        assert calls == 1
        extracted_first = {r[0] for r in store.writer.execute("SELECT blob_hash FROM attachment_text")}
        assert extracted_first == {h1_txt, h2_txt}

        # 다음 실행은 바뀐 설정(비어 있음)을 읽는다.
        with store.batch() as conn:
            conn.execute("DELETE FROM job_mail_done WHERE stage=?", (EXTRACT,))
        assert runner.run(runner.submit(EXTRACT, params={"mail_ids": [1, 2]})) == JobState.DONE
        extracted = {r[0] for r in store.writer.execute("SELECT blob_hash FROM attachment_text")}
        assert extracted == {h1, h2, h1_txt, h2_txt}
    finally:
        store.close()


def test_existing_text_kept_when_skipped(tmp_path: Path) -> None:
    store = Store(tmp_path / "data")
    store.migrate(MIGRATIONS)
    try:
        (h_xlsx,) = _seed_mail_with_attachments(
            store,
            1,
            [
                (
                    "sheet.xlsx",
                    _xlsx_bytes("보존텍스트"),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            ],
        )
        runner1 = JobRunner(store, {EXTRACT: ExtractJob(store.blobs, current_state)})
        assert runner1.run(runner1.submit(EXTRACT)) == JobState.DONE
        before = store.writer.execute(
            "SELECT text_md FROM attachment_text WHERE blob_hash=?", (h_xlsx,)
        ).fetchone()
        assert before is not None and "보존텍스트" in before[0]

        # xlsx를 빼고 다시 돌려도 기존 attachment_text 행은 지우지 않는다.
        runner2 = JobRunner(
            store, {EXTRACT: ExtractJob(store.blobs, current_state, skip=SkipRule(frozenset({"xlsx"})))}
        )
        assert runner2.run(runner2.submit(EXTRACT)) == JobState.DONE
        after = store.writer.execute(
            "SELECT text_md FROM attachment_text WHERE blob_hash=?", (h_xlsx,)
        ).fetchone()
        assert after is not None and after[0] == before[0]
    finally:
        store.close()
