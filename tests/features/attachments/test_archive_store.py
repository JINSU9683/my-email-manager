from __future__ import annotations

import io
from pathlib import Path

from openpyxl import Workbook  # type: ignore[import-untyped]

from mailmgr.app.assembly import MIGRATIONS, handlers
from mailmgr.app.config import Settings
from mailmgr.app.reset import apply_pending_reset, request_reset
from mailmgr.core.config import ConfigStore
from mailmgr.core.events import MAIL_TRIAGED, publish
from mailmgr.core.file_skip import SKIP_SETTING, SkipRule
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store, now_utc
from mailmgr.features.attachments.adapters.extract import EXTRACTOR_VERSION
from mailmgr.features.attachments.service import (
    EXTRACT,
    ExtractJob,
    recompute_archive_selections,
)
from mailmgr.features.triage.service import current_state

from .archive_fixtures import make_zip


def _xlsx_bytes(cell: str = "견적합계100") -> bytes:
    wb = Workbook()
    ws = wb.active
    ws["A1"] = cell
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _seed_mail(
    store: Store, mail_id: int, attachments: list[tuple[str, bytes, str]], *, state: str = "indexed"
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


def test_archive_rows_and_member_blobs(tmp_path: Path) -> None:
    store = Store(tmp_path / "data")
    store.migrate(MIGRATIONS)
    try:
        zbytes = make_zip(
            [
                ("docs/quote.xlsx", _xlsx_bytes("단가5500"), {}),
                ("docs/memo.txt", "안 파일 메모 내용".encode(), {}),
                ("secret/pw.txt", b"secret", {"encrypted": True}),
            ]
        )
        (h_zip,) = _seed_mail(store, 1, [("자료.zip", zbytes, "application/zip")])
        runner = JobRunner(store, {EXTRACT: ExtractJob(store.blobs, current_state)})
        assert runner.run(runner.submit(EXTRACT)) == JobState.DONE

        arc = store.writer.execute("SELECT * FROM archive WHERE blob_hash=?", (h_zip,)).fetchone()
        assert arc is not None
        assert arc["kind"] == "zip"
        assert arc["status"] == "partial"
        assert arc["member_count"] == 3

        members = store.writer.execute(
            "SELECT * FROM content_archive_member WHERE mail_id=1 ORDER BY ordinal"
        ).fetchall()
        assert [m["display_path"] for m in members] == [
            "자료.zip/docs/quote.xlsx",
            "자료.zip/docs/memo.txt",
            "자료.zip/secret/pw.txt",
        ]
        assert [m["status"] for m in members] == ["ok", "ok", "encrypted"]
        assert members[0]["member_hash"] is not None
        assert members[1]["member_hash"] is not None
        assert members[2]["member_hash"] is None
        # BlobStore에 안 파일 바이트가 저장되고, 선택된 안 파일은 attachment_text도 생성된다.
        assert store.blobs.read(members[1]["member_hash"]) == "안 파일 메모 내용".encode()
        txt_row = store.writer.execute(
            "SELECT status, text_md FROM attachment_text WHERE blob_hash=?", (members[0]["member_hash"],)
        ).fetchone()
        assert txt_row is not None and txt_row["status"] == "done" and "단가5500" in txt_row["text_md"]
    finally:
        store.close()


def test_member_listing_text(tmp_path: Path) -> None:
    store = Store(tmp_path / "data")
    store.migrate(MIGRATIONS)
    try:
        zbytes = make_zip(
            [
                ("a.txt", b"hello", {}),
                ("secret.xlsx", b"enc", {"encrypted": True}),
            ]
        )
        (h_zip,) = _seed_mail(store, 1, [("bundle.zip", zbytes, "application/zip")])
        runner = JobRunner(store, {EXTRACT: ExtractJob(store.blobs, current_state)})
        assert runner.run(runner.submit(EXTRACT)) == JobState.DONE

        row = store.writer.execute(
            "SELECT status, extractor, text_md FROM attachment_text WHERE blob_hash=?", (h_zip,)
        ).fetchone()
        assert row is not None
        assert row["status"] == "done"
        assert row["extractor"] == "zip"
        assert "a.txt" in row["text_md"]
        assert "secret.xlsx" in row["text_md"]
        assert "암호 걸림" in row["text_md"]
    finally:
        store.close()


def test_existing_unsupported_zip_reopened_once(tmp_path: Path) -> None:
    store = Store(tmp_path / "data")
    store.migrate(MIGRATIONS)
    try:
        zbytes = make_zip([("inside.txt", "옛 압축 안 본문".encode(), {})])
        h_zip, h_txt, h_bin = _seed_mail(
            store,
            1,
            [
                ("legacy.zip", zbytes, "application/zip"),
                ("already.txt", b"keep-me", "text/plain"),
                ("unknown.dwg", b"not-an-archive", "application/octet-stream"),
            ],
        )
        now = now_utc()
        # 기존 master 상태 모방: zip과 dwg는 unsupported, already.txt는 이미 done(현재 버전)
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO attachment_text"
                " (blob_hash, status, text_md, extractor, extractor_version, created_at, detected_type)"
                " VALUES (?, 'unsupported', '', 'none', ?, ?, 'unknown')",
                (h_zip, EXTRACTOR_VERSION, now),
            )
            conn.execute(
                "INSERT INTO attachment_text"
                " (blob_hash, status, text_md, extractor, extractor_version, created_at, detected_type)"
                " VALUES (?, 'done', 'SENTINEL_KEEP', 'text', ?, ?, 'txt')",
                (h_txt, EXTRACTOR_VERSION, now),
            )
            conn.execute(
                "INSERT INTO attachment_text"
                " (blob_hash, status, text_md, extractor, extractor_version, created_at, detected_type)"
                " VALUES (?, 'unsupported', '', 'none', ?, ?, 'unknown')",
                (h_bin, EXTRACTOR_VERSION, now),
            )
            # 이벤트 커서는 이미 지난 상태
            last_ev = conn.execute("SELECT COALESCE(MAX(id), 0) FROM event").fetchone()[0]
            conn.execute("INSERT OR REPLACE INTO event_cursor VALUES ('attachments', ?)", (last_ev,))

        runner = JobRunner(store, {EXTRACT: ExtractJob(store.blobs, current_state)})
        assert runner.run(runner.submit(EXTRACT)) == JobState.DONE

        # 기존 zip만 열렸고, already.txt는 다시 뽑지 않았으며, dwg도 그대로 unsupported다.
        assert (
            store.writer.execute("SELECT status FROM archive WHERE blob_hash=?", (h_zip,)).fetchone()[0]
            == "ok"
        )
        assert (
            store.writer.execute(
                "SELECT text_md FROM attachment_text WHERE blob_hash=?", (h_txt,)
            ).fetchone()[0]
            == "SENTINEL_KEEP"
        )
        assert (
            store.writer.execute("SELECT status FROM attachment_text WHERE blob_hash=?", (h_bin,)).fetchone()[
                0
            ]
            == "unsupported"
        )
        # 두 번째 실행에서는 이미 열어둔 압축을 다시 열지 않는다.
        created_before = store.writer.execute(
            "SELECT created_at FROM archive WHERE blob_hash=?", (h_zip,)
        ).fetchone()[0]
        assert runner.run(runner.submit(EXTRACT)) == JobState.DONE
        created_after = store.writer.execute(
            "SELECT created_at FROM archive WHERE blob_hash=?", (h_zip,)
        ).fetchone()[0]
        assert created_after == created_before
    finally:
        store.close()


def test_not_selected_member_stored_but_not_processed(tmp_path: Path) -> None:
    store = Store(tmp_path / "data")
    store.migrate(MIGRATIONS)
    try:
        entries = [(f"doc{i}.txt", f"본문-{i}".encode(), {}) for i in range(7)]
        zbytes = make_zip(entries)
        (h_zip,) = _seed_mail(store, 1, [("many.zip", zbytes, "application/zip")])
        runner = JobRunner(store, {EXTRACT: ExtractJob(store.blobs, current_state)})
        assert runner.run(runner.submit(EXTRACT)) == JobState.DONE

        rows = store.writer.execute(
            "SELECT ordinal, path, member_hash, status FROM archive_member"
            " WHERE archive_hash=? ORDER BY ordinal",
            (h_zip,),
        ).fetchall()
        assert [r["status"] for r in rows] == ["ok", "ok", "ok", "ok", "ok", "not_selected", "not_selected"]
        for r in rows:
            assert r["member_hash"] is not None
            assert store.blobs.exists(r["member_hash"])
        # 선택된 5개만 attachment_text가 생기고, 6·7번째는 생기지 않는다.
        for r in rows[:5]:
            assert (
                store.writer.execute(
                    "SELECT status FROM attachment_text WHERE blob_hash=?", (r["member_hash"],)
                ).fetchone()[0]
                == "done"
            )
        for r in rows[5:]:
            assert (
                store.writer.execute(
                    "SELECT 1 FROM attachment_text WHERE blob_hash=?", (r["member_hash"],)
                ).fetchone()
                is None
            )
    finally:
        store.close()


def test_selection_recomputed_on_skip_change(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path / "config")
    settings = Settings(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    store = Store(tmp_path / "data", config=config)
    store.migrate(MIGRATIONS)
    try:
        entries = [
            ("d1.xlsx", _xlsx_bytes("엑셀1"), {}),
            ("d2.xlsx", _xlsx_bytes("엑셀2"), {}),
            ("d3.txt", b"t3", {}),
            ("d4.txt", b"t4", {}),
            ("d5.txt", b"t5", {}),
            ("d6.txt", b"t6", {}),
        ]
        zbytes = make_zip(entries)
        (h_zip,) = _seed_mail(store, 1, [("mix.zip", zbytes, "application/zip")])
        jobs1 = handlers(store, settings, None)
        runner1 = JobRunner(store, {EXTRACT: jobs1[EXTRACT]})
        assert runner1.run(runner1.submit(EXTRACT)) == JobState.DONE

        before = [
            (r["path"], r["status"])
            for r in store.writer.execute(
                "SELECT path, status FROM archive_member WHERE archive_hash=? ORDER BY ordinal", (h_zip,)
            )
        ]
        assert before == [
            ("d1.xlsx", "ok"),
            ("d2.xlsx", "ok"),
            ("d3.txt", "ok"),
            ("d4.txt", "ok"),
            ("d5.txt", "ok"),
            ("d6.txt", "not_selected"),
        ]

        # xlsx를 빼고 다시 계산하면 압축 바이트를 다시 열지 않고도 d6.txt가 ok로 승격되고 추출된다.
        config.set(SKIP_SETTING, ["xlsx"])
        jobs2 = handlers(store, settings, None)
        after = [
            (r["path"], r["status"])
            for r in store.writer.execute(
                "SELECT path, status FROM archive_member WHERE archive_hash=? ORDER BY ordinal", (h_zip,)
            )
        ]
        assert after == [
            ("d1.xlsx", "not_selected"),
            ("d2.xlsx", "not_selected"),
            ("d3.txt", "ok"),
            ("d4.txt", "ok"),
            ("d5.txt", "ok"),
            ("d6.txt", "ok"),
        ]
        runner2 = JobRunner(store, {EXTRACT: jobs2[EXTRACT]})
        assert runner2.run(runner2.submit(EXTRACT)) == JobState.DONE
        d6_hash = store.writer.execute(
            "SELECT member_hash FROM archive_member WHERE archive_hash=? AND path='d6.txt'", (h_zip,)
        ).fetchone()[0]
        assert (
            store.writer.execute(
                "SELECT status, text_md FROM attachment_text WHERE blob_hash=?", (d6_hash,)
            ).fetchone()["text_md"]
            == "t6"
        )
        # 직접 호출도 멱등
        assert recompute_archive_selections(store.writer, SkipRule(frozenset({"xlsx"}))) == 0
    finally:
        store.close()


def test_reset_clears_archive_tables(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    store = Store(data_dir, config=ConfigStore(config_dir))
    store.migrate(MIGRATIONS)
    try:
        zbytes = make_zip([("a.txt", b"hello", {})])
        _seed_mail(store, 1, [("a.zip", zbytes, "application/zip")])
        runner = JobRunner(store, {EXTRACT: ExtractJob(store.blobs, current_state)})
        assert runner.run(runner.submit(EXTRACT)) == JobState.DONE
        assert store.writer.execute("SELECT COUNT(*) FROM archive").fetchone()[0] == 1
        assert store.writer.execute("SELECT COUNT(*) FROM archive_member").fetchone()[0] == 1
    finally:
        store.close()

    assert request_reset(data_dir, now=now_utc()) is True
    outcome = apply_pending_reset(data_dir, config_dir, stamp="20261214-120000")
    assert outcome is not None

    reopened = Store(data_dir, config=ConfigStore(config_dir))
    try:
        assert reopened.writer.execute("SELECT COUNT(*) FROM archive").fetchone()[0] == 0
        assert reopened.writer.execute("SELECT COUNT(*) FROM archive_member").fetchone()[0] == 0
    finally:
        reopened.close()


def test_zip_extension_skipped_not_opened(tmp_path: Path) -> None:
    store = Store(tmp_path / "data")
    store.migrate(MIGRATIONS)
    try:
        zbytes = make_zip([("inside.txt", b"should-not-open", {})])
        (h_zip,) = _seed_mail(store, 1, [("skipme.zip", zbytes, "application/zip")])
        rule = SkipRule(frozenset({"zip"}))
        runner = JobRunner(store, {EXTRACT: ExtractJob(store.blobs, current_state, skip=rule)})
        assert runner.run(runner.submit(EXTRACT)) == JobState.DONE

        assert store.writer.execute("SELECT COUNT(*) FROM archive").fetchone()[0] == 0
        assert store.writer.execute("SELECT COUNT(*) FROM archive_member").fetchone()[0] == 0
        assert (
            store.writer.execute("SELECT 1 FROM attachment_text WHERE blob_hash=?", (h_zip,)).fetchone()
            is None
        )
    finally:
        store.close()
