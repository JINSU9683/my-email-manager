from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob
from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob, register_pst
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS

from .ground_truth import check_ground_truth


def _q(store: Store, sql: str) -> int:
    return int(store.writer.execute(sql).fetchone()[0])


def _ingest(store: Store, pst: Path) -> None:
    with store.batch() as conn:
        source_id = register_pst(conn, pst)
    cap = PstCaptureJob(store.blobs)
    runner = JobRunner(store, {PST_CAPTURE: cap, NORMALIZE: NormalizeJob(store.blobs)})
    assert runner.run(runner.submit(PST_CAPTURE, {"source_id": source_id})) == JobState.DONE
    cap.close()
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE


@pytest.fixture(scope="module")
def loaded(sample_pst: Path, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Store]:
    store = Store(tmp_path_factory.mktemp("norm") / "data")
    store.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS])
    _ingest(store, sample_pst)
    yield store
    store.close()


def test_sample_threads_and_bodies(loaded: Store) -> None:
    s = loaded
    assert _q(s, "SELECT COUNT(*) FROM job_failure") == 0
    assert (
        _q(s, "SELECT COUNT(*) FROM mail_body m JOIN mail ON mail.id = m.mail_id WHERE is_restored = 0")
        == 296
    )
    # 회신·전달 200통은 모두 부모를 가진다
    assert (
        _q(
            s,
            "SELECT COUNT(*) FROM thread_member tm JOIN mail m ON m.id = tm.mail_id"
            " WHERE m.is_restored = 0 AND tm.parent_mail_id IS NOT NULL",
        )
        == 200
    )
    assert _q(s, "SELECT COUNT(DISTINCT conversation_key) FROM thread") == 93
    assert _q(s, "SELECT COUNT(*) FROM mail_body WHERE new_body_md = ''") == 0


def test_quotes_link_to_originals_not_repeated(loaded: Store) -> None:
    s = loaded
    quotes = _q(s, "SELECT COUNT(*) FROM body_block WHERE kind = 'quote'")
    assert quotes == 476
    assert _q(s, "SELECT COUNT(*) FROM body_block WHERE kind = 'quote' AND quoted_mail_id IS NULL") == 0
    # 새 본문에는 인용 머리 블록이 남지 않는다
    assert _q(s, "SELECT COUNT(*) FROM mail_body WHERE new_body_md LIKE '%보낸 날짜:%'") == 0


def test_normalize_again_is_idempotent(loaded: Store) -> None:
    s = loaded
    snapshot = s.writer.execute(
        "SELECT mail_id, thread_id, parent_mail_id, depth FROM thread_member ORDER BY mail_id"
    ).fetchall()
    bodies = s.writer.execute("SELECT mail_id, new_body_md FROM mail_body ORDER BY mail_id").fetchall()
    with s.batch() as conn:
        conn.execute("DELETE FROM event_cursor")  # 이벤트를 처음부터 다시 받는다
    runner = JobRunner(s, {NORMALIZE: NormalizeJob(s.blobs)})
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    assert [
        tuple(r)
        for r in s.writer.execute(
            "SELECT mail_id, thread_id, parent_mail_id, depth FROM thread_member ORDER BY mail_id"
        )
    ] == [tuple(r) for r in snapshot]
    assert [
        tuple(r) for r in s.writer.execute("SELECT mail_id, new_body_md FROM mail_body ORDER BY mail_id")
    ] == [tuple(r) for r in bodies]


def _render(store: Store, root: Path) -> None:
    from mailmgr.features.ingestion.okf import OKF_RENDER, OkfRenderJob

    with store.batch() as conn:
        conn.execute("DELETE FROM event_cursor WHERE subscriber = 'ingestion.okf'")
    runner = JobRunner(store, {OKF_RENDER: OkfRenderJob(root)})
    assert runner.run(runner.submit(OKF_RENDER)) == JobState.DONE


def test_okf_documents_are_deterministic_and_links_resolve(loaded: Store, tmp_path: Path) -> None:
    import re

    a, b = tmp_path / "a", tmp_path / "b"
    _render(loaded, a)
    _render(loaded, b)
    files_a = sorted(p.relative_to(a).as_posix() for p in a.rglob("*.md"))
    assert files_a == sorted(p.relative_to(b).as_posix() for p in b.rglob("*.md"))
    assert all((a / f).read_bytes() == (b / f).read_bytes() for f in files_a)
    assert (
        sum(1 for f in files_a if re.search(r"/m-\d{6}\.md$", f)) == 296 + 6
    )  # 원본이 메일함에 없는 인용 6개는 복원된 메일
    assert sum(1 for f in files_a if re.search(r"^threads/t-\d{6}\.md$", f)) == _q(
        loaded, "SELECT COUNT(*) FROM thread"
    )
    # 모든 상대 링크가 실제 파일을 가리킨다
    link = re.compile(r"\]\(([^)]+\.md)\)")
    for f in files_a:
        text = (a / f).read_text(encoding="utf-8")
        for target in link.findall(text):
            assert ((a / f).parent / target).resolve().exists(), (f, target)
        for target in re.findall(r'^(?:thread|parent): "([^"]+)"', text, re.M):
            assert ((a / f).parent / target).resolve().exists(), (f, target)
    # 인용 원본이 있으면 인용 내용 대신 링크만 있다
    doc = next(a.rglob("m-*.md"))
    assert "보낸 날짜:" not in "".join(p.read_text(encoding="utf-8") for p in a.rglob("m-*.md"))
    assert doc.read_text(encoding="utf-8").startswith("---\ntype: Mail\n")


def test_matches_ground_truth(loaded: Store) -> None:
    """샘플 배포본의 ground truth(메일별 부모·인용·첨부·새 본문)와 맞춘다."""
    check_ground_truth(loaded)
