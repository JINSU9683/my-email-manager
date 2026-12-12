"""가져오기 초기화: 새 데이터 폴더 만들기·바꾸기·복구(가져오기 초기화 설계 1절)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from langchain_core.messages import ToolMessage

from mailmgr.app.assembly import open_chat_store, open_eval_store, open_store
from mailmgr.app.reset import (
    CARRY_TABLES,
    DROP_TABLES,
    KEEP_TABLES,
    REQUEST_FILE,
    ResetBlocked,
    apply_pending_reset,
    backups,
    delete_backup,
    folder_size,
    pending_reset,
    request_reset,
)
from mailmgr.core.store import Store
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.transcript import Transcript

STAMP = "20261130-153000"


def _rows(store: Store, sql: str) -> list[tuple[object, ...]]:
    return [tuple(r) for r in store.writer.execute(sql)]


def _seed(data_dir: Path) -> None:
    """사용자 입력·설정·메일이 섞인 옛 데이터 폴더."""
    store = open_store(data_dir)
    try:
        blob = store.blobs.put(b"raw")
        (data_dir / "okf").mkdir(exist_ok=True)
        (data_dir / "okf" / "m.md").write_text("x", encoding="utf-8")
        with store.batch() as c:
            c.executemany(
                "INSERT INTO mail(id,subject,search_key,internet_message_id,created_at)"
                " VALUES (?,?,?,?,'2026-11-01')",
                [
                    (1, "a", "SK1", "<a@x>"),
                    (2, "b", "SK2", None),
                    (3, "c", None, None),
                    (4, "d", "SK4", "<d@x>"),
                ],
            )
            c.execute(
                "INSERT INTO attachment(id,mail_id,ordinal,filename,blob_hash,method)"
                " VALUES (7,1,0,'f',?,'file')",
                (blob,),
            )
            c.executemany(
                "INSERT INTO triage_override(mail_id,state,created_at) VALUES (?,?,'2026-11-02')",
                [(1, "excluded"), (3, "record_only")],
            )
            c.execute(
                "INSERT INTO decision_request(id,kind,group_key,title,default_state,status,created_at)"
                " VALUES (10,'triage_sender','a@x','t','indexed','answered','2026-11-02')"
            )
            c.execute(
                "INSERT INTO decision_request(id,kind,group_key,title,default_state,status,created_at)"
                " VALUES (11,'triage_sender','b@x','t','indexed','open','2026-11-02')"
            )
            c.execute(
                "INSERT INTO decision_answer(request_id,choice,note,make_rule,answered_at)"
                " VALUES (10,'record_only','메모',0,'2026-11-03')"
            )
            c.executemany(
                "INSERT INTO decision_request_mail(request_id,mail_id) VALUES (?,?)", [(10, 1), (11, 2)]
            )
            c.execute("INSERT INTO thread(id,conversation_key,title) VALUES (5,'k','t')")
            c.executemany(
                "INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES (?,5,'root')", [(1,), (2,)]
            )
            c.execute("INSERT INTO thread_card_favorite(thread_id) VALUES (5)")
            c.execute(
                "INSERT INTO llm_endpoint(name,kind,base_url,allowed) VALUES ('company','openai','http://c/v1','[]')"
            )
            c.execute("INSERT INTO sender_rule(pattern,state,created_at) VALUES ('@spam.com','excluded','t')")
            c.execute(
                "INSERT INTO user_rule(name,position,conditions,state,created_at,updated_at)"
                " VALUES ('규칙',1,'[]','excluded','t','t')"
            )
            c.execute(
                "INSERT INTO source(id,kind,path,store_record_key,display_name,status,"
                "file_size,file_mtime,last_scan_at)"
                " VALUES (3,'pst','C:/a.pst','K1','a.pst','pending_locked',10,'t','t')"
            )
            c.execute(
                "INSERT INTO source(id,kind,path,store_record_key,display_name,status)"
                " VALUES (4,'pst','C:/b.pst','K2','b.pst','unregistered')"
            )
            c.execute(
                "INSERT INTO folder(id,source_id,path,folder_key,last_sync_utc)"
                " VALUES (9,3,'/받은편지함','N1','t')"
            )
            c.executemany(
                "INSERT INTO setting(key,value) VALUES (?,?)",
                [
                    ("embedding.model", '"nlpai-lab/KURE-v3"'),
                    ("setup.completed_at", '"2026-11-01"'),
                    ("sync.fallback_pst", "[3]"),
                    ("schedule.hourly_skipped", '{"count":1}'),
                    ("sync.last_notice_build", "4"),
                ],
            )
            c.execute(
                "INSERT INTO build(id,kind,state,params,created_at) VALUES (1,'initial','running','{}','t')"
            )
            c.execute(
                "INSERT INTO purge_tombstone(search_key,internet_message_id,purged_at)"
                " VALUES ('SK9','<z@x>','t')"
            )
        with closing(open_chat_store(data_dir)) as chat, chat.batch() as c:
            c.execute("INSERT INTO qa_conversation(id,title,created_at,updated_at) VALUES (1,'대화','t','t')")
            c.execute(
                "INSERT INTO qa_turn(id,conversation_id,seq,question,status,answer_md,started_at)"
                " VALUES (1,1,1,'질문','done','답 [1]','t')"
            )
            c.execute("INSERT INTO qa_citation(id,turn_id,number,kind,mail_id) VALUES (1,1,1,'mail',1)")
            c.execute(
                "INSERT INTO qa_citation_excerpt(citation_id,seq,text,fallback,owner_kind,part,attachment_id)"
                " VALUES (1,0,'근거',0,'attachment','body',7)"
            )
            c.execute("INSERT INTO qa_citation_mail(citation_id,seq,mail_id) VALUES (1,0,4)")
            c.execute("INSERT INTO qa_turn_mail(turn_id,mail_id) VALUES (1,2)")
            ledger = Ledger()
            ledger.turn_id = 1
            ledger.add_meta(2, {"mail_id": 2})
            Transcript().append(
                c,
                1,
                1,
                [ToolMessage("이전 도구 결과", tool_call_id="saved")],
                [[2]],
                ledger_state=ledger.dump(),
            )
        with closing(open_eval_store(data_dir)) as evaluation, evaluation.batch() as c:
            c.execute("INSERT INTO qa_eval_run(started_at,questions) VALUES ('t',3)")
            c.execute("INSERT INTO search_eval_question VALUES ('Q1','q','[1]','fact','sample',1)")
            c.execute(
                "INSERT INTO search_eval_run(started_at,settings,recall_at_10,mrr,by_type,timings)"
                " VALUES ('t','{}',1,1,'{}','{}')"
            )
    finally:
        store.close()


@pytest.fixture
def old(tmp_path: Path) -> Path:
    data = tmp_path / "MailManager"
    _seed(data)
    assert request_reset(data, now="2026-11-30T15:30:00")
    return data


def _new(data: Path) -> Store:
    return open_store(data)


def test_every_table_is_classified(tmp_path: Path) -> None:
    store = open_store(tmp_path / "fresh")
    try:
        rows = list(store.writer.execute("SELECT name, sql FROM sqlite_master WHERE type='table'"))
    finally:
        store.close()
    virtual = [r[0] for r in rows if (r[1] or "").upper().startswith("CREATE VIRTUAL")]
    tables = {
        r[0]
        for r in rows
        if not r[0].startswith("sqlite_") and not any(r[0].startswith(f"{v}_") for v in virtual)
    }
    assert not (KEEP_TABLES & CARRY_TABLES or KEEP_TABLES & DROP_TABLES or CARRY_TABLES & DROP_TABLES)
    assert tables == KEEP_TABLES | CARRY_TABLES | DROP_TABLES


def test_no_request_returns_none(tmp_path: Path) -> None:
    data = tmp_path / "MailManager"
    _seed(data)
    assert not pending_reset(data)
    assert apply_pending_reset(data, None, stamp=STAMP) is None


def test_request_reset_is_idempotent(tmp_path: Path) -> None:
    data = tmp_path / "MailManager"
    data.mkdir()
    assert request_reset(data, now="a") is True
    assert request_reset(data, now="b") is False
    assert json.loads((data / REQUEST_FILE).read_text(encoding="utf-8"))["requested_at"] == "a"


def test_keep_tables_are_copied_and_positions_reset(old: Path) -> None:
    assert apply_pending_reset(old, None, stamp=STAMP) is not None
    store = _new(old)
    try:
        assert _rows(store, "SELECT name,base_url FROM llm_endpoint WHERE name='company'") == [
            ("company", "http://c/v1")
        ]
        assert _rows(store, "SELECT pattern FROM sender_rule") == [("@spam.com",)]
        assert _rows(store, "SELECT name FROM user_rule") == [("규칙",)]
        assert _rows(store, "SELECT id,status,file_size,file_mtime,last_scan_at FROM source ORDER BY id") == [
            (3, "active", None, None, None),
            (4, "unregistered", None, None, None),
        ]
        assert _rows(store, "SELECT id,source_id,last_sync_utc FROM folder") == [(9, 3, None)]
        keys = {str(r[0]) for r in store.writer.execute("SELECT key FROM setting")}
        assert {"embedding.model", "setup.completed_at", "sync.fallback_pst"} <= keys
        assert not keys & {"schedule.hourly_skipped", "sync.last_notice_build"}
        assert _rows(store, "SELECT internet_message_id FROM purge_tombstone") == [("<z@x>",)]
    finally:
        store.close()


def test_mail_data_is_dropped(old: Path) -> None:
    outcome = apply_pending_reset(old, None, stamp=STAMP)
    assert outcome is not None
    backup = old.parent / f"MailManager.before-reset-{STAMP}"
    assert outcome.backup == backup
    store = _new(old)
    try:
        for table in ("mail", "attachment", "thread", "job"):
            assert _rows(store, f"SELECT COUNT(*) FROM {table}") == [(0,)], table  # noqa: S608
        builds = _rows(store, "SELECT kind,state FROM build")
        assert builds == []
        assert (
            json.loads(_rows(store, "SELECT value FROM setting WHERE key='reset.start_initial'")[0][0])
            is True
        )
    finally:
        store.close()
    assert not any(p.is_file() for p in (old / "blobs").rglob("*")) if (old / "blobs").exists() else True
    assert not (old / "okf").exists() or not any((old / "okf").iterdir())
    previous = open_store(backup)
    try:
        assert _rows(previous, "SELECT COUNT(*) FROM mail") == [(4,)]
    finally:
        previous.close()
    with closing(open_eval_store(old)) as evaluation, closing(open_eval_store(backup)) as old_eval:
        for table in ("qa_eval_run", "search_eval_question", "search_eval_run"):
            query = f"SELECT COUNT(*) FROM {table}"  # noqa: S608
            assert _rows(evaluation, query) == [(0,)]
            assert _rows(old_eval, query) == [(1,)]
    assert (backup / REQUEST_FILE).exists() and not (old / REQUEST_FILE).exists()
    assert not pending_reset(old)


def test_user_inputs_are_carried(old: Path) -> None:
    apply_pending_reset(old, None, stamp=STAMP)
    store = _new(old)
    try:
        carry = {
            (str(r[0]), int(r[1]), json.dumps(json.loads(r[2]), sort_keys=True))
            for r in store.writer.execute("SELECT kind,old_mail_id,payload FROM reset_carry")
        }
        assert ("override", 1, json.dumps({"state": "excluded"})) in carry
        assert ("override", 3, json.dumps({"state": "record_only"})) in carry
        assert ("decision_mail", 1, json.dumps({"request_id": 10})) in carry
        assert ("favorite", 1, json.dumps({"group": 5})) in carry
        assert ("favorite", 2, json.dumps({"group": 5})) in carry
        assert not any(kind == "decision_mail" and old_id == 2 for kind, old_id, _ in carry)
        assert _rows(store, "SELECT id,status FROM decision_request") == [(10, "answered")]
        assert _rows(store, "SELECT request_id,choice,note FROM decision_answer") == [
            (10, "record_only", "메모")
        ]
        with closing(open_chat_store(old)) as chat:
            assert _rows(chat, "SELECT mail_id FROM qa_citation") == [(-1,)]
            assert _rows(chat, "SELECT mail_id FROM qa_turn_mail") == [(-2,)]
            assert _rows(chat, "SELECT mail_id FROM qa_citation_mail") == [(-4,)]
            assert _rows(chat, "SELECT attachment_id FROM qa_citation_excerpt") == [(None,)]
            assert _rows(chat, "SELECT answer_md FROM qa_turn") == [("답 [1]",)]
            assert _rows(chat, "SELECT mail_ids FROM qa_message") == [("[-2]",)]
            assert _rows(chat, "SELECT json_extract(entry,'$.mail_id') FROM qa_ledger") == [(-2,)]
        keys = _rows(
            store, "SELECT old_mail_id,message_id,search_key,new_mail_id FROM reset_mail_key ORDER BY 1"
        )
        assert keys == [
            (1, "<a@x>", "SK1", None),
            (2, None, "SK2", None),
            (3, None, None, None),
            (4, "<d@x>", "SK4", None),
        ]
    finally:
        store.close()


def test_unlinkable_count(old: Path) -> None:
    outcome = apply_pending_reset(old, None, stamp=STAMP)
    assert outcome is not None and outcome.unlinkable == 1
    store = _new(old)
    try:
        last = json.loads(_rows(store, "SELECT value FROM setting WHERE key='reset.last'")[0][0])
        assert last["unlinkable"] == 1 and last["backup"].endswith(f"before-reset-{STAMP}")
    finally:
        store.close()


def _final_state(data: Path) -> None:
    store = _new(data)
    try:
        assert _rows(store, "SELECT COUNT(*) FROM mail") == [(0,)]
        assert _rows(store, "SELECT COUNT(*) FROM llm_endpoint WHERE name='company'") == [(1,)]
    finally:
        store.close()
    assert [p.name for p in data.parent.iterdir() if "before-reset" in p.name] == [
        f"MailManager.before-reset-{STAMP}"
    ]
    assert not (data.parent / "MailManager.reset-new").exists()
    assert not (data / REQUEST_FILE).exists()


def test_recovery_from_partial_new_folder(old: Path) -> None:
    partial = old.parent / "MailManager.reset-new"
    partial.mkdir()
    (partial / "junk.txt").write_text("x", encoding="utf-8")
    apply_pending_reset(old, None, stamp=STAMP)
    _final_state(old)


def test_recovery_when_new_folder_ready_but_not_swapped(old: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import mailmgr.app.reset as reset

    real = reset._rename
    calls = {"n": 0}

    def fail_first(src: Path, dst: Path) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise SystemExit("꺼짐")
        real(src, dst)

    monkeypatch.setattr(reset, "_rename", fail_first)
    with pytest.raises(SystemExit):
        apply_pending_reset(old, None, stamp=STAMP)
    assert (old.parent / "MailManager.reset-new" / "READY").exists() and old.exists()
    monkeypatch.setattr(reset, "_rename", real)
    apply_pending_reset(old, None, stamp=STAMP)
    _final_state(old)


def test_recovery_when_old_folder_moved_but_new_not(old: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import mailmgr.app.reset as reset

    real = reset._rename
    calls = {"n": 0}

    def fail_second(src: Path, dst: Path) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise SystemExit("꺼짐")
        real(src, dst)

    monkeypatch.setattr(reset, "_rename", fail_second)
    with pytest.raises(SystemExit):
        apply_pending_reset(old, None, stamp=STAMP)
    assert not old.exists()
    monkeypatch.setattr(reset, "_rename", real)
    assert pending_reset(old)
    apply_pending_reset(old, None, stamp=STAMP)
    _final_state(old)


def test_blocked_rename_keeps_old_data(old: Path) -> None:
    held = (old / "mail.db").open("rb")
    try:
        with pytest.raises(ResetBlocked):
            apply_pending_reset(old, None, stamp=STAMP)
    finally:
        held.close()
    assert (old / REQUEST_FILE).exists()
    # 막힌 동안 서버가 옛 데이터로 계속 돌므로 미리 만든 새 폴더는 버린다(다음 시작이 최신으로 다시 만든다).
    assert not (old.parent / "MailManager.reset-new").exists()
    store = _new(old)
    try:
        assert _rows(store, "SELECT COUNT(*) FROM mail") == [(4,)]
    finally:
        store.close()


def test_retry_after_block_carries_changes_made_meanwhile(old: Path) -> None:
    held = (old / "mail.db").open("rb")
    try:
        with pytest.raises(ResetBlocked):
            apply_pending_reset(old, None, stamp=STAMP)
    finally:
        held.close()
    with closing(sqlite3.connect(old / "mail.db")) as conn, conn:
        conn.execute("INSERT INTO setting(key,value) VALUES ('test.after_block','\"kept\"')")
    apply_pending_reset(old, None, stamp=STAMP)
    store = _new(old)
    try:
        assert _rows(store, "SELECT value FROM setting WHERE key='test.after_block'") == [('"kept"',)]
    finally:
        store.close()


def test_sibling_paths_for_trailing_separator(old: Path) -> None:
    outcome = apply_pending_reset(Path(str(old) + "\\"), None, stamp=STAMP)
    assert outcome is not None and outcome.backup.parent == old.parent
    _final_state(old)


def test_folder_size_counts_nested_files_and_open_files(tmp_path: Path) -> None:
    (tmp_path / "blobs" / "ab").mkdir(parents=True)
    (tmp_path / "blobs" / "ab" / "x").write_bytes(b"1" * 1000)
    (tmp_path / "blobs" / "y").write_bytes(b"1" * 200)
    # 서버가 열어 둔 DB는 폴더 목록에 적힌 크기가 늦게 바뀐다. 파일에 직접 물어야 맞다.
    with (tmp_path / "mail.db").open("wb") as db:
        db.write(b"1" * 30)
        db.flush()
        assert folder_size(tmp_path) == 1230
    assert folder_size(tmp_path / "none") == 0


def test_backups_listing_and_delete(old: Path) -> None:
    apply_pending_reset(old, None, stamp=STAMP)
    listed = backups(old)
    assert [name for name, _ in listed] == [f"MailManager.before-reset-{STAMP}"]
    assert listed[0][1] > 0
    for bad in ("../x", "MailManager", "MailManager.reset-new"):
        with pytest.raises(ValueError):
            delete_backup(old, bad)
    delete_backup(old, listed[0][0])
    assert backups(old) == []
