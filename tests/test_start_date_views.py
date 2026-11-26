"""가져오기 시작일보다 이른 메일은 메일함·질문 읽기에서 숨긴다(검색 설계 "② 필터 · 기간 밖 메일")."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mailmgr.app.assembly import open_store
from mailmgr.app.mailbox import mailbox_services
from mailmgr.app.qa_read import QaReader
from mailmgr.app.security import LocalOnlyMiddleware
from mailmgr.app.viewer_api import mailbox_router
from mailmgr.core.config.start_date import save_start_date
from mailmgr.core.store import Store
from mailmgr.features.qa.ports import MailQuery


def add_mail(store: Store, mid: int, stamp: str | None, *, thread: int = 1) -> None:
    conn = store.writer
    conn.execute(
        "INSERT INTO mail(id,subject,sender_name,sender_address,received_at,sent_at,created_at)"
        " VALUES (?,?,?,?,?,?,'2026-11-26')",
        (mid, f"제목 {mid}", f"사람 {mid}", "a@example.test", stamp, stamp),
    )
    conn.execute("INSERT INTO triage_override VALUES (?,'indexed','2026-11-26')", (mid,))
    conn.execute("INSERT INTO mail_body VALUES (?,'plain','새 본문',1,'')", (mid,))
    conn.execute("INSERT OR IGNORE INTO thread(id,title) VALUES (?,?)", (thread, f"대화 {thread}"))
    conn.execute("INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES (?,?,'new')", (mid, thread))


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    store = open_store(tmp_path)
    add_mail(store, 1, "2024-06-01T00:00:00Z")
    add_mail(store, 2, "2025-06-01T00:00:00Z")
    add_mail(store, 3, None)
    yield store
    store.close()


@pytest.fixture
def client(store: Store) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(mailbox_router(lambda: store, mailbox_services))
    app.add_middleware(
        LocalOnlyMiddleware,
        allowed_hosts=frozenset({"testserver"}),
        allowed_origins=frozenset({"http://testserver"}),
    )
    with TestClient(app) as client:
        yield client


def mail_ids(client: TestClient) -> set[int]:
    response = client.get("/api/mailbox", params={"view": "mail"})
    assert response.status_code == 200, response.text
    return {item["mail_id"] for item in response.json()["items"]}


def test_mailbox_hides_mails_before_start(store: Store, client: TestClient) -> None:
    assert mail_ids(client) == {1, 2, 3}
    save_start_date(store.config, date(2025, 1, 1))
    assert mail_ids(client) == {2}
    thread = client.get("/api/mailbox/threads/1").json()
    assert [item["mail_id"] for item in thread["items"]] == [2]
    save_start_date(store.config, None)  # 앞당기면 바로 다시 보인다
    assert mail_ids(client) == {1, 2, 3}


def test_qa_reader_hides_mails_before_start(store: Store) -> None:
    save_start_date(store.config, date(2025, 1, 1))
    reader = QaReader(store.writer, store.data_dir, store.config)
    assert [row.mail_id for row in reader.list_mails(MailQuery())] == [2]
    assert reader.count_mails(MailQuery()) == 1
    assert reader.rows([1, 2, 3]) == reader.rows([2])
    assert reader.mail_text(1) is None
    sql = reader.sql_search("SELECT mail_id FROM mails")
    assert sql.rows == ((2,),)
