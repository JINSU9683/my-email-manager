"""외부 API 등재 판정 동시 호출(등재 설계 "외부 API 동시 판정").

등재 판정 단계가 로컬 Ollama가 아니면 다음 메일 여러 통의 모델 호출을 미리 동시에 시작한다. 저장은 지금처럼
메일 한 통씩 차례대로 한다. 로컬이면 한 통씩 부른다.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from mailmgr.app.assembly import open_store
from mailmgr.core.config import default_config_store
from mailmgr.core.events import MAIL_NORMALIZED, publish
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.llm import (
    DataClass,
    Endpoint,
    EndpointKind,
    LlmGateway,
    MemoryCredentialStore,
    load_stage,
    save_endpoint,
    save_stage,
)
from mailmgr.core.store import Store
from mailmgr.features.triage.service import LLM_STAGE, TRIAGE, TriageJob, gateway_classifier


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    store = open_store(tmp_path / "data")
    yield store
    store.close()


def add_mail(store: Store, mid: int) -> None:
    # 메일마다 다른 스레드·보낸 사람·제목: 앞 메일의 판정을 물려받거나 재사용하지 않고 늘 LLM을 부른다.
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO mail(id,subject,sender_address,created_at,sent_at) VALUES (?,?,?,'now',?)",
            (mid, f"분기 계획 검토 {mid}", f"person{mid}@example.test", f"2026-11-{mid:02d}T09:00:00Z"),
        )
        conn.execute(
            "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
            " VALUES (?,'plain',?,1)",
            (mid, "다음 분기 시험 일정과 예산 검토를 부탁드립니다. 자료는 금요일까지 보내 주세요."),
        )
        conn.execute("INSERT INTO thread(id,title) VALUES (?,?)", (mid, f"대화 {mid}"))
        conn.execute(
            "INSERT INTO thread_member(mail_id,thread_id,parent_mail_id,link_basis) VALUES (?,?,NULL,'new')",
            (mid, mid),
        )
        publish(conn, MAIL_NORMALIZED, {"mail_id": mid})


class SlowModels:
    """응답마다 잠깐 걸리는 가짜 판정 모델. 동시에 진행 중인 호출 수의 최댓값을 잰다."""

    def __init__(self, delay: float = 0.15) -> None:
        self.delay = delay
        self.active = 0
        self.peak = 0
        self.calls = 0
        self.guard = threading.Lock()

    def __call__(self, ep: Any, st: Any, key: Any) -> GenericFakeChatModel:
        owner = self

        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                with owner.guard:
                    owner.active += 1
                    owner.peak = max(owner.peak, owner.active)
                    owner.calls += 1
                try:
                    time.sleep(owner.delay)
                    return AIMessage(
                        json.dumps({"state": "indexed", "confidence": 0.9, "reason": "합성 이유"})
                    )
                finally:
                    with owner.guard:
                        owner.active -= 1

        return Model(messages=iter([]))


def run(
    store: Store, endpoint: str, parallel: int, mails: int = 8, *, wave: bool = False, batch_size: int = 20
) -> SlowModels:
    config = default_config_store()
    if endpoint != "ollama":
        save_endpoint(
            config, Endpoint(endpoint, EndpointKind.OPENAI, "http://127.0.0.1:9/v1", frozenset(DataClass))
        )
    save_stage(config, replace(load_stage(config, LLM_STAGE), endpoint=endpoint, model="fake"))
    for mid in range(1, mails + 1):
        add_mail(store, mid)
    fake = SlowModels()
    gw = LlmGateway(MemoryCredentialStore(), store.data_dir / "logs", fake)
    job = TriageJob(gateway_classifier(gw), batch_size=batch_size, config=config, parallel=lambda: parallel)
    runner = JobRunner(store, {TRIAGE: job})
    job_thread = threading.current_thread()

    def stop_requested() -> bool:
        assert threading.current_thread() is job_thread, "멈춤 확인을 작업 스레드 밖에서 불렀다"
        return False

    params = {"mail_ids": list(range(mails, 0, -1))} if wave else None
    assert runner.run(runner.submit(TRIAGE, params), stop_requested=stop_requested) == JobState.DONE
    rows = store.writer.execute(
        "SELECT mail_id,decided_by,ai_run_id FROM triage_result ORDER BY id"
    ).fetchall()
    # 저장은 사건 순서(메일 번호 순) 그대로, 메일마다 한 번, 모두 LLM 판정과 실행 기록을 갖는다.
    assert [r[0] for r in rows] == (list(range(mails, 0, -1)) if wave else list(range(1, mails + 1))), rows
    assert all(r[1] == "llm" and r[2] is not None for r in rows), rows
    return fake


@pytest.mark.parametrize(("wave", "batch_size"), [(False, 1), (True, 1)])
def test_external_endpoint_calls_ahead_concurrently(store: Store, wave: bool, batch_size: int) -> None:
    # 앱처럼 사건을 한 개씩 훑어도(batch_size=1) 앞을 미리 본다. 물결 적재는 정한 메일 순서대로 저장한다.
    fake = run(store, "company", parallel=4, wave=wave, batch_size=batch_size)
    assert fake.peak == 4, fake.peak
    assert fake.calls == 8


@pytest.mark.parametrize(("endpoint", "parallel"), [("ollama", 4), ("company", 1)])
def test_local_endpoint_or_one_lane_stays_serial(store: Store, endpoint: str, parallel: int) -> None:
    fake = run(store, endpoint, parallel=parallel, mails=3)
    assert fake.peak == 1
    assert fake.calls == 3
