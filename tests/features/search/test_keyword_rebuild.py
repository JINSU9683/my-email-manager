"""키워드 표 다시 채우기: 옛 방식과 같은 결과, 짧은 쓰기 트랜잭션, 멈춤·끼어들기에 안전(2026-12-12)."""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from time import perf_counter
from typing import Any

import pytest

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.core.events import unfinished
from mailmgr.core.jobs import BatchContext, JobState
from mailmgr.core.store import Store
from mailmgr.features.search import service
from mailmgr.features.search.adapters.kiwi import default_tokenizer
from mailmgr.features.search.query import SearchService
from mailmgr.features.search.service import INDEX, IndexJob
from mailmgr.features.triage.service import set_override

from .conftest import FakeEmbedding, add_attachment, add_mail, indexer, run_index

BODIES = [
    "배전반절연저항 점검 자료와 검토 결과를 함께 보냅니다. Àccent CAFÉ İstanbul",
    "HPM-1200S 345,000원 견적 검토 부탁드립니다.\n\n| 항목 | 값 |\n|---|---|\n| 온도 | 25.5℃ |",
    "",
    "漢字 혼용 문서와 日本語 カタカナ 그리고 ﬁ 합자, ẞ 문자, 👍 이모지입니다.",
    "극저온센서 납품일은 11월 20일로 확정되었습니다. 반복 반복 반복 확인 확인",
    "네, 확인했습니다.",
]


def seed(conn: sqlite3.Connection, count: int = 18) -> None:
    """제목·본문·첨부·이미지·인용·복원·기록 전용·제외가 섞인 메일함."""
    for mid in range(1, count + 1):
        state = {5: "record_only", 9: "excluded"}.get(mid, "indexed")
        add_mail(conn, mid, state, BODIES[mid % len(BODIES)] + (f" 고유{mid}" if mid % 3 else ""))
    conn.execute("UPDATE mail SET subject=NULL WHERE id=4")
    conn.execute("UPDATE mail SET is_restored=1 WHERE id IN (7,8)")
    add_attachment(conn, 2, "a" * 64, "배전반절연저항_성적서 v2.xlsx")
    add_attachment(conn, 3, "a" * 64, "다른 이름.xlsx")  # 같은 파일, 다른 이름
    add_attachment(conn, 7, "b" * 64, "복원 첨부.pdf")
    conn.execute(
        "INSERT INTO attachment_interpretation(blob_hash,status,description,created_at)"
        " VALUES (?,'done','냉각펌프진동 측정 성적서입니다.','2026-01-01')",
        ("a" * 64,),
    )
    conn.execute("INSERT INTO image VALUES (?,'ok',640,480,0)", ("c" * 64,))
    conn.execute(
        "INSERT INTO image_text(blob_hash,status,text_md,description,created_at)"
        " VALUES (?,'done','현장사진글자 밸브','설비 사진입니다','2026-01-01')",
        ("c" * 64,),
    )
    conn.execute("INSERT INTO body_image VALUES (6,1,?,'cid')", ("c" * 64,))
    conn.execute(
        "INSERT INTO body_block(mail_id,seq,kind,text_md,quote_header)"
        " VALUES (1,1,'quote','인용에만 있는 초전도자석 이야기','From: 합성 발신자')"
    )


def keyword_tables(conn: sqlite3.Connection) -> dict[str, list[tuple[Any, ...]]]:
    """키워드 표의 모든 내용: 행 연결, 칸·위치까지 포함한 토큰, 칸별 토큰 수."""
    conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.seen USING fts5vocab(main,mail_fts,instance)")
    return {
        "fts_doc": [tuple(r) for r in conn.execute("SELECT * FROM fts_doc ORDER BY docid")],
        "tokens": [
            tuple(r) for r in conn.execute('SELECT * FROM temp.seen ORDER BY doc,col,"offset"').fetchall()
        ],
        "sizes": [tuple(r) for r in conn.execute("SELECT id,sz FROM mail_fts_docsize ORDER BY id")],
        "reserved": [tuple(r) for r in conn.execute("SELECT * FROM search_keyword_rebuild")],
    }


def legacy_rebuild(store: Store, job: IndexJob, *, rebuild: bool) -> dict[str, list[tuple[Any, ...]]]:
    """옛 방식(2026-12-12 전): 비운 뒤 모든 메일을 원천에서 다시 토큰화한다. 결과만 읽고 되돌린다."""
    conn = store.writer
    conn.execute("BEGIN IMMEDIATE")
    try:
        mids = [
            int(r[0])
            for r in conn.execute(
                "SELECT owner_key FROM index_source WHERE owner_kind='mail'"
                " ORDER BY CAST(owner_key AS INTEGER)"
                if rebuild
                else "SELECT mail_id FROM fts_doc WHERE live=1 ORDER BY mail_id"
            )
        ]
        conn.execute("INSERT INTO mail_fts(mail_fts) VALUES ('delete-all')")
        conn.execute("DELETE FROM fts_doc")
        cache: service.FileCache = {}
        names, quotes = service._file_names(conn), service.quote_blocks(conn)
        for mid in mids:
            source, _ = service._mail_source(
                conn, mid, "", job.embedding.count_tokens, cache, names, tuple(quotes.get(mid, ()))
            )
            if source is None or source.keywords is None:
                continue
            doc = conn.execute("INSERT INTO fts_doc(mail_id,live) VALUES (?,1)", (mid,))
            conn.execute(
                "INSERT INTO mail_fts(rowid,subject,body,attachments,grams,file_grams) VALUES (?,?,?,?,?,?)",
                (
                    doc.lastrowid,
                    job.tokenize(source.keywords[0]),
                    job.tokenize(source.keywords[1]),
                    source.keywords[2],
                    source.grams,
                    source.file_grams,
                ),
            )
        conn.execute("DELETE FROM search_keyword_rebuild")
        return keyword_tables(conn)
    finally:
        conn.execute("ROLLBACK")


def make_dead_rows(conn: sqlite3.Connection) -> None:
    """두 통을 빼고 네 통을 고쳐 죽은 행을 20% 넘게 만든다."""
    set_override(conn, 10, "excluded")
    conn.execute("UPDATE triage_override SET state='excluded' WHERE mail_id=11")
    for mid in (1, 2, 12, 13):
        conn.execute("UPDATE mail_body SET new_body_md=? WHERE mail_id=?", (f"새로 쓴 본문 수정{mid}", mid))


def reserve_after_rule_change(conn: sqlite3.Connection) -> None:
    """칸 구성을 바꾸는 검색 마이그레이션(v3·v6)이 남기는 상태."""
    conn.execute("INSERT INTO mail_fts(mail_fts) VALUES ('delete-all')")
    conn.execute("DELETE FROM fts_doc")
    conn.execute("INSERT OR IGNORE INTO search_keyword_rebuild VALUES (1)")


def reserve_only(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT OR IGNORE INTO search_keyword_rebuild VALUES (1)")


def reserve_and_change(conn: sqlite3.Connection) -> None:
    reserve_after_rule_change(conn)
    make_dead_rows(conn)


def search(conn: sqlite3.Connection, fake: FakeEmbedding) -> dict[str, list[tuple[int, Any]]]:
    queries = (
        "절연저항",
        "점검 자료",
        "HPM-1200S",
        "초전도자석",
        "냉각펌프진동",
        "수정12",
        "고유10",
        "밸브",
        "café",
    )
    result = {}
    for query in queries:
        found = SearchService(fake).search(conn, query, mode="keyword", rewrite=False, rerank=False)
        result[query] = [(item["mail_id"], item["subject"]) for item in found["items"]]
    return result


# --- 옛 방식과 같은 결과 --------------------------------------------------------------------------


@pytest.mark.parametrize("batch_size", [1, 50])
@pytest.mark.parametrize(
    ("change", "rebuild"),
    [
        (make_dead_rows, False),
        (reserve_after_rule_change, True),
        (reserve_only, True),
        (reserve_and_change, True),
        (None, True),  # 새 저장소의 첫 색인(마이그레이션이 남긴 예약)
    ],
    ids=["dead", "rule_change", "reserved", "rule_change_and_edits", "first_index"],
)
def test_rebuilt_tables_are_identical_to_the_old_full_rebuild(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    batch_size: int,
    change: Callable[[sqlite3.Connection], None] | None,
    rebuild: bool,
) -> None:
    monkeypatch.setattr(service, "KEYWORD_FILL", 4)
    with store.batch() as conn:
        seed(conn)
    fake = FakeEmbedding()
    runner, job = indexer(store, fake, batch_size=batch_size)
    replaced: list[int] = []
    original = IndexJob._compact_keywords

    def compact(self: IndexJob, conn: sqlite3.Connection, rows: dict[int, Any]) -> None:
        replaced.append(len(rows))
        original(self, conn, rows)

    monkeypatch.setattr(IndexJob, "_compact_keywords", compact)
    run_index(runner)
    if change is not None:
        replaced.clear()
        with store.batch() as conn:
            change(conn)
        run_index(runner)
    assert len(replaced) == 1
    actual = keyword_tables(store.writer)
    assert actual["reserved"] == [] and len(actual["fts_doc"]) == replaced[0] > 10
    assert actual == legacy_rebuild(store, job, rebuild=rebuild)
    hits = search(store.writer, fake)
    assert hits["절연저항"] and hits["초전도자석" if change in (None, reserve_only) else "점검 자료"]


@pytest.mark.slow
def test_indexed_tokens_survive_another_round_for_every_character() -> None:
    """토큰을 그대로 옮기는 근거: 어떤 문자든 한 번 색인한 토큰을 다시 넣으면 같은 토큰·위치·길이다."""
    with closing(sqlite3.connect(":memory:")) as conn:
        for name in ("first", "second"):
            conn.execute(f"CREATE VIRTUAL TABLE {name} USING fts5(x, content='', tokenize='unicode61')")
            conn.execute(f"CREATE VIRTUAL TABLE {name}_seen USING fts5vocab({name}, instance)")
        characters = (chr(c) for c in range(1, sys.maxunicode + 1) if not 0xD800 <= c <= 0xDFFF)
        conn.executemany(
            "INSERT INTO first(rowid,x) VALUES (?,?)",
            ((ord(c), f"{c} a{c} {c}b a{c}b {c}{c}") for c in characters),
        )
        texts: dict[int, list[str]] = {}
        for doc, term in conn.execute('SELECT doc,term FROM first_seen ORDER BY doc,"offset"'):
            texts.setdefault(doc, []).append(term)
        conn.executemany(
            "INSERT INTO second(rowid,x) VALUES (?,?)",
            ((doc, " ".join(terms)) for doc, terms in texts.items()),
        )
        for query in (
            'SELECT doc,term,"offset" FROM {}_seen ORDER BY doc,"offset"',
            "SELECT id,sz FROM {}_docsize WHERE id IN (SELECT id FROM second_docsize) ORDER BY id",
        ):
            pair = (conn.execute(query.format(name)) for name in ("first", "second"))
            assert all(a == b for a, b in zip(*pair, strict=True)), query


# --- 트랜잭션 밖에서, 다시 분석하지 않고 ----------------------------------------------------------


def test_compaction_moves_indexed_tokens_without_analyzing_unchanged_mail(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        seed(conn)
    runner, job = indexer(store, FakeEmbedding(), batch_size=1)
    run_index(runner)
    with store.batch() as conn:
        make_dead_rows(conn)
    read: list[str] = []
    original = job._indexed_keywords

    def indexed(conn: sqlite3.Connection, mids: Any) -> Any:
        assert not store.writer.in_transaction
        read.append("indexed")
        return original(conn, mids)

    monkeypatch.setattr(job, "_indexed_keywords", indexed)
    monkeypatch.setattr(job, "_source_keywords", lambda *_: pytest.fail("원천을 다시 분석했다"))
    run_index(runner)
    assert read == ["indexed"]
    assert store.writer.execute("SELECT COUNT(*) FROM fts_doc WHERE live=0").fetchone()[0] == 0


def test_rule_change_analyzes_sources_outside_the_write_transaction(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        seed(conn)
    run_index(indexer(store, FakeEmbedding())[0])
    with store.batch() as conn:
        reserve_after_rule_change(conn)
    tokenizer, analyzed = default_tokenizer(), []
    original = tokenizer.analyze

    def analyze(text: str, *, attachment: bool = False) -> list[tuple[str, str]]:
        # 첨부 이름·사람 표는 바뀐 것이 있을 때만 쓰기 안에서 짧게 다시 채운다. 여기서는 바뀐 것이 없다.
        assert not store.writer.in_transaction
        analyzed.append(text)
        return original(text, attachment=attachment)

    monkeypatch.setattr(tokenizer, "analyze", analyze)
    run_index(indexer(store, FakeEmbedding())[0])
    assert analyzed


# --- 도중의 검색 ----------------------------------------------------------------------------------


def test_other_connections_see_the_old_table_until_the_replacement_commits(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        seed(conn)
    fake = FakeEmbedding()
    runner, job = indexer(store, fake, batch_size=50)
    run_index(runner)
    with closing(store.reader()) as reader:
        old_table, old_hits = keyword_tables(reader), search(reader, fake)
    with store.batch() as conn:
        make_dead_rows(conn)
        edited = [
            r[0] for r in conn.execute("SELECT mail_id FROM mail_body WHERE new_body_md LIKE '새로 쓴%'")
        ]
    seen: list[int] = []
    insert, indexed = IndexJob._insert_keywords, job._indexed_keywords

    def check() -> None:
        with closing(store.reader()) as reader:
            assert keyword_tables(reader) == old_table
            for query, hits in search(reader, fake).items():
                # 등재 상태는 바로 반영된다. 키워드로 찾는 메일 자체는 옛 표와 같다.
                assert hits == [hit for hit in old_hits[query] if hit[0] not in (10, 11)], query

    def inserting(conn: sqlite3.Connection, mid: int, row: Any) -> None:
        insert(conn, mid, row)
        seen.append(mid)
        if len(seen) % 5 == 0:
            check()

    def preparing(conn: sqlite3.Connection, mids: Any) -> Any:
        rows = indexed(conn, mids)
        check()
        return rows

    monkeypatch.setattr(IndexJob, "_insert_keywords", staticmethod(inserting))
    monkeypatch.setattr(job, "_indexed_keywords", preparing)
    run_index(runner)
    assert len(seen) > 10 and edited == [1, 2, 12, 13]
    with closing(store.reader()) as reader:
        assert [hit[0] for hit in search(reader, fake)["수정12"]][:1] == [12]


# --- 멈춤·실패·끼어들기 ---------------------------------------------------------------------------


def test_rule_change_rebuild_resumes_where_it_stopped(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "KEYWORD_FILL", 3)
    with store.batch() as conn:
        seed(conn)
    run_index(indexer(store, FakeEmbedding())[0])
    with store.batch() as conn:
        reserve_after_rule_change(conn)
    filled: list[list[int]] = []
    original = IndexJob._source_keywords

    def sources(self: IndexJob, conn: sqlite3.Connection, mids: list[int]) -> Any:
        filled.append(mids)
        return original(self, conn, mids)

    monkeypatch.setattr(IndexJob, "_source_keywords", sources)
    runner, _ = indexer(store, FakeEmbedding())
    jid = runner.submit(INDEX)
    # 두 묶음을 저장한 뒤 멈춘다(사용 시작·서버 종료).
    count = "SELECT COUNT(*) FROM fts_doc"
    state = runner.run(jid, stop_requested=lambda: store.writer.execute(count).fetchone()[0] >= 6)
    assert state == JobState.PAUSED
    assert store.writer.execute(count).fetchone()[0] == 6
    assert store.writer.execute("SELECT COUNT(*) FROM search_keyword_rebuild").fetchone()[0] == 1

    # 이어 하는 실행에서 한 번 실패해도 앞에서 저장한 묶음은 남는다.
    runner, job = indexer(store, FakeEmbedding())
    tokenize, job.tokenize = job.tokenize, lambda text: (_ for _ in ()).throw(ValueError("분석 실패"))
    assert runner.run(jid) == JobState.FAILED
    assert store.writer.execute(count).fetchone()[0] == 6
    job.tokenize = tokenize
    assert runner.run(jid) == JobState.DONE
    # filled[2]는 실패한 묶음이다.
    done = [mid for mids in filled[:2] + filled[3:] for mid in mids]
    assert sorted(done) == sorted(set(done)) and len(done) == 17  # 저장한 메일은 다시 분석하지 않는다
    assert keyword_tables(store.writer) == legacy_rebuild(store, job, rebuild=True)


def test_compaction_interrupted_before_the_write_changes_nothing_and_runs_again(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        seed(conn)
    run_index(indexer(store, FakeEmbedding())[0])
    with store.batch() as conn:
        make_dead_rows(conn)
    before = keyword_tables(store.writer)
    runner, job = indexer(store, FakeEmbedding())
    stop: list[bool] = []
    original = job._indexed_keywords
    monkeypatch.setattr(job, "_indexed_keywords", lambda *args: (stop.append(True), original(*args))[1])
    jid = runner.submit(INDEX)
    assert runner.run(jid, stop_requested=lambda: bool(stop)) == JobState.PAUSED
    assert keyword_tables(store.writer) == before
    runner, job = indexer(store, FakeEmbedding())  # 서버를 다시 켠 상황
    assert runner.run(jid) == JobState.DONE
    assert keyword_tables(store.writer) == legacy_rebuild(store, job, rebuild=False)


def test_keyword_table_changed_after_preparing_is_prepared_again(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """준비와 저장 사이에 다른 색인이 메일을 다시 넣거나 빼면, 옛 토큰으로 덮거나 되살리지 않는다."""
    with store.batch() as conn:
        seed(conn)
    run_index(indexer(store, FakeEmbedding())[0])
    with store.batch() as conn:
        make_dead_rows(conn)
    runner, job = indexer(store, FakeEmbedding())
    original, prepared = job._indexed_keywords, []

    def indexed(conn: sqlite3.Connection, mids: Any) -> Any:
        rows = original(conn, mids)
        prepared.append(sorted(mids))
        if len(prepared) == 1:
            with store.batch() as other:
                other.execute("UPDATE fts_doc SET live=0 WHERE mail_id IN (14,15)")
                row = ("끼어든제목", "끼어든본문", "", "", "")
                IndexJob._insert_keywords(other, 15, row)
        return rows

    monkeypatch.setattr(job, "_indexed_keywords", indexed)
    run_index(runner)
    assert len(prepared) == 2 and 14 in prepared[0] and 14 not in prepared[1]
    live = {r[0] for r in store.writer.execute("SELECT mail_id FROM fts_doc WHERE live=1")}
    assert 14 not in live and {15, 16} <= live
    found = store.writer.execute(
        "SELECT d.mail_id FROM mail_fts JOIN fts_doc d ON d.docid=mail_fts.rowid"
        " WHERE mail_fts MATCH '끼어든본문' AND d.live=1"
    ).fetchall()
    assert [r[0] for r in found] == [15]


def test_mail_excluded_during_the_rebuild_is_left_for_the_next_run(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """다시 채우는 동안 화면에서 뺀 메일을 완료로 표시하면 다음 실행이 지우지 않아 검색에 남는다."""
    with store.batch() as conn:
        seed(conn)
    run_index(indexer(store, FakeEmbedding())[0])
    with store.batch() as conn:
        reserve_after_rule_change(conn)
    runner, job = indexer(store, FakeEmbedding())
    original, decided = job._source_keywords, []

    def sources(conn: sqlite3.Connection, mids: list[int]) -> Any:
        rows = original(conn, mids)
        if not decided:
            decided.append(16)
            with store.batch() as other:
                set_override(other, 16, "excluded")
        return rows

    monkeypatch.setattr(job, "_source_keywords", sources)
    run_index(runner)
    predicate, args = unfinished(INDEX, service.INDEX_TYPES, service._raw_hash("pipeline"))
    pending = "SELECT m.id FROM mail m WHERE m.id=16 AND (" + predicate + ")"  # noqa: S608
    assert store.writer.execute(pending, args).fetchone() is not None
    run_index(indexer(store, FakeEmbedding())[0])
    assert store.writer.execute("SELECT 1 FROM fts_doc WHERE mail_id=16 AND live=1").fetchone() is None
    assert store.writer.execute(pending, args).fetchone() is None


# --- 보유 시간 ------------------------------------------------------------------------------------


@pytest.mark.timing
@pytest.mark.parametrize("change", ["dead", "rule_change"])
def test_rebuild_write_transactions_stay_short_on_many_mails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """메일 수에 비례하는 분석이 트랜잭션에 남으면 실패한다. 한도는 slow_write 기준(2초)의 절반이다."""
    count, limit = 1500, 1.0
    sentence = "배전반 절연저항 점검 결과와 냉각 펌프 진동 측정값을 공유합니다. 교체 일정 {} 검토 바랍니다. "
    store = Store(tmp_path, background=True)
    store.migrate(MIGRATIONS)
    with store.batch() as conn:
        for mid in range(1, count + 1):
            add_mail(conn, mid, body="".join(sentence.format(mid * 10 + n) for n in range(12)))
    run_index(indexer(store, FakeEmbedding())[0])
    with store.batch() as conn:
        if change == "dead":
            extra = [(count + n, n) for n in range(1, count // 4 + 1)]
            conn.executemany("INSERT INTO fts_doc(docid,mail_id,live) VALUES (?,?,0)", extra)
        else:
            reserve_after_rule_change(conn)
    held: list[float] = []
    original = Store.batch

    @contextmanager
    def batch(self: Store) -> Iterator[sqlite3.Connection]:
        with original(self) as conn:
            started = perf_counter()
            yield conn
            held.append(perf_counter() - started)

    monkeypatch.setattr(Store, "batch", batch)
    run_index(indexer(store, FakeEmbedding(), batch_size=1)[0])
    rows = store.writer.execute("SELECT COUNT(*),SUM(live) FROM fts_doc").fetchone()
    store.close()
    assert tuple(rows) == (count, count)
    assert max(held) < limit, sorted(held, reverse=True)[:5]


def test_direct_batch_without_prepare_still_compacts(store: Store) -> None:
    """준비 없이 부른 묶음(시험·도구)도 같은 결과를 낸다."""
    with store.batch() as conn:
        seed(conn)
    _, job = indexer(store, FakeEmbedding())
    run_index(indexer(store, FakeEmbedding())[0])
    with store.batch() as conn:
        make_dead_rows(conn)
    with store.batch() as conn:
        assert job.run_batch(BatchContext(conn, 0, {}), None).done
    job.finish()
    assert keyword_tables(store.writer) == legacy_rebuild(store, job, rebuild=False)
