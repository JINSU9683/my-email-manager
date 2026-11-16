import json
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.qa.fakes import setup, tool
from mailmgr.app import cli
from mailmgr.app.assembly import open_store
from mailmgr.app.qa_eval_api import make_router
from mailmgr.features.qa import store as persistence
from mailmgr.features.qa.ports import TokenUsage
from mailmgr.features.qa.runner import Busy, QaRunner


@pytest.fixture
def eval_store(tmp_path):
    store = open_store(tmp_path / "data", tmp_path / "config")
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO search_eval_question(id,question,answer_mail_ids,type,source)"
            " VALUES ('q','독립 합성 질문','[]','unresolved','user')"
        )
    yield store
    store.close()


def test_cli_writes_report_and_prints_summary(eval_store, monkeypatch, capsys, tmp_path):
    from mailmgr.app import qa, search_runtime

    runner = QaRunner(
        eval_store.data_dir,
        # 메인 호출과 답 점검 호출 두 번의 합이 1,234 · 1,000 · 56이다.
        lambda _: setup(tool("submit_answer", answer="", not_found=[]), per_call=TokenUsage(617, 500, 28)),
        config=eval_store.config,
    )

    class Runtime:
        def __init__(self, settings):
            pass

        def close(self):
            pass

        embedding = SimpleNamespace(query_ready=True)
        lease = None
        warmed = False

        def start_warmup(self):
            type(self).warmed = True

    monkeypatch.setattr(search_runtime, "SearchRuntime", Runtime)
    monkeypatch.setattr(qa, "build_runner", lambda *a, **kw: runner)
    monkeypatch.setattr(qa, "build_judge", lambda *a, **kw: lambda *args: pytest.fail("판정할 문항 없음"))
    report = tmp_path / "report.jsonl"
    cli.main(
        [
            "qa",
            "eval",
            "--data-dir",
            str(eval_store.data_dir),
            "--config-dir",
            str(eval_store.config.config_dir),
            "--report",
            str(report),
            "--sample",
            "1",
            "--seed",
            "1",
        ]
    )
    output = capsys.readouterr().out
    assert "출처 정확도" in output and "모름 비율" in output and "평균 시간" in output
    assert "판정 정확 해당 없음" in output and "판정 실패" not in output
    assert "독립 합성 질문" not in output
    assert Runtime.warmed  # 평가 전에 검색 모델을 미리 불러 둔다
    assert "토큰 입력 1,234 · 캐시 입력 1,000 · 출력 56" in output
    reported = json.loads(report.read_text(encoding="utf-8"))
    assert reported["turns"][0]["outcome"] == "unknown"
    assert reported["turns"][0]["tokens"] == {"input": 1234, "cached_input": 1000, "output": 56}
    assert persistence.get_eval(eval_store.writer)["questions"] == 1
    assert eval_store.writer.execute("SELECT count(*) FROM qa_turn").fetchone()[0] == 0


def test_cli_passes_judge_and_prints_judged_accuracy(eval_store, monkeypatch, capsys):
    from mailmgr.app import qa, search_runtime
    from mailmgr.features.qa import evaluation

    runner = QaRunner(eval_store.data_dir, lambda _: setup(), config=eval_store.config)

    class Runtime:
        lease = object()
        embedding = SimpleNamespace(query_ready=True)

        def __init__(self, settings):
            pass

        def close(self):
            pass

        def start_warmup(self):
            pass

    def judge(question, expected, answer):
        return True

    built = []
    seen = []

    def fake_evaluate(questions, run_once, **kwargs):
        seen.append(kwargs["judge"])
        base = dict(
            citation_correct=None,
            unknown=False,
            answer_correct=False,
            unknown_correct=None,
            seconds=1.0,
            calls=1,
            unsourced_units=0,
            research_over_two=0,
            failed=False,
        )
        summary = evaluation.summarize(
            [
                dict(base, judged_correct=True, judge_failed=False),
                dict(base, judged_correct=False, judge_failed=False),
                dict(base, judged_correct=None, judge_failed=True),
                dict(base, judged_correct=None, judge_failed=True),
            ]
        )
        return dict(summary, by_type={}, details=[])

    monkeypatch.setattr(search_runtime, "SearchRuntime", Runtime)
    monkeypatch.setattr(qa, "build_runner", lambda *a, **kw: runner)
    monkeypatch.setattr(qa, "build_judge", lambda *a, **kw: built.append(a) or judge)
    monkeypatch.setattr(evaluation, "evaluate", fake_evaluate)
    cli.main(
        [
            "qa",
            "eval",
            "--data-dir",
            str(eval_store.data_dir),
            "--config-dir",
            str(eval_store.config.config_dir),
        ]
    )
    output = capsys.readouterr().out
    assert seen == [judge] and built[0][2] is Runtime.lease
    assert "판정 정확 50.0% (판정 실패 2건)" in output and "답변 정확" in output
    saved = persistence.get_eval(eval_store.writer)
    assert saved["judged_accuracy"] == 0.5 and saved["judge_failed"] == 2


def test_eval_api_passes_judge(eval_store, monkeypatch):
    from mailmgr.features.qa import evaluation

    runner = QaRunner(eval_store.data_dir, lambda _: setup(), config=eval_store.config)
    seen = []

    def judge(question, expected, answer):
        return True

    def fake_evaluate(questions, run_once, *args, **kwargs):
        seen.append(kwargs["judge"])
        return dict(evaluation.summarize([]), by_type={}, details=[])

    monkeypatch.setattr(evaluation, "evaluate", fake_evaluate)
    app = FastAPI()
    app.include_router(make_router(lambda: eval_store, lambda: runner, lambda: judge))
    try:
        with TestClient(app) as client:
            assert client.post("/api/qa/eval", json={}).status_code == 200
            deadline = time.monotonic() + 3
            while not seen and time.monotonic() < deadline:
                time.sleep(0.01)
            assert seen == [judge]
            deadline = time.monotonic() + 3
            status = client.get("/api/qa/eval").json()
            while status["status"] != "done" and time.monotonic() < deadline:
                time.sleep(0.01)
                status = client.get("/api/qa/eval").json()
            assert status["result"]["judge_failed"] == 0 and "judged_accuracy" in status["result"]
    finally:
        runner.close()


def test_cli_invalid_resume_is_safe(eval_store, capsys):
    with pytest.raises(SystemExit) as error:
        cli.main(["qa", "eval", "--data-dir", str(eval_store.data_dir), "--resume"])
    assert error.value.code != 0
    assert "Traceback" not in capsys.readouterr().err


def test_eval_api_start_progress_stop(eval_store):
    entered, release = threading.Event(), threading.Event()
    deps = setup(
        tool("submit_answer", answer="", not_found=[]), after_call=lambda: (entered.set(), release.wait(5))
    )
    runner = QaRunner(eval_store.data_dir, lambda _: deps, config=eval_store.config)
    app = FastAPI()
    app.include_router(make_router(lambda: eval_store, lambda: runner))
    try:
        with TestClient(app) as client:
            assert client.get("/api/qa/eval").json()["status"] == "idle"
            response = client.post("/api/qa/eval", json={})
            assert response.status_code == 200
            assert entered.wait(2)
            status = client.get("/api/qa/eval").json()
            assert status["status"] == "running" and status["total"] == 1 and status["done"] == 0
            assert client.post("/api/qa/eval", json={}).status_code == 409
            with pytest.raises(Busy):
                runner.start(None, "새 질문")
            began = time.monotonic()
            assert client.post("/api/qa/eval/stop").json()["status"] == "stopped"
            assert time.monotonic() - began < 1
            release.set()
            deadline = time.monotonic() + 3
            while runner.busy() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not runner.busy()
            assert client.get("/api/qa/eval").json()["status"] == "stopped"
            assert persistence.get_eval(eval_store.writer)["questions"] == 0
    finally:
        release.set()
        runner.close()


def test_eval_api_completes_and_restores_last_result(eval_store):
    runner = QaRunner(
        eval_store.data_dir,
        lambda _: setup(tool("submit_answer", answer="", not_found=[])),
        config=eval_store.config,
    )

    def client_for_router():
        app = FastAPI()
        app.include_router(make_router(lambda: eval_store, lambda: runner))
        return TestClient(app)

    try:
        with client_for_router() as client:
            assert client.post("/api/qa/eval", json={"sample": 0}).status_code == 422
            assert client.post("/api/qa/eval", json={}).status_code == 200
            deadline = time.monotonic() + 3
            status = client.get("/api/qa/eval").json()
            while status["status"] == "running" and time.monotonic() < deadline:
                time.sleep(0.01)
                status = client.get("/api/qa/eval").json()
            assert status["status"] == "done" and status["result"]["unknown_accuracy"] == 1
        with client_for_router() as client:
            result = client.get("/api/qa/eval").json()["result"]
            # 메인 호출 1회 + 답 점검 1회
            assert result["questions"] == 1 and result["max_calls"] == 2
    finally:
        runner.close()


def test_eval_api_rejects_while_turn_running_and_hides_errors(eval_store):
    entered, release = threading.Event(), threading.Event()
    deps = setup(
        tool("submit_answer", answer="", not_found=[]), after_call=lambda: (entered.set(), release.wait(5))
    )
    runner = QaRunner(eval_store.data_dir, lambda _: deps, config=eval_store.config)
    app = FastAPI()
    app.include_router(make_router(lambda: eval_store, lambda: runner))
    try:
        runner.start(None, "질문")
        assert entered.wait(2)
        with TestClient(app) as client:
            response = client.post("/api/qa/eval", json={})
            assert response.status_code == 409 and "실행 중" in response.json()["detail"]
            response = client.post("/api/qa/eval", json={"qa_file": "비밀-없는파일"})
            assert response.status_code == 422 and "비밀" not in response.text
    finally:
        release.set()
        runner.close()
