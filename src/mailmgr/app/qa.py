"""질문 러너의 조립. 기능 모듈은 이곳에서만 서로 연결한다."""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from functools import partial
from pathlib import Path
from queue import Queue
from threading import Lock
from time import monotonic, sleep

from langchain_core.messages import HumanMessage

from mailmgr.app.config import Settings
from mailmgr.app.qa_llm import QaLlm
from mailmgr.app.qa_read import QaReader
from mailmgr.app.qa_search import QaSearch
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config import ConfigStore
from mailmgr.core.jobs.gpu import GpuLease
from mailmgr.core.llm import LlmGateway, LlmResult, WindowsCredentialStore
from mailmgr.core.llm.config import (
    Endpoint,
    is_local_ollama,
    is_qa_gpu_endpoint,
    list_stages,
    load_endpoint,
    load_stage,
    swapped_endpoints,
)
from mailmgr.core.llm.defaults import package_prompt
from mailmgr.core.llm.prompts import prompt_version, remember_prompt
from mailmgr.core.llm.runs import insert_run
from mailmgr.core.store import Store
from mailmgr.features.qa import evaluation, explore_bench
from mailmgr.features.qa.compact import message_chars
from mailmgr.features.qa.ports import Deps
from mailmgr.features.qa.runner import QaRunner
from mailmgr.features.qa.settings import load_tool_choice
from mailmgr.features.qa.skills import load_skills
from mailmgr.features.qa.summary_scoring import (
    SummaryJudgement,
    SummaryRequest,
    parse_summary_judgement,
)
from mailmgr.features.search.filenames import FilenameMatcher
from mailmgr.features.search.people import PeopleMatcher


def build_runner(
    settings: Settings,
    runtime: SearchRuntime,
    *,
    config: ConfigStore | None = None,
    activity: Callable[[], None] = lambda: None,
    today: datetime | None = None,
) -> QaRunner:
    """`today`는 답변 평가의 기준 시각이다. 없으면 PC 시각."""
    selected_config = config or runtime.config

    def now() -> datetime:
        return today or datetime.now().astimezone()

    def read_ports(store: Store) -> tuple[QaReader, QaSearch]:
        conn = store.reader()
        store.on_close(conn.close)
        # 기준 시각이 있으면 질의 변환의 "오늘"도 그 날짜다.
        service = (
            runtime.service(conn) if today is None else runtime.service(conn, today=lambda: now().date())
        )
        # find_attachment의 ②·③ 단계: 이름 색인 키워드, 질의 임베딩으로 비슷한 이름.
        # 임베딩이 없는 검색 포트(시험용 대역 등)면 ③은 건너뛴다.
        embedding = getattr(service, "embedding", None)
        filenames = FilenameMatcher(conn, embedding)
        # find_people: 주소록 색인의 키워드·벡터 후보. 색인이 없으면 주소록 글자 찾기로 대신한다.
        people = PeopleMatcher(conn, embedding)
        read = QaReader(conn, settings.data_dir, selected_config, filenames=filenames, people=people, now=now)
        return read, QaSearch(conn, service, read)

    def deps(store: Store) -> Deps:
        read, search = read_ports(store)
        # 스킬 파일은 질문마다 다시 읽어 설정 폴더에서 고친 내용이 다음 질문부터 쓰인다.
        # 꺼진 도구·스킬 설정도 질문마다 읽는다(설정 → 도구, 2026-12-03).
        installed_skills = load_skills(selected_config)
        choice = load_tool_choice(selected_config, installed_skills)
        skills = tuple(skill for skill in installed_skills if skill.name not in choice.skills_off)
        gateway = LlmGateway(WindowsCredentialStore(), config=selected_config)
        llm = QaLlm(store, gateway, runtime.lease)

        @contextmanager
        def subagent_scope() -> Iterator[Deps]:
            # SQLite 연결은 만든 스레드 안에서만 사용하고 닫는다.
            worker = Store(settings.data_dir, config=selected_config)
            try:
                worker_read, worker_search = read_ports(worker)
                worker_llm = QaLlm(worker, gateway, runtime.lease, on_usage=llm.add_usage)
                yield Deps(worker_read, worker_search, worker_llm, now, skills=skills, tools=choice)
            finally:
                worker.close()

        return Deps(read, search, llm, now, subagent_scope=subagent_scope, skills=skills, tools=choice)

    return QaRunner(
        settings.data_dir,
        deps,
        config=selected_config,
        activity=activity,
        parallel_allowed=lambda: subagents_external(selected_config),
    )


JUDGE_STAGE = "qa_eval_judge"
JUDGE_EXTERNAL_STAGE = "qa_eval_judge_external"
JUDGE_BACKUP_STAGE = "qa_eval_judge_backup"
JUDGE_STAGES = frozenset({JUDGE_STAGE, JUDGE_EXTERNAL_STAGE, JUDGE_BACKUP_STAGE})


def is_local_qa_endpoint(endpoint: Endpoint) -> bool:
    return is_local_ollama(endpoint) or is_qa_gpu_endpoint(endpoint)


def subagents_external(config: ConfigStore) -> bool:
    """메인과 서브 에이전트 단계 모두 외부 연결일 때 동시 실행을 허용한다."""
    try:
        for stage in ("qa_main", "qa_semantic_search", "qa_explore"):
            endpoint = load_endpoint(config, load_stage(config, stage).endpoint)
            if is_local_qa_endpoint(endpoint):
                return False
        settings_file = str(config.path("settings.yaml"))
        return all(error.file != settings_file for error in config.errors())
    except (KeyError, OSError, TypeError, ValueError):
        return False


def release_qa_models(store: Store) -> None:
    """답변 문맥을 내린다. 채점과 모델 이름이 같아도 답변 문맥은 해제해야 한다."""
    from mailmgr.app.assembly import release_model
    from mailmgr.features.interpretation.adapters.ollama import is_off

    # 꺼진 Ollama에는 내릴 모델이 없다. 단계마다 물으면 그때마다 2초쯤 기다리므로 주소마다 한 번만 본다.
    off: dict[str, bool] = {}
    for stage in list_stages(store.config):
        if not stage.stage.startswith("qa_") or stage.stage in JUDGE_STAGES:
            continue
        endpoint = load_endpoint(store.config, stage.endpoint)
        if not is_local_ollama(endpoint):
            continue
        if endpoint.base_url not in off:
            off[endpoint.base_url] = is_off(endpoint.base_url)
        if not off[endpoint.base_url]:
            release_model(store.writer, stage.stage, store.config)


class _JudgeCaller:
    """채점 호출을 분리 실행하고 실행 기록을 저장한다."""

    def __init__(
        self, data_dir: Path, config: ConfigStore, lease: GpuLease | None, endpoints: tuple[str, ...]
    ) -> None:
        self.data_dir, self.config, self.lease = data_dir, config, lease
        self.gateway = LlmGateway(WindowsCredentialStore(), config=config)
        # 동시 채점에서 로컬 Ollama 호출은 차례로 보내 GPU 임대 대기 실패를 줄인다.
        self.local_turn = Lock()
        self.lane_sources: dict[str, str] = {}
        if endpoints:
            for stage in sorted(JUDGE_STAGES):
                source = load_stage(config, stage).endpoint
                if source in endpoints and not is_local_qa_endpoint(load_endpoint(config, source)):
                    self.lane_sources[stage] = source
        self.lane_count = len(endpoints) if self.lane_sources else 0
        self.available_lanes: Queue[str] = Queue()
        if self.lane_count:
            for endpoint in endpoints:
                self.available_lanes.put(endpoint)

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

        call = self.gateway.prepare(stage, [message], validate=validate, fit=fit, server_wait=True)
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
    ) -> T | evaluation.LaneJudgement[T]:
        source = self.lane_sources.get(stage)
        local = source is None and is_local_qa_endpoint(
            load_endpoint(self.config, load_stage(self.config, stage).endpoint)
        )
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
        elif source is not None:
            # 대체 채점과 재시도도 여기서 칸을 새로 빌린다.
            endpoint = self.available_lanes.get()
            try:
                with swapped_endpoints({source: endpoint}, stages=self.lane_sources.keys()):
                    result = call()
            finally:
                self.available_lanes.put(endpoint)
        else:
            result = call()
        if result.status != "done":
            raise RuntimeError("judge_not_done")
        verdict = validate(result.text)
        return evaluation.LaneJudgement(verdict, result.endpoint) if source is not None else verdict


def build_judge(
    data_dir: Path,
    config: ConfigStore,
    lease: GpuLease | None = None,
    *,
    mode: evaluation.JudgeMode = "local",
    endpoints: tuple[str, ...] = (),
) -> evaluation.Judges:
    """일반 답변과 요약·정리 문항의 채점 단계를 고른다."""
    caller = _JudgeCaller(data_dir, config, lease, endpoints)

    def unknown_judge(stage: str) -> evaluation.UnknownJudge:
        """모름 정답 문항의 partial 답 판정(2026-12-14). 사실 판정과 같은 단계에 조건마다 다른 지시를 쓴다."""

        def judge(request: evaluation.UnknownRequest) -> evaluation.JudgeValue[bool]:
            return caller.parse(
                stage,
                request.prompt_input(),
                partial(evaluation.parse_unknown_judgement, check=request.check),
                prompt_name=request.prompt_name,
            )

        return judge

    def stage_judges(stage: str) -> tuple[evaluation.Judge, evaluation.SummaryJudge]:
        def fact(question: str, expected: Sequence[str], answer: str) -> evaluation.JudgeValue[bool]:
            return caller.parse(
                stage,
                evaluation.judge_input(question, expected, answer),
                lambda text: evaluation.parse_judgement(text, expected),
            )

        def summary(request: SummaryRequest) -> evaluation.JudgeValue[SummaryJudgement]:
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
        return evaluation.Judges(
            fact,
            backup_fact,
            "external",
            summary,
            backup_summary,
            lane_count=caller.lane_count,
            unknown_primary=unknown_judge(JUDGE_EXTERNAL_STAGE),
            unknown_backup=unknown_judge(JUDGE_BACKUP_STAGE),
        )
    # 요약 문항은 평소에도 외부 채점이다(로컬 gemma는 요약 판정이 거의 일괄 참이었다, 2026-11-19).
    # 호출은 요약 문항이 있을 때만 일어난다.
    fact, _ = stage_judges(JUDGE_STAGE)
    _, summary = stage_judges(JUDGE_EXTERNAL_STAGE)
    _, backup_summary = stage_judges(JUDGE_BACKUP_STAGE)
    return evaluation.Judges(
        fact,
        summary_primary=summary,
        summary_backup=backup_summary,
        summary_mode="external",
        lane_count=caller.lane_count,
        unknown_primary=unknown_judge(JUDGE_STAGE),
    )


def build_bench_judge(
    data_dir: Path,
    config: ConfigStore,
    *,
    mode: evaluation.JudgeMode = "local",
    endpoints: tuple[str, ...] = (),
) -> explore_bench.BenchJudges:
    caller = _JudgeCaller(data_dir, config, None, endpoints)

    def stage_judge(stage: str) -> explore_bench.BenchJudge:
        def judge(payload: str, has_answer: bool) -> evaluation.JudgeValue[explore_bench.BenchJudgement]:
            return caller.parse(
                stage,
                payload,
                lambda text: explore_bench.parse_judgement(text, has_answer),
                prompt_name="qa_eval_reader_judge",
            )

        return judge

    if mode == "external":
        return explore_bench.BenchJudges(
            stage_judge(JUDGE_EXTERNAL_STAGE), stage_judge(JUDGE_BACKUP_STAGE), mode, caller.lane_count
        )
    return explore_bench.BenchJudges(stage_judge(JUDGE_STAGE), lane_count=caller.lane_count)
