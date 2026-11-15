"""정형 조회와 원문 읽기의 대상·필터·파일 경계."""

from datetime import UTC, datetime, time
from pathlib import Path

import pytest

from mailmgr.app.qa_read import QaReader
from mailmgr.core.config.profile import Profile, save_profile
from mailmgr.core.store import Store
from mailmgr.features.qa.ports import AttachmentMatches, Identity, MailQuery, QaReadPort

from .conftest import add_file, add_mail


def reader(store: Store) -> QaReader:
    return QaReader(store.writer, store.data_dir, store.config)


@pytest.mark.parametrize(
    "query,expected",
    [
        (MailQuery(), {1, 2, 3}),
        (MailQuery(date_from="2026-11-10", date_to="2026-11-10"), {1, 3}),
        (MailQuery(sender="ALICE"), {1}),
        (MailQuery(participant="partner"), {2}),
        (MailQuery(folders=("2",)), {2}),
        (MailQuery(has_attachment=True), {1}),
        (MailQuery(has_attachment=False), {2, 3}),
        (MailQuery(state="record_only"), {3}),
        (MailQuery(to_me="to"), {1, 3}),
        (MailQuery(to_me="cc"), {2}),
    ],
)
def test_count_and_list_agree_for_each_filter(qa_store: Store, query: MailQuery, expected: set[int]) -> None:
    conn = qa_store.writer
    # 현지 날짜의 정오를 UTC로 저장한다.
    stamp = datetime.combine(datetime(2026, 11, 10).date(), time(12)).astimezone(UTC).isoformat()
    add_mail(conn, 1, sender="alice@x", date=stamp)
    add_mail(conn, 2, to=("partner@x",), cc=("me@x",), date="2026-10-01T00:00:00Z")
    add_mail(conn, 3, state="record_only", date=stamp)
    add_mail(conn, 4, state="excluded")
    conn.execute("INSERT INTO source(id,kind) VALUES (1,'outlook')")
    conn.execute("INSERT INTO folder(id,source_id,path,folder_key) VALUES (2,1,'받은 편지함','in')")
    conn.execute(
        "INSERT INTO mail_copy(mail_id,source_id,folder_id,copy_key,match_basis,first_seen_at,last_seen_at)"
        " VALUES (2,1,2,'c','new','now','now')"
    )
    add_file(conn, 1)
    port: QaReadPort = reader(qa_store)
    rows = port.list_mails(query)
    assert {r.mail_id for r in rows} == expected
    assert port.count_mails(query) == len(rows)


def test_list_order_and_limit_cap_50(qa_store: Store) -> None:
    for mid in range(1, 71):
        add_mail(qa_store.writer, mid, date="2026-11-10T00:00:00Z")
    port = reader(qa_store)
    assert [r.mail_id for r in port.list_mails(MailQuery(), limit=100)] == list(range(70, 20, -1))
    assert [r.mail_id for r in port.list_mails(MailQuery(), newest_first=False, limit=3)] == [1, 2, 3]
    assert len(port.list_mails(MailQuery())) == 20


def test_thread_of_orders_by_sent_time(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, thread=9, date="2026-11-12T00:00:00Z")
    add_mail(conn, 2, thread=9, state="record_only", date="2026-11-10T00:00:00Z")
    add_mail(conn, 3, thread=9, state="excluded")
    conn.execute("UPDATE mail SET received_at='2026-11-01T00:00:00Z' WHERE id=1")
    assert [r.mail_id for r in reader(qa_store).thread_of(1)] == [2, 1]
    assert not reader(qa_store).thread_of(3)


def test_excluded_and_purged_mail_never_returned(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, thread=1)
    add_mail(conn, 2, state="excluded", thread=1)
    add_file(conn, 2)
    add_mail(conn, 3, thread=1)
    port = reader(qa_store)
    # 완전 삭제된 메일은 정본층에서도 없어져야 한다.
    for table in ("recipient", "thread_member", "mail_body", "mail"):
        column = "id" if table == "mail" else "mail_id"
        conn.execute(f"DELETE FROM {table} WHERE {column}=3")  # noqa: S608 - 고정 표·칼럼
    assert port.count_mails(MailQuery()) == 1
    assert [r.mail_id for r in port.list_mails(MailQuery())] == [1]
    assert [r.mail_id for r in port.thread_of(1)] == [1]
    assert [r.mail_id for r in port.rows([1, 2, 3, 999])] == [1]
    for mid in (2, 3, 999):
        assert port.mail_text(mid) is None
        assert port.file_text(mid, "a" * 64) is None
    conn.execute("UPDATE triage_override SET state='excluded' WHERE mail_id=1")
    assert port.mail_text(1) is None


def test_mail_text_has_new_body_recipients_files(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, body="새 본문", cc=("cc@x",))
    add_file(conn, 1)
    for seq, digest, decorative in ((0, "b" * 64, 0), (1, "c" * 64, 1)):
        conn.execute("INSERT INTO body_image VALUES (?,?,?,'cid')", (1, seq, digest))
        conn.execute("INSERT INTO image VALUES (?,'ok',800,600,?)", (digest, decorative))
        conn.execute(
            "INSERT INTO image_text(blob_hash,status,text_md,description,created_at)"
            " VALUES (?,'done','그림 안 글자','그림 설명','now')",
            (digest,),
        )
    value = reader(qa_store).mail_text(1)
    assert value is not None and value.body == "새 본문"
    assert [r[0] for r in value.recipients] == ["to", "cc"]
    assert {f.blob_hash for f in value.files} == {"a" * 64, "b" * 64}
    assert next(f for f in value.files if f.kind == "image").description == "그림 설명"
    assert "그림 안 글자" in (reader(qa_store).file_text(1, "b" * 64) or "")


def _png(color: str) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color).save(buf, format="PNG")
    return buf.getvalue()


def test_content_images_body_first_without_decorative_and_png_only_for_target(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1)
    add_mail(conn, 2, state="excluded")
    add_file(conn, 1)
    body, decorative, attached = (qa_store.blobs.put(_png(c)) for c in ("red", "blue", "green"))
    conn.execute(
        "INSERT INTO attachment(mail_id,ordinal,filename,mime,blob_hash,method)"
        " VALUES (1,1,'그림.png','image/png',?,'file')",
        (attached,),
    )
    for seq, digest in ((0, body), (1, decorative)):
        conn.execute("INSERT INTO body_image VALUES (1,?,?,'cid')", (seq, digest))
    for digest, flag in ((body, 0), (decorative, 1), (attached, 0)):
        conn.execute("INSERT INTO image VALUES (?,'ok',4,4,?)", (digest, flag))
    conn.execute("INSERT INTO body_image VALUES (2,0,?,'cid')", (body,))
    port = reader(qa_store)
    assert [f.blob_hash for f in port.content_images(1)] == [body, attached]
    assert port.content_images(2) == [] and port.content_images(999) == []
    png = port.image_png(1, attached)
    assert png is not None and png.startswith(b"\x89PNG")
    assert port.image_png(1, decorative) is None
    assert port.image_png(1, "a" * 64) is None  # 이미지가 아닌 첨부
    assert port.image_png(2, body) is None  # 대상이 아닌 메일


def test_file_text_requires_ownership(qa_store: Store) -> None:
    add_mail(qa_store.writer, 1)
    add_mail(qa_store.writer, 2)
    add_file(qa_store.writer, 1)
    assert reader(qa_store).file_text(1, "a" * 64) == "문서 전체 텍스트"
    assert reader(qa_store).file_text(2, "a" * 64) is None


@pytest.mark.parametrize(
    "path",
    ["../mail.db", "C:/mail.md", "/mail.md", "files/x.png", "files/x.md", "x.txt", "a/../x.md", "..\\x.md"],
)
def test_okf_read_rejects_escape(qa_store: Store, path: str) -> None:
    assert reader(qa_store).okf_read(path) is None


def test_okf_read_markdown_and_symlink_escape(qa_store: Store, tmp_path: Path) -> None:
    root = qa_store.data_dir / "okf"
    root.mkdir(exist_ok=True)
    (root / "index.md").write_text("# 목차", encoding="utf-8")
    assert reader(qa_store).okf_read("index.md") == "# 목차"
    assert reader(qa_store).okf_read("missing.md") is None
    outside = tmp_path / "outside.md"
    outside.write_text("밖", encoding="utf-8")
    try:
        (root / "escape.md").symlink_to(outside)
    except OSError:
        pytest.skip("심볼릭 링크 생성 권한 없음")
    assert reader(qa_store).okf_read("escape.md") is None


def test_okf_read_rejects_existing_forbidden_files(qa_store: Store, tmp_path: Path) -> None:
    root = qa_store.data_dir / "okf"
    (root / "files").mkdir(parents=True)
    (root / "files" / "x.md").write_text("첨부 원본", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("설정 비밀", encoding="utf-8")
    for path in (str(outside), "files/x.md", "FILES/x.md", "files/../files/x.md"):
        assert reader(qa_store).okf_read(path) is None


def test_identity_empty_without_profile_and_sent_folder(qa_store: Store) -> None:
    save_profile(qa_store.config, Profile((), ()))
    assert reader(qa_store).identity() == Identity((), ())


def test_mailbox_filter_maps_query_to_mailbox_params(qa_store: Store) -> None:
    query = MailQuery("2026-01-01", "2026-11-14", "김", "홍", ("2", "3"), True, "indexed", "cc")
    assert reader(qa_store).mailbox_filter(query) == {
        "from": "2026-01-01",
        "to": "2026-11-14",
        "sender": "김",
        "participant": "홍",
        "folder": ["2", "3"],
        "has_attachment": True,
        "state": "indexed",
        "recipient": "cc_me",
    }


def test_without_attachments_cannot_map_to_mailbox(qa_store: Store) -> None:
    add_mail(qa_store.writer, 1)
    add_mail(qa_store.writer, 2)
    add_file(qa_store.writer, 1)
    port = reader(qa_store)
    query = MailQuery(has_attachment=False)
    assert port.count_mails(query) == 1
    assert [r.mail_id for r in port.list_mails(query)] == [2]
    assert port.mailbox_filter(query) is None


@pytest.mark.parametrize("has_attachment,expected", [(True, {1}), (None, {1, 2})])
def test_attachment_filter_maps_to_same_mailbox_set(
    qa_store: Store, has_attachment: bool | None, expected: set[int]
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from mailmgr.app.mailbox import mailbox_services
    from mailmgr.app.viewer_api import mailbox_router

    add_mail(qa_store.writer, 1)
    add_mail(qa_store.writer, 2)
    add_file(qa_store.writer, 1)
    port = reader(qa_store)
    query = MailQuery(has_attachment=has_attachment)
    params = port.mailbox_filter(query)
    assert params == ({"has_attachment": True} if has_attachment else {})
    app = FastAPI()
    app.include_router(mailbox_router(lambda: qa_store, mailbox_services))
    with TestClient(app) as client:
        result = client.get("/api/mailbox", params={"view": "mail", **params})
    assert result.status_code == 200
    assert {r["mail_id"] for r in result.json()["items"]} == expected
    assert {r.mail_id for r in port.list_mails(query)} == expected


def test_mails_with_attachment_matches_name_and_same_content(qa_store: Store) -> None:
    conn = qa_store.writer
    for mid, day in ((1, "03"), (2, "01"), (3, "02"), (4, "04")):
        add_mail(conn, mid, date=f"2026-11-{day}T00:00:00Z", state="excluded" if mid == 4 else "indexed")
    attach = (
        "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method,is_inline)"
        " VALUES (?,?,?,?,'file',?)"
    )
    conn.execute(attach, (1, 0, "DR 회의록_v1.docx", "a" * 64, 0))
    conn.execute(attach, (2, 0, "이름바꾼파일.docx", "a" * 64, 0))  # 같은 내용, 다른 이름
    conn.execute(attach, (3, 0, "dr회의록_V1.DOCX", "b" * 64, 1))  # 본문 이미지는 뺀다
    conn.execute(attach, (4, 0, "DR 회의록_v1.docx", "a" * 64, 0))  # 대상이 아닌 메일
    port = reader(qa_store)
    found = port.mails_with_attachment("dr 회의록_V1")
    assert found.match == "substring"
    assert [(r.mail_id, names) for r, names in found.mails] == [
        (2, ("이름바꾼파일.docx",)),
        (1, ("DR 회의록_v1.docx",)),
    ]
    assert [r.mail_id for r, _ in port.mails_with_attachment("회의록", newest_first=True).mails] == [1, 2]
    assert port.mails_with_attachment("100%_").mails == ()


class FakeFilenames:
    """이름 색인 대신 정해 둔 키를 돌려준다. ③ 호출 여부를 기록한다."""

    def __init__(self, keyword: list[str], similar: list[str]) -> None:
        self.keyword_keys, self.similar_keys = keyword, similar
        self.calls: list[tuple[str, str, int | None]] = []

    def keyword(self, name: str) -> list[str]:
        self.calls.append(("keyword", name, None))
        return self.keyword_keys

    def similar(self, name: str, *, limit: int = 5) -> list[str]:
        self.calls.append(("similar", name, limit))
        return self.similar_keys


def test_mails_with_attachment_falls_back_to_keyword_then_similar_names(qa_store: Store) -> None:
    """① 부분 일치가 없으면 ② 키워드, 그것도 없으면 ③ 비슷한 이름 5개로 찾고 같은 내용 첨부도 더한다."""
    conn = qa_store.writer
    for mid in (1, 2, 3):
        add_mail(conn, mid, date=f"2026-11-0{mid}T00:00:00Z", state="excluded" if mid == 3 else "indexed")
    attach = "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method) VALUES (?,0,?,?,'file')"
    conn.execute(attach, (1, "HPM-1200S  사양서.zip", "a" * 64))
    conn.execute(attach, (2, "copy.zip", "a" * 64))  # 같은 내용, 다른 이름
    conn.execute(attach, (3, "hpm-1200s 사양서.zip", "c" * 64))  # 대상이 아닌 메일
    found = QaReader(
        conn, qa_store.data_dir, qa_store.config, filenames=FakeFilenames(["hpm-1200s 사양서.zip"], [])
    ).mails_with_attachment("HPM 사양")
    assert found.match == "keyword"
    assert [(r.mail_id, names) for r, names in found.mails] == [
        (1, ("HPM-1200S  사양서.zip",)),
        (2, ("copy.zip",)),
    ]
    names = FakeFilenames([], ["copy.zip"])
    similar = QaReader(conn, qa_store.data_dir, qa_store.config, filenames=names).mails_with_attachment(
        "복사본 압축"
    )
    assert similar.match == "similar"
    assert [r.mail_id for r, _ in similar.mails] == [1, 2]
    assert names.calls == [("keyword", "복사본 압축", None), ("similar", "복사본 압축", 5)]
    # ① 부분 일치가 있으면 ②·③을 부르지 않는다.
    names.calls.clear()
    first = QaReader(conn, qa_store.data_dir, qa_store.config, filenames=names).mails_with_attachment("copy")
    assert first.match == "substring" and names.calls == []
    # 이름 색인이 없으면(①만) 빈 결과다.
    assert reader(qa_store).mails_with_attachment("복사본 압축") == AttachmentMatches()
