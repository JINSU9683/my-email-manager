"""질문 러너의 조립. 기능 모듈은 이곳에서만 서로 연결한다."""

from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from urllib.parse import urlsplit

from langchain_core.messages import HumanMessage

from mailmgr.app.config import Settings
from mailmgr.app.qa_llm import QaLlm
from mailmgr.app.qa_read import QaReader
from mailmgr.app.qa_search import QaSearch
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config import ConfigStore
from mailmgr.core.jobs.gpu import GpuLease
from mailmgr.core.llm import DataClass, LlmGateway, LlmResult, WindowsCredentialStore
from mailmgr.core.llm.config import EndpointKind, list_stages, load_endpoint, load_stage
from mailmgr.core.llm.defaults import package_prompt
from mailmgr.core.llm.prompts import prompt_version, remember_prompt
from mailmgr.core.llm.runs import insert_run
from mailmgr.core.store import Store
from mailmgr.features.qa import evaluation, reader_bench
from mailmgr.features.qa.compact import message_chars
from mailmgr.features.qa.ports import Deps
from mailmgr.features.qa.runner import QaRunner
from mailmgr.features.qa.summary_scoring import (
    SummaryJudge,
    SummaryJudgement,
    SummaryRequest,
    parse_summary_judgement,
)
from mailmgr.features.search.filenames import FilenameMatcher


def build_runner(
    settings: Settings,
    runtime: SearchRuntime,
    *,
    config: ConfigStore | None = None,
    activity: Callable[[], None] = lambda: None,
) -> QaRunner:
    selected_config = config or runtime.config

    def deps(store: Store) -> Deps:
        conn = store.reader()
        store.on_close(conn.close)
        service = runtime.service(conn)
        # find_attachment의 ②·③ 단계: 이름 색인 키워드, 질의 임베딩으로 비슷한 이름.
        # 임베딩이 없는 검색 포트(시험용 대역 등)면 ③은 건너뛴다.
        filenames = FilenameMatcher(conn, getattr(service, "embedding", None))
        read = QaReader(conn, settings.data_dir, selected_config, filenames=filenames)
        search = QaSearch(conn, service, read)
        llm = QaLlm(
            store,
            LlmGateway(WindowsCredentialStore(), settings.data_dir / "logs", config=selected_config),
            runtime.lease,
        )
        return Deps(read, search, llm)

    return QaRunner(settings.data_dir, deps, config=selected_config, activity=activity)


JUDGE_STAGE = "qa_eval_judge"
JUDGE_EXTERNAL_STAGE = "qa_eval_judge_external"
JUDGE_BACKUP_STAGE = "qa_eval_judge_backup"
JUDGE_STAGES = frozenset({JUDGE_STAGE, JUDGE_EXTERNAL_STAGE, JUDGE_BACKUP_STAGE})


def _local_ollama(config: ConfigStore, stage: str) -> bool:
    endpoint = load_endpoint(config, load_stage(config, stage).endpoint)
    return (
        endpoint.name == "ollama"
        and endpoint.kind == EndpointKind.OPENAI
        and urlsplit(endpoint.base_url).hostname in {"127.0.0.1", "localhost", "::1"}
    )


def release_qa_models(store: Store) -> None:
    """답변 문맥을 내린다. 채점과 모델 이름이 같아도 답변 문맥은 해제해야 한다."""
    from mailmgr.app.assembly import release_model

    for stage in list_stages(store.config):
        if not stage.stage.startswith("qa_") or stage.stage in JUDGE_STAGES:
            continue
        if _local_ollama(store.config, stage.stage):
            release_model(store.writer, stage.stage, store.config)


class _JudgeCaller:
    """채점 호출을 분리 실행하고 실행 기록을 저장한다."""

    def __init__(self, data_dir: Path, config: ConfigStore, lease: GpuLease | None) -> None:
        self.data_dir, self.config, self.lease = data_dir, config, lease
        self.gateway = LlmGateway(WindowsCredentialStore(), data_dir / "logs", config=config)
        # 동시 채점에서 로컬 Ollama 호출은 차례로 보내 GPU 임대 대기 실패를 줄인다.
        self.local_turn = Lock()

    def _call_with_prompt(
        self,
        store: Store,
        stage: str,
        message: HumanMessage,
        validate: Callable[[str], object],
        local: bool,
        prompt_name: str,
    ) -> LlmResult:
        prompt = package_prompt(prompt_name)

        def fit(limit: int) -> Sequence[HumanMessage]:
            # 일부를 잘라 내면 원래 문항과 다른 자료를 채점하게 된다.
            if message_chars(message) > limit:
                raise ValueError("qa_context_limit")
            return [message]

        call = self.gateway.prepare(
            stage, [message], DataClass.COMPANY_MAIL, validate=validate, fit=fit, server_wait=True
        )
        # 준비한 호출에만 적용한다. 같은 단계에서 채점하는 일반 문항과 설정 파일에는 영향이 없다.
        call.st = replace(
            call.st,
            system_prompt=prompt,
            prompt_version=prompt_version(prompt, call.st.retry_prompt),
            max_tokens=1024,
            retry_thinking=False,
        )
        remember_prompt(self.config, call.st)

        def invoke() -> LlmResult:
            detached = call.run_detached()
            last = 0
            with store.batch() as conn:
                for row in detached.rows:
                    last = insert_run(conn, row)
            if detached.error is not None:
                raise detached.error
            if detached.result is None:
                raise RuntimeError("missing_llm_result")
            return replace(detached.result, ai_run_id=last)

        if local and self.lease is not None:
            deadline = monotonic() + 5
            while True:
                with self.lease.query_use(call.st.model, reclaim=True) as available:
                    if available:
                        return invoke()
                if monotonic() >= deadline:
                    raise TimeoutError("gpu_wait_timeout")
                sleep(min(0.05, max(0.0, deadline - monotonic())))
        return invoke()

    def parse[T](
        self, stage: str, payload: str, validate: Callable[[str], T], *, prompt_name: str | None = None
    ) -> T:
        local = _local_ollama(self.config, stage)
        message = HumanMessage(payload)

        def call() -> LlmResult:
            # 문항마다 짧게 연결해 평가 스레드와 다른 연결을 공유하지 않는다.
            store = Store(self.data_dir, config=self.config)
            try:
                if prompt_name is not None:
                    return self._call_with_prompt(store, stage, message, validate, local, prompt_name)
                return QaLlm(store, self.gateway, self.lease).call(stage, [message], validate=validate)
            finally:
                store.close()

        if local:
            with self.local_turn:
                result = call()
        else:
            result = call()
        if result.status != "done":
            raise RuntimeError("judge_not_done")
        return validate(result.text)


def build_judge(
    data_dir: Path,
    config: ConfigStore,
    lease: GpuLease | None = None,
    *,
    mode: evaluation.JudgeMode = "local",
) -> evaluation.Judges:
    """일반 답변과 요약·정리 문항의 채점 단계를 고른다."""
    caller = _JudgeCaller(data_dir, config, lease)

    def stage_judges(stage: str) -> tuple[evaluation.Judge, SummaryJudge]:
        def fact(question: str, expected: Sequence[str], answer: str) -> bool:
            return caller.parse(
                stage,
                evaluation.judge_input(question, expected, answer),
                lambda text: evaluation.parse_judgement(text, expected),
            )

        def summary(request: SummaryRequest) -> SummaryJudgement:
            return caller.parse(
                stage,
                request.prompt_input(),
                lambda text: parse_summary_judgement(text, request),
                prompt_name="qa_eval_summary_judge",
            )

        return fact, summary

    if mode == "external":
        fact, summary = stage_judges(JUDGE_EXTERNAL_STAGE)
        backup_fact, backup_summary = stage_judges(JUDGE_BACKUP_STAGE)
        return evaluation.Judges(fact, backup_fact, "external", summary, backup_summary)
    # 요약 문항은 평소에도 외부 채점이다(로컬 gemma는 요약 판정이 거의 일괄 참이었다, 2026-11-19).
    # 호출은 요약 문항이 있을 때만 일어난다.
    fact, _ = stage_judges(JUDGE_STAGE)
    _, summary = stage_judges(JUDGE_EXTERNAL_STAGE)
    _, backup_summary = stage_judges(JUDGE_BACKUP_STAGE)
    return evaluation.Judges(
        fact, summary_primary=summary, summary_backup=backup_summary, summary_mode="external"
    )


def build_reader_judge(
    data_dir: Path, config: ConfigStore, *, mode: evaluation.JudgeMode = "local"
) -> reader_bench.ReaderJudges:
    caller = _JudgeCaller(data_dir, config, None)

    def stage_judge(stage: str) -> reader_bench.ReaderJudge:
        def judge(payload: str, has_answer: bool) -> reader_bench.ReaderJudgement:
            return caller.parse(
                stage,
                payload,
                lambda text: reader_bench.parse_judgement(text, has_answer),
                prompt_name="qa_eval_reader_judge",
            )

        return judge

    if mode == "external":
        return reader_bench.ReaderJudges(
            stage_judge(JUDGE_EXTERNAL_STAGE), stage_judge(JUDGE_BACKUP_STAGE), mode
        )
    return reader_bench.ReaderJudges(stage_judge(JUDGE_STAGE))
