"""qa 표의 저장·조회. 쓰기 함수는 호출자의 짧은 Store.batch() 안에서 쓴다.

모델 호출과 파일 읽기는 이 모듈에서 하지 않는다. 쓰기 중 여러 문장은 savepoint로 묶으므로
자동 커밋 연결에서도 원자적이며, 바깥 트랜잭션이 있으면 그 트랜잭션과 함께 커밋된다.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from mailmgr.core.events import MAIL_PURGED, advance, cursor_of
from mailmgr.core.store import Store, now_utc, savepoint
from mailmgr.features.qa.compact import Compaction, Measurement
from mailmgr.features.qa.domain.answer import Answer
from mailmgr.features.qa.events import EventBuffer, upgrade_explore_trace
from mailmgr.features.qa.failure import FAILURE_CODES
from mailmgr.features.qa.ports import MainContext, TokenUsage
from mailmgr.features.qa.transcript import Transcript

ERROR_CODES = frozenset(
    {
        "llm_unavailable",
        "rate_limited",
        "tools_unsupported",
        "verify_failed",
        "timeout",
        "source_gone",
        "interrupted",
        "internal",
        "context_full",
    }
)

CHAT_TABLES = (
    "qa_conversation",
    "qa_turn",
    "qa_citation",
    "qa_citation_excerpt",
    "qa_citation_mail",
    "qa_turn_mail",
)
EVAL_TABLES = ("qa_eval_run", "search_eval_run", "search_eval_question")
PURGE_SUBSCRIBER = "qa.purges"


def replace_mail(conn: sqlite3.Connection, old: int, new: int) -> int:
    """여러 근거가 같은 메일로 합쳐져도 턴의 메일 연결을 한 번만 남긴다."""
    if old == new:
        return 0
    updated = conn.execute("UPDATE qa_citation SET mail_id=? WHERE mail_id=?", (new, old)).rowcount
    updated += conn.execute("UPDATE qa_citation_mail SET mail_id=? WHERE mail_id=?", (new, old)).rowcount
    updated += conn.execute(
        "INSERT OR IGNORE INTO qa_turn_mail SELECT turn_id,? FROM qa_turn_mail WHERE mail_id=?", (new, old)
    ).rowcount
    conn.execute("DELETE FROM qa_turn_mail WHERE mail_id=?", (old,))
    Transcript().replace_mail(conn, old, new)
    return updated


def sync_purges(chat_conn: sqlite3.Connection, mail_conn: sqlite3.Connection) -> int:
    """삭제·복원 교체와 커서를 chat.db의 같은 트랜잭션에서 반영한다."""
    after = cursor_of(chat_conn, PURGE_SUBSCRIBER)
    if (
        mail_conn.execute(
            "SELECT 1 FROM event WHERE type=? AND id>? LIMIT 1", (MAIL_PURGED, after)
        ).fetchone()
        is None
    ):
        return 0
    count = 0
    with savepoint(chat_conn, "qa_purges"):
        # 쓰기 잠금을 먼저 잡아 커서를 다시 읽는다. 다른 구독 호출과 겹쳐도 한 번만 적용한다.
        advance(chat_conn, PURGE_SUBSCRIBER, 0)
        after = cursor_of(chat_conn, PURGE_SUBSCRIBER)
        for row in mail_conn.execute(
            "SELECT id,payload FROM event WHERE type=? AND id>? ORDER BY id", (MAIL_PURGED, after)
        ):
            event = json.loads(row["payload"])
            mid, replacement = event["mail_id"], event.get("by")
            if event.get("reason") == "restored_replaced" and replacement is not None:
                replace_mail(chat_conn, mid, replacement)
            else:
                chat_conn.execute(
                    "DELETE FROM qa_conversation WHERE id IN ("
                    " SELECT t.conversation_id FROM qa_turn t JOIN qa_turn_mail m ON m.turn_id=t.id"
                    " WHERE m.mail_id=?)",
                    (mid,),
                )
            after = row["id"]
            count += 1
        advance(chat_conn, PURGE_SUBSCRIBER, after)
    return count


def _legacy_tables(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_schema WHERE type='table'"
            " AND (name GLOB 'qa_*' OR name GLOB 'search_eval_*')"
        )
    }.intersection(CHAT_TABLES + EVAL_TABLES)


def move_from_mail_db(chat_store: Store, eval_store: Store, mail_store: Store) -> bool:
    """원본을 잠근 채 파일마다 복사하고, 모두 확인된 뒤에만 원본을 정리한다."""
    if not _legacy_tables(mail_store.writer):
        return False
    with mail_store.batch() as mail:
        tables = _legacy_tables(mail)
        if not tables:
            return False
        chat_tables = tuple(table for table in CHAT_TABLES if table in tables)
        eval_tables = tuple(table for table in EVAL_TABLES if table in tables)
        if chat_tables:
            with chat_store.batch() as chat:
                _copy_legacy(mail, chat, chat_tables)
                # 옛 트리거가 이 시점까지의 사건을 이미 복사본에 반영했다.
                last = mail.execute("SELECT COALESCE(MAX(id),0) FROM event WHERE type=?", (MAIL_PURGED,))
                advance(chat, PURGE_SUBSCRIBER, last.fetchone()[0])
        if eval_tables:
            with eval_store.batch() as evaluation:
                _copy_legacy(mail, evaluation, eval_tables)
        mail.execute("DROP TRIGGER IF EXISTS qa_replace_restored")
        mail.execute("DROP TRIGGER IF EXISTS qa_purge_conversation")
        for table in reversed(chat_tables + eval_tables):
            mail.execute(f"DROP TABLE {table}")
    return True


def _copy_legacy(source: sqlite3.Connection, target: sqlite3.Connection, tables: tuple[str, ...]) -> None:
    # WAL의 파일 간 커밋은 원자적이지 않다. 표식이 남은 파일은 끊긴 이전 복사본이므로
    # 아직 메일 DB에 남아 있는 원본을 기준으로 다시 채운다.
    retry = target.execute(
        "SELECT 1 FROM schema_migration WHERE namespace='mail_split' AND version=1"
    ).fetchone()
    if retry is None:
        for table in tables:
            if target.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():  # noqa: S608
                raise RuntimeError(f"옮길 대상 표에 이미 데이터가 있습니다: {table}")
    for table in reversed(tables):
        target.execute(f"DELETE FROM {table}")  # noqa: S608
    for table in tables:
        old_columns = {row["name"] for row in source.execute(f"PRAGMA table_info({table})")}
        columns = [
            row["name"] for row in target.execute(f"PRAGMA table_info({table})") if row["name"] in old_columns
        ]
        names, marks = ",".join(columns), ",".join("?" for _ in columns)
        rows = source.execute(f"SELECT {names} FROM {table}")  # noqa: S608
        target.executemany(f"INSERT INTO {table}({names}) VALUES ({marks})", rows)  # noqa: S608
        expected = source.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
        actual = target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
        if actual != expected:
            raise RuntimeError(f"옮긴 표의 행 수가 원본과 다릅니다: {table}")
        sequence = source.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()
        if sequence is not None:
            target.execute("DELETE FROM sqlite_sequence WHERE name=?", (table,))
            target.execute("INSERT INTO sqlite_sequence VALUES (?,?)", (table, sequence[0]))
    target.execute("INSERT OR IGNORE INTO schema_migration VALUES ('mail_split',1,?)", (now_utc(),))


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _token_values(tokens: TokenUsage | None) -> tuple[int, int, int]:
    tokens = tokens or TokenUsage()
    return tokens.input, tokens.cached_input, tokens.output


def _touch(conn: sqlite3.Connection, turn_id: int) -> None:
    conn.execute(
        "UPDATE qa_conversation SET updated_at=? WHERE id=(SELECT conversation_id FROM qa_turn WHERE id=?)",
        (now_utc(), turn_id),
    )


def create_turn(
    conn: sqlite3.Connection, question: str, *, conversation_id: int | None = None
) -> tuple[int, int]:
    """새 대화 또는 기존 대화에 running 턴을 만들고 (대화 번호, 턴 번호)를 반환한다."""
    if not question.strip() or len(question) > 2000:
        raise ValueError("invalid_question")
    with savepoint(conn, "qa_create"):
        stamp = now_utc()
        if conversation_id is None:
            cur = conn.execute(
                "INSERT INTO qa_conversation(title,created_at,updated_at) VALUES(?,?,?)",
                (question[:60], stamp, stamp),
            )
            conversation_id = int(cur.lastrowid or 0)
        elif conn.execute("SELECT 1 FROM qa_conversation WHERE id=?", (conversation_id,)).fetchone() is None:
            raise KeyError(conversation_id)
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq),0)+1 FROM qa_turn WHERE conversation_id=?", (conversation_id,)
        ).fetchone()[0]
        cur = conn.execute(
            "INSERT INTO qa_turn(conversation_id,seq,question,status,started_at) VALUES(?,?,?,'running',?)",
            (conversation_id, seq, question, stamp),
        )
        tid = int(cur.lastrowid or 0)
        _touch(conn, tid)
    return conversation_id, tid


def finish_turn(
    conn: sqlite3.Connection,
    turn_id: int,
    answer: Answer,
    *,
    mail_exists: Callable[[int], bool],
    process: Mapping[str, object] | None = None,
    main_calls: int = 0,
    llm_calls: int = 0,
    research_count: int = 0,
    tokens: TokenUsage | None = None,
) -> bool:
    """running인 턴만 완성한다. 중지·삭제·소실 시 False이며 source_gone은 실패로 바꾼다.

    process에는 단계·조건·빠진 단위와 이유만 전달한다. 메일 원문이나 예외 문구를 넣지 않는다.
    """
    with savepoint(conn, "qa_finish"):
        row = conn.execute("SELECT status FROM qa_turn WHERE id=?", (turn_id,)).fetchone()
        if row is None or row[0] != "running":
            return False
        mail_ids = set(answer.mail_ids)
        for citation in answer.citations:
            if citation.mail_id is not None:
                mail_ids.add(citation.mail_id)
            mail_ids.update(citation.mail_ids)
        if not all(map(mail_exists, mail_ids)):
            fail_turn(conn, turn_id, "source_gone")
            return False
        conn.execute(
            "UPDATE qa_turn SET status='done',outcome=?,answer_md=?,not_found=?,removed_count=?,notices=?,"
            "process=?,error=NULL,finished_at=?,main_calls=?,llm_calls=?,research_count=?,"
            "input_tokens=?,cached_input_tokens=?,output_tokens=?,answer_units=?"
            " WHERE id=? AND status='running'",
            (
                answer.outcome,
                answer.answer_md,
                _json(answer.not_found),
                answer.removed_count,
                _json(answer.notices),
                _json(process or {}),
                now_utc(),
                main_calls,
                llm_calls,
                research_count,
                *_token_values(tokens),
                _json(answer.answer_units),
                turn_id,
            ),
        )
        for citation in answer.citations:
            cur = conn.execute(
                "INSERT INTO qa_citation(turn_id,number,kind,mail_id,query) VALUES(?,?,?,?,?)",
                (
                    turn_id,
                    citation.number,
                    citation.kind,
                    citation.mail_id,
                    _json(citation.query) if citation.kind == "query" else None,
                ),
            )
            cid = int(cur.lastrowid or 0)
            for excerpt in citation.excerpts:
                conn.execute(
                    "INSERT INTO qa_citation_excerpt VALUES(?,?,?,?,?,?,?,?)",
                    (
                        cid,
                        excerpt.seq,
                        excerpt.text,
                        excerpt.fallback,
                        excerpt.owner_kind,
                        excerpt.part,
                        excerpt.attachment_id,
                        excerpt.blob_hash,
                    ),
                )
            conn.executemany(
                "INSERT INTO qa_citation_mail VALUES(?,?,?)",
                [(cid, seq, mid) for seq, mid in enumerate(citation.mail_ids)],
            )
        conn.executemany(
            "INSERT OR IGNORE INTO qa_turn_mail VALUES(?,?)", [(turn_id, mid) for mid in mail_ids]
        )
        _touch(conn, turn_id)
    return True


def _failure_json(failure: Mapping[str, Any] | None) -> str | None:
    if failure is None:
        return None
    if failure.get("code") not in FAILURE_CODES:
        raise ValueError("invalid_failure_code")
    return json.dumps(dict(failure), ensure_ascii=False)


def save_failure(conn: sqlite3.Connection, turn_id: int, failure: Mapping[str, Any]) -> None:
    conn.execute("UPDATE qa_turn SET failure=? WHERE id=?", (_failure_json(failure), turn_id))


def fail_turn(
    conn: sqlite3.Connection,
    turn_id: int,
    error: str,
    *,
    tokens: TokenUsage | None = None,
    failure: Mapping[str, Any] | None = None,
) -> bool:
    """실패 코드는 허용 목록만 받는다. 이미 끝난 턴의 상태를 덮어쓰지 않는다.

    tokens를 주면 그때까지의 토큰 누적을 함께 저장하고, 없으면 저장된 값을 그대로 둔다.
    failure는 실패 원인 객체(`failure.py`)이며 코드도 허용 목록만 받는다.
    """
    if error not in ERROR_CODES:
        raise ValueError("invalid_error_code")
    encoded = _failure_json(failure)
    with savepoint(conn, "qa_fail"):
        cur = conn.execute(
            "UPDATE qa_turn SET status='failed',error=?,finished_at=?,failure=?"
            " WHERE id=? AND status='running'",
            (error, now_utc(), encoded, turn_id),
        )
        if cur.rowcount and tokens is not None:
            save_tokens(conn, turn_id, tokens)
        if cur.rowcount:
            _touch(conn, turn_id)
    return cur.rowcount > 0


def stop_turn(conn: sqlite3.Connection, turn_id: int, *, tokens: TokenUsage | None = None) -> bool:
    """중지 상태를 즉시 저장해 늦게 온 finish_turn을 차단한다. tokens는 그때까지의 누적이다."""
    with savepoint(conn, "qa_stop"):
        cur = conn.execute(
            "UPDATE qa_turn SET status='stopped',finished_at=? WHERE id=? AND status='running'",
            (now_utc(), turn_id),
        )
        if cur.rowcount and tokens is not None:
            save_tokens(conn, turn_id, tokens)
        if cur.rowcount:
            _touch(conn, turn_id)
    return cur.rowcount > 0


def save_tokens(conn: sqlite3.Connection, turn_id: int, tokens: TokenUsage) -> bool:
    """끝난 턴의 토큰 누적을 고친다.

    중지·시간 초과 뒤에 끝난 호출까지 맞추려고 실행 스레드가 끝날 때 부른다.
    """
    cur = conn.execute(
        "UPDATE qa_turn SET input_tokens=?,cached_input_tokens=?,output_tokens=?"
        " WHERE id=? AND status IN ('done','failed','stopped')",
        (*_token_values(tokens), turn_id),
    )
    return cur.rowcount > 0


def save_context(conn: sqlite3.Connection, turn_id: int, ctx: MainContext) -> bool:
    """턴에 마지막 메인 호출의 측정값을 저장한다."""
    result = conn.execute(
        "UPDATE qa_turn SET context_tokens=?,context_limit=? WHERE id=?", (ctx.tokens, ctx.limit, turn_id)
    )
    return result.rowcount > 0


def load_measurement(conn: sqlite3.Connection, conversation_id: int) -> Measurement | None:
    row = conn.execute("SELECT * FROM qa_context WHERE conversation_id=?", (conversation_id,)).fetchone()
    if row is None:
        return None
    return Measurement(
        MainContext(row["tokens"], row["input_limit"], row["sent_chars"]),
        row["message_chars"],
        row["model"],
        bool(row["valid"]),
        row["overhead_chars"],
    )


def save_measurement(conn: sqlite3.Connection, conversation_id: int, value: Measurement) -> None:
    conn.execute(
        "INSERT INTO qa_context VALUES(?,?,?,?,?,?,1,?) ON CONFLICT(conversation_id) DO UPDATE SET "
        "model=excluded.model,tokens=excluded.tokens,input_limit=excluded.input_limit,"
        "sent_chars=excluded.sent_chars,message_chars=excluded.message_chars,valid=1,"
        "overhead_chars=excluded.overhead_chars",
        (
            conversation_id,
            value.model,
            value.context.tokens,
            value.context.limit,
            value.context.sent_chars,
            value.message_chars,
            value.overhead_chars,
        ),
    )


def record_compaction(
    conn: sqlite3.Connection, conversation_id: int, turn_id: int | None, value: Compaction
) -> None:
    stamp = now_utc()
    conn.execute(
        "INSERT INTO qa_compaction"
        "(conversation_id,turn_id,trigger,instructions,summary,before,after,created_at,method,reason,truncated)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            conversation_id,
            turn_id,
            value.trigger,
            value.instructions,
            value.summary,
            value.before,
            value.after,
            stamp,
            value.method,
            value.reason,
            int(value.truncated),
        ),
    )
    conn.execute("UPDATE qa_context SET valid=0 WHERE conversation_id=?", (conversation_id,))
    conn.execute("UPDATE qa_conversation SET updated_at=? WHERE id=?", (stamp, conversation_id))


def compactions(conn: sqlite3.Connection, conversation_id: int) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM qa_compaction WHERE conversation_id=? ORDER BY id", (conversation_id,)
        )
    ]


def retry_turn(conn: sqlite3.Connection, turn_id: int) -> bool:
    """실패·중지된 마지막 턴을 같은 번호로 되돌린다. 완료 턴은 다시 쓰지 않는다."""
    with savepoint(conn, "qa_retry"):
        cur = conn.execute(
            "UPDATE qa_turn SET status='running',outcome=NULL,answer_md=NULL,not_found='[]',removed_count=0,"
            "notices='[]',process='{}',error=NULL,started_at=?,finished_at=NULL,main_calls=0,llm_calls=0,research_count=0,"
            "input_tokens=0,cached_input_tokens=0,output_tokens=0,context_tokens=NULL,context_limit=NULL,"
            "answer_units='[]'"
            " WHERE id=? AND status IN ('failed','stopped') AND seq=(SELECT MAX(t.seq) FROM qa_turn t"
            " WHERE t.conversation_id=qa_turn.conversation_id)",
            (now_utc(), turn_id),
        )
        if not cur.rowcount:
            return False
        conn.execute("DELETE FROM qa_citation WHERE turn_id=?", (turn_id,))
        conn.execute("DELETE FROM qa_turn_mail WHERE turn_id=?", (turn_id,))
        conn.execute("DELETE FROM qa_compaction WHERE turn_id=?", (turn_id,))
        Transcript().drop_turn(conn, turn_id)
        conn.execute(
            "UPDATE qa_context SET valid=0"
            " WHERE conversation_id=(SELECT conversation_id FROM qa_turn WHERE id=?)",
            (turn_id,),
        )
        _touch(conn, turn_id)
    return True


def fail_interrupted(conn: sqlite3.Connection, last_ok: Mapping[int, str | None] | None = None) -> int:
    """서버 시작 시 남아 있는 running 턴을 interrupted로 바꾸고 개수를 반환한다.

    last_ok는 턴별로 상세 기록에서 찾은 마지막으로 끝난 호출이다(실패 원인에 남긴다).
    """
    with savepoint(conn, "qa_interrupted"):
        rows = conn.execute("SELECT id FROM qa_turn WHERE status='running'").fetchall()
        for row in rows:
            turn = get_turn(conn, row[0])
            process = turn["process"] if turn else {}
            failure = dict(
                code="turn.interrupted",
                error="interrupted",
                stage=None,
                span=None,
                last_ok_span=(last_ok or {}).get(row[0]),
                cause="서버 다시 시작",
                exception="-",
                causes="-",
                http_status=None,
                at="-",
            )
            save_process(conn, row[0], EventBuffer.interrupted(process, failure))
            fail_turn(conn, row[0], "interrupted", failure=failure)
    return len(rows)


def running_turn_ids(conn: sqlite3.Connection) -> list[int]:
    return [row[0] for row in conn.execute("SELECT id FROM qa_turn WHERE status='running'")]


def get_turn(conn: sqlite3.Connection, turn_id: int) -> dict[str, Any] | None:
    """턴과 출처·근거 문장·조회 메일 번호를 읽는다. 메일 카드 보강은 조립 계층이 맡는다."""
    row = conn.execute("SELECT * FROM qa_turn WHERE id=?", (turn_id,)).fetchone()
    if row is None:
        return None
    result = dict(row)
    for key in ("not_found", "notices", "process", "answer_units"):
        result[key] = json.loads(result[key])
    result["failure"] = json.loads(result["failure"]) if result.get("failure") else None
    # 합친 조각의 위치는 커서 잘라 내기 전용이라 턴 읽기에는 내보내지 않는다(event_parts로 따로 읽음).
    result["process"].pop("event_parts", None)
    upgrade_explore_trace(result["process"])
    result["tokens"] = TokenUsage(
        result.pop("input_tokens"), result.pop("cached_input_tokens"), result.pop("output_tokens")
    ).as_dict()
    tokens, limit = result.pop("context_tokens"), result.pop("context_limit")
    result["context"] = (
        {"tokens": tokens, "limit": limit} if tokens is not None and limit is not None else None
    )
    citations = []
    for row in conn.execute("SELECT * FROM qa_citation WHERE turn_id=? ORDER BY number", (turn_id,)):
        citation = dict(row)
        citation["query"] = json.loads(citation["query"]) if citation["query"] else None
        citation["excerpts"] = [
            dict(r)
            for r in conn.execute(
                "SELECT seq,text,fallback,owner_kind,part,attachment_id,blob_hash FROM qa_citation_excerpt"
                " WHERE citation_id=? ORDER BY seq",
                (row["id"],),
            )
        ]
        citation["mail_ids"] = [
            r[0]
            for r in conn.execute(
                "SELECT mail_id FROM qa_citation_mail WHERE citation_id=? ORDER BY seq", (row["id"],)
            )
        ]
        citations.append(citation)
    result["citations"] = citations
    return result


def get_conversation(conn: sqlite3.Connection, conversation_id: int) -> dict[str, Any] | None:
    """대화와 순서대로 정렬한 전체 턴을 반환한다. 없는 번호는 None이다."""
    row = conn.execute("SELECT * FROM qa_conversation WHERE id=?", (conversation_id,)).fetchone()
    if row is None:
        return None
    result = dict(row)
    result["compactions"] = compactions(conn, conversation_id)
    result["turns"] = [
        get_turn(conn, r[0])
        for r in conn.execute(
            "SELECT id FROM qa_turn WHERE conversation_id=? ORDER BY seq", (conversation_id,)
        )
    ]
    return result


def list_conversations(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """최근 변경된 대화부터 제목·시각·실행 중 여부만 반환한다."""
    rows = conn.execute(
        "SELECT c.id,c.title,c.created_at,c.updated_at,EXISTS(SELECT 1 FROM qa_turn t"
        " WHERE t.conversation_id=c.id AND t.status='running') AS running"
        " FROM qa_conversation c ORDER BY c.updated_at DESC,c.id DESC"
    )
    return [{**dict(row), "running": bool(row["running"])} for row in rows]


def delete_conversation(conn: sqlite3.Connection, conversation_id: int) -> list[int]:
    """연쇄 삭제한 턴 번호를 반환한다. 호출자가 이 번호들의 상세 기록 파일을 지운다."""
    with savepoint(conn, "qa_delete"):
        ids = [
            int(r[0])
            for r in conn.execute(
                "SELECT id FROM qa_turn WHERE conversation_id=? ORDER BY seq", (conversation_id,)
            )
        ]
        conn.execute("DELETE FROM qa_conversation WHERE id=?", (conversation_id,))
    return ids


def event_parts(conn: sqlite3.Connection, turn_id: int) -> dict[str, Any]:
    """저장된 턴의 합친 조각 위치(없으면 빈 사전)."""
    sql = "SELECT json_extract(process,'$.event_parts') FROM qa_turn WHERE id=?"
    row = conn.execute(sql, (turn_id,)).fetchone()
    return json.loads(row[0]) if row and row[0] else {}


def last_done_turn(
    conn: sqlite3.Connection, conversation_id: int, *, before_seq: int
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id,process,answer_md FROM qa_turn"
        " WHERE conversation_id=? AND seq<? AND status='done' ORDER BY seq DESC LIMIT 1",
        (conversation_id, before_seq),
    ).fetchone()
    if row is None:
        return None
    return dict(id=row["id"], process=json.loads(row["process"]), answer_md=row["answer_md"])


def previous_turns(
    conn: sqlite3.Connection, conversation_id: int, *, before_seq: int
) -> list[dict[str, Any]]:
    """문맥용 완료 턴을 before_seq 직전까지 시간 순서로 읽는다."""
    ids = conn.execute(
        "SELECT id FROM qa_turn WHERE conversation_id=? AND seq<? AND status='done' ORDER BY seq",
        (conversation_id, before_seq),
    )
    turns = []
    for row in ids:
        if (turn := get_turn(conn, row[0])) is not None:
            turn["mail_ids"] = [
                r[0] for r in conn.execute("SELECT mail_id FROM qa_turn_mail WHERE turn_id=?", (row[0],))
            ]
            turns.append(turn)
    return turns


def _numeric(value: object) -> bool:
    if value is None or isinstance(value, (int, bool)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _numeric(v) for k, v in value.items())
    return isinstance(value, list) and all(_numeric(v) for v in value)


def save_eval(conn: sqlite3.Connection, result: Mapping[str, object]) -> int:
    """집계 숫자·by_type·details를 저장한다. 문항 식별자는 숫자, 성공 여부는 bool로 준다.

    settings는 모델·연결·한도 설정만, started_at·finished_at은 ISO 시각만 전달한다.
    질문·답·메일 원문·예외를 details나 by_type 값에 넣으면 거부한다.
    """
    metrics = (
        "questions",
        "citation_accuracy",
        "unknown_rate",
        "answer_accuracy",
        "unknown_accuracy",
        "avg_seconds",
        "avg_calls",
        "judged_accuracy",
        "judge_failed",
    )
    if not _numeric(dict((key, result.get(key)) for key in metrics)) or not all(
        _numeric(result.get(key, {} if key == "by_type" else [])) for key in ("by_type", "details")
    ):
        raise ValueError("invalid_eval")
    cur = conn.execute(
        "INSERT INTO qa_eval_run(started_at,finished_at,settings,questions,citation_accuracy,unknown_rate,"
        "answer_accuracy,unknown_accuracy,avg_seconds,avg_calls,judged_accuracy,judge_failed,by_type,details)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            result.get("started_at", now_utc()),
            result.get("finished_at", now_utc()),
            _json(result.get("settings", {})),
            *(result.get(k, 0 if k in {"questions", "judge_failed"} else None) for k in metrics),
            _json(result.get("by_type", {})),
            _json(result.get("details", [])),
        ),
    )
    return int(cur.lastrowid or 0)


def get_eval(conn: sqlite3.Connection, run_id: int | None = None) -> dict[str, Any] | None:
    """지정한 번호의 평가 결과를 반환한다. 번호를 생략하면 최신 결과를 읽는다."""
    row = (
        conn.execute("SELECT * FROM qa_eval_run WHERE id=?", (run_id,)).fetchone()
        if run_id is not None
        else conn.execute("SELECT * FROM qa_eval_run ORDER BY id DESC LIMIT 1").fetchone()
    )
    if row is None:
        return None
    result = dict(row)
    for key in ("settings", "by_type", "details"):
        result[key] = json.loads(result[key])
    return result


def save_process(conn: sqlite3.Connection, turn_id: int, process: Mapping[str, object]) -> None:
    conn.execute("UPDATE qa_turn SET process=? WHERE id=?", (_json(process), turn_id))


def save_notices(conn: sqlite3.Connection, turn_id: int, notices: Sequence[str]) -> None:
    conn.execute("UPDATE qa_turn SET notices=? WHERE id=?", (_json(notices), turn_id))


def rename_conversation(conn: sqlite3.Connection, conversation_id: int, title: str) -> bool:
    title = title.strip()
    if not 1 <= len(title) <= 100:
        raise ValueError("invalid_title")
    return (
        conn.execute("UPDATE qa_conversation SET title=? WHERE id=?", (title, conversation_id)).rowcount > 0
    )


def save_observed_sources(
    conn: sqlite3.Connection, turn_id: int, mail_ids: Iterable[int], *, mail_exists: Callable[[int], bool]
) -> bool:
    """Link every ledger source in the same transaction as the terminal process."""
    if conn.execute("SELECT 1 FROM qa_turn WHERE id=?", (turn_id,)).fetchone() is None:
        return True
    ids = tuple(mail_ids)
    conn.executemany("INSERT OR IGNORE INTO qa_turn_mail VALUES(?,?)", [(turn_id, mid) for mid in ids])
    return all(map(mail_exists, ids))


def invalidate_source(conn: sqlite3.Connection, turn_id: int) -> None:
    """A purge racing any terminal write overrides stopped/failed as well as done."""
    conn.execute(
        "UPDATE qa_turn SET status='failed',error='source_gone',outcome=NULL,answer_md=NULL,"
        "not_found='[]',notices='[]',answer_units='[]',removed_count=0,finished_at=? WHERE id=?",
        (now_utc(), turn_id),
    )
    conn.execute("DELETE FROM qa_citation WHERE turn_id=?", (turn_id,))
    Transcript().drop_turn(conn, turn_id)
