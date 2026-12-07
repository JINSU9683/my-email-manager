"""메일함의 대상·필터·정렬·커서와 읽기 전용 API 계약."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mailmgr.app.assembly import open_store
from mailmgr.app.mailbox import mailbox_services
from mailmgr.app.security import LocalOnlyMiddleware
from mailmgr.app.viewer_api import mailbox_router
from mailmgr.core.store import Store
from mailmgr.features.interpretation.service import mail_input
from mailmgr.features.search.service import _mail_raw_hash


def add_mail(
    store: Store,
    mid: int,
    *,
    thread: int | None = None,
    state: str = "indexed",
    body: str | None = "새 본문\n서명",
    date: str = "2026-11-10T09:00:00Z",
    restored: bool = False,
    sender: str = "a@example.test",
) -> None:
    conn = store.writer
    conn.execute(
        "INSERT INTO mail(id,subject,sender_name,sender_address,received_at,sent_at,is_restored,created_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (mid, f"제목 {mid}", f"사람 {mid}", sender, date, date, restored, date),
    )
    conn.execute("INSERT INTO triage_override VALUES (?,?,?)", (mid, state, date))
    if body is not None:
        conn.execute("INSERT INTO mail_body VALUES (?,'plain',?,1,'서명')", (mid, body))
    if thread:
        conn.execute("INSERT OR IGNORE INTO thread(id,title) VALUES (?,?)", (thread, f"대화 {thread}"))
        conn.execute(
            "INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES (?,?,'new')", (mid, thread)
        )


@pytest.fixture
def mailbox(tmp_path: Path) -> Iterator[tuple[Store, TestClient]]:
    store = open_store(tmp_path)
    app = FastAPI()
    app.include_router(mailbox_router(lambda: store, mailbox_services))
    app.add_middleware(
        LocalOnlyMiddleware,
        allowed_hosts=frozenset({"testserver"}),
        allowed_origins=frozenset({"http://testserver"}),
    )
    with TestClient(app) as client:
        yield store, client
    store.close()


def page(client: TestClient, **params: object) -> dict:
    response = client.get("/api/mailbox", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_targets_counts_recent_real_mail_and_summary(mailbox: tuple) -> None:
    store, client = mailbox
    add_mail(store, 1, thread=1)
    add_mail(store, 2, thread=1, state="record_only")
    add_mail(store, 3, thread=1, restored=True, date="2026-11-11T12:00:00Z")
    add_mail(store, 4, state="excluded")
    add_mail(store, 5, body=None)
    add_mail(store, 6)
    store.writer.execute(
        "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
        " VALUES (2,'done','완료 요약','body','hash')"
    )
    threads = page(client)
    mails = page(client, view="mail")
    assert sum(row["mail_count"] for row in threads["items"]) == len(mails["items"]) == 4
    row = next(row for row in threads["items"] if row["thread_id"] == 1)
    assert row["mail_id"] == 2 and row["summary"] == "완료 요약" and not row["summary_fallback"]
    assert row["record_only"] and row["not_indexed"]
    assert next(r for r in mails["items"] if r["mail_id"] == 1)["summary"] == "새 본문"
    assert [r["mail_id"] for r in client.get("/api/mailbox/threads/1").json()["items"]] == [3, 2, 1]
    assert client.get("/api/mailbox/threads/999").status_code == 404


def test_filters_copies_and_shared_owner_predicate(mailbox: tuple) -> None:
    store, client = mailbox
    conn = store.writer
    conn.execute("INSERT INTO source(id,kind,display_name) VALUES (1,'outlook','원천')")
    conn.executemany(
        "INSERT INTO folder(id,source_id,path,folder_key) VALUES (?,1,?,?)",
        [(1, "받은 편지함", "in"), (2, "다른 폴더", "other"), (3, "보낸 편지함", "sent")],
    )
    add_mail(store, 1, thread=1)
    add_mail(store, 2, thread=1, state="record_only", sender="me@example.test")
    add_mail(store, 3, date="2025-01-01T00:00:00Z")
    for cid, mid, fid in [(1, 1, 1), (2, 1, 2), (3, 2, 3)]:
        conn.execute(
            "INSERT INTO mail_copy(id,mail_id,source_id,folder_id,copy_key,match_basis,"
            "first_seen_at,last_seen_at) VALUES (?,?,1,?,?,'new','now','now')",
            (cid, mid, fid, str(cid)),
        )
    conn.executemany(
        "INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES (?,?,?,?,?)",
        [(1, 0, "to", "나", "ME@EXAMPLE.TEST"), (3, 0, "cc", "나", "me@example.test")],
    )
    conn.execute("INSERT INTO attachment(mail_id,ordinal,filename,method) VALUES (1,0,'시험.pdf','file')")
    for folder in (1, 2):
        assert [r["mail_id"] for r in page(client, view="mail", folder=folder)["items"]] == [1]
    for params in (
        {"recipient": "to_me"},
        {"sender": "a@", "from": "2026-11-01"},
        {"participant": "ME@"},
        {"has_attachment": True},
        {"q": "제목 1"},
        {"folder": 2, "recipient": "to_me", "state": "indexed"},
    ):
        assert page(client, **params)["items"][0]["mail_count"] == 2
    assert [r["mail_id"] for r in page(client, view="mail", recipient="cc_me")["items"]] == [3]
    assert len(page(client, view="mail", state="record_only")["items"]) == 1
    assert len(page(client, view="mail", to="2025-01-01")["items"]) == 1
    assert not page(client, q="새 본문")["items"]
    assert page(client, q="없음")["has_mail"]
    facets = client.get("/api/mailbox/facets", params={"q": "me@"}).json()
    assert {f["id"]: f["mail_count"] for f in facets["folders"]} == {1: 1, 2: 1, 3: 1}
    assert any(p["address"].lower() == "me@example.test" for p in facets["people"])


@pytest.mark.parametrize("view", ["mail", "thread"])
def test_keyset_equal_times_and_arrival_between_pages(mailbox: tuple, view: str) -> None:
    store, client = mailbox
    for mid in range(1, 107):
        add_mail(store, mid, thread=mid)
    first = page(client, view=view)
    assert len(first["items"]) == 50
    add_mail(store, 107, thread=107, date="2026-11-11T12:00:00Z")
    second = page(client, view=view, cursor=first["next_cursor"])
    third = page(client, view=view, cursor=second["next_cursor"])
    assert [r["mail_id"] for p in (first, second, third) for r in p["items"]] == list(range(106, 0, -1))
    assert third["next_cursor"] is None
    assert client.get("/api/mailbox", params={"cursor": "bad"}).status_code == 422
    assert client.get("/api/mailbox", params={"limit": 51}).status_code == 422
    assert client.get("/api/mailbox", params={"view": "bad"}).status_code == 422
    assert client.get("/api/mailbox", headers={"Origin": "https://evil.test"}).status_code == 403


def test_empty_and_settings(mailbox: tuple) -> None:
    store, client = mailbox
    assert page(client)["has_mail"] is False
    assert client.get("/api/settings/mailbox").json() == {"show_interpretation_pending": False}
    assert client.post("/api/settings/mailbox", json={"show_interpretation_pending": True}).status_code == 200
    add_mail(store, 1)
    assert page(client)["show_interpretation_pending"]
    assert page(client)["items"][0]["interpretation_pending"]


def test_mailbox_to_me_chip_uses_profile_address(mailbox: tuple) -> None:
    from mailmgr.core.config.profile import Profile, save_profile

    store, client = mailbox
    add_mail(store, 1)
    store.writer.execute(
        "INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES (1,0,'to','나','alias@x')"
    )
    assert not page(client, view="mail", recipient="to_me")["items"]
    save_profile(store.config, Profile(("나",), ("alias@x",)))
    assert [r["mail_id"] for r in page(client, view="mail", recipient="to_me")["items"]] == [1]


def test_index_hash_interpretation_completion_and_staleness(mailbox: tuple) -> None:
    store, client = mailbox
    add_mail(store, 1)
    conn = store.writer
    value = mail_input(conn, 1, "indexed")
    assert value is not None
    conn.execute(
        "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
        " VALUES (1,'done','최종 요약','body',?)",
        (value.input_hash,),
    )
    raw = _mail_raw_hash(conn, 1, {}, "")
    assert raw is not None
    conn.execute("INSERT INTO index_source VALUES ('mail','1','unused','indexed','fake','now',?)", (raw[0],))
    row = page(client)["items"][0]
    assert row["summary"] == "최종 요약" and not row["not_indexed"] and not row["interpretation_pending"]
    conn.execute("UPDATE mail_body SET new_body_md='변경된 본문' WHERE mail_id=1")
    row = page(client)["items"][0]
    assert row["not_indexed"] and row["interpretation_pending"]


def test_received_time_fallback_literal_filters_and_validation(mailbox: tuple) -> None:
    store, client = mailbox
    add_mail(store, 1, thread=1, date="2026-11-01T00:00:00Z")
    add_mail(store, 2, thread=2, date="2026-11-02T00:00:00Z")
    store.writer.execute("UPDATE mail SET received_at='2026-11-03T00:00:00Z' WHERE id=1")
    store.writer.execute("UPDATE mail SET received_at=NULL WHERE id=2")
    assert [r["mail_id"] for r in page(client)["items"]] == [1, 2]
    for text in ("%", "_", "' OR 1=1 --"):
        assert page(client, q=text)["items"] == []
    for params in (
        {"from": "2026-11-11", "to": "2026-11-01"},
        {"folder": -1},
        {"state": "excluded"},
        {"from": "not-a-date"},
    ):
        assert client.get("/api/mailbox", params=params).status_code == 422
    assert (
        client.post("/api/settings/mailbox", json={"show_interpretation_pending": "false"}).status_code == 422
    )


def test_mailbox_summary_up_to_150_not_truncated(mailbox: tuple) -> None:
    store, client = mailbox
    add_mail(store, 1, thread=1)
    long_summary = "가" * 140
    store.writer.execute(
        "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
        " VALUES (1,'done',?,'llm','h1')",
        (long_summary,),
    )
    row = page(client)["items"][0]
    assert row["summary"] == long_summary and not row["summary_fallback"]
    mail_row = page(client, view="mail")["items"][0]
    assert mail_row["summary"] == long_summary
