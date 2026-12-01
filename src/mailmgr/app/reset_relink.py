"""초기화 뒤 다시 가져온 메일에 사용자 입력을 다시 잇는다(가져오기 초기화 설계 "사용자 입력 다시 잇기").

새 DB의 메일 번호는 처음부터 다시 매겨지므로 옛 번호 대신 메일 열쇠(Message-ID, 없으면 search_key)로
같은 메일을 찾는다. 작업 스레드가 등재 판정 단계 직전마다 부른다. 직접 고친 결정·답한 판단 요청이
판정보다 먼저 붙어야 판단함에 다시 묻지 않는다. 처음 가져오기는 메일을 여러 번에 나눠 가져오므로
들어온 만큼만 잇고 나머지는 다음 차례에 잇는다.
"""

from __future__ import annotations

import sqlite3

from mailmgr.core.store import Store, now_utc
from mailmgr.features.qa.store import replace_mail

# 같은 열쇠의 메일이 여럿이면 원본 메일(인용에서 되살린 메일이 아닌 것), 그중 번호가 작은 것.
_MATCH = (
    "UPDATE reset_mail_key SET new_mail_id = COALESCE("
    " (SELECT id FROM mail m WHERE reset_mail_key.message_id IS NOT NULL"
    "  AND m.internet_message_id = reset_mail_key.message_id ORDER BY m.is_restored, m.id LIMIT 1),"
    " (SELECT id FROM mail m WHERE reset_mail_key.search_key IS NOT NULL"
    "  AND m.search_key = reset_mail_key.search_key ORDER BY m.is_restored, m.id LIMIT 1))"
    " WHERE new_mail_id IS NULL AND (message_id IS NOT NULL OR search_key IS NOT NULL)"
)
_OPEN = (
    " FROM reset_carry c JOIN reset_mail_key k ON k.old_mail_id = c.old_mail_id"
    " WHERE c.applied_at IS NULL AND k.new_mail_id IS NOT NULL AND c.kind = '{kind}'"
)


def relink(conn: sqlite3.Connection) -> int:
    """메일 DB의 사용자 입력을 다시 잇고 대화 출처가 쓸 번호 대응을 남긴다."""
    waiting = conn.execute(
        "SELECT EXISTS(SELECT 1 FROM reset_mail_key WHERE new_mail_id IS NULL)"
        " OR EXISTS(SELECT 1 FROM reset_carry WHERE applied_at IS NULL)"
    ).fetchone()[0]
    if not waiting:
        return 0
    conn.execute(_MATCH)
    now = now_utc()
    done = 0
    conn.execute(
        "INSERT INTO triage_override(mail_id, state, created_at)"
        " SELECT k.new_mail_id, json_extract(c.payload, '$.state'), ?"
        + _OPEN.format(kind="override")
        + " ON CONFLICT(mail_id) DO NOTHING",
        (now,),
    )
    decisions = (
        "INSERT OR IGNORE INTO decision_request_mail(request_id, mail_id)"  # noqa: S608
        " SELECT json_extract(c.payload, '$.request_id'), k.new_mail_id"
        + _OPEN.format(kind="decision_mail")
        + " AND EXISTS(SELECT 1 FROM decision_request r WHERE r.id = json_extract(c.payload, '$.request_id'))"
    )
    conn.execute(decisions)
    for kind in ("override", "decision_mail"):
        applied = (
            "UPDATE reset_carry SET applied_at = ? WHERE id IN (SELECT c.id" + _OPEN.format(kind=kind) + ")"  # noqa: S608
        )
        done += conn.execute(applied, (now,)).rowcount
    done += _favorites(conn, now)
    return done


def relink_chat(chat: Store, mail: sqlite3.Connection) -> int:
    """커밋된 번호 대응만 적용한다. 두 파일 사이에서 중단되어도 다시 잇는다."""
    mapped = dict(
        mail.execute("SELECT old_mail_id,new_mail_id FROM reset_mail_key WHERE new_mail_id IS NOT NULL")
    )
    if not mapped:
        return 0
    pending = chat.writer.execute(
        "SELECT -mail_id FROM qa_citation WHERE mail_id < 0"
        " UNION SELECT -mail_id FROM qa_citation_mail WHERE mail_id < 0"
        " UNION SELECT -mail_id FROM qa_turn_mail WHERE mail_id < 0"
    )
    links = [(row[0], mapped[row[0]]) for row in pending if row[0] in mapped]
    if not links:
        return 0
    with chat.batch() as conn:
        return sum(replace_mail(conn, -old, new) for old, new in links)


def _favorites(conn: sqlite3.Connection, now: str) -> int:
    """구성원 중 하나라도 돌아와 스레드에 들어가면 그 스레드를 즐겨찾기하고 묶음 전체를 끝낸다."""
    groups = conn.execute(
        "SELECT json_extract(c.payload, '$.group'), MIN(tm.thread_id)"
        " FROM reset_carry c JOIN reset_mail_key k ON k.old_mail_id = c.old_mail_id"
        " JOIN thread_member tm ON tm.mail_id = k.new_mail_id"
        " WHERE c.applied_at IS NULL AND c.kind = 'favorite'"
        " GROUP BY json_extract(c.payload, '$.group')"
    ).fetchall()
    done = 0
    for group, thread_id in groups:
        conn.execute("INSERT OR IGNORE INTO thread_card_favorite(thread_id) VALUES (?)", (thread_id,))
        done += conn.execute(
            "UPDATE reset_carry SET applied_at = ? WHERE kind = 'favorite' AND applied_at IS NULL"
            " AND json_extract(payload, '$.group') = ?",
            (now, group),
        ).rowcount
    return done
