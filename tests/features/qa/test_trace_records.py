"""턴 상세 기록(v2) 줄과 실패 코드: 가짜 모델로 메인·서브 에이전트·sh·제출 뒤 처리·실패를 확인한다."""

import json
from pathlib import Path

import httpx
import pytest

from mailmgr.core.llm.gateway import BudgetExhausted, ContextOverflow, InvalidResponse, LlmUnavailable
from mailmgr.core.llm.rate_limit import RateLimited
from mailmgr.core.llm.tools import ToolsUnsupported
from mailmgr.features.qa import trace
from mailmgr.features.qa.compact import ContextFull
from mailmgr.features.qa.failure import FAILURE_CODES, classify, model_code
from mailmgr.features.qa.graph import run
from mailmgr.features.qa.verify import VerifyFailed

from .fakes import BODY, setup, tool
from .test_runner import make_runner, wait_done


class _Status(Exception):
    def __init__(self, code):
        super().__init__("본문에 메일 글이 있을 수 있는 메시지")
        self.status_code = code


def _wrapped(outer, inner):
    outer.__cause__ = inner
    return outer


@pytest.mark.parametrize(
    ("error", "code", "cause"),
    [
        (_wrapped(LlmUnavailable("nvidia 연결 실패"), _Status(504)), "model.http_5xx", "HTTP 504"),
        (_wrapped(LlmUnavailable("nvidia 연결 실패"), _Status(401)), "model.http_4xx", "HTTP 401"),
        (_wrapped(LlmUnavailable("연결"), httpx.ConnectError("x")), "model.connection", "ConnectError"),
        (RateLimited("요청 한도"), "model.rate_limited", "요청 한도"),
        (_wrapped(BudgetExhausted("t"), httpx.ReadTimeout("x")), "model.call_timeout", "ReadTimeout"),
        (InvalidResponse("출력 한도에 도달함"), "model.output_limit", "출력 한도에 도달함"),
        (InvalidResponse("빈 응답"), "model.invalid_response", "빈 응답"),
        (InvalidResponse("메일 비밀 글"), "model.invalid_response", "InvalidResponse"),
        (ContextOverflow("context_full"), "model.context_overflow", "문맥 길이 초과"),
        (ContextFull("x"), "model.context_overflow", "문맥 길이 초과"),
        (ToolsUnsupported("x"), "model.tools_unsupported", "도구 호출 미지원"),
        (ValueError("형식"), "model.invalid_response", "ValueError"),
        (KeyError("x"), "internal.exception", "KeyError"),
    ],
)
def test_model_code_names_cause_without_message(error, code, cause):
    found, text, _ = model_code(error)
    assert (found, text) == (code, cause)
    assert found in FAILURE_CODES and "메일" not in text and "메시지" not in text


@pytest.mark.parametrize(
    ("error", "error_code", "span", "code"),
    [
        (VerifyFailed("connection"), "verify_failed", "m3", "verify.connection"),
        (VerifyFailed("too_long"), "verify_failed", "m3", "verify.too_long"),
        (VerifyFailed(""), "verify_failed", None, "verify.unknown"),
        (TimeoutError("qa_budget"), "timeout", "t:main-1-0", "turn.time_limit"),
        (TimeoutError("compact_failed"), "timeout", None, "compact.failed"),
        (KeyError("x"), "internal", "t:main-1-0", "tool.exception"),
        (KeyError("x"), "internal", None, "internal.exception"),
        (RuntimeError("x"), "source_gone", None, "turn.source_gone"),
    ],
)
def test_classify_turn_failures(error, error_code, span, code):
    failure = classify(error, error_code, span=span, last_ok_span="m1")
    assert failure.code == code and failure.code in FAILURE_CODES
    assert failure.error == error_code and failure.last_ok_span == "m1"


def test_model_failure_keeps_http_status_of_failed_call():
    inner = _wrapped(LlmUnavailable("연결"), _Status(503))
    failure = classify(inner, "llm_unavailable", stage="qa_explore", span="m4", span_exception=inner)
    assert (failure.code, failure.stage, failure.span, failure.http_status) == (
        "model.http_5xx",
        "qa_explore",
        "m4",
        503,
    )
    assert failure.cause == "HTTP 503"


def test_turn_records_link_main_subagent_sh_and_checks():
    deps = setup(
        tool("explore", task="앞 메일 내용", start_from=[1]),
        tool("sh", command="cat mails/2026-11/m-000001.md"),
        tool("report", quotes=[{"source": 2, "quote": BODY}], note=""),
        tool("submit_answer", answer="납품 일정입니다. [2]", not_found=[]),
        {"units": [{"n": 1, "supported": True}]},
    )
    records = []
    history = [
        {
            "seq": 1,
            "status": "done",
            "question": "앞",
            "answer_md": "앞 답",
            "citations": [{"number": 1, "mail_id": 1}],
        }
    ]
    run("그 메일은?", history, deps=deps, trace=records.append)

    def ends(kind):
        return [r for r in records if r.get("kind") == kind and r.get("phase") == "end"]

    starts = {r["span"] for r in records if r.get("phase") == "start"}
    assert starts == {r["span"] for r in records if r.get("phase") == "end"}  # 모든 호출이 끝 줄을 가진다
    main = [r for r in ends("model") if r["stage"] == "qa_main"]
    assert main[0]["span"] == "m1" and main[0]["parent"] == "turn"
    assert main[0]["output"]["tool_calls"][0]["name"] == "explore"
    (explore,) = [r for r in ends("tool") if r["name"] == "explore"]
    assert explore["parent"] == "m1" and explore["span"].startswith("t:")
    sh = [r for r in ends("step") if r["name"] == "sh"]
    assert (
        sh and sh[0]["agent"] == "explore" and sh[0]["input"] == {"command": "cat mails/2026-11/m-000001.md"}
    )
    assert sh[0]["output"]["exit_status"] == 0 and BODY[:10] in sh[0]["output"]["text"]
    explore_models = [r for r in ends("model") if r["stage"] == "qa_explore"]
    steps = {r["span"]: r for r in ends("step")}
    assert explore_models and all(steps[m["parent"]]["parent"] == explore["span"] for m in explore_models)
    assert sh[0]["parent"] == explore["span"]
    (verify,) = [r for r in ends("check") if r["name"] == "verify"]
    assert verify["kept"] == 1 and verify["removed"] == []
    (verify_model,) = [r for r in ends("model") if r["stage"] == "qa_verify"]
    assert verify_model["parent"] == verify["span"]


def test_failed_turn_stores_failure_and_trace_end_summary(qa_store, monkeypatch):
    monkeypatch.setenv("MAILMGR_QA_TRACE", "1")
    error = _wrapped(LlmUnavailable("nvidia 연결 실패"), _Status(502))
    runner = make_runner(qa_store, setup(tool("calculate", expression="1+1"), error))
    _, tid = runner.start(None, "질문")
    turn = wait_done(runner, tid)
    runner.close()
    failure = turn["failure"]
    assert turn["error"] == "llm_unavailable"
    assert failure["code"] == "model.http_5xx" and failure["stage"] == "qa_main" and failure["span"] == "m2"
    assert failure["cause"] == "HTTP 502" and failure["http_status"] == 502
    assert failure["last_ok_span"] == "t:main-1-0"
    (end_event,) = [e for e in turn["process"]["events"] if e["type"] == "end"]
    assert end_event["failure"] == failure
    index = trace.read_index(qa_store.data_dir, tid)
    assert index is not None and index["status"] == "failed" and index["failure"] == failure
    records = index["records"]
    assert records[0]["kind"] == "turn_start" and records[-1]["kind"] == "end"
    (error_line,) = [r for r in records if r["kind"] == "error"]
    assert error_line["span"] == "m2" and error_line["traceback"]["chars"] > 0
    (failed_model,) = [r for r in records if r.get("span") == "m2" and r.get("phase") == "end"]
    assert failed_model["status"] == "failed" and failed_model["error"]["http_status"] == 502
    span = trace.read_span(qa_store.data_dir, tid, "m2")
    assert span is not None and [(r["kind"], r.get("phase")) for r in span["records"]] == [
        ("model", "start"),
        ("model", "end"),
        ("error", None),
    ]
    assert "nvidia 연결 실패" in json.dumps(span, ensure_ascii=False)


def test_eval_failed_mode_keeps_only_failed_question_trace(qa_store, monkeypatch):
    from mailmgr.features.qa.runner import failure_of, trace_path_of
    from mailmgr.features.qa.transcript import EvaluationHistory

    monkeypatch.setenv("MAILMGR_QA_TRACE", "failed")
    runner = make_runner(qa_store, setup(tool("submit_answer", answer="", not_found=[])))
    history = EvaluationHistory()
    history.trace_key = "Q-01-t1"
    runner.run_once("첫 질문", history)
    runner.close()
    assert not list(trace.directory(qa_store.data_dir).glob("eval/*/*.jsonl"))
    runner = make_runner(qa_store, setup(KeyError("비밀")))
    failed = EvaluationHistory()
    failed.trace_key = "Q-02-t1"
    with pytest.raises(KeyError) as caught:
        runner.run_once("둘째 질문", failed)
    runner.close()
    assert failure_of(caught.value)["code"] == "internal.exception"
    path = trace_path_of(caught.value)
    assert path is not None and "Q-02-t1" in path
    lines = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]
    assert lines[-1]["kind"] == "end" and lines[-1]["failure"]["code"] == "internal.exception"


def test_source_gone_turn_removes_trace(qa_store, chat_db, monkeypatch):
    monkeypatch.setenv("MAILMGR_QA_TRACE", "1")
    deps = setup(
        tool("list_mails"),
        tool("submit_answer", answer="1통입니다. [1]", not_found=[]),
        {"units": [{"n": 1, "supported": True}]},
    )
    runner = make_runner(qa_store, deps)
    _, tid = runner.start(None, "몇 통?")
    turn = wait_done(runner, tid)
    runner.close()
    assert turn["error"] == "source_gone" and turn["failure"]["code"] == "turn.source_gone"
    assert trace.read_index(qa_store.data_dir, tid) is None


def test_interrupted_turn_gets_end_line_on_restart(qa_store, chat_db):
    from mailmgr.features.qa import store as persistence

    _, tid = persistence.create_turn(chat_db.writer, "질문")
    recorder = trace.Recorder(trace.turn_path(qa_store.data_dir, tid), "on")
    recorder.record(dict(kind="model", phase="end", span="m1", parent="turn", stage="qa_main", status="done"))
    recorder.record(dict(kind="model", phase="start", span="m2", parent="turn", stage="qa_main"))
    runner = make_runner(qa_store, setup())
    turn = runner.status(tid)
    runner.close()
    assert turn["error"] == "interrupted"
    assert turn["failure"]["code"] == "turn.interrupted" and turn["failure"]["last_ok_span"] == "m1"
    index = trace.read_index(qa_store.data_dir, tid)
    assert index is not None and index["failure"]["code"] == "turn.interrupted"


def test_fake_key_never_reaches_trace_file(qa_store, monkeypatch):
    """모델이 키를 되읊거나 오류 메시지에 키가 섞여도 파일에는 남지 않는다."""
    monkeypatch.setenv("MAILMGR_QA_TRACE", "1")
    key = "fake-key-ZXCV-0123456789"
    deps = setup(
        tool("calculate", expression=f"1+1  # {key}"),
        _wrapped(LlmUnavailable(f"Authorization: Bearer {key}"), _Status(401)),
    )
    deps.llm.secret_values = lambda: [key]
    runner = make_runner(qa_store, deps)
    _, tid = runner.start(None, f"질문 {key}")
    turn = wait_done(runner, tid)
    runner.close()
    assert turn["failure"]["code"] == "model.http_4xx"
    (path,) = trace.directory(qa_store.data_dir).glob(f"*/turn-{tid}.jsonl")
    text = path.read_text(encoding="utf-8")
    assert key not in text and "ZXCV-0123456789" not in text
    assert key not in json.dumps(turn["failure"])


def test_trace_write_failure_does_not_stop_question(qa_store, monkeypatch):
    monkeypatch.setenv("MAILMGR_QA_TRACE", "1")

    def broken(self, entry):
        raise OSError("디스크 가득 참")

    monkeypatch.setattr(trace.Recorder, "_write_line", broken)
    runner = make_runner(qa_store, setup(tool("submit_answer", answer="", not_found=[])))
    _, tid = runner.start(None, "질문")
    turn = wait_done(runner, tid)
    runner.close()
    assert turn["status"] == "done" and turn["failure"] is None
    assert turn["events"][-1]["type"] == "end"
    assert trace.read_index(qa_store.data_dir, tid) is None


def _trace_bytes(data_dir):
    return sum(p.stat().st_size for p in trace.directory(data_dir).glob("*/turn-*.jsonl"))


def test_long_running_server_keeps_trace_folder_under_cap(qa_store, monkeypatch):
    """서버를 다시 켜지 않고 턴을 이어 기록해도 폴더가 상한을 넘지 않는다(10분 정리 간격과 별개로)."""
    monkeypatch.delenv("MAILMGR_QA_TRACE", raising=False)
    turns = 6
    runner = make_runner(qa_store, setup(*[tool("submit_answer", answer="", not_found=[])] * turns))
    runner.trace_prune_every = 3600.0
    _, first = runner.start(None, "질문 0")
    wait_done(runner, first)
    one = _trace_bytes(qa_store.data_dir)
    assert one > 0
    runner.trace_max_total = int(one * 2.5)
    last = first
    for n in range(1, turns):
        _, last = runner.start(None, f"질문 {n}")
        wait_done(runner, last)
        assert _trace_bytes(qa_store.data_dir) <= runner.trace_max_total
    runner.close()
    assert trace.read_index(qa_store.data_dir, last) is not None
    assert trace.read_index(qa_store.data_dir, first) is None


def test_eval_without_env_keeps_only_failed_trace(qa_store, monkeypatch):
    """설정이 기본 켜짐이어도 평가 경로는 환경 변수가 없으면 실패한 문항 기록만 남긴다."""
    from mailmgr.features.qa.runner import trace_path_of
    from mailmgr.features.qa.transcript import EvaluationHistory

    monkeypatch.delenv("MAILMGR_QA_TRACE", raising=False)
    runner = make_runner(qa_store, setup(tool("submit_answer", answer="", not_found=[])))
    ok = EvaluationHistory()
    ok.trace_key = "Q-01-t1"
    runner.run_once("첫 질문", ok)
    runner.close()
    runner = make_runner(qa_store, setup(KeyError("x")))
    failed = EvaluationHistory()
    failed.trace_key = "Q-02-t1"
    with pytest.raises(KeyError) as caught:
        runner.run_once("둘째 질문", failed)
    runner.close()
    files = list(trace.directory(qa_store.data_dir).glob("eval/*/*.jsonl"))
    assert len(files) == 1 and files[0].stem.startswith("Q-02-t1")
    assert trace_path_of(caught.value) == str(files[0])
