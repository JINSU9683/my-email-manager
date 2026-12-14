"""질문 포트 시험용 합성 메일 저장소."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mailmgr.app.assembly import open_chat_store, open_eval_store, open_store
from mailmgr.core.config.profile import Profile, save_profile
from mailmgr.core.store import Store


def add_mail(
    conn: sqlite3.Connection,
    mid: int,
    *,
    state: str = "indexed",
    sender: str = "other@x",
    date: str | None = None,
    thread: int | None = None,
    body: str = "새 본문 확인 부탁드립니다.",
    to: tuple[str, ...] = ("me@x",),
    cc: tuple[str, ...] = (),
    bcc: tuple[str, ...] = (),
    restored: bool = False,
) -> None:
    date = date or datetime.now(UTC).isoformat().replace("+00:00", "Z")
    conn.execute(
        "INSERT INTO mail(id,subject,sender_name,sender_address,sent_at,received_at,is_restored,created_at)"
        " VALUES (?,?,?, ?,?,?,?,?)",
        (mid, f"제목 {mid}", "보낸 사람", sender, date, date, restored, date),
    )
    conn.execute("INSERT INTO triage_override VALUES (?,?,?)", (mid, state, date))
    conn.execute("INSERT INTO mail_body VALUES (?,'plain',?,1,'')", (mid, body))
    people = [*(("to", a) for a in to), *(("cc", a) for a in cc), *(("bcc", a) for a in bcc)]
    for seq, (kind, address) in enumerate(people):
        conn.execute(
            "INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES (?,?,?,?,?)",
            (mid, seq, kind, f"받는 사람 {seq}", address),
        )
    if thread is not None:
        conn.execute("INSERT OR IGNORE INTO thread(id,title) VALUES (?,?)", (thread, f"스레드 {thread}"))
        conn.execute(
            "INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES (?,?,'new')", (mid, thread)
        )


def add_file(conn: sqlite3.Connection, mid: int, digest: str = "a" * 64) -> None:
    conn.execute(
        "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method) VALUES (?,0,'문서.pdf',?,'file')",
        (mid, digest),
    )
    conn.execute(
        "INSERT OR IGNORE INTO attachment_text(blob_hash,status,text_md,extractor,"
        "extractor_version,created_at)"
        " VALUES (?,'done','문서 전체 텍스트','text',1,'now')",
        (digest,),
    )


@pytest.fixture
def qa_store(tmp_path: Path) -> Iterator[Store]:
    store = open_store(tmp_path / "data", tmp_path / "config")
    save_profile(store.config, Profile(("홍길동", "Hong"), ("me@x",)))
    yield store
    store.close()


@pytest.fixture
def chat_db(qa_store: Store) -> Iterator[Store]:
    with closing(open_chat_store(qa_store.data_dir, qa_store.config.config_dir)) as chat:
        yield chat


@pytest.fixture
def eval_db(qa_store: Store) -> Iterator[Store]:
    with closing(open_eval_store(qa_store.data_dir, qa_store.config.config_dir)) as evaluation:
        yield evaluation
