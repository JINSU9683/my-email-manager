import pytest

from mailmgr.core.markdown.text import plain_text
from mailmgr.features.search.domain.rules import (
    clean_text,
    context_lines,
    input_fingerprint,
    is_short_reply,
    split_chunks,
    vector_text,
    without_signature,
)


def count(text: str) -> int:
    return len(text.split())


def test_paragraphs_and_table_stay_together() -> None:
    table = "| 항목 | 값 |\n| --- | --- |\n| 예산 | 100 |"
    chunks = split_chunks("앞 문단 두 단어\n\n" + table + "\n\n뒤 문단", count, 20)
    assert any(table in chunk for chunk in chunks)
    assert all(count(chunk) <= 20 for chunk in chunks)
    assert split_chunks("", count) == []


def test_table_attached_to_long_paragraph_stays_together() -> None:
    table = "| 항목 | 값 |\n| --- | --- |\n| 예산 | 100 |"
    text = "앞 문단 " * 15 + "\n" + table
    chunks = split_chunks(text, count, 30)
    assert any(table in chunk for chunk in chunks)
    assert all(count(chunk) <= 30 for chunk in chunks)


def test_large_table_splits_at_rows_before_token_windows() -> None:
    rows = ["| 머리 | 값 |", "| --- | --- |", *[f"| 항목{i} | 결과{i} |" for i in range(100)]]
    chunks = split_chunks("\n".join(rows), count, 50)
    assert all(count(chunk) <= 50 for chunk in chunks)
    assert [row for chunk in chunks for row in chunk.splitlines()] == rows


@pytest.mark.parametrize("separator", ["\n\n", "\n", " "])
def test_long_paragraphs_and_token_windows(separator: str) -> None:
    text = separator.join([f"단어{i}" for i in range(1201)])
    chunks = split_chunks(text, count)
    assert len(chunks) >= 3
    assert all(count(chunk) <= 500 for chunk in chunks)
    assert "".join("".join(chunks).split()) == "".join(text.split())


def test_multitoken_word_splits_without_losing_characters() -> None:
    chunks = split_chunks("가" * 1201, len, 500)
    assert list(map(len, chunks)) == [500, 500, 201]
    assert "".join(chunks) == "가" * 1201


def test_header_budget_order_and_long_title() -> None:
    prefix, suffix = context_lines(
        "스레드 제목", "메일 요약", ["첫 관계", "긴 관계 " * 300, "마지막 관계"], count
    )
    assert prefix == "스레드 제목\n메일 요약" and suffix == "첫 관계"
    assert count(prefix + "\n" + suffix) <= 300
    assert vector_text(prefix, "본문", suffix) == "스레드 제목\n메일 요약\n본문\n첫 관계"
    prefix, suffix = context_lines("말 " * 1000, "", [], count)
    assert count(prefix) <= 300 and suffix == ""


def test_short_reply_after_signature_and_markdown_removal() -> None:
    text = without_signature("**확인했습니다.** 감사합니다.\n\n홍길동 서명", "홍길동 서명")
    assert is_short_reply(plain_text(text), False)
    assert not is_short_reply(plain_text(text), True)
    assert is_short_reply("가 " * 20, False)
    assert not is_short_reply("가" * 21, False)


def test_clean_links_keep_tables_and_fingerprints() -> None:
    text = "[예산](https://x.test) ![이미지](img:hash)\n\n| 열 | 값 |\n| --- | --- |"
    assert clean_text(text) == "예산 \n\n| 열 | 값 |\n| --- | --- |"
    assert input_fingerprint(["a", "bc"]) != input_fingerprint(["ab", "c"])
    assert input_fingerprint(["a"], ["제목"]) != input_fingerprint(["a"], ["변경"])
