from __future__ import annotations

import unicodedata
from dataclasses import replace
from time import perf_counter

import pytest

from mailmgr.features.attachments.domain.lineage import FileFact, NameParts, families, split_name


@pytest.mark.parametrize(
    ("name", "stem", "label", "group"),
    [
        ("TF_신사옥_검토자료_v2.docx", "tf 신사옥 검토자료", "v2", "doc"),
        ("ECN_냉각팬_RevD_v3.docx", "ecn 냉각팬 revd", "v3", "doc"),
        ("도면_RevB.pdf", "도면", "revb", "pdf"),
        ("견적서(2).xlsx", "견적서", "(2)", "xls"),
        ("교육일정표_20250902.docx", "교육일정표 20250902", "", "doc"),
        ("보고서_최종_수정.pptx", "보고서", "최종 수정", "ppt"),
        ("회의록_v1.3.docx", "회의록", "v1 3", "doc"),
        ("사양서_Rev.C.pdf", "사양서", "rev c", "pdf"),
        ("보고서_v2_최종.docx", "보고서", "v2 최종", "doc"),
        ("보고서_최종_v2.docx", "보고서", "최종 v2", "doc"),
        ("보고서_v2_최종_v3.docx", "보고서 v2", "최종 v3", "doc"),
        ("보고서_2025-09-02.xlsx", "보고서 2025 09 02", "", "xls"),
        ("  보고서___Draft-FINAL.DOC ", "보고서", "draft final", "doc"),
        ("보고서_개정2.xlsm", "보고서", "개정2", "xls"),
        ("자료_ver2.zip", "자료", "ver2", "zip"),
        (unicodedata.normalize("NFD", "계획_수정본.docx"), "계획", "수정본", "doc"),
        ("", "", "", ""),
        (".pdf", "", "", "pdf"),
    ],
)
def test_split_name(name: str, stem: str, label: str, group: str) -> None:
    assert split_name(name) == NameParts(stem, label, group)


def fact(
    digest: str,
    name: str = "검토.docx",
    *,
    threads: tuple[int, ...] = (1,),
    sender: str = "one@example.test",
    sent: str = "2026-01-01",
    mid: int = 1,
    words: str | None = None,
) -> FileFact:
    parts = split_name(name)
    return FileFact(
        digest,
        parts.stem,
        parts.label,
        parts.ext_group,
        frozenset(threads),
        mid,
        sent,
        sender,
        frozenset(words.split()) if words is not None else None,
    )


def hashes(files: list[FileFact]) -> list[list[str]]:
    return [[v.blob_hash for v in f.versions] for f in families(files)]


def test_same_thread_links_same_stem_different_hash() -> None:
    assert hashes([fact("a"), fact("b", mid=2)]) == [["a", "b"]]
    # 연결은 전이적이다. 가운데 파일이 두 스레드에 다시 실렸다.
    assert hashes(
        [
            fact("a", threads=(1,)),
            fact("b", threads=(1, 2)),
            fact("c", threads=(2,)),
        ]
    ) == [["a", "b", "c"]]


def test_derived_thread_is_not_the_same_thread() -> None:
    a, b = fact("a"), fact("b", threads=(2,), sender="two@example.test")
    assert families([a, b]) == []
    assert hashes([replace(a, words=frozenset({"같음"})), replace(b, words=frozenset({"같음"}))]) == [
        ["a", "b"]
    ]


@pytest.mark.parametrize("words,linked", [("a b c", True), ("a b c d", True), ("a c d", False), ("", False)])
def test_jaccard_links_across_threads_and_low_jaccard_does_not(words: str, linked: bool) -> None:
    files = [fact("a", words="a b"), fact("b", threads=(2,), words=words)]
    assert bool(families(files)) == linked


@pytest.mark.parametrize("ext", ["zip", "dwg"])
def test_file_without_text_links_by_thread_or_marker_but_not_by_content(ext: str) -> None:
    a, b = fact("a", f"도면.{ext}"), fact("b", f"도면.{ext}", threads=(2,))
    assert families([a, b]) == []
    assert hashes([a, replace(b, threads=frozenset({1}))]) == [["a", "b"]]
    assert hashes([a, replace(b, label="v2")]) == [["a", "b"]]


def test_marker_and_same_first_sender_links() -> None:
    a, b = fact("a"), fact("b", "검토_v2.docx", threads=(2,))
    assert hashes([a, b]) == [["a", "b"]]
    assert families([a, replace(b, first_sender="two@example.test")]) == []
    assert families([replace(a, first_sender=""), replace(b, first_sender="")]) == []


def test_no_marker_same_sender_only_does_not_link() -> None:
    assert families([fact("a", "견적서.xlsx"), fact("b", "견적서.xlsx", threads=(2,))]) == []


def test_doc_and_docx_share_group_and_other_extensions_never_link() -> None:
    assert hashes([fact("a", "검토.doc"), fact("b")]) == [["a", "b"]]
    assert families([fact("a"), fact("b", "검토.pdf")]) == []
    assert hashes([fact("a", "검토.xls"), fact("b", "검토.xlsm")]) == [["a", "b"]]


def test_same_hash_in_many_mails_is_one_version() -> None:
    a = fact("a", threads=(1,), sent="2026-01-02", mid=2)
    earlier = fact("a", threads=(2,), sent="2026-01-01", mid=1)
    result = families([a, fact("b", threads=(2,)), earlier])
    assert len(result) == 1
    assert [v.blob_hash for v in result[0].versions] == ["a", "b"]
    assert result[0].versions[0].first_mail_id == 1
    assert families([a, earlier]) == []


def test_date_is_not_a_marker() -> None:
    assert families([fact("a", "주간보고_20250902.docx"), fact("b", "주간보고_20250909.docx")]) == []


@pytest.mark.parametrize(
    "names,expected",
    [
        (["검토_v2.docx", "검토_v1.docx"], ["b", "a"]),
        (["검토_RevC.pdf", "검토_RevB.pdf"], ["b", "a"]),
        (["검토_v1.10.docx", "검토_v1.3.docx"], ["b", "a"]),
        (["검토(10).xlsx", "검토(2).xlsx"], ["b", "a"]),
        (["검토_개정10.docx", "검토_개정2.docx"], ["b", "a"]),
        (["검토_최종.docx", "검토_초안.docx"], ["a", "b"]),
        (["검토_v2.docx", "검토_RevB.docx"], ["a", "b"]),
        (["검토_v2.docx", "검토.docx"], ["a", "b"]),
        (["검토_v2_최종.docx", "검토_v1.docx"], ["b", "a"]),
    ],
)
def test_order_by_same_kind_marker_else_first_sent_and_final_is_not_used(
    names: list[str], expected: list[str]
) -> None:
    files = [fact("a", names[0]), fact("b", names[1], sent="2026-01-02", mid=2)]
    result = families(list(reversed(files)))[0]
    assert [v.blob_hash for v in result.versions] == expected
    assert [v.ordinal for v in result.versions] == [1, 2]
    assert [v.is_latest for v in result.versions] == [False, True]


def test_single_version_family_not_returned() -> None:
    assert families([fact("a")]) == []


def test_nameless_attachment_is_skipped() -> None:
    assert families([fact("a", ""), fact("b", "")]) == []
    assert families([fact("a", ".pdf"), fact("b", ".pdf")]) == []


@pytest.mark.timing
def test_families_handles_30000_files_within_5_seconds() -> None:
    # 낱말이 겹쳐도 이름이 다른 29998개는 비교 후보가 아니다.
    files = [fact(str(i), f"별개{i}.docx", words="같은 낱말") for i in range(29998)]
    files += [fact("a", words="같은 낱말"), fact("b", threads=(2,), words="같은 낱말")]
    start = perf_counter()
    assert hashes(files) == [["a", "b"]]
    elapsed = perf_counter() - start
    print(f"lineage_30000_seconds={elapsed:.6f}")
    assert elapsed < 5
