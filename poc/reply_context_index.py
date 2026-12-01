"""사본 전용 회신 문맥 실험. 제품 색인 규칙은 실행이 끝나면 원래대로 돌아간다.

uv run python poc/reply_context_index.py --data-dir <사본> --json <지표.json>
--qa-file은 여러 번 지정한다. 생략하면 저장소의 활성 검색 평가 문항을 쓴다.
사본의 검색 색인은 실험 벡터로 교체된다. 다음 비교에는 새 사본을 사용한다.
모델은 로컬 캐시에서만 읽고, LLM·외부 API·.env는 사용하지 않는다.
실패 때도 원문이나 예외 문구를 출력하지 않으며 error=1과 종료 코드 1을 낸다.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mailmgr.app.assembly import EVAL_DB_FILE, open_chat_store, open_eval_store, pin_embedding
from mailmgr.app.config import Settings
from mailmgr.core.embedding import LocalEmbedding
from mailmgr.core.jobs import GpuLease, JobRunner, JobState, RunLock
from mailmgr.core.markdown.text import plain_text
from mailmgr.core.store import Store
from mailmgr.core.store.db import DB_FILE
from mailmgr.features.qa.evaluation import load_qa_file
from mailmgr.features.qa.schema import CHAT_DB_FILE
from mailmgr.features.qa.store import move_from_mail_db
from mailmgr.features.search import service as indexing
from mailmgr.features.search.evaluation import run_evaluation
from mailmgr.features.search.query import SearchService
from mailmgr.features.triage.service import current_state


def require_copy(data_dir: Path) -> Path:
    """환경 변수로 바꾼 기본 경로와 통상 기본 경로, 같은 DB의 별칭을 거절한다."""
    directory = data_dir.resolve()
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    for default in (Settings().data_dir.resolve(), (base / "MailManager").resolve()):
        db, default_db = directory / "mail.db", default / "mail.db"
        if directory == default or (db.exists() and default_db.exists() and db.samefile(default_db)):
            raise ValueError("사본 데이터 폴더가 필요합니다")
    if not (directory / "mail.db").is_file():
        raise ValueError("기존 사본 저장소가 필요합니다")
    return directory


def _parent_text(conn: sqlite3.Connection, mid: int) -> str:
    row = conn.execute(
        "SELECT mi.summary,b.new_body_md,b.signature_md FROM thread_member tm"
        " JOIN mail_status s ON s.mail_id=tm.parent_mail_id AND s.state='indexed'"
        " LEFT JOIN mail_body b ON b.mail_id=tm.parent_mail_id"
        " LEFT JOIN mail_interpretation mi ON mi.mail_id=tm.parent_mail_id AND mi.status='done'"
        " WHERE tm.mail_id=?",
        (mid,),
    ).fetchone()
    if row is None:
        return ""
    summary = " ".join((row["summary"] or "").split())
    if summary:
        return summary
    body = indexing.without_signature(row["new_body_md"] or "", row["signature_md"] or "")
    return " ".join(plain_text(body).split())[:100]


@contextmanager
def reply_context() -> Iterator[None]:
    """메일 조각만 바꾼다. 본문·키워드·조각 위치·짧은 회신 판정은 원래 함수가 만든다."""
    original = indexing._mail_source
    original_context = indexing.context_lines

    def mail_source(conn: sqlite3.Connection, mid: int, *args: Any, **kwargs: Any) -> Any:
        parent = _parent_text(conn, mid)
        if not parent:
            return original(conn, mid, *args, **kwargs)

        def context(title: str, summary: str, relations: Any, count: Any) -> tuple[str, str]:
            # 기존 300토큰 머리말 예산과 관계 문장 절삭 규칙도 그대로 쓴다.
            return original_context(title, f"앞 메일: {parent}\n{summary}", relations, count)

        # 단일 프로세스의 동기 색인/평가 안에서만 유효하다. 예외 때도 두 함수가 복원된다.
        with patch.object(indexing, "context_lines", context):
            return original(conn, mid, *args, **kwargs)

    with patch.object(indexing, "_mail_source", mail_source):
        yield


def _numbers(result: dict[str, Any]) -> dict[str, Any]:
    numbers = {
        key: result[key]
        for key in (
            "count",
            "recall_at_10",
            "mrr",
            "all_recall_at_10",
            "coverage_at_10",
            "by_type",
            "multi",
            "cross_thread",
            "timings",
        )
    }
    numbers["per_question"] = {
        qid: {
            key: int(value) if isinstance(value, bool) else value
            for key, value in row.items()
            if isinstance(value, (int, float))
        }
        for qid, row in result["per_question"].items()
    }
    return numbers


def measure(data_dir: Path, qa_files: Sequence[Path]) -> dict[str, Any]:
    directory = require_copy(data_dir)
    # Hugging Face는 캐시만 사용한다. 누락되면 다운로드 대신 실패한다.
    offline = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1"}
    with ExitStack() as cleanup:
        cleanup.enter_context(patch.dict(os.environ, offline))
        cleanup.enter_context(RunLock(directory))
        store = Store(directory)
        cleanup.callback(store.close)
        chat = open_chat_store(directory)
        cleanup.callback(chat.close)
        evaluation = open_eval_store(directory)
        cleanup.callback(evaluation.close)
        move_from_mail_db(chat, evaluation, store)
        questions = None
        if qa_files:
            questions = [
                (q.id, q.type, q.turns[0].question, q.turns[0].answer_mail_ids)
                for path in qa_files
                for q in load_qa_file(path, store.writer)
                if q.type != "followup"
            ]
            if not questions or len({q[0] for q in questions}) != len(questions):
                raise ValueError("평가 문항 번호를 확인하세요")
        elif not evaluation.writer.execute("SELECT 1 FROM search_eval_question WHERE enabled=1").fetchone():
            raise ValueError("평가 문항이 필요합니다")
        embedding = LocalEmbedding()
        cleanup.callback(embedding.unload)
        model = store.writer.execute("SELECT value FROM setting WHERE key='embedding.model'").fetchone()
        if model is not None:
            model_name = json.loads(model[0])
            if not isinstance(model_name, str) or not model_name:
                raise ValueError("임베딩 모델 설정을 확인하세요")
            embedding.configure(model_name)
        # 모델·토크나이저가 없을 때는 기존 색인을 비우기 전에 중지한다.
        embedding.encode_query("준비")
        lease = GpuLease({"embedding": embedding.unload})
        job = indexing.IndexJob(embedding, current_state, pin_embedding, lease)
        runner = JobRunner(store, {indexing.INDEX: job})
        cleanup.enter_context(reply_context())
        with store.batch() as conn:
            indexing.clear_index(conn)
        jid = runner.submit(indexing.INDEX)
        if runner.run(jid) != JobState.DONE:
            raise RuntimeError("색인을 완료하지 못했습니다")
        if store.writer.execute(
            "SELECT count(*) FROM job_failure WHERE job_id=? AND resolved=0", (jid,)
        ).fetchone()[0]:
            raise RuntimeError("색인 실패 항목이 있습니다")
        result = run_evaluation(
            store.writer, SearchService(embedding), eval_conn=evaluation.writer,
            questions=questions, rewrite=False, rerank=False
        )
        numbers = _numbers(result)
        numbers["indexed_mails"] = store.writer.execute(
            "SELECT count(*) FROM index_source WHERE owner_kind='mail'"
        ).fetchone()[0]
        numbers["chunks"] = store.writer.execute("SELECT count(*) FROM index_chunk").fetchone()[0]
        return numbers


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--qa-file", action="append", default=[], type=Path)
    parser.add_argument("--json", required=True, type=Path)
    args = parser.parse_args()
    # 라이브러리 진행 출력·로그·예외에 본문이 섞여도 터미널에는 내보내지 않는다.
    previous = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        for db_file in (DB_FILE, CHAT_DB_FILE, EVAL_DB_FILE):
            db = args.data_dir.resolve() / db_file
            if args.json.resolve() == db or (args.json.exists() and db.exists() and args.json.samefile(db)):
                raise ValueError("출력 경로를 확인하세요")
        with (
            Path(os.devnull).open("w", encoding="utf-8") as quiet,
            redirect_stdout(quiet),
            redirect_stderr(quiet),
        ):
            numbers = measure(args.data_dir, args.qa_file)
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(numbers, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        print('{"error": 1}')
        return 1
    finally:
        logging.disable(previous)
    print(json.dumps(numbers, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
