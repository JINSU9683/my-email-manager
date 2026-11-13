"""정기 빌드의 수집 단계 조립. 동기화는 JobRunner 트랜잭션 밖에서 하위 작업을 실행한다."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any

from mailmgr.app.config import Settings
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.outlook import outlook_running
from mailmgr.core.store import Store, now_utc
from mailmgr.features.ingestion.adapters.outlook_com import connect_outlook
from mailmgr.features.ingestion.com_job import (
    COM_CAPTURE,
    HOURLY_FETCH_LIMIT,
    NIGHTLY_FETCH_LIMIT,
    sync_outlook,
)
from mailmgr.features.ingestion.pst_job import PST_CAPTURE

RUN_KINDS = frozenset({"hourly", "nightly", "sync"})
OUTLOOK_SYNC = "app.outlook_sync"
PENDING_PST = "app.pending_pst"

# 수집 단계는 한 단계 안에서 COM·대체 PST 작업을 여럿 만들 수 있다.
BUILD_JOBS = (
    "SELECT job_id FROM build_step WHERE build_id=:bid"
    " UNION SELECT j.value FROM build_step s,json_each(s.result,'$.jobs') j WHERE s.build_id=:bid"
)


def processed_count(store: Store, bid: int) -> int:
    return int(
        store.writer.execute(
            "SELECT COALESCE(SUM(progress_done),0) FROM job WHERE id IN (" + BUILD_JOBS + ")",  # noqa: S608 -- 고정 SQL
            {"bid": bid},
        ).fetchone()[0]
    )


def remaining_fetches(store: Store, step: sqlite3.Row, limit: int) -> int:
    """부하 한도는 메일함마다가 아니라 빌드 한 번 전체에 적용한다. 재시작도 체크포인트로 센다."""
    used = 0
    for row in store.writer.execute(
        "SELECT result FROM build_step WHERE build_id=? AND id!=? AND kind=? AND result IS NOT NULL",
        (step["build_id"], step["id"], OUTLOOK_SYNC),
    ):
        jobs = json.loads(row[0]).get("jobs", {})
        for key, jid in jobs.items():
            if key.startswith(f"{COM_CAPTURE}:"):
                checkpoint = store.writer.execute(
                    "SELECT cursor FROM job_checkpoint WHERE job_id=?", (jid,)
                ).fetchone()
                if checkpoint:
                    used += int(json.loads(checkpoint[0]).get("fetched", 0))
    return max(0, limit - used)


def log_run(settings: Settings, kind: str, result: str, processed: int = 0) -> None:
    directory = settings.data_dir / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "run.log").open("a", encoding="utf-8") as fp:
        fp.write(f"{now_utc()} {kind} {result} {processed}\n")


def run_capture_step(
    store: Store,
    runner: JobRunner,
    step: sqlite3.Row,
    stop_requested: Callable[[], bool],
) -> JobState:
    result = json.loads(step["result"] or "{}")
    if result.get("state") == "done":
        return JobState.DONE
    params = json.loads(step["params"])
    jobs: dict[str, int] = result.get("jobs", {})

    def save() -> None:
        with store.batch() as conn:
            conn.execute("UPDATE build_step SET result=? WHERE id=?", (json.dumps(result), step["id"]))

    def execute(kind: str, arguments: dict[str, Any]) -> JobState:
        key = f"{kind}:{arguments['source_id']}"
        jid = jobs.get(key)
        if jid is None:
            jid = runner.submit(kind, arguments)
            jobs[key] = jid
            result["jobs"] = jobs
            with store.batch() as conn:
                conn.execute(
                    "UPDATE build_step SET job_id=?,result=? WHERE id=?",
                    (jid, json.dumps(result), step["id"]),
                )
        return runner.run(jid, stop_requested=stop_requested)

    if step["kind"] == PENDING_PST:
        source = store.writer.execute(
            "SELECT status FROM source WHERE id=?", (params["source_id"],)
        ).fetchone()
        if outlook_running() or source is None or source[0] != "pending_locked":
            result.update(path="skipped", state="done")
        else:
            state = execute(PST_CAPTURE, {"source_id": params["source_id"]})
            result.update(path="pst", state=state)
        save()
        # PST가 계속 잠겨 있거나 읽기에 실패해도 Outlook 주 경로는 시도한다.
        return JobState.PAUSED if result["state"] == "paused" else JobState.DONE

    fallback = store.writer.execute("SELECT value FROM setting WHERE key='sync.fallback_pst'").fetchone()
    selected = json.loads(fallback[0]) if fallback else []
    active = {
        r[0]
        for r in store.writer.execute("SELECT id FROM source WHERE kind='pst' AND status!='unregistered'")
    }
    try:
        sync = sync_outlook(
            store,
            runner,
            source_id=params["source_id"],
            mode=params["mode"],
            allow_launch=params["allow_launch"],
            connect=connect_outlook,
            fallback_pst_sources=[sid for sid in selected if sid in active],
            execute=execute,
            fetch_limit=remaining_fetches(
                store, step, NIGHTLY_FETCH_LIMIT if params["allow_launch"] else HOURLY_FETCH_LIMIT
            ),
            stop_requested=stop_requested,
        )
    except Exception:
        result.update(path="failed", state="failed")
        save()
        return JobState.FAILED
    state = sync.state or (JobState.FAILED if sync.path == "failed" else JobState.DONE)
    result.update(path=sync.path, state=state)
    save()
    return state
