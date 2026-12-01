"""답변 평가 API. 질문 API와 같은 러너의 실행권을 사용한다."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from threading import Event, RLock, Thread
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, model_validator

from mailmgr.app.assembly import open_eval_store
from mailmgr.app.qa import release_qa_models
from mailmgr.core.store import Store
from mailmgr.features.qa import evaluation
from mailmgr.features.qa import store as persistence
from mailmgr.features.qa.runner import Busy, QaRunner, error_code


class EvaluationInput(BaseModel):
    qa_file: Path | None = None
    followups: Path | None = None
    sample: int | None = Field(default=None, ge=1)
    seed: int = 1
    report: Path | None = None
    resume: bool = False

    @model_validator(mode="after")
    def validate_resume(self) -> EvaluationInput:
        if self.resume and self.report is None:
            raise ValueError("재개하려면 평가 보고서 파일을 지정하세요")
        return self


def make_router(
    get_store: Callable[[], Store],
    get_runner: Callable[[], QaRunner],
    get_judge: Callable[[], evaluation.Judge | evaluation.Judges | None] = lambda: None,
) -> APIRouter:
    router = APIRouter(prefix="/api/qa/eval")
    guard = RLock()
    cancel = Event()
    state: dict[str, Any] = dict(status="idle", done=0, total=0, result=None, error=None)

    def eval_store() -> Store:
        mail = get_store()
        return open_eval_store(mail.data_dir, mail.config.config_dir)

    def snapshot() -> dict[str, Any]:
        with guard:
            return dict(state)

    @router.get("")
    def status() -> dict[str, Any]:
        get_runner().evaluation_activity()
        current = snapshot()
        if current["status"] == "idle":
            with closing(eval_store()) as store, closing(store.reader()) as conn:
                saved = persistence.get_eval(conn)
            if saved:
                # 고정 표 컬럼에 없는 최댓값·필수 검사는 숫자 details에서 다시 계산한다.
                saved.update(evaluation.summarize(saved["details"]))
                current.update(status="done", done=saved["questions"], total=saved["questions"], result=saved)
        return current

    @router.post("")
    def start(body: EvaluationInput) -> dict[str, Any]:
        source = get_store()
        try:
            with (
                closing(source.reader()) as conn,
                closing(eval_store()) as store,
                closing(store.reader()) as eval_conn,
            ):
                questions = evaluation.load_questions(
                    conn, (body.qa_file,) if body.qa_file else (), body.followups, eval_conn=eval_conn
                )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        runner = get_runner()
        ready = Event()
        startup: list[str] = []

        def progress(value: dict[str, int]) -> None:
            with guard:
                if not cancel.is_set():
                    state.update(value)

        def worker() -> None:
            def before_judge() -> None:
                # 서버의 검색 런타임은 계속 사용한다. 평가 스레드 전용 DB 연결로 해제한다.
                store = Store(source.data_dir, config=source.config)
                try:
                    release_qa_models(store)
                finally:
                    store.close()

            try:
                with runner.reserve_evaluation() as local:
                    with guard:
                        state.update(status="running")
                    ready.set()
                    result = evaluation.evaluate(
                        questions,
                        runner.run_once,
                        progress,
                        cancel.is_set,
                        sample=body.sample,
                        seed=body.seed,
                        report=body.report,
                        resume=body.resume,
                        judge=get_judge(),
                        before_judge=before_judge if local else lambda: None,
                    )
                    with closing(eval_store()) as store, store.batch() as write:
                        result["id"] = persistence.save_eval(write, result)
                    with guard:
                        state.update(
                            status="stopped" if cancel.is_set() else "done",
                            result=result,
                            done=result["questions"],
                        )
            except Busy:
                startup.append("busy")
                with guard:
                    state.update(status="idle")
            except Exception as exc:
                code = error_code(exc)
                startup.append(code)
                with guard:
                    state.update(status="stopped" if cancel.is_set() else "failed", error=code)
            finally:
                ready.set()

        with guard:
            if state["status"] in {"starting", "running"}:
                raise HTTPException(409, "질문 또는 답변 평가가 실행 중입니다")
            cancel.clear()
            state.update(
                status="starting",
                done=0,
                total=min(body.sample or len(questions), len(questions)),
                result=None,
                error=None,
            )
            Thread(target=worker, name="qa-evaluation", daemon=True).start()
        ready.wait()
        if startup:
            raise HTTPException(
                409 if startup[0] == "busy" else 500,
                "질문 또는 답변 평가가 실행 중입니다"
                if startup[0] == "busy"
                else "답변 평가를 시작하지 못했습니다",
            )
        return snapshot()

    @router.post("/stop")
    def stop() -> dict[str, Any]:
        with guard:
            if state["status"] in {"starting", "running"}:
                cancel.set()
                get_runner().stop_evaluation()
                state.update(status="stopped")
        return snapshot()

    return router
