"""질문 러너의 조립. 기능 모듈은 이곳에서만 서로 연결한다."""

from collections.abc import Callable, Sequence
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

from langchain_core.messages import HumanMessage

from mailmgr.app.config import Settings
from mailmgr.app.qa_llm import QaLlm
from mailmgr.app.qa_read import QaReader
from mailmgr.app.qa_search import QaSearch
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config import ConfigStore
from mailmgr.core.jobs.gpu import GpuLease
from mailmgr.core.llm import LlmGateway, LlmResult, WindowsCredentialStore
from mailmgr.core.llm.config import EndpointKind, list_stages, load_endpoint, load_stage
from mailmgr.core.store import Store
from mailmgr.features.qa import evaluation
from mailmgr.features.qa.ports import Deps
from mailmgr.features.qa.runner import QaRunner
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


def build_judge(
    data_dir: Path,
    config: ConfigStore,
    lease: GpuLease | None = None,
    *,
    mode: evaluation.JudgeMode = "local",
) -> evaluation.Judges:
    """답변 평가의 판정 호출. 질문 러너와 같은 경로(분리 호출·짧은 실행 기록 저장·GPU 임대)를 쓴다.

    평소(`local`)는 `qa_eval_judge` 하나, 외부(`external`)는 `qa_eval_judge_external`과 대체
    `qa_eval_judge_backup`이다. 채점 단계가 로컬 Ollama가 아니면 GPU 임대를 하지 않는다
    (채점 모델을 올리지 않음).
    """
    gateway = LlmGateway(WindowsCredentialStore(), data_dir / "logs", config=config)
    # 동시 채점에서 로컬 Ollama 채점은 하나씩 보낸다. Ollama는 어차피 차례로 처리하고,
    # 서로 GPU 임대를 기다리다(5초) 판정 실패로 끝나지 않게 한다.
    local_turn = Lock()

    def stage_judge(stage: str) -> evaluation.Judge:
        def judge(question: str, expected: Sequence[str], answer: str) -> bool:
            def validate(text: str) -> object:
                return evaluation.parse_judgement(text, expected)

            def call() -> LlmResult:
                # 문항마다 짧게 연결해 평가 스레드와 다른 연결을 공유하지 않는다.
                store = Store(data_dir, config=config)
                try:
                    return QaLlm(store, gateway, lease).call(
                        stage,
                        [HumanMessage(evaluation.judge_input(question, expected, answer))],
                        validate=validate,
                    )
                finally:
                    store.close()

            if _local_ollama(config, stage):
                with local_turn:
                    result = call()
            else:
                result = call()
            if result.status != "done":
                raise RuntimeError("judge_not_done")
            return evaluation.parse_judgement(result.text, expected)

        return judge

    if mode == "external":
        return evaluation.Judges(
            stage_judge(JUDGE_EXTERNAL_STAGE), stage_judge(JUDGE_BACKUP_STAGE), "external"
        )
    return evaluation.Judges(stage_judge(JUDGE_STAGE))
