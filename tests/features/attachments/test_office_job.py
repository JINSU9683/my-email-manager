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
