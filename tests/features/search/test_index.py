from __future__ import annotations

import json

import pytest

from mailmgr.app.assembly import MIGRATIONS, pin_embedding
from mailmgr.core.embedding import ModelMismatch
from mailmgr.core.jobs import BatchContext, JobState
from mailmgr.core.store import Store
from mailmgr.features.search.adapters.kiwi import KiwiTokenizer, default_tokenizer
from mailmgr.features.search.service import INDEX, chunk_text
from mailmgr.features.triage.service import set_override

from .conftest import BODY, FakeEmbedding, add_attachment, add_mail, indexer, run_index


def test_eligible_restored_short_and_excluded(store: Store) -> None:
    with store.batch() as c:
        add_mail(c, 1)
        add_mail(c, 2, "record_only")
        add_mail(c, 3, "excluded")
        add_mail(c, 4, body="확인했습니다. 감사합니다.")
        add_mail(c, 5, body="확인했습니다. 감사합니다.")
        c.execute("UPDATE mail SET is_restored=1 WHERE id=5")
    fake = FakeEmbedding()
    runner, job = indexer(store, fake)
    run_index(runner)
    c = store.writer
    assert [r[0] for r in c.execute("SELECT owner_key FROM index_source ORDER BY owner_key")] == [
        "1",
        "2",
        "4",
        "5",
    ]
    assert c.execute("SELECT count(*) FROM mail_fts").fetchone()[0] == 4
    assert [r[0] for r in c.execute("SELECT owner_key FROM index_chunk ORDER BY owner_key")] == [
        "1",
        "2",
        "5",
    ]
    assert [r[0] for r in c.execute("SELECT DISTINCT triage_state FROM chunk_vec ORDER BY triage_state")] == [
        "indexed",
        "record_only",
    ]
    assert "비밀 발신자" not in "".join(x for call in fake.calls for x in call)
    assert fake.unloads == 1 and job.lease.owner is None
    before = len(fake.calls)
    run_index(runner)
    assert len(fake.calls) == before


def test_raw_input_summary_skips_kiwi_and_limits_analysis_to_changed_mail(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="첫 번째 메일의 본문에 고유한 단어를 넣었습니다.")
        for mid in range(2, 11):
            add_mail(conn, mid, body=f"두 번째 메일 {mid}의 본문에 별도의 문장을 넣었습니다.")
    tokenizer = default_tokenizer()
    original = tokenizer.analyze
    analyzed: list[str] = []

    def observe(text: str, *, attachment: bool = False):
        analyzed.append(text)
        return original(text, attachment=attachment)

    monkeypatch.setattr(tokenizer, "analyze", observe)
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    analyzed.clear()
    calls = len(fake.calls)
    run_index(runner)
    assert analyzed == []
    assert len(fake.calls) == calls

    with store.batch() as conn:
        conn.execute(
            "UPDATE mail_body SET new_body_md=? WHERE mail_id=1",
            ("수정된 본문에 회의 결과와 예산 변경 사항을 자세히 정리했습니다.",),
        )
    analyzed.clear()
    run_index(runner)
    assert "수정된 본문에 회의 결과와 예산 변경 사항을 자세히 정리했습니다." in analyzed
    assert not any(text.startswith("두 번째 메일") for text in analyzed)
    assert len(fake.calls) == calls + 1


def test_migration_backfills_raw_summary_without_reembedding(tmp_path) -> None:
    store = Store(tmp_path / "v3-store")
    try:
        store.migrate([m for m in MIGRATIONS if m.namespace != "search" or m.version <= 3])
        with store.batch() as conn:
            add_mail(conn, 1)
        fake = FakeEmbedding()
        runner, job = indexer(store, fake)
        write_keywords = job._write_keywords

        # v3 표에는 file_grams 칸이 없으므로 v3 쓰기 형식(조각을 grams 한 칸에)만 재현한다.
        def v3_keywords(conn, mid, keywords, grams="", file_grams=""):  # type: ignore[no-untyped-def]
            doc = conn.execute("INSERT INTO fts_doc(mail_id,live) VALUES (?,1)", (mid,))
            conn.execute(
                "INSERT INTO mail_fts(rowid,subject,body,attachments,grams) VALUES (?,?,?,?,?)",
                (doc.lastrowid, job.tokenize(keywords[0]), job.tokenize(keywords[1]), keywords[2], grams),
            )

        job._write_keywords = v3_keywords  # type: ignore[method-assign]
        run_index(runner)
        calls = len(fake.calls)
        assert store.migrate(MIGRATIONS) == [
            ("search", 4),
            ("search", 5),
            ("search", 6),
            ("search", 7),
            ("search", 8),
            ("search", 9),
            ("search", 10),
            ("search", 11),
            ("search", 12),
        ]
        job._write_keywords = write_keywords  # type: ignore[method-assign]
        run_index(runner)
        assert len(fake.calls) == calls
        value = store.writer.execute("SELECT raw_input_hash FROM index_source").fetchone()[0]
        assert len(value) == 64
    finally:
        store.close()


def test_metadata_change_does_not_recreate_vectors_or_fts(store: Store) -> None:
    with store.batch() as c:
        add_mail(c, 1)
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    before = [tuple(r) for r in store.writer.execute("SELECT * FROM index_chunk")]
    fts = [tuple(r) for r in store.writer.execute("SELECT rowid,* FROM mail_fts")]
    docs = [tuple(r) for r in store.writer.execute("SELECT * FROM fts_doc")]
    calls = len(fake.calls)
    with store.batch() as c:
        set_override(c, 1, "record_only")
    run_index(runner)
    assert len(fake.calls) == calls
    assert [tuple(r) for r in store.writer.execute("SELECT * FROM index_chunk")] == before
    assert [tuple(r) for r in store.writer.execute("SELECT rowid,* FROM mail_fts")] == fts
    assert [tuple(r) for r in store.writer.execute("SELECT * FROM fts_doc")] == docs
    assert store.writer.execute("SELECT triage_state FROM chunk_vec").fetchone()[0] == "record_only"
    with store.batch() as c:
        set_override(c, 1, "indexed")
    run_index(runner)
    assert len(fake.calls) == calls
    with store.batch() as c:
        set_override(c, 1, "excluded")
    run_index(runner)
    for table in ("index_source", "index_chunk", "chunk_vec", "mail_fts"):
        assert store.writer.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0  # noqa: S608 - 상수 목록


def test_shared_file_once_and_highest_state_and_last_owner_excluded(store: Store) -> None:
    with store.batch() as c:
        add_mail(c, 1, "record_only")
        add_mail(c, 2)
        add_attachment(c, 1, name="첫 이름.txt")
        add_attachment(c, 2, name="둘째 이름.txt")
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    c = store.writer
    files = c.execute("SELECT * FROM index_chunk WHERE owner_kind='attachment'").fetchall()
    assert len(files) == 1 and chunk_text(c, files[0]["id"], count_tokens=fake.count_tokens).startswith(
        "첨부: 첫 이름.txt"
    )
    assert (
        c.execute("SELECT triage_state FROM chunk_vec WHERE owner_kind='attachment'").fetchone()[0]
        == "indexed"
    )
    file_id = files[0]["id"]
    with store.batch() as c:
        set_override(c, 2, "excluded")
    run_index(runner)
    assert c.execute("SELECT id FROM index_chunk WHERE owner_kind='attachment'").fetchone()[0] == file_id
    assert (
        c.execute("SELECT triage_state FROM chunk_vec WHERE owner_kind='attachment'").fetchone()[0]
        == "record_only"
    )
    with store.batch() as c:
        set_override(c, 1, "excluded")
    run_index(runner)
    assert c.execute("SELECT count(*) FROM index_source").fetchone()[0] == 0


def test_body_summary_relation_and_attachment_changes_rebuild(store: Store) -> None:
    with store.batch() as c:
        add_mail(c, 1)
        add_attachment(c, 1)
        c.execute("INSERT INTO thread(id,title) VALUES (1,'스레드 제목')")
        c.execute("INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES (1,1,'new')")
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    old = store.writer.execute("SELECT id FROM index_chunk WHERE owner_kind='mail'").fetchone()[0]
    with store.batch() as c:
        c.execute("UPDATE mail_body SET new_body_md=?,signature_md='서명'", (BODY + "\n\n서명",))
    before = len(fake.calls)
    run_index(runner)
    assert len(fake.calls) == before  # 서명만 바뀌면 입력은 같다.
    with store.batch() as c:
        c.execute(
            "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
            " VALUES (1,'done','예산 검토 요약','body','hash')"
        )
        c.execute(
            "INSERT INTO file_relation(mail_id,blob_hash,kind,seq,relation,status)"
            " VALUES (1,?,'attachment',1,'검토를 뒷받침하는 문서','done')",
            ("a" * 64,),
        )
    run_index(runner)
    row = c.execute("SELECT * FROM index_chunk WHERE owner_kind='mail'").fetchone()
    assert row["id"] != old and chunk_text(c, row["id"], count_tokens=fake.count_tokens).startswith(
        "스레드 제목\n예산 검토 요약\n"
    )
    assert chunk_text(c, row["id"], count_tokens=fake.count_tokens).endswith("검토를 뒷받침하는 문서")
    with store.batch() as c:
        c.execute("UPDATE attachment_text SET text_md='변경된 첨부 결과'")
    before = len(fake.calls)
    run_index(runner)
    # 메일 FTS 입력과 파일 벡터 입력이 각각 바뀐다. 한 묶음의 청크는 한 번에 임베딩한다.
    assert len(fake.calls) == before + 1
    assert len(fake.calls[-1]) == 2  # 메일 청크 하나 + 첨부 청크 하나
    with store.batch() as c:
        c.execute("UPDATE mail_body SET new_body_md=?", (BODY + " 추가 본문",))
    before = len(fake.calls)
    run_index(runner)
    assert len(fake.calls) == before + 1


def test_rule_relation_is_not_in_index_header(store: Store) -> None:
    with store.batch() as c:
        add_mail(c, 1)
        c.execute(
            "INSERT INTO file_relation(mail_id,blob_hash,kind,seq,relation,status,method)"
            " VALUES (1,?,'attachment',1,'측정 결과의 세부 수치','done','llm'),"
            " (1,?,'image',0,'인용 부분에 다시 실린 이미지','done','rule')",
            ("a" * 64, "b" * 64),
        )
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    assert len(fake.chunk_texts()) == 1
    assert "측정 결과의 세부 수치" in fake.chunk_texts()[0]
    assert "인용 부분에 다시 실린 이미지" not in fake.chunk_texts()[0]
    old_hash = c.execute("SELECT raw_input_hash FROM index_source WHERE owner_kind='mail'").fetchone()[0]

    with store.batch() as c:
        c.execute("DELETE FROM file_relation WHERE method='rule'")
    run_index(runner)
    assert len(fake.chunk_texts()) == 1
    assert (
        c.execute("SELECT raw_input_hash FROM index_source WHERE owner_kind='mail'").fetchone()[0] == old_hash
    )


def test_model_and_dimension_fixed_atomically(store: Store) -> None:
    with store.batch() as c:
        add_mail(c, 1)
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    assert dict((r[0], json.loads(r[1])) for r in store.writer.execute("SELECT * FROM setting")) == {
        "embedding.model": fake.model_name,
        "embedding.dim": 1024,
    }
    for model, dim in (("another", 1024), (fake.model_name, 512)):
        with pytest.raises(ModelMismatch), store.batch() as c:
            pin_embedding(c, model, dim)
    fake.model_name = "another"
    assert runner.run(runner.submit(INDEX)) == JobState.FAILED
    # 모델 고정 검사에서 멈추면 GPU 임대를 받기 전이라 내릴 모델이 없다.
    assert fake.unloads == 1


def test_korean_particle_search_with_kiwi(store: Store) -> None:
    with store.batch() as c:
        add_mail(c, 1, body="예산을 검토하고 일정은 공유합니다.")
    runner, _ = indexer(store, FakeEmbedding())
    run_index(runner)
    tokens = KiwiTokenizer()("예산을")
    rows = store.writer.execute("SELECT rowid FROM mail_fts WHERE mail_fts MATCH ?", (tokens,)).fetchall()
    assert [r[0] for r in rows] == [1]


def test_kiwi_keeps_irregular_verb_and_adjective_stems() -> None:
    tokens = KiwiTokenizer()("걷다 아름답다 도와주세요").split()
    assert "걷" in tokens and "아름답" in tokens and "돕" in tokens
    assert "다" not in tokens and "어요" not in tokens


def test_whole_batch_rollback_including_existing_vectors_and_setting(store: Store) -> None:
    with store.batch() as c:
        add_mail(c, 1)
        add_mail(c, 2)
    fake = FakeEmbedding()
    fake.fail_at = 1  # 두 메일이 한 묶음이라 임베딩 호출도 하나다.
    runner, _ = indexer(store, fake)
    jid = runner.submit(INDEX)
    assert runner.run(jid) == JobState.FAILED
    for table in (
        "index_source",
        "index_chunk",
        "chunk_vec",
        "mail_fts",
        "fts_doc",
        "setting",
        "job_checkpoint",
    ):
        assert store.writer.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0  # noqa: S608 - 상수 목록
    assert fake.unloads == 1
    fake.fail_at = None
    assert runner.run(jid) == JobState.DONE
    before = [tuple(r) for r in store.writer.execute("SELECT * FROM index_source")]
    with store.batch() as c:
        c.execute("UPDATE mail_body SET new_body_md=new_body_md||' 추가'")
    fake.fail_at = len(fake.calls) + 1
    assert runner.run(runner.submit(INDEX)) == JobState.FAILED
    assert [tuple(r) for r in store.writer.execute("SELECT * FROM index_source")] == before
    assert store.writer.execute("SELECT count(*) FROM chunk_vec").fetchone()[0] == 2


def test_pause_unloads_and_resumes_without_redo(store: Store) -> None:
    with store.batch() as c:
        add_mail(c, 1)
        add_mail(c, 2)
    fake = FakeEmbedding()
    runner, job = indexer(store, fake, batch_size=1)
    original = job.run_batch

    def pause(ctx: BatchContext, cursor: object) -> object:
        result = original(ctx, cursor)
        ctx.conn.execute("UPDATE job SET pause_requested=1 WHERE id=?", (ctx.job_id,))
        return result

    job.run_batch = pause  # type: ignore[assignment]
    jid = runner.submit(INDEX)
    assert runner.run(jid) == JobState.PAUSED
    assert fake.unloads == 1 and len(fake.calls) == 1
    job.run_batch = original  # type: ignore[method-assign]
    assert runner.run(jid) == JobState.DONE
    assert fake.unloads == 2 and len(fake.calls) == 2


def test_gpu_batch_limit_and_readonly_store_extension(store: Store) -> None:
    with store.batch() as c:
        add_mail(c, 1, body=" ".join(f"단어{i}" for i in range(500 * 18)))
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    # 묶음의 청크를 GPU 묶음(16)씩 나눠 넘기고 사이마다 멈춤 요청을 확인한다.
    # 9,000토큰을 500토큰 창·50토큰 겹침으로 나누면 20개다.
    assert [len(call) for call in fake.calls] == [16, 4]
    with store.reader() as reader:
        assert reader.execute("SELECT count(*) FROM chunk_vec").fetchone()[0] == 20
        with pytest.raises(Exception, match="not authorized"):
            reader.execute("SELECT load_extension('anything')")


def test_images_scanned_files_and_keyword_only_files(store: Store) -> None:
    image_key, scan_key, empty_key = "b" * 64, "c" * 64, "d" * 64
    with store.batch() as c:
        add_mail(c, 1, body=f"확인 ![화면](img:{image_key})")
        c.execute("INSERT INTO body_image VALUES (1,1,?,'cid')", (image_key,))
        c.execute("INSERT INTO image VALUES (?,'ok',640,480,0)", (image_key,))
        c.execute(
            "INSERT INTO image_text(blob_hash,status,text_md,description,created_at)"
            " VALUES (?,'done','측정 수치 100','전압 측정 화면','2026-01-01')",
            (image_key,),
        )
        add_mail(c, 2, "record_only")
        add_attachment(c, 2, scan_key, "스캔.pdf")
        c.execute(
            "UPDATE attachment_text SET status='no_text_layer',text_md='' WHERE blob_hash=?", (scan_key,)
        )
        c.execute(
            "INSERT INTO attachment_interpretation(blob_hash,status,description,scan_text,created_at)"
            " VALUES (?,'done','스캔 자료 설명','인식한 문서의 중요한 글자','2026-01-01')",
            (scan_key,),
        )
        add_mail(c, 3, body="확인")
        add_attachment(c, 3, empty_key, "미지원.zip")
        c.execute(
            "UPDATE attachment_text SET status='unsupported',text_md='' WHERE blob_hash=?", (empty_key,)
        )
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake, tokenize=lambda x: x)
    run_index(runner)
    c = store.writer
    assert [
        chunk_text(c, r[0], count_tokens=fake.count_tokens)
        for r in c.execute("SELECT id FROM index_chunk ORDER BY id")
    ] == fake.calls[0]
    image = chunk_text(
        c,
        c.execute("SELECT id FROM index_chunk WHERE owner_kind='image'").fetchone()[0],
        count_tokens=fake.count_tokens,
    )
    assert "전압 측정 화면" in image and "측정 수치 100" in image
    scan = chunk_text(
        c,
        c.execute("SELECT id FROM index_chunk WHERE owner_kind='attachment'").fetchone()[0],
        count_tokens=fake.count_tokens,
    )
    assert "스캔 자료 설명" in scan and "인식한 문서의 중요한 글자" in scan
    assert c.execute("SELECT count(*) FROM index_source WHERE owner_kind='attachment'").fetchone()[0] == 1
    assert (
        c.execute(
            "SELECT d.mail_id FROM mail_fts JOIN fts_doc d ON d.docid=mail_fts.rowid"
            " WHERE mail_fts MATCH ? AND d.live=1",
            ('"미지원.zip"',),
        ).fetchone()[0]
        == 3
    )
    assert (
        c.execute("SELECT count(*) FROM index_chunk WHERE owner_kind='mail' AND owner_key='1'").fetchone()[0]
        == 1
    )
    with store.batch() as c:
        c.execute("UPDATE image SET is_decorative=1")
    run_index(runner)
    assert c.execute("SELECT count(*) FROM index_chunk WHERE owner_kind='image'").fetchone()[0] == 0
    assert (
        c.execute("SELECT count(*) FROM index_chunk WHERE owner_kind='mail' AND owner_key='1'").fetchone()[0]
        == 0
    )


def test_mail_delete_prunes_all_owned_rows(store: Store) -> None:
    with store.batch() as c:
        add_mail(c, 1)
        add_attachment(c, 1)
    runner, _ = indexer(store, FakeEmbedding())
    run_index(runner)
    with store.batch() as c:
        c.execute("DELETE FROM attachment")
        c.execute("DELETE FROM mail_body")
        c.execute("DELETE FROM triage_override")
        c.execute("DELETE FROM mail")
    run_index(runner)
    assert store.writer.execute("SELECT count(*) FROM index_source").fetchone()[0] == 0
    assert store.writer.execute("SELECT count(*) FROM chunk_vec").fetchone()[0] == 0
    assert store.writer.execute("SELECT count(*) FROM mail_fts").fetchone()[0] == 0


def test_unchanged_index_run_does_not_take_gpu(store: Store) -> None:
    with store.batch() as c:
        add_mail(c, 1)
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    calls, unloads = len(fake.calls), fake.unloads
    run_index(runner)
    # 바뀐 것이 없으면 임베딩도, GPU 임대(다른 사용자의 모델 내리기)도 없다.
    assert len(fake.calls) == calls and fake.unloads == unloads
