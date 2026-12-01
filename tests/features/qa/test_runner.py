import threading
import time

import pytest

from mailmgr.core.llm.gateway import LlmResult, LlmUnavailable, _evaluation_thread
from mailmgr.core.llm.tools import ToolsUnsupported
from mailmgr.features.qa import store as qa_store_module
from mailmgr.features.qa.domain.answer import Answer
from mailmgr.features.qa.runner import Busy, QaRunner
from mailmgr.features.qa.settings import Limits, save_limits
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


def test_second_start_raises_busy_and_progress_visible(qa_store):
    entered, release = threading.Event(), threading.Event()
    deps = setup(
        tool("submit_answer", answer="", not_found=[]), after_call=lambda: (entered.set(), release.wait(5))
    )
    runner = make_runner(qa_store, deps)
    _, tid = runner.start(None, "질문")
    assert entered.wait(2)
    try:
        assert runner.status(tid)["stage"] == "agent"
        with pytest.raises(Busy):
            runner.start(None, "두번째")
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


def test_summary_saved_with_final_answer(chat_db, qa_store):
    cid = None
    for i in range(4):
        cid, tid = qa_store_module.create_turn(chat_db.writer, f"이전 질문 {i}", conversation_id=cid)
        qa_store_module.finish_turn(
            chat_db.writer,
            tid,
            Answer("이전 답변 " * 160, (), (), "answered", 0),
            mail_exists=lambda mid: (
                qa_store.writer.execute("SELECT 1 FROM mail WHERE id=?", (mid,)).fetchone() is not None
            ),
        )
    deps = setup(
        LlmResult("메일 42의 이전 대화 요약", 1, "fake", "fake"),
        # 묶어 세기는 메일 줄을 근거에 남기지 않아 시험 저장소에 메일이 없어도 된다.
        tool("list_mails", group_by="date"),
        tool("submit_answer", answer="", not_found=[]),
        tool("list_mails", group_by="date"),
        tool("submit_answer", answer="", not_found=[]),
        input_chars=18500,  # 메인 도구 설명을 포함해 요약 전은 70%를 넘고, 요약 뒤에는 70% 이하다.
    )
    runner = make_runner(qa_store, deps)
    _, tid = runner.start(cid, "이어 질문")
    assert wait_done(runner, tid)["status"] == "done"
    conversation = qa_store_module.get_conversation(chat_db.writer, cid)
    assert conversation["summary"] == "메일 42의 이전 대화 요약"
    assert conversation["summary_upto_seq"] == 3
    _, tid = runner.start(cid, "다음 질문")
    assert wait_done(runner, tid)["status"] == "done"
    assert sum(stage == "qa_compact" for stage, _, _, _ in deps.llm.calls) == 1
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
        runner._timeout(runner._active)
        assert runner.status(tid)["error"] == "timeout"
        assert runner.status(tid)["answer_md"] is None
    finally:
        release.set()
        wait_done(runner, tid)
        runner.close()
