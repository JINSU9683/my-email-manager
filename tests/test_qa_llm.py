import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import replace
from types import SimpleNamespace

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from core.test_llm_context import Limited
from core.test_llm_rate_limit import Clock, TooMany
from features.qa.conftest import add_mail
from features.qa.fakes import setup
from mailmgr.app import qa as qa_assembly
from mailmgr.app.assembly import open_store
from mailmgr.app.config import Settings
from mailmgr.app.qa import build_runner, is_local_qa_endpoint
from mailmgr.app.qa_llm import QaLlm
from mailmgr.app.qa_search import QaSearch
from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.llm import (
    EndpointKind,
    LlmGateway,
    MemoryCredentialStore,
    load_endpoint,
    load_stage,
    save_endpoint,
    save_stage,
)
from mailmgr.core.llm.config import is_local_ollama
from mailmgr.core.llm.gateway import DetachedResult, LlmResult, LlmUnavailable
from mailmgr.core.store import Store
from mailmgr.features.qa import runner as runner_module
from mailmgr.features.qa.domain.answer import Answer
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.graph import ObservedLlm, RunResult
from mailmgr.features.qa.ports import Candidate, SearchOutcome, TokenUsage
from mailmgr.features.qa.runner import QaRunner
from mailmgr.features.qa.settings import Limits, save_limits


class Chat(BaseChatModel):
    callback: object

    @property
    def _llm_type(self):
        return "fake"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.callback()
        return ChatResult(generations=[ChatGeneration(message=AIMessage("완료"))])


class Lease:
    def __init__(self):
        self.models = []
        self.using = False

    @contextmanager
    def query_use(self, model, *, reclaim=False):
        assert reclaim  # 질문 실행은 빌드가 없을 때 다른 Ollama 모델을 내릴 수 있다
        self.models.append(model)
        self.using = True
        try:
            yield True
        finally:
            self.using = False


def test_runs_saved_in_short_transactions_and_local_ollama_uses_gpu_lease(tmp_path):
    store = open_store(tmp_path / "data", tmp_path / "config")
    lease = Lease()

    def during_call():
        assert lease.using
        assert not store.writer.in_transaction
        other = Store(store.data_dir, config=store.config)
        try:
            with other.batch() as conn:
                conn.execute("INSERT INTO setting(key,value) VALUES('qa_test','1')")
        finally:
            other.close()

    gateway = LlmGateway(
        MemoryCredentialStore(),
        chat_factory=lambda *args: Chat(callback=during_call),
        config=store.config,
    )
    adapter = QaLlm(store, gateway, lease)
    result = adapter.call("qa_compact", [HumanMessage("비밀 질문")], time_left=5)
    assert result.text == "완료" and result.ai_run_id > 0
    assert lease.models == ["gemma4:e4b"]
    records = [dict(r) for r in store.writer.execute("SELECT * FROM ai_run")]
    assert len(records) == 1
    assert "비밀 질문" not in json.dumps(records, ensure_ascii=False)
    assert "완료" not in json.dumps(records, ensure_ascii=False)
    store.close()


def test_image_message_passes_through_fit_unchanged(tmp_path):
    """qa_image의 글+이미지 목록 내용은 입력 맞추기에서 글자 수만 세고 그대로 보낸다."""
    store = open_store(tmp_path / "data", tmp_path / "config")
    sent = []

    class Seen(Chat):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            sent.append(messages)
            return super()._generate(messages, stop, run_manager, **kwargs)

    gateway = LlmGateway(
        MemoryCredentialStore(),
        chat_factory=lambda *args: Seen(callback=lambda: None),
        config=store.config,
    )
    url = "data:image/png;base64," + "A" * 200_000  # 문맥 글자 한도보다 큰 이미지 데이터
    content = [{"type": "text", "text": "색은?"}, {"type": "image_url", "image_url": {"url": url}}]
    result = QaLlm(store, gateway).call("qa_image", [HumanMessage(content=content)], time_left=5)
    assert result.text == "완료"
    assert sent[0][-1].content == content
    store.close()


def test_main_system_addendum_appends_to_configured_prompt(tmp_path):
    store = open_store(tmp_path / "data", tmp_path / "config")
    sent, events, measured = [], [], []

    class Seen(Chat):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            sent.extend(messages)
            self.callback()
            answer = AIMessage(
                "완료", usage_metadata=dict(input_tokens=120, output_tokens=5, total_tokens=125)
            )
            return ChatResult(generations=[ChatGeneration(message=answer)])

    def change_next_call():
        stage = load_stage(store.config, "qa_main")
        save_stage(store.config, replace(stage, system_prompt="Next prompt", max_tokens=768))

    gateway = LlmGateway(
        MemoryCredentialStore(),
        chat_factory=lambda *args: Seen(callback=change_next_call),
        config=store.config,
    )
    try:
        stage = load_stage(store.config, "qa_main")
        save_stage(
            store.config, replace(stage, system_prompt="Configured base", num_ctx=8192, max_tokens=512)
        )
        observed = ObservedLlm(
            QaLlm(store, gateway), lambda _: None, events.append, observe_context=measured.append
        )
        observed.call(
            "qa_main", [SystemMessage("Direct instructions"), HumanMessage("Question")], time_left=5
        )
        assert [message.type for message in sent] == ["system", "human"]
        assert sent[0].text == "Configured base\n\nDirect instructions"
        assert [ctx.as_dict() for ctx in measured] == [
            {
                "tokens": 120,
                "limit": 8192,
                "sent_chars": len("Configured base\n\nDirect instructionsQuestion"),
            }
        ]
        assert next(e for e in events if e["type"] == "context")["threshold"] == 7680
    finally:
        store.close()


def test_failed_call_records_commit_before_error_is_raised(tmp_path):
    store = open_store(tmp_path / "data", tmp_path / "config")

    def fail():
        raise ConnectionError("비밀 메일 내용")

    gateway = LlmGateway(
        MemoryCredentialStore(),
        chat_factory=lambda *args: Chat(callback=fail),
        config=store.config,
        rate_limiter=Clock().limiter(),
    )
    with pytest.raises(LlmUnavailable):
        QaLlm(store, gateway, Lease()).call("qa_compact", [HumanMessage("질문")])
    rows = [dict(r) for r in store.writer.execute("SELECT * FROM ai_run")]
    assert len(rows) == 3 and "비밀" not in json.dumps(rows, ensure_ascii=False)
    assert not store.writer.in_transaction
    store.close()


def test_call_cut_by_turn_time_left_raises_timeout_for_finalize(tmp_path):
    """남은 질문 시간으로 줄인 호출이 시간 초과로 끝나면 그래프가 마무리로 가도록 TimeoutError를 낸다."""
    store = open_store(tmp_path / "data", tmp_path / "config")

    def slow():
        raise TimeoutError("read timeout")

    gateway = LlmGateway(
        MemoryCredentialStore(),
        chat_factory=lambda *args: Chat(callback=slow),
        config=store.config,
        rate_limiter=Clock().limiter(),
    )
    with pytest.raises(TimeoutError) as error:
        QaLlm(store, gateway, Lease()).call("qa_compact", [HumanMessage("질문")], time_left=5)
    assert not isinstance(error.value, LlmUnavailable)
    assert store.writer.execute("SELECT count(*) FROM ai_run").fetchone()[0] >= 1
    store.close()


@pytest.mark.parametrize("parallel", [True, False])
def test_evaluation_stop_interrupts_http_429_retry_only_in_parallel(tmp_path, parallel):
    clock = Clock()
    sent = []

    class RetryChat(Chat):
        def invoke(self, *_args, **_kwargs):
            sent.append(clock.now)
            if len(sent) == 1:
                raise TooMany("2")
            return AIMessage('{"tool":"submit_answer","answer":"","not_found":[]}')

    store = open_store(tmp_path / "data", tmp_path / "config")
    config = store.config
    endpoint = replace(
        load_endpoint(config, "ollama"), name="remote", base_url="https://remote.invalid", rpm=None
    )
    save_endpoint(config, endpoint)
    save_stage(
        config,
        replace(load_stage(config, "qa_main"), endpoint=endpoint.name, num_ctx=65536, tool_mode="json"),
    )

    def stop_after_entering_429_wait(seconds):
        runner.stop_evaluation()
        clock.sleep(seconds)

    gateway = LlmGateway(
        MemoryCredentialStore(),
        lambda *_: RetryChat(callback=lambda: None),
        config=config,
        rate_limiter=clock.limiter(),
    )
    gateway.rate_limiter.sleep = stop_after_entering_429_wait
    runner = QaRunner(
        store.data_dir, lambda turn_store: replace(setup(), llm=QaLlm(turn_store, gateway)), config=config
    )
    try:
        with runner.reserve_evaluation(parallel=parallel), pytest.raises(InterruptedError):
            runner.run_once("합성 질문")
        assert sent == pytest.approx([0] if parallel else [0, 2])
        assert bool(clock.sleeps)
        run = store.writer.execute("SELECT status,error,params FROM ai_run").fetchone()
        assert tuple(run)[:2] == (("failed", "TestStopped") if parallel else ("done", None))
        assert json.loads(run["params"])["http_429_count"] == 1
    finally:
        runner.close()
        store.close()


@pytest.mark.parametrize("shared_endpoint", [False, True])
def test_parallel_evaluation_keeps_each_turn_clock_and_http_deadline_separate(
    tmp_path, monkeypatch, shared_endpoint
):
    clock = Clock()
    limiter = clock.limiter()
    limiter.window = 10
    monkeypatch.setattr("mailmgr.app.qa_llm.monotonic", clock.clock)
    monkeypatch.setattr(runner_module, "monotonic", clock.clock)
    monkeypatch.setattr(runner_module, "PROCESS_RATE_LIMITER", limiter)
    a_sent, b_waiting, resume = threading.Event(), threading.Event(), threading.Event()
    attempts = {"a": [], "b": []}
    budgets = {}

    def wait_for_retry(seconds):
        if b_waiting.is_set():
            clock.sleep(seconds)
        else:
            clock.now = 6
            b_waiting.set()
            assert resume.wait(5)

    limiter.sleep = wait_for_retry

    class RetryChat(Chat):
        timeout: float

        def _generate(self, messages, *_args, **_kwargs):
            lane = messages[-1].content
            call_timeouts = attempts[lane]
            call_timeouts.append(self.timeout)
            if len(call_timeouts) == 1:
                if lane == "a":
                    a_sent.set()
                    assert resume.wait(5)
                    raise ConnectionError()
                raise TooMany("6")
            return ChatResult(generations=[ChatGeneration(message=AIMessage('{"완료":true}'))])

    def run_probe(question, history, *, deps, budget, **_):
        budgets[question] = budget
        deps.llm.call(stages[question], [HumanMessage(question)], time_left=14)
        return RunResult(Answer("", (), (), "unknown", 0), Ledger(), {}, 1, 1, 0)

    monkeypatch.setattr(runner_module, "run", run_probe)
    store = open_store(tmp_path / "data", tmp_path / "config")
    config = store.config
    stages = {"a": "qa_compact", "b": "qa_coverage"}
    for lane, stage in stages.items():
        name, url = (
            ("nvidia", "http://127.0.0.1:8767/v1") if shared_endpoint else (lane, f"https://{lane}.invalid")
        )
        endpoint = replace(load_endpoint(config, "ollama"), name=name, base_url=url, rpm=2)
        save_endpoint(config, endpoint)
        save_stage(config, replace(load_stage(config, stage), endpoint=name, timeout=30))
    gateway = LlmGateway(
        MemoryCredentialStore(),
        lambda _endpoint, stage, _key: RetryChat(timeout=stage.timeout, callback=None),
        config=config,
        rate_limiter=limiter,
    )

    def no_gpu_lease(*args, **kwargs):
        pytest.fail("프록시 연결은 GPU를 임대하지 않습니다")

    lease = SimpleNamespace(query_use=no_gpu_lease)
    runner = QaRunner(
        store.data_dir,
        lambda turn_store: replace(setup(), llm=QaLlm(turn_store, gateway, lease)),
        config=config,
    )
    try:
        with runner.reserve_evaluation(parallel=True), ThreadPoolExecutor(max_workers=2) as pool:
            try:
                lane_a = pool.submit(runner.run_once, "a")
                assert a_sent.wait(5)
                lane_b = pool.submit(runner.run_once, "b")
                assert b_waiting.wait(5)
                # 타이머 스레드처럼 질문을 실행한 스레드 밖에서 읽어도 같은 시간 예산이다.
                elapsed = [budgets[name].elapsed for name in ("a", "b")]
            finally:
                resume.set()
            error_a = lane_a.exception(timeout=5)
            assert lane_b.result(timeout=5).answer.outcome == "unknown"
        assert elapsed == pytest.approx([6, 0])
        # A는 최대 8초만 남아 다시 보낼 수 없다. 연결을 공유하면 B의 RPM 대기 4초는 예산에 든다.
        assert isinstance(error_a, LlmUnavailable)
        assert attempts["a"] == pytest.approx([14])
        assert attempts["b"] == pytest.approx([14, 10 if shared_endpoint else 14])
    finally:
        runner.close()
        store.close()


def test_nvidia_loopback_proxy_is_not_local_ollama():
    ollama = load_endpoint(default_config_store(), "ollama")
    proxy = replace(ollama, name="nvidia", base_url="http://127.0.0.1:8767/v1")
    assert is_local_ollama(ollama) and is_local_qa_endpoint(ollama)
    assert not is_local_ollama(proxy) and not is_local_qa_endpoint(proxy)


QA_SUBAGENT_STAGES = ("qa_main", "qa_semantic_search", "qa_explore")


def test_subagents_external_only_when_no_ollama(tmp_path):
    config = ConfigStore(tmp_path)
    ollama = load_endpoint(config, "ollama")
    nvidia = replace(ollama, name="nvidia", base_url="https://integrate.api.nvidia.com/v1")
    proxy = replace(ollama, name="proxy", base_url="http://127.0.0.1:8080/v1")
    cli = replace(ollama, name="claude_cli", kind=EndpointKind.CLAUDE_CLI, base_url="claude")
    for endpoint in (nvidia, proxy, cli):
        save_endpoint(config, endpoint)
    for stage in QA_SUBAGENT_STAGES:
        save_stage(config, replace(load_stage(config, stage), endpoint=nvidia.name))
    assert qa_assembly.subagents_external(config)
    explore = load_stage(config, "qa_explore")
    for name, external in (("ollama", False), ("proxy", True), ("claude_cli", True)):
        save_stage(config, replace(explore, endpoint=name))
        assert qa_assembly.subagents_external(config) is external
    config.set("llm.stages.qa_explore.endpoint", "absent")
    assert not qa_assembly.subagents_external(config)


def test_external_parallel_worker_ports_and_token_count(tmp_path, monkeypatch):
    store = open_store(tmp_path / "data", tmp_path / "config")
    config = store.config
    endpoint = replace(load_endpoint(config, "ollama"), name="qa-proxy", base_url="http://127.0.0.1:8080/v1")
    save_endpoint(config, endpoint)
    for stage in QA_SUBAGENT_STAGES:
        save_stage(config, replace(load_stage(config, stage), endpoint=endpoint.name, tool_mode="native"))
    save_limits(config, Limits(parallel_subagents="auto"))
    queries = {"납품": (1, "납품일은 다음 주입니다."), "단가": (2, "단가는 5만 원입니다.")}
    with store.batch() as conn:
        for mid, text in queries.values():
            add_mail(conn, mid, body=text)

    ready = threading.Barrier(2, timeout=5)
    connections = set()
    owners = set()
    access = threading.Lock()

    def search(self, query, **_):
        mid, text = queries[query]
        row = self.read.rows([mid])[0]
        with access:
            connections.add(id(self.conn))
            owners.add(threading.get_ident())
        ready.wait()
        return SearchOutcome((Candidate(row, "mail", "mail_body", None, None, text),), False)

    monkeypatch.setattr(QaSearch, "search", search)
    main = [
        AIMessage(
            "",
            tool_calls=[
                dict(id=f"m{n}", name="semantic_search", args={"query": query})
                for n, query in enumerate(queries)
            ],
        ),
        AIMessage(
            "", tool_calls=[dict(id="s", name="submit_answer", args=dict(answer="", not_found=["범위"]))]
        ),
    ]

    class AgentChat(Chat):
        stage: str

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, *_args, **_kwargs):
            if self.stage == "qa_main":
                answer = main.pop(0)
            elif self.stage == "qa_semantic_search":
                query = next(query for query in queries if f"질문: {query}" in messages[-1].text)
                answer = AIMessage(json.dumps({"quotes": [{"source": 1, "quote": queries[query][1]}]}))
            elif self.stage == "qa_route":
                answer = AIMessage('{"kind":"mail"}')
            else:
                answer = AIMessage('{"parts":[]}')
            answer.usage_metadata = dict(input_tokens=3, output_tokens=2, total_tokens=5)
            return ChatResult(generations=[ChatGeneration(message=answer)])

    gateway = LlmGateway(
        MemoryCredentialStore(),
        chat_factory=lambda _ep, stage, _key: AgentChat(stage=stage.stage, callback=None),
        config=config,
    )
    monkeypatch.setattr(qa_assembly, "LlmGateway", lambda *args, **kwargs: gateway)
    runtime = SimpleNamespace(config=config, service=lambda conn: object(), lease=None)
    runner = build_runner(Settings(data_dir=store.data_dir, config_dir=config.config_dir), runtime)
    try:
        result = runner.run_once("납품일과 단가는?")
        assert len(connections) == len(owners) == 2
        assert threading.get_ident() not in owners
        assert result.ledger.numbers == {1, 2}
        assert all(step.get("parallel") for step in result.process["steps"][:2])
        counts = store.writer.execute(
            "SELECT count(*), sum(input_tokens), sum(output_tokens) FROM ai_run"
        ).fetchone()
        assert tuple(counts) == (result.llm_calls, result.tokens.input, result.tokens.output)
        assert result.tokens == TokenUsage(result.llm_calls * 3, 0, result.llm_calls * 2)
    finally:
        runner.close()
        store.close()


def test_connection_timeout_without_turn_limit_stays_unavailable(tmp_path):
    store = open_store(tmp_path / "data", tmp_path / "config")

    def slow():
        raise TimeoutError("read timeout")

    gateway = LlmGateway(
        MemoryCredentialStore(),
        chat_factory=lambda *args: Chat(callback=slow),
        config=store.config,
        rate_limiter=Clock().limiter(),
    )
    with pytest.raises(LlmUnavailable):
        QaLlm(store, gateway, Lease()).call("qa_compact", [HumanMessage("질문")])
    store.close()


def test_usage_sums_every_saved_attempt_including_failures(tmp_path, monkeypatch):
    store = open_store(tmp_path / "data", tmp_path / "config")
    gateway = LlmGateway(
        MemoryCredentialStore(),
        chat_factory=lambda *args: Chat(callback=lambda: None),
        config=store.config,
    )

    def run_row(input_tokens, output_tokens, cached, status):
        return (
            "qa_compact",
            "ollama",
            "m",
            "v1",
            "{}",
            "t",
            "t",
            input_tokens,
            output_tokens,
            status,
            None,
            1,
            cached,
        )

    outcomes = [
        DetachedResult(
            [run_row(100, None, 40, "failed"), run_row(200, 7, None, "done")],
            LlmResult("완료", 0, "m", "ollama"),
        ),
        DetachedResult([run_row(50, 3, 0, "failed")], None, LlmUnavailable("연결 실패")),
    ]
    monkeypatch.setattr(
        gateway, "prepare", lambda *a, **k: SimpleNamespace(run_detached=lambda: outcomes.pop(0))
    )
    adapter = QaLlm(store, gateway)
    assert adapter.usage() == TokenUsage()
    adapter.call("qa_compact", [HumanMessage("질문")])
    with pytest.raises(LlmUnavailable):
        adapter.call("qa_compact", [HumanMessage("질문")])
    # 값이 없는 칸은 0으로 보고, 실패한 시도와 재시도도 모두 더한다.
    assert adapter.usage() == TokenUsage(350, 40, 10)
    total = store.writer.execute(
        "SELECT SUM(input_tokens),SUM(cached_input_tokens),SUM(output_tokens) FROM ai_run"
    ).fetchone()
    assert tuple(total) == (350, 40, 10)
    store.close()


def test_count_reports_each_attempt_with_num_ctx_to_open_sink(tmp_path):
    from contextlib import closing

    from mailmgr.features.qa import ports

    with closing(open_store(tmp_path / "data", tmp_path / "config")) as store:
        gateway = LlmGateway(MemoryCredentialStore(), config=store.config)
        adapter = QaLlm(store, gateway)
        rows = [
            ("qa_main", "ollama", "m", "v1", '{"num_ctx":8192}', "t", "t", 100, 5, "failed", None, 1, 32),
            ("qa_main", "ollama", "m", "v1", '{"num_ctx":8192}', "t", "t", 120, 7, "done", None, 2, 0),
        ]
        adapter._count(rows)
        assert ports.usage_sink.get() is None
        attempts = []
        token = ports.usage_sink.set(attempts)
        try:
            adapter._count(rows)
            adapter.add_usage(TokenUsage(999, 0, 0))
        finally:
            ports.usage_sink.reset(token)
        assert attempts == [
            ports.AttemptUsage(TokenUsage(100, 32, 5), 8192),
            ports.AttemptUsage(TokenUsage(120, 0, 7), 8192),
        ]


def test_time_left_becomes_wait_limit(tmp_path, monkeypatch):
    store = open_store(tmp_path / "data", tmp_path / "config")
    gateway = LlmGateway(
        MemoryCredentialStore(),
        chat_factory=lambda *args: Chat(callback=lambda: None),
        config=store.config,
    )
    save_stage(store.config, replace(load_stage(store.config, "qa_compact"), endpoint="ollama"))
    seen = []
    original = gateway.prepare

    def prepare(*args, **kwargs):
        seen.append(kwargs["wait_limit"])
        return original(*args, **kwargs)

    monkeypatch.setattr(gateway, "prepare", prepare)
    QaLlm(store, gateway, Lease()).call("qa_compact", [HumanMessage("질문")], time_left=3)
    assert 0 < seen[0] <= 3
    store.close()


@pytest.mark.parametrize("trace_on", [False, True])
def test_app_runner_assembly_privacy_and_trace(tmp_path, monkeypatch, caplog, trace_on):
    from mailmgr.app import qa as assembly
    from mailmgr.features.qa import trace

    monkeypatch.setenv("MAILMGR_QA_TRACE", "1" if trace_on else "0")
    store = open_store(tmp_path / "data", tmp_path / "config")
    replies = [
        AIMessage("", tool_calls=[dict(id="1", name="list_mails", args={"sender": "kim"})]),
        AIMessage(
            "",
            tool_calls=[
                dict(id="2", name="submit_answer", args=dict(answer="전체 0통입니다. [1]", not_found=[]))
            ],
        ),
        AIMessage('{"parts":[{"part":"몇 통인가","covered":true}]}'),
        AIMessage('{"units":[{"n":1,"supported":true}]}'),
    ]

    class AgentChat(BaseChatModel):
        @property
        def _llm_type(self):
            return "fake"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if messages[-1].text.startswith("분류할 자료이며"):
                # 질문 분류는 작업 스레드에서 메인과 동시에 불린다. 메인 응답 순서와 따로 답한다.
                return ChatResult(generations=[ChatGeneration(message=AIMessage('{"kind":"mail"}'))])
            return ChatResult(generations=[ChatGeneration(message=replies.pop(0))])

    class Runtime:
        config = store.config
        lease = Lease()

        def service(self, conn):
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                conn.execute("DELETE FROM setting WHERE 0")
            return object()

    gateway = LlmGateway(
        MemoryCredentialStore(),
        chat_factory=lambda *args: AgentChat(),
        config=store.config,
    )
    monkeypatch.setattr(assembly, "LlmGateway", lambda *args, **kwargs: gateway)
    activity = []
    runner = build_runner(
        Settings(data_dir=store.data_dir, config_dir=store.config.config_dir),
        Runtime(),
        activity=lambda: activity.append(1),
    )
    try:
        _, tid = runner.start(None, "비밀질문 몇 통인가요?")
        deadline = time.monotonic() + 5
        while runner.busy() and time.monotonic() < deadline:
            time.sleep(0.01)
        result = runner.status(tid)
        assert result["status"] == "done"
        assert "전체 0통" in result["answer_md"]
        assert len(activity) >= 5
        records = json.dumps(
            [dict(r) for r in store.writer.execute("SELECT * FROM ai_run")], ensure_ascii=False
        )
        assert "비밀질문" not in records + caplog.text and "전체 0통" not in records + caplog.text
        lines = trace.read(store.data_dir, tid)
        if trace_on:
            assert "비밀질문" in "".join(lines)
            # 질문 분류는 작업 스레드에서 먼저 끝날 수 있어 메인 호출 기록만 본다.
            models = [
                record
                for record in map(json.loads, lines)
                if record.get("kind") == "model"
                and record.get("stage") == "qa_main"
                and record.get("phase") == "end"
            ]
            assert models and models[0]["input"]["messages"][0]["type"] == "system"
            assert models[0]["input"]["tools"]
            # 실제 게이트웨이 시도 기록이 연결·모델·시각으로 남는다(메시지 원문 없이).
            assert models[0]["attempts"] and models[0]["attempts"][0]["model"]
        else:
            assert not lines
    finally:
        runner.close()
        store.close()


def test_app_judge_uses_gateway_records_run_without_content(tmp_path, monkeypatch, caplog):
    from mailmgr.app import qa as assembly

    store = open_store(tmp_path / "data", tmp_path / "config")
    replies = [
        '{"items":[{"expected":"3 dB","present":true}],"correct":true}',
        '{"items":[{"expected":"3 dB","present":false}],"correct":true}',
        "형식 아님",
        "형식 아님",
    ]
    seen = []

    class JudgeChat(BaseChatModel):
        @property
        def _llm_type(self):
            return "fake"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            seen.append(messages)
            return ChatResult(generations=[ChatGeneration(message=AIMessage(replies.pop(0)))])

    gateway = LlmGateway(
        MemoryCredentialStore(),
        chat_factory=lambda *args: JudgeChat(),
        config=store.config,
    )
    monkeypatch.setattr(assembly, "LlmGateway", lambda *args, **kwargs: gateway)
    lease = Lease()
    judge = assembly.build_judge(store.data_dir, store.config, lease).primary
    try:
        assert judge("비밀질문", ["3 dB"], "감쇠는 3dB") is True
        assert lease.models == ["gemma4:e4b"]
        assert "비밀질문" in seen[0][-1].content and "감쇠는 3dB" in seen[0][-1].content
        assert judge("비밀질문", ["3 dB"], "감쇠는 4dB") is False
        with pytest.raises(Exception):  # noqa: B017 — 재시도 뒤에도 형식이 틀리면 판정 실패
            judge("비밀질문", ["3 dB"], "답")
        rows = [dict(r) for r in store.writer.execute("SELECT * FROM ai_run")]
        assert {r["stage"] for r in rows} == {"qa_eval_judge"} and len(rows) == 4
        text = json.dumps(rows, ensure_ascii=False) + caplog.text
        assert "비밀질문" not in text and "3 dB" not in text and "감쇠" not in text
    finally:
        store.close()


def test_qa_explore_accepts_128k_and_retries_with_smaller_tool_history(tmp_path):
    store = open_store(tmp_path / "data", tmp_path / "config")
    try:
        stage = load_stage(store.config, "qa_explore")
        assert stage.num_ctx == 32_768
        remote = replace(
            load_endpoint(store.config, "ollama"),
            name="reader-remote",
            base_url="https://llm.example.invalid/v1",
        )
        save_endpoint(store.config, remote)
        save_stage(store.config, replace(stage, endpoint=remote.name, num_ctx=131_072))
        assert load_stage(store.config, "qa_explore").num_ctx == 131_072
        model = Limited(max_tokens=131_072, tokens_per_char=2.0)
        gateway = LlmGateway(MemoryCredentialStore(), chat_factory=model, config=store.config)
        llm = QaLlm(store, gateway)
        assert llm.input_chars("qa_explore") == int((131_072 - stage.max_tokens - 256) / 1.5)
        result = llm.call(
            "qa_explore", [HumanMessage("합성 요청"), ToolMessage("가" * 70_000, tool_call_id="x")]
        )
        assert result.status == "done" and result.attempts == 2
        assert model.sent[0] > 65_536 > model.sent[1]
    finally:
        store.close()


def test_runner_deps_carry_package_and_config_skills(tmp_path):
    # 2026-11-29 스킬: 조립이 패키지 스킬과 설정 폴더 스킬을 Deps.skills로 넘긴다(부 에이전트 범위도 같다).
    store = open_store(tmp_path / "data", tmp_path / "config")
    extra = store.config.path("skills/extra_one/SKILL.md")
    extra.parent.mkdir(parents=True)
    extra.write_text("---\nname: extra_one\ndescription: 시험용 스킬\n---\n본문\n", encoding="utf-8")

    class Runtime:
        config = store.config
        lease = Lease()

        def service(self, conn):
            return object()

    runner = build_runner(Settings(data_dir=store.data_dir, config_dir=store.config.config_dir), Runtime())
    try:
        deps = runner.deps_factory(store)
        assert [(s.name, s.invocation) for s in deps.skills] == [
            ("extra_one", "auto"),
            ("period_digest", "auto"),
            ("reply", "user"),
        ]
        assert deps.subagent_scope is not None
        with deps.subagent_scope() as worker:
            assert worker.skills == deps.skills
    finally:
        runner.close()
        store.close()


def test_main_and_explore_tool_calls_return_rejections_instead_of_resending(tmp_path, monkeypatch):
    from mailmgr.core.llm.tools import ToolSpec, ToolsUnsupported

    store = open_store(tmp_path / "data", tmp_path / "config")
    gateway = LlmGateway(
        MemoryCredentialStore(),
        chat_factory=lambda *args: Chat(callback=lambda: None),
        config=store.config,
    )
    spec = ToolSpec("count_mails", "센다", {"type": "object", "properties": {}})
    seen = {}
    original = gateway.prepare

    def prepare(stage, *args, **kwargs):
        seen.setdefault(stage, []).append(kwargs["reject_calls"])
        return original(stage, *args, **kwargs)

    monkeypatch.setattr(gateway, "prepare", prepare)
    llm = QaLlm(store, gateway, Lease())
    try:
        # 가짜 모델은 도구를 묶지 못한다. 게이트웨이에 넘긴 옵션만 본다.
        for stage, kwargs in (
            ("qa_main", dict(tools=[spec])),
            ("qa_main", dict(tools=[spec], max_tokens=256)),
            ("qa_explore", dict(tools=[spec])),
            ("qa_semantic_search", {}),
        ):
            with suppress(ToolsUnsupported):
                llm.call(stage, [HumanMessage("질문")], time_left=5, **kwargs)
    finally:
        store.close()
    assert seen == {"qa_main": [True, False], "qa_explore": [True], "qa_semantic_search": [False]}
