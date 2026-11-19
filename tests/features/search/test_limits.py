from __future__ import annotations

from itertools import pairwise

import pytest

from mailmgr.core.store import Store
from mailmgr.features.search.domain import rules
from mailmgr.features.search.service import chunk_text

from .conftest import FakeEmbedding, add_attachment, add_mail, indexer, run_index
from .test_contentless import matches


def test_only_forced_mail_windows_overlap() -> None:
    text = " ".join(f"word{i}" for i in range(1100))
    spans = rules.split_chunks(text, lambda x: len(x.split()), overlap=50)
    pieces = [text[a:b].split() for a, b in spans]
    assert [len(p) for p in pieces] == [500, 500, 200]
    assert pieces[0][-50:] == pieces[1][:50]
    assert pieces[1][-50:] == pieces[2][:50]
    assert pieces[-1][-1] == "word1099"
    for separator in ("\n", "\n\n"):
        text = separator.join(" ".join([word] * 300) for word in ("first", "second", "third"))
        spans = rules.split_chunks(text, lambda x: len(x.split()), overlap=50)
        assert [text[a:b].split() for a, b in spans] == [["first"] * 300, ["second"] * 300, ["third"] * 300]


def test_window_overlap_does_not_cross_line_boundaries() -> None:
    text = "before\n" + " ".join(f"word{i}" for i in range(1000)) + "\nafter"
    spans = rules.split_chunks(text, lambda x: len(x.split()), overlap=50)
    pieces = [text[a:b].split() for a, b in spans]
    assert pieces[0] == ["before"]
    assert pieces[1][-50:] == pieces[2][:50]
    assert sum(p.count("before") for p in pieces) == 1
    assert sum(p.count("after") for p in pieces) == 1


def test_attachment_keyword_selection_is_bounded_stable_and_pos_filtered() -> None:
    # 첫 등장 순서와 빈도가 다르면 빈도가 우선하고, 같은 빈도는 첫 등장 순이다.
    tokens = [(f"term{i}", "NNG") for i in range(105)]
    tokens += [("term104", "NNG"), ("term103", "NNP"), ("term104", "NNG")]
    tokens += [("걷", "VV-I"), ("아름답", "VA"), ("그", "NP"), ("하나", "NR")]
    selected = rules.attachment_keywords(tokens)
    assert len(selected) == len(set(selected)) == 100
    assert selected[:4] == ["term104", "term103", "term0", "term1"]
    assert selected[-1] == "term97"
    assert selected == rules.attachment_keywords(tokens)
    assert rules.attachment_keywords(
        [
            ("명사", "NNG"),
            ("고유", "NNP"),
            ("ABC", "SL"),
            ("345,000", "SN"),
            ("漢字", "SH"),
            ("예쁘", "VA-I"),
            ("달리", "VV"),
            ("어근", "XR"),
        ]
    ) == ["명사", "고유", "ABC", "345,000", "漢字"]


def test_small_attachment_keywords_keep_first_occurrence_order() -> None:
    assert rules.attachment_keywords([("first", "SL"), ("second", "SL"), ("second", "SL")]) == [
        "first",
        "second",
    ]


def test_attachment_unit_exception_does_not_change_mail_pos_filter() -> None:
    from mailmgr.features.search.adapters.kiwi import KiwiTokenizer

    tokenize = KiwiTokenizer()
    assert tokenize("345,000원").split() == ["345,000", "원"]
    assert tokenize.analyze("345,000원") == [("345,000", "SN"), ("원", "NNB")]
    assert "원" in tokenize.file_keywords("345,000원", "", lambda x: len(x.split())).split()


@pytest.mark.parametrize("scan", [False, True])
def test_attachment_prefix_limits_vectors_and_keywords_and_assembly(store: Store, scan: bool) -> None:
    text = " ".join(["budget"] * 1999 + ["boundaryword", "forbiddentail"] * 50)
    with store.batch() as c:
        add_mail(c, 1)
        add_attachment(c, 1, name="alwaysfilename.txt")
        if scan:
            c.execute("UPDATE attachment_text SET text_md='',status='no_text_layer'")
        else:
            c.execute("UPDATE attachment_text SET text_md=?", (text,))
        c.execute(
            "INSERT INTO attachment_interpretation(blob_hash,status,description,scan_text,created_at)"
            " VALUES (?,'done','alwaysdescription',?,'2026-01-01')",
            ("a" * 64, text if scan else ""),
        )
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    rows = store.writer.execute(
        "SELECT * FROM index_chunk WHERE owner_kind='attachment' ORDER BY seq"
    ).fetchall()
    assert len(rows) == 4
    assert {r["part"] for r in rows} == {"scan_text" if scan else "attachment_text"}
    assembled = [chunk_text(store.writer, r["id"], count_tokens=fake.count_tokens) for r in rows]
    assert assembled == fake.calls[0][1:]
    assert all("forbiddentail" not in t for t in assembled)
    assert "boundaryword" in assembled[-1]
    assert all(rows[i]["end"] <= rows[i + 1]["start"] for i in range(3))
    assert matches(store, "forbiddentail") == []
    for word in ("boundaryword", "alwaysfilename", "alwaysdescription"):
        assert matches(store, word) == [1]
    # 상한 밖만 바뀌면 색인 입력은 같고, 위치도 그대로 유효하다.
    before = len(fake.calls)
    with store.batch() as c:
        column, table = ("scan_text", "attachment_interpretation") if scan else ("text_md", "attachment_text")
        c.execute(f"UPDATE {table} SET {column}=?", (text.replace("forbiddentail", "changedtail"),))  # noqa: S608
    assert [chunk_text(store.writer, r["id"], count_tokens=fake.count_tokens) for r in rows] == assembled
    run_index(runner)
    assert len(fake.calls) == before


def test_attachment_paragraphs_never_exceed_four_chunks() -> None:
    text = "\n\n".join(" ".join([f"paragraph{i}"] * 300) for i in range(10))
    spans = rules.index_spans("attachment_text", text, lambda x: len(x.split()))
    assert len(spans) == 4
    assert all(len(text[a:b].split()) <= 500 for a, b in spans)
    assert all(previous[1] <= current[0] for previous, current in pairwise(spans))
    # 문단이 짧아도 앞 2,000토큰을 네 창에 담고, 뒤쪽은 넣지 않는다.
    assert [word for a, b in spans for word in text[a:b].split()] == text.split()[:2000]


def test_mail_overlap_has_no_body_or_keyword_cap(store: Store) -> None:
    body = " ".join([f"body{i}" for i in range(2600)] + ["mailtailmarker"])
    with store.batch() as c:
        add_mail(c, 1, body=body)
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake, tokenize=lambda x: x)
    run_index(runner)
    rows = store.writer.execute("SELECT * FROM index_chunk ORDER BY seq").fetchall()
    assert len(rows) == 6
    for previous, current in pairwise(rows):
        assert (
            body[previous["start"] : previous["end"]].split()[-50:]
            == body[current["start"] : current["end"]].split()[:50]
        )
    assert [chunk_text(store.writer, r["id"], count_tokens=fake.count_tokens) for r in rows] == fake.calls[0]
    assert "mailtailmarker" in fake.calls[0][-1]
    assert matches(store, "mailtailmarker") == [1]


@pytest.mark.slow
def test_file_keywords_keep_names_descriptions_parts_and_numeric_units(store: Store) -> None:
    from mailmgr.features.search.adapters.kiwi import KiwiTokenizer

    text = " ".join(f"PART{i}" for i in range(105)) + " PART104 PART103 PART104"
    with store.batch() as c:
        add_mail(c, 1, body="메일 본문은 아름답다 걷다")
        add_attachment(c, 1, name="alwaysfilename.txt")
        c.execute("UPDATE attachment_text SET text_md=?", (text,))
        c.execute(
            "INSERT INTO attachment_interpretation(blob_hash,status,description,created_at)"
            " VALUES (?,'done','alwaysdescription','2026-01-01')",
            ("a" * 64,),
        )
        add_mail(c, 2)
        add_attachment(c, 2, "b" * 64, "part.pdf")
        c.execute(
            "UPDATE attachment_text SET text_md='AB-123X 345,000원 걷다 아름답다' WHERE blob_hash=?",
            ("b" * 64,),
        )
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    for word in ("alwaysfilename", "alwaysdescription", "PART104", "PART103"):
        assert matches(store, word) == [1]
    assert matches(store, "PART102") == []
    assert matches(store, 'attachments : "걷"') == []
    assert matches(store, 'attachments : "아름답"') == []
    assert matches(store, 'body : "걷"') == [1]
    assert matches(store, 'body : "아름답"') == [1]
    for query in ("AB-123X", "345,000원"):
        terms = KiwiTokenizer()(query).split()
        assert matches(store, " AND ".join(f'attachments : "{t}"' for t in terms)) == [2]
    assert matches(store, 'attachments : "원"') == [2]


def test_image_letters_follow_file_keyword_rules(store: Store) -> None:
    key = "c" * 64
    text = " ".join(["imageword"] * 2000 + ["imagetrail 걷다 아름답다"])
    with store.batch() as c:
        add_mail(c, 1)
        c.execute("INSERT INTO body_image VALUES (1,1,?,'cid')", (key,))
        c.execute("INSERT INTO image VALUES (?,'ok',640,480,0)", (key,))
        c.execute(
            "INSERT INTO image_text(blob_hash,status,text_md,description,created_at)"
            " VALUES (?,'done',?,'imagedescription','2026-01-01')",
            (key, text),
        )
    runner, _ = indexer(store, FakeEmbedding())
    run_index(runner)
    assert matches(store, 'attachments : "imageword"') == [1]
    assert matches(store, 'attachments : "imagedescription"') == [1]
    assert matches(store, 'attachments : "imagetrail"') == []
    assert matches(store, 'attachments : "걷"') == []
    assert matches(store, 'attachments : "아름답"') == []


def test_old_fingerprint_and_changed_policy_reindex_without_migration(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as c:
        add_mail(c, 1)
        add_attachment(c, 1)
        c.execute("UPDATE attachment_text SET text_md=?", (" ".join(["early"] * 1500 + ["later"] * 600),))
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    first = len(fake.calls)  # 메일·첨부 조각과 첨부 이름 한 번씩
    with store.batch() as c:
        c.execute("UPDATE index_source SET input_hash='legacy-fingerprint'")
    run_index(runner)
    assert len(fake.calls) == first + 1
    monkeypatch.setattr(rules, "ATTACHMENT_TOKENS", 1500)
    run_index(runner)
    assert len(fake.calls) == first + 2
    assert matches(store, "later") == []
    assert (
        store.writer.execute("SELECT count(*) FROM index_chunk WHERE owner_kind='attachment'").fetchone()[0]
        == 3
    )
