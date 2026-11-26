from __future__ import annotations

from pathlib import Path

import pytest

from mailmgr.app.assembly import open_store
from mailmgr.core.events import ATTACHMENT_TEXT_READY
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.features.attachments.adapters.extract import EXTRACTOR_VERSION, Extracted
from mailmgr.features.attachments.office import OFFICE, OfficeJob, clean_office_temp
from mailmgr.features.attachments.service import EXTRACT, ExtractJob, Extractor


class FakeOffice:
    def __init__(self) -> None:
        self.paths: list[Path] = []
        self.status = "done"
        self.error = False
        self.installed = True

    def available(self) -> dict[str, bool]:
        return {"word": self.installed, "excel": self.installed, "powerpoint": self.installed}

    def read(self, path: Path, app: str, timeout: float) -> Extracted:
        assert path.exists() and path.suffix == ".doc"
        assert timeout == 0.1 and app == "word"
        self.paths.append(path)
        if self.error:
            raise RuntimeError("회사 내용은 로그에 넣지 않는다")
        return Extracted(self.status, "읽은 본문", "office-word")


def add_attachment(store: object) -> str:
    digest = store.blobs.put(b"company-wrapper")
    with store.batch() as conn:
        conn.execute("INSERT INTO mail(id,created_at) VALUES(1,'now')")
        conn.execute(
            "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method) VALUES(1,1,'a.doc',?,'file')",
            (digest,),
        )
        Extractor(conn, store.blobs, lambda *_: "indexed").process_mail(1)
    return digest


@pytest.mark.parametrize("enabled,installed", [(False, True), (True, False)])
def test_disabled_or_missing_keeps_pending(tmp_path: Path, enabled: bool, installed: bool) -> None:
    store = open_store(tmp_path)
    add_attachment(store)
    fake = FakeOffice()
    fake.installed = installed
    job = OfficeJob(store.blobs, lambda *_: "indexed", fake, tmp_path, lambda _: enabled, timeout=0.1)
    runner = JobRunner(store, {OFFICE: job})
    assert runner.run(runner.submit(OFFICE)) == JobState.DONE
    assert store.writer.execute("SELECT status FROM attachment_text").fetchone()[0] == "needs_office"
    assert not fake.paths
    store.close()


def test_transient_office_failure_retries_and_protected_does_not(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    add_attachment(store)

    class Transient(FakeOffice):
        calls = 0

        def read(self, path: Path, app: str, timeout: float) -> Extracted:
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError("private document")
            return super().read(path, app, timeout)

    fake = Transient()
    waits: list[float] = []
    job = OfficeJob(
        store.blobs, lambda *_: "indexed", fake, tmp_path, lambda _: True, timeout=0.1, wait=waits.append
    )
    runner = JobRunner(store, {OFFICE: job})
    assert runner.run(runner.submit(OFFICE)) == JobState.DONE
    assert fake.calls == 2 and waits == [1.0]
    assert store.writer.execute("SELECT status FROM attachment_text").fetchone()[0] == "done"
    with store.batch() as conn:
        conn.execute("UPDATE attachment_text SET status='needs_office'")
    fake.calls = 3
    fake.status = "protected"
    assert runner.run(runner.submit(OFFICE)) == JobState.DONE
    assert fake.calls == 4 and len(waits) == 1
    assert store.writer.execute("SELECT status FROM attachment_text").fetchone()[0] == "protected"
    store.close()


def test_office_read_and_retry_wait_do_not_hold_writer_lock(tmp_path: Path) -> None:
    from mailmgr.core.store import Store

    store = open_store(tmp_path)
    add_attachment(store)

    class Concurrent(FakeOffice):
        def read(self, path: Path, app: str, timeout: float) -> Extracted:
            other = Store(tmp_path)
            try:
                other.writer.execute("PRAGMA busy_timeout=50")
                with other.batch() as conn:
                    conn.execute("INSERT OR REPLACE INTO setting VALUES('concurrent-office','true')")
            finally:
                other.close()
            return super().read(path, app, timeout)

    runner = JobRunner(
        store,
        {
            OFFICE: OfficeJob(
                store.blobs,
                lambda *_: "indexed",
                Concurrent(),
                tmp_path,
                lambda _: True,
                timeout=0.1,
                wait=lambda _: None,
            )
        },
    )
    assert runner.run(runner.submit(OFFICE)) == JobState.DONE
    assert store.writer.execute("SELECT status FROM attachment_text").fetchone()[0] == "done"
    assert (
        store.writer.execute("SELECT value FROM setting WHERE key='concurrent-office'").fetchone()[0]
        == "true"
    )
    store.close()


def test_office_cleanup_failure_is_an_item_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = open_store(tmp_path)
    add_attachment(store)
    job = OfficeJob(store.blobs, lambda *_: "indexed", FakeOffice(), tmp_path, lambda _: True, timeout=0.1)

    def broken(*_: object) -> None:
        raise RuntimeError("private cleanup detail")

    monkeypatch.setattr(job, "_read_document", broken)
    runner = JobRunner(store, {OFFICE: job})
    assert runner.run(runner.submit(OFFICE)) == JobState.DONE
    assert store.writer.execute("SELECT error FROM job_failure").fetchone()[0] == "OfficeTempCleanupFailed"
    store.close()


def test_office_timeout_retries_at_most_twice_and_records_category(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    add_attachment(store)

    class Timeout(FakeOffice):
        calls = 0

        def read(self, path: Path, app: str, timeout: float) -> Extracted:
            self.calls += 1
            raise TimeoutError("private timeout details")

    fake = Timeout()
    waits: list[float] = []
    runner = JobRunner(
        store,
        {
            OFFICE: OfficeJob(
                store.blobs, lambda *_: "indexed", fake, tmp_path, lambda _: True, wait=waits.append
            )
        },
    )
    assert runner.run(runner.submit(OFFICE)) == JobState.DONE
    assert fake.calls == 3 and waits == [1.0, 2.0]
    assert store.writer.execute("SELECT error FROM job_failure").fetchone()[0] == "OfficeTimeout"
    store.close()


def test_office_done_emits_event_and_deletes_original(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    digest = add_attachment(store)
    fake = FakeOffice()
    runner = JobRunner(
        store,
        {OFFICE: OfficeJob(store.blobs, lambda *_: "indexed", fake, tmp_path, lambda _: True, timeout=0.1)},
    )
    assert runner.run(runner.submit(OFFICE)) == JobState.DONE
    row = store.writer.execute(
        "SELECT status,text_md,detected_type,extractor_version FROM attachment_text"
    ).fetchone()
    assert tuple(row) == ("done", "읽은 본문", "drm_suspect", EXTRACTOR_VERSION)
    assert all(not p.exists() for p in fake.paths)
    assert (
        store.writer.execute("SELECT COUNT(*) FROM event WHERE type=?", (ATTACHMENT_TEXT_READY,)).fetchone()[
            0
        ]
        >= 2
    )
    with store.batch() as conn:
        assert Extractor(conn, store.blobs, lambda *_: "indexed").process_mail(1) == 0
    assert (
        store.writer.execute("SELECT text_md FROM attachment_text WHERE blob_hash=?", (digest,)).fetchone()[0]
        == "읽은 본문"
    )
    store.close()


@pytest.mark.slow
def test_failure_is_sanitized_isolated_and_retryable(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    add_attachment(store)
    fake = FakeOffice()
    fake.error = True
    job = OfficeJob(store.blobs, lambda *_: "indexed", fake, tmp_path, lambda _: True, timeout=0.1)
    runner = JobRunner(store, {OFFICE: job})
    runner.run(runner.submit(OFFICE))
    assert store.writer.execute("SELECT error FROM job_failure").fetchone()[0] == "OfficeReadError"
    assert store.writer.execute("SELECT status FROM attachment_text").fetchone()[0] == "failed"
    assert all(not p.exists() for p in fake.paths)
    fake.error = False
    assert runner.run(runner.submit(OFFICE, {"retry_failed": True})) == JobState.DONE
    assert store.writer.execute("SELECT status FROM attachment_text").fetchone()[0] == "done"
    assert store.writer.execute("SELECT resolved FROM job_failure").fetchone()[0] == 1
    store.close()


def test_drm_suspect_that_office_cannot_open_is_protected_not_failed(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    add_attachment(store)
    assert store.writer.execute("SELECT detected_type FROM attachment_text").fetchone()[0] == "drm_suspect"
    fake = FakeOffice()
    fake.status = "failed"
    job = OfficeJob(
        store.blobs, lambda *_: "indexed", fake, tmp_path, lambda _: True, timeout=0.1, wait=lambda _: None
    )
    runner = JobRunner(store, {OFFICE: job})
    assert runner.run(runner.submit(OFFICE)) == JobState.DONE
    assert store.writer.execute("SELECT status FROM attachment_text").fetchone()[0] == "protected"
    assert store.writer.execute("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0
    store.close()


def test_size_limit_skips_app_and_protected_has_no_text(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    add_attachment(store)
    fake = FakeOffice()
    job = OfficeJob(
        store.blobs, lambda *_: "indexed", fake, tmp_path, lambda _: True, timeout=0.1, max_bytes=1
    )
    runner = JobRunner(store, {OFFICE: job})
    runner.run(runner.submit(OFFICE))
    assert not fake.paths
    job.max_bytes = 100
    fake.status = "protected"
    runner.run(runner.submit(OFFICE, {"retry_failed": True}))
    assert tuple(store.writer.execute("SELECT status,text_md FROM attachment_text").fetchone()) == (
        "protected",
        "",
    )
    store.close()


def test_old_version_reprocessed_without_new_triage_event(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    add_attachment(store)
    with store.batch() as conn:
        conn.execute("UPDATE attachment_text SET status='unsupported',extractor_version=2")
    runner = JobRunner(store, {EXTRACT: ExtractJob(store.blobs, lambda *_: "indexed")})
    assert runner.run(runner.submit(EXTRACT)) == JobState.DONE
    assert tuple(store.writer.execute("SELECT status,extractor_version FROM attachment_text").fetchone()) == (
        "needs_office",
        EXTRACTOR_VERSION,
    )
    store.close()


def test_startup_cleans_only_dedicated_temp_files(tmp_path: Path) -> None:
    folder = tmp_path / "office-temp"
    folder.mkdir()
    (folder / "office-stale.doc").write_bytes(b"old")
    (folder / "keep").write_bytes(b"other")
    clean_office_temp(tmp_path)
    assert not (folder / "office-stale.doc").exists()
    assert (folder / "keep").exists()


def test_office_signature_overrides_image_extension_and_mime(tmp_path: Path) -> None:
    from .test_office_formats import minimal_ole

    store = open_store(tmp_path)
    digest = store.blobs.put(minimal_ole(["WordDocument"]))
    with store.batch() as conn:
        conn.execute("INSERT INTO mail(id,created_at) VALUES(1,'now')")
        conn.execute(
            "INSERT INTO attachment(mail_id,ordinal,filename,mime,blob_hash,method)"
            " VALUES(1,1,'wrong.jpg','image/jpeg',?,'file')",
            (digest,),
        )
        Extractor(conn, store.blobs, lambda *_: "indexed").process_mail(1)
    assert tuple(store.writer.execute("SELECT status,detected_type FROM attachment_text").fetchone()) == (
        "needs_office",
        "doc",
    )
    assert store.writer.execute("SELECT COUNT(*) FROM image").fetchone()[0] == 0
    store.close()
