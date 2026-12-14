"""가져오기 초기화: 남길 것만 옮긴 새 데이터 폴더를 만들어 지금 폴더와 바꾼다.

파서를 고친 뒤 가져온 메일을 처음부터 다시 읽으려는 기능이다(가져오기 초기화 설계 1절, 2026-11-30
사용자 결정 "새 데이터 폴더로 바꾸기"). 옛 폴더는 지우지 않고 `<폴더>.before-reset-<시각>`으로 남긴다.

- 서버는 요청 파일만 쓰고 끝난다. `mailmgr serve`가 실행 잠금을 잡기 전에 여기서 바꾼다(잠금 파일이
  데이터 폴더 안에 있어 열린 채로는 폴더 이름을 바꿀 수 없다).
- 새 폴더를 다 만든 뒤 `READY`를 쓰고, 그다음 이름 두 번을 바꾼다. 어느 단계에서 꺼져도 다음 시작이
  남은 단계부터 이어 하고 옛 데이터는 온전하다.
- 메일에 붙은 사용자 입력은 `reset_mail_key`·`reset_carry`에 두고 다시 가져온 메일에 잇는다
  (`reset_relink`). 질문 대화의 메일 번호는 잇기 전까지 음수(-옛번호)로 둔다.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from mailmgr.app.assembly import open_store
from mailmgr.core.jobs.lock import RunLock
from mailmgr.core.store.db import DB_FILE
from mailmgr.features.qa.schema import CHAT_DB_FILE
from mailmgr.features.qa.transcript import Transcript

REQUEST_FILE = "reset-request.json"
READY_FILE = "READY"
RESTART_EXIT = 75

# 그대로 옮기는 표(행을 고르거나 열을 바꾸는 것 포함). 메일과 무관한 설정·규칙·사용자 입력.
KEEP_TABLES = frozenset(
    {
        "setting",
        "llm_endpoint",
        "llm_model",
        "llm_stage",
        "llm_stage_history",
        "sender_rule",
        "user_rule",
        "triage_notice",
        "purge_tombstone",
        "source",
        "folder",
        "decision_request",
        "decision_answer",
    }
)
# 메일 번호에 묶인 사용자 입력. `reset_carry`로 바꿔 두었다가 다시 잇는다.
CARRY_TABLES = frozenset({"triage_override", "decision_request_mail", "thread_card_favorite"})
# 메일에서 나온 것과 실행 상태. 새 DB에서 처음부터 다시 만든다.
DROP_TABLES = frozenset(
    {
        "schema_migration",
        "reset_mail_key",
        "reset_carry",
        "ai_run",
        "archive",
        "archive_member",
        "attachment",
        "attachment_interpretation",
        "attachment_text",
        "body_block",
        "body_image",
        "build",
        "build_step",
        "chunk_vec",
        "contact",
        "contact_signature",
        "doc_family",
        "doc_version",
        "event",
        "event_cursor",
        "event_mail_revision",
        "file_relation",
        "filename_fts",
        "filename_index",
        "filename_vec",
        "fts_doc",
        "image",
        "image_summary",
        "image_text",
        "index_chunk",
        "index_source",
        "job",
        "job_checkpoint",
        "job_failure",
        "job_mail_done",
        "mail",
        "mail_body",
        "mail_copy",
        "mail_fts",
        "mail_interpretation",
        "mail_marker",
        "person_card",
        "person_card_role",
        "person_fts",
        "person_index",
        "person_vec",
        "raw_object",
        "recipient",
        "scan_reading",
        "search_keyword_rebuild",
        "signature_fields",
        "signature_image",
        "subject_hint",
        "thread",
        "thread_card",
        "thread_card_issue",
        "thread_card_issue_history",
        "thread_card_issue_item",
        "thread_card_issue_link",
        "thread_card_item",
        "thread_card_mail",
        "thread_index",
        "thread_member",
        "thread_origin",
        "thread_merge",
        "thread_merge_history",
        "merged_restoration",
        "thread_vec",
        "triage_result",
    }
)
DROP_SETTINGS = frozenset(
    {
        "schedule.hourly_skipped",
        "sync.last_notice_build",
        "archive.backfill_opener_version",
    }
)

# 옮기는 순서(외래 키). 각 항목: 표, 행 조건, 열 바꾸기.
_COPY: tuple[tuple[str, str, dict[str, str]], ...] = (
    ("setting", "key NOT IN ({drop})", {}),
    ("llm_endpoint", "", {}),
    ("llm_model", "", {}),
    ("llm_stage", "", {}),
    ("llm_stage_history", "", {}),
    ("sender_rule", "", {}),
    ("user_rule", "", {}),
    ("triage_notice", "", {}),
    ("purge_tombstone", "", {}),
    (
        "source",
        "",
        {
            "status": "CASE status WHEN 'pending_locked' THEN 'active' ELSE status END",
            "file_size": "NULL",
            "file_mtime": "NULL",
            "last_scan_at": "NULL",
        },
    ),
    ("folder", "", {"last_sync_utc": "NULL"}),
    ("decision_request", "status='answered'", {}),
    ("decision_answer", "request_id IN (SELECT id FROM old.decision_request WHERE status='answered')", {}),
)
_COPY_CHAT: tuple[tuple[str, str, dict[str, str]], ...] = (
    ("qa_conversation", "", {}),
    ("qa_turn", "", {}),
    ("qa_citation", "", {"mail_id": "-mail_id"}),
    ("qa_citation_excerpt", "", {"attachment_id": "NULL"}),
    ("qa_turn_mail", "", {"mail_id": "-mail_id"}),
    ("qa_citation_mail", "", {"mail_id": "-mail_id"}),
    ("qa_message", "", {}),
    (
        "qa_ledger",
        "",
        {"entry": "CASE kind WHEN 'evidence' THEN json_set(entry,'$.attachment_id',NULL) ELSE entry END"},
    ),
    ("qa_skill_read", "", {}),
    ("qa_context", "", {}),
    ("qa_compaction", "", {}),
)


@dataclass(frozen=True)
class ResetOutcome:
    backup: Path
    unlinkable: int


class ResetBlocked(Exception):
    """옛 데이터 폴더 이름을 바꾸지 못했다(다른 프로그램이 안의 파일을 열었다)."""


def _paths(data_dir: Path) -> tuple[Path, Path]:
    folder = Path(data_dir).resolve()
    return folder, folder.with_name(f"{folder.name}.reset-new")


def _backup_pattern(folder: Path) -> re.Pattern[str]:
    return re.compile(rf"{re.escape(folder.name)}\.before-reset-\d{{8}}-\d{{6}}")


def request_reset(data_dir: Path, *, now: str) -> bool:
    """초기화 요청 파일을 쓴다. 이미 있으면 그대로 두고 False."""
    folder, _ = _paths(data_dir)
    path = folder / REQUEST_FILE
    if path.exists():
        return False
    folder.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"requested_at": now}), encoding="utf-8")
    return True


def pending_reset(data_dir: Path) -> bool:
    folder, new = _paths(data_dir)
    return (folder / REQUEST_FILE).exists() or (new / READY_FILE).exists()


def _rename(src: Path, dst: Path) -> None:
    src.rename(dst)


def apply_pending_reset(data_dir: Path, config_dir: Path | None, *, stamp: str) -> ResetOutcome | None:
    """요청이 있으면 새 폴더를 만들어 바꾼다. 꺼졌던 자리부터 이어 한다. 할 일이 없으면 None."""
    folder, new = _paths(data_dir)
    ready = new / READY_FILE
    if not folder.exists():
        if not ready.exists():
            return None
        info = json.loads(ready.read_text(encoding="utf-8"))
        _rename(new, folder)
        (folder / READY_FILE).unlink()
        return ResetOutcome(folder.with_name(info["backup"]), int(info["unlinkable"]))
    if not (folder / REQUEST_FILE).exists():
        return None
    if new.exists() and not ready.exists():
        shutil.rmtree(new)
    if not ready.exists():
        backup = folder.with_name(f"{folder.name}.before-reset-{stamp}")
        lock = RunLock(folder)
        lock.acquire()
        try:
            unlinkable = _build(folder, new, config_dir, backup)
        finally:
            lock.release()
        ready.write_text(json.dumps({"backup": backup.name, "unlinkable": unlinkable}), encoding="utf-8")
    info = json.loads(ready.read_text(encoding="utf-8"))
    backup = folder.with_name(info["backup"])
    try:
        _rename(folder, backup)
    except OSError as exc:
        # 옛 폴더는 그대로다. 서버가 옛 데이터로 계속 도는 동안 바뀐 것을 놓치지 않게 미리 만든 새 폴더를
        # 버리고, 다음 시작이 그때 데이터로 다시 만든다.
        shutil.rmtree(new, ignore_errors=True)
        raise ResetBlocked(str(exc)) from exc
    _rename(new, folder)
    (folder / READY_FILE).unlink()
    return ResetOutcome(backup, int(info["unlinkable"]))


def _build(old: Path, new: Path, config_dir: Path | None, backup: Path) -> int:
    # 구버전의 대화 분리와 아직 반영하지 않은 삭제 사건을 먼저 처리한다.
    open_store(old, config_dir).close()
    # 평가 결과·문항과 삭제 사건 커서는 새 데이터에서 처음부터 시작한다.
    open_store(new, config_dir).close()
    with closing(sqlite3.connect(new / CHAT_DB_FILE)) as conn:
        conn.execute("ATTACH DATABASE ? AS old", (str(old / CHAT_DB_FILE),))
        with conn:
            for table, where, change in _COPY_CHAT:
                _copy(conn, table, where, change)
            ids = conn.execute(
                "SELECT -mail_id FROM qa_turn_mail WHERE mail_id<0"
                " UNION SELECT -mail_id FROM qa_citation WHERE mail_id<0"
                " UNION SELECT -mail_id FROM qa_citation_mail WHERE mail_id<0"
            ).fetchall()
            transcript = Transcript()
            for (old_id,) in ids:
                transcript.replace_mail(conn, old_id, -old_id)
        conn.execute("DETACH DATABASE old")
    with closing(sqlite3.connect(new / DB_FILE)) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("ATTACH DATABASE ? AS old", (str(old / DB_FILE),))
        conn.execute("ATTACH DATABASE ? AS chat", (str(new / CHAT_DB_FILE),))
        with conn:
            for table, where, change in _COPY:
                _copy(conn, table, where, change)
            unlinkable = _carry(conn)
            conn.executemany(
                "INSERT OR REPLACE INTO setting(key,value) VALUES (?,?)",
                [
                    ("reset.start_initial", "true"),
                    ("reset.last", json.dumps({"backup": backup.name, "unlinkable": unlinkable})),
                ],
            )
        conn.execute("DETACH DATABASE old")
        conn.execute("DETACH DATABASE chat")
    return unlinkable


def _columns(conn: sqlite3.Connection, schema: str, table: str) -> list[str]:
    return [str(r[1]) for r in conn.execute(f"PRAGMA {schema}.table_info({table})")]


def _copy(conn: sqlite3.Connection, table: str, where: str, change: dict[str, str]) -> None:
    old_columns = set(_columns(conn, "old", table))
    if not old_columns:
        return
    columns = [c for c in _columns(conn, "main", table) if c in old_columns]
    drop = ",".join(f"'{key}'" for key in sorted(DROP_SETTINGS))
    condition = f" WHERE {where.format(drop=drop)}" if where else ""
    select = ",".join(change.get(c, c) for c in columns)
    names = ",".join(columns)
    conn.execute(f"DELETE FROM main.{table}")  # noqa: S608 -- 고정 표 이름
    conn.execute(f"INSERT INTO main.{table}({names}) SELECT {select} FROM old.{table}{condition}")  # noqa: S608


def _carry(conn: sqlite3.Connection) -> int:
    """메일 번호에 묶인 입력을 보관하고 그 메일들의 열쇠를 남긴다. 이을 수 없는 메일 수를 돌려준다."""
    conn.execute(
        "INSERT INTO reset_carry(kind,old_mail_id,payload)"
        " SELECT 'override', mail_id, json_object('state', state) FROM old.triage_override"
    )
    conn.execute(
        "INSERT INTO reset_carry(kind,old_mail_id,payload)"
        " SELECT 'decision_mail', m.mail_id, json_object('request_id', m.request_id)"
        " FROM old.decision_request_mail m JOIN old.decision_request r ON r.id=m.request_id"
        " WHERE r.status='answered'"
    )
    conn.execute(
        "INSERT INTO reset_carry(kind,old_mail_id,payload)"
        " SELECT 'favorite', tm.mail_id, json_object('group', f.thread_id)"
        " FROM old.thread_card_favorite f JOIN old.thread_member tm ON tm.thread_id=f.thread_id"
    )
    conn.execute(
        "INSERT INTO reset_mail_key(old_mail_id,message_id,search_key)"
        " SELECT m.id, m.internet_message_id, m.search_key FROM old.mail m WHERE m.id IN ("
        " SELECT old_mail_id FROM reset_carry"
        " UNION SELECT -mail_id FROM chat.qa_citation WHERE mail_id < 0"
        " UNION SELECT -mail_id FROM chat.qa_turn_mail UNION SELECT -mail_id FROM chat.qa_citation_mail)"
    )
    row = conn.execute(
        "SELECT COUNT(*) FROM reset_mail_key WHERE message_id IS NULL AND search_key IS NULL"
    ).fetchone()
    return int(row[0])


def folder_size(path: Path) -> int:
    """폴더 안 파일 크기의 합. 세는 동안 지워진 파일은 건너뛴다.

    하위 폴더(첨부·메일 Markdown)는 폴더 목록에 적힌 크기를 쓴다. 파일마다 따로 물으면 실사용 PC에서
    6~16초 걸린다. 맨 위에 있는 DB는 서버가 열어 두어 목록의 크기가 늦게 바뀌므로 파일에 직접 묻는다.
    """
    total, folders = 0, [path]
    while folders:
        folder = folders.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            folders.append(Path(entry.path))
                        elif entry.is_file():
                            exact = folder == path
                            total += (Path(entry.path).stat() if exact else entry.stat()).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def backups(data_dir: Path, size: Callable[[Path], int] = folder_size) -> list[tuple[str, int]]:
    """초기화 전 데이터 폴더들(이름, 바이트), 오래된 것부터."""
    folder, _ = _paths(data_dir)
    pattern = _backup_pattern(folder)
    if not folder.parent.exists():
        return []
    found = sorted(p for p in folder.parent.iterdir() if p.is_dir() and pattern.fullmatch(p.name))
    return [(p.name, size(p)) for p in found]


def delete_backup(data_dir: Path, name: str) -> None:
    folder, _ = _paths(data_dir)
    if not _backup_pattern(folder).fullmatch(name) or not (folder.parent / name).is_dir():
        raise ValueError("초기화 전 데이터 폴더가 아닙니다")
    shutil.rmtree(folder.parent / name)
