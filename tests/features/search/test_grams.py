from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.core.jobs import JobState
from mailmgr.core.store import Store
from mailmgr.features.search.adapters.kiwi import KiwiTokenizer, default_tokenizer
from mailmgr.features.search.domain.grams import gram_field, gram_phrase, noun_grams, query_grams
from mailmgr.features.search.domain.rules import attachment_keywords, attachment_prefix

from .conftest import FakeEmbedding, add_attachment, add_mail, indexer, run_index
from .test_acceptance import hits
from .test_contentless import matches


@pytest.mark.parametrize("word", ["절연", "", "ABC", "절연2저항", "절연ABC", "123", "가나다!"])
def test_only_korean_nouns_of_three_or_more_characters_have_grams(word: str) -> None:
    assert noun_grams(word) == []


def test_grams_keep_order_and_deduplicate_words_across_fields() -> None:
    expected = ["배전", "전반", "반절", "절연", "연저", "저항"]
    assert noun_grams("배전반절연저항") == expected
    tokens = [
        ("배전반절연저항", "NNG"),
        ("다르다", "VA"),
        ("배전반절연저항", "NNP"),
        ("측정값", "NNP"),
        ("무시어", "SL"),
        ("무시어", "NNB"),
    ]
    assert gram_field(tokens) == " ".join([*expected, "측정", "정값"])
    assert gram_field(tokens) == gram_field(tokens)


def test_query_combines_only_adjacent_nouns_in_one_word() -> None:
    assert query_grams([("절연", "NNG", 0, 2), ("저항", "NNG", 2, 4), ("은", "JX", 4, 5)]) == [
        ["절연", "연저", "저항"]
    ]
    assert query_grams([("절연", "NNG", 0, 2), ("저항", "NNG", 3, 5)]) == []
    assert query_grams([("절연", "NNG", 0, 2), ("!", "SF", 2, 3), ("저항", "NNG", 3, 5)]) == []


@pytest.mark.parametrize("query", ["절연저항", "절연저항은", '"절연저항" OR * : ( )'])
def test_real_query_analysis_and_safe_phrase(query: str) -> None:
    assert KiwiTokenizer().gram_phrases(query) == ['{grams file_grams} : "절연 연저 저항"']


@pytest.mark.slow
def test_multiple_query_words_keep_separate_phrases_and_quote_safely() -> None:
    assert KiwiTokenizer().gram_phrases("절연저항 측정값") == [
        '{grams file_grams} : "절연 연저 저항"',
        '{grams file_grams} : "측정 정값"',
    ]
    assert KiwiTokenizer().gram_phrases('" OR * : ( )') == []
    assert KiwiTokenizer().gram_phrases("반절") == []
    assert gram_phrase(['a" OR body : "secret'], ("grams",)) == 'grams : "a"" OR body : ""secret"'
    assert KiwiTokenizer().gram_phrases("절연저항", ("grams",)) == ['grams : "절연 연저 저항"']
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE f USING fts5(grams,file_grams,body)")
        conn.execute("INSERT INTO f VALUES ('other','other','secret')")
        assert (
            conn.execute(
                "SELECT rowid FROM f WHERE f MATCH ?", (gram_phrase(['a" OR body : "secret']),)
            ).fetchall()
            == []
        )
    finally:
        conn.close()


@pytest.mark.slow
def test_body_compound_phrase_matches_embedded_term_but_not_accidental_grams(store: Store) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="배전반절연저항 측정값")
        add_mail(conn, 2, body="반절만 확인")
        add_mail(conn, 3, body="절연체 저항값 검토")
    runner, _ = indexer(store, FakeEmbedding())
    run_index(runner)
    assert matches(store, KiwiTokenizer().gram_phrases("절연저항")[0]) == [1]
    assert hits(store, "절연저항") == [1]


@pytest.mark.parametrize("kind", ["attachment", "scan", "image"])
def test_file_grams_only_use_selected_nouns_plus_name_and_description(
    store: Store, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    # 제어된 명사로 상한을 시험한다. 형태소 사전의 분할 차이에 의존하지 않는다.
    words = ["가나" + chr(0xAC00 + index) for index in range(105)]
    text = " ".join([*words, *([words[0]] * 1895), "금지어휘"])
    tokenizer = default_tokenizer()
    monkeypatch.setattr(tokenizer, "analyze", lambda text, **kwargs: [(word, "NNG") for word in text.split()])
    with store.batch() as conn:
        add_mail(conn, 1, body="파일이름")
        add_attachment(conn, 1, name="파일이름")
        conn.execute("UPDATE mail SET subject='파일이름'")
        if kind == "image":
            conn.execute("INSERT INTO image VALUES (?,'ok',640,480,0)", ("a" * 64,))
            conn.execute(
                "INSERT INTO image_text(blob_hash,status,text_md,description,created_at)"
                " VALUES (?,'done',?,'항상설명','now')",
                ("a" * 64, text),
            )
        else:
            conn.execute(
                "UPDATE attachment_text SET text_md=?,status=?",
                (text if kind == "attachment" else "", "done" if kind == "attachment" else "no_text_layer"),
            )
            conn.execute(
                "INSERT INTO attachment_interpretation(blob_hash,status,scan_text,description,created_at)"
                " VALUES (?,'done',?,'항상설명','now')",
                ("a" * 64, text if kind == "scan" else ""),
            )
    runner, job = indexer(store, FakeEmbedding())
    run_index(runner)
    source = job.sources(store.writer)[("mail", "1")]
    assert source.grams.split().count("파일") == 1
    assert "파일" not in source.file_grams.split()  # 제목·본문에 있는 명사는 첨부 조각에 다시 넣지 않는다
    for word in [*words[:100], "파일이름", "항상설명"]:
        assert matches(store, gram_phrase(noun_grams(word))) == [1]
    for word in [*words[100:], "금지어휘"]:
        assert matches(store, gram_phrase(noun_grams(word))) == []


def test_file_keyword_text_is_identical_to_v2_policy() -> None:
    tokenizer = default_tokenizer()
    count = FakeEmbedding().count_tokens
    text = " ".join([*(f"PART{index}" for index in range(105)), "PART104", "배전반절연저항", "345,000원"])
    description = "절연저항 측정값과 AB-123X 검토 자료입니다."
    selected = attachment_keywords(tokenizer.analyze(attachment_prefix(text, count), attachment=True))
    legacy = " ".join(dict.fromkeys([*selected, *tokenizer(description).split()]))
    assert tokenizer.file_keywords(text, description, count) == legacy


@pytest.mark.parametrize("fail_once", [False, True])
def test_v3_rebuilds_keywords_without_touching_v2_vectors(tmp_path: Path, fail_once: bool) -> None:
    store = Store(tmp_path / "upgrade-grams")
    try:
        store.migrate([m for m in MIGRATIONS if m.namespace != "search" or m.version <= 2])
        with store.batch() as conn:
            add_mail(conn, 1, body="배전반절연저항 점검 자료와 검토 결과를 함께 보냅니다.")
            add_attachment(conn, 1)
        fake = FakeEmbedding()
        runner, job = indexer(store, fake)

        # v2 쓰기 형식만 재현하고 나머지는 현재 색인 경로와 같은 지문·벡터를 쓴다.
        def old_keywords(
            conn: sqlite3.Connection,
            mid: int,
            keywords: tuple[str, str, str],
            grams: str = "",
            file_grams: str = "",
        ) -> None:
            doc = conn.execute("INSERT INTO fts_doc(mail_id,live) VALUES (?,1)", (mid,))
            conn.execute(
                "INSERT INTO mail_fts(rowid,subject,body,attachments) VALUES (?,?,?,?)",
                (doc.lastrowid, job.tokenize(keywords[0]), job.tokenize(keywords[1]), keywords[2]),
            )

        job._write_keywords = old_keywords  # type: ignore[method-assign]
        # v3 전에는 재구성 표시 표도 없다.
        job._compact_keywords = lambda conn: None  # type: ignore[method-assign]
        run_index(runner)
        before = {
            table: [tuple(r) for r in store.writer.execute(f"SELECT * FROM {table}")]  # noqa: S608
            for table in ("index_source", "index_chunk", "chunk_vec")
        }
        assert store.migrate(MIGRATIONS) == [
            ("search", 3),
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
        assert matches(store, 'grams : "절연 연저 저항"') == []
        fake.calls.clear()
        runner, job = indexer(store, fake)
        if fail_once:
            tokenize = job.tokenize

            def fail_keywords(text: str) -> str:
                raise ValueError("키워드 재구성 실패")

            job.tokenize = fail_keywords
            jid = runner.submit(job.kind)
            assert runner.run(jid) == JobState.FAILED
            assert store.writer.execute("SELECT 1 FROM search_keyword_rebuild").fetchone() is not None
            assert store.writer.execute("SELECT count(*) FROM fts_doc").fetchone()[0] == 0
            assert fake.chunk_texts() == []
            job.tokenize = tokenize
            assert runner.run(jid) == JobState.DONE
        else:
            run_index(runner)
        assert fake.chunk_texts() == []
        assert matches(store, 'grams : "절연 연저 저항"') == [1]
        assert store.writer.execute("SELECT 1 FROM search_keyword_rebuild").fetchone() is None
        for table, rows in before.items():
            actual = [tuple(r) for r in store.writer.execute(f"SELECT * FROM {table}")]  # noqa: S608
            if table == "index_source":
                actual = [row[:6] for row in actual]
            assert actual == rows
        run_index(runner)
        assert fake.chunk_texts() == []
        assert store.writer.execute("SELECT count(*) FROM fts_doc").fetchone()[0] == 1
    finally:
        store.close()
