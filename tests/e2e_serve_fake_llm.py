"""E2E용 자식 프로세스: 실제 서버·작업 스레드·AI 정리 단계를 띄우고 모델만 로컬 가짜로 바꾼다.

지금 AI 정리를 강제 종료·정상 종료·일시정지 뒤 이어 하는지 보는 시험(test_ai_now_resume_e2e)이 쓴다.
AI 정리와 무관한 단계는 빈 처리기로, 물결이 고를 메일은 0통으로 바꿔 끼워 바로 AI 정리 단계로 간다
(임베딩 모델을 불러오지 않는다). 모델 호출마다 (단계, 번호)를 --calls 파일에 한 줄씩 붙여 쓴다.
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--config-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--calls", type=Path, required=True)
    parser.add_argument("--delay", type=float, default=0.3)
    args = parser.parse_args()
    os.environ["MAILMGR_CONFIG_DIR"] = str(args.config_dir)

    import uvicorn
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    import mailmgr.app.build.worker as worker_module
    import mailmgr.app.server as server_module
    from mailmgr.app.config import BIND_HOST, Settings
    from mailmgr.core.config import default_config_store
    from mailmgr.core.jobs import BatchResult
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
    from mailmgr.features.interpretation.domain.window import InterpretationWindow
    from mailmgr.features.interpretation.recent import RECENT, RecentJob
    from mailmgr.features.interpretation.service import (
        DESCRIPTION_STAGE,
        IMAGE_SUMMARY_STAGE,
        MAIL_STAGE,
        VISION_STAGE,
    )
    from mailmgr.features.interpretation.thread_cards import DETAIL_STAGE, THREAD_STAGE

    stages = (VISION_STAGE, IMAGE_SUMMARY_STAGE, DESCRIPTION_STAGE, THREAD_STAGE, DETAIL_STAGE, MAIL_STAGE)

    # 사내·외부 연결로 두어 동시 처리 칸을 쓰고 GPU 자리 대기를 하지 않는다.
    config = default_config_store()
    save_endpoint(
        config, Endpoint("company", EndpointKind.OPENAI, "http://127.0.0.1:9/v1", frozenset(DataClass))
    )
    for stage in stages:
        save_stage(config, replace(load_stage(config, stage), endpoint="company", model="fake"))

    guard = threading.Lock()

    def models(ep: Any, st: Any, key: Any) -> GenericFakeChatModel:
        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *a: Any, **kw: Any) -> AIMessage:
                if st.stage == DESCRIPTION_STAGE:
                    mid = int(input[-1].content.split("\n")[1])
                    reply = "첨부 설명"
                else:
                    value = json.loads(input[-1].content)
                    mid = int(value["title"])
                    relations = [{"id": ref["id"], "relation": "관련 자료"} for ref in value["files"]]
                    reply = json.dumps({"summary": "요약", "relations": relations})
                time.sleep(args.delay)
                with guard, args.calls.open("a", encoding="utf-8") as fp:
                    fp.write(f"{st.stage} {mid}\n")
                return AIMessage(reply)

        return Model(messages=iter([]))

    # 지금 시각을 뺀 1분짜리 시간대: 지금 AI 정리가 아니면 미뤄야 한다.
    now = datetime.now()
    start = (now + timedelta(hours=1)).strftime("%H:%M")
    end = (now + timedelta(hours=1, minutes=1)).strftime("%H:%M")
    window = InterpretationWindow(start, end)

    class Noop:
        def run_batch(self, ctx: Any, cursor: Any) -> BatchResult:
            return BatchResult(None, 0, True, 0)

    def factory(store: Any, settings: Any, runtime: Any = None) -> dict[str, Any]:
        gateway = LlmGateway(MemoryCredentialStore(), settings.data_dir / "logs", models)
        handlers: dict[str, Any] = {kind: Noop() for kind in worker_module.PIPELINE}
        handlers[RECENT] = RecentJob(
            store.blobs,
            settings.data_dir / "okf",
            lambda *_: "indexed",
            gateway,
            window=window,
            batch_size=1,
            parallel=lambda: 4,
        )
        return handlers

    worker_module.pending_pipeline = lambda *a, **k: []  # type: ignore[assignment]
    worker_module.pending_pipeline_count = lambda *a, **k: 0  # type: ignore[assignment]
    real = server_module.BuildWorker
    server_module.BuildWorker = lambda settings: real(settings, factory=factory)  # type: ignore[assignment,misc]

    settings = Settings(port=args.port, data_dir=args.data_dir, config_dir=args.config_dir)
    uvicorn.run(server_module.create_app(settings), host=BIND_HOST, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
