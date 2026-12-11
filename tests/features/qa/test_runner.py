import threading
import time
from dataclasses import replace

import pytest

from mailmgr.core.llm import load_endpoint, load_stage, save_endpoint, save_stage
from mailmgr.core.llm.gateway import LlmUnavailable, _evaluation_thread
from mailmgr.core.llm.tools import ToolsUnsupported
from mailmgr.features.qa import store as qa_store_module
from mailmgr.features.qa.runner import Busy, QaRunner
from mailmgr.features.qa.settings import AGENT_STAGES, Limits, qa_route, remote_routes, save_limits
from mailmgr.features.qa.skills import load_skills
from mailmgr.features.qa.verify import VerifyFailed

from .conftest import add_mail
from .fakes import setup, tool


def test_error_code_maps_budget_exhausted_to_timeout():
    from mailmgr.core.llm import gateway
    from mailmgr.features.qa.runner import error_code

    budget_error = getattr(gateway, "BudgetExhausted", LlmUnavailable)("한도")
    assert error_code(budget_error) == "timeout"


def wait_done(runner, tid):
    deadline = time.monotonic() + 5
    while runner.busy() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not runner.busy()
    return runner.status(tid)


def make_runner(store, deps, **kwargs):
    return QaRunner(store.data_dir, lambda _: deps, config=store.config, **kwargs)


@pytest.mark.parametrize("legacy", [True, False])
def test_runner_passes_mode_from_last_done_turn(qa_store, chat_db, monkeypatch, legacy):
    from langchain_core.messages import HumanMessage

    from mailmgr.features.qa import runner as execution
    from mailmgr.features.qa.domain.answer import compose_unsourced
    from mailmgr.features.qa.transcript import Transcript

    conn = chat_db.writer
    cid, first = qa_store_module.create_turn(conn, "/reply")
    previous = "Q1 " + "가" * 1100
    qa_store_module.finish_turn(
        conn, first, compose_unsourced(previous), mail_exists=lambda _: True, process={"mode": "reply"}
    )
    if not legacy:
        Transcript().append(conn, cid, first, [HumanMessage("새 질문: (대상을 지정하지 않음)")], [[]])
    _, failed = qa_store_module.create_turn(conn, "실패한 질문", conversation_id=cid)
    qa_store_module.fail_turn(conn, failed, "timeout")
    seen = {}
    actual = execution.run

    def capture(*args, **kwargs):
        seen.update(kwargs)
        return actual(*args, **kwargs)

    monkeypatch.setattr(execution, "run", capture)
    runner = make_runner(qa_store, setup(tool("submit_answer", answer="", not_found=[])))
    try:
        _, tid = runner.start(cid, "네")
        assert wait_done(runner, tid)["status"] == "done"
        assert seen["mode_before"] == "reply"
        assert seen["previous_answer"] == previous[:1000]
        assert bool(seen["transcript"]) is not legacy
    finally:
        runner.close()


def remote_stages(config):
    endpoint = replace(
        load_endpoint(config, "ollama"), name="qa-test-remote", base_url="http://127.0.0.1:8767/v1"
    )
    save_endpoint(config, endpoint)
    for name in AGENT_STAGES:
        save_stage(config, replace(load_stage(config, name), endpoint=endpoint.name))
    assert remote_routes(config) is not None


@pytest.fixture
def controlled_questions(qa_store, monkeypatch):
    from mailmgr.features.qa import runner as execution

    add_mail(qa_store.writer, 1)
    entered = {question: threading.Event() for question in ("first", "second", "cancelled")}
    release = {question: threading.Event() for question in entered}
    activity = []
    routes = {}
    original = execution.run

    def run(question, *args, **kwargs):
        kwargs["progress"](question)
        kwargs["event"]({"type": "stage", "node": f"private-{question}"})
        entered[question].set()
        assert release[question].wait(5)
        routes[question] = qa_route(qa_store.config, "qa_inquiry")[1].name
        return original(question, *args, **kwargs)

    monkeypatch.setattr(execution, "run", run)
    runner = QaRunner(
        qa_store.data_dir,
        lambda _: setup(tool("list_mails"), tool("submit_answer", answer="", not_found=[])),
        config=qa_store.config,
        activity=lambda: activity.append(1),
    )
    try:
        yield runner, entered, release, activity, routes
    finally:
        for event in release.values():
            event.set()
        runner.close()


def test_two_remote_conversations_run_concurrently(qa_store, monkeypatch):
    from mailmgr.features.qa import runner as execution

    remote_stages(qa_store.config)
    add_mail(qa_store.writer, 1)
    barrier = threading.Barrier(3, timeout=5)
    original = execution.run
    activity = []

    def run(*args, **kwargs):
        barrier.wait()
        return original(*args, **kwargs)

    monkeypatch.setattr(execution, "run", run)
    runner = QaRunner(
        qa_store.data_dir,
        lambda _: setup(tool("list_mails"), tool("submit_answer", answer="", not_found=[])),
        config=qa_store.config,
        activity=lambda: activity.append(1),
    )
    try:
        with runner.reserve_evaluation():
            _, first = runner.start(None, "first")
            _, second = runner.start(None, "second")
            barrier.wait()
        assert wait_done(runner, first)["status"] == runner.status(second)["status"] == "done"
        assert not activity
    finally:
        barrier.abort()
        runner.close()


def test_local_stage_runs_exclusively(qa_store, controlled_questions):
    remote_stages(qa_store.config)
    config = qa_store.config
    endpoint = replace(
        load_endpoint(config, "ollama"), name="qa-test-local", base_url="http://localhost:11434/v1"
    )
    save_endpoint(config, endpoint)
    save_stage(config, replace(load_stage(config, "qa_inquiry"), endpoint=endpoint.name))
    assert remote_routes(config) is None
    runner, entered, release, activity, routes = controlled_questions
    _, first = runner.start(None, "first")
    assert entered["first"].wait(3)
    _, second = runner.start(None, "second")
    assert runner.status(second)["stage"] == "queued"
    assert not entered["second"].is_set()
    release["first"].set()
    assert entered["second"].wait(3)
    assert runner.status(first)["status"] == "done"
    assert activity
    release["second"].set()
    assert wait_done(runner, second)["status"] == "done"
    assert set(routes.values()) == {endpoint.name}

    # 진행 중인 원격 실행은 로컬로 바뀐 연결을 그 실행이 끝날 때까지 쓰지 않는다.
    remote_stages(config)
    entered["first"].clear()
    release["first"].clear()
    _, first = runner.start(None, "first")
    assert entered["first"].wait(3)
    save_stage(config, replace(load_stage(config, "qa_inquiry"), endpoint=endpoint.name))
    release["first"].set()
    assert wait_done(runner, first)["status"] == "done"
    assert routes["first"] == "qa-test-remote"


def test_over_limit_queues_and_runs_later(qa_store, controlled_questions):
    remote_stages(qa_store.config)
    # 첫 실행이 진행 중일 때 대기열에 두 요청을 넣는다.
    qa_store.config.update_yaml(
        "settings.yaml", lambda doc: doc.setdefault("qa", {}).update(max_concurrent=1)
    )
    runner, entered, release, _, _ = controlled_questions
    runner.start(None, "first")
    assert entered["first"].wait(3)
    _, second = runner.start(None, "second")
    cid, cancelled = runner.start(None, "cancelled")
    assert (runner.status(second)["status"], runner.status(second)["stage"]) == ("running", "queued")
    assert runner.status(cancelled)["stage"] == "queued"
    with pytest.raises(Busy):
        runner.start(cid, "중복")
    assert runner.stop(cancelled)
    assert runner.status(cancelled)["status"] == "stopped"
    release["first"].set()
    assert entered["second"].wait(3)
    assert not entered["cancelled"].is_set()
    release["second"].set()
    assert wait_done(runner, second)["status"] == "done"


def test_status_and_stop_address_each_execution(qa_store, controlled_questions):
    remote_stages(qa_store.config)
    runner, entered, release, _, _ = controlled_questions
    _, first = runner.start(None, "first")
    _, second = runner.start(None, "second")
    assert entered["first"].wait(3) and entered["second"].wait(3)
    one, two = runner.status(first), runner.status(second)
    assert one["stage"] == "first" and two["stage"] == "second"
    assert "private-first" not in {item.get("node") for item in two["events"]}
    assert "private-second" not in {item.get("node") for item in one["events"]}
    assert runner.stop(first)
    assert runner.status(first)["status"] == "stopped"
    assert runner.status(second)["status"] == "running"
    release["first"].set()
    release["second"].set()
    assert wait_done(runner, second)["status"] == "done"


@pytest.mark.parametrize("ending", ["done", "stopped", "failed"])
def test_finished_turn_keeps_last_main_context(qa_store, chat_db, monkeypatch, ending):
    from mailmgr.features.qa import ports
    from mailmgr.features.qa import runner as runner_module

    ready, release = threading.Event(), threading.Event()
    original = runner_module.run

    def run(*args, **kwargs):
        observe = kwargs["observe_context"]
        observe(ports.MainContext(100, 8192, 200))
        observe(ports.MainContext(900, 8192, 1800))
        ready.set()
        assert release.wait(timeout=5)
        if ending == "failed":
            raise RuntimeError("synthetic")
        return original(*args, **kwargs)

    monkeypatch.setattr(runner_module, "run", run)
    runner = make_runner(qa_store, setup(tool("submit_answer", answer="", not_found=[])))
    expected = {"tokens": 900, "limit": 8192}
    try:
        _, tid = runner.start(None, "질문")
        assert ready.wait(timeout=5)
        assert runner.status(tid)["context"] == expected
        if ending == "stopped":
            assert runner.stop(tid)
        release.set()
        assert wait_done(runner, tid)["status"] == ending
        assert qa_store_module.get_turn(chat_db.writer, tid)["context"] == expected
    finally:
        release.set()
        runner.close()


@pytest.mark.parametrize("ending", ["done", "stopped", "failed"])
def test_turn_keeps_tool_choice_from_start(qa_store, chat_db, monkeypatch, ending):
    from mailmgr.features.qa import runner as runner_module
    from mailmgr.features.qa.settings import load_tool_choice

    ready, release = threading.Event(), threading.Event()
    original = runner_module.run
    config = qa_store.config
    config.set("qa.agents.qa_main", {"disabled_tools": ["list_mails"], "disabled_skills": ["period_digest"]})

    def run(*args, **kwargs):
        ready.set()
        assert release.wait(5)
        if ending == "failed":
            raise RuntimeError("synthetic")
        return original(*args, **kwargs)

    monkeypatch.setattr(runner_module, "run", run)
    runner = QaRunner(
        qa_store.data_dir,
        lambda _: replace(
            setup(tool("submit_answer", answer="", not_found=[])), tools=load_tool_choice(config)
        ),
        config=config,
    )
    expected = {"qa_main": ["list_mails"], "skills": ["period_digest"]}
    try:
        _, tid = runner.start(None, "질문")
        assert ready.wait(5)
        assert runner.status(tid)["process"]["disabled"] == expected
        config.set("qa.agents.qa_main", {})
        if ending == "stopped":
            assert runner.stop(tid)
        release.set()
        assert wait_done(runner, tid)["status"] == ending
        assert qa_store_module.get_turn(chat_db.writer, tid)["process"]["disabled"] == expected
        if ending == "done":
            _, next_tid = runner.start(None, "다음 질문")
            assert "disabled" not in wait_done(runner, next_tid)["process"]
    finally:
        release.set()
        runner.close()


@pytest.mark.parametrize("interactive", [False, True])
@pytest.mark.parametrize(
    ("allowed", "setting", "expected"), [(True, "auto", True), (True, "off", False), (False, "auto", False)]
)
def test_runner_passes_parallel_flag(qa_store, monkeypatch, interactive, allowed, setting, expected):
    from mailmgr.features.qa import runner as runner_module

    calls, checks = [], []
    original = runner_module.run

    def check_connection():
        checks.append(allowed)
        return allowed

    def run(question, history, *, parallel, **kwargs):
        calls.append((parallel, _evaluation_thread.get() is threading.current_thread()))
        return original(question, history, parallel=parallel, **kwargs)

    monkeypatch.setattr(runner_module, "run", run)
    save_limits(qa_store.config, Limits(parallel_subagents=setting))
    deps = setup(tool("submit_answer", answer="", not_found=[]))
    runner = make_runner(qa_store, deps, parallel_allowed=check_connection)
    try:
        if interactive:
            _, tid = runner.start(None, "테스트 질문")
            assert wait_done(runner, tid)["status"] == "done"
        else:
            assert runner.run_once("테스트 질문").answer.outcome == "unknown"
    finally:
        runner.close()
    assert calls == [(expected, expected)]
    assert checks == ([allowed] if setting == "auto" else [])


def test_start_running_then_done(qa_store):
    activity = []
    runner = make_runner(
        qa_store, setup(tool("submit_answer", answer="", not_found=[])), activity=lambda: activity.append(1)
    )
    cid, tid = runner.start(None, "질문")
    result = wait_done(runner, tid)
    assert result["status"] == "done" and result["conversation_id"] == cid
    assert result["outcome"] == "unknown" and result["elapsed_s"] >= 0
    assert len(activity) >= 5
    runner.close()


def test_direct_skill_activation_is_saved_before_the_main_model_call(qa_store):
    deps = setup(tool("submit_answer", answer="어떤 메일에 답장할까요?", not_found=[]))
    runner = make_runner(qa_store, replace(deps, skills=load_skills()))
    try:
        _, tid = runner.start(None, "/reply 납품 메일")
        result = wait_done(runner, tid)
        events = result["events"]
        (skill,) = [event for event in events if event["type"] == "skill_activated"]
        main = next(
            event for event in events if event["type"] == "model_start" and event["stage"] == "qa_main"
        )
        assert skill["name"] == "reply" and skill["seq"] < main["seq"]
        assert "text" not in skill
    finally:
        runner.close()


def test_same_conversation_busy_and_progress_visible(qa_store):
    entered, release = threading.Event(), threading.Event()
    deps = setup(
        tool("submit_answer", answer="", not_found=[]), after_call=lambda: (entered.set(), release.wait(5))
    )
    runner = make_runner(qa_store, deps)
    cid, tid = runner.start(None, "질문")
    assert entered.wait(2)
    try:
        assert runner.status(tid)["stage"] == "agent"
        with pytest.raises(Busy):
            runner.start(cid, "두번째")
        with pytest.raises(Busy):
            runner.run_once("평가", [])
    finally:
        release.set()
        wait_done(runner, tid)
        runner.close()


@pytest.mark.timing
def test_stop_marks_stopped_and_discards_late_result(qa_store, monkeypatch):
    from mailmgr.features.qa import trace

    monkeypatch.setenv("MAILMGR_QA_TRACE", "1")
    entered, release = threading.Event(), threading.Event()
    deps = setup(
        tool("submit_answer", answer="", not_found=[]), after_call=lambda: (entered.set(), release.wait(5))
    )
    runner = make_runner(qa_store, deps)
    _, tid = runner.start(None, "질문")
    assert entered.wait(2)
    started = time.monotonic()
    runner.stop(tid)
    assert time.monotonic() - started < 1
    assert runner.status(tid)["status"] == "stopped"
    trace.remove(qa_store.data_dir, [tid])
    release.set()
    assert wait_done(runner, tid)["answer_md"] is None
    assert not trace.read(qa_store.data_dir, tid)
    runner.close()


def test_retry_reruns_same_turn(chat_db, qa_store):
    deps = setup(ToolsUnsupported("비밀 질문"), tool("submit_answer", answer="", not_found=[]))
    runner = make_runner(qa_store, deps)
    cid, tid = runner.start(None, "질문")
    assert wait_done(runner, tid)["error"] == "tools_unsupported"
    assert runner.retry(tid) == (cid, tid)
    assert wait_done(runner, tid)["status"] == "done"
    assert chat_db.writer.execute("SELECT count(*) FROM qa_turn").fetchone()[0] == 1
    runner.close()


def test_interrupted_turns_failed_on_startup(chat_db, qa_store):
    _, tid = qa_store_module.create_turn(chat_db.writer, "중단 질문")
    runner = make_runner(qa_store, setup())
    assert runner.status(tid)["error"] == "interrupted"
    runner.close()


@pytest.mark.parametrize(
    "error,code",
    [
        (LlmUnavailable("비밀 질문"), "llm_unavailable"),
        (ToolsUnsupported("비밀 질문"), "tools_unsupported"),
        (RuntimeError("비밀 답변"), "internal"),
        (VerifyFailed(), "verify_failed"),
        (TimeoutError("비밀 답변"), "timeout"),
    ],
)
def test_errors_map_to_code_without_message(qa_store, caplog, error, code):
    runner = make_runner(qa_store, setup(error))
    _, tid = runner.start(None, "비밀 질문")
    result = wait_done(runner, tid)
    assert result["error"] == code and result["answer_md"] is None
    assert "비밀" not in caplog.text
    runner.close()


def test_failure_logs_type_and_location_without_message(qa_store, caplog):
    """원인을 다른 PC에서도 찾을 수 있게 예외 종류·위치는 서버 로그 형식으로 남기고 메시지는 남기지 않는다."""
    import json

    from mailmgr.app.log_formatter import SafeFormatter

    def wrapped():
        try:
            raise OSError("비밀 원인")
        except OSError as inner:
            raise KeyError("비밀 답변") from inner

    runner = make_runner(qa_store, setup(lambda messages: wrapped()))
    with caplog.at_level("WARNING", logger="mailmgr.features.qa.runner"):
        _, tid = runner.start(None, "비밀 질문")
        assert wait_done(runner, tid)["error"] == "internal"
    runner.close()
    records = [r for r in caplog.records if getattr(r, "safe_event", None) == "qa_turn_failed"]
    assert len(records) == 1 and records[0].exc_info is None
    value = json.loads(SafeFormatter().format(records[0]))
    assert value["turn_id"] == tid and value["category"] == "internal"
    assert value["exception_type"] == "KeyError" and value["causes"] == "OSError"
    assert "test_runner.py:" in value["stack_summary"]
    assert "비밀" not in caplog.text


def test_verify_failure_reason_reaches_end_event_and_log(qa_store, caplog):
    import json

    from mailmgr.app.log_formatter import SafeFormatter

    runner = make_runner(qa_store, setup(VerifyFailed("connection")))
    with caplog.at_level("WARNING", logger="mailmgr.features.qa.runner"):
        _, tid = runner.start(None, "질문")
        result = wait_done(runner, tid)
    runner.close()
    assert result["error"] == "verify_failed"
    (end,) = [e for e in result["process"]["events"] if e["type"] == "end"]
    assert end == {**end, "status": "failed", "error": "verify_failed", "detail": "connection"}
    records = [r for r in caplog.records if getattr(r, "safe_event", None) == "qa_turn_failed"]
    assert json.loads(SafeFormatter().format(records[0]))["detail"] == "connection"


def test_failure_without_reason_has_no_detail(qa_store):
    runner = make_runner(qa_store, setup(RuntimeError("비밀")))
    _, tid = runner.start(None, "질문")
    result = wait_done(runner, tid)
    runner.close()
    (end,) = [e for e in result["process"]["events"] if e["type"] == "end"]
    assert "detail" not in end


def test_failure_traceback_goes_to_trace_only_when_enabled(qa_store, monkeypatch):
    from mailmgr.features.qa import trace

    monkeypatch.setenv("MAILMGR_QA_TRACE", "1")
    runner = make_runner(qa_store, setup(KeyError("비밀 답변")))
    _, tid = runner.start(None, "질문")
    wait_done(runner, tid)
    runner.close()
    lines = [line for line in trace.read(qa_store.data_dir, tid) if '"kind": "error"' in line]
    assert len(lines) == 1 and "KeyError" in lines[0] and "비밀 답변" in lines[0]


def test_source_gone_fails_turn(qa_store, chat_db):
    deps = setup(
        tool("list_mails"),
        tool("submit_answer", answer="1통입니다. [1]", not_found=[]),
        {"units": [{"n": 1, "supported": True}]},
    )
    # 조회 근거 자체는 메일을 요구하지 않는다. 목록 근거의 없어진 메일은 실패한다.
    deps.llm.responses[0] = tool("list_mails")
    runner = make_runner(qa_store, deps)
    cid, tid = runner.start(None, "몇 통?")
    assert wait_done(runner, tid)["error"] == "source_gone"
    assert not chat_db.writer.execute("SELECT 1 FROM qa_message WHERE conversation_id=?", (cid,)).fetchone()
    assert not chat_db.writer.execute("SELECT 1 FROM qa_ledger WHERE conversation_id=?", (cid,)).fetchone()
    runner.close()


def test_run_once_does_not_store_conversation(chat_db, qa_store):
    runner = make_runner(qa_store, setup(tool("submit_answer", answer="", not_found=[])))
    assert runner.run_once("평가", []).answer.outcome == "unknown"
    assert chat_db.writer.execute("SELECT count(*) FROM qa_turn").fetchone()[0] == 0
    runner.close()


def test_final_answer_checks_current_read_visibility(qa_store):
    add_mail(qa_store.writer, 1)
    deps = setup(
        tool("list_mails"),
        tool("submit_answer", answer="메일입니다. [2]", not_found=[]),
        {"units": [{"n": 1, "supported": True}]},
        after_call=None,
    )

    def disappear():
        if len(deps.llm.calls) == 3:
            deps.read.mails.clear()

    deps.llm.after_call = disappear
    runner = make_runner(qa_store, deps)
    _, tid = runner.start(None, "질문")
    assert wait_done(runner, tid)["error"] == "source_gone"
    runner.close()


def test_grace_watchdog_marks_timeout_without_waiting_for_model(qa_store, monkeypatch):
    from mailmgr.features.qa import runner as module

    entered, release = threading.Event(), threading.Event()

    class ImmediateTimer:
        def __init__(self, interval, callback, args):
            self.callback, self.args = callback, args

        def start(self):
            pass

        def cancel(self):
            pass

    monkeypatch.setattr(module, "Timer", ImmediateTimer)
    deps = setup(
        tool("submit_answer", answer="", not_found=[]), after_call=lambda: (entered.set(), release.wait(5))
    )
    runner = make_runner(qa_store, deps)
    _, tid = runner.start(None, "질문")
    assert entered.wait(2)
    try:
        running = runner._turn_request(tid)
        assert running is not None
        runner._timeout(running)
        assert runner.status(tid)["error"] == "timeout"
        assert runner.status(tid)["answer_md"] is None
    finally:
        release.set()
        wait_done(runner, tid)
        runner.close()
