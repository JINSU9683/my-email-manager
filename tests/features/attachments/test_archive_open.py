from __future__ import annotations

import io
import zipfile

from openpyxl import Workbook  # type: ignore[import-untyped]

from mailmgr.features.attachments.adapters.archive import (
    ARCHIVE_KINDS,
    open_archive,
)
from mailmgr.features.attachments.adapters.sniff import sniff
from mailmgr.features.attachments.domain.archive_rules import (
    ArchiveLimits,
    MemberInfo,
    clean_path,
    select_members,
)

from .archive_fixtures import make_7z, make_single_gz, make_tar_gz, make_zip


def _sample_xlsx() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws["A1"] = "견적금액"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_zip_listing_names_and_status() -> None:
    inner_zip = make_zip([("inside.txt", b"nested-content", {})])
    archive = make_zip(
        [
            ("docs/", b"", {"is_dir": True}),
            ("__MACOSX/._a.txt", b"junk", {}),
            ("docs/.DS_Store", b"junk", {}),
            ("docs/Thumbs.db", b"junk", {}),
            ("docs/report.txt", b"hello report", {}),
            ("견적서_한글.txt", "한글 내용".encode(), {"cp949": True}),
            ("docs/spec.md", b"# spec", {}),
            ("sub/inner.zip", inner_zip, {}),
            ("secret/cost.xlsx", b"encrypted-bytes", {"encrypted": True}),
        ]
    )
    assert sniff(archive, "자료.zip") == "zip"
    listing = open_archive(archive, "zip", "자료.zip", ArchiveLimits(), stop=lambda: False)
    assert listing.kind == "zip"
    assert listing.status == "partial"

    by_path = {m.path: m for m in listing.members}
    assert set(by_path) == {
        "docs/report.txt",
        "견적서_한글.txt",
        "docs/spec.md",
        "sub/inner.zip",
        "secret/cost.xlsx",
    }
    assert by_path["docs/report.txt"].status == "ok"
    assert by_path["docs/report.txt"].data == b"hello report"
    assert by_path["견적서_한글.txt"].status == "ok"
    assert by_path["견적서_한글.txt"].data == "한글 내용".encode()
    assert by_path["docs/spec.md"].status == "ok"
    assert by_path["sub/inner.zip"].status == "nested"
    assert by_path["sub/inner.zip"].data is None
    assert by_path["secret/cost.xlsx"].status == "encrypted"
    assert by_path["secret/cost.xlsx"].data is None


def test_tar_gz_7z_single_gz_same_listing() -> None:
    inner_zip = make_zip([("x.txt", b"nested", {})])
    common = [
        ("docs/a.txt", b"alpha"),
        ("docs/b.md", b"beta"),
        ("sub/nested.zip", inner_zip),
    ]
    tgz = make_tar_gz(common)
    assert sniff(tgz, "bundle.tar.gz") == "tar"
    t_listing = open_archive(tgz, "tar", "bundle.tar.gz", ArchiveLimits(), stop=lambda: False)
    assert t_listing.status == "ok"
    assert [(m.path, m.status) for m in t_listing.members] == [
        ("docs/a.txt", "ok"),
        ("docs/b.md", "ok"),
        ("sub/nested.zip", "nested"),
    ]
    assert t_listing.members[0].data == b"alpha"

    z7 = make_7z(common)
    assert sniff(z7, "bundle.7z") == "7z"
    z7_listing = open_archive(z7, "7z", "bundle.7z", ArchiveLimits(), stop=lambda: False)
    assert z7_listing.status == "ok"
    assert [(m.path, m.status) for m in z7_listing.members] == [
        ("docs/a.txt", "ok"),
        ("docs/b.md", "ok"),
        ("sub/nested.zip", "nested"),
    ]
    assert z7_listing.members[0].data == b"alpha"

    gz = make_single_gz("report.txt", b"single gzip body")
    assert sniff(gz, "report.txt.gz") == "gz"
    gz_listing = open_archive(gz, "gz", "report.txt.gz", ArchiveLimits(), stop=lambda: False)
    assert gz_listing.status == "ok"
    assert len(gz_listing.members) == 1
    assert gz_listing.members[0].path == "report.txt"
    assert gz_listing.members[0].data == b"single gzip body"


def test_7z_encrypted_names_visible_and_hidden() -> None:
    visible = make_7z(
        [("a.txt", b"aaa"), ("b.pdf", b"bbb")],
        password="pw",  # noqa: S106 - 시험용 암호 압축 생성
        encrypt_header=False,
    )
    assert sniff(visible, "v.7z") == "7z"
    v_res = open_archive(visible, "7z", "v.7z", ArchiveLimits(), stop=lambda: False)
    assert v_res.status == "encrypted"
    assert [(m.path, m.status, m.data) for m in v_res.members] == [
        ("a.txt", "encrypted", None),
        ("b.pdf", "encrypted", None),
    ]

    hidden = make_7z(
        [("a.txt", b"aaa")],
        password="pw",  # noqa: S106 - 시험용 암호 압축 생성
        encrypt_header=True,
    )
    assert sniff(hidden, "h.7z") == "7z"
    h_res = open_archive(hidden, "7z", "h.7z", ArchiveLimits(), stop=lambda: False)
    assert h_res.status == "encrypted"
    assert h_res.members == []


def test_limits() -> None:
    limits = ArchiveLimits()

    # 1) 압축 파일 자체 31MB 초과 → too_large
    big_archive = b"PK\x03\x04" + b"\x00" * (31 * 2**20)
    res_big = open_archive(big_archive, "zip", "huge.zip", limits, stop=lambda: False)
    assert res_big.status == "too_large"
    assert res_big.members == []

    # 2) 안 파일 하나 21MB (압축 안 함 ZIP_STORED로 압축률 상한이 아닌 파일 크기 상한 테스트)
    # 작은 제한으로 테스트 + 실제 기본 제한(20MB) 검증
    small_limits = ArchiveLimits(member_bytes=1024, total_bytes=2500, ratio=50, ratio_min_bytes=2**20)
    z_member = make_zip(
        [("small.txt", b"ok", {}), ("big.txt", b"x" * 2048, {})], compression=zipfile.ZIP_STORED
    )
    res_member = open_archive(z_member, "zip", "m.zip", small_limits, stop=lambda: False)
    assert res_member.status == "partial"
    assert [m.status for m in res_member.members] == ["ok", "too_large"]

    # 3) 압축 하나 푼 합 초과 → 나머지 too_large, partial
    z_total = make_zip(
        [
            ("f1.txt", b"a" * 900, {}),
            ("f2.txt", b"b" * 900, {}),
            ("f3.txt", b"c" * 900, {}),
            ("f4.txt", b"d" * 100, {}),
        ],
        compression=zipfile.ZIP_STORED,
    )
    res_total = open_archive(z_total, "zip", "t.zip", small_limits, stop=lambda: False)
    assert res_total.status == "partial"
    assert [m.status for m in res_total.members] == ["ok", "ok", "too_large", "too_large"]

    # 4) 압축률 60배 초과 + 풀린 크기 2MB (기본 ArchiveLimits 사용)
    bomb_data = b"0" * (2 * 2**20)  # 2MB의 0 → deflate 시 ~2KB (약 1000배)
    z_ratio = make_zip([("bomb.txt", bomb_data, {})], compression=zipfile.ZIP_DEFLATED)
    res_ratio = open_archive(z_ratio, "zip", "bomb.zip", limits, stop=lambda: False)
    assert res_ratio.status == "partial"
    assert len(res_ratio.members) == 1
    assert res_ratio.members[0].status == "too_large"
    assert res_ratio.members[0].data is None

    # 5) 안 파일 300개 → 앞 200개만, partial
    z_many = make_zip([(f"f{i:03d}.txt", b"hi", {}) for i in range(300)])
    res_many = open_archive(z_many, "zip", "many.zip", limits, stop=lambda: False)
    assert res_many.status == "partial"
    assert len(res_many.members) == 200

    # 6) 30초 초과(stop/가짜 시계) → 그때까지 연 것만, partial
    calls = 0

    def fake_stop() -> bool:
        nonlocal calls
        calls += 1
        return calls > 2

    z_slow = make_zip([(f"s{i}.txt", b"hello", {}) for i in range(10)])
    res_slow = open_archive(z_slow, "zip", "slow.zip", limits, stop=fake_stop)
    assert res_slow.status == "partial"
    assert len(res_slow.members) < 10


def test_ooxml_and_broken_office_are_not_archives() -> None:
    xlsx = _sample_xlsx()
    assert sniff(xlsx, "report.xlsx") == "xlsx"
    assert sniff(xlsx, "renamed.zip") == "xlsx"
    assert sniff(xlsx, "report.xlsx") not in ARCHIVE_KINDS

    # [Content_Types].xml이 없는 손상된 docx도 확장자가 Office면 drm_suspect이지 zip이 아니다.
    broken_docx = make_zip([("garbage.txt", b"not ooxml", {})])
    assert sniff(broken_docx, "broken.docx") == "drm_suspect"
    assert sniff(broken_docx, "broken.xlsx") == "drm_suspect"
    assert sniff(broken_docx, "broken.pptx") == "drm_suspect"


def test_duplicate_paths_and_undecodable_names() -> None:
    # 같은 경로 두 번 + cp949로도 디코딩 안 되는 바이트 이름
    bad_name = b"\xff\xfe\x80\x81bad.txt"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("dup/a.txt", b"first")
        zf.writestr("dup/a.txt", b"second")
    dup_zip = buf.getvalue()
    res_dup = open_archive(dup_zip, "zip", "dup.zip", ArchiveLimits(), stop=lambda: False)
    assert res_dup.status == "ok"
    assert len(res_dup.members) == 2
    assert [m.ordinal for m in res_dup.members] == [0, 1]
    assert [m.path for m in res_dup.members] == ["dup/a.txt", "dup/a.txt"]
    assert [m.data for m in res_dup.members] == [b"first", b"second"]

    undecodable_zip = make_zip([(bad_name, b"body", {})])
    res_bad = open_archive(undecodable_zip, "zip", "bad.zip", ArchiveLimits(), stop=lambda: False)
    assert res_bad.status == "ok"
    assert len(res_bad.members) == 1
    assert res_bad.members[0].data == b"body"
    assert clean_path("C:\\..\\dir\\..\\sub\\file.txt") == "dir/sub/file.txt"


def test_select_members_priority() -> None:
    # 이미지 3, html 2, docx·pptx·xlsx·pdf 각 1, msg 1 순서로 든 압축 → msg + 문서 4개 선택
    paths = [
        "p1.png",
        "p2.jpg",
        "p3.webp",
        "w1.html",
        "w2.htm",
        "d1.docx",
        "d2.pptx",
        "d3.xlsx",
        "d4.pdf",
        "m1.msg",
    ]
    members = [MemberInfo(i, p, 10, "ok", b"x") for i, p in enumerate(paths)]
    selected = select_members(members, lambda _p: False, limit=5)
    assert [paths[i] for i in sorted(selected)] == ["d1.docx", "d2.pptx", "d3.xlsx", "d4.pdf", "m1.msg"]

    # 뺀 확장자와 처리 불가(dwg)·열지 못한(encrypted) 항목은 5개에 세지 않는다.
    members2 = [
        MemberInfo(0, "a.dwg", 10, "ok", b"x"),
        MemberInfo(1, "b.msg", 10, "encrypted", None),
        MemberInfo(2, "c.xlsx", 10, "ok", b"x"),
        MemberInfo(3, "d.pdf", 10, "ok", b"x"),
        MemberInfo(4, "e.html", 10, "ok", b"x"),
    ]
    selected2 = select_members(members2, lambda p: p.endswith(".xlsx"), limit=5)
    assert selected2 == {3, 4}
