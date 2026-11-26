"""외부 API 동시 해석(첨부 설계 "외부 API 동시 해석").

해석 단계가 모두 로컬 Ollama가 아니면 같은 차례의 항목 여러 개를 동시에 해석한다. 로컬이면 한 항목씩이다.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from mailmgr.app.assembly import open_store
from mailmgr.core.config import default_config_store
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
from mailmgr.features.interpretation.recent import RECENT, RecentJob
from mailmgr.features.interpretation.service import (
    DESCRIPTION_STAGE,
    IMAGE_SUMMARY_STAGE,
    MAIL_STAGE,
    VISION_STAGE,
)
from mailmgr.features.interpretation.thread_cards import DETAIL_STAGE, THREAD_STAGE

from .test_recent import Clock, add_mail

STAGES = (VISION_STAGE, IMAGE_SUMMARY_STAGE, DESCRIPTION_STAGE, THREAD_STAGE, DETAIL_STAGE, MAIL_STAGE)


class SlowModels:
    """응답마다 잠깐 걸리는 가짜 모델. 동시에 진행 중인 호출 수의 최댓값을 잰다."""

    def __init__(self, delay: Any = None) -> None:
        self.delay = delay or (lambda stage, mid: 0.15)
        self.calls: list[tuple[str, int]] = []
        self.active = 0
        self.peak = 0
        self.guard = threading.Lock()

    def __call__(self, ep: Any, st: Any, key: Any) -> GenericFakeChatModel:
        owner = self

        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                with owner.guard:
                    owner.active += 1
                    owner.peak = max(owner.peak, owner.active)
                try:
                    if st.stage == DESCRIPTION_STAGE:
                        mid = int(input[-1].content.split("\n")[1])
                        reply = "첨부 설명"
                    else:
                        value = json.loads(input[-1].content)
                        mid = int(value["title"])
                        relations = [{"id": ref["id"], "relation": "관련 자료"} for ref in value["files"]]
                        reply = json.dumps({"summary": "요약", "relations": relations})
                    time.sleep(owner.delay(st.stage, mid))
                    with owner.guard:
                        owner.calls.append((st.stage, mid))
                    return AIMessage(reply)
                finally:
                    with owner.guard:
                        owner.active -= 1

        return Model(messages=iter([]))


def use_endpoint(name: str) -> None:
    config = default_config_store()
    if name != "ollama":
        save_endpoint(
            config, Endpoint(name, EndpointKind.OPENAI, "http://127.0.0.1:9/v1", frozenset(DataClass))
        )
    for stage in STAGES:
        save_stage(config, replace(load_stage(config, stage), endpoint=name, model="fake"))


def run(
    tmp_path: Path, endpoint: str, parallel: int, mails: int = 8, fake: SlowModels | None = None
) -> SlowModels:
    use_endpoint(endpoint)
    store = open_store(tmp_path)
    try:
        for mid in range(1, mails + 1):
            add_mail(store, mid, f"2026-11-{mid:02d}", file=True)
        fake = fake or SlowModels()
        gw = LlmGateway(MemoryCredentialStore(), store.data_dir / "logs", fake)
        job = RecentJob(
            store.blobs,
            store.data_dir / "okf",
            lambda *_: "indexed",
            gw,
            clock=Clock(),
            batch_size=1,
            parallel=lambda: parallel,
        )
        runner = JobRunner(store, {RECENT: job})
        job_thread = threading.current_thread()

        def stop_requested() -> bool:
            # 실제 멈춤 확인은 작업 스레드의 DB 연결을 쓴다. 다른 스레드에서 부르면 SQLite가 거부한다
            # (2026-11-26 e2e: 동시 처리 스레드가 불러 모든 항목이 모델 호출 없이 실패로 기록됐다).
            assert threading.current_thread() is job_thread, "멈춤 확인을 작업 스레드 밖에서 불렀다"
            return False

        assert runner.run(runner.submit(RECENT), stop_requested=stop_requested) == JobState.DONE
        done = store.writer.execute(
            "SELECT COUNT(*) FROM mail_interpretation WHERE status='done'"
        ).fetchone()[0]
        files = store.writer.execute(
            "SELECT COUNT(*) FROM attachment_interpretation WHERE status='done'"
        ).fetchone()[0]
        assert (done, files) == (mails, mails)
        return fake
    finally:
        store.close()


def test_external_endpoint_interprets_items_concurrently(tmp_path: Path) -> None:
    fake = run(tmp_path, "company", parallel=4)
    assert fake.peak == 4, fake.peak
    # 메일마다 한 번씩, 첨부 설명이 그 메일 해석보다 먼저다.
    assert sorted(fake.calls) == sorted(
        [(DESCRIPTION_STAGE, m) for m in range(1, 9)] + [(MAIL_STAGE, m) for m in range(1, 9)]
    )
    for mid in range(1, 9):
        assert fake.calls.index((DESCRIPTION_STAGE, mid)) < fake.calls.index((MAIL_STAGE, mid))


def test_slow_call_does_not_hold_other_lanes(tmp_path: Path) -> None:
    # 가장 최근 메일(8)의 첨부 설명은 다른 호출 14개가 모두 끝날 때까지(최대 20초) 붙잡힌다. 다른 칸이 그동안
    # 다음 항목을 채우면 곧 풀리고, 모은 호출이 모두 끝나기를 기다리는 구조면 20초 뒤 4번째로 끝난다
    # (2026-11-26 e2e: 칸 9개 중 평균 2개만 일했다). 시간 대신 완료 수로 판정해 부하에 흔들리지 않는다.
    others = 14

    def delay(stage: str, mid: int) -> float:
        if (stage, mid) != (DESCRIPTION_STAGE, 8):
            return 0.05
        deadline = time.monotonic() + 20
        while len(fake.calls) < others and time.monotonic() < deadline:
            time.sleep(0.01)
        return 0.0

    fake = SlowModels(delay)
    run(tmp_path, "company", parallel=4, fake=fake)
    assert fake.peak <= 4, fake.peak
    assert fake.calls.index((DESCRIPTION_STAGE, 8)) == others, fake.calls
    assert fake.calls.index((DESCRIPTION_STAGE, 8)) < fake.calls.index((MAIL_STAGE, 8))


def test_finished_threads_free_lanes_while_the_newest_is_slow(tmp_path: Path) -> None:
    # 맨 앞(가장 최근) 메일의 첨부 설명이 붙잡혀 있어도 뒤 스레드가 끝나는 대로 다음 스레드가 들어와 칸을
    # 채운다. 처음 규칙(대상 메일 합계가 동시 처리 수의 두 배까지, 맨 앞부터 끝난 스레드만 뺌)은 뒤 7통의
    # 호출 14번 뒤 칸이 모두 놀았다(2026-11-26 v1.2 e2e: 칸 16개 중 4~6개만 일했다).
    others = 40

    def delay(stage: str, mid: int) -> float:
        if (stage, mid) != (DESCRIPTION_STAGE, 30):
            return 0.02
        deadline = time.monotonic() + 20
        while len(fake.calls) < others and time.monotonic() < deadline:
            time.sleep(0.01)
        return 0.0

    fake = SlowModels(delay)
    run(tmp_path, "company", parallel=4, mails=30, fake=fake)
    assert fake.peak <= 4, fake.peak
    assert fake.calls.index((DESCRIPTION_STAGE, 30)) >= others, fake.calls.index((DESCRIPTION_STAGE, 30))


@pytest.mark.parametrize(("endpoint", "parallel"), [("ollama", 4), ("company", 1)])
def test_local_endpoint_or_one_lane_stays_serial(tmp_path: Path, endpoint: str, parallel: int) -> None:
    fake = run(tmp_path, endpoint, parallel=parallel, mails=3)
    assert fake.peak == 1
    assert len(fake.calls) == 6


def test_stop_during_concurrent_calls_pauses_and_resume_finishes(tmp_path: Path) -> None:
    use_endpoint("company")
    store = open_store(tmp_path)
    try:
        for mid in range(1, 7):
            add_mail(store, mid, f"2026-11-{mid:02d}", file=True)
        fake = SlowModels()
        gw = LlmGateway(MemoryCredentialStore(), store.data_dir / "logs", fake)
        job = RecentJob(
            store.blobs,
            store.data_dir / "okf",
            lambda *_: "indexed",
            gw,
            clock=Clock(),
            batch_size=1,
            parallel=lambda: 4,
        )
        runner = JobRunner(store, {RECENT: job})
        jid = runner.submit(RECENT)
        assert runner.run(jid, stop_requested=lambda: len(fake.calls) >= 3) == JobState.PAUSED
        assert runner.run(jid) == JobState.DONE
        done = store.writer.execute(
            "SELECT COUNT(*) FROM mail_interpretation WHERE status='done'"
        ).fetchone()[0]
        failed = store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0]
        assert (done, failed) == (6, 0)
    finally:
        store.close()
