"""초기화 뒤 다시 가져온 메일에 사용자 입력 다시 잇기(가져오기 초기화 설계 "사용자 입력 다시 잇기")."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from langchain_core.messages import ToolMessage

from mailmgr.app.assembly import open_chat_store, open_store
from mailmgr.app.reset_relink import relink, relink_chat
from mailmgr.core.store import Store
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.transcript import Transcript


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = open_store(tmp_path)
    with s.batch() as c:
        c.executemany(
            "INSERT INTO reset_mail_key(old_mail_id,message_id,search_key) VALUES (?,?,?)",
            [(1, "<a@x>", "SK1"), (2, None, "SK2"), (4, "<d@x>", None)],
        )
        c.executemany(
            "INSERT INTO reset_carry(kind,old_mail_id,payload) VALUES (?,?,?)",
            [
                ("override", 1, json.dumps({"state": "excluded"})),
                ("decision_mail", 1, json.dumps({"request_id": 10})),
                ("favorite", 1, json.dumps({"group": 5})),
                ("favorite", 2, json.dumps({"group": 5})),
            ],
        )
        c.execute(
            "INSERT INTO decision_request(id,kind,group_key,title,default_state,status,created_at)"
            " VALUES (10,'triage_sender','a@x','t','indexed','answered','t')"
        )
    with closing(open_chat_store(tmp_path)) as chat, chat.batch() as c:
        c.execute("INSERT INTO qa_conversation(id,title,created_at,updated_at) VALUES (1,'c','t','t')")
        c.execute(
            "INSERT INTO qa_turn(id,conversation_id,seq,question,status,started_at)"
            " VALUES (1,1,1,'q','done','t')"
        )
        c.execute("INSERT INTO qa_citation(id,turn_id,number,kind,mail_id) VALUES (1,1,1,'mail',-1)")
        c.execute("INSERT INTO qa_citation(id,turn_id,number,kind,mail_id) VALUES (2,1,2,'mail',-4)")
        c.execute("INSERT INTO qa_citation_mail(citation_id,seq,mail_id) VALUES (1,0,-1)")
        c.execute("INSERT INTO qa_turn_mail(turn_id,mail_id) VALUES (1,-1)")
        ledger = Ledger()
        ledger.turn_id = 1
        ledger.add_meta(-1, {"mail_id": -1})
        Transcript().append(
            c, 1, 1, [ToolMessage("이전 도구 결과", tool_call_id="saved")], [[-1]], ledger_state=ledger.dump()
        )
    yield s
    s.close()


def _mail(
    store: Store, mid: int, message_id: str | None, search_key: str | None, thread: int | None = None
) -> None:
    with store.batch() as c:
        c.execute(
            "INSERT INTO mail(id,subject,internet_message_id,search_key,created_at) VALUES (?,?,?,?,'t')",
            (mid, str(mid), message_id, search_key),
        )
        if thread is not None:
            c.execute(
                "INSERT OR IGNORE INTO thread(id,conversation_key,title) VALUES (?,?,'t')",
                (thread, str(thread)),
            )
            c.execute(
                "INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES (?,?,'root')", (mid, thread)
            )


def _run(store: Store) -> int:
    with store.batch() as c:
        done = relink(c)
    with closing(open_chat_store(store.data_dir)) as chat:
        return done + relink_chat(chat, store.writer)


def _one(store: Store, sql: str) -> list[tuple[object, ...]]:
    return [tuple(r) for r in store.writer.execute(sql)]


def test_override_is_applied_by_message_id(store: Store) -> None:
    _mail(store, 100, "<a@x>", "OTHER")
    assert _run(store) >= 1
    assert _one(store, "SELECT mail_id,state FROM triage_override") == [(100, "excluded")]
    assert _one(store, "SELECT new_mail_id FROM reset_mail_key WHERE old_mail_id=1") == [(100,)]
    assert _one(
        store,
        "SELECT COUNT(*) FROM reset_carry WHERE old_mail_id=1 AND kind!='favorite' AND applied_at IS NULL",
    ) == [(0,)]


def test_search_key_fallback(store: Store) -> None:
    _mail(store, 200, None, "SK2", thread=70)
    _run(store)
    assert _one(store, "SELECT new_mail_id FROM reset_mail_key WHERE old_mail_id=2") == [(200,)]


def test_decision_mail_relinked(store: Store) -> None:
    _mail(store, 100, "<a@x>", None)
    _run(store)
    assert _one(store, "SELECT request_id,mail_id FROM decision_request_mail") == [(10, 100)]


def test_favorite_when_any_member_returns(store: Store) -> None:
    _mail(store, 200, None, "SK2", thread=70)
    _run(store)
    assert _one(store, "SELECT thread_id FROM thread_card_favorite") == [(70,)]
    assert _one(store, "SELECT COUNT(*) FROM reset_carry WHERE kind='favorite' AND applied_at IS NULL") == [
        (0,)
    ]
    # 같은 묶음의 다른 구성원이 나중에 들어와도 두 번 넣지 않는다.
    _mail(store, 100, "<a@x>", None, thread=70)
    _run(store)
    assert _one(store, "SELECT thread_id FROM thread_card_favorite") == [(70,)]


def test_favorite_waits_for_thread(store: Store) -> None:
    _mail(store, 200, None, "SK2")
    _run(store)
    assert _one(store, "SELECT COUNT(*) FROM thread_card_favorite") == [(0,)]
    with store.batch() as c:
        c.execute("INSERT INTO thread(id,conversation_key,title) VALUES (70,'k','t')")
        c.execute("INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES (200,70,'root')")
    _run(store)
    assert _one(store, "SELECT thread_id FROM thread_card_favorite") == [(70,)]


def test_qa_ids_rewritten(store: Store) -> None:
    _mail(store, 100, "<a@x>", None)
    _run(store)
    with closing(open_chat_store(store.data_dir)) as chat:
        assert _one(chat, "SELECT id,mail_id FROM qa_citation ORDER BY id") == [(1, 100), (2, -4)]
        assert _one(chat, "SELECT mail_id FROM qa_citation_mail") == [(100,)]
        assert _one(chat, "SELECT mail_id FROM qa_turn_mail") == [(100,)]
        assert _one(chat, "SELECT mail_ids FROM qa_message") == [("[100]",)]
        assert _one(chat, "SELECT json_extract(entry,'$.mail_id') FROM qa_ledger") == [(100,)]


def test_relink_is_idempotent(store: Store) -> None:
    _mail(store, 100, "<a@x>", None)
    _run(store)
    before = _one(
        store, "SELECT (SELECT COUNT(*) FROM triage_override),(SELECT COUNT(*) FROM decision_request_mail)"
    )
    assert _run(store) == 0
    assert (
        _one(
            store,
            "SELECT (SELECT COUNT(*) FROM triage_override),(SELECT COUNT(*) FROM decision_request_mail)",
        )
        == before
    )


def test_duplicate_message_id_links_once(store: Store) -> None:
    _mail(store, 300, "<a@x>", None)
    _mail(store, 100, "<a@x>", None)
    _run(store)
    assert _one(store, "SELECT mail_id FROM triage_override") == [(100,)]
    assert _one(store, "SELECT new_mail_id FROM reset_mail_key WHERE old_mail_id=1") == [(100,)]


def test_no_carry_is_cheap(tmp_path: Path) -> None:
    s = open_store(tmp_path / "empty")
    try:
        with s.batch() as c:
            assert relink(c) == 0
    finally:
        s.close()
